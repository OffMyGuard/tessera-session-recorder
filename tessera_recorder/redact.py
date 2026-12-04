"""Redaction applied to every string before it is written to a recording.

Recordings stay on your machine, but they are easy to share, so the recorder
removes things that should never travel with them. Redaction is fail-closed:
when something looks like it could identify a person or a machine, or work as
a credential, it is replaced by ``[REDACTED]``.

* Credentials: ``name=value`` / ``name: value`` pairs whose name is a
  credential word (password, token, secret, api key, auth...), bearer headers,
  well-known key prefixes, JSON web tokens, private key blocks, long random
  strings and base64-encoded text.
* File paths: every absolute path (drive-letter, POSIX, UNC and paths that
  start with an environment variable such as ``%USERPROFILE%`` or ``$HOME``),
  plus ``~/...`` paths and the current user's real home folder wherever it
  appears. A ``.blend`` file keeps only its file name.
* Personal identifiers: e-mail addresses, ``USERNAME=``/``COMPUTERNAME=`` style
  assignments, and the current user name and computer name as whole words.
* Percent-encoded text is decoded once and checked with the same rules.

Values inside dictionaries whose key names a credential (``password``,
``token``, ``api_key``...) are always redacted, and dictionary keys are
redacted like any other string.

Operator parameters get a stricter filter (``safe_params``): only numbers,
booleans, short names and small lists survive, and parameters whose names
suggest paths, text, code or credentials are dropped entirely.

Redaction is a heuristic. Inspect a recording before you share it.
"""
from __future__ import annotations

import base64
import binascii
import math
import os
import re

REDACTED = "[REDACTED]"
MAX_STRING = 512
MAX_KEY = 128
MAX_PARAM_STRING = 64
MAX_PARAM_LIST = 32
MAX_DEPTH = 12

# Credential words that may name a value in "name=value" text.
_CREDENTIAL_NAMES = (
    r"api[_-]?key|apikey|access[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"session[_-]?token|secret[_-]?key|client[_-]?secret|private[_-]?key|secret|password|passwd|pwd|"
    r"token|auth|authorization|credentials?|cookie"
)
# Environment-style names whose value identifies a person or a machine.
_IDENTITY_NAMES = (
    r"computername|hostname|host[_-]?name|username|user[_-]?name|user|logname|userdomain|"
    r"userprofile|homepath|homedrive|home|mail|email|e-mail"
)
_VALUE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;"'&]+)"""

_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),  # before name=value, so "Authorization: Bearer x" goes whole
    re.compile(r"""(?i)(?<![A-Za-z0-9])["']?(?:%s)["']?\s*[:=]\s*%s""" % (_CREDENTIAL_NAMES, _VALUE)),
    re.compile(r"""(?i)(?<![A-Za-z0-9])["']?(?:%s)["']?\s*[:=]\s*%s""" % (_IDENTITY_NAMES, _VALUE)),
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
)

# One path component: anything but separators, quotes and line breaks (spaces allowed).
_COMPONENT = r"""[^\\/"'<>|\r\n\t]*"""
_TAIL = r"""(?:[\\/]+%s)+""" % _COMPONENT

# File URIs (local or hosted): file:///vault/private.txt, file://server/share/a.blend, etc.
_FILE_URI = re.compile(r"""(?i)\bfile://[^\s"'<>|\r\n\t]+""")
# Absolute paths inside a home folder: <drive>:\Users\<name>\..., /Users/<name>/..., /home/<name>/..., /root/...
_HOME_PATH = re.compile(
    r"""(?i)(?:(?<![A-Za-z0-9])[A-Z]:[\\/]+|(?<![\w.~-])/)(?:Users|home|root)(?=[\\/])""" + _TAIL
)
_TILDE_PATH = re.compile(r"""(?<![\w])~[A-Za-z0-9_.-]*[\\/][^"'<>|\r\n\t]+""")
# Paths rooted in an environment variable: %USERPROFILE%\..., $HOME/..., ${HOME}/...
_ENV_PATH = re.compile(r"""(?:%[A-Za-z_][A-Za-z0-9_()]*%|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?)(?=[\\/])""" + _TAIL)
# UNC paths name a computer: \\server\share\... and //server/share/...
_UNC_PATH = re.compile(r"""(?<![\w:/\\])(?:\\\\|//)[A-Za-z0-9._$-]+[\\/]""" + _COMPONENT + r"(?:" + _TAIL + r")?")
# Any other absolute path: D:\..., D:/..., /a/b...
_DRIVE_PATH = re.compile(r"""(?<![A-Za-z0-9])[A-Za-z]:[\\/]+""" + _COMPONENT + r"(?:" + _TAIL + r")?")
# One component is enough: "/private.txt" and "/root" are absolute paths too.
_POSIX_PATH = re.compile(r"""(?<![\w.~:/\\-])/(?=[^\s/\\"'<>|])""" + _COMPONENT + r"""(?:/""" + _COMPONENT + r")*")

# Long unbroken runs that may be random credentials or encoded text.
_TOKEN_RUN = re.compile(r"[A-Za-z0-9_+/=-]{16,}")
_PERCENT_RUN = re.compile(r"[^\s\"'<>]*%[0-9A-Fa-f]{2}[^\s\"'<>]*")
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")
_BASE64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")

# Names of the recorder's own digest and id fields. Their hex values are kept
# only where the recorder itself writes them (see Digest); the same key names
# in caller data get no special treatment.
DIGEST_KEYS = frozenset({"sha256", "digest", "session_id", "code_sha256", "blend_sha256"})
_HEX = re.compile(r"^[0-9a-f]{8,128}$")

# Parameter names that are never recorded.
_DENY_SUBSTRINGS = (
    "password", "passwd", "secret", "token", "apikey", "api_key", "credential",
    "cookie", "auth", "clipboard", "environ",
)
_DENY_WORDS = frozenset({
    "key", "keys", "text", "body", "code", "script", "prompt", "path", "paths", "filepath",
    "filename", "file", "files", "dir", "dirs", "directory", "folder", "url", "uri",
    "header", "headers", "env",
})
# Dictionary keys whose values are credentials, whatever the value looks like.
_CREDENTIAL_KEY_SUBSTRINGS = ("password", "passwd", "secret", "token", "credential", "apikey", "privatekey",
                              "cookie", "authorization", "bearer")
_CREDENTIAL_KEY_WORDS = frozenset({"pwd", "auth", "passphrase"})
_KEY_QUALIFIERS = frozenset({"api", "access", "secret", "private", "client", "signing", "session", "auth"})
_PARAM_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# User names too generic to identify anyone; never redacted as words.
_GENERIC_NAMES = frozenset({
    "user", "users", "admin", "administrator", "root", "guest", "default", "owner", "test", "public",
    "blender", "home", "localhost", "system", "none", "unknown", "runner", "builder",
})


class Digest(str):
    """A hex digest or id generated by the recorder itself; kept as-is by scrub()."""

    __slots__ = ()


def trusted_digest(value):
    """Mark the recorder's own hex digest so scrub() keeps it. None stays None."""
    if value is None:
        return None
    text = str(value)
    return Digest(text) if _HEX.match(text) else text


def untrusted(value, _depth=0):
    """Plain copy of caller data: Digest markers become ordinary strings."""
    if _depth > MAX_DEPTH:
        return None
    if isinstance(value, str):
        return str.__str__(value) if type(value) is not str else value
    if isinstance(value, dict):
        return {untrusted(k, _depth + 1) if isinstance(k, str) else k: untrusted(v, _depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [untrusted(v, _depth + 1) for v in value]
    if isinstance(value, (set, frozenset)):
        return [untrusted(v, _depth + 1) for v in value]
    return value


# ------------------------------------------------------------ identity terms

_IDENTITY_CACHE = {"key": None, "home": None, "words": None}
_IDENTITY_ENV = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME", "USER", "LOGNAME",
                 "COMPUTERNAME", "HOSTNAME", "USERDOMAIN")


def _identity_sources(environ):
    home_values = []
    for name in ("HOME", "USERPROFILE"):
        value = environ.get(name)
        if value:
            home_values.append(value)
    drive, path = environ.get("HOMEDRIVE"), environ.get("HOMEPATH")
    if drive and path:
        home_values.append(drive + path)
    try:
        home_values.append(os.path.expanduser("~"))
    except Exception:  # noqa: BLE001 - an odd environment must not stop redaction
        pass
    words = []
    for name in ("USERNAME", "USER", "LOGNAME", "COMPUTERNAME", "HOSTNAME", "USERDOMAIN"):
        value = environ.get(name)
        if value:
            words.append(value)
    uname = getattr(os, "uname", None)
    if uname is not None:
        try:
            words.append(uname().nodename)
        except Exception:  # noqa: BLE001
            pass
    for home in home_values:
        parts = [p for p in re.split(r"[\\/]+", home) if p]
        if parts:
            words.append(parts[-1])  # the home folder's own name is usually the user name
    return tuple(home_values), tuple(words)


def _identity_patterns():
    """(home-path regex or None, identity-word regex or None) for the current user and machine."""
    key = tuple(os.environ.get(name) for name in _IDENTITY_ENV)
    if _IDENTITY_CACHE["key"] != key:
        homes, words = _identity_sources(os.environ)
        home_alternatives = set()
        for home in homes:
            parts = [p for p in re.split(r"[\\/]+", home) if p]
            if not parts or (len(parts) == 1 and (parts[0].endswith(":") or len(parts[0]) < 3)):
                continue  # a bare drive or "/x" is too generic for a home folder (still redacted as a path)
            if len(parts) == 2 and parts[0].endswith(":") and len(parts[1]) < 3:
                continue
            body = r"[\\/]+".join(re.escape(p) for p in parts)
            lead = "" if parts[0].endswith(":") else r"[\\/]+"
            home_alternatives.add(lead + body)
        home_re = None
        if home_alternatives:
            joined = "|".join(sorted(home_alternatives, key=len, reverse=True))
            home_re = re.compile(r"(?i)(?<![\w.-])(?:%s)(?![\w.-])(?:%s)?" % (joined, _TAIL))
        names = {w.strip() for w in words if w and len(w.strip()) >= 3}
        names = {w for w in names if w.lower() not in _GENERIC_NAMES}
        word_re = None
        if names:
            joined = "|".join(re.escape(w) for w in sorted(names, key=len, reverse=True))
            word_re = re.compile(r"(?i)(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % joined)
        _IDENTITY_CACHE.update(key=key, home=home_re, words=word_re)
    return _IDENTITY_CACHE["home"], _IDENTITY_CACHE["words"]


# --------------------------------------------------------------- heuristics

def _entropy(text):
    counts = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    total = float(len(text))
    return -sum((c / total) * math.log2(c / total) for c in counts.values())


def looks_like_secret_token(token):
    """True for long, unbroken, letter-and-digit strings with high character entropy."""
    if len(token) < 32:
        return False
    if sum(token.count(sep) for sep in "_-/") > 3:
        return False
    has_digit = any(c.isdigit() for c in token)
    has_alpha = any(c.isalpha() for c in token)
    return has_digit and has_alpha and _entropy(token) >= 3.5


def looks_like_encoded_text(token):
    """True for base64 that decodes to readable text (an encoded message, header or credential)."""
    if len(token) < 16 or not _BASE64.match(token):
        return False
    if not (any(c.isupper() for c in token) and any(c.islower() for c in token)):
        return False
    body = token.rstrip("=")
    body = body[: len(body) - len(body) % 4]
    if len(body) < 16:
        return False
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(raw) >= 12 and all(32 <= b < 127 or b in (9, 10, 13) for b in raw)


def _path_replacement(match):
    path = match.group(0).rstrip(" .,;:)]}")
    tail = match.group(0)[len(path):]
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    name = parts[-1] if parts else ""
    if name.lower().endswith((".blend", ".blend1")) and parts:
        return name + tail  # a .blend path keeps only its file name ("/scene.blend" included)
    return REDACTED + tail


def _percent_decode(text):
    return _PERCENT.sub(lambda m: chr(int(m.group(1), 16)), text)


def _redact(value, decode):
    count = 0

    def path_sub(match):
        nonlocal count
        count += 1
        return _path_replacement(match)

    home_re, word_re = _identity_patterns()
    if home_re is not None:
        value = home_re.sub(path_sub, value)
    for pattern in (_FILE_URI, _HOME_PATH, _UNC_PATH, _ENV_PATH, _TILDE_PATH, _DRIVE_PATH, _POSIX_PATH):
        value = pattern.sub(path_sub, value)
    for pattern in _SECRET_PATTERNS:
        value, n = pattern.subn(REDACTED, value)
        count += n
    if word_re is not None:
        value, n = word_re.subn(REDACTED, value)
        count += n

    def token_sub(match):
        nonlocal count
        token = match.group(0)
        if looks_like_secret_token(token) or looks_like_encoded_text(token):
            count += 1
            return REDACTED
        return token

    value = _TOKEN_RUN.sub(token_sub, value)

    if decode and "%" in value:
        def percent_sub(match):
            nonlocal count
            run = match.group(0)
            decoded = _percent_decode(run)
            if decoded != run and _redact(decoded, decode=False)[1]:
                count += 1
                return REDACTED
            return run

        value = _PERCENT_RUN.sub(percent_sub, value)
    return value, count


def redact_text(value):
    """Return (clean_text, number_of_redactions). Non-strings pass through unchanged."""
    if not isinstance(value, str):
        return value, 0
    return _redact(str.__str__(value), decode=True)


def contains_home_path(text):
    """True when text holds a path inside a home folder (conventional or the current user's real one)."""
    if not isinstance(text, str):
        return False
    if _HOME_PATH.search(text) or _TILDE_PATH.search(text):
        return True
    home_re, _ = _identity_patterns()
    return bool(home_re is not None and home_re.search(text))


def contains_absolute_path(text):
    """True when text holds any absolute, UNC, file: URI or environment-rooted file path."""
    if not isinstance(text, str):
        return False
    patterns = (_FILE_URI, _HOME_PATH, _UNC_PATH, _ENV_PATH, _TILDE_PATH, _DRIVE_PATH, _POSIX_PATH)
    if any(p.search(text) for p in patterns):
        return True
    if "%" in text:
        decoded = _percent_decode(text)
        if decoded != text and any(p.search(decoded) for p in patterns):
            return True
    return False


def _key_words(key):
    text = _CAMEL.sub("_", str(key))
    return [w for w in re.split(r"[^A-Za-z0-9]+", text.lower()) if w]


def is_sensitive_key(key):
    """Operator parameter names that are never recorded (paths, text, code, credentials)."""
    lowered = str(key).lower()
    if any(part in lowered for part in _DENY_SUBSTRINGS):
        return True
    return any(word in _DENY_WORDS for word in re.split(r"[_\-.\s]+", lowered) if word)


def is_credential_key(key):
    """Dictionary keys whose values are credentials (password, token, api_key, AWS_SECRET_ACCESS_KEY...)."""
    words = _key_words(key)
    squashed = "".join(words)
    if any(part in squashed for part in _CREDENTIAL_KEY_SUBSTRINGS):
        return True
    if any(word in _CREDENTIAL_KEY_WORDS for word in words):
        return True
    for index, word in enumerate(words):
        if word in ("key", "keys") and index and words[index - 1] in _KEY_QUALIFIERS:
            return True
    return False


def _clean_string(value, limit):
    value, _ = redact_text(value)
    if len(value) > limit:
        value = value[: limit - 3] + "..."
    return value


def _redact_all(value, _depth):
    """Everything under a credential key: strings and numbers become [REDACTED]."""
    if _depth > MAX_DEPTH:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        return REDACTED
    if isinstance(value, dict):
        return {REDACTED if i == 0 else "%s#%d" % (REDACTED, i + 1): _redact_all(v, _depth + 1)
                for i, v in enumerate(value.values())}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_redact_all(v, _depth + 1) for v in value]
    return None


def _clean_key(key, used):
    text = str.__str__(key) if isinstance(key, str) else str(key)
    clean, changes = redact_text(text)
    if len(clean) > MAX_KEY:
        clean = clean[: MAX_KEY - 3] + "..."
    if changes:
        clean = REDACTED
    candidate, number = clean, 1
    while candidate in used:
        number += 1
        candidate = "%s#%d" % (clean, number)
    used.add(candidate)
    return candidate


def scrub(value, key=None, _depth=0):
    """Make a JSON-safe, redacted copy of event data.

    Strings are redacted and capped at MAX_STRING characters, values under a
    credential key are redacted whatever they look like, dictionary keys are
    redacted too, non-finite floats become None, unknown objects become None,
    and nesting is capped. Only Digest values (the recorder's own hex digests)
    are kept unchanged.
    """
    if _depth > MAX_DEPTH:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Digest):
        return value if _HEX.match(value) else _clean_string(str.__str__(value), MAX_STRING)
    if isinstance(value, str):
        return _clean_string(value, MAX_STRING)
    if isinstance(value, dict):
        out, used = {}, set()
        for k, v in value.items():
            clean_key = _clean_key(k, used)
            if is_credential_key(k):
                out[clean_key] = _redact_all(v, _depth + 1)
            else:
                out[clean_key] = scrub(v, clean_key, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub(v, key, _depth + 1) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(scrub(v, key, _depth + 1) for v in value if isinstance(v, str))
    return None


_DROP = object()


def _safe_scalar(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else _DROP
    if isinstance(value, str):
        clean, changes = redact_text(value)
        if changes or len(clean) > MAX_PARAM_STRING or _CONTROL.search(clean):
            return _DROP
        return clean
    return _DROP


def _safe_param_value(value, depth):
    scalar = _safe_scalar(value)
    if scalar is not _DROP:
        return scalar
    if isinstance(value, (set, frozenset)):
        value = sorted(str(v) for v in value)
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_PARAM_LIST:
            return _DROP
        items = [_safe_scalar(v) for v in value]
        if any(v is _DROP for v in items):
            return _DROP
        return items
    if isinstance(value, dict) and depth == 0:
        nested = safe_params(value, _depth=1)
        return nested if nested else _DROP
    return _DROP


def safe_params(properties, _depth=0):
    """Keep only numeric, boolean, short-name and small-list operator parameters.

    One level of nesting is allowed for macro operators (for example
    ``{"TRANSFORM_OT_translate": {"value": [0, 0, 1]}}``).
    """
    out = {}
    for key, value in dict(properties or {}).items():
        key = str(key)
        if not _PARAM_KEY.match(key) or is_sensitive_key(key):
            continue
        clean = _safe_param_value(value, _depth)
        if clean is not _DROP:
            out[key] = clean
    return out


def clean_label(value, default="agent", limit=64):
    """Short single-line label for agents and owners."""
    if value is None:
        return default
    text = _CONTROL.sub(" ", str(value)).strip()
    text = _clean_string(text, limit)
    return text or default
