"""Typed interface components: a node you can read, walk and click, and the tree it came from.

::

    button = game.component_node(1477, 25)            # one component, or None
    if button is not None and button.is_visible_global:
        button.interact("Open")
    tree = game.component_tree(1473)                  # a whole interface, one round trip
    slots = tree.node(1473, 5).children()
    slots[0].drag_onto(slots[3])

A :class:`ComponentNode` has one property per field of the agent's component map, under the wire's
name (the map itself is :attr:`~ComponentNode.data`).

*Attached* nodes come from a :class:`ComponentTree` or a component query: navigation reads the tree
already in memory. *Detached* nodes come from ``component_node``, ``component_nodes`` and
``component_node_at``: they have no :attr:`~ComponentNode.parent_node`, and ``children()`` and
``descendants()`` cost one ``get_interface_tree`` each. A tree is a snapshot of one moment, so do
not keep one across ticks.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable, Sequence

from .actions import component_click, component_drag, dialogue_option
from .client_reads import ComponentRef
from .components import FIRST_OP, LAST_OP, NO_SUB, ComponentOps, unpack
from ..core.rpc import MalformedReply, RpcError

if TYPE_CHECKING:
    from .game import GameApi

NO_ITEM = -1
NOT_FOUND = -1
NO_PARENT = -1
# The agent answers at most this many components in one get_components and drops the rest.
MAX_COMPONENT_BATCH = 64
_HIDDEN = 1
_U32_MASK = 0xFFFFFFFF
_OPS_NOT_FOUND = "get_component_ops: not_found"


class ComponentCategory(enum.IntEnum):
    """The stable component categories (:attr:`ComponentNode.category`)."""

    UNKNOWN = 0
    LAYER = 1
    BOX = 2
    TEXT = 3
    SPRITE = 4
    MODEL = 5
    BUTTON = 6
    DIVIDER = 7
    LIST = 8
    INPUT = 9
    COMBO = 10
    MEDIA = 11
    TOOLTIP = 12
    CRM_VIEW = 13
    TABLE = 14
    CUTSCENE = 15

    @classmethod
    def of(cls, code: int) -> "ComponentCategory":
        """The category for a wire code; :attr:`UNKNOWN` for one this framework does not know."""
        try:
            return cls(code)
        except ValueError:
            return cls.UNKNOWN


@dataclass(frozen=True, slots=True)
class ComponentTrigger:
    """A client script (``script_id``) the client runs on the component for input event ``type``."""
    type: int
    script_id: int


class _IntField:
    """A read-only int property over one key of a node's map."""

    def __init__(self, key: str, default: int, doc: str) -> None:
        self._key = key
        self._default = default
        self.__doc__ = doc

    def __get__(self, node: "ComponentNode | None", owner: type | None = None) -> int:
        if node is None:
            return self  # type: ignore[return-value]   # the class attribute, for help()
        return int(node.data.get(self._key, self._default))


class _ScrollField(_IntField):
    """An int property that is 0 on a component that does not scroll."""

    def __get__(self, node: "ComponentNode | None", owner: type | None = None) -> int:
        if node is not None and not node.scrollable:
            return 0
        return super().__get__(node, owner)


class ComponentNode:
    """One interface component: the agent's component map as :attr:`data`, and what you can do
    with it."""

    __slots__ = ("_game", "data", "_tree", "_index")

    iface = _IntField("iface", NOT_FOUND, "Interface id; -1 when the component was not found.")
    comp = _IntField("comp", -1, "Component id within the interface.")
    sub = _IntField("sub", NO_SUB, "Sub id of a slot or a dynamic child; -1 for none.")
    raw_type = _IntField("type", -1, "The client's own type number. It changes between client "
                                     "builds: use category or kind.")
    category = _IntField("category", -1, "The stable category code, as sent. See kind.")
    x = _IntField("x", 0, "Resolved x position.")
    y = _IntField("y", 0, "Resolved y position.")
    w = _IntField("w", 0, "Resolved width.")
    h = _IntField("h", 0, "Resolved height.")
    raw_x = _IntField("raw_x", 0, "x before layout.")
    raw_y = _IntField("raw_y", 0, "y before layout.")
    raw_w = _IntField("raw_w", 0, "Width before layout.")
    raw_h = _IntField("raw_h", 0, "Height before layout.")
    x_pos_mode = _IntField("x_pos_mode", 0, "Layout mode of x, as sent.")
    y_pos_mode = _IntField("y_pos_mode", 0, "Layout mode of y, as sent.")
    x_size_mode = _IntField("x_size_mode", 0, "Layout mode of the width, as sent.")
    y_size_mode = _IntField("y_size_mode", 0, "Layout mode of the height, as sent.")
    abs_screen_pos = _IntField("abs_screen_pos", 0, "Absolute-positioning flag, as sent.")
    hidden = _IntField("hidden", -1, "1 hidden by its own flag, 0 not, -1 not known.")
    sprite_id = _IntField("sprite_id", -1, "Sprite id; -1 for none.")
    item_id = _IntField("item_id", NO_ITEM, "Item id; -1 for none.")
    item_amount = _IntField("item_amount", 0, "Item stack amount.")
    parent_global = _IntField("parent_global", NO_PARENT,
                              "Packed id of the parent the client walks next. See parent_ref.")
    parent_index = _IntField("parent", NO_PARENT, "0-based index of the parent in the tree's "
                                                  "nodes; -1 at the root and outside a tree.")
    scroll_x = _ScrollField("scroll_x", 0, "Horizontal scroll offset; 0 if it does not scroll.")
    scroll_y = _ScrollField("scroll_y", 0, "Vertical scroll offset; 0 if it does not scroll.")
    scroll_w = _ScrollField("scroll_w", 0, "Content width; 0 if it does not scroll.")
    scroll_h = _ScrollField("scroll_h", 0, "Content height; 0 if it does not scroll.")

    def __init__(self, game: "GameApi", data: dict[str, Any],
                 tree: "ComponentTree | None" = None, index: int = -1) -> None:
        self._game = game
        self.data = data
        self._tree = tree
        self._index = index

    def __repr__(self) -> str:
        sub = "" if self.sub == NO_SUB else f"[{self.sub}]"
        return f"ComponentNode({self.iface}:{self.comp}{sub})"

    # --- fields that are not plain ints -----------------------------------------------

    @property
    def text(self) -> str:
        return str(self.data.get("text") or "")

    @property
    def triggers(self) -> tuple[ComponentTrigger, ...]:
        return tuple(ComponentTrigger(int(t["type"]), int(t["script_id"]))
                     for t in self.data.get("triggers") or ())

    @property
    def visible(self) -> bool:
        """The component's OWN visibility: a hidden parent can still keep it off screen."""
        return self._visibility("visible")

    @property
    def visible_global(self) -> bool:
        """On screen: it and every parent up to a root are visible."""
        return self._visibility("visible_global")

    @property
    def slot_flags(self) -> int:
        """The raw byte behind :attr:`visible`; -1 when there is none."""
        return int(self.data.get("slot_flags", -1)) if self._has_visibility() else -1

    @property
    def scrollable(self) -> bool:
        """True only for a layer, the one category that scrolls."""
        return bool(self.data.get("scrollable", False))

    def _has_visibility(self) -> bool:
        return "visible" in self.data and "visible_global" in self.data

    def _visibility(self, key: str) -> bool:
        """``key``, or for an agent older than the visibility keys the only answer it gave."""
        return bool(self.data[key]) if self._has_visibility() else self.hidden != _HIDDEN

    # --- predicates -------------------------------------------------------------------

    @property
    def exists(self) -> bool:
        """False only for a component that ``component_nodes`` did not find: it keeps its place in
        the answer, with ``iface`` -1."""
        return self.iface != NOT_FOUND

    @property
    def kind(self) -> ComponentCategory:
        """:attr:`category` as a :class:`ComponentCategory`, UNKNOWN for an unknown code."""
        return ComponentCategory.of(self.category)

    @property
    def is_hidden(self) -> bool:
        """Hidden by its own flag. Not the same as off screen: see :attr:`is_visible_global`."""
        return self.hidden == _HIDDEN

    @property
    def is_visible(self) -> bool:
        return self.visible

    @property
    def is_visible_global(self) -> bool:
        return self.visible_global

    @property
    def is_scrollable(self) -> bool:
        return self.scrollable

    # --- navigation -------------------------------------------------------------------

    @property
    def parent_ref(self) -> ComponentRef | None:
        """The parent the client walks next, None at a root. It works on a detached node and
        crosses from a mounted interface into its host."""
        if self.parent_global == NO_PARENT:
            return None
        return ComponentRef(*unpack(self.parent_global & _U32_MASK))

    @property
    def parent_node(self) -> "ComponentNode | None":
        """The parent in this node's tree: None at its root, and for a detached node."""
        return None if self._tree is None else self._tree._parent_of(self)

    @property
    def is_root(self) -> bool:
        return self.parent_node is None

    def children(self) -> "list[ComponentNode]":
        """The direct children. Nothing is sent for an attached node; a detached one costs one
        ``get_interface_tree``."""
        node = self._in_tree()
        if node is None or node._tree is None:
            return []
        return list(node._tree._children[node._index])

    def descendants(self) -> "list[ComponentNode]":
        """Every node below this one, depth-first, each parent before its children. Costs as
        :meth:`children`."""
        node = self._in_tree()
        out: list[ComponentNode] = []
        if node is None or node._tree is None:
            return out
        by_index = node._tree._children
        pending = list(reversed(by_index[node._index]))
        while pending:
            child = pending.pop()
            out.append(child)
            pending.extend(reversed(by_index[child._index]))
        return out

    def _in_tree(self) -> "ComponentNode | None":
        """This node in a tree: itself when attached, else looked up in a freshly read one (None
        when it is gone). ``get_interface_tree`` takes no sub, so for a slot or a dynamic child
        the tree is its container's, where the node is not the root."""
        if self._tree is not None:
            return self
        if not self.exists:
            return None
        tree = ComponentTree.fetch(self._game, self.iface, self.comp)
        if self.sub == NO_SUB:
            return tree.root
        return next((n for n in tree.nodes if (n.iface, n.comp, n.sub)
                     == (self.iface, self.comp, self.sub)), None)

    # --- ops and clicks ---------------------------------------------------------------

    def ops(self) -> ComponentOps:
        """The live ops of this node (its own sub). A component that is gone lists none."""
        if not self.exists:
            return ComponentOps(0, ())
        try:
            return self._game.component_ops(self.iface, self.comp, self.sub)
        except RpcError as exc:
            if exc.agent_message == _OPS_NOT_FOUND:
                return ComponentOps(0, ())
            raise

    def options(self) -> list[str]:
        return self.ops().names()

    def has_option(self, option: str) -> bool:
        return self.ops().op_named(option) is not None

    def interact(self, option: str) -> bool:
        """Queue the op named ``option`` (case-insensitive, exact) with this node's sub. False,
        with nothing sent, when the node lists no such op."""
        return self._interact(self.ops(), option)

    def _interact(self, ops: ComponentOps, option: str) -> bool:
        op = ops.op_named(option)
        if op is None:
            return False
        self.interact_op(op)
        return True

    def interact_op(self, op: int) -> None:
        """Queue op ``op`` (1..10) with this node's sub. :class:`ValueError`, with nothing sent,
        for another op or a component that does not exist."""
        if isinstance(op, bool) or not isinstance(op, int) or not FIRST_OP <= op <= LAST_OP:
            raise ValueError(f"op must be {FIRST_OP}..{LAST_OP}, got {op!r}")
        self._require_exists()
        self._game.queue_action(component_click(self.iface, self.comp, option=op,
                                                sub_slot=self.sub))

    def select_dialog_option(self) -> None:
        """Queue this component as the chosen dialogue option. The server ignores a plain click
        on one."""
        self._require_exists()
        self._game.queue_action(dialogue_option(self.iface, self.comp))

    def drag_onto(self, target: "ComponentNode | ComponentRef") -> None:
        """Queue a drag of this component onto ``target``, with both subs."""
        self._require_exists()
        if target.iface == NOT_FOUND:
            raise ValueError("the drag target does not exist")
        self._game.queue_action(component_drag(self, target))

    def _require_exists(self) -> None:
        if not self.exists:
            raise ValueError("this component does not exist")


class ComponentTree:
    """A component and everything under it, read in one ``get_interface_tree``."""

    __slots__ = ("_nodes", "_children")

    def __init__(self, game: "GameApi", maps: Iterable[dict[str, Any]]) -> None:
        self._nodes = tuple(ComponentNode(game, m, self, i) for i, m in enumerate(maps))
        self._children: list[list[ComponentNode]] = [[] for _ in self._nodes]
        for node in self._nodes:
            if 0 <= node.parent_index < len(self._nodes):
                self._children[node.parent_index].append(node)

    @classmethod
    def fetch(cls, game: "GameApi", iface: int, comp: int = 0) -> "ComponentTree":
        reply = game.interface_tree(iface, comp)
        maps = reply.get("nodes") if isinstance(reply, dict) else None
        if not isinstance(maps, list) or not all(isinstance(m, dict) for m in maps):
            raise MalformedReply("get_interface_tree", f"expected a list of nodes, got {reply!r}")
        return cls(game, maps)

    @property
    def root(self) -> ComponentNode | None:
        """The component the tree was read from, or None when it is not open."""
        return self._nodes[0] if self._nodes else None

    @property
    def nodes(self) -> tuple[ComponentNode, ...]:
        """Every node, breadth-first, the root first."""
        return self._nodes

    @property
    def count(self) -> int:
        return len(self._nodes)

    def node(self, iface: int, comp: int) -> ComponentNode | None:
        """The first node at ``iface:comp``, or None. The slots of a grid share its comp and come
        after it."""
        return next((n for n in self._nodes if n.iface == iface and n.comp == comp), None)

    def _parent_of(self, node: ComponentNode) -> ComponentNode | None:
        index = node.parent_index
        return self._nodes[index] if 0 <= index < len(self._nodes) else None


def node_from_reply(game: "GameApi", method: str, reply: Any) -> ComponentNode | None:
    """The detached node of a single-component reply, None when the agent found nothing."""
    if not isinstance(reply, dict):
        raise MalformedReply(method, f"expected a component map, got {reply!r}")
    node = ComponentNode(game, reply)
    return node if node.exists else None


def fetch_nodes(game: "GameApi", targets: Sequence[tuple[int, int]]) -> list[ComponentNode]:
    """:meth:`GameApi.component_nodes`."""
    if len(targets) > MAX_COMPONENT_BATCH:
        raise ValueError(f"component_nodes takes at most {MAX_COMPONENT_BATCH} targets, "
                         f"got {len(targets)}")
    if not targets:
        return []
    maps = game.components(targets)
    if len(maps) != len(targets) or not all(isinstance(m, dict) for m in maps):
        raise MalformedReply("get_components",
                             f"{len(maps)} components for {len(targets)} targets")
    return [ComponentNode(game, m) for m in maps]
