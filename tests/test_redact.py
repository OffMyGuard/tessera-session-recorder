"""Redaction: credentials and home-folder paths never reach a recording."""
import hashlib

from tessera_recorder.redact import (
    REDACTED,
    clean_label,
    contains_home_path,
    is_sensitive_key,
    redact_text,
    safe_params,
    scrub,
    trusted_digest,
    untrusted,
)

# Built from parts so this file does not itself look like it holds credentials.
FAKE_OPENAI = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
FAKE_GITHUB = "ghp_" + "a" * 20 + "1234"
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "dozjgNryP4J3jVmNHl0w5N"
FAKE_RANDOM = "Zx9" + "Qm4vT7pL2wR8sK1nB6yH3jD5fG0cV"  # 32 chars, mixed


def red(text):
    return redact_text(text)[0]


def test_named_secret_assignments():
    for text, value in (("api_key=abc123", "abc123"), ('password: "hunter2 x"', "hunter2"),
                        ("client_secret='zz'", "zz"), ("token=1", "=1"), ("SECRET = shh", "shh"),
                        ("auth=Short9", "Short9"), ("?token=UrlTok9&x=1", "UrlTok9")):
        out = red(text)
        assert REDACTED in out and value not in out, (text, out)
    # bearer headers of any length
    assert red("Authorization: Bearer Short9") == REDACTED


def test_known_token_shapes():
    for token in (FAKE_OPENAI, FAKE_GITHUB, FAKE_AWS, FAKE_JWT, FAKE_RANDOM, "Bearer " + "x" * 20):
        assert token not in red("value %s here" % token), token


def test_private_key_block():
    block = "-----BEGIN PRIVATE KEY-----\nMIIEv\n-----END PRIVATE KEY-----"
    assert red("pre " + block + " post") == "pre " + REDACTED + " post"


def test_home_paths_keep_only_blend_name():
    assert red("C:\\Users\\alice\\Projects\\robot.blend") == "robot.blend"
    assert red("/home/bob/work/scene v2.blend") == "scene v2.blend"
    assert red("/Users/carol/Desktop/notes.txt") == REDACTED
    assert red("saved to ~/renders/out.png") == "saved to " + REDACTED
    assert red("opened 'C:/Users/dave/x.blend'") == "opened 'x.blend'"
    assert contains_home_path("D:/data/C:/Users/eve/a") and not contains_home_path("D:/Projects/a.blend")


def test_ordinary_text_is_untouched():
    for text in ("Cube.001", "Very_Long_Object_Name_With_Many_Words_Inside", "mesh.primitive_cube_add",
                 "a" * 40, "relative/path/file.txt", "session 4 of 7"):
        assert redact_text(text) == (text, 0)


def test_scrub_keeps_digests_and_types():
    digest = trusted_digest(hashlib.sha256(b"x").hexdigest())
    data = {"sha256": digest, "session_id": trusted_digest("0123456789abcdef0123456789abcdef"), "n": 3,
            "f": float("nan"),
            "ok": True, "items": ("a", 1), "nested": {"note": "api_key=zzz"}, "obj": object(),
            "long": "y" * 2000, "path": "C:/Users/frank/secret/plan.txt"}
    out = scrub(data)
    assert out["sha256"] == digest and out["session_id"] == data["session_id"]
    assert out["n"] == 3 and out["f"] is None and out["ok"] is True and out["items"] == ["a", 1]
    assert out["nested"]["note"] == REDACTED and out["obj"] is None
    assert len(out["long"]) == 512 and out["path"] == REDACTED
    assert scrub({"text": hashlib.sha256(b"y").hexdigest()})["text"] == REDACTED  # hex outside digest keys
    # Caller data cannot buy an exemption by naming a key "sha256": only recorder-made digests are kept.
    assert scrub({"sha256": hashlib.sha256(b"z").hexdigest()})["sha256"] == REDACTED
    assert scrub({"x": untrusted({"sha256": digest})})["x"]["sha256"] == REDACTED


def test_sensitive_keys():
    for key in ("filepath", "directory", "text", "api_key", "use_auth", "data_path", "body", "my_token",
                "files", "script_name", "url"):
        assert is_sensitive_key(key), key
    for key in ("value", "orient_type", "constraint_axis", "filter_glob", "number_cuts", "use_proportional_edit",
                "texture_space", "keep_original"):
        assert not is_sensitive_key(key), key


def test_safe_params_filters_values():
    params = {
        "value": (1.0, 2.5, float("inf")),
        "number_cuts": 2,
        "smoothness": 0.25,
        "use_even": True,
        "orient_type": "GLOBAL",
        "constraint_axis": [True, False, False],
        "mode": {"VERT", "EDGE"},
        "filepath": "C:/Users/x/y.blend",
        "name": "Cube with a very long name that goes past sixty four characters easily",
        "label": "api_key=" + "q" * 10,
        "bad key": 1,
        "matrix": [[1, 0], [0, 1]],
        "big": list(range(64)),
        "TRANSFORM_OT_translate": {"value": [0.0, 0.0, 1.5], "orient_type": "GLOBAL", "filepath": "z"},
    }
    out = safe_params(params)
    assert out == {
        "number_cuts": 2,
        "smoothness": 0.25,
        "use_even": True,
        "orient_type": "GLOBAL",
        "constraint_axis": [True, False, False],
        "mode": ["EDGE", "VERT"],
        "TRANSFORM_OT_translate": {"value": [0.0, 0.0, 1.5], "orient_type": "GLOBAL"},
    }


def test_clean_label():
    assert clean_label(None) == "agent"
    assert clean_label("  my-bot\n") == "my-bot"
    assert clean_label("x" * 100) == "x" * 61 + "..."
    assert clean_label("api_key=abc", default="") == REDACTED
