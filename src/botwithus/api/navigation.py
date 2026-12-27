"""SceneWalker -- Python-driven route execution over the native host's path surface.

The pathfinder (worldwalker) lives in the native host now, not in a ctypes binding here:
``NativeHost.path(x, y, plane)`` plans a route from the player's live tile to the goal and
hands back walk/transition steps. This keeps worldwalker off the Python side entirely, the
same way the pipe and snapshot moved into the host.

Two styles:

- ``walk_to(goal)`` -- query-first, called once per script loop: it advances one step toward
  the goal and returns whether the goal has been reached, so a script paces it with
  ``ctx.sleep_ticks``. It plans without teleports, walks through open doors and only *walks up
  to* any other transition (stairs/boats).
- ``walk(goal)`` -- BLOCKING full walk through the native executor (``bwu_walk_run`` ->
  ``ww_executor_run``): walks the route and *executes* its transitions, returning on arrival.
  Cancel it from another thread with ``cancel``.

A route starts from the player's tile, so every method here that starts one first checks
``LocalPlayer.has_tile``. With no player, or a player with no tile, ``walk_to`` and ``walk`` return
False and ``plan``, ``walk_ex`` and ``start`` raise ``PathError``, all without reaching the host.
``NativeHost`` itself is the raw layer: it decodes no frame and has no such check.

The check reads one frame and is not a lock. ``walk``, ``walk_ex`` and ``start`` run on frames the
host reads for itself. ``walk_to`` and ``plan`` plan from the host's shared frame, which the check
has just filled, so a change reaches the host only if another thread on this host, such as a second
script on the connection, refreshes the snapshot in between.

From native-scripting-host 70f6139 on, a player gone by then is the host's refusal: ``walk`` returns
False and the others raise ``PathError``, ``walk_to`` included. A player still there with no tile
depends on the host. From b814645 on it is the same refusal, ``not in game: no tile yet``, and a
walk already started reads a tile lost later as the last one it saw. On an older host a walk fails
only if the tile is still missing when the walker reads the position, and ``walk_to`` and ``plan``
get ``PathError`` from the planner.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .actions import walk_to as _walk_action
from .entities import chebyshev
from .game import GameApi
from .snapshot_types import Tile
from .world import position_of
from ..core.native import (
    NativeUnavailable, NotInGameError, PathError, Route, WalkOptionsUnsupported)
from ..core.snapshot import SnapshotView
from ..core.walk import (
    MOVE_DOORS, MOVE_LODESTONES, MOVE_TELEPORTS, Area, RouteLink, moves_mask)

_log = logging.getLogger(__name__)

# The host's text for a player with no tile, from native b814645 on. Here it also covers no player.
NO_START_TILE = "not in game: no tile yet"

# A door lands this close to where it is taken. The door category also holds a few longer passages.
DOOR_MAX_TILES = 3
# Server ticks after walk_to first clicked through a door at which, back at it or still there, it
# says so. A longer pause between two calls for the same goal starts the count again, as does one
# between two calls at the door for different goals.
DOOR_PATIENCE_TICKS = 10
# Server ticks between two log lines of one kind, for a goal that changes on every call.
LOG_GAP_TICKS = 50
# The teleports usable from anywhere: spells and items, and lodestones. walk_to never takes one.
GLOBAL_TELEPORTS = moves_mask(MOVE_TELEPORTS, MOVE_LODESTONES)


class _LogOnce:
    """Lets one kind of log line through once per subject, and at most every ``LOG_GAP_TICKS``.
    A line held back by the gap is due later, if its subject still is."""

    def __init__(self) -> None:
        self._subject: Any = None
        self._tick: int | None = None   # server tick of the last line

    def forget_subject(self) -> None:
        self._subject = None

    def is_due(self, subject: Any, tick: int) -> bool:
        if subject == self._subject:
            return False
        if self._tick is not None and 0 <= tick - self._tick < LOG_GAP_TICKS:
            return False
        self._subject, self._tick = subject, tick
        return True


@dataclass
class _DoorStay:
    """The door ``walk_to`` last clicked through, and since when it has been trying to."""
    index: int              # its transition index
    since: int              # server tick of the first click
    at_door: int            # server tick of the last call that found it first on the route
    # Server tick of the last call, wherever the player stood. None once the goal changed or the
    # calls paused: from then on only at_door tells whether the stay goes on.
    last_call: int | None
    is_logged: bool = False

    def note_call(self, tick: int, is_same_goal: bool) -> None:
        is_kept = (is_same_goal and self.last_call is not None
                   and 0 <= tick - self.last_call <= DOOR_PATIENCE_TICKS)
        self.last_call = tick if is_kept else None

    def goes_on(self, index: int, tick: int) -> bool:
        last = self.at_door if self.last_call is None else self.last_call
        return index == self.index and 0 <= tick - last <= DOOR_PATIENCE_TICKS


class SceneWalker:
    def __init__(self, game: GameApi, host) -> None:
        self._game = game
        self._host = host  # a NativeHost: .path(x, y, plane) -> list[PathStep]
        self._cannot_mask = False   # worldwalker.dll refused walk_to's teleport mask
        self._has_warned_no_links = False
        self._goal: Tile | None = None  # walk_to's current goal; the two below are about it
        self._stop_log = _LogOnce()     # by the transition index walk_to stopped at
        self._teleport_check = _LogOnce()   # by the goal without a route, tried with teleports
        self._door: _DoorStay | None = None

    # Every method taking a goal also takes the walk plan options, keyword-only:
    # disabled_moves (walk.moves_mask(...)), exclude (transition indices),
    # exclude_loc_siblings, and avoid (walk.Area rectangles the walker never routes through;
    # native ABI 7 and WorldWalker #44). The usual recovery: a walk_ex that failed on a
    # transition is retried with exclude=[result.fail_transition]. See
    # NativeHost.has_walk_options and NativeHost.has_avoid.

    @property
    def has_options(self) -> bool:
        """Whether the host takes walk options at all (see :meth:`options_supported`)."""
        return self._host.has_walk_options

    def options_supported(self) -> bool:
        """True when the host and its worldwalker.dll can exclude transitions."""
        return self._host.walk_options_supported()

    def plan(self, goal: Tile, *, disabled_moves: int = 0, exclude: Iterable[int] | None = None,
             exclude_loc_siblings: bool = False,
             avoid: Iterable[Area] | None = None):
        """Plan a route from the player's current tile to ``goal``. May raise ``PathError``,
        including ``not in game`` when there is no tile to route from: no player in the frame, or
        a player with no tile. Gate on ``LocalPlayer.has_tile`` to wait."""
        self._require_start_tile()
        return self._host.path(goal.x, goal.y, goal.plane, **_opts(
            disabled_moves, exclude, exclude_loc_siblings, avoid))

    def is_reachable(self, goal: Any) -> bool:
        """Whether a route from the player's tile to ``goal`` (a tile, coordinate or entity row)
        exists: one plan, False on any :class:`PathError` (no route, not in game). The Java
        host's ``NavigationAPI.isReachable``."""
        pos = position_of(goal)
        if pos is None:
            raise TypeError(f"{goal!r} has no tile position")
        try:
            self.plan(Tile(*pos))
        except PathError:
            return False
        return True

    def route(self, goal: Tile, *, disabled_moves: int = 0, exclude: Iterable[int] | None = None,
              exclude_loc_siblings: bool = False, avoid: Iterable[Area] | None = None) -> Route:
        """Plan a route from the player's current tile to ``goal`` and return its steps with the
        transports and teleports it takes, in order (``Route.links``). Raises ``PathError`` as
        :meth:`plan`, ``WalkOptionsUnsupported`` on a worldwalker.dll without route links, and
        ``NativeUnavailable`` on a bwu_host without them."""
        self._require_start_tile()
        return self._host.path_route(goal.x, goal.y, goal.plane, **_opts(
            disabled_moves, exclude, exclude_loc_siblings, avoid))

    def walk(self, goal: Tile, radius: int = 1, *, disabled_moves: int = 0,
             exclude: Iterable[int] | None = None, exclude_loc_siblings: bool = False,
             avoid: Iterable[Area] | None = None) -> bool:
        """BLOCKING full walk via the native executor: walks the route AND executes its
        transitions (doors/stairs/teleports/chains), returning True on arrival. Use this when
        the route may cross transitions ``walk_to`` can only walk up to. Cancel from another
        thread with :meth:`cancel` (e.g. the runtime on script stop). False, walking nothing,
        when there is no tile to route from: no player in the frame, or a player with no tile.
        :meth:`walk_ex` and :meth:`start` raise ``PathError`` there."""
        if not self._has_start_tile():
            return False
        return self._host.walk(goal.x, goal.y, goal.plane, radius, **_opts(
            disabled_moves, exclude, exclude_loc_siblings, avoid))

    def cancel(self) -> None:
        """Cancel an in-flight walk: :meth:`walk` / :meth:`walk_ex` from another thread, or
        a :meth:`start` walk from anywhere."""
        self._host.walk_cancel()

    @property
    def has_progress(self) -> bool:
        """Whether the host has the walk progress surface used by the methods below."""
        return self._host.has_walk_progress

    def walk_ex(self, goal: Tile, radius: int = 1, *, disabled_moves: int = 0,
                exclude: Iterable[int] | None = None, exclude_loc_siblings: bool = False,
                avoid: Iterable[Area] | None = None):
        """BLOCKING like :meth:`walk`, returning a ``WalkResult``: status, the step and
        transition a failed walk failed on (``failed_on_transition``), the transition last
        attempted, re-plans used, elapsed time, and the walker's events. Raises ``PathError``,
        walking nothing, when there is no tile to route from (see :meth:`plan`)."""
        self._require_start_tile()
        return self._host.walk_ex(goal.x, goal.y, goal.plane, radius, **_opts(
            disabled_moves, exclude, exclude_loc_siblings, avoid))

    def start(self, goal: Tile, radius: int = 1, *, disabled_moves: int = 0,
              exclude: Iterable[int] | None = None, exclude_loc_siblings: bool = False,
              avoid: Iterable[Area] | None = None) -> None:
        """Start a walk and return at once. Poll :meth:`events` / :meth:`wait` from the script
        loop and call :meth:`cancel` to step in (on ``WALK_EV_STUCK``, say) instead of waiting
        for the walker to spend its re-plans. Raises ``PathError``, starting nothing, when there
        is no tile to route from (see :meth:`plan`)."""
        self._require_start_tile()
        self._host.walk_start(goal.x, goal.y, goal.plane, radius, **_opts(
            disabled_moves, exclude, exclude_loc_siblings, avoid))

    def status(self):
        """The current or last walk's ``WalkResult``, or None if this host never walked."""
        return self._host.walk_status()

    def wait(self, timeout_ms: int = 0):
        """Wait up to ``timeout_ms`` for the walk to end; its ``WalkResult`` (or None).
        ``timeout_ms`` is clamped to ``0..2^32-1``; ``2^32-1`` and above (``float('inf')``
        too) wait until the walk ends."""
        return self._host.walk_wait(timeout_ms)

    def events(self, since: int = 0):
        """The walk's ``WalkEvent`` records from index ``since`` on."""
        return self._host.walk_events(since)

    @property
    def has_transitions(self) -> bool:
        """Whether the host has the transition log used by :meth:`transitions` /
        :meth:`describe` (and fills ``WalkResult.transitions`` from :meth:`walk_ex`)."""
        return self._host.has_walk_transitions

    def transitions(self, since: int = 0):
        """Every ``WalkTransition`` the current or last walk attempted, from index ``since``
        on, each with its ``baked`` record."""
        return self._host.walk_transitions(since)

    def describe(self, transition_index: int):
        """The walker's baked ``TransitionInfo`` for ``transition_index``, or None for no such
        transition. May raise ``PathError`` when the walker cannot describe."""
        return self._host.walk_describe(transition_index)

    def walk_to(self, goal: Tile, radius: int = 1, step_reach: int = 12, *,
                disabled_moves: int = 0, exclude: Iterable[int] | None = None,
                exclude_loc_siblings: bool = False,
                avoid: Iterable[Area] | None = None) -> bool:
        """Advance one step toward ``goal``. Returns True once within ``radius``.

        Queues a single WALK toward the furthest walk step within ``step_reach`` tiles
        of the player (the game clamps a walk to its own reachable range), so repeated
        calls march the route. At a door on this floor it clicks on through to the route
        behind it. It never opens a door: a shut one it keeps clicking past, and says so in the
        log once while it does not get through. :meth:`walk` opens doors.

        It never takes a teleport, so it plans without spell, item and lodestone teleports,
        whatever ``disabled_moves`` says; what the caller switches off stays off too. A goal only
        a teleport leads to has no route: ``PathError``, with one line in the log. A host without
        walk options plans with teleports, and it stops at one as at a boat.

        It walks up to any other transition (stairs, boat) and no further: there it
        returns False and queues nothing until the caller has taken the transition or used
        :meth:`walk`. :meth:`route` with ``disabled_moves=GLOBAL_TELEPORTS`` gives its object id
        and transition index. On a host without route links it stops at doors too.

        It logs such a stop once per goal and transition, and a goal only a teleport leads to once
        per goal. Each of the two comes at most every ``LOG_GAP_TICKS``, so a goal that moves on
        every call does not fill the log.

        False, with nothing planned or queued, when there is no tile to route from: no player in
        the frame, or a player with no tile. Not there yet, so call it again.
        """
        frame = self._game.snapshot()
        if self._door is not None:
            self._door.note_call(frame.server_tick, goal == self._goal)
        if goal != self._goal:
            self._goal = goal
            self._stop_log.forget_subject()
            self._teleport_check.forget_subject()
        me = frame.self_player
        if not me.has_tile:
            return False
        here = me.tile
        if chebyshev(here, goal) <= radius and here.plane == goal.plane:
            self._door = None
            return True
        if me.moving:
            return False  # let the current walk resolve before re-issuing

        opts = _opts(disabled_moves, exclude, exclude_loc_siblings, avoid)
        steps, opts = self._plan_without_teleports(goal, opts, frame.server_tick)
        if steps and not steps[0].is_walk:
            target = self._target_through_doors(goal, frame, step_reach, opts)
        else:
            target = self._next_walk_target(steps, here, step_reach)
        if target is None:
            return False
        self._game.queue_action(_walk_action(target[0], target[1]))
        return False

    def _has_start_tile(self) -> bool:
        return self._game.snapshot().self_player.has_tile

    def _require_start_tile(self) -> None:
        if not self._has_start_tile():
            raise PathError(NO_START_TILE)

    def _plan_without_teleports(self, goal: Tile, opts: dict, tick: int):
        """The steps to ``goal`` without the teleports usable from anywhere, and the options they
        were planned with: ``opts`` unchanged on a host or worldwalker.dll that has no mask."""
        def path(options: dict):
            return self._host.path(goal.x, goal.y, goal.plane, **options)

        if self._cannot_mask or not self._host.has_walk_options:
            return path(opts), opts
        masked = {**opts, "disabled_moves": opts.get("disabled_moves", 0) | GLOBAL_TELEPORTS}
        try:
            return path(masked), masked
        except WalkOptionsUnsupported:
            steps = path(opts)  # raises again when it was the caller's own option
            self._cannot_mask = True
            return steps, opts
        except NotInGameError:
            raise
        except PathError:
            if self._teleport_check.is_due(goal, tick):
                self._warn_if_only_by_teleport(goal, opts)
            raise

    def _warn_if_only_by_teleport(self, goal: Tile, opts: dict) -> None:
        try:
            self._host.path(goal.x, goal.y, goal.plane, **opts)
        except PathError:
            return
        _log.warning("walk_to has no route to %s: only a teleport leads there, and it takes none."
                     " Use walk(goal)", goal)

    def _target_through_doors(self, goal: Tile, frame: SnapshotView, step_reach: int, opts: dict):
        """The tile to click when the route starts with a transition: behind the doors it starts
        with, and never past anything else. None when it starts with something else.

        Plans again, for the route links: only they tell a door from a boat."""
        try:
            route = self._host.path_route(goal.x, goal.y, goal.plane, **opts)
        except (NativeUnavailable, WalkOptionsUnsupported) as exc:
            if not self._has_warned_no_links:
                self._has_warned_no_links = True
                _log.warning("walk_to stops at every door, stairs or other transition, because it"
                             " cannot tell which is a door (%s); use walk(goal)", exc)
            return None
        here = frame.self_player.tile
        links = {link.step_index: link for link in route.links}
        doors: list[RouteLink] = []
        for index, step in enumerate(route.steps):
            if step.is_walk:
                break
            if not _is_door(links[index], here.plane):
                if not doors:
                    self._warn_stopped(links[index], frame.server_tick)
                    return None
                break
            doors.append(links[index])
        if doors:
            self._warn_if_shut(doors[0], frame.server_tick)
        behind = self._next_walk_target(route.steps[len(doors):], here, step_reach)
        if behind is None and doors:
            return doors[-1].to_tile.x, doors[-1].to_tile.y
        return behind

    def _warn_stopped(self, link: RouteLink, tick: int) -> None:
        if not self._stop_log.is_due(link.transition_index, tick):
            return
        _log.warning("walk_to stopped at transition %d (%s) to %s: it walks through doors only."
                     " Take it yourself, or use walk(goal)", link.transition_index,
                     link.name or f"object {link.object_id}", link.to_tile)

    def _warn_if_shut(self, door: RouteLink, tick: int) -> None:
        """Log when ``walk_to`` is still at a door, or back at it, ``DOOR_PATIENCE_TICKS`` or more
        after it first clicked through: once per stay."""
        index = door.transition_index
        if self._door is None or not self._door.goes_on(index, tick):
            self._door = _DoorStay(index, since=tick, at_door=tick, last_call=tick)
        stay = self._door
        stay.at_door = stay.last_call = tick
        if stay.is_logged or tick - stay.since < DOOR_PATIENCE_TICKS:
            return
        stay.is_logged = True
        _log.warning("walk_to does not get through the door at %s (object %d, transition %d); it"
                     " may be shut. walk_to does not open doors, walk(goal) does",
                     door.from_tile, door.object_id, door.transition_index)

    @staticmethod
    def _next_walk_target(route, here: Tile, step_reach: int):
        """The furthest walk step within ``step_reach`` of ``here`` (else the first), looking no
        further than the first transition. None when the route has no walk step before it.

        ``route`` is a sequence of ``PathStep``, as from ``NativeHost.path``.
        """
        chosen = None
        for step in route:
            if not step.is_walk:
                break  # what follows is on the far side of the transition
            target = (step.target_x, step.target_y)
            if chebyshev(here, Tile(*target, step.plane)) <= step_reach:
                chosen = target
            elif chosen is None:
                return target
            else:
                break
        return chosen


def _is_door(link: RouteLink, plane: int) -> bool:
    """Whether ``link`` is a door that lands on ``plane``, just behind where it is taken."""
    return (link.move_category == MOVE_DOORS and link.to_tile.plane == plane
            and chebyshev(link.from_tile, link.to_tile) <= DOOR_MAX_TILES)


def _opts(disabled_moves: int, exclude, exclude_loc_siblings: bool, avoid=None) -> dict:
    """Only the options actually set, so a call with none keeps the host's old shape. The
    iterables are copied: ``walk_to`` may plan twice with them."""
    opts: dict = {}
    if avoid is not None:
        opts["avoid"] = list(avoid)
    if disabled_moves:
        opts["disabled_moves"] = disabled_moves
    if exclude is not None:
        opts["exclude"] = list(exclude)
    if exclude_loc_siblings:
        opts["exclude_loc_siblings"] = True
    return opts
