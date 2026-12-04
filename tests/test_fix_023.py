"""Behavioral regression tests for 0.2.3 replay safety, performance, isolation, and UI fixes."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_addon_fake_bpy import addon  # noqa: F401
from tessera_recorder import blender_scene as bs
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb
from tessera_recorder.recorder import LIFECYCLE_RESERVE, Recorder, RecorderOptions, RecordingBackpressureError


# --------------------------------------------------------------------------- helpers

class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)

def _quad_doc(coords=None):
    """Valid 4-vertex single quad mesh document."""
    if coords is None:
        coords = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0]
    return {
        "vertices": list(coords),
        "edges": [0, 1, 1, 2, 2, 3, 3, 0],
        "corners": [0, 1, 2, 3],
        "face_starts": [0],
        "face_sizes": [4],
    }


def _make_fake_obj(name, verts=8, mods=(), scene=None, extra_scenes=(), data=None, materials=()):
    class _Verts(list):
        pass

    class _Mods(list):
        def get(self, mname):
            return next((m for m in self if m.name == mname), None)

        def new(self, name, type):
            m = SimpleNamespace(name=name, type=type, bl_rna=SimpleNamespace(properties={}))
            self.append(m)
            return m

        def remove(self, m):
            super().remove(m)

        def move(self, a, b):
            item = self.pop(a)
            self.insert(b, item)

    class _MatSlots(list):
        def clear(self):
            super().clear()

    if data is None:
        data = SimpleNamespace(
            vertices=_Verts([SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)]),
            edges=[],
            polygons=[],
            loops=[],
            materials=_MatSlots(materials),
            users=1,
            as_pointer=lambda: id(data),
        )
        data.as_pointer = lambda d=data: id(d)
    mod_list = _Mods()
    for spec in mods:
        m = SimpleNamespace(
            name=spec["name"],
            type=spec["type"],
            bl_rna=SimpleNamespace(properties={}),
        )
        for k, v in (spec.get("settings") or {}).items():
            setattr(m, k, v)
        mod_list.append(m)
    obj = SimpleNamespace(
        name=name,
        type="MESH",
        mode="OBJECT",
        data=data,
        modifiers=mod_list,
        material_slots=[SimpleNamespace(material=m) for m in materials],
        parent=None,
        location=(0.0, 0.0, 0.0),
        rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0),
        scale=(1.0, 1.0, 1.0),
        users_scene=tuple([s for s in ([scene] if scene else []) + list(extra_scenes)]),
        users_collection=(),
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: False
    obj.select_set = lambda val, view_layer=None: None
    return obj


# --------------------------------------------------------------------------- F1: lifecycle admission

def test_f1_pause_resume_refuses_before_state_change_and_stop_works(tmp_path):
    rec = Recorder()
    opts = RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False, max_pending_events=2)
    rec.start(tmp_path / "recs", options=opts)
    assert rec.state == "recording"

    # Simulate persistent write failure on writer.emit
    def boom(*_a, **_kw):
        raise OSError("disk full")

    rec.writer.emit = boom
    rec.note("a")
    rec.note("b")
    assert rec.pending_events == 2

    # Consume lifecycle reserve via pause/resume toggles
    toggles = 0
    with pytest.raises(RecordingBackpressureError):
        for _ in range(LIFECYCLE_RESERVE + 5):
            if rec.state == "recording":
                rec.pause()
            else:
                rec.resume()
            toggles += 1
    assert toggles <= LIFECYCLE_RESERVE
    # State did not flip on the refused call; queue stayed strictly bounded
    assert rec.pending_events <= 2 + LIFECYCLE_RESERVE
    state_before = rec.state
    with pytest.raises(RecordingBackpressureError):
        if state_before == "recording":
            rec.pause()
        else:
            rec.resume()
    assert rec.state == state_before
    # Stop with discard_unwritten still succeeds even when reserve is full
    out = rec.stop(discard_unwritten=True)
    assert out is not None and rec.state == "off"


# --------------------------------------------------------------------------- F4: conservative resource bounds

def test_f4_array_fit_length_refused_and_screw_iterations_counted():
    arr_spec = {
        "name": "A",
        "type": "ARRAY",
        "settings": {
            "count": 2,
            "fit_type": "FIT_LENGTH",
            "fit_length": 1000000.0,
        },
    }
    assert rp.modifier_problem(arr_spec) is not None
    assert rp.modifier_stack_problem(8, [arr_spec], limit=250000) is not None

    arr_curve = {"name": "A2", "type": "ARRAY", "settings": {"count": 2, "fit_type": "FIT_CURVE"}}
    assert rp.modifier_problem(arr_curve) is not None
    assert rp.modifier_stack_problem(8, [arr_curve], limit=250000) is not None

    arr_fixed = {"name": "A3", "type": "ARRAY", "settings": {"count": 2, "fit_type": "FIXED_COUNT"}}
    assert rp.modifier_problem(arr_fixed) is None
    assert rp.modifier_stack_problem(8, [arr_fixed], limit=250000) is None

    # Screw iterations multiplied: 1000 * 16 * 20 = 320,000 > 250,000
    screw_spec = {"name": "S", "type": "SCREW", "settings": {"steps": 16, "iterations": 20}}
    assert rp.modifier_stack_problem(1000, [screw_spec], limit=250000) is not None
    # Single iteration (1000 * 16 * 1 = 16,000) stays within 250,000
    screw_small = {"name": "S", "type": "SCREW", "settings": {"steps": 16, "iterations": 1}}
    assert rp.modifier_stack_problem(1000, [screw_small], limit=250000) is None


def test_f4_scene_wide_evaluated_budget_and_operator_context(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 1001)
    # Two objects each within 200k individually (160k each), but 320k scene-wide > 250k
    o1 = _make_fake_obj("O1", verts=10000, scene=scene)
    o2 = _make_fake_obj("O2", verts=10000, scene=scene)
    scene.objects = _ObjList([o1, o2])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[o1, o2]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, max_vertices=250000)
    replayer.scene = scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=o1))
    replayer._bind("O1", o1)
    replayer._bind("O2", o2)

    # First object with SUBSURF level 2 -> 10k * 16 = 160k (OK alone)
    err1 = replayer._evaluated_scene_problem(
        override_obj=o1, override_mods=[{"name": "Sub", "type": "SUBSURF", "settings": {"levels": 2}}]
    )
    assert err1 is None

    # Now give O1 a real-looking modifier and check O2 getting SUBSURF level 2 -> 160k + 160k = 320k > 250k
    orig_read = bs.read_modifiers
    try:
        bs.read_modifiers = lambda o, cap=bs.MAX_MODIFIERS: (
            [{"name": "Sub", "type": "SUBSURF", "settings": {"levels": 2}}] if o is o1 else []
        )
        with pytest.raises(rb.ReplayAbort, match="scene-wide"):
            replayer._apply_modifiers(o2, [{"name": "Sub", "type": "SUBSURF", "settings": {"levels": 2}}])

        # _operator checks effective recorded target context (O2 is large, O1 is small active)
        o_small = _make_fake_obj("Small", verts=8, scene=scene)
        o_big = _make_fake_obj("Big", verts=40000, scene=scene)
        scene.objects = _ObjList([o_small, o_big])
        replayer._by_name.clear()
        replayer._names.clear()
        replayer._bind("Small", o_small)
        replayer._bind("Big", o_big)
        replayer.view_layer.objects.active = o_small
        bs.read_modifiers = lambda o, cap=bs.MAX_MODIFIERS: []
        called = []
        replayer._call = lambda *a, **kw: (called.append(a), ({"FINISHED"}, []))[1]
        step = {
            "seq": 5, "type": "operator", "kind": "operator", "actor": "human",
            "apply_context": True,
            "data": {"id": "mesh.subdivide", "params": {"number_cuts": 4},
                     "active": "Big", "selected": ["Big"], "mode": "EDIT"},
        }
        replayer._operator(step)
        assert called == []  # refused BEFORE calling operator on Big (40k * 25 > 250k)
        assert replayer.rows[-1]["status"] == rp.SKIPPED
        assert replayer.rows[-1]["skip_class"] == "parameter_limit"
    finally:
        bs.read_modifiers = orig_read


# --------------------------------------------------------------------------- F5: isolation across direct mutations & cleanup

def test_f5_isolation_guards_direct_mutations_and_cleanup(tmp_path):
    user_scene = SimpleNamespace(name="UserScene", objects=_ObjList(), as_pointer=lambda: 2001)
    replay_scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 2002)
    user_col = SimpleNamespace(objects=SimpleNamespace(unlink=lambda o: None))
    replay_col = SimpleNamespace(objects=SimpleNamespace(unlink=lambda o: replay_scene.objects.remove(o)))
    replay_scene.collection = replay_col
    replay_scene.user_of_id = lambda c: c is replay_col

    shared_obj = _make_fake_obj("Cube", verts=8, scene=replay_scene, extra_scenes=(user_scene,))
    shared_obj.users_collection = (replay_col, user_col)
    replay_scene.objects = _ObjList([shared_obj])
    user_scene.objects = _ObjList([shared_obj])

    class _RemList(list):
        def remove(self, item, do_unlink=True):
            removed_objs.append(item)

    removed_objs = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(
            scenes=[user_scene, replay_scene],
            objects=_RemList([shared_obj]),
            meshes=_RemList(),
        ),
        context=SimpleNamespace(scene=replay_scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = replay_scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=shared_obj))
    replayer._bind("Cube", shared_obj)

    # Direct transform mutation must abort BEFORE changing shared_obj.location
    orig_loc = shared_obj.location
    with pytest.raises(rb.ReplayAbort, match="also linked into scene"):
        replayer._on_transform_changed(
            {"seq": 2, "type": "transform_changed", "actor": "human"},
            {"object": "Cube",
             "before": {"location": [0, 0, 0], "rotation_mode": "XYZ", "rotation": [0, 0, 0], "scale": [1, 1, 1]},
             "after": {"location": [5, 0, 0], "rotation_mode": "XYZ", "rotation": [0, 0, 0], "scale": [1, 1, 1]}},
        )
    assert shared_obj.location == orig_loc

    # Cleanup (_clear) must only unlink from replay_scene, never delete from user_scene
    replayer._clear()
    assert shared_obj in user_scene.objects
    assert shared_obj not in replay_scene.objects
    assert removed_objs == []


# --------------------------------------------------------------------------- F7: exclusive temp files & sentinel preservation

def test_f7_exclusive_temp_preserves_sentinel_and_respects_overwrite(tmp_path):
    sentinel = tmp_path / (".tessera_report_probe_%d.tmp" % os.getpid())
    sentinel.write_bytes(b"KEEP_ME_INTACT_12345")
    report = tmp_path / "out.jsonl"
    stage_sentinel = tmp_path / (".%s.%d.tmp" % (report.name, os.getpid()))
    stage_sentinel.write_bytes(b"STAGE_SENTINEL_67890")

    rp.write_report(report, [{"seq": 1, "status": "ok"}], {"summary": True, "result": "matched"})
    assert sentinel.read_bytes() == b"KEEP_ME_INTACT_12345"
    assert stage_sentinel.read_bytes() == b"STAGE_SENTINEL_67890"
    assert report.is_file()

    # overwrite=False refuses existing file without modifying it
    before = report.read_bytes()
    with pytest.raises(rp.ReplayRefused, match="overwrite is disabled"):
        rp.write_report(report, [], {"summary": True}, overwrite=False)
    assert report.read_bytes() == before

    # Read-only target refused during preflight before any mutation
    ro_report = tmp_path / "readonly.jsonl"
    ro_report.write_text("existing\n", encoding="utf-8")
    os.chmod(ro_report, stat.S_IREAD)
    try:
        with pytest.raises(rp.ReplayRefused, match="not writable"):
            rp.preflight_report_path(ro_report)
        assert ro_report.read_text(encoding="utf-8") == "existing\n"
    finally:
        os.chmod(ro_report, stat.S_IWRITE | stat.S_IREAD)


# --------------------------------------------------------------------------- F8: edit selection equal-index permutation

def test_f8_edit_selection_checks_correspondence_even_on_equal_raw_indices(tmp_path):
    # Recorded quad: v0=(0,0,0), v1=(1,0,0), v2=(1,1,0), v3=(0,1,0); recorded selects vertex 0
    rec_doc = _quad_doc([0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0])
    rec_digest = bs.geometry_digest(rec_doc)
    # Replayed quad has v0 and v1 SWAPPED (and edges/face adjusted to same shape)
    rep_coords = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0]
    rep_edges = [1, 0, 0, 2, 2, 3, 3, 1]
    rep_corners = [1, 0, 2, 3]
    rep_starts = [0]
    rep_sizes = [4]

    events = [
        {"seq": 2, "type": "edit_selection_changed", "data": {
            "object": "Quad", "select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": [],
        }},
        {"seq": 3, "type": "mesh_changed", "data": {
            "object": "Quad", "after": {"geometry_file": "geometry/%s.json" % rec_digest, "digest": rec_digest},
        }},
    ]
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, events)
    sess._files["geometry/%s.json" % rec_digest] = rec_doc

    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 3001)
    obj = _make_fake_obj("Quad", verts=4, scene=scene)
    obj.mode = "EDIT"
    scene.objects = _ObjList([obj])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer._bind("Quad", obj)
    replayer._mesh_state = lambda o: {"vertices": 4, "edges": 4, "faces": 1, "digest": "0000000000000000"}
    replayer._replace_mesh = lambda o, info, doc=None: True
    replayer._apply_edit_selection = lambda o, sel: None

    orig_arrays = bs.mesh_arrays
    orig_digest = bs.mesh_digest
    try:
        bs.mesh_arrays = lambda m: (rep_coords, rep_edges, rep_corners, rep_starts, rep_sizes)
        bs.mesh_digest = lambda m, n, c: "ffffffffffffffff"

        # Case A: EQUAL raw index [[0, 0]], but replay v0 is at recorded v1 -> MUST DIVERGE!
        replayer._edit_state = lambda o: {"select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []}
        step_a = {"seq": 2, "type": "edit_selection_changed", "actor": "human", "after_operator": True}
        replayer._on_edit_selection_changed(step_a, events[0]["data"])
        assert replayer.rows[-1]["status"] == rp.DIVERGED

        # Case B: UNEQUAL raw index [[1, 1]], which maps to recorded v0 -> MUST BE OK!
        replayer._edit_state = lambda o: {"select_mode": ["VERT"], "verts": [[1, 1]], "edges": [], "faces": []}
        step_b = {"seq": 2, "type": "edit_selection_changed", "actor": "human", "after_operator": True}
        replayer._on_edit_selection_changed(step_b, events[0]["data"])
        assert replayer.rows[-1]["status"] == rp.OK
    finally:
        bs.mesh_arrays = orig_arrays
        bs.mesh_digest = orig_digest


# --------------------------------------------------------------------------- F9: no quadratic freeze with outlier

def test_f9_match_vertices_handles_outlier_without_quadratic_freeze():
    n = 5000
    coords_a = [1e8, 0.0, 0.0]
    for i in range(1, n):
        coords_a.extend([float(i) * 0.01, float(i % 97) * 0.01, float(i % 53) * 0.01])
    # Reverse order in coords_b
    coords_b = []
    for i in range(n - 1, -1, -1):
        coords_b.extend(coords_a[3 * i:3 * i + 3])

    t0 = time.monotonic()
    mapping = bs.match_vertices(coords_a, coords_b, tolerance=1e-4)
    dt = time.monotonic() - t0
    assert mapping is not None
    assert len(mapping) == n
    assert mapping[0] == n - 1
    assert dt < 1.5, f"match_vertices took {dt:.2f}s (possible quadratic blowup)"

    # Pathological dense cluster returns None quickly without freezing
    dense_a = [0.0] * (3 * 2000)
    dense_b = [0.0] * (3 * 2000)
    t1 = time.monotonic()
    assert bs.match_vertices(dense_a, dense_b, tolerance=1e-4) is None
    assert (time.monotonic() - t1) < 0.5


# --------------------------------------------------------------------------- F10: bind-first & explicit empty restoration

def test_f10_object_added_restores_explicit_empty_fields(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 4001)
    parent_obj = _make_fake_obj("Parent", verts=8, scene=scene)
    mat = SimpleNamespace(name="MatA")
    child = _make_fake_obj("Child", verts=8, scene=scene, materials=[mat])
    child.parent = parent_obj
    scene.objects = _ObjList([parent_obj, child])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[parent_obj, child]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer._bind("Parent", parent_obj)
    replayer._bind("Child", child)

    step = {"seq": 4, "type": "object_added", "actor": "human"}
    data = {
        "object": "Child", "type": "MESH",
        "location": [0.0, 0.0, 0.0], "rotation_mode": "XYZ", "rotation": [0.0, 0.0, 0.0], "scale": [1.0, 1.0, 1.0],
        "parent": None, "materials": [], "modifiers": [],
    }
    replayer._on_object_added(step, data)
    assert child.parent is None
    assert list(child.data.materials) == []
    assert replayer.rows[-1]["status"] == rp.DIVERGED
    assert "parent differs" in replayer.rows[-1]["reason"]
    assert "materials differ" in replayer.rows[-1]["reason"]


# --------------------------------------------------------------------------- F11: duplicate live identities on later events

def test_f11_duplicate_live_identity_refused_before_scene_mutation(tmp_path):
    snap = {"session_id": "s1", "objects": [{"name": "Cube", "type": "MESH"}, {"name": "Other", "type": "MESH"}]}
    events_dup_add = [
        {"seq": 0, "type": "snapshot", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "type": "object_added", "data": {"object": "Cube", "type": "MESH"}},
    ]
    sess_add = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, events_dup_add)
    sess_add._files["snapshots/0000.json"] = snap
    with pytest.raises(rp.ReplayRefused, match="duplicate live object name"):
        rb.replay_session(SimpleNamespace(), sess_add)

    events_dup_ren = [
        {"seq": 0, "type": "snapshot", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "type": "object_renamed", "data": {"from": "Other", "to": "Cube"}},
    ]
    sess_ren = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, events_dup_ren)
    sess_ren._files["snapshots/0000.json"] = snap
    with pytest.raises(rp.ReplayRefused, match="colliding with another live object"):
        rb.replay_session(SimpleNamespace(), sess_ren)


# --------------------------------------------------------------------------- F13, F14, F17: UI post-mutation error, fallback, wrap

def test_f13_f14_f17_ui_post_mutation_error_and_fallback_and_wrap(addon, monkeypatch, tmp_path):  # noqa: F811
    ui = addon.ui
    # F17: overlong unbroken token is chunked to <= width
    long_tok = "A" * 95
    wrapped = ui._wrap(long_tok, width=42)
    assert len(wrapped) == 3
    assert all(len(line) <= 42 for line in wrapped)
    assert "".join(wrapped) == long_tok

    # F13: ReplayReportError after mutation clears stale previous summary
    ui._REPLAY.update(summary={"result": "matched"}, at=5, rows={5: {"status": "ok"}}, report="old.jsonl")
    monkeypatch.setattr(ui._replay.Session, "load", lambda d: SimpleNamespace(name="s", events=[]))

    def fail_report(*_a, **_kw):
        raise ui._replay.ReplayReportError("os.replace denied")

    monkeypatch.setattr(ui, "replay_session", fail_report)
    summary, err = ui._run_replay(str(tmp_path))
    assert summary is None
    assert "os.replace denied" in err
    assert ui._REPLAY["summary"] is None
    assert ui._REPLAY["at"] is None
    assert ui._REPLAY["report"] is None

    # F14: fallback property tessera_replay_step_num handles steps beyond capped slider
    assert hasattr(addon.bpy.types.WindowManager, "tessera_replay_step_num")
    wm = addon.bpy.context.window_manager
    wm.tessera_replay_step = 0
    wm.tessera_replay_step_num = 0
    ui._REPLAY["bounds_ok"] = False
    ui._REPLAY["at"] = 500
    ui._set_step(wm, 500)
    assert ui._slider_value(wm) == 500
    assert ui._slider_value(wm) == ui._REPLAY["at"]

    addon.mod.unregister()
    assert not hasattr(addon.bpy.types.WindowManager, "tessera_replay_step")
    assert not hasattr(addon.bpy.types.WindowManager, "tessera_replay_step_num")
    addon.mod.register()
