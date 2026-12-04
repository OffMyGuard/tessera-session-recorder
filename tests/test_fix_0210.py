"""Behavioral regression tests for 0.2.10 (closing all 7 Codex 0.2.9 findings)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tessera_recorder import explain as ex
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb
from test_addon_fake_bpy import addon  # noqa: F401
from tests.test_fix_029 import _extruded_cube_geom, _make_obj, _op_stub, _ObjList, _unit_cube_geom


# --------------------------------------------------------------------------- #1: WIREFRAME(use_boundary=True) on single quad

def test_wireframe_boundary_quad_triangulate_subsurf_array_refused(tmp_path):
    # Single quad (4,4,1,4) -> WIREFRAME(use_replace=True, use_boundary=True) -> TRIANGULATE -> SUBSURF(1) -> ARRAY(64)*ARRAY(64)
    # Actual = 393,216 > 250,000 -> MUST BE REFUSED!
    specs = [
        {"name": "Wire", "type": "WIREFRAME", "settings": {"use_replace": True, "use_boundary": True}},
        {"name": "Tri", "type": "TRIANGULATE", "settings": {}},
        {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 1, "render_levels": 1}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 64}},
    ]
    est, err = rp.estimate_modifier_vertices(4, specs, limit=250000, base_edges=4, base_faces=1, base_corners=4)
    assert est >= 393216 and err is not None

    # Also verify through BlenderReplayer._evaluated_scene_problem (modifier-application path)
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 10001)
    quad = _make_obj("Quad", verts=4, edges=4, polys=1, loops=4, mode="OBJECT", scene=scene)
    scene.objects = _ObjList([quad])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[quad]),
        context=SimpleNamespace(scene=scene, view_layer=SimpleNamespace(objects=SimpleNamespace(active=quad))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    assert replayer._evaluated_scene_problem(override_obj=quad, override_mods=specs) is not None


# --------------------------------------------------------------------------- #2: mesh.bridge_edge_loops(number_cuts=16) refused before _call()

def test_bridge_edge_loops_cuts_refused_before_call(tmp_path):
    # V=16, E=16, F=0, C=0 + ARRAY(64)->ARRAY(32) + mesh.bridge_edge_loops(number_cuts=16) -> > 250k -> REFUSED!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 10002)
    obj = _make_obj("Loops", verts=16, edges=16, polys=0, loops=0, mode="EDIT", scene=scene)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=32, bl_rna=arr_rna),
    ]
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(bridge_edge_loops=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.bridge_edge_loops", "params": {"number_cuts": 16, "use_merge": False}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3, #4, #5, #6: strict explain.py provenance, lifecycle, diff, validation

def test_extrusion_lineage_rejects_unchanged_mesh_and_malformed_geometry():
    cube = _unit_cube_geom()
    # #3: Unchanged mesh must return None (NEVER classify existing top face as cap!)
    assert ex.compute_extrusion_lineage(
        cube, cube, [[0, 0]], {"TRANSFORM_OT_translate": {"value": [0, 0, 1]}}
    ) is None

    # #5: Reordered/topology-changed mesh reports displacement_available=False (no bogus moved_verts)
    ext = _extruded_cube_geom(0.5)
    diff = ex.compute_mesh_diff(cube, ext)
    assert diff is not None
    assert diff["displacement_available"] is False
    assert diff["moved_verts"] is None
    assert diff["delta_verts"] == 4 and diff["delta_faces"] == 4

    # #6: Out-of-range, negative corner, or NaN geometry rejected cleanly without crash
    bad_idx = dict(cube, corners=[-1] + cube["corners"][1:])
    assert ex.compute_mesh_diff(bad_idx, cube) is None
    bad_nan = dict(cube, vertices=[float("nan")] + cube["vertices"][1:])
    assert ex.compute_mesh_diff(bad_nan, cube) is None


def test_explain_lifecycle_nested_agent_notes_and_md_sanitization(tmp_path):
    cube = _unit_cube_geom()
    ext = _extruded_cube_geom(0.5)
    sdir = tmp_path / "lifecycle"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "geometry" / "g0.json").write_text(json.dumps(cube), encoding="utf-8")
    (sdir / "geometry" / "g1.json").write_text(json.dumps(ext), encoding="utf-8")
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "geometry_file": "geometry/g0.json"}}]
    }), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "life\ninjected",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.1, "type": "agent_step_start", "actor": "agent", "agent": "a1", "data": {"step": 1, "note": "outer_note"}},
        {"seq": 2, "t": 0.2, "type": "agent_step_start", "actor": "agent", "agent": "a1", "data": {"step": 2, "note": "inner_note"}},
        {"seq": 3, "t": 0.3, "type": "agent_step_end", "actor": "agent", "agent": "a1", "data": {"step": 2}},
        # Intervening non-extrusion op must invalidate pending_extrude!
        {"seq": 4, "t": 0.4, "type": "edit_selection_changed", "actor": "agent", "agent": "a1",
         "data": {"object": "Cube", "faces": [[1, 1]]}},
        {"seq": 5, "t": 0.5, "type": "operator", "actor": "agent", "agent": "a1",
         "data": {"id": "mesh.extrude_region_move", "active": "Cube", "params": {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}}},
        {"seq": 6, "t": 0.6, "type": "operator", "actor": "agent", "agent": "a1",
         "data": {"id": "mesh.subdivide", "active": "Cube", "params": {}}},
        {"seq": 7, "t": 0.7, "type": "mesh_changed", "actor": "agent", "agent": "a1",
         "data": {"object": "Cube", "geometry_file": "geometry/g1.json"}},
        {"seq": 8, "t": 0.8, "type": "note", "actor": "human", "data": {"text": "line1\n- forged_row"}},
        {"seq": 9, "t": 0.9, "type": "agent_step_end", "actor": "agent", "agent": "a1", "data": {"step": 1}},
    ]
    (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    trace = ex.explain_session(sdir)
    # Outer agent note preserved after inner step ended!
    op_extrude = next(s for s in trace["steps"] if s.get("seq") == 5)
    assert op_extrude["agent_note"] == "outer_note"
    # Intervening mesh.subdivide cleared pending_extrude so seq 7 did NOT attach lineage to seq 5!
    assert "extrusion_lineage" not in op_extrude

    md = ex.format_trace_markdown(trace)
    assert "\n- forged_row" not in md
    assert "# Session Trace: life injected" in md


# --------------------------------------------------------------------------- #7: Return to My Scene cancels queued scrub & requires window

def test_return_scene_cancels_queued_scrub_and_requires_window(addon):
    from test_addon_fake_bpy import op
    a = addon
    ui = a.mod.ui
    my_scene = SimpleNamespace(name="Replay Work")
    replay_scene = SimpleNamespace(name="Replay 1")
    a.bpy.data.scenes = SimpleNamespace(get=lambda n: {"Replay Work": my_scene, "Replay 1": replay_scene}.get(n))

    btn = op(ui.TESSERA_RECORDER_OT_return_scene)

    # No active window -> CANCELLED (does not claim success or crash, preserves pending state)
    ui._REPLAY["prev_scene"] = "Replay Work"
    ui._REPLAY["pending"] = 42
    ui._REPLAY["recheck"] = True
    ui._REPLAY["at"] = 5
    ctx_no_win = SimpleNamespace(window=None, scene=replay_scene, window_manager=a.bpy.context.window_manager)
    assert btn.execute(ctx_no_win) == {"CANCELLED"}
    assert ui._REPLAY["pending"] == 42

    # Active window -> switches back, cancels queued scrub, and syncs slider to _REPLAY["at"]
    win = SimpleNamespace(scene=replay_scene)
    wm = a.bpy.context.window_manager
    wm.tessera_replay_step = 99
    ctx = SimpleNamespace(window=win, scene=replay_scene, window_manager=wm)
    assert btn.execute(ctx) == {"FINISHED"}
    assert win.scene is my_scene
    assert ui._REPLAY["pending"] is None
    assert ui._REPLAY["recheck"] is False
    assert wm.tessera_replay_step == 5
