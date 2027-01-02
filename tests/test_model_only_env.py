"""The worker's environment under model-only: a pure module (unit tests).

Under model-only the worker's command is built from an EMPTY environment,
never from the service's own.  The worker holds a PLACEHOLDER key, talks to a
listener on the worker's own loopback, and imports three libraries from ONE
bound path.

Every value below is a made-up placeholder assembled at runtime; none is a
real credential, a real node path, or a real account.  The bound path used by
the PYTHONPATH cases is a folder created under pytest's own ``tmp_path``.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from lh_harness.model_only_env import ENV_NAMES, PLACEHOLDER, worker_env

LISTENER_URL = "http://127.0.0.1:24000"
ROLE = "cli_executor"

# Stand-ins for the three libraries the worker imports inside the view.  The
# names are made up: a real one could be installed in this interpreter, and
# then the case without PYTHONPATH would find it there.
LIB_NAMES = ("made_up_lib_one", "made_up_lib_two", "made_up_lib_three")

# Names that must never reach the worker: the relay adds the attribution
# headers from its own settings, the launcher's identity belongs to the
# launcher, and TEMP alone would fall back to the system temp.
FORBIDDEN_NAMES = (
    "ANTHROPIC_CUSTOM_HEADERS",
    "TEMP",
    "HOME",
    "USER",
    "LOGNAME",
)


def _make_site(root: Path) -> Path:
    """Create a made-up site holding three one-line packages."""
    site = root / "made-up-site"
    site.mkdir(parents=True, exist_ok=True)
    for name in LIB_NAMES:
        pkg = site / name
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
    return site


def _run_child(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a real child interpreter with ``env`` as its COMPLETE environment.

    ``-s`` leaves the user site out, so the import can only succeed through
    PYTHONPATH; without it the child would take the home of the account from
    the password file.
    """
    return subprocess.run(
        [sys.executable, "-s", "-c", f"import {', '.join(LIB_NAMES)}"],
        env=env,
        capture_output=True,
        text=True,
    )


def _wellformed(tmp_path: Path) -> dict[str, str]:
    return worker_env(
        listener_url=LISTENER_URL,
        python_path=str(tmp_path / "made-up-site"),
        role=ROLE,
        tmp_dir=str(tmp_path / "made-up-tmp"),
    )


# --------------------------------------------------------------------------
# The well-formed call
# --------------------------------------------------------------------------


def test_wellformed_returns_exactly_the_declared_names(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert sorted(env) == list(ENV_NAMES)
    assert len(env) == 10


def test_env_names_is_sorted_and_has_ten_entries() -> None:
    assert isinstance(ENV_NAMES, tuple)
    assert len(ENV_NAMES) == 10
    assert list(ENV_NAMES) == sorted(ENV_NAMES)


def test_env_names_are_exactly_the_ten_declared_names() -> None:
    assert list(ENV_NAMES) == [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
        "CLAUDE_CODE_SKIP_PROMPT_HISTORY",
        "LH_HARNESS_CLAUDE_ROLE",
        "PYTHONPATH",
        "TMP",
        "TMPDIR",
    ]


def test_the_three_switches_are_all_one(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] == "1"
    assert env["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] == "1"


def test_every_value_is_a_plain_string(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    for name, value in env.items():
        assert isinstance(name, str)
        assert isinstance(value, str)


def test_the_two_key_slots_hold_the_placeholder(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert env["ANTHROPIC_API_KEY"] == PLACEHOLDER
    assert env["ANTHROPIC_AUTH_TOKEN"] == PLACEHOLDER
    assert env["ANTHROPIC_API_KEY"] == "relay-placeholder"


def test_the_url_is_the_argument_as_given(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert env["ANTHROPIC_BASE_URL"] == LISTENER_URL


def test_pythonpath_is_the_argument_as_given(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert env["PYTHONPATH"] == str(tmp_path / "made-up-site")


def test_the_role_is_as_given(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert env["LH_HARNESS_CLAUDE_ROLE"] == ROLE


def test_tmpdir_and_tmp_are_the_tmp_dir_as_given(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    assert env["TMPDIR"] == str(tmp_path / "made-up-tmp")
    assert env["TMP"] == str(tmp_path / "made-up-tmp")


@pytest.mark.parametrize("name", FORBIDDEN_NAMES)
def test_forbidden_names_are_not_keys(tmp_path: Path, name: str) -> None:
    env = _wellformed(tmp_path)
    assert name not in env


def test_the_role_is_the_only_lh_prefixed_name(tmp_path: Path) -> None:
    env = _wellformed(tmp_path)
    prefixed = [name for name in env if name.startswith("LH_")]
    assert prefixed == ["LH_HARNESS_CLAUDE_ROLE"]


def test_two_identical_calls_give_equal_dicts(tmp_path: Path) -> None:
    assert _wellformed(tmp_path) == _wellformed(tmp_path)


# --------------------------------------------------------------------------
# The listener URL
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:1024",
        "http://127.0.0.1:24000",
        "http://127.0.0.1:65535",
    ],
)
def test_accepted_listener_urls(tmp_path: Path, url: str) -> None:
    env = worker_env(
        listener_url=url,
        python_path=str(tmp_path / "made-up-site"),
        role=ROLE,
        tmp_dir=str(tmp_path / "made-up-tmp"),
    )
    assert env["ANTHROPIC_BASE_URL"] == url


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:24000",
        "http://localhost:24000",
        "http://127.0.0.1",
        "http://127.0.0.1:1023",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:24000/v1",
        "http://127.0.0.1:24000?x=1",
        "http://user@127.0.0.1:24000",
        "http://127.0.0.1:24000#f",
        "http://127.0.0.2:24000",
        "http://[::1]:24000",
        "http://127.0.0.1:24000 ",
        "",
        "http://127.0.0.1:24000\n",
    ],
)
def test_refused_listener_urls(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValueError):
        worker_env(
            listener_url=url,
            python_path=str(tmp_path / "made-up-site"),
            role=ROLE,
            tmp_dir=str(tmp_path / "made-up-tmp"),
        )


# --------------------------------------------------------------------------
# python_path, tmp_dir, role
# --------------------------------------------------------------------------


def test_python_path_is_refused_when_empty(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        worker_env(
            listener_url=LISTENER_URL,
            python_path="",
            role=ROLE,
            tmp_dir=str(tmp_path / "made-up-tmp"),
        )


def test_empty_python_path_is_refused_even_when_the_environment_has_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The M6 guard: an empty argument is refused, never filled from the env.

    The function reads NO environment.  If it fell back to the process
    environment's PYTHONPATH when the argument was empty, the call below would
    succeed instead of raising, and the dict would carry a path the caller
    never passed.
    """
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "poison-site"))
    with pytest.raises(ValueError):
        worker_env(
            listener_url=LISTENER_URL,
            python_path="",
            role=ROLE,
            tmp_dir=str(tmp_path / "made-up-tmp"),
        )


def test_python_path_is_refused_when_relative(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        worker_env(
            listener_url=LISTENER_URL,
            python_path="site",
            role=ROLE,
            tmp_dir=str(tmp_path / "made-up-tmp"),
        )


def test_python_path_is_accepted_whether_or_not_it_exists(tmp_path: Path) -> None:
    missing = tmp_path / "not-created"
    env = worker_env(
        listener_url=LISTENER_URL,
        python_path=str(missing),
        role=ROLE,
        tmp_dir=str(tmp_path / "made-up-tmp"),
    )
    assert env["PYTHONPATH"] == str(missing)


def test_a_dot_dot_in_the_python_path_comes_out_unchanged(tmp_path: Path) -> None:
    given = str(tmp_path / "a" / ".." / "b")
    env = worker_env(
        listener_url=LISTENER_URL,
        python_path=given,
        role=ROLE,
        tmp_dir=str(tmp_path / "made-up-tmp"),
    )
    assert env["PYTHONPATH"] == given


def test_tmp_dir_is_refused_when_empty(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        worker_env(
            listener_url=LISTENER_URL,
            python_path=str(tmp_path / "made-up-site"),
            role=ROLE,
            tmp_dir="",
        )


def test_tmp_dir_is_refused_when_relative(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        worker_env(
            listener_url=LISTENER_URL,
            python_path=str(tmp_path / "made-up-site"),
            role=ROLE,
            tmp_dir="tmp",
        )


def test_tmp_dir_is_copied_into_tmpdir_and_tmp_as_given(tmp_path: Path) -> None:
    given = str(tmp_path / "made-up-tmp")
    env = worker_env(
        listener_url=LISTENER_URL,
        python_path=str(tmp_path / "made-up-site"),
        role=ROLE,
        tmp_dir=given,
    )
    assert env["TMPDIR"] == given
    assert env["TMP"] == given


def test_role_is_refused_when_empty(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        worker_env(
            listener_url=LISTENER_URL,
            python_path=str(tmp_path / "made-up-site"),
            role="",
            tmp_dir=str(tmp_path / "made-up-tmp"),
        )


# --------------------------------------------------------------------------
# The PYTHONPATH cases, each proved with a real child interpreter
# --------------------------------------------------------------------------


def test_pythonpath_case_one_the_child_imports_with_the_line(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    env = _wellformed(tmp_path)
    env["PYTHONPATH"] = str(site)
    result = _run_child(env)
    assert result.returncode == 0, result.stderr


def test_pythonpath_case_two_the_child_fails_without_the_line(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    env = _wellformed(tmp_path)
    env["PYTHONPATH"] = str(site)
    env.pop("PYTHONPATH")
    result = _run_child(env)
    assert result.returncode != 0
    assert "ModuleNotFoundError" in result.stderr


def test_pythonpath_case_three_the_argument_wins_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _make_site(tmp_path)
    empty_dir = tmp_path / "made-up-empty"
    empty_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PYTHONPATH", str(empty_dir))

    env = _wellformed(tmp_path)
    assert env["PYTHONPATH"] == str(tmp_path / "made-up-site")
    assert env["PYTHONPATH"] != str(empty_dir)

    env["PYTHONPATH"] = str(site)
    result = _run_child(env)
    assert result.returncode == 0, result.stderr

    before = dict(env)
    monkeypatch.delenv("PYTHONPATH")
    assert env == before


# --------------------------------------------------------------------------
# Nothing of the service's environment reaches the worker
# --------------------------------------------------------------------------


def test_nothing_from_the_process_environment_reaches_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poison = {
        "POISON_GATEWAY_KEY": "poison-not-a-key",
        "ANTHROPIC_BASE_URL": "http://192.0.2.1:24000",
        "PYTHONPATH": str(tmp_path / "poison-site"),
        "HOME": str(tmp_path / "poison-home"),
        "ANTHROPIC_CUSTOM_HEADERS": "x-poison-header: poison-value",
        "LH_HARNESS_QUEUE_ID": "poison-queue-id",
    }
    for name, value in poison.items():
        monkeypatch.setenv(name, value)

    env = _wellformed(tmp_path)

    # The function's OWN two names (ANTHROPIC_BASE_URL and PYTHONPATH) are
    # legitimate outputs, so for those the rule is that the dict carries the
    # function's own value, never the poisoned one; every other poisoned name
    # must be absent entirely.
    own_values = {
        "ANTHROPIC_BASE_URL": LISTENER_URL,
        "PYTHONPATH": str(tmp_path / "made-up-site"),
    }

    for name, value in poison.items():
        assert value not in env.values()
        if name in own_values:
            assert env[name] == own_values[name]
        else:
            assert name not in env


# --------------------------------------------------------------------------
# The module itself is pure
# --------------------------------------------------------------------------

MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "lh_harness" / "model_only_env.py"

STDLIB_NAMES = frozenset(sys.stdlib_module_names)


def _module_imports() -> list[str]:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def test_the_module_imports_nothing_from_the_harness() -> None:
    for name in _module_imports():
        assert not name.startswith("lh_harness")
        assert not name.startswith("..")
        assert not name.startswith(".")


def test_the_module_uses_the_standard_library_only() -> None:
    for name in _module_imports():
        root = name.split(".")[0]
        assert root in STDLIB_NAMES, root


def test_the_module_never_strips_a_v1_suffix_from_the_url() -> None:
    """The M1 guard: the ``/v1`` rule belongs to the adapter, not here.

    ``ANTHROPIC_BASE_URL`` is the listener URL AS GIVEN.  The adapter drops a
    trailing ``/v1`` (its own rule); the listener has no ``/v1`` and this
    module does not look.  A module that copied the adapter's rule would never
    be caught by the URL tests alone -- the listener URL grammar admits no
    path, so every URL this function accepts is already free of ``/v1``.

    The rule is therefore pinned on the CODE.  A docstring is allowed to NAME
    the rule it does not apply, so the docstrings are skipped; every other
    string constant and every call in the module is checked.
    """
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))

    docstring_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstring_nodes.add(id(body[0].value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstring_nodes:
                continue  # a docstring may name the rule it does not apply
            assert "/v1" not in node.value, "the module must not strip a /v1 suffix"

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            assert name not in ("removesuffix", "rstrip"), (
                "the module must not rewrite the URL"
            )


def test_a_url_ending_in_v1_is_refused_rather_than_rewritten(tmp_path: Path) -> None:
    """The same rule at the call boundary: a ``/v1`` URL is refused, not trimmed.

    A caller that passes the adapter's own URL shape gets an error instead of
    a silently rewritten value, so the ``/v1`` rule can never leak in from the
    adapter.
    """
    with pytest.raises(ValueError):
        worker_env(
            listener_url="http://127.0.0.1:24000/v1",
            python_path=str(tmp_path / "made-up-site"),
            role=ROLE,
            tmp_dir=str(tmp_path / "made-up-tmp"),
        )


def test_the_module_reads_no_environment_at_import() -> None:
    """A clean child imports the module with an EMPTY environment.

    The child gets exactly one variable, PYTHONPATH, so it can find this
    checkout's own src tree; every other variable is absent.  If the module
    read the environment (or any file) while being imported, the child would
    fail, or the module would carry a value that came from the service's own
    environment.
    """
    src = str(MODULE_PATH.parents[1])
    result = subprocess.run(
        [
            sys.executable,
            "-s",
            "-c",
            "import lh_harness.model_only_env as m;"
            "assert m.PLACEHOLDER == 'relay-placeholder';"
            "assert len(m.ENV_NAMES) == 10",
        ],
        env={"PYTHONPATH": src},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
