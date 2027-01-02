"""easybutt0n-440 slice 2, part J1a-1: the arguments, the descriptors, the
environment and the ONE bind list -- tests first (round 1, red).

This file is the behavioural contract for ``src/lh_harness/model_only_launch_args.py``,
a module that does not exist yet.  It is a PURE module of functions: each one
takes what it needs as ARGUMENTS and reads no environment, no file of a node and
no mount table.  The one exception is row (1) of the bind list, which asks the
host whether the four ``/usr`` links exist as links.

The module is loaded BY ITS FULL PATH, the way the started file (J1a-2) loads
it after the pivot.  The package is not bound into the view, so a plain
``import lh_harness.model_only_launch_args`` would be a lie; and loading it at
import time would turn every failure here into one collection error that hides
the behavioural assertions.  So the load happens INSIDE each test: every test
below fails on its own line, and every assertion of the contract is written
out in full even while the module is absent.

Every test in this file is KIND P, no marker, PURE: it calls the functions with
made-up values and needs no namespace, no stand-in and no program of the host
but the interpreter.  Nothing here touches a running service, a node, a unit,
a folder or a socket.  No test is marked ``node``.

All values are made up.  A test makes its own folders under ``tmp_path`` and
names those.  No real path of a node, no host name, no internal address and no
key appears anywhere in this file.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "lh_harness" / "model_only_launch_args.py"

# The one fixed PATH of the view: the same string for every run, never the
# service's own PATH.
FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"

# The refusal word.  Beside it on stderr there is a reason and nothing else:
# never a usage line, never a value (a value could be a path of the node).
REFUSAL_WORD = "launch"

# The data string the devpts row carries: the namespace's own pseudo terminal
# filesystem, with no gid.
DEVPTS_DATA = "newinstance,ptmxmode=0666"


def _load():
    """Load the module by its full path, the way J1a-2 loads it."""

    spec = importlib.util.spec_from_file_location("model_only_launch_args", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def mola():
    """The module under test, loaded by full path."""

    return _load()


# ---------------------------------------------------------------------------
# The arguments
# ---------------------------------------------------------------------------


def _full_argv(tmp_path: Path, *, workspace: Path | None = None) -> list[str]:
    """One complete, valid command line, with made-up absolute paths.

    The line is the one of the text::

        /usr/bin/python3 -I <the started file> --proof-fd <n> --go-fd <n>
        --role <name> --scratch-root <path> --user <name> --workspace <path>
        --tmp <path> --home <path> --user-site <path> --relay-socket <path>
        --parent-user-ns <id> -- <the worker's argv>

    The leading program tokens (the interpreter, ``-I`` and the started file)
    are part of the line; the options are what follows them.  There is no
    ``--run-output`` option: the run's output folder lies under the workspace.
    """

    root = tmp_path / "scratch"
    home = root / "home"
    user_site = tmp_path / "user-site"
    ws = workspace if workspace is not None else tmp_path / "workspace"
    return [
        "/usr/bin/python3",
        "-I",
        str(MODULE_PATH),
        "--proof-fd",
        "6",
        "--go-fd",
        "3",
        "--role",
        "cli_executor",
        "--scratch-root",
        str(root),
        "--user",
        "execuser",
        "--workspace",
        str(ws),
        "--tmp",
        str(root / "tmp"),
        "--home",
        str(home),
        "--user-site",
        str(user_site),
        "--relay-socket",
        str(tmp_path / "run-relay" / "relay.sock"),
        "--parent-user-ns",
        "4026531837",
        "--",
        "/usr/bin/claude",
        "--print",
        "do the thing",
    ]


def test_full_line_parses_and_every_field_equals_what_was_given(tmp_path, mola) -> None:
    """A full line parses; every field equals what was given, paths unresolved."""

    argv = _full_argv(tmp_path)
    args = mola.parse_args(argv)

    assert args.proof_fd == 6
    assert args.go_fd == 3
    assert args.role == "cli_executor"
    assert args.scratch_root == str(tmp_path / "scratch")
    assert args.user == "execuser"
    assert args.workspace == str(tmp_path / "workspace")
    assert args.tmp == str(tmp_path / "scratch" / "tmp")
    assert args.home == str(tmp_path / "scratch" / "home")
    assert args.user_site == str(tmp_path / "user-site")
    assert args.relay_socket == str(tmp_path / "run-relay" / "relay.sock")
    assert args.parent_user_ns == 4026531837
    assert args.worker_argv == ["/usr/bin/claude", "--print", "do the thing"]


def test_paths_are_not_resolved_or_expanded(tmp_path, mola) -> None:
    """A path is taken as given, so a symlinked path is bound where it stands."""

    link = tmp_path / "link-to-workspace"
    os.symlink(str(tmp_path / "workspace"), link)

    argv = _full_argv(tmp_path, workspace=link)
    args = mola.parse_args(argv)

    assert args.workspace == str(link)
    assert args.workspace != str((tmp_path / "workspace").resolve())


def test_parse_args_raises_nothing_on_a_refused_line(tmp_path, mola) -> None:
    """``parse_args`` raises nothing: a refusal is a value, not an exception."""

    argv = _full_argv(tmp_path)
    del argv[argv.index("--role") : argv.index("--role") + 2]

    result = mola.parse_args(argv)
    assert result is None


def test_refusal_of_a_good_line_is_none(tmp_path, mola) -> None:
    """A good line is not refused."""

    assert mola.refusal(_full_argv(tmp_path)) is None


def _assert_refusal(reason: str | None, *, names: tuple[str, ...], values: tuple[str, ...] = ()) -> None:
    """The refusal is the word and a reason that names the option, never a value."""

    assert reason is not None
    assert reason.startswith(f"{REFUSAL_WORD}: ")
    assert reason.split(":")[0] == REFUSAL_WORD
    for name in names:
        assert name in reason
    for value in values:
        assert value not in reason
    # Never a usage line, never a second line of text.
    assert "usage:" not in reason.lower()
    assert "\n" not in reason


def _without_option(argv: list[str], option: str) -> list[str]:
    """The line with the option and its value dropped."""

    index = argv.index(option)
    return argv[:index] + argv[index + 2 :]


def test_missing_proof_fd_is_refused(tmp_path, mola) -> None:
    """``--proof-fd`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--proof-fd"))
    _assert_refusal(reason, names=("--proof-fd",))


def test_missing_go_fd_is_refused(tmp_path, mola) -> None:
    """``--go-fd`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--go-fd"))
    _assert_refusal(reason, names=("--go-fd",))


def test_missing_role_is_refused(tmp_path, mola) -> None:
    """``--role`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--role"))
    _assert_refusal(reason, names=("--role",))


def test_missing_scratch_root_is_refused(tmp_path, mola) -> None:
    """``--scratch-root`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--scratch-root"))
    _assert_refusal(reason, names=("--scratch-root",))


def test_missing_user_is_refused(tmp_path, mola) -> None:
    """``--user`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--user"))
    _assert_refusal(reason, names=("--user",))


def test_missing_workspace_is_refused(tmp_path, mola) -> None:
    """``--workspace`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--workspace"))
    _assert_refusal(reason, names=("--workspace",))


def test_missing_tmp_is_refused(tmp_path, mola) -> None:
    """``--tmp`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--tmp"))
    _assert_refusal(reason, names=("--tmp",))


def test_missing_home_is_refused(tmp_path, mola) -> None:
    """``--home`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--home"))
    _assert_refusal(reason, names=("--home",))


def test_missing_user_site_is_refused(tmp_path, mola) -> None:
    """``--user-site`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--user-site"))
    _assert_refusal(reason, names=("--user-site",))


def test_missing_relay_socket_is_refused(tmp_path, mola) -> None:
    """``--relay-socket`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--relay-socket"))
    _assert_refusal(reason, names=("--relay-socket",))


def test_missing_parent_user_ns_is_refused(tmp_path, mola) -> None:
    """``--parent-user-ns`` is required: without it the launcher refuses."""

    reason = mola.refusal(_without_option(_full_argv(tmp_path), "--parent-user-ns"))
    _assert_refusal(reason, names=("--parent-user-ns",))


def test_relative_scratch_root_is_refused(tmp_path, mola) -> None:
    """A relative path is refused: every path argument must be absolute."""

    argv = _full_argv(tmp_path)
    argv[argv.index("--scratch-root") + 1] = "relative/scratch"

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--scratch-root",), values=("relative/scratch",))


def test_relative_workspace_is_refused(tmp_path, mola) -> None:
    """A relative path is refused: every path argument must be absolute."""

    argv = _full_argv(tmp_path)
    argv[argv.index("--workspace") + 1] = "relative/workspace"

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--workspace",), values=("relative/workspace",))


def test_relative_tmp_is_refused(tmp_path, mola) -> None:
    """A relative path is refused: every path argument must be absolute."""

    argv = _full_argv(tmp_path)
    argv[argv.index("--tmp") + 1] = "relative/tmp"

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--tmp",), values=("relative/tmp",))


def test_relative_home_is_refused(tmp_path, mola) -> None:
    """A relative path is refused: every path argument must be absolute."""

    argv = _full_argv(tmp_path)
    argv[argv.index("--home") + 1] = "relative/home"

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--home",), values=("relative/home",))


def test_relative_user_site_is_refused(tmp_path, mola) -> None:
    """A relative path is refused: every path argument must be absolute."""

    argv = _full_argv(tmp_path)
    argv[argv.index("--user-site") + 1] = "relative/user-site"

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--user-site",), values=("relative/user-site",))


def test_relative_relay_socket_is_refused(tmp_path, mola) -> None:
    """A relative path is refused: every path argument must be absolute."""

    argv = _full_argv(tmp_path)
    argv[argv.index("--relay-socket") + 1] = "relative/relay.sock"

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--relay-socket",), values=("relative/relay.sock",))


def test_missing_separator_is_refused(tmp_path, mola) -> None:
    """No ``--`` means no worker argv: refused.

    ONLY the separator is dropped here: the tokens of the worker's own argv
    stay on the line, so the refusal is about the missing separator and not
    about an empty worker argv.  That is the difference from the case below.
    """

    argv = _full_argv(tmp_path)
    del argv[argv.index("--")]

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--",))


def test_empty_worker_argv_is_refused(tmp_path, mola) -> None:
    """``--`` with a non-empty argv after it is required; an empty one is refused."""

    argv = _full_argv(tmp_path)
    index = argv.index("--")
    del argv[index + 1 :]

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--",))


def test_unknown_option_is_refused(tmp_path, mola) -> None:
    """A line with an unknown option is refused.

    The unknown option sits BEFORE the ``--``: after it the tokens are the
    worker's own argv and are not the launcher's business.
    """

    argv = _full_argv(tmp_path)
    separator = argv.index("--")
    argv[separator:separator] = ["--not-an-option", "value"]

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--not-an-option",))


def test_reason_holds_the_name_and_never_a_value(tmp_path, mola) -> None:
    """The reason is the only text beside the word: it names the option, not a value.

    The value is refused here (a path that is not absolute), so a reason is
    given -- and the reason names the option only.  A value could be a path of
    the node, and the reason is written to the stderr of a run that a person
    may read.
    """

    secret_value = "srv/very/secret/place"
    argv = _full_argv(tmp_path)
    argv[argv.index("--workspace") + 1] = secret_value

    reason = mola.refusal(argv)
    _assert_refusal(reason, names=("--workspace",), values=(secret_value,))


def test_refusal_is_the_fixed_word_beside_the_reason(tmp_path, mola) -> None:
    """The word is ``launch`` and the reason follows it."""

    argv = _full_argv(tmp_path)
    del argv[argv.index("--role") : argv.index("--role") + 2]

    reason = mola.refusal(argv)
    assert reason is not None
    assert reason.split(":")[0] == REFUSAL_WORD


# ---------------------------------------------------------------------------
# The environment
# ---------------------------------------------------------------------------


def _env_names() -> set[str]:
    """The names the extra environment carries, and no other."""

    return {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_CONFIG_KEY_1",
        "GIT_CONFIG_VALUE_1",
    }


def test_environment_names_are_exactly_the_specified_set(tmp_path, mola) -> None:
    """The names are exactly these, no other."""

    args = mola.parse_args(_full_argv(tmp_path))
    env = mola.worker_env_extra(args)

    assert set(env) == _env_names()


def test_environment_values_come_from_the_arguments(tmp_path, mola) -> None:
    """HOME, USER and LOGNAME are the given values; the tmp names are ``/tmp``."""

    args = mola.parse_args(_full_argv(tmp_path))
    env = mola.worker_env_extra(args)

    assert env["HOME"] == str(tmp_path / "scratch" / "home")
    assert env["USER"] == "execuser"
    assert env["LOGNAME"] == "execuser"
    # --tmp is the one exception: the scratch tmp folder is bound AT /tmp, so
    # the worker is told /tmp and never the real path.
    assert env["TMPDIR"] == "/tmp"
    assert env["TMP"] == "/tmp"
    assert env["TEMP"] == "/tmp"
    assert str(tmp_path / "scratch" / "tmp") not in env.values()


def test_path_is_the_one_fixed_string(tmp_path, mola) -> None:
    """PATH is the one fixed string, never the service's PATH."""

    args = mola.parse_args(_full_argv(tmp_path))
    env = mola.worker_env_extra(args)

    assert env["PATH"] == FIXED_PATH


def test_path_is_equal_for_two_runs_with_a_different_inherited_path(tmp_path, mola, monkeypatch) -> None:
    """Two runs with a different inherited PATH get the same PATH."""

    monkeypatch.setenv("PATH", "/planted/one")
    first = mola.worker_env_extra(mola.parse_args(_full_argv(tmp_path)))
    monkeypatch.setenv("PATH", "/planted/two")
    second = mola.worker_env_extra(mola.parse_args(_full_argv(tmp_path)))

    assert first["PATH"] == second["PATH"] == FIXED_PATH
    assert "/planted/one" not in first.values()
    assert "/planted/two" not in second.values()


def test_planted_home_and_path_and_git_config_reach_no_value(tmp_path, mola, monkeypatch) -> None:
    """A planted PATH, HOME and GIT_CONFIG_* reach no value of the dict."""

    monkeypatch.setenv("PATH", "/planted/path")
    monkeypatch.setenv("HOME", "/planted/home")
    monkeypatch.setenv("USER", "/planted/user")
    monkeypatch.setenv("LOGNAME", "/planted/logname")
    monkeypatch.setenv("TMPDIR", "/planted/tmpdir")
    monkeypatch.setenv("TMP", "/planted/tmp")
    monkeypatch.setenv("TEMP", "/planted/temp")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "9")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "planted.key")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/planted/value")

    env = mola.worker_env_extra(mola.parse_args(_full_argv(tmp_path)))

    for planted in (
        "/planted/path",
        "/planted/home",
        "/planted/user",
        "/planted/logname",
        "/planted/tmpdir",
        "/planted/tmp",
        "/planted/temp",
        "/planted/value",
        "planted.key",
    ):
        assert planted not in env.values()
    assert env["HOME"] == str(tmp_path / "scratch" / "home")
    assert env["PATH"] == FIXED_PATH
    assert env["GIT_CONFIG_COUNT"] == "2"


def test_worker_env_extra_reads_no_key_of_os_environ(tmp_path, mola, monkeypatch) -> None:
    """``worker_env_extra`` reads no key of ``os.environ``.

    Only the reads made DURING the call are counted: pytest reads the
    environment itself (LANG, COLUMNS, CI and the like) around the call, and
    those reads are not the module's.
    """

    reads: list[str] = []
    watching = False

    class _Spy(dict):
        def __getitem__(self, key):
            if watching:
                reads.append(key)
            return dict.__getitem__(self, key)

        def get(self, key, default=None):  # pragma: no cover - not expected
            if watching:
                reads.append(key)
            return dict.get(self, key, default)

    real = dict(os.environ)
    monkeypatch.setattr(os, "environ", _Spy(real))

    args = mola.parse_args(_full_argv(tmp_path))
    watching = True
    try:
        env = mola.worker_env_extra(args)
    finally:
        watching = False

    assert reads == [], f"worker_env_extra read {reads}"
    assert env["PATH"] == FIXED_PATH


def test_git_safe_directory_variables_for_two_directories(tmp_path, mola) -> None:
    """Two directories give COUNT 2 and KEY_0/KEY_1 = safe.directory, in order."""

    workspace = tmp_path / "workspace"
    site = tmp_path / "user-site"
    args = mola.parse_args(_full_argv(tmp_path))
    env = mola.worker_env_extra(args)

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_KEY_1"] == "safe.directory"
    # The workspace and its .git, in that order.
    assert env["GIT_CONFIG_VALUE_0"] == str(workspace)
    assert env["GIT_CONFIG_VALUE_1"] == str(workspace / ".git")
    assert str(site) not in env.values()


def test_git_config_count_is_a_string(tmp_path, mola) -> None:
    """The count is the number of entries as a string."""

    args = mola.parse_args(_full_argv(tmp_path))
    env = mola.worker_env_extra(args)

    assert isinstance(env["GIT_CONFIG_COUNT"], str)
    assert env["GIT_CONFIG_COUNT"].isdigit()


def test_no_git_config_count_is_continued_from_the_inherited_environment(tmp_path, mola, monkeypatch) -> None:
    """No inherited ``GIT_CONFIG_COUNT`` is read: the count is always the two.

    ``worker_env_extra`` takes the parsed arguments only.  There is no second
    parameter for an override set, and nothing is read from the inherited
    environment, so a planted count never shifts the numbering.
    """

    monkeypatch.setenv("GIT_CONFIG_COUNT", "7")
    monkeypatch.setenv("GIT_CONFIG_KEY_7", "planted.key")
    monkeypatch.setenv("GIT_CONFIG_VALUE_7", "/planted/value")

    env = mola.worker_env_extra(mola.parse_args(_full_argv(tmp_path)))

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert "GIT_CONFIG_KEY_2" not in env
    assert "GIT_CONFIG_VALUE_2" not in env
    assert "/planted/value" not in env.values()


# ---------------------------------------------------------------------------
# The one bind list
# ---------------------------------------------------------------------------


def _fake_root(tmp_path: Path) -> Path:
    """A made-up root that has the four names as folders (not links)."""

    root = tmp_path / "fake-root"
    for name in ("bin", "sbin", "lib", "lib64"):
        (root / name).mkdir(parents=True)
    return root


def _link_root(tmp_path: Path) -> Path:
    """A made-up root that has the four names as links."""

    root = tmp_path / "link-root"
    root.mkdir()
    (root / "usr").mkdir()
    for name in ("bin", "sbin", "lib", "lib64"):
        os.symlink("/usr/" + name, root / name)
    return root


def test_bind_list_has_the_rows_in_the_described_order(tmp_path, mola) -> None:
    """The rows are the ones of the text, in that order."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    assert insides[:4] == ["/bin", "/sbin", "/lib", "/lib64"]
    assert "/usr" in insides
    assert "/tmp" in insides
    assert str(tmp_path / "scratch" / "home") in insides
    assert str(tmp_path / "user-site") in insides
    assert str(tmp_path / "workspace") in insides
    assert str(tmp_path / "workspace" / ".git") in insides
    assert "/etc/passwd" in insides
    assert "/etc/group" in insides
    assert "/etc/localtime" in insides
    assert "/dev/null" in insides
    assert "/dev/zero" in insides
    assert "/dev/full" in insides
    assert "/dev/random" in insides
    assert "/dev/urandom" in insides
    assert "/run-relay/relay.sock" in insides
    assert "/run-relay" in insides
    assert "/proc" in insides
    assert "/dev/pts" in insides


def test_bind_list_never_binds_the_scratch_folder_itself(tmp_path, mola) -> None:
    """The scratch root is the PARENT of the home and the tmp folder, never bound."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    outsides = [bind.outside for bind in binds]
    assert str(tmp_path / "scratch") not in outsides
    assert str(tmp_path / "scratch" / "tmp") in outsides


def test_outside_and_inside_are_equal_except_for_tmp(tmp_path, mola) -> None:
    """The rows that carry a real path keep it inside and outside.

    The scope of this rule is the rows the design applies it to: a ``ro`` or
    ``rw`` row of a real path keeps that path inside and outside.  Three
    kinds are exempt and are checked by their own tests:

    * the ``--tmp`` row, whose inside is ``/tmp`` (the design's one exception);
    * the four ``/usr`` link rows, whose outside is the host's own path under
      the root that was asked about, never the name they carry inside;
    * the ``ro`` relay socket row, whose inside is ``/run-relay/relay.sock``.
    """

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    link_insides = {"/bin", "/sbin", "/lib", "/lib64"}
    checked = 0
    for bind in binds:
        if bind.kind not in {"ro", "rw"}:
            continue
        if bind.inside == "/tmp":
            assert bind.outside == str(tmp_path / "scratch" / "tmp")
        elif bind.inside in link_insides:
            assert bind.outside == str(tmp_path / "fake-root" / bind.inside.lstrip("/"))
        elif bind.inside == "/run-relay/relay.sock":
            assert bind.outside == str(tmp_path / "run-relay" / "relay.sock")
        else:
            assert bind.inside == bind.outside
        checked += 1
    assert checked


def test_the_tmp_row_comes_before_every_path_that_can_lie_under_tmp(tmp_path, mola) -> None:
    """The ``--tmp`` row is BEFORE every path that can lie under ``/tmp``."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    assert insides.index("/tmp") < insides.index(str(tmp_path / "workspace"))


def test_the_git_row_comes_after_its_parent(tmp_path, mola) -> None:
    """The workspace's ``.git`` is bound AFTER its parent (point 4)."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    assert insides.index(str(tmp_path / "workspace")) < insides.index(
        str(tmp_path / "workspace" / ".git")
    )


def test_the_link_rows_are_links_when_the_host_has_them_as_links(tmp_path, mola) -> None:
    """The four names are kind ``link`` when the host has them as a link."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_link_root(tmp_path))

    for bind in binds[:4]:
        assert bind.kind == "link"
        assert bind.flags == ()


def test_the_link_rows_are_read_only_binds_when_the_host_has_folders(tmp_path, mola) -> None:
    """The four names are kind ``ro`` with a bind when the host has them as a folder."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    for bind in binds[:4]:
        assert bind.kind == "ro"
        assert "ro" in bind.flags


def test_the_kinds_are_from_the_fixed_set(tmp_path, mola) -> None:
    """Every row's kind is one of ro, rw, dev, link, made."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    for bind in binds:
        assert bind.kind in {"ro", "rw", "dev", "link", "made"}


def test_the_dev_rows_carry_nosuid_and_no_nodev(tmp_path, mola) -> None:
    """The five ``/dev`` files carry ``nosuid`` and WITHOUT ``nodev`` (M4)."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    dev_rows = [b for b in binds if b.kind == "dev"]
    assert len(dev_rows) == 5
    for bind in dev_rows:
        assert "nosuid" in bind.flags
        assert "nodev" not in bind.flags


def test_every_ro_row_carries_ro_nosuid_nodev(tmp_path, mola) -> None:
    """Every ``ro`` row carries ``ro,nosuid,nodev``."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    ro_rows = [b for b in binds if b.kind == "ro"]
    assert ro_rows
    for bind in ro_rows:
        assert "ro" in bind.flags
        assert "nosuid" in bind.flags
        assert "nodev" in bind.flags


def test_no_rw_row_carries_ro(tmp_path, mola) -> None:
    """No ``rw`` row carries ``ro``."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    rw_rows = [b for b in binds if b.kind == "rw"]
    assert rw_rows
    for bind in rw_rows:
        assert "ro" not in bind.flags


def test_the_link_rows_carry_no_flags(tmp_path, mola) -> None:
    """The ``link`` rows carry no flags: they are made, not mounted."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_link_root(tmp_path))

    link_rows = [b for b in binds if b.kind == "link"]
    assert len(link_rows) == 4
    for bind in link_rows:
        assert bind.flags == ()


def test_devpts_carries_nosuid_noexec(tmp_path, mola) -> None:
    """``devpts`` carries ``nosuid,noexec``: the namespace's own."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    devpts = [b for b in binds if b.inside == "/dev/pts"]
    assert len(devpts) == 1
    assert "nosuid" in devpts[0].flags
    assert "noexec" in devpts[0].flags


def test_devpts_carries_the_data_string_and_no_gid(tmp_path, mola) -> None:
    """``devpts`` carries the data string ``newinstance,ptmxmode=0666`` and no gid."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    devpts = [b for b in binds if b.inside == "/dev/pts"]
    assert len(devpts) == 1
    row = devpts[0]
    data = getattr(row, "data", None)
    assert data == DEVPTS_DATA
    assert "gid" not in " ".join(str(flag) for flag in row.flags)


def test_the_tail_order_is_dev_devpts_relay_socket_run_relay_proc(tmp_path, mola) -> None:
    """The tail of the list is: dev rows, devpts, relay socket, run-relay, proc."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    dev_rows = [b for b in binds if b.kind == "dev"]
    assert len(dev_rows) == 5
    # The five dev files, in the fixed order.
    assert [b.inside for b in dev_rows] == [
        "/dev/null",
        "/dev/zero",
        "/dev/full",
        "/dev/random",
        "/dev/urandom",
    ]
    first_dev = insides.index("/dev/null")
    last_dev = insides.index("/dev/urandom")
    assert first_dev < last_dev
    # devpts stands directly behind the five dev rows.
    assert insides.index("/dev/pts") == last_dev + 1
    # The relay socket stands directly before the run-relay row.
    assert insides.index("/run-relay/relay.sock") == insides.index("/run-relay") - 1
    # And proc is last of the tail.
    assert insides.index("/proc") > insides.index("/run-relay")


def test_no_sys_is_bound(tmp_path, mola) -> None:
    """``NO sys``."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    assert not any(inside == "/sys" or inside.startswith("/sys/") for inside in insides)


def test_etc_is_bound_file_by_file_and_nothing_else(tmp_path, mola) -> None:
    """``etc`` carries three files bound one by one and NOTHING ELSE (fix 3)."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    etc = [b.inside for b in binds if b.inside.startswith("/etc")]
    assert etc == ["/etc/passwd", "/etc/group", "/etc/localtime"]
    for name in ("/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/ssl", "/etc/hosts"):
        assert name not in etc


def test_there_is_no_output_folder_bind_row(tmp_path, mola) -> None:
    """NO output-folder row: the correction removes it.

    The run's output lives under the workspace, and the workspace is bound
    read-write, so a separate ``output/`` row would only re-bind a folder
    that is already bound.  The list is the one the mounts use, so a row that
    is not wanted must not be in it.
    """

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    assert str(tmp_path / "workspace" / "output") not in insides
    assert not any(inside.endswith("/output") for inside in insides)


def test_there_is_no_run_output_argument(tmp_path, mola) -> None:
    """There is no ``--run-output`` option: the output folder lies in the workspace."""

    argv = _full_argv(tmp_path)
    assert "--run-output" not in argv

    args = mola.parse_args(argv)
    assert not hasattr(args, "run_output")


def test_run_relay_is_the_parent_of_the_relay_socket(tmp_path, mola) -> None:
    """``run-relay`` is made read-only: the parent of the one relay socket."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    row = [b for b in binds if b.kind == "made" and b.inside == "/run-relay"]
    assert len(row) == 1
    assert "ro" in row[0].flags


def test_the_relay_socket_row_is_read_only(tmp_path, mola) -> None:
    """The relay socket is a ``ro`` row with ``ro,nosuid,nodev``."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    row = [b for b in binds if b.inside == "/run-relay/relay.sock"]
    assert len(row) == 1
    assert row[0].kind == "ro"
    assert row[0].outside == str(tmp_path / "run-relay" / "relay.sock")
    assert "ro" in row[0].flags
    assert "nosuid" in row[0].flags
    assert "nodev" in row[0].flags


def test_the_relay_socket_row_stands_directly_before_the_run_relay_row(tmp_path, mola) -> None:
    """The relay socket row stands DIRECTLY before the ``run-relay`` row.

    The socket is bound into the folder the launcher makes, so its row must
    come first: a mount of a file needs the folder it lands in.
    """

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    insides = [bind.inside for bind in binds]
    assert insides.index("/run-relay/relay.sock") == insides.index("/run-relay") - 1


# ---------------------------------------------------------------------------
# top_folders
# ---------------------------------------------------------------------------


def test_top_folders_are_the_sorted_unique_first_parts(tmp_path, mola) -> None:
    """The sorted, unique first path parts of every row's inside path."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))
    tops = mola.top_folders(binds)

    assert tops == tuple(sorted(set(tops)))
    assert len(set(tops)) == len(tops)
    for name in ("proc", "dev", "run-relay"):
        assert name in tops


def test_top_folders_is_a_plain_tuple_of_plain_strings(tmp_path, mola) -> None:
    """The constant is NOT typed (M6): a plain tuple of plain strings.

    A build that types the constant (``tuple[str, ...]``) must turn this test
    red, so the test asks for the exact runtime types and not only the values.
    """

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))
    tops = mola.top_folders(binds)

    assert type(tops) is tuple
    for name in tops:
        assert type(name) is str


def test_top_folders_is_computed_from_the_list_and_not_a_constant(tmp_path, mola) -> None:
    """The value is COMPUTED from the list: a hard-coded constant turns this red.

    This is the half of M6 that the runtime-type test above cannot see.  A
    build that returns a fixed tuple -- however plain it is -- gives the same
    answer for every list, so two lists with different inside paths must give
    two different answers, and the answer must be the first part of the
    inside paths.
    """

    Bind = mola.Bind
    first = [
        Bind(inside="/usr", outside="/usr", flags=("ro",), kind="ro"),
        Bind(inside="/tmp", outside="/scratch/tmp", flags=("rw",), kind="rw"),
    ]
    second = [
        Bind(inside="/opt", outside="/opt", flags=("ro",), kind="ro"),
        Bind(inside="/srv", outside="/srv", flags=("rw",), kind="rw"),
    ]

    assert mola.top_folders(first) == ("tmp", "usr")
    assert mola.top_folders(second) == ("opt", "srv")
    # A hard-coded constant would answer the same for both lists.
    assert mola.top_folders(first) != mola.top_folders(second)

    # And the value follows the inside path, not the outside one.
    third = [
        Bind(inside="/inside-only", outside="/outside-only", flags=("ro",), kind="ro"),
    ]
    assert mola.top_folders(third) == ("inside-only",)


def test_top_folders_does_not_repeat_a_part(tmp_path, mola) -> None:
    """A path under a part already in it does not repeat the part."""

    Bind = mola.Bind
    made_up = [
        Bind(inside="/usr", outside="/usr", flags=("ro",), kind="ro"),
        Bind(inside="/usr/bin/claude", outside="/usr/bin/claude", flags=(), kind="made"),
        Bind(inside="/proc", outside="/proc", flags=(), kind="made"),
    ]

    assert mola.top_folders(made_up) == ("proc", "usr")


def test_top_folders_of_the_tmp_row_is_tmp(tmp_path, mola) -> None:
    """A list with ``--tmp`` at ``/tmp`` gives ``tmp``."""

    Bind = mola.Bind
    made_up = [
        Bind(inside="/usr", outside="/usr", flags=("ro",), kind="ro"),
        Bind(inside="/tmp", outside="/scratch/tmp", flags=(), kind="rw"),
    ]

    assert mola.top_folders(made_up) == ("tmp", "usr")


def test_top_folders_matches_the_real_bind_list(tmp_path, mola) -> None:
    """``ls -A /`` in the view equals the computed constant exactly."""

    args = mola.parse_args(_full_argv(tmp_path))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    tops = mola.top_folders(binds)
    assert "tmp" in tops
    assert "usr" in tops
    assert "etc" in tops
    assert "dev" in tops
    assert "proc" in tops
    assert "devpts" not in tops, "devpts lies under dev"
    assert "run-relay" in tops
    assert "bin" in tops
    assert "sbin" in tops
    assert "lib" in tops
    assert "lib64" in tops
    # The scratch root itself is never a top folder.
    assert os.path.basename(str(tmp_path)) not in tops


# ---------------------------------------------------------------------------
# binds_in_order and no_scratch_root
# ---------------------------------------------------------------------------


def _bind_type(inside: str, outside: str | None, kind: str, flags):
    """Build a Bind of the module under test (its shape is a small tuple)."""

    module = _load()
    return module.Bind(
        inside=inside,
        outside=outside if outside is not None else inside,
        flags=tuple(flags),
        kind=kind,
    )


def test_workspace_before_its_git_is_accepted(tmp_path, mola) -> None:
    """The workspace before its ``.git`` is accepted."""

    binds = [
        _bind_type(str(tmp_path / "workspace"), None, "rw", ("rw",)),
        _bind_type(str(tmp_path / "workspace" / ".git"), None, "ro", ("ro", "nosuid", "nodev")),
    ]

    assert mola.binds_in_order(binds) is None


def test_the_pair_is_named_when_the_child_comes_first(tmp_path, mola) -> None:
    """A bound path with a bound ANCESTOR LATER in the list names the pair."""

    binds = [
        _bind_type(str(tmp_path / "workspace" / ".git"), None, "ro", ("ro", "nosuid", "nodev")),
        _bind_type(str(tmp_path / "workspace"), None, "rw", ("rw",)),
    ]

    reason = mola.binds_in_order(binds)
    assert reason is not None
    assert str(tmp_path / "workspace") in reason
    assert str(tmp_path / "workspace" / ".git") in reason


def test_the_inside_path_is_compared_and_never_the_outside(tmp_path, mola) -> None:
    """Compared on ``outside`` the two rows have no relation: INSIDE only."""

    # The real paths are siblings: /ws/child and /ws have no ancestor relation
    # outside, but inside the view the child is under the parent.
    binds = [
        _bind_type("/ws/child", "/real/child", "ro", ("ro", "nosuid", "nodev")),
        _bind_type("/ws", "/real", "rw", ("rw",)),
    ]

    reason = mola.binds_in_order(binds)
    assert reason is not None
    assert "/ws/child" in reason
    assert "/ws" in reason


def test_a_made_row_is_never_compared(tmp_path, mola) -> None:
    """Only ``ro``, ``rw`` and ``dev`` rows are compared: a ``made`` row is not.

    The rows the launcher MAKES are not mounts, so a made row never covers
    anything: ``/proc`` and ``/devpts`` are made, and no made row is a
    ancestor of another row's inside path.
    """

    binds = [
        _bind_type("/proc", None, "made", ()),
        _bind_type("/proc/self", None, "ro", ("ro", "nosuid", "nodev")),
        _bind_type("/dev/pts", None, "made", ("nosuid", "noexec")),
        _bind_type("/devpts/0", None, "rw", ("rw",)),
    ]

    assert mola.binds_in_order(binds) is None


def test_a_link_row_is_never_compared(tmp_path, mola) -> None:
    """A ``link`` row is not compared either: only ro, rw and dev rows are.

    The four ``/usr`` links are MADE, not mounted, so they cannot cover
    anything: ``/usr`` is a link row and ``/usr/bin`` is a row of its own.
    """

    binds = [
        _bind_type("/usr", None, "link", ()),
        _bind_type("/usr/bin", None, "ro", ("ro", "nosuid", "nodev")),
    ]

    assert mola.binds_in_order(binds) is None


def test_a_dev_row_is_compared(tmp_path, mola) -> None:
    """A ``dev`` row IS compared: it is one of the three compared kinds."""

    binds = [
        _bind_type("/dev/null", None, "dev", ("nosuid",)),
        _bind_type("/dev", None, "dev", ("nosuid",)),
    ]

    reason = mola.binds_in_order(binds)
    assert reason is not None
    assert "/dev/null" in reason
    assert "/dev" in reason


def test_the_tmp_row_first_with_a_workspace_under_tmp_is_accepted(tmp_path, mola) -> None:
    """Fix 4: a workspace UNDER ``/tmp`` with the ``/tmp`` row first is accepted."""

    binds = [
        _bind_type("/tmp", "/scratch/tmp", "rw", ("rw",)),
        _bind_type("/tmp/workspace", "/real/workspace", "rw", ("rw",)),
    ]

    assert mola.binds_in_order(binds) is None


def test_the_tmp_row_after_the_workspace_names_the_pair(tmp_path, mola) -> None:
    """Fix 4: the same list with the ``/tmp`` row moved after the workspace names the pair."""

    binds = [
        _bind_type("/tmp/workspace", "/real/workspace", "rw", ("rw",)),
        _bind_type("/tmp", "/scratch/tmp", "rw", ("rw",)),
    ]

    reason = mola.binds_in_order(binds)
    assert reason is not None
    assert "/tmp/workspace" in reason
    assert "/tmp" in reason


def test_a_list_that_binds_the_scratch_folder_is_refused(tmp_path, mola) -> None:
    """A list that binds the scratch folder itself is REFUSED (point 3)."""

    scratch = str(tmp_path / "scratch")
    binds = [
        _bind_type(scratch, scratch, "rw", ("rw",)),
        _bind_type(str(tmp_path / "home"), None, "rw", ("rw",)),
    ]

    assert mola.no_scratch_root(binds, scratch) is True


def test_a_list_that_does_not_bind_the_scratch_folder_is_accepted(tmp_path, mola) -> None:
    """The scratch folder's children are fine; the folder itself is not."""

    scratch = str(tmp_path / "scratch")
    binds = [
        _bind_type(str(tmp_path / "scratch" / "tmp"), None, "rw", ("rw",)),
        _bind_type(str(tmp_path / "home"), None, "rw", ("rw",)),
    ]

    assert mola.no_scratch_root(binds, scratch) is False


def test_the_real_order_passes_for_a_workspace_under_tmp(tmp_path, mola) -> None:
    """``bind_list`` of a full made-up line whose workspace lies under ``/tmp`` passes."""

    ws = tmp_path / "scratch" / "workspace"
    ws.mkdir(parents=True)
    args = mola.parse_args(_full_argv(tmp_path, workspace=ws))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    assert mola.binds_in_order(binds) is None
    assert mola.no_scratch_root(binds, str(tmp_path / "scratch")) is False


def test_the_real_order_passes_for_a_workspace_elsewhere(tmp_path, mola) -> None:
    """``bind_list`` of a full made-up line whose workspace lies elsewhere passes."""

    ws = tmp_path / "elsewhere" / "workspace"
    ws.mkdir(parents=True)
    args = mola.parse_args(_full_argv(tmp_path, workspace=ws))
    binds = mola.bind_list(args, root=_fake_root(tmp_path))

    assert mola.binds_in_order(binds) is None
    assert mola.no_scratch_root(binds, str(tmp_path / "scratch")) is False


# ---------------------------------------------------------------------------
# The descriptors: the FD move, in its OWN child interpreter
# ---------------------------------------------------------------------------
#
# The move cannot be tested in this interpreter: the sweep closes every
# descriptor above 4, and that includes pytest's own.  So the stub below runs
# in a child interpreter started by ``subprocess.run`` with NO ``pass_fds``:
# the stub makes its own pipes, so the stub's own parent is the one that keeps
# the other two ends.
#
# The stub is started with ``[sys.executable, "-I", "-s", stub]``: ``-I`` so
# nothing of this checkout's site config leaks in, ``-s`` so no user site is
# read.  It reports on its STANDARD OUTPUT, number 1, which the sweep keeps (a
# third pipe would have a number above 4 and be closed by the sweep itself).
#
# NOTHING is asserted here on a listing taken after the move: the lister opens
# a number of its own, so a listing taken afterwards says nothing about the
# move.  The launcher asserts only that a write to 3 and a read on 4 are
# possible, and the count that matters is read from OUTSIDE (J1a-2).

_STUB_TEMPLATE = '''
import fcntl
import os
import sys

MODULE_PATH = {module_path!r}
CONTROL = {control!r}


def load_module():
    """Load the module by its full path, the way the started file loads it."""

    import importlib.util

    spec = importlib.util.spec_from_file_location("model_only_launch_args", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["model_only_launch_args"] = module
    spec.loader.exec_module(module)
    return module


def sweep(module):
    """Close every descriptor above 4 -- the MODULE's own sweep.

    The module reads /proc/self/fd ONCE, because a remembered list misses a
    number that a ``dup2`` has just reused.  The lister's own descriptor is IN
    the list and is already gone when the loop reaches it: EBADF is ignored.
    """

    return module.close_above_four()


def main():
    module = load_module()

    # Make room for the two pipe ends the launcher needs.
    for number in (3, 4):
        try:
            os.close(number)
        except OSError:
            pass

    # THE GO PIPE IS MADE FIRST, so the ends are go-read=3, go-write=4,
    # proof-read=5, proof-write=6.
    go_read, go_write = os.pipe()
    proof_read, proof_write = os.pipe()

    # One MORE stray file, so a fifth descriptor is inherited.  It is opened
    # READ-WRITE on purpose: a write to a read-only descriptor fails with
    # EBADF whether the sweep closed it or not, so the check would prove
    # nothing.  A surviving stray accepts the write and is reported.
    stray = os.open(sys.argv[1], os.O_RDWR)

    pid = os.fork()
    if pid == 0:
        # The CHILD is the launcher.  It keeps go-read (3) and proof-write (6).
        os.close(go_write)
        os.close(proof_read)

        if CONTROL:
            # The CONTROL: a direct dup2 onto 3 and 4.  dup2(proof_write, 3)
            # closes the descriptor 3 that still holds the go-read end, so the
            # go pipe is LOST -- which is the reason for the high numbers.
            os.dup2(proof_write, 3)
            os.dup2(go_read, 4)
            high = ()
        else:
            # The move: TWO FREE HIGH NUMBERS, never a direct dup2.
            #
            # ``F_DUPFD`` always yields the LOWEST free number at or above the
            # given floor, so the two high numbers the module takes are
            # exactly 10 and 11 here: the stub has closed every descriptor
            # it opened above 4 and the interpreter holds none below 10.
            # The stub therefore knows which numbers must be gone afterwards.
            high = (10, 11)
            module.move_pipes(proof_write, go_read)

        sweep(module)

        report = []

        # The stray and both high numbers are gone: a write to each old number
        # raises EBADF.
        for number, label in (
            (stray, "stray"),
            (high[0] if high else -1, "high1"),
            (high[1] if high else -1, "high2"),
        ):
            if number < 0:
                continue
            try:
                os.write(number, b"x")
                report.append(label + " STILL-OPEN")
            except OSError:
                report.append(label + " EBADF")

        # A write to 3 and a read on 4 are possible.
        try:
            os.write(3, b"p")
            report.append("write3 OK")
        except OSError:
            report.append("write3 EBADF")

        try:
            data = os.read(4, 16)
            report.append("read4 " + repr(data))
        except OSError:
            report.append("read4 EBADF")

        # The report leaves on the standard output, number 1.
        os.write(1, ("\\n".join(report) + "\\n").encode())
        os._exit(0)

    # The PARENT keeps proof-read and go-write.
    os.close(go_read)
    os.close(proof_write)

    proof = os.read(proof_read, 1)
    try:
        os.write(go_write, b"g")
        go_written = True
    except OSError:
        go_written = False
    os.close(go_write)
    os.close(proof_read)

    _, status = os.waitpid(pid, 0)

    sys.stdout.write("proof=" + repr(proof) + "\\n")
    sys.stdout.write("go_written=" + repr(go_written) + "\\n")
    sys.stdout.write("child_status=" + repr(status) + "\\n")
    sys.stdout.flush()


main()
'''


def _run_stub(tmp_path: Path, module_path: Path, *, control: bool) -> dict[str, str]:
    """Run the stub in its own child interpreter and read its report."""

    stub = tmp_path / ("stub_control.py" if control else "stub_move.py")
    stub.write_text(
        _STUB_TEMPLATE.format(module_path=str(module_path), control=control),
        encoding="utf-8",
    )
    # A file the stub can open for its stray descriptor.
    stray_file = tmp_path / "stray.txt"
    stray_file.write_text("stray", encoding="utf-8")

    # NO pass_fds: the stub makes its own pipes.
    completed = subprocess.run(
        [sys.executable, "-I", "-s", str(stub), str(stray_file)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, (
        f"stub failed rc={completed.returncode}\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )

    report: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        key, _, value = line.partition("=")
        report[key] = value
    report["_stdout"] = completed.stdout
    return report


def test_move_pipes_puts_the_proof_write_on_three_and_the_go_read_on_four(tmp_path, mola) -> None:
    """The move works: proof-write on 3, go-read on 4, the stray is gone.

    The stub makes the GO pipe FIRST, so the launcher's ends are go-read=3 and
    proof-write=6, and moves them onto 3 and 4 by way of two free high
    numbers.  The parent reads the proof byte on the end it kept and writes
    "go" on its end; the child reads the byte on 4.
    """

    report = _run_stub(tmp_path, MODULE_PATH, control=False)

    # The proof byte went from the child (3) to the parent.
    assert report["proof"] == "b'p'", report["_stdout"]
    # The go byte went from the parent to the child on 4.
    assert report["go_written"] == "True", report["_stdout"]
    assert "read4 b'g'" in report["_stdout"], report["_stdout"]
    assert "write3 OK" in report["_stdout"], report["_stdout"]
    # The stray is gone: a write to its old number raises EBADF.
    assert "stray EBADF" in report["_stdout"], report["_stdout"]
    assert "stray STILL-OPEN" not in report["_stdout"], report["_stdout"]


def test_the_control_direct_dup2_loses_the_go_pipe(tmp_path, mola) -> None:
    """THE CONTROL: a direct dup2 onto 3 and 4 LOSES the go pipe.

    Measured on this layout: the write to 3 works, the read on 4 gives EBADF,
    because dup2 onto 3 closed the descriptor that still held the go-read end.
    This is the reason for the two free high numbers.  Nothing above 4 is left
    in either way.
    """

    report = _run_stub(tmp_path, MODULE_PATH, control=True)

    assert "write3 OK" in report["_stdout"], report["_stdout"]
    assert "read4 EBADF" in report["_stdout"], report["_stdout"]
    # The proof byte still travels, so only the go pipe is lost.
    assert report["proof"] == "b'p'", report["_stdout"]
    # The parent cannot write "go" into a pipe whose read end is gone.
    assert report["go_written"] == "False", report["_stdout"]
    # Nothing above 4 is left either way.
    assert "stray EBADF" in report["_stdout"], report["_stdout"]


# --------------------------------------------------------------------------
# What the first build let through
# --------------------------------------------------------------------------


@pytest.mark.parametrize("option", ["--proof-fd", "--go-fd", "--parent-user-ns"])
@pytest.mark.parametrize("value", ["abc", "", "-1", "3 ", "\u0663", "1" * 30])
def test_a_number_that_is_none_is_refused_and_never_raises(tmp_path, mola, option, value) -> None:
    argv = _full_argv(tmp_path)
    argv[argv.index(option) + 1] = value
    assert mola.refusal(argv) == f"launch: {option}"
    assert mola.parse_args(argv) is None


@pytest.mark.parametrize("option", ["--role", "--user"])
def test_an_empty_text_is_refused(tmp_path, mola, option) -> None:
    argv = _full_argv(tmp_path)
    argv[argv.index(option) + 1] = ""
    assert mola.refusal(argv) == f"launch: {option}"


def test_a_stray_value_is_refused_without_being_said(tmp_path, mola) -> None:
    argv = _full_argv(tmp_path)
    argv.insert(argv.index("--role"), "/made-up/secret/path")
    assert mola.refusal(argv) == "launch: unknown argument"


def test_a_doubled_option_is_refused(tmp_path, mola) -> None:
    argv = _full_argv(tmp_path)
    at = argv.index("--")
    assert mola.refusal(argv[:at] + ["--role", "other"] + argv[at:]) == "launch: --role"


def test_the_line_without_the_interpreter_is_read_alike(tmp_path, mola) -> None:
    argv = _full_argv(tmp_path)
    assert mola.parse_args(argv[2:]) == mola.parse_args(argv)


def _with_facts(argv: list[str], value: str) -> list[str]:
    at = argv.index("--")
    return argv[:at] + ["--facts", value] + argv[at:]


def test_facts_are_kept_as_given_and_empty_when_absent(tmp_path, mola) -> None:
    argv = _full_argv(tmp_path)
    assert mola.parse_args(argv).facts == ""
    assert mola.parse_args(_with_facts(argv, '{"a": 1}')).facts == '{"a": 1}'


@pytest.mark.parametrize("value", ["", "x", "[1]", "3", "null", '{"a": "' + "y" * 100_000 + '"}', "[" * 50_000])
def test_bad_facts_are_refused_without_their_value(tmp_path, mola, value) -> None:
    argv = _with_facts(_full_argv(tmp_path), value)
    assert mola.refusal(argv) == "launch: --facts"
    assert mola.parse_args(argv) is None


# --------------------------------------------------------------------------
# The reading of 27d99958: a path that hides an overlap
# --------------------------------------------------------------------------

_PATH_OPTIONS = ["--scratch-root", "--workspace", "--tmp", "--home", "--user-site", "--relay-socket"]


@pytest.mark.parametrize("option", _PATH_OPTIONS)
@pytest.mark.parametrize("value", ["/s/run1/.", "//s/run1", "/s/x/../run1", "/s/run1/", "/s//run1", "/s/\0x"])
def test_a_path_not_in_its_normal_form_is_refused(tmp_path, mola, option, value) -> None:
    argv = _full_argv(tmp_path)
    argv[argv.index(option) + 1] = value
    assert mola.refusal(argv) == f"launch: {option}"


@pytest.mark.parametrize("option", ["--workspace", "--home", "--user-site"])
@pytest.mark.parametrize("value", ["/", "/usr", "/etc", "/tmp", "/dev", "/dev/pts", "/proc", "/run-relay", "/lib64"])
def test_a_folder_of_the_view_is_no_argument(tmp_path, mola, option, value) -> None:
    argv = _full_argv(tmp_path)
    argv[argv.index(option) + 1] = value
    assert mola.refusal(argv) == f"launch: {option}"


@pytest.mark.parametrize("proof, go, option", [("6", "6", "--go-fd"), ("0", "3", "--proof-fd"), ("6", "2", "--go-fd"), ("06", "6", "--go-fd")])
def test_the_two_numbers_are_two_and_above_two(tmp_path, mola, proof, go, option) -> None:
    argv = _full_argv(tmp_path)
    argv[argv.index("--proof-fd") + 1] = proof
    argv[argv.index("--go-fd") + 1] = go
    assert mola.refusal(argv) == f"launch: {option}"


def test_a_parent_of_the_scratch_root_is_bad_too(tmp_path, mola) -> None:
    rows = [mola.Bind("/s", "/s", mola.RW_FLAGS, "rw")]
    assert mola.no_scratch_root(rows, "/s/run1") is True
    assert mola.no_scratch_root(rows, "/s") is True
    assert mola.no_scratch_root(rows, "/s2/run1") is False
    below = [mola.Bind("/s/run1/home", "/s/run1/home", mola.RW_FLAGS, "rw")]
    assert mola.no_scratch_root(below, "/s/run1") is False


def test_the_same_inside_path_twice_is_named(mola) -> None:
    rows = [mola.Bind("/a", "/x", mola.RW_FLAGS, "rw"), mola.Bind("/a", "/y", mola.RW_FLAGS, "rw")]
    assert mola.binds_in_order(rows) == "/a twice"


def test_a_sweep_that_can_not_read_is_heard(mola, monkeypatch) -> None:
    def refuse(_path):
        raise OSError("made up")

    monkeypatch.setattr(mola.os, "listdir", refuse)
    with pytest.raises(OSError):
        mola.close_above_four()


@pytest.mark.parametrize("option", ["--tmp", "--home"])
@pytest.mark.parametrize("value", ["/etc", "/made-up/elsewhere", "WORKSPACE", "ABOVE", "ROOT", "ROOT-2/x"])
def test_tmp_and_home_lie_below_the_scratch_root(tmp_path, mola, option, value) -> None:
    argv = _full_argv(tmp_path)
    root = str(tmp_path / "scratch")
    value = {"WORKSPACE": str(tmp_path / "workspace"), "ABOVE": str(tmp_path), "ROOT": root, "ROOT-2/x": root + "-2/x"}.get(value, value)
    argv[argv.index(option) + 1] = value
    assert mola.refusal(argv) == f"launch: {option}"


@pytest.mark.parametrize("below", ["tmp", "tmp/w", "home", "home/w"])
def test_a_workspace_below_tmp_or_home_is_refused(tmp_path, mola, below) -> None:
    argv = _full_argv(tmp_path, workspace=tmp_path / "scratch" / below)
    assert mola.refusal(argv) == "launch: --workspace"


@pytest.mark.parametrize("home", ["tmp", "tmp/home"])
def test_home_and_tmp_are_two_folders(tmp_path, mola, home) -> None:
    argv = _full_argv(tmp_path)
    argv[argv.index("--home") + 1] = str(tmp_path / "scratch" / home)
    assert mola.refusal(argv) == "launch: --home"
