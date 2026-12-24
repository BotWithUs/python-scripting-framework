"""Typed component nodes and trees (``botwithus.api.component_node``), the query additions, the
drag action, and the two calls named ``GameApi.components``.

The Lua framework's ``spec/component_node_spec.lua`` pins the same cases with the same values, so
the two frontends cannot drift apart. Comments name what would count as a failure.
"""
import pytest

from botwithus.api import gameval
from botwithus.api.actions import component_drag
from botwithus.api.client_reads import ComponentRef
from botwithus.api.component_node import (MAX_COMPONENT_BATCH, ComponentCategory, ComponentNode,
                                          ComponentTrigger)
from botwithus.api.component_query import ComponentQuery
from botwithus.api.gameval import GamevalIndex, GamevalType
from botwithus.core.rpc import MalformedReply, RpcError

from fake_agent_reads import RecordingAgent, game_with

TIMEOUT = "__error__:rpc timeout"


def full_map(**over):
    """One whole component map as the agent sends it, every value different from its default and
    from its neighbours."""
    return {
        "iface": 1473, "comp": 5, "sub": 7, "type": 21, "category": 5,
        "x": 101, "y": 102, "w": 103, "h": 104,
        "raw_x": 105, "raw_y": 106, "raw_w": 107, "raw_h": 108, "x_pos_mode": 1, "y_pos_mode": 2,
        "x_size_mode": 3, "y_size_mode": 4, "abs_screen_pos": 9, "text": "Rune", "hidden": 0,
        "sprite_id": 110, "item_id": 1147, "item_amount": 12,
        "triggers": [{"type": 10, "script_id": 8001}, {"type": 3, "script_id": 8002}],
        "visible": True, "visible_global": False, "slot_flags": 0,
        "parent_global": (1477 << 16) | 25,
        "scrollable": True, "scroll_x": 111, "scroll_y": 112, "scroll_w": 113, "scroll_h": 114,
    } | over


def tmap(iface, comp, parent=None, **over):
    m = full_map(iface=iface, comp=comp, sub=-1, text="", visible_global=True, item_id=-1,
                 triggers=[])
    return m | ({} if parent is None else {"parent": parent}) | over


def tree_reply(_params=None):
    """0: root (900:0); 1: 900:1; 2: 900:2 (a grid); 3: 901:4 (mounted under 900:1);
    4: 900:2[0]; 5: 900:2[1]; 6: 900:7 (under the slot 900:2[1])."""
    return {"count": 7, "nodes": [
        tmap(900, 0, -1), tmap(900, 1, 0), tmap(900, 2, 0), tmap(901, 4, 1),
        tmap(900, 2, 2, sub=0), tmap(900, 2, 2, sub=1), tmap(900, 7, 5, category=77)]}


def ids(nodes):
    return " ".join(f"{n.comp}:{n.sub}" for n in nodes)


def one(reply):
    """The node ``component_node`` gives for one reply."""
    return game_with(RecordingAgent({"get_component": reply})).component_node(1, 2)


def ops_reply(by_key):
    """A get_component_ops handler from ``{(iface, comp, sub): [(op, name[, transmits])]}``."""
    def reply(p):
        listed = by_key.get((p["iface"], p["comp"], p["sub"]))
        if listed is None:
            return "__error__:get_component_ops: not_found"
        rows = [(o[0], o[1], o[2] if len(o) > 2 else True) for o in listed]
        return {"mask": sum(1 << op for op, _, t in rows if t),
                "ops": [{"op": op, "name": n, "transmits": t} for op, n, t in rows]}
    return reply


# --- fields -----------------------------------------------------------------------------

def test_every_field_of_a_full_map():
    # Failure: a field dropped, renamed, or read from its neighbour's key.
    node = one(full_map())
    renamed = {"type": "raw_type"}
    wire = full_map()
    assert len(wire) == 33
    for key, value in wire.items():
        if key != "triggers":
            assert getattr(node, renamed.get(key, key)) == value, key
    assert node.triggers == (ComponentTrigger(10, 8001), ComponentTrigger(3, 8002))
    assert node.parent_index == -1
    assert node.exists and node.kind is ComponentCategory.MODEL
    assert (node.is_hidden, node.is_visible, node.is_visible_global) == (False, True, False)
    assert node.is_scrollable
    assert node.parent_ref == ComponentRef(1477, 25, -1)
    assert node.data == wire


def test_fields_are_read_only():
    with pytest.raises(AttributeError):
        one(full_map()).x = 3


def test_hidden_is_one_only_when_hidden():
    assert one(full_map(hidden=0)).is_hidden is False
    node = one(full_map(hidden=1, visible=False))
    assert node.is_hidden and not node.is_visible


def test_sixteen_categories_and_an_unknown_code_keeps_its_number():
    names = ["UNKNOWN", "LAYER", "BOX", "TEXT", "SPRITE", "MODEL", "BUTTON", "DIVIDER", "LIST",
             "INPUT", "COMBO", "MEDIA", "TOOLTIP", "CRM_VIEW", "TABLE", "CUTSCENE"]
    assert [c.name for c in ComponentCategory] == names
    for code, name in enumerate(names):
        assert one(full_map(category=code)).kind is ComponentCategory[name]
    for code in (16, 77, -1):
        node = one(full_map(category=code))
        assert node.kind is ComponentCategory.UNKNOWN and node.category == code


@pytest.mark.parametrize("absent", ["visible", "visible_global"])
@pytest.mark.parametrize("hidden, shown", [(0, True), (1, False), (-1, True)])
def test_legacy_visibility_comes_from_hidden_when_either_key_is_absent(absent, hidden, shown):
    # Failure: an absent key read as False, so an older agent's components are all off screen.
    reply = full_map(hidden=hidden, visible=False, visible_global=False, slot_flags=1)
    del reply[absent]
    node = one(reply)
    assert (node.is_visible, node.is_visible_global) == (shown, shown)
    assert (node.visible, node.visible_global, node.slot_flags) == (shown, shown, -1)


def test_scroll_fields_are_zeros_when_it_does_not_scroll():
    node = one(full_map(scrollable=False))
    assert not node.is_scrollable
    assert (node.scroll_x, node.scroll_y, node.scroll_w, node.scroll_h) == (0, 0, 0, 0)


def test_parent_ref_at_a_root_and_for_an_interface_past_0x7fff():
    assert one(full_map(parent_global=-1)).parent_ref is None
    # 0x8001 << 16 | 3 as a signed 32-bit value
    assert one(full_map(parent_global=-0x7FFF0000 + 3)).parent_ref == ComponentRef(0x8001, 3)


# --- reads ------------------------------------------------------------------------------

def test_not_found_is_none_and_a_failure_raises():
    agent = RecordingAgent({"get_component": {"iface": -1}, "find_component_at": {"iface": -1}})
    game = game_with(agent)
    assert game.component_node(1, 2) is None
    assert game.component_node_at(5, 6) is None
    agent.replies["get_component"] = TIMEOUT
    with pytest.raises(RpcError):
        game.component_node(1, 2)
    agent.replies["get_component"] = [1]
    with pytest.raises(MalformedReply):
        game.component_node(1, 2)


def test_node_at_sends_the_point_as_given():
    agent = RecordingAgent({"find_component_at": full_map()})
    node = game_with(agent).component_node_at(-1900, 640)
    assert agent.calls == [("find_component_at", {"x": -1900, "y": 640})]
    assert node.comp == 5 and node.parent_node is None


def test_a_batch_keeps_order_with_a_missing_one_in_place():
    # Failure: the hole dropped, so every later answer lands on the wrong target.
    agent = RecordingAgent({"get_components": {"components": [
        full_map(comp=1), {"iface": -1, "hidden": -1}, full_map(comp=3)]}})
    nodes = game_with(agent).component_nodes([(9, 1), (9, 2), (9, 3)])
    assert agent.calls == [("get_components", {"targets": [[9, 1], [9, 2], [9, 3]]})]
    assert [n.comp for n in nodes] == [1, -1, 3]
    hole = nodes[1]
    assert not hole.exists and hole.iface == -1
    assert hole.options() == [] and hole.interact("Take") is False
    assert hole.children() == [] and hole.descendants() == []
    assert len(agent.calls) == 1                     # a hole asks and sends nothing
    for click in (lambda: hole.interact_op(1), hole.select_dialog_option,
                  lambda: hole.drag_onto(nodes[0]), lambda: nodes[0].drag_onto(hole)):
        with pytest.raises(ValueError, match="does not exist"):
            click()
    assert len(agent.calls) == 1


def test_64_targets_go_65_are_refused_unsent_and_none_sends_nothing():
    agent = RecordingAgent({"get_components": lambda p: {
        "components": [full_map(iface=i, comp=c) for i, c in p["targets"]]}})
    game = game_with(agent)
    nodes = game.component_nodes([(9, c) for c in range(MAX_COMPONENT_BATCH)])
    assert len(nodes) == 64 and nodes[63].comp == 63
    with pytest.raises(ValueError, match="at most 64"):
        game.component_nodes([(9, c) for c in range(65)])
    assert game.component_nodes([]) == []
    assert len(agent.calls) == 1


def test_a_batch_answer_of_another_length_is_refused():
    agent = RecordingAgent({"get_components": {"components": [full_map()]}})
    with pytest.raises(MalformedReply, match="1 components for 2 targets"):
        game_with(agent).component_nodes([(1, 1), (1, 2)])


# --- trees ------------------------------------------------------------------------------

def test_attached_navigation_is_in_memory():
    # Failure: a read per step, breadth-first descendants, or a parent index off by one.
    agent = RecordingAgent({"get_interface_tree": tree_reply})
    tree = game_with(agent).component_tree(900)
    assert agent.calls == [("get_interface_tree", {"iface": 900, "comp": 0})]
    assert tree.count == 7 and len(tree.nodes) == 7
    root = tree.root
    assert root.comp == 0 and root.is_root and root.parent_node is None
    assert ids(root.children()) == "1:-1 2:-1"
    assert ids(root.descendants()) == "1:-1 4:-1 2:-1 2:0 2:1 7:-1"
    leaf = tree.nodes[6]
    assert leaf.parent_index == 5 and leaf.parent_node is tree.nodes[5]
    assert leaf.parent_node.parent_node.parent_node is root and not leaf.is_root
    assert leaf.children() == []
    assert tree.node(900, 2) is tree.nodes[2]        # the first match: the grid itself
    assert tree.node(901, 4) is tree.nodes[3] and tree.node(900, 4) is None
    assert len(agent.calls) == 1


def test_changing_a_returned_list_leaves_the_tree_alone():
    root = game_with(RecordingAgent({"get_interface_tree": tree_reply})).component_tree(900).root
    root.children().pop()
    assert len(root.children()) == 2


def test_a_closed_interface_is_an_empty_tree_and_a_failure_raises():
    agent = RecordingAgent({"get_interface_tree": {"count": 0, "nodes": []}})
    game = game_with(agent)
    tree = game.component_tree(900, 3)
    assert (tree.count, tree.root, tree.node(900, 3)) == (0, None, None)
    agent.replies["get_interface_tree"] = TIMEOUT
    with pytest.raises(RpcError):
        game.component_tree(900)
    for bad in ([], {"count": 1}, {"nodes": [3]}):
        agent.replies["get_interface_tree"] = bad
        with pytest.raises(MalformedReply):
            game.component_tree(900)


def test_a_detached_node_reads_its_children_in_one_call():
    agent = RecordingAgent({"get_component": tmap(900, 0), "get_interface_tree": tree_reply})
    node = game_with(agent).component_node(900, 0)
    assert node.parent_node is None and node.is_root
    assert agent.methods() == ["get_component"]
    kids = node.children()
    assert agent.calls[1:] == [("get_interface_tree", {"iface": 900, "comp": 0})]
    assert ids(kids) == "1:-1 2:-1"
    assert ids(kids[1].children()) == "2:0 2:1" and kids[0].parent_node.comp == 0
    assert len(agent.calls) == 2                     # those are attached
    assert len(node.descendants()) == 6 and len(agent.calls) == 3


def test_a_detached_slot_reads_its_own_children_not_its_containers():
    # get_interface_tree takes no sub: the tree is the container's.
    agent = RecordingAgent({"find_component_at": tmap(900, 2, sub=1),
                            "get_interface_tree": tree_reply})
    slot = game_with(agent).component_node_at(1, 1)
    assert ids(slot.children()) == "7:-1"
    agent.replies["get_interface_tree"] = {"count": 1, "nodes": [tmap(900, 2, -1)]}
    assert slot.children() == []                     # the slot is gone


def test_children_let_a_failure_through():
    agent = RecordingAgent({"get_component": tmap(900, 0), "get_interface_tree": TIMEOUT})
    node = game_with(agent).component_node(900, 0)
    for read in (node.children, node.descendants):
        with pytest.raises(RpcError):
            read()


# --- clicks -----------------------------------------------------------------------------

def test_clicks_by_name_and_by_op_send_the_nodes_own_sub():
    # Failure: sub -1 sent for a slot, or the list position sent for the op number.
    agent = RecordingAgent({"get_component": full_map(), "get_component_ops": ops_reply(
        {(1473, 5, 7): [(2, "Wield"), (8, "Drop"), (10, "Examine", False)]})})
    node = game_with(agent).component_node(1473, 5)
    assert node.options() == ["Wield", "Drop", "Examine"]
    assert node.has_option("dRoP") and not node.has_option("Dro")
    ops = node.ops()
    assert [ops.is_transmitting(op) for op in (8, 10, 0, 11)] == [True, False, False, False]
    packed = (1473 << 16) | 5
    assert node.interact("drop") is True
    assert agent.queued() == [(57, 8, 7, packed)]
    assert node.interact("Eat") is False and len(agent.queued()) == 1
    node.interact_op(3)
    assert agent.queued()[1] == (57, 3, 7, packed)
    node.interact_op(10)
    for bad in (0, 11, 1.5, "1", True):
        with pytest.raises(ValueError, match="op must be"):
            node.interact_op(bad)
    assert len(agent.queued()) == 3
    node.select_dialog_option()
    assert agent.queued()[3] == (30, 0, -1, packed)


def test_a_gone_component_has_no_ops_and_another_failure_raises():
    # Failure: a timeout read as "no such option".
    agent = RecordingAgent({"get_component": full_map(), "get_component_ops": ops_reply({})})
    node = game_with(agent).component_node(1473, 5)
    assert node.ops().ops == () and node.options() == [] and not node.has_option("Drop")
    assert node.interact("Drop") is False
    agent.replies["get_component_ops"] = TIMEOUT
    for read in (node.ops, node.options, lambda: node.has_option("Drop"),
                 lambda: node.interact("Drop")):
        with pytest.raises(RpcError):
            read()
    assert agent.queued() == []


@pytest.mark.parametrize("from_sub, to_sub, packed", [
    (3, 9, 196617), (-1, -1, -1), (-1, 4, -65532), (4, -1, 327679), (32767, 0, 2147418112),
    (0, 32767, 32767), (0, 0, 0)])
def test_drag_packs_both_subs(from_sub, to_sub, packed):
    action = component_drag(ComponentRef(1473, 5, from_sub), ComponentRef(1430, 64, to_sub))
    assert (action.action_id, action.param1, action.param2) == (
        5001, (1473 << 16) | 5, (1430 << 16) | 64)
    assert action.param3 == packed


def test_drag_refuses_a_sub_outside_minus_1_to_32767_with_nothing_queued():
    # Failure: a sub past 32767 sent, which the agent reads as negative: the container, not the slot.
    agent = RecordingAgent({"get_components": lambda p: {
        "components": [full_map(comp=c, sub=c) for _, c in p["targets"]]}})
    top, past, fine = game_with(agent).component_nodes([(9, 32767), (9, 32768), (9, 4)])
    with pytest.raises(ValueError, match="source sub must be"):
        past.drag_onto(fine)
    with pytest.raises(ValueError, match="target sub must be"):
        fine.drag_onto(past)
    for bad in (-2, 1.5):
        with pytest.raises(ValueError, match="target sub must be"):
            fine.drag_onto(ComponentRef(1, 2, bad))
    assert agent.queued() == []
    top.drag_onto(fine)
    fine.drag_onto(top)
    assert len(agent.queued()) == 2


def test_drag_a_node_onto_a_node_and_onto_a_plain_ref():
    agent = RecordingAgent({"get_interface_tree": tree_reply})
    tree = game_with(agent).component_tree(900)
    tree.nodes[4].drag_onto(tree.nodes[5])
    grid = (900 << 16) | 2
    assert agent.queued() == [(5001, grid, grid, 1)]
    tree.nodes[1].drag_onto(ComponentRef(1430, 64))
    assert agent.queued()[1] == (5001, (900 << 16) | 1, (1430 << 16) | 64, -1)


# --- queries ----------------------------------------------------------------------------

def test_query_gives_typed_nodes_tree_and_root_for_one_fetch():
    agent = RecordingAgent({"get_interface_tree": tree_reply})
    q = ComponentQuery(game_with(agent), 900).with_id(7)
    leaf = q.first()
    assert leaf.parent_node.sub == 1 and leaf.category == 77
    assert q.root().comp == 0 and q.tree().node(901, 4) is not None   # whatever the filters
    assert ids(q.root().descendants()) == "1:-1 4:-1 2:-1 2:0 2:1 7:-1"
    assert len(agent.calls) == 1


def test_with_kind_takes_an_unknown_code_as_unknown():
    game = game_with(RecordingAgent({"get_interface_tree": tree_reply}))
    unknown, model = ComponentCategory.UNKNOWN, ComponentCategory.MODEL
    assert ids(ComponentQuery(game, 900).with_kind(unknown).all()) == "7:-1"
    assert ComponentQuery(game, 900).with_kind(unknown, model).count() == 7
    assert ComponentQuery(game, 900).with_category(unknown).count() == 0    # the raw code is 77


def test_with_gameval_matches_interface_and_component_and_excludes_unresolved_names():
    # Failure: the component half matched alone (901:4 is mounted in this tree), or a name that
    # does not resolve widening the result.
    game = game_with(RecordingAgent({"get_interface_tree": tree_reply}))
    gameval._reset_default_for_tests(GamevalIndex.from_tables({GamevalType.COMPONENT: {
        "HOST__BUTTON": (900 << 16) | 1, "HOST__OTHER": (900 << 16) | 4,
        "MOUNT__TEXT": (901 << 16) | 4}}))
    try:
        assert ids(ComponentQuery(game, 900).with_gameval("HOST__BUTTON").all()) == "1:-1"
        assert ComponentQuery(game, 900).with_gameval("HOST__OTHER").count() == 0
        assert ids(ComponentQuery(game, 900).with_gameval(
            "HOST__BUTTON", "GONE", "MOUNT__TEXT").all()) == "1:-1 4:-1"
        assert ComponentQuery(game, 900).with_gameval("GONE").count() == 0
        assert ComponentQuery(game, 900).with_gameval().count() == 0
    finally:
        gameval._reset_default_for_tests()


def test_interact_first_clicks_the_first_node_that_lists_the_option():
    agent = RecordingAgent({"get_interface_tree": tree_reply, "get_component_ops": ops_reply({
        (900, 1, -1): [(1, "Open")], (900, 2, 1): [(4, "Take")], (900, 7, -1): [(5, "Take")]})})
    game = game_with(agent)
    assert ComponentQuery(game, 900).interact_first("take") is True
    assert agent.queued() == [(57, 4, 1, (900 << 16) | 2)]
    assert ComponentQuery(game, 900).with_id(1).interact_first("Take") is False
    assert len(agent.queued()) == 1
    agent.replies["get_component_ops"] = TIMEOUT
    with pytest.raises(RpcError):
        ComponentQuery(game, 900).interact_first("Take")


# --- the two calls named components -----------------------------------------------------

def test_components_with_an_interface_id_is_the_query():
    # Red before the two definitions were joined: the later one (the batch) replaced this one.
    agent = RecordingAgent({"get_interface_tree": tree_reply, "get_component_ops": ops_reply(
        {(900, 2, 1): [(4, "Take")]})})
    game = game_with(agent)
    q = game.components(900)
    assert isinstance(q, ComponentQuery) and agent.calls == []
    assert ids(q.with_option("Take").all()) == "2:1"
    game.components(900, 2).count()
    game.components(iface=900, comp=3).count()
    assert [p for m, p in agent.calls if m == "get_interface_tree"] == [
        {"iface": 900, "comp": 0}, {"iface": 900, "comp": 2}, {"iface": 900, "comp": 3}]


def test_components_with_a_list_is_still_the_batch_of_plain_maps():
    maps = [full_map(), {"iface": -1}]
    agent = RecordingAgent({"get_components": {"components": maps}})
    game = game_with(agent)
    assert game.components([(1, 2), (3, 4)]) == maps
    assert game.components(targets=[(1, 2), (3, 4)]) == maps
    assert game.components(t for t in ((1, 2), (3, 4))) == maps
    assert agent.calls == [("get_components", {"targets": [[1, 2], [3, 4]]})] * 3
    with pytest.raises(TypeError):
        game.components()


def test_component_node_keeps_its_old_import_path_and_constructor():
    from botwithus.api import component_query
    assert component_query.ComponentNode is ComponentNode
    node = ComponentNode(None, {"iface": 3, "comp": 4})
    assert (node.sub, node.category, node.item_id, node.item_amount, node.text) == (-1, -1, -1, 0, "")
    assert repr(node) == "ComponentNode(3:4)"
