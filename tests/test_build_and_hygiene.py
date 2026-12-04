"""The zip build, and checks that the shipped code stays local-only and clean."""
import ast
import re
import zipfile
from pathlib import Path

import build_zip

ROOT = Path(__file__).resolve().parents[1]
NETWORK_MODULES = {"socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx", "aiohttp", "ftplib",
                   "smtplib", "telnetlib", "xmlrpc", "asyncio", "websocket", "websockets", "subprocess",
                   "multiprocessing", "webbrowser", "ctypes"}


def test_sources_pass_build_checks():
    assert build_zip.check_versions(build_zip.read_version()) == []
    assert build_zip.check_sources(build_zip.collect()) == []


def test_no_network_imports_anywhere_shipped():
    for arcname, path in build_zip.collect():
        if path.suffix != ".py":
            continue
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = {(node.module or "").split(".")[0]}
            else:
                continue
            assert not roots & NETWORK_MODULES, "%s imports %s" % (arcname, roots & NETWORK_MODULES)


def test_check_sources_rejects_network_code(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import socket\nfrom urllib import request\nx = eval('1')\nURL = 'https://example'\n", "utf-8")
    problems = build_zip.check_sources([("pkg/bad.py", bad)])
    assert any("imports socket" in p for p in problems)
    assert any("imports urllib" in p for p in problems)
    assert any("forbidden function" in p for p in problems)
    assert any("URL" in p for p in problems)


# Verification records name the machines they ran on; they stay out of the
# published repository (.gitignore) and out of the zip.
INTERNAL_RECORDS = ("VERIFY.md", "verify_evidence")


def test_internal_records_are_kept_out_of_the_repository_and_zip():
    ignored = (ROOT / ".gitignore").read_text("utf-8").splitlines()
    assert "VERIFY.md" in ignored and "verify_evidence/" in ignored
    assert not any(name in build_zip.DOCS for name in INTERNAL_RECORDS)


def test_no_absolute_user_paths_or_addresses_in_package():
    user_path = re.compile(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[A-Za-z]|/home/[a-z]|/Users/[A-Za-z]")
    ipv4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
    for path in ROOT.rglob("*"):
        if not path.is_file() or "dist" in path.parts or path.suffix not in (".py", ".md", ".toml", ".ini", ".txt"):
            continue
        if any(name in path.relative_to(ROOT).parts for name in INTERNAL_RECORDS):
            continue  # internal verification records, never published
        if path.parent.name == "tests":
            continue  # tests use made-up home paths on purpose, to prove they are redacted
        text = path.read_text("utf-8")
        assert not user_path.search(text), path
        assert not ipv4.search(text), path


def test_zip_layout_and_reproducible(tmp_path):
    first, digest1, count = build_zip.build(tmp_path / "a")
    second, digest2, _ = build_zip.build(tmp_path / "b")
    assert digest1 == digest2, "build must be reproducible"
    version = build_zip.read_version()
    assert first.name == "tessera_session_recorder-%s.zip" % version
    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert archive.testzip() is None
        manifest = archive.read("tessera_session_recorder/blender_manifest.toml").decode("utf-8")
    assert len(names) == count
    assert all(n.startswith("tessera_session_recorder/") for n in names)
    assert "tessera_session_recorder/__init__.py" in names
    assert "tessera_session_recorder/tessera_recorder/recorder.py" in names
    assert "tessera_session_recorder/LICENSE" in names
    assert sum(n.endswith("blender_manifest.toml") for n in names) == 1
    assert not any("__pycache__" in n or n.endswith(".pyc") or "/tests/" in n for n in names)
    assert 'id = "tessera_session_recorder"' in manifest and 'version = "%s"' % version in manifest
    assert (tmp_path / "a" / (first.name + ".sha256")).read_text("utf-8").startswith(digest1)


def test_manifest_fields_are_valid_for_blender():
    try:
        import tomllib
    except ImportError:
        return
    data = tomllib.loads((ROOT / "blender_addon" / "blender_manifest.toml").read_text("utf-8"))
    for key in ("schema_version", "id", "version", "name", "tagline", "maintainer", "type", "license",
                "blender_version_min"):
        assert data.get(key), key
    assert data["type"] == "add-on" and data["id"].isidentifier()
    assert len(data["tagline"]) <= 64 and data["tagline"][-1].isalnum()
    assert set(data["permissions"]) == {"files"}  # no network permission
    assert len(data["permissions"]["files"]) <= 64 and data["permissions"]["files"][-1].isalnum()
    assert data["license"] == ["SPDX:GPL-3.0-or-later"]
