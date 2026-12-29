#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         ops/daemon-update/self_update.py
#  Purpose:      Move a dfe-docker VM toward the newest published stack, one upgrade edge per run
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Move a dfe-docker VM toward the newest published stack, one upgrade edge per run."""

import argparse
import heapq
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

# The tag discovery and the stack lock live in the checkout's scripts/
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
# Bytecode goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(_REPO_ROOT / ".tmp" / "pycache")

import _stack_lock  # noqa: E402
import proof  # noqa: E402
import stack  # noqa: E402
from _common import (  # noqa: E402
    DOTENV_FILE,
    FALSY,
    INGEST_ONLY_KEY,
    POST_ENABLED_KEY,
    _parse_dotenv,
)
from _registry import (  # noqa: E402
    _SEMVER,
    DISCOVERY_WORDS,
    IMAGES_INFIX,
    OUT_DIR,
    RegistryError,
    _is_stable,
    _run,
    _tag_order,
    images_version,
    latest_tag,
    is_downgrade as _is_downgrade,
    list_tags,
    manifest_repo,
    oras_command,
    resolve_digest,
)

STATE_FILENAME = stack.STATE_FILENAME
# The stack-manifest member naming every stack and the upgrade edges between them
GRAPH_MEMBER = "dfe-upgrade-graph.json"
REQUIRE_PROOF_ENV = "DFE_UPDATE_REQUIRE_PROOF"
STOP_DEMO_AFTER_ENV = "DFE_UPDATE_STOP_DEMO_AFTER_HOURS"
# The demo container the tick could not remove, which `make demo-hold` then lets `make down` pass
_DEMO_LEFT_ENV = "DFE_UPDATE_DEMO_LEFT"
# Only the ingest claim: the checkout's other claims describe a stack newer than the running one
_HEALTH_TARGET = ("post", "DFE_POST_INGEST_ONLY=1")
# The longest a repeatedly failing update waits before the next try
_RETRY_CAP_HOURS = 24
_STATUS_ARGS = ("status", "--porcelain", "--untracked-files=no")
_TRUE_VALUES = {"1", "true", "yes"}


class UpdateError(Exception):
    """Raised when discovery or the update run fails."""


@dataclass(frozen=True, slots=True)
class Edge:
    """One upgrade edge: `target` declares `source` in its stack.previous.

    Attributes:
        source: The stack the edge leaves.
        target: The stack the edge reaches.
        tested: Whether a passing upgrade gate ran the edge on the target's pinned digests.
        run: The run that gate names, empty when there is none.
    """

    source: str
    target: str
    tested: bool
    run: str

    @property
    def label(self) -> str:
        """Return TESTED with its run, or DECLARED for an edge no upgrade gate has run."""
        if not (self.tested):
            return "DECLARED"
        return f"TESTED (run {self.run})" if self.run else "TESTED"


@dataclass(frozen=True, slots=True)
class Graph:
    """The upgrade graph a stack manifest publishes.

    Attributes:
        edges: Every declared edge, in the order the graph lists them.
        nodes: Every stack, withdrawn ones included.
        withdrawn: Stacks pulled after their tag was cut, never an edge's target.
    """

    edges: tuple[Edge, ...]
    nodes: tuple[str, ...]
    withdrawn: frozenset[str]


@dataclass(frozen=True, slots=True)
class Pending:
    """An update this updater started and has not finished.

    Attributes:
        source: The stack the box last finished on, None on a first install.
        target: The stack the update moves to.
        attempts: How many times it has been started.
        last_try: When the last attempt started.
        images: The images to remove once it finishes.
        unproven: The stack it started with the self test switched off.
    """

    source: str | None
    target: str
    attempts: int
    last_try: datetime
    images: tuple[str, ...]
    unproven: str | None = None


def _applied_version(*, repo_dir: Path) -> str | None:
    """Return the stack this box runs, None on a first install.

    That is the DFE_STACK_VERSION `make stack` last wrote to .env, by this updater or by hand, the value the proof records its pass against. A discovery word names no stack, so a box with one, or with no .env, falls back to the state file.

    An unfinished update outranks both, because `make stack` writes .env before the update is done. A `make ci` that passes removes its record.
    """
    pending = _read_pending(repo_dir=repo_dir)
    if pending is not None:
        return pending.source
    dotenv = repo_dir / DOTENV_FILE.name
    if dotenv.is_file():
        values = _parse_dotenv(
            text=dotenv.read_text(encoding="utf-8", errors="replace")
        )
        pinned = values.get(stack.STACK_VERSION_KEY, "").strip()
        if pinned and pinned not in DISCOVERY_WORDS:
            return pinned
    return _recorded_version(path=repo_dir / STATE_FILENAME)


def _apply(*, pending: Pending, repo_dir: Path, version: str) -> None:
    """Pin and start the version on a checkout already refreshed.

    `make clean` follows the pin because compose cannot run `down -v` on an unpinned tree. `pending` goes on record just before the pin, the first change to what the box runs, so a killed run is on record too.
    """
    _write_pending(pending=pending, repo_dir=repo_dir)
    targets = [["stack", f"VERSION={version}"]]
    if _flag_set(name="DFE_UPDATE_WIPE_STATE"):
        _log(message="DFE_UPDATE_WIPE_STATE is set, deleting every volume first")
        targets.append(["clean"])
    targets.append(["ci"])
    for target in targets:
        _make(repo_dir=repo_dir, target=target)


def _demo_container(*, repo_dir: Path) -> str:
    """Return the name `make demo` gives its stream container in this checkout."""
    target = "print-demo-container"
    result = subprocess.run(
        ["make", "--silent", "--no-print-directory", target],
        capture_output=True,
        check=False,
        cwd=repo_dir,
        encoding="utf-8",
        errors="replace",
        text=True,
    )
    name = result.stdout.strip()
    if result.returncode != 0 or not (name):
        raise UpdateError(f"'make {target}' failed: {result.stderr.strip()!r}")
    return name


def _demo_hold(*, applied: str | None, hop: str, stream: tuple[str, datetime]) -> str:
    """Return why a streaming demo pack holds the update, empty when it is old enough to stop."""
    name, created = stream
    age = max(0.0, (datetime.now(UTC) - created).total_seconds() / 3600)
    limit = _stop_demo_after_hours()
    if limit is not None and age >= limit:
        return ""
    held = f"holding {applied!r}: the `make demo` pack is streaming ({name}, started {age:.1f} h ago), so {applied!r} -> {hop!r} waits"
    if limit is None:
        return f"{held}. Run `make demo-stop`, or set {STOP_DEMO_AFTER_ENV} to stop it by age"
    return f"{held} until it is {limit:g} h old ({STOP_DEMO_AFTER_ENV})"


def _demo_listed(*, name: str, repo_dir: Path) -> str:
    """Return the id of the running container called `name`, empty when none runs."""
    listed = _docker(
        args=(
            "ps",
            "--quiet",
            "--filter",
            "status=running",
            "--filter",
            f"name=^{re.escape(name)}$",
        ),
        repo_dir=repo_dir,
    )
    if listed.returncode != 0:
        raise UpdateError(f"docker ps failed: {listed.stderr.strip()!r}")
    ids = listed.stdout.split()
    return ids[0] if ids else ""


def _demo_stream(*, repo_dir: Path) -> tuple[str, datetime] | None:
    """Return the running `make demo` stream container and when it was created, None when none runs."""
    name = _demo_container(repo_dir=repo_dir)
    container = _demo_listed(name=name, repo_dir=repo_dir)
    if not (container):
        return None
    created = _docker(
        args=("inspect", "--format", "{{.Created}}", container), repo_dir=repo_dir
    )
    if created.returncode != 0:
        # The pack was removed after `docker ps` listed it
        if f"no such object: {container}" in created.stderr.lower():
            return None
        raise UpdateError(f"docker inspect {name} failed: {created.stderr.strip()!r}")
    try:
        return name, datetime.fromisoformat(created.stdout.strip())
    except ValueError as error:
        raise UpdateError(
            f"docker inspect {name} gave no creation time: {error}"
        ) from error


def _docker(*, args: Sequence[str], repo_dir: Path) -> subprocess.CompletedProcess:
    """Run docker in the checkout and capture what it prints."""
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        check=False,
        cwd=repo_dir,
        encoding="utf-8",
        errors="replace",
        text=True,
    )


def _flag_set(*, name: str) -> bool:
    """Return whether an environment flag is switched on."""
    return os.environ.get(name, "").strip() in _TRUE_VALUES


def _git(*, args: Sequence[str], repo_dir: Path) -> subprocess.CompletedProcess:
    """Run git in the checkout and capture what it prints."""
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
    )


def _health_check(*, applied: str, dry_run: bool, hop: str, repo_dir: Path) -> None:
    """Run the ingest claim of `make post` before the stack on `applied` is left for `hop`, which a dry run only reports.

    Raises:
        UpdateError: When the self test fails, after the checkout is fast-forwarded so a later fix reaches this box.
    """
    if dry_run:
        command = " ".join(("make", *_HEALTH_TARGET))
        _log(message=f"dry-run: would run {command} on {applied!r} before leaving it")
        return
    try:
        _make(repo_dir=repo_dir, target=_HEALTH_TARGET)
    except UpdateError as error:
        held = f"holding {applied!r}: its self test failed, so {applied!r} -> {hop!r} waits: {error}"
        try:
            _refresh_checkout(repo_dir=repo_dir)
        except UpdateError as refresh:
            held = f"{held}. The checkout stayed put: {refresh}"
        raise UpdateError(held) from error


def _identities(*, image: str) -> set[str]:
    """Return the names one image reference answers to, so `x:1` and `x:1@sha256:a` match.

    A reference with a digest answers to its name:tag and to its name@digest. One without answers to its name:tag.
    """
    named, _, digest = image.partition("@")
    name, separator, _tag = named.rpartition(":")
    repository = name if separator and "/" not in _tag else named
    identities = {named}
    if digest:
        identities.add(f"{repository}@{digest}")
    return identities


def _images_in_use(*, repo_dir: Path) -> set[str]:
    """Return the image of every container on the host, running or stopped."""
    listed = _docker(args=("ps", "-a", "--format", "{{.Image}}"), repo_dir=repo_dir)
    if listed.returncode != 0:
        raise UpdateError(f"docker ps failed: {listed.stderr.strip()!r}")
    return {line.strip() for line in listed.stdout.splitlines() if line.strip()}


def _is_string_list(*, value: object) -> bool:
    """Return whether a parsed JSON value is a list of strings."""
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _landing(
    *, allow_prerelease: bool, graph: Graph, latest: str, repo: str
) -> str | None:
    """Return the newest stack this box may land on, None when every candidate is withdrawn.

    That is `latest` unless the graph lists the stack under it as withdrawn. A box following image releases always takes the newest stack, so a withdrawn one is refused there.
    """
    newest = _norm(version=latest.partition(IMAGES_INFIX)[0])
    if newest not in graph.withdrawn:
        return latest
    if stack._repin_requested():
        _log(
            message=f"refusing {latest!r}: {newest!r} is withdrawn, and following image releases always takes the newest stack"
        )
        return None
    published = [tag for tag in list_tags(repo=repo) if _SEMVER.match(tag)]
    allowed = [
        tag
        for tag in published
        if (allow_prerelease or _is_stable(version=tag))
        and _norm(version=tag) not in graph.withdrawn
    ]
    if not (allowed):
        _log(
            message=f"refusing {latest!r}: it is withdrawn, and so is every other stack this box may take"
        )
        return None
    landing = max(allowed, key=_tag_order)
    _log(
        message=f"{latest!r} is withdrawn, so the target is {landing!r}, the newest stack that is not"
    )
    return landing


def _log(*, message: str) -> None:
    """Write one line to the journal."""
    print(f"[dfe-docker-update] {message}", flush=True)


def _make(*, repo_dir: Path, target: Sequence[str]) -> None:
    """Run one make target with its output going straight to the journal."""
    command = " ".join(("make", *target))
    _log(message=f"running: {command}")
    env = {
        **os.environ,
        stack.UPDATE_RUNNING_ENV: "1",
        stack.UPDATE_WIPES_ENV: str(int(_flag_set(name="DFE_UPDATE_WIPE_STATE"))),
    }
    result = subprocess.run(["make", *target], check=False, cwd=repo_dir, env=env)
    if result.returncode != 0:
        raise UpdateError(f"{command!r} failed (exit {result.returncode})")


def _next_hop(
    *,
    allow_prerelease: bool,
    applied: str,
    floor: str | None,
    graph: Graph,
    target: str,
) -> str | None:
    """Return the stack this run moves to on the way from `applied` to `target`, None when no route is allowed.

    Every edge is logged TESTED or DECLARED and only the first is taken. A box on an image mix walks from the stack under it. `floor` is the last stack this box started, which no hop goes below.
    """
    source = applied.partition(IMAGES_INFIX)[0]
    route = _route(
        allow_prerelease=allow_prerelease,
        floor=floor,
        graph=graph,
        source=source,
        target=target,
    )
    if route is None:
        reason = _no_route_reason(
            allow_prerelease=allow_prerelease,
            floor=floor,
            graph=graph,
            source=source,
            target=target,
        )
        _log(message=f"refusing {applied!r} -> {target!r}: {reason}")
        return None
    if not (route):
        _log(
            message=f"{applied!r} is an image mix over {target!r}, so this run pins {target!r} itself"
        )
        return target
    first = route[0]
    untested = sum(1 for edge in route if not edge.tested)
    _log(
        message=f"route {source!r} -> {target!r}: {len(route)} edge(s), {untested} untested, this run takes {first.source!r} -> {first.target!r}"
    )
    for edge in route:
        _log(message=f"  {edge.source} -> {edge.target}: {edge.label}")
    if not (first.tested):
        _log(
            message=f"warning: {first.source!r} -> {first.target!r} is DECLARED, no upgrade gate has run it"
        )
    # The graph's names carry no `v`, so the pin takes the tags' own spelling
    if first.target == _norm(version=target):
        return target
    return f"v{first.target}" if target.startswith("v") else first.target


def _no_route_reason(
    *,
    allow_prerelease: bool,
    floor: str | None,
    graph: Graph,
    source: str,
    target: str,
) -> str:
    """Return why no allowed route joins `source` to `target`, for the refusal line."""
    listed = {_norm(version=node) for node in graph.nodes}
    if _norm(version=source) not in listed:
        return f"{source!r} is not a stack in the upgrade graph {target!r} publishes"
    if _norm(version=target) not in listed:
        return f"{target!r} is not a stack in its own upgrade graph"
    if _norm(version=target) in {_norm(version=name) for name in graph.withdrawn}:
        return f"{target!r} is withdrawn, so nothing upgrades onto it"
    if floor is not None:
        back = _route(
            allow_prerelease=allow_prerelease, graph=graph, source=source, target=target
        )
        if back:
            return f"the route {_route_text(route=back)} goes below {floor!r}, which this box has started, and an update never goes back"
    if not (allow_prerelease):
        stops = _route(allow_prerelease=True, graph=graph, source=source, target=target)
        if stops:
            return f"every route stops at a pre-release stack, the fewest being {_route_text(route=stops)}, and this box takes release stacks only (DFE_UPDATE_ALLOW_PRERELEASE is off)"
    return "no chain of declared upgrade edges joins them"


def _norm(*, version: str) -> str:
    """Return a stack version without its leading `v`, so a tag and a stack name compare equal."""
    return version.removeprefix("v")


def _parse_graph(*, text: str, where: str) -> Graph:
    """Return the graph a manifest's graph member holds, every name without its leading `v`.

    A graph published before edges carried `tested` reads every edge as DECLARED.

    Raises:
        UpdateError: When the member is not the graph's shape.
    """
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as error:
        raise UpdateError(
            f"{where} carries an unreadable {GRAPH_MEMBER}: {error}"
        ) from error
    if not (isinstance(raw, dict)):
        raise UpdateError(f"{where} carries a {GRAPH_MEMBER} that is not an object")
    nodes, edges = raw.get("nodes"), raw.get("edges")
    withdrawn = raw.get("withdrawn", [])
    lists = (
        _is_string_list(value=nodes)
        and isinstance(edges, list)
        and _is_string_list(value=withdrawn)
    )
    if not (lists):
        raise UpdateError(f"{where} carries a {GRAPH_MEMBER} with no node or edge list")
    parsed = []
    for edge in edges:
        named = isinstance(edge, dict) and _is_string_list(
            value=[edge.get("from"), edge.get("to")]
        )
        if not (named):
            raise UpdateError(
                f"{where} carries a {GRAPH_MEMBER} edge with no from or to: {edge!r}"
            )
        run = edge.get("run")
        parsed.append(
            Edge(
                run=run if isinstance(run, str) else "",
                source=_norm(version=edge["from"]),
                target=_norm(version=edge["to"]),
                tested=edge.get("tested") is True,
            )
        )
    names = tuple(dict.fromkeys(_norm(version=node) for node in nodes))
    return Graph(
        edges=tuple(parsed),
        nodes=names,
        withdrawn=frozenset(_norm(version=name) for name in withdrawn),
    )


def _previous_images(*, repo_dir: Path) -> set[str]:
    """Return the images the current pins name, empty when they cannot be read."""
    try:
        return _stack_images(repo_dir=repo_dir)
    except (OSError, UpdateError) as error:
        _log(message=f"warning: previous images unknown, none will be removed: {error}")
        return set()


def _proof_holds(*, applied: str, hop: str, repo_dir: Path) -> bool:
    """Return whether DFE_UPDATE_REQUIRE_PROOF is set and the proof's pass record does not name the running stack.

    The tick then exits 0, so a proof started on the update's success runs again.
    """
    if not (_flag_set(name=REQUIRE_PROOF_ENV)):
        return False
    marker = proof.PROVEN_MARKER.name
    proven = _recorded_version(path=repo_dir / marker)
    if proven == applied:
        return False
    # Under a discovery word in .env the proof names the word and its pins, not `applied`
    dotenv = repo_dir / DOTENV_FILE.name
    if proven and dotenv.is_file():
        values = _parse_dotenv(
            text=dotenv.read_text(encoding="utf-8", errors="replace")
        )
        word = values.get(stack.STACK_VERSION_KEY, "").strip()
        if word in DISCOVERY_WORDS and proven == proof._proven_key(
            env_file=dotenv, version=word
        ):
            return False
    recorded = f"{marker} names {proven!r}" if proven else f"there is no {marker}"
    _log(
        message=f"holding {applied!r}: {recorded}, so {applied!r} -> {hop!r} waits for the proof to pass on {applied!r}, the next tick retries"
    )
    return True


def _prune_images(*, previous: set[str], repo_dir: Path) -> None:
    """Remove the images the previous pin used that nothing uses now.

    Only the previous stack's own references go, so an image pulled by hand stays. A failure is logged and never fails the update, which has already succeeded.
    """
    try:
        keep = _stack_images(repo_dir=repo_dir) | _images_in_use(repo_dir=repo_dir)
    except (OSError, UpdateError) as error:
        _log(
            message=f"warning: image prune skipped, cannot list what is in use: {error}"
        )
        return
    kept = {identity for image in keep for identity in _identities(image=image)}
    removed = 0
    for image in sorted(previous):
        if _identities(image=image) & kept:
            continue
        try:
            result = _docker(args=("image", "rm", image), repo_dir=repo_dir)
        except OSError as error:
            _log(message=f"warning: could not remove {image!r}: {error}")
            continue
        if result.returncode != 0:
            _log(
                message=f"warning: could not remove {image!r}: {result.stderr.strip()!r}"
            )
            continue
        removed += 1
    _log(message=f"removed {removed} image(s) the previous pin used")


def _read_pending(*, repo_dir: Path) -> Pending | None:
    """Return the unfinished update on record, None when there is none.

    Raises:
        UpdateError: When the record cannot be read, since guessing would take a half updated box as current.
    """
    path = repo_dir / stack.UPDATE_PENDING_NAME
    if not (path.is_file()):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        pending = Pending(
            attempts=int(raw["attempts"]),
            images=tuple(raw["images"]),
            last_try=datetime.fromisoformat(raw["last_try"]),
            source=raw["source"],
            target=raw["target"],
            unproven=raw.get("unproven"),
        )
        names = (
            [pending.target]
            if pending.source is None
            else [pending.source, pending.target]
        )
        if not (_is_string_list(value=names) and _is_string_list(value=raw["images"])):
            raise ValueError("a stack or an image is not a string")
        if pending.last_try.tzinfo is None:
            raise ValueError("last_try has no time zone")
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise UpdateError(
            f"{path} is unreadable ({error!r}). Run `make stack VERSION=<stack>` and `make ci` by hand, which removes it once the stack passes"
        ) from error
    return pending


def _recorded_version(*, path: Path) -> str | None:
    """Return the version a one-line record file names, None when there is none."""
    if not (path.is_file()):
        return None
    return path.read_text(encoding="utf-8", errors="replace").strip() or None


def _refresh_checkout(*, repo_dir: Path) -> None:
    """Fast-forward the checkout, refusing uncommitted changes to tracked files."""
    if not ((repo_dir / ".git").exists()):
        _log(message="no .git, so the checkout stays put and compose may lag the pins")
        return
    dirty = _git(args=_STATUS_ARGS, repo_dir=repo_dir)
    if dirty.returncode != 0:
        raise UpdateError(f"git status failed: {dirty.stderr.strip()!r}")
    if dirty.stdout.strip():
        raise UpdateError(
            f"the checkout has uncommitted changes to tracked files: {dirty.stdout.strip()!r}"
        )
    _log(message="running: git pull --ff-only")
    pull = _git(args=("pull", "--ff-only"), repo_dir=repo_dir)
    if pull.returncode != 0:
        detail = pull.stderr.strip() or pull.stdout.strip()
        raise UpdateError(
            f"git pull --ff-only failed, the checkout needs a credential for the remote or has diverged from it: {detail!r}"
        )
    _log(message=pull.stdout.strip())


def _refresh_plan(*, repo_dir: Path) -> str:
    """Return what a refresh would do, for --dry-run."""
    if not ((repo_dir / ".git").exists()):
        return "be skipped, there is no .git, so compose may lag the pins"
    dirty = _git(args=_STATUS_ARGS, repo_dir=repo_dir)
    if dirty.returncode != 0:
        return f"fail, git status errored: {dirty.stderr.strip()!r}"
    if dirty.stdout.strip():
        return "refuse, the checkout has uncommitted changes to tracked files"
    return "run git pull --ff-only"


def _retry_after(*, pending: Pending) -> datetime:
    """Return when an unfinished update may be tried again: at once after one failure, then 2, 4, 8 and 16 hours, then daily."""
    hours = 0
    if pending.attempts > 1:
        hours = min(2 ** min(pending.attempts - 1, 5), _RETRY_CAP_HOURS)
    return pending.last_try + timedelta(hours=hours)


def _route(
    *,
    allow_prerelease: bool,
    floor: str | None = None,
    graph: Graph,
    source: str,
    target: str,
) -> tuple[Edge, ...] | None:
    """Return the edges from `source` to `target`, fewest pre-release stops and then fewest hops.

    The cost is dfe-stack route's, so both name the same route. A withdrawn stack can start a route but never be a stop, and without `allow_prerelease` every stop is a release. No stop ranks below `floor`. Returns an empty route when both name one stack, None when no allowed chain joins them.
    """
    names = {_norm(version=node): node for node in graph.nodes}
    start = names.get(_norm(version=source))
    goal = names.get(_norm(version=target))
    withdrawn = {names.get(_norm(version=name), name) for name in graph.withdrawn}
    if start is None or goal is None or goal in withdrawn:
        return None
    if start == goal:
        return ()
    forward: dict[str, list[Edge]] = {}
    for edge in graph.edges:
        frm = names.get(_norm(version=edge.source))
        to = names.get(_norm(version=edge.target))
        if frm is None or to is None or to in withdrawn:
            continue
        if not (allow_prerelease) and not (_is_stable(version=to)):
            continue
        if floor is not None and _is_downgrade(applied=floor, target=to):
            continue
        forward.setdefault(frm, []).append(
            Edge(run=edge.run, source=frm, target=to, tested=edge.tested)
        )
    best = {start: (0, 0)}
    came_by: dict[str, Edge] = {}
    heap = [(0, 0, start)]
    while heap:
        stops, hops, node = heapq.heappop(heap)
        if node == goal:
            break
        if (stops, hops) > best[node]:
            continue
        for edge in forward.get(node, []):
            stop = edge.target != goal and not (_is_stable(version=edge.target))
            cost = (stops + stop, hops + 1)
            if edge.target not in best or cost < best[edge.target]:
                best[edge.target] = cost
                came_by[edge.target] = edge
                heapq.heappush(heap, (*cost, edge.target))
    if goal not in came_by:
        return None
    route = [came_by[goal]]
    while route[-1].source != start:
        route.append(came_by[route[-1].source])
    return tuple(reversed(route))


def _route_text(*, route: Sequence[Edge]) -> str:
    """Return a route as its stacks joined by arrows."""
    return " -> ".join([route[0].source, *(edge.target for edge in route)])


def _self_test_short(*, repo_dir: Path) -> str:
    """Return why `make ci` here runs less than the whole self test, empty when it runs all of it."""
    dotenv = repo_dir / DOTENV_FILE.name
    values = (
        _parse_dotenv(text=dotenv.read_text(encoding="utf-8", errors="replace"))
        if dotenv.is_file()
        else {}
    )
    # .env wins over the environment, as it does in a recipe of the Makefile that includes it
    enabled = values.get(POST_ENABLED_KEY, os.environ.get(POST_ENABLED_KEY))
    if enabled is not None and enabled.strip().lower() in FALSY:
        return f"{POST_ENABLED_KEY} switches the self test off"
    ingest_only = values.get(INGEST_ONLY_KEY, os.environ.get(INGEST_ONLY_KEY, ""))
    if ingest_only.strip().lower() not in FALSY:
        return f"{INGEST_ONLY_KEY} cuts the self test to ingest"
    return ""


def _stack_images(*, repo_dir: Path) -> set[str]:
    """Return every image the checkout's compose file resolves to under the current pins, across all profiles."""
    resolved = _docker(
        args=(
            "compose",
            "-f",
            "docker-compose.yml",
            "--profile",
            "*",
            "config",
            "--images",
        ),
        repo_dir=repo_dir,
    )
    if resolved.returncode != 0:
        raise UpdateError(f"docker compose config failed: {resolved.stderr.strip()!r}")
    return {line.strip() for line in resolved.stdout.splitlines() if line.strip()}


def _stay(*, dry_run: bool, repo_dir: Path) -> None:
    """Keep the stack this box runs, fast-forwarding the checkout unless it is a dry run.

    Raises:
        UpdateError: When an update off that stack is unfinished, since the box no longer runs it whole.
    """
    pending = _read_pending(repo_dir=repo_dir)
    if pending is not None:
        reason = f"the newest stack this VM may take is {pending.source!r}, the one it left for {pending.target!r}, and an update never goes back"
        if dry_run:
            _log(message=f"dry-run: {reason}")
            return
        raise UpdateError(
            f"{reason}. Run `make stack VERSION=<stack>` and `make ci` by hand"
        )
    if dry_run:
        plan = _refresh_plan(repo_dir=repo_dir)
        _log(message=f"dry-run: already current, checkout refresh would {plan}")
        return
    _refresh_checkout(repo_dir=repo_dir)
    _log(message="already current, checkout refreshed")


def _stop_demo(*, applied: str | None, hop: str, repo_dir: Path) -> None:
    """Clear the demo pack, if one is streaming and old enough.

    Raises:
        UpdateError: When the pack holds the update.
    """
    os.environ.pop(_DEMO_LEFT_ENV, None)
    # One read decides, so a pack that starts after it is never the one stopped
    stream = _demo_stream(repo_dir=repo_dir)
    if stream is None:
        return
    reason = _demo_hold(applied=applied, hop=hop, stream=stream)
    if reason:
        raise UpdateError(reason)
    _log(
        message=f"stopping the `make demo` pack ({stream[0]}, {STOP_DEMO_AFTER_ENV}), which the update does not restart"
    )
    _make(repo_dir=repo_dir, target=["demo-clear"])
    left = _demo_listed(name=stream[0], repo_dir=repo_dir)
    if left:
        _log(message=f"{stream[0]} would not go, and the update goes on")
        os.environ[_DEMO_LEFT_ENV] = left


def _stop_demo_after_hours() -> float | None:
    """Return the age a demo pack must reach before an update stops it, None when it never does."""
    raw = os.environ.get(STOP_DEMO_AFTER_ENV, "").strip()
    if not (raw):
        return None
    try:
        hours = float(raw)
    except ValueError:
        hours = math.nan
    if not (math.isfinite(hours) and hours >= 0):
        raise UpdateError(
            f"{STOP_DEMO_AFTER_ENV} is {raw!r}, not a number of hours from 0 up"
        )
    return hours


def _target(*, allow_prerelease: bool, repo: str) -> tuple[str, str]:
    """Return the version this box should be on and what `make stack` pins to reach it.

    A box following image releases has no stack tag to name that version, so it names the newest stack plus a digest of the image pins laid over it.
    """
    if not (stack._repin_requested()):
        latest = latest_tag(
            prereleases="include" if allow_prerelease else "exclude", repo=repo
        )
        return latest, latest
    word = "rc" if allow_prerelease else "latest"
    prereleases = DISCOVERY_WORDS[word]
    pins = stack._latest_image_pins(prereleases=prereleases)
    version = latest_tag(prereleases=prereleases, repo=repo)
    return images_version(pins=pins.values(), version=version), word


def _tick(*, dry_run: bool, repo_dir: Path) -> None:
    """Discover the newest stack this box may land on and take the next upgrade edge toward it."""
    allow_prerelease = _flag_set(name="DFE_UPDATE_ALLOW_PRERELEASE")
    # A bad setting fails every tick, not only the first one that meets a demo
    _stop_demo_after_hours()
    repo = manifest_repo()
    latest, pin = _target(allow_prerelease=allow_prerelease, repo=repo)
    state_path = repo_dir / STATE_FILENAME
    applied = _applied_version(repo_dir=repo_dir)
    _log(message=f"repo={repo!r} latest={latest!r} applied={applied!r}")

    if applied == latest:
        _stay(dry_run=dry_run, repo_dir=repo_dir)
        return
    # A stack's own graph was cut before any withdrawal of it, so the newest graph of any kind is the one that can name one
    graph = _upgrade_graph(
        repo=repo, version=latest_tag(prereleases="include", repo=repo)
    )
    landing = _landing(
        allow_prerelease=allow_prerelease, graph=graph, latest=latest, repo=repo
    )
    if landing is None:
        return
    if landing != latest:
        latest = pin = landing
        if applied == latest:
            _stay(dry_run=dry_run, repo_dir=repo_dir)
            return
    pending = _read_pending(repo_dir=repo_dir)
    # A stack that only half started may have moved its data on, so nothing below it follows
    started = pending.target if pending is not None else applied
    if started and _is_downgrade(applied=started, target=latest):
        _log(
            message=f"refusing {started!r} -> {latest!r}: the newest stack this VM may take is older than the one it last started"
        )
        return
    hop = latest
    # A failed first install has volumes of its own, so it leaves by a route like a finished one
    origin = applied
    if origin is None and pending is not None:
        if _norm(version=pending.target) != _norm(version=latest):
            origin = pending.target
    # An untouched box, and one following image releases, take that stack directly
    walks = origin is not None and not (stack._repin_requested())
    if walks:
        # From the last stack it finished, never from one whose update failed
        hop = _next_hop(
            allow_prerelease=allow_prerelease,
            applied=origin,
            floor=started,
            graph=graph,
            target=latest,
        )
        if hop is None:
            return
        pin = hop
    # A half updated stack cannot pass its self test, and it passed before the first try
    leaves_whole = applied is not None and pending is None
    # Another restart would only repeat a start nothing can prove
    if pending is not None and pending.unproven == hop:
        short = _self_test_short(repo_dir=repo_dir)
        if short:
            reason = f"{hop!r} is started and not restarted: {short}, so nothing proves it. Undo that for the next tick to run it again and settle it"
            if dry_run:
                _log(message=f"dry-run: {reason}")
                return
            raise UpdateError(reason)
    attempts = 1
    if pending is not None and pending.target == hop:
        attempts = pending.attempts + 1
        due = _retry_after(pending=pending)
        if datetime.now(UTC) < due:
            wait = f"update {applied!r} -> {hop!r} has failed {pending.attempts} times, next try after {due:%Y-%m-%dT%H:%MZ}"
            if dry_run:
                _log(message=f"dry-run: {wait}")
                return
            raise UpdateError(wait)
    # `make ci` removes a streaming pack, so look before anything changes
    stream = _demo_stream(repo_dir=repo_dir)
    reason = (
        _demo_hold(applied=applied, hop=hop, stream=stream)
        if stream is not None
        else ""
    )
    if reason:
        if not (dry_run):
            raise UpdateError(reason)
        _log(message=f"dry-run: would be {reason}")
        return
    # After the demo hold: this exit 0 starts a proof, whose `make ci` removes a pack
    if (
        leaves_whole
        and walks
        and _proof_holds(applied=applied, hop=hop, repo_dir=repo_dir)
    ):
        return
    if leaves_whole:
        _health_check(applied=applied, dry_run=dry_run, hop=hop, repo_dir=repo_dir)
    if dry_run:
        if stream is not None:
            _log(message=f"dry-run: would run make demo-clear on {stream[0]}")
        _log(message=f"dry-run: would update {applied!r} -> {hop!r}")
        _log(
            message=f"dry-run: checkout refresh would {_refresh_plan(repo_dir=repo_dir)}"
        )
        if _flag_set(name="DFE_UPDATE_WIPE_STATE"):
            _log(
                message="dry-run: DFE_UPDATE_WIPE_STATE is set, every volume would be deleted"
            )
        return

    _log(message=f"updating {applied!r} -> {hop!r}, attempt {attempts}")
    previous = _previous_images(repo_dir=repo_dir)
    if pending is not None:
        previous |= set(pending.images)
    record = Pending(
        attempts=attempts,
        images=tuple(sorted(previous)),
        last_try=datetime.now(UTC),
        source=applied,
        target=hop,
    )
    try:
        # A checkout that cannot move must not cost the box its demo
        _refresh_checkout(repo_dir=repo_dir)
        _make(repo_dir=repo_dir, target=["init"])
        _stop_demo(applied=applied, hop=hop, repo_dir=repo_dir)
        _apply(pending=record, repo_dir=repo_dir, version=pin)
    except UpdateError as error:
        raise UpdateError(
            f"update {applied!r} -> {hop!r} failed on attempt {attempts}: {error}"
        ) from error
    # `make stack` renames the record when the image releases moved under it
    written = _read_pending(repo_dir=repo_dir)
    if written is not None:
        record, hop = written, written.target
    short = _self_test_short(repo_dir=repo_dir)
    if short:
        _write_pending(pending=replace(record, unproven=hop), repo_dir=repo_dir)
        raise UpdateError(
            f"{applied!r} -> {hop!r} stays on record: {short}, so nothing proved {hop!r}"
        )
    state_path.write_text(f"{hop}\n", encoding="utf-8", newline="\n")
    (repo_dir / stack.UPDATE_PENDING_NAME).unlink(missing_ok=True)
    _log(message=f"updated to {hop!r}")
    _prune_images(previous=previous, repo_dir=repo_dir)


def _upgrade_graph(*, repo: str, version: str) -> Graph:
    """Return the upgrade graph stack `version`'s manifest carries, pulled by digest once its signature checks as `make stack` does.

    Raises:
        UpdateError: When the signature check, the pull or the member fails, or the graph does not list `version`.
    """
    pinned = f"{repo}@{resolve_digest(reference=f'{repo}:{version}')}"
    try:
        stack._verify_signature(pinned)
    except stack.StackError as error:
        raise UpdateError(str(error)) from error
    with tempfile.TemporaryDirectory(prefix="dfe-graph-") as tmp:
        oras = oras_command(mount=Path(tmp))
        # Under docker the image writes to its own mount point, not the host path
        target = OUT_DIR if oras[0] == "docker" else tmp
        pulled = _run(cmd=[*oras, "pull", "--output", target, pinned])
        if pulled.returncode != 0:
            detail = pulled.stderr.strip() or pulled.stdout.strip()
            raise UpdateError(f"oras pull {pinned} failed: {detail}")
        member = Path(tmp) / GRAPH_MEMBER
        if not (member.is_file()):
            raise UpdateError(
                f"{pinned} carries no {GRAPH_MEMBER}, so no route to {version!r} can be checked"
            )
        text = member.read_text(encoding="utf-8", errors="replace")
    graph = _parse_graph(text=text, where=pinned)
    if _norm(version=version) not in graph.nodes:
        raise UpdateError(
            f"{pinned} is tagged {version!r}, but its {GRAPH_MEMBER} does not list that stack"
        )
    return graph


def _write_pending(*, pending: Pending, repo_dir: Path) -> None:
    """Replace the unfinished update record in one step."""
    path = repo_dir / stack.UPDATE_PENDING_NAME
    scratch = path.with_name(f"{path.name}.tmp")
    record = asdict(pending) | {"last_try": pending.last_try.isoformat()}
    scratch.write_text(f"{json.dumps(record)}\n", encoding="utf-8", newline="\n")
    scratch.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report the latest and applied versions and exit without updating",
    )
    args = parser.parse_args()

    try:
        # A dry run changes nothing, so it takes no lock
        if args.dry_run:
            _tick(dry_run=True, repo_dir=_REPO_ROOT)
            return 0
        with _stack_lock.stack_lock(directory=_REPO_ROOT) as held:
            if not (held):
                _log(
                    message=f"skipping this tick: a proof, another update or a `make ci` by hand holds {_stack_lock.LOCK_FILENAME!r}, the next tick retries"
                )
                # The unit must not turn green over a half updated box
                return 1 if _read_pending(repo_dir=_REPO_ROOT) is not None else 0
            _tick(dry_run=False, repo_dir=_REPO_ROOT)
            # A tick that moved nowhere must not report a half updated box as healthy
            pending = _read_pending(repo_dir=_REPO_ROOT)
            if pending is not None:
                raise UpdateError(
                    f"the update {pending.source!r} -> {pending.target!r} is still unfinished. `make stack VERSION=<stack>` and `make ci` by hand settle it"
                )
    except (OSError, RegistryError, UpdateError) as error:
        _log(message=f"error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
