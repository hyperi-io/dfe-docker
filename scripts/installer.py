#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         scripts/installer.py
#  Purpose:      The dfe-docker image's entrypoint: set up and keep a folder a plain `docker compose` runs the DFE stack from
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Set up and keep a folder that a plain `docker compose up -d` runs the DFE stack from.

The dfe-docker image runs this with the folder mounted at /dfe:

  docker run --rm -v "${PWD}:/dfe" ghcr.io/hyperi-io/dfe-docker init [--profile <name>]
  docker compose up -d

`init` copies the image's tree into an empty folder, mints .env and env/ with init.py, pins the profile and the stack with quickstart.py and stack.py as `make up` does, then writes the compose settings below. On a folder that already holds an install it refuses unless `--upgrade`, which copies the tree again, re-pins the stack and keeps every secret and setting. The stack is `--stack`, else the one the image was built for: a release's version tag pins the stack that release was cut against. `latest` takes the newest published stack.

The compose settings are a block at the end of .env, between two marker lines, which `apply` rewrites. It holds what make otherwise hands compose: what `make print-compose-env` prints, .tmp/profile.env, COMPOSE_FILE and COMPOSE_PROFILES. A plain `docker compose up` starts every service in an active compose profile, where make names the services it starts, so the chain ends with .tmp/docker-compose.image.yml. That fragment moves each service the profile does not start and none of its services depends on out of the active profiles. The block is checked by asking a plain `docker compose config --services` for exactly the services `make ci` names and their dependencies. .env is put back when it answers anything else.

`apply` rewrites the block after an edit to the settings above it or after dfe-engine has declared or removed a per-source instance. `login` prints the access summary. `certs` mints the console TLS certificate. `demo` and `demo-stop` run `make demo-run` and `make demo-stop` against the running stack. Both need the Docker socket and the folder mounted at its own path, because compose hands the Docker host the bind-mount paths it sees. `demo` also joins the stack's network, where its row counts reach ClickHouse.

Two phases. The image's copy checks the mount, takes on the owner of the folder so a Linux host gets files it owns, then copies the tree for `init`. Last it runs the folder's own copy, so a folder's code always drives that folder's files.

Exit codes:
  0  done
  1  a step failed, or the folder is not one this command can run in
  2  usage error
"""

import argparse
import contextlib
import filecmp
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

# Bytecode goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

import _stack_lock  # noqa: E402
import demo  # noqa: E402
import resolve_profile  # noqa: E402
import stack  # noqa: E402
from _common import (  # noqa: E402
    COMPOSE_FILE,
    DOTENV_FILE,
    PROFILE_MK,
    PROXY_TLS_KEY,
    REPO_ROOT,
    SERVICE_PROFILES_FILE,
    _dotenv_values,
    _parse_dotenv,
    write_dotenv,
)
from _registry import RegistryError  # noqa: E402

# The folder the commands work on, as the user mounts it
MOUNT = Path("/dfe")
# Set on the folder's own copy, which does the work
PHASE_KEY = "DFE_DOCKER_PHASE"
WORK_PHASE = "work"
# Set by the image build: the default stack `init` pins
STACK_KEY = "DFE_DOCKER_STACK"
# Set by the image build: the reference printed commands name
IMAGE_KEY = "DFE_DOCKER_IMAGE"
DEFAULT_IMAGE = "ghcr.io/hyperi-io/dfe-docker"
NEWEST_STACK = "latest"
DOCKER_SOCKET = Path("/var/run/docker.sock")

BLOCK_BEGIN = "## BEGIN dfe-docker: written by init and apply from the settings above. Edit those, then run apply"
BLOCK_END = "## END dfe-docker"
# The compose profile only `--profile '*'` activates
PARKED_PROFILE = "off"
OVERLAY = Path(".tmp") / "docker-compose.image.yml"
# The files the last copy of the tree installed, one to a line
INSTALLED_LIST = Path(".tmp") / "installed-files"
# Where an upgrade keeps the files it may replace until it finishes
KEPT_DIR = ".dfe-upgrade-kept"
# What a restore from an earlier run's backup replaces goes to a folder of this name and the time
REPLACED_PREFIX = ".dfe-upgrade-replaced-"
# What init writes beside the tree, so a failed upgrade puts it back too
_WRITTEN_BY_INIT = (
    Path(".env"),
    Path(".tmp"),
    Path("env"),
    Path("access-summary.md"),
    Path(stack.UPDATE_PENDING_NAME),
)
# The COMPOSE_FILE separator, also set in .env for Windows
PATH_SEPARATOR = ":"
COMPOSE_TIMEOUT_SECONDS = 120
# How mountinfo escapes a space, tab, newline or backslash
_MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")
# What a file manager leaves in a folder it only opened
_FILE_MANAGER_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


class InstallerError(Exception):
    """A step that could not be done, with what to do about it."""


def _become_owner(*, groups: Sequence[int], target: Path) -> None:
    """Take on the user and group that own `target`, adding `groups`, so what this writes there is theirs.

    A folder root owns, as Docker Desktop can present a mount, keeps root.
    """
    if os.geteuid() != 0:
        return
    owner = target.stat()
    if owner.st_uid == 0:
        return
    os.setgroups(sorted({owner.st_gid, *groups}))
    os.setgid(owner.st_gid)
    os.setuid(owner.st_uid)


def _block_lines() -> tuple[list[str], set[str]]:
    """The block for the settings in .env, and the services a plain `docker compose up` must start with it."""
    printed = parse_settings(text=_make(args=["print-compose-env"], capture=True))
    for key in ("COMPOSE_FILE", "COMPOSE_PROFILES"):
        if key not in printed:
            raise InstallerError(f"`make print-compose-env` printed no {key!r}")
    profile_env = (
        PROFILE_MK.with_name(resolve_profile.PROFILE_ENV_NAME)
        .read_text(encoding="utf-8")
        .splitlines()
    )
    resolved = _parse_dotenv(text="\n".join(profile_env))
    services = resolved.get("DFE_SERVICES", "").split()
    if not (services):
        raise InstallerError(
            ".tmp/profile.env names no DFE_SERVICES, so which services run is unknown"
        )
    derived = {
        key: value for key, value in printed.items() if not (key.startswith("COMPOSE_"))
    }
    # Derived values arrive the way make exports them
    env = {
        key: value
        for key, value in os.environ.items()
        if not (key.startswith("COMPOSE_"))
    }
    env |= resolved | derived
    files = [name for name in printed["COMPOSE_FILE"].split(PATH_SEPARATOR) if name]
    base = [name for name in printed["COMPOSE_PROFILES"].split(",") if name]

    # Naming services, as make ci does, pulls in dependencies
    started = _model(env=env, files=files, profiles=base, services=services)
    profiles = sorted(
        set(base)
        | {name for service in started.values() for name in service.get("profiles", [])}
    )
    active = _model(env=env, files=files, profiles=profiles)
    parked = sorted(set(active) - set(started))
    overlay = REPO_ROOT / OVERLAY
    if parked:
        overlay.write_text(
            _parked_overlay(services=parked), encoding="utf-8", newline="\n"
        )
        files.append(OVERLAY.as_posix())
    else:
        overlay.unlink(missing_ok=True)
    lines = [
        *profile_env,
        *[f"{key}={value}" for key, value in derived.items()],
        f"COMPOSE_PATH_SEPARATOR={PATH_SEPARATOR}",
        f"COMPOSE_FILE={PATH_SEPARATOR.join(files)}",
        f"COMPOSE_PROFILES={','.join(profiles)}",
    ]
    return lines, set(started)


def _bootstrap(*, args: argparse.Namespace, argv: Sequence[str]) -> int:
    """Check the folder, become its owner, copy the tree for init, then run the folder's own copy."""
    image = _image()
    demo = args.command in ("demo", "demo-stop")
    target = Path.cwd() if demo else MOUNT
    is_mounted = mounted(
        mountinfo=Path("/proc/self/mountinfo").read_text(encoding="utf-8"),
        path=target,
    )
    if not (is_mounted):
        hint = (
            demo_command(command=args.command, image=image)
            if demo
            else run_command(args=[args.command], image=image)
        )
        raise InstallerError(f"no folder is mounted at {str(target)!r}. Run: {hint}")

    state = folder_state(target=target)
    if args.command == "init":
        refused = refusal(image=image, state=state, upgrade=args.upgrade)
        reason = (refused) or (profile_refusal(name=args.profile, profiles=_profiles()))
        if reason:
            raise InstallerError(reason)
    elif state != "install":
        raise InstallerError(
            f"no DFE install here. Run: {run_command(args=['init'], image=image)}"
        )
    groups = (
        _check_demo(command=args.command, image=image, target=target) if demo else []
    )

    _become_owner(groups=groups, target=target)
    if args.command != "init":
        return _run_copy(argv=argv, image=image, target=target)
    _say(
        msg=f"{'Upgrading' if args.upgrade else 'Setting up'} the DFE install in this folder"
    )
    if state == "install":
        return _upgrade(argv=argv, image=image, target=target)
    _copy_tree(target=target)
    code = _run_copy(argv=argv, image=image, target=target)
    if code != 0:
        _empty(target=target)
        _say(msg="init did not finish, so the folder is empty again")
    return code


def _check_demo(*, command: str, image: str, target: Path) -> list[int]:
    """Refuse a demo run without the socket or with the folder off its own path, and return the groups that reach the daemon."""
    hint = demo_command(command=command, image=image)
    if not (DOCKER_SOCKET.exists()):
        raise InstallerError(
            f"{command} drives the stack through the Docker socket. Run: {hint}"
        )
    held = _host_path(target=target)
    if held and held != str(target):
        raise InstallerError(
            f"{command} needs the folder mounted at {held!r}, the path the Docker host holds it by, "
            f"because compose hands the host the paths it sees. Run: {hint}"
        )
    return _socket_groups()


def _copy_tree(*, target: Path) -> None:
    """Copy this tree into the folder, removing what the last copy installed and this one does not ship."""
    for name in _stale_files(target=target):
        (target / name).unlink(missing_ok=True)
        _prune_emptied(keep=set(), path=target / name, target=target)
    for entry in sorted(REPO_ROOT.iterdir()):
        destination = target / entry.name
        if entry.is_dir():
            shutil.copytree(entry, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(entry, destination)
    listed = target / INSTALLED_LIST
    listed.parent.mkdir(exist_ok=True)
    listed.write_text(
        "".join(f"{name.as_posix()}\n" for name in _tree_files(root=REPO_ROOT)),
        encoding="utf-8",
    )


def _demo(*, command: str, image: str) -> None:
    """Run `make demo-run` or `make demo-stop` against the running stack, then rewrite the block for the instances it changed."""
    if command == "demo":
        running = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "quickstart.py"), "running"],
            check=False,
            cwd=REPO_ROOT,
        )
        if running.returncode != 0:
            raise InstallerError(
                "the stack is not running here. Start it with `docker compose up -d`, then run demo again"
            )
    try:
        with _settings_only():
            if command == "demo":
                _make(args=["demo-run"], env=_join_stack())
            else:
                _make(args=["demo-stop"])
    finally:
        _write_block()
    if command == "demo":
        _say(
            msg="The stream runs until demo-stop, which `docker compose down` needs first: "
            + demo_command(command="demo-stop", image=image)
        )


def _empty(*, target: Path) -> None:
    """Remove everything in a folder this run found empty."""
    for entry in target.iterdir():
        if entry.is_dir() and not (entry.is_symlink()):
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _exit_on_signal(signum: int, _frame: FrameType | None) -> None:
    # A second signal must not cut the restore short
    signal.signal(signum, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def _host_path(*, target: Path) -> str:
    """The path the Docker host holds the folder this container sees at `target` by, empty when the daemon cannot say."""
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{json .Mounts}}", socket.gethostname()],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=COMPOSE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        return ""
    try:
        mounts = json.loads(result.stdout)
    except json.JSONDecodeError:
        return ""
    for mount in mounts if isinstance(mounts, list) else []:
        if isinstance(mount, dict) and mount.get("Destination") == str(target):
            return str(mount.get("Source", ""))
    return ""


def _image() -> str:
    """The image reference the printed commands name."""
    return (os.environ.get(IMAGE_KEY, "").strip()) or (DEFAULT_IMAGE)


def _init(*, args: argparse.Namespace, image: str) -> None:
    """Mint .env and env/, pin the profile and the stack as `make up` does, then write the compose settings."""
    _script(args=["init.py"])
    requested = (
        (args.stack.strip())
        or (os.environ.get(STACK_KEY, "").strip())
        or (NEWEST_STACK)
    )
    requested_from = (
        "given"
        if args.stack.strip()
        else ("image default" if os.environ.get(STACK_KEY, "").strip() else "newest")
    )
    with _settings_only():
        # quickstart.py's own default names a first install's stack
        fresh = requested == NEWEST_STACK and not (args.upgrade)
        version = "" if fresh else stack._stack_version(requested=requested)
        default = _make(args=["-s", "print-default-profile"], capture=True).strip()
        _script(
            args=[
                "quickstart.py",
                "prepare",
                "up",
                "--caller",
                "init",
                "--default-profile",
                default,
                "--profile",
                args.profile,
                "--version",
                version,
                "--version-from",
                requested_from,
            ]
        )
    _write_block()
    _script(
        args=["creds.py", "--write"],
        env={**os.environ, "DFE_CREDS_COMMAND": login_command(image=image)},
    )
    _say(msg="Start the stack in this folder with: docker compose up -d")
    _say(
        msg=f"Show the admin password on a terminal with: {login_command(image=image)}"
    )


def _join_stack() -> dict[str, str]:
    """Put this container on the stack's network and return the environment that points the demo's row counts at ClickHouse there.

    The counts dial ClickHouse's published port on localhost, which in a container is the container itself. A CLICKHOUSE_URL in .env or the environment is kept.
    """
    settings = _dotenv_values()
    from_environment = os.environ.get("CLICKHOUSE_URL", "").strip()
    from_settings = settings.get("CLICKHOUSE_URL", "").strip()
    if (from_environment) or (from_settings):
        return dict(os.environ)
    network = demo._network(service=demo.RECEIVER_SERVICE)
    joined = subprocess.run(
        ["docker", "network", "connect", network, socket.gethostname()],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=COMPOSE_TIMEOUT_SECONDS,
    )
    if joined.returncode != 0 and "already exists" not in joined.stderr:
        raise InstallerError(
            f"cannot join the stack's network {network!r}: {joined.stderr.strip()}"
        )
    return {**os.environ, "CLICKHOUSE_URL": in_stack_clickhouse(settings=settings)}


def _make(
    *, args: Sequence[str], capture: bool = False, env: Mapping[str, str] | None = None
) -> str:
    """Run one make goal in the tree and return what it printed when captured.

    Console TLS stays off here unless the folder's .env turns it on. A plain `docker compose up` chains no TLS fragment and `init` mints no certificate, so make's own default would print a chain the folder cannot start.
    """
    environment = dict(os.environ if env is None else env)
    environment.setdefault(PROXY_TLS_KEY, "false")
    return _run(
        args=["make", "--no-print-directory", *args], capture=capture, env=environment
    ).stdout


def _model(
    *,
    env: Mapping[str, str],
    files: Sequence[str],
    profiles: Sequence[str],
    services: Sequence[str] = (),
) -> dict:
    """The services of the compose model the files resolve to with these profiles, only `services` and their dependencies when it names some."""
    args = ["docker", "compose"]
    args += [arg for name in files for arg in ("-f", name)]
    args += [arg for name in profiles for arg in ("--profile", name)]
    args += ["config", "--format", "json", *services]
    out = _run(args=args, capture=True, env=env, timeout=COMPOSE_TIMEOUT_SECONDS).stdout
    try:
        model = json.loads(out)
    except json.JSONDecodeError as error:
        raise InstallerError(
            f"`docker compose config` returned no model: {error}"
        ) from error
    found = model.get("services", {}) if isinstance(model, dict) else {}
    return found if isinstance(found, dict) else {}


def _parked_overlay(*, services: Sequence[str]) -> str:
    """The compose fragment that moves each of `services` out of every profile a plain `docker compose up` activates."""
    lines = [
        "# Generated by scripts/installer.py from the resolved profile. Not committed.",
        "# Each service here is one the profile does not start and none of its services",
        f"# depends on, moved to the `{PARKED_PROFILE}` profile so a plain `docker compose up`",
        "# leaves it alone.",
        "services:",
    ]
    for service in sorted(services):
        lines += [f"  {service}:", f'    profiles: !override ["{PARKED_PROFILE}"]']
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    """The command line of the image's entrypoint."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        prog="dfe-docker",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="set up an empty folder, or --upgrade one")
    init.add_argument(
        "--profile",
        default="",
        help="the service profile, `make up`'s default when none is set",
    )
    init.add_argument(
        "--stack", default="", help="the stack to pin: X.Y.Z[-rc.N], latest or rc"
    )
    init.add_argument(
        "--upgrade",
        action="store_true",
        help="copy the tree again and re-pin an install, keeping its secrets and settings",
    )
    commands.add_parser(
        "apply",
        help="rewrite the compose settings after an edit to .env or a source change",
    )
    commands.add_parser(
        "login", help="print the access summary, the password on a terminal only"
    )
    commands.add_parser(
        "certs", help="mint the console TLS certificate DFE_PROXY_TLS=true needs"
    )
    commands.add_parser(
        "demo", help="stream the demo's syslog through the running stack"
    )
    commands.add_parser("demo-stop", help="remove everything the demo put in")
    return parser


def _profiles() -> list[str]:
    """The profile names this tree's service_profiles.yaml declares, read with the resolver's own parser."""
    parsed = resolve_profile.parse_yaml(
        text=SERVICE_PROFILES_FILE.read_text(encoding="utf-8")
    )
    profiles = parsed.get(resolve_profile.PROFILE_LIST_YAML_FIELD)
    return list(profiles) if isinstance(profiles, dict) else []


def _run(
    *,
    args: Sequence[str],
    capture: bool = False,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one command in the tree, raising with its output when it fails."""
    result = subprocess.run(
        list(args),
        capture_output=capture,
        check=False,
        cwd=REPO_ROOT,
        encoding="utf-8",
        env=dict(os.environ if env is None else env),
        errors="replace",
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        detail = ((result.stderr) or ("")).strip() if capture else ""
        raise InstallerError(
            f"`{' '.join(args)}` failed (exit {result.returncode})"
            + (f": {detail}" if detail else ", see above")
        )
    return result


def _prune_emptied(*, keep: set[Path], path: Path, target: Path) -> None:
    """Remove the directories under `target` that removing `path` left empty, sparing `keep`."""
    for parent in path.parents:
        if parent == target or parent in keep:
            return
        try:
            parent.rmdir()
        except OSError:
            return


def _run_copy(*, argv: Sequence[str], image: str, target: Path) -> int:
    """Run the folder's own copy of this script, returning its exit code."""
    home = tempfile.mkdtemp(prefix="dfe-home-")
    try:
        with subprocess.Popen(
            [sys.executable, str(target / "scripts" / Path(__file__).name), *argv],
            cwd=target,
            env={**os.environ, "HOME": home, PHASE_KEY: WORK_PHASE, IMAGE_KEY: image},
            # A session of its own, so one kill reaches all it starts and a prompt can still read the terminal
            start_new_session=True,
        ) as child:
            try:
                return child.wait()
            except BaseException:
                # make, compose and stack.py outlive a killed parent and write over a restore
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                raise
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _say(*, msg: str) -> None:
    """One line of progress for the person who ran the image."""
    print(msg, flush=True)


def _script(*, args: Sequence[str], env: Mapping[str, str] | None = None) -> None:
    """Run one of the tree's scripts."""
    _run(
        args=[sys.executable, str(REPO_ROOT / "scripts" / args[0]), *args[1:]],
        env=env,
    )


@contextlib.contextmanager
def _settings_only() -> Iterator[str]:
    """Hold .env without the block while the body runs, so no value the last run derived feeds this one.

    Yields what .env held before, and puts it back when the body raises.
    """
    before = DOTENV_FILE.read_text(encoding="utf-8")
    settings = strip_block(text=before)
    if settings != before:
        write_dotenv(path=DOTENV_FILE, text=settings)
    try:
        yield before
    except BaseException:
        write_dotenv(path=DOTENV_FILE, text=before)
        raise


def _stale_files(*, target: Path) -> list[Path]:
    """Return what the last copy installed that this tree no longer ships, nothing when it left no list."""
    listed = target / INSTALLED_LIST
    if not (listed.is_file()):
        return []
    installed = {
        Path(line) for line in listed.read_text(encoding="utf-8").splitlines() if line
    }
    return sorted(
        name
        for name in installed - set(_tree_files(root=REPO_ROOT))
        if not (name.is_absolute() or ".." in name.parts)
    )


def _tree_files(*, root: Path) -> list[Path]:
    """Return every file and link under `root`, relative to it."""
    return sorted(
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_symlink() or not (path.is_dir())
    )


def _upgrade(*, argv: Sequence[str], image: str, target: Path) -> int:
    """Run the upgrade under the folder's stack lock, refused while something else holds it."""
    name = _stack_lock.LOCK_FILENAME
    unmade = not ((target / name).exists())
    with contextlib.ExitStack() as holding:
        try:
            held = holding.enter_context(_stack_lock.stack_lock(directory=target))
        except OSError as error:
            _say(
                msg=f"warning: cannot lock {name} ({error.strerror}), so run nothing else on this folder until the upgrade ends"
            )
            # The copy would fail on the same call, so it is told the lock is held
            os.environ[_stack_lock.HELD_ENV] = "1"
            holding.callback(os.environ.pop, _stack_lock.HELD_ENV, None)
        else:
            if not (held):
                raise InstallerError(
                    f"another upgrade, `make demo`, `make ci`, a proof or an update holds {name}, so nothing was changed"
                )
            if unmade:
                _say(
                    msg=f"warning: this folder had no {name}, so run nothing else on it until the upgrade ends"
                )
        return _replace_tree(argv=argv, image=image, target=target)


def _replace_tree(*, argv: Sequence[str], image: str, target: Path) -> int:
    """Copy the tree in and run it, putting the folder back as it was unless both succeed."""
    touched = _upgrade_paths(target=target)
    # In the folder, so a killed run leaves them for the next one to restore from
    kept = target / KEPT_DIR
    partial = kept.with_name(f"{kept.name}.partial")
    done = kept.with_name(f"{kept.name}.done")
    # What a kill left half made or half removed
    for leftover in (partial, done):
        shutil.rmtree(leftover, ignore_errors=True)
    earlier = kept.is_dir()
    if not (earlier):
        partial.mkdir(mode=0o700)
        for name in touched:
            # The directories that stood are kept too, so a restore prunes only new ones
            for parent in name.parents:
                if (target / parent).is_dir():
                    (partial / parent).mkdir(exist_ok=True, parents=True)
            if (target / name).is_file():
                (partial / name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copy2(target / name, partial / name)
        partial.rename(kept)
    saved = _tree_files(root=kept)
    stood = {
        target / path.relative_to(kept) for path in kept.rglob("*") if path.is_dir()
    }
    # An earlier run's backup may be older than what the folder holds now
    aside = (
        _set_aside(kept=kept, names={*touched, *saved}, target=target)
        if earlier
        else None
    )
    code = 1
    # `docker stop` sends SIGTERM, which skips `finally` unless it raises
    on_term = signal.signal(signal.SIGTERM, _exit_on_signal)
    on_int = signal.getsignal(signal.SIGINT)
    try:
        _copy_tree(target=target)
        code = _run_copy(argv=argv, image=image, target=target)
    finally:
        # A second Ctrl-C would leave the folder half restored
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if code != 0:
            # init mints new files under env/, which only a second look finds
            for name in {*touched, *_upgrade_paths(target=target)} - set(saved):
                if (target / name).is_file():
                    (target / name).unlink()
                    _prune_emptied(keep=stood, path=target / name, target=target)
            for name in saved:
                (target / name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copy2(kept / name, target / name)
            _say(
                msg="the upgrade did not finish, so the folder is as it was"
                + (
                    f" before the earlier one. What it held when this one started is in {aside.name}/"
                    if aside
                    else ""
                )
            )
        elif aside:
            shutil.rmtree(aside)
        # A kill part way through a removal must not leave part of a backup under its name
        kept.rename(done)
        shutil.rmtree(done)
        signal.signal(signal.SIGINT, on_int)
        signal.signal(signal.SIGTERM, on_term)
    return code


def _upgrade_paths(*, target: Path) -> list[Path]:
    """Return every file an upgrade may write or remove, relative to `target`."""
    paths = {*_tree_files(root=REPO_ROOT), *_stale_files(target=target)}
    for name in _WRITTEN_BY_INIT:
        if (target / name).is_dir():
            paths |= {name / held for held in _tree_files(root=target / name)}
        else:
            paths.add(name)
    return sorted(paths)


def _set_aside(*, kept: Path, names: set[Path], target: Path) -> Path | None:
    """Copy each file of `names` that a restore from `kept` would replace or remove into a dated folder, None when none differs."""
    differing = [
        name
        for name in sorted(names)
        if (target / name).is_file()
        and not (
            (kept / name).is_file()
            and filecmp.cmp(target / name, kept / name, shallow=False)
        )
    ]
    if not (differing):
        return None
    aside = target / f"{REPLACED_PREFIX}{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
    aside.mkdir(mode=0o700)
    for name in differing:
        (aside / name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(target / name, aside / name)
    return aside


def _socket_groups() -> list[int]:
    """The Docker socket's group where that group may use it, so the folder's owner reaches the daemon."""
    info = DOCKER_SOCKET.stat()
    group_rw = stat.S_IRGRP | stat.S_IWGRP
    return [info.st_gid] if (info.st_mode & group_rw) == group_rw else []


def _work(*, args: argparse.Namespace) -> int:
    """Run one command on the tree this copy lives in."""
    image = _image()
    if args.command == "init":
        _init(args=args, image=image)
    elif args.command == "apply":
        _write_block()
        _say(msg="Bring the stack in line with: docker compose up -d --remove-orphans")
    elif args.command == "login":
        _script(
            args=["creds.py"],
            env={**os.environ, "DFE_CREDS_COMMAND": login_command(image=image)},
        )
    elif args.command == "certs":
        _make(args=["certs"])
    else:
        _demo(command=args.command, image=image)
    return 0


def _write_block() -> None:
    """Rewrite the compose settings in .env, putting .env back when a plain `docker compose` would start anything else."""
    with _settings_only() as before:
        lines, wanted = _block_lines()
        write_dotenv(path=DOTENV_FILE, text=with_block(lines=lines, text=before))
        # Only what a shell carries, so compose reads .env alone
        shell = {
            key: os.environ[key]
            for key in ("DOCKER_HOST", "HOME", "PATH")
            if key in os.environ
        }
        listed = _run(
            args=["docker", "compose", "config", "--services"],
            capture=True,
            env=shell,
            timeout=COMPOSE_TIMEOUT_SECONDS,
        ).stdout
        got = set(listed.split())
        if got != wanted:
            missing = ", ".join(sorted(wanted - got))
            extra = ", ".join(sorted(got - wanted))
            raise InstallerError(
                "a plain `docker compose up` would not start what the profile starts. "
                f"Missing: {(missing) or ('none')}. "
                f"Extra: {(extra) or ('none')}"
            )
    _say(
        msg=f"Wrote the compose settings into .env: `docker compose up -d` starts {len(wanted)} services"
    )


def demo_command(*, command: str = "demo", image: str) -> str:
    """The `docker run` for `demo` or `demo-stop`: the Docker socket, and the folder at its own path."""
    return (
        'docker run --rm -v "${PWD}:${PWD}" -w "${PWD}" '
        f"-v /var/run/docker.sock:/var/run/docker.sock {image} {command}"
    )


def folder_state(*, target: Path) -> str:
    """`install` when the folder holds one, `empty` when it holds nothing but what a desktop's file manager leaves, else `other`."""
    if ((target / DOTENV_FILE.name).is_file()) or (
        (target / COMPOSE_FILE.name).is_file()
    ):
        return "install"
    held = [
        entry for entry in target.iterdir() if entry.name not in _FILE_MANAGER_FILES
    ]
    return "other" if held else "empty"


def in_stack_clickhouse(*, settings: Mapping[str, str]) -> str:
    """The ClickHouse HTTP address the stack's own services dial, as docker-compose.yml builds it for dfe-loader."""
    host = (settings.get("CLICKHOUSE_HOST", "").strip()) or ("clickhouse")
    port = (settings.get("CLICKHOUSE_EXTERNAL_HTTP_PORT", "").strip()) or ("8123")
    return f"http://{host}:{port}"


def login_command(*, image: str) -> str:
    """The `docker run` that prints the access summary, the admin password included, on a terminal."""
    return f'docker run --rm -t -v "${{PWD}}:/dfe" {image} login'


def mounted(*, mountinfo: str, path: Path) -> bool:
    """Whether /proc/self/mountinfo lists `path` as a mount point."""

    def unescape(match: re.Match[str]) -> str:
        return chr(int(match[1], 8))

    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        point = _MOUNTINFO_ESCAPE.sub(unescape, fields[4])
        if point == str(path):
            return True
    return False


def parse_settings(*, text: str) -> dict[str, str]:
    """The KEY=value lines `make print-compose-env` prints, in order."""
    settings = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not (key.startswith("#")):
            settings[key.strip()] = value.strip()
    return settings


def profile_refusal(*, name: str, profiles: Sequence[str]) -> str:
    """Why `name` is not a profile this tree runs, empty when it is or none is named."""
    if not (name) or (name in profiles):
        return ""
    return f"no profile {name!r}. Choose one of: {', '.join(profiles)}"


def refusal(*, image: str, state: str, upgrade: bool) -> str:
    """Why `init` cannot run on a folder in this state, empty when it can."""
    if state == "install" and not (upgrade):
        return (
            "this folder already holds a DFE install. To move it to this image's stack "
            "and keep its secrets and settings, run: "
            + run_command(args=["init", "--upgrade"], image=image)
        )
    if state != "install" and upgrade:
        return "there is no install here to upgrade. Run: " + run_command(
            args=["init"], image=image
        )
    if state == "other":
        return "this folder is not empty. Run init in an empty folder, so nothing in it is overwritten"
    return ""


def run_command(*, args: Sequence[str], image: str) -> str:
    """The `docker run` that runs one command of the image against the folder in the current directory."""
    return " ".join(['docker run --rm -v "${PWD}:/dfe"', image, *args])


def strip_block(*, text: str) -> str:
    """Return .env text without the block init and apply write, refusing a block that has lost its end marker."""
    lines = text.splitlines()
    if BLOCK_BEGIN not in lines:
        return text
    start = lines.index(BLOCK_BEGIN)
    if BLOCK_END not in lines[start:]:
        raise InstallerError(
            f".env holds the line {BLOCK_BEGIN!r} and not {BLOCK_END!r} after it. "
            "Delete the block from that line down, then run apply"
        )
    end = lines.index(BLOCK_END, start)
    # The blank line with_block puts before the block goes with it
    head = lines[:start]
    while head and not (head[-1].strip()):
        head.pop()
    kept = head + lines[end + 1 :]
    while kept and not (kept[-1].strip()):
        kept.pop()
    return "\n".join(kept) + "\n" if kept else ""


def with_block(*, lines: Sequence[str], text: str) -> str:
    """Return .env text with the block holding `lines` at its end, after one blank line."""
    return (
        strip_block(text=text)
        + "\n"
        + "\n".join([BLOCK_BEGIN, *lines, BLOCK_END])
        + "\n"
    )


def main(*, argv: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(given)
    try:
        if os.environ.get(PHASE_KEY) == WORK_PHASE:
            return _work(args=args)
        return _bootstrap(args=args, argv=given)
    except (
        InstallerError,
        OSError,
        RegistryError,
        demo.DemoError,
        stack.StackError,
        subprocess.TimeoutExpired,
    ) as error:
        print(f"{args.command}: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
