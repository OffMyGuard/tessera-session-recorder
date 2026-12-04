"""Behavioral regression tests for 0.2.21 (closing Codex 0.2.20 Geometry Nodes / closed-world modifier finding)."""
from __future__ import annotations

from types import SimpleNamespace

from tests.test_fix_029 import _make_obj, _op_stub, _ObjList
from tests.test_fix_0216 import _PropCollection
from tessera_recorder import replay as rp, replay_blender as rb


def test_existing_geometry_nodes_modifier_rebuild_false_refused_before_call(tmp_path):
    # Direct estimator check: NODES and unknown modifier types are refused fail-closed,
    # while explicitly reviewed non-growing modifiers (SMOOTH, CAST, WELD) remain allowed.
    _e, err_nodes = rp.estimate_modifier_vertices(8, [{"name": "GN", "type": "NODES", "settings": {}}])
    assert err_nodes is not None and "NODES" in err_nodes
    _e, err_unknown = rp.estimate_modifier_vertices(8, [{"name": "Fut", "type": "FUTURE_MOD", "settings": {}}])
    assert err_unknown is not None and "FUTURE_MOD" in err_unknown
    est_ok, err_ok = rp.estimate_modifier_vertices(
        8, [{"name": "Sm", "type": "SMOOTH", "settings": {}}, {"name": "Wd", "type": "WELD", "settings": {}}],
    )
    assert est_ok == 8 and err_ok is None

    # End-to-end rebuild=False replay with live NODES modifier + object.duplicate(linked=False):
    # MUST be refused BEFORE _call()!
    scene = SimpleNamespace(name="Replay", objects=_ObjList(), as_pointer=lambda: 93001)
    gn_rna = SimpleNamespace(properties=_PropCollection([]))
    obj = _make_obj("GridHost", verts=8, edges=12, polys=6, loops=24, mode="OBJECT", scene=scene)
    obj.modifiers = [SimpleNamespace(name="GeometryNodes", type="NODES", bl_rna=gn_rna)]
    obj.select_get = lambda view_layer=None: True
    scene.objects = _ObjList([obj])
    vl = SimpleNamespace(objects=SimpleNamespace(active=obj))
    called = []
    fake_bpy = SimpleNamespace(
        data=SimpleNamespace(scenes=[scene], objects=[obj]),
        context=SimpleNamespace(scene=scene, view_layer=vl),
        ops=SimpleNamespace(object=SimpleNamespace(duplicate=_op_stub(called))),
        app=SimpleNamespace(background=True),
    )
    replayer = rb.BlenderReplayer(
        fake_bpy,
        rp.Session(tmp_path, {"session_id": "s1", "format_version": 2}, []),
        target="current",
        rebuild=False,
    )
    replayer.scene = scene
    replayer.view_layer = vl

    replayer._operator({
        "seq": 1, "type": "operator", "actor": "human", "apply_context": False,
        "data": {"id": "object.duplicate", "params": {"linked": False}},
    })
    assert called == []
    assert replayer.rows[-1]["status"] == rp.SKIPPED
    assert "NODES" in (replayer.rows[-1].get("reason") or "")
