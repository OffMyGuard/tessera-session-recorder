"""Replay v1: the pure planner, classifier and report, plus record -> replay round trips.

The round trips record with the core Recorder against tests/mini_blender.py (a
stand-in for the parts of Blender the replay uses, NOT Blender) and replay the
session with the real executor (tessera_recorder/replay_blender.py) into a fresh
stand-in. Real Blender is exercised by tests/e2e_replay_check.py.
"""
import json
import math

import pytest

import mini_blender as mb
from tessera_recorder import blender_scene as bs
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb
from tessera_recorder.reader import iter_events, read_meta
from tessera_recorder.recorder import Recorder
from tessera_recorder.validate import validate_session


# --------------------------------------------------------------- recording host

class Host:
    """What the add-on's capture.py does, for the stand-in Blender (no caching)."""

    def __init__(self, bpy, cap=20000):
        self.bpy, self.cap = bpy, cap

    def state(self):
        scene, layer = self.bpy.context.scene, self.bpy.context.view_layer
        objects = {}
        for obj in scene.objects:
            editing = obj.mode == "EDIT"
            mode, rotation = bs.rotation(obj)
            entry = {"name": obj.name, "type": obj.type, "data": obj.data.name if obj.data is not None else None,
                     "parent": obj.parent.name if obj.parent is not None else None, "editing": editing,
                     "location": bs.vec(obj.location), "rotation_mode": mode, "rotation": rotation,
                     "scale": bs.vec(obj.scale), "materials": bs.materials(obj),
                     "modifiers": bs.read_modifiers(obj), "mesh": None}
            if obj.type == "MESH" and not editing:
                mesh = obj.data
                entry["mesh"] = {"vertices": len(mesh.vertices), "edges": len(mesh.edges),
                                 "faces": len(mesh.polygons),
                                 "digest": bs.mesh_digest(mesh, len(mesh.vertices), self.cap)}
            objects[obj.as_pointer()] = entry
        mode, active, selected, count = bs.view_layer_state(layer, scene.objects)
        active_obj = layer.objects.active
        edit = (bs.read_edit_selection(active_obj, scene.tool_settings, self.cap)
                if active_obj is not None and active_obj.mode == "EDIT" else None)
        return {"mode": mode, "active": active, "selected": selected, "selected_count": count,
                "objects": objects, "edit": edit}

    def operators(self):
        return list(self.bpy.context.window_manager.operators)

    def snapshot(self, include_geometry, cap):
        return bs.snapshot_payload(self.bpy.context.scene, self.bpy.context.view_layer, cap, include_geometry)

    def geometry(self, name, digest):
        obj = self.bpy.context.scene.objects.get(name)
        if obj is None or obj.type != "MESH" or obj.mode == "EDIT":
            return None
        payload = bs.geometry_payload(obj.data, self.cap)
        return payload[1] if payload is not None and payload[0] == digest else None


def recorder_for(bpy):
    host = Host(bpy)
    return Recorder(scene_state=host.state, operators=host.operators, snapshot=host.snapshot,
                    geometry=host.geometry, environ={})


def record_scenario(tmp_path):
    """Cube add, move, an agent step, a face extrude in Edit Mode, a modifier, two unreplayable ops."""
    bpy = mb.make()
    rec = recorder_for(bpy)
    folder = rec.start(tmp_path / "recordings", scene_name="Scene")
    seqs = {}

    def tick():
        rec.tick(settle=False)

    mb.ui(bpy, "mesh.primitive_cube_add", size=2.0, location=(0.0, 0.0, 0.0))
    tick()
    mb.ui(bpy, "transform.translate", value=(1.5, 0.0, 0.0))
    tick()
    cube = bpy.context.view_layer.objects.active
    with rec.agent_step("bot", note="raise the cube"):
        cube.location = [1.5, 0.0, 2.0]   # a property write: no operator, only a scene change
        tick()
    mb.ui(bpy, "object.editmode_toggle")
    tick()
    bpy.context.scene.tool_settings.mesh_select_mode = (False, False, True)
    mesh = cube.data
    top = mesh.faces()[1]
    mesh.sel_v = [i in top for i in range(len(mesh.sel_v))]   # select one face, as a script would
    mesh.update_select_from_verts()
    tick()
    mb.ui(bpy, "mesh.extrude_region_move", MESH_OT_extrude_region={"use_normal_flip": False},
          TRANSFORM_OT_translate={"value": (0.0, 0.0, 1.0)})
    tick()
    mb.ui(bpy, "object.editmode_toggle")
    tick()
    mb.ui(bpy, "object.modifier_add", type="SUBSURF")
    tick()
    cube.modifiers[0].levels = 2
    tick()
    rec.snapshot()
    history = bpy.context.window_manager.operators
    history.append({"key": 1, "id": "wm.save_mainfile", "name": "Save", "params": {}})
    history.append({"key": 2, "id": "view3d.view_selected", "name": "Frame Selected", "params": {}})
    history.append({"key": 3, "id": "sculpt.brush_stroke", "name": "Sculpt", "params": {}})
    tick()
    rec.stop()
    events = list(iter_events(folder))
    for event in events:
        seqs.setdefault(event["type"], []).append(event["seq"])
    return folder, events, seqs, bpy


@pytest.fixture
def scenario(tmp_path):
    return record_scenario(tmp_path)


# ------------------------------------------------------------------ classifier

@pytest.mark.parametrize("op_id, expected", [
    ("mesh.primitive_cube_add", "replayable"),
    ("transform.translate", "replayable"),
    ("object.modifier_add", "replayable"),
    ("ed.undo", "history"),
    ("wm.save_mainfile", "file_or_dialog"),
    ("wm.open_mainfile", "file_or_dialog"),
    ("import_scene.fbx", "file_or_dialog"),
    ("export_scene.gltf", "file_or_dialog"),
    ("wm.tool_set_by_id", "view_or_ui"),
    ("view3d.view_selected", "view_or_ui"),
    ("screen.region_toggle", "view_or_ui"),
    ("view3d.select", "mouse_selection"),
    ("mesh.select_box", "mouse_selection"),
    ("mesh.loop_select", "mouse_selection"),
    ("sculpt.brush_stroke", "brush_stroke"),
    ("paint.weight_paint", "brush_stroke"),
    ("object.bake_image", "unsafe"),
    ("object.quick_smoke", "unsafe"),
    ("mesh.export_thing", "unsafe"),
    ("render.render", "file_or_dialog"),
    ("rigidbody.object_add", "not_allowlisted"),
    ("Mesh.Bad Id", "invalid"),
    ("", "invalid"),
    (None, "invalid"),
])
def test_classify_operator(op_id, expected):
    replayable, op_class, reason = rp.classify_operator(op_id)
    assert op_class == expected
    assert replayable == (expected == "replayable")
    assert bool(reason) != replayable


def test_every_skip_class_has_a_reason():
    assert set(rp.CLASS_REASONS) == {"history", "file_or_dialog", "view_or_ui", "mouse_selection", "brush_stroke",
                                     "unsafe", "not_allowlisted", "invalid"}


def test_sanitize_params_reapplies_the_recording_filter_and_limits_whole_numbers():
    clean, problem = rp.sanitize_params({"value": [1, 2, 3], "filepath": "C:/x.blend", "api_key": "x",
                                         "MESH_OT_x": {"number_cuts": 2}})
    assert problem is None and clean["value"] == [1, 2, 3] and "api_key" not in clean
    _clean, problem = rp.sanitize_params({"number_cuts": 5000})
    assert "above the replay limit" in problem
    _clean, problem = rp.sanitize_params({"MACRO_OT_x": {"segments": -2000}})
    assert problem
    assert rp.sanitize_params({"use_x": True, "count": 1000})[1] is None
    assert rp.sanitize_params(None) == ({}, None)


# --------------------------------------------------------------------- planner

def _ev(seq, etype, **data):
    return {"seq": seq, "type": etype, "actor": "human", "data": data}


def test_plan_start_context_skips_and_until_step():
    events = [_ev(0, "session_start"), _ev(1, "snapshot", file="snapshots/0001.json"),
              _ev(2, "operator", id="mesh.primitive_cube_add"), _ev(3, "operator", id="transform.translate"),
              _ev(4, "object_added", object="Cube"), _ev(5, "operator", id="wm.save_mainfile"),
              _ev(6, "undo"), _ev(7, "edit_selection_changed", object="Cube", select_mode=["FACE"]),
              _ev(8, "edit_selection_changed", object="Cube", select_mode=["VERT"]),
              _ev(9, "x_custom"), _ev(10, "mystery"), {"seq": "11", "type": "operator"}]
    result = rp.plan(events)
    assert result.start["seq"] == 1 and result.last_seq == 10
    kinds = {s["seq"]: s["kind"] for s in result.steps}
    assert kinds == {0: "marker", 1: "snapshot", 2: "operator", 3: "operator", 4: "state", 5: "operator",
                     6: "history", 7: "state", 8: "state", 9: "marker", 10: "unknown"}
    steps = {s["seq"]: s for s in result.steps}
    assert steps[2]["apply_context"] and not steps[3]["apply_context"]   # same observed context
    assert steps[5]["skip"]["class"] == "file_or_dialog"
    assert steps[7]["previous_edit"] is None and steps[8]["previous_edit"]["select_mode"] == ["FACE"]
    cut = rp.plan(events, until_step=3)
    assert [s["seq"] for s in cut.steps] == [0, 1, 2, 3] and cut.last_seq == 3
    assert rp.plan(events, until_step=0).start is None


def test_row_for_and_summarize_count_attribution_and_first_divergence():
    step = {"seq": 4, "type": "operator", "actor": "agent", "agent": "bot", "attribution": "explicit",
            "agent_step": 2, "data": {"id": "mesh.subdivide"}}
    row = rp.row_for(step, rp.DIVERGED, "executed", reason="poll failed", notes=None)
    assert row == {"seq": 4, "type": "operator", "actor": "agent", "status": "diverged", "action": "executed",
                   "agent": "bot", "attribution": "explicit", "agent_step": 2, "op": "mesh.subdivide",
                   "reason": "poll failed"}
    snap = {"seq": 9, "type": "snapshot", "actor": "system", "status": "ok", "action": "compare",
            "snapshot": {"matched": True}}
    skipped = {"seq": 5, "type": "operator", "actor": "human", "status": "skipped", "action": "skip",
               "skip_class": "view_or_ui"}
    summary = rp.summarize([snap, row, skipped], session="s")
    assert summary["result"] == "diverged" and summary["first_divergence"]["seq"] == 4
    assert summary["agents"] == {"bot": 1} and summary["skipped_by_class"] == {"view_or_ui": 1}
    assert summary["snapshots_checked"] == summary["snapshots_matched"] == 1
    assert rp.summarize([snap])["result"] == "matched"
    assert rp.summarize([snap], aborted="limit")["result"] == "diverged"
    assert rp.summarize([])["result"] == "diverged"   # nothing compared is not a match


def test_report_round_trip_and_never_inside_the_session(tmp_path):
    rows = [{"seq": 1, "type": "note", "actor": "human", "status": "ok", "action": "noop",
             "reason": "see C:/Users/someone/secret.txt"}]
    summary = rp.summarize(rows)
    path = rp.write_report(tmp_path / "out" / "r.jsonl", rows, summary, tmp_path / "session")
    read_rows, read_summary = rp.read_report(path)
    assert read_summary["format"] == rp.REPORT_FORMAT and len(read_rows) == 1
    assert "someone" not in path.read_text("utf-8")   # rows are scrubbed like everything else
    (tmp_path / "session").mkdir()
    with pytest.raises(rp.ReplayRefused):
        rp.write_report(tmp_path / "session" / "r.jsonl", rows, summary, tmp_path / "session")


# ------------------------------------------------------------- shared readers

def test_selection_ranges_round_trip_and_reject_bad_ranges():
    flags = [False, True, True, False, True, False, False, True]
    ranges = bs.to_ranges(flags)
    assert ranges == [[1, 2], [4, 4], [7, 7]]
    assert bs.from_ranges(ranges, len(flags)) == flags
    for bad in ([[3, 1]], [[0, 9]], [[-1, 0]], [[0]], [["a", 1]], [[True, 1]]):
        with pytest.raises(ValueError):
            bs.from_ranges(bad, 8)


def test_geometry_digest_equals_the_mesh_digest_and_corner_edges_cover_every_corner():
    bpy = mb.make()
    mesh = bpy.data.meshes.new("m")
    verts, faces = mb.cube_geometry(1.3)
    mesh.from_pydata(verts, [], faces)
    digest, document = bs.geometry_payload(mesh, 100)
    assert bs.geometry_digest(document) == digest == bs.mesh_digest(mesh, 8, 100)
    json_copy = json.loads(json.dumps(document))
    assert bs.geometry_digest(json_copy) == digest   # exact float32 values survive JSON
    edges = bs.corner_edges(document["edges"], document["corners"], document["face_starts"], document["face_sizes"])
    assert edges == mesh.loop_e
    assert bs.corner_edges([0, 1], [0, 1, 2], [0], [3]) is None
    assert bs.geometry_payload(mesh, 7) is None


def test_scene_digest_ignores_order_and_names_of_data_and_compare_uses_tolerance():
    a = {"name": "A", "type": "MESH", "data": "x", "parent": None, "location": [1.0, 2.0, 3.0],
         "rotation_mode": "XYZ", "rotation": [0, 0, 0], "scale": [1, 1, 1], "materials": [],
         "dimensions": [1, 1, 1], "mesh": {"vertices": 8, "edges": 12, "faces": 6, "digest": "aa",
                                           "geometry_file": "geometry/0123456789abcdef.json"}, "modifiers": []}
    b = dict(a, name="B", mesh=None, type="EMPTY")
    renamed = dict(a, data="other", dimensions=[9, 9, 9], mesh=dict(a["mesh"], geometry_file=None))
    assert bs.scene_digest([a, b]) == bs.scene_digest([b, renamed])
    moved = dict(a, location=[1.0 + 1e-7, 2.0, 3.0])
    assert bs.scene_digest([moved]) != bs.scene_digest([a]) and bs.compare_scenes([a], [moved]) == []
    far = dict(a, location=[1.1, 2.0, 3.0])
    assert bs.compare_scenes([a], [far]) == ["A location [1.0, 2.0, 3.0] != [1.1, 2.0, 3.0]"]
    other_mesh = dict(a, mesh=dict(a["mesh"], digest="bb"))
    assert "mesh" in bs.compare_scenes([a], [other_mesh])[0]
    assert bs.compare_scenes([a], [b])[0].startswith("A (MESH) is missing")
    assert bs.scene_digest([dict(a, modifiers=[{"name": "S", "type": "SUBSURF", "settings": {}}])], False) == \
        bs.scene_digest([a], False)


def test_coerce_params_drops_unknown_and_readonly_and_shapes_values():
    struct = mb.Struct("X", [mb.Prop("value", "FLOAT", array_length=3), mb.Prop("ro", "INT", is_readonly=True),
                             mb.Prop("flags", "ENUM", is_enum_flag=True),
                             mb.Prop("SUB", "POINTER", fixed_type=mb.Struct("S", [mb.Prop("n", "INT")])),
                             mb.Prop("other", "POINTER")])
    kwargs, dropped = rb.coerce_params(struct, {"value": [1, 2, 3], "ro": 1, "flags": ["A", "B"], "nope": 1,
                                                "SUB": {"n": 2, "gone": 1}, "other": 5, "rna_type": 1})
    assert kwargs == {"value": (1, 2, 3), "flags": {"A", "B"}, "SUB": {"n": 2}}
    assert sorted(dropped) == ["SUB.gone", "nope", "other", "rna_type", "ro"]
    assert rb.coerce_params(struct, {"value": [1, 2]})[1] == ["value"]


def test_bad_keyword_finds_the_argument_blender_complains_about():
    kwargs = {"value": (1, 2, 3), "SUB": {"inner": 1}, "mode": "WEIRD"}
    assert rb._bad_keyword('keyword "value" unrecognized', kwargs) == ["value"]
    assert rb._bad_keyword('keyword "inner" unrecognized', kwargs) == ["SUB", "inner"]
    assert rb._bad_keyword('enum "WEIRD" not found in (\'A\')', kwargs) == ["mode"]
    assert rb._bad_keyword("something else", kwargs) is None


# ------------------------------------------------------------ record + replay

def test_recording_has_format_2_geometry_and_scene_digests(scenario):
    folder, events, seqs, _bpy = scenario
    assert validate_session(folder).ok, validate_session(folder).errors
    assert read_meta(folder)["format_version"] == 2
    types_seen = {e["type"] for e in events}
    assert {"modifiers_changed", "edit_selection_changed", "mesh_changed", "snapshot"} <= types_seen
    added = next(e for e in events if e["type"] == "object_added")
    assert added["data"]["mesh"]["geometry_file"].startswith("geometry/")
    changed = next(e for e in events if e["type"] == "mesh_changed")
    assert changed["data"]["after"]["geometry_file"] != added["data"]["mesh"]["geometry_file"]
    extrude = next(e for e in events if e["type"] == "operator" and e["data"]["id"] == "mesh.extrude_region_move")
    assert extrude["data"]["mode"] == "EDIT" and extrude["data"]["edit"]["faces"] == [[1, 1]]
    assert extrude["data"]["edit"]["select_mode"] == ["FACE"]
    for event in events:
        if event["type"] == "snapshot":
            assert len(event["data"]["scene_digest"]) == 16
    agent_rows = [e for e in events if e.get("agent") == "bot"]
    assert any(e["type"] == "transform_changed" for e in agent_rows)
    assert len(list((folder / "geometry").iterdir())) >= 2


def test_replay_matches_every_snapshot_and_the_final_digest(scenario, tmp_path):
    folder, events, seqs, recorded_bpy = scenario
    bpy = mb.make()
    report = tmp_path / "report.jsonl"
    replayer = rb.replay_session(bpy, folder, report_path=report)
    summary = replayer.summary
    assert summary["result"] == "matched", [r for r in replayer.rows if r["status"] == "diverged"]
    assert summary["diverged"] == 0 and summary["snapshots_checked"] == len(seqs["snapshot"]) == 3
    assert summary["snapshots_matched"] == 3 and summary["first_divergence"] is None
    assert summary["final_matches_last_snapshot"] is True
    assert summary["operators_executed"] == 6   # cube, move, edit, extrude, object, modifier
    assert summary["skipped_by_class"] == {"brush_stroke": 1, "file_or_dialog": 1, "view_or_ui": 1}
    rows, written = rp.read_report(report)
    assert written["result"] == "matched" and len(rows) == len(events)
    assert {r["seq"] for r in rows} == {e["seq"] for e in events}
    agent = [r for r in rows if r.get("agent") == "bot"]
    assert agent and all(r["actor"] == "agent" for r in agent)
    assert any(r["type"] == "transform_changed" and r["action"] == "applied" for r in agent)
    cube = replayer.object_for("Cube")
    assert cube.location == [1.5, 0.0, 2.0] and cube.modifiers[0].levels == 2
    assert len(cube.data.vertices) == 12 and cube.mode == "OBJECT"
    original = recorded_bpy.context.scene.objects.get("Cube")
    assert bs.mesh_digest(cube.data, 100, 100) == bs.mesh_digest(original.data, 100, 100)
    assert validate_session(folder).ok   # replay never writes into the session


def test_scrub_until_step_stops_at_that_event(scenario):
    folder, events, seqs, _bpy = scenario
    translate = next(e for e in events if e["type"] == "transform_changed")
    bpy = mb.make()
    replayer = rb.replay_session(bpy, folder, until_step=translate["seq"])
    cube = replayer.object_for("Cube")
    assert cube.location == [1.5, 0.0, 0.0] and len(cube.data.vertices) == 8 and not cube.modifiers
    assert max(r["seq"] for r in replayer.rows) == translate["seq"]
    assert replayer.summary["until_step"] == translate["seq"] and replayer.summary["diverged"] == 0
    mesh_change = next(e for e in events if e["type"] == "mesh_changed")
    replayer = rb.replay_session(mb.make(), folder, until_step=mesh_change["seq"])
    cube = replayer.object_for("Cube")
    assert len(cube.data.vertices) == 12 and not cube.modifiers and cube.mode == "OBJECT"
    early = rb.replay_session(mb.make(), folder, until_step=0)   # before the start snapshot
    assert early.summary["snapshots_matched"] == 1 and not list(early.scene.objects)


def test_replay_into_a_new_scene_maps_renamed_objects_back_and_reuses_its_scene(scenario):
    folder, _events, _seqs, _bpy = scenario
    bpy = mb.make()
    mb.ui(bpy, "mesh.primitive_cube_add", size=4.0, location=(9.0, 9.0, 9.0))   # the user's own "Cube"
    mine = bpy.context.scene.objects.get("Cube")
    replayer = rb.replay_session(bpy, folder, target="new")
    assert replayer.summary["result"] == "matched"
    replayed = replayer.object_for("Cube")
    assert replayed.name == "Cube.001" and replayed is not mine
    assert mine.location == [9.0, 9.0, 9.0] and bpy.context.scene.objects.get("Cube") is mine
    again = rb.replay_session(bpy, folder, target="new", until_step=5)
    assert again.scene is replayer.scene and len(bpy.data.scenes) == 2   # a scrub rebuilds the same scene
    assert bpy.context.scene.objects.get("Cube") is mine


def test_operator_that_behaves_differently_diverges_with_a_reason_and_resyncs(scenario):
    folder, events, _seqs, _bpy = scenario
    bpy = mb.make()
    original = bpy.ops.transform.translate.function

    def doubled(bpy_, value=(0.0, 0.0, 0.0), **kw):
        return original(bpy_, value=tuple(2 * v for v in value), **kw)

    bpy.ops.transform.translate.function = doubled
    replayer = rb.replay_session(bpy, folder)
    summary = replayer.summary
    assert summary["result"] == "diverged" and summary["diverged"] >= 1
    first = summary["first_divergence"]
    moved = next(e for e in events if e["type"] == "transform_changed")
    assert first["seq"] == moved["seq"] and "transform in the replay was" in first["reason"]
    assert summary["snapshots_matched"] == summary["snapshots_checked"]   # resynced from the recorded state


def test_missing_operator_is_a_divergence_not_a_crash(scenario):
    folder, _events, _seqs, _bpy = scenario
    bpy = mb.make()
    del bpy.ops.object.modifier_add
    replayer = rb.replay_session(bpy, folder)
    rows = [r for r in replayer.rows if r.get("op") == "object.modifier_add"]
    assert rows[0]["status"] == "diverged" and "not available" in rows[0]["reason"]
    assert replayer.summary["snapshots_matched"] == replayer.summary["snapshots_checked"]   # restored by events


def test_replay_refuses_an_invalid_or_tampered_session(scenario, tmp_path):
    folder, _events, _seqs, _bpy = scenario
    geometry = sorted((folder / "geometry").iterdir())[0]
    text = geometry.read_text("utf-8")
    geometry.write_text(text.replace("1.0", "1.5", 1), "utf-8")
    with pytest.raises(rp.ReplayRefused):
        rp.Session.load(folder)
    with pytest.raises(rp.ReplayRefused):
        rp.Session.load(tmp_path / "missing")


def test_vertex_budget_aborts_the_replay(scenario):
    folder, _events, _seqs, _bpy = scenario
    replayer = rb.replay_session(mb.make(), folder, max_vertices=10)
    assert replayer.summary["aborted"] and replayer.summary["result"] == "diverged"
    assert replayer.rows[-1]["action"] == "aborted"


def test_dry_run_plans_every_step_without_blender(scenario):
    folder, events, _seqs, _bpy = scenario
    rows, summary = rp.dry_run(rp.Session.load(folder))
    assert summary["result"] == "planned" and summary["steps"] == len(events)
    assert summary["skipped_by_class"] == {"brush_stroke": 1, "file_or_dialog": 1, "view_or_ui": 1}
    assert rows[1]["action"] == "rebuild_start"


def test_format_1_session_without_geometry_reports_what_it_cannot_restore(tmp_path):
    bpy = mb.make()
    rec = recorder_for(bpy)
    rec.options.replay_geometry = False
    folder = rec.start(tmp_path / "r", scene_name="Scene")
    mb.ui(bpy, "mesh.primitive_cube_add", size=2.0, location=(0.0, 0.0, 0.0))
    rec.tick(settle=False)
    cube = bpy.context.view_layer.objects.active
    cube.data.co = mb.array("f", [v * 2 for v in cube.data.co])   # a script edits vertices directly
    rec.tick(settle=False)
    rec.stop()
    assert not (folder / "geometry").exists()
    replayer = rb.replay_session(mb.make(), folder)
    rows = [r for r in replayer.rows if r["type"] == "mesh_changed"]
    assert rows and rows[0]["status"] == "diverged" and "no geometry was recorded" in rows[0]["reason"]
    assert replayer.summary["result"] == "diverged"


def test_geometry_close_allows_float_noise_but_not_topology_changes():
    bpy = mb.make()
    mesh = bpy.data.meshes.new("m")
    verts, faces = mb.cube_geometry(2.0)
    mesh.from_pydata(verts, [], faces)
    _digest, document = bs.geometry_payload(mesh, 100)
    noisy = dict(document, vertices=[v + 1e-6 for v in document["vertices"]])
    assert rb.BlenderReplayer.geometry_close(mesh, noisy)
    far = dict(document, vertices=[v + 0.01 for v in document["vertices"]])
    assert not rb.BlenderReplayer.geometry_close(mesh, far)
    other = dict(document, corners=list(reversed(document["corners"])))
    assert not rb.BlenderReplayer.geometry_close(mesh, other)
    assert math.isfinite(sum(document["vertices"]))
