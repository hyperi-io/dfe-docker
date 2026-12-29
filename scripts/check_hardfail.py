#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         scripts/check_hardfail.py
#  Purpose:      Assert an unpinned stack refuses to start instead of pulling `latest`
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Assert that a fresh, unpinned checkout hard-fails.

Compose is a supported production deploy target, so "which image am I running?"
should not have a silent answer. Nearly every image pin uses the
``${VAR:?message}`` form, which makes an unset value abort the command with an
actionable message rather than resolve to ``latest``.

The generated SECRETS are deliberately not in that set -- Compose interpolates
every service before profiles filter anything, so a ``:?`` on a secret would abort
``make down`` for an operator who never enabled the service it belongs to. They
carry a loud sentinel default and ``make post`` fails on it instead. The one
exception is ``CLICKHOUSE_KEEPER_PASSWORD``: a server started on its empty default
locks itself out of Keeper once a real value lands, so it hard-fails like a pin and
``make init`` is the fix the message names.

That is a property, not a line of code, and properties rot quietly: one
``${VAR:-latest}`` slipped in during a refactor and the guarantee is gone with
nothing failing. So this asserts it directly -- run compose with NOTHING set and
require that it fails, and that it fails for the right reason.

Run deliberately hostile to itself: an empty ``--env-file`` so a developer's
pinned ``.env`` cannot mask the check, and a scrubbed environment so exported
shell vars cannot either. On CI neither exists, but the check must mean the same
thing in both places or it is not worth running.

Scope, stated plainly so a green run is not read as more than it earns: this
proves the stack refuses to resolve with NOTHING set. It does NOT prove every
image is pinned. Compose aborts on the FIRST missing variable, so one surviving
``${VAR:?}`` anywhere is enough to make this pass -- a new ``${SOMETHING:-latest}``
slipping in alongside it would not be caught.

The second check reads every file in the tree that names an image (compose files,
Dockerfiles, the Makefile, Python constants and the shell blocks of the pages) and
requires each reference to carry a DIGEST, or to be a mandatory ``${VAR:?}`` whose
value `make stack` refuses to write without one.
"""

import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

# Bytecode for the repo modules imported below goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

from _common import (  # noqa: E402
    COMPOSE_FILE,
    COMPOSE_PART_FILES,
    REPO_ROOT,
    _print,
    _required_compose_vars,
)
from _registry import _is_stable  # noqa: E402
from stack import StackError, release_pin  # noqa: E402

# What compose says when a `${VAR:?}` is unset. Matching on this rather than the
# exit code alone distinguishes "hard-failed as designed" from "broken YAML".
_EXPECTED = "is missing a value"

# `${NAME:-default}` or `${NAME:?message}`. Defaults carry no braces of their own.
_INTERPOLATION = re.compile(
    r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P<form>:[-?])(?P<default>[^}]*)\}"
)
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}")

_COMPOSE_IMAGE = re.compile(r"^[ \t]*image:[ \t]*(?P<ref>\S.*?)[ \t]*$", re.M)
_DOCKERFILE_ARG = re.compile(r"^ARG[ \t]+(?P<name>\w+)=(?P<ref>\S+)", re.M)
_DOCKERFILE_FROM = re.compile(
    r"^(?:FROM[ \t]+(?:--\S+[ \t]+)*|COPY[ \t]+(?:--\S+[ \t]+)*?--from=)(?P<ref>\S+)",
    re.M,
)
_DOCKERFILE_STAGE = re.compile(r"^FROM[ \t].*[ \t]AS[ \t]+(\S+)", re.I | re.M)
_MAKE_IMAGE = re.compile(
    r"^(?:export[ \t]+)?\w*IMAGE[ \t]*(?::{0,2}|\?)=[ \t]*(?P<ref>[^\s$]+)", re.M
)
_PYTHON_IMAGE = re.compile(r"""^\w*IMAGE[ \t]*=\s*\(?\s*["'](?P<ref>[^"']+)""", re.M)
_SHELL_BLOCK = re.compile(
    r"^[ \t]*```(?:bash|console|sh|shell)\b[^\n]*\n(?P<body>.*?)^[ \t]*```",
    re.M | re.S,
)
# A version-shaped or `latest` tag, so `host:port` and `env:NAME` are not images
_SHELL_IMAGE = re.compile(
    r"(?<![\w./:-])(?P<ref>(?:[a-z0-9.-]+/)*[a-z][a-z0-9._-]*"
    r":(?:latest\b|v?\d+[.-][\w.-]*)(?:@sha256:[0-9a-f]+)?)"
)


def _compose_pinned(reference: str) -> bool:
    """The LAST interpolation is the tag -- the first, where there is one, is the registry prefix."""
    reference = re.sub(r"[ \t]+#[^}]*$", "", reference).strip("\"'")
    interpolations = list(_INTERPOLATION.finditer(reference))
    tag = interpolations[-1] if interpolations else None
    if tag is not None and tag.end() != len(reference):
        tag = None
    if tag is not None and tag.group("form") == ":?":
        return True
    carrier = tag.group("default") if tag is not None else reference
    return bool(_DIGEST.search(carrier))


def _variable_pinned(reference: str) -> bool | None:
    """Whether an image variable carries a digest, or None for a repository name with no tag."""
    if _DIGEST.search(reference):
        return True
    return False if ":" in reference.rsplit("/", 1)[-1] else None


def _dockerfile_images(text: str) -> Iterator[tuple[int, str]]:
    """Every image a FROM or COPY --from pulls, read through the ARG default it names."""
    defaults = {match["name"]: match for match in _DOCKERFILE_ARG.finditer(text)}
    local = {"scratch", *_DOCKERFILE_STAGE.findall(text)}
    for match in _DOCKERFILE_FROM.finditer(text):
        reference = match["ref"]
        if reference in local or reference.isdigit():
            continue
        default = defaults.get(reference.strip("${}"))
        if reference.startswith("$") and default:
            yield default.start("ref"), default["ref"]
        else:
            yield match.start("ref"), reference


def _file_images(name: str, text: str) -> Iterator[tuple[int, str, bool]]:
    """Yield `(offset, reference, pinned)` for every image the file `name` holds."""
    base = name.rsplit("/", 1)[-1]
    if base.endswith((".yml", ".yaml")):
        for match in _COMPOSE_IMAGE.finditer(text):
            yield match.start("ref"), match["ref"], _compose_pinned(match["ref"])
    elif "Dockerfile" in base:
        for offset, reference in _dockerfile_images(text):
            yield offset, reference, bool(_DIGEST.search(reference))
    elif base == "Makefile" or base.endswith((".mk", ".py")):
        pattern = _PYTHON_IMAGE if base.endswith(".py") else _MAKE_IMAGE
        for match in pattern.finditer(text):
            pinned = _variable_pinned(match["ref"])
            if pinned is not None:
                yield match.start("ref"), match["ref"], pinned
    elif base.endswith(".md"):
        for block in _SHELL_BLOCK.finditer(text):
            for match in _SHELL_IMAGE.finditer(block["body"]):
                offset = block.start("body") + match.start("ref")
                yield offset, match["ref"], bool(_DIGEST.search(match["ref"]))


def _image_references(*, root: Path = REPO_ROOT) -> list[tuple[str, int, str, bool]]:
    """Return `(file, line, reference, pinned)` for every image the tree names.

    The files are those git holds or would take, less the unit tests' fixtures.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
        cwd=root,
        encoding="utf-8",
    )
    references = []
    for name in sorted(filter(None, listed.stdout.split("\0"))):
        path = root / name
        if name.startswith("scripts/tests/") or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for offset, reference, pinned in _file_images(name, text):
            line = text.count("\n", 0, offset) + 1
            references.append((name, line, reference, pinned))
    return references


def _scrubbed_env() -> dict[str, str]:
    """Return the environment with every mandatory key removed."""
    env = dict(os.environ)
    for name in _required_compose_vars(files=(COMPOSE_FILE, *COMPOSE_PART_FILES)):
        env.pop(name, None)
    return env


def main() -> int:
    try:
        pin = release_pin()
    except StackError as error:
        _print(msg=f"FAIL {error}")
        return 1
    allowed = "" if _is_stable(version=pin) else " (prerelease allowed for this branch)"
    _print(msg=f"OK   the stack pin is {pin}{allowed}")

    required = _required_compose_vars(files=(COMPOSE_FILE, *COMPOSE_PART_FILES))
    if not required:
        _print(
            msg="No `${VAR:?}` hard-fail keys found in the compose files -- the "
            "fresh-checkout guarantee has been lost"
        )
        return 1

    with tempfile.NamedTemporaryFile(prefix="dfe-empty-env-", suffix=".env") as empty:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                empty.name,
                "-f",
                COMPOSE_FILE.name,
                "config",
                "-q",
            ],
            capture_output=True,
            cwd=REPO_ROOT,
            encoding="utf-8",
            env=_scrubbed_env(),
            errors="replace",
            text=True,
        )

    if result.returncode == 0:
        _print(
            msg=f"An unpinned stack RESOLVED successfully. {len(required)} key(s) are "
            "declared mandatory but compose did not enforce them -- a fresh "
            "checkout would silently run unpinned images"
        )
        return 1

    detail = (result.stderr or result.stdout).strip()
    if _EXPECTED not in detail:
        _print(
            msg=f"Compose failed, but not with a hard-fail on a missing pin:\n{detail}"
        )
        return 1

    _print(msg=f"OK   unpinned stack hard-fails ({len(required)} mandatory key(s))")
    _print(msg=f"     {detail.splitlines()[0]}")

    references = _image_references()
    undigested = [reference for reference in references if not reference[3]]
    if undigested:
        _print(
            msg=f"{len(undigested)} image(s) can resolve without a digest -- add "
            "`@sha256:` to the reference, or give a compose tag a mandatory "
            "`${VAR:?}` the stack pins"
        )
        for name, line, reference, _ in undigested:
            _print(msg=f"     {name}:{line}: {reference}")
        return 1

    files = {name for name, *_ in references}
    _print(
        msg=f"OK   every image resolves to a digest ({len(references)} references "
        f"in {len(files)} files)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
