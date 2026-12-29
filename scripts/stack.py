#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         scripts/stack.py
#  Purpose:      Pin the DFE stack image versions into .env from the stack SSoT
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Pin the stack image versions into .env from the DFE stack SSoT.

`make stack VERSION=X.Y.Z[-rc.N]` resolves one certified pin set for the named
stack and merges its ``*_VERSION=tag@digest`` lines into ``.env``. Only those
keys are overwritten; every other key (ports, hosts, creds, profile) is left
exactly as it was, so the merge is idempotent and safe to re-run.

``VERSION=latest`` pins the certified set of the newest stack the stack-manifest
repo publishes: its newest release, or its newest pre-release while it has
published no release. ``VERSION=rc`` takes its newest tag of either kind. Both
read nothing but the public OCI registry, so they need no GitHub access and no
credential. ``.env`` records the WORD, so a re-run moves forward; that makes them
development and integration modes, never a deployment -- `make modes` reports
them as unpinned.

``DFE_STACK_REPIN_IMAGES=1`` adds the DEV CURRENCY step on top: every image we
publish to ``ghcr.io/hyperi-io`` is repinned at its component's newest GitHub
release, read through ``gh``, or anonymously where it is not installed. That
combination is newer than any stack anyone certified. ``latest`` takes the
release GitHub marks Latest and falls back to the newest pre-release on a repo
that has published none; ``rc`` takes the newest release of either kind. The
GitHub release is the authority rather than the highest registry tag, because
version order is not release order: a fork can carry a release tagged above its
own line. The pins it writes still carry digests; nothing here ever emits a
floating tag.

Transport is EXPLICIT-LOCAL-FIRST, OCI-DEFAULT:

1. A local dfe-infra checkout, ONLY when ``DFE_INFRA_DIR`` names one (no
   implicit sibling probe): run ``scripts/dfe-stack render --target docker
   --stack VERSION`` and read its stdout fragment.
2. Else resolve the OCI stack-manifest tag (``ghcr.io/hyperi-io/dfe-stack-manifest:VERSION``) to its digest, check with ``cosign verify`` that dfe-infra's release workflow signed that digest, then ``oras pull`` it by digest and read its ``dfe-env-VERSION.txt`` member. This is the air-gap / CI path. cosign and oras run from PATH, else as digest-pinned containers through docker. ``DFE_STACK_VERIFY=false`` skips the signature check and still pulls by digest.
3. Neither available -> fail loudly. We never silently fall back to ``latest``.

The rendered fragment is the source of truth for the pins. This tool only
routes it and merges it; it does not compose version strings itself.

``--print KEY`` prints the value the stack pins KEY to and leaves ``.env`` alone, reading the stack ``deployment.example.yaml`` pins when no VERSION is given, which is how `make check-proxy` finds the Envoy on a checkout with no ``.env``.
"""

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

# Bytecode for the repo modules imported below goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

import _stack_lock  # noqa: E402
from _common import (  # noqa: E402
    COMPOSE_FILE,
    COMPOSE_ONE_SHOTS_FILE,
    DEPLOYMENT_DIAL_TEMPLATE,
    DOTENV_FILE,
    DOTENV_TEMPLATE,
    FALSY,
    INGEST_ONLY_KEY,
    POST_ENABLED_KEY,
    POST_SERVICES_ENV,
    _dotenv_values,
    _parse_yaml_subset,
    _print,
    _rel_path,
    _required_compose_vars,
    write_dotenv,
)
from _registry import (  # noqa: E402
    DISCOVERY_WORDS,
    OUT_DIR,
    RegistryError,
    _is_stable,
    images_version,
    is_downgrade,
    latest_release,
    latest_tag,
    manifest_repo,
    oras_command,
    resolve_digest,
)

# `make stack` depends on `.env` existing, and creating one is init's job -- it is
# the only place that mints the generated secrets. A plain copy here would produce
# a .env whose secrets are still the sentinel placeholders, which starts but fails
# `make post`.
from init import _create_dotenv  # noqa: E402

# A rendered pin line: KEY=value[  # annotation]. Keys are UPPER_SNAKE ending in
# _VERSION; only such active (non-comment) lines from the fragment are merged.
_PIN_LINE = re.compile(r"^(?P<key>[A-Z][A-Z0-9_]*)=(?P<rest>.+)$")
# make keeps the whitespace before an inline comment as part of the value, so no pin written to .env carries one
_PIN_COMMENT = re.compile(r"\s+#")
# KEY=, export KEY= and make's KEY :=, ::=, ?= and +=
_ASSIGNMENT = re.compile(
    r"\s*(?:(?:export|override)\s+)*(?P<key>[A-Za-z_]\w*)\s*(?::{1,3}|[?+])?="
)
# Nothing in compose reads these: it runs no Culvert, and its Apache broker is STRIMZI_KAFKA_VERSION
_SKIPPED_PINS = {"APACHE_KAFKA_VERSION", "DFE_CULVERT_VERSION"}

# Which stack the pins came from. `make modes` reports it and `VERSION ?=
# $(DFE_STACK_VERSION)` defaults from it, so it rides in `.env` beside the pins
# while naming a stack rather than an image.
STACK_VERSION_KEY = "DFE_STACK_VERSION"
# The daemon updater's record of an update it has started and not finished, beside .env
UPDATE_PENDING_NAME = ".dfe-update-pending"
# Gitignored, so it survives a fast-forward of the checkout
STATE_FILENAME = ".dfe-stack-applied"
# Set on the updater's own make runs, which keep that record
UPDATE_RUNNING_ENV = "DFE_UPDATE_RUNNING"
# The updater's own wipe decision, which the self test can't take from .env
UPDATE_WIPES_ENV = "DFE_UPDATE_WIPES"

# Opt-in for the GitHub-release repin, never part of the default `latest` / `rc` path
REPIN_ENV = "DFE_STACK_REPIN_IMAGES"
_TRUTHY = {"1", "true", "yes", "on"}

# A development branch that pins an rc sets this to 1
PRERELEASE_PIN_VAR = "DFE_DOCKER_PRERELEASE_PIN"

# dfe-infra's release workflow signs each stack manifest keyless through GitHub OIDC, so its certificate names that workflow on main. A manifest repo moved by DFE_STACK_MANIFEST_REPO names its own signer through the two overrides.
DEFAULT_SIGNER_IDENTITY = "https://github.com/hyperi-io/dfe-infra/.github/workflows/release.yml@refs/heads/main"
DEFAULT_SIGNER_ISSUER = "https://token.actions.githubusercontent.com"
SIGNER_IDENTITY_ENV = "DFE_STACK_SIGNER_IDENTITY"
SIGNER_ISSUER_ENV = "DFE_STACK_SIGNER_ISSUER"
# cosign for a host with docker and no cosign, pinned by digest. A verifier need not match the signer's cosign version.
COSIGN_IMAGE = "gcr.io/projectsigstore/cosign:v3.1.6@sha256:7d08ec40d6f6fd9ced81a498c367ee6d4dd90d73218f58a791f78661bdbef769"
# `false` pulls an unverified manifest, still by digest, for a host that cannot run cosign.
VERIFY_ENV = "DFE_STACK_VERIFY"

# hyperi-ci records under this annotation the commit each image it publishes was built from
REVISION_ANNOTATION = "org.opencontainers.image.revision"

# A compose image line for an image WE publish: the registry default is captured
# so `.env` need not set IMAGE_REGISTRY for the repo to be known.
_OUR_IMAGE_LINE = re.compile(
    r"^\s*image:\s*\$\{IMAGE_REGISTRY:-(?P<registry>[^}]+)\}/(?P<name>[\w.-]+)"
    r":\$\{(?P<key>[A-Z][A-Z0-9_]*)[:}]"
)


class StackError(Exception):
    """Raised when a pin set cannot be resolved, rendered, or merged."""


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a tool capturing text output as explicit UTF-8.

    ``text=True`` alone uses the locale encoding, so one non-ASCII byte under
    ``LC_ALL=C`` would raise ``UnicodeDecodeError`` rather than degrade.
    """
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def _infra_dir() -> Path | None:
    """Resolve a local dfe-infra checkout holding the dfe-stack renderer.

    ``DFE_INFRA_DIR`` is the only local path considered, and it must be set
    explicitly -- there is no implicit sibling probe, so the default on any
    machine is the OCI manifest path. An explicitly-set but rendererless
    directory is an error (loud, not silent).
    """
    raw = os.environ.get("DFE_INFRA_DIR", "").strip()
    if not (raw):
        return None
    candidate = Path(raw).expanduser()
    if (candidate / "scripts" / "dfe-stack").is_file():
        return candidate
    raise StackError(
        f"DFE_INFRA_DIR={raw!r} has no scripts/dfe-stack renderer -- "
        "point it at a dfe-infra checkout or unset it to use the OCI path"
    )


def _render_local(infra_dir: Path, version: str) -> str:
    """Render the docker .env fragment via a local dfe-infra dfe-stack."""
    dfe_stack = infra_dir / "scripts" / "dfe-stack"
    out = _run(
        [
            sys.executable,
            str(dfe_stack),
            "render",
            "--target",
            "docker",
            "--stack",
            version,
        ]
    )
    if out.returncode != 0:
        detail = out.stderr.strip() or out.stdout.strip()
        raise StackError(f"local render failed ({dfe_stack}): {detail}")
    return out.stdout


def _setting(key: str) -> str:
    """One stack.py setting: the environment, else .env, which `make` reads without exporting."""
    return os.environ.get(key, "").strip() or _dotenv_values().get(key, "").strip()


def _pending_target(*, record: Path) -> str | None:
    """Return the stack the unfinished update moves to, None when the record does not say."""
    try:
        raw = json.loads(record.read_text(encoding="utf-8", errors="replace"))
        target = raw["target"]
    except (KeyError, OSError, TypeError, ValueError):
        return None
    return target if isinstance(target, str) else None


def _dialled_pin(*, record: Path) -> str | None:
    """Return the version `make dial` named and `make stack` has yet to pin, None when there is none."""
    try:
        return json.loads(record.read_text(encoding="utf-8", errors="replace")).get(
            "dialled"
        )
    except (AttributeError, OSError, ValueError):
        return None


def _settle_refusal(*, target: str | None) -> str:
    """Return why this start does not settle an update to `target`, empty when it does."""
    pins = _dotenv_values()
    if os.environ.get(POST_SERVICES_ENV, "").strip():
        return "SERVICES= started only part of the stack"
    enabled = os.environ.get(POST_ENABLED_KEY, pins.get(POST_ENABLED_KEY))
    if enabled is not None and enabled.strip().lower() in FALSY:
        return f"{POST_ENABLED_KEY} switches the self test off"
    ingest_only = os.environ.get(INGEST_ONLY_KEY, pins.get(INGEST_ONLY_KEY, ""))
    if ingest_only.strip().lower() not in FALSY:
        return f"{INGEST_ONLY_KEY} cuts the self test to ingest"
    pin = pins.get(STACK_VERSION_KEY, "").strip()
    if not (pin) or pin in DISCOVERY_WORDS:
        return ".env names no stack version, so pin one with `make stack VERSION=X.Y.Z`"
    overridden = sorted(
        key
        for key, value in pins.items()
        if key.endswith("_VERSION") and os.environ.get(key, value) != value
    )
    if overridden:
        return f"the environment overrides the .env pin of {', '.join(overridden)}"
    if target is not None and is_downgrade(applied=target, target=pin):
        return f".env pins {pin}, older than {target}, which this box has started"
    return ""


def _clear_pending_update() -> int:
    """Drop the unfinished update record once the whole pinned stack has passed its self test, returning the exit code."""
    if os.environ.get(UPDATE_RUNNING_ENV, "").strip().lower() in _TRUTHY:
        return 0
    record = DOTENV_FILE.parent / UPDATE_PENDING_NAME
    if not (record.exists()):
        return 0
    dialled = _dialled_pin(record=record)
    reason = (
        f"`make dial` named {dialled} and `make stack` has not pinned it"
        if dialled
        else _settle_refusal(target=_pending_target(record=record))
    )
    if reason:
        _print(msg=f"the unfinished update record stays: {reason}")
        return 0
    try:
        record.unlink(missing_ok=True)
    except OSError as error:
        _print(msg=f"error: could not remove {_rel_path(path=record)}: {error}")
        return 1
    _print(msg="cleared the unfinished update record")
    return 0


def _name_followed_mix(*, pins: dict[str, str], version: str) -> None:
    """Name the image mix being pinned on the updater's record, since this run resolved the releases again."""
    path = DOTENV_FILE.parent / UPDATE_PENDING_NAME
    updating = os.environ.get(UPDATE_RUNNING_ENV, "").strip().lower() in _TRUTHY
    if not (updating and path.is_file()):
        return
    record = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    record["target"] = images_version(pins=pins.values(), version=version)
    scratch = path.with_name(f"{path.name}.tmp")
    scratch.write_text(f"{json.dumps(record)}\n", encoding="utf-8", newline="\n")
    scratch.replace(path)


def _applied_pin() -> str:
    """Return the stack .env names, else the one the updater last applied, empty when neither names one."""
    pinned = _dotenv_values().get(STACK_VERSION_KEY, "").strip()
    if pinned and pinned not in DISCOVERY_WORDS:
        return pinned
    state = DOTENV_FILE.parent / STATE_FILENAME
    return state.read_text("utf-8").strip() if state.is_file() else ""


def _first_record(
    *, applied: str, dialled: bool, requested: str, version: str
) -> dict | None:
    """Return the record for a pin with no unfinished update behind it, None when there is nothing to record."""
    # A discovery word in .env names no stack, so the updater never takes it as applied
    if requested in DISCOVERY_WORDS:
        return None
    if applied.removeprefix("v") == version.removeprefix("v"):
        return None
    # A dial that names an older stack upgrades nothing
    if dialled and applied and is_downgrade(applied=applied, target=version):
        return None
    record = {
        "attempts": 0,
        "images": [],
        "last_try": datetime.now(UTC).isoformat(),
        "source": applied or None,
        "target": version,
    }
    if dialled:
        record |= {"before_dial": None, "dialled": version}
    return record


def _record_hand_pin(*, requested: str, version: str, dialled: bool = False) -> None:
    """Put a pin made by hand on record, so the updater does not count it as applied before `make ci` passes on it.

    `dialled` marks a version `make dial` names before its images are pinned, which no start settles.
    """
    if os.environ.get(UPDATE_RUNNING_ENV, "").strip().lower() in _TRUTHY:
        return
    path = DOTENV_FILE.parent / UPDATE_PENDING_NAME
    record = None
    if path.is_file():
        if _pending_target(record=path) is None:
            return
        record = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    # A dial never pinned started nothing, so this pin takes its place
    undone = record is not None and "before_dial" in record
    applied = None
    if undone:
        record.pop("dialled", None)
        before = record.pop("before_dial")
        if before is None:
            # .env names the dialled version by now, so only the record knows what ran
            applied, record = record["source"] or "", None
        else:
            record["target"] = before
    if record is None:
        record = _first_record(
            applied=_applied_pin() if applied is None else applied,
            dialled=dialled,
            requested=requested,
            version=version,
        )
        if record is None:
            path.unlink(missing_ok=True)
            return
    else:
        # The floor of a stack that was pinned or started only ever rises
        rises = is_downgrade(applied=version, target=record["target"])
        if not (rises or undone):
            return
        if rises:
            if dialled:
                record |= {"before_dial": record["target"], "dialled": version}
            record["target"] = version
    scratch = path.with_name(f"{path.name}.tmp")
    scratch.write_text(f"{json.dumps(record)}\n", encoding="utf-8", newline="\n")
    scratch.replace(path)


def _cosign() -> list[str]:
    """The command that runs cosign: the one on PATH, else the pinned image through docker."""
    if shutil.which("cosign") is not None:
        return ["cosign"]
    if shutil.which("docker") is not None:
        return ["docker", "run", "--rm", COSIGN_IMAGE]
    raise StackError(
        "neither `cosign` nor `docker` is installed, so the stack manifest's "
        f"signature cannot be checked -- set {VERIFY_ENV}=false to pull it unverified"
    )


def _verify_signature(pinned: str) -> None:
    """Refuse a manifest the release workflow did not sign, unless verification is off."""
    if _setting(VERIFY_ENV).lower() == "false":
        _print(
            msg=f"WARNING {VERIFY_ENV}=false: {pinned} is pulled without a signature check"
        )
        return
    cosign = _cosign()
    identity = _setting(SIGNER_IDENTITY_ENV) or DEFAULT_SIGNER_IDENTITY
    issuer = _setting(SIGNER_ISSUER_ENV) or DEFAULT_SIGNER_ISSUER
    out = _run(
        [
            *cosign,
            "verify",
            "--certificate-identity",
            identity,
            "--certificate-oidc-issuer",
            issuer,
            pinned,
        ]
    )
    if out.returncode != 0:
        detail = out.stderr.strip() or out.stdout.strip()
        raise StackError(f"could not verify {pinned} against {identity}: {detail}")


def _render_oci(version: str) -> str:
    """Pull the stack manifest by digest, once its signature checks, and read its .env member (air-gap path)."""
    repo = manifest_repo()
    pinned = f"{repo}@{resolve_digest(reference=f'{repo}:{version}')}"
    _verify_signature(pinned)
    member = (
        os.environ.get("DFE_STACK_ENV_MEMBER", "").strip() or f"dfe-env-{version}.txt"
    )
    with tempfile.TemporaryDirectory(prefix="dfe-stack-") as tmp:
        oras = oras_command(mount=Path(tmp))
        # Under docker the image writes to its own mount point, not the host path
        target = OUT_DIR if oras[0] == "docker" else tmp
        out = _run(cmd=[*oras, "pull", "--output", target, pinned])
        if out.returncode != 0:
            detail = out.stderr.strip() or out.stdout.strip()
            raise StackError(f"oras pull {pinned} failed: {detail}")
        member_path = Path(tmp) / member
        if not member_path.is_file():
            raise StackError(f"OCI manifest {pinned} has no member {member!r}")
        return member_path.read_text(encoding="utf-8", errors="replace")


def _resolve_fragment(version: str) -> tuple[str, str]:
    """Return (rendered fragment, human-readable source description)."""
    infra = _infra_dir()
    if infra is not None:
        return _render_local(infra, version), f"local dfe-infra checkout ({infra})"
    return _render_oci(version), f"OCI stack manifest ({manifest_repo()}:{version})"


def _parse_pins(fragment: str) -> dict[str, str]:
    """Extract KEY -> rendered line, its inline comment dropped, for every active ``*_VERSION`` pin line outside _SKIPPED_PINS."""
    pins: dict[str, str] = {}
    for raw in fragment.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PIN_LINE.match(stripped)
        if not match:
            continue
        key = match.group("key")
        if not (key.endswith("_VERSION")) or (key in _SKIPPED_PINS):
            continue
        value = _PIN_COMMENT.split(match.group("rest"), maxsplit=1)[0].strip()
        pins[key] = f"{key}={value}"
    return pins


def _refuse_unpinned(*, pins: dict[str, str], version: str) -> None:
    """Raise unless the render pins every image the compose files require.

    A missing pin would leave the one an earlier stack wrote, a stack of mixed versions.
    """
    required = _required_compose_vars(files=(COMPOSE_FILE, COMPOSE_ONE_SHOTS_FILE))
    missing = sorted(
        key
        for key in required - pins.keys() - {STACK_VERSION_KEY}
        if key.endswith("_VERSION")
    )
    if missing:
        raise StackError(
            f"stack {version} has no image for {', '.join(missing)}, which this "
            "checkout's compose files require. Nothing was pinned"
        )


def _refuse_undigested(pins: dict[str, str]) -> None:
    """Raise unless every pin carries a digest.

    A tag is a moving pointer, so a pin without one names whatever the registry
    serves at pull time rather than the image the stack was certified on. The
    render emits a bare tag wherever versions.yaml has no `digests` entry for the
    image, and nothing downstream can tell the difference.
    """
    bare = sorted(
        key
        for key, line in pins.items()
        # The stack marker is a version string, not an image reference.
        if key != STACK_VERSION_KEY and "@sha256:" not in line.split("=", 1)[1]
    )
    if bare:
        raise StackError(
            f"the render produced {len(bare)} pin(s) with no digest: "
            f"{', '.join(bare)} -- add a `digests` entry for each in the stack SSoT"
        )


def _our_image_lines() -> list[re.Match[str]]:
    """Every compose image line for an image we publish, in file order."""
    lines = COMPOSE_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return [match for line in lines if (match := _OUR_IMAGE_LINE.match(line))]


def _our_image_repos() -> dict[str, str]:
    """Map each pin key to the ghcr.io/hyperi-io image repo that compose tags with it.

    Read out of docker-compose.yml rather than listed here, so a service added to
    the stack cannot silently escape the repin. ``IMAGE_REGISTRY`` in ``.env``
    wins over the compose default, which is what a registry mirror sets.
    """
    override = _dotenv_values().get("IMAGE_REGISTRY", "").strip()
    return {
        match["key"]: f"{override or match['registry']}/{match['name']}"
        for match in _our_image_lines()
    }


def _our_release_repos() -> dict[str, str]:
    """Map each pin key to the ``owner/name`` GitHub repo that releases its image.

    A GHCR namespace is its GitHub owner, and each image shares its repo's name.
    Taken from the compose default rather than ``IMAGE_REGISTRY``: a mirror moves
    where the image is pulled from, not where it is released.
    """
    return {
        match["key"]: f"{match['registry'].rsplit('/', 1)[-1]}/{match['name']}"
        for match in _our_image_lines()
    }


def _repin_requested() -> bool:
    """Whether the caller opted into repinning each DFE image at its newest GitHub release."""
    return os.environ.get(REPIN_ENV, "").strip().lower() in _TRUTHY


def _latest_image_pins(*, prereleases: str) -> dict[str, str]:
    """Return a pin line per DFE image, at its component's newest release plus digest."""
    sources = _our_release_repos()
    pins: dict[str, str] = {}
    for key, repo in sorted(_our_image_repos().items()):
        tag = latest_release(prereleases=prereleases, repo=sources[key])
        digest = resolve_digest(reference=f"{repo}:{tag}")
        pins[key] = f"{key}={tag}@{digest}"
    return pins


def _repin_notes() -> dict[str, str]:
    """Return, per DFE image, the repo and release source `make stack` prints beside a repinned pin."""
    sources = _our_release_repos()
    return {
        key: f"  # {repo}, newest release of {sources[key]}"
        for key, repo in _our_image_repos().items()
    }


def _assigned_key(line: str) -> str:
    """Return the variable a ``.env`` line assigns, as compose or make reads it, empty for none."""
    match = _ASSIGNMENT.match(line)
    return match.group("key") if match else ""


def _merge_into_env(env_text: str, pins: dict[str, str]) -> str:
    """Overwrite the pinned keys in ``env_text``; preserve every other line.

    Every assignment of a pinned key is replaced, since the last one is the one
    read. A commented ``# KEY=...`` placeholder is filled only for a key with no
    assignment, and a key with neither is appended in a managed block.
    """
    lines = env_text.splitlines()
    assigned = {_assigned_key(line=line) for line in lines}
    pending = dict(pins)
    out: list[str] = []
    for line in lines:
        key = _assigned_key(line=line)
        if key in pins:
            out.append(pins[key])
            pending.pop(key, None)
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            key = _assigned_key(line=stripped.lstrip("#"))
            if key in pending and key not in assigned:
                out.append(pending.pop(key))
                continue
        out.append(line)
    if pending:
        out.append("")
        out.append("# --- DFE stack pins (added by 'make stack') ---")
        out.extend(pins[key] for key in pins if key in pending)
    return "\n".join(out) + "\n"


def _ensure_env() -> None:
    """Make sure ``.env`` exists so there is something to merge into."""
    if DOTENV_FILE.is_file():
        return
    if not DOTENV_TEMPLATE.is_file():
        raise StackError(
            f"neither {_rel_path(path=DOTENV_FILE)} nor "
            f"{_rel_path(path=DOTENV_TEMPLATE)} exists -- run `make init` first"
        )
    _create_dotenv(dst_path=DOTENV_FILE, src_path=DOTENV_TEMPLATE)


def _dial_pin() -> str:
    """Return the stack version deployment.example.yaml pins, which every checkout carries."""
    dial = _parse_yaml_subset(
        text=DEPLOYMENT_DIAL_TEMPLATE.read_text(encoding="utf-8", errors="replace")
    )
    version = dial.get("version")
    pin = version.get("pin") if isinstance(version, dict) else None
    if not (isinstance(pin, str)) or not (pin.strip()):
        raise StackError(
            f"{_rel_path(path=DEPLOYMENT_DIAL_TEMPLATE)!r} sets no version.pin"
        )
    return pin.strip()


def _pin_value(*, key: str, pins: dict[str, str]) -> str:
    """Return the value one pin line sets, refusing a missing or undigested pin."""
    if key not in pins:
        raise StackError(f"the stack pins no {key!r}")
    _refuse_undigested(pins={key: pins[key]})
    return pins[key].partition("=")[2].strip()


@contextlib.contextmanager
def _pin_lock() -> Iterator[None]:
    """Hold the stack lock while .env's pins change, unless the lock's holder started this run."""
    # An updater from an older release says it holds the lock with UPDATE_RUNNING alone
    updating = os.environ.get(UPDATE_RUNNING_ENV, "").strip().lower() in _TRUTHY
    if updating or os.environ.get(_stack_lock.HELD_ENV):
        yield
        return
    with _stack_lock.stack_lock(directory=DOTENV_FILE.parent) as held:
        if not held:
            raise StackError(
                "a proof, an update, `make demo` or `make ci` holds "
                f"{_stack_lock.LOCK_FILENAME}, so nothing was pinned"
            )
        yield


def _stack_version(*, requested: str) -> str:
    """Return the stack version a request names, the newest published one for a discovery word."""
    if requested in DISCOVERY_WORDS:
        return latest_tag(prereleases=DISCOVERY_WORDS[requested], repo=manifest_repo())
    return requested


def verify_source(*, checkout: str, key: str, pin: str) -> None:
    """Refuse a checkout that is not at the commit the image `pin` names for `key` was built from."""
    repo = _our_image_repos().get(key)
    digest = pin.partition("@")[2]
    if not (repo) or not (digest):
        raise StackError(f"no image to check {checkout!r} against for {key}={pin}")
    image = f"{repo}@{digest}"
    out = _run([*oras_command(), "manifest", "fetch", image])
    if out.returncode != 0:
        raise StackError(f"cannot read {image}: {out.stderr.strip()}")
    try:
        built = json.loads(out.stdout)["annotations"][REVISION_ANNOTATION]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise StackError(
            f"{image} records no {REVISION_ANNOTATION!r}, so its source cannot be checked"
        ) from error
    head = _run(["git", "-C", checkout, "rev-parse", "HEAD"])
    if head.returncode != 0:
        raise StackError(
            f"cannot read the commit of {checkout!r}: {head.stderr.strip()}"
        )
    if head.stdout.strip() != built:
        raise StackError(
            f"{checkout!r} is at commit {head.stdout.strip()} and {image} was built from {built}"
        )


def release_pin() -> str:
    """Return the pinned stack, refusing anything but a release or its -fix.N re-cut unless the branch opts in.

    A release builds its image and compose artefacts from this pin, so an rc here puts a candidate stack in front of everyone who runs the hero install.
    """
    pin = _dial_pin()
    if not (_is_stable(version=pin)) and os.environ.get(PRERELEASE_PIN_VAR) != "1":
        raise StackError(
            f"{_rel_path(path=DEPLOYMENT_DIAL_TEMPLATE)!r} pins {pin}, which is no release or -fix.N re-cut of one. "
            f"A release ships a GA stack only, and CI refuses a prerelease pin on any branch. "
            f"A development branch sets {PRERELEASE_PIN_VAR}=1 to run the checks locally."
        )
    return pin


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="stack.py", description=__doc__.split("\n")[0].strip()
    )
    parser.add_argument(
        "version",
        nargs="?",
        help="stack version to pin (2.2.0, 2.2.0-rc.1), or `latest` / `rc` to pin "
        f"the newest published stack ({REPIN_ENV}=1 also repins the DFE images "
        "at their newest GitHub releases)",
    )
    parser.add_argument(
        "--print",
        dest="print_key",
        help="print the value the stack pins KEY to and leave .env alone, for the "
        "stack deployment.example.yaml pins when no version is given",
        metavar="KEY",
    )
    parser.add_argument(
        "--verify-source",
        nargs=3,
        help="fail unless CHECKOUT is at the commit the image PIN names for KEY was built from, which the image build asks of the demo's replay script",
        metavar=("KEY", "PIN", "CHECKOUT"),
    )
    parser.add_argument(
        "--settled",
        action="store_true",
        help="drop the record of an unfinished update, which `make ci` does once the whole pinned stack passes its self test",
    )
    args = parser.parse_args()
    if args.settled:
        return _clear_pending_update()
    requested = (args.version or "").strip()
    try:
        if args.verify_source:
            key, pin, checkout = args.verify_source
            verify_source(checkout=checkout, key=key, pin=pin)
            return 0
        if args.print_key:
            version = _stack_version(requested=requested or _dial_pin())
            fragment, _ = _resolve_fragment(version=version)
            pins = _parse_pins(fragment=fragment)
            print(_pin_value(key=args.print_key, pins=pins))
            return 0
        if not requested:
            raise StackError(
                "no VERSION given -- usage: make stack VERSION=X.Y.Z[-rc.N]|latest"
            )
        discover = requested in DISCOVERY_WORDS
        repin = discover and _repin_requested()
        version = _stack_version(requested=requested)
        fragment, source = _resolve_fragment(version)
        pins = _parse_pins(fragment)
        if not pins:
            raise StackError(
                f"stack render for {version!r} produced no *_VERSION pins "
                f"(source: {source})"
            )
        followed = (
            _latest_image_pins(prereleases=DISCOVERY_WORDS[requested]) if repin else {}
        )
        pins |= followed
        _refuse_undigested(pins)
        _refuse_unpinned(pins=pins, version=version)
        with _pin_lock():
            _ensure_env()
            # Record WHICH stack these pins came from, alongside them. `make modes`
            # reports this key and `VERSION ?= $(DFE_STACK_VERSION)` defaults from
            # it, so a stale value makes both describe a stack the box is not on.
            # A discovered set records the WORD, so a re-run refreshes rather than
            # freezing on the stack that happened to be newest at the time.
            resolved = f"  # resolved {version}" + (
                " + newest DFE images" if repin else ""
            )
            marker = {STACK_VERSION_KEY: f"{STACK_VERSION_KEY}={requested}"}
            merged = _merge_into_env(
                DOTENV_FILE.read_text(encoding="utf-8", errors="replace"),
                pins | marker,
            )
            # Before the pin, so a killed run is on record too
            _record_hand_pin(requested=requested, version=version)
            if followed:
                _name_followed_mix(pins=followed, version=version)
            write_dotenv(path=DOTENV_FILE, text=merged)
        _print(
            msg=(
                f"Pinned {len(pins)} image version(s) for stack {version} into "
                f"{_rel_path(path=DOTENV_FILE)} (source: {source})"
            )
        )
        notes = _repin_notes() if repin else {}
        for key in pins:
            _print(msg=f"  {pins[key]}{notes.get(key, '')}")
        stamped = marker[STACK_VERSION_KEY]
        _print(
            msg=f"  {stamped}{resolved}"
            if discover
            else f"  {stamped}  # the stack these came from"
        )
        if repin:
            _print(
                msg=(
                    "This set is NEWER than any certified stack -- for development "
                    "and integration, not a deployment. Pin a version to deploy."
                )
            )
        elif discover:
            _print(
                msg=(
                    f"`{requested}` follows the newest published stack on every "
                    "re-run -- pin a version to deploy."
                )
            )
    except (RegistryError, StackError) as error:
        _print(msg=f"error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
