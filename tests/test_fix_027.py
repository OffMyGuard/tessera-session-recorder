"""Behavioral regression tests for 0.2.7 (closing all 6 Codex 0.2.6 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tessera_recorder import replay as rp
from tessera_recorder import replay_blender as rb


class _ObjList(list):
    def get(self, name):
        return next((o for o in self if o.name == name), None)


class _RemList(list):
    def remove(self, item, do_unlink=True):
        super().remove(item)


def _make_mesh(verts=8, edges=12, polys=6, loops=24, users=1):
    props = {}

    class _Mesh:
        def __init__(self):
            self.vertices = [SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(verts)]
            self.edges = [0] * edges
            self.polygons = [0] * polys
            self.loops = [0] * loops
            self.materials = []
            self.users = users

        def as_pointer(self):
            return id(self)

        def get(self, k, default=None):
            return props.get(k, default)

        def __setitem__(self, k, v):
            props[k] = v

        def __getitem__(self, k):
            return props[k]

    return _Mesh()


def _make_obj(name, verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=None, data=None):
    if data is None:
        data = _make_mesh(verts=verts, edges=edges, polys=polys, loops=loops)
    obj = SimpleNamespace(
        name=name, type="MESH", mode=mode, data=data, modifiers=[], material_slots=[],
        parent=None, location=(0.0, 0.0, 0.0), rotation_mode="XYZ",
        rotation_euler=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0),
        users_scene=(scene,) if scene else (), users_collection=(),
        update_from_editmode=lambda: True,
    )
    obj.as_pointer = lambda o=obj: id(o)
    obj.select_get = lambda view_layer=None: True
    obj.select_set = lambda v, view_layer=None: None
    return obj


# --------------------------------------------------------------------------- #1: TRIANGULATE -> EDGE_SPLIT & genus-g SUBSURF

def test_exact_vefc_triangulate_edgesplit_and_high_genus_subsurf():
    # 120 cubes: V=960, E=1440, F=720, C=2880.
    # TRIANGULATE turns 720 quads into 1440 tris -> C' = 3 * 1440 = 4320.
    # EDGE_SPLIT -> V' = 960 + 4320 = 5280.
    # ARRAY(64) -> 5280 * 64 = 337,920 > 250,000 -> REFUSED!
    specs_tri = [
        {"name": "Tri", "type": "TRIANGULATE", "settings": {}},
        {"name": "ES", "type": "EDGE_SPLIT", "settings": {}},
        {"name": "Arr", "type": "ARRAY", "settings": {"count": 64}},
    ]
    assert rp.modifier_stack_problem(
        960, specs_tri, limit=250000, base_edges=1440, base_faces=720, base_corners=2880
    ) is not None

    # High-genus mesh where E > 3V: V=10000, E=31000, F=20000, C=60000.
    # SUBSURF(levels=1): V' = V + E + F = 61,000; ARRAY(5) -> 305,000 > 250,000 -> REFUSED!
    specs_sub = [
        {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 1, "render_levels": 1}},
        {"name": "Arr", "type": "ARRAY", "settings": {"count": 5}},
    ]
    est, err = rp.estimate_modifier_vertices(
        10000, specs_sub, base_edges=31000, base_faces=20000, base_corners=60000
    )
    assert est == 305000 and err is not None
    assert rp.modifier_stack_problem(
        10000, specs_sub, limit=250000, base_edges=31000, base_faces=20000, base_corners=60000
    ) is not None


# --------------------------------------------------------------------------- #2: Edit Mode primitive exact (V,E,F,C) under EDGE_SPLIT

def test_edit_mode_cylinder_under_edgesplit_array_refused(tmp_path):
    # 160 loose verts + Edit-Mode primitive_cylinder_add(vertices=256) under EDGE_SPLIT -> ARRAY(64) -> ARRAY(4).
    # Cylinder adds V=514, C=1536 -> total V=674, C=1536 -> EDGE_SPLIT V'=2210 -> *256 = 565,760 > 250,000!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9701)
    obj = _make_obj("Loose", verts=160, edges=0, polys=0, loops=0, mode="EDIT", scene=scene)
    _arr_rna = SimpleNamespace(properties=[SimpleNamespace(identifier="count", is_readonly=False, type="INT")])
    obj.modifiers = [
        SimpleNamespace(name="ES", type="EDGE_SPLIT"),
        SimpleNamespace(name="A1", type="ARRAY", count=64, bl_rna=_arr_rna),
        SimpleNamespace(name="A2", type="ARRAY", count=4, bl_rna=_arr_rna),
    ]
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl
    prob = replayer._growth_problem("mesh.primitive_cylinder_add", {"vertices": 256})
    assert prob is not None and "limit" in prob.lower()


# --------------------------------------------------------------------------- #3: fill_grid quadratic, inset, & fail-closed _sync_edit_meshes

def test_fill_grid_quadratic_inset_and_sync_fail_closed(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9702)
    obj = _make_obj("GridBase", verts=2000, edges=2000, polys=0, loops=0, mode="EDIT", scene=scene)
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl

    # mesh.fill_grid(span=500) -> (500+1)^2 = 251,001 + 2000 > 250,000 -> REFUSED!
    assert replayer._growth_problem("mesh.fill_grid", {"span": 500}) is not None

    # mesh.inset on a 60k-vert mesh with 180k loops under ARRAY(2) -> (60k + 180k) * 2 = 480k > 250k -> REFUSED!
    big = _make_obj("Big", verts=60000, edges=120000, polys=60000, loops=180000, mode="EDIT", scene=scene)
    big.modifiers = [SimpleNamespace(name="A1", type="ARRAY", count=2)]
    scene.objects = _ObjList([big])
    vl.objects.active = big
    assert replayer._growth_problem("mesh.inset", {}) is not None

    # _sync_edit_meshes must raise ReplayAbort if update_from_editmode() fails!
    def _boom():
        raise RuntimeError("editmode sync failed")

    big.update_from_editmode = _boom
    with pytest.raises(rb.ReplayAbort, match="Edit Mode geometry"):
        replayer._sync_edit_meshes()


# --------------------------------------------------------------------------- #4: multi-object Edit Mode barrier & rename preservation

def test_multi_object_unresynced_barrier_and_rename_migration(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9703)
    obj_a = _make_obj("ObjA", verts=8, mode="EDIT", scene=scene)
    obj_b = _make_obj("ObjB", verts=8, mode="EDIT", scene=scene)
    scene.objects = _ObjList([obj_a, obj_b])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj_a))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj_a, obj_b]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(subdivide=lambda *a, **kw: called.append(kw) or {"FINISHED"})),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl
    replayer._bind("ObjA", obj_a)
    replayer._bind("ObjB", obj_b)
    replayer._unresynced.add("ObjB")

    # Even with apply_context=False and ObjA active, ObjB is in Edit Mode and unresynced -> MUST SKIP!
    replayer._operator({
        "seq": 10, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.subdivide", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
    assert replayer.rows[-1]["skip_class"] == "unresynced_mesh"

    # Renaming ObjB -> ObjBRenamed must preserve the _unresynced barrier under the new name!
    replayer._on_object_renamed(
        {"seq": 11, "type": "object_renamed", "actor": "human"},
        {"from": "ObjB", "to": "ObjBRenamed"},
    )
    assert "ObjB" not in replayer._unresynced
    assert "ObjBRenamed" in replayer._unresynced


# --------------------------------------------------------------------------- #5: operator-created primitive mesh marked & reclaimed

def test_operator_created_mesh_is_marked_and_reclaimed_on_delete(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9704)
    meshes = _RemList()
    created_mesh = _make_mesh(verts=8, users=1)
    created_obj = _make_obj("Cube", mode="OBJECT", scene=scene, data=created_mesh)
    vl = SimpleNamespace(objects=SimpleNamespace(active=None))

    def _add_cube(*args, **kwargs):
        meshes.append(created_mesh)
        scene.objects.append(created_obj)
        vl.objects.active = created_obj
        return {"FINISHED"}

    _add_cube.get_rna_type = lambda: SimpleNamespace(properties=[])
    _add_cube.poll = lambda: True

    def _delete(*args, **kwargs):
        scene.objects.remove(created_obj)
        created_mesh.users = 0
        return {"FINISHED"}

    _delete.get_rna_type = lambda: SimpleNamespace(properties=[])
    _delete.poll = lambda: True

    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=scene.objects, meshes=meshes, materials=[]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(
            mesh=SimpleNamespace(primitive_cube_add=_add_cube),
            object=SimpleNamespace(delete=_delete),
        ),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.primitive_cube_add", "params": {}},
    })
    assert bool(created_mesh.get(rb.REPLAY_MESH_MARK)) is True

    replayer._operator({
        "seq": 2, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.delete", "params": {}},
    })
    assert created_mesh not in meshes


# --------------------------------------------------------------------------- #6: isolation checked BEFORE update_from_editmode()

def test_sync_edit_meshes_checks_isolation_before_mutating_shared_mesh(tmp_path):
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 9705)
    other_scene = SimpleNamespace(name="UserScene", objects=_ObjList(), as_pointer=lambda: 9706)
    shared_mesh = _make_mesh(verts=8, users=2)
    obj = _make_obj("SharedEdit", mode="EDIT", scene=scene, data=shared_mesh)
    other_obj = _make_obj("UserObj", mode="OBJECT", scene=other_scene, data=shared_mesh)
    scene.objects = _ObjList([obj])
    other_scene.objects = _ObjList([other_obj])

    sync_called = []
    obj.update_from_editmode = lambda: sync_called.append(True)

    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene, other_scene], objects=[obj, other_obj]),
        context=SimpleNamespace(scene=scene),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess)
    replayer.scene = scene

    with pytest.raises(rb.ReplayAbort, match="shares"):
        replayer._check_budget()
    assert sync_called == []
