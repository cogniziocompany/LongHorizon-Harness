from __future__ import annotations

import asyncio

from lh_harness.adapters.cli_agent import CommandAgentAdapter, redact_secrets
from lh_harness.environment.local import LocalEnvironment
from lh_harness.types import EpisodeBudget

MASK = "***REDACTED***"
GHP = "ghp_" + "A" * 36
PAT = "github_pat_" + "B" * 30
XAT = "C" * 30
SHA256 = "d" * 64
COMMIT = "e" * 40


def test_bare_github_tokens_and_url_credentials_are_masked() -> None:
    text = (
        f"saw {GHP} and {PAT}\n"
        f"git clone https://x-access-token:{XAT}@github.com/o/r.git"
    )
    out = redact_secrets(text)
    for secret in (GHP, PAT, XAT):
        assert secret not in out
    assert out.count(MASK) >= 3
    assert "github.com/o/r.git" in out
    assert redact_secrets(out) == out  # idempotent


def test_private_keys_are_masked_whole_or_cut_off() -> None:
    begin, end = (f"-----{word} RSA PRIVATE KEY-----" for word in ("BEGIN", "END"))
    line = "TUFERVVQ" * 8
    whole = f"cat key\n{begin}\n{line}\n{line}\n{end}\ndone"
    cut = f"cat key\n{begin}\n{line}\n{line[:20]}\npassword=hunter2x"
    for text in (whole, cut, whole + "\n" + cut):
        out = redact_secrets(text)
        assert "TUFE" not in out and "hunter2x" not in out
        assert begin in out and MASK in out
        assert redact_secrets(out) == out  # idempotent
    assert redact_secrets(whole).endswith(f"{end}\ndone")


def test_both_key_rules_and_their_order_are_needed() -> None:
    begin, end = (f"-----{word} RSA PRIVATE KEY-----" for word in ("BEGIN", "END"))
    line = "TUFERVVQ" * 8
    # Only the rule for whole blocks reaches the second half of this one.
    odd = f"{begin}\n{line}\nProc-Type: 4,ENCRYPTED and more\n{line}\n{end}"
    assert "TUFE" not in redact_secrets(odd)
    # The rule for a cut-off key goes last: first, it would take the front of a token
    # and leave the rest of it readable.
    out = redact_secrets(f"{begin}\n{line}\nghp_{'A' * 36}\n")
    assert "AAAA" not in out and "TUFE" not in out


def test_a_quoted_key_marker_and_digests_behind_it_stay_readable() -> None:
    begin = "-----BEGIN RSA " + "PRIVATE KEY-----"
    text = f"grep '{begin}' found nothing; commit {COMMIT}, sha256 {SHA256}"
    assert redact_secrets(text) == text


def test_hashes_and_commit_ids_are_not_masked() -> None:
    text = f"sha256 {SHA256}\ncommit {COMMIT}\nhttps://example.com/a/b?c=1"
    assert redact_secrets(text) == text


def test_stored_transcript_is_redacted(tmp_path) -> None:
    """The wiring: actions_log and the visible output go through redaction."""
    adapter = CommandAgentAdapter(
        command_template=f"printf '%s\\n' {GHP} {COMMIT}",
        workspace_path=str(tmp_path),
        visible_output_parser=lambda log: log,
    )
    budget = EpisodeBudget(max_duration_seconds=60, stall_seconds=30)
    result = asyncio.run(adapter.run_episode("prompt", LocalEnvironment(), budget))
    visible = result.metadata["assistant_visible_output"]
    for stored in (result.actions_log, visible):
        assert GHP not in stored
        assert MASK in stored
        assert COMMIT in stored


def test_url_password_after_other_characters():
    from lh_harness.adapters.cli_agent import redact_secrets

    for front in ("", "x ", "--", "url=", "(", "git+", "a.b."):
        text = front + "https://me:made-up-7@host.example/p"
        assert redact_secrets(text) == front + "https://me:***REDACTED***@host.example/p"


def test_url_password_after_fronts_the_old_rule_missed():
    """A digit, an underscore or a non-ASCII letter in front of the scheme."""
    from lh_harness.adapters.cli_agent import redact_secrets

    for front in ("_https", "\u00e9https", "9https", "_HTTPS", "x_https"):
        assert redact_secrets(front + "://me:made-up-7@host/p") == front + "://me:***REDACTED***@host/p"


def test_redact_secrets_stays_fast_on_long_text():
    import time

    from lh_harness.adapters.cli_agent import redact_secrets

    # One bound per shape: a sum would hide one slow rule behind the fast ones.
    for text in ("a." * 50_000, "a-" * 50_000, "a://" * 25_000, "a_" * 50_000, "token " * 20_000, "-" * 40_000, "--a" * 20_000, "--token x " * 20_000):
        start = time.perf_counter()
        redact_secrets(text)
        assert time.perf_counter() - start < 2, text[:12]


def test_flag_values_are_masked_in_every_form():
    for text, out in (
        ("run --token=made-up x", "run --token=***REDACTED*** x"),
        ("run --api-key 'made up' x", "run --api-key ***REDACTED*** x"),
        ("run --x-access_token \"made up\" x", "run --x-access_token ***REDACTED*** x"),
        ("--token --password=made-up", "--token ***REDACTED***"),
        ("a--b-secret=made-up", "a--b-secret=***REDACTED***"),
        ("the token was fine", "the token was fine"),
    ):
        assert redact_secrets(text) == out
