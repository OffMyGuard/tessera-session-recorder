"""The source-only replay launcher, the replay command line and the e2e script's outer part.

No Blender is started here: every test that reaches the launcher either is
refused before anything starts or runs a small Python child process instead.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import build_zip
import mini_blender as mb
from test_replay import record_scenario
from tessera_recorder import cli, launch
from tessera_recorder import replay as rp

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------- what ships

def test_launcher_is_source_only_and_the_audit_would_flag_it():
    shipped = {arc.rsplit("/", 1)[-1] for arc, _path in build_zip.collect()}
    assert build_zip.SOURCE_ONLY == {"launch.py", "blender_runner.py"}
    assert not shipped & build_zip.SOURCE_ONLY
    assert {"replay.py", "replay_blender.py", "blender_scene.py"} <= shipped
    problems = build_zip.check_sources([("launch.py", ROOT / "tessera_recorder" / "launch.py")])
    assert any("subprocess" in p for p in problems)   # it is excluded on purpose, not because it is clean


def test_shipped_replay_code_never_imports_bpy_or_starts_programs():
    for name in ("replay.py", "replay_blender.py", "blender_scene.py"):
        text = (ROOT / "tessera_recorder" / name).read_text("utf-8")
        assert "import bpy" not in text and "subprocess" not in text, name


# ---------------------------------------------------------------- launcher

def test_build_command_is_one_background_factory_blender():
    command = launch.build_command("/opt/blender/blender", "/tmp/job.json")
    assert command[:5] == ["/opt/blender/blender", "-b", "--factory-startup", "--disable-autoexec", "-noaudio"]
    assert command[-2:] == ["--", "/tmp/job.json"] and "--python" in command
    with_file = launch.build_command("blender", "job.json", start_blend="start.blend")
    assert with_file.index("start.blend") < with_file.index("--python")


def test_sandbox_env_points_every_user_folder_inside_the_sandbox(tmp_path):
    env = launch.sandbox_env(tmp_path, {"PYTHONPATH": "x", "TESSERA_RECORDINGS_DIR": "y", "KEEP": "1"})
    for key in ("BLENDER_USER_RESOURCES", "BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS",
                "BLENDER_USER_DATAFILES", "BLENDER_USER_EXTENSIONS", "TMP", "TEMP", "TMPDIR"):
        assert Path(env[key]).is_dir() and tmp_path in Path(env[key]).parents
    assert "PYTHONPATH" not in env and "TESSERA_RECORDINGS_DIR" not in env and env["KEEP"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"


def test_resolve_blender_refuses_missing_paths_and_the_launcher(tmp_path):
    with pytest.raises(launch.LaunchRefused):
        launch.resolve_blender(None)
    with pytest.raises(launch.LaunchRefused):
        launch.resolve_blender(tmp_path / "nope")
    launcher = tmp_path / "blender-launcher.exe"
    launcher.write_bytes(b"")
    with pytest.raises(launch.LaunchRefused, match="launcher"):
        launch.resolve_blender(launcher)
    folder = tmp_path / "install"
    folder.mkdir()
    (folder / "blender").write_bytes(b"")
    assert launch.resolve_blender(folder) == (folder / "blender").resolve()


def test_memory_gate_refuses_above_the_limit_or_when_unmeasurable():
    assert launch.check_system_ram(85, probe=lambda: 40.0) == 40.0
    with pytest.raises(launch.LaunchRefused, match="90% used"):
        launch.check_system_ram(85, probe=lambda: 90.0)
    with pytest.raises(launch.LaunchRefused, match="cannot be measured"):
        launch.check_system_ram(85, probe=lambda: None)
    measured = launch.system_ram_percent()
    assert measured is None or 0 < measured <= 100


def test_run_replay_starts_nothing_when_memory_is_high(tmp_path):
    with pytest.raises(launch.LaunchRefused):
        launch.run_replay(sys.executable, tmp_path, tmp_path / "r.jsonl", ram_probe=lambda: 99.0)


def test_watchdog_stops_its_own_child_on_the_time_limit():
    command = [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"]
    result = launch.watch(command, dict(os.environ), timeout=1.0, max_memory_mb=4096, poll=0.1)
    assert result["killed"] == "timeout" and result["elapsed_s"] < 30 and "up" in result["lines"]


def test_watchdog_stops_its_own_child_on_the_memory_limit():
    command = [sys.executable, "-c",
               "import time; block = bytearray(300 * 1024 * 1024); print('allocated', flush=True); time.sleep(60)"]
    result = launch.watch(command, dict(os.environ), timeout=60.0, max_memory_mb=150, poll=0.1)
    assert result["killed"] == "memory" and result["peak_memory_mb"] > 150


def test_watchdog_reports_a_normal_exit_and_the_summary_line():
    payload = {"result": "matched", "steps": 3}
    command = [sys.executable, "-c", "print('noise'); print(%r)" % (launch.SUMMARY_PREFIX + json.dumps(payload))]
    result = launch.watch(command, dict(os.environ), timeout=60.0, max_memory_mb=4096, poll=0.05)
    assert result["killed"] is None and result["exit_code"] == 0
    assert launch.parse_summary(result["lines"]) == payload
    assert launch.parse_summary(["TESSERA_REPLAY_SUMMARY {bad"]) is None


# ------------------------------------------------------------- command line

@pytest.fixture
def session(tmp_path):
    folder, _events, _seqs, _bpy = record_scenario(tmp_path)
    return folder


def test_cli_dry_run_writes_a_planned_report(session, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["replay", str(session), "--dry-run", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["result"] == "planned" and summary["skipped_by_class"]["file_or_dialog"] == 1
    rows, written = rp.read_report(summary["report"])
    assert written["result"] == "planned" and Path(summary["report"]).parent == tmp_path


def test_cli_refuses_a_report_inside_the_session(session, capsys):
    assert cli.main(["replay", str(session), "--dry-run", "--report", str(session / "r.jsonl")]) == 2
    assert "inside the session folder" in capsys.readouterr().err


def test_cli_refuses_without_a_usable_blender(session, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("TESSERA_RECORDER_BLENDER", raising=False)
    code = cli.main(["replay", str(session), "--blender", str(tmp_path / "no-blender-here"),
                     "--report", str(tmp_path / "r.jsonl")])
    assert code == 2 and capsys.readouterr().err.startswith("error:")


def test_cli_refuses_a_start_blend_that_is_not_the_recorded_file(session, tmp_path, capsys):
    other = tmp_path / "other.blend"
    other.write_bytes(b"BLENDER-not-the-one")
    code = cli.main(["replay", str(session), "--blender", str(tmp_path / "x"), "--start-blend", str(other),
                     "--report", str(tmp_path / "r.jsonl")])
    assert code == 2 and "blend_sha256" in capsys.readouterr().err


def test_cli_refuses_an_invalid_session(tmp_path, capsys):
    (tmp_path / "empty").mkdir()
    assert cli.main(["replay", str(tmp_path / "empty"), "--dry-run"]) == 2


def test_cli_refuses_to_overwrite_an_out_file(session, tmp_path, capsys):
    out = tmp_path / "exists.blend"
    out.write_bytes(b"x")
    assert cli.main(["replay", str(session), "--blender", str(tmp_path / "x"), "--out", str(out)]) == 2
    assert "already exists" in capsys.readouterr().err


# ------------------------------------------------------------ e2e script, outer part

def test_e2e_script_refuses_cleanly_and_prints_json(tmp_path):
    env = dict(os.environ)
    env.pop("TESSERA_RECORDER_BLENDER", None)
    out = subprocess.run([sys.executable, str(ROOT / "tests" / "e2e_replay_check.py"),
                          "--blender", str(tmp_path / "no-blender-here")],
                         capture_output=True, text=True, timeout=120, env=env)
    result = json.loads(out.stdout)
    assert out.returncode == 2 and result["exit_code"] == 2 and result["ok"] is False and result["refused"]


def test_blender_runner_reports_a_bad_job_as_one_summary_line(tmp_path):
    """The runner inside Blender, minus Blender: a stand-in bpy module on the path."""
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "bpy.py").write_text("", encoding="utf-8")
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"package_root": str(ROOT), "session": str(tmp_path / "missing"),
                               "report": str(tmp_path / "r.jsonl"), "until_step": None, "out": None,
                               "start_blend": None}), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(fake))
    out = subprocess.run([sys.executable, str(ROOT / "tessera_recorder" / "blender_runner.py"), "--", str(job)],
                         capture_output=True, text=True, timeout=60, env=env)
    summary = launch.parse_summary(out.stdout.splitlines())
    assert summary["refused"] is True and "not a session folder" in summary["error"]


def test_mini_blender_is_not_mistaken_for_blender():
    assert "stand-in" in mb.make().app.version_string
