"""Behavioral regression tests for 0.2.11 (closing all 9 Codex 0.2.10 findings)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from test_addon_fake_bpy import addon, op  # noqa: F401
from tests.test_fix_029 import _extruded_cube_geom, _make_obj, _op_stub, _ObjList, _unit_cube_geom
from tessera_recorder import cli, explain as ex, reader as rd, replay as rp, replay_blender as rb
from tessera_recorder.writer import UnsafePathError


# --------------------------------------------------------------------------- #1: object.join projected through active modifier stack

def test_object_join_projected_through_active_array_stack_refused_before_call(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 20001)
    arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    a = _make_obj("A", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    a.modifiers = [
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=64, bl_rna=arr_rna),
    ]
    b = _make_obj("B", verts=64, edges=96, polys=48, loops=192, mode="OBJECT", scene=scene)
    a.select_get = lambda view_layer=None: True
    b.select_get = lambda view_layer=None: True
    scene.objects = _ObjList([a, b])
    vl = SimpleNamespace(objects=SimpleNamespace(active=a))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[a, b]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(join=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    # 72 * 4096 = 294,912 > 250,000 -> MUST BE REFUSED BEFORE _call()!
    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.join", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #2: BOOLEAN modifier refused fail-closed

def test_boolean_modifier_refused_in_modifier_problem_and_budget():
    spec = {"name": "Bool", "type": "BOOLEAN", "settings": {"operation": "UNION", "object": {"object": "B"}}}
    assert rp.modifier_problem(spec) is not None
    _est, err = rp.estimate_modifier_vertices(
        8,
        [spec, {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
         {"name": "A2", "type": "ARRAY", "settings": {"count": 64}}],
        limit=250000, base_edges=12, base_faces=6, base_corners=24,
    )
    assert err is not None and "BOOLEAN" in err


# --------------------------------------------------------------------------- #3: Extrusion walls require cyclic connectivity & 1:1 uniqueness

def test_extrusion_lineage_rejects_bowtie_wall_and_duplicate_wall():
    cube = _unit_cube_geom()
    valid_ext = _extruded_cube_geom(0.5)
    # Sanity check: valid extrusion succeeds
    lin = ex.compute_extrusion_lineage(cube, valid_ext, [[1, 1]], {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}})
    assert lin is not None and len(lin["cap_faces"]) == 1 and len(lin["wall_faces"]) == 4

    # Corrupt first wall quad (face index 6) from cyclic (a,b,B,A) -> bow-tie (a,B,b,A) (same vertex set, invalid edges!)
    bowtie = {k: list(v) if isinstance(v, list) else v for k, v in valid_ext.items()}
    st = bowtie["face_starts"][6]
    a, b, B, A = bowtie["corners"][st:st + 4]
    bowtie["corners"][st:st + 4] = [a, B, b, A]
    assert ex.compute_extrusion_lineage(cube, bowtie, [[1, 1]], {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}) is None

    # Duplicate an otherwise valid wall face -> must be rejected as ambiguous
    dup_wall = {k: list(v) if isinstance(v, list) else v for k, v in valid_ext.items()}
    wall_loop = dup_wall["corners"][st:st + 4]
    dup_wall["face_starts"].append(len(dup_wall["corners"]))
    dup_wall["face_sizes"].append(4)
    dup_wall["corners"].extend(wall_loop)
    assert ex.compute_extrusion_lineage(cube, dup_wall, [[1, 1]], {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}) is None


# --------------------------------------------------------------------------- #4: Unavailable selection, snapshot reconciliation, before-state & lifecycle

def test_explain_unavailable_edit_snapshot_reconcile_before_mismatch_and_lifecycle(tmp_path):
    cube = _unit_cube_geom()
    ext = _extruded_cube_geom(0.5)
    sdir = tmp_path / "reconcile"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "geometry" / "g0.json").write_text(json.dumps(cube), encoding="utf-8")
    (sdir / "geometry" / "g1.json").write_text(json.dumps(ext), encoding="utf-8")
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "geometry_file": "geometry/g0.json"}}]
    }), encoding="utf-8")
    # Second snapshot drops Cube's geometry (omitted) and removes Ghost
    (sdir / "snapshots" / "0001.json").write_text(json.dumps({
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "faces": 6}}]
    }), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "rec1",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    events = [
        {"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "t": 0.1, "type": "edit_selection_changed", "actor": "human", "data": {"object": "Cube", "faces": [[1, 1]]}},
        # Explicitly unavailable op-local edit ("omitted") must NOT fall back to cached selection!
        {"seq": 2, "t": 0.2, "type": "operator", "actor": "human",
         "data": {"id": "mesh.extrude_region_move", "active": "Cube",
                  "edit": {"omitted": "too_many"}, "params": {"TRANSFORM_OT_translate": {"value": [0, 0, 0.5]}}}},
        {"seq": 3, "t": 0.3, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube", "before": {"vertices": 8, "faces": 6}, "after": {"geometry_file": "geometry/g1.json"}}},
        # Authoritative snapshot clears Cube's old geometry
        {"seq": 4, "t": 0.4, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0001.json"}},
        {"seq": 5, "t": 0.5, "type": "mesh_changed", "actor": "human",
         "data": {"object": "Cube", "after": {"geometry_file": "geometry/g1.json"}}},
        # Full object lifecycle: object_added -> object_renamed -> before mismatch -> object_removed
        {"seq": 6, "t": 0.6, "type": "object_added", "actor": "human",
         "data": {"object": "BoxA", "mesh": {"geometry_file": "geometry/g0.json"}}},
        {"seq": 7, "t": 0.7, "type": "object_renamed", "actor": "human", "data": {"from": "BoxA", "to": "BoxB"}},
        # Recorded before says 99 vertices (mismatch with cached 8-vert cube!) -> diff must be None
        {"seq": 8, "t": 0.8, "type": "mesh_changed", "actor": "human",
         "data": {"object": "BoxB", "before": {"vertices": 99, "faces": 99}, "after": {"geometry_file": "geometry/g1.json"}}},
        {"seq": 9, "t": 0.9, "type": "object_removed", "actor": "human", "data": {"object": "BoxB"}},
    ]
    (sdir / "events-0001.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    trace = ex.explain_session(sdir)
    op2 = next(s for s in trace["steps"] if s["seq"] == 2)
    assert "extrusion_lineage" not in op2  # omitted edit did NOT reuse cached selection
    mc5 = next(s for s in trace["steps"] if s["seq"] == 5)
    assert mc5["mesh_diff"] is None  # snapshot 0001 cleared stale Cube geometry
    mc8 = next(s for s in trace["steps"] if s["seq"] == 8)
    assert mc8["mesh_diff"] is None  # before-state mismatch prevented bogus diff
    kinds = [s["kind"] for s in trace["steps"]]
    assert "object_added" in kinds and "object_renamed" in kinds and "object_removed" in kinds


# --------------------------------------------------------------------------- #5: Loose-edge / face-free reindex reports displacement_available=False

def test_compute_mesh_diff_rejects_face_free_loose_edge_reindex():
    edge_before = {"vertices": [0.0, 0.0, 0.0, 1.0, 0.0, 0.0], "corners": [], "face_starts": [], "face_sizes": []}
    edge_after = {"vertices": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0], "corners": [], "face_starts": [], "face_sizes": []}
    diff = ex.compute_mesh_diff(edge_before, edge_after)
    assert diff is not None
    assert diff["displacement_available"] is False
    assert diff["moved_verts"] is None


# --------------------------------------------------------------------------- #6: Cumulative budgets & bounded cache

def test_explain_cumulative_geometry_and_byte_budgets(tmp_path):
    cube = _unit_cube_geom()
    sdir = tmp_path / "budget"
    (sdir / "geometry").mkdir(parents=True)
    (sdir / "snapshots").mkdir(parents=True)
    objs = []
    for i in range(10):
        gf = f"geometry/g{i}.json"
        (sdir / gf).write_text(json.dumps(cube), encoding="utf-8")
        objs.append({"name": f"Obj{i}", "type": "MESH", "mesh": {"vertices": 8, "faces": 6, "geometry_file": gf}})
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({"objects": objs}), encoding="utf-8")
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "bud1",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    (sdir / "events-0001.jsonl").write_text(
        json.dumps({"seq": 0, "t": 0.0, "type": "snapshot", "actor": "system", "data": {"file": "snapshots/0000.json"}}) + "\n",
        encoding="utf-8",
    )

    trace = ex.explain_session(sdir, max_geom_files=3)
    assert trace["truncated"] is True
    assert "geometry file limit" in (trace["truncation_reason"] or "")


# --------------------------------------------------------------------------- #7: Reader enforces containment on session.json & segments

def test_reader_enforces_containment_on_meta_and_segments(tmp_path, monkeypatch):
    sdir = tmp_path / "sess"
    sdir.mkdir()
    (sdir / "session.json").write_text(json.dumps({"format": "tessera-session", "format_version": 2, "segments": ["events-0001.jsonl"]}), encoding="utf-8")
    (sdir / "events-0001.jsonl").write_text('{"seq": 0, "type": "note", "data": {"text": "hi"}}\n', encoding="utf-8")

    # Simulate check_contained refusing a symlinked session.json
    def _deny_meta(root, target):
        if target.name == "session.json":
            raise UnsafePathError("symlink refused")

    monkeypatch.setattr(rd, "check_contained", _deny_meta)
    with pytest.raises(UnsafePathError):
        rd.read_meta(sdir)
    with pytest.raises(UnsafePathError):
        list(rd.iter_events(sdir))

    # Simulate check_contained refusing a symlinked segment file
    def _deny_seg(root, target):
        if target.name == "events-0001.jsonl":
            raise UnsafePathError("segment symlink refused")

    monkeypatch.setattr(rd, "check_contained", _deny_seg)
    assert rd.read_meta(sdir)["format"] == "tessera-session"
    with pytest.raises(UnsafePathError):
        list(rd.iter_events(sdir))


# --------------------------------------------------------------------------- #8: Malformed after=[1], 1e200 overflow safety, forged seq & CLI boundary

def test_malformed_events_overflow_and_forged_seq_handled_cleanly(tmp_path, capsys):
    # 1e200 extrusion parameter must NOT raise OverflowError!
    txt = ex.concise_op_param_text("mesh.extrude_region_move", {"TRANSFORM_OT_translate": {"value": [1e200, 0, 0]}})
    assert "X" in txt and "1e+200" in txt

    # Malformed after=[1] must not raise AttributeError
    sdir = tmp_path / "malformed"
    sdir.mkdir()
    (sdir / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "m1",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    (sdir / "events-0001.jsonl").write_text(
        json.dumps({"seq": 0, "t": 0.0, "type": "mesh_changed", "actor": "human",
                    "data": {"object": "Cube", "after": [1]}}) + "\n",
        encoding="utf-8",
    )
    trace = ex.explain_session(sdir)
    assert trace["step_count"] == 1 and trace["steps"][0]["mesh_diff"] is None

    # Forged string seq with newline is rejected cleanly by explain_session & CLI exits 2
    sdir2 = tmp_path / "forged_seq"
    sdir2.mkdir()
    (sdir2 / "session.json").write_text(json.dumps({
        "format": "tessera-session", "format_version": 2, "session_id": "m2",
        "scene": "Scene", "status": "complete", "segments": ["events-0001.jsonl"],
    }), encoding="utf-8")
    (sdir2 / "events-0001.jsonl").write_text(
        json.dumps({"seq": "0\n- forged_row", "t": 0.0, "type": "note", "actor": "human", "data": {"text": "x"}}) + "\n",
        encoding="utf-8",
    )
    rc = cli.main(["explain", str(sdir2)])
    assert rc == 2
    assert "cannot explain session" in capsys.readouterr().err

    # Also verify format_trace_markdown itself never emits forged seq if called directly
    md = ex.format_trace_markdown({"session_id": "x", "scene": "S", "status": "ok", "step_count": 1,
                                   "steps": [{"seq": "0\n- forged_row", "actor": "human", "kind": "note", "data": {"text": "hi"}}]})
    assert "\n- forged_row" not in md


# --------------------------------------------------------------------------- #9: Identity-based scene tracking survives renames of BOTH scenes

def test_return_scene_survives_renaming_original_and_replay_scenes(addon, monkeypatch):
    a = addon
    ui = a.mod.ui

    class _SceneList(list):
        def get(self, name, default=None):
            for s in self:
                if s.name == name:
                    return s
            return default

    orig_scene = SimpleNamespace(name="MyScene", as_pointer=lambda: 50001)
    replay_scene = SimpleNamespace(name="Replay 1", as_pointer=lambda: 50002)
    a.bpy.data.scenes = _SceneList([orig_scene, replay_scene])

    # Record initial replay state from orig_scene -> replay_scene
    ui._REPLAY["prev_scene"] = orig_scene.name
    ui._REPLAY["prev_scene_id"] = ui._scene_id(orig_scene)
    ui._REPLAY["scene"] = replay_scene.name
    ui._REPLAY["scene_id"] = ui._scene_id(replay_scene)
    ui._REPLAY["at"] = 3

    # Rename BOTH scenes!
    orig_scene.name = "RenamedBossScene"
    replay_scene.name = "RenamedReplayInspect"

    # Scrubbing from the renamed replay scene must NOT overwrite prev_scene_id and MUST reuse renamed replay scene name
    a.bpy.context.scene = replay_scene
    seen_target_names = []

    def _fake_replay_session(_bpy, _sess, until_step=None, target="new", scene_name=None, report_path=None):
        seen_target_names.append(scene_name)
        return SimpleNamespace(
            scene=replay_scene,
            summary={"result": "matched", "snapshots_matched": 0, "snapshots_checked": 0, "diverged": 0, "skipped": 0},
            rows=[],
        )

    monkeypatch.setattr(ui._replay.Session, "load", lambda _d: SimpleNamespace(name="s", events=[]))
    monkeypatch.setattr(ui, "replay_session", _fake_replay_session)
    _sum, err = ui._run_replay("/tmp/fake", until_step=0, new_scene=False)
    assert err is None
    assert seen_target_names == ["RenamedReplayInspect"]
    assert ui._REPLAY["prev_scene_id"] == ("ptr", 50001)  # NEVER overwritten by renamed replay scene!

    # Return to My Scene resolves the renamed original scene cleanly
    btn = op(ui.TESSERA_RECORDER_OT_return_scene)
    win = SimpleNamespace(scene=replay_scene)
    ctx = SimpleNamespace(window=win, scene=replay_scene, window_manager=a.bpy.context.window_manager)
    assert ui.TESSERA_RECORDER_OT_return_scene.poll(ctx) is True
    assert btn.execute(ctx) == {"FINISHED"}
    assert win.scene is orig_scene

    # Deleting original scene makes poll False and execute CANCELLED
    a.bpy.data.scenes.remove(orig_scene)
    win.scene = replay_scene
    assert ui.TESSERA_RECORDER_OT_return_scene.poll(ctx) is False
    assert btn.execute(ctx) == {"CANCELLED"}
