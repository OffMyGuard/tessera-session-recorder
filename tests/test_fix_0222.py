"""Behavioral regression tests for 0.2.22 (closing Codex 0.2.21 REMESH/MULTIRES closed-world parity)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tests.test_fix_0216 import _PropCollection
from tessera_recorder import replay as rp, replay_blender as rb


def test_live_voxel_remesh_and_multires_refused_in_start_rebuild_false_and_duplicate(tmp_path):
    # Direct estimator checks: REMESH (VOXEL or any mode) and MULTIRES refused fail-closed
    remesh_spec = {
        "name": "Remesh", "type": "REMESH",
        "settings": {"mode": "VOXEL", "octree_depth": 4, "voxel_size": 0.005, "adaptivity": 0.0},
    }
    _e, err_rm = rp.estimate_modifier_vertices(8, [remesh_spec], base_edges=12, base_faces=6, base_corners=24)
    assert err_rm is not None and "REMESH" in err_rm
    _e, err_mr = rp.estimate_modifier_vertices(8, [{"name": "MR", "type": "MULTIRES", "settings": {}}],
                                               base_edges=12, base_faces=6, base_corners=24)
    assert err_mr is not None and "MULTIRES" in err_mr

    # Build a real start snapshot file and verify _start(rebuild=False) aborts BEFORE restoring selection/mode!
    sdir = tmp_path / "sess"
    (sdir / "snapshots").mkdir(parents=True)
    (sdir / "snapshots" / "0000.json").write_text(json.dumps({
        "session_id": "s1", "scene": "Scene", "mode": "OBJECT", "active": "Cube", "selected": ["Cube"],
        "objects": [{"name": "Cube", "type": "MESH", "mesh": {"vertices": 8, "edges": 12, "faces": 6}}],
    }), encoding="utf-8")

    scene = SimpleNamespace(name="Scene", objects=_ObjList(), as_pointer=lambda: 94001)
    rm_rna = SimpleNamespace(properties=_PropCollection([
        SimpleNamespace(identifier="mode", is_readonly=False, type="ENUM"),
        SimpleNamespace(identifier="octree_depth", is_readonly=False, type="INT"),
        SimpleNamespace(identifier="voxel_size", is_readonly=False, type="FLOAT"),
        SimpleNamespace(identifier="adaptivity", is_readonly=False, type="FLOAT"),
    ]))
    cube = _make_obj("Cube", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    cube.modifiers = [SimpleNamespace(
        name="Remesh", type="REMESH", mode="VOXEL", octree_depth=4,
        voxel_size=0.005, adaptivity=0.0, bl_rna=rm_rna,
    )]
    cube.select_get = lambda view_layer=None: True
    scene.objects = _ObjList([cube])
    vl = SimpleNamespace(objects=SimpleNamespace(active=cube))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[cube]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(duplicate=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    sess = rp.Session(sdir, {"session_id": "s1", "format_version": 2}, [])
    replayer = rb.BlenderReplayer(fake_bpy, sess, target="current", rebuild=False)
    replayer.scene = scene
    replayer.view_layer = vl

    # 1. _start(rebuild=False) refuses the live REMESH(VOXEL) stack immediately!
    with pytest.raises(rb.ReplayAbort, match="REMESH"):
        replayer._start({"seq": 0, "type": "snapshot", "data": {"file": "snapshots/0000.json"}})

    # 2. Independently, object.duplicate(linked=False) is refused BEFORE _call()!
    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.duplicate", "params": {"linked": False}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
    assert "REMESH" in (replayer.rows[-1].get("reason") or "")
