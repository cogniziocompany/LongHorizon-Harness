"""Rule-based redaction (MSCE B.11): every secret class, plus the spec's
headline case — a synthetic key inside an auditor report must never reach
the persisted trace."""

from __future__ import annotations

import json

from lh_harness.experience.redact import (
    REDACTED,
    SECRET_ENV_VAR_NAMES,
    redact_text,
    redact_trace,
    redact_value,
    redact_texts,
)
from lh_harness.experience.trace import RoleTrace, TraceUnit

FAKE_ANTHROPIC_KEY = "sk-ant-api03-" + "A1b2C3d4E5f6" * 2
FAKE_OPENAI_KEY = "sk-proj-" + "Ze9Yx8Wv7U" * 3
FAKE_GHP_TOKEN = "ghp_" + "ABCDEFGH01" * 3 + "ij"
FAKE_HEX_TOKEN = "deadbeefcafe0123456789abcdef0123456789"  # 40 hex chars


def _trace(reflection: str, **overrides) -> TraceUnit:
    kwargs = dict(
        run_id="run_abc123",
        task_context_id="run_abc123",
        round_index=3,
        next_step="cli",
        state_summary="state",
        action="executor did things",
        observation="feedback",
    )
    kwargs.update(overrides)
    return TraceUnit(reflection=reflection, **kwargs)


def test_bearer_token_scheme():
    out = redact_text(f"curl -H 'Authorization: Bearer {FAKE_HEX_TOKEN[:-4]}xyz' https://x")
    assert "Bearer" in out
    assert f"Bearer {REDACTED}" in out
    assert "xyz" not in out.split("https://x")[0]


def test_bearer_min_length_keeps_prose():
    # "bearer tokens rotate daily" holds no credential; the 8-char bar leaves
    # real English alone.
    text = "the bearer tokens rotate daily, and the flag is off by default"
    assert redact_text(text) == text


def test_sk_style_keys():
    for key in (FAKE_ANTHROPIC_KEY, FAKE_OPENAI_KEY):
        out = redact_text(f"export key {key} done")
        assert key not in out
        assert REDACTED in out


def test_github_token_families():
    for key in (
        FAKE_GHP_TOKEN,
        "gho_" + "Aa1" * 8,
        "ghu_" + "Bb2" * 8,
        "ghs_" + "Cc3" * 8,
        "ghr_" + "Dd4" * 8,
        "github_pat_" + "Ee5Ff6Gg7Hh8Ii9Jj0Kk",
    ):
        out = redact_text(f"tok: {key} end")
        assert key not in out, key
        assert REDACTED in out


def test_private_key_block_keeps_markers_but_masks_body():
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 2
    text = (
        "-----BEGIN PRIVATE KEY-----\n"
        f"{body}\n"
        "-----END PRIVATE KEY-----\n"
    )
    out = redact_text(text)
    assert body not in out
    assert "-----BEGIN PRIVATE KEY-----" in out
    assert "-----END PRIVATE KEY-----" in out
    assert REDACTED in out


def test_private_key_block_before_an_opener_without_an_end():
    # Put together from parts, so that a secret scanner does not see a key here.
    opener, end = (f"-----{word} PRIVATE KEY-----" for word in ("BEGIN", "END"))
    out = redact_text(f"{opener}\nmade-up-body\n{end}\nquoted: {opener} and more")
    assert "made-up-body" not in out
    assert out.endswith(f"{end}\nquoted: {opener} and more")


def test_private_key_whose_end_was_cut_off_is_masked():
    opener = "-----BEGIN RSA " + "PRIVATE KEY-----"
    line = "TUFERVVQ" * 8
    headers = "\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,00\n"
    for text in (
        f"{opener}\n{line}\n{line}\n{line[:9]}",
        f"{opener}\r\n{line}\r\n{line}",
        f"{opener}{headers}\n{line}\n{line}",
        '{"out": "' + f"{opener}\\n{line}\\n{line}\\n{line[:20]}",
        f"> {opener}\n> {line}\n> {line}",
        f"{opener} {line} {line}",
        f"{opener}\nComment: made up by hand  \nProc-Type: 4,ENCRYPTED\n\n{line}\n{line}",
        f"{opener}\r\nX-Note: a b c\r\n\r\n{line}\r\n{line}",
        f"{opener}\\nComment: a b\\n\\n{line}\\n{line}",
        f"{opener}\nProc-Type: 4,ENCRYPTED {line}\nend of output",
    ):
        out = redact_text(text)
        assert "TUFE" not in out, text[:60]
        assert opener in out and REDACTED in out
        assert redact_text(out) == out


def test_secret_right_behind_a_cut_off_private_key_is_masked_too():
    key = "-----BEGIN RSA " + "PRIVATE KEY-----\n" + "TUFERVVQ" * 8
    for sep in ("\n", "\\n", ""):
        out = redact_text(f"{key}{sep}password=hunter2x")
        assert "hunter2x" not in out and "TUFE" not in out, repr(sep)
        assert "password=" in out or not sep, repr(sep)


def test_private_key_marker_in_prose_stays_readable():
    opener = "-----BEGIN RSA " + "PRIVATE KEY-----"
    for text in (f"the file starts with {opener} and that is all", f"grep '{opener}' found nothing", f"{opener}\nshort line\nmore prose"):
        assert redact_text(text) == text


def test_rsa_private_key_variant():
    body = "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC"
    text = f"-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----"
    out = redact_text(text)
    assert body not in out
    assert "BEGIN RSA PRIVATE KEY" in out


def test_password_assignments():
    for text in ("password=hunter2x", "password: hunter2x", 'db_password="hunter2 x"'):
        out = redact_text(text)
        assert "hunter2" not in out
        assert REDACTED in out


def test_long_hex_strings():
    out = redact_text(f"token {FAKE_HEX_TOKEN} tail")
    assert FAKE_HEX_TOKEN not in out
    assert REDACTED in out
    # 31 hex chars is below the bar.
    short = "0" * 31
    assert short in redact_text(f"hash {short} ok")


def test_known_env_var_names_masked_by_assignment():
    assert SECRET_ENV_VAR_NAMES
    for name in ("ANTHROPIC_API_KEY", "LH_HARNESS_WEB_TOKEN", "MOONSHOT_API_KEY"):
        out = redact_text(f"{name}=s3cr3t-value-abcdef ok")
        assert "s3cr3t-value-abcdef" not in out
        assert f"{name}={REDACTED}" in out


def test_env_var_name_prefixes_do_not_partially_match():
    # A name that merely *contains* a known name must not be masked: the
    # assignment is bounded by word characters.
    text = "MY_ANTHROPIC_API_KEY_LOOKUP=visible123"
    assert "visible123" in redact_text(text)


def test_custom_role_gateway_key_assignment_is_masked():
    # LH_HARNESS_MCP_GATEWAY_KEY_<ROLE> is open-ended: internal roles beyond
    # the known list get their own variable, and a child that prints it must
    # not persist it.  The role name here is deliberately not in SECRET_ENV_VAR_NAMES.
    name = "LH_HARNESS_MCP_GATEWAY_KEY_SECURITY_AUDITOR"
    assert name not in SECRET_ENV_VAR_NAMES
    value = "custom-role-gateway-key-placeholder-value"
    for text in (
        f"{name}={value}",
        f"export {name}='{value}'",
        f'{name}: "{value}"',
    ):
        out = redact_text(text)
        assert value not in out, text
        assert REDACTED in out
    # The boundary rule still holds: a name that merely contains the prefix
    # mid-word is not a gateway key assignment.
    text = "MY_LH_HARNESS_MCP_GATEWAY_KEY_SECURITY_AUDITOR=visible123"
    assert "visible123" in redact_text(text)


def test_url_passwords():
    for value in ("Zq7", "Zq7-wert.uv", "Zq@7:wert", "Zq%407"):
        for url in ("https://me:{}@host.example/p", "postgresql://me:{}@db:5432/x", "redis://:{}@cache", "--https://me:{}@host.example"):
            text = "refused " + url.format(value) + " twice"
            out = redact_text(text)
            assert out == "refused " + url.format(REDACTED) + " twice"
            assert redact_text(out) == out


def test_url_without_a_password_and_placeholders_stay():
    for text in (
        "https://host.example:8443/a@b",
        "https://me@host.example/p",
        "git push https://x-access-token:${GH_TOKEN}@github.com/o/r",
        "postgresql://me:$PGPASSWORD@db/x",
        "ratio 3:4 @ noon, mail me@host.example",
    ):
        assert redact_text(text) == text


def test_json_web_tokens():
    head, body, sign = "ey" + "JhbGciOiJ9", "ey" + "JzdWIiOiIx", "Ab_3-" * 4
    for token in (f"{head}.{body}.{sign}", f"{head}.{body}", f"{head}.{body}.{sign}.{sign}.{sign}"):
        out = redact_text(f"401 token={token} for x")
        assert out == f"401 token={REDACTED} for x"
    assert redact_text("eyJ is how it starts, module eyJson.loads") == "eyJ is how it starts, module eyJson.loads"


def test_slack_tokens_and_aws_key_ids():
    for value in ("xox" + "b-12345-" + "Ab1" * 5, "xap" + "p-1-" + "Ab1" * 5, "AK" + "IA" + "Q7" * 8, "AS" + "IA" + "Q7" * 8):
        assert redact_text(f"sent {value}, refused") == f"sent {REDACTED}, refused"
    for text in ("xoxo-hugs", "AKIA is a prefix", "ASIAN MARKETS OPEN HIGHER TODAY"):
        assert redact_text(text) == text


def test_password_names_with_dots_and_hyphens():
    for name in ("password", "--password", "db.main-password", "my_passwd_2", "x --db-password"):
        assert redact_text(f"{name}=abc rest") == f"{name}={REDACTED} rest"


def test_rules_stay_fast_on_long_text():
    import time

    # One bound per shape: a sum would hide one slow rule behind seven fast ones.
    for text in ("a." * 100_000, "a://" * 50_000, "a:b@" * 50_000, "eyJ" * 60_000, "https://" + "u:" * 60_000, "x@" * 80_000, "password" * 30_000, "passwd-" * 30_000, ("-----BEGIN RSA " + "PRIVATE KEY-----") * 8_000, ("-----BEGIN RSA " + "PRIVATE KEY-----\n") * 8_000, ("-----BEGIN RSA " + "PRIVATE KEY-----\n" + "A" * 64 + "\n") * 3_000, "-----BEGIN RSA " + "PRIVATE KEY-----" + " " * 200_000, "-----BEGIN RSA " + "PRIVATE KEY-----" + "\nAb: x" * 40_000, "-----BEGIN RSA " + "PRIVATE KEY-----" + ("\nAb: x" + " " * 60) * 4, "-----BEGIN RSA " + "PRIVATE KEY-----" + ("\nAb: x" + " " * 400) * 200, "-----BEGIN RSA " + "PRIVATE KEY-----" + "> | " * 40_000):
        start = time.perf_counter()
        redact_text(text)
        assert time.perf_counter() - start < 2, text[:12]


def test_redaction_is_idempotent():
    once = redact_text(f"key {FAKE_ANTHROPIC_KEY} and password=hunter2x")
    assert redact_text(once) == once


def test_nonmatching_text_passes_through():
    text = "run 13ccf895 on branch main, models kimi/claude, hex ok"
    assert redact_text(text) == text


def test_empty_and_whitespace():
    assert redact_text("") == ""
    assert redact_texts(["", "x"]) == ("", "x")


def _auditor_report_with_key() -> str:
    return (
        "Status: incomplete\n"
        "Integrity: clean\n"
        "Contract audit: aligned\n\n"
        "Audit facts and evidence: the config leaked a key:\n"
        f"  ANTHROPIC_API_KEY={FAKE_ANTHROPIC_KEY}\n"
        f"and the PAT {FAKE_GHP_TOKEN} appeared in the log with password=hunter2x.\n"
    )


def test_synthetic_key_in_auditor_report_never_reaches_output():
    """Spec headline: a key typed into the auditor report cannot reach the trace."""
    unit = _trace(_auditor_report_with_key())
    cleaned = redact_trace(unit)
    blob = json.dumps(cleaned.to_dict(), ensure_ascii=False)
    assert FAKE_ANTHROPIC_KEY not in blob
    assert FAKE_GHP_TOKEN not in blob
    assert "hunter2x" not in blob
    assert REDACTED in blob
    # The input trace is untouched: redact_trace returns a new unit.
    assert FAKE_ANTHROPIC_KEY in unit.reflection


def test_redact_trace_covers_every_text_field():
    unit = _trace(
        "clean",
        action=f"export OPENAI_API_KEY={FAKE_OPENAI_KEY}",
        observation="ok",
        error_signature=f"blocker: ANTHROPIC_API_KEY={FAKE_ANTHROPIC_KEY}",
        workspace="/home/harness/work/repo",
        repo="repo",
        branch="main",
        domain_tags=("lh_harness",),
        tool_names=("Bash", "Read"),
        roles={
            "manager": RoleTrace(
                role="manager",
                agent="claude_code",
                model="claude-sonnet-5",
                route_tier="ideal",
                route_rationale=f"rationale quotes ANTHROPIC_API_KEY={FAKE_ANTHROPIC_KEY}",
            )
        },
        alpha=0.7,
        value=0.42,
    )
    cleaned = redact_trace(unit).to_dict()
    blob = json.dumps(cleaned, ensure_ascii=False)
    assert FAKE_OPENAI_KEY not in blob
    assert FAKE_ANTHROPIC_KEY not in blob
    # Non-text fields survive the round trip exactly.
    assert cleaned["round_index"] == 3
    assert cleaned["alpha"] == 0.7
    assert cleaned["value"] == 0.42
    # Identities that were never recorded stay absent (not empty strings).
    assert "device_id" not in cleaned and "terminal_id" not in cleaned
    assert "hydra_node" not in cleaned and "occurred_at" not in cleaned
    # Roles are preserved as structured data.
    assert cleaned["roles"]["manager"]["route_rationale"] == REDACTED or REDACTED in cleaned[
        "roles"
    ]["manager"].get("route_rationale", "")


def test_redact_trace_preserves_device_fields_without_inventing_values():
    unit = _trace("clean")
    unit.device_id = "desk03-tty7"
    unit.hydra_node = "corsairai300"
    cleaned = redact_trace(unit).to_dict()
    assert cleaned["device_id"] == "desk03-tty7"
    assert cleaned["hydra_node"] == "corsairai300"
    assert "terminal_id" not in cleaned


def test_redact_value_nested_and_typed():
    payload = {
        "list": [f"Bearer {FAKE_HEX_TOKEN}", {"deep": "password=hunter2x"}],
        "tuple": ("plain", f"sk-ant-api03-{'q' * 24}"),
        "number": 7,
        "flag": None,
    }
    out = redact_value(payload)
    assert out["number"] == 7 and out["flag"] is None
    assert isinstance(out["tuple"], tuple)
    blob = json.dumps(out)
    assert "hunter2x" not in blob and FAKE_HEX_TOKEN not in blob and "q" * 24 not in blob


def test_mapping_keys_are_redacted_too():
    out = redact_value({f"sk-ant-api03-{'z' * 20}": "value"})
    assert next(iter(out)) == REDACTED
