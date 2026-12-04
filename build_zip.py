#!/usr/bin/env python3
"""Build the installable Blender zip: dist/tessera_session_recorder-<version>.zip

The zip holds one folder, tessera_session_recorder/, containing the add-on, its
blender_manifest.toml (Blender 4.2+ extension) and bl_info (Blender 4.0/4.1
legacy add-on), the bundled tessera_recorder core and the docs. The build is
reproducible: same sources, same bytes, same sha256.

Usage:  python build_zip.py [--out DIR] [--check]
"""
import argparse
import ast
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ADDON_SRC = ROOT / "blender_addon"
CORE_SRC = ROOT / "tessera_recorder"
PACKAGE = "tessera_session_recorder"
DOCS = ("README.md", "FORMAT.md", "CHANGELOG.md", "THIRD_PARTY.md", "LICENSE")
FIXED_TIME = (1980, 1, 1, 0, 0, 0)
# Core modules that stay in the source package only: they start a separate
# Blender process (launch.py) or run inside it (blender_runner.py), which the
# shipped add-on must never do. Inside Blender the replay runs in-process.
SOURCE_ONLY = frozenset({"launch.py", "blender_runner.py"})

# Modules the shipped code may import. Anything else (sockets, HTTP, subprocesses,
# foreign-function calls, dynamic imports) fails the build.
#
# These checks are a lint and review aid, not a security boundary: they catch
# accidental or careless use of process, network and dynamic-code features in
# what ships, including imported aliases and getattr() lookups by name, but no
# static scanner can prove that arbitrary Python is harmless.
ALLOWED_IMPORTS = frozenset({
    "__future__", "argparse", "array", "atexit", "base64", "binascii", "collections", "contextlib",
    "copy", "dataclasses", "datetime", "hashlib", "json", "math", "os", "pathlib", "re", "stat",
    "struct", "sys", "tempfile", "threading", "time", "tomllib", "typing", "uuid", "winreg",
    "bpy", "bpy.props",
})
FORBIDDEN_CALLS = re.compile(r"(?:(?<![\w.])(?:__import__|eval|exec|compile)\s*\(|\bimportlib\b|"
                             r"\bos\.(?:system|popen|startfile|exec\w*|spawn\w*|fork\w*|posix_spawn\w*)\s*\()")
# Names that must not be referenced at all (called, aliased or passed around).
FORBIDDEN_NAMES = frozenset({"eval", "exec", "compile", "__import__", "__builtins__", "breakpoint"})
# Attributes of os (and builtins) that start programs or run code.
FORBIDDEN_ATTRS = re.compile(r"^(?:system|popen|startfile|exec\w*|spawn\w*|fork\w*|posix_spawn\w*|"
                             r"eval|exec|compile|__import__)$")
GUARDED_MODULES = frozenset({"os", "builtins", "posix", "nt"})
URL = re.compile(r"\b(?:https?|ftp|wss?)://", re.I)
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


def read_version():
    text = (CORE_SRC / "version.py").read_text(encoding="utf-8")
    return re.search(r'__version__\s*=\s*"([^"]+)"', text).group(1)


def check_versions(version):
    problems = []
    init = (ADDON_SRC / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'"version":\s*\((\d+),\s*(\d+),\s*(\d+)\)', init)
    if not match or ".".join(match.groups()) != version:
        problems.append("bl_info version does not match %s" % version)
    manifest = (ADDON_SRC / "blender_manifest.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', manifest, re.M)
    if not match or match.group(1) != version:
        problems.append("blender_manifest.toml version does not match %s" % version)
    if "## [%s]" % version not in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"):
        problems.append("CHANGELOG.md has no entry for %s" % version)
    return problems


def collect():
    """(name inside the zip, source file) pairs, sorted."""
    files = []
    for path in sorted(ADDON_SRC.glob("*")):
        if path.is_file() and path.suffix in (".py", ".toml"):
            files.append(("%s/%s" % (PACKAGE, path.name), path))
    for path in sorted(CORE_SRC.glob("*.py")):
        if path.name in SOURCE_ONLY:
            continue
        files.append(("%s/tessera_recorder/%s" % (PACKAGE, path.name), path))
    for name in DOCS:
        files.append(("%s/%s" % (PACKAGE, name), ROOT / name))
    return sorted(files)


def _ast_problems(tree, arcname):
    """Forbidden capabilities found in a parsed module (imports, aliases, dynamic lookups)."""
    problems = []
    module_aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_IMPORTS:
                    problems.append("%s:%d imports %s" % (arcname, node.lineno, alias.name))
                root = alias.name.split(".")[0]
                if root in GUARDED_MODULES:
                    module_aliases[alias.asname or root] = root
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            module = node.module or ""
            if module not in ALLOWED_IMPORTS:
                problems.append("%s:%d imports %s" % (arcname, node.lineno, module))
            if module.split(".")[0] in GUARDED_MODULES:
                for alias in node.names:
                    if alias.name == "*" or FORBIDDEN_ATTRS.match(alias.name):
                        problems.append("%s:%d imports %s from %s" % (arcname, node.lineno, alias.name, module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append("%s:%d refers to %s" % (arcname, node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            base = node.value
            if (isinstance(base, ast.Name) and base.id in module_aliases
                    and FORBIDDEN_ATTRS.match(node.attr)):
                problems.append("%s:%d uses %s.%s" % (arcname, node.lineno, module_aliases[base.id], node.attr))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
                "getattr", "setattr", "vars", "globals", "locals"):
            if node.func.id in ("vars", "globals", "locals"):
                problems.append("%s:%d calls %s()" % (arcname, node.lineno, node.func.id))
                continue
            if len(node.args) >= 2:
                target, name = node.args[0], node.args[1]
                guarded = isinstance(target, ast.Name) and target.id in module_aliases
                if isinstance(name, ast.Constant) and isinstance(name.value, str):
                    if FORBIDDEN_ATTRS.match(name.value):
                        problems.append("%s:%d looks up %r by name" % (arcname, node.lineno, name.value))
                elif guarded:
                    problems.append("%s:%d looks up an attribute of %s dynamically"
                                    % (arcname, node.lineno, module_aliases[target.id]))
    return problems


def check_sources(files):
    """No network, no subprocess, no dynamic code, no URLs or IP literals in what ships.

    A lint and review aid, not a sandbox: see the note at ALLOWED_IMPORTS.
    """
    problems = []
    for arcname, path in files:
        text = path.read_text(encoding="utf-8")
        if path.name != "LICENSE" and URL.search(text):
            problems.append("%s: contains a URL" % arcname)
        if IPV4.search(text):
            problems.append("%s: contains an IP address literal" % arcname)
        if path.suffix != ".py":
            continue
        problems.extend(_ast_problems(ast.parse(text, filename=str(path)), arcname))
        for number, line in enumerate(text.splitlines(), 1):
            if FORBIDDEN_CALLS.search(line):
                problems.append("%s:%d calls a forbidden function" % (arcname, number))
    return problems


def _normalized(path):
    data = path.read_bytes()
    return data.replace(b"\r\n", b"\n") if (path.suffix in (".py", ".toml", ".md") or path.name == "LICENSE") else data


def write_zip(target, files):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w") as archive:
        for arcname, path in files:
            info = zipfile.ZipInfo(arcname, FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100644 & 0xFFFF) << 16
            info.create_system = 3
            archive.writestr(info, _normalized(path), compresslevel=9)
    tmp.replace(target)
    return hashlib.sha256(target.read_bytes()).hexdigest()


def assemble(dest):
    """Copy the add-on folder layout to dest/tessera_session_recorder (used by tests)."""
    dest = Path(dest)
    for arcname, path in collect():
        out = dest / arcname
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(_normalized(path))
    return dest / PACKAGE


def build(out_dir=None):
    version = read_version()
    problems = check_versions(version)
    files = collect()
    problems += check_sources(files)
    if problems:
        raise SystemExit("build refused:\n  " + "\n  ".join(problems))
    out_dir = Path(out_dir) if out_dir else ROOT / "dist"
    target = out_dir / ("%s-%s.zip" % (PACKAGE, version))
    digest = write_zip(target, files)
    (out_dir / (target.name + ".sha256")).write_text("%s  %s\n" % (digest, target.name), encoding="utf-8")
    return target, digest, len(files)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", help="output folder (default: dist/)")
    parser.add_argument("--check", action="store_true", help="run the checks only, write nothing")
    args = parser.parse_args(argv)
    if args.check:
        problems = check_versions(read_version()) + check_sources(collect())
        print("\n".join(problems) if problems else "checks passed")
        return 1 if problems else 0
    target, digest, count = build(args.out)
    print("built %s (%d files)\nsha256 %s" % (target, count, digest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
