"""Behavioral tests for per-step Edit Mode geometry capture and legible trace formatting."""
import json

from test_addon_fake_bpy import add_cube, addon, prefs  # noqa: F401
from tessera_recorder import blender_scene as bs
from tessera_recorder import explain as ex
from tessera_recorder.recorder import Recorder
from tessera_recorder.reader import iter_events


def _edges_from_faces(faces):
    seen = set()
    edges = []
    for loop in faces:
        m = len(loop)
        for i in range(m):
            a, b = loop[i], loop[(i + 1) % m]
            pair = (a, b) if a < b else (b, a)
            if pair not in seen:
                seen.add(pair)
                edges.extend((a, b))
    return edges


def _make_mesh(verts, faces):
    flat = [float(c) for v in verts for c in v]
    corners = [v for loop in faces for v in loop]
    starts, sizes = [], []
    off = 0
    for loop in faces:
        starts.append(off)
        sizes.append(len(loop))
        off += len(loop)
    doc = {
        "vertices": flat,
        "edges": _edges_from_faces(faces),
        "corners": corners,
        "face_starts": starts,
        "face_sizes": sizes,
    }
    return doc, bs.geometry_digest(doc)


def _cube_geom():
    verts = [
        (-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
        (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1),
    ]
    faces = [
        (0, 3, 2, 1),  # bottom -Z
        (4, 5, 6, 7),  # top +Z (index 1)
        (0, 1, 5, 4),  # -Y
        (1, 2, 6, 5),  # +X
        (2, 3, 7, 6),  # +Y
        (3, 0, 4, 7),  # -X
    ]
    return _make_mesh(verts, faces), verts, faces


def _extrude_top(verts, faces, src_face_idx, dz):
    loop = faces[src_face_idx]
    base = len(verts)
    new_verts = list(verts) + [(verts[v][0], verts[v][1], verts[v][2] + dz) for v in loop]
    cap_loop = tuple(base + i for i in range(len(loop)))
    new_faces = [f for idx, f in enumerate(faces) if idx != src_face_idx]
    cap_idx = len(new_faces)
    new_faces.append(cap_loop)
    m = len(loop)
    for i in range(m):
        a, b = loop[i], loop[(i + 1) % m]
        ca, cb = cap_loop[i], cap_loop[(i + 1) % m]
        new_faces.append((a, b, cb, ca))
    return _make_mesh(new_verts, new_faces), new_verts, new_faces, cap_idx


def test_recorder_emits_per_step_mesh_changed_in_edit_mode(tmp_path):
    (g0, d0), v0, f0 = _cube_geom()
    (g1, d1), v1, f1, cap1 = _extrude_top(v0, f0, 1, 0.8)
    (g2, d2), v2, f2, cap2 = _extrude_top(v1, f1, cap1, 1.2)
    geom_by_digest = {d0: g0, d1: g1, d2: g2}

    cur = {
        "mode": "OBJECT",
        "active": "Cube",
        "selected": ["Cube"],
        "objects": {
            1: {
                "name": "Cube", "type": "MESH", "data": "Cube", "parent": None, "editing": False,
                "location": [0.0, 0.0, 0.0], "rotation_mode": "XYZ", "rotation": [0.0, 0.0, 0.0],
                "scale": [1.0, 1.0, 1.0], "materials": [], "modifiers": [],
                "mesh": {"vertices": 8, "edges": 12, "faces": 6, "digest": d0},
            }
        },
        "edit": None,
    }
    ops = []

    rec = Recorder(
        scene_state=lambda: cur,
        operators=lambda: list(ops),
        snapshot=lambda include_geo, cap: {
            "scene": "Scene",
            "objects": [{"name": "Cube", "type": "MESH", "mesh": dict(cur["objects"][1]["mesh"])}],
        },
        geometry=lambda name, dig: geom_by_digest.get(dig),
    )
    folder = rec.start(tmp_path, scene_name="Scene")

    # Enter Edit Mode (mesh unchanged)
    cur["mode"] = "EDIT"
    cur["objects"][1]["editing"] = True
    cur["edit"] = {"object": "Cube", "select_mode": ["FACE"], "counts": [8, 12, 6],
                   "verts": [[4, 7]], "edges": [[4, 7]], "faces": [[1, 1]]}
    ops.append({"key": 1, "id": "object.editmode_toggle", "name": "Edit Mode", "params": {}})
    rec.tick()

    # First extrusion (+0.8m Z) while staying in Edit Mode
    cur["objects"][1]["mesh"] = {"vertices": len(v1), "edges": len(g1["edges"]) // 2, "faces": len(f1), "digest": d1}
    cur["edit"] = {"object": "Cube", "select_mode": ["FACE"], "counts": [len(v1), len(g1["edges"]) // 2, len(f1)],
                   "verts": [[8, 11]], "edges": [], "faces": [[cap1, cap1]]}
    ops.append({"key": 2, "id": "mesh.extrude_region_move", "name": "Extrude",
                "params": {"TRANSFORM_OT_translate": {"value": [0.0, 0.0, 0.0]}}})
    rec.tick()

    # Second extrusion (+1.2m Z) immediately after, still in Edit Mode
    cur["objects"][1]["mesh"] = {"vertices": len(v2), "edges": len(g2["edges"]) // 2, "faces": len(f2), "digest": d2}
    cur["edit"] = {"object": "Cube", "select_mode": ["FACE"], "counts": [len(v2), len(g2["edges"]) // 2, len(f2)],
                   "verts": [[12, 15]], "edges": [], "faces": [[cap2, cap2]]}
    ops.append({"key": 3, "id": "mesh.extrude_region_move", "name": "Extrude",
                "params": {"TRANSFORM_OT_translate": {"value": [0.0, 0.0, 0.0]}}})
    rec.tick()

    rec.stop()

    evs = list(iter_events(folder))
    mesh_events = [e for e in evs if e["type"] == "mesh_changed"]
    assert len(mesh_events) == 2
    assert mesh_events[0]["data"]["before"]["vertices"] == 8 and mesh_events[0]["data"]["after"]["vertices"] == 12
    assert mesh_events[1]["data"]["before"]["vertices"] == 12 and mesh_events[1]["data"]["after"]["vertices"] == 16
    assert mesh_events[0]["data"]["after"].get("geometry_file")
    assert mesh_events[1]["data"]["after"].get("geometry_file")

    trace = ex.explain_session(folder)
    ext_steps = [s for s in trace["steps"] if s.get("kind") == "operator" and s.get("id") == "mesh.extrude_region_move"]
    assert len(ext_steps) == 2
    assert ext_steps[0]["extrusion_lineage"]["distance"] == 0.8
    assert ext_steps[0]["extrusion_lineage"]["extrude_vector"] == [0.0, 0.0, 0.8]
    assert ext_steps[1]["extrusion_lineage"]["distance"] == 1.2
    assert ext_steps[1]["extrusion_lineage"]["extrude_vector"] == [0.0, 0.0, 1.2]

    md = ex.format_trace_markdown(trace)
    assert "OBJECT -> EDIT" in md
    assert "dist=0.8" in md
    assert "dist=1.2" in md
    assert "bbox [2, 2, 2] -> [2, 2, 2.8]" in md
    assert "bbox [2, 2, 2.8] -> [2, 2, 4]" in md


def test_legible_trace_params_and_markdown_sanitization(tmp_path):
    (g0, d0), v0, f0 = _cube_geom()
    (g1, d1), v1, f1, cap1 = _extrude_top(v0, f0, 1, 0.5)
    sdir = tmp_path / "sess"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "geometry" / f"{d0}.json").write_text(json.dumps(g0), encoding="utf-8")
    (sdir / "geometry" / f"{d1}.json").write_text(json.dumps(g1), encoding="utf-8")
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "digest": d0,
                                                              "geometry_file": f"geometry/{d0}.json"}}]
    }), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "legible1",
        "scene": "Scene", "status": "complete", "segments": ["events-0000.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.1, "type": "mode_changed", "actor": "human",
         "data": {"from": "OBJECT\n- forged_row", "to": "EDIT", "object": "Cube"}},
        {"seq": 2, "t": 0.2, "type": "operator", "actor": "human",
         "data": {"id": "mesh.select_mode", "active": "Cube", "params": {"type": "FACE"}}},
        # Post-modal Blender 5.0 E-drag (value=[0,0,0] and edit already holds cap face)
        {"seq": 3, "t": 0.3, "type": "operator", "actor": "human",
         "data": {"id": "mesh.extrude_region_move", "active": "Cube",
                  "edit": {"object": "Cube", "select_mode": ["FACE"], "counts": [12, 20, 10], "faces": [[cap1, cap1]]},
                  "params": {"TRANSFORM_OT_translate": {"value": [0.0, 0.0, 0.0]}}}},
        {"seq": 4, "t": 0.4, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube", "before": {"vertices": 8, "faces": 6, "digest": d0},
                  "after": {"vertices": 12, "faces": 10, "digest": d1, "geometry_file": f"geometry/{d1}.json"}}},
        {"seq": 5, "t": 0.5, "type": "operator", "actor": "human",
         "data": {"id": "mesh.inset", "active": "Cube",
                  "params": {"thickness": 0.15, "depth": 4.286848, "use_outset": True}}},
        {"seq": 6, "t": 0.6, "type": "transform_changed", "actor": "human",
         "data": {"object": "Cube", "changed": ["location", "scale"],
                  "before": {"location": [0.0, 0.0, 0.0], "scale": [1.0, 1.0, 1.0]},
                  "after": {"location": [2.0, 0.0, 0.0], "scale": [1.5, 1.5, 1.5]}}},
        {"seq": 7, "t": 0.7, "type": "object_renamed", "actor": "human",
         "data": {"from": "Cube", "to": "Pillar\n- forged_row"}},
        {"seq": 8, "t": 0.8, "type": "modifiers_changed", "actor": "human",
         "data": {"object": "Pillar", "before": [], "after": [{"name": "Sub\n- forged_row", "type": "SUBSURF"}]}},
    ]
    (sdir / "events-0000.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    trace = ex.explain_session(sdir)
    md = ex.format_trace_markdown(trace)

    assert "\n- forged_row" not in md
    assert "type=FACE" in md
    assert "thickness=0.15, depth=4.29, outset" in md
    assert "location=[0, 0, 0] -> [2, 0, 0], scale=[1, 1, 1] -> [1.5, 1.5, 1.5]" in md
    assert "dist=0.5" in md
    assert "+Sub - forged_row:SUBSURF" in md
    assert "@0.30s" in md
    assert "sel: FACE faces=[[5, 5]] (12v/20e/10f)" in md
    assert ex.concise_op_param_text("mesh.spin", {"steps": 12, "angle": 3.14159, "release_confirm": False}) == "steps=12, angle=3.14"

    # Embedded trace payload: valid JSON, bounded, and clean truncation
    _, raw_full = ex.build_embedded_trace_payload(sdir, object_name="Cube")
    parsed_full = json.loads(raw_full)
    assert parsed_full["schema"] == "tessera_embedded_trace_v1"
    assert parsed_full["object"] == "Cube"
    assert parsed_full["embedded_truncated"] is False
    assert "dist=0.5" in parsed_full["trace_md"]

    _, raw_small = ex.build_embedded_trace_payload(sdir, object_name="Cube", max_bytes=320)
    assert len(raw_small.encode("utf-8")) <= 320
    parsed_small = json.loads(raw_small)
    assert parsed_small["embedded_truncated"] is True
    assert parsed_small["trace_md"].endswith("(truncated)")


def test_embed_trace_on_objects_opt_in_only(addon, tmp_path, monkeypatch):  # noqa: F811
    """Default embed_trace_on_objects=False writes nothing; True attaches tessera_trace on stop()."""
    a = addon
    cube = add_cube(a)
    a.bpy.context.view_layer.objects.active = cube
    fake_props = {}
    monkeypatch.setattr(cube.__class__, "__setitem__", lambda self, k, v: fake_props.__setitem__((self.name, k), v), raising=False)
    monkeypatch.setattr(cube.__class__, "__getitem__", lambda self, k: fake_props[(self.name, k)], raising=False)

    rec_root = tmp_path / "rec"
    rec_root.mkdir()

    # Default OFF: stop() must NOT write custom properties
    a.mod.capture.start(str(rec_root))
    a.mod.capture.stop()
    assert (cube.name, "tessera_trace") not in fake_props

    # Opt-in ON: stop() writes tessera_session_id + tessera_trace JSON
    prefs(a).embed_trace_on_objects = True
    a.mod.capture.start(str(rec_root))
    a.mod.capture.stop()
    assert (cube.name, "tessera_session_id") in fake_props
    assert (cube.name, "tessera_trace") in fake_props
    embedded = json.loads(fake_props[(cube.name, "tessera_trace")])
    assert embedded["schema"] == "tessera_embedded_trace_v1"
    assert embedded["object"] == cube.name
