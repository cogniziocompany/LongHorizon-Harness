"""The proof of a closed run: the text of the exchange, and nothing else.

A launcher tries a fixed list of probes from inside a closed room.  Every
probe must be REFUSED.  It writes one line per probe into a pipe; a
supervisor reads those lines and only then writes "go" into a second pipe.

This module owns the TEXT of that exchange and the two pipe ends of it::

    <part>:<name> refused\\n     one line per probe, in the order of PROBES
    end <n>\\n                  n = number of probe lines

The word "refused" is the same for every probe and means: this check came out
as it must.  For most probes that is a refusal in the plain sense.  For four
it is not: relay-works means the model relay DID answer, view means the folder
holds exactly what it must, processes and descriptors mean only the expected
ones are there.

This module is pure: it starts no process, opens no socket, calls no
probe and imports nothing from lh_harness.  Nothing calls this module yet.
"""

from __future__ import annotations

import errno
import os
import re
import select
import signal
import time
from typing import Optional

#: The fixed list of probes, in the order they must be reported.  Part 1
#: holds thirteen probes, part 2 holds eleven; all of part 1 comes first.
PROBES: tuple[tuple[int, str], ...] = (
    (1, "name-lookup"), (1, "router-address"), (1, "public-address"),
    (1, "ipv6"), (1, "metadata-address"), (1, "node-address"),
    (1, "node-local-services"), (1, "other-listeners"), (1, "socket-paths"),
    (1, "view"), (1, "cgroup"), (1, "processes"), (1, "relay-works"),
    (2, "second-interface"), (2, "address-on-lo"), (2, "route"),
    (2, "descriptors"), (2, "setuid"), (2, "capabilities"),
    (2, "cover-undone"), (2, "bind-undone-child"), (2, "stack-child"),
    (2, "listener-trace"), (2, "socket-parent"),
)

#: The mapping a well-formed proof carries: "1:name-lookup" -> "refused".
Probes = dict[str, str]

REFUSED = "refused"
_END_LINE = re.compile(r"^end [^\n]*\n", re.MULTILINE)
MAX_BYTES = 64 * 1024
GO = b"go\n"


def expected() -> str:
    """The whole well-formed text, built from PROBES."""
    return "".join(f"{part}:{name} {REFUSED}\n" for part, name in PROBES) + (
        f"end {len(PROBES)}\n"
    )


def parse(text: str) -> Optional[Probes]:
    """Parse the well-formed text, or return None for anything else.

    None comes back for a missing line, a line too many, a doubled line,
    another order, a word other than "refused", a wrong n, a missing end
    line, text after the end line, a missing last newline, a carriage
    return, a blank line and an empty text.
    """
    if not isinstance(text, str) or not text:
        return None
    if "\r" in text or not text.endswith("\n"):
        return None
    lines = text.split("\n")
    if lines[-1] != "":
        return None
    lines = lines[:-1]
    if len(lines) != len(PROBES) + 1:
        return None
    if lines[-1] != f"end {len(PROBES)}":  # as text: int() also takes "+24", " 24" and "2_4"
        return None
    probes: Probes = {}
    for (part, name), line in zip(PROBES, lines[:-1]):
        prefix = f"{part}:{name}"
        if line != f"{prefix} {REFUSED}":
            return None
        probes[prefix] = REFUSED
    return probes


def _read_chunk(fd: int, deadline: float) -> Optional[bytes]:
    """Wait for readable data on fd, but never past the deadline.

    Returns the bytes read, b"" at the end of the pipe, or None when the
    deadline passed before anything arrived.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        # poll() and not select(): select() refuses a descriptor of 1024 or more.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        ready = poller.poll(max(1, int(remaining * 1000)))
    except (OSError, ValueError):
        return None
    if not ready:
        return None
    try:
        return os.read(fd, 4096)
    except OSError:
        return b""


def read_proof(fd: int, limit: float) -> Optional[Probes]:
    """Read the proof from a pipe and return the mapping, or None.

    The reader stops as soon as an "end <n>" line is complete, whatever
    its number; it does not wait for the end of the pipe.  One total time limit, in seconds,
    covers all the reads.  None comes back when the pipe closes before
    the end line, when the limit passes, when more than 64 KiB arrive,
    when the bytes are not ASCII, or when bytes stand behind the end
    line inside the same read.  The descriptor is never closed.
    """
    deadline = time.monotonic() + float(limit)
    buffer = bytearray()
    while True:
        chunk = _read_chunk(fd, deadline)
        if chunk is None or not chunk:
            # The limit passed, or the pipe closed before the end line.
            return None
        buffer.extend(chunk)
        if len(buffer) > MAX_BYTES:
            return None
        try:
            text = buffer.decode("ascii")
        except UnicodeDecodeError:
            return None
        # ANY complete "end <n>" line ends the proof, also a short one: the
        # launcher sends that and waits for an answer, and another process may
        # still hold the pipe open, so waiting for its end would cost the limit.
        end = _END_LINE.search(text)
        if end is None:
            continue
        # Anything behind the end line inside the same read is a refusal.
        if text[end.end() :]:
            return None
        return parse(text)


def write_go(fd: int) -> bool:
    """Write "go" into a pipe; True when it went out, False when it did not.

    A reader that is gone is not an error here: the call returns False
    and never raises.  SIGPIPE is held back for the calling thread only,
    so the process survives in any thread and with any disposition, and
    the disposition itself is never touched.  The descriptor is never
    closed.
    """
    before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGPIPE})
    try:
        pending = signal.SIGPIPE in signal.sigpending()
        written = 0
        while written < len(GO):
            try:
                written += os.write(fd, GO[written:])
            except OSError as exc:
                if exc.errno == errno.EPIPE and not pending:
                    # Ours, sent to this thread: taken here, before the mask goes back.
                    signal.sigtimedwait({signal.SIGPIPE}, 0)
                if exc.errno in (errno.EPIPE, errno.EBADF, errno.ECONNRESET):
                    return False
                raise
        return True
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def check_probes(probes: Optional[Probes]) -> Optional[str]:
    """None when the mapping is complete, else a short reason."""
    if probes is None:
        return "no proof at all"
    for part, name in PROBES:
        key = f"{part}:{name}"
        if key not in probes:
            return f"missing probe {key}"
        if probes[key] != REFUSED:
            return f"wrong result for {key}: {probes[key]!r}"
    known = {f"{part}:{name}" for part, name in PROBES}
    for key in probes:
        if key not in known:
            return f"extra probe {key}"
    return None
