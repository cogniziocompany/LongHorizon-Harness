"""easybutt0n-415: unit tests for the one write-time masking function.

Every value here is SYNTHETIC and built at runtime by concatenation so no
full token-shaped literal appears in this file (the PR gate's gitleaks job is
blocking).  The tests set and clear only the variables they name, through
``monkeypatch``, and never print a value.
"""

from __future__ import annotations

import pytest

from lh_harness.credential_mask import (
    GH_TOKEN_MARKER,
    MIN_SECRET_LENGTH,
    mask_credentials,
    mask_credentials_bytes,
    mask_credential_value,
)

# Synthetic stand-ins.  "ghp_" + 36 chars is the classic shape; the test
# asserts on these exact strings only.
SYN_GH = "ghp_" + "SYNTHETICunit" + "0" * 24
SYN_PAT = "github_pat_" + "S" + "y" * 29
SYN_OTHER = "unit-test-other-secret-value-0123456789"


@pytest.fixture
def clean_secret_env(monkeypatch):
    """Remove every listed secret variable, then yield a setter.

    Rule (a) consults the harness's whole secret-env list, so a developer
    machine's real ``ANTHROPIC_API_KEY`` would otherwise be masked in the
    "untouched" assertions below.  Clearing them keeps the unit under test
    exactly the variables each test sets.
    """
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES
    from lh_harness import caller_auth

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})

    def set(name: str, value: str) -> None:
        monkeypatch.setenv(name, value)

    return set


# --- rule (a): exact values of held secret env vars -------------------------


def test_env_value_is_masked_with_its_own_name(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    out = mask_credentials(f"token={SYN_GH} done")
    assert SYN_GH not in out
    assert out == "token=[REDACTED:GH_TOKEN] done"


def test_short_env_value_is_never_masked(clean_secret_env) -> None:
    # 7 chars is below MIN_SECRET_LENGTH even though it is a listed variable.
    clean_secret_env("GH_TOKEN", "hunter2")
    assert "hunter2" in mask_credentials("password hunter2 is common")
    assert MIN_SECRET_LENGTH == 8


def test_short_env_value_in_url_form_is_untouched(clean_secret_env) -> None:
    # Rule (b)'s URL shape also requires >= 8 chars, so a short value survives.
    clean_secret_env("GH_TOKEN", "abcdefgh")  # exactly 8 -> masked
    url = "https://x-access-token:abcdefgh@github.com/x/y"
    assert mask_credentials(url) == f"https://x-access-token:[REDACTED:GH_TOKEN]@github.com/x/y"
    clean_secret_env("GH_TOKEN", "abcdefg")  # 7 -> untouched
    short = "https://x-access-token:abcdefg@github.com/x/y"
    assert mask_credentials(short) == short


def test_short_value_does_not_mangle_common_words(clean_secret_env) -> None:
    clean_secret_env("GITHUB_TOKEN", "token")
    text = "the token checker accepted the token"
    assert mask_credentials(text) == text


def test_overlapping_env_values_longest_first(clean_secret_env) -> None:
    # SYN_OTHER is a strict substring of LONG; both must be fully replaced,
    # and the longer one must win so no fragment of LONG is left behind.
    long = SYN_OTHER + "-extended-tail-9876"
    clean_secret_env("GITHUB_TOKEN", long)
    clean_secret_env("OPENAI_API_KEY", SYN_OTHER)
    out = mask_credentials(f"a={long} b={SYN_OTHER}")
    assert SYN_OTHER not in out
    assert long not in out
    assert out == "a=[REDACTED:GITHUB_TOKEN] b=[REDACTED:OPENAI_API_KEY]"


def test_value_only_masked_when_listed(clean_secret_env) -> None:
    # An unlisted variable holding a long value is not a secret to rule (a).
    clean_secret_env("PATH", "/usr/local/bin:/usr/bin")
    text = "export PATH=/usr/local/bin:/usr/bin"
    assert mask_credentials(text) == text


def test_sealed_control_plane_secret_is_masked(clean_secret_env, monkeypatch) -> None:
    # seal_process_environment moves secrets out of os.environ into
    # caller_auth._CAPTURED_SECRETS; the harness still "holds" them.
    from lh_harness import caller_auth

    captured = {"LH_HARNESS_WEB_TOKEN": "sealed-web-token-value-0000"}
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", captured)
    out = mask_credentials("Authorization: Bearer sealed-web-token-value-0000")
    assert "sealed-web-token-value-0000" not in out
    assert out == "Authorization: Bearer [REDACTED:LH_HARNESS_WEB_TOKEN]"


# --- rule (b): token shapes, with or without an env var ---------------------


def test_gh_token_shape_masked_when_absent_from_env(clean_secret_env) -> None:
    out = mask_credentials(f"saw {SYN_GH} in a log line")
    assert SYN_GH not in out
    assert out == f"saw {GH_TOKEN_MARKER} in a log line"


def test_github_pat_shape_masked(clean_secret_env) -> None:
    out = mask_credentials(f"pat {SYN_PAT} end")
    assert SYN_PAT not in out
    assert out == f"pat {GH_TOKEN_MARKER} end"


def test_gh_token_prefix_variants(clean_secret_env) -> None:
    for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"):
        token = prefix + "Z" * 22
        assert token not in mask_credentials(f"x {token} y")


def test_short_gh_shaped_string_is_not_a_token(clean_secret_env) -> None:
    # Below the {20,} length bar the shape is not masked (could be a word).
    short = "ghp_" + "Z" * 10
    assert mask_credentials(f"x {short} y") == f"x {short} y"


def test_x_access_token_url_keeps_skeleton(clean_secret_env) -> None:
    url = f"git clone https://x-access-token:{SYN_GH}@github.com/org/repo.git upstream"
    out = mask_credentials(url)
    assert SYN_GH not in out
    assert out == (
        f"git clone https://x-access-token:{GH_TOKEN_MARKER}@github.com/org/repo.git upstream"
    )


def test_x_access_token_url_value_absent_from_env(clean_secret_env) -> None:
    # A URL credential that is neither in env nor gh-shaped is still masked
    # by the URL rule alone (value >= 8 chars).  The value is a synthetic
    # stand-in, not a credential.
    url = "https://x-access-token:placeholder-value-0001@github.com/a/b"
    out = mask_credentials(url)
    assert "placeholder-value-0001" not in out
    assert out == f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/a/b"


def test_url_with_short_value_untouched(clean_secret_env) -> None:
    url = "https://x-access-token:abc@github.com/a/b"
    assert mask_credentials(url) == url


def test_token_embedded_in_json_is_masked(clean_secret_env) -> None:
    import json

    payload = json.dumps({"token": SYN_GH, "nested": {"pat": SYN_PAT, "n": 1}})
    out = mask_credentials(payload)
    assert SYN_GH not in out and SYN_PAT not in out
    parsed = json.loads(out)
    assert parsed["token"] == GH_TOKEN_MARKER
    assert parsed["nested"]["pat"] == GH_TOKEN_MARKER
    assert parsed["nested"]["n"] == 1


def test_multiline_text_is_fully_masked(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    text = "\n".join(
        (
            f"line one has {SYN_GH}",
            "line two has nothing",
            f"line three https://x-access-token:{SYN_GH}@github.com/x/y",
            f'line four {{"token": "{SYN_PAT}"}}',
        )
    )
    out = mask_credentials(text)
    assert SYN_GH not in out and SYN_PAT not in out
    assert out.splitlines()[1] == "line two has nothing"
    # lines one, three and four each carry exactly one marker
    assert out.count(GH_TOKEN_MARKER) == 3


# --- idempotence and structure ---------------------------------------------


def test_idempotent(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    text = f"{SYN_GH} {SYN_PAT} https://x-access-token:{SYN_GH}@github.com/x/y"
    once = mask_credentials(text)
    assert mask_credentials(once) == once
    assert mask_credentials(mask_credentials(once)) == once


def test_marker_is_not_itself_a_match(clean_secret_env) -> None:
    # The marker must never grow or be re-masked into something else.
    for marker in (GH_TOKEN_MARKER, "[REDACTED:GITHUB_TOKEN]", "[REDACTED:OPENAI_API_KEY]"):
        assert mask_credentials(marker) == marker


def test_empty_and_non_secret_passthrough(clean_secret_env) -> None:
    assert mask_credentials("") == ""
    plain = "plain text with no secrets, sha 0123456789abcdef0123456789abcdef0123456789"
    assert mask_credentials(plain) == plain


def test_mask_credential_value_recurses_structures(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    value = {
        "cmd": f"export GH_TOKEN={SYN_GH}",
        "items": [SYN_GH, 1, None, True, (f"url https://x-access-token:{SYN_GH}@github.com/x/y",)],
        "nested": {"k": {"deep": [SYN_GH]}},
    }
    out = mask_credential_value(value)
    assert SYN_GH not in str(out)
    assert out["items"][0] == GH_TOKEN_MARKER
    assert out["items"][1:4] == [1, None, True]
    assert isinstance(out["items"][4], tuple)
    assert out["nested"]["k"]["deep"] == [GH_TOKEN_MARKER]
    # the input is not mutated
    assert value["items"][0] == SYN_GH


def test_mask_credential_value_masks_string_keys(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    out = mask_credential_value({SYN_GH: "v"})
    assert list(out) == [GH_TOKEN_MARKER]


def test_mask_credentials_bytes_preserves_non_utf8(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    raw = b"x \xff\xfe tok " + SYN_GH.encode() + b"\n" + b"\xff\xfe plain\n"
    out = mask_credentials_bytes(raw)
    assert SYN_GH.encode() not in out
    assert out == b"x \xff\xfe tok " + GH_TOKEN_MARKER.encode() + b"\n" + b"\xff\xfe plain\n"
    assert mask_credentials_bytes(b"") == b""
    assert mask_credentials_bytes(b"hello\n") == b"hello\n"
