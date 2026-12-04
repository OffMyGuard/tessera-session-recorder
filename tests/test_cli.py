"""The command line, run the way a user runs it: python -m tessera_recorder ..."""
import json
import os
import subprocess
import sys
from pathlib import Path

from tessera_recorder.recorder import Recorder

ROOT = Path(__file__).resolve().parents[1]


def run(*args, env_extra=None):
    env = dict(os.environ)
    env.pop("TESSERA_RECORDINGS_DIR", None)
    env.pop("BLENDER_USER_CONFIG", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "tessera_recorder", *map(str, args)], cwd=str(ROOT),
                          env=env, capture_output=True, text=True, timeout=60)


def make_session(root, fake):
    fake.add("Cube")
    rec = Recorder(scene_state=fake.state, operators=fake.operators, snapshot=fake.snapshot)
    folder = rec.start(root)
    fake.run_ui_operator("transform.translate", "Move", {"value": [1.0, 0.0, 0.0]})
    fake.obj("Cube")["location"] = [1.0, 0.0, 0.0]
    rec.poll()
    with rec.agent_step("bot"):
        fake.obj("Cube")["scale"] = [2.0, 2.0, 2.0]
    rec.stop()
    return folder


def test_validate_ok_and_json(tmp_path, fake_scene):
    folder = make_session(tmp_path, fake_scene)
    result = run("validate", folder)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("VALID")
    result = run("validate", folder, "--json")
    report = json.loads(result.stdout)
    assert report["ok"] is True and report["stats"]["events"] > 5


def test_validate_failure_exit_codes(tmp_path, fake_scene):
    folder = make_session(tmp_path, fake_scene)
    (folder / "session.json").write_text("{broken", "utf-8")
    result = run("validate", folder)
    assert result.returncode == 1 and "INVALID" in result.stdout
    assert run("validate", tmp_path / "nope").returncode == 2


def test_summarize(tmp_path, fake_scene):
    folder = make_session(tmp_path, fake_scene)
    result = run("summarize", folder)
    assert result.returncode == 0 and "transform.translate" in result.stdout and "Agents" in result.stdout
    summary = json.loads(run("summarize", folder, "--json").stdout)
    assert summary["agents"] == {"bot": 3} and summary["by_actor"]["human"] >= 2


def test_where_reports_source(tmp_path):
    result = run("where", "--json", env_extra={"TESSERA_RECORDINGS_DIR": str(tmp_path / "env")})
    data = json.loads(result.stdout)
    assert data["source"] == "environment" and data["path"] == str(tmp_path / "env")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "tessera_recorder.json").write_text(json.dumps({"recordings_dir": str(tmp_path / "c")}), "utf-8")
    data = json.loads(run("where", "--json", "--config-dir", cfg).stdout)
    assert data["source"] == "config_file" and data["path"] == str(tmp_path / "c")
    data = json.loads(run("where", "--json", "--preference", tmp_path / "p", "--config-dir", cfg).stdout)
    assert data["source"] == "preferences"
    data = json.loads(run("where", "--json", env_extra={"BLENDER_USER_CONFIG": str(cfg)}).stdout)
    assert data["source"] == "config_file"
    assert not (tmp_path / "c").exists()  # "where" never creates folders


def test_list(tmp_path, fake_scene):
    make_session(tmp_path, fake_scene)
    data = json.loads(run("list", tmp_path, "--json").stdout)
    assert len(data["sessions"]) == 1 and data["sessions"][0]["status"] == "complete"
