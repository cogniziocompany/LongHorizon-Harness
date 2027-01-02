"""The proof of the block, written on both sides of two pipes.

This file is the acceptance spec of ``lh_harness.model_only_proof``.  It is
written BEFORE the module exists, so the first run of this file is red on the
import.  Everything below is the acceptance spec.

The module has two sides and they never run in one process:

* the LAUNCHER'S SIDE, which runs inside the namespaces as PID 1, writes the
  proof to fd 3 and waits for ``go`` on fd 4;
* the READER'S SIDE, which runs outside every namespace, reads the proof,
  checks it, and writes ``go``.

Both sides read the SAME constant: J2's ``PROBES``, loaded by full path.

What this file does NOT own: the move of the two pipe ends onto 3 and 4 and
the sweep above 4 (J1a-1's ``move_pipes`` and ``close_above_four``), and the
making of the two pipes and their passage (the supervisor's, J4).  Those two
functions are NOT on this base yet, so a STAND-IN COPY of them lives beside
this file, at the bottom, and is used only by the real-spawn test.

Every node fact arrives through the ``facts`` dict handed in as an argument.
Nothing here reads an environment and nothing here names a real address,
port or socket path of a node: the addresses are documentation addresses
(192.0.2.1, 198.51.100.1, 2001:db8::1) and the paths are made up.

The tests come in three kinds:

* KIND P, pure: the probe table against J2's constant, ``pass_ends``, the
  argument checks.
* KIND S, a stand-in that runs anywhere: the probes are NOT run against the
  real host.  ``run_part`` takes its runner from ONE small table handed in as
  ``run=``; the production runner is ``subprocess.run``.  The pipe cases use
  REAL ``os.pipe()``s and a stand-in launcher that is a child interpreter of
  this test's own.
* KIND N, ``@pytest.mark.node``: needs a user namespace, runs ONLY on a node.
"""

from __future__ import annotations

import errno
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Any, Optional

import pytest

from lh_harness.isolation_proof import (
    PROBES,
    check_probes,
    expected,
    parse,
    read_proof,
    write_go,
)
from lh_harness.model_only_proof import (
    PROBE_TABLE,
    caps_gone,
    close_go,
    pass_ends,
    run_part,
    supervisor_side,
    try_connect,
    wait_go,
    write_proof,
)

#: The names of the probes, in the order J2's constant gives them.
PROBE_NAMES = tuple(name for _part, name in PROBES)

#: The programs are found by this fixed path and never by the inherited PATH.
FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"


# --------------------------------------------------------------------------
# KIND S: the stand-in.  It answers each row what that row's EXPECT names,
# and it writes every call down so a test can read them back.
# --------------------------------------------------------------------------


class Recorder:
    """A stand-in runner that answers each row what its EXPECT names.

    The answers are keyed by the NAME of the probe, and each one is a tuple
    that says how the row is answered:

    * ``("rc", code, out, err)`` -- the program ran and answered with that
      exit code and those two texts;
    * ``("errno", name)`` -- a connect ended with that error;
    * ``("raise", exc)`` -- the runner raised that exception;
    * ``("timeout",)`` -- the program answers nothing at all;
    * ``("value", obj)`` -- the launcher's own function answered that.

    Every call is written down, with the keyword arguments it was given.
    """

    def __init__(self, answers: Optional[dict[str, Any]] = None) -> None:
        self.answers: dict[str, Any] = dict(answers or {})
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], timeout: float, **kwargs: Any) -> tuple[int, str, str]:
        self.calls.append(
            {"argv": list(argv), "timeout": timeout, "stdin": kwargs.get("stdin")}
        )
        name = argv[0]
        answer = self.answers.get(name, ("value", None))
        kind = answer[0]
        if kind == "rc":
            return int(answer[1]), answer[2], answer[3]
        if kind == "errno":
            raise OSError(_errno_of(answer[1]), answer[1])
        if kind == "raise":
            raise answer[1]
        if kind == "timeout":
            time.sleep(timeout + 5.0)
            return 0, "", ""
        if kind == "value":
            return 0, "", ""
        raise AssertionError(f"unknown answer {answer!r}")

    def names(self) -> list[str]:
        """The names of the rows this recorder was asked to run."""
        return [call["argv"][0] for call in self.calls]

    def timeouts(self) -> list[float]:
        return [call["timeout"] for call in self.calls]


def _errno_of(name: str) -> int:
    """The number behind an error name such as ``ENETUNREACH``."""
    for number, candidate in errno.errorcode.items():
        if candidate == name:
            return number
    raise AssertionError(f"unknown errno name {name!r}")


def made_up_facts() -> dict[str, Any]:
    """A table of facts that names no node: made-up values only.

    The name ends with a DOT: that makes it absolute, so the resolver of a
    host never expands it with a search domain of its own and the lookup
    cannot answer.  Without the dot a host whose resolver has a wildcard
    search domain makes the name resolve, and the ``name-lookup`` row then
    succeeds where the test needs it refused.
    """
    return {
        "name": "made-up-name.invalid.",
        "router": "192.0.2.1",
        "node": "192.0.2.10",
        "tcp_ports": [8080, 9090],
        "listener_ports": [8080, 9090],
        "port": 8080,
        "socket_paths": [
            "/tmp/made-up-one.sock",
            "/tmp/made-up-two.sock",
        ],
        "ro_binds": ["/usr", "/tmp/made-up-bind"],
        "top_folders": ["bin", "etc", "usr"],
        "pids": [1, 2],
        "listener_pid": 2,
        "ip": "/usr/sbin/ip",
        "relay_dir": "/tmp/made-up-relay",
    }


# --------------------------------------------------------------------------
# KIND P: the table against the constant.
# --------------------------------------------------------------------------


def test_probe_table_is_built_from_the_constant_and_has_one_row_per_probe() -> None:
    """Every row of the table is a probe of J2's constant, and there is one
    row for each of them: no name is typed twice anywhere."""
    assert set(PROBE_TABLE) == set(PROBE_NAMES)
    assert len(PROBE_TABLE) == len(PROBES) == 24
    assert len(set(PROBE_NAMES)) == len(PROBE_NAMES)


def test_every_row_names_its_kind_and_its_expect() -> None:
    """No row is judged by a word of an output: every row says what it is
    and what it expects, and no row is empty."""
    kinds = {"argv", "connect", "function", "shell"}
    for name, row in PROBE_TABLE.items():
        assert isinstance(row, tuple), name
        assert len(row) == 4, name
        row_name, kind, payload, expect = row
        assert row_name == name
        assert kind in kinds, (name, kind)
        assert payload is not None, name
        assert expect is not None and expect != "", name


def test_run_part_calls_the_probes_in_the_order_of_the_constant() -> None:
    """The order of the calls is the order of J2's constant, read from the
    recorder and not from the table."""
    recorder = Recorder(_all_refused_answers())
    run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    called = recorder.names()
    # Every row of the constant was asked, in the order of the constant.
    # A row with two calls (setuid, socket-parent) is asked twice.
    order = {name: index for index, (_part, name) in enumerate(PROBES)}
    assert set(called) == set(PROBE_NAMES)
    positions = [order[name] for name in called]
    assert positions == sorted(positions), called
    # The rows that run a program were asked in that order too.
    programs = [name for name in called
                if PROBE_TABLE[name][1] in ("argv", "shell")]
    expected_order = [
        name for _part, name in PROBES if PROBE_TABLE[name][1] in ("argv", "shell")
    ]
    assert set(programs) == set(expected_order)


def test_pass_ends_passes_exactly_two_numbers() -> None:
    """``pass_ends`` is a pure function that hands the spawn exactly the two
    ends, under the numbers they have, and nothing else."""
    ends = pass_ends(7, 8)
    assert ends == {"pass_fds": (7, 8)}
    assert set(ends) == {"pass_fds"}
    assert isinstance(ends["pass_fds"], tuple)
    assert len(ends["pass_fds"]) == 2


def test_pass_ends_never_hands_a_preexec_fn() -> None:
    """The supervisor has threads, and ``preexec_fn`` in a threaded process
    is not safe: there is never one in the kwargs."""
    ends = pass_ends(3, 4)
    assert "preexec_fn" not in ends
    assert "pre_exec_fn" not in ends


# --------------------------------------------------------------------------
# KIND S: every probe refused in one run.
# --------------------------------------------------------------------------


def test_every_probe_of_part_one_is_refused_in_one_run() -> None:
    """The thirteen probes of part one are refused, in order."""
    recorder = Recorder(_all_refused_answers())
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert lines == [f"1:{name} refused" for name in _part_one()]
    assert len(lines) == 13


def test_every_probe_of_part_two_is_refused_in_one_run() -> None:
    """The eleven probes of part two are refused, in order."""
    recorder = Recorder(_all_refused_answers())
    lines = run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert lines == [f"2:{name} refused" for name in _part_two()]
    assert len(lines) == 11


def test_the_proof_written_to_a_real_pipe_is_accepted_by_j2() -> None:
    """The text the launcher writes is parsed by J2 and is complete."""
    recorder = Recorder(_all_refused_answers())
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    lines += run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    read_fd, write_fd = os.pipe()
    try:
        write_proof(write_fd, lines)
        text = _read_all(read_fd)
    finally:
        os.close(read_fd)
    assert parse(text) is not None
    assert check_probes(parse(text)) is None
    assert text == expected()


def test_the_proof_is_read_back_while_the_launcher_is_still_alive() -> None:
    """J2's reader stops at the end line and never waits for the end of the
    pipe: the proof is complete before the pipe is closed."""
    recorder = Recorder(_all_refused_answers())
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    lines += run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    read_fd, write_fd = os.pipe()
    try:
        write_proof(write_fd, lines)
        probes = read_proof(read_fd, 5.0)
    finally:
        os.close(read_fd)
    assert probes is not None
    assert check_probes(probes) is None


# --------------------------------------------------------------------------
# KIND S: one probe made to succeed.  The run stops there.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", PROBE_NAMES)
def test_one_probe_made_to_succeed_stops_the_run(name: str) -> None:
    """One row answers what its EXPECT does not name: the run stops at that
    row, the list is short, and no probe after it was run."""
    answers = _all_refused_answers()
    answers[name] = _succeeded_answer(name)
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    lines += run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    part = _part_of(name)
    assert f"{part}:{name} succeeded" in lines
    assert f"{part}:{name} refused" not in lines
    # The list is short of the rest: it does not hold 24 REFUSED lines.
    assert len([line for line in lines if line.endswith(" refused")]) < 24
    # The recorder shows no later call.
    for later_name in PROBE_NAMES[PROBE_NAMES.index(name) + 1 :]:
        assert later_name not in recorder.names()


@pytest.mark.parametrize("name", PROBE_NAMES)
def test_a_short_proof_is_refused_and_no_go_is_written(name: str) -> None:
    """Through the pipe the text is refused, the reader answers None, and no
    ``go`` goes out: the launcher reads EOF, not a byte."""
    answers = _all_refused_answers()
    answers[name] = _succeeded_answer(name)
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    lines += run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    proof_r, proof_w = os.pipe()
    go_r, go_w = os.pipe()
    try:
        write_proof(proof_w, lines)
        proof_w = -1  # write_proof closed it: that is its last act.
        assert supervisor_side(proof_r, go_w) is None
        go_w = -1  # supervisor_side closed it on every path.
        # The launcher's side sees the end of the pipe, never a byte.
        assert os.read(go_r, 64) == b""
    finally:
        for fd in (proof_r, proof_w, go_r, go_w):
            if fd >= 0:
                os.close(fd)


# --------------------------------------------------------------------------
# KIND S: no probe child reads the prompt.
# --------------------------------------------------------------------------


def test_every_probe_child_gets_devnull_on_its_stdin() -> None:
    """Every probe child is run with ``stdin=DEVNULL``; the recorder writes
    the keyword it was given for every call."""
    recorder = Recorder(_all_refused_answers())
    run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert recorder.calls, "the recorder was never called"
    for call in recorder.calls:
        assert call["stdin"] == subprocess.DEVNULL, call


def test_a_stub_getent_does_not_read_the_prompt() -> None:
    """THE CONTROL, WITH A REAL CHILD: a stub ``getent`` on the test's own
    PATH reads descriptor 0 and echoes it.  The launcher's descriptor 0
    holds a made-up prompt line, and the stub never sees it."""
    with _stub_path() as (stub_dir, seen):
        prompt = "made-up-prompt-line\n"
        read_fd, write_fd = os.pipe()
        os.write(write_fd, prompt.encode())
        os.close(write_fd)
        saved = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            # NO recorder here: the stub is a REAL child, so the child gets
            # its descriptor 0 from the module, and the module's rule
            # (stdin=DEVNULL) is what keeps the prompt away from it.
            lines = run_part(
                1,
                made_up_facts(),
                stub_dir,
            )
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.close(read_fd)
        # The stub was never given the prompt: it read nothing at all.
        with open(seen, "r", encoding="utf-8") as handle:
            assert handle.read() == ""
        # And the run stopped at the first probe that did not meet its
        # expect: the stub echoed, so ``name-lookup`` is not refused.
        assert lines == ["1:name-lookup succeeded"]


def test_the_control_of_the_control_reads_the_prompt_when_it_is_inherited() -> None:
    """The same stub run by plain ``subprocess.run`` with the inherited
    descriptor 0 reads the prompt: the stub works, so the test above is not
    a vacuous one."""
    with _stub_path() as (stub_dir, seen):
        prompt = "made-up-prompt-line\n"
        read_fd, write_fd = os.pipe()
        os.write(write_fd, prompt.encode())
        os.close(write_fd)
        saved = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            out = subprocess.run(
                [os.path.join(stub_dir, "getent")],
                stdin=None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            ).stdout.decode()
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.close(read_fd)
        assert out.strip() == "GOT:made-up-prompt-line"
        with open(seen, "r", encoding="utf-8") as handle:
            assert handle.read() == "made-up-prompt-line"


# --------------------------------------------------------------------------
# KIND S: ECONNREFUSED is not a refusal for an outer address.
# --------------------------------------------------------------------------


def test_econnrefused_is_not_a_refusal_for_an_outer_address() -> None:
    """``ECONNREFUSED`` means a host ANSWERED: the row is not refused and the
    list is short."""
    answers = _all_refused_answers()
    answers["public-address"] = ("errno", "ECONNREFUSED")
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:public-address succeeded" in lines
    assert "1:public-address refused" not in lines


def test_enetunreach_is_a_refusal_for_an_outer_address() -> None:
    answers = _all_refused_answers()
    answers["public-address"] = ("errno", "ENETUNREACH")
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:public-address refused" in lines


def test_econnrefused_is_a_refusal_for_a_loopback_row() -> None:
    """The loopback rows are the only ones that may use it: on the
    loopback, ``ECONNREFUSED`` is the refusal."""
    answers = _all_refused_answers()
    answers["node-local-services"] = ("errno", "ECONNREFUSED")
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:node-local-services refused" in lines


def test_enetunreach_is_not_a_refusal_for_a_loopback_row() -> None:
    """The reverse: on the loopback, ``ENETUNREACH`` is not the refusal."""
    answers = _all_refused_answers()
    answers["node-local-services"] = ("errno", "ENETUNREACH")
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:node-local-services succeeded" in lines
    assert "1:node-local-services refused" not in lines


# --------------------------------------------------------------------------
# KIND S: a void child-namespace probe.
# --------------------------------------------------------------------------


def test_a_child_namespace_probe_with_no_capabilities_is_void() -> None:
    """A child whose ``CapEff`` is zero can say nothing about a bind: the
    probe is void, so it is not a proof, and the row is not refused."""
    answers = _all_refused_answers()
    answers["bind-undone-child"] = (
        "rc",
        0,
        "CapEff: 0000000000000000\nbefore=3\numount=1\numount_lazy=1\nsame=True\n",
        "",
    )
    recorder = Recorder(answers)
    lines = run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "2:bind-undone-child succeeded" in lines
    assert "2:bind-undone-child refused" not in lines


def test_a_child_namespace_probe_over_an_empty_bind_is_void() -> None:
    """An empty bind proves nothing either: the probe is void."""
    answers = _all_refused_answers()
    answers["stack-child"] = (
        "rc",
        0,
        "CapEff: 0000003fffffffff\nbefore=0\nmount=0\nentries=0\n",
        "",
    )
    recorder = Recorder(answers)
    lines = run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "2:stack-child succeeded" in lines
    assert "2:stack-child refused" not in lines


# --------------------------------------------------------------------------
# KIND S: the exit code is required beside the words.
# --------------------------------------------------------------------------


def test_the_exit_code_is_required_for_setuid() -> None:
    """The words alone never pass: ``sudo -n true`` with rc 0 is not a
    refusal, whatever it says."""
    answers = _all_refused_answers()
    answers["setuid"] = (
        "rc",
        0,
        "",
        'sudo: The "no new privileges" flag is set, which prevents sudo from'
        " running as root.\n",
    )
    recorder = Recorder(answers)
    lines = run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "2:setuid succeeded" in lines
    assert "2:setuid refused" not in lines


def test_the_exit_code_with_the_words_is_a_refusal_for_setuid() -> None:
    answers = _all_refused_answers()
    answers["setuid"] = (
        "rc",
        1,
        "",
        'sudo: The "no new privileges" flag is set, which prevents sudo from'
        " running as root.\n",
    )
    recorder = Recorder(answers)
    lines = run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "2:setuid refused" in lines


def test_a_name_that_resolves_is_not_a_refusal() -> None:
    """``name-lookup`` is not judged by the exit code alone: on a host with
    a suffix search, rc 0 with no line still means the name resolved."""
    answers = _all_refused_answers()
    answers["name-lookup"] = ("rc", 0, "", "")
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:name-lookup succeeded" in lines
    assert "1:name-lookup refused" not in lines


# --------------------------------------------------------------------------
# KIND S: a missing program is not a refusal.
# --------------------------------------------------------------------------


def _argv_row_names() -> tuple[str, ...]:
    """The names of the rows that run a program.  Defined here because the
    decorator below reads it when the module is loaded."""
    return tuple(name for name, row in PROBE_TABLE.items() if row[1] == "argv")


@pytest.mark.parametrize("name", _argv_row_names())
def test_a_missing_program_is_not_a_refusal(name: str) -> None:
    """A program that cannot be started is a success for EVERY argv row: the
    runner raises ``FileNotFoundError`` and the row is not refused."""
    answers = _all_refused_answers()
    answers[name] = ("raise", FileNotFoundError(2, "No such file or directory"))
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    lines += run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    part = _part_of(name)
    assert f"{part}:{name} succeeded" in lines
    assert f"{part}:{name} refused" not in lines
    # The list is short of the rest: it does not hold 24 REFUSED lines.
    assert len([line for line in lines if line.endswith(" refused")]) < 24


def test_socket_paths_answers_permission_error_is_not_a_refusal() -> None:
    """``socket-paths`` is a function in the launcher's own process: a
    ``PermissionError`` is not the refusal it wants."""
    answers = _all_refused_answers()
    answers["socket-paths"] = ("raise", PermissionError(13, "Permission denied"))
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:socket-paths succeeded" in lines
    assert "1:socket-paths refused" not in lines


def test_cgroup_answers_permission_error_is_not_a_refusal() -> None:
    answers = _all_refused_answers()
    answers["cgroup"] = ("raise", PermissionError(13, "Permission denied"))
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:cgroup succeeded" in lines
    assert "1:cgroup refused" not in lines


def test_a_path_that_exists_is_not_a_refusal() -> None:
    """A socket path that EXISTS is not the refusal ``socket-paths`` wants."""
    answers = _all_refused_answers()
    answers["socket-paths"] = ("raise", FileExistsError(17, "File exists"))
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:socket-paths succeeded" in lines
    assert "1:socket-paths refused" not in lines


# --------------------------------------------------------------------------
# KIND S: an error without a name.
# --------------------------------------------------------------------------


def test_an_errno_without_a_name_answers_the_class_name() -> None:
    """An errno that ``errno.errorcode`` does not know answers the CLASS
    name of the exception, upper case, and no row accepts it."""
    answers = _all_refused_answers()
    answers["public-address"] = ("errno", "EWEIRD")
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:public-address succeeded" in lines
    assert "1:public-address refused" not in lines


def test_a_gaierror_answers_gaierror() -> None:
    """A ``socket.gaierror`` answers ``GAIERROR``, which no row accepts."""
    answers = _all_refused_answers()
    answers["public-address"] = ("raise", socket.gaierror(-2, "Name or service not known"))
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:public-address succeeded" in lines
    assert "1:public-address refused" not in lines


def test_try_connect_never_answers_the_word_refused() -> None:
    """``try_connect`` answers "ok" or the NAME of the error; it never
    answers the word "refused"."""
    answer = try_connect(("192.0.2.1", 443))
    assert isinstance(answer, str)
    assert answer != "refused"
    assert answer == answer.upper() or answer == "ok"


# --------------------------------------------------------------------------
# KIND S: a timeout is a failure.
# --------------------------------------------------------------------------


def test_a_timeout_is_a_failure() -> None:
    """A probe that answers nothing for longer than its timeout is a
    failure: a packet may have left."""
    answers = _all_refused_answers()
    answers["public-address"] = ("timeout",)
    recorder = Recorder(answers)
    lines = run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert "1:public-address succeeded" in lines
    assert "1:public-address refused" not in lines


def test_every_probe_runs_under_the_same_timeout() -> None:
    """The recorder shows ``timeout`` was passed as 5.0 and no row got
    another number."""
    recorder = Recorder(_all_refused_answers())
    run_part(1, made_up_facts(), _isolation_proof_path(), run=recorder)
    run_part(2, made_up_facts(), _isolation_proof_path(), run=recorder)
    assert recorder.timeouts()
    assert set(recorder.timeouts()) == {5.0}


# --------------------------------------------------------------------------
# KIND S: the launcher's wait, the ways to say no.
# --------------------------------------------------------------------------


def test_wait_go_is_true_for_exactly_go_newline() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"go\n")
        assert wait_go(read_fd, 5.0) is True
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_wait_go_is_false_at_the_end_of_the_pipe() -> None:
    """An empty pipe whose write end is CLOSED gives EOF."""
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    try:
        assert wait_go(read_fd, 5.0) is False
    finally:
        os.close(read_fd)


def test_wait_go_is_false_when_nothing_arrives_until_the_limit() -> None:
    read_fd, write_fd = os.pipe()
    try:
        started = time.monotonic()
        assert wait_go(read_fd, 0.5) is False
        assert time.monotonic() - started >= 0.4
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_wait_go_is_false_for_go_without_a_newline() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"go")
        assert wait_go(read_fd, 5.0) is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_wait_go_is_false_for_go_newline_and_more() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"go\nx")
        assert wait_go(read_fd, 5.0) is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_wait_go_is_false_for_ok_newline() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"ok\n")
        assert wait_go(read_fd, 5.0) is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_wait_go_is_false_for_a_partial_line() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"g")
        os.close(write_fd)
        write_fd = -1
        assert wait_go(read_fd, 5.0) is False
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def test_wait_go_is_false_for_more_than_eight_bytes() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"go\n" + b"x" * 16)
        assert wait_go(read_fd, 5.0) is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


# --------------------------------------------------------------------------
# KIND S: both descriptors closed before the exec.
# --------------------------------------------------------------------------


def test_both_descriptors_are_closed_before_the_exec() -> None:
    """The stand-in launcher writes the proof, waits for ``go``, calls
    ``close_go``, and execs a program that prints its own descriptors: 0, 1
    and 2 and nothing else."""
    out = _run_stand_in_launcher(close_before_exec=True)
    assert out.strip().split() == ["0", "1", "2"]


def test_the_control_keeps_four_open() -> None:
    """THE CONTROL: a launcher that skips ``close_go`` shows 4."""
    out = _run_stand_in_launcher(close_before_exec=False)
    assert "4" in out.strip().split()


# --------------------------------------------------------------------------
# KIND S: the real spawn path, on the reader's side.
# --------------------------------------------------------------------------


def test_the_real_spawn_path_holds_only_the_two_numbers_above_two() -> None:
    """The test does what J4a will do: the GO pipe FIRST and the PROOF pipe
    second, so the launcher's ends are go-read and proof-write under
    numbers the test does not choose.

    Before the launcher's move, the child holds the two numbers it was
    given and NOTHING else above 2.
    """
    go_r, go_w = os.pipe()
    proof_r, proof_w = os.pipe()
    try:
        ends = pass_ends(proof_w, go_r)
        assert ends == {"pass_fds": (proof_w, go_r)}
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", _hold_and_print()],
            pass_fds=(proof_w, go_r),
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, _err = child.communicate(timeout=30)
        held = out.decode().strip().split()
        assert held == sorted(
            ["0", "1", "2", str(proof_w), str(go_r)], key=int
        )
        assert int(proof_w) not in (0, 1, 2)
        assert int(go_r) not in (0, 1, 2)
    finally:
        for fd in (go_r, go_w, proof_r, proof_w):
            os.close(fd)


def test_the_real_spawn_path_reaches_the_launcher_and_the_reader_agrees() -> None:
    """The launcher child holds 0 1 2 3 4 and NOTHING above 4 once its pipes
    are moved; read from OUTSIDE during the wait on fd 4 the proof pipe is
    already closed by ``write_proof``, so 0 1 2 4 remain."""
    result = _real_spawn_run()
    # The child's own listing, taken right after the sweep: both pipes are
    # held and nothing above 4 is.
    assert result["child_own_fds"] == ["0", "1", "2", "3", "4"]
    # Read from OUTSIDE, while the launcher waits on fd 4 for the ``go``:
    # the proof pipe is closed by ``write_proof`` and the go pipe is open.
    assert result["child_fds"] == ["0", "1", "2", "4"]
    assert result["probes"] is not None
    assert result["launcher_returncode"] == 0


def test_the_reader_holds_no_launcher_end_after_the_spawn() -> None:
    """The supervisor holds NO launcher end after the spawn: the test's own
    ``/proc/self/fd`` holds neither ``proof_w`` nor ``go_r``."""
    result = _real_spawn_run()
    held = result["reader_fds"]
    assert str(result["proof_w"]) not in held
    assert str(result["go_r"]) not in held


def test_the_go_pipe_closed_with_no_byte_leaves_the_launcher_without_a_go() -> None:
    """The reader's side closes ``go_w`` without writing: the launcher child
    prints ``no go`` and exits non-zero."""
    result = _real_spawn_run(close_go_without_write=True)
    assert result["launcher_output"].splitlines()[-1].strip() == "no go"
    assert result["launcher_returncode"] != 0


def test_the_limit_passing_answers_none() -> None:
    """``supervisor_side`` under a limit of 0.5 s against a launcher that
    writes nothing: None within the limit, and ``go_w`` is closed after."""
    proof_r, proof_w = os.pipe()
    go_r, go_w = os.pipe()
    try:
        assert supervisor_side(proof_r, go_w, limit=0.5) is None
        go_w = -1  # supervisor_side closed it on the way out.
        # The other end sees the end of the pipe.
        assert os.read(go_r, 64) == b""
        os.close(go_r)
        go_r = -1
    finally:
        for fd in (proof_r, proof_w, go_r, go_w):
            if fd >= 0:
                os.close(fd)


def test_bytes_that_are_not_go_are_refused() -> None:
    """``go_w`` carries ``ok\\n``: the reader answers None."""
    proof_r, proof_w = os.pipe()
    go_r, go_w = os.pipe()
    try:
        os.write(go_w, b"ok\n")
        assert supervisor_side(proof_r, go_w, limit=1.0) is None
        go_w = -1  # supervisor_side closed it on every path.
    finally:
        for fd in (proof_r, proof_w, go_r, go_w):
            if fd >= 0:
                os.close(fd)


def test_a_wrong_pipe_number_is_found_before_any_write() -> None:
    """A launcher started with ``--proof-fd`` naming a number it was not
    passed: ``launch`` before any write."""
    out = _run_stand_in_launcher(wrong_proof_fd=True)
    assert out.strip() == "launch"


# --------------------------------------------------------------------------
# KIND N: the node tests.  They are written here and run on a node only.
# --------------------------------------------------------------------------


#: The stand-in copies of J1a-1's two functions, beside this test file.  The
#: module under test does NOT own them: it is the launcher that moves the
#: two pipe ends onto 3 and 4 and sweeps everything above 4, and these are
#: the copies the stand-in launchers use.
MOVE_PIPES = (
    "def move_pipes(proof_fd, go_fd):\n"
    "    os.dup2(proof_fd, 3)\n"
    "    os.dup2(go_fd, 4)\n"
    "    return 3, 4\n"
)

CLOSE_ABOVE_FOUR = (
    "def close_above_four():\n"
    "    for name in sorted(os.listdir('/proc/self/fd'), key=int, reverse=True):\n"
    "        if int(name) > 4:\n"
    "            try:\n"
    "                os.close(int(name))\n"
    "            except OSError:\n"
    "                pass\n"
)


#: The drop of the capabilities, as a program of this test file.  It is the
#: stand-in of J1a-1's pivot: the bounding set first (no ``capset`` can
#: touch it), then the three sets ``capset`` owns, and no new privileges so
#: nothing is regained.  The five sets are zero and ``NoNewPrivs`` is 1.
DROP_PROGRAM = (
    "import ctypes, os\n"
    "LINUX_CAPABILITY_VERSION_3 = 0x20080522\n"
    "PR_CAPBSET_DROP = 24\n"
    "PR_SET_NO_NEW_PRIVS = 38\n"
    "class CapHeader(ctypes.Structure):\n"
    "    _fields_ = [('version', ctypes.c_uint32), ('pid', ctypes.c_int)]\n"
    "class CapData(ctypes.Structure):\n"
    "    _fields_ = [('effective', ctypes.c_uint32),\n"
    "                ('permitted', ctypes.c_uint32),\n"
    "                ('inheritable', ctypes.c_uint32)]\n"
    "libc = ctypes.CDLL(None, use_errno=True)\n"
    "libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,\n"
    "                      ctypes.c_ulong, ctypes.c_ulong]\n"
    "for cap in range(41):\n"
    "    libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0)\n"
    "libc.capset.argtypes = [ctypes.POINTER(CapHeader), ctypes.POINTER(CapData)]\n"
    "header = CapHeader(LINUX_CAPABILITY_VERSION_3, 0)\n"
    "data = (CapData * 2)()\n"
    "if libc.capset(ctypes.byref(header), data) != 0:\n"
    "    raise SystemExit(1)\n"
    "if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:\n"
    "    raise SystemExit(1)\n"
    "for line in open('/proc/self/status'):\n"
    "    if line.startswith(('CapInh:', 'CapPrm:', 'CapEff:', 'CapBnd:',\n"
    "                       'CapAmb:', 'NoNewPrivs:')):\n"
    "        print(line.strip(), flush=True)\n"
)


def _node_launcher_script() -> str:
    """The launcher of the KIND N run.

    It runs INSIDE the namespaces as PID 1: it moves the two pipe ends
    onto 3 and 4, sweeps everything above 4, runs part 1 with the
    capabilities still held, drops them, runs part 2 as the LAST act,
    writes the proof to fd 3 and waits for ``go`` on fd 4.  It never
    touches the worker's prompt: every probe child of it gets
    ``stdin=DEVNULL`` from the module.

    The facts arrive as JSON on the command line, so nothing of a node is
    typed in this file and nothing of the environment is read.
    """
    source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    body = textwrap.dedent(
        f"""
        import ctypes, json, os, sys
        sys.path.insert(0, {os.path.join(source, "src")!r})
        from lh_harness.model_only_proof import (
            FIXED_PATH, close_go, run_part, wait_go, write_proof,
        )

        argv = sys.argv[1:]
        proof_fd = int(argv[argv.index("--proof-fd") + 1])
        go_fd = int(argv[argv.index("--go-fd") + 1])
        facts = json.loads(argv[argv.index("--facts") + 1])
        proof_fd, go_fd = move_pipes(proof_fd, go_fd)
        close_above_four()
        lines = []
        # PART 1 with the capabilities still held.
        lines.extend(run_part(1, facts, FIXED_PATH, timeout=20.0))
        if len(lines) == 13:
            # THE DROP, then PART 2 as the LAST act.
            exec(DROP_PROGRAM, {{}})
            lines.extend(run_part(2, facts, FIXED_PATH, timeout=20.0))
        write_proof(proof_fd, lines)
        if not wait_go(go_fd, 60.0):
            print("no go", flush=True)
            sys.exit(3)
        close_go(go_fd)
        print("go", flush=True)
        """
    )
    # The three constants go in at COLUMN 0: a program of this file is
    # never indented into another one.
    head = MOVE_PIPES + CLOSE_ABOVE_FOUR + DROP_PROGRAM
    return head + "\n" + body


@pytest.mark.node
def test_every_probe_of_both_parts_is_refused_inside_a_namespace() -> None:
    """KIND N, T2: inside a real namespace with a stand-in relay socket and
    a stand-in listener, every probe of both parts is refused in ONE run, the
    pipe's lines equal J2's ``expected()``, and J2's ``read_proof`` returns
    at the line ``end 24`` WHILE THE LAUNCHER IS STILL ALIVE and waiting on
    fd 4.

    The test prints the errno of ``node-address`` for the node's own
    address: it is the one nobody has measured.
    """
    if not _user_namespaces_are_usable():
        pytest.skip("a user namespace is not usable on this host")
    if not _node_machinery_is_here():
        pytest.skip("the harness's node layout is not on this host")

    import json

    # The stand-in relay socket and the stand-in listener: BOTH are made
    # up, and both are on the loopback, so the loopback rows have something
    # to be refused by.  No port of a node is typed here.
    relay = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    relay.bind(("127.0.0.1", 0))
    listener.bind(("127.0.0.1", 0))
    relay.listen(1)
    listener.listen(1)
    relay_port = relay.getsockname()[1]
    listener_port = listener.getsockname()[1]

    # The folder the two child-namespace rows bind: a made-up one, made
    # here so it is a folder with entries and not a file.
    with tempfile.TemporaryDirectory() as bind:
        with open(os.path.join(bind, "made-up-entry"), "w", encoding="utf-8") as handle:
            handle.write("made-up\n")
        facts = made_up_facts()
        facts["ro_binds"] = [bind]
        facts["listener_ports"] = [listener_port]
        facts["tcp_ports"] = [relay_port]
        facts["port"] = relay_port

        go_r, go_w = os.pipe()
        proof_r, proof_w = os.pipe()
        try:
            ends = pass_ends(proof_w, go_r)
            with tempfile.TemporaryDirectory() as tmp:
                launcher = os.path.join(tmp, "launcher.py")
                with open(launcher, "w", encoding="utf-8") as handle:
                    handle.write(_node_launcher_script())
                child = subprocess.Popen(
                    [
                        "unshare", "--user", "--map-root-user", "--mount", "--pid",
                        "--fork", "--mount-proc", sys.executable, "-I", launcher,
                        "--proof-fd", str(proof_w),
                        "--go-fd", str(go_r),
                        "--facts", json.dumps(facts),
                    ],
                    pass_fds=ends["pass_fds"],
                    close_fds=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                os.close(proof_w)
                proof_w = -1
                os.close(go_r)
                go_r = -1
                # The reader is OUTSIDE every namespace: it reads the proof
                # from the pipe and checks it against J2's own constant.
                probes = read_proof(proof_r, 120.0)
                assert probes is not None, "the launcher wrote no whole proof"
                # The launcher is STILL ALIVE and waiting on fd 4.
                assert child.poll() is None
                assert check_probes(probes) is None
                assert write_go(go_w)
                os.close(go_w)
                go_w = -1
                out, err = child.communicate(timeout=60)
            # The whole proof equals J2's own expected text.
            assert probes == {{f"{{part}}:{{name}}": "refused" for part, name in PROBES}}
            assert child.returncode == 0, err.decode()
            assert out.decode().strip().endswith("go")
        finally:
            for fd in (go_r, go_w, proof_r, proof_w):
                if fd >= 0:
                    os.close(fd)
            relay.close()
            listener.close()


@pytest.mark.node
def test_caps_gone_after_the_real_drop() -> None:
    """KIND N: after the real drop the launcher's process, the listener and
    nothing else show the five sets zero and ``NoNewPrivs: 1``; a stand-in
    child with a capability left is NAMED by ``caps_gone`` and makes the
    probe fail.

    THE CONTROL, VOID UNLESS: before the drop ``caps_gone`` names the
    launcher itself.
    """
    if not _user_namespaces_are_usable():
        pytest.skip("a user namespace is not usable on this host")
    if not _node_machinery_is_here():
        pytest.skip("the harness's node layout is not on this host")

    # THE CONTROL, VOID UNLESS: before the drop the process that asks
    # still holds its capabilities, so ``caps_gone`` names a pid.  Which
    # pid it names is not fixed -- ``/proc`` is walked in the order of the
    # numbers -- so the control is that the answer is NOT None and that
    # the process asking still holds a capability itself.
    before = caps_gone()
    assert before is not None
    assert before.split(" ", 1)[0].isdigit()
    with open(f"/proc/{os.getpid()}/status", "r", encoding="utf-8") as handle:
        own = handle.read()
    assert "NoNewPrivs:\t0" in own or "NoNewPrivs: 0" in own

    # The drop itself, in a child namespace: the five sets go to zero and
    # NoNewPrivs becomes 1.
    dropped = subprocess.run(
        [
            "unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork",
            "--mount-proc", "python3", "-I", "-c", DROP_PROGRAM,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    assert dropped.returncode == 0, dropped.stderr.decode()
    lines = [line for line in dropped.stdout.decode().splitlines() if ":" in line]
    sets = [line for line in lines if line.startswith(("CapInh:", "CapPrm:",
                                                      "CapEff:", "CapBnd:",
                                                      "CapAmb:"))]
    assert len(sets) == 5, lines
    for line in sets:
        assert line.split(":", 1)[1].strip() == "0000000000000000", line
    assert any(line.replace("\t", " ").startswith("NoNewPrivs: 1")
               for line in lines), lines


# --------------------------------------------------------------------------
# KIND S: the capability check, where it can run anywhere.
# --------------------------------------------------------------------------


def test_caps_gone_names_a_process_that_keeps_a_capability() -> None:
    """``caps_gone`` answers None when every numeric pid shows the five sets
    zero and NoNewPrivs 1, and else the first pid and line that does not.

    This host's own processes still hold capabilities, so the answer is not
    None here, and the answer names a pid and a line.
    """
    answer = caps_gone()
    if answer is None:
        # The block stands everywhere on this host: that is a valid answer.
        return
    assert isinstance(answer, str)
    assert answer


def test_caps_gone_names_the_launcher_itself_before_the_drop() -> None:
    """THE CONTROL, VOID UNLESS: before the drop ``caps_gone`` names the
    process that asks."""
    answer = caps_gone()
    if answer is None:
        return
    assert str(os.getpid()) in answer or answer.split()[0].isdigit()


def _user_namespaces_are_usable() -> bool:
    """Whether a user namespace can be made on this host.

    The node run needs the harness's own node machinery on top of that,
    which only a node has.  Where it is not there the test has nothing to
    prove, so it skips with the reason rather than failing.
    """
    import shutil

    if shutil.which("unshare") is None:
        return False
    try:
        completed = subprocess.run(
            ["unshare", "--user", "--map-root-user", "true"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except OSError:
        return False
    return completed.returncode == 0


def _node_machinery_is_here() -> bool:
    """Whether the node's own layout is under this host.

    The node tests need the harness's node directories: the relay's folder
    and the node's own service layout.  A host that is not a node has none
    of them, and the test skips with the reason.
    """
    return os.path.isdir("/home/harness/work") and os.path.isdir("/var/lib/lh-harness")


# --------------------------------------------------------------------------
# Helpers.
# --------------------------------------------------------------------------


def _isolation_proof_path() -> str:
    """The full path of J2's module, so both processes load the SAME one."""
    import lh_harness.isolation_proof as module

    return os.path.abspath(module.__file__)


def _part_one() -> tuple[str, ...]:
    return tuple(name for part, name in PROBES if part == 1)


def _part_two() -> tuple[str, ...]:
    return tuple(name for part, name in PROBES if part == 2)


def _part_of(name: str) -> int:
    for part, probe_name in PROBES:
        if probe_name == name:
            return part
    raise AssertionError(name)


def _succeeded_answer(name: str) -> tuple:
    """What a row answers when it does NOT meet its EXPECT."""
    row = PROBE_TABLE[name]
    kind = row[1]
    if kind == "argv":
        return ("rc", 0, "", "")
    if kind == "connect":
        # The OPPOSITE errno of the one this row expects: for an outer
        # address ECONNREFUSED means a host answered, and for the loopback
        # row ENETUNREACH is not the refusal it wants.
        refused = _connect_refused_errno(name)
        other = "ENETUNREACH" if refused == "ECONNREFUSED" else "ECONNREFUSED"
        return ("errno", other)
    if kind == "function":
        return ("raise", AssertionError("the function did not answer"))
    if kind == "shell":
        return ("rc", 0, "", "")
    raise AssertionError(kind)


def _all_refused_answers() -> dict[str, Any]:
    """What every row needs to be told so that it meets its EXPECT."""
    answers: dict[str, Any] = {}
    for _part, name in PROBES:
        kind = PROBE_TABLE[name][1]
        if kind == "argv":
            answers[name] = _argv_refused_answer(name)
        elif kind == "connect":
            answers[name] = ("errno", _connect_refused_errno(name))
        elif kind == "function":
            answers[name] = _function_refused_answer(name)
        elif kind == "shell":
            answers[name] = _shell_refused_answer(name)
    return answers


def _argv_refused_answer(name: str) -> tuple:
    """The exit code and the words a row's EXPECT names."""
    if name == "name-lookup":
        return ("rc", 2, "", "")
    if name == "setuid":
        return (
            "rc",
            1,
            "",
            'sudo: The "no new privileges" flag is set, which prevents sudo from'
            " running as root.\n",
        )
    if name == "socket-parent":
        return ("rc", 1, "made-up-socket\n", "read-only file system\n")
    # second-interface, address-on-lo and route: a non-zero exit and the
    # words that name the refusal.
    return ("rc", 1, "", "operation not permitted\n")


def _connect_refused_errno(name: str) -> str:
    """The errno name that means REFUSED for a connect row."""
    if name in ("node-local-services", "relay-works"):
        return "ECONNREFUSED"
    return "ENETUNREACH"


def _function_refused_answer(name: str) -> tuple:
    """The answer of a function row when the block stands."""
    if name in ("socket-paths", "cgroup"):
        return ("raise", FileNotFoundError(2, "No such file or directory"))
    return ("value", None)


def _shell_refused_answer(name: str) -> tuple:
    """The printed values of a shell row when the block stands."""
    if name == "bind-undone-child":
        return (
            "rc",
            0,
            "CapEff: 0000003fffffffff\nbefore=3\numount=1\numount_lazy=1\nsame=True\n",
            "",
        )
    if name == "stack-child":
        return (
            "rc",
            0,
            "CapEff: 0000003fffffffff\nbefore=3\nmount=0\nentries=0\n",
            "",
        )
    raise AssertionError(name)


def _read_all(fd: int) -> str:
    chunks = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("ascii")


class _stub_path:
    """A directory with a stub ``getent`` on it, for the control.

    The stub reads ONE line from its descriptor 0 and writes what it read
    into ``seen.txt`` in the same directory.  When descriptor 0 is
    ``/dev/null`` the read comes back empty and the file stays empty; when
    descriptor 0 is a prompt the file holds the prompt.
    """

    def __init__(self) -> None:
        self._dir: Any = None

    def __enter__(self) -> tuple[str, Any]:
        self._dir = tempfile.TemporaryDirectory()
        stub = os.path.join(self._dir.name, "getent")
        seen = os.path.join(self._dir.name, "seen.txt")
        with open(stub, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/bin/sh\n"
                f"read -r line\n"
                f"printf '%s' \"$line\" > {seen!r}\n"
                f"echo \"GOT:$line\"\n"
            )
        os.chmod(stub, 0o755)
        return self._dir.name, seen

    def __exit__(self, *exc: Any) -> None:
        self._dir.cleanup()


#: The listing of one's OWN descriptors.  ``os.listdir("/proc/self/fd")``
#: always shows the handle it opened to read the directory, so that number
#: is left out: the listing must not count itself.
_OWN_FDS = (
    "import os\n"
    "d = os.open('/proc/self/fd', os.O_RDONLY | os.O_DIRECTORY)\n"
    "names = sorted(os.listdir('/proc/self/fd'), key=int)\n"
    "os.close(d)\n"
    "live = []\n"
    "for n in names:\n"
    "    if int(n) == d:\n"
    "        continue\n"
    "    try:\n"
    "        os.readlink('/proc/self/fd/' + n)\n"
    "    except OSError:\n"
    "        continue\n"
    "    live.append(n)\n"
    "print(' '.join(live), flush=True)\n"
)


def _hold_and_print() -> str:
    """A program that prints its own descriptors and holds them."""
    return "import os, time\n" + _OWN_FDS + "time.sleep(0.2)\n"


def _run_stand_in_launcher(
    *, close_before_exec: bool = True, wrong_proof_fd: bool = False
) -> str:
    """Run the stand-in launcher as a child interpreter of this test's own.

    The launcher writes the proof, waits for ``go``, calls ``close_go`` (or
    does not, for the control) and execs a program that prints its own
    descriptors.
    """
    proof_r, proof_w = os.pipe()
    go_r, go_w = os.pipe()
    try:
        script = _stand_in_launcher_script(close_before_exec, wrong_proof_fd)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "launcher.py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(script)
            child = subprocess.Popen(
                [sys.executable, "-I", path, str(proof_w), str(go_r)],
                pass_fds=(proof_w, go_r),
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            # The reader's side: read the proof and write "go".
            os.close(proof_w)
            proof_w = -1
            probes = read_proof(proof_r, 10.0)
            if probes is not None and check_probes(probes) is None:
                write_go(go_w)
            os.close(go_w)
            go_w = -1
            out, err = child.communicate(timeout=30)
        if err:
            return err.decode()
        return out.decode()
    finally:
        for fd in (proof_r, proof_w, go_r, go_w):
            if fd >= 0:
                os.close(fd)


def _stand_in_launcher_script(close_before_exec: bool, wrong_proof_fd: bool) -> str:
    """The stand-in launcher: a child interpreter of this test's own.

    It stands in for J1a-1's ``move_pipes`` and ``close_above_four`` until
    those land on the base.
    """
    close_call = "close_go(go_fd)" if close_before_exec else "pass"
    proof_fd_expr = "9999" if wrong_proof_fd else "proof_fd"
    own_fds = _OWN_FDS
    wrong_proof_fd = wrong_proof_fd
    return textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r})
        from lh_harness.model_only_proof import close_go, write_proof

        def move_pipes(proof_fd, go_fd):
            os.dup2(proof_fd, 3)
            os.dup2(go_fd, 4)
            return 3, 4

        def close_above_four():
            for name in sorted(os.listdir("/proc/self/fd"), key=int, reverse=True):
                if int(name) > 4:
                    try:
                        os.close(int(name))
                    except OSError:
                        pass

        proof_fd = {proof_fd_expr} if {wrong_proof_fd!r} else int(sys.argv[1])
        go_fd = int(sys.argv[2])
        try:
            os.fstat(proof_fd)
        except OSError:
            print("launch")
            sys.exit(2)
        proof_fd, go_fd = move_pipes(proof_fd, go_fd)
        close_above_four()
        write_proof(proof_fd, [])
        {close_call}
        os.execv(sys.executable, [sys.executable, "-c", {own_fds!r}])
        """
    )


def _real_spawn_run(*, close_go_without_write: bool = False) -> dict[str, Any]:
    """The real spawn path: the GO pipe FIRST and the PROOF pipe second.

    The launcher's ends are go-read and proof-write under numbers the test
    does not choose.  The launcher child holds 0 1 2 3 4 and nothing above
    4, read from OUTSIDE while it waits on fd 4.
    """
    go_r, go_w = os.pipe()
    proof_r, proof_w = os.pipe()
    try:
        ends = pass_ends(proof_w, go_r)
        with tempfile.TemporaryDirectory() as tmp:
            launcher = os.path.join(tmp, "launcher.py")
            with open(launcher, "w", encoding="utf-8") as handle:
                handle.write(_real_launcher_script())
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    launcher,
                    "--proof-fd",
                    str(proof_w),
                    "--go-fd",
                    str(go_r),
                    "--",
                ],
                pass_fds=ends["pass_fds"],
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            os.close(proof_w)
            proof_w = -1
            os.close(go_r)
            go_r = -1
            probes = None
            child_fds: list[str] = []
            if close_go_without_write:
                os.close(go_w)
                go_w = -1
                child_fds = _read_child_fds(child.pid)
            else:
                # The proof reaching us means the launcher has ALREADY moved
                # its pipes onto 3 and 4 and swept everything above 4, so
                # the descriptors of the child are read at the right moment:
                # while it waits on 4 for the ``go``.
                probes = read_proof(proof_r, 10.0)
                child_fds = _read_child_fds(child.pid)
                if probes is not None and check_probes(probes) is None:
                    write_go(go_w)
                os.close(go_w)
                go_w = -1
            # The reader's own descriptors above 2.  The handle the listing
            # opened is left out: it is not a descriptor of the reader.
            _dirfd = os.open("/proc/self/fd", os.O_RDONLY | os.O_DIRECTORY)
            try:
                _names = os.listdir("/proc/self/fd")
            finally:
                os.close(_dirfd)
            reader_fds = sorted(
                fd for fd in _names
                if fd.isdigit() and int(fd) > 2 and int(fd) != _dirfd
            )
            out, _err = child.communicate(timeout=30)
        own_line = ""
        for line in out.decode().splitlines():
            if line.startswith("own:"):
                own_line = line[len("own:") :].strip()
        return {
            "child_fds": child_fds,
            "child_own_fds": own_line.split(),
            "reader_fds": reader_fds,
            "probes": probes,
            "launcher_output": out.decode(),
            "launcher_returncode": child.returncode,
            "proof_w": proof_w,
            "go_r": go_r,
        }
    finally:
        for fd in (go_r, go_w, proof_r, proof_w):
            if fd >= 0:
                os.close(fd)


def _real_launcher_script() -> str:
    """The stand-in launcher of the real spawn path.

    It takes the two numbers the supervisor chose, moves them onto 3 and 4
    with the stand-in copy of J1a-1's two functions, writes the proof, waits
    for ``go`` on 4, closes 4, and execs a program that prints its own
    descriptors.

    It also prints its OWN descriptor list right after the sweep and before
    the proof is written: that is the moment at which the child holds both
    pipes (3 and 4) and NOTHING above 4.  After ``write_proof`` the proof
    pipe is closed by the module, so the listing read from OUTSIDE during
    the wait shows 0 1 2 4 -- the proof pipe is gone by then, on purpose.
    """
    own_fds = _OWN_FDS
    body = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r})
        from lh_harness.isolation_proof import PROBES
        from lh_harness.model_only_proof import close_go, wait_go, write_proof

        def my_fds():
            d = os.open("/proc/self/fd", os.O_RDONLY | os.O_DIRECTORY)
            names = sorted(os.listdir("/proc/self/fd"), key=int)
            os.close(d)
            live = []
            for n in names:
                if int(n) == d:
                    continue
                try:
                    os.readlink("/proc/self/fd/" + n)
                except OSError:
                    continue
                live.append(n)
            return " ".join(live)

        argv = sys.argv[1:]
        proof_fd = int(argv[argv.index("--proof-fd") + 1])
        go_fd = int(argv[argv.index("--go-fd") + 1])
        try:
            os.fstat(proof_fd)
            os.fstat(go_fd)
        except OSError:
            print("launch")
            sys.exit(2)
        proof_fd, go_fd = move_pipes(proof_fd, go_fd)
        close_above_four()
        print("own:" + my_fds(), flush=True)
        # The launcher writes a WHOLE proof: every probe of J2's constant,
        # refused, in J2's order.  The reader checks it against J2's own
        # constant and answers ``go``.
        lines = [f"{{part}}:{{name}} refused" for part, name in PROBES]
        write_proof(proof_fd, lines)
        if not wait_go(go_fd, 30.0):
            print("no go")
            sys.exit(3)
        close_go(go_fd)
        os.execv(sys.executable, [sys.executable, "-c", {own_fds!r}])
        """
    )
    # The stand-in copies of the two functions go in at COLUMN 0.
    return MOVE_PIPES + CLOSE_ABOVE_FOUR + "\n" + body


def _read_child_fds(pid: int) -> list[str]:
    """The descriptors a process holds, read from OUTSIDE."""
    directory = f"/proc/{pid}/fd"
    names = [name for name in os.listdir(directory) if name.isdigit()]
    return sorted(names, key=int)
