"""0.2.1: the Replay panel polish (AGY S2/S3) and the Codex r4 fixes (R4-1 to R4-6, R4-8, R4-13).

The panel runs against the stand-in bpy (tests/fake_bpy.py); the replay executor
against the stand-in Blender (tests/mini_blender.py). Real Blender behaviour is
checked by tests/e2e_replay_check.py.
"""
import json
import re
import threading
from pathlib import Path

import pytest

import fake_bpy
import mini_blender as mb
from test_addon_fake_bpy import addon, op  # noqa: F401  (pytest fixture and helper)
from test_replay import record_scenario
from tessera_recorder import blender_scene as bs
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb
from tessera_recorder.tracker import OperatorWatcher

ROOT = Path(__file__).resolve().parent.parent

# Icons the panel may use: every one exists in Blender 4.0 to 5.0 (an unknown icon name breaks the panel).
BLENDER_ICONS = {
    "REC", "PAUSE", "TIME", "RADIOBUT_OFF", "PLAY", "CANCEL", "CAMERA_DATA", "ERROR", "X", "FILE_FOLDER",
    "INFO", "CHECKMARK", "TEXT", "FILEBROWSER", "SCENE_DATA", "VIEWZOOM", "REW", "FRAME_PREV", "FRAME_NEXT",
    "FF", "USER", "SCRIPT", "BLENDER", "QUESTION",
}


def draw(a, cls):
    layout = fake_bpy.Layout()
    panel = op(cls)
    panel.layout = layout
    panel.draw(a.bpy.context)
    return layout.texts


def loaded(monkeypatch, ui, steps=(0, 1, 2, 3, 4), at=4):
    for key, value in (("dir", "/x/session"), ("first_seq", steps[0]), ("last_seq", steps[-1]), ("at", at),
                       ("steps", tuple(steps)), ("summary", {"result": "matched", "snapshots_matched": 1,
                                                             "snapshots_checked": 1, "steps": len(steps), "ok": 5,
                                                             "diverged": 0, "skipped": 0})):
        monkeypatch.setitem(ui._REPLAY, key, value)


# ------------------------------------------------------------------ S2 / R4-6

def test_every_icon_in_the_panel_exists_in_blender():
    text = (ROOT / "blender_addon" / "ui.py").read_text("utf-8")
    used = set(re.findall(r"icon=['\"]([A-Z_]+)['\"]", text)) | set(re.findall(r"'([A-Z_]+)'\)", text))
    used = {name for name in used if name.isupper() and name not in {"INFO", "WARNING", "ERROR"} or name in BLENDER_ICONS}
    assert used and used <= BLENDER_ICONS, used - BLENDER_ICONS


def test_step_slider_has_a_finite_bound_and_takes_the_sessions_range(addon):  # noqa: F811
    a = addon
    prop = a.bpy.types.WindowManager.tessera_replay_step
    assert prop.kw["min"] == 0 and prop.kw["max"] == a.ui.STEP_MAX and prop.kw["soft_max"] == a.ui.STEP_SOFT_MAX
    a.ui._set_step_bounds(0, 48)
    prop = a.bpy.types.WindowManager.tessera_replay_step
    assert (prop.kw["soft_min"], prop.kw["soft_max"], prop.kw["max"]) == (0, 48, 48)
    assert prop.kw["update"] is a.ui._on_step_changed
    a.ui._set_step_bounds(0, 0)                          # a one-event session still gets a usable range
    assert a.bpy.types.WindowManager.tessera_replay_step.kw["soft_max"] == 1


def test_slider_past_the_last_step_is_clamped_through_the_registered_property(addon, monkeypatch):  # noqa: F811
    ui = addon.ui
    loaded(monkeypatch, ui, at=2)
    wm = type("WM", (dict,), {})()
    wm.tessera_replay_step = 9999
    ui._on_step_changed(wm, addon.bpy.context)
    assert wm.tessera_replay_step == 4 and "tessera_replay_step" not in wm   # attribute, not an ID property
    assert ui._REPLAY["pending"] == 4 and not ui._REPLAY["syncing"]


def test_programmatic_slider_sync_does_not_schedule_a_replay(addon, monkeypatch):  # noqa: F811
    ui = addon.ui
    loaded(monkeypatch, ui, at=2)
    seen = []

    class WM:
        def __setattr__(self, name, value):
            seen.append(value)
            ui._on_step_changed(type("W", (), {name: value})(), None)   # Blender calls update on assignment
            object.__setattr__(self, name, value)

    ui._set_step(WM(), 3)
    assert seen == [3] and ui._REPLAY["pending"] is None and not ui._REPLAY["syncing"]


def test_off_main_thread_update_only_sets_a_flag_for_the_timer(addon, monkeypatch):  # noqa: F811
    ui = addon.ui
    loaded(monkeypatch, ui, at=1)

    class Hostile:
        @property
        def tessera_replay_step(self):
            raise AssertionError("read off the main thread")

    worker = threading.Thread(target=ui._on_step_changed, args=(Hostile(), None))
    worker.start()
    worker.join()
    assert ui._REPLAY["recheck"] and ui._REPLAY["pending"] is None
    addon.bpy.context.window_manager.tessera_replay_step = 3
    ui._scrub_timer()                                   # the main-thread timer reads the slider itself
    assert ui._REPLAY["pending"] == 3 and not ui._REPLAY["recheck"]


def test_scrub_timer_is_persistent_and_removed_on_unregister(addon):  # noqa: F811
    a = addon
    assert a.bpy.app.timers.is_registered(a.ui._scrub_timer)
    a.mod.unregister()
    assert not a.bpy.app.timers.is_registered(a.ui._scrub_timer)
    a.mod.register()


# ------------------------------------------------------------------------ S3

def test_prev_next_first_last_walk_the_recorded_steps(addon, monkeypatch):  # noqa: F811
    ui = addon.ui
    loaded(monkeypatch, ui, steps=(0, 1, 2, 5, 9), at=5)
    assert [ui._neighbour_step(w) for w in ("FIRST", "PREV", "NEXT", "LAST")] == [0, 2, 9, 9]
    monkeypatch.setitem(ui._REPLAY, "at", 9)
    assert ui._neighbour_step("NEXT") is None and ui._neighbour_step("LAST") is None
    monkeypatch.setitem(ui._REPLAY, "at", 0)
    assert ui._neighbour_step("PREV") is None and ui._neighbour_step("FIRST") is None


def test_jump_buttons_replay_to_the_neighbouring_step_and_sync_the_slider(addon, monkeypatch):  # noqa: F811
    a = addon
    ui = a.ui
    loaded(monkeypatch, ui, steps=(0, 1, 2, 5, 9), at=5)
    monkeypatch.setitem(ui._REPLAY, "labels", {2: ("Move Cube", "agent", "bot")})
    calls = []

    def fake_run(directory, step):
        calls.append(step)
        ui._REPLAY["at"] = step
        return {"result": "matched"}, None

    monkeypatch.setattr(ui, "_run_replay", fake_run)
    jump = op(ui.TESSERA_RECORDER_OT_replay_jump, where="PREV")
    assert jump.execute(a.bpy.context) == {"FINISHED"}
    assert calls == [2] and a.bpy.context.window_manager.tessera_replay_step == 2
    assert jump.reports[-1] == ({"INFO"}, "Step 2 / 9: Move Cube")
    assert "Previous" in ui.TESSERA_RECORDER_OT_replay_jump.description(None, jump).capitalize() or \
        ui.TESSERA_RECORDER_OT_replay_jump.description(None, jump) == "Go back one step"
    monkeypatch.setitem(ui._REPLAY, "at", 0)
    first = op(ui.TESSERA_RECORDER_OT_replay_jump, where="FIRST")
    assert first.execute(a.bpy.context) == {"CANCELLED"} and "first step" in first.reports[-1][1]
    a.bpy.context.window_manager.tessera_replay_step = 0
    texts = draw(a, ui.TESSERA_RECORDER_PT_replay)
    assert "Step 0 / 9  —  Step 0" in texts


def test_step_card_names_the_agent_and_shows_why_a_step_differs(addon, monkeypatch):  # noqa: F811
    a = addon
    ui = a.ui
    loaded(monkeypatch, ui, steps=(0, 1, 2), at=2)
    monkeypatch.setitem(ui._REPLAY, "labels", {2: ("Add Subdivision", "agent", "e2e-agent")})
    monkeypatch.setitem(ui._REPLAY, "rows", {2: {"status": "diverged", "reason": "modifier differs"}})
    a.bpy.context.window_manager.tessera_replay_step = 2
    texts = draw(a, ui.TESSERA_RECORDER_PT_replay)
    assert "Step 2 / 2  —  Add Subdivision" in texts
    assert "By agent e2e-agent  ·  differs" in texts and "modifier differs" in texts


def test_replay_last_session_uses_the_session_just_recorded_or_the_newest_one(addon, tmp_path, monkeypatch):  # noqa: F811
    a = addon
    ui = a.ui
    recs = tmp_path / "recs"
    folder = a.mod.start(directory=str(recs))
    a.mod.stop()
    assert ui._last_session_folder() == str(folder)
    seen = []
    monkeypatch.setattr(ui, "_replay_folder", lambda operator, context, directory: seen.append(directory) or {"FINISHED"})
    assert op(ui.TESSERA_RECORDER_OT_replay_last).execute(a.bpy.context) == {"FINISHED"} and seen == [str(folder)]
    monkeypatch.setattr(a.cap, "session_dir", lambda: None)               # a fresh Blender: newest on disk
    monkeypatch.setattr(a.cap, "resolve_location", lambda: type("L", (), {"path": recs})())
    assert ui._last_session_folder() == str(folder)
    monkeypatch.setattr(a.cap, "resolve_location", lambda: type("L", (), {"path": tmp_path / "empty"})())
    last = op(ui.TESSERA_RECORDER_OT_replay_last)
    assert last.execute(a.bpy.context) == {"CANCELLED"} and "No recorded session yet" in last.reports[-1][1]


def test_replay_last_is_unavailable_while_recording(addon, tmp_path):  # noqa: F811
    a = addon
    assert a.ui.TESSERA_RECORDER_OT_replay_last.poll(a.bpy.context)
    a.mod.start(directory=str(tmp_path / "recs"))
    assert not a.ui.TESSERA_RECORDER_OT_replay_last.poll(a.bpy.context)
    a.mod.stop()


@pytest.mark.parametrize("event, text", [
    ({"type": "operator", "data": {"id": "mesh.extrude_region_move", "name": "Extrude Region and Move"}},
     "Extrude Region and Move"),
    ({"type": "operator", "data": {"id": "mesh.primitive_cube_add"}}, "Primitive Cube Add"),
    ({"type": "transform_changed", "data": {"object": "Cube", "changed": ["location", "scale"]}}, "Move + Scale Cube"),
    ({"type": "object_added", "data": {"object": "Cube"}}, "Add Cube"),
    ({"type": "object_renamed", "data": {"from": "Cube", "to": "Box"}}, "Rename Cube to Box"),
    ({"type": "selection_changed", "data": {"active": "Cube", "count": 3}}, "Select Cube and 2 more"),
    ({"type": "selection_changed", "data": {"count": 0}}, "Deselect all"),
    ({"type": "mode_changed", "data": {"to": "EDIT"}}, "Edit Mode"),
    ({"type": "agent_step_start", "data": {"label": "bot"}}, "Agent step bot begins"),
    ({"type": "x_review_flag", "data": {}}, "Review Flag"),
    ({"type": "snapshot", "data": {}}, "Snapshot"),
    ({"type": "mesh_changed", "data": {"object": "N" * 200}}, "Reshape " + "N" * 37 + "..."),
    ({"type": "operator", "data": None}, "Operation"),
    ("garbage", "Unknown step"),
])
def test_describe_event_gives_short_human_labels(event, text):
    assert rp.describe_event(event) == text


def test_describe_actor():
    assert rp.describe_actor({"actor": "agent", "agent": "bot"}) == ("agent", "bot")
    assert rp.describe_actor({"actor": "human"}) == ("person", None)
    assert rp.describe_actor({"actor": "system"}) == ("recorder", None)
    assert rp.describe_actor(None) == ("unknown", None)


# ------------------------------------------------------------------- R4-5

def _cube_arrays():
    bpy = mb.make()
    mesh = bpy.data.meshes.new("m")
    verts, faces = mb.cube_geometry(2.0)
    mesh.from_pydata(verts, [], faces)
    return mesh, bs.geometry_payload(mesh, 100)[1]


def test_shape_difference_accepts_renumbering_only():
    mesh, document = _cube_arrays()
    assert bs.shape_difference(bs.mesh_arrays(mesh), document) is None
    verts, faces = mb.cube_geometry(2.0)
    order = [7, 3, 5, 1, 6, 2, 4, 0]                          # the same cube, vertices numbered differently
    where = {old: new for new, old in enumerate(order)}
    other = mb.make().data.meshes.new("o")
    faces2 = [tuple(where[v] for v in f[1:] + f[:1]) for f in reversed(faces)]
    other.from_pydata([verts[i] for i in order], [], faces2)
    arrays = bs.mesh_arrays(other)
    assert bs.digest_arrays(*arrays) != bs.geometry_digest(document)
    assert bs.shape_difference(arrays, document) is None
    moved = dict(document, vertices=[v + (0.5 if i == 0 else 0.0) for i, v in enumerate(document["vertices"])])
    assert bs.shape_difference(bs.mesh_arrays(mesh), moved).startswith("vertex positions (replay vertex 0 at")
    flipped = mb.make().data.meshes.new("f")
    flipped.from_pydata(verts, [], [tuple(reversed(f)) for f in faces])
    assert bs.shape_difference(bs.mesh_arrays(flipped), document) == "faces"


def test_matching_vertices_refuses_to_guess_between_duplicates():
    assert bs.match_vertices([0, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0]) is None
    assert bs.match_vertices([0, 0, 0, 1, 0, 0], [1, 0, 0, 0, 0, 0]) == [1, 0]


def test_extrusion_numbered_differently_on_replay_is_accepted_and_renumbered(tmp_path):
    folder, events, _seqs, _bpy = record_scenario(tmp_path)
    bpy = mb.make()
    original = bpy.ops.mesh.extrude_region_move.function

    def renumbering(bpy_, **kw):
        result = original(bpy_, **kw)
        mesh = bpy_.context.view_layer.objects.active.data
        coords = [list(mesh.co[i:i + 3]) for i in range(0, len(mesh.co), 3)]
        selected = list(mesh.sel_v)
        faces = [f[1:] + f[:1] for f in reversed(mesh.faces())]   # Blender may order new elements differently
        mesh.from_pydata(coords, [], faces)
        mesh.sel_v = selected
        mesh.update_select_from_verts()
        return result

    bpy.ops.mesh.extrude_region_move.function = renumbering
    replayer = rb.replay_session(bpy, folder)
    reshaped = next(e for e in events if e["type"] == "mesh_changed")
    assert next(r for r in replayer.rows if r["seq"] == reshaped["seq"])["status"] == "ok"
    renumbered = [r for r in replayer.rows if "numbered" in str(r.get("notes"))]
    assert renumbered and renumbered[0]["seq"] < reshaped["seq"] and renumbered[0]["status"] == "ok"
    assert replayer.summary["result"] == "matched", replayer.summary["first_divergence"]


def test_a_real_shape_change_still_diverges_and_names_the_first_difference(tmp_path):
    folder, events, _seqs, _bpy = record_scenario(tmp_path)
    bpy = mb.make()
    original = bpy.ops.mesh.extrude_region_move.function

    def taller(bpy_, TRANSFORM_OT_translate=None, **kw):
        return original(bpy_, TRANSFORM_OT_translate={"value": (0.0, 0.0, 3.0)}, **kw)

    bpy.ops.mesh.extrude_region_move.function = taller
    replayer = rb.replay_session(bpy, folder)
    assert replayer.summary["result"] == "diverged"
    assert "first difference: vertex positions" in replayer.summary["first_divergence"]["reason"]


def test_macro_sub_operator_settings_survive_read_only_pointers():
    """Root cause of the r4 seq-15 divergence: Blender 5.0 marks a macro's sub-operator pointers read-only,
    and 0.2.0 dropped them, so the extrusion was replayed without its move."""
    bpy = mb.make()
    rna = bpy.ops.mesh.extrude_region_move.get_rna_type()
    assert all(rna.properties.get(k).is_readonly for k in ("MESH_OT_extrude_region", "TRANSFORM_OT_translate"))
    kwargs, dropped = rb.coerce_params(rna, {"MESH_OT_extrude_region": {"use_normal_flip": False, "mirror": False},
                                             "TRANSFORM_OT_translate": {"value": [0.0, 0.0, 1.0]}})
    assert kwargs == {"MESH_OT_extrude_region": {"use_normal_flip": False},
                      "TRANSFORM_OT_translate": {"value": (0.0, 0.0, 1.0)}}
    assert dropped == ["MESH_OT_extrude_region.mirror"]


def test_replayed_extrusion_moves_its_new_face(tmp_path):
    folder, events, _seqs, _bpy = record_scenario(tmp_path)
    replayer = rb.replay_session(mb.make(), folder)
    row = next(r for r in replayer.rows if r.get("op") == "mesh.extrude_region_move")
    assert row["status"] == "ok" and not any("TRANSFORM_OT_translate" == d for d in row.get("params_dropped") or [])
    assert replayer.summary["result"] == "matched", replayer.summary["first_divergence"]


# ------------------------------------------------------- R4-1, R4-2, R4-3, R4-4

@pytest.mark.parametrize("op_id", ["object.add_named", "object.tessera_probe", "object.make_links_data",
                                   "mesh.tessera_marker", "curve.anything", "object.data_transfer"])
def test_only_reviewed_operator_ids_are_replayed(op_id):
    replayable, op_class, reason = rp.classify_operator(op_id)
    assert not replayable and op_class == "not_allowlisted" and "reviewed list" in reason


def test_a_registered_but_unreviewed_operator_is_never_invoked(tmp_path):
    folder, events, _seqs, _bpy = record_scenario(tmp_path)
    lines = []
    for path in sorted(folder.glob("events-*.jsonl")):
        lines.extend(json.loads(x) for x in path.read_text("utf-8").splitlines() if x.strip())
    bpy = mb.make()
    called = []
    bpy.ops.object.tessera_probe = type("Op", (), {"__call__": lambda self, *a, **k: called.append(1),
                                                   "poll": lambda self: True})()
    session = rp.Session.load(folder)
    step = next(e for e in session.events if e["type"] == "operator" and e["data"]["id"] == "object.modifier_add")
    step["data"] = dict(step["data"], id="object.tessera_probe")
    replayer = rb.BlenderReplayer(bpy, session)
    replayer.run()
    row = next(r for r in replayer.rows if r["seq"] == step["seq"])
    assert row["status"] == "skipped" and row["skip_class"] == "not_allowlisted" and called == []


@pytest.mark.parametrize("op_id, params, words", [
    ("mesh.subdivide", {"number_cuts": 1000}, "number_cuts 1000"),
    ("mesh.primitive_uv_sphere_add", {"segments": 5000, "ring_count": 5000}, "segments 5000"),
    ("object.modifier_add", {"type": "MESH_CACHE"}, "MESH_CACHE"),
    ("object.duplicate_move", {"OBJECT_OT_duplicate": {"linked": True}}, "linked duplicate"),
])
def test_operator_policy_refuses_before_running(op_id, params, words):
    assert words in rp.operator_problem(op_id, params)


def test_operator_policy_allows_ordinary_values():
    assert rp.operator_problem("mesh.subdivide", {"number_cuts": 2}) is None
    assert rp.operator_problem("object.modifier_add", {"type": "SUBSURF"}) is None
    assert rp.operator_problem("object.duplicate_move", {"OBJECT_OT_duplicate": {"linked": False}}) is None


@pytest.mark.parametrize("spec, words", [
    ({"name": "c", "type": "MESH_CACHE", "settings": {"filepath": "../outside.pc2"}}, "MESH_CACHE"),
    ({"name": "s", "type": "SUBSURF", "settings": {"levels": 9}}, "levels 9"),
    ({"name": "a", "type": "ARRAY", "settings": {"count": 100000}}, "count 100000"),
    ({"name": "m", "type": "MIRROR", "settings": {"mirror_object": {"object": "x", "path": "y"}}}, "object name"),
    ({"name": "b", "type": "BEVEL", "settings": {"vertex_group": "../../etc"}}, "looks like a path"),
    ({"name": "w", "type": "WELD", "settings": {"cache_file": "x"}}, "can name a file"),
])
def test_modifier_policy_refuses_unsafe_types_and_settings(spec, words):
    assert words in rp.modifier_problem(spec)


def test_refused_modifier_is_never_created_or_assigned():
    bpy = mb.make()
    session_stub = type("S", (), {"name": "s", "geometry_cap": 20000, "format_version": 2})()
    replayer = rb.BlenderReplayer(bpy, session_stub)
    replayer.scene, replayer.view_layer = bpy.context.scene, bpy.context.view_layer
    mesh = bpy.data.meshes.new("m")
    obj = bpy.data.objects.new("Cube", mesh)
    bpy.context.scene.collection.objects.link(obj)
    problems = replayer._apply_modifiers(obj, [{"name": "c", "type": "MESH_CACHE", "settings": {"filepath": "x"}},
                                               {"name": "s", "type": "SUBSURF", "settings": {"levels": 2}}])
    assert [m.type for m in obj.modifiers] == ["SUBSURF"] and obj.modifiers[0].levels == 2
    assert problems and "MESH_CACHE" in problems[0]


def test_replay_stops_when_a_replay_object_shares_data_with_an_object_outside_it(tmp_path):
    folder, _events, _seqs, _bpy = record_scenario(tmp_path)
    bpy = mb.make()
    replayer = rb.BlenderReplayer(bpy, rp.Session.load(folder), target="new")
    replayer._prepare_scene()
    victim_mesh = bpy.data.meshes.new("VictimMesh")
    victim = bpy.data.objects.new("Victim", victim_mesh)
    bpy.data.scenes[0].collection.objects.link(victim)          # the user's own scene
    replayer._check_isolation()                                 # nothing shared yet
    linked = bpy.data.objects.new("Linked", victim_mesh)        # what object.add_named(linked=True) would make
    replayer.scene.collection.objects.link(linked)
    with pytest.raises(rb.ReplayAbort, match="shares its data with Victim"):
        replayer._check_isolation()


def test_growth_estimate_and_start_snapshot_are_checked_before_anything_is_built(tmp_path):
    folder, _events, _seqs, _bpy = record_scenario(tmp_path)
    bpy = mb.make()
    replayer = rb.replay_session(bpy, folder, max_vertices=10)
    assert replayer.summary["aborted"]
    small = rb.BlenderReplayer(mb.make(), rp.Session.load(folder), max_vertices=1000)
    small.scene, small.view_layer = small.bpy.context.scene, small.bpy.context.view_layer
    assert "replay limit of 1000" in small._growth_problem("mesh.primitive_grid_add",
                                                            {"x_subdivisions": 200, "y_subdivisions": 200})
    assert small._growth_problem("mesh.primitive_cube_add", {}) is None


def test_geometry_with_illegal_faces_or_edges_is_refused():
    document = {"vertices": [0.0, 0.0, 0.0], "edges": [], "corners": [0], "face_starts": [0], "face_sizes": [1]}
    assert bs.geometry_problem(document) == "a face needs at least three corners"
    document = {"vertices": [0.0] * 6, "edges": [1, 1], "corners": [], "face_starts": [], "face_sizes": []}
    assert bs.geometry_problem(document) == "an edge must join two different vertices"
    document = {"vertices": [0.0] * 9, "edges": [], "corners": [0, 1, 1], "face_starts": [0], "face_sizes": [3]}
    assert bs.geometry_problem(document) == "a face must not use the same vertex twice"


# ------------------------------------------------------------------- R4-13

def test_recorder_calls_from_another_thread_are_refused_before_touching_blender(addon, tmp_path):  # noqa: F811
    a = addon
    errors = []

    def worker():
        for call in (lambda: a.cap.start(str(tmp_path / "recs")), a.cap.poll, a.cap.snapshot,
                     lambda: a.cap.begin_agent("bot"), a.cap.stop):
            try:
                call()
            except a.cap.WrongThreadError as exc:
                errors.append(str(exc))

    thread = threading.Thread(target=worker, name="tool-server")
    thread.start()
    thread.join()
    assert len(errors) == 5 and all("main thread" in e and "tool-server" in e for e in errors)
    assert a.cap.state() == "off" and not (tmp_path / "recs").exists()


def test_handlers_called_off_the_main_thread_read_nothing(addon, tmp_path):  # noqa: F811
    a = addon
    a.mod.start(directory=str(tmp_path / "recs"))

    class Exploding:
        @property
        def updates(self):
            raise AssertionError("read off the main thread")

    thread = threading.Thread(target=a.cap._on_depsgraph_update, args=(None, Exploding()))
    thread.start()
    thread.join()
    assert a.cap._STATE["full"]
    a.mod.stop()


def test_operator_fingerprint_never_stringifies_or_iterates_foreign_objects():
    class Hostile:
        def __str__(self):
            raise AssertionError("str() called")

        def __iter__(self):
            raise AssertionError("iterated")

    class SneakyList(list):
        def __iter__(self):
            raise AssertionError("iterated")

    entry = {"key": 1, "id": "mesh.x", "params": {"a": Hostile(), "b": SneakyList([1]), 3: float("nan"),
                                                  "c": [1, 2.5, "x", None, True]}}
    key, op_id, params = OperatorWatcher._fingerprint(entry)
    assert json.loads(params) == {"a": "<Hostile>", "b": "<SneakyList>", "<int>": "nan",
                                  "c": [1, 2.5, "x", None, True]}
    assert "default=str" not in (ROOT / "tessera_recorder" / "tracker.py").read_text("utf-8")


# --------------------------------------------------------------------- AGY S4

def test_add_on_copy_hides_the_launcher_options_from_replay_help(tmp_path):
    import subprocess
    import sys
    import build_zip
    staged = build_zip.assemble(tmp_path / "staged")
    out = subprocess.run([sys.executable, "-E", "-s", "-m", "tessera_recorder", "replay", "--help"], cwd=str(staged),
                         capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0 and "--dry-run" in out.stdout
    assert "Sidebar > Recorder > Replay" in " ".join(out.stdout.split())
    for flag in ("--blender", "--out", "--start-blend", "--timeout", "--max-memory-mb", "--keep-sandbox"):
        assert flag not in out.stdout, flag


def test_readme_opens_with_a_quickstart():
    text = (ROOT / "README.md").read_text("utf-8")
    head = text[:text.index("## Install")]
    assert "## Quickstart" in head
    for word in ("Install", "Record", "Replay", "Replay Last Session"):
        assert word in head, word


def test_contributing_and_license_are_stamped_gpl3():
    text = (ROOT / "CONTRIBUTING.md").read_text("utf-8")
    assert "GPL-3.0-or-later" in text and "LICENSE" in text
    assert (ROOT / "LICENSE").is_file()
    assert not (ROOT / "LICENSE-PENDING.md").exists()
