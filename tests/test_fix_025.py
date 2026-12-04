"""Behavioral regression tests for 0.2.5 (closing all Codex 0.2.4 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tessera_recorder import blender_scene as bs
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb


class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


def _make_obj(name, verts=8, loops=24, mode="OBJECT", scene=None, extra_scenes=(), data=None):
    if data is None:
        data = SimpleNamespace(
            vertices=[SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)],
            edges=[], polygons=[], loops=[0] * loops, materials=[], users=1,
        )
        data.as_pointer = lambda d=data: id(d)
    obj = SimpleNamespace(
        name=name, type="MESH", mode=mode, data=data, modifiers=[], material_slots=[],
        parent=None, location=(0.0, 0.0, 0.0), rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0),
        users_scene=tuple([s for s in ([scene] if scene else []) + list(extra_scenes)]),
        users_collection=(),
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: True
    obj.select_set = lambda v, view_layer=None: None
    return obj


# --------------------------------------------------------------------------- F4 #1: topology-derived EDGE_SPLIT

def test_f4_edgesplit_uses_face_corners_and_refuses_without_topology():
    specs = [
        {"name": "ES", "type": "EDGE_SPLIT", "settings": {}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 16}},
    ]
    # 10 verts, 120 triangular faces = 360 face corners -> 360 * 64 * 16 = 368,640 > 250,000 -> REFUSED!
    assert rp.modifier_stack_problem(10, specs, limit=250000, base_corners=360) is not None
    # Without corner topology, EDGE_SPLIT is refused cleanly
    assert rp.modifier_stack_problem(10, specs, limit=250000, base_corners=None) is not None
    # Small 8-vert cube (24 corners) with small Array(4) -> 24 * 4 = 96 <= 250,000 -> ALLOWED
    small = [{"name": "ES", "type": "EDGE_SPLIT", "settings": {}}, {"name": "A", "type": "ARRAY", "settings": {"count": 4}}]
    assert rp.modifier_stack_problem(8, small, limit=250000, base_corners=24) is None


# --------------------------------------------------------------------------- F4 #2: multi-object Edit Mode & Edit-Mode primitives

def test_f4_multi_object_edit_mode_and_edit_primitive_refused_before_call(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9001)
    g1 = _make_obj("G1", verts=10000, loops=40000, mode="EDIT", scene=scene)
    g2 = _make_obj("G2", verts=10000, loops=40000, mode="EDIT", scene=scene)
    scene.objects = _ObjList([g1, g2])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[g1, g2]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, max_vertices=250000)
    replayer.scene = scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=g1))
    replayer._bind("G1", g1)
    replayer._bind("G2", g2)
    called = []
    replayer._call = lambda *a, **kw: (called.append(a), ({"FINISHED"}, []))[1]

    # Multi-object Edit Mode subdivide (cuts=3 -> 15x added per grid = 320,000 > 250,000)
    step_multi = {
        "seq": 3, "type": "operator", "kind": "operator", "actor": "human", "apply_context": True,
        "data": {"id": "mesh.subdivide", "params": {"number_cuts": 3},
                 "active": "G1", "selected": ["G1", "G2"], "mode": "EDIT"},
    }
    replayer._operator(step_multi)
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED

    # Edit-mode primitive_grid_add (256x256=65536 verts) inside mesh with SUBSURF level 2 -> >1,000,000 > 250,000
    orig_rm = bs.read_modifiers
    try:
        bs.read_modifiers = lambda o, cap=bs.MAX_MODIFIERS: (
            [{"name": "Sub", "type": "SUBSURF", "settings": {"levels": 2}}] if o is g1 else []
        )
        step_prim = {
            "seq": 4, "type": "operator", "kind": "operator", "actor": "human", "apply_context": True,
            "data": {"id": "mesh.primitive_grid_add", "params": {"x_subdivisions": 256, "y_subdivisions": 256},
                     "active": "G1", "selected": ["G1"], "mode": "EDIT"},
        }
        replayer._operator(step_prim)
        assert called == []
        assert replayer.rows[-1]["status"] == rp.SKIPPED
    finally:
        bs.read_modifiers = orig_rm


# --------------------------------------------------------------------------- F5 #3 & #5: multi-object Edit Mode cleanup & material reclamation

def test_f5_multi_object_edit_cleanup_refuses_shared_data_and_reclaims_materials(tmp_path):
    user_scene = SimpleNamespace(name="User", objects=_ObjList(), as_pointer=lambda: 9101)
    replay_scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9102)
    replay_scene.collection = SimpleNamespace(children=SimpleNamespace(get=lambda n: None), as_pointer=lambda: 9103)
    user_scene.collection = SimpleNamespace(children_recursive=[], as_pointer=lambda: 9104)

    shared_mesh = SimpleNamespace(vertices=[], edges=[], polygons=[], loops=[], materials=[], users=2)
    shared_mesh.as_pointer = lambda: 9199
    obj_a = _make_obj("A", verts=8, mode="EDIT", scene=replay_scene)
    obj_b = _make_obj("B", verts=8, mode="EDIT", scene=replay_scene, data=shared_mesh)
    obj_c = _make_obj("C", verts=8, mode="OBJECT", scene=user_scene, data=shared_mesh)
    replay_scene.objects = _ObjList([obj_a, obj_b])
    user_scene.objects = _ObjList([obj_c])

    mode_set_called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[user_scene, replay_scene], objects=[obj_a, obj_b, obj_c], materials=[]),
        context=SimpleNamespace(scene=replay_scene),
        ops=SimpleNamespace(object=SimpleNamespace(mode_set=lambda **kw: mode_set_called.append(kw))),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = replay_scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=obj_a))
    replayer._bind("A", obj_a)
    replayer._bind("B", obj_b)

    # Active A is private, but B in multi-object EDIT mode shares mesh with C -> must abort BEFORE mode_set!
    with pytest.raises(rb.ReplayAbort, match="shares mesh data"):
        replayer._clear()
    assert mode_set_called == []

    # Material reclamation across fresh BlenderReplayer instances (marked with REPLAY_MAT_MARK)
    class _MatDict(dict):
        def __init__(self, name):
            super().__init__()
            self.name = name
            self.users = 0

        def as_pointer(self):
            return id(self)

    class _MatStore(list):
        def get(self, name):
            return next((m for m in self if m.name == name), None)

        def new(self, name):
            m = _MatDict(name)
            self.append(m)
            return m

        def remove(self, m):
            super().remove(m)

    mats = _MatStore()
    old_replay_mat = mats.new("BrandMat.001")
    old_replay_mat[rb.REPLAY_MAT_MARK] = 1
    user_mat = mats.new("UserMat")
    replay_scene.objects = _ObjList([])
    fake_bpy.data.materials = mats
    replayer2 = rb.BlenderReplayer(fake_bpy, sess)  # fresh replayer with empty _mat_by_name!
    replayer2.scene = replay_scene
    replayer2.view_layer = SimpleNamespace(objects=SimpleNamespace(active=None))
    replayer2._clear()
    assert old_replay_mat not in mats
    assert user_mat in mats


# --------------------------------------------------------------------------- F8 #4 & F10 #6 & F13 end-to-end

def test_f8_inconclusive_unrestored_reports_resynced_false_and_f10_missing_parent(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9201)
    obj = _make_obj("Quad", verts=4, mode="EDIT", scene=scene)
    scene.objects = _ObjList([obj])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(
            scenes=[scene], objects=[obj],
            objects_created=[],
        ),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer._bind("Quad", obj)
    replayer._edit_state = lambda o: {"select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []}
    replayer._renumber_like_recording = lambda *a: ("inconclusive", None, None, None)

    replayer._on_edit_selection_changed(
        {"seq": 2, "type": "edit_selection_changed", "actor": "human", "after_operator": True},
        {"object": "Quad", "select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []},
    )
    assert replayer.rows[-1]["status"] == rp.DIVERGED
    assert replayer.rows[-1]["resynced"] is False

    # F10: fresh EMPTY with unresolved parent reports DIVERGED (not silent OK)
    created = []
    scene.collection = SimpleNamespace(objects=SimpleNamespace(link=lambda o: created.append(o)))
    fake_bpy.data.objects = SimpleNamespace(
        new=lambda name, data: _make_obj(name, verts=0, scene=scene),
        __iter__=lambda self=None: iter([obj]),
    )
    replayer._on_object_added(
        {"seq": 3, "type": "object_added", "actor": "human"},
        {"object": "ChildEmpty", "type": "EMPTY", "parent": "MissingParent",
         "location": [0, 0, 0], "rotation_mode": "XYZ", "rotation": [0, 0, 0], "scale": [1, 1, 1]},
    )
    assert replayer.rows[-1]["status"] == rp.DIVERGED
    assert "MissingParent" in replayer.rows[-1]["reason"]
    assert replayer.rows[-1]["resynced"] is False


def test_f13_later_snapshot_refusal_propagates_as_post_mutation_error(tmp_path):
    # Full propagation through replay_session(): start snapshot succeeds & mutates scene, 2nd snapshot fails -> ReplayPostMutationError!
    snap0 = {
        "session_id": "s1",
        "objects": [{"name": "E1", "type": "EMPTY", "location": [1.0, 2.0, 3.0],
                     "rotation_mode": "XYZ", "rotation": [0.0, 0.0, 0.0], "scale": [1.0, 1.0, 1.0],
                     "materials": [], "modifiers": []}],
    }
    snap0["scene_digest"] = bs.scene_digest(snap0["objects"])
    events = [
        {"seq": 0, "type": "snapshot", "data": {"file": "snapshots/0000.json"}},
        {"seq": 1, "type": "snapshot", "data": {"file": "snapshots/0001.json"}},  # missing file -> ReplayRefused after mutation
    ]
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, events)
    sess._files["snapshots/0000.json"] = snap0
    scene_objs = _ObjList()
    scene = SimpleNamespace(name="Replay", objects=scene_objs, frame_current=1, as_pointer=lambda: 9301)

    def _link(o):
        scene_objs.append(o)

    scene.collection = SimpleNamespace(
        objects=SimpleNamespace(link=_link),
        children=SimpleNamespace(get=lambda n: None),
        as_pointer=lambda: 9302,
    )
    vl = SimpleNamespace(objects=SimpleNamespace(active=None))

    def _new_obj(name, data):
        o = _make_obj(name, verts=0, loops=0, scene=scene)
        o.type = "EMPTY"
        o.data = None
        o.dimensions = (0.0, 0.0, 0.0)
        return o

    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(
            scenes=[scene],
            objects=SimpleNamespace(new=_new_obj, remove=lambda o, do_unlink=True: scene_objs.remove(o), __iter__=lambda self=None: iter(scene_objs)),
            meshes=[], materials=[],
        ),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        app=SimpleNamespace(background=True, version_string="5.0.0"),
    )
    with pytest.raises(rp.ReplayPostMutationError):
        rb.replay_session(fake_bpy, sess, target="current", rebuild=True)
    # Scene was genuinely mutated by start snapshot before 2nd snapshot failed!
    assert len(scene_objs) == 1 and scene_objs[0].name == "E1"

    # Also verify via BlenderReplayer directly that snapshot 0 actually matched (not just mutated).
    scene_objs.clear()
    replayer = rb.BlenderReplayer(fake_bpy, sess, target="current", rebuild=True)
    with pytest.raises(rp.ReplayRefused):
        replayer.run()
    assert len(replayer.rows) >= 1 and replayer.rows[0]["snapshot"]["matched"] is True
