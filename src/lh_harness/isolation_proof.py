"""The proof of a closed run: the text of the exchange, and nothing else.

A launcher tries a fixed list of probes from inside a closed room.  Every
probe must be REFUSED.  It writes one line per probe into a pipe; a
supervisor reads those lines and only then writes "go" into a second pipe.

This module owns the TEXT of that exchange and the two pipe ends of it::

    <part>:<name> refused\\n     one line per probe, in the order of PROBES
    end <n>\\n                  n = number of probe lines

The word "refused" is the same for every probe: the probe came out the way
it had to come out.  For relay-works, view, processes and descriptors
"refused" means the check itself came out as it must -- the relay did not
work, the view was closed, the process list was sealed, the descriptors
were gone.  It does not mean a network request was answered; it means the
check that proves the network is unreachable produced the answer the room
requires.

This module is pure: it starts no process, opens no socket, calls no
probe and imports nothing from lh_harness.  Nothing calls this module yet.
"""

from __future__ import annotations

import errno
import os
import select
import signal
import time
from typing import Optional

__all__ = [
    "PROBES",
    "Probes",
    "expected",
    "parse",
    "read_proof",
    "write_go",
    "check_probes",
]

#: The fixed list of probes, in the order they must be reported.  Part 1
#: holds thirteen probes, part 2 holds eleven; all of part 1 comes first.
PROBES: tuple[tuple[int, str], ...] = (
    (1, "name-lookup"),
    (1, "router-address"),
    (1, "public-address"),
    (1, "ipv6"),
    (1, "metadata-address"),
    (1, "node-address"),
    (1, "node-local-services"),
    (1, "other-listeners"),
    (1, "socket-paths"),
    (1, "view"),
    (1, "cgroup"),
    (1, "processes"),
    (1, "relay-works"),
    (2, "second-interface"),
    (2, "address-on-lo"),
    (2, "route"),
    (2, "descriptors"),
    (2, "setuid"),
    (2, "capabilities"),
    (2, "cover-undone"),
    (2, "bind-undone-child"),
    (2, "stack-child"),
    (2, "listener-trace"),
    (2, "socket-parent"),
)

#: The mapping a well-formed proof carries: "1:name-lookup" -> "refused".
Probes = dict[str, str]

#: The word every probe must report.
REFUSED = "refused"

#: The most bytes read_proof will accept in total.
MAX_BYTES = 64 * 1024

#: The word the supervisor waits for.
GO = b"go\n"


def expected() -> str:
    """The whole well-formed text, built from PROBES."""
    text = "".join(f"{part}:{name} {REFUSED}\n" for part, name in PROBES)
    return text + f"end {len(PROBES)}\n"


def parse(text: str) -> Optional[Probes]:
    """Parse the well-formed text, or return None for anything else.

    None comes back for a missing line, a line too many, a doubled line,
    another order, a word other than "refused", a wrong n, a missing end
    line, text after the end line, a missing last newline, a carriage
    return, a blank line and an empty text.
    """
    if not isinstance(text, str) or not text:
        return None
    if "\r" in text:
        return None
    if not text.endswith("\n"):
        return None
    lines = text.split("\n")
    if lines[-1] != "":
        return None
    lines = lines[:-1]
    if len(lines) != len(PROBES) + 1:
        return None
    end_line = lines[-1]
    if not end_line.startswith("end "):
        return None
    try:
        count = int(end_line[len("end ") :])
    except ValueError:
        return None
    if count != len(PROBES):
        return None
    probes: Probes = {}
    for (part, name), line in zip(PROBES, lines[:-1]):
        prefix = f"{part}:{name}"
        if line != f"{prefix} {REFUSED}":
            return None
        probes[prefix] = REFUSED
    return probes


def _read_chunk(fd: int, deadline: float) -> bytes:
    """Wait for readable data on fd, but never past the deadline."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return b""
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return b""
        if not ready:
            return b""
        try:
            return os.read(fd, 4096)
        except OSError:
            return b""


def read_proof(fd: int, limit: float) -> Optional[Probes]:
    """Read the proof from a pipe and return the mapping, or None.

    The reader stops as soon as the "end <n>" line is complete; it does
    not wait for the end of the pipe.  One total time limit, in seconds,
    covers all the reads.  None comes back when the pipe closes before
    the end line, when the limit passes, when more than 64 KiB arrive,
    when the bytes are not ASCII, or when bytes stand in the pipe behind
    the end line inside the same read.  The descriptor is never closed.
    """
    deadline = time.monotonic() + float(limit)
    buffer = bytearray()
    while True:
        chunk = _read_chunk(fd, deadline)
        if not chunk:
            return None
        buffer.extend(chunk)
        if len(buffer) > MAX_BYTES:
            return None
        try:
            text = buffer.decode("ascii")
        except UnicodeDecodeError:
            return None
        marker = f"end {len(PROBES)}\n"
        index = text.find(marker)
        if index < 0:
            # Not the end line yet.  A pipe that closed before the end
            # line reads empty; that is caught above.
            continue
        # Anything behind the end line inside the same read is a refusal.
        if text[index + len(marker) :]:
            return None
        return parse(text[: index + len(marker)])


def write_go(fd: int) -> bool:
    """Write "go" into a pipe; True when it went out, False when it did not.

    A reader that is gone is not an error here: the call returns False
    and never raises, and the process is never killed by SIGPIPE.  The
    descriptor is never closed.
    """
    previous = None
    try:
        previous = signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    except (AttributeError, ValueError, OSError):
        previous = None
    try:
        written = 0
        while written < len(GO):
            try:
                written += os.write(fd, GO[written:])
            except BrokenPipeError:
                return False
            except OSError as exc:
                if exc.errno in (errno.EPIPE, errno.EBADF, errno.ECONNRESET):
                    return False
                raise
        return True
    finally:
        if previous is not None:
            try:
                signal.signal(signal.SIGPIPE, previous)
            except (ValueError, OSError):
                pass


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
    for key in probes:
        if key not in {f"{part}:{name}" for part, name in PROBES}:
            return f"extra probe {key}"
    return None
