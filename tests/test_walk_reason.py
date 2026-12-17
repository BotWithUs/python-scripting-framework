"""WalkResult.reason (the host's BWU_WALK_REASON_*) and NotInGameError, over a fake native
backend that returns dicts in the real binding's shape. No client, no worldwalker.dll.

Each test names the regression it catches. The reason values are judged by the host; what this
side owns is decoding them, degrading on an older host, and never changing walk()'s bool.
"""
import pytest

from botwithus.core import native as native_mod
from botwithus.core import walk as W
from botwithus.core.native import NativeHost, NotInGameError, PathError

from fakes import FakeNative, build_snapshot, walk_result

# bwu_host_surface.h BWU_WALK_REASON_*, restated: the enum must match the header value for value.
HEADER_REASONS = {
    "RUNNING": 0, "ARRIVED": 1, "NO_ROUTE": 2, "TRANSITION_NOT_FOUND": 3,
    "TRANSITION_NO_EFFECT": 4, "TRANSITION_NOT_STARTED": 5, "STUCK": 6, "REPLAN_NO_ROUTE": 7,
    "CANCELLED": 8, "TIMED_OUT": 9, "UNAVAILABLE": 10, "CALLBACK_ERROR": 11, "WALKER_ERROR": 12,
}


class ReasonNative(FakeNative):
    """A backend from a host with walk reasons (it exports the WALK_REASON_* constants)."""

    WALK_REASON_ARRIVED = 1


class NotInGameNative(FakeNative):
    def walk_ex(self, handle, x, y, plane, radius):
        raise RuntimeError("not in game: no tile yet")

    def walk_start(self, handle, x, y, plane, radius):
        raise RuntimeError("not in game")


def _host(be):
    native_mod.set_backend(be)
    return NativeHost.attach(4242)


def _native(cls=FakeNative):
    return cls(snapshot=build_snapshot(self_tile=(3200, 3200, 0)))


def test_enum_matches_the_host_header():
    # Catches a value drifting from the C header (a reason read as the wrong outcome).
    assert {r.name: r.value for r in W.WalkReason if r is not W.WalkReason.UNKNOWN} == HEADER_REASONS


@pytest.mark.parametrize("name", sorted(HEADER_REASONS))
def test_walk_ex_decodes_every_reason(name):
    # Catches from_native dropping or mis-mapping the dict's "reason".
    be = _native(ReasonNative)
    host = _host(be)
    be.walk_progress = walk_result(status=W.WALK_FAILED, reason=HEADER_REASONS[name])
    r = host.walk_ex(1, 2)
    assert r.reason is W.WalkReason[name]
    assert host.walk_status().reason is W.WalkReason[name]
    assert host.walk_wait(0).reason is W.WalkReason[name]


def test_transition_reasons_name_the_failed_transition():
    # Catches is_transition_failure including a walk-step or host ending.
    assert {r for r in W.WalkReason if r.is_transition_failure} == {
        W.WalkReason.TRANSITION_NOT_FOUND, W.WalkReason.TRANSITION_NO_EFFECT,
        W.WalkReason.TRANSITION_NOT_STARTED}


def test_older_host_has_no_reason():
    # A host from before walk reasons: no "reason" key, no WALK_REASON_* constants. Catches
    # walk_ex raising KeyError, or inventing a reason the host never judged.
    be = _native()
    host = _host(be)
    old = walk_result(status=W.WALK_FAILED, result=-7)
    del old["reason"]
    be.walk_progress = old
    assert not host.has_walk_reason
    r = host.walk_ex(1, 2)
    assert r.reason is None and r.status == W.WALK_FAILED


def test_newer_value_is_unknown_not_an_error():
    # Catches a future host value crashing the decode.
    be = _native(ReasonNative)
    host = _host(be)
    be.walk_progress = walk_result(status=W.WALK_FAILED, reason=99)
    assert host.has_walk_reason
    assert host.walk_ex(1, 2).reason is W.WalkReason.UNKNOWN


def test_walk_still_returns_a_bool():
    # Regression guard, not a test of this change: walk() is untouched, so this passes against
    # any version of it. It is here to catch a later change leaking the reason into walk().
    be = _native(ReasonNative)
    host = _host(be)
    be.walk_result = True
    assert host.walk(1, 2) is True
    be.walk_result = False
    assert host.walk(1, 2) is False


def test_not_in_game_is_its_own_error():
    # Catches "not in game" being told apart only by message text. Still a PathError, so an
    # existing `except PathError` keeps working.
    host = _host(_native(NotInGameNative))
    with pytest.raises(NotInGameError, match="no tile yet"):
        host.walk_ex(1, 2)
    with pytest.raises(NotInGameError):
        host.walk_start(1, 2)
    assert issubclass(NotInGameError, PathError)


def test_other_refusals_stay_plain_path_errors():
    # Catches every refusal becoming NotInGameError.
    be = _native()
    host = _host(be)
    be.walk_progress = None   # the fake raises "a walk is already running on this host"
    with pytest.raises(PathError) as info:
        host.walk_ex(1, 2)
    assert not isinstance(info.value, NotInGameError)
