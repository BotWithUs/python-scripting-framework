"""SceneWalker over the native host's path surface -- no client, no worldwalker.dll.

The fake native returns a canned ``path`` (the walk/transition steps ``bwu_path`` would),
so the walk-toward-goal logic is tested end to end without the pathfinder.
"""
import pytest

from botwithus.api.game import GameApi
from botwithus.api.navigation import LOG_GAP_TICKS, SceneWalker
from botwithus.api.snapshot_types import Tile
from botwithus.core import native as native_mod
from botwithus.core import walk as W
from botwithus.core.native import NativeHost, PathError, PathStep, WalkOptionsUnsupported
from botwithus.core.rpc import RpcClient
from botwithus.core.snapshot import SnapshotView

from fakes import FakeNative, build_snapshot


def _walk(x, y):
    return {"kind": 0, "plane": 0, "x": x, "y": y}


def _setup(path, responder=None):
    be = FakeNative(snapshot=build_snapshot(self_tile=(3200, 3200, 0)),
                    path=path, responder=responder)
    native_mod.set_backend(be)
    host = NativeHost.attach(4242)
    game = GameApi(RpcClient(host), lambda: SnapshotView(host.snapshot_bytes()))
    return host, SceneWalker(game, host)


def test_path_decodes_to_steps():
    host, _ = _setup([_walk(3205, 3203), {"kind": 1, "plane": 0, "x": 3210, "y": 3205}])
    steps = host.path(3210, 3205, 0)
    assert [type(s).__name__ for s in steps] == ["PathStep", "PathStep"]
    assert steps[0].is_walk and (steps[0].target_x, steps[0].target_y) == (3205, 3203)
    assert not steps[1].is_walk  # a transition step


def test_walk_to_queues_walk_toward_furthest_reachable_step():
    queued = {}

    def responder(method, params):
        if method == "queue_action":
            queued.update(params)
        return {}

    _host, nav = _setup([_walk(3205, 3203), _walk(3210, 3205)], responder=responder)
    arrived = nav.walk_to(Tile(3210, 3205, 0), radius=1, step_reach=12)
    assert arrived is False
    # WALK == 23, param1 == 1, then (tileX, tileY) of the furthest step within reach.
    assert (queued["action_id"], queued["param1"]) == (23, 1)
    assert (queued["param2"], queued["param3"]) == (3210, 3205)


def test_walk_to_returns_true_when_already_within_radius():
    calls = {"n": 0}

    def responder(method, params):
        calls["n"] += 1
        return {}

    _host, nav = _setup([_walk(3205, 3203)], responder=responder)
    assert nav.walk_to(Tile(3200, 3200, 0), radius=1) is True
    assert calls["n"] == 0  # arrived: no action queued


def test_no_route_raises_path_error():
    host, _ = _setup("__error__:no path")
    with pytest.raises(PathError):
        host.path(9999, 9999, 0)


def test_walk_delegates_to_native_executor():
    be = FakeNative(snapshot=build_snapshot(self_tile=(3200, 3200, 0)))
    native_mod.set_backend(be)
    host = NativeHost.attach(4242)
    game = GameApi(RpcClient(host), lambda: SnapshotView(host.snapshot_bytes()))
    nav = SceneWalker(game, host)

    assert nav.walk(Tile(3092, 3243, 0), radius=2) is True  # blocking full walk
    assert be.walk_calls == [(3092, 3243, 0, 2)]            # goal + radius forwarded
    nav.cancel()
    assert be.walk_cancelled is True


GROUND = Tile(3200, 3200, 0)    # where the player stands
STAIRS_UP = Tile(3200, 3200, 1)
BOAT_LANDING = Tile(2956, 3146, 0)


class _LinkNative(FakeNative):
    """A bwu_host with route links. ``route`` mixes walk steps and links; a link's own step
    carries the tile it is taken from, as the planner's does. ``link_error`` plays a
    worldwalker.dll without links."""

    link_error = None
    mask_error = None   # what a plan with disabled_moves raises

    def __init__(self, route, tile=GROUND, server_tick=1, **kw):
        super().__init__(path=[_step(leg) for leg in route], **kw)
        self.route = route
        self.plans = []
        self.stand(tile, server_tick)

    def stand(self, tile, server_tick):
        self._snapshot = build_snapshot(self_tile=(tile.x, tile.y, tile.plane),
                                        server_tick=server_tick)

    def snapshot_bytes(self, handle):
        return self._snapshot

    def walk_options_supported(self, handle):
        return True

    def _refuse(self, opts):
        if opts.get("disabled_moves") and self.mask_error is not None:
            raise RuntimeError(self.mask_error)

    def path(self, handle, x, y, plane=0, **opts):
        self.plans.append(("path", opts))
        self._refuse(opts)
        return super().path(handle, x, y, plane)

    def path_route(self, handle, x, y, plane=0, **opts):
        self.plans.append(("path_route", opts))
        self._refuse(opts)
        if self.link_error is not None:
            raise RuntimeError(self.link_error)
        links = [dict(leg, step_index=i) for i, leg in enumerate(self.route) if "to" in leg]
        return {"steps": [_step(leg) for leg in self.route], "links": links}


class _NoLinkNative(_LinkNative):
    path_route = None


class _NoOptionsNative(_NoLinkNative):
    walk_options_supported = None


def _step(leg):
    if "to" not in leg:
        return leg
    x, y, plane = leg["from"]
    return {"kind": 1, "plane": plane, "x": x, "y": y}


def _link(category, to, start=GROUND, index=7, origin=W.TX_ORIGIN_LOC, name=""):
    return {"transition_index": index, "kind": 0, "move_category": category, "origin": origin,
            "object_id": 100 + index, "from": (start.x, start.y, start.plane),
            "to": (to.x, to.y, to.plane), "code": "", "name": name}


def _door(to, start=GROUND, index=7):
    return _link(W.MOVE_DOORS, to, start, index)


STAIRS = _link(W.MOVE_PLANE, STAIRS_UP)
BOAT = _link(W.MOVE_CHARTERS, BOAT_LANDING)
TELEPORT = _link(W.MOVE_LODESTONES, Tile(3233, 3221, 0), origin=W.TX_ORIGIN_GLOBAL,
                 name="Lumbridge lodestone")


def _walker(route, native=_LinkNative):
    """A walker over ``route`` for a player at GROUND, its backend, and the tiles it clicks."""
    clicked = []

    def responder(method, params):
        if method == "queue_action":
            clicked.append((params["param2"], params["param3"]))
        return {}

    be = native(route, responder=responder)
    native_mod.set_backend(be)
    host = NativeHost.attach(4242)
    game = GameApi(RpcClient(host), lambda: SnapshotView(host.snapshot_bytes()))
    return be, SceneWalker(game, host), clicked


def _walk_to(route, goal, native=_LinkNative):
    """``walk_to``'s answer for ``route`` from GROUND, and the tiles it clicked."""
    _be, nav, clicked = _walker(route, native)
    return nav.walk_to(goal), clicked


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "botwithus.api.navigation"]


@pytest.mark.parametrize("route", [
    [STAIRS, {**_walk(3205, 3200), "plane": 1}],
    [BOAT, _walk(2950, 3150)],
    [TELEPORT, _walk(3205, 3203)],
    [_door(Tile(3200, 3201, 1)), _walk(3205, 3203)],    # changes floor
    [_door(Tile(3204, 3200, 0)), _walk(3205, 3203)],    # lands too far away
], ids=["stairs", "boat", "teleport", "door to another floor", "door landing far away"])
def test_walk_to_stops_at_a_transition_that_is_no_door_and_says_so_once(route, caplog):
    _be, nav, clicked = _walker(route)
    goal = Tile(3205, 3203, route[-1]["plane"])
    assert [nav.walk_to(goal) for _ in range(3)] == [False] * 3
    assert clicked == []
    assert len(_warnings(caplog)) == 1 and "transition 7" in caplog.text


def test_walk_to_walks_up_to_the_transition_and_no_further():
    route = [_walk(3203, 3200), _link(W.MOVE_PLANE, Tile(3203, 3200, 1), Tile(3203, 3200, 0)),
             _walk(3206, 3200)]
    assert _walk_to(route, Tile(3206, 3200, 0)) == (False, [(3203, 3200)])


def test_walk_to_walks_to_a_first_step_out_of_reach_before_a_transition():
    route = [_walk(3220, 3200), _door(Tile(3221, 3200, 0), Tile(3220, 3200, 0)),
             _walk(3206, 3200)]
    assert _walk_to(route, Tile(3206, 3200, 0)) == (False, [(3220, 3200)])


@pytest.mark.parametrize("route", [[], [STAIRS]], ids=["no steps", "stairs"])
def test_walk_to_never_arrives_on_the_floor_below_the_goal(route):
    assert _walk_to(route, STAIRS_UP) == (False, [])


def test_walk_to_walks_through_a_door_to_the_furthest_step_in_reach():
    route = [_door(Tile(3201, 3200, 0)), _walk(3205, 3200), _walk(3210, 3200), _walk(3220, 3200)]
    assert _walk_to(route, Tile(3220, 3200, 0)) == (False, [(3210, 3200)])


def test_walk_to_walks_through_a_door_to_the_tile_behind_it_when_no_walk_follows():
    assert _walk_to([_door(Tile(3203, 3200, 0))], Tile(3203, 3200, 0)) == (False, [(3203, 3200)])


def test_walk_to_walks_through_two_doors_in_a_row():
    behind = Tile(3201, 3200, 0)
    route = [_door(behind), _door(Tile(3202, 3200, 0), behind, index=8), _walk(3206, 3200)]
    assert _walk_to(route, Tile(3206, 3200, 0)) == (False, [(3206, 3200)])


@pytest.mark.parametrize("between, clicked", [([], (3201, 3200)), ([_walk(3203, 3200)], (3203, 3200))],
                         ids=["at the door", "further on"])
def test_walk_to_goes_through_a_door_but_stops_at_the_stairs_behind_it(between, clicked):
    foot = Tile(*clicked, 0)
    stairs = _link(W.MOVE_PLANE, Tile(*clicked, 1), foot, index=8)
    route = [_door(Tile(3201, 3200, 0)), *between, stairs, _walk(3206, 3200)]
    assert _walk_to(route, Tile(3206, 3200, 0)) == (False, [clicked])


@pytest.mark.parametrize("native, link_error", [
    (_NoLinkNative, None),
    (_LinkNative, "this worldwalker.dll has no ww_path_links: cannot list route links"),
], ids=["old bwu_host", "old worldwalker.dll"])
def test_walk_to_without_route_links_stops_at_a_door_and_says_why_once(native, link_error, caplog):
    be, nav, clicked = _walker([_door(Tile(3201, 3200, 0)), _walk(3205, 3200)], native)
    be.link_error = link_error
    assert [nav.walk_to(Tile(3205, 3200, 0)) for _ in range(3)] == [False] * 3
    assert clicked == []
    assert len(_warnings(caplog)) == 1 and "cannot tell which is a door" in caplog.text


def test_walk_to_passes_a_path_error_of_its_second_plan_on():
    be, nav, _clicked = _walker([_door(Tile(3201, 3200, 0))])
    be.link_error = "no route"
    with pytest.raises(PathError, match="no route"):
        nav.walk_to(Tile(3205, 3200, 0))


def test_walk_to_passes_the_options_to_both_plans():
    be, nav, _clicked = _walker([_door(Tile(3201, 3200, 0)), _walk(3205, 3200)])
    nav.walk_to(Tile(3205, 3200, 0), disabled_moves=W.moves_mask(W.MOVE_CHARTERS), exclude=iter([5]),
                exclude_loc_siblings=True, avoid=iter([W.Area(1, 1, 2, 2)]))
    want = {"disabled_moves": 0x460, "exclude": [5], "exclude_loc_siblings": True,
            "avoid": [(-1, 1, 1, 2, 2)]}
    assert be.plans == [("path", want), ("path_route", want)]


def test_walk_to_plans_once_when_the_route_starts_with_a_walk():
    be, nav, _clicked = _walker([_walk(3205, 3200)])
    nav.walk_to(Tile(3205, 3200, 0))
    assert [name for name, _ in be.plans] == ["path"]


def test_walk_to_says_once_that_it_does_not_get_through_a_shut_door(caplog):
    goal = Tile(3205, 3200, 0)
    be, nav, clicked = _walker([_door(Tile(3201, 3200, 0)), _walk(3205, 3200)])
    for tick in range(1, 11):
        be.stand(GROUND, tick)
        assert nav.walk_to(goal) is False
    assert _warnings(caplog) == []
    for tick in (11, 12):
        be.stand(GROUND, tick)
        assert nav.walk_to(goal) is False
    assert len(_warnings(caplog)) == 1 and "may be shut" in caplog.text
    assert clicked == [(3205, 3200)] * 12       # it keeps trying: someone may open the door


def test_walk_to_does_not_call_a_door_shut_on_the_next_trip_through_it(caplog):
    goal = Tile(3205, 3200, 0)
    be, nav, _clicked = _walker([_door(Tile(3201, 3200, 0)), _walk(3205, 3200)])
    assert nav.walk_to(goal) is False
    be.stand(goal, 5)
    assert nav.walk_to(goal) is True
    be.stand(GROUND, 500)
    assert nav.walk_to(goal) is False
    assert _warnings(caplog) == []


NO_TELEPORTS = {"disabled_moves": (1 << W.MOVE_TELEPORTS) | (1 << W.MOVE_LODESTONES)}
CANNOT_MASK = ("this worldwalker.dll has no masked entry point: cannot apply disabled_moves;"
               " update worldwalker.dll")


@pytest.mark.parametrize("own", [
    0, W.moves_mask(W.MOVE_CHARTERS), W.moves_mask(W.MOVE_LODESTONES, W.MOVE_DOORS),
    W.RESTRICT_FREE_TO_PLAY,
], ids=["none", "charters", "lodestones and doors", "free to play"])
def test_walk_to_plans_without_teleports_and_keeps_the_callers_mask(own):
    be, nav, _clicked = _walker([_walk(3205, 3200)])
    nav.walk_to(Tile(3205, 3200, 0), disabled_moves=own)
    assert be.plans == [("path", {"disabled_moves": own | NO_TELEPORTS["disabled_moves"]})]


def test_only_walk_to_plans_without_teleports():
    be, nav, _clicked = _walker([_walk(3205, 3200)])
    nav.plan(Tile(3205, 3200, 0))
    nav.route(Tile(3205, 3200, 0))
    assert be.plans == [("path", {}), ("path_route", {})]


def test_walk_to_on_a_worldwalker_without_a_mask_plans_as_before(caplog):
    be, nav, clicked = _walker([TELEPORT, _walk(3205, 3203)])
    be.mask_error = CANNOT_MASK
    assert [nav.walk_to(Tile(3205, 3203, 0)) for _ in range(2)] == [False] * 2
    assert clicked == []
    # Refused once, then not asked again.
    assert be.plans == [("path", NO_TELEPORTS)] + [("path", {}), ("path_route", {})] * 2
    assert len(_warnings(caplog)) == 1 and "Lumbridge lodestone" in caplog.text


def test_walk_to_still_refuses_the_callers_own_mask_loudly():
    be, nav, _clicked = _walker([_walk(3205, 3203)])
    be.mask_error = CANNOT_MASK
    with pytest.raises(WalkOptionsUnsupported):
        nav.walk_to(Tile(3205, 3203, 0), disabled_moves=1)


def test_walk_to_on_a_host_without_walk_options_stops_at_a_teleport(caplog):
    be, nav, clicked = _walker([TELEPORT, _walk(3205, 3203)], _NoOptionsNative)
    assert [nav.walk_to(Tile(3205, 3203, 0)) for _ in range(2)] == [False] * 2
    assert clicked == [] and be.plans == [("path", {})] * 2
    assert len(_warnings(caplog)) == 1


def test_walk_to_says_once_that_only_a_teleport_leads_to_the_goal(caplog):
    be, nav, clicked = _walker([TELEPORT, _walk(3205, 3203)])
    be.mask_error = "no route"
    for _ in range(3):
        with pytest.raises(PathError, match="no route"):
            nav.walk_to(Tile(3205, 3203, 0))
    # One more plan for the goal, not one per call.
    assert be.plans == [("path", NO_TELEPORTS), ("path", {})] + [("path", NO_TELEPORTS)] * 2
    assert clicked == []
    assert len(_warnings(caplog)) == 1 and "only a teleport leads there" in caplog.text


def test_walk_to_does_not_blame_teleports_when_there_is_no_route_at_all(caplog):
    be, nav, _clicked = _walker([])
    be._path = "__error__:no route"
    with pytest.raises(PathError, match="no route"):
        nav.walk_to(Tile(3205, 3203, 0))
    assert _warnings(caplog) == []


DOOR_ROUTE = [_door(Tile(3201, 3200, 0)), _walk(3205, 3200)]
BEHIND_DOOR = Tile(3205, 3200, 0)


def _walk_to_at(be, nav, goal, ticks):
    """One ``walk_to(goal)`` from GROUND at each of ``ticks``."""
    for tick in ticks:
        be.stand(GROUND, tick)
        assert nav.walk_to(goal) is False


def test_walk_to_does_not_call_a_door_shut_on_a_later_trip_when_the_first_never_arrived(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _walk_to_at(be, nav, BEHIND_DOOR, [1, 900])     # the script saw it was close enough itself
    assert _warnings(caplog) == []


def test_walk_to_does_not_call_a_door_shut_after_a_trip_elsewhere(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _walk_to_at(be, nav, BEHIND_DOOR, [1])
    be.route = [_door(Tile(3199, 3200, 0), index=8), _walk(3195, 3200)]
    be._path = [_step(leg) for leg in be.route]
    _walk_to_at(be, nav, Tile(3195, 3200, 0), [5])
    be.route = DOOR_ROUTE
    be._path = [_step(leg) for leg in be.route]
    _walk_to_at(be, nav, BEHIND_DOOR, [11, 61])
    assert _warnings(caplog) == []


def test_walk_to_reports_a_shut_door_after_an_earlier_trip_through_it(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _walk_to_at(be, nav, BEHIND_DOOR, [1])
    _walk_to_at(be, nav, BEHIND_DOOR, range(900, 910))
    assert _warnings(caplog) == []
    _walk_to_at(be, nav, BEHIND_DOOR, range(910, 1000))
    assert len(_warnings(caplog)) == 1 and "may be shut" in caplog.text


def test_walk_to_reports_a_shut_door_again_on_a_later_stay(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _walk_to_at(be, nav, BEHIND_DOOR, range(1, 30))
    _walk_to_at(be, nav, BEHIND_DOOR, range(900, 930))
    assert len(_warnings(caplog)) == 2


def test_walk_to_reports_a_shut_door_when_the_server_tick_starts_lower(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _walk_to_at(be, nav, BEHIND_DOOR, [100_000])
    _walk_to_at(be, nav, BEHIND_DOOR, range(1, 200))
    assert len(_warnings(caplog)) == 1 and "may be shut" in caplog.text


def test_walk_to_reports_a_shut_door_on_the_way_to_a_goal_that_moves(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    for tick in range(1, 31):
        _walk_to_at(be, nav, Tile(3205 + tick, 3200, 0), [tick])
    assert len(_warnings(caplog)) == 1 and "may be shut" in caplog.text


def _shuttle(be, nav, goal, ticks):
    """One ``walk_to(goal)`` at each of ``ticks``: every 12th finds the door first on the route,
    the calls in between walk back to it from where the click behind it led."""
    for tick in ticks:
        be.route = DOOR_ROUTE if tick % 12 == 1 else [_walk(3200, 3200), *DOOR_ROUTE]
        be._path = [_step(leg) for leg in be.route]
        _walk_to_at(be, nav, goal, [tick])


def test_walk_to_reports_a_shut_door_it_keeps_coming_back_to(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _shuttle(be, nav, BEHIND_DOOR, range(1, 13))
    assert _warnings(caplog) == []
    _shuttle(be, nav, BEHIND_DOOR, range(13, 301))
    assert len(_warnings(caplog)) == 1 and "may be shut" in caplog.text


def test_walk_to_does_not_call_a_door_shut_when_the_calls_paused_away_from_it(caplog):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _shuttle(be, nav, BEHIND_DOOR, [*range(1, 9), *range(20, 26)])
    assert _warnings(caplog) == []


@pytest.mark.parametrize("next_goal", [Tile(3206, 3200, 0), BEHIND_DOOR],
                         ids=["another goal", "the first goal again"])
def test_walk_to_does_not_call_a_door_shut_after_a_long_trip_beyond_it(caplog, next_goal):
    be, nav, _clicked = _walker(DOOR_ROUTE)
    _walk_to_at(be, nav, BEHIND_DOOR, [1])
    be.route = [_walk(3205, 3200)]              # through it, and on, but never seen to arrive
    be._path = [_step(leg) for leg in be.route]
    _walk_to_at(be, nav, BEHIND_DOOR, range(2, 31))
    _walk_to_at(be, nav, Tile(3195, 3200, 0), range(31, 35))
    be.route = DOOR_ROUTE
    be._path = [_step(leg) for leg in be.route]
    _walk_to_at(be, nav, next_goal, range(35, 40))
    assert _warnings(caplog) == []


def test_walk_to_logs_a_stop_again_for_another_goal_and_for_the_first_one_after_it(caplog):
    be, nav, _clicked = _walker([STAIRS])
    first, second = STAIRS_UP, Tile(3210, 3200, 1)
    for start, goal in ((1, first), (100, second), (200, first)):
        _walk_to_at(be, nav, goal, range(start, start + 90))
    assert len(_warnings(caplog)) == 3


def test_walk_to_logs_a_stop_for_a_goal_set_right_after_another_once_the_gap_is_over(caplog):
    be, nav, _clicked = _walker([STAIRS])
    _walk_to_at(be, nav, STAIRS_UP, [1])
    _walk_to_at(be, nav, Tile(3210, 3200, 1), range(2, 1 + LOG_GAP_TICKS))
    assert len(_warnings(caplog)) == 1
    _walk_to_at(be, nav, Tile(3210, 3200, 1), range(1 + LOG_GAP_TICKS, 200))
    assert len(_warnings(caplog)) == 2


def test_walk_to_logs_a_stop_when_the_server_tick_starts_lower(caplog):
    be, nav, _clicked = _walker([STAIRS])
    _walk_to_at(be, nav, STAIRS_UP, [100_000])
    _walk_to_at(be, nav, Tile(3210, 3200, 1), [1])
    assert len(_warnings(caplog)) == 2


def test_walk_to_does_not_log_every_call_for_a_goal_that_moves_every_call(caplog):
    be, nav, _clicked = _walker([STAIRS])
    for tick in range(1, 201):
        _walk_to_at(be, nav, Tile(3200 + tick, 3200, 1), [tick])
    assert len(_warnings(caplog)) == 200 // LOG_GAP_TICKS


def test_walk_to_does_not_plan_twice_every_call_for_a_teleport_only_goal_that_moves(caplog):
    be, nav, _clicked = _walker([TELEPORT])
    be.mask_error = "no route"
    for tick in range(1, 201):
        be.stand(GROUND, tick)
        with pytest.raises(PathError):
            nav.walk_to(Tile(3200 + tick, 3203, 0))
    assert len(_warnings(caplog)) == 200 // LOG_GAP_TICKS
    assert be.plans.count(("path", {})) == 200 // LOG_GAP_TICKS


def _state_size(value):
    """How many objects ``value`` holds in its containers and in this module's own objects."""
    if isinstance(value, (set, frozenset, list, tuple)):
        return 1 + sum(_state_size(item) for item in value)
    if isinstance(value, dict):
        return 1 + sum(_state_size(item) for pair in value.items() for item in pair)
    if type(value).__module__ == SceneWalker.__module__:
        return _state_size(vars(value))
    return 1


@pytest.mark.parametrize("route, mask_error", [
    (DOOR_ROUTE, None), ([STAIRS], None), ([TELEPORT], "no route"),
], ids=["door", "stairs", "no route"])
def test_walk_to_keeps_no_state_per_goal(route, mask_error):
    be, nav, _clicked = _walker(route)
    be.mask_error = mask_error
    sizes = []
    for i in range(3_000):
        if be.route[0]["transition_index"] == 7:    # another door or stairs for each goal, too
            be.route = [dict(route[0], transition_index=1_000 + i), *route[1:]]
        be.stand(GROUND, 1 + i * 100)
        try:
            nav.walk_to(Tile(3205 + i, 3300, 0))
        except PathError:
            assert mask_error is not None
        be.route = route
        sizes.append(_state_size({k: v for k, v in vars(nav).items()
                                  if k not in ("_game", "_host")}))
    assert sizes[-1] == sizes[0]
