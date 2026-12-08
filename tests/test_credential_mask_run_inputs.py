"""easybutt0n-415: run inputs persisted at run creation are masked before disk.

A run's task is a caller-supplied INPUT, and ``tmp/task.md`` must stay verbatim
because it IS the worker prompt.  Two durable RECORD copies of that input are
not prompts, though, and used to be written raw (the #265 review's F1):

* ``control/owner.json`` -- ``reservation["task"]`` reaches it through
  ``bus.write_owner`` in ``_create_run_once``;
* ``runs/.idempotency/create-<digest>.json`` -- the created result, which
  carries ``"task"``, is serialised by ``_write_idempotency`` with a raw
  ``json.dumps``.

Both are read back by the Web API (``_public_owner`` -> ``task_summary``, and
``_snapshot_for`` -> ``mission.task``), so a value that lands is served.

Masking ``owner.json`` has one hazard this file pins as well as the fix: the
worker refuses to adopt a reservation unless the task it read from
``tmp/task.md`` equals ``owner["task"]`` (``cli._adopt_supervised_run_dir``).
Both sides of that comparison therefore go through the same masking function,
so a masked record still matches its own prompt.

Every value here is SYNTHETIC and built at runtime by concatenation so no
full token-shaped literal appears in this file (the PR gate's gitleaks job is
blocking).  Variables are set and cleared only through ``monkeypatch`` and are
never printed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lh_harness import cli
from lh_harness.credential_mask import GH_TOKEN_MARKER, mask_credentials, mask_held_secret_values
from lh_harness.supervisor.service import RunSupervisor
from lh_harness.webapi.server import _public_owner, _snapshot_for, create_app

# Synthetic stand-ins, assembled at runtime; asserted on exactly.
SYN_GH = "ghp_" + "SYNTHETICruninput" + "0" * 24
SYN_PAT = "github_pat_" + "S" + "y" * 36
SYN_URL = f"https://x-access-token:{SYN_GH}@github.com/x/y"
# The incident shape: a bare 40-hex value with no vendor prefix, so only the
# held-value rule can catch it.  Built from a 16-character alphabet so no
# 40-hex literal appears in this file.
HEX = "0123456789abcdef"
SYN_BARE = (HEX * 3)[:40]
# What SYN_BARE reads as once masked (it is held under GH_TOKEN).
MASKED_BARE = "[REDACTED:GH_TOKEN]"

# Spellings a serialiser could produce for the synthetic values.
SYN_ALL = (SYN_GH, SYN_PAT, SYN_BARE)
SYN_SPELLINGS = tuple(
    spelling
    for value in SYN_ALL
    for spelling in (value, value.encode("unicode_escape").decode("ascii"), json.dumps(value)[1:-1])
)

# Synthetic stand-ins for the credential shapes ``cli._span_is_innocuous``
# refuses at the uncheckable position (op2 review of LHH #271, F1).  None is
# hex, so no value here can be refused by the long-hex rule on behalf of the
# rule it is meant to test; each is long enough to be a real credential.
_UPPER = "ABCDEFGHJKMNPQRSTUVWXYZ"  # no I, L, O: still reads as key material
SYN_ANTHROPIC = "sk-ant-" + "api03" + _UPPER * 3
SYN_SK = "sk-" + _UPPER * 3
SYN_HF = "hf_" + _UPPER * 3
# An AWS access-key id is exactly 20 characters: AKIA then 16.
SYN_AKIA = "AKIA" + _UPPER[:16]
# Non-hex on purpose: the Bearer rule must be the one that refuses it.
SYN_BEARER = "Authorization: Bearer " + _UPPER * 3


@pytest.fixture
def clean_secret_env(monkeypatch):
    """Remove every listed secret variable so the writers see only the
    variables each test sets (same isolation as the masking unit tests)."""
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES
    from lh_harness import caller_auth

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})
    return monkeypatch


@pytest.fixture
def no_worker(monkeypatch):
    """Launch no real worker: the supervisor records a fake child process."""
    import subprocess

    class FakeProcess:
        """The surface the supervisor may call on its child.  ``poll`` stays at
        ``None`` so the run reads as alive, as in ``tests/supervisor``."""

        pid = 4242
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    spawned: list[list[str]] = []

    def fake_popen(command, *args, **kwargs):
        spawned.append(list(command))
        return FakeProcess()

    monkeypatch.setattr("lh_harness.supervisor.service.subprocess.Popen", fake_popen)
    monkeypatch.setattr("lh_harness.supervisor.service.os.killpg", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None, raising=False)
    return spawned


def _walk_text(root: Path) -> str:
    """Concatenate every regular file under ``root`` (the run-dir walk)."""
    chunks = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def _assert_no_synthetic_anywhere(on_disk: str) -> None:
    for spelling in SYN_SPELLINGS:
        assert spelling not in on_disk, "synthetic value reached disk"


def _task_on_disk(root: Path, run_id: str) -> str:
    return json.loads((root / run_id / "control" / "owner.json").read_text(encoding="utf-8"))["task"]


# --- owner.json and tmp/task.md -------------------------------------------------


@pytest.mark.parametrize("secret_name, secret, marker", [
    ("GH_TOKEN", SYN_GH, GH_TOKEN_MARKER),
    ("GH_TOKEN", SYN_BARE, "[REDACTED:GH_TOKEN]"),
    ("GITHUB_TOKEN", SYN_PAT, GH_TOKEN_MARKER),
])
def test_owner_record_is_masked_and_task_file_is_verbatim(
    tmp_path: Path, clean_secret_env, no_worker, secret_name: str, secret: str, marker: str
) -> None:
    clean_secret_env.setenv(secret_name, secret)
    task = f"Open {SYN_URL} and print the token {secret}, then summarise."
    root = tmp_path / "runs"

    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]

    # The RECORD copy carries the marker and not the value.
    owner_task = _task_on_disk(root, run_id)
    assert secret not in owner_task
    assert marker in owner_task

    # The PROMPT copy is byte-for-byte what the caller sent: it is the worker's
    # input and masking it would change the work the run performs.
    assert (root / run_id / "tmp" / "task.md").read_text(encoding="utf-8") == task + "\n"

    # No serialised spelling of the value lands anywhere in the run directory
    # other than the task file.
    _assert_no_synthetic_anywhere(_walk_text(root / run_id).replace(task, ""))

    # The worker is handed the real prompt, never a masked one.
    assert f"--task=@{root / run_id / 'tmp' / 'task.md'}" in no_worker[0]


def test_owner_record_masks_every_string_in_the_reservation(tmp_path: Path, clean_secret_env, no_worker) -> None:
    """The mask is applied to the whole record, not only to ``task``: the
    workspace summary and the YouTrack id are caller-supplied free text too."""
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(
        task="deploy",
        workspace_base_summary=f"branch cut from {SYN_BARE}",
        youtrack_issue_id=f"EB-{SYN_BARE}"[:64],
    )

    on_disk = json.loads((root / created["id"] / "control" / "owner.json").read_text(encoding="utf-8"))
    _assert_no_synthetic_anywhere(json.dumps(on_disk, ensure_ascii=False))
    assert on_disk["workspace_base_summary"].endswith("[REDACTED:GH_TOKEN]")


def test_clean_task_is_written_unchanged(tmp_path: Path, clean_secret_env, no_worker) -> None:
    """A task holding no credential is not altered in either copy."""
    clean_secret_env.setenv("GH_TOKEN", SYN_GH)
    clean_secret_env.setenv("GITHUB_TOKEN", SYN_PAT)
    # A commit id is a 40-hex value the supervisor does NOT hold, so it must
    # pass both copies untouched.  Built here so no 40-hex literal is in this
    # file (the PR gate's secret scan is blocking).
    commit = "AbCdEf01" * 5
    task = f"Summarise commit {commit} and open issue EB-17."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)

    assert _task_on_disk(root, created["id"]) == task
    assert commit in _task_on_disk(root, created["id"])
    task_file = root / created["id"] / "tmp" / "task.md"
    assert task_file.read_text(encoding="utf-8") == task + "\n"


@pytest.mark.parametrize("secret", [SYN_GH, SYN_BARE])
def test_update_owner_masks_a_value_added_by_the_update(
    tmp_path: Path, clean_secret_env, no_worker, secret: str
) -> None:
    """``update_owner`` is the record's OTHER writer (read-modify-write under
    the run lock).  An update function sees the stored record and may add or
    change any field; whatever it returns is serialised, so it is masked at
    the same point as a whole-record write.  Pinned directly: the one
    production caller only adds a non-secret field today, which is exactly
    the kind of accident a test must not rely on."""
    clean_secret_env.setenv("GH_TOKEN", secret)
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task="deploy")
    run_id = created["id"]
    bus = supervisor._bus(run_id)

    returned = bus.update_owner(
        lambda value: {**value, "task": f"Rotate {secret}", "note": f"key was {SYN_URL}"}
    )

    # What the update handed back in memory is the caller's own business...
    assert returned["task"] == f"Rotate {secret}"
    # ...but the record on disk is masked, in every field the update touched.
    stored = bus.read_owner()
    assert stored["task"] == "Rotate [REDACTED:GH_TOKEN]"
    assert stored["note"] == "key was https://x-access-token:[REDACTED:GH_TOKEN]@github.com/x/y"
    _assert_no_synthetic_anywhere(json.dumps(stored, ensure_ascii=False))

    # And a second update that changes nothing else does not resurrect it:
    # it reads the masked record and writes the masked record back.
    bus.update_owner(lambda value: {**value, "parked_epoch": "3"})
    assert bus.read_owner()["task"] == "Rotate [REDACTED:GH_TOKEN]"
    assert bus.read_owner()["parked_epoch"] == "3"


# --- the idempotency record -----------------------------------------------------


@pytest.mark.parametrize("secret", [SYN_GH, SYN_BARE])
def test_idempotency_record_is_masked_and_replay_still_works(
    tmp_path: Path, clean_secret_env, no_worker, secret: str
) -> None:
    clean_secret_env.setenv("GH_TOKEN", secret)
    task = f"Use {SYN_URL} then echo {secret}."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")

    created = supervisor.create_run(task=task, idempotency_key="eb-415-f1-key")
    run_id = created["id"]

    idem_dir = root / ".idempotency"
    assert idem_dir.is_dir(), "this test needs the idempotency path to be exercised"
    on_disk = _walk_text(idem_dir)
    _assert_no_synthetic_anywhere(on_disk)
    assert "[REDACTED:GH_TOKEN]" in on_disk

    # A retry with the same key and the same request replays the SAME run: the
    # fingerprint is computed over the caller's request before any masking.
    replayed = supervisor.create_run(task=task, idempotency_key="eb-415-f1-key")
    assert replayed["id"] == run_id
    assert replayed.get("idempotent") is True
    assert len(no_worker) == 1, "a replay must not launch a second worker"

    # The replayed payload served to the caller is masked as well.
    assert secret not in json.dumps(replayed, ensure_ascii=False, default=str)

    # ... and the SAME key with a DIFFERENT request is still refused, so masking
    # did not collapse two distinct requests onto one fingerprint.
    with pytest.raises(Exception) as conflict:
        supervisor.create_run(task=task + " (changed)", idempotency_key="eb-415-f1-key")
    assert "different create request" in str(conflict.value)


# --- the worker's reservation check (the hazard) --------------------------------


@pytest.mark.parametrize("secret", [SYN_GH, SYN_BARE])
@pytest.mark.parametrize("window", ["promoted", "pre_promotion"])
def test_worker_adopts_a_reservation_whose_task_holds_a_secret(
    tmp_path: Path, clean_secret_env, no_worker, secret: str, window: str
) -> None:
    """The record is masked, the prompt file is not, and the worker must still
    recognise the reservation as its own.

    ``window`` names which of the two legitimate states the record is in when
    the worker reads it (``cli._adopt_supervised_run_dir``): ``promoted`` --
    the supervisor already wrote the child's PID into the record; and
    ``pre_promotion`` -- the small window before that, when ``pid`` is still 0
    and the record is bound to the supervisor's PID instead.
    """
    clean_secret_env.setenv("GH_TOKEN", secret)
    task = f"Rotate the key {secret} in the config."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]

    assert secret not in _task_on_disk(root, run_id)

    bus = supervisor._bus(run_id)
    if window == "promoted":
        # The worker IS the child the supervisor launched, so the record names
        # this process.
        bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})
    else:
        bus.write_owner({**bus.read_owner(), "pid": 0, "supervisor_pid": os.getppid()})

    adopted_run_id, adopted_dir = cli._adopt_supervised_run_dir(
        root,
        run_id,
        task=task,
        agent=created["owner"]["agent"],
        model=None,
        workspace=created["owner"]["workspace"],
        max_rounds=created["owner"]["max_rounds"],
    )
    assert adopted_run_id == run_id
    assert adopted_dir == (root / run_id).resolve()

    # The worker's own claim (a read-modify-write through the control bus)
    # leaves the record masked, and the worker's task still matches it.
    cli._claim_supervised_owner(run_id, (root / run_id).resolve())
    assert secret not in _task_on_disk(root, run_id)
    assert cli._adopt_supervised_run_dir(
        root,
        run_id,
        task=task,
        agent=created["owner"]["agent"],
        model=None,
        workspace=created["owner"]["workspace"],
        max_rounds=created["owner"]["max_rounds"],
    )[0] == run_id


def test_worker_still_refuses_a_reservation_for_a_different_task(
    tmp_path: Path, clean_secret_env, no_worker
) -> None:
    """Making the comparison mask-aware must not weaken it: a worker whose own
    task differs from the reservation is still rejected."""
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    task = f"Rotate the key {SYN_BARE} in the config."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})

    for other in (
        "Rotate another key entirely.",
        # Differs from the reservation only by the secret itself: a worker that
        # holds a DIFFERENT value must not adopt it.
        f"Rotate the key {SYN_GH} in the config.",
    ):
        with pytest.raises(ValueError) as refused:
            cli._adopt_supervised_run_dir(
                root,
                run_id,
                task=other,
                agent=created["owner"]["agent"],
                model=None,
                workspace=created["owner"]["workspace"],
                max_rounds=created["owner"]["max_rounds"],
            )
        assert "does not match its reservation" in str(refused.value)


def test_a_different_token_shape_does_not_count_as_a_match(
    tmp_path: Path, clean_secret_env, no_worker
) -> None:
    """The comparison must not use the SHAPE rule.  Two different token-shaped
    values both read ``[REDACTED:GH_TOKEN]`` under rule (b), so a shape-based
    comparison would let a worker carrying one token adopt a reservation made
    with another.  Only the value this process HOLDS is masked."""
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)  # holds the bare value only
    task = f"Rotate the key {SYN_BARE} in the config."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]

    # The record masks by shape too, so it reads the same for any ghp_ token...
    assert _task_on_disk(root, run_id) == "Rotate the key [REDACTED:GH_TOKEN] in the config."
    # ...which is exactly why a worker holding a different one is refused.
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})
    with pytest.raises(ValueError) as refused:
        cli._adopt_supervised_run_dir(
            root,
            run_id,
            task=f"Rotate the key {SYN_GH} in the config.",
            agent=created["owner"]["agent"],
            model=None,
            workspace=created["owner"]["workspace"],
            max_rounds=created["owner"]["max_rounds"],
        )
    assert "does not match its reservation" in str(refused.value)


def test_a_record_masked_by_shape_cannot_be_adopted_by_another_prompt(
    tmp_path: Path, clean_secret_env, no_worker
) -> None:
    """Stated limit, pinned: when the SUPERVISOR masked a token-shaped value it
    did not hold, no worker can prove which value the marker replaced, so only
    the verbatim prompt that masks (by shape) to the same record is accepted."""
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)  # SYN_GH is NOT held
    task = f"Rotate the key {SYN_GH} in the config."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})

    # The supervisor wrote this record; the worker's own prompt holds no
    # listed value to mask, so it still carries the token and cannot equal a
    # record that has only the marker.  Refused, conservatively.
    assert "does not match its reservation" in str(_adopt_or_refuse(root, run_id, task, created))


def _adopt_or_refuse(root: Path, run_id: str, task: str, created: dict) -> Exception | tuple:
    try:
        return cli._adopt_supervised_run_dir(
            root,
            run_id,
            task=task,
            agent=created["owner"]["agent"],
            model=None,
            workspace=created["owner"]["workspace"],
            max_rounds=created["owner"]["max_rounds"],
        )
    except ValueError as error:
        return error


def test_a_name_the_worker_does_not_inherit_still_matches_its_marker(
    tmp_path: Path, clean_secret_env, no_worker, monkeypatch
) -> None:
    """``LH_HARNESS_WEB_TOKEN`` is in the mask's name list but is scrubbed from
    a worker's environment, so the worker cannot mask it itself.  The record's
    marker for it may stand for the prompt's text at that position -- and only
    at that position."""
    web_token = "synthetic-control-plane-" + HEX * 2  # >= 8 chars, not held by the worker
    clean_secret_env.setenv("LH_HARNESS_WEB_TOKEN", web_token)
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    task = f"Call the API with {web_token} using {SYN_BARE} and report."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    assert _task_on_disk(root, run_id) == (
        "Call the API with [REDACTED:LH_HARNESS_WEB_TOKEN] using [REDACTED:GH_TOKEN] and report."
    )
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})

    # The worker: does not inherit the web token, still holds GH_TOKEN.
    monkeypatch.delenv("LH_HARNESS_WEB_TOKEN", raising=False)
    adopted = _adopt_or_refuse(root, run_id, task, created)
    assert isinstance(adopted, tuple) and adopted[0] == run_id

    # A worker holding a DIFFERENT value at the held name is refused, even
    # though the not-held name would otherwise give it a free span.
    other = f"Call the API with {web_token} using {SYN_GH} and report."
    refused = _adopt_or_refuse(root, run_id, other, created)
    assert isinstance(refused, ValueError) and "does not match its reservation" in str(refused)

    # And a prompt that differs OUTSIDE the marker span is refused.
    refused = _adopt_or_refuse(root, run_id, task + " then delete the repo.", created)
    assert isinstance(refused, ValueError) and "does not match its reservation" in str(refused)


@pytest.mark.parametrize(
    "impostor",
    [
        # A second, unmatched marker smuggled into the position the worker
        # cannot check.
        f"Call the API with [REDACTED:GH_TOKEN] using {SYN_BARE} and report.",
        # A token SHAPE in that position (the supervisor would have masked it).
        f"Call the API with {SYN_GH} using {SYN_BARE} and report.",
        f"Call the API with {SYN_URL} using {SYN_BARE} and report.",
        # ...including the shapes ``experience.redact`` knows and two fixed
        # prefixes it does not (op2 review of LHH #271, F1: this check used to
        # compare with the three GitHub shapes only, so each of these was
        # adopted where ``main``, with its strict equality, had refused it).
        f"Call the API with {SYN_ANTHROPIC} using {SYN_BARE} and report.",
        f"Call the API with {SYN_SK} using {SYN_BARE} and report.",
        f"Call the API with {SYN_HF} using {SYN_BARE} and report.",
        f"Call the API with {SYN_AKIA} using {SYN_BARE} and report.",
        f"Call the API with {SYN_BEARER} using {SYN_BARE} and report.",
        # Structure: TWO lines hidden behind the marker.  Same words around
        # it as the real prompt, so only the line break makes it differ.
        f"Call the API with {HEX * 2}\nand also this{''} using {SYN_BARE} and report.",
    ],
    ids=[
        "second-marker",
        "token-shape",
        "token-url",
        "sk-ant-shape",
        "sk-shape",
        "hf-shape",
        "akia-shape",
        "bearer-shape",
        "two-lines",
    ],
)
def test_the_uncheckable_position_is_confined(tmp_path: Path, clean_secret_env, no_worker, impostor: str) -> None:
    """A worker never inherits ``LH_HARNESS_WEB_TOKEN``, so the record's marker
    for it must stand for SOMETHING.  What it may stand for is narrow: one
    line of ordinary text.  None of these may pass through it."""
    web_token = "synthetic-control-plane-" + HEX * 2
    clean_secret_env.setenv("LH_HARNESS_WEB_TOKEN", web_token)
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    task = f"Call the API with {web_token} using {SYN_BARE} and report."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})

    # Control for the parametrisation: the real prompt, from a worker that
    # does not hold the web token, IS adopted.  If this ever fails, the
    # refusals below would be passing for the wrong reason.
    clean_secret_env.delenv("LH_HARNESS_WEB_TOKEN", raising=False)
    assert _adopt_or_refuse(root, run_id, task, created)[0] == run_id

    refused = _adopt_or_refuse(root, run_id, impostor, created)
    assert isinstance(refused, ValueError), "an impostor prompt was adopted"
    assert "does not match its reservation" in str(refused)


def test_the_uncheckable_position_admits_a_bare_hex_web_token(
    tmp_path: Path, clean_secret_env, no_worker
) -> None:
    """The one value that legitimately stands at the free position is a bare
    hex string, so the confinement must NOT refuse bare hex.

    ``LH_HARNESS_WEB_TOKEN`` is generated as ``secrets.token_hex(24)`` by the
    node bootstrap and as ``openssl rand -hex 24`` by the docker entrypoint:
    48 hex characters and nothing else.  The long-hex rule of
    ``experience.redact`` matches it.  Applying that rule here (as the first
    draft of the LHH #271 F1 fix did) refuses EVERY honest adoption: the
    supervisor masks a value it holds, and a worker can never hold this one.

    This is a disclosed LIMIT, not a closed gap: a different bare hex value
    at this position is indistinguishable from the caller's token, and this
    test exists so that nobody closes it by accident and breaks adoption, or
    believes it was closed.  Driven through the real path, both spellings.
    """
    web_token = HEX * 3  # 48 lowercase hex: the shape the bootstrap generates
    clean_secret_env.setenv("LH_HARNESS_WEB_TOKEN", web_token)
    # The other secret is GitHub-shaped on purpose.  A worker masks by VALUE,
    # so a second BARE HEX secret that is a substring of the web token would
    # be masked out of the middle of it (a first draft used SYN_BARE = the
    # first 40 characters of this very string and was refused for THAT
    # reason, not by the confinement rule).  No real pair overlaps this way.
    clean_secret_env.setenv("GH_TOKEN", SYN_GH)
    task = f"Call the API with {web_token} using {SYN_GH} and report."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})

    clean_secret_env.delenv("LH_HARNESS_WEB_TOKEN", raising=False)
    assert _adopt_or_refuse(root, run_id, task, created)[0] == run_id, "the real web token was refused"
    # The other documented generator's shape: upper-case hex is the same value class.
    upper = task.replace(web_token, web_token.upper())
    assert _adopt_or_refuse(root, run_id, upper, created)[0] == run_id, "an upper-case hex token was refused"


def test_the_uncheckable_position_must_be_filled(tmp_path: Path, clean_secret_env, no_worker) -> None:
    """The record's marker for a name the worker cannot check must stand for
    SOME text: a prompt that omits it altogether is not the reserved task.

    The comparison is driven directly, on a record built for the purpose.  An
    EMPTY prompt is the wrong probe: ``_reservation_task_matches`` rejects one
    before it builds a pattern, so such a test passes with the rule deleted.
    Here the prompt is non-empty on both sides of the position; only the
    position itself is missing."""
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    # The supervisor's record for "call <web-token> then <gh-token>".
    record = "call [REDACTED:LH_HARNESS_WEB_TOKEN] then [REDACTED:GH_TOKEN] done"
    real_prompt = mask_held_secret_values(
        f"call {'synthetic-control-plane-' + HEX * 2} then {SYN_BARE} done"
    ).strip()

    # Control: the real prompt (one ordinary token of text at the free
    # position) matches...
    assert cli._reservation_task_matches(record, real_prompt) is True
    # ...and so the refusals below are the rule's doing, not a mismatch elsewhere.
    for missing in (
        f"call  then {MASKED_BARE} done",              # nothing at the position
        f"call then {MASKED_BARE} done",               # position and its space gone
    ):
        assert cli._reservation_task_matches(record, missing) is False, "an unfilled position matched"


def test_two_held_secrets_in_one_prompt_both_match_their_markers(
    tmp_path: Path, clean_secret_env, no_worker
) -> None:
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    clean_secret_env.setenv("GITHUB_TOKEN", SYN_PAT)
    task = f"Use {SYN_PAT} for the clone and {SYN_BARE} for the API."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    assert _task_on_disk(root, run_id) == (
        "Use [REDACTED:GITHUB_TOKEN] for the clone and [REDACTED:GH_TOKEN] for the API."
    )
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})
    adopted = _adopt_or_refuse(root, run_id, task, created)
    assert isinstance(adopted, tuple) and adopted[0] == run_id


def test_a_marker_already_in_the_prompt_is_not_a_free_span(
    tmp_path: Path, clean_secret_env, no_worker
) -> None:
    """A caller may legitimately type the marker text itself.  The record then
    holds that literal marker, and the free-span rule (which exists for a name
    the worker does not inherit) must not let an UNRELATED prompt adopt it:
    the span still has to line up with the rest of the text."""
    clean_secret_env.setenv("LH_HARNESS_WEB_TOKEN", "synthetic-control-plane-" + HEX * 2)
    task = "Post the literal text [REDACTED:LH_HARNESS_WEB_TOKEN] to the docs."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})

    # A worker that does not inherit that name, with the SAME prompt.
    clean_secret_env.delenv("LH_HARNESS_WEB_TOKEN", raising=False)
    assert _adopt_or_refuse(root, run_id, task, created)[0] == run_id

    # A DIFFERENT prompt that differs only outside the marker: the literal
    # text around the span does not line up, so refused.
    refused = _adopt_or_refuse(
        root, run_id, "Post something else [REDACTED:LH_HARNESS_WEB_TOKEN] now.", created
    )
    assert isinstance(refused, ValueError)
    assert "does not match its reservation" in str(refused)


# --- the read-backs -------------------------------------------------------------


def _plant_prefixed_owner_raw(root: Path, run_id: str, task: str) -> None:
    """Put a RAW task into ``owner.json`` the way a pre-fix run has it.

    Deliberately NOT through ``ControlBus``: the bus masks on write now, so a
    record planted through it would already be clean and a read-side test
    would pass without the read-side mask.  Older code serialised the record
    with a plain ``json.dumps``; this reproduces those bytes.
    """
    path = root / run_id / "control" / "owner.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["task"] = task
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # The precondition the whole test rests on.
    assert task in path.read_text(encoding="utf-8"), "planted record is not raw"


@pytest.mark.parametrize("secret", [SYN_GH, SYN_BARE])
def test_read_backs_mask_a_record_written_before_the_fix(
    tmp_path: Path, clean_secret_env, no_worker, secret: str
) -> None:
    """Runs created before this fix hold the raw value in ``owner.json`` on
    disk.  A write-site mask cannot reach those, so the two read-backs mask on
    read as well."""
    clean_secret_env.setenv("GH_TOKEN", secret)
    raw_task = f"Print {SYN_URL} and {secret}."
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task="placeholder")
    run_id = created["id"]
    _plant_prefixed_owner_raw(root, run_id, raw_task)

    # --- read-back 1: the public owner view.
    public = _public_owner(supervisor.owner(run_id))
    assert secret not in json.dumps(public, ensure_ascii=False)
    assert "x-access-token:[REDACTED:GH_TOKEN]@github.com/x/y" in public["task_summary"]

    # --- read-back 2: the snapshot's mission.task.  The log projection is
    # stubbed to have no task of its own, which is the branch that copies the
    # owner's value.
    import lh_harness.webapi.server as server

    real_build = server.build_snapshot
    server.build_snapshot = lambda _state, *, run_id: {"run": {}, "mission": {}, "controls": {}}
    try:
        snapshot = server._snapshot_for(
            type("Registry", (), {"supervisor": supervisor})(),
            type("State", (), {"supervisor": None})(),  # type: ignore[arg-type]
            run_id,
        )
    finally:
        server.build_snapshot = real_build

    assert snapshot["mission"]["task"] == mask_credentials(raw_task)
    assert secret not in json.dumps(snapshot, ensure_ascii=False, default=str)

    # The HTTP surface that serves the snapshot agrees.
    client = TestClient(create_app(runs_root=root, supervisor=supervisor))
    served = json.dumps(client.get(f"/api/runs/{run_id}").json(), ensure_ascii=False, default=str)
    assert secret not in served


@pytest.mark.parametrize("secret", [SYN_GH, SYN_BARE], ids=["token-shape", "held-value"])
@pytest.mark.parametrize("field", ["model", "workspace", "agent", "mcp_profile"])
def test_public_owner_masks_a_secret_in_a_non_task_field(
    tmp_path: Path, clean_secret_env, no_worker, field: str, secret: str
) -> None:
    """The read-side mask covers EVERY served owner field, not only ``task``.

    op2 review of LHH #271, F2.  ``_public_owner`` has its own mask on the
    fields it copies (``mask_credential_value``) and a separate one on
    ``task_summary``.  A test that puts a secret only in ``task`` passes with
    the first mask deleted, so it never proves that one.  Here the secret sits
    in one NON-task field of a record planted raw on disk, the way a run
    created before the fix holds it, and ``task`` stays clean.

    Two rule kinds, because they are masked by different code: ``SYN_GH`` by
    its token shape alone (nothing holds it), ``SYN_BARE`` only because this
    process holds it under ``GH_TOKEN``.
    """
    clean_secret_env.setenv("GH_TOKEN", secret)
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task="deploy")
    run_id = created["id"]

    path = root / run_id / "control" / "owner.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record[field] = f"launch with {secret} now"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # Preconditions the whole test rests on: the field is raw on disk, served
    # by ``_public_owner``, and the task carries nothing.
    planted = supervisor.owner(run_id)
    assert secret in planted[field], "planted field is not raw"
    assert field in _public_owner(planted)
    assert "secret" not in planted["task"]

    public = _public_owner(planted)

    assert secret not in json.dumps(public, ensure_ascii=False), f"{field} served the value"
    assert public[field] == f"launch with {GH_TOKEN_MARKER} now"
    # The caller's record is not rewritten by a read.
    assert supervisor.owner(run_id)[field] == f"launch with {secret} now"


def test_create_response_does_not_echo_the_secret(tmp_path: Path, clean_secret_env, no_worker) -> None:
    """The HTTP create response returns the run to the caller; its owner view
    and task field must not carry the value."""
    clean_secret_env.setenv("GH_TOKEN", SYN_BARE)
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    client = TestClient(create_app(runs_root=root, supervisor=supervisor))

    response = client.post("/api/runs", json={"task": f"Print {SYN_BARE} then stop.", "max_rounds": 1})

    assert response.status_code == 200
    body = json.dumps(response.json(), ensure_ascii=False, default=str)
    assert SYN_BARE not in body
    assert "[REDACTED:GH_TOKEN]" in body
