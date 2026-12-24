"""SceneWalker over the native host's path surface -- no client, no worldwalker.dll.

The fake native returns a canned ``path`` (the walk/transition steps ``bwu_path`` would),
so the walk-toward-goal logic is tested end to end without the pathfinder.
"""
import pytest

from botwithus.api.game import GameApi
from botwithus.api.navigation import SceneWalker
from botwithus.api.snapshot_types import Tile
from botwithus.core import native as native_mod
from botwithus.core.native import NativeHost, PathError, PathStep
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


def _transition(x, y, plane=0):
    return {"kind": 1, "plane": plane, "x": x, "y": y}


def _walk_to(path, goal, **kwargs):
    """``walk_to``'s answer for ``path`` from (3200, 3200, 0), and the tiles it clicked."""
    clicked = []

    def responder(method, params):
        if method == "queue_action":
            clicked.append((params["param2"], params["param3"]))
        return {}

    _host, nav = _setup(path, responder=responder)
    return nav.walk_to(goal, **kwargs), clicked


def test_walk_to_clicks_nothing_past_a_route_that_starts_with_stairs():
    path = [_transition(3201, 3200, 1), {**_walk(3205, 3200), "plane": 1}]
    assert _walk_to(path, Tile(3205, 3200, 1)) == (False, [])


def test_walk_to_clicks_nothing_past_a_boat_with_only_far_steps_behind_it():
    assert _walk_to([_transition(2956, 3146), _walk(2950, 3150)], Tile(2950, 3150, 0)) == (False, [])


def test_walk_to_walks_up_to_the_transition_and_no_further():
    path = [_walk(3203, 3200), _transition(3204, 3200), _walk(3206, 3200)]
    assert _walk_to(path, Tile(3206, 3200, 0)) == (False, [(3203, 3200)])


def test_walk_to_walks_to_a_first_step_out_of_reach_before_a_transition():
    path = [_walk(3220, 3200), _transition(3221, 3200), _walk(3206, 3200)]
    assert _walk_to(path, Tile(3206, 3200, 0)) == (False, [(3220, 3200)])


@pytest.mark.parametrize("path", [[], [_transition(3200, 3200, 1)]])
def test_walk_to_never_arrives_on_the_floor_below_the_goal(path):
    assert _walk_to(path, Tile(3200, 3200, 1)) == (False, [])
