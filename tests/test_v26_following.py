"""Wire v26: the full following index and the kind of entity it names, end to end.

The producer's bytes go in at LITERAL offsets from NXTLibrary's SharedLayout.h (v26), not through
``layout``: a test that wrote through the reader's own constants would pass whatever they said.
Row 1 is written as well as row 0, so the stride is pinned with the field.

v26 changed no size. In each row orientation moved forward into the old i16 followingIndex slot,
followingIndex became an i32 where orientation and its pad were, and two flag bits say whether
the index is an NPC's or a player's.
"""
import struct

import pytest

from botwithus.api.snapshot_types import FOLLOWING_NPC, FOLLOWING_PLAYER
from botwithus.core.snapshot import SnapshotView
from fakes import build_snapshot

NPC_COUNT, NPCS, NPC_STRIDE = 592, 596, 48
NPC_FLAGS, NPC_ORIENTATION, NPC_FOLLOWING = 13, 14, 36
PLAYER_COUNT, PLAYERS, PLAYER_STRIDE = 49_748, 49_752, 56
PLAYER_FLAGS, PLAYER_ORIENTATION, PLAYER_FOLLOWING = 9, 10, 28
SELF, SELF_FLAGS, SELF_ORIENTATION, SELF_FOLLOWING = 24, 13, 14, 32
OWN_INDEX = 12

MOVING, FOLLOWING_NPC_BIT, FOLLOWING_PLAYER_BIT = 0x1, 0x4, 0x8
NPC_INDEX_PAST_I16 = 40_000     # an i16 read gives -25536
HIGHEST_NPC_INDEX = 65_535      # an i16 read gives -1; so does a u16 read that maps 0xFFFF to none
EAST, WEST = 12_288, 4_096


def _row(buf, base, flags_off, orientation_off, following_off, *, flags, orientation, following):
    struct.pack_into("<B", buf, base + flags_off, flags)
    struct.pack_into("<H", buf, base + orientation_off, orientation)
    struct.pack_into("<i", buf, base + following_off, following)


def _npc(buf, i, **kw):
    _row(buf, NPCS + i * NPC_STRIDE, NPC_FLAGS, NPC_ORIENTATION, NPC_FOLLOWING, **kw)


def _player(buf, i, **kw):
    _row(buf, PLAYERS + i * PLAYER_STRIDE, PLAYER_FLAGS, PLAYER_ORIENTATION, PLAYER_FOLLOWING,
         **kw)


def _self(buf, **kw):
    struct.pack_into("<i", buf, OWN_INDEX, 1000)
    _row(buf, SELF, SELF_FLAGS, SELF_ORIENTATION, SELF_FOLLOWING, **kw)


def test_npc_rows_read_the_full_i32_index_and_its_kind():
    # Catches: following read as i16 (-25536 / -2), read at the v25 offset +14 (the facing),
    # the NPC bit mapped to "player", or row 1 reading row 0.
    buf = bytearray(build_snapshot())
    struct.pack_into("<I", buf, NPC_COUNT, 3)
    _npc(buf, 0, flags=MOVING | FOLLOWING_NPC_BIT, orientation=EAST, following=NPC_INDEX_PAST_I16)
    _npc(buf, 1, flags=FOLLOWING_PLAYER_BIT, orientation=WEST, following=325)
    _npc(buf, 2, flags=FOLLOWING_NPC_BIT, orientation=EAST, following=HIGHEST_NPC_INDEX)

    npcs = SnapshotView(bytes(buf)).npcs()

    assert [(n.following_index, n.following_type) for n in npcs] == [
        (NPC_INDEX_PAST_I16, FOLLOWING_NPC), (325, FOLLOWING_PLAYER),
        (HIGHEST_NPC_INDEX, FOLLOWING_NPC)]
    assert all(n.is_following for n in npcs)
    assert npcs[0].moving


def test_player_rows_read_the_full_i32_index_and_its_kind():
    buf = bytearray(build_snapshot())
    struct.pack_into("<I", buf, PLAYER_COUNT, 3)
    _player(buf, 0, flags=FOLLOWING_PLAYER_BIT, orientation=EAST, following=2047)
    _player(buf, 1, flags=FOLLOWING_NPC_BIT, orientation=WEST, following=NPC_INDEX_PAST_I16)
    _player(buf, 2, flags=FOLLOWING_NPC_BIT, orientation=WEST, following=HIGHEST_NPC_INDEX)

    players = SnapshotView(bytes(buf)).players()

    assert [(p.following_index, p.following_type) for p in players] == [
        (2047, FOLLOWING_PLAYER), (NPC_INDEX_PAST_I16, FOLLOWING_NPC),
        (HIGHEST_NPC_INDEX, FOLLOWING_NPC)]


@pytest.mark.parametrize("index", [NPC_INDEX_PAST_I16, HIGHEST_NPC_INDEX])
def test_self_reads_the_full_i32_index_and_its_kind(index):
    buf = bytearray(build_snapshot())
    _self(buf, flags=MOVING | FOLLOWING_NPC_BIT, orientation=WEST, following=index)

    me = SnapshotView(bytes(buf)).self_player

    assert (me.following_index, me.following_type, me.is_following) == (
        index, FOLLOWING_NPC, True)

    assert me.moving


def test_the_same_index_is_told_apart_by_kind():
    # "NPC 325" and "player 325" were indistinguishable before v26.
    buf = bytearray(build_snapshot())
    struct.pack_into("<I", buf, NPC_COUNT, 2)
    _npc(buf, 0, flags=FOLLOWING_NPC_BIT, orientation=EAST, following=325)
    _npc(buf, 1, flags=FOLLOWING_PLAYER_BIT, orientation=EAST, following=325)

    a, b = SnapshotView(bytes(buf)).npcs()

    assert a.following_index == b.following_index == 325
    assert (a.following_type, b.following_type) == (FOLLOWING_NPC, FOLLOWING_PLAYER)


def test_facing_and_following_do_not_bleed_into_each_other():
    # A reader that kept a v25 offset reads half of the other field: the facing at +36 / +28 /
    # +32 is the low half of the index, and the index at +14 / +10 / +14 is the facing.
    buf = bytearray(build_snapshot())
    struct.pack_into("<I", buf, NPC_COUNT, 1)
    struct.pack_into("<I", buf, PLAYER_COUNT, 1)
    _npc(buf, 0, flags=FOLLOWING_NPC_BIT, orientation=WEST, following=NPC_INDEX_PAST_I16)
    _player(buf, 0, flags=FOLLOWING_NPC_BIT, orientation=EAST, following=NPC_INDEX_PAST_I16)
    _self(buf, flags=FOLLOWING_PLAYER_BIT, orientation=WEST, following=7)

    view = SnapshotView(bytes(buf))
    npc, player, me = view.npcs()[0], view.players()[0], view.self_player

    assert (npc.orientation, npc.following_index) == (WEST, NPC_INDEX_PAST_I16)
    assert (player.orientation, player.following_index) == (EAST, NPC_INDEX_PAST_I16)
    assert (me.orientation, me.following_index) == (WEST, 7)


@pytest.mark.parametrize("flags", [
    0,                                           # the producer's "none"
    FOLLOWING_NPC_BIT,                           # a bit without an index
    FOLLOWING_PLAYER_BIT,
    FOLLOWING_NPC_BIT | FOLLOWING_PLAYER_BIT,
])
def test_minus_one_is_never_following_whatever_the_bits_say(flags):
    buf = bytearray(build_snapshot())
    struct.pack_into("<I", buf, NPC_COUNT, 1)
    _npc(buf, 0, flags=flags, orientation=EAST, following=-1)

    npc = SnapshotView(bytes(buf)).npcs()[0]

    assert (npc.following_index, npc.following_type, npc.is_following) == (-1, None, False)


@pytest.mark.parametrize("flags", [0, FOLLOWING_NPC_BIT | FOLLOWING_PLAYER_BIT])
def test_an_index_with_no_single_kind_bit_has_no_kind(flags):
    # Off-contract: the producer sets exactly one bit with an index. Neither or both is no kind,
    # never a guess; the index and is_following still say what the wire said.
    buf = bytearray(build_snapshot())
    struct.pack_into("<I", buf, PLAYER_COUNT, 1)
    _player(buf, 0, flags=flags, orientation=EAST, following=12)

    p = SnapshotView(bytes(buf)).players()[0]

    assert (p.following_index, p.following_type, p.is_following) == (12, None, True)


def test_no_local_player_follows_nothing():
    buf = bytearray(build_snapshot())
    struct.pack_into("<i", buf, OWN_INDEX, -1)
    _row(buf, SELF, SELF_FLAGS, SELF_ORIENTATION, SELF_FOLLOWING,
         flags=FOLLOWING_NPC_BIT, orientation=EAST, following=NPC_INDEX_PAST_I16)

    me = SnapshotView(bytes(buf)).self_player

    assert not me.valid
    assert (me.following_index, me.following_type, me.is_following) == (-1, None, False)
