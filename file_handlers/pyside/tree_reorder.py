"""Internal drag and drop for the RSZ data tree."""

from PySide6.QtCore import QEvent, QItemSelectionModel, QMimeData, Qt
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import QApplication, QFrame, QToolButton, QTreeView

lazy from file_handlers.rsz.utils.rsz_embedded_utils import mark_parent_chain_modified
lazy from ui.icons import line_icon
lazy from ui.styles import current_colors


def _ancestors(item):
    while item is not None:
        yield item
        item = item.parent


def _insert_before(siblings, moving, target, after):
    position = siblings.index(target) + int(after) if target is not None else len(siblings)
    chosen = set(moving)
    left = [item for item in siblings[:position] if item not in chosen]
    right = [item for item in siblings[position:] if item not in chosen]
    return left + moving + right


class DragButton(QToolButton):
    """Keep the user's toggle separate from the temporary Alt override."""

    def __init__(self, tree, parent):
        super().__init__(parent)
        self._tree = tree
        self._pinned = False
        self._alt = False
        self.setAutoRaise(True)
        self.setCheckable(True)
        self.setToolTip(self.tr("Drag to reorder (hold Alt to enable temporarily)"))
        self.setAccessibleName(self.toolTip())
        self.clicked.connect(self._toggle)
        self._apply()

    def _toggle(self):
        self._pinned = not self._pinned
        self._apply()

    def _apply(self):
        enabled = self._pinned or self._alt
        self.setChecked(enabled)
        self.setIcon(line_icon("drag", current_colors()["accent"] if enabled else None))
        self._tree.setDragDropMode(QTreeView.DragDrop if enabled else QTreeView.NoDragDrop)

    def showEvent(self, event):
        super().showEvent(event)
        QApplication.instance().installEventFilter(self)
        self._alt = bool(QApplication.keyboardModifiers() & Qt.AltModifier)
        self._apply()

    def hideEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        self._alt = False
        self._apply()
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.KeyPress, QEvent.KeyRelease) and event.key() == Qt.Key_Alt:
            alt = kind == QEvent.KeyPress
        elif kind == QEvent.ApplicationDeactivate or (kind == QEvent.WindowDeactivate and watched is self.window()):
            alt = False
        else:
            return False
        if self._alt != alt:
            self._alt = alt
            self._apply()
        return False


class ReorderableTreeView(QTreeView):
    def __init__(self, parent):
        super().__init__(parent)
        self.setDropIndicatorShown(False)
        self._drag_items = []
        self._drop_mark = QFrame(self.viewport())
        self._drop_mark.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._drop_mark.setStyleSheet("border: 2px solid palette(highlight); background: transparent;")
        self._drop_mark.hide()

    def _selected_scene_items(self, index):
        item = index.internalPointer()
        if not self.selectionModel().isSelected(index):
            return [item]
        matches = self._is_folder_node if self._is_folder_node(item) else self._is_gameobject_node
        selected = {idx.internalPointer() for idx in self.selectedIndexes() if matches(idx.internalPointer())}
        # A selected descendant travels with its ancestor, including on copy.
        roots = [node for node in selected if selected.isdisjoint(_ancestors(node.parent))]
        return sorted(roots, key=lambda node: [n.row() for n in _ancestors(node)][::-1])

    def _siblings(self, container, item):
        matches = self._is_folder_node if self._is_folder_node(item) else self._is_gameobject_node
        return [node for node in container.children if matches(node)]

    def _step_scene_items(self, items, direction):
        container = items[0].parent
        order = self._siblings(container, items[0])
        if order[0 if direction < 0 else -1] in items:
            return
        for item in items if direction < 0 else reversed(items):
            i = order.index(item)
            order[i], order[i + direction] = order[i + direction], item
        self._move_scene_items(items, container, order)

    def _object_ids(self, items):
        manager = self.viewer.handler.id_manager
        table = {instance: i for i, instance in enumerate(self.viewer.scn.object_table)}
        return {item: table[manager.get_instance_id(item.raw["reasy_id"])] for item in items}

    def _move_scene_items(self, items, container, order):
        # Dropping on a leaf creates its Children row only after the move succeeds.
        on_parent = self._is_gameobject_node(container) or self._is_folder_node(container)
        parent = container if on_parent else container.parent if self._is_children_node(container) else None
        folders = self._is_folder_node(items[0])
        operations = self.viewer.object_operations
        move = operations.move_folders if folders else operations.move_gameobjects
        ids = self._object_ids([*order, parent] if parent else order)
        if not move([ids[item] for item in items], ids.get(parent, -1), [ids[item] for item in order]):
            return
        model = self.model()
        if on_parent:
            container = self._find_or_create_children_node(container, model)
        old_containers = {node.parent for node in items}
        moving = set(items)
        # The scene tree lists GameObjects first, then folders, in their respective table orders.
        anchor = None if folders else next((child for child in container.children if self._is_folder_node(child)), None)
        for node in reversed(order):
            if node in moving:
                model.move_item(node, container, anchor)
            anchor = node
        for old in old_containers:
            if self._is_children_node(old) and not old.child_count():
                model.removeRow(old.row(), model.getIndexFromItem(old.parent))
        if parent:
            self.expand(model.getIndexFromItem(parent))
        self.expand(model.getIndexFromItem(container))
        self._select_moved(items)

    def _select_moved(self, items):
        selection = self.selectionModel()
        selection.clearSelection()
        for item in items:
            selection.select(self.model().getIndexFromItem(item), QItemSelectionModel.Select)
        index = self.model().getIndexFromItem(items[0])
        selection.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        self.scrollTo(index)

    @staticmethod
    def _array_parent(item):
        if "element_index" not in item.raw:
            return None
        parent = item.parent
        if parent.raw.get("type") == "array_group":
            parent = parent.parent
        return parent if parent.raw.get("type") == "array" else None

    def _step_array_elements(self, array, positions, direction):
        first = positions[0] + min(direction, 0)
        stop = positions[-1] + max(direction, 0) + 1
        if first < 0 or stop > len(array.raw["obj"].values):
            return
        order = list(range(first, stop))
        for pos in positions if direction < 0 else reversed(positions):
            i = pos - first
            order[i], order[i + direction] = order[i + direction], order[i]
        self._apply_array_order(array, first, order, {pos + direction for pos in positions})

    def _move_array_items(self, items, target, after):
        array = self._array_parent(target)
        positions = [item.raw["element_index"] for item in items]
        target_index = target.raw["element_index"]
        first = min(positions[0], target_index)
        stop = max(positions[-1], target_index) + 1
        if first < 0 or stop > len(array.raw["obj"].values):
            return
        order = list(range(first, stop))
        moved = _insert_before(order, positions, target_index, after)
        if moved == order:
            return
        start = first + moved.index(positions[0])
        self._apply_array_order(array, first, moved, set(range(start, start + len(positions))))

    def _apply_array_order(self, array, first, order, selection):
        values = array.raw["obj"].values
        stop = first + len(order)
        values[first:stop] = [values[i] for i in order]
        for i in range(first, stop):
            value = values[i]
            if hasattr(value, "_container_index"):
                value._container_index = i
        context = self._find_embedded_context(array)
        if context and context != "userdata_array_needs_embedded":
            mark_parent_chain_modified(context)
        self.viewer.mark_modified()
        self._refresh_array_node(array)
        selected = []
        remaining = iter(sorted(selection))
        position = next(remaining, None)
        for node in array.children:
            if node.raw.get("type") == "array_group":
                lo, hi = node.raw["element_range"]
                if position is not None and lo <= position < hi:
                    self.expand(self.model().getIndexFromItem(node))
                    while position is not None and position < hi:
                        selected.append(node.child(position - lo))
                        position = next(remaining, None)
            elif node.raw["element_index"] in selection:
                selected.append(node)
        if selected:
            self._select_moved(selected)

    def startDrag(self, supported_actions):
        if not self.dragEnabled():
            return
        index = self.currentIndex()
        if not index.isValid():
            return
        item = index.internalPointer()
        if self._is_gameobject_node(item) or self._is_folder_node(item):
            self._drag_items = self._selected_scene_items(index)
        elif array := self._array_parent(item):
            nodes = [idx.internalPointer() for idx in self.selectedIndexes()]
            self._drag_items = sorted((node for node in nodes if self._array_parent(node) is array),
                                      key=lambda node: node.raw["element_index"])
        if not self._drag_items:
            return
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData("application/x-reasy-tree", b"move")
        drag.setMimeData(mime)
        try:
            drag.exec(Qt.MoveAction)
        finally:
            self._drag_items = []
            self._drop_mark.hide()

    def dragEnterEvent(self, event):
        if event.source() is self and self._drag_items:
            event.acceptProposedAction()
        else:
            event.ignore()

    def _drop_target(self, event):
        if event.source() is not self or not self._drag_items:
            return None
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        if not index.isValid():
            return None
        target = index.internalPointer()
        rect = self.visualRect(index)
        y = pos.y() - rect.top()
        first = self._drag_items[0]
        folders = self._is_folder_node(first)
        if folders or self._is_gameobject_node(first):
            if not set(self._drag_items).isdisjoint(_ancestors(target)):
                return None
            same_kind = self._is_folder_node(target) if folders else self._is_gameobject_node(target)
            if same_kind:
                if rect.height() // 4 <= y < rect.height() * 3 // 4:
                    return target, None, rect
            else:
                root = "Folders" if folders else "Game Objects"
                if target.data[0] == root and target.parent.data[0] == "Data Block":
                    return target, None, rect
                parent = target.parent if self._is_children_node(target) else target
                if self._is_folder_node(parent) or (not folders and self._is_gameobject_node(parent)):
                    return target, None, rect
                return None
        elif self._array_parent(target) is not self._array_parent(first):
            return None
        after = y >= rect.height() // 2
        rect.setTop(rect.bottom() - 2 if after else rect.top())
        rect.setHeight(3)
        return target, after, rect

    def dragMoveEvent(self, event):
        super().dragMoveEvent(event)
        drop = self._drop_target(event)
        if not drop:
            self._drop_mark.hide()
            event.ignore()
            return
        self._drop_mark.setGeometry(drop[2])
        self._drop_mark.raise_()
        self._drop_mark.show()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._drop_mark.hide()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._drop_mark.hide()
        drop = self._drop_target(event)
        if not drop:
            event.ignore()
            return
        target, after, _ = drop
        first = self._drag_items[0]
        if self._is_gameobject_node(first) or self._is_folder_node(first):
            if after is None:
                container, target = target, None
                if self._is_gameobject_node(container) or self._is_folder_node(container):
                    container = next((c for c in container.children if self._is_children_node(c)), container)
            else:
                container = target.parent
            order = _insert_before(self._siblings(container, first), self._drag_items, target, after)
            self._move_scene_items(self._drag_items, container, order)
        else:
            self._move_array_items(self._drag_items, target, after)
        event.acceptProposedAction()
