"""Persistent, shared colors for RSZ tree rows."""

import json
import posixpath
from functools import cache

from PySide6.QtCore import QObject, QIODevice, QSaveFile, Signal
from PySide6.QtGui import QColor

lazy from utils.app_paths import application_root


def _path(value):
    value = str(value or "").rstrip("\0").replace("\\", "/")
    return posixpath.normpath(value).casefold() if value else ""


def highlight_key(viewer, item):
    """Match a component and its field path without depending on the file's instance IDs."""
    scn = viewer.scn
    path = []
    while item.parent is not None:
        raw = item.raw
        if "component_name" in raw:
            owner = item.parent.parent.raw.get("gameobject")
            prefab = getattr(owner, "prefab_id", -1)
            name = raw["component_name"]
            if 0 <= prefab < len(scn.prefab_infos):
                source = _path(scn.get_prefab_string(scn.prefab_infos[prefab]))
                if source:
                    return ("prefab", source, name, *reversed(path))
            return ("component", name, *reversed(path))

        if "element_index" in raw:
            path.append(raw["element_index"])
        elif raw.get("type") == "array_group" and path:
            # Chunk rows are a display optimization, not part of a field's address.
            pass
        elif "field_name" in raw:
            path.append(raw["field_name"])
        elif guid := getattr(raw.get("gameobject"), "guid", None):
            path.append(guid.hex())
            break
        else:
            path.append(item.data[0])
        item = item.parent

    # Rows outside components are private to the source document.
    filename = scn.filepath or viewer.handler.filepath
    if filename:
        return ("file", _path(filename), *reversed(path))
    return None


class HighlightStore(QObject):
    changed = Signal()

    def __init__(self, path):
        super().__init__()
        self.path = path
        self.colors = {}
        self.load_error = None
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
            for record in records:
                key = tuple(record["path"])
                color = QColor(record["color"])
                if color.isValid():
                    self.colors[key] = color
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.load_error = str(exc)

    def toggle(self, key, color):
        if self.load_error:
            raise OSError(self.load_error)
        updated = self.colors.copy()
        if updated.pop(key, None) != color:
            updated[key] = color
        records = [{"path": list(path), "color": pen.name(QColor.HexArgb)}
                   for path, pen in updated.items()]
        data = json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8")
        output = QSaveFile(str(self.path))
        if (not output.open(QIODevice.WriteOnly) or output.write(data) != len(data)
                or not output.commit()):
            raise OSError(output.errorString())
        self.colors = updated
        self.changed.emit()


@cache
def highlight_store():
    return HighlightStore(application_root() / "highlights.json")
