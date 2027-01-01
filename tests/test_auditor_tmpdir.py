"""The auditor's child sees the run's scratch as its temp dir (easybutt0n-579, condition 4).

At the base ``_AuditorEnvWrapper.exec`` builds the auditor's environment
with no ``source``, so it reads the SERVICE's ``os.environ``: the auditor
child runs with the service's TMPDIR, and whatever it makes by ``mktemp``
lands outside the run's scratch folder, where no rule ever reclaims it.
The worker already gets ``TMPDIR``/``TMP``/``TEMP`` = the run's scratch
(``service.py``, the per-run env), so the wrapper passes its own
environment as the source: the auditor lands in the same folder the
scratch rule owns.

Synchronous, pytest + stdlib.  No subprocess is started.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from lh_harness.adapters import claude_code as cc
from lh_harness.auditor_env import _AUDITOR_BASE_ENV, build_auditor_subprocess_env

# The supervisor creates the run's scratch (mode 0700) before the run starts;
# tempfile only uses a WRITABLE TMPDIR, so the test's folder must exist.
SCRATCH = "/srv/work/scratch/run_abc123"


class _Env:
    """The smallest Environment the wrapper accepts: exec with child_env."""

    staging_dir = SCRATCH

    async def exec(self, command: str, timeout: int = 30, tee_path=None, child_env=None):
        self.seen = dict(child_env or {})


def test_the_builder_carries_tmp_tmp_and_temp_from_the_source() -> None:
    assert {"TMPDIR", "TMP", "TEMP"} <= set(_AUDITOR_BASE_ENV), "all three spellings must be carried, as the worker gets them"
    env = build_auditor_subprocess_env(source={"TMPDIR": SCRATCH, "TMP": SCRATCH, "TEMP": SCRATCH}, episode_id="e")
    assert (env["TMPDIR"], env["TMP"], env["TEMP"]) == (SCRATCH,) * 3


def test_the_wrapper_passes_its_own_environment_as_the_source(monkeypatch, tmp_path) -> None:
    scratch = tmp_path / "scratch" / "run_abc123"
    scratch.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setenv("TMP", str(scratch))
    monkeypatch.setenv("TEMP", str(scratch))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    env = _Env()
    wrapper = cc._AuditorEnvWrapper(env, episode_id="e")  # type: ignore[arg-type]
    asyncio.run(wrapper.exec("true"))
    child = env.seen
    assert (child.get("TMPDIR"), child.get("TMP"), child.get("TEMP")) == (str(scratch),) * 3
    # WHERE gh's config folder is made is decided by tempfile from the child's
    # TMPDIR: in production that is the run's scratch.  Under this suite an
    # autouse conftest fixture redirects that one mkdtemp into tmp_path on
    # purpose (easybutt0n-17), so the location is asserted through the real
    # tempfile, not through the auditor builder (test below).


def test_the_wrapper_does_not_leak_a_service_credential_through_the_source(monkeypatch) -> None:
    monkeypatch.setenv("TMPDIR", SCRATCH)
    monkeypatch.setenv("GH_TOKEN", "FAKE-service-token-that-must-not-reach-the-auditor")
    monkeypatch.setenv("GITHUB_TOKEN", "FAKE-service-token-that-must-not-reach-the-auditor")
    env = _Env()
    wrapper = cc._AuditorEnvWrapper(env, episode_id="e")  # type: ignore[arg-type]
    asyncio.run(wrapper.exec("true"))
    assert "GH_TOKEN" not in env.seen and "GITHUB_TOKEN" not in env.seen


def test_tempfile_follows_the_child_tmpdir_when_the_folder_exists(monkeypatch, tmp_path) -> None:
    """The mechanism the fix relies on, through the real tempfile.

    A WRITABLE TMPDIR is used first; a TMPDIR that does not exist is skipped
    (measured: tempfile then answers /tmp).  The supervisor creates the run's
    scratch, mode 0700, before the run starts, so on a node it exists.
    """
    import tempfile

    scratch = tmp_path / "scratch" / "run_abc123"
    scratch.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", None)  # cached once per process; a worker is a fresh process
    assert Path(tempfile.mkdtemp(prefix="lh-auditor-gh-config-")).is_relative_to(scratch)
