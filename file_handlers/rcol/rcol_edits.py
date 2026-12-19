"""RE4 RCOL v25. Treat a request root and its per-shape slots as a unit."""
from copy import deepcopy
from uuid import uuid4

from file_handlers.rsz.rsz_instance_operations import RszInstanceOperations
from file_handlers.rsz.utils.rsz_field_utils import iter_field_references

DEFAULT_COLLIDER_USERDATA = "via.physics.RequestSetColliderUserData"


def _reachable(rsz, roots):
    seen = set()
    pending = list(roots)
    while pending:
        index = pending.pop()
        if not index or index in seen:
            continue
        if not 0 < index < len(rsz.instance_infos):
            raise ValueError(f"Invalid RSZ instance {index}")
        seen.add(index)
        pending.extend(ref.value for ref in iter_field_references(rsz.parsed_elements.get(index, {})) if ref.value)
    return seen


def _clone_instances(source, target, roots):
    """Clone the full nested graph, preserving references shared within the copy."""
    if source.rsz_userdata_infos:
        raise ValueError("External RSZ UserData")
    ordered = sorted(_reachable(source, roots))
    mapping = {old: len(target.instance_infos) + i for i, old in enumerate(ordered)}
    fields = deepcopy({old: source.parsed_elements[old] for old in ordered})
    for old in ordered:
        info = source.instance_infos[old]
        if not target.type_registry.get_type_info(info.type_id):
            raise ValueError(f"Unknown RSZ type 0x{info.type_id:08X}")
        target.instance_infos.append(deepcopy(info))
    target.parsed_elements.update(RszInstanceOperations.remap_instance_fields(fields, mapping))
    return [mapping.get(root, 0) for root in roots]


def _compact(rsz, removed):
    if not removed:
        return
    kept = [i for i in range(len(rsz.instance_infos)) if i not in removed]
    mapping = {old: new for new, old in enumerate(kept)}
    rsz.instance_infos = [rsz.instance_infos[i] for i in kept]
    rsz.parsed_elements = RszInstanceOperations.remap_instance_fields(rsz.parsed_elements, mapping, removed)
    rsz.object_table = [mapping[i] for i in rsz.object_table]


def _copy_group(source):
    group = deepcopy(source)
    group.info.guid = uuid4().bytes_le
    for shape in group.shapes + (group.extra_shapes or []):
        shape.info.guid = uuid4().bytes_le
    return group


def request_slots(rcol, request):
    info = request.info
    table = rcol.rsz.object_table
    count = len(rcol.groups[info.group_index].shapes)
    start = info.group_userdata_index_start
    if not 0 <= info.request_set_userdata_index < len(table) or (count and not 0 <= start <= len(table) - count):
        raise ValueError(f"Invalid RSZ range for request {info.field0}")
    return [table[info.request_set_userdata_index], *table[start:start + count]]


class RequestRows:
    """Used inside a viewer transaction. Reparse on commit to refresh RSZ caches."""

    def __init__(self, viewer):
        self.viewer = viewer
        self.file = viewer.rcol
        self.rsz = self.file.rsz
        if not viewer._is_re4_rcol() or not self.rsz or self.rsz.rsz_userdata_infos:
            raise ValueError("Expected RE4 RCOL v25 with internal RSZ instances")
        self.file.setup_references(25)
        self.rows = [request_slots(self.file, rs) for rs in self.file.request_sets]
        claimed = set()
        for rs, row in zip(self.file.request_sets, self.rows):
            claimed.add(rs.info.request_set_userdata_index)
            start = rs.info.group_userdata_index_start
            claimed.update(range(start, start + len(row) - 1))
        self.unassigned = [v for i, v in enumerate(self.rsz.object_table) if i not in claimed]
        self.original = _reachable(self.rsz, self.rsz.object_table)

    def _new(self, name=DEFAULT_COLLIDER_USERDATA):
        index = self.viewer._create_instance_from_type_name(name)
        if index <= 0:
            raise ValueError(name)
        return index

    def _linked(self, group):
        for rs, row in zip(self.file.request_sets, self.rows, strict=True):
            if rs.info.group_index == group:
                yield row

    def _resize(self, row, size):
        del row[1 + size:]
        while len(row) < 1 + size:
            row.append(self._new())

    def replace_type(self, request, slot, name):
        self.rows[request][slot] = self._new(name)

    def rebind(self, request, group):
        self._resize(self.rows[request], len(self.file.groups[group].shapes))
        self.file.request_sets[request].info.group_index = group

    def delete_request(self, request):
        del self.rows[request]
        del self.file.request_sets[request]

    def paste_request(self, source, index, *, reuse=False, replace=None):
        original = source.request_sets[index]
        slots = _clone_instances(source.rsz, self.rsz, request_slots(source, original))
        group = original.info.group_index
        if not reuse:
            self.file.groups.append(_copy_group(source.groups[group]))
            group = len(self.file.groups) - 1
        if replace is None:
            self.viewer._append_request_set(group, 0, 0, slots[0])
            replace = len(self.rows)
            self.rows.append(slots)
        else:
            self.rows[replace] = slots
        target = self.file.request_sets[replace]
        persistent_id = target.info.field0
        target.info = deepcopy(original.info)
        target.info.field0 = persistent_id
        target.info.group_index = group
        return replace

    def paste_group(self, source, replace=None):
        group = _copy_group(source)
        if replace is None:
            self.file.groups.append(group)
            return len(self.file.groups) - 1
        group.info.guid = self.file.groups[replace].info.guid
        self.file.groups[replace] = group
        for row in self._linked(replace):
            self._resize(row, len(group.shapes))
        return replace

    def move_shape(self, payload, delta):
        group, index = payload.group_index, payload.shape_index
        shapes = self.viewer._shape_list(group, payload.mirror)
        dest = index + delta
        if not 0 <= dest < len(shapes):
            raise IndexError(dest)
        shapes.insert(dest, shapes.pop(index))
        if not payload.mirror:
            for row in self._linked(group):
                row.insert(dest + 1, row.pop(index + 1))

    def paste_shape(self, payload, source, *, replace=False, clone_slots=False):
        group, index = payload.group_index, payload.shape_index
        shapes = self.viewer._shape_list(group, payload.mirror)
        shape = deepcopy(source)
        if replace:
            shape.info.guid = shapes[index].info.guid
            shapes[index] = shape
            return index
        shape.info.guid = uuid4().bytes_le
        dest = index + 1 if index is not None else len(shapes)
        shapes.insert(dest, shape)
        if not payload.mirror:
            for row in self._linked(group):
                copied = _clone_instances(self.rsz, self.rsz, [row[index + 1]])[0] if clone_slots else self._new()
                row.insert(dest + 1, copied)
        return dest

    def finish(self):
        table = []
        for i, (rs, row) in enumerate(zip(self.file.request_sets, self.rows, strict=True)):
            if len(row) != len(self.file.groups[rs.info.group_index].shapes) + 1:
                raise ValueError(f"Request {i}: shape count mismatch")
            rs.info.request_set_index = rs.info.id = i
            rs.info.request_set_userdata_index = len(table)
            rs.info.group_userdata_index_start = len(table) + 1
            table.extend(row)
        self.rsz.object_table = table + self.unassigned
        # Remove only detached graphs. Shared children and unrelated data survive.
        retained = set(range(1, len(self.rsz.instance_infos))) - self.original
        live = _reachable(self.rsz, retained.union(self.rsz.object_table))
        _compact(self.rsz, self.original - live)
        self.file.setup_references(25)
