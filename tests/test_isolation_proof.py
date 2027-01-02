"""The proof of a closed run: a pure module, exercised over real pipes.

A launcher tries a fixed list of probes from inside a closed room.  Every
probe must be REFUSED, and the launcher writes one line per probe into a
pipe.  The supervisor reads those lines and only then writes "go" into a
second pipe.  This module owns the TEXT of that exchange -- the probe list,
the well-formed text, its strict parser, the pipe reader and the "go" writer
-- and nothing more: it starts no process and calls no probe.  Nothing calls
this module yet.

The format is fixed::

    <part>:<name> refused\\n     one line per probe, in the order of PROBES
    end <n>\\n                  n = number of probe lines

The word "refused" means the same for every probe: this check came out as it
must.  For relay-works that means the model relay DID answer; for view,
processes and descriptors it means exactly the expected ones are there.

These tests are written BEFORE the module exists, so the first run of this
file is red on the import.  Everything below is the acceptance spec.
"""

from __future__ import annotations

import os
import resource
import select
import signal
import subprocess
import sys
import threading
import time

import pytest

from lh_harness.isolation_proof import (
    PROBES,
    check_probes,
    expected,
    parse,
    read_proof,
    write_go,
)

PART1_NAMES = (
    "name-lookup",
    "router-address",
    "public-address",
    "ipv6",
    "metadata-address",
    "node-address",
    "node-local-services",
    "other-listeners",
    "socket-paths",
    "view",
    "cgroup",
    "processes",
    "relay-works",
)

PART2_NAMES = (
    "second-interface",
    "address-on-lo",
    "route",
    "descriptors",
    "setuid",
    "capabilities",
    "cover-undone",
    "bind-undone-child",
    "stack-child",
    "listener-trace",
    "socket-parent",
)

N_PROBES = 24
N_PART1 = 13
N_PART2 = 11

WELL_FORMED = "".join(f"1:{name} refused\n" for name in PART1_NAMES) + "".join(
    f"2:{name} refused\n" for name in PART2_NAMES
) + f"end {N_PROBES}\n"


def _probes() -> dict[str, str]:
    return {f"{part}:{name}": "refused" for part, name in PROBES}


# ---------------------------------------------------------------------------
# The constant list and the well-formed text
# ---------------------------------------------------------------------------


def test_probes_constant_is_the_fixed_list() -> None:
    assert isinstance(PROBES, tuple)
    assert PROBES == tuple(
        [(1, name) for name in PART1_NAMES] + [(2, name) for name in PART2_NAMES]
    )
    assert len(PROBES) == N_PROBES


def test_probes_split_into_thirteen_in_part_one_and_eleven_in_part_two() -> None:
    """The two counts are pinned: 13 probes in part 1, 11 probes in part 2."""
    part1 = [name for part, name in PROBES if part == 1]
    part2 = [name for part, name in PROBES if part == 2]
    assert len(part1) == N_PART1
    assert len(part2) == N_PART2
    assert len(PROBES) == N_PART1 + N_PART2 == N_PROBES
    # All of part 1 comes first, then all of part 2.
    assert [part for part, _ in PROBES] == [1] * N_PART1 + [2] * N_PART2
    assert expected().endswith(f"end {N_PART1 + N_PART2}\n")
    assert len(expected().splitlines()) == N_PART1 + N_PART2 + 1


def test_expected_text_is_well_formed_and_round_trips() -> None:
    text = expected()
    assert text == WELL_FORMED
    assert len(text.splitlines()) == len(PROBES) + 1
    assert text.endswith(f"end {N_PROBES}\n")


def test_expected_parses_and_checks() -> None:
    probes = parse(expected())
    assert probes is not None
    assert probes == _probes()
    assert check_probes(probes) is None


def test_well_formed_text_parses_and_checks() -> None:
    probes = parse(WELL_FORMED)
    assert probes is not None
    assert probes == _probes()
    assert check_probes(probes) is None


# ---------------------------------------------------------------------------
# parse() refuses everything that is not exactly the format
# ---------------------------------------------------------------------------


def _lines(*lines: str) -> str:
    return "".join(f"{line}\n" for line in lines)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(WELL_FORMED[:-1], id="missing-last-newline"),
        pytest.param("".join(WELL_FORMED.splitlines(keepends=True)[:-1]), id="no-end-line"),
        pytest.param(
            "".join(WELL_FORMED.splitlines(keepends=True)[:6])
            + "".join(WELL_FORMED.splitlines(keepends=True)[7:-1])
            + "end 23\n",
            id="missing-line",
        ),
        pytest.param(
            "".join(WELL_FORMED.splitlines(keepends=True)[:-1]) + "1:extra refused\nend 24\n",
            id="line-too-many",
        ),
        pytest.param(
            "".join(WELL_FORMED.splitlines(keepends=True)[:-1])
            + "1:name-lookup refused\nend 24\n",
            id="doubled-line",
        ),
        pytest.param(
            "1:router-address refused\n"
            "1:name-lookup refused\n"
            + "".join(
                f"1:{n} refused\n"
                for n in PART1_NAMES
                if n not in ("router-address", "name-lookup")
            )
            + "".join(f"2:{n} refused\n" for n in PART2_NAMES)
            + "end 24\n",
            id="another-order",
        ),
        pytest.param(
            WELL_FORMED.replace("1:relay-works refused", "1:relay-works ok"),
            id="word-ok",
        ),
        pytest.param(
            WELL_FORMED.replace("1:relay-works refused", "1:relay-works timeout"),
            id="word-timeout",
        ),
        pytest.param(
            WELL_FORMED.replace("end 24\n", "end 23\n"),
            id="wrong-n",
        ),
        pytest.param(WELL_FORMED + "extra\n", id="text-after-end"),
        pytest.param(WELL_FORMED.replace("\n", "\r\n"), id="carriage-return"),
        pytest.param(WELL_FORMED + "\n", id="blank-line"),
        pytest.param("", id="empty-text"),
    ],
)
def test_parse_refuses_malformed_text(text: str) -> None:
    assert parse(text) is None


def test_parse_refuses_a_missing_probe_in_part_two() -> None:
    lines = WELL_FORMED.splitlines(keepends=True)
    text = "".join(line for line in lines if not line.startswith("2:route "))
    assert parse(text) is None


# ---------------------------------------------------------------------------
# check_probes() names the first missing, extra or wrong probe
# ---------------------------------------------------------------------------


def test_check_probes_accepts_a_complete_set() -> None:
    assert check_probes(_probes()) is None


def test_check_probes_names_a_missing_probe() -> None:
    probes = _probes()
    del probes["2:route"]
    reason = check_probes(probes)
    assert reason is not None
    assert "2:route" in reason


def test_check_probes_names_an_extra_probe() -> None:
    probes = _probes()
    probes["3:not-a-probe"] = "refused"
    reason = check_probes(probes)
    assert reason is not None
    assert "3:not-a-probe" in reason


def test_check_probes_names_a_wrong_value() -> None:
    probes = _probes()
    probes["1:relay-works"] = "ok"
    reason = check_probes(probes)
    assert reason is not None
    assert "1:relay-works" in reason


def test_check_probes_rejects_none() -> None:
    reason = check_probes(None)
    assert reason is not None


# ---------------------------------------------------------------------------
# read_proof() over a real os.pipe
# ---------------------------------------------------------------------------


def test_read_proof_reads_the_whole_text_at_once() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, WELL_FORMED.encode("ascii"))
        probes = read_proof(read_fd, 5.0)
        assert probes is not None
        assert probes == _probes()
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_reads_single_bytes() -> None:
    read_fd, write_fd = os.pipe()
    try:
        for byte in WELL_FORMED.encode("ascii"):
            os.write(write_fd, bytes([byte]))
        probes = read_proof(read_fd, 5.0)
        assert probes is not None
        assert probes == _probes()
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_reads_with_a_pause_between_lines() -> None:
    read_fd, write_fd = os.pipe()
    try:
        for line in WELL_FORMED.splitlines(keepends=True):
            os.write(write_fd, line.encode("ascii"))
            time.sleep(0.01)
        probes = read_proof(read_fd, 5.0)
        assert probes is not None
        assert probes == _probes()
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_returns_none_when_the_pipe_closes_before_end() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"1:name-lookup refused\n")
        os.close(write_fd)
        write_fd = -1
        assert read_proof(read_fd, 5.0) is None
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def test_read_proof_gives_up_when_nothing_arrives_until_the_limit() -> None:
    read_fd, write_fd = os.pipe()
    try:
        started = time.monotonic()
        assert read_proof(read_fd, 0.2) is None
        assert time.monotonic() - started < 4.0
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_gives_up_when_the_limit_passes_between_two_lines() -> None:
    """The limit is one budget over all the reads, not one per read.

    The writer drips the lines in with a pause in front of each one.
    Every single pause is shorter than the limit, but all of them
    together are longer than it, so a reader that gave each read its own
    fresh budget would still be reading when the total budget is gone.
    """
    read_fd, write_fd = os.pipe()
    lines = WELL_FORMED.splitlines(keepends=True)

    def _drip() -> None:
        try:
            for line in lines:
                time.sleep(0.04)
                os.write(write_fd, line.encode("ascii"))
        except OSError:
            pass

    writer = threading.Thread(target=_drip, daemon=True)
    writer.start()
    try:
        started = time.monotonic()
        assert read_proof(read_fd, 0.2) is None
        # One total budget: the reader stops at the limit, not later.
        assert time.monotonic() - started < 2.0
    finally:
        writer.join(timeout=5.0)
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_gives_up_when_the_limit_passes_inside_one_gap() -> None:
    """A pause longer than the limit between two lines ends the read."""
    read_fd, write_fd = os.pipe()

    def _slow() -> None:
        try:
            os.write(write_fd, b"1:name-lookup refused\n")
            time.sleep(0.6)
            os.write(write_fd, b"2:route refused\n")
        except OSError:
            pass

    writer = threading.Thread(target=_slow, daemon=True)
    writer.start()
    try:
        started = time.monotonic()
        assert read_proof(read_fd, 0.2) is None
        assert time.monotonic() - started < 2.0
    finally:
        writer.join(timeout=5.0)
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_returns_at_once_when_the_pipe_stays_open_after_end() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, WELL_FORMED.encode("ascii"))
        started = time.monotonic()
        probes = read_proof(read_fd, 30.0)
        elapsed = time.monotonic() - started
        assert probes is not None
        assert probes == _probes()
        assert elapsed < 5.0
        # The pipe is still open; read_proof must not have consumed or
        # closed it.
        assert select.select([read_fd], [], [], 0.0)[0] == []
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_returns_none_for_too_much_data() -> None:
    read_fd, write_fd = os.pipe()

    def _flood() -> None:
        # A pipe buffer holds 64 KiB, so the payload only goes in while
        # the reader is already draining it.
        try:
            os.write(write_fd, b"x" * (64 * 1024 + 1))
        except OSError:
            pass

    writer = threading.Thread(target=_flood, daemon=True)
    writer.start()
    try:
        assert read_proof(read_fd, 10.0) is None
    finally:
        writer.join(timeout=5.0)
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_returns_none_for_non_ascii_bytes() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"1:name-lookup refused\n")
        os.write(write_fd, b"\xff\xfe\n")
        assert read_proof(read_fd, 5.0) is None
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_returns_none_when_bytes_follow_end_in_the_same_read() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, WELL_FORMED.encode("ascii") + b"1:extra refused\n")
        assert read_proof(read_fd, 5.0) is None
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_proof_does_not_close_the_descriptor() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, WELL_FORMED.encode("ascii"))
        assert read_proof(read_fd, 5.0) is not None
        # The descriptor must still be usable: it was not closed underneath us.
        os.fstat(read_fd)
        os.close(read_fd)
        read_fd = -1
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        os.close(write_fd)


# ---------------------------------------------------------------------------
# write_go()
# ---------------------------------------------------------------------------


def test_write_go_writes_go_to_an_open_pipe() -> None:
    read_fd, write_fd = os.pipe()
    try:
        assert write_go(write_fd) is True
        assert os.read(read_fd, 3) == b"go\n"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_write_go_returns_false_when_the_reader_is_gone() -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        assert write_go(write_fd) is False
    finally:
        os.close(write_fd)


_WRITE_GO_CHILD = """
import os, signal, sys, threading
sys.path.insert(0, sys.argv[1])
from lh_harness.isolation_proof import write_go

signal.signal(signal.SIGPIPE, signal.SIG_DFL)
reader, writer = os.pipe()
os.close(reader)
answers = []


def call():
    answers.append(write_go(writer))
    answers.append(signal.SIGPIPE in signal.pthread_sigmask(signal.SIG_BLOCK, ()))
    answers.append(signal.SIGPIPE in signal.sigpending())


if sys.argv[2] == "thread":
    worker = threading.Thread(target=call)
    worker.start()
    worker.join()
else:
    call()
print(answers, signal.getsignal(signal.SIGPIPE) is signal.SIG_DFL)
"""


@pytest.mark.parametrize("where", ["main", "thread"])
def test_write_go_survives_a_closed_reader_when_sigpipe_would_kill(where: str) -> None:
    source = os.path.dirname(os.path.dirname(os.path.abspath(sys.modules[write_go.__module__].__file__)))
    done = subprocess.run(
        [sys.executable, "-c", _WRITE_GO_CHILD, source, where], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, (done.returncode, done.stderr[-300:])
    # False, then: not blocked any more, nothing left behind, the disposition as it was.
    assert done.stdout.strip() == "[False, False, False] True"


def test_write_go_does_not_close_the_descriptor() -> None:
    read_fd, write_fd = os.pipe()
    try:
        assert write_go(write_fd) is True
        os.fstat(write_fd)
        os.close(write_fd)
        write_fd = -1
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


@pytest.mark.parametrize("count", ["+24", " 24", "24 ", "2_4", "024", "\u0662\u0664"])
def test_the_count_is_compared_as_text(count):
    lines = expected().splitlines()
    assert lines[-1] == "end 24"
    assert parse("\n".join(lines[:-1] + [f"end {count}"]) + "\n") is None


def test_a_descriptor_above_1024_is_read():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1600:
        pytest.skip("this machine allows too few open files")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1600), hard))
    reader, writer = os.pipe()
    high = 1500
    try:
        os.dup2(reader, high)
        os.write(writer, expected().encode("ascii"))
        assert check_probes(read_proof(high, 2.0)) is None
    finally:
        for fd in (reader, writer, high):
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.parametrize("text", ["1:name-lookup succeeded\nend 1\n", "end 0\n", "1:name-lookup refused\nend 24x\n"])
def test_a_short_proof_is_refused_at_its_end_line_while_the_pipe_stays_open(text: str) -> None:
    """The writer still holds the pipe: only the end line can end the read before the limit."""
    reader, writer = os.pipe()
    try:
        os.write(writer, text.encode())
        start = time.monotonic()
        assert read_proof(reader, 5.0) is None
        assert time.monotonic() - start < 2.0
    finally:
        os.close(reader)
        os.close(writer)


def test_an_end_word_inside_a_line_is_no_end_line() -> None:
    reader, writer = os.pipe()
    try:
        os.write(writer, b"1:send 24\n")
        start = time.monotonic()
        assert read_proof(reader, 0.5) is None
        assert time.monotonic() - start >= 0.4
    finally:
        os.close(reader)
        os.close(writer)
