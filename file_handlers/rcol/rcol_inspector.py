"""Navigation, relationships and atomic edits for the RCOL inspector."""
from dataclasses import replace
import uuid

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QWidget,
)

from .rcol_edits import RequestRows, request_slots
lazy from .rcol_file import RcolFile
lazy from .rcol_viewer import NavPayload
lazy from .rcol_scene import joint_map


class RcolInspector:
    _clipboard = None

    def _setup_pages(self, p):
        has_links = self.detail_form.rowCount() > self._link_start
        page = self._pages.currentIndex() if p == getattr(self, "_shown_payload", None) else 0
        self._shown_payload = p
        if page == 1 and not has_links or page == 2 and not self._id_rows:
            page = 0
        with QSignalBlocker(self._pages):
            self._pages.setTabVisible(1, has_links)
            self._pages.setTabVisible(2, bool(self._id_rows))
            self._pages.setCurrentIndex(page)
        self._pages.setVisible(has_links or bool(self._id_rows))
        self.path_label.setVisible(not self._is_re4_rcol() or p.kind not in ("group", "shape", "request_set"))
        self.detail_title.setToolTip(self.path_label.text())
        self._change_page(page)

    def _change_page(self, page):
        for index in range(self.detail_form.rowCount()):
            section = 2 if index in self._id_rows else 1 if index >= self._link_start else 0
            self.detail_form.setRowVisible(index, page == section)
        self._scroll.verticalScrollBar().setValue(0)

    def _setup_navigation_tools(self, layout):
        row = QHBoxLayout()
        self._search = QLineEdit()
        self._search.setPlaceholderText(self.tr("Search names, bones or IDs"))
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._filter_navigation)
        row.addWidget(self._search, 1)
        self._undo = []
        self._redo = []
        self._baseline = None
        self._undo_button = QPushButton(self.tr("Undo"))
        self._redo_button = QPushButton(self.tr("Redo"))
        for button, reverse in ((self._undo_button, True), (self._redo_button, False)):
            button.clicked.connect(lambda _, back=reverse: self._step_history(back))
            button.setEnabled(False)
            button.setVisible(self._is_re4_rcol())
            row.addWidget(button)
        layout.addLayout(row)

    def _filter_navigation(self):
        query = self._search.text().strip().casefold()
        def visit(item, matched=False):
            p = item.data(0, self.NODE_ROLE)
            text = item.text(0)
            if p.kind == "shape":
                info = self._get_shape(p).info
                text += " " + self._shown_name(info.primary_joint_name_str) + " " + self._shown_name(info.secondary_joint_name_str)
            elif p.kind == "request_set":
                text += f" {self.rcol.request_sets[p.request_index].info.field0}"
            matched = matched or query in text.casefold()
            visible = matched
            for i in range(item.childCount()):
                visible |= visit(item.child(i), matched)
            item.setHidden(not visible)
            if query and visible:
                item.setExpanded(True)
            return visible

        tree = self.nav_tabs.currentWidget()
        if tree and tree.topLevelItemCount():
            visit(tree.topLevelItem(0))

    def _jump(self, payload):
        self._search.clear()
        self._select_and_render(payload)
        tree = self.nav_tabs.currentWidget()
        tree.scrollToItem(tree.currentItem())
        self._remember_selection(payload)

    def _remember_selection(self, payload):
        if self._baseline and not getattr(self, "_restoring", False):
            self._baseline = self._baseline[0], payload

    def _open_rsz(self, instance):
        viewer = self._embedded_headless_viewer
        if not viewer:
            return
        self._preview_dock.show()
        self._preview_tabs.setCurrentIndex(1)
        tree = viewer.tree
        parent, _ = viewer._find_model_item_by_prefix("Data Block")
        if parent is not None:
            tree.expand(parent)
            model = tree.model()
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                raw = index.internalPointer().raw
                if isinstance(raw, dict) and raw.get("instance_id") == instance:
                    tree.setCurrentIndex(index)
                    tree.expand(index)
                    tree.scrollTo(index)
                    return
        QMessageBox.information(self, "RSZ", self.tr("No editable fields for this instance."))

    def _read_snapshot(self, data):
        result = RcolFile()
        result.type_registry = self._resolve_type_registry()
        if not result.read(data, file_version=25, file_path=self.handler.filepath):
            raise ValueError(self.tr("Cannot reopen the edited RCOL."))
        return result

    def _checkpoint(self):
        if not hasattr(self, "_undo") or not self._is_re4_rcol() or not self.rcol.rsz:
            return
        try:
            data = self.rcol.write(file_version=25)
        except Exception:
            # Never roll an unserializable intermediate edit back to stale data.
            self._baseline = None
            self._undo.clear()
            self._redo.clear()
        else:
            if self._baseline and data != self._baseline[0]:
                self._undo.append(self._baseline)
                del self._undo[:-24]
                self._redo.clear()
            self._baseline = data, self._current_payload()
        self._undo_button.setEnabled(bool(self._undo))
        self._redo_button.setEnabled(bool(self._redo))

    def _reload_inspector(self, model, payload):
        self.handler.rcol = model
        with QSignalBlocker(self._search):
            self._search.clear()
        if not self._is_payload_valid(payload):
            payload = NavPayload("groups")
        self._restoring = True
        try:
            self._rebuild_navigation(payload)
        finally:
            self._restoring = False
        self._mark_modified()

    def _step_history(self, back):
        self._checkpoint()
        source, target = (self._undo, self._redo) if back else (self._redo, self._undo)
        if not source:
            return
        data, payload = source[-1]
        try:
            model = self._read_snapshot(data)
        except Exception as exc:
            QMessageBox.warning(self, "RCOL", self.tr("Edit cancelled: {}").format(exc))
            return
        target.append(self._baseline)
        self._baseline = source.pop()
        self._reload_inspector(model, payload)

    def _edit_rows(self, edit):
        self._checkpoint()
        if not self._baseline:
            QMessageBox.warning(self, "RCOL", self.tr("Cannot save the current state."))
            return
        before, selected = self._baseline
        try:
            restore = self._read_snapshot(before)
        except Exception as exc:
            QMessageBox.warning(self, "RCOL", self.tr("Edit cancelled: {}").format(exc))
            return
        try:
            rows = RequestRows(self)
            payload = edit(rows)
            rows.finish()
            model = self._read_snapshot(self.rcol.write(file_version=25))
            if model.rsz.object_table != self.rcol.rsz.object_table:
                raise ValueError(self.tr("The RSZ table changed on reload."))
        except Exception as exc:
            self.handler.rcol = restore
            self._rebuild_navigation(selected)
            QMessageBox.warning(self, "RCOL", self.tr("Edit cancelled: {}").format(exc))
            return
        self._reload_inspector(model, payload)

    def _confirm(self, text):
        return QMessageBox.question(self, "RCOL", text, QMessageBox.Yes | QMessageBox.Cancel,
                                    QMessageBox.Cancel) == QMessageBox.Yes

    def _copy_node(self, payload):
        self._checkpoint()
        if self._baseline:
            RcolInspector._clipboard = (self._resolve_type_registry(), self._baseline[0], payload)

    def _paste_node(self, payload, *, overwrite=False, duplicate=False, reuse=False):
        if duplicate:
            source, copied = self.rcol, payload
        else:
            registry, data, copied = self._clipboard
            if registry is not self._resolve_type_registry():
                return
            source = self._read_snapshot(data)
        if overwrite:
            if copied.kind == "request_set":
                note = self.tr("Replace this request and its UserData? Its ID is kept. A separate group will be added.")
            elif copied.kind == "group":
                note = self.tr("Replace this group for every linked request? Keep UserData by position, fill new slots and discard excess slots.")
            else:
                note = self.tr("Replace this shape for every linked request? Keep its GUID and UserData.")
            if not self._confirm(note):
                return

        def edit(rows):
            if copied.kind == "request_set":
                idx = rows.paste_request(source, copied.request_index, reuse=reuse,
                                         replace=payload.request_index if overwrite else None)
                return NavPayload("request_set", request_index=idx)
            group = source.groups[copied.group_index]
            if copied.kind == "group":
                idx = rows.paste_group(group, payload.group_index if overwrite else None)
                return NavPayload("group", group_index=idx)
            shape = (group.extra_shapes if copied.mirror else group.shapes)[copied.shape_index]
            idx = rows.paste_shape(payload, shape, replace=overwrite, clone_slots=duplicate)
            return NavPayload("shape", group_index=payload.group_index, shape_index=idx, mirror=payload.mirror)
        self._edit_rows(edit)

    def _move_shape(self, p, delta):
        def edit(rows):
            rows.move_shape(p, delta)
            return replace(p, shape_index=p.shape_index + delta)
        self._edit_rows(edit)

    def _node_menu(self, p):
        menu = QMenu(self)
        if not self._is_re4_rcol() or not self.rcol.rsz:
            return menu
        if p.kind == "shape":
            if p.shape_index:
                menu.addAction(self.tr("Move shape up"), lambda: self._move_shape(p, -1))
            if p.shape_index + 1 < len(self._shape_list(p.group_index, p.mirror)):
                menu.addAction(self.tr("Move shape down"), lambda: self._move_shape(p, 1))
            menu.addSeparator()
            caption = self.tr("Duplicate with UserData") if not p.mirror else self.tr("Duplicate shape")
            menu.addAction(caption, lambda: self._paste_node(p, duplicate=True))
        elif p.kind == "group":
            menu.addAction(self.tr("Duplicate group without requests"), lambda: self._paste_node(p, duplicate=True))
        elif p.kind == "request_set":
            menu.addAction(self.tr("Duplicate with separate group"), lambda: self._paste_node(p, duplicate=True))
            menu.addAction(self.tr("Duplicate using shared group"), lambda: self._paste_node(p, duplicate=True, reuse=True))
            menu.addAction(self.tr("Change linked group…"), lambda: self._rebind(p))
        if p.kind in ("shape", "group", "request_set"):
            menu.addAction(self.tr("Copy"), lambda: self._copy_node(p))
        if self._clipboard and self._clipboard[0] is self._resolve_type_registry():
            copied = self._clipboard[2]
            if copied.kind == "shape" and p.kind in ("shape", "group_shapes") and copied.mirror == p.mirror:
                menu.addAction(self.tr("Paste new shape with default slots"), lambda: self._paste_node(p))
            elif copied.kind in ("group", "request_set") and p.kind in (copied.kind, copied.kind + "s"):
                menu.addAction(self.tr("Paste as new"), lambda: self._paste_node(p))
            if copied.kind == p.kind and copied.mirror == p.mirror:
                menu.addAction(self.tr("Paste and replace…"), lambda: self._paste_node(p, overwrite=True))
        return menu

    def _show_actions(self, tree=None, pos=None):
        if tree is not None:
            item = tree.itemAt(pos)
            if not item:
                return
            tree.setCurrentItem(item)
            anchor = tree.viewport().mapToGlobal(pos)
        else:
            anchor = self._actions.mapToGlobal(self._actions.rect().bottomLeft())
        p = self._current_payload()
        if p:
            menu = self._node_menu(p)
            if not menu.isEmpty():
                menu.exec(anchor)
            menu.deleteLater()

    def _rebind(self, p):
        rs = self.rcol.request_sets[p.request_index]
        group = self._prompt_request_set_group_index()
        if group is None or group == rs.info.group_index:
            return
        prompt = self.tr("Change group [{old}] → [{new}]? Shapes: {a} → {b}. Keep UserData by position, fill new slots and discard excess slots.")
        if not self._confirm(prompt.format(old=rs.info.group_index, new=group, a=len(rs.group.shapes),
                                           b=len(self.rcol.groups[group].shapes))):
            return
        def edit(rows):
            rows.rebind(p.request_index, group)
            return p
        self._edit_rows(edit)

    def _replace_userdata(self, request, slot, current):
        rs = self.rcol.request_sets[request]
        new = self._prompt_shape_userdata_type([rs]) if slot else self._prompt_request_set_type()
        if not new or current == new:
            return
        prompt = self.tr("Request [{index}] · {name}\n{old} → {new}\nThis resets the fields of this instance only.")
        if not self._confirm(prompt.format(index=request, name=self._shown_name(rs.info.name), old=current, new=new)):
            return
        payload = self._current_payload()
        def edit(rows):
            rows.replace_type(request, slot, new)
            return payload
        self._edit_rows(edit)

    def _links(self, p):
        group = self._group_index(p)
        if group is None:
            self._scope.hide()
            return
        requests = [(i, rs) for i, rs in enumerate(self.rcol.request_sets) if rs.info.group_index == group]
        name = self._shown_name(self.rcol.groups[group].info.name)
        self._scope.show()
        if p.kind == "request_set":
            self._scope.setText(self.tr("Request ID {id} · Group [{g}] {name} · {count} linked requests").format(
                id=self.rcol.request_sets[p.request_index].info.field0, g=group, name=name, count=len(requests)))
        else:
            self._scope.setText(self.tr("Group [{g}] {name} · Geometry affects {count} requests").format(
                g=group, name=name, count=len(requests)))
        if not self._is_re4_rcol() or not self.rcol.rsz:
            return
        if p.kind == "request_set":
            i = p.request_index
            rs = self.rcol.request_sets[i]
            self._action_button(self.tr("Open group [{g}] {name}").format(g=group, name=name),
                                lambda: self._jump(NavPayload("group", group_index=group)))
            slots = request_slots(self.rcol, rs)
            self._slot_row(self.tr("Request UserData"), i, 0, slots[0])
            for j, shape in enumerate(rs.group.shapes):
                label = f"[{j}] {self._shown_name(shape.info.name)}"
                self._slot_row(label, i, j+1, slots[j+1], NavPayload("shape", group, j))
        elif p.kind in ("shape", "group") and not p.mirror:
            if requests:
                self.detail_form.addRow(QLabel(self.tr("Request set  ·  Open instance in RSZ  ·  Replace type")))
            for i, rs in requests:
                label = f"[{i}] {self._shown_name(rs.info.name)}"
                dest = NavPayload("request_set", request_index=i)
                slot = p.shape_index + 1 if p.kind == "shape" else 0
                self._slot_row(label, i, slot, request_slots(self.rcol, rs)[slot], dest)

    def _slot_row(self, label, request, slot, instance, dest=None):
        host = QWidget()
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        if dest:
            link = QPushButton(label)
            link.setToolTip(self.tr("Go to linked item"))
            link.clicked.connect(lambda: self._jump(dest))
            row.addWidget(link, 2)
        else:
            row.addWidget(QLabel(label), 2)
        name = self._resolve_instance_type_name(instance) if instance else self.tr("(none)")
        button = QPushButton(f"{name.rsplit('.', 1)[-1]}  ·  #{instance}")
        button.setToolTip(self.tr("Open in RSZ") + "\n" + name)
        button.setEnabled(bool(instance))
        button.clicked.connect(lambda: self._open_rsz(instance))
        row.addWidget(button, 3)
        change = QPushButton(self.tr("Change type…"))
        change.clicked.connect(lambda: self._replace_userdata(request, slot, name))
        row.addWidget(change)
        self.detail_form.addRow(host)

    def _group_index(self, p):
        if p and p.kind == "request_set":
            return self.rcol.request_sets[p.request_index].info.group_index
        return p.group_index if p else None

    def _joint_edit(self, title, name, on_commit):
        names = sorted(k for k in joint_map(self._active_attachments()) if isinstance(k, str))
        if not names:
            self._name_edit(title, name, on_commit)
            return
        combo = QComboBox()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.NoInsert)
        combo.addItems(["", *names])
        combo.completer().setFilterMode(Qt.MatchContains)
        combo.setCurrentText(self._shown_name(name))
        combo.setToolTip(self.tr("Choose a bone or enter its name"))
        applied = False

        def apply():
            nonlocal applied
            text = combo.currentText()
            if not applied and text != self._shown_name(name):
                applied = True
                on_commit(text)

        combo.activated.connect(lambda _: apply())
        combo.lineEdit().editingFinished.connect(apply)
        self.detail_form.addRow(title, combo)
        self._hash_edit(title, name, on_commit)

    def _advanced(self, p, info):
        if not self._is_re4_rcol():
            return
        def open_dialog():
            dialog = QDialog(self)
            dialog.setWindowTitle(self.tr("Advanced properties"))
            form = QFormLayout(dialog)
            fields = {}
            def add(title, key, kind):
                original = getattr(info, key)
                if kind == "guid":
                    value = self._format_guid(original)
                elif kind == "bits":
                    value = f"0x{original:08X}"
                else:
                    value = str(original)
                field = QLineEdit(value)
                field.setMinimumWidth(320)
                form.addRow(title, field)
                fields[key] = (kind, field)
            if p.kind == "request_set":
                add(self.tr("Request ID"), "field0", "uint")
                add(self.tr("Status"), "status", "int")
            else:
                add("GUID", "guid", "guid")
                if p.kind == "shape":
                    add(self.tr("Layer index"), "layer_index", "int")
                    add(self.tr("Attribute"), "attribute", "int")
                    add("Skip ID Bits", "skip_id_bits", "bits")
                    add("Ignore Tag Bits", "ignore_tag_bits", "bits")
                else:
                    add("Layer GUID", "layer_guid", "guid")
                    masks = QPlainTextEdit()
                    masks.setPlainText("\n".join(self._format_guid(g) for g in info.mask_guids or []))
                    form.addRow(self.tr("Mask GUIDs · one per line"), masks)
            buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)
            while dialog.exec() == QDialog.Accepted:
                values = {}
                try:
                    for key, (kind, field) in fields.items():
                        text = field.text().strip()
                        if kind == "guid":
                            values[key] = uuid.UUID(text).bytes_le
                            continue
                        value = int(text, 16 if text.lower().startswith("0x") else 10)
                        lower = -(2**31) if kind == "int" else 0
                        if not lower <= value < lower + 2**32:
                            raise ValueError(key)
                        if key == "field0" and value != info.field0 and any(rs.info.field0 == value for rs in self.rcol.request_sets):
                            raise ValueError(self.tr("Request ID already exists."))
                        values[key] = value
                    if p.kind == "group":
                        values["mask_guids"] = [uuid.UUID(s.strip()).bytes_le for s in masks.toPlainText().splitlines() if s.strip()]
                except ValueError as exc:
                    QMessageBox.warning(self, "RCOL", self.tr("Invalid value: {}").format(exc))
                    continue
                for key, value in values.items():
                    setattr(info, key, value)
                self._refresh_inplace(p, update_tree_label=True)
                break
            dialog.deleteLater()
        self._action_button(self.tr("Advanced properties…"), open_dialog)
