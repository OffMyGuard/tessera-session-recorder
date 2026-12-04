"""Behavioral regression tests for 0.2.4 (closing all Codex 0.2.3 findings)."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from test_addon_fake_bpy import addon  # noqa: F401
from tessera_recorder import blender_scene as bs
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb
from tessera_recorder.recorder import LIFECYCLE_RESERVE, Recorder, RecorderOptions, RecordingBackpressureError


class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


def _make_obj(name, verts=8, mods=(), scene=None, extra_scenes=(), mats=()):
    class _ModList(list):
        pass

    class _MatList(list):
        def clear(self):
            super().clear()

    data = SimpleNamespace(
        vertices=[SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)],
        edges=[], polygons=[], loops=[],
        materials=_MatList(mats),
        users=1,
    )
    data.as_pointer = lambda d=data: id(d)
    ml = _ModList()
    for spec in mods:
        m = SimpleNamespace(name=spec["name"], type=spec["type"], bl_rna=SimpleNamespace(properties={}))
        for k, v in (spec.get("settings") or {}).items():
            setattr(m, k, v)
        ml.append(m)
    obj = SimpleNamespace(
        name=name, type="MESH", mode="OBJECT", data=data, modifiers=ml,
        material_slots=[SimpleNamespace(material=m) for m in mats],
        parent=None, location=(0.0, 0.0, 0.0), rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0),
        users_scene=tuple([s for s in ([scene] if scene else []) + list(extra_scenes)]),
        users_collection=(),
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: True
    obj.select_set = lambda v, view_layer=None: None
    return obj


# --------------------------------------------------------------------------- F1: open agent step + full reserve stop

def test_f1_stop_with_open_agent_step_when_reserve_full(tmp_path):
    rec = Recorder()
    opts = RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False, max_pending_events=2)
    rec.start(tmp_path / "recs", options=opts)
    rec.begin_agent("codex-test", note="open step before write failure")

    def boom(*_a, **_kw):
        raise OSError("disk full")

    rec.writer.emit = boom
    rec.note("q1")
    rec.note("q2")
    # Fill entire lifecycle reserve via pause/resume
    with pytest.raises(RecordingBackpressureError):
        for _ in range(LIFECYCLE_RESERVE + 5):
            if rec.state == "recording":
                rec.pause()
            else:
                rec.resume()
    assert len(rec.open_steps) == 1
    # Forced stop(discard_unwritten=True) must NOT raise RecordingBackpressureError after popping step!
    out = rec.stop(discard_unwritten=True)
    assert out is not None
    assert rec.state == "off"
    assert rec.open_steps == []


# --------------------------------------------------------------------------- F4: >32 modifiers, EDGE_SPLIT, duplicate

def test_f4_untruncated_modifiers_edgesplit_and_duplicate_budget(tmp_path):
    # EDGE_SPLIT factor: 8 * 6 * 64 * 64 * 4 = 786,432 > 250,000 -> refused!
    specs = [
        {"name": "ES", "type": "EDGE_SPLIT", "settings": {}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A3", "type": "ARRAY", "settings": {"count": 4}},
    ]
    assert rp.modifier_stack_problem(8, specs, limit=250000) is not None

    # >32 modifiers: 32 SMOOTH + 5 ARRAY(count=16) -> 8 * 16^5 = 8,388,608 > 250,000
    many_mods = [{"name": f"Sm{i}", "type": "SMOOTH", "settings": {}} for i in range(32)]
    many_mods.extend({"name": f"Ar{i}", "type": "ARRAY", "settings": {"count": 16}} for i in range(5))
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 5001)
    o = _make_obj("Cube", verts=8, mods=many_mods, scene=scene)
    scene.objects = _ObjList([o])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[o]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, max_vertices=250000)
    replayer.scene = scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=o))
    replayer._bind("Cube", o)

    # Confirm read_modifiers(o, cap=None) returns all 37 modifiers (not truncated at 32)
    assert len(bs.read_modifiers(o, cap=None)) == 37
    assert len(bs.read_modifiers(o)) == bs.MAX_MODIFIERS
    orig_rm = bs.read_modifiers
    try:
        bs.read_modifiers = lambda obj, cap=bs.MAX_MODIFIERS: (many_mods if cap is None else many_mods[:cap])
        assert replayer._evaluated_scene_problem() is not None

        # object.duplicate of 10k-vert object with SUBSURF level 2 (160k eval) -> 320k > 250k refused BEFORE _call
        o_dup = _make_obj("Heavy", verts=10000, scene=scene)
        scene.objects = _ObjList([o_dup])
        replayer._by_name.clear()
        replayer._names.clear()
        replayer._bind("Heavy", o_dup)
        replayer.view_layer.objects.active = o_dup
        bs.read_modifiers = lambda obj, cap=bs.MAX_MODIFIERS: [
            {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 2}}
        ]
        err = replayer._growth_problem("object.duplicate", {}, target_active=o_dup, target_selected=["Heavy"])
        assert err is not None and "duplicating" in err
    finally:
        bs.read_modifiers = orig_rm


# --------------------------------------------------------------------------- F5: replay-owned materials, pre-context guard, shared collection

def test_f5_replay_owned_materials_and_shared_collection_cleanup(tmp_path):
    class _MatStore(list):
        def get(self, name):
            return next((m for m in self if m.name == name), None)

        def new(self, name):
            actual = name if self.get(name) is None else f"{name}.001"
            m = SimpleNamespace(name=actual, users=0)
            m.as_pointer = lambda mat=m: id(mat)
            self.append(m)
            return m

        def remove(self, m):
            if m in self:
                super().remove(m)

    mats = _MatStore()
    user_mat = mats.new("BrandMat")
    user_scene = SimpleNamespace(name="UserScene", objects=_ObjList(), as_pointer=lambda: 6001)
    replay_scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 6002)
    user_obj = _make_obj("UserCube", verts=8, scene=user_scene, mats=[user_mat])
    user_scene.objects = _ObjList([user_obj])
    replay_obj = _make_obj("Cube", verts=8, scene=replay_scene, mats=[])
    replay_scene.objects = _ObjList([replay_obj])

    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[user_scene, replay_scene], objects=[user_obj, replay_obj], materials=mats),
        context=SimpleNamespace(scene=replay_scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, target="new")
    replayer.scene = replay_scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=replay_obj))
    replayer._bind("Cube", replay_obj)

    # Assigning recorded "BrandMat" creates a replay-owned material (BrandMat.001), never sharing user_mat
    replayer._set_materials(replay_obj, ["BrandMat"])
    replay_obj.material_slots = [SimpleNamespace(material=m) for m in replay_obj.data.materials]
    assert replay_obj.data.materials[0] is not user_mat
    assert replayer._materials(replay_obj) == ["BrandMat"]
    # Isolation check passes cleanly (no false abort!)
    replayer._check_isolation()

    # Shared collection cleanup: unlinking obj from a collection shared with user_scene is refused / detaches collection instead
    shared_col = SimpleNamespace(name="SharedCol", objects=SimpleNamespace(unlink=lambda o: (_ for _ in ()).throw(AssertionError("MUST NOT unlink obj from shared collection"))))
    shared_col.as_pointer = lambda: 7777
    user_scene.collection = SimpleNamespace(children_recursive=[shared_col], as_pointer=lambda: 7701)
    unlinked_cols = []
    children_store = SimpleNamespace(
        get=lambda n: shared_col if n == "SharedCol" else None,
        unlink=lambda c: unlinked_cols.append(c),
    )
    replay_scene.collection = SimpleNamespace(children=children_store, as_pointer=lambda: 7702)
    replay_scene.user_of_id = lambda c: c is shared_col
    shared_obj = _make_obj("Shared", verts=8, scene=replay_scene, extra_scenes=(user_scene,))
    shared_obj.users_collection = (shared_col,)
    replay_scene.objects = _ObjList([shared_obj])
    user_scene.objects = _ObjList([shared_obj])
    replayer._clear()
    assert unlinked_cols == [shared_col]
    assert shared_obj in user_scene.objects


# --------------------------------------------------------------------------- F7: atomic overwrite=False via os.link

def test_f7_atomic_no_clobber_overwrite_false(tmp_path):
    report = tmp_path / "r.jsonl"
    rp.write_report(report, [{"seq": 1, "status": "ok"}], {"summary": True}, overwrite=False)
    assert report.is_file()
    with pytest.raises(rp.ReplayRefused, match="overwrite is disabled"):
        rp.write_report(report, [{"seq": 2, "status": "ok"}], {"summary": True}, overwrite=False)


# --------------------------------------------------------------------------- F8: inconclusive correspondence -> DIVERGED (not OK)

def test_f8_ambiguous_correspondence_never_falls_through_to_raw_index_ok(tmp_path):
    # Quad + 2 coincident loose vertices at (2, 2, 0) -> match_vertices returns None (ambiguous)
    rec_doc = {
        "vertices": [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0,
                     2.0, 2.0, 0.0, 2.0, 2.0, 0.0],
        "edges": [0, 1, 1, 2, 2, 3, 3, 0],
        "corners": [0, 1, 2, 3],
        "face_starts": [0],
        "face_sizes": [4],
    }
    rec_digest = bs.geometry_digest(rec_doc)
    # Swapped v0/v1 + same 2 coincident loose vertices
    rep_coords = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0,
                  2.0, 2.0, 0.0, 2.0, 2.0, 0.0]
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

    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 8001)
    obj = _make_obj("Quad", verts=6, scene=scene)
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
    replayer._mesh_state = lambda o: {"vertices": 6, "edges": 4, "faces": 1, "digest": "1111111111111111"}
    replayer._edit_state = lambda o: {"select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []}
    replayer._replace_mesh = lambda o, info, doc=None: True
    replayer._apply_edit_selection = lambda o, sel: None

    orig_arrays, orig_digest = bs.mesh_arrays, bs.mesh_digest
    try:
        bs.mesh_arrays = lambda m: (rep_coords, [1, 0, 0, 2, 2, 3, 3, 1], [1, 0, 2, 3], [0], [4])
        bs.mesh_digest = lambda m, n, c: "2222222222222222"
        step = {"seq": 2, "type": "edit_selection_changed", "actor": "human", "after_operator": True}
        replayer._on_edit_selection_changed(step, events[0]["data"])
        assert replayer.rows[-1]["status"] == rp.DIVERGED
        assert "correspondence" in replayer.rows[-1]["reason"]
    finally:
        bs.mesh_arrays, bs.mesh_digest = orig_arrays, orig_digest


# --------------------------------------------------------------------------- F10: accurate resynced=False

def test_f10_object_added_missing_parent_sets_resynced_false(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 8101)
    obj = _make_obj("Child", verts=8, scene=scene)
    scene.objects = _ObjList([obj])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer._bind("Child", obj)
    replayer._on_object_added(
        {"seq": 2, "type": "object_added", "actor": "human"},
        {"object": "Child", "type": "MESH", "location": [0, 0, 0], "rotation_mode": "XYZ",
         "rotation": [0, 0, 0], "scale": [1, 1, 1], "parent": "MissingParent"},
    )
    assert replayer.rows[-1]["status"] == rp.DIVERGED
    assert replayer.rows[-1]["resynced"] is False


# --------------------------------------------------------------------------- F13 & F14: post-mutation snapshot refusal + real os.replace fail + STEP_MAX

def test_f13_f14_post_mutation_refusal_and_step_max(addon, monkeypatch, tmp_path):  # noqa: F811
    ui = addon.ui

    # F13a: real os.replace OSError during write_report after replay raises ReplayReportError & clears stale summary
    ui._REPLAY.update(summary={"result": "matched"}, at=3, rows={3: {"status": "ok"}}, report="old.jsonl")
    monkeypatch.setattr(os, "replace", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(rp.ReplayRefused):
        rp.write_report(tmp_path / "r.jsonl", [], {"summary": True})

    # F13b: post-mutation ReplayPostMutationError (e.g. later snapshot unreadable after _prepare_scene) clears UI summary
    monkeypatch.setattr(ui._replay.Session, "load", lambda d: SimpleNamespace(name="s", events=[]))
    monkeypatch.setattr(
        ui, "replay_session",
        lambda *_a, **_kw: (_ for _ in ()).throw(ui._replay.ReplayPostMutationError("snapshots/0002.json cannot be read")),
    )
    summary, err = ui._run_replay(str(tmp_path))
    assert summary is None and "0002.json" in err
    assert ui._REPLAY["summary"] is None and ui._REPLAY["at"] is None

    # F14: session exceeding STEP_MAX is refused cleanly before mutation
    monkeypatch.setattr(
        ui._replay.Session, "load",
        lambda d: SimpleNamespace(name="big", events=[{"seq": ui.STEP_MAX + 5, "type": "note"}]),
    )
    summary2, err2 = ui._run_replay(str(tmp_path))
    assert summary2 is None and "above the UI maximum" in err2
