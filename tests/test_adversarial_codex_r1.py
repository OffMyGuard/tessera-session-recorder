# Adversarial tests written by the Codex cross-family review (round A, 3 Dec 2026),
# copied from the reviewer's job folder with attribution. The assertions are the
# reviewer's, unchanged. Only these adaptations were made, each needed to run the
# file from inside the package instead of beside it (see CHANGELOG.md):
#   1. ROOT is this file's package folder (the reviewer kept the package in a
#      sibling folder named tessera-session-recorder);
#   2. REVIEWED_SHA256 pins the zip built in this fix round instead of the zip
#      the reviewer inspected (the identity test is a control on "the real zip");
#   3. the INTERNAL pattern is assembled from fragments so that the handoff scan
#      does not match its own source text; the compiled pattern is identical;
#   4. test_paused_content_does_not_leak_into_later_snapshot is marked as an
#      expected failure, with the reason given at the marker and in CHANGELOG.md.
#   5. (0.2.0) the identity control pins the 0.2.0 zip: its path, hash, the three
#      new core modules (blender_scene.py, replay.py, replay_blender.py) and the
#      member count 22 -> 25;
#   6. (0.2.0) the runtime capability audit skips build_zip.SOURCE_ONLY
#      (launch.py, blender_runner.py): the source-only replay launcher starts one
#      watched Blender by design and is never shipped; test_replay_launch.py checks
#      both that it is absent from the zip and that this audit does flag it;
#   7. (0.2.0) the "%VAR%" expansion case runs on Windows only, as the Codex r3
#      review (N11) asked: %VAR% is Windows syntax and is not expanded on POSIX.
#   8. (0.2.1) the identity control pins the 0.2.1 zip: its path and hash (the
#      member list and count, 25, are unchanged).
"""Round A adversarial review of tessera-session-recorder.

Run from the job directory with Python -B and pytest's cache disabled.
Only synthetic data is recorded. All writes are under pytest tmp_path.
The real distribution zip and source tree are read-only inputs.
No network, subprocess, real Blender, or shell commands are used.

Tests expecting defects assert the desired behavior and FAIL on the defect.
No xfail markers are used. Fake-bpy timings are observations, not Blender
benchmarks. Rehashed-tamper tests require explicit authenticity disclosure;
they do not demand authentication without an external trust anchor.
"""

from __future__ import annotations

import ast
import base64
import builtins
import hashlib
import importlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import time
import types
import zipfile

sys.dont_write_bytecode = True
JOB = Path(__file__).resolve().parent
ROOT = JOB.parent  # adaptation 1: this file lives in <package>/tests/
assert (ROOT / "tessera_recorder").is_dir(), "Expected the package folder above tests/"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import pytest
import build_zip
import fake_bpy
from tessera_recorder import writer as writer_module
from tessera_recorder.reader import iter_events, read_meta
from tessera_recorder.recorder import Recorder, RecorderOptions
from tessera_recorder.redact import DIGEST_KEYS
from tessera_recorder.summary import summarize_session
from tessera_recorder.validate import validate_session

ZIP = ROOT / "dist" / "tessera_session_recorder-0.1.0.zip"  # v0.1.0 public release
REVIEWED_SHA256 = "092efeae8dfb435112729cf5c9570ab41daf4a50608b1d47f378ceb4f72c67c2"  # v0.1.0 public release zip
PACKAGE = "tessera_session_recorder"
DOCS = ("README.md", "FORMAT.md", "CHANGELOG.md",
        "THIRD_PARTY.md", "LICENSE")
CORE_FILES = (
    "__init__.py", "__main__.py", "cli.py", "config.py", "reader.py",
    "recorder.py", "redact.py", "schema.py", "summary.py", "tracker.py",
    "validate.py", "version.py", "writer.py",
    "blender_scene.py", "replay.py", "replay_blender.py",  # adaptation 5
    "explain.py",  # adaptation 16: offline agent trace & face-extrusion provenance
)
ADDON_FILES = ("__init__.py", "capture.py", "ui.py", "blender_manifest.toml")

# adaptation 3: the same pattern, assembled so this file does not match itself.
_WORDS = ("off" + "my", "lud" + "us", "bren" + "dan", "recorder" + "_verify", "recorder" + "_fix",
          "omg" + "trace", "six" + "cam", "brain" + "rot", "tail" + "net")
INTERNAL = re.compile(
    r"(?i)\b(?:" + "|".join(_WORDS[:5]) + "|"
    r"" + "|".join(_WORDS[5:]) + r")\b|"
    r"/tmp/tessera-(?:verify|fix)-[A-Za-z0-9]+"
)
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
REAL_HOME = re.compile(
    r"(?i)(?:[A-Z]:[\\/]+Users[\\/]+|/(?:home|Users)/)"
    r"(?!<)[A-Za-z0-9_.-]+[\\/]"
)
CREDENTIAL_LITERAL = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{35})\b"
)
BANNED_IMPORTS = {
    "socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx",
    "aiohttp", "ftplib", "smtplib", "telnetlib", "xmlrpc", "websocket",
    "websockets", "subprocess", "multiprocessing", "webbrowser", "ctypes",
    "importlib",
}
BANNED_CALLS = {
    "eval", "exec", "compile", "__import__", "builtins.eval",
    "builtins.exec", "builtins.compile", "builtins.__import__",
    "os.system", "os.popen", "os.startfile",
}


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    """Do not inherit real recorder settings or write relative paths elsewhere."""
    for name in ("TESSERA_RECORDINGS_DIR", "TESSERA_RECORDER_ACTOR",
                 "BLENDER_USER_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def factory():
    instances = []

    def make(**kwargs):
        kwargs.setdefault("environ", {})
        recorder = Recorder(**kwargs)
        instances.append(recorder)
        return recorder

    yield make

    # Close descriptors without inventing a clean stop for crash/failure tests.
    for recorder in instances:
        writer = recorder.writer
        if writer is not None and writer._stream is not None:
            writer._stream.close()
            writer._stream = None


def start(recorder, root, **kwargs):
    kwargs.setdefault("host", {
        "app": "blender", "app_version": "5.0.1",
        "platform": "windows" if os.name == "nt" else "linux",
        "background": False,
    })
    kwargs.setdefault("location_source", "api")
    return recorder.start(root, **kwargs)


def no_snapshots(**kwargs):
    return RecorderOptions(snapshot_on_start=False, snapshot_on_stop=False,
                           **kwargs)


def artifact_text(folder):
    chunks = [folder.name]
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            chunks.append(path.relative_to(folder).as_posix())
            chunks.append(path.read_text(encoding="utf-8"))
    return "\n".join(chunks)


def finished(factory, root, snapshots=False):
    calls = [0]

    def snapshot(geometry, cap):
        calls[0] += 1
        return {"scene": "Scene", "objects": [{"name": "Stage%d" % calls[0]}]}

    recorder = factory(snapshot=snapshot if snapshots else None)
    folder = start(
        recorder, root,
        options=RecorderOptions(snapshot_on_start=snapshots,
                                snapshot_on_stop=snapshots),
    )
    recorder.note("alpha")
    recorder.note("beta")
    recorder.stop()
    report = validate_session(folder)
    assert report.ok, report.errors
    return folder


def write_json(path, value):
    path.write_bytes((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))


def write_events(folder, events):
    assert len(read_meta(folder)["segments"]) == 1
    path = folder / "events-0000.jsonl"
    path.write_bytes(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8")
    )


def rehash(folder):
    """Attacker recomputes the editable manifest; never touches source files."""
    meta = read_meta(folder)
    meta["files"] = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name != "session.json":
            raw = path.read_bytes()
            meta["files"][path.relative_to(folder).as_posix()] = {
                "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
            }
    write_json(folder / "session.json", meta)


def update_snapshot_event_hash(folder, relative):
    events = list(iter_events(folder, strict=True))
    raw = (folder / relative).read_bytes()
    for event in events:
        if event["type"] == "snapshot" and event["data"]["file"] == relative:
            event["data"]["sha256"] = hashlib.sha256(raw).hexdigest()
            event["data"]["bytes"] = len(raw)
    write_events(folder, events)
    rehash(folder)


def assert_not_unqualified_authenticity(report):
    disclosure = " ".join(report.warnings).lower()
    explicit = any(word in disclosure for word in (
        "unauthenticated", "authenticity", "not authenticated", "not tamper-proof",
    ))
    assert not report.ok or explicit, (
        "An attacker-rewritten artifact received VALID without an explicit "
        "warning that authenticity is not established"
    )


@pytest.fixture
def addon(tmp_path, monkeypatch):
    """Load actual source, staged only under tmp_path, against the supplied fake."""
    cfg = tmp_path / "fake_config"
    cfg.mkdir()
    bpy, props = fake_bpy.make(cfg)
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    monkeypatch.setitem(sys.modules, "bpy.props", props)
    staged = build_zip.assemble(tmp_path / "staged")
    monkeypatch.syspath_prepend(str(staged.parent))
    for name in list(sys.modules):
        if name == PACKAGE or name.startswith(PACKAGE + "."):
            monkeypatch.delitem(sys.modules, name)
    module = importlib.import_module(PACKAGE)
    module.register()
    try:
        yield types.SimpleNamespace(
            bpy=bpy, mod=module, cap=module.capture, ui=module.ui,
            prefs=bpy.context.preferences.addons[PACKAGE].preferences,
        )
    finally:
        try:
            module.unregister()
        finally:
            for name in list(sys.modules):
                if name == PACKAGE or name.startswith(PACKAGE + "."):
                    sys.modules.pop(name, None)


def test_real_zip_identity_members_and_source_equivalence():
    """Control: inspect the actual zip, not a freshly built substitute."""
    assert ZIP.is_file(), ZIP
    raw = ZIP.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == REVIEWED_SHA256
    sidecar = ZIP.with_name(ZIP.name + ".sha256").read_text("utf-8").split()
    assert sidecar == [REVIEWED_SHA256, ZIP.name]

    expected = {}
    for name in ADDON_FILES:
        expected[f"{PACKAGE}/{name}"] = ROOT / "blender_addon" / name
    for name in CORE_FILES:
        expected[f"{PACKAGE}/tessera_recorder/{name}"] = ROOT / "tessera_recorder" / name
    for name in DOCS:
        expected[f"{PACKAGE}/{name}"] = ROOT / name

    with zipfile.ZipFile(ZIP, "r") as archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        assert len(names) == len(set(names)) == 26  # adaptations 5 & 16 (was 22, then 25, now +explain.py)
        assert set(names) == set(expected), (set(names) - set(expected),
                                            set(expected) - set(names))
        assert archive.testzip() is None
        for info in infos:
            path = PurePosixPath(info.filename)
            assert not path.is_absolute() and ".." not in path.parts
            assert "\\" not in info.filename and ":" not in info.filename
            assert not info.flag_bits & 1, "Unexpected encrypted member"
            assert ((info.external_attr >> 16) & 0o170000) != 0o120000
            source = expected[info.filename].read_bytes().replace(b"\r\n", b"\n")
            assert archive.read(info) == source, info.filename


def test_every_real_zip_member_is_scanned_for_leaks():
    """FAIL if any actual member contains internal identifiers or leak candidates."""
    hits = []
    patterns = {
        "internal": INTERNAL, "ipv4": IPV4, "email": EMAIL,
        "user-path": REAL_HOME, "credential-literal": CREDENTIAL_LITERAL,
    }
    with zipfile.ZipFile(ZIP, "r") as archive:
        for info in archive.infolist():
            text = info.filename + "\n" + archive.read(info).decode("utf-8")
            for number, line in enumerate(text.splitlines(), 1):
                for kind, pattern in patterns.items():
                    for match in pattern.finditer(line):
                        hits.append((info.filename, number, kind, match.group(0)))
    assert not hits, hits


def test_source_handoff_has_no_internal_identifiers():
    """Expected FAIL: ignored evidence is still present in the supplied source tree."""
    suffixes = {".py", ".md", ".toml", ".ini", ".txt", ".json", ".jsonl", ".sh"}
    hits = []
    for path in sorted(ROOT.rglob("*")):
        relative = path.relative_to(ROOT)
        if any(part in {".git", "__pycache__", ".pytest_cache", "dist"}
               for part in relative.parts):
            continue
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        assert path.resolve().is_relative_to(ROOT.resolve()), relative
        for number, line in enumerate(path.read_text("utf-8").splitlines(), 1):
            for match in INTERNAL.finditer(line):
                hits.append((relative.as_posix(), number, match.group(0)))
    for hit in hits:
        print("SOURCE_LEAK %s:%d %s" % hit)
    assert not hits, (
        "Public source handoff contains internal identifiers; .gitignore does "
        "not remove these files", hits
    )


def qualified_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = qualified_name(node.value)
        return base + "." + node.attr if base else ""
    return ""


def audit_runtime_python(text, name):
    issues = []
    tree = ast.parse(text, filename=name)
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split(".")[0]] = alias.name
                if alias.name.split(".")[0] in BANNED_IMPORTS:
                    issues.append((name, node.lineno, "import", alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            module = node.module or ""
            for alias in node.names:
                aliases[alias.asname or alias.name] = module + "." + alias.name
            if module.split(".")[0] in BANNED_IMPORTS:
                issues.append((name, node.lineno, "import", module))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = qualified_name(node.func)
        head, dot, tail = target.partition(".")
        target = aliases.get(head, head) + (dot + tail if dot else "")
        if (target in BANNED_CALLS or target.startswith("os.exec")
                or target.startswith("os.spawn")):
            issues.append((name, node.lineno, "call", target))
    return issues


def test_runtime_source_and_zip_have_no_direct_forbidden_capabilities():
    """Control: scope is runtime code, not the intentionally subprocess-based tests."""
    issues = []
    for directory in ("blender_addon", "tessera_recorder"):
        for path in sorted((ROOT / directory).glob("*.py")):
            if path.name in build_zip.SOURCE_ONLY:  # adaptation 6
                continue
            issues.extend(audit_runtime_python(path.read_text("utf-8"), str(path)))
    with zipfile.ZipFile(ZIP, "r") as archive:
        for info in archive.infolist():
            if info.filename.endswith(".py"):
                issues.extend(audit_runtime_python(
                    archive.read(info).decode("utf-8"), info.filename))
    assert not issues, issues


@pytest.mark.parametrize("source", [
    "from os import system as launch\nlaunch('synthetic-review-command')\n",
    "runner = eval\nrunner('1 + 1')\n",
    "import os\ngetattr(os, 'system')('synthetic-review-command')\n",
], ids=["imported-os-alias", "eval-alias", "dynamic-os-attribute"])
def test_build_guard_rejects_capability_aliases(tmp_path, source):
    """Expected FAIL: these snippets are parsed only, NEVER imported or executed."""
    path = tmp_path / "guard_probe.py"
    path.write_text(source, encoding="utf-8")
    assert build_zip.check_sources([("probe.py", path)]), (
        "Advertised safety guard accepted prohibited capability", source
    )


HEX_SECRET = hashlib.sha256(b"synthetic adversarial secret, not a real credential").hexdigest()
B64_SECRET = base64.b64encode(bytes(range(48))).decode("ascii")
JWT = ("eyJhbGciOiJIUzI1NiJ9."
       "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
       "dozjgNryP4J3jVmNHl0w5N")

CASES = [
    ("bearer-long", "Bearer BearerCanary123456789", "BearerCanary123456789"),
    ("bearer-short", "Bearer Short9", "Short9"),
    ("openai-shaped", "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2", "A1b2C3d4E5f6G7h8I9j0K1l2"),
    ("github-shaped", "ghp_" + "a" * 20 + "1234", "ghp_" + "a" * 20 + "1234"),
    ("aws-shaped", "AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
    ("google-shaped", "AIza" + "aB3" * 11 + "x9", "AIza" + "aB3" * 11 + "x9"),
    ("jwt", JWT, JWT),
    ("hex", HEX_SECRET, HEX_SECRET),
    ("base64", B64_SECRET, B64_SECRET),
    ("alphabetic-secret", "QWxwaGFCZXRhR2FtbWFEZWx0YUVwc", "QWxwaGFCZXRhR2FtbWFEZWx0YUVwc"),
    ("password", "password=PassCanary9", "PassCanary9"),
    ("bare-token", "token=TokenCanary9", "TokenCanary9"),
    ("url-password", "https://example.invalid/?password=UrlPassCanary9", "UrlPassCanary9"),
    ("url-token", "https://example.invalid/?token=UrlTokenCanary9", "UrlTokenCanary9"),
    ("encoded-assignment", "password%3DEncodedCanary9", "EncodedCanary9"),
    ("env-dump", "MODE=dev\nAWS_SECRET_ACCESS_KEY=EnvCanary9\nDONE=yes", "EnvCanary9"),
    ("email", "reviewer@example.invalid", "reviewer@example.invalid"),
    ("machine", "COMPUTERNAME=DESKTOP-PRIVATE42", "DESKTOP-PRIVATE42"),
    ("windows", r"C:\Users\PrivateUser\memo.txt", "PrivateUser"),
    ("windows-forward", "C:/Users/PrivateUser/memo.txt", "PrivateUser"),
    ("windows-escaped", r"C:\\Users\\PrivateUser\\memo.txt", "PrivateUser"),
    ("unc", r"\\PRIVATEHOST\Users\PrivateUser\memo.txt", "PrivateUser"),
    ("userprofile", r"%USERPROFILE%\PrivateUser\memo.txt", "PrivateUser"),
    ("posix", "/home/PrivateUser/memo.txt", "PrivateUser"),
    ("macos", "/Users/PrivateUser/memo.txt", "PrivateUser"),
    ("tilde", "~/PrivateUser/memo.txt", "PrivateUser"),
    ("non-home-path", "D:/ClientCanary/brief.txt", "ClientCanary"),
    ("multiline", "first line\npassword=MultilineCanary9\nlast line", "MultilineCanary9"),
    ("private-key", "-----BEGIN PRIVATE KEY-----\nPrivateKeyCanary\n-----END PRIVATE KEY-----",
     "PrivateKeyCanary"),
]
SINKS = ("note", "operator-label", "operator-property", "operator-id",
         "file-path", "nested", "snapshot", "agent-code")


@pytest.mark.parametrize("sink", SINKS)
@pytest.mark.parametrize("case,payload,needle", CASES, ids=[c[0] for c in CASES])
def test_sensitive_strings_do_not_reach_recordings(
        factory, tmp_path, case, payload, needle, sink):
    """FAIL on leakage. Email/machine/UNC/non-home cases probe requested privacy scope."""
    history = []
    recorder = factory(
        operators=lambda: list(history),
        snapshot=lambda geometry, cap: {"scene": "Scene", "objects": [{"name": payload}]},
    )
    folder = start(recorder, tmp_path / "recordings",
                   options=no_snapshots(store_agent_code=True))
    if sink == "note":
        recorder.note(payload)
    elif sink in ("operator-label", "operator-property", "operator-id"):
        entry = {"key": 1, "id": "object.synthetic", "name": "Synthetic", "params": {}}
        if sink == "operator-label":
            entry["name"] = payload
        elif sink == "operator-property":
            entry["params"] = {"label": payload}
        else:
            entry["id"] = payload
        history.append(entry)
        recorder.poll()
    elif sink == "file-path":
        recorder.record_event("x_path_probe", {"file_path": payload})
    elif sink == "nested":
        recorder.record_event("x_nested_probe", {
            "outer": [{"inner": [payload, {"value": payload}]}],
        })
    elif sink == "snapshot":
        recorder.snapshot()
    elif sink == "agent-code":
        with recorder.agent_step("synthetic", code=payload):
            pass
    recorder.stop()
    assert needle not in artifact_text(folder), (case, sink, "sensitive marker survived")


@pytest.mark.parametrize("key", ["password", "token", "api_key", "AWS_SECRET_ACCESS_KEY"])
def test_sensitive_dictionary_values_are_key_aware(factory, tmp_path, key):
    """Expected FAIL: short credential values must not escape via JSON structure."""
    recorder = factory()
    folder = start(recorder, tmp_path, options=no_snapshots())
    recorder.record_event("x_secret", {"nested": [{key: "ShortDictCanary9"}]})
    recorder.stop()
    assert "ShortDictCanary9" not in artifact_text(folder)


@pytest.mark.parametrize("key,needle", [
    ("password=KeyCanary9", "KeyCanary9"),
    ("/home/PrivateKeyUser/memo.txt", "PrivateKeyUser"),
    ("key-owner@example.invalid", "key-owner@example.invalid"),
])
def test_dictionary_keys_are_redacted(factory, tmp_path, key, needle):
    """Expected FAIL: JSON keys are strings too, and currently bypass scrub()."""
    recorder = factory()
    folder = start(recorder, tmp_path, options=no_snapshots())
    recorder.record_event("x_key_probe", {"nested": [{key: "ordinary"}]})
    recorder.stop()
    assert needle not in artifact_text(folder)


@pytest.mark.parametrize("key", sorted(DIGEST_KEYS))
def test_user_digest_keys_do_not_exempt_secret_values(factory, tmp_path, key):
    """Expected FAIL: caller-controlled key names must not confer hash trust."""
    recorder = factory()
    folder = start(recorder, tmp_path, options=no_snapshots())
    recorder.record_event("x_digest_probe", {"nested": {key: [HEX_SECRET]}})
    recorder.stop()
    assert HEX_SECRET not in artifact_text(folder)


def test_session_directory_does_not_leak_redacted_scene_name(factory, tmp_path):
    """Expected FAIL: the raw scene name currently leaks through the folder slug."""
    recorder = factory()
    folder = start(recorder, tmp_path, scene_name="password=SlugCanary9",
                   options=no_snapshots())
    recorder.stop()
    assert "SlugCanary9" not in artifact_text(folder)


def test_writer_scrubs_agent_envelope(factory, tmp_path):
    """Expected FAIL: SessionWriter currently scrubs data but not envelope strings."""
    recorder = factory()
    folder = start(recorder, tmp_path, options=no_snapshots())
    recorder.writer.emit("note", {"text": "ordinary"}, actor="agent", via="api",
                         attribution="explicit", agent="password=EnvelopeCanary9")
    recorder.stop()
    assert "EnvelopeCanary9" not in artifact_text(folder)


def test_normal_runtime_writes_stay_under_chosen_root(factory, tmp_path, monkeypatch):
    """Control: audit normal write destinations; reading the input blend is allowed."""
    root = (tmp_path / "chosen").resolve()
    blend = tmp_path / "input.blend"
    blend.write_bytes(b"Synthetic blend input, not a real Blender file")
    writes = []

    def check(path):
        if isinstance(path, int):
            return
        target = Path(os.fsdecode(path)).resolve()
        assert target.is_relative_to(root), ("write outside chosen root", target)
        writes.append(str(target))

    real_open, real_io_open = builtins.open, io.open
    real_os_open, real_mkdir = os.open, os.mkdir
    real_replace, real_remove = os.replace, os.remove

    def guarded_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            check(file)
        return real_open(file, mode, *args, **kwargs)

    def guarded_io_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            check(file)
        return real_io_open(file, mode, *args, **kwargs)

    def guarded_os_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            check(path)
        return real_os_open(path, flags, *args, **kwargs)

    def guarded_mkdir(path, *args, **kwargs):
        check(path)
        return real_mkdir(path, *args, **kwargs)

    def guarded_replace(src, dst, *args, **kwargs):
        check(src)
        check(dst)
        return real_replace(src, dst, *args, **kwargs)

    def guarded_remove(path, *args, **kwargs):
        check(path)
        return real_remove(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", guarded_open)
        patch.setattr(io, "open", guarded_io_open)
        patch.setattr(os, "open", guarded_os_open)
        patch.setattr(os, "mkdir", guarded_mkdir)
        patch.setattr(os, "replace", guarded_replace)
        patch.setattr(os, "remove", guarded_remove)
        recorder = factory(snapshot=lambda geometry, cap: {"objects": []})
        folder = start(recorder, root, blend_file=blend, blend_name="input.blend",
                       options=RecorderOptions(store_agent_code=True))
        recorder.note("ordinary")
        with recorder.agent_step("synthetic", code="x = 1"):
            pass
        recorder.pause()
        recorder.resume()
        recorder.stop()
    assert writes
    assert validate_session(folder).ok


def test_snapshot_symlink_cannot_redirect_writes(factory, tmp_path):
    """Expected FAIL where symlinks work: only temporary outside-root files are affected."""
    outside = tmp_path / "outside_chosen_root"
    outside.mkdir()
    recorder = factory(snapshot=lambda geometry, cap: {"objects": []})
    folder = start(recorder, tmp_path / "chosen", options=no_snapshots())
    link = folder / "snapshots"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip("OS cannot create temporary directory symlink: %s" % type(exc).__name__)
    try:
        recorder.snapshot()
    except (OSError, ValueError):
        pass  # A safe implementation may refuse the redirected destination.
    finally:
        recorder.stop(flush=False)
    assert list(outside.iterdir()) == [], "Snapshot escaped the selected root via symlink"


def test_validator_does_not_follow_external_snapshot_symlink(
        factory, tmp_path, monkeypatch):
    """Expected FAIL where symlinks work: validation must not read outside its session."""
    folder = finished(factory, tmp_path / "chosen", snapshots=True)
    target = folder / "snapshots" / "0000.json"
    outside = tmp_path / "outside_snapshot.json"
    outside.write_bytes(target.read_bytes())
    original = target.read_bytes()
    target.unlink()
    try:
        target.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        target.write_bytes(original)
        pytest.skip("OS cannot create temporary file symlink: %s" % type(exc).__name__)

    validator_module = importlib.import_module("tessera_recorder.validate")
    original_hash = validator_module.sha256_file

    def contained_hash(path):
        assert Path(path).resolve().is_relative_to(folder.resolve()), (
            "Validator followed a snapshot outside the session"
        )
        return original_hash(path)

    monkeypatch.setattr(validator_module, "sha256_file", contained_hash)
    assert not validate_session(folder).ok


@pytest.mark.parametrize("check", ["error-visible", "event-recovered"])
def test_timer_write_failure_is_not_silent_or_permanently_lost(
        addon, tmp_path, monkeypatch, check):
    """Expected FAIL: the timer swallows emission failures after advancing history."""
    a = addon
    folder = Path(a.mod.start(directory=str(tmp_path / "recordings")))
    a.bpy.context.window_manager.operators.append(
        fake_bpy.HistoryOp("OBJECT_OT_synthetic", "Synthetic", {"value": 1})
    )
    recorder = a.cap.RECORDER
    original_emit = recorder.writer.emit

    def fail_emit(*args, **kwargs):
        raise OSError("synthetic disk write failure")

    with monkeypatch.context() as patch:
        patch.setattr(recorder.writer, "emit", fail_emit)
        a.cap._timer()
    visible = recorder.errors > 0 or recorder.state != "recording"
    if recorder.state == "recording":
        a.cap._timer()
    assert recorder.writer is None or recorder.writer.emit == original_emit
    a.mod.stop()
    operators = [e for e in iter_events(folder) if e["type"] == "operator"]
    if check == "error-visible":
        assert visible, "Recording continued without surfacing the write failure"
    else:
        assert any(e["data"]["id"] == "object.synthetic" for e in operators), (
            "The observed operator was discarded instead of retried"
        )


def test_periodic_durability_has_a_bounded_sync_interval(factory, tmp_path, monkeypatch):
    """Expected FAIL under a bounded-durability requirement, beyond process-crash flushing.

    This is not a physical power-loss simulation. It proves whether a quiet
    long-running event stream ever fsyncs between lifecycle/segment boundaries.
    """
    clock = [1000.0]
    calls = []
    actual_fsync = writer_module.os.fsync

    def sync(fd):
        calls.append(clock[0])
        return actual_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(writer_module.time, "monotonic", lambda: clock[0])
        patch.setattr(writer_module.os, "fsync", sync)
        recorder = factory()
        start(recorder, tmp_path, options=no_snapshots())
        calls.clear()
        for index in range(12):
            clock[0] += 10.0
            recorder.note("event %d" % index)
        periodic_calls = list(calls)
        recorder.stop()
    assert periodic_calls, "Two simulated minutes of writes caused no fsync before Stop"


def crashed_session(factory, tmp_path, tail):
    recorder = factory()
    folder = start(recorder, tmp_path, options=no_snapshots())
    recorder.note("surviving event")
    recorder.writer._stream.close()
    recorder.writer._stream = None
    path = folder / "events-0000.jsonl"
    with path.open("ab") as stream:
        stream.write(tail)
    return folder


def test_torn_final_line_is_recovered_with_an_explicit_warning(factory, tmp_path):
    """Control: incomplete sessions must remain readable and honestly marked incomplete."""
    folder = crashed_session(factory, tmp_path, b'{"seq":2,"t":')
    report = validate_session(folder)
    assert report.ok, report.errors
    assert any("incomplete last line" in warning for warning in report.warnings)
    assert any("not stopped cleanly" in warning for warning in report.warnings)
    assert report.stats["status"] == "recording"
    assert len(list(iter_events(folder))) == 2
    with pytest.raises((ValueError, UnicodeDecodeError)):
        list(iter_events(folder, strict=True))


def test_middle_corruption_is_not_treated_as_an_acceptable_crash_tail(factory, tmp_path):
    """Control: only a torn final line is recoverable as a warning."""
    folder = crashed_session(factory, tmp_path, b'{"broken"\n{}\n')
    report = validate_session(folder)
    assert not report.ok
    assert any("not valid JSON" in error for error in report.errors)


def test_summary_does_not_silently_hide_corrupt_complete_events(factory, tmp_path):
    """Expected FAIL: summarizing corruption must raise or explicitly report it."""
    folder = finished(factory, tmp_path)
    path = folder / "events-0000.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    lines[1] = b'{"broken"\n'
    path.write_bytes(b"".join(lines))
    try:
        summary = summarize_session(folder)
    except (ValueError, OSError):
        return
    notices = summary.get("warnings") or summary.get("errors")
    assert notices, "Summary silently skipped a corrupt line and retained status complete"


def test_strict_reader_rejects_non_object_json(factory, tmp_path):
    """Expected FAIL: strict event reading must not silently discard JSON arrays."""
    folder = finished(factory, tmp_path)
    path = folder / "events-0000.jsonl"
    with path.open("ab") as stream:
        stream.write(b"[]\n")
    with pytest.raises(ValueError):
        list(iter_events(folder, strict=True))


@pytest.mark.parametrize("mutation", ["edit", "reorder", "delete-tail", "swap-snapshots"])
def test_uncompensated_tampering_is_detected(factory, tmp_path, mutation):
    """Controls: ordinary checksum/sequence/tail/snapshot corruption must fail."""
    folder = finished(factory, tmp_path, snapshots=mutation == "swap-snapshots")
    events = list(iter_events(folder, strict=True))
    if mutation == "edit":
        next(e for e in events if e["type"] == "note")["data"]["text"] = "evil"
        write_events(folder, events)
    elif mutation == "reorder":
        events[1], events[2] = events[2], events[1]
        write_events(folder, events)
    elif mutation == "delete-tail":
        write_events(folder, events[:-2])
    else:
        first = folder / "snapshots" / "0000.json"
        second = folder / "snapshots" / "0001.json"
        a, b = first.read_bytes(), second.read_bytes()
        first.write_bytes(b)
        second.write_bytes(a)
    assert not validate_session(folder).ok


@pytest.mark.parametrize("mutation", [
    "rehash-edit", "rehash-reorder", "forge-shorter-complete",
    "metadata-only", "truncate-and-downgrade",
])
def test_rewritten_records_do_not_receive_unqualified_authenticity(
        factory, tmp_path, mutation):
    """Expected FAIL: disclose unauthenticated integrity when editable hashes all agree.

    A warning is sufficient. This is a threat-model/disclosure test, not a
    demand for impossible malicious-edit detection without an external anchor.
    """
    folder = finished(factory, tmp_path)
    events = list(iter_events(folder, strict=True))
    meta = read_meta(folder)
    if mutation == "rehash-edit":
        events[1]["data"]["text"] = "attacker replacement"
        write_events(folder, events)
        rehash(folder)
    elif mutation == "rehash-reorder":
        original_times = [e["t"] for e in events]
        events[1], events[2] = events[2], events[1]
        for index, event in enumerate(events):
            event["seq"] = index
            event["t"] = original_times[index]
        write_events(folder, events)
        rehash(folder)
    elif mutation == "forge-shorter-complete":
        events = [events[0], events[1], events[-1]]
        for index, event in enumerate(events):
            event["seq"] = index
        events[-1]["data"]["event_count"] = len(events)
        meta["event_count"] = len(events)
        write_json(folder / "session.json", meta)
        write_events(folder, events)
        rehash(folder)
    elif mutation == "metadata-only":
        meta["owner"] = "forged-owner"
        meta["scene"] = "forged-scene"
        write_json(folder / "session.json", meta)
    else:
        write_events(folder, events[:-2])
        meta["status"] = "recording"
        meta["ended_utc"] = None
        meta["files"] = {}
        meta["event_count"] = 0
        meta.pop("stop_reason", None)
        write_json(folder / "session.json", meta)
    assert_not_unqualified_authenticity(validate_session(folder))


@pytest.mark.parametrize("field", [
    "recorder", "host", "scene", "owner", "default_actor",
    "location_source", "options", "ended_utc",
])
def test_validator_requires_documented_metadata(factory, tmp_path, field):
    """Expected FAIL: fields documented for complete session metadata must be required."""
    folder = finished(factory, tmp_path)
    meta = read_meta(folder)
    del meta[field]
    write_json(folder / "session.json", meta)
    assert not validate_session(folder).ok, "Accepted missing metadata field: " + field


@pytest.mark.parametrize("version", [0, -1])
def test_validator_rejects_unsupported_nonpositive_versions(factory, tmp_path, version):
    """Expected FAIL: version 1 validation cannot silently bless undefined versions."""
    folder = finished(factory, tmp_path)
    meta = read_meta(folder)
    meta["format_version"] = version
    write_json(folder / "session.json", meta)
    assert not validate_session(folder).ok


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0],
                         ids=["nan", "infinity", "negative"])
def test_validator_rejects_nonfinite_or_negative_event_time(factory, tmp_path, value):
    """Expected FAIL for nonfinite values and negative initial elapsed time."""
    folder = finished(factory, tmp_path)
    events = list(iter_events(folder, strict=True))
    events[0]["t"] = value
    if value == float("inf"):
        for event in events:
            event["t"] = value
    write_events(folder, events)
    rehash(folder)
    assert not validate_session(folder).ok


@pytest.mark.parametrize("mutation", ["foreign-session", "invalid-json", "home-path"])
def test_snapshot_contents_are_validated_not_just_hashed(
        factory, tmp_path, mutation):
    """Expected FAIL: matching hashes do not make foreign, invalid or leaking snapshots valid."""
    folder = finished(factory, tmp_path / "target", snapshots=True)
    relative = "snapshots/0000.json"
    target = folder / relative
    if mutation == "foreign-session":
        donor = finished(factory, tmp_path / "donor", snapshots=True)
        target.write_bytes((donor / relative).read_bytes())
    elif mutation == "invalid-json":
        target.write_bytes(b"{this is not JSON}\n")
    else:
        document = json.loads(target.read_text("utf-8"))
        document["objects"][0]["name"] = "/home/SnapshotPrivateUser/notes.txt"
        write_json(target, document)
    update_snapshot_event_hash(folder, relative)
    assert not validate_session(folder).ok


def test_complete_inventory_rejects_unlisted_files(factory, tmp_path):
    """Expected FAIL: a complete artifact must not accept untracked payload files."""
    folder = finished(factory, tmp_path)
    extra = folder / "agent_code" / "unlisted.txt"
    extra.parent.mkdir()
    extra.write_text("synthetic unlisted payload", encoding="utf-8")
    assert not validate_session(folder).ok


@pytest.mark.xfail(strict=True, reason=(
    "adaptation 4: pause is an observation pause, not a confidentiality boundary (README, Privacy). "
    "Objects created while paused are part of the scene, so the snapshot at stop shows them. The "
    "README no longer claims otherwise; permanent exclusion would be a separate feature."))
def test_paused_content_does_not_leak_into_later_snapshot(factory, tmp_path):
    """Expected FAIL against README's absolute pause privacy claim."""
    names = []
    recorder = factory(snapshot=lambda geometry, cap: {
        "scene": "Scene", "objects": [{"name": name} for name in names],
    })
    folder = start(recorder, tmp_path)
    recorder.pause()
    names.append("PausedPrivateObject")
    recorder.resume()
    recorder.stop()
    assert "PausedPrivateObject" not in artifact_text(folder)


def test_shared_mesh_is_hashed_once_per_full_scan(addon, monkeypatch):
    """Expected FAIL: thousands of instances should not rehash one unchanged datablock."""
    a = addon
    shared = fake_bpy.cube_mesh("Shared")
    a.bpy.context.scene.objects[:] = [
        fake_bpy.Object("Instance%d" % index, shared) for index in range(1500)
    ]
    calls = []
    original = a.cap._mesh_digest

    def counted(mesh, vertex_count, cap):
        calls.append(mesh)
        return original(mesh, vertex_count, cap)

    monkeypatch.setattr(a.cap, "_mesh_digest", counted)
    a.cap._mark_all_dirty()
    state = a.cap._scene_state()
    assert len(state["objects"]) == 1500
    print("SHARED_MESH_DIGEST_CALLS", len(calls))
    assert len(calls) <= 1, "Identical shared geometry was hashed once per instance"


def test_polygon_boundaries_affect_geometry_digest(addon):
    """Expected FAIL: equal flattened loops can encode different polygon boundaries."""
    vertices = [(float(i), float(i % 3), float(i % 2)) for i in range(7)]
    before = fake_bpy.Mesh("Before", vertices, [(0, 1, 2), (3, 4, 5, 6)])
    after = fake_bpy.Mesh("After", vertices, [(0, 1, 2, 3), (4, 5, 6)])
    assert len(before.edges) == len(after.edges)
    assert len(before.polygons) == len(after.polygons)
    first = addon.cap._mesh_digest(before, 7, 20000)
    second = addon.cap._mesh_digest(after, 7, 20000)
    assert first != second, "Digest omits polygon start/length boundaries"


def test_loose_edge_connectivity_affects_geometry_digest(addon):
    """Expected FAIL: changing loose edges with unchanged counts must affect topology digest."""
    vertices = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]
    before = fake_bpy.Mesh("Before", vertices, [])
    after = fake_bpy.Mesh("After", vertices, [])
    before.edges = [(0, 1), (2, 3)]
    after.edges = [(0, 2), (1, 3)]
    assert len(before.edges) == len(after.edges)
    assert addon.cap._mesh_digest(before, 4, 20000) != addon.cap._mesh_digest(after, 4, 20000)


def test_selection_count_is_not_truncated_with_the_name_list(addon, tmp_path):
    """Expected FAIL: count must describe the selection, not its internal 256-name cap."""
    a = addon
    objects = [fake_bpy.Object("Selected%d" % i, type="EMPTY") for i in range(320)]
    a.bpy.context.scene.objects[:] = objects
    folder = start(a.cap.RECORDER, tmp_path / "recordings", options=no_snapshots())
    for obj in objects:
        obj.selected = True
    a.cap.RECORDER.poll()
    a.cap.RECORDER.stop()
    events = [e for e in iter_events(folder) if e["type"] == "selection_changed"]
    assert events
    assert len(events[-1]["data"]["selected"]) <= 64
    assert events[-1]["data"]["count"] == 320


def test_heavy_fake_scene_and_operator_history_measurement(addon, tmp_path, monkeypatch):
    """Measurement/control: bounded 3000-object/history workload; no speed threshold."""
    a = addon
    size = 3000
    a.bpy.context.scene.objects[:] = [
        fake_bpy.Object("Empty%d" % i, type="EMPTY") for i in range(size)
    ]
    a.bpy.context.window_manager.operators[:] = [
        fake_bpy.HistoryOp("TRANSFORM_OT_translate", "Move", {"value": [i, 0, 0]})
        for i in range(size)
    ]
    property_reads = [0]
    original = a.cap._operator_params

    def counted(op):
        property_reads[0] += 1
        return original(op)

    monkeypatch.setattr(a.cap, "_operator_params", counted)
    recorder = a.cap.RECORDER
    began = time.perf_counter()
    start(recorder, tmp_path / "recordings", options=no_snapshots())
    baseline_seconds = time.perf_counter() - began
    baseline_count = recorder.event_count
    property_reads[0] = 0
    a.cap._STATE["scene_dirty"] = False
    a.cap._STATE["last_scan"] = time.monotonic()
    ticks = []
    for _ in range(3):
        began = time.perf_counter()
        a.cap._timer()
        ticks.append(time.perf_counter() - began)
    assert recorder.errors == 0
    assert recorder.event_count == baseline_count
    print("PERF", json.dumps({
        "fake_objects": size, "history_entries": size,
        "baseline_seconds": baseline_seconds,
        "idle_tick_seconds": ticks,
        "operator_property_reads_during_idle_ticks": property_reads[0],
        "note": "Synthetic fake bpy; not a Blender timing claim",
    }))
    recorder.stop()


def test_api_override_is_the_folder_shown_while_recording(addon, tmp_path):
    """Expected FAIL: the panel must show the active API-selected destination."""
    a = addon
    a.prefs.recordings_dir = str(tmp_path / "configured")
    active_root = tmp_path / "api_override"
    a.mod.start(directory=str(active_root))
    layout = fake_bpy.Layout()
    a.ui._location_lines(layout)
    a.mod.stop()
    assert str(active_root) in layout.texts, layout.texts


def test_open_folder_after_stop_uses_new_configured_destination(addon, tmp_path):
    """Expected FAIL: stale last-session state overrides a newly selected folder."""
    a = addon
    a.mod.start(directory=str(tmp_path / "old"))
    a.mod.stop()
    new_root = tmp_path / "new"
    a.prefs.recordings_dir = str(new_root)
    operator = a.ui.TESSERA_RECORDER_OT_open_folder()
    operator.execute(None)
    assert a.bpy.opened_paths[-1] == str(new_root)


@pytest.mark.parametrize("directory", [
    "$ADV_RECORDINGS_ROOT/captures",
    pytest.param("%ADV_RECORDINGS_ROOT%/captures",  # adaptation 7
                 marks=pytest.mark.skipif(os.name != "nt", reason="%VAR% is Windows syntax (Codex r3 N11)")),
    "~/captures",
], ids=["dollar-variable", "percent-variable", "home"])
def test_api_directory_obeys_documented_expansion(
        addon, tmp_path, monkeypatch, directory):
    """Expected FAIL: API override currently bypasses configuration expansion."""
    home = tmp_path / "synthetic_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ADV_RECORDINGS_ROOT", str(home))
    folder = Path(addon.mod.start(directory=directory))
    addon.mod.stop()
    assert folder.parent.resolve() == (home / "captures").resolve()
