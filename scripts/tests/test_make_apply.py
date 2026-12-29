#  Project:      dfe-docker
#  File:         tests/test_make_apply.py
#  Purpose:      Assert what the start and apply goals run
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The commands `make apply` and the start goals run, in a copy of the Makefile.

These goals include .tmp/profile.mk, which scripts/resolve_profile.py writes from the real profiles and the engine's instance index. A stand-in resolver writes a fixed one instead, so what is asserted is the Makefile's own wiring: apply removes the instance containers the fragment no longer declares before it recreates anything, against the same compose project. It then hands a running collector the CPU limits it re-resolved. A start goal on a checkout with no .env has it minted before its first compose call.
"""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

import demo
import seed

REPO_ROOT = Path(__file__).resolve().parents[2]

# Written only when it differs, as the real resolver does: make re-reads a
# remade include, so rewriting it every run would never settle.
_RESOLVER = '''\
from pathlib import Path

target = Path(".tmp/profile.mk")
content = """\\
export PROFILE_FLAGS := --profile clickhouse
export DFE_SERVICES := dfe-loader dfe-transform-vrl-cisco-ios
export DFE_INSTANCES_RESOLVED := true
export DFE_AUTH_RESOLVED := false
export DFE_OTEL_RESOLVED := false
"""
if not target.is_file() or target.read_text(encoding="utf-8") != content:
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(content, encoding="utf-8")
'''

_PRUNE = "scripts/instances.py --prune"

# The same stack with the collector running
_COLLECTOR_RESOLVER = _RESOLVER.replace(
    "DFE_OTEL_RESOLVED := false", "DFE_OTEL_RESOLVED := true"
)


def _copy_makefile(*, resolver: str, root: Path) -> Path:
    """The Makefile, one stand-in resolver, the network precheck and no .env."""
    shutil.copy(REPO_ROOT / "Makefile", root / "Makefile")
    (root / "scripts").mkdir()
    (root / "scripts" / "resolve_profile.py").write_text(
        resolver, encoding="utf-8", newline="\n"
    )
    # The goals that reuse a live network run it while make parses, and a precheck that cannot run refuses the start.
    # `ci` takes the stack lock before anything else it runs
    for name in ("_stack_lock.py", "proxy_tls.py"):
        shutil.copy(REPO_ROOT / "scripts" / name, root / "scripts" / name)
    return root


@pytest.fixture
def collector_checkout(tmp_path: Path) -> Path:
    """A checkout whose resolved stack runs the collector."""
    return _copy_makefile(resolver=_COLLECTOR_RESOLVER, root=tmp_path)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """The Makefile, a stand-in resolver, the network precheck and no .env."""
    return _copy_makefile(resolver=_RESOLVER, root=tmp_path)


def _make(
    *, args: list[str], cwd: Path, path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run make in the copied checkout, with ``path`` ahead of the caller's PATH."""
    dropped = (
        "DEV",
        "LIVE_ENGINE",
        "LIVE_UI",
        "LOCAL",
        "MAKEFLAGS",
        "MAKELEVEL",
        "MFLAGS",
        "SERVICES",
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DFE_") and key not in dropped
    }
    # About what apply recreates, not TLS, so a TLS stack on the host's daemon decides nothing
    environment["DFE_PROXY_TLS"] = "false"
    if path is not None:
        environment["PATH"] = f"{path}{os.pathsep}{environment['PATH']}"
    return subprocess.run(
        ["make", "--no-print-directory", *args],
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


def _dry_run(*, cwd: Path, args: list[str]) -> list[list[str]]:
    """The command lines one goal prints under -n, each split as the shell would."""
    result = _make(args=["-n", *args], cwd=cwd)
    assert result.returncode == 0, result.stderr
    return [shlex.split(line) for line in result.stdout.splitlines() if line.strip()]


def _index(lines: list[list[str]], *, starts: list[str], has: str = "") -> int:
    """Where the first line starting with ``starts`` (and carrying ``has``) is."""
    for number, tokens in enumerate(lines):
        if tokens[: len(starts)] == starts and (not has or has in tokens):
            return number
    raise AssertionError(f"no {' '.join(starts)} ... {has} line in {lines}")


@pytest.mark.parametrize("dev", ["", "1"])
def test_apply_prunes_the_same_project_before_it_recreates(
    checkout: Path, dev: str
) -> None:
    lines = _dry_run(cwd=checkout, args=["apply", "SERVICES=dfe-loader", f"DEV={dev}"])

    prune = _index(lines, starts=["python3", *_PRUNE.split()])
    up = _index(lines, starts=["docker", "compose"], has="up")
    assert prune < up
    compose_args = lines[up][2 : lines[up].index("up")]
    assert lines[prune][lines[prune].index("--") + 1 :] == compose_args


@pytest.mark.parametrize("dev", ["", "1"])
def test_a_bare_apply_prunes_and_recreates_nothing(checkout: Path, dev: str) -> None:
    # The engine names no command after a delete, and an up with no service
    # names recreates the whole stack.
    lines = _dry_run(cwd=checkout, args=["apply", f"DEV={dev}"])

    _index(lines, starts=["python3", *_PRUNE.split()])
    assert [tokens for tokens in lines if tokens[:2] == ["docker", "compose"]] == []


@pytest.mark.parametrize("dev", ["", "1"])
def test_a_bare_apply_prunes_the_project_a_named_one_does(
    checkout: Path, dev: str
) -> None:
    def prune_args(lines: list[list[str]]) -> list[str]:
        prune = lines[_index(lines, starts=["python3", *_PRUNE.split()])]
        return prune[prune.index("--") + 1 :]

    bare = _dry_run(cwd=checkout, args=["apply", f"DEV={dev}"])
    named = _dry_run(cwd=checkout, args=["apply", "SERVICES=dfe-loader", f"DEV={dev}"])

    assert prune_args(bare) == prune_args(named)


def test_a_bare_apply_prunes_against_the_profile_it_re_resolves(
    checkout: Path,
) -> None:
    # Written before the engine declared any instance, so it chains no fragment.
    (checkout / ".tmp").mkdir()
    (checkout / ".tmp" / "profile.mk").write_text(
        "export PROFILE_FLAGS := --profile clickhouse\n"
        "export DFE_SERVICES := dfe-loader\n"
        "export DFE_INSTANCES_RESOLVED := false\n",
        encoding="utf-8",
        newline="\n",
    )

    lines = _dry_run(cwd=checkout, args=["apply"])

    prune = lines[_index(lines, starts=["python3", *_PRUNE.split()])]
    assert ".tmp/docker-compose.instances.yml" in prune


def test_ps_checks_for_deleted_sources_against_the_project_apply_prunes(
    checkout: Path,
) -> None:
    def args_after(lines: list[list[str]], script: list[str]) -> list[str]:
        line = lines[_index(lines, starts=script)]
        return line[line.index("--") + 1 :]

    listed = _dry_run(cwd=checkout, args=["ps"])
    applied = _dry_run(cwd=checkout, args=["apply"])

    _index(listed, starts=["docker", "compose", "ps"])
    stale = ["python3", "scripts/instances.py", "--stale"]
    assert args_after(listed, stale) == args_after(
        applied, ["python3", *_PRUNE.split()]
    )


@pytest.mark.parametrize("goal", ["ci", "dev", "infra"])
def test_a_start_goal_mints_env_before_its_first_compose_call(
    checkout: Path, goal: str
) -> None:
    lines = _dry_run(cwd=checkout, args=[goal])

    init = _index(lines, starts=["python3", "scripts/init.py"])
    assert init < _index(lines, starts=["docker", "compose"])


@pytest.mark.parametrize("services", ["", "dfe-loader"])
def test_apply_hands_the_collector_the_limits_it_resolved(
    collector_checkout: Path, services: str
) -> None:
    # An instance added or removed moves the limits and compose recreates only on a change
    lines = _dry_run(cwd=collector_checkout, args=["apply", f"SERVICES={services}"])

    prune = _index(lines, starts=["python3", *_PRUNE.split()])
    refresh = _index(lines, starts=["docker", "compose"], has="otel-collector")
    assert prune < refresh
    assert lines[refresh][-4:] == ["up", "-d", "--no-deps", "otel-collector"]
    compose_args = lines[refresh][2 : lines[refresh].index("up")]
    assert lines[prune][lines[prune].index("--") + 1 :] == compose_args


def test_apply_leaves_a_stack_with_no_collector_alone(checkout: Path) -> None:
    lines = _dry_run(cwd=checkout, args=["apply", "SERVICES=dfe-loader"])

    assert not any("otel-collector" in tokens for tokens in lines)


# The demo's instance is resolved, and its fragment written, only while the engine declares it
_DEMO_RESOLVER = '''\
from pathlib import Path

declared = Path("demo-source").is_file()
fragment = Path(".tmp/docker-compose.instances.yml")
fragment.parent.mkdir(exist_ok=True, parents=True)
if declared:
    fragment.write_text("services: {}", encoding="utf-8")
else:
    fragment.unlink(missing_ok=True)
target = Path(".tmp/profile.mk")
content = f"""\\
export PROFILE_FLAGS := --profile clickhouse
export DFE_SERVICES := dfe-loader{" dfe-transform-elastic-demo-syslog" if declared else ""}
export DFE_INSTANCES_RESOLVED := {str(declared).lower()}
export DFE_AUTH_RESOLVED := false
export DFE_OTEL_RESOLVED := false
"""
if not target.is_file() or target.read_text(encoding="utf-8") != content:
    target.write_text(content, encoding="utf-8")
'''

# demo.py --remove deletes the demo's sources through the engine
_DEMO_REMOVE = """\
from pathlib import Path

Path("demo-source").unlink(missing_ok=True)
"""


@pytest.mark.parametrize("goal", ["ci", "dev"])
def test_a_start_goal_over_the_demo_starts_what_the_demo_left(
    goal: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Only the make line's STACK_DOWN skips `down`
    monkeypatch.setenv("STACK_DOWN", "0")
    root = _copy_makefile(resolver=_DEMO_RESOLVER, root=tmp_path)
    shutil.copy(REPO_ROOT / "docker-compose.yml", root / "docker-compose.yml")
    shutil.copytree(REPO_ROOT / "compose", root / "compose")
    for name in (
        "build_dev_images",
        "creds",
        "dev_posture",
        "env_files",
        "init",
        "port_check",
        "post",
        "quickstart",
        "stack",
    ):
        (root / "scripts" / f"{name}.py").touch()
    (root / "scripts" / "demo.py").write_text(_DEMO_REMOVE, encoding="utf-8")
    (root / "demo-source").touch()
    docker = root / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(
        '#!/bin/sh\necho "$@ COMPOSE_FILE=$COMPOSE_FILE" >> docker.log\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)

    result = _make(args=[goal], cwd=root, path=docker.parent)

    assert result.returncode == 0, result.stderr
    calls = (root / "docker.log").read_text(encoding="utf-8").splitlines()
    assert any(" down " in call for call in calls)
    (up,) = [call for call in calls if " up -d " in call]
    assert "docker-compose.instances.yml" not in up
    assert " up -d dfe-loader COMPOSE_FILE=" in up


@pytest.mark.parametrize(
    ("goal", "passes"),
    [
        pytest.param("demo-stop", False, id="demo-stop"),
        pytest.param("down", True, id="down"),
        pytest.param("clean", True, id="clean"),
    ],
)
def test_a_demo_left_behind_fails_demo_stop_alone(
    checkout: Path, goal: str, passes: bool
) -> None:
    (checkout / "scripts" / "demo.py").write_text(
        "raise SystemExit(1)\n", encoding="utf-8"
    )
    docker = checkout / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text('#!/bin/sh\necho "$@" >> docker.log\n', encoding="utf-8")
    docker.chmod(0o755)

    result = _make(args=[goal], cwd=checkout, path=docker.parent)

    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    if passes:
        log = (checkout / "docker.log").read_text(encoding="utf-8")
        assert any(" down" in line for line in log.splitlines())


@pytest.mark.parametrize(
    ("left", "listing", "passes"),
    [
        pytest.param(
            "0123456789ab",
            "echo 0123456789ab",
            True,
            id="the-one-the-tick-could-not-remove",
        ),
        pytest.param(
            "ba9876543210", "echo 0123456789ab", False, id="one-started-since"
        ),
        pytest.param(
            "", "echo 0123456789ab", False, id="one-started-where-none-was-left"
        ),
        pytest.param("", "exit 1", False, id="containers-cannot-be-listed"),
    ],
)
def test_an_update_stays_up_for_a_demo_started_during_it(
    checkout: Path, left: str, listing: str, passes: bool
) -> None:
    docker = checkout / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(f"#!/bin/sh\n{listing}\n", encoding="utf-8")
    docker.chmod(0o755)

    args = ["demo-hold", "DFE_UPDATE_RUNNING=1", f"DFE_UPDATE_DEMO_LEFT={left}"]
    result = _make(args=args, cwd=checkout, path=docker.parent)

    assert (result.returncode == 0) is passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("goal", "kept"),
    [pytest.param("clean", False, id="clean"), pytest.param("down", True, id="down")],
)
def test_only_a_volume_wipe_removes_the_records_of_the_stack(
    checkout: Path, goal: str, kept: bool
) -> None:
    records = [
        checkout / path.relative_to(REPO_ROOT)
        for path in (demo.INSTALLED_FILE, seed.REFUSED_SOURCES_FILE)
    ]
    records.append(checkout / "env" / "dfe-loader.instances")
    for record in records:
        record.parent.mkdir(exist_ok=True, parents=True)
        record.touch()
    docker = checkout / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text('#!/bin/sh\necho "$@" >> docker.log\n', encoding="utf-8")
    docker.chmod(0o755)

    result = _make(args=[goal], cwd=checkout, path=docker.parent)

    assert result.returncode == 0, result.stderr
    assert [record.exists() for record in records] == [kept] * len(records)
    log = (checkout / "docker.log").read_text(encoding="utf-8")
    (down,) = [call.split() for call in log.splitlines() if " down " in call]
    wipes = {"-v", "--volumes"} & set(down)
    assert bool(wipes) is not kept
