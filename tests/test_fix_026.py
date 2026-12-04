"""Behavioral regression tests for 0.2.6 (closing all 5 Codex 0.2.5 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tessera_recorder import blender_scene as bs
from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb


class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


def _make_obj(name, verts=8, loops=24, polys=6, mode="OBJECT", scene=None, data=None):
    if data is None:
        data = SimpleNamespace(
            vertices=[SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)],
            edges=[],
            polygons=[0] * polys,
            loops=[0] * loops,
            materials=[],
            users=1,
        )
        data.as_pointer = lambda d=data: id(d)
    obj = SimpleNamespace(
        name=name, type="MESH", mode=mode, data=data, modifiers=[], material_slots=[],
        parent=None, location=(0.0, 0.0, 0.0), rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0),
        users_scene=(scene,) if scene else (), users_collection=(),
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: True
    obj.select_set = lambda v, view_layer=None: None
    return obj


# --------------------------------------------------------------------------- F4 #1: loose verts + EDGE_SPLIT & triangle SUBSURF

def test_f4_loose_verts_edgesplit_and_triangle_subsurf_refused():
    # 10 disconnected cubes (80 verts, 240 corners) + 20 loose verts = 100 verts, 240 corners
    # Stack: EDGE_SPLIT -> ARRAY(64) -> ARRAY(16): (100 + 240) * 1024 = 348,160 > 250,000 -> REFUSED!
    specs = [
        {"name": "ES", "type": "EDGE_SPLIT", "settings": {}},
        {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
        {"name": "A2", "type": "ARRAY", "settings": {"count": 16}},
    ]
    assert rp.modifier_stack_problem(100, specs, limit=250000, base_corners=240) is not None

    # Closed triangle mesh V=10,242 + SUBSURF(levels=1) + ARRAY(5): 10,242 * 6 * 5 = 307,260 > 250,000 -> REFUSED!
    sub_specs = [
        {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 1, "render_levels": 1}},
        {"name": "Arr", "type": "ARRAY", "settings": {"count": 5}},
    ]
    assert rp.modifier_stack_problem(10242, sub_specs, limit=250000) is not None


# --------------------------------------------------------------------------- F4 #2: _replace_mesh uses incoming corners

def test_f4_replace_mesh_uses_incoming_document_corners(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9401)
    # Outgoing mesh: 160 loose vertices, 0 face corners
    obj = _make_obj("Mesh", verts=160, loops=0, polys=0, scene=scene)
    scene.objects = _ObjList([obj])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, max_vertices=250000)
    replayer.scene = scene
    replayer._bind("Mesh", obj)

    # Incoming document: 160 vertices, 480 corners (20 cubes)
    doc = {"vertices": [0.0] * (160 * 3), "edges": [], "corners": [0] * 480, "face_starts": [], "face_sizes": []}
    orig_rm = bs.read_modifiers
    try:
        bs.read_modifiers = lambda o, cap=bs.MAX_MODIFIERS: [
            {"name": "ES", "type": "EDGE_SPLIT", "settings": {}},
            {"name": "A1", "type": "ARRAY", "settings": {"count": 64}},
            {"name": "A2", "type": "ARRAY", "settings": {"count": 16}},
        ]
        loaded = []
        replayer.load_geometry = lambda *a: loaded.append(a)
        with pytest.raises(rb.ReplayAbort):
            replayer._replace_mesh(obj, {"digest": "0" * 16}, document=doc)
        assert loaded == []  # refused BEFORE load_geometry!
    finally:
        bs.read_modifiers = orig_rm


# --------------------------------------------------------------------------- F4 #3: consecutive Edit Mode sync & mesh.poke

def test_f4_consecutive_edit_subdivide_syncs_and_mesh_poke_projected(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9501)
    grid = _make_obj("Grid", verts=10000, loops=39204, polys=9801, mode="EDIT", scene=scene)
    live_edit_verts = [10000]

    def _sync():
        grid.data.vertices = [SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(live_edit_verts[0])]

    grid.update_from_editmode = _sync
    scene.objects = _ObjList([grid])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[grid]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, max_vertices=250000)
    replayer.scene = scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=grid))
    replayer._bind("Grid", grid)

    called = []

    def fake_call(op_id, params):
        called.append(op_id)
        # First subdivide grows live edit mesh to 157,609 verts (not yet in obj.data until update_from_editmode!)
        live_edit_verts[0] = 157609
        return {"FINISHED"}, []

    replayer._call = fake_call
    step1 = {"seq": 1, "type": "operator", "kind": "operator", "actor": "human", "apply_context": False,
             "data": {"id": "mesh.subdivide", "params": {"number_cuts": 3}}}
    step2 = {"seq": 2, "type": "operator", "kind": "operator", "actor": "human", "apply_context": False,
             "data": {"id": "mesh.subdivide", "params": {"number_cuts": 3}}}
    replayer._operator(step1)
    assert len(called) == 1
    replayer._operator(step2)
    assert len(called) == 1  # second subdivide REFUSED before _call thanks to _sync_edit_meshes()!
    assert replayer.rows[-1]["status"] == rp.SKIPPED

    # mesh.poke on 100x100 grid (9,801 faces) with ARRAY(16) -> (10,000 + 9,801) * 16 = 316,816 > 250,000 -> REFUSED!
    live_edit_verts[0] = 10000
    _sync()
    orig_rm = bs.read_modifiers
    try:
        bs.read_modifiers = lambda o, cap=bs.MAX_MODIFIERS: [{"name": "A", "type": "ARRAY", "settings": {"count": 16}}]
        step_poke = {"seq": 3, "type": "operator", "kind": "operator", "actor": "human", "apply_context": False,
                     "data": {"id": "mesh.poke", "params": {}}}
        replayer._operator(step_poke)
        assert len(called) == 1
        assert replayer.rows[-1]["status"] == rp.SKIPPED
    finally:
        bs.read_modifiers = orig_rm


# --------------------------------------------------------------------------- F8 #4: ReplayAbort propagates & unresynced blocks Edit Mode op

def test_f8_replay_abort_propagates_and_unresynced_blocks_dependent_op(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9601)
    obj = _make_obj("Quad", verts=4, mode="EDIT", scene=scene)
    scene.objects = _ObjList([obj])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = SimpleNamespace(objects=SimpleNamespace(active=obj))
    replayer._bind("Quad", obj)
    replayer._edit_state = lambda o: {"select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []}

    # ReplayAbort from _replace_mesh must propagate (never swallowed!)
    replayer._renumber_like_recording = lambda *a: ("inconclusive", None, {"digest": "0" * 16}, {"vertices": [0.0] * 12, "corners": [0, 1, 2]})
    replayer._replace_mesh = lambda *a: (_ for _ in ()).throw(rb.ReplayAbort("budget exceeded"))
    with pytest.raises(rb.ReplayAbort, match="budget exceeded"):
        replayer._on_edit_selection_changed(
            {"seq": 2, "type": "edit_selection_changed", "actor": "human", "after_operator": True},
            {"object": "Quad", "select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []},
        )

    # Unsuccessful resync marks Quad as _unresynced -> subsequent Edit Mode op is skipped before _call
    replayer._renumber_like_recording = lambda *a: ("inconclusive", None, None, None)
    replayer._on_edit_selection_changed(
        {"seq": 3, "type": "edit_selection_changed", "actor": "human", "after_operator": True},
        {"object": "Quad", "select_mode": ["VERT"], "verts": [[0, 0]], "edges": [], "faces": []},
    )
    assert "Quad" in replayer._unresynced
    called = []
    replayer._call = lambda *a: (called.append(a), ({"FINISHED"}, []))[1]
    replayer._operator({"seq": 4, "type": "operator", "kind": "operator", "actor": "human", "apply_context": False,
                        "data": {"id": "mesh.extrude_region_move", "params": {}}})
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
    assert replayer.rows[-1]["skip_class"] == "unresynced_mesh"


# --------------------------------------------------------------------------- F5 #5: deleted material-bearing object leaves zero mesh/material leak

def test_f5_deleted_material_bearing_object_reclaims_mesh_and_material(tmp_path):
    class _BlockDict(dict):
        def __init__(self, name, mats=None):
            super().__init__()
            self.name = name
            self.users = 0
            self.materials = mats if mats is not None else []
            self.vertices = []
            self.edges = []
            self.polygons = []
            self.loops = []

        def as_pointer(self):
            return id(self)

    class _Store(list):
        def get(self, name):
            return next((x for x in self if x.name == name), None)

        def new(self, name):
            b = _BlockDict(name)
            self.append(b)
            return b

        def remove(self, b):
            for m in getattr(b, "materials", ()):
                m.users = max(0, m.users - 1)
            super().remove(b)

    meshes = _Store()
    mats = _Store()
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9701)
    scene.collection = SimpleNamespace(
        objects=SimpleNamespace(link=lambda o: scene.objects.append(o)),
        children=SimpleNamespace(get=lambda n: None),
        as_pointer=lambda: 9702,
    )

    class _ObjStore(list):
        def remove(self, o, do_unlink=True):
            if o in scene.objects:
                scene.objects.remove(o)
            if o.data is not None:
                o.data.users = max(0, o.data.users - 1)

        def __iter__(self):
            return iter(scene.objects)

    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(
            scenes=[scene],
            objects=_ObjStore(),
            meshes=meshes,
            materials=mats,
        ),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])

    for _scrub in range(3):
        rep = rb.BlenderReplayer(fake_bpy, sess)
        rep.scene = scene
        rep.view_layer = SimpleNamespace(objects=SimpleNamespace(active=None))
        rep._clear()
        mat = rep._material("MatA")
        mat.users = 1
        mesh = meshes.new("CubeMesh")
        mesh[rb.REPLAY_MESH_MARK] = 1
        mesh.materials = [mat]
        mesh.users = 1
        obj = _make_obj("Cube", scene=scene, data=mesh)
        scene.objects.append(obj)
        rep._bind("Cube", obj)
        # Delete the object during replay (would previously orphan mesh + retain mat!)
        rep._on_object_removed({"seq": 2, "type": "object_removed", "actor": "human"}, {"object": "Cube"})
        assert len(meshes) == 0
        # Next scrub clears zero-user replay material
        rep2 = rb.BlenderReplayer(fake_bpy, sess)
        rep2.scene = scene
        rep2.view_layer = SimpleNamespace(objects=SimpleNamespace(active=None))
        rep2._clear()
        assert len(meshes) == 0
        assert len(mats) == 0
