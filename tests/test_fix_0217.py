"""Behavioral regression tests for 0.2.17 (closing all 5 Codex 0.2.16 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tests.test_fix_0216 import _PropCollection
from tessera_recorder import replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: mesh.separate material & Object Mode multi-object bounds

def test_mesh_separate_material_and_object_mode_all_selected_refused_before_call(tmp_path):
    # Case A: 11,000 disconnected cubes (88k verts, 264k corners) separated by MATERIAL -> 264k > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 80001)
    cubes = _make_obj("Cubes", verts=88000, edges=132000, polys=66000, loops=264000, mode="EDIT", scene=scene)
    scene.objects = _ObjList([cubes])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cubes))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cubes]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(separate=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.separate", "params": {"type": "MATERIAL"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED

    # Case B: Object Mode active ordinary cube (8 verts) + selected 16,000-cube mesh (128k verts) -> 256k+ > 250k!
    small = _make_obj("Small", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    big = _make_obj("Big", verts=128000, edges=192000, polys=96000, loops=384000, mode="OBJECT", scene=scene)
    small.select_get = lambda view_layer=None: True
    big.select_get = lambda view_layer=None: True
    scene.objects = _ObjList([small, big])
    vl.objects.active = small

    replayer._operator({
        "seq": 2, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.separate", "params": {"type": "MATERIAL"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #2: SKIN modifier refused fail-closed (incl. object.modifier_add(type="SKIN"))

def test_skin_modifier_refused_in_operator_modifier_problem_and_estimator(tmp_path):
    assert rp.operator_problem("object.modifier_add", {"type": "SKIN"}) is not None
    assert rp.modifier_problem({"name": "Skin", "type": "SKIN", "settings": {}}) is not None
    _est, err = rp.estimate_modifier_vertices(501, [{"name": "Skin", "type": "SKIN", "settings": {}}], base_edges=500)
    assert err is not None and "SKIN" in err

    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 80002)
    chain = _make_obj("Chain", verts=501, edges=500, polys=0, loops=0, mode="OBJECT", scene=scene)
    scene.objects = _ObjList([chain])
    vl = SimpleNamespace(objects=SimpleNamespace(active=chain))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[chain]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(modifier_add=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.modifier_add", "params": {"type": "SKIN"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3: Complex SOLIDIFY (NON_MANIFOLD) refused fail-closed

def test_complex_solidify_non_manifold_refused():
    spec = {"name": "Sol", "type": "SOLIDIFY", "settings": {"solidify_mode": "NON_MANIFOLD", "thickness": 0.1}}
    assert rp.modifier_problem(spec) is not None
    _est, err = rp.estimate_modifier_vertices(110000, [spec], limit=250000, base_edges=132000, base_faces=44000, base_corners=132000)
    assert err is not None and "NON_MANIFOLD" in err


# --------------------------------------------------------------------------- #4: mods.move() failure aborts IMMEDIATELY before creating B

def test_modifier_move_failure_aborts_immediately_before_creating_b(tmp_path):
    # Live: Tri -> Sub(4) -> A(2); Wanted: Sub(4) -> Tri -> A(2) -> B(64); mods.move() raises!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 80003)
    arr_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    sub_rna = SimpleNamespace(properties=_PropCollection([
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ]))
    tri_rna = SimpleNamespace(properties=_PropCollection([]))
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    created = []

    class _FailingMoveModList(list):
        def get(self, name, default=None):
            return next((m for m in self if m.name == name), default)
        def new(self, name, type):
            created.append(name)
            m = SimpleNamespace(name=name, type=type, count=2, bl_rna=arr_rna)
            self.append(m)
            return m
        def remove(self, m):
            super().remove(m)
        def move(self, _src, _dst):
            raise RuntimeError("move failed")

    cube.modifiers = _FailingMoveModList([
        SimpleNamespace(name="Tri", type="TRIANGULATE", bl_rna=tri_rna),
        SimpleNamespace(name="Sub", type="SUBSURF", levels=4, render_levels=4, bl_rna=sub_rna),
        SimpleNamespace(name="A", type="ARRAY", count=2, bl_rna=arr_rna),
    ])
    scene.objects = _ObjList([cube])
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube]),
        context=SimpleNamespace(scene=scene, view_layer=SimpleNamespace(objects=SimpleNamespace(active=cube))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene

    with pytest.raises(rb.ReplayAbort, match="could not reorder"):
        replayer._apply_modifiers(cube, [
            {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 4, "render_levels": 4}},
            {"name": "Tri", "type": "TRIANGULATE", "settings": {}},
            {"name": "A", "type": "ARRAY", "settings": {"count": 2}},
            {"name": "B", "type": "ARRAY", "settings": {"count": 64}},
        ])
    assert created == []  # B was NEVER created!


# --------------------------------------------------------------------------- #5: SUBSURF default render_levels=2 catches 3,000 cubes (294,000 > 250k)

def test_subsurf_default_render_levels_2_refused_for_3000_cubes(tmp_path):
    # 3,000 cubes: V=24k, E=36k, F=18k, C=72k; default SUBSURF (levels=1, render_levels=2) -> 294,000 > 250k!
    est, err = rp.estimate_modifier_vertices(
        24000, [{"name": "Sub", "type": "SUBSURF", "settings": {}}],
        limit=250000, base_edges=36000, base_faces=18000, base_corners=72000,
    )
    assert est == 294000 and err is not None

    # Also verify object.modifier_add(type="SUBSURF") refused BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 80004)
    cubes = _make_obj("Cubes3k", verts=24000, edges=36000, polys=18000, loops=72000, mode="OBJECT", scene=scene)
    scene.objects = _ObjList([cubes])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cubes))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cubes]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(modifier_add=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.modifier_add", "params": {"type": "SUBSURF"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
