"""Plain-value readings of Blender scene data, shared by recording and replay.

Nothing here imports bpy. Every function takes Blender objects (or stand-ins
with the same attributes), so the add-on that records a session and the replay
that rebuilds it use the same code for the mesh digest, the scene digest, the
modifier stack and the Edit Mode selection. The pure functions (digests of
plain arrays, selection ranges, scene digests) also run without Blender, which
is how the validator re-checks geometry files.
"""
from __future__ import annotations

import hashlib
import json
import math
import struct
import sys
from array import array
from collections import Counter

from .redact import safe_params

SELECT_MODES = ("VERT", "EDGE", "FACE")
MAX_MATERIAL_SLOTS = 32
MAX_MODIFIERS = 32
MAX_SELECTION_RANGES = 4096
MAX_SELECTED_NAMES = 256
GEOMETRY_KIND = "geometry"
GEOMETRY_KEYS = ("vertices", "edges", "corners", "face_starts", "face_sizes")
# Modifier properties that say nothing about the result, or differ between runs.
_MODIFIER_SKIP = frozenset({"rna_type", "name", "type", "persistent_uid", "is_active", "show_expanded",
                            "is_override_data", "execution_time", "use_pin_to_last"})
_SKIP = object()


# ------------------------------------------------------------ small readers

def vec(values, digits=6):
    return [round(float(v), digits) for v in values]


def rotation(obj):
    """(rotation_mode, values) in the form FORMAT.md describes."""
    mode = obj.rotation_mode
    if mode == "QUATERNION":
        return mode, vec(obj.rotation_quaternion)
    if mode == "AXIS_ANGLE":
        return mode, vec(obj.rotation_axis_angle)
    return mode, vec(obj.rotation_euler)


def materials(obj):
    names = []
    for slot in list(getattr(obj, "material_slots", ()))[:MAX_MATERIAL_SLOTS]:
        material = getattr(slot, "material", None)
        names.append(material.name if material is not None else None)
    return names


def int_array(collection, attr, width):
    """Integer attribute of every item, flattened (foreach_get when available, else item by item)."""
    count = len(collection)
    values = array("i", bytes(4 * width * count))
    try:
        collection.foreach_get(attr, values)
        return values
    except (AttributeError, TypeError, RuntimeError):
        pass
    flat = []
    for item in collection:
        value = getattr(item, attr, item)
        if width == 1:
            flat.append(int(value))
        else:
            flat.extend(int(v) for v in value)
    return array("i", flat)


def _little_endian(values):
    if sys.byteorder != "little":
        values = array(values.typecode, values)
        values.byteswap()
    return values.tobytes()


# ------------------------------------------------------------- mesh digest

def mesh_arrays(mesh):
    """(coordinates, edges, corners, face starts, face sizes) in Blender's order.

    Coordinates are float32 x, y, z per vertex; the others are int32.
    """
    count = len(mesh.vertices)
    coords = array("f", bytes(4 * 3 * count))
    mesh.vertices.foreach_get("co", coords)
    corners = array("i", bytes(4 * len(mesh.loops)))
    mesh.loops.foreach_get("vertex_index", corners)
    edges = int_array(mesh.edges, "vertices", 2)
    starts = int_array(mesh.polygons, "loop_start", 1)
    sizes = int_array(mesh.polygons, "loop_total", 1)
    return coords, edges, corners, starts, sizes


def digest_arrays(coords, edges, corners, starts, sizes):
    """The mesh digest of FORMAT.md from plain arrays (16 hex characters).

    BLAKE2b (8 bytes) over four sections, each preceded by its item count as a
    little-endian unsigned 32-bit integer: vertex coordinates (float32), edge
    end points (int32 pairs), face corner vertex indices (int32) and each
    face's first corner and corner count (int32 pairs).
    """
    coords = coords if isinstance(coords, array) and coords.typecode == "f" else array("f", coords)
    edges = edges if isinstance(edges, array) and edges.typecode == "i" else array("i", edges)
    corners = corners if isinstance(corners, array) and corners.typecode == "i" else array("i", corners)
    faces = array("i", [v for pair in zip(starts, sizes) for v in pair])
    digest = hashlib.blake2b(digest_size=8)
    for count, values in ((len(coords) // 3, coords), (len(edges) // 2, edges), (len(corners), corners),
                          (len(faces) // 2, faces)):
        digest.update(struct.pack("<I", count))
        digest.update(_little_endian(values))
    return digest.hexdigest()


def mesh_digest(mesh, vertex_count, cap):
    """Fingerprint of vertex positions and the whole topology; None above the vertex cap."""
    if vertex_count > cap:
        return None
    return digest_arrays(*mesh_arrays(mesh))


# ---------------------------------------------------------- geometry files

def geometry_payload(mesh, cap):
    """(digest, {vertices, edges, corners, face_starts, face_sizes}) for a mesh, or None above the cap.

    Coordinates are written as the exact float32 values, so a mesh rebuilt
    from them has the same digest.
    """
    if len(mesh.vertices) > cap:
        return None
    coords, edges, corners, starts, sizes = mesh_arrays(mesh)
    digest = digest_arrays(coords, edges, corners, starts, sizes)
    return digest, {
        "vertices": [float(v) for v in coords],
        "edges": list(edges),
        "corners": list(corners),
        "face_starts": list(starts),
        "face_sizes": list(sizes),
    }


def geometry_problem(document):
    """Why a geometry document is malformed, or None when its arrays are consistent."""
    if not isinstance(document, dict):
        return "not a JSON object"
    for key in GEOMETRY_KEYS:
        values = document.get(key)
        if not isinstance(values, list):
            return "%s is not a list" % key
    coords = document["vertices"]
    if len(coords) % 3 or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                  and math.isfinite(v) and abs(v) <= 1e30 for v in coords):
        return "vertices must be finite native-range numbers, three per vertex"
    vertex_count = len(coords) // 3
    for key in ("edges", "corners", "face_starts", "face_sizes"):
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in document[key]):
            return "%s must hold whole numbers from 0" % key
    edges, corners = document["edges"], document["corners"]
    if len(edges) % 2 or any(v >= vertex_count for v in edges):
        return "edges must be pairs of vertex indices"
    if any(v >= vertex_count for v in corners):
        return "corners must be vertex indices"
    starts, sizes = document["face_starts"], document["face_sizes"]
    if len(starts) != len(sizes):
        return "face_starts and face_sizes differ in length"
    edge_set = set()
    for i in range(0, len(edges), 2):
        a, b = edges[i], edges[i + 1]
        if a == b:
            return "an edge must join two different vertices"
        pair = (a, b) if a < b else (b, a)
        if pair in edge_set:
            return "duplicate edge in geometry"
        edge_set.add(pair)
    expected = 0
    seen_faces = set()
    for start, size in zip(starts, sizes):
        if start != expected or size < 1:
            return "faces must cover the corners in order"
        if size < 3:
            return "a face needs at least three corners"
        loop = corners[start:start + size]
        if len(set(loop)) != size:
            return "a face must not use the same vertex twice"
        face_key = frozenset(loop)
        if face_key in seen_faces:
            return "duplicate face in geometry"
        seen_faces.add(face_key)
        for k in range(size):
            a, b = loop[k], loop[(k + 1) % size]
            pair = (a, b) if a < b else (b, a)
            if pair not in edge_set:
                return "face boundary edge is missing from edges"
        expected += size
    if expected != len(corners):
        return "faces must cover every corner"
    return None


def _coord_close(a, b, tolerance):
    return abs(a - b) <= tolerance * max(1.0, abs(a), abs(b))


def _coord_band(x, y, z):
    m = max(1.0, abs(x), abs(y), abs(z))
    return max(0, int(math.floor(math.log2(m))))


def match_vertices(coords_a, coords_b, tolerance=1e-4):
    """Pair every vertex of a with the one vertex of b at the same place (flat x, y, z lists).

    Returns the index map a -> b, or None when the counts differ, a vertex has no
    partner within coordinate-wise tolerance (relative above 1), a vertex has
    several (then the correspondence would be a guess), or candidate work
    exceeds the safety budget.
    """
    count = len(coords_a) // 3
    if len(coords_a) != len(coords_b) or len(coords_a) % 3:
        return None
    if not count:
        return []
    if tolerance <= 0 or tolerance >= 0.5:
        return None
    grids = {}
    for j in range(count):
        bx, by, bz = coords_b[3 * j], coords_b[3 * j + 1], coords_b[3 * j + 2]
        band = _coord_band(bx, by, bz)
        cell = tolerance * (2 ** (band + 1))
        key = (math.floor(bx / cell), math.floor(by / cell), math.floor(bz / cell))
        grids.setdefault(band, {}).setdefault(key, []).append(j)
    max_checks = max(100000, count * 64)
    checks = 0
    mapping, used = [], set()
    for i in range(count):
        ax, ay, az = coords_a[3 * i], coords_a[3 * i + 1], coords_a[3 * i + 2]
        band_i = _coord_band(ax, ay, az)
        found = []
        for b_band in (band_i - 1, band_i, band_i + 1):
            grid = grids.get(b_band)
            if not grid:
                continue
            cell = tolerance * (2 ** (b_band + 1))
            base_x = math.floor(ax / cell)
            base_y = math.floor(ay / cell)
            base_z = math.floor(az / cell)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for j in grid.get((base_x + dx, base_y + dy, base_z + dz), ()):
                            checks += 1
                            if checks > max_checks:
                                return None
                            if (_coord_close(ax, coords_b[3 * j], tolerance)
                                    and _coord_close(ay, coords_b[3 * j + 1], tolerance)
                                    and _coord_close(az, coords_b[3 * j + 2], tolerance)):
                                found.append(j)
                                if len(found) > 1:
                                    return None
        if len(found) != 1 or found[0] in used:
            return None
        mapping.append(found[0])
        used.add(found[0])
    return mapping


def _unmatched_detail(coords_a, coords_b, tolerance):
    """Where the first vertex without a partner is, and the nearest recorded vertex (small meshes only)."""
    count = len(coords_a) // 3
    if not count or len(coords_b) != len(coords_a) or count > 2000:
        return ""
    for i in range(count):
        point = coords_a[3 * i:3 * i + 3]
        if not any(all(_coord_close(point[k], coords_b[3 * j + k], tolerance) for k in range(3)) for j in range(count)):
            distances = [max(abs(point[k] - coords_b[3 * j + k]) for k in range(3)) for j in range(count)]
            nearest = min(range(count), key=distances.__getitem__)
            other = coords_b[3 * nearest:3 * nearest + 3]
            return " (replay vertex %d at %s; nearest recorded vertex %d at %s)" % (
                i, tuple(round(v, 4) for v in point), nearest, tuple(round(v, 4) for v in other))
    return " (several vertices share a position)"


def _shape(mapping, edges, corners, starts, sizes):
    edge_set = Counter(frozenset((mapping[edges[i]], mapping[edges[i + 1]])) for i in range(0, len(edges), 2))
    faces = Counter()
    for start, size in zip(starts, sizes):
        loop = [mapping[corners[start + k]] for k in range(size)]
        first = loop.index(min(loop))
        faces[tuple(loop[first:] + loop[:first])] += 1   # same winding, any starting corner
    return edge_set, faces


def shape_difference(arrays, document, tolerance=1e-4):
    """Compare a mesh (mesh_arrays) with a geometry document regardless of Blender's element order.

    Returns None when both describe the same mesh: every vertex at the same place
    (within tolerance), joined by the same edges and faces with the same winding,
    only numbered differently. Otherwise a short description of the first
    difference ("vertex positions", "edges" or "faces").
    """
    coords, edges, corners, starts, sizes = arrays
    if (len(coords) != len(document["vertices"]) or len(edges) != len(document["edges"])
            or len(corners) != len(document["corners"]) or len(starts) != len(document["face_starts"])):
        return "element counts"
    mapping = match_vertices(list(coords), document["vertices"], tolerance)
    if mapping is None:
        return "vertex positions" + _unmatched_detail(list(coords), document["vertices"], tolerance)
    identity = list(range(len(mapping)))
    mine = _shape(mapping, list(edges), list(corners), list(starts), list(sizes))
    theirs = _shape(identity, document["edges"], document["corners"], document["face_starts"],
                    document["face_sizes"])
    if mine[0] != theirs[0]:
        return "edges"
    if mine[1] != theirs[1]:
        return "faces"
    return None


def geometry_digest(document):
    """Mesh digest of a geometry document (pure Python); raises ValueError when it is malformed."""
    problem = geometry_problem(document)
    if problem:
        raise ValueError(problem)
    return digest_arrays(document["vertices"], document["edges"], document["corners"],
                         document["face_starts"], document["face_sizes"])


def corner_edges(edges, corners, starts, sizes):
    """Edge index of every face corner (the edge from this corner to the next), or None if one is missing."""
    lookup = {}
    for index in range(0, len(edges) - 1, 2):
        a, b = edges[index], edges[index + 1]
        lookup.setdefault((a, b) if a < b else (b, a), index // 2)
    out = []
    for start, size in zip(starts, sizes):
        for offset in range(size):
            a = corners[start + offset]
            b = corners[start + (offset + 1) % size]
            edge = lookup.get((a, b) if a < b else (b, a))
            if edge is None:
                return None
            out.append(edge)
    return out


# ----------------------------------------------------------- selection ranges

def to_ranges(flags):
    """[[first, last], ...] (inclusive) runs of true values."""
    out, start = [], None
    for index, value in enumerate(flags):
        if value and start is None:
            start = index
        elif not value and start is not None:
            out.append([start, index - 1])
            start = None
    if start is not None:
        out.append([start, len(flags) - 1])
    return out


def from_ranges(ranges, count):
    """Inverse of to_ranges for count items; raises ValueError on a range outside 0..count-1."""
    flags = [False] * count
    for item in ranges or ():
        if (not isinstance(item, list) or len(item) != 2
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in item)):
            raise ValueError("a selection range must be [first, last]")
        first, last = item
        if first < 0 or last < first or last >= count:
            raise ValueError("selection range %r is outside 0..%d" % (item, count - 1))
        for index in range(first, last + 1):
            flags[index] = True
    return flags


def _select_flags(collection):
    count = len(collection)
    flags = [False] * count
    try:
        collection.foreach_get("select", flags)
        return [bool(v) for v in flags]
    except (AttributeError, TypeError, RuntimeError):
        return [bool(getattr(item, "select", False)) for item in collection]


def read_edit_selection(obj, tool_settings, cap):
    """Edit Mode component selection of a mesh object, or None when it is not in Edit Mode.

    Calls ``update_from_editmode()`` first so the mesh holds the current Edit
    Mode state. Above the vertex cap only the counts are kept.
    """
    if obj is None or getattr(obj, "type", None) != "MESH" or getattr(obj, "mode", None) != "EDIT":
        return None
    update = getattr(obj, "update_from_editmode", None)
    if update is not None:
        try:
            update()
        except (RuntimeError, ReferenceError):
            pass
    mesh = obj.data
    modes = list(getattr(tool_settings, "mesh_select_mode", (True, False, False)) or (True, False, False))
    out = {
        "object": obj.name,
        "select_mode": [name for name, on in zip(SELECT_MODES, modes) if on],
        "counts": [len(mesh.vertices), len(mesh.edges), len(mesh.polygons)],
    }
    if out["counts"][0] > cap:
        out["omitted"] = "over_vertex_cap"
        return out
    parts = {}
    for key, collection in (("verts", mesh.vertices), ("edges", mesh.edges), ("faces", mesh.polygons)):
        ranges = to_ranges(_select_flags(collection))
        if len(ranges) > MAX_SELECTION_RANGES:
            out["omitted"] = "too_many_ranges"
            return out
        parts[key] = ranges
    out.update(parts)
    return out


def same_edit_selection(a, b):
    keys = ("object", "select_mode", "verts", "edges", "faces")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return a == b
    return all(a.get(k) == b.get(k) for k in keys)


# ----------------------------------------------------------------- modifiers

def _modifier_value(prop, value):
    kind = getattr(prop, "type", None)
    if kind == "POINTER":
        fixed = getattr(getattr(prop, "fixed_type", None), "identifier", None)
        if fixed != "Object":
            return _SKIP
        return {"object": value.name if value is not None else ""}
    if kind == "ENUM" and getattr(prop, "is_enum_flag", False):
        return sorted(str(v) for v in value)
    if isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "__len__"):
        try:
            items = list(value)
        except TypeError:
            return _SKIP
        if all(isinstance(v, (bool, int, float)) for v in items):
            return items
    return _SKIP


def read_modifiers(obj, cap=MAX_MODIFIERS):
    """The object's modifier stack: [{name, type, settings}], settings filtered like operator parameters."""
    out = []
    mods = list(getattr(obj, "modifiers", None) or ())
    if cap is not None:
        mods = mods[:cap]
    for mod in mods:
        raw = {}
        rna = getattr(mod, "bl_rna", None)
        for prop in (rna.properties if rna is not None else ()):
            key = prop.identifier
            if key in _MODIFIER_SKIP or getattr(prop, "is_readonly", False) or prop.type == "COLLECTION":
                continue
            try:
                value = getattr(mod, key)
            except (AttributeError, ReferenceError, RuntimeError, TypeError):
                continue
            value = _modifier_value(prop, value)
            if value is not _SKIP:
                raw[key] = value
        out.append({"name": str(mod.name), "type": str(mod.type), "settings": safe_params(raw)})
    return out


# ----------------------------------------------------------------- snapshots

def view_layer_state(view_layer, scene_objects):
    """(mode, active name, selected names (capped), selected count) of a view layer."""
    active = view_layer.objects.active if view_layer is not None else None
    selected, count = [], 0
    if view_layer is not None:
        for obj in scene_objects:
            try:
                if obj.select_get(view_layer=view_layer):
                    count += 1
                    if len(selected) < MAX_SELECTED_NAMES:
                        selected.append(obj.name)
            except (RuntimeError, TypeError, ReferenceError):
                pass
    return (active.mode if active is not None else "OBJECT", active.name if active is not None else None,
            selected, count)


def snapshot_payload(scene, view_layer, cap, include_geometry=False):
    """The scene as written to a snapshot file (see FORMAT.md)."""
    if scene is None:
        return {"scene": None, "objects": []}
    objects = []
    digests = {}  # a mesh shared by many objects is fingerprinted once
    for obj in scene.objects:
        rotation_mode, rotation_values = rotation(obj)
        entry = {
            "name": obj.name,
            "type": obj.type,
            "data": obj.data.name if obj.data is not None else None,
            "parent": obj.parent.name if obj.parent is not None else None,
            "location": vec(obj.location),
            "rotation_mode": rotation_mode,
            "rotation": rotation_values,
            "scale": vec(obj.scale),
            "dimensions": vec(obj.dimensions),
            "materials": materials(obj),
            "modifiers": read_modifiers(obj),
        }
        if obj.type == "MESH" and obj.data is not None:
            mesh = obj.data
            if obj.mode == "EDIT":
                entry["mesh_note"] = "in Edit Mode; geometry as of the last mode change"
            count = len(mesh.vertices)
            key = _mesh_key(mesh)
            if key not in digests:
                digests[key] = mesh_digest(mesh, count, cap)
            entry["mesh"] = {"vertices": count, "edges": len(mesh.edges), "faces": len(mesh.polygons),
                             "digest": digests[key]}
            if include_geometry and count <= cap:
                coords, _edges, corners, starts, sizes = mesh_arrays(mesh)
                entry["geometry"] = {
                    "vertices": [[round(coords[i], 6), round(coords[i + 1], 6), round(coords[i + 2], 6)]
                                 for i in range(0, len(coords), 3)],
                    "faces": [list(corners[s:s + n]) for s, n in zip(starts, sizes)],
                }
            elif include_geometry:
                entry["geometry_omitted"] = "over_vertex_cap"
        objects.append(entry)
    mode, active, selected, count = view_layer_state(view_layer, scene.objects)
    return {"scene": scene.name, "frame": scene.frame_current, "mode": mode, "active": active,
            "selected": selected, "selected_count": count, "objects": objects}


def _mesh_key(mesh):
    pointer = getattr(mesh, "as_pointer", None)
    if pointer is not None:
        try:
            return ("ptr", pointer())
        except (ReferenceError, RuntimeError):
            pass
    uid = getattr(mesh, "session_uid", None)
    return ("uid", uid) if uid else ("id", id(mesh))


# -------------------------------------------------------------- scene digest

DIGEST_OBJECT_KEYS = ("name", "type", "parent", "rotation_mode", "materials")
DIGEST_VECTORS = ("location", "rotation", "scale")
DIGEST_MESH_KEYS = ("vertices", "edges", "faces", "digest")


def _floats(values):
    if not isinstance(values, list):
        return values
    return [float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v for v in values]


def scene_projection(objects, with_modifiers=True):
    """What the scene digest covers, per object, sorted by name.

    Object name, type, parent, transform, material slot names, mesh counts and
    digest, and (format 2) the modifier stack. Data-block names, dimensions and
    snapshot geometry are left out.
    """
    rows = []
    for obj in objects or ():
        if not isinstance(obj, dict):
            continue
        row = {key: obj.get(key) for key in DIGEST_OBJECT_KEYS}
        for key in DIGEST_VECTORS:
            row[key] = _floats(obj.get(key))
        mesh = obj.get("mesh")
        row["mesh"] = {key: mesh.get(key) for key in DIGEST_MESH_KEYS} if isinstance(mesh, dict) else None
        if with_modifiers:
            row["modifiers"] = [{"name": m.get("name"), "type": m.get("type"), "settings": m.get("settings") or {}}
                                for m in (obj.get("modifiers") or []) if isinstance(m, dict)]
        rows.append(row)
    rows.sort(key=lambda r: (str(r.get("name")), str(r.get("type"))))
    return rows


def scene_digest(objects, with_modifiers=True):
    """16 hex characters: BLAKE2b (8 bytes) of the canonical JSON of scene_projection()."""
    text = json.dumps(scene_projection(objects, with_modifiers), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)
    return hashlib.blake2b(text.encode("ascii"), digest_size=8).hexdigest()


def _close(a, b, tolerance):
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= tolerance * max(1.0, abs(float(a)), abs(float(b)))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_close(x, y, tolerance) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_close(a[k], b[k], tolerance) for k in a)
    return a == b


def compare_scenes(recorded, replayed, tolerance=1e-5, with_modifiers=True, limit=20):
    """Differences between two snapshot object lists; numbers within tolerance count as equal.

    Mesh digests must match exactly. Preserves multiplicity when duplicate
    (name, type) entries appear. Returns a list of short descriptions.
    """
    left, right = {}, {}
    for r in scene_projection(recorded, with_modifiers):
        left.setdefault((r["name"], r["type"]), []).append(r)
    for r in scene_projection(replayed, with_modifiers):
        right.setdefault((r["name"], r["type"]), []).append(r)
    out = []
    for key in sorted(set(left) | set(right), key=str):
        la, rb = left.get(key, []), right.get(key, [])
        if not rb:
            out.append("%s (%s) is missing from the replay" % key)
        elif not la:
            out.append("%s (%s) exists only in the replay" % key)
        elif len(la) != len(rb):
            out.append("%s (%s) count %d != %d" % (key[0], key[1], len(la), len(rb)))
        else:
            for a, b in zip(la, rb):
                for field in sorted(a):
                    if field == "mesh":
                        if a["mesh"] != b["mesh"]:
                            out.append("%s mesh %s != %s" % (key[0], a["mesh"], b["mesh"]))
                    elif not _close(a[field], b[field], tolerance):
                        out.append("%s %s %s != %s" % (key[0], field, a[field], b[field]))
                    if len(out) >= limit:
                        break
                if len(out) >= limit:
                    break
        if len(out) >= limit:
            break
    return out[:limit]
