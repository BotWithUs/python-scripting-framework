"""Entity server indices the wire holds in 16 bits, decoded end to end through SnapshotView.

Indices run past 32767, so a signed read turns 37244 into -28292, which matches no row's
``server_index``. Bytes go in at LITERAL offsets, never through ``layout``, so a wrong entry there
cannot agree with itself.
"""
import struct

import pytest

from botwithus.api.combat import LocalCombat, NpcTarget
from botwithus.api.prayers import Prayers
from botwithus.core.snapshot import SnapshotView

from fake_game import FakeGame
from fakes import build_snapshot

SELF_TARGET = 24 + 24                      # self block, then targetIndex and targetType
PROJECTILE_COUNT, PROJECTILE = 395_416, 395_420
PROJECTILE_SOURCE, PROJECTILE_TARGET = PROJECTILE + 12, PROJECTILE + 16
TARGET_NPC = 1
WIDE = 37244

# (the 16 bits on the wire, the index a script must read)
WIRE_INDICES = [(0, 0), (30, 30), (32767, 32767), (32768, 32768), (WIDE, WIDE), (65534, 65534),
                (0xFFFF, -1)]


def _view(at: int, wire: int, *, npc=None) -> SnapshotView:
    buf = bytearray(build_snapshot(npc=npc))
    struct.pack_into("<i", buf, 12, 1000)  # ownIndex: the frame holds a player
    struct.pack_into("<b", buf, SELF_TARGET + 2, TARGET_NPC)
    struct.pack_into("<I", buf, PROJECTILE_COUNT, 1)
    struct.pack_into("<H", buf, at, wire)
    return SnapshotView(bytes(buf))


@pytest.mark.parametrize("wire,want", WIRE_INDICES)
def test_self_target_index(wire, want):
    assert _view(SELF_TARGET, wire).self_player.target_index == want


@pytest.mark.parametrize("wire,want", WIRE_INDICES)
def test_projectile_source_index(wire, want):
    row, = _view(PROJECTILE_SOURCE, wire).projectiles()
    assert (row.source_index, row.target_index) == (want, 0)


@pytest.mark.parametrize("wire,want", WIRE_INDICES)
def test_projectile_target_index(wire, want):
    row, = _view(PROJECTILE_TARGET, wire).projectiles()
    assert (row.source_index, row.target_index) == (0, want)


def test_combat_target_resolves_an_npc_past_32767():
    # Failure: UnresolvedTarget(-28292, 1) while the NPC is in the frame.
    view = _view(SELF_TARGET, WIDE, npc=(WIDE, 100, (3201, 3200)))
    game = FakeGame(view)
    target = LocalCombat(game, Prayers(game)).target()
    assert target == NpcTarget(view.npcs()[0])
    assert target.npc.server_index == WIDE
