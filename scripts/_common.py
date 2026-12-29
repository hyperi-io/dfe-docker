#  Project:      dfe-docker
#  File:         _common.py
#  Purpose:      Single source of truth for the repo resources.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Shared repo layout for the scripts/tooling.

Internal support module - imported by the runnable scripts, not executed directly. Resolves the repo root once and exposes the well-known file/dir locations the scripts read and write so every script agrees on where things live. Add further shared locations here, alphabetical by name.
"""

import contextlib
import datetime
import errno
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import typing
from pathlib import Path

# File to mark the root of the repository
_REPO_MARKER = "docker-compose.yml"


def __find_repo_root(*, marker: str = _REPO_MARKER) -> Path:
    """Return the nearest ancestor (inclusive) of this module containing marker."""
    current = Path(__file__).resolve()
    for candidate in (current, *current.parents):
        if (candidate / marker).exists():
            return candidate
    raise SystemExit(f"Could not locate repo root (no {marker!r} in any parent)")


# Basic constants
FALSY = {"", "0", "false", "no", "off"}

# The self test's switches, which `make ci` reads again before it settles an update
POST_ENABLED_KEY = "DFE_POST_ENABLED"
INGEST_ONLY_KEY = "DFE_POST_INGEST_ONLY"
# The services `make` was given in SERVICES, empty for the whole profile
POST_SERVICES_ENV = "DFE_POST_SERVICES"

# The key naming the address a BROWSER reaches this deployment on, and the values
# of it that resolve on the box the stack runs on and nowhere else.
EXTERNAL_ORIGIN_KEY = "DFE_EXTERNAL_ORIGIN"
# Console TLS: dfe-proxy's ports then answer https only while the engine's own port never serves TLS.
PROXY_TLS_KEY = "DFE_PROXY_TLS"
# The Makefile keeps the same list as LOOPBACK_ORIGINS, held equal by test_origin_guard.py.
LOOPBACK_ORIGINS = frozenset(
    {
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1",
        "https://127.0.0.1",
        "http://[::1]",
        "https://[::1]",
        "http://0.0.0.0",
        "https://0.0.0.0",
    }
)

# Every service profile, named for the tier dfe-engine runs as (`docker-<profile>`) and rendering its app config. slim is gRPC and single is Kafka
RENDERED_PROFILES = ("slim", "single")

# What a Kafka dfe-loader subscribes to when its config names no topics and no topic_regex (dfe-loader src/kafka/transport.rs LANDING_TOPIC_INCLUDE)
LOADER_DEFAULT_TOPIC_REGEX = "_(land|load)$"
# The Kafka group an app commits as, by its config directory
DEFAULT_GROUPS = {"loader": "dfe-loader", "archiver": "dfe-archiver"}

# Each app dfe-engine starts one container per source of, never as a profile's service, with the profile key that runs it and the variable resolve_profile.py writes the enabled apps to
FETCHER_SERVICE = "dfe-fetcher"
PER_SOURCE_APP_KEYS = {
    FETCHER_SERVICE: "fetcher_enabled",
    "dfe-transform-elastic": "transform_elastic_enabled",
    "dfe-transform-vector": "transform_vector_enabled",
    "dfe-transform-vrl": "transform_vrl_enabled",
}
PER_SOURCE_APPS_VAR = "DFE_PER_SOURCE_APPS"
# Shared-instance apps: one config, no generated instances
SHARED_SOURCE_APPS = frozenset({FETCHER_SERVICE})
# The engine's refusal for a source the shared app cannot take
SHARED_REFUSAL = "cannot share the one"
# A source's `transform.engine` runs the app this prefix names (dfe-engine appmgmt/catalogue.py TRANSFORM_SERVICE_PREFIX)
TRANSFORM_APP_PREFIX = "dfe-transform-"
# dfe-engine's rule for a source name (source/models.py _SOURCE_PATTERN and _SOURCE_MAX_LENGTH), which a per-source instance is named after
SOURCE_NAME = re.compile(r"[a-z]([a-z0-9-]*[a-z0-9])?")
SOURCE_NAME_MAX_LENGTH = 40

# The config file each app reads, by the manifest's `consumes.config`. Shared,
# because the resident service reads it at <mount>/<app>/ and a per-source
# instance at <mount>/<app>/<instance>/, and the two must name the same file.
SERVICE_CONFIG_FILE = {
    "dfe-archiver": "archiver.yaml",
    "dfe-fetcher": "fetcher.yaml",
    "dfe-loader": "loader.yaml",
    "dfe-receiver": "config.yaml",
    "dfe-transform-elastic": "config.yaml",
    "dfe-transform-vector": "config.yaml",
    "dfe-transform-vrl": "config.yaml",
}

# The variable naming the engine-rendered config each resident service reads.
# Compose runs `--config ${VAR:-<committed mount>}`, so an empty value reads the
# committed file and the file NAME in the rendered path is SERVICE_CONFIG_FILE.
SERVICE_TO_RENDERED_CONFIG_VAR = {
    "dfe-archiver": "DFE_ARCHIVER_CONFIG_FILE",
    "dfe-loader": "DFE_LOADER_CONFIG_FILE",
    "dfe-receiver": "DFE_RECEIVER_CONFIG_FILE",
}

# The suffix of the env file dfe-engine writes into env/ for one Compose service,
# `<app>` or `<app>-<instance>` (appmgmt/appconfig.py CUSTOM_ENV_SUFFIX).
CUSTOM_ENV_SUFFIX = ".custom.env"
# The env/<component>.env compose hands dfe-engine
ENGINE_COMPONENT = "engine"
# Set in a container on the stack's own network, no docker CLI
IN_STACK_KEY = "DFE_IN_STACK"

# The tags each published compose file moves on as an artifact
PUBLISHED_STACK_TAG = "compose"
PUBLISHED_DEMO_TAG = "demo"
# The secrets one-shot and its print-login arg
SECRETS_SERVICE = "secrets-init"
LOGIN_COMMAND = "login"
# Runs it with that arg, waiting on nothing, then removes it
LOGIN_VERB = f"run --rm {SECRETS_SERVICE} {LOGIN_COMMAND}"

# Repo constants
REPO_ROOT = __find_repo_root()
# Written by `make init` / `make up`: the launcher's copy of the access summary,
# both minted passwords in plaintext. Gitignored, 0600, meant to be deleted.
ACCESS_SUMMARY_FILE = REPO_ROOT / "access-summary.md"
CONFIG_DIR = REPO_ROOT / "config"
# Packs sit here: resources/demo and resources/demo-<pack>
DEMO_PACKS_ROOT = REPO_ROOT / "resources"
# A pack name becomes a project, container and OCI tag name
DEMO_PACK_NAME = re.compile(r"[a-z][a-z0-9]*(-[a-z0-9]+)*")
DEPLOYMENT_DIAL = REPO_ROOT / "deployment.yaml"
DEPLOYMENT_DIAL_TEMPLATE = REPO_ROOT / "deployment.example.yaml"
DOTENV_FILE = REPO_ROOT / ".env"
# Owner and group read it (a daemon install shares it through the checkout's group); others never.
# The per-service env/<service>.env files take the same mode.
DOTENV_MODE = 0o640
# The widest a shared checkout may grant: the daemon user and the operator both rewrite .env, so the group needs write too and others never get a bit
DOTENV_CEILING = 0o660
DOTENV_TEMPLATE = REPO_ROOT / ".env.example"
ENV_DIR = REPO_ROOT / "env"
ENV_TEMPLATE_DIR = REPO_ROOT / "env.example"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
# The run-once containers COMPOSE_FILE includes
COMPOSE_ONE_SHOTS_FILE = REPO_ROOT / "compose" / "one-shots.yml"
# The one-shot that checks an app's config before it starts is this prefix and the app's name
CONFIG_CHECK_PREFIX = "config-check-"
# The files COMPOSE_FILE extends or includes, never chained as an overlay
COMPOSE_PART_FILES = (
    REPO_ROOT / "compose" / "base.yml",
    REPO_ROOT / "compose" / "contract.yml",
    REPO_ROOT / "compose" / "dfe-app.yml",
    REPO_ROOT / "compose" / "envoy.yml",
    REPO_ROOT / "compose" / "kafka.yml",
    REPO_ROOT / "compose" / "limits.yml",
    REPO_ROOT / "compose" / "oauth2-proxy.yml",
    COMPOSE_ONE_SHOTS_FILE,
)
COMPOSE_LIVE_ENGINE_FILE = REPO_ROOT / "compose" / "live-engine.yml"
COMPOSE_LIVE_UI_FILE = REPO_ROOT / "compose" / "live-ui.yml"
# Written by resolve_profile.py on every make run that needs the stack and included by the Makefile, so deleting .tmp/ costs nothing
PROFILE_MK = REPO_ROOT / ".tmp" / "profile.mk"
# The ingest credential's token, which the scripts mint and no container reads: a key in an env file compose feeds a container changes that container's config hash, and a lost file is minted again
INGEST_TOKEN_FILE = REPO_ROOT / ".tmp" / "ingest-token"
RUST_BUILDER = REPO_ROOT / "docker" / "dfe-rust-builder.Dockerfile"
# The starter objects the seed targets create through the engine API, one directory per kind
SEED_DIR = REPO_ROOT / "resources" / "seed"
SERVICE_PROFILES_FILE = REPO_ROOT / "service_profiles.yaml"
# What a seed account's username loses in the env/engine.env key its password is recorded under
_SEED_KEY_STRIP = re.compile(r"[^A-Z0-9]")

# `${VAR:?message}` -- the form that makes an unset value abort the command
# instead of resolving to something silently wrong. `${VAR:-default}` is optional
# by construction and needs nothing from us.
_REQUIRED_VAR_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]*):\?")
# Enough to resolve interpolation: the limits read off the model do not depend on which image runs
_COMPOSE_PLACEHOLDER = "0.0.0-placeholder"


class ComposeConfigError(Exception):
    """Raised when `docker compose config` refuses the files or returns no model."""


# Levels a message names by its first word. _print has no level argument, so the word callers already lead with (`FAIL ...`, `WARNING: ...`) becomes the line's level and everything else is INFO
_LEADING_LEVEL_RE = re.compile(r"(PASS|FAIL|SKIP|WARNING)\b|(error):")
_LEVEL_WIDTH = 8
_RESET = "\033[0m"


def demo_pack_dir(*, pack: str, root: Path = DEMO_PACKS_ROOT) -> Path:
    """Where a demo pack's files live: resources/demo for the demo, resources/demo-<pack> for a named pack."""
    return root / demo_pack_tag(pack=pack)


def demo_pack_names(*, root: Path = DEMO_PACKS_ROOT) -> list[str]:
    """The named demo packs, one per resources/demo-<pack>/ directory, in directory order."""
    prefix = f"{PUBLISHED_DEMO_TAG}-"
    return [
        path.name.removeprefix(prefix)
        for path in sorted(root.glob(f"{prefix}*"))
        if path.is_dir()
    ]


def demo_pack_tag(*, pack: str) -> str:
    """The tag a demo pack's compose file moves on, which also names its directory, project and containers."""
    return f"{PUBLISHED_DEMO_TAG}-{pack}" if pack else PUBLISHED_DEMO_TAG


def in_stack() -> bool:
    """Whether this process runs in a container on the stack's own network, as the published demo's one-shots do."""
    return os.environ.get(IN_STACK_KEY, "").strip().lower() not in FALSY


def log_line(
    *,
    colour: str = "",
    level: str,
    msg: str,
    name: str,
    now: datetime.datetime | None = None,
) -> str:
    """Return a line in the shape of scalo's text console logger, without its fields.

    `<UTC RFC 3339 millis> | <level, padded to 8> | <name> - <msg>`. `colour` is an ANSI
    escape wrapped round the level word only, empty for none.
    """
    when = ((now) or (datetime.datetime.now(tz=datetime.UTC))).astimezone(
        tz=datetime.UTC
    )
    stamp = f"{when:%Y-%m-%dT%H:%M:%S}.{when.microsecond // 1000:03d}Z"
    shown = f"{colour}{level}{_RESET}" if colour else level
    return f"{stamp} | {shown}{' ' * (_LEVEL_WIDTH - len(level))} | {name} - {msg}"


def _print(
    *, file: typing.TextIO | None = None, header: str | None = None, msg: str
) -> None:
    """Print a custom message with caller script name prefixed."""
    leading = _LEADING_LEVEL_RE.match(msg)
    level = "INFO"
    if leading:
        level = "ERROR" if leading.group(2) else leading.group(1)
    script = Path(sys.argv[0]).stem
    # Resolved at call time, not bound as a default: a caller that replaces
    # sys.stderr (pytest's capture) must still see the message.
    print(
        # codeql[py/clear-text-logging-sensitive-data] callers pass a secret's key or committed default, never a minted value
        log_line(level=level, msg=msg, name=f"{script}:{header}" if header else script),
        file=file or sys.stderr,
    )


def _rel_path(*, path: Path) -> str:
    """Return path relative to the repo root for display, whole when it lies outside the repo."""
    return (
        str(path.relative_to(REPO_ROOT))
        if path.is_relative_to(REPO_ROOT)
        else str(path)
    )


def write_private(*, path: Path, text: str, mode: int = 0o600) -> None:
    """Write a file that holds secrets at `mode`, whatever the umask or a prior mode.

    Created at `mode` rather than chmod'ed after, so a new file is never readable
    by others; an existing file is set to `mode` on the open descriptor before any
    of `text` lands, so a rerun narrows one an earlier version or an editor left
    wide without the new text ever sitting in it. It is emptied only once its mode
    is settled, so a refused chmod leaves the old content in place.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, mode)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        # O_CREAT's mode applies only to a new file, so an existing one is set here unless it already matches: chmod needs the owner, which a group member rewriting a shared file is not
        if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
            os.fchmod(fd=fd, mode=mode)
        os.ftruncate(fd, 0)
        handle.write(text)


def write_dotenv(*, path: Path, text: str) -> None:
    """Write .env, or an env/<service>.env, for a checkout one user or a group runs.

    The text goes to a file beside the target, which is then renamed over it, so
    a write that fails or is killed leaves the old content whole. A link stays a
    link, and a file the caller may not write is refused.

    A new file is DOTENV_MODE, or DOTENV_CEILING when the checkout's root directory
    is setgid, which is how a checkout shared with a daemon user is marked (env/ is
    setgid on every checkout, so its own bit says nothing). An existing file keeps
    the bits it has within DOTENV_CEILING, so a group-writable file stays writable
    by the group that shares it and a bit for others is dropped.
    """
    target = path.resolve()
    before = target.stat() if target.exists() else None
    if before is not None:
        # A rename needs only the directory, so it would take over a file this user cannot write
        if not (os.access(target, os.W_OK)):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target))
        mode = stat.S_IMODE(before.st_mode) & DOTENV_CEILING
    elif REPO_ROOT.stat().st_mode & stat.S_ISGID:
        mode = DOTENV_CEILING
    else:
        mode = DOTENV_MODE
    fd, name = tempfile.mkstemp(
        dir=target.parent, prefix=f"{target.name}.", suffix=".tmp"
    )
    staged = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            os.fchmod(fd=fd, mode=mode)
            if before is not None:
                # Only root, or the owner for a group of its own, may hand a file on
                with contextlib.suppress(PermissionError):
                    os.fchown(fd, -1, before.st_gid)
                with contextlib.suppress(PermissionError):
                    os.fchown(fd, before.st_uid, -1)
            handle.write(text)
            handle.flush()
            os.fsync(fd)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def _compose_env(*, files: tuple[Path, ...] = (COMPOSE_FILE,)) -> dict[str, str]:
    """Return the environment with every mandatory compose key set, a placeholder filling the unset ones."""
    env = dict(os.environ)
    for name in _required_compose_vars(files=files):
        if not (env.get(name, "").strip()):
            env[name] = _COMPOSE_PLACEHOLDER
    return env


def _compose_model(
    *,
    files: typing.Sequence[Path],
    profiles: typing.Sequence[str],
    services: typing.Sequence[str],
) -> dict:
    """Return the model `docker compose config --format json` resolves for the files, profiles and services, raising ComposeConfigError when it resolves none."""
    cmd = ["docker", "compose"]
    for path in files:
        cmd += ["-f", str(path)]
    for profile in profiles:
        cmd += ["--profile", profile]
    cmd += ["config", "--format", "json", *services]
    result = subprocess.run(
        cmd,
        capture_output=True,
        check=False,
        cwd=REPO_ROOT,
        encoding="utf-8",
        env=_compose_env(),
        errors="replace",
        text=True,
    )
    if result.returncode != 0:
        raise ComposeConfigError(
            f"docker compose config failed: {result.stderr.strip()}"
        )
    try:
        return json.loads(result.stdout)
    except ValueError as error:
        raise ComposeConfigError(
            f"docker compose config returned no model: {error}"
        ) from error


def _config_topics(*, path: Path) -> tuple[set[str], set[str], str]:
    """Return (subscribed topics, produced topics, subscription regex) of one service config.

    A deliberately small reader rather than a YAML parse: the service configs use
    three topic keys and nothing else, and the callers have to run with no PyYAML
    (CI installs it for ``make test-e2e`` only).

    A dfe-transform-vector config names one source instead of its topics, and the
    app derives ``<source>_land`` in and ``<source>_load`` out from it. Deriving
    them here too is what keeps such a config inside the outage tests' consumer
    counts rather than silently outside them. Named topics still win, exactly as
    they do in the app.

    A Kafka dfe-loader config that names neither topics nor a topic_regex reads the loader's own default pattern, for the same reason.
    """
    subscribed: set[str] = set()
    produced: set[str] = set()
    regex = ""
    dfe_source = ""
    transport = ""
    in_list = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not (line) or line.startswith("#"):
            continue
        if in_list and line.startswith("- "):
            subscribed.add(line[2:].strip().strip("\"'"))
            continue
        in_list = line == "topics:"
        if line.startswith("topic: "):
            produced.add(line.split(": ", 1)[1].strip().strip("\"'"))
        elif line.startswith("topic_regex: "):
            regex = line.split(": ", 1)[1].strip().strip("\"'")
        elif line.startswith("dfe_source: "):
            dfe_source = line.split(": ", 1)[1].strip().strip("\"'")
        elif line.startswith("transport: "):
            transport = line.split(": ", 1)[1].strip().strip("\"'")
    if dfe_source:
        subscribed = subscribed or {f"{dfe_source}_land"}
        produced = produced or {f"{dfe_source}_load"}
    if (
        ((path.parent.name == "loader") or (path.name.startswith("loader-")))
        and transport != "grpc"
        and not (subscribed)
        and not (regex)
    ):
        regex = LOADER_DEFAULT_TOPIC_REGEX
    return subscribed, produced, regex


def _config_argument(*, args: typing.Sequence[str]) -> str | None:
    """Return the file a service's `--config` argument names, else None.

    Takes the process arguments as `docker inspect` reports them (`.Args`), in
    either the `--config <path>` or the `--config=<path>` form.
    """
    for index, arg in enumerate(args):
        if arg == "--config" and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--config="):
            return arg.split("=", 1)[1]
    return None


def _dotenv_values() -> dict[str, str]:
    """Parse .env into a dict, honouring the same minimal subset docker compose does.

    Commented and blank lines are skipped; an unquoted value has a trailing ` #`
    comment stripped, and surrounding quotes are removed. Returns empty if there
    is no .env - a fresh checkout is a normal state, not an error.
    """
    if not (DOTENV_FILE.is_file()):
        return {}
    return _parse_dotenv(text=DOTENV_FILE.read_text(encoding="utf-8", errors="replace"))


def _env_file(*, component: str) -> Path:
    """Return env/<component>.env, the file compose hands that component's containers."""
    return ENV_DIR / f"{component}.env"


def _env_file_values(*, component: str) -> dict[str, str]:
    """Parse env/<component>.env by the subset `_dotenv_values` documents, empty when the file is absent."""
    path = _env_file(component=component)
    if not (path.is_file()):
        return {}
    return _parse_dotenv(text=path.read_text(encoding="utf-8", errors="replace"))


def _parse_dotenv(*, text: str) -> dict[str, str]:
    """Parse dotenv text into a dict, by the subset `_dotenv_values` documents."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not (line) or (line.startswith("#")) or ("=" not in line):
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value and value[0] not in ("'", '"'):
            value = value.split(" #", 1)[0].strip()
        values[key] = value.strip('"').strip("'")
    return values


def _external_origin(*, values: typing.Mapping[str, str]) -> str:
    """Return the address browsers reach this deployment on, else the empty string.

    Empty covers both "unset" and "set to something only this box resolves", which
    are the same answer to every caller: fall back to the address you already have.
    """
    origin = values.get(EXTERNAL_ORIGIN_KEY, "").strip().rstrip("/")
    return "" if origin in LOOPBACK_ORIGINS else origin


def proxy_tls_on(*, values: typing.Mapping[str, str]) -> bool:
    """Return whether console TLS is on in values, which holds only on DFE_PROXY_TLS=true.

    The Makefile exports the answer it acted on, so under make the key is always there. Without it nothing chained the TLS fragment, so the answer is off.
    """
    return values.get(PROXY_TLS_KEY, "").strip() == "true"


def _published_url(
    *,
    default_port: str,
    host: str,
    port_key: str,
    proxied: bool,
    values: typing.Mapping[str, str],
) -> str:
    """Return the URL a browser reaches one published port on, `host` standing in where no origin names one.

    Under console TLS the scheme follows the port rather than the origin: https where dfe-proxy serves it (`proxied`) and http on the engine's own port. The host is then the origin's even at loopback, because that is the name the certificate carries.
    """
    port = (values.get(port_key, "").strip()) or (default_port)
    if proxy_tls_on(values=values):
        named = (
            values.get(EXTERNAL_ORIGIN_KEY, "").strip().rstrip("/").partition("://")[2]
        )
        return f"{'https' if proxied else 'http'}://{(named) or (host)}:{port}"
    origin = _external_origin(values=values)
    return f"{(origin) or (f'http://{host}')}:{port}"


def _load_dotenv() -> None:
    """Merge .env into os.environ. Existing environment variables take precedence."""
    for key, value in _dotenv_values().items():
        os.environ.setdefault(key, value)


def _load_env_file(*, component: str, keys: typing.Iterable[str]) -> None:
    """Set each of `keys` the environment lacks from env/<component>.env, empty where that file lacks it too.

    Called before `_load_dotenv`, so none of `keys` is ever read from .env, where an older checkout may still hold a stale copy.
    """
    values = _env_file_values(component=component)
    for key in keys:
        os.environ.setdefault(key, values.get(key, ""))


def seed_password_key(*, username: str) -> str:
    """Return the env/engine.env key `make accounts` records a seed account's password under."""
    stem = _SEED_KEY_STRIP.sub(repl="_", string=username.upper())
    return f"DFE_SEED_ACCOUNT_{stem}_PASSWORD"


def _use_mounted_configs(*, environ: typing.MutableMapping[str, str]) -> None:
    """Blank every rendered-config variable, so each service reads its mounted file.

    `make` exports the engine-rendered paths from `.tmp/profile.mk` to every recipe and `.env` can carry them too. Compose falls back to the committed mount on an empty value. A set-but-empty variable also beats the one in `.env`.
    """
    for var in SERVICE_TO_RENDERED_CONFIG_VAR.values():
        environ[var] = ""


def _parse_yaml_subset(*, text: str) -> dict[str, object]:
    """Parse a minimal YAML subset - nested maps, scalar string values - into dicts.

    Dependency-free (no PyYAML): the scripts run under a plain ``python3`` on a
    bare deployment VM. Handles ``key: value`` scalars and ``key:`` nesting by
    indentation, skipping ``#`` comments and blank lines. It does NOT handle lists
    or inline collections - a line it cannot place raises ValueError. Values come
    back as strings (quotes stripped), which is all a dotenv render needs.

    resolve_profile.py keeps a local twin of this for service_profiles.yaml; fold
    that onto this shared one when convenient.
    """
    root: dict[str, object] = {}
    stack: list[tuple[dict[str, object], int]] = [(root, -1)]
    for line_num, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not (line) or line.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip())
        while len(stack) > 1 and stack[-1][1] >= indent:
            stack.pop()
        parent = stack[-1][0]
        if ": " in line:
            key, value = line.split(": ", 1)
            value = value.strip()
            # Strip a trailing ` # ...` inline comment on an UNQUOTED value, the
            # same way _dotenv_values does - a quoted value keeps its `#` literal.
            if value and value[0] not in ("'", '"'):
                value = value.split(" #", 1)[0].strip()
            parent[key.strip()] = value.strip('"').strip("'")
        elif line.endswith(":"):
            child: dict[str, object] = {}
            parent[line[:-1].strip()] = child
            stack.append((child, indent))
        else:
            raise ValueError(f"line {line_num}: cannot parse {line!r}")
    return root


def _profile_mk_value(*, key: str) -> list[str]:
    """Return the whitespace-split value of one `.tmp/profile.mk` assignment.

    `.tmp/profile.mk` is regenerated by `make` from service_profiles.yaml, so it is the resolved answer to "what is this stack meant to be". Empty list when the profile has not been resolved yet or the key is absent.
    """
    if not (PROFILE_MK.is_file()):
        return []
    for line in PROFILE_MK.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition(":=")
        if name.replace("export", "").strip() == key:
            return value.split()
    return []


def _resolved_services() -> list[str]:
    """Return the services the ACTIVE profile says should be running.

    This is the intended stack, which is not the same as "whatever answers on a
    port". Stray containers from a previous profile, an older checkout whose
    `make down` was still profile-scoped, or something started by hand will all
    answer a probe while being wired to a pipeline that is not running. Anything
    deciding what to talk to needs the profile, not a port probe.
    """
    return _profile_mk_value(key="DFE_SERVICES")


def _resolved_profiles() -> list[str]:
    """Return the COMPOSE profiles the active service profile turns on.

    Note this is the infrastructure half only -- `PROFILE_FLAGS` carries
    clickhouse/kafka/kafka-ui, while the DFE services are named explicitly on the
    `up` command line rather than selected by profile. Anything reasoning about
    the whole stack needs this AND `_resolved_services()`.
    """
    return [p for p in _profile_mk_value(key="PROFILE_FLAGS") if p != "--profile"]


def _required_compose_vars(*, files: tuple[Path, ...] = (COMPOSE_FILE,)) -> set[str]:
    """Return every variable the given compose files declare mandatory via ``${VAR:?...}``.

    Discovered from the compose files rather than listed anywhere, so adding a new
    hard-fail key cannot silently escape the checks that depend on this. The
    default covers docker-compose.yml alone -- the image-pin surface -- which is
    what the pin-focused consumers (check_hardfail, show_limits) want.
    """
    found: set[str] = set()
    for path in files:
        found |= set(_REQUIRED_VAR_RE.findall(path.read_text(encoding="utf-8")))
    return found
