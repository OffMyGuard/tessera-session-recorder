"""Offline semantic trace and deterministic face-extrusion provenance for recorded sessions.

Pure Python (stdlib only, no Blender import). Reads a recorded session folder
(``session.json``, ``events-*.jsonl``, and recorded ``geometry/*.json`` files)
with strict containment, structural validation, and cumulative resource bounds,
producing a compact, token-efficient step-by-step trace designed for AI agents
and creators:

- Who performed each step (``human``, ``agent``, ``system`` + nested agent-step notes).
- Concise operator parameters (e.g., extrusion delta vector, subsurf level), safe against float overflow.
- Per-step mesh & bounding-box diffs (reporting index-based vertex displacement ONLY
  when face loops are non-empty, identical, and reference every vertex so loose/reordered
  meshes never emit false movement metrics).
- Strict deterministic **face-extrusion provenance** (``extrusion_lineage``)
  only when before/after geometry, 1:1 cap uniqueness, and exact cyclic 4-edge
  wall connectivity uniquely prove ``source_faces -> cap_faces + wall_faces``.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import math
from pathlib import Path

from .blender_scene import from_ranges, geometry_digest
from .reader import MAX_META_BYTES, ReaderLimitExceeded, iter_events, loads_strict, read_meta
from .writer import UnsafePathError, check_contained

MAX_EXPLAIN_EVENTS = 20000
MAX_EXPLAIN_SCAN_LINES = 50000
MAX_EXPLAIN_LINE_BYTES = 1 * 1024 * 1024
MAX_EXPLAIN_TOTAL_BYTES = 32 * 1024 * 1024
MAX_EXPLAIN_GEOM_FILES = 512
MAX_EXPLAIN_CACHE_ENTRIES = 64
MAX_EXPLAIN_VERTS = 50000
MAX_EXPLAIN_CORNERS = 200000
MAX_EXPLAIN_GEOM_BYTES = 16 * 1024 * 1024


def _clean_md(text):
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def _valid_seq(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _vec_mag(v):
    try:
        m = math.hypot(v[0], v[1], v[2])
    except (OverflowError, ValueError, TypeError):
        return None
    return m if math.isfinite(m) else None


def _parse_validated_mesh_full(geom):
    """Strictly validate recorded geometry JSON; return (verts, faces, edge_count) or None."""
    if not isinstance(geom, dict):
        return None
    flat = geom.get("vertices")
    corners = geom.get("corners")
    starts = geom.get("face_starts")
    sizes = geom.get("face_sizes")
    if not (isinstance(flat, list) and isinstance(corners, list)
            and isinstance(starts, list) and isinstance(sizes, list)):
        return None
    if len(flat) % 3 != 0 or len(starts) != len(sizes):
        return None
    nverts = len(flat) // 3
    if nverts > MAX_EXPLAIN_VERTS or len(corners) > MAX_EXPLAIN_CORNERS:
        return None
    verts = []
    for i in range(0, len(flat), 3):
        x, y, z = flat[i], flat[i + 1], flat[i + 2]
        if (isinstance(x, bool) or isinstance(y, bool) or isinstance(z, bool)
                or not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or not isinstance(z, (int, float))):
            return None
        fx, fy, fz = float(x), float(y), float(z)
        if not (math.isfinite(fx) and math.isfinite(fy) and math.isfinite(fz)):
            return None
        verts.append((fx, fy, fz))
    edges_raw = geom.get("edges")
    edge_count = None
    if edges_raw is not None:
        if not isinstance(edges_raw, list) or len(edges_raw) % 2 != 0 or len(edges_raw) // 2 > MAX_EXPLAIN_CORNERS:
            return None
        for ev in edges_raw:
            if isinstance(ev, bool) or not isinstance(ev, int) or ev < 0 or ev >= nverts:
                return None
        edge_count = len(edges_raw) // 2
    for c in corners:
        if isinstance(c, bool) or not isinstance(c, int) or c < 0 or c >= nverts:
            return None
    faces = []
    expected = 0
    for st, sz in zip(starts, sizes):
        if (isinstance(st, bool) or isinstance(sz, bool)
                or not isinstance(st, int) or not isinstance(sz, int)):
            return None
        if st != expected or sz < 3 or st + sz > len(corners):
            return None
        loop = tuple(corners[st:st + sz])
        if len(set(loop)) != sz:
            return None
        faces.append(loop)
        expected += sz
    if expected != len(corners):
        return None
    return verts, faces, edge_count


def _parse_validated_mesh(geom):
    """Strictly validate recorded geometry JSON; return (verts, faces) or None on any defect/over-cap."""
    full = _parse_validated_mesh_full(geom)
    return (full[0], full[1]) if full is not None else None


class _BudgetLoader:
    """Bounded, containment-enforced JSON & validated-mesh loader with LRU eviction."""

    def __init__(self, session_dir, max_total_bytes=MAX_EXPLAIN_TOTAL_BYTES,
                 max_geom_files=MAX_EXPLAIN_GEOM_FILES, max_cache=MAX_EXPLAIN_CACHE_ENTRIES):
        self.root = Path(session_dir)
        self.max_total_bytes = max_total_bytes
        self.max_geom_files = max_geom_files
        self.max_cache = max_cache
        self.bytes_read = 0
        self.geom_files_loaded = 0
        self.mesh_cache = OrderedDict()  # rel_path -> (verts, faces) | None
        self.budget_exhausted = None

    def _read_contained_json(self, rel_path, max_file_bytes=MAX_EXPLAIN_GEOM_BYTES):
        if self.budget_exhausted is not None:
            return None
        if not isinstance(rel_path, str) or not rel_path:
            return None
        target = self.root / rel_path
        check_contained(self.root, target)
        if not target.is_file():
            return None
        size = target.stat().st_size
        if size > max_file_bytes:
            return None
        if self.bytes_read + size > self.max_total_bytes:
            self.budget_exhausted = "cumulative byte budget (%d bytes) exceeded" % self.max_total_bytes
            return None
        self.bytes_read += size
        try:
            doc = loads_strict(target.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        return doc if isinstance(doc, dict) else None

    def load_snapshot(self, rel_path):
        """Read a snapshot JSON without retaining it in the mesh cache."""
        return self._read_contained_json(rel_path, max_file_bytes=MAX_EXPLAIN_GEOM_BYTES)

    def load_mesh(self, rel_path):
        """Read and strictly validate a geometry file; cache ONLY validated (verts, faces, digest) tuples with LRU cap."""
        if not isinstance(rel_path, str) or not rel_path:
            return None
        if rel_path in self.mesh_cache:
            self.mesh_cache.move_to_end(rel_path)
            return self.mesh_cache[rel_path]
        if self.budget_exhausted is not None:
            return None
        if self.geom_files_loaded >= self.max_geom_files:
            self.budget_exhausted = "geometry file limit (%d) exceeded" % self.max_geom_files
            return None
        self.geom_files_loaded += 1
        doc = self._read_contained_json(rel_path, max_file_bytes=MAX_EXPLAIN_GEOM_BYTES)
        parsed = _parse_validated_mesh_full(doc) if doc is not None else None
        entry = None
        if parsed is not None:
            try:
                dig = geometry_digest(doc)
            except (ValueError, TypeError):
                dig = None
            entry = (parsed[0], parsed[1], dig, parsed[2])
        self.mesh_cache[rel_path] = entry
        while len(self.mesh_cache) > self.max_cache:
            self.mesh_cache.popitem(last=False)
        return entry


def _bbox(verts):
    if not verts:
        return None
    xs = [p[0] for p in verts]
    ys = [p[1] for p in verts]
    zs = [p[2] for p in verts]
    try:
        sx = max(xs) - min(xs)
        sy = max(ys) - min(ys)
        sz = max(zs) - min(zs)
    except OverflowError:
        return None
    if not (math.isfinite(sx) and math.isfinite(sy) and math.isfinite(sz)):
        return None
    return {
        "min": [round(min(xs), 4), round(min(ys), 4), round(min(zs), 4)],
        "max": [round(max(xs), 4), round(max(ys), 4), round(max(zs), 4)],
        "size": [round(sx, 4), round(sy, 4), round(sz, 4)],
    }


def _face_normal(verts, loop):
    if len(loop) < 3:
        return (0.0, 0.0, 0.0)
    nx = ny = nz = 0.0
    m = len(loop)
    try:
        for i in range(m):
            x1, y1, z1 = verts[loop[i]]
            x2, y2, z2 = verts[loop[(i + 1) % m]]
            nx += (y1 - y2) * (z1 + z2)
            ny += (z1 - z2) * (x1 + x2)
            nz += (x1 - x2) * (y1 + y2)
        mag = _vec_mag((nx, ny, nz))
    except OverflowError:
        return (0.0, 0.0, 0.0)
    if not mag or mag < 1e-9:
        return (0.0, 0.0, 0.0)
    return (nx / mag, ny / mag, nz / mag)


def _dist(a, b):
    try:
        d = math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])
    except OverflowError:
        return None
    return d if math.isfinite(d) else None


def _quant(p, tol=1e-3):
    inv = 1.0 / tol
    return (int(round(p[0] * inv)), int(round(p[1] * inv)), int(round(p[2] * inv)))


def _unwrap_mesh(geom_or_parsed):
    if (isinstance(geom_or_parsed, tuple) and len(geom_or_parsed) in (2, 3, 4)
            and isinstance(geom_or_parsed[0], list) and isinstance(geom_or_parsed[1], list)):
        return geom_or_parsed[0], geom_or_parsed[1]
    return _parse_validated_mesh(geom_or_parsed)


def compute_mesh_diff(before_geom, after_geom):
    """Compute concise geometric & bounding-box delta between two validated meshes.

    Index-based displacement is reported ONLY when vertex counts match, face-index
    loops are non-empty and identical, and every vertex is referenced by at least
    one face (rejecting loose-edge / face-free reindexing counterexamples).
    """
    bp = _unwrap_mesh(before_geom)
    ap = _unwrap_mesh(after_geom)
    if bp is None or ap is None:
        return None
    bv, bf = bp
    av, af = ap
    referenced = set()
    for loop in bf:
        referenced.update(loop)
    same_indexing = (
        len(bv) == len(av)
        and len(bf) > 0
        and bf == af
        and len(referenced) == len(bv)
    )
    moved = None
    mean_disp = None
    max_disp = None
    if same_indexing:
        moved_cnt = 0
        disp_sum = 0.0
        max_d = 0.0
        ok_disp = True
        for i in range(len(bv)):
            d = _dist(bv[i], av[i])
            if d is None:
                ok_disp = False
                break
            if d > 1e-4:
                moved_cnt += 1
                disp_sum += d
                if d > max_d:
                    max_d = d
        if ok_disp and math.isfinite(disp_sum) and math.isfinite(max_d):
            moved = moved_cnt
            mean_disp = round(disp_sum / moved_cnt, 4) if moved_cnt else 0.0
            max_disp = round(max_d, 4)
        else:
            same_indexing = False
    return {
        "verts_before": len(bv),
        "verts_after": len(av),
        "delta_verts": len(av) - len(bv),
        "faces_before": len(bf),
        "faces_after": len(af),
        "delta_faces": len(af) - len(bf),
        "displacement_available": same_indexing,
        "displacement_basis": "vertex_index_same_face_loops" if same_indexing else None,
        "moved_verts": moved,
        "mean_displacement": mean_disp,
        "max_displacement": max_disp,
        "bbox_before": _bbox(bv),
        "bbox_after": _bbox(av),
    }


def _extract_extrude_vector(params):
    if not isinstance(params, dict):
        return None
    for key in ("TRANSFORM_OT_translate", "TRANSFORM_OT_shrink_fatten"):
        sub = params.get(key)
        if isinstance(sub, dict):
            val = sub.get("value")
            if (isinstance(val, (list, tuple)) and len(val) == 3
                    and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)) for x in val)):
                return (float(val[0]), float(val[1]), float(val[2]))
    val = params.get("value")
    if (isinstance(val, (list, tuple)) and len(val) == 3
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)) for x in val)):
        return (float(val[0]), float(val[1]), float(val[2]))
    return None


def _cyclic_edges(loop):
    m = len(loop)
    return frozenset(frozenset((loop[i], loop[(i + 1) % m])) for i in range(m))


def compute_extrusion_lineage(before_geom, after_geom, selected_face_ranges, op_params=None, tol=1e-3):
    """Deterministically reconstruct face-extrusion provenance ONLY when uniquely proven.

    Proves:
    1. Every selected source face has a unique new cap face whose cyclic boundary
       edges match the translated source face loop (1:1 bijection, no duplicates).
    2. Every selected region boundary edge ``(a, b)`` with translated endpoints
       ``(A, B)`` has a unique new 4-vertex wall quad with exact cyclic edge set
       ``{(a,b), (b,B), (B,A), (A,a)}`` (rejecting bow-tie/diagonal orderings like
       ``(a,A,b,B)`` and rejecting duplicate walls).
    3. No unchanged pre-existing face may ever be classified as a cap or wall.
    """
    bp = _unwrap_mesh(before_geom)
    ap = _unwrap_mesh(after_geom)
    if bp is None or ap is None or not selected_face_ranges:
        return None
    bv, bf = bp
    av, af = ap
    if not bv or not av or not bf or not af:
        return None
    if len(av) <= len(bv) or len(af) <= len(bf):
        return None
    try:
        sel_flags = from_ranges(selected_face_ranges, len(bf))
    except (ValueError, TypeError):
        return None
    source_faces = [idx for idx, flag in enumerate(sel_flags) if flag]
    if not source_faces:
        return None

    nx = ny = nz = 0.0
    source_vert_ids = set()
    for fidx in source_faces:
        loop = bf[fidx]
        source_vert_ids.update(loop)
        fn = _face_normal(bv, loop)
        nx += fn[0]
        ny += fn[1]
        nz += fn[2]
    nmag = _vec_mag((nx, ny, nz))
    avg_normal = (nx / nmag, ny / nmag, nz / nmag) if (nmag and nmag > 1e-9) else (0.0, 0.0, 0.0)

    vec = _extract_extrude_vector(op_params)
    vmag = _vec_mag(vec) if vec is not None else None
    if vec is None or vmag is None or vmag <= tol:
        b_set = {_quant(p, tol) for p in bv}
        new_pts = [p for p in av if _quant(p, tol) not in b_set]
        if not new_pts or not source_vert_ids:
            return None
        src_pts = [bv[i] for i in source_vert_ids]
        sc = (
            sum(p[0] for p in src_pts) / len(src_pts),
            sum(p[1] for p in src_pts) / len(src_pts),
            sum(p[2] for p in src_pts) / len(src_pts),
        )
        nc = (
            sum(p[0] for p in new_pts) / len(new_pts),
            sum(p[1] for p in new_pts) / len(new_pts),
            sum(p[2] for p in new_pts) / len(new_pts),
        )
        vec = (nc[0] - sc[0], nc[1] - sc[1], nc[2] - sc[2])

    dist = _vec_mag(vec)
    if dist is None or dist <= tol:
        return None
    along_normal = vec[0] * avg_normal[0] + vec[1] * avg_normal[1] + vec[2] * avg_normal[2]
    if not math.isfinite(along_normal):
        return None

    try:
        after_by_q = {}
        for idx, p in enumerate(av):
            after_by_q.setdefault(_quant(p, tol), []).append(idx)

        src_to_orig_after = {}
        src_to_cap_after = {}
        for vid in source_vert_ids:
            p = bv[vid]
            shifted = (p[0] + vec[0], p[1] + vec[1], p[2] + vec[2])
            if not all(math.isfinite(c) for c in shifted):
                return None
            orig_hits = after_by_q.get(_quant(p, tol), ())
            cap_hits = after_by_q.get(_quant(shifted, tol), ())
            if len(cap_hits) != 1:
                return None
            src_to_cap_after[vid] = cap_hits[0]
            if len(orig_hits) == 1:
                src_to_orig_after[vid] = orig_hits[0]

        before_face_sigs = {frozenset(_quant(bv[v], tol) for v in loop) for loop in bf}
    except (OverflowError, ValueError):
        return None

    # Expected cap faces keyed by exact cyclic undirected edge set (must have 1 distinct cap per source face)
    expected_cap_edges = {}
    for fidx in source_faces:
        cap_loop = tuple(src_to_cap_after[v] for v in bf[fidx])
        if len(set(cap_loop)) != len(cap_loop):
            return None
        ckey = _cyclic_edges(cap_loop)
        if ckey in expected_cap_edges:
            return None  # ambiguous duplicate source face projection
        expected_cap_edges[ckey] = fidx

    # Selected region boundary edges -> exact cyclic 4-edge wall quads {(a,b), (b,B), (B,A), (A,a)}
    edge_counts = {}
    for fidx in source_faces:
        loop = bf[fidx]
        m = len(loop)
        for k in range(m):
            a, b = loop[k], loop[(k + 1) % m]
            key = (a, b) if a < b else (b, a)
            edge_counts[key] = edge_counts.get(key, 0) + 1

    expected_wall_edges = {}
    for (a, b), cnt in edge_counts.items():
        if cnt == 1:
            if a not in src_to_orig_after or b not in src_to_orig_after:
                return None
            oa, ob = src_to_orig_after[a], src_to_orig_after[b]
            ca, cb = src_to_cap_after[a], src_to_cap_after[b]
            if len({oa, ob, ca, cb}) != 4:
                return None
            wkey = frozenset((
                frozenset((oa, ob)),
                frozenset((ob, cb)),
                frozenset((cb, ca)),
                frozenset((ca, oa)),
            ))
            if wkey in expected_wall_edges:
                return None  # ambiguous colliding wall boundary
            expected_wall_edges[wkey] = (a, b)

    cap_faces = []
    wall_faces = []
    matched_caps = set()
    matched_walls = set()
    for fidx, loop in enumerate(af):
        try:
            sig = frozenset(_quant(av[v], tol) for v in loop)
        except (OverflowError, ValueError):
            return None
        if sig in before_face_sigs:
            continue
        cedges = _cyclic_edges(loop)
        if cedges in expected_cap_edges:
            if cedges in matched_caps:
                return None  # duplicate cap face -> ambiguous
            cap_faces.append(fidx)
            matched_caps.add(cedges)
        elif len(loop) == 4 and cedges in expected_wall_edges:
            if cedges in matched_walls:
                return None  # duplicate wall face -> ambiguous
            wall_faces.append(fidx)
            matched_walls.add(cedges)

    # Strict 1:1 bijection proof for BOTH caps AND walls
    if len(matched_caps) != len(expected_cap_edges) or len(cap_faces) != len(expected_cap_edges):
        return None
    if len(matched_walls) != len(expected_wall_edges) or len(wall_faces) != len(expected_wall_edges):
        return None

    return {
        "source_faces": source_faces,
        "cap_faces": cap_faces,
        "wall_faces": wall_faces,
        "extrude_vector": [round(vec[0], 4), round(vec[1], 4), round(vec[2], 4)],
        "distance": round(dist, 4),
        "along_normal": round(along_normal, 4),
        "source_normal": [round(avg_normal[0], 4), round(avg_normal[1], 4), round(avg_normal[2], 4)],
    }


def concise_op_param_text(op_id, params):
    """Short human/agent-readable parameter summary for one operator step (overflow-safe)."""
    if not isinstance(params, dict) or not params:
        return ""
    if op_id and op_id.startswith("mesh.extrude"):
        vec = _extract_extrude_vector(params)
        if vec:
            d = _vec_mag(vec)
            if d is not None and d > 1e-4:
                ax = max(((abs(vec[0]), "X", vec[0]), (abs(vec[1]), "Y", vec[1]), (abs(vec[2]), "Z", vec[2])))
                return "%+.3gm %s (dist %.3g)" % (ax[2], ax[1], d)
    if op_id == "object.modifier_add" and isinstance(params.get("type"), str) and params["type"]:
        return _clean_md(params["type"])
    if op_id == "mesh.subdivide" and isinstance(params.get("number_cuts"), int) and not isinstance(params.get("number_cuts"), bool):
        return "cuts=%d" % params["number_cuts"]
    if op_id == "mesh.bevel":
        parts = []
        off = params.get("offset")
        if isinstance(off, (int, float)) and not isinstance(off, bool) and math.isfinite(float(off)):
            parts.append("offset=%.3g" % float(off))
        seg = params.get("segments")
        if isinstance(seg, int) and not isinstance(seg, bool):
            parts.append("seg=%d" % seg)
        return ", ".join(parts)
    if op_id == "mesh.inset":
        parts = []
        th = params.get("thickness")
        if isinstance(th, (int, float)) and not isinstance(th, bool) and math.isfinite(float(th)):
            parts.append("thickness=%.3g" % float(th))
        dp = params.get("depth")
        if isinstance(dp, (int, float)) and not isinstance(dp, bool) and math.isfinite(float(dp)):
            parts.append("depth=%.3g" % float(dp))
        if params.get("use_outset") is True:
            parts.append("outset")
        if params.get("use_individual") is True:
            parts.append("individual")
        return ", ".join(parts)
    if op_id == "mesh.loopcut_slide":
        parts = []
        lc = params.get("MESH_OT_loopcut")
        if isinstance(lc, dict):
            cuts = lc.get("number_cuts")
            if isinstance(cuts, int) and not isinstance(cuts, bool):
                parts.append("cuts=%d" % cuts)
        sl = params.get("TRANSFORM_OT_edge_slide")
        if isinstance(sl, dict):
            val = sl.get("value")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                parts.append("slide=%.3g" % float(val))
        return ", ".join(parts)
    if op_id in ("mesh.select_mode", "mesh.delete", "mesh.merge"):
        kind = params.get("type")
        if isinstance(kind, str) and kind:
            return "type=%s" % _clean_md(kind)
    if op_id == "object.mode_set":
        mode = params.get("mode")
        if isinstance(mode, str) and mode:
            return "mode=%s" % _clean_md(mode)
    if op_id in ("transform.shrink_fatten", "transform.edge_slide", "transform.vert_slide") and "value" in params:
        val = params["value"]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return "value=%.3g" % float(val)
    if op_id in ("transform.translate", "transform.resize", "transform.rotate") and "value" in params:
        val = params["value"]
        if (isinstance(val, (list, tuple)) and len(val) == 3
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)) for x in val)):
            return "[%.3g, %.3g, %.3g]" % (val[0], val[1], val[2])
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return "%.3g" % float(val)
    if op_id and op_id.startswith("mesh.primitive_"):
        for k in ("size", "radius", "vertices", "segments"):
            v = params.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                return "%s=%s" % (k, v)
    return _generic_op_params(params)


_NOISY_OP_KEYS = frozenset({
    "release_confirm", "use_accurate", "use_automerge_and_split", "translate_origin",
    "cursor_transform", "texture_space", "remove_on_cancel", "use_duplicated_keyframes",
    "view2d_edge_pan", "gpencil_strokes", "use_proportional_edit", "proportional_edit_falloff",
    "proportional_size", "use_proportional_connected", "use_proportional_projected",
    "snap", "snap_elements", "use_snap_project", "snap_target", "use_snap_self",
    "use_snap_edit", "use_snap_nonedit", "use_snap_selectable", "snap_point",
    "snap_align", "snap_normal", "orient_matrix_type", "orient_type", "mirror",
    "use_normal_flip", "use_dissolve_ortho_edges", "deselect_all", "select_passthrough",
})


def _is_zero_vec(vals):
    return (isinstance(vals, (list, tuple)) and len(vals) > 0
            and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                    and math.isfinite(float(x)) and abs(float(x)) <= 1e-9 for x in vals))


def _generic_op_params(params, max_items=6):
    """Compact fallback summary for operators without a dedicated formatter."""
    items = []
    for k, v in params.items():
        if isinstance(v, dict):
            for sk, sv in v.items():
                items.append((sk, sv))
        else:
            items.append((k, v))
    parts = []
    seen = set()
    for k, v in items:
        if len(parts) >= max_items:
            break
        if not isinstance(k, str) or k in _NOISY_OP_KEYS or k in seen:
            continue
        if v is None or v is False or v == "" or _is_zero_vec(v):
            continue
        if isinstance(v, bool):
            parts.append("%s=True" % _clean_md(k))
            seen.add(k)
        elif isinstance(v, int):
            if v != 0:
                parts.append("%s=%d" % (_clean_md(k), v))
                seen.add(k)
        elif isinstance(v, float):
            if math.isfinite(v) and abs(v) > 1e-9:
                parts.append("%s=%.3g" % (_clean_md(k), v))
                seen.add(k)
        elif isinstance(v, str):
            cleaned = _clean_md(v)
            if cleaned:
                parts.append("%s=%s" % (_clean_md(k), cleaned[:48]))
                seen.add(k)
        elif isinstance(v, (list, tuple)):
            fv = _fmt_vec(v[:6])
            if fv is not None:
                parts.append("%s=%s" % (_clean_md(k), fv))
                seen.add(k)
    return ", ".join(parts)


def _reconciles_with_meta(parsed_mesh, meta_dict):
    """Verify a loaded/cached mesh matches recorded vertex/edge/face counts AND digest when present."""
    if parsed_mesh is None:
        return False
    if not isinstance(meta_dict, dict):
        return True
    bv = parsed_mesh[0]
    bf = parsed_mesh[1]
    cached_digest = parsed_mesh[2] if len(parsed_mesh) >= 3 else None
    cached_edges = parsed_mesh[3] if len(parsed_mesh) >= 4 else None
    rec_v = meta_dict.get("vertices")
    rec_e = meta_dict.get("edges")
    rec_f = meta_dict.get("faces")
    rec_dig = meta_dict.get("digest")
    if isinstance(rec_v, int) and not isinstance(rec_v, bool) and len(bv) != rec_v:
        return False
    if isinstance(rec_e, int) and not isinstance(rec_e, bool):
        if cached_edges is None or cached_edges != rec_e:
            return False
    if isinstance(rec_f, int) and not isinstance(rec_f, bool) and len(bf) != rec_f:
        return False
    if isinstance(rec_dig, str) and rec_dig:
        if cached_digest is None or cached_digest != rec_dig:
            return False
    return True


def explain_session(session_dir, max_events=MAX_EXPLAIN_EVENTS,
                    max_total_bytes=MAX_EXPLAIN_TOTAL_BYTES,
                    max_scan_lines=MAX_EXPLAIN_SCAN_LINES,
                    max_geom_files=MAX_EXPLAIN_GEOM_FILES,
                    strict=True):
    """Build a bounded, containment-checked semantic trace of a recorded session."""
    session_dir = Path(session_dir)
    meta = read_meta(session_dir, max_bytes=MAX_META_BYTES)
    loader = _BudgetLoader(session_dir, max_total_bytes=max_total_bytes, max_geom_files=max_geom_files)

    last_geom_by_obj = {}
    last_edit_sel_by_obj = {}
    pending_extrude = None
    agent_note_stack = []
    steps = []
    truncated = False
    truncation_reason = None
    read_problems = []

    ev_iter = iter_events(
        session_dir,
        strict=strict,
        problems=read_problems,
        max_line_bytes=MAX_EXPLAIN_LINE_BYTES,
        max_lines=max_scan_lines,
        max_total_bytes=max_total_bytes,
    )

    reader_limit_hit = [None]

    def _safe_events():
        try:
            yield from ev_iter
        except ReaderLimitExceeded as exc:
            reader_limit_hit[0] = str(exc)

    for idx_ev, ev in enumerate(_safe_events()):
        if idx_ev >= max_events:
            truncated = True
            truncation_reason = "event limit (%d) reached" % max_events
            break
        if loader.budget_exhausted is not None:
            truncated = True
            truncation_reason = loader.budget_exhausted
            break
        if not isinstance(ev, dict):
            if strict:
                raise ValueError("event #%d is not a JSON object" % idx_ev)
            continue
        seq = ev.get("seq")
        if not _valid_seq(seq):
            if strict:
                raise ValueError("event #%d has invalid seq %r" % (idx_ev, seq))
            continue
        etype = ev.get("type")
        if not isinstance(etype, str):
            continue
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        t = ev.get("t")
        if not (t is None or (isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(float(t)))):
            t = None
        actor = ev.get("actor") if isinstance(ev.get("actor"), str) and ev.get("actor") else "unknown"
        agent = ev.get("agent") if isinstance(ev.get("agent"), str) else None
        active_agent_note = agent_note_stack[-1] if agent_note_stack else None

        if etype in ("session_pause", "session_resume"):
            # Unrecorded mutations can happen while paused; discard cached geometry & selection state
            pending_extrude = None
            last_geom_by_obj.clear()
            last_edit_sel_by_obj.clear()
            continue

        if etype == "agent_step_start":
            note_val = data.get("note")
            agent_note_stack.append(note_val if isinstance(note_val, str) else None)
            continue
        if etype == "agent_step_end":
            if agent_note_stack:
                agent_note_stack.pop()
            continue

        if etype == "snapshot":
            # Authoritative snapshot reconciliation: drop objects absent or missing geometry & clear stale selections
            pending_extrude = None
            last_edit_sel_by_obj.clear()
            rel = data.get("file")
            new_geom = {}
            if isinstance(rel, str):
                snap = loader.load_snapshot(rel)
                if isinstance(snap, dict) and isinstance(snap.get("objects"), list):
                    for o in snap["objects"]:
                        if loader.budget_exhausted is not None:
                            break
                        if not isinstance(o, dict):
                            continue
                        oname = o.get("name")
                        mesh_d = o.get("mesh") if isinstance(o.get("mesh"), dict) else None
                        gfile = mesh_d.get("geometry_file") if mesh_d is not None else None
                        if isinstance(oname, str) and oname and isinstance(gfile, str):
                            parsed = loader.load_mesh(gfile)
                            if parsed is not None and _reconciles_with_meta(parsed, mesh_d):
                                new_geom[oname] = parsed
            last_geom_by_obj = new_geom
            if loader.budget_exhausted is not None:
                truncated = True
                truncation_reason = loader.budget_exhausted
                break
            continue

        if etype in ("undo", "redo"):
            pending_extrude = None
            last_edit_sel_by_obj.clear()
            continue

        if etype == "object_added":
            pending_extrude = None
            obj_name = data.get("object")
            if isinstance(obj_name, str) and obj_name:
                last_edit_sel_by_obj.pop(obj_name, None)
                mesh_info = data.get("mesh") if isinstance(data.get("mesh"), dict) else None
                gfile = mesh_info.get("geometry_file") if mesh_info is not None else None
                if isinstance(gfile, str):
                    parsed = loader.load_mesh(gfile)
                    if parsed is not None and _reconciles_with_meta(parsed, mesh_info):
                        last_geom_by_obj[obj_name] = parsed
                    else:
                        last_geom_by_obj.pop(obj_name, None)
                else:
                    last_geom_by_obj.pop(obj_name, None)
            steps.append({"seq": seq, "t": t, "actor": actor, "agent": agent,
                          "agent_note": active_agent_note, "kind": etype,
                          "object": obj_name if isinstance(obj_name, str) else None, "data": data})
            if loader.budget_exhausted is not None:
                truncated = True
                truncation_reason = loader.budget_exhausted
                break
            continue

        if etype == "object_removed":
            pending_extrude = None
            obj_name = data.get("object")
            if isinstance(obj_name, str):
                last_geom_by_obj.pop(obj_name, None)
                last_edit_sel_by_obj.pop(obj_name, None)
            steps.append({"seq": seq, "t": t, "actor": actor, "agent": agent,
                          "agent_note": active_agent_note, "kind": etype,
                          "object": obj_name if isinstance(obj_name, str) else None, "data": data})
            if loader.budget_exhausted is not None:
                truncated = True
                truncation_reason = loader.budget_exhausted
                break
            continue

        if etype == "object_renamed":
            pending_extrude = None
            old_n, new_n = data.get("from"), data.get("to")
            if isinstance(old_n, str) and isinstance(new_n, str):
                if old_n in last_geom_by_obj:
                    last_geom_by_obj[new_n] = last_geom_by_obj.pop(old_n)
                else:
                    last_geom_by_obj.pop(new_n, None)
                if old_n in last_edit_sel_by_obj:
                    last_edit_sel_by_obj[new_n] = last_edit_sel_by_obj.pop(old_n)
                else:
                    last_edit_sel_by_obj.pop(new_n, None)
            steps.append({"seq": seq, "t": t, "actor": actor, "agent": agent,
                          "agent_note": active_agent_note, "kind": etype,
                          "object": new_n if isinstance(new_n, str) else None, "data": data})
            continue

        if etype == "edit_selection_changed":
            obj_name = data.get("object")
            if isinstance(obj_name, str):
                if data.get("omitted") or not isinstance(data.get("faces"), list):
                    last_edit_sel_by_obj.pop(obj_name, None)
                else:
                    last_edit_sel_by_obj[obj_name] = data
            continue

        if etype == "operator":
            op_id = str(data.get("id") or "")
            label = str(data.get("label") or op_id)
            params = data.get("params") if isinstance(data.get("params"), dict) else {}
            obj_name = data.get("active") if isinstance(data.get("active"), str) else None
            step_entry = {
                "seq": seq,
                "t": t,
                "actor": actor,
                "agent": agent,
                "agent_note": active_agent_note,
                "kind": "operator",
                "id": op_id,
                "label": label,
                "object": obj_name,
                "param_summary": concise_op_param_text(op_id, params),
                "params": params,
            }
            raw_edit = data.get("edit")
            if isinstance(raw_edit, dict) and not raw_edit.get("omitted"):
                ed_summary = {}
                if isinstance(raw_edit.get("select_mode"), list):
                    ed_summary["select_mode"] = raw_edit["select_mode"]
                if isinstance(raw_edit.get("counts"), list):
                    ed_summary["counts"] = raw_edit["counts"]
                for rk in ("verts", "edges", "faces"):
                    if isinstance(raw_edit.get(rk), list):
                        ed_summary[rk] = raw_edit[rk]
                if ed_summary:
                    step_entry["edit_selection"] = ed_summary
            steps.append(step_entry)
            if op_id.startswith("mesh.extrude") and obj_name:
                # Distinguish absent data["edit"] from explicitly unavailable/omitted data["edit"]!
                op_edit_omitted = False
                op_edit_dict = None
                cached_edit = last_edit_sel_by_obj.get(obj_name)
                if "edit" in data:
                    op_edit = data.get("edit")
                    if isinstance(op_edit, dict) and not op_edit.get("omitted") and isinstance(op_edit.get("faces"), list):
                        sel_faces = op_edit["faces"]
                        op_edit_dict = op_edit
                    else:
                        last_edit_sel_by_obj.pop(obj_name, None)
                        sel_faces = None
                        op_edit_omitted = True
                        cached_edit = None
                else:
                    sel_faces = cached_edit.get("faces") if isinstance(cached_edit, dict) else None
                pending_extrude = {
                    "step": step_entry,
                    "object": obj_name,
                    "before_geom": last_geom_by_obj.get(obj_name),
                    "selected_faces": sel_faces,
                    "op_edit": op_edit_dict,
                    "op_edit_omitted": op_edit_omitted,
                    "cached_edit": cached_edit if isinstance(cached_edit, dict) else None,
                    "params": params,
                }
            else:
                pending_extrude = None
            continue

        if etype == "mesh_changed":
            obj_name = data.get("object") if isinstance(data.get("object"), str) else None
            before_meta = data.get("before") if isinstance(data.get("before"), dict) else None
            after_meta = data.get("after") if isinstance(data.get("after"), dict) else None

            raw_before_g = last_geom_by_obj.get(obj_name) if obj_name else None
            before_g = raw_before_g if _reconciles_with_meta(raw_before_g, before_meta) else None

            after_g = None
            gfile = data.get("geometry_file")
            if not isinstance(gfile, str) and after_meta is not None:
                gfile = after_meta.get("geometry_file")
            if isinstance(gfile, str):
                loaded_after = loader.load_mesh(gfile)
                if loaded_after is not None and _reconciles_with_meta(loaded_after, after_meta):
                    after_g = loaded_after
            if obj_name:
                if after_g is not None:
                    last_geom_by_obj[obj_name] = after_g
                else:
                    last_geom_by_obj.pop(obj_name, None)

            diff = compute_mesh_diff(before_g, after_g) if (before_g is not None and after_g is not None) else None
            lineage = None
            if (pending_extrude is not None and pending_extrude["object"] == obj_name
                    and pending_extrude["before_geom"] is not None
                    and _reconciles_with_meta(pending_extrude["before_geom"], before_meta)
                    and after_g is not None):
                b_geom = pending_extrude["before_geom"]
                lineage = compute_extrusion_lineage(
                    b_geom,
                    after_g,
                    pending_extrude["selected_faces"],
                    op_params=pending_extrude["params"],
                )
                if lineage is None and not pending_extrude.get("op_edit_omitted"):
                    cached_ed = pending_extrude.get("cached_edit")
                    if (isinstance(cached_ed, dict) and not cached_ed.get("omitted")
                            and isinstance(cached_ed.get("faces"), list)
                            and isinstance(cached_ed.get("counts"), list) and len(cached_ed["counts"]) == 3
                            and cached_ed["counts"][2] == len(b_geom[1])):
                        lineage = compute_extrusion_lineage(
                            b_geom,
                            after_g,
                            cached_ed["faces"],
                            op_params=pending_extrude["params"],
                        )
                    op_ed = pending_extrude.get("op_edit")
                    if (lineage is None and isinstance(op_ed, dict) and not op_ed.get("omitted")
                            and isinstance(op_ed.get("faces"), list)
                            and isinstance(op_ed.get("counts"), list) and len(op_ed["counts"]) == 3
                            and op_ed["counts"][0] == len(after_g[0])
                            and op_ed["counts"][2] == len(after_g[1])):
                        try:
                            cap_flags = from_ranges(op_ed["faces"], len(after_g[1]))
                            expected_caps = [i for i, flag in enumerate(cap_flags) if flag]
                        except (ValueError, TypeError):
                            expected_caps = []
                        if expected_caps:
                            try:
                                after_sigs = {frozenset(_quant(after_g[0][v]) for v in loop) for loop in after_g[1]}
                                removed_src = [
                                    i for i, loop in enumerate(b_geom[1])
                                    if frozenset(_quant(b_geom[0][v]) for v in loop) not in after_sigs
                                ]
                            except (OverflowError, ValueError):
                                removed_src = []
                            if removed_src:
                                cand = compute_extrusion_lineage(
                                    b_geom,
                                    after_g,
                                    [[i, i] for i in removed_src],
                                    op_params=pending_extrude["params"],
                                )
                                if cand is not None and sorted(cand["cap_faces"]) == sorted(expected_caps):
                                    lineage = cand
                if lineage is not None:
                    pending_extrude["step"]["extrusion_lineage"] = lineage
                if diff is not None:
                    pending_extrude["step"]["mesh_diff"] = diff
                pending_extrude = None
            elif pending_extrude is not None and pending_extrude["object"] == obj_name:
                pending_extrude = None

            steps.append({
                "seq": seq,
                "t": t,
                "actor": actor,
                "agent": agent,
                "agent_note": active_agent_note,
                "kind": "mesh_changed",
                "object": obj_name,
                "mesh_diff": diff,
                "extrusion_lineage": lineage,
            })
            if loader.budget_exhausted is not None:
                truncated = True
                truncation_reason = loader.budget_exhausted
                break
            continue

        if etype in ("transform_changed", "modifiers_changed", "materials_changed", "mode_changed", "note"):
            obj_val = data.get("object") or data.get("to")
            steps.append({
                "seq": seq,
                "t": t,
                "actor": actor,
                "agent": agent,
                "agent_note": active_agent_note,
                "kind": etype,
                "object": obj_val if isinstance(obj_val, str) else None,
                "data": data,
            })

    if not truncated and loader.budget_exhausted is not None:
        truncated = True
        truncation_reason = loader.budget_exhausted
    if not truncated and reader_limit_hit[0] is not None:
        truncated = True
        truncation_reason = reader_limit_hit[0]
    if not truncated and read_problems:
        truncated = True
        truncation_reason = read_problems[0]

    return {
        "schema": "tessera_session_trace_v1",
        "session_id": meta.get("session_id"),
        "scene": meta.get("scene"),
        "status": meta.get("status"),
        "step_count": len(steps),
        "truncated": truncated,
        "truncation_reason": truncation_reason,
        "steps": steps,
    }


def _fmt_vec(vals):
    if not isinstance(vals, (list, tuple)) or not vals:
        return None
    out = []
    for v in vals:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            return None
        out.append("%.3g" % float(v))
    return "[" + ", ".join(out) + "]"


def _format_step_detail(kind, data):
    """Concise, sanitized summary of non-operator scene event payloads."""
    if not isinstance(data, dict):
        return ""
    if kind == "mode_changed":
        fr, to = data.get("from"), data.get("to")
        if isinstance(fr, str) and fr and isinstance(to, str) and to:
            return "%s -> %s" % (_clean_md(fr), _clean_md(to))
    elif kind == "transform_changed":
        before = data.get("before") if isinstance(data.get("before"), dict) else {}
        after = data.get("after") if isinstance(data.get("after"), dict) else {}
        changed = data.get("changed") if isinstance(data.get("changed"), list) else []
        parts = []
        for field in changed:
            if not isinstance(field, str):
                continue
            bv, av = before.get(field), after.get(field)
            fb, fa = _fmt_vec(bv), _fmt_vec(av)
            if fb is not None and fa is not None:
                parts.append("%s=%s -> %s" % (_clean_md(field), fb, fa))
            elif isinstance(bv, str) and isinstance(av, str):
                parts.append("%s=%s -> %s" % (_clean_md(field), _clean_md(bv), _clean_md(av)))
        return ", ".join(parts)
    elif kind == "modifiers_changed":
        before = data.get("before") if isinstance(data.get("before"), list) else []
        after = data.get("after") if isinstance(data.get("after"), list) else []
        b_names = {m.get("name"): m.get("type") for m in before if isinstance(m, dict) and isinstance(m.get("name"), str)}
        a_names = {m.get("name"): m.get("type") for m in after if isinstance(m, dict) and isinstance(m.get("name"), str)}
        parts = []
        for name, mtype in a_names.items():
            if name not in b_names:
                tag = "%s:%s" % (_clean_md(name), _clean_md(mtype)) if isinstance(mtype, str) and mtype else _clean_md(name)
                parts.append("+%s" % tag)
        for name in b_names:
            if name not in a_names:
                parts.append("-%s" % _clean_md(name))
        if not parts and a_names:
            parts = ["updated %s" % ", ".join(_clean_md(n) for n in a_names)]
        return ", ".join(parts)
    elif kind == "materials_changed":
        before = data.get("before") if isinstance(data.get("before"), list) else []
        after = data.get("after") if isinstance(data.get("after"), list) else []
        b_txt = "[" + ", ".join(_clean_md(m) if m is not None else "None" for m in before) + "]"
        a_txt = "[" + ", ".join(_clean_md(m) if m is not None else "None" for m in after) + "]"
        return "%s -> %s" % (b_txt, a_txt)
    elif kind == "object_added":
        parts = []
        otype = data.get("type")
        if isinstance(otype, str) and otype:
            parts.append(_clean_md(otype))
        mesh = data.get("mesh")
        if isinstance(mesh, dict):
            v, f = mesh.get("vertices"), mesh.get("faces")
            if (isinstance(v, int) and not isinstance(v, bool)
                    and isinstance(f, int) and not isinstance(f, bool)):
                parts.append("%dv/%df" % (v, f))
        return ", ".join(parts)
    elif kind == "object_renamed":
        fr, to = data.get("from"), data.get("to")
        if isinstance(fr, str) and fr and isinstance(to, str) and to:
            return "%s -> %s" % (_clean_md(fr), _clean_md(to))
    return ""


def _format_edit_selection(ed):
    if not isinstance(ed, dict):
        return ""
    parts = []
    modes = ed.get("select_mode")
    mode_list = [str(m) for m in modes if isinstance(m, str)] if isinstance(modes, list) else []
    if mode_list:
        parts.append("/".join(_clean_md(m) for m in mode_list))
    key_map = (("FACE", "faces"), ("EDGE", "edges"), ("VERT", "verts"))
    shown = False
    for mname, rkey in key_map:
        if (not mode_list or mname in mode_list) and isinstance(ed.get(rkey), list):
            ranges = ed[rkey]
            if len(ranges) > 6:
                rtxt = "%s... (%d ranges)" % (ranges[:6], len(ranges))
            else:
                rtxt = str(ranges)
            parts.append("%s=%s" % (rkey, _clean_md(rtxt)))
            shown = True
    if not shown and isinstance(ed.get("faces"), list):
        parts.append("faces=%s" % _clean_md(str(ed["faces"][:6])))
    counts = ed.get("counts")
    if (isinstance(counts, list) and len(counts) == 3
            and all(isinstance(c, int) and not isinstance(c, bool) for c in counts)):
        parts.append("(%dv/%de/%df)" % (counts[0], counts[1], counts[2]))
    return " ".join(parts)


def format_trace_markdown(trace, max_steps=120):
    """Render an explain_session() dict as concise Markdown with strict field sanitization."""
    trunc_note = ""
    if trace.get("truncated"):
        reason = _clean_md(trace.get("truncation_reason") or "")
        trunc_note = (" (truncated: %s)" % reason) if reason else " (truncated)"
    lines = [
        "# Session Trace: %s" % _clean_md(trace.get("session_id") or "unknown"),
        "- Scene: `%s` | Status: `%s` | Steps: %d%s" % (
            _clean_md(trace.get("scene") or "?"),
            _clean_md(trace.get("status") or "?"),
            int(trace.get("step_count") or 0),
            trunc_note,
        ),
        "",
    ]
    steps = trace.get("steps") or []
    for st in steps[:max_steps]:
        if not isinstance(st, dict):
            continue
        raw_seq = st.get("seq")
        seq_txt = str(raw_seq) if _valid_seq(raw_seq) else "?"
        who = _clean_md(st.get("actor") or "?")
        if who == "agent" and st.get("agent"):
            who = "agent:%s" % _clean_md(st["agent"])
        t_val = st.get("t")
        if (isinstance(t_val, (int, float)) and not isinstance(t_val, bool)
                and math.isfinite(float(t_val))):
            who_tag = "%s @%.2fs" % (who, float(t_val))
        else:
            who_tag = who
        kind = _clean_md(st.get("kind"))
        obj = st.get("object")
        obj_tag = (" on `%s`" % _clean_md(obj)) if obj else ""
        if kind == "operator":
            p = (" (%s)" % _clean_md(st["param_summary"])) if st.get("param_summary") else ""
            head = "- **#%s [%s]** `%s`%s%s" % (seq_txt, who_tag, _clean_md(st.get("id")), p, obj_tag)
        elif kind == "note":
            note_d = st.get("data") if isinstance(st.get("data"), dict) else {}
            head = "- **#%s [%s] NOTE:** %s" % (seq_txt, who_tag, _clean_md(note_d.get("text", "")))
        else:
            detail = _format_step_detail(kind, st.get("data"))
            d_tag = (" (%s)" % _clean_md(detail)) if detail else ""
            head = "- **#%s [%s]** `%s`%s%s" % (seq_txt, who_tag, kind, d_tag, obj_tag)
        if st.get("agent_note"):
            head += " — *%s*" % _clean_md(st["agent_note"])
        lines.append(head)
        if kind == "operator" and isinstance(st.get("edit_selection"), dict):
            sel_txt = _format_edit_selection(st["edit_selection"])
            if sel_txt:
                lines.append("  - sel: %s" % sel_txt)
        diff = st.get("mesh_diff")
        if isinstance(diff, dict):
            if diff.get("displacement_available"):
                mean_d = diff.get("mean_displacement")
                if (isinstance(mean_d, (int, float)) and not isinstance(mean_d, bool)
                        and math.isfinite(float(mean_d))):
                    disp_txt = ", index_moved=%d (mean %.4g, max %.4g)" % (
                        diff["moved_verts"], float(mean_d), diff["max_displacement"])
                else:
                    disp_txt = ", index_moved=%d (max %.4g)" % (diff["moved_verts"], diff["max_displacement"])
            else:
                disp_txt = ""
            bbox_txt = ""
            bb_b = diff.get("bbox_before")
            bb_a = diff.get("bbox_after")
            if (isinstance(bb_b, dict) and isinstance(bb_a, dict)
                    and bb_b.get("size") != bb_a.get("size")):
                fb = _fmt_vec(bb_b.get("size"))
                fa = _fmt_vec(bb_a.get("size"))
                if fb is not None and fa is not None:
                    bbox_txt = ", bbox %s -> %s" % (fb, fa)
            lines.append("  - mesh: verts %d -> %d (%+d), faces %d -> %d (%+d)%s%s" % (
                diff["verts_before"], diff["verts_after"], diff["delta_verts"],
                diff["faces_before"], diff["faces_after"], diff["delta_faces"], disp_txt, bbox_txt,
            ))
        lin = st.get("extrusion_lineage")
        if isinstance(lin, dict):
            lines.append("  - extrude lineage: source_faces=%s -> cap_faces=%s, wall_faces=%s, vec=%s, dist=%.4g (along_normal=%.4g)" % (
                lin["source_faces"], lin["cap_faces"], lin["wall_faces"],
                lin["extrude_vector"], lin["distance"], lin["along_normal"],
            ))
    if len(steps) > max_steps:
        lines.append("- ... (%d more steps omitted; use `--json` for full trace)" % (len(steps) - max_steps))
    return "\n".join(lines)


MAX_EMBEDDED_TRACE_BYTES = 32768


def build_embedded_trace_payload(session_dir, object_name=None, max_bytes=MAX_EMBEDDED_TRACE_BYTES):
    """Build a bounded UTF-8 JSON payload for embedding in FBX/glTF/USD custom properties.

    Returns ``(trace_dict, json_string)`` guaranteed to be valid JSON <= ``max_bytes`` bytes.
    """
    trace = explain_session(session_dir)
    md = format_trace_markdown(trace)
    payload = {
        "schema": "tessera_embedded_trace_v1",
        "session_id": trace.get("session_id"),
        "scene": trace.get("scene"),
        "status": trace.get("status"),
        "object": object_name,
        "step_count": int(trace.get("step_count") or 0),
        "embedded_truncated": False,
        "trace_md": md,
    }
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    limit = max(256, int(max_bytes))
    if len(raw.encode("utf-8")) <= limit:
        return trace, raw
    payload["embedded_truncated"] = True
    suffix = "\n... (truncated)"
    lo, hi = 0, len(md)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        payload["trace_md"] = (md[:mid] + suffix) if mid > 0 else suffix.lstrip("\n")
        cand = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        if len(cand.encode("utf-8")) <= limit:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    if not best:
        payload["trace_md"] = ""
        best = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return trace, best
