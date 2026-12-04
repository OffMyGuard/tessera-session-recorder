"""Behavioral regression tests for 0.2.18 (closing all 3 Codex 0.2.17 findings)."""
from __future__ import annotations

from types import SimpleNamespace

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tests.test_fix_0216 import _PropCollection
from tessera_recorder import replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: DECIMATE(COLLAPSE, use_collapse_triangulate=True) -> SUBSURF(2)

def test_decimate_collapse_triangulate_subsurf2_refused_in_estimator_and_modifier_add(tmp_path):
    # 2,000 disconnected cubes: V=16k, E=24k, F=12k, C=48k
    # DECIMATE(COLLAPSE, use_collapse_triangulate=True) -> SUBSURF(2) = 292,000 > 250k!
    specs = [
        {"name": "Dec", "type": "DECIMATE", "settings": {
            "decimate_type": "COLLAPSE", "ratio": 0.999999,
            "use_collapse_triangulate": True, "use_symmetry": False,
        }},
        {"name": "Sub", "type": "SUBSURF", "settings": {"levels": 2, "render_levels": 2}},
    ]
    est, err = rp.estimate_modifier_vertices(
        16000, specs, limit=250000, base_edges=24000, base_faces=12000, base_corners=48000,
    )
    assert est == 292000 and err is not None

    # Also verify adding SUBSURF to an existing triangulating DECIMATE stack is refused BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 90001)
    dec_rna = SimpleNamespace(properties=_PropCollection([
        SimpleNamespace(identifier="decimate_type", is_readonly=False, type="ENUM"),
        SimpleNamespace(identifier="ratio", is_readonly=False, type="FLOAT"),
        SimpleNamespace(identifier="use_collapse_triangulate", is_readonly=False, type="BOOLEAN"),
    ]))
    cubes = _make_obj("Cubes2k", verts=16000, edges=24000, polys=12000, loops=48000, mode="OBJECT", scene=scene)
    cubes.modifiers = [SimpleNamespace(
        name="Dec", type="DECIMATE", decimate_type="COLLAPSE", ratio=0.999999,
        use_collapse_triangulate=True, bl_rna=dec_rna,
    )]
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


# --------------------------------------------------------------------------- #2: mesh.edge_split(type="VERT") on wire chain

def test_edge_split_vert_wire_chain_refused_before_call(tmp_path):
    # Wire chain: 130,001 verts, 130,000 edges, 0 face corners -> edge_split(VERT) -> 260,000 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 90002)
    wire = _make_obj("WireChain", verts=130001, edges=130000, polys=0, loops=0, mode="EDIT", scene=scene)
    scene.objects = _ObjList([wire])
    vl = SimpleNamespace(objects=SimpleNamespace(active=wire))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[wire]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(mesh=SimpleNamespace(edge_split=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.edge_split", "params": {"type": "VERT"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED


# --------------------------------------------------------------------------- #3: object.modifier_add inserts BEFORE pinned (use_pin_to_last) modifiers

def test_modifier_add_respects_use_pin_to_last_and_refuses_before_call(tmp_path):
    # 2,000 cubes with pinned SUBSURF(2, use_pin_to_last=True); adding TRIANGULATE inserts BEFORE SUBSURF -> 292,000 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 90003)
    sub_rna = SimpleNamespace(properties=_PropCollection([
        SimpleNamespace(identifier="levels", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="render_levels", is_readonly=False, type="INT"),
    ]))
    cubes = _make_obj("Cubes2k", verts=16000, edges=24000, polys=12000, loops=48000, mode="OBJECT", scene=scene)
    cubes.modifiers = [SimpleNamespace(
        name="Sub", type="SUBSURF", levels=2, render_levels=2,
        use_pin_to_last=True, bl_rna=sub_rna,
    )]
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
        "data": {"id": "object.modifier_add", "params": {"type": "TRIANGULATE"}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
