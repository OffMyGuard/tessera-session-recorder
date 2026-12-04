"""Where recordings land: precedence, defaults, refusal of unusable folders, folder names."""
import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from tessera_recorder import config
from tessera_recorder.config import (
    RecordingsDirError,
    create_session_dir,
    ensure_writable,
    resolve_recordings_dir,
    session_folder_name,
)


def _write_toml(folder, value):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "tessera_recorder.toml").write_text("recordings_dir = '%s'\n" % value, encoding="utf-8")


def test_full_precedence_order(tmp_path):
    cfg = tmp_path / "cfg"
    _write_toml(cfg, str(tmp_path / "from_config"))
    env = {config.ENV_RECORDINGS_DIR: str(tmp_path / "from_env")}
    docs = tmp_path / "Docs"

    loc = resolve_recordings_dir(str(tmp_path / "from_pref"), env, [cfg], documents=docs)
    assert (loc.source, loc.path) == ("preferences", tmp_path / "from_pref")

    loc = resolve_recordings_dir("", env, [cfg], documents=docs)
    assert (loc.source, loc.path) == ("environment", tmp_path / "from_env")

    loc = resolve_recordings_dir(None, {}, [cfg], documents=docs)
    assert (loc.source, loc.path) == ("config_file", tmp_path / "from_config")
    assert loc.detail == str(cfg / "tessera_recorder.toml")

    loc = resolve_recordings_dir(None, {}, [], documents=docs)
    assert (loc.source, loc.path) == ("default", docs / "Tessera Recordings")


def test_blank_values_fall_through(tmp_path):
    env = {config.ENV_RECORDINGS_DIR: "   "}
    loc = resolve_recordings_dir("  ", env, [tmp_path / "missing"], documents=tmp_path)
    assert loc.source == "default"


def test_json_config_and_toml_wins_over_json(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "tessera_recorder.json").write_text(json.dumps({"recordings_dir": str(tmp_path / "j")}), "utf-8")
    loc = resolve_recordings_dir(None, {}, [cfg], documents=tmp_path)
    assert (loc.source, loc.path) == ("config_file", tmp_path / "j")
    _write_toml(cfg, str(tmp_path / "t"))
    assert resolve_recordings_dir(None, {}, [cfg], documents=tmp_path).path == tmp_path / "t"


def test_config_without_key_is_ignored(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "tessera_recorder.toml").write_text("# nothing here\nother = 'x'\n", "utf-8")
    assert resolve_recordings_dir(None, {}, [cfg], documents=tmp_path).source == "default"


def test_relative_config_path_is_relative_to_config_file(tmp_path):
    cfg = tmp_path / "cfg"
    _write_toml(cfg, "recs")
    assert resolve_recordings_dir(None, {}, [cfg]).path == cfg / "recs"


def test_broken_config_is_refused_not_skipped(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "tessera_recorder.json").write_text("{not json", "utf-8")
    with pytest.raises(RecordingsDirError, match="not valid"):
        resolve_recordings_dir(None, {}, [cfg])
    (cfg / "tessera_recorder.json").write_text(json.dumps({"recordings_dir": 5}), "utf-8")
    with pytest.raises(RecordingsDirError, match="must be a text path"):
        resolve_recordings_dir(None, {}, [cfg])


def test_minimal_toml_parser_matches_tomllib():
    text = 'recordings_dir = "D:\\\\Rec\\\\Sessions"  # comment\nname = \'lit\\eral\'\n[table]\nx = "no"\n'
    parsed = config._parse_toml_minimal(text)
    assert parsed == {"recordings_dir": "D:\\Rec\\Sessions", "name": "lit\\eral"}
    try:
        import tomllib
    except ImportError:
        return
    full = tomllib.loads(text)
    assert full["recordings_dir"] == parsed["recordings_dir"] and full["name"] == parsed["name"]


def test_home_and_env_vars_expand(tmp_path, monkeypatch):
    monkeypatch.setenv("TESSERA_TEST_ROOT", str(tmp_path))
    loc = resolve_recordings_dir(os.path.join("$TESSERA_TEST_ROOT", "x"), {}, [])
    assert loc.path == tmp_path / "x"
    assert resolve_recordings_dir("~", {}, []).path == Path.home()


def test_default_documents_per_platform(tmp_path):
    home = tmp_path / "home"
    assert config.documents_dir("darwin", {}, home) == home / "Documents"
    assert config.documents_dir("win32", {}, home, use_registry=False) == home / "Documents"
    assert config.documents_dir("linux", {}, home) == home / "Documents"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "user-dirs.dirs").write_text('XDG_DOCUMENTS_DIR="$HOME/Dokumente"\n', "utf-8")
    assert config.documents_dir("linux", {}, home) == home / "Dokumente"
    assert config.default_recordings_dir(platform="darwin", environ={}, home=home) == \
        home / "Documents" / "Tessera Recordings"


def test_real_platform_default_ends_with_folder_name():
    loc = resolve_recordings_dir(None, {}, [])
    assert loc.source == "default" and loc.path.name == "Tessera Recordings"


def test_ensure_writable_creates_missing_folders(tmp_path):
    target = tmp_path / "a" / "b" / "c"
    assert ensure_writable(target) == target and target.is_dir()
    assert list(target.iterdir()) == []  # the write probe is removed


def test_ensure_writable_refuses_a_file(tmp_path):
    blocker = tmp_path / "file.txt"
    blocker.write_text("x", "utf-8")
    with pytest.raises(RecordingsDirError, match="it is a file"):
        ensure_writable(blocker)
    with pytest.raises(RecordingsDirError, match="Cannot create"):
        ensure_writable(blocker / "inside")


def test_ensure_writable_refuses_unwritable_folder(tmp_path, monkeypatch):
    target = tmp_path / "ro"
    target.mkdir()

    def denied(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(config.tempfile, "mkstemp", denied)
    with pytest.raises(RecordingsDirError, match="not writable") as info:
        ensure_writable(target)
    assert str(target) in str(info.value) and config.ENV_RECORDINGS_DIR in str(info.value)


def test_session_folder_names_and_collisions(tmp_path):
    when = datetime(2026, 12, 3, 18, 45, 12)
    assert session_folder_name(when, "Scene") == "2026-12-03_184512_Scene"
    assert session_folder_name(when, "My Scene / v2?") == "2026-12-03_184512_My-Scene-v2"
    assert session_folder_name(when, "") == "2026-12-03_184512_scene"
    first = create_session_dir(tmp_path, "Scene", when)
    second = create_session_dir(tmp_path, "Scene", when)
    assert first.name == "2026-12-03_184512_Scene" and second.name == "2026-12-03_184512_Scene_2"


def test_describe_mentions_source(tmp_path):
    loc = resolve_recordings_dir(None, {config.ENV_RECORDINGS_DIR: str(tmp_path)}, [])
    assert "TESSERA_RECORDINGS_DIR" in loc.describe()
