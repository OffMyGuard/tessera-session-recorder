"""Behavioral regression tests for 0.2.19 (closing both Codex 0.2.18 findings)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tests.test_fix_0216 import _PropCollection
from tessera_recorder import replay as rp, replay_blender as rb


# --------------------------------------------------------------------------- #1: Mixed face/wire mesh.edge_split(type="VERT")

def test_edge_split_mixed_face_and_wire_mesh_refused_before_call(tmp_path):
    # Mixed mesh: V=460, E=81,570, F=34,220, C=102,660 -> split result 262,260 > 250k -> refused before _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 91001)
    mixed = _make_obj("Mixed", verts=460, edges=81570, polys=34220, loops=102660, mode="EDIT", scene=scene)
    scene.objects = _ObjList([mixed])
    vl = SimpleNamespace(objects=SimpleNamespace(active=mixed))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[mixed]),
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


# --------------------------------------------------------------------------- #2: Shared-mesh datablock projection in _replace_mesh() and Edit Mode operators

def test_replace_mesh_shared_datablock_projects_all_instances_before_load_geometry(tmp_path):
    # Objects A and B share one 8-vert mesh; each has ARRAY(8); replacing A's mesh with 20,000 verts -> 320,000 > 250k!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 91002)
    arr_rna = SimpleNamespace(properties=_PropCollection([SimpleNamespace(identifier="count", is_readonly=False, type="INT")]))
    a = _make_obj("A", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    b = _make_obj("B", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    # Share exact same mesh datablock!
    b.data = a.data
    a.modifiers = [SimpleNamespace(name="ArrA", type="ARRAY", count=8, bl_rna=arr_rna)]
    b.modifiers = [SimpleNamespace(name="ArrB", type="ARRAY", count=8, bl_rna=arr_rna)]
    scene.objects = _ObjList([a, b])

    loaded = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[a, b]),
        context=SimpleNamespace(scene=scene, view_layer=SimpleNamespace(objects=SimpleNamespace(active=a))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(fake_bpy, rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []))
    replayer.scene = scene
    replayer.load_geometry = lambda *args, **kw: loaded.append(args)

    doc_20k = {"vertices": [0.0] * (20000 * 3), "edges": [], "corners": [], "face_starts": [], "face_sizes": []}
    with pytest.raises(rb.ReplayAbort, match="scene-wide"):
        replayer._replace_mesh(a, {"vertices": 20000, "digest": "0" * 16}, document=doc_20k)
    assert loaded == []  # Refused BEFORE load_geometry()!

    # Also verify Edit Mode operator on shared datablock projects across BOTH A and B before _call()!
    a.mode = "EDIT"
    a.data.vertices = [SimpleNamespace(co=(0.0, 0.0, 0.0)) for _ in range(10000)]
    called = []
    fake_bpy.ops = SimpleNamespace(mesh=SimpleNamespace(duplicate=_op_stub(called)))
    replayer.view_layer = fake_bpy.context.view_layer
    # Duplicate on A doubles shared mesh 10k -> 20k -> A(160k) + B(160k) = 320k > 250k -> refused before _call()!
    replayer._operator({
        "seq": 2, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "mesh.duplicate", "params": {}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
