"""Behavioral regression tests for 0.2.12 (closing all 6 Codex 0.2.11 findings)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import fake_bpy
from test_addon_fake_bpy import addon, op  # noqa: F401
from tests.test_fix_029 import _extruded_cube_geom, _make_obj, _op_stub, _ObjList, _unit_cube_geom
from tessera_recorder import blender_scene as bs, explain as ex, replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: ARRAY start_cap / end_cap refused fail-closed

def test_array_cap_objects_refused_in_modifier_problem_and_estimator():
    spec_start = {"name": "Arr1", "type": "ARRAY", "settings": {"count": 2, "start_cap": {"object": "B"}}}
    spec_end = {"name": "Arr2", "type": "ARRAY", "settings": {"count": 2, "end_cap": {"object": "B"}}}
    assert rp.modifier_problem(spec_start) is not None
    assert rp.modifier_problem(spec_end) is not None

    _est, err = rp.estimate_modifier_vertices(
        8,
        [spec_start, {"name": "A2", "type": "ARRAY", "settings": {"count": 64}},
         {"name": "A3", "type": "ARRAY", "settings": {"count": 64}}],
        limit=250000, base_edges=12, base_faces=6, base_corners=24,
    )
    assert err is not None and "cap" in err.lower()


# --------------------------------------------------------------------------- #2: mesh.subdivide topology-derived edge bound refused before _call()

def test_subdivide_wire_mesh_high_edges_with_array_refused_before_call(tmp_path):
    # 100 verts, 4950 edges, 0 faces + ARRAY(64) + mesh.subdivide(number_cuts=1) -> (100+4950)*64 = 323,200 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 30001)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    wire = _make_obj("Wire", verts=100, edges=4950, polys=0, loops=0, mode="EDIT", scene=scene)
    wire.modifiers = [SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna)]
    scene.objects = _ObjList([wire])
    vl = SimpleNamespace(objects=SimpleNamespace(active=wire))
    called = []
    fake_bpy_mod = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[wire]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(subdivide=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy_mod, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.subdivide", "params": {"number_cuts": 1}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3: object_added checks scene-wide cap BEFORE build_mesh() / allocation

def test_create_object_checks_scene_wide_cap_before_allocating_mesh(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 30002)
    existing = [_make_obj(f"M{i}", verts=16000, edges=0, polys=0, loops=0, mode="OBJECT", scene=scene) for i in range(15)]
    scene.objects = _ObjList(existing)

    built = []
    fake_bpy_mod = SimpleNamespace(
        data=SimpleNamespace(
            scenes=[scene],
            objects=SimpleNamespace(new=lambda name, data: built.append(("obj", name))),
            meshes=SimpleNamespace(new=lambda name: built.append(("mesh", name))),
        ),
        context=SimpleNamespace(scene=scene, view_layer=SimpleNamespace(objects=SimpleNamespace(active=None))),
        app=SimpleNamespace(background=True),
    )
    incoming_doc = {"vertices": [0.0] * (16000 * 3), "edges": [], "corners": [], "face_starts": [], "face_sizes": []}
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    sess.geometry = lambda _rel: incoming_doc
    replayer = rb.BlenderReplayer(fake_bpy_mod, sess)
    replayer.scene = scene
    replayer.build_mesh = lambda *a, **kw: built.append(("build_mesh", a))

    # 15 * 16,000 + 16,000 = 256,000 > 250,000 -> MUST ABORT BEFORE build_mesh() OR objects.new()!
    with pytest.raises(rb.ReplayAbort, match="above the replay limit"):
        replayer._create_object({
            "object": "OverflowMesh",
            "type": "MESH",
            "mesh": {"vertices": 16000, "geometry_file": "geometry/0123456789abcdef.json"},
        })
    assert built == []


# --------------------------------------------------------------------------- #4: before-state digest mismatch suppresses diff & lineage even when counts match

def test_explain_before_digest_mismatch_suppresses_diff_and_lineage(tmp_path):
    cube = _unit_cube_geom()
    ext = _extruded_cube_geom(0.5)
    # Build full valid geometry documents with edges so geometry_digest() computes an exact digest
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

    cube_full = _with_edges(cube)
    ext_full = _with_edges(ext)
    real_digest = bs.geometry_digest(cube_full)
    wrong_digest = "0" * 16 if real_digest != "0" * 16 else "1" * 16

    sdir = tmp_path / "dig_mismatch"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "geometry" / "g0.json").write_text(json.dumps(cube_full), encoding="utf-8")
    (sdir / "geometry" / "g1.json").write_text(json.dumps(ext_full), encoding="utf-8")
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "digest": real_digest, "geometry_file": "geometry/g0.json"}}]
    }), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "dm1",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.1, "type": "edit_selection_changed", "actor": "human", "data": {"object": "Cube", "faces": [[1, 1]]}},
        {"seq": 2, "t": 0.2, "type": "operator", "actor": "human",
         "data": {"id": "mesh.extrude_region_move", "active": "Cube",
                  "params": {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}}},
        # Same vertex/face counts (8, 6) but DIFFERENT digest -> MUST suppress diff AND extrusion_lineage!
        {"seq": 3, "t": 0.3, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube", "before": {"vertices": 8, "faces": 6, "digest": wrong_digest},
                  "after": {"geometry_file": "geometry/g1.json"}}},
    ]
    (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    trace = ex.explain_session(sdir)
    op2 = next(s for s in trace["steps"] if s["seq"] == 2)
    mc3 = next(s for s in trace["steps"] if s["seq"] == 3)
    assert "extrusion_lineage" not in op2
    assert mc3["mesh_diff"] is None and mc3["extrusion_lineage"] is None


# --------------------------------------------------------------------------- #5: Consistent budget exhaustion reporting (reader scan limit & final object_added)

def test_explain_budget_exhaustion_reports_truncated_on_scan_limit_and_final_object_added(tmp_path):
    cube = _unit_cube_geom()
    sdir = tmp_path / "eof_budget"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "geometry" / "g0.json").write_text(json.dumps(cube), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "eof1",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "note", "actor": "human", "data": {"text": "n0"}},
        {"seq": 1, "t": 0.1, "type": "note", "actor": "human", "data": {"text": "n1"}},
        {"seq": 2, "t": 0.2, "type": "object_added", "actor": "human",
         "data": {"object": "FinalCube", "mesh": {"geometry_file": "geometry/g0.json"}}},
    ]
    (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    # Case A: final object_added exhausts max_geom_files=0 -> MUST report truncated=True at EOF!
    t_eof = ex.explain_session(sdir, max_geom_files=0)
    assert t_eof["truncated"] is True
    assert "geometry file limit" in (t_eof["truncation_reason"] or "")

    # Case B: scanned-line limit exceeded with default strict=True -> MUST return truncated trace (NOT raise ValueError!)
    t_lines = ex.explain_session(sdir, max_scan_lines=1)
    assert t_lines["truncated"] is True
    assert "scanned line limit" in (t_lines["truncation_reason"] or "")


# --------------------------------------------------------------------------- #6: Replay panel draw() shows Return button with new name after renaming original & replay scenes

def test_replay_panel_draw_shows_return_button_after_renaming_both_scenes(addon):
    a = addon
    ui = a.mod.ui

    class _SceneList(list):
        def get(self, name, default=None):
            for s in self:
                if s.name == name:
                    return s
            return default

    orig_scene = SimpleNamespace(name="WorkScene", as_pointer=lambda: 60001)
    replay_scene = SimpleNamespace(name="Replay 1", as_pointer=lambda: 60002)
    a.bpy.data.scenes = _SceneList([orig_scene, replay_scene])

    ui._REPLAY.update(
        dir="/tmp/sess",
        summary={"result": "matched", "snapshots_matched": 1, "snapshots_checked": 1, "steps": 2, "ok": 2, "diverged": 0, "skipped": 0},
        scene=replay_scene.name,
        scene_id=ui._scene_id(replay_scene),
        prev_scene=orig_scene.name,
        prev_scene_id=ui._scene_id(orig_scene),
        steps=(0, 1),
        at=1,
        first_seq=0,
        last_seq=1,
        labels={0: ("start", "person", None), 1: ("end", "person", None)},
        rows={0: {"status": "ok", "action": "verified"}, 1: {"status": "ok", "action": "verified"}},
    )

    # Rename BOTH scenes!
    orig_scene.name = "RenamedBossScene"
    replay_scene.name = "RenamedReplayView"
    a.bpy.context.scene = replay_scene

    layout = fake_bpy.Layout()
    panel = op(ui.TESSERA_RECORDER_PT_replay)
    panel.layout = layout
    panel.draw(a.bpy.context)
    assert any("Return to RenamedBossScene" in txt for txt in layout.texts), layout.texts
