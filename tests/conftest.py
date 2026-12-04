import pytest

from tessera_recorder import config


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Tests never see the real recordings or actor settings of the machine running them."""
    monkeypatch.delenv(config.ENV_RECORDINGS_DIR, raising=False)
    monkeypatch.delenv(config.ENV_ACTOR, raising=False)
    monkeypatch.delenv("BLENDER_USER_CONFIG", raising=False)


class FakeScene:
    """Drives the core Recorder without Blender: a dictionary scene plus an operator history."""

    def __init__(self):
        self.mode = "OBJECT"
        self.active = None
        self.selected = []
        self.objects = {}
        self.history = []
        self._next = 1
        self.fail_scene = False

    def add(self, name, kind="MESH", verts=8):
        key = self._next
        self._next += 1
        self.objects[key] = {
            "name": name, "type": kind, "data": name if kind == "MESH" else None, "parent": None,
            "editing": False, "location": [0.0, 0.0, 0.0], "rotation_mode": "XYZ",
            "rotation": [0.0, 0.0, 0.0], "scale": [1.0, 1.0, 1.0], "materials": [],
            "mesh": {"vertices": verts, "edges": 12, "faces": 6, "digest": "a1b2c3d4e5f60718"} if kind == "MESH" else None,
        }
        self.active = name
        self.selected = [name]
        return key

    def key_of(self, name):
        return next(k for k, o in self.objects.items() if o["name"] == name)

    def obj(self, name):
        return self.objects[self.key_of(name)]

    def state(self):
        if self.fail_scene:
            raise RuntimeError("scene unavailable")
        import copy
        return {"mode": self.mode, "active": self.active, "selected": list(self.selected),
                "objects": copy.deepcopy(self.objects)}

    def operators(self):
        return list(self.history)

    def run_ui_operator(self, op_id, name, params):
        self.history.append({"key": 1000 + len(self.history), "id": op_id, "name": name, "params": params})

    def snapshot(self, include_geometry, cap):
        objects = [{"name": o["name"], "type": o["type"], "location": o["location"], "mesh": o["mesh"]}
                   for o in self.objects.values()]
        if include_geometry:
            for entry in objects:
                entry["geometry"] = {"vertices": [[0, 0, 0], [1, 0, 0], [0, 1, 0]], "faces": [[0, 1, 2]]}
        return {"scene": "Scene", "objects": objects}


@pytest.fixture
def fake_scene():
    return FakeScene()
