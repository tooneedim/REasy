"""Collision editing using the existing scene viewport's axis and plane handles."""
from copy import deepcopy
import re

import numpy as np
from PySide6.QtCore import Qt, QSignalBlocker

from .rcol_scene import joint_map, joint_matrices, point, shape_mesh
from .shape_types import AABB, OBB, Capsule, Sphere
lazy from .rcol_viewer import NavPayload


class ShapeTool:
    def __init__(self, viewer):
        self.viewer = viewer
        self.view = viewer._scene_preview
        self.combo = viewer._edit_mode
        self.payload = self.shape = self.original = None
        self.mode = None

    def select(self, payload, attachments):
        if self.original is not None:
            return
        self.payload = payload
        self.shape = self.viewer._get_shape(payload) if payload and payload.kind == "shape" else None
        self.joints = joint_map(attachments)
        self.data = self.shape.shape if self.shape else None
        tr = self.viewer.tr
        modes = [(tr("View only"), None)]
        if isinstance(self.data, (Sphere, Capsule, AABB, OBB)):
            self.first, self.second = joint_matrices(self.shape, self.joints)
            if abs(np.linalg.det(self.first)) > 1e-9 and abs(np.linalg.det(self.second)) > 1e-9:
                modes.append((tr("Move shape"), "move"))
                if isinstance(self.data, Capsule):
                    modes.extend([(tr("Move start"), "start"), (tr("Move end"), "end")])
                if isinstance(self.data, (Sphere, Capsule)):
                    modes.append((tr("Adjust radius"), "radius"))
                else:
                    modes.append((tr("Resize box"), "size"))
                    if isinstance(self.data, OBB):
                        modes.append((tr("Rotate box"), "rotate"))
        with QSignalBlocker(self.combo):
            self.combo.clear()
            for label, key in modes:
                self.combo.addItem(label, key)
            self.combo.setCurrentIndex(next((i for i, (_, key) in enumerate(modes) if key == self.mode), 0))
            self.combo.setEnabled(len(modes) > 1)
        self.mode_changed()

    def mode_changed(self):
        self.mode = self.combo.currentData()
        self.viewer._handle_help.setVisible(bool(self.mode))
        self.view.set_gizmo_mode({"radius": "scale", "size": "scale", "rotate": "rotation"}.get(self.mode, "position"))
        self.view.edit_tool_changed()

    def pick(self, key):
        match = re.fullmatch(r"g(\d+):([rm]):(\d+)", key)
        if match:
            p = NavPayload("shape", int(match[1]), int(match[3]), mirror=match[2] == "m")
            if self.viewer._is_payload_valid(p):
                self.viewer._jump(p)

    def press(self, event, pos):
        key, _ = self.view.pick_at(pos)
        self.pick(key)
        return True

    def move(self, event, pos):
        return False

    release = move

    def wheel(self, event):
        return False

    def takes_key(self, event):
        return event.key() == Qt.Key_Escape and self.original is not None

    def key_press(self, event):
        if self.takes_key(event):
            self.view._finish_gizmo_drag(commit=False)
            return True
        return False

    def leave(self):
        pass

    def marks(self):
        return ()

    def gizmo(self):
        if not self.mode:
            return None
        data = self.data
        if isinstance(data, Capsule):
            a = point(self.first, data.start)
            b = point(self.second, data.end)
            center = {"start": a, "end": b}.get(self.mode, (a + b) * 0.5)
        elif isinstance(data, Sphere):
            center = point(self.first, data.center)
        else:
            if isinstance(data, OBB):
                axes = np.asarray(data.matrix)[:3, :3] @ self.first[:3, :3].T
                center = point(self.first, data.matrix[3][:3])
                extent = np.asarray(data.extent)
            else:
                low, high = np.array(data.min), np.array(data.max)
                axes = self.first[:3, :3].T
                center = point(self.first, (low + high) / 2)
                extent = (high - low) / 2
            lengths = np.linalg.norm(axes, axis=1)
            if np.any(lengths < 1e-8):
                return None
            return center, max(float(np.max(extent)), 0.05), axes / lengths[:, None]
        return center, max(data.radius, 0.05)

    def gizmo_begin(self):
        self.original = deepcopy(self.data)
        self.inverse = np.linalg.inv(self.first)
        self.other_inverse = np.linalg.inv(self.second)
        self.axes = self.view._gizmo_axes.copy()

    def gizmo_drag(self, matrix):
        source, data = self.original, self.data
        delta = matrix[:3, 3]
        local = self.inverse[:3, :3] @ delta
        if self.mode == "radius":
            scale = np.linalg.norm(matrix[:3, :3], axis=0)
            factor = float(scale[np.argmax(abs(scale - 1))])
            data.radius = max(0., source.radius + (factor - 1) * max(source.radius, 0.05))
        elif isinstance(data, Capsule):
            if self.mode != "end":
                data.start = (source.start + local).tolist()
            if self.mode != "start":
                data.end = (source.end + self.other_inverse[:3, :3] @ delta).tolist()
        elif isinstance(data, Sphere):
            data.center = (source.center + local).tolist()
        elif self.mode == "size":
            scale = np.linalg.norm(matrix[:3, :3] @ self.axes.T, axis=0)
            if isinstance(data, OBB):
                extent = np.array(source.extent)
            else:
                extent = (np.array(source.max) - source.min) / 2
            resized = np.maximum(0., extent + np.maximum(extent, 0.05) * (scale - 1))
            if isinstance(data, OBB):
                data.extent = resized.tolist()
            else:
                data.min = (source.min + extent - resized).tolist()
                data.max = (source.max - extent + resized).tolist()
        elif isinstance(data, OBB):
            data.matrix = (self.inverse @ matrix @ self.first @ np.array(source.matrix).T).T.tolist()
        else:
            data.min = (source.min + local).tolist()
            data.max = (source.max + local).tolist()
        self._preview()

    def _preview(self):
        data = self.data
        if isinstance(data, Sphere):
            values = [*data.center, data.radius]
        elif isinstance(data, Capsule):
            values = [*data.start, *data.end, data.radius]
        elif isinstance(data, OBB):
            values = [*data.extent, *np.ravel(data.matrix)]
        else:
            values = [*data.min, *data.max]
        for spin, value in zip(self.viewer._geometry_spins, values):
            with QSignalBlocker(spin):
                spin.setValue(float(value))
        p = self.payload
        vertices, _ = shape_mesh(self.shape, self.joints)
        key = self.viewer._preview_key_for_shape(p.group_index, p.shape_index, p.mirror)
        try:
            self.view.update_mesh_geometry(key, vertices, recompute_bounds=False)
        except ValueError:
            # A zero-length capsule switches topology to a sphere.
            self.viewer._refresh_scene_preview(p)

    def gizmo_end(self, commit):
        if self.original is None:
            return
        if commit:
            self.viewer._mark_modified()
        else:
            vars(self.data).update(vars(self.original))
            self._preview()
        self.original = None
        self.viewer._refresh_scene_preview(self.payload)
