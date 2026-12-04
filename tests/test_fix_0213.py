"""Behavioral regression tests for 0.2.13 (closing all 5 Codex 0.2.12 findings)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _extruded_cube_geom, _make_obj, _op_stub, _ObjList, _unit_cube_geom
from tessera_recorder import blender_scene as bs, explain as ex, replay as rp, replay_blender as rb


def _with_edges(g):
    edge_set = set()
    for st, sz in zip(g["face_starts"], g["face_sizes"]):
        loop = g["corners"][st:st + sz]
        for k in range(sz):
            a, b = loop[k], loop[(k + 1) % sz]
            edge_set.add((a, b) if a < b else (b, a))
    edges_flat = []
    for a, b in sorted(edge_set):
        edges_flat.extend([a, b])
    return dict(g, edges=edges_flat)


# --------------------------------------------------------------------------- #1: Octahedron BEVEL modifier & mesh.bevel operator

def test_bevel_octahedron_modifier_and_operator_refused_before_call(tmp_path):
    # Regular octahedron: V=6, E=12, F=8, C=24 -> BEVEL(segments=1) -> ARRAY(64) -> ARRAY(64) -> ARRAY(3)
    # Actual = 24 * 64 * 64 * 3 = 294,912 > 250,000 -> MUST BE REFUSED!
    specs = [
        {"name": "Bev", "type": "BEVEL", "settings": {"segments": 1}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A3", "type": "ARRAY", "settings": {"count": 3}},
    ]
    est, err = rp.estimate_modifier_vertices(6, specs, limit=250000, base_edges=12, base_faces=8, base_corners=24)
    assert est > 250000 and err is not None

    # Also verify Edit Mode mesh.bevel operator refused BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 40001)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    octa = _make_obj("Octa", verts=6, edges=12, polys=8, loops=24, mode="EDIT", scene=scene)
    octa.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A3", type="ARRAY", count=3, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([octa])
    vl = SimpleNamespace(objects=SimpleNamespace(active=octa))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[octa]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(bevel=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.bevel", "params": {"segments": 1}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #2: Object Mode primitive creation includes existing evaluated total

def test_object_mode_primitive_cube_add_refused_when_evaluated_scene_at_cap(tmp_path):
    # Existing mesh: 1,000 verts -> ARRAY(50) -> ARRAY(5) = 250,000 evaluated; cube adds 8 -> 250,008 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 40002)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    existing = _make_obj("Full", verts=1000, edges=2000, polys=1000, loops=4000, mode="OBJECT", scene=scene)
    existing.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=50, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=5, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([existing])
    vl = SimpleNamespace(objects=SimpleNamespace(active=existing))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[existing]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(primitive_cube_add=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.primitive_cube_add", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3: mesh.quads_convert_to_tris projected through SUBSURF -> ARRAY

def test_quads_convert_to_tris_refused_before_call_under_subsurf_array(tmp_path):
    # Cube (8,12,6,24) + SUBSURF(4) -> ARRAY(64) -> ARRAY(2): quad eval = 196,864, tri eval = 295,168 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 40003)
    sub_rna = SimpleNamespace(properties=[
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ])
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="EDIT", scene=scene)
    cube.modifiers = [
        SimpleNamespace(name="Sub", type="SUBSURF", levels=4, render_levels=4, bl_rna=sub_rna),
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=2, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([cube])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cube))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(quads_convert_to_tris=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.quads_convert_to_tris", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #4: mesh.spin omitting steps uses Blender default 12 & refuses before _call()

def test_spin_omitted_steps_uses_default_12_and_refused_before_call(tmp_path):
    # 100 verts + ARRAY(64) -> ARRAY(4), mesh.spin omitting steps -> 100*(1+12)*256 = 332,800 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 40004)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj = _make_obj("SpinObj", verts=100, edges=100, polys=0, loops=0, mode="EDIT", scene=scene)
    obj.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=4, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    called = []
    spin_stub = _op_stub(called)
    spin_stub.get_rna_type = lambda: SimpleNamespace(
        properties=[SimpleNamespace(identifier="steps", type="INT", default=12, is_readonly=False)]
    )
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(spin=spin_stub)),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.spin", "params": {"dupli": True, "angle": 1.5708}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #5: explain.py reconciles after_meta digest & counts before diff/lineage/cache

def test_explain_after_digest_and_count_mismatches_suppress_output_and_cache(tmp_path):
    cube_full = _with_edges(_unit_cube_geom())
    ext_full = _with_edges(_extruded_cube_geom(0.5))
    d0 = bs.geometry_digest(cube_full)
    d1 = bs.geometry_digest(ext_full)
    wrong_d1 = "0" * 16 if d1 != "0" * 16 else "1" * 16

    for mode, bad_after in (
        ("bad_digest", {"vertices": 12, "faces": 10, "digest": wrong_d1, "geometry_file": "geometry/g1.json"}),
        ("bad_counts", {"vertices": 99, "faces": 99, "digest": d1, "geometry_file": "geometry/g1.json"}),
    ):
        sdir = tmp_path / mode
        (sdir / "geometry").mkdir(parents=True)
        (sdir / "snapshots").mkdir(parents=True)
        (sdir / "geometry" / "g0.json").write_text(json.dumps(cube_full), encoding="utf-8")
        (sdir / "geometry" / "g1.json").write_text(json.dumps(ext_full), encoding="utf-8")
        (sdir / "snapshots" / "0000.json").write_text(json.dumps({
            "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "digest": d0, "geometry_file": "geometry/g0.json"}}]
        }), encoding="utf-8")
        (sdir / "session.json").write_text(json.dumps({
            "format": "tessera-session", "format_version": 2, "session_id": mode,
            "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
        }), encoding="utf-8")
        events = [
            {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
            {"seq": 1, "t": 0.1, "type": "edit_selection_changed", "actor": "human", "data": {"object": "Cube", "faces": [[1, 1]]}},
            {"seq": 2, "t": 0.2, "type": "operator", "actor": "human",
             "data": {"id": "mesh.extrude_region_move", "active": "Cube",
                      "params": {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}}},
            # Contradictory after metadata -> must suppress diff, lineage, AND must NOT cache bad after geometry!
            {"seq": 3, "t": 0.3, "type": "mesh_changed", "actor": "human",
             "data": {"object": "Cube", "before": {"vertices": 8, "faces": 6, "digest": d0}, "after": bad_after}},
            # Subsequent valid mesh_changed must see NO cached before geometry from seq 3 -> diff is None!
            {"seq": 4, "t": 0.4, "type": "mesh_changed", "actor": "human",
             "data": {"object": "Cube", "before": {"vertices": 12, "faces": 10, "digest": d1},
                      "after": {"vertices": 12, "faces": 10, "digest": d1, "geometry_file": "geometry/g1.json"}}},
        ]
        (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

        trace = ex.explain_session(sdir)
        op2 = next(s for s in trace["steps"] if s["seq"] == 2)
        mc3 = next(s for s in trace["steps"] if s["seq"] == 3)
        mc4 = next(s for s in trace["steps"] if s["seq"] == 4)
        assert "extrusion_lineage" not in op2, mode
        assert mc3["mesh_diff"] is None and mc3["extrusion_lineage"] is None, mode
        assert mc4["mesh_diff"] is None, f"{mode}: contradictory after geometry must not be cached"
