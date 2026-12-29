#  Project:      dfe-docker
#  File:         tests/test_self_update.py
#  Purpose:      Assert the VM updater's update order, version floor, upgrade walk, checkout refresh, demo hold, retry of a failed update and lock
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on the daemon updater that need no stack and no registry."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import NotRequired, TypedDict

import pytest

import _common
import _stack_lock
import post
import proof
import stack
from _registry import RegistryError, images_version
from test_make_local import _RESOLVER
from test_make_local import _make as _run_make

UPDATER_DIR = Path(__file__).resolve().parents[2] / "ops" / "daemon-update"
if str(UPDATER_DIR) not in sys.path:
    sys.path.insert(0, str(UPDATER_DIR))

import self_update  # noqa: E402

_DEMO_NAME = "box-demo-syslog-stream"
# Kept before any test replaces them
_REAL_LICENCE_INFO = post._broker_licence_info
_REAL_LOGIN = post.login
_REAL_WEAK_SECRETS = post._weak_secrets
_IMAGE_PINS = {"DFE_ENGINE_VERSION": "DFE_ENGINE_VERSION=v2@sha256:b"}
_IMAGE_TARGET = images_version(pins=_IMAGE_PINS.values(), version="2.2.1")
_OLD_IMAGE_TARGET = "2.2.1+images.000000000000"


def _graph(*edges: tuple[str, str, bool], withdrawn: Sequence[str] = ()) -> str:
    """Return an upgrade graph member, each edge (from, to, tested), a tested edge naming run 7."""
    nodes = sorted({name for edge in edges for name in edge[:2]} | set(withdrawn))
    rows = [
        {"from": source, "run": "7", "tested": True, "to": target}
        if tested
        else {"from": source, "to": target}
        for source, target, tested in edges
    ]
    graph = {"edges": rows, "nodes": nodes}
    if withdrawn:
        graph["withdrawn"] = list(withdrawn)
    return json.dumps(graph)


# The step every older case takes, from a graph published before edges carried `tested`
_RC_STEP = json.dumps(
    {
        "edges": [{"from": "2.2.0-rc.13", "to": "2.2.0-rc.14"}],
        "nodes": ["2.2.0-rc.13", "2.2.0-rc.14"],
    }
)
_TWO_HOPS = _graph(("2.2.3", "2.2.4", True), ("2.2.4", "2.2.5", False))
_RC_DETOUR = _graph(("2.2.3", "2.2.4-rc.1", False), ("2.2.4-rc.1", "2.2.4", False))
_RELEASE_DETOUR = _graph(
    ("2.2.3", "2.2.4-rc.1", True),
    ("2.2.4-rc.1", "2.2.5", True),
    ("2.2.3", "2.2.4", False),
    ("2.2.4", "2.2.4-fix.1", False),
    ("2.2.4-fix.1", "2.2.5", False),
)
_THROUGH_WITHDRAWN = _graph(
    ("2.2.3", "2.2.4", True), ("2.2.4", "2.2.5", True), withdrawn=["2.2.4"]
)
_WITHDRAWN_NEWEST = _graph(
    ("2.2.3", "2.2.4", True), ("2.2.4", "2.2.5", True), withdrawn=["2.2.5"]
)


class ApplyCase(TypedDict):
    """The wipe flag and the steps an update runs, in order."""

    expected: list[str]
    wipe: str


class DemoCase(TypedDict):
    """A demo pack and the stop setting, and what one tick does about them."""

    after: str
    age_hours: float | None
    dry_run: bool
    expected_applied: list[str]
    expected_code: int
    expected_log: list[str]
    expected_make: list[str]
    stops: bool


class ImageReleasesCase(TypedDict):
    """A state file and flag, and what one tick following image releases does."""

    allow_prerelease: str
    applied: str
    dry_run: bool
    expected_applied: list[str]
    expected_log: str
    expected_prereleases: list[str]
    expected_refreshed: bool
    expected_state: str


class IsDowngradeCase(TypedDict):
    """An applied version, a target and whether moving to it is refused."""

    applied: str
    expected: bool
    target: str


class MainCase(TypedDict):
    """A state file, the newest tag and what one tick does about them."""

    applied: str
    dry_run: bool
    expected_applied: list[str]
    expected_log: str
    expected_refreshed: bool
    expected_state: str
    latest: str


class ParseGraphCase(TypedDict):
    """A graph member that is not the graph's shape and the words its refusal uses."""

    expected: str
    text: str


class PruneCase(TypedDict):
    """The previous and new stacks' images, the images containers use and what is removed."""

    expected_log: str
    expected_removed: list[str]
    failing: set[str]
    in_use: set[str]
    new_stack: set[str]
    previous: set[str]


class RefreshPlanCase(TypedDict):
    """A checkout's state and the words --dry-run uses for it."""

    dirty: bool
    expected: str


class WithdrawnCase(TypedDict):
    """The graph and newest stack a box finds after its update from 2.2.0-rc.13 to 2.2.0-rc.14 failed and rc.14 was withdrawn, and the stack it moves to, empty when it stays."""

    expected_log: str
    graph: str
    latest: str
    moves_to: str


class WalkCase(TypedDict):
    """A published upgrade graph, the applied and newest stacks, and what one tick does about them.

    `applied` is the state file and `pinned` the .env DFE_STACK_VERSION, each absent when empty.
    """

    allow_prerelease: str
    applied: str
    dry_run: bool
    expected_applied: list[str]
    expected_code: int
    expected_graphs: list[str]
    expected_log: list[str]
    expected_posts: int
    expected_state: str
    graph: str
    latest: str
    pinned: NotRequired[str]
    post_fails: bool
    proven: str
    require_proof: str
    # The target of a first install on record as unfinished
    started: NotRequired[str]


APPLY_CASES = [
    ApplyCase(
        expected=["stack VERSION=2.2.0", "ci"],
        wipe="",
    ),
    ApplyCase(
        expected=["stack VERSION=2.2.0", "clean", "ci"],
        wipe="1",
    ),
]
IMAGE_RELEASES_CASES = [
    ImageReleasesCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["latest"],
        expected_log=f"updated to {_IMAGE_TARGET!r}",
        expected_prereleases=["fallback", "fallback", "include"],
        expected_refreshed=True,
        expected_state=_IMAGE_TARGET,
    ),
    ImageReleasesCase(
        allow_prerelease="",
        applied="2.2.1",
        dry_run=False,
        expected_applied=["latest"],
        expected_log=f"updated to {_IMAGE_TARGET!r}",
        expected_prereleases=["fallback", "fallback", "include"],
        expected_refreshed=True,
        expected_state=_IMAGE_TARGET,
    ),
    ImageReleasesCase(
        allow_prerelease="",
        applied=_OLD_IMAGE_TARGET,
        dry_run=False,
        expected_applied=["latest"],
        expected_log=f"updated to {_IMAGE_TARGET!r}",
        expected_prereleases=["fallback", "fallback", "include"],
        expected_refreshed=True,
        expected_state=_IMAGE_TARGET,
    ),
    ImageReleasesCase(
        allow_prerelease="1",
        applied=_OLD_IMAGE_TARGET,
        dry_run=False,
        expected_applied=["rc"],
        expected_log=f"updated to {_IMAGE_TARGET!r}",
        expected_prereleases=["include", "include", "include"],
        expected_refreshed=True,
        expected_state=_IMAGE_TARGET,
    ),
    ImageReleasesCase(
        allow_prerelease="",
        applied=_IMAGE_TARGET,
        dry_run=False,
        expected_applied=[],
        expected_log="checkout refreshed",
        expected_prereleases=["fallback", "fallback"],
        expected_refreshed=True,
        expected_state=_IMAGE_TARGET,
    ),
    ImageReleasesCase(
        allow_prerelease="",
        applied=_OLD_IMAGE_TARGET,
        dry_run=True,
        expected_applied=[],
        expected_log="dry-run: would update",
        expected_prereleases=["fallback", "fallback", "include"],
        expected_refreshed=False,
        expected_state=_OLD_IMAGE_TARGET,
    ),
]
IS_DOWNGRADE_CASES = [
    IsDowngradeCase(applied="2.2.1", expected=False, target=_IMAGE_TARGET),
    IsDowngradeCase(applied=_IMAGE_TARGET, expected=False, target="2.2.1"),
    IsDowngradeCase(applied="2.2.0-rc.13", expected=True, target="2.2.0-rc.12"),
    IsDowngradeCase(applied="2.2.0-rc.13", expected=False, target="2.2.0-rc.14"),
    IsDowngradeCase(applied="2.2.0-rc.13", expected=False, target="2.2.0-rc.13"),
    IsDowngradeCase(applied="2.2.0", expected=True, target="2.2.0-rc.14"),
    IsDowngradeCase(applied="2.2.0-rc.14", expected=False, target="2.2.0"),
    IsDowngradeCase(applied="2.3.0", expected=True, target="2.2.9"),
    IsDowngradeCase(applied="2.2.2", expected=False, target="2.2.2-fix.1"),
    IsDowngradeCase(applied="2.2.2-fix.1", expected=True, target="2.2.2"),
    IsDowngradeCase(applied="2.2.2-fix.2", expected=True, target="2.2.2-fix.1"),
    IsDowngradeCase(applied="2.2.2-fix.1", expected=False, target="2.2.3-rc.1"),
    IsDowngradeCase(applied="hand-edited", expected=False, target="2.2.0-rc.12"),
    IsDowngradeCase(applied="2.2.0-rc.13", expected=False, target="not-a-version"),
]
MAIN_CASES = [
    MainCase(
        applied="",
        dry_run=False,
        expected_applied=["2.2.0-rc.14"],
        expected_log="updated to '2.2.0-rc.14'",
        expected_refreshed=True,
        expected_state="2.2.0-rc.14",
        latest="2.2.0-rc.14",
    ),
    MainCase(
        applied="2.2.0-rc.13",
        dry_run=False,
        expected_applied=["2.2.0-rc.14"],
        expected_log="updated to '2.2.0-rc.14'",
        expected_refreshed=True,
        expected_state="2.2.0-rc.14",
        latest="2.2.0-rc.14",
    ),
    MainCase(
        applied="2.2.0-rc.13",
        dry_run=False,
        expected_applied=[],
        expected_log="refusing '2.2.0-rc.13' -> '2.2.0-rc.12'",
        expected_refreshed=False,
        expected_state="2.2.0-rc.13",
        latest="2.2.0-rc.12",
    ),
    MainCase(
        applied="2.2.1-rc.6",
        dry_run=False,
        expected_applied=[],
        expected_log="checkout refreshed",
        expected_refreshed=True,
        expected_state="2.2.1-rc.6",
        latest="2.2.1-rc.6",
    ),
    MainCase(
        applied="2.2.1-rc.6",
        dry_run=True,
        expected_applied=[],
        expected_log="dry-run: already current",
        expected_refreshed=False,
        expected_state="2.2.1-rc.6",
        latest="2.2.1-rc.6",
    ),
    MainCase(
        applied="2.2.0-rc.13",
        dry_run=True,
        expected_applied=[],
        expected_log="dry-run: would update '2.2.0-rc.13' -> '2.2.0-rc.14'",
        expected_refreshed=False,
        expected_state="2.2.0-rc.13",
        latest="2.2.0-rc.14",
    ),
]
PARSE_GRAPH_CASES = [
    ParseGraphCase(expected="unreadable", text="{"),
    ParseGraphCase(expected="not an object", text="[]"),
    ParseGraphCase(expected="no node or edge list", text='{"edges": []}'),
    ParseGraphCase(
        expected="no node or edge list",
        text='{"edges": [], "nodes": ["2.2.3", 4]}',
    ),
    ParseGraphCase(
        expected="no from or to",
        text='{"edges": [{"from": "2.2.3"}], "nodes": ["2.2.3"]}',
    ),
]
PRUNE_CASES = [
    PruneCase(
        expected_log="removed 2 image(s)",
        expected_removed=["a:1@sha256:a", "b:1@sha256:b"],
        failing=set(),
        in_use=set(),
        new_stack={"a:2@sha256:c"},
        previous={"a:1@sha256:a", "b:1@sha256:b"},
    ),
    PruneCase(
        expected_log="removed 1 image(s)",
        expected_removed=["a:1@sha256:a"],
        failing=set(),
        in_use=set(),
        new_stack={"b:1@sha256:b"},
        previous={"a:1@sha256:a", "b:1@sha256:b"},
    ),
    PruneCase(
        expected_log="removed 1 image(s)",
        expected_removed=["b:1@sha256:b"],
        failing=set(),
        in_use={"a:1@sha256:a"},
        new_stack=set(),
        previous={"a:1@sha256:a", "b:1@sha256:b"},
    ),
    PruneCase(
        expected_log="warning: could not remove 'a:1@sha256:a': 'boom'",
        expected_removed=["a:1@sha256:a", "b:1@sha256:b"],
        failing={"a:1@sha256:a"},
        in_use=set(),
        new_stack=set(),
        previous={"a:1@sha256:a", "b:1@sha256:b"},
    ),
    PruneCase(
        expected_log="removed 0 image(s)",
        expected_removed=[],
        failing=set(),
        in_use=set(),
        new_stack={"x:1@sha256:abc"},
        previous={"x:1"},
    ),
    PruneCase(
        expected_log="removed 0 image(s)",
        expected_removed=[],
        failing=set(),
        in_use=set(),
        new_stack={"x:2@sha256:abc"},
        previous={"x:1@sha256:abc"},
    ),
    PruneCase(
        expected_log="removed 0 image(s)",
        expected_removed=[],
        failing=set(),
        in_use=set(),
        new_stack=set(),
        previous=set(),
    ),
]
REFRESH_PLAN_CASES = [
    RefreshPlanCase(dirty=False, expected="run git pull --ff-only"),
    RefreshPlanCase(dirty=True, expected="refuse"),
]
WITHDRAWN_CASES = [
    pytest.param(
        WithdrawnCase(
            expected_log="updated to '2.2.0-rc.15'",
            graph=_graph(
                ("2.2.0-rc.13", "2.2.0-rc.14", True),
                ("2.2.0-rc.13", "2.2.0-rc.15", True),
                withdrawn=["2.2.0-rc.14"],
            ),
            latest="2.2.0-rc.15",
            moves_to="2.2.0-rc.15",
        ),
        id="an-edge-from-the-stack-it-finished",
    ),
    pytest.param(
        WithdrawnCase(
            expected_log="refusing '2.2.0-rc.13' -> '2.2.0-rc.15': no chain of declared upgrade edges joins them",
            graph=_graph(
                ("2.2.0-rc.13", "2.2.0-rc.14", True),
                ("2.2.0-rc.14", "2.2.0-rc.15", True),
                withdrawn=["2.2.0-rc.14"],
            ),
            latest="2.2.0-rc.15",
            moves_to="",
        ),
        id="an-edge-from-the-withdrawn-stack-alone",
    ),
    pytest.param(
        WithdrawnCase(
            expected_log="the route 2.2.0-rc.13 -> 2.2.0-rc.13.1 -> 2.2.0-rc.15 goes below '2.2.0-rc.14'",
            graph=_graph(
                ("2.2.0-rc.13", "2.2.0-rc.14", True),
                ("2.2.0-rc.13", "2.2.0-rc.13.1", True),
                ("2.2.0-rc.13.1", "2.2.0-rc.15", True),
                withdrawn=["2.2.0-rc.14"],
            ),
            latest="2.2.0-rc.15",
            moves_to="",
        ),
        id="a-route-that-would-go-back",
    ),
    pytest.param(
        WithdrawnCase(
            expected_log="older than the one it last started",
            graph=_graph(
                ("2.2.0-rc.13", "2.2.0-rc.14", True),
                ("2.2.0-rc.13", "2.2.0-rc.13.1", True),
                withdrawn=["2.2.0-rc.14"],
            ),
            latest="2.2.0-rc.14",
            moves_to="",
        ),
        id="only-an-older-stack-is-left",
    ),
]
WALK_CASES = [
    WalkCase(
        allow_prerelease="",
        applied="2.1.9",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "refusing '2.1.9' -> '2.2.5': '2.1.9' is not a stack in the upgrade graph '2.2.5' publishes"
        ],
        expected_posts=0,
        expected_state="2.1.9",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.3' -> '2.2.5': 2 edge(s), 1 untested, this run takes '2.2.3' -> '2.2.4'",
            "  2.2.3 -> 2.2.4: TESTED (run 7)",
            "  2.2.4 -> 2.2.5: DECLARED",
            "updated to '2.2.4'",
        ],
        expected_posts=1,
        expected_state="2.2.4",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.4' -> '2.2.5': 1 edge(s), 1 untested, this run takes '2.2.4' -> '2.2.5'",
            "warning: '2.2.4' -> '2.2.5' is DECLARED, no upgrade gate has run it",
            "updated to '2.2.5'",
        ],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=True,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.3' -> '2.2.5': 2 edge(s), 1 untested, this run takes '2.2.3' -> '2.2.4'",
            "dry-run: would run make post DFE_POST_INGEST_ONLY=1 on '2.2.3' before leaving it",
            "dry-run: would update '2.2.3' -> '2.2.4'",
        ],
        expected_posts=0,
        expected_state="2.2.3",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["updated to '2.2.5'"],
        expected_posts=0,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.4"],
        expected_log=[
            "refusing '2.2.3' -> '2.2.4': every route stops at a pre-release stack, the fewest being 2.2.3 -> 2.2.4-rc.1 -> 2.2.4, and this box takes release stacks only (DFE_UPDATE_ALLOW_PRERELEASE is off)"
        ],
        expected_posts=0,
        expected_state="2.2.3",
        graph=_RC_DETOUR,
        latest="2.2.4",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="1",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["2.2.4-rc.1"],
        expected_code=0,
        expected_graphs=["2.2.4"],
        expected_log=[
            "route '2.2.3' -> '2.2.4': 2 edge(s), 2 untested, this run takes '2.2.3' -> '2.2.4-rc.1'"
        ],
        expected_posts=1,
        expected_state="2.2.4-rc.1",
        graph=_RC_DETOUR,
        latest="2.2.4",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="1",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.3' -> '2.2.5': 3 edge(s), 3 untested, this run takes '2.2.3' -> '2.2.4'"
        ],
        expected_posts=1,
        expected_state="2.2.4",
        graph=_RELEASE_DETOUR,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=["2.2.4-fix.1"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.4' -> '2.2.5': 2 edge(s), 2 untested, this run takes '2.2.4' -> '2.2.4-fix.1'"
        ],
        expected_posts=1,
        expected_state="2.2.4-fix.1",
        graph=_RELEASE_DETOUR,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.3' -> '2.2.5': 3 edge(s), 3 untested, this run takes '2.2.3' -> '2.2.4'",
            "  2.2.4 -> 2.2.4-fix.1: DECLARED",
        ],
        expected_posts=1,
        expected_state="2.2.4",
        graph=_RELEASE_DETOUR,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.2",
        dry_run=False,
        expected_applied=["2.2.2-fix.1"],
        expected_code=0,
        expected_graphs=["2.2.2-fix.1"],
        expected_log=[
            "route '2.2.2' -> '2.2.2-fix.1': 1 edge(s), 0 untested, this run takes '2.2.2' -> '2.2.2-fix.1'",
            "updated to '2.2.2-fix.1'",
        ],
        expected_posts=1,
        expected_state="2.2.2-fix.1",
        graph=_graph(("2.2.2", "2.2.2-fix.1", True)),
        latest="2.2.2-fix.1",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "refusing '2.2.3' -> '2.2.5': no chain of declared upgrade edges joins them"
        ],
        expected_posts=0,
        expected_state="2.2.3",
        graph=_THROUGH_WITHDRAWN,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.4' -> '2.2.5': 1 edge(s), 0 untested, this run takes '2.2.4' -> '2.2.5'",
            "  2.2.4 -> 2.2.5: TESTED (run 7)",
        ],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_THROUGH_WITHDRAWN,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "'2.2.5' is withdrawn, so the target is '2.2.4', the newest stack that is not",
            "already current, checkout refreshed",
        ],
        expected_posts=0,
        expected_state="2.2.4",
        graph=_graph(("2.2.4", "2.2.5", True), withdrawn=["2.2.5"]),
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=[],
        expected_code=1,
        expected_graphs=["2.2.5"],
        expected_log=[
            "error: holding '2.2.3': its self test failed, so '2.2.3' -> '2.2.4' waits: 'make post DFE_POST_INGEST_ONLY=1' failed (exit 1)"
        ],
        expected_posts=1,
        expected_state="2.2.3",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=True,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "holding '2.2.4': .dfe-proof-passed names '2.2.3', so '2.2.4' -> '2.2.5' waits for the proof to pass on '2.2.4', the next tick retries"
        ],
        expected_posts=0,
        expected_state="2.2.4",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="2.2.3",
        require_proof="1",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "holding '2.2.4': there is no .dfe-proof-passed, so '2.2.4' -> '2.2.5' waits for the proof to pass on '2.2.4', the next tick retries"
        ],
        expected_posts=0,
        expected_state="2.2.4",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="1",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["updated to '2.2.5'"],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="2.2.4",
        require_proof="1",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4+images.1a2b3c4d5e6f",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.4' -> '2.2.5': 1 edge(s), 1 untested, this run takes '2.2.4' -> '2.2.5'"
        ],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.5+images.1a2b3c4d5e6f",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "'2.2.5+images.1a2b3c4d5e6f' is an image mix over '2.2.5', so this run pins '2.2.5' itself"
        ],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=[],
        expected_code=1,
        expected_graphs=["2.2.5"],
        expected_log=["error: 2.2.5 carries an unreadable dfe-upgrade-graph.json"],
        expected_posts=0,
        expected_state="2.2.3",
        graph="{",
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "latest='2.2.5' applied='2.2.3'",
            "route '2.2.3' -> '2.2.5': 2 edge(s), 1 untested, this run takes '2.2.3' -> '2.2.4'",
        ],
        expected_posts=1,
        expected_state="2.2.4",
        graph=_TWO_HOPS,
        latest="2.2.5",
        pinned="2.2.3",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["updated to '2.2.5'"],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        pinned="2.2.4",
        post_fails=False,
        proven="2.2.4",
        require_proof="1",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.4' -> '2.2.5': 1 edge(s), 1 untested, this run takes '2.2.4' -> '2.2.5'"
        ],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        pinned="2.2.4",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.3' -> '2.2.5': 2 edge(s), 1 untested, this run takes '2.2.3' -> '2.2.4'"
        ],
        expected_posts=1,
        expected_state="2.2.4",
        graph=_TWO_HOPS,
        latest="2.2.5",
        pinned="latest",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "'2.2.5' is withdrawn, so the target is '2.2.4', the newest stack that is not",
            "updated to '2.2.4'",
        ],
        expected_posts=0,
        expected_state="2.2.4",
        graph=_WITHDRAWN_NEWEST,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "refusing '2.2.5': it is withdrawn, and so is every other stack this box may take"
        ],
        expected_posts=0,
        expected_state="",
        graph=_graph(("2.2.4", "2.2.5", True), withdrawn=["2.2.4", "2.2.5"]),
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.5+images.1a2b3c4d5e6f",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "'2.2.5' is withdrawn, so the target is '2.2.4', the newest stack that is not",
            "refusing '2.2.5+images.1a2b3c4d5e6f' -> '2.2.4': the newest stack this VM may take is older than the one it last started",
        ],
        expected_posts=0,
        expected_state="2.2.5+images.1a2b3c4d5e6f",
        graph=_WITHDRAWN_NEWEST,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "route '2.2.4' -> '2.2.5': 1 edge(s), 0 untested, this run takes '2.2.4' -> '2.2.5'"
        ],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_graph(("v2.2.4", "2.2.5", True), ("2.2.3", "2.2.4", True)),
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=["v2.2.5"],
        expected_code=0,
        expected_graphs=["v2.2.5"],
        expected_log=["updated to 'v2.2.5'"],
        expected_posts=1,
        expected_state="v2.2.5",
        graph=_graph(("2.2.4", "2.2.5", True)),
        latest="v2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    # A stop on the way keeps the tags' `v`
    WalkCase(
        allow_prerelease="",
        applied="2.2.3",
        dry_run=False,
        expected_applied=["v2.2.4"],
        expected_code=0,
        expected_graphs=["v2.2.5"],
        expected_log=["updated to 'v2.2.4'"],
        expected_posts=1,
        expected_state="v2.2.4",
        graph=_TWO_HOPS,
        latest="v2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    # A finished stack is as much a floor as a half started one
    WalkCase(
        allow_prerelease="",
        applied="2.2.4",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=[
            "refusing '2.2.4' -> '2.2.5': the route 2.2.4 -> 2.2.3 -> 2.2.5 goes below '2.2.4'"
        ],
        expected_posts=0,
        expected_state="2.2.4",
        graph=_graph(("2.2.4", "2.2.3", True), ("2.2.3", "2.2.5", True)),
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=[],
        expected_code=1,
        expected_graphs=["2.2.5"],
        expected_log=[
            "refusing '2.2.3' -> '2.2.5': no chain of declared upgrade edges joins them"
        ],
        expected_posts=0,
        expected_state="",
        graph=_THROUGH_WITHDRAWN,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
        started="2.2.3",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["2.2.4"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["updated to '2.2.4'"],
        expected_posts=0,
        expected_state="2.2.4",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
        started="2.2.3",
    ),
    WalkCase(
        allow_prerelease="",
        applied="",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["updated to '2.2.5'"],
        expected_posts=0,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        post_fails=False,
        proven="",
        require_proof="",
        started="2.2.5",
    ),
    # Repinning was switched off: .env still says `latest`, which is what the proof names
    WalkCase(
        allow_prerelease="",
        applied="2.2.4+images.1a2b3c4d5e6f",
        dry_run=False,
        expected_applied=["2.2.5"],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["updated to '2.2.5'"],
        expected_posts=1,
        expected_state="2.2.5",
        graph=_TWO_HOPS,
        latest="2.2.5",
        pinned="latest",
        post_fails=False,
        proven=images_version(
            pins=[f"{stack.STACK_VERSION_KEY}=latest"], version="latest"
        ),
        require_proof="1",
    ),
    WalkCase(
        allow_prerelease="",
        applied="2.2.4+images.1a2b3c4d5e6f",
        dry_run=False,
        expected_applied=[],
        expected_code=0,
        expected_graphs=["2.2.5"],
        expected_log=["waits for the proof to pass"],
        expected_posts=0,
        expected_state="2.2.4+images.1a2b3c4d5e6f",
        graph=_TWO_HOPS,
        latest="2.2.5",
        pinned="latest",
        post_fails=False,
        proven="latest+images.000000000000",
        require_proof="1",
    ),
]


def _demo_case(
    *,
    after: str = "",
    age_hours: float | None = 30.0,
    dry_run: bool = False,
    expected_applied: list[str] | None = None,
    expected_code: int = 1,
    expected_log: list[str],
    expected_make: list[str] | None = None,
    stops: bool = True,
) -> DemoCase:
    """One demo hold case, by default a 30 hour old pack that holds the update."""
    return DemoCase(
        after=after,
        age_hours=age_hours,
        dry_run=dry_run,
        expected_applied=expected_applied or [],
        expected_code=expected_code,
        expected_log=expected_log,
        expected_make=expected_make or [],
        stops=stops,
    )


DEMO_CASES = [
    pytest.param(
        _demo_case(
            age_hours=None,
            expected_applied=["2.2.0-rc.14"],
            expected_code=0,
            expected_log=["updated to '2.2.0-rc.14'"],
        ),
        id="no-demo",
    ),
    pytest.param(
        _demo_case(
            expected_log=[
                f"the `make demo` pack is streaming ({_DEMO_NAME}, started 30.0 h ago)",
                "Run `make demo-stop`, or set DFE_UPDATE_STOP_DEMO_AFTER_HOURS",
            ]
        ),
        id="held-and-never-stopped-by-default",
    ),
    pytest.param(
        _demo_case(after="48", expected_log=[_DEMO_NAME, "until it is 48 h old"]),
        id="younger-than-the-limit-holds",
    ),
    pytest.param(
        _demo_case(
            after="24",
            expected_applied=["2.2.0-rc.14"],
            expected_code=0,
            expected_log=[f"stopping the `make demo` pack ({_DEMO_NAME}"],
            expected_make=["init", "demo-clear"],
        ),
        id="older-than-the-limit-is-stopped",
    ),
    pytest.param(
        _demo_case(
            after="0",
            age_hours=0.01,
            expected_applied=["2.2.0-rc.14"],
            expected_code=0,
            expected_log=["stopping the `make demo` pack"],
            expected_make=["init", "demo-clear"],
        ),
        id="zero-stops-any-age",
    ),
    pytest.param(
        _demo_case(
            after="24",
            expected_applied=["2.2.0-rc.14"],
            expected_code=0,
            expected_log=[f"{_DEMO_NAME} would not go, and the update goes on"],
            expected_make=["init", "demo-clear"],
            stops=False,
        ),
        id="a-demo-that-will-not-go-is-logged",
    ),
    pytest.param(
        _demo_case(after="soon", expected_log=["is 'soon', not a number of hours"]),
        id="a-word-is-refused",
    ),
    pytest.param(
        _demo_case(after="-1", expected_log=["is '-1', not a number of hours"]),
        id="a-negative-age-is-refused",
    ),
    pytest.param(
        _demo_case(after="nan", expected_log=["is 'nan', not a number of hours"]),
        id="nan-is-refused",
    ),
    pytest.param(
        _demo_case(
            dry_run=True,
            expected_code=0,
            expected_log=["dry-run: would be holding", _DEMO_NAME],
        ),
        id="dry-run-reports-the-hold",
    ),
    pytest.param(
        _demo_case(
            after="24",
            dry_run=True,
            expected_code=0,
            expected_log=[
                f"dry-run: would run make demo-clear on {_DEMO_NAME}",
                "dry-run: would update",
            ],
        ),
        id="dry-run-reports-the-stop",
    ),
]


def _checkout(*, applied: str, pinned: str = "", tmp_path: Path) -> Path:
    """Make a directory the updater accepts, with a state file when there is a version and an .env when there is a pin."""
    (tmp_path / "Makefile").write_text("", encoding="utf-8")
    if applied:
        state = tmp_path / self_update.STATE_FILENAME
        state.write_text(f"{applied}\n", encoding="utf-8")
    if pinned:
        dotenv = tmp_path / ".env"
        dotenv.write_text(f"{stack.STACK_VERSION_KEY}={pinned}\n", encoding="utf-8")
    return tmp_path


def _discover(
    *, graph: str = _RC_STEP, latest: str, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Stand in for the registry, the apply and the self test, returning the versions applied.

    `graph` is the upgrade graph member the newest stack's manifest carries, and the registry publishes a tag for each stack it names.
    """

    def apply(*, pending: self_update.Pending, repo_dir: Path, version: str) -> None:
        self_update._write_pending(pending=pending, repo_dir=repo_dir)
        applied.append(version)

    def latest_tag(*, prereleases: str, repo: str) -> str:
        return latest

    def list_tags(*, repo: str) -> list[str]:
        return json.loads(graph)["nodes"]

    def manifest_repo() -> str:
        return "ghcr.io/test/manifest"

    def upgrade_graph(*, repo: str, version: str) -> self_update.Graph:
        return self_update._parse_graph(text=graph, where=version)

    applied = []
    _fake_docker(monkeypatch=monkeypatch)
    _fake_post(monkeypatch=monkeypatch)
    _fake_demo(age_hours=None, monkeypatch=monkeypatch)
    monkeypatch.delenv(name=self_update.STOP_DEMO_AFTER_ENV, raising=False)
    monkeypatch.delenv(name=stack.REPIN_ENV, raising=False)
    monkeypatch.delenv(name=self_update.REQUIRE_PROOF_ENV, raising=False)
    # The older cases step between release candidates
    monkeypatch.setenv(name="DFE_UPDATE_ALLOW_PRERELEASE", value="1")
    monkeypatch.setattr(name="_apply", target=self_update, value=apply)
    monkeypatch.setattr(name="_upgrade_graph", target=self_update, value=upgrade_graph)
    monkeypatch.setattr(name="latest_tag", target=self_update, value=latest_tag)
    monkeypatch.setattr(name="list_tags", target=self_update, value=list_tags)
    monkeypatch.setattr(name="manifest_repo", target=self_update, value=manifest_repo)
    return applied


def _fake_demo(
    *, age_hours: float | None, monkeypatch: pytest.MonkeyPatch, stops: bool = True
) -> list[str]:
    """Stand in for the demo stream and, when there is one, the make targets the tick runs, returning each target run.

    `age_hours` is how long ago the stream started, None for no stream. `stops` is whether `make demo-clear` removes it.
    """
    ran = []

    def make(*, repo_dir: Path, target: Sequence[str]) -> None:
        ran.append(" ".join(target))

    def listed(*, name: str, repo_dir: Path) -> str:
        gone = age_hours is None or (stops and "demo-clear" in ran)
        return "" if gone else "0123456789ab"

    def stream(*, repo_dir: Path) -> tuple[str, datetime] | None:
        if not (listed(name=_DEMO_NAME, repo_dir=repo_dir)):
            return None
        return _DEMO_NAME, datetime.now(UTC) - timedelta(hours=age_hours)

    monkeypatch.setattr(name="_demo_listed", target=self_update, value=listed)
    monkeypatch.setattr(name="_demo_stream", target=self_update, value=stream)
    if age_hours is not None:
        monkeypatch.setattr(name="_make", target=self_update, value=make)
    return ran


def _fake_docker(
    *,
    configured: list[set[str]] | None = None,
    failing: set[str] | None = None,
    in_use: set[str] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Stand in for the docker CLI, returning the images it was asked to remove.

    `configured` is what `docker compose config --images` prints on each call, the last entry repeating. `failing` names the images whose removal exits non-zero.
    """

    def docker(*, args: Sequence[str], repo_dir: Path) -> subprocess.CompletedProcess:
        code = 0
        out = ""
        if args[0] == "compose":
            sets = (configured) or ([set()])
            out = "\n".join(sorted(sets.pop(0) if len(sets) > 1 else sets[0]))
        elif args[0] == "ps":
            out = "\n".join(sorted((in_use) or (set())))
        elif args[:2] == ("image", "rm"):
            removed.append(args[2])
            code = 1 if args[2] in ((failing) or (set())) else 0
        return subprocess.CompletedProcess(
            args=args, returncode=code, stderr="boom" if code else "", stdout=out
        )

    removed = []
    monkeypatch.setattr(name="_docker", target=self_update, value=docker)
    return removed


def _fake_post(*, failing: bool = False, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for the make targets the tick runs itself, returning each target run."""

    def make(*, repo_dir: Path, target: Sequence[str]) -> None:
        ran.append(" ".join(target))
        if failing:
            raise self_update.UpdateError(f"'make {' '.join(target)}' failed (exit 1)")

    ran = []
    monkeypatch.setattr(name="_make", target=self_update, value=make)
    return ran


def _git(*args: str, cwd: Path) -> None:
    """Run git with a throwaway identity."""
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        capture_output=True,
        check=True,
        cwd=cwd,
    )


def _main(*, dry_run: bool, monkeypatch: pytest.MonkeyPatch, repo: Path) -> int:
    """Run the updater's entry point against one directory."""
    argv = ["self_update.py"]
    if dry_run:
        argv.append("--dry-run")
    monkeypatch.setattr(name="argv", target=sys, value=argv)
    monkeypatch.setattr(name="_REPO_ROOT", target=self_update, value=repo)
    return self_update.main()


def _state(*, repo: Path) -> str:
    """Return the version the state file records, empty when there is none."""
    state = repo / self_update.STATE_FILENAME
    return state.read_text(encoding="utf-8").strip() if state.is_file() else ""


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    """A clean clone of a bare remote, the way a deployed box holds its checkout."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    target = tmp_path / "clone"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    _git("clone", "-q", str(remote), str(seed), cwd=tmp_path)
    (seed / "tracked.txt").write_text("one\n", encoding="utf-8")
    _git("add", "tracked.txt", cwd=seed)
    _git("commit", "-qm", "seed", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    _git("clone", "-q", "-b", "main", str(remote), str(target), cwd=tmp_path)
    return target


@pytest.fixture
def make_checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The real Makefile and stack.py over stand-ins for docker and the scripts that need a stack, each run noted in `ran`. Docker lists one running container."""
    root = tmp_path / "box"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    source = UPDATER_DIR.parents[1]
    shutil.copy(dst=root / "Makefile", src=source / "Makefile")
    for name in ("_common", "_registry", "_stack_lock", "init", "proxy_tls", "stack"):
        shutil.copy(dst=scripts, src=source / "scripts" / f"{name}.py")
    (scripts / "resolve_profile.py").write_text(_RESOLVER, encoding="utf-8")
    for name in ("env_files", "port_check", "post"):
        (scripts / f"{name}.py").write_text("", encoding="utf-8")
    (scripts / "demo.py").write_text(
        'import sys\nwith open("ran", "a") as ran:\n    print("demo.py", sys.argv[1], file=ran)\n',
        encoding="utf-8",
    )
    # stack.py finds the repo by the first, and make mints the second when it is missing
    for name in ("docker-compose.yml", ".env"):
        (root / name).write_text("", encoding="utf-8")
    tools = tmp_path / "tools"
    tools.mkdir()
    docker = tools / "docker"
    docker.write_text(
        '#!/bin/sh\necho "docker $*" >>ran\n[ "$1" != ps ] || echo abc123\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    monkeypatch.setenv(name="PATH", value=f"{tools}{os.pathsep}{os.environ['PATH']}")
    for key in [key for key in os.environ if key.startswith("DFE_")]:
        monkeypatch.delenv(name=key)
    monkeypatch.setenv(name="DFE_PROXY_TLS", value="false")
    return root


class TestApply:
    @pytest.mark.parametrize("case", APPLY_CASES)
    def test_matches_expected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: ApplyCase
    ) -> None:
        def make(*, repo_dir: Path, target: list[str]) -> None:
            assert self_update._read_pending(repo_dir=repo_dir) == record
            steps.append(" ".join(target))

        steps = []
        monkeypatch.setenv(name="DFE_UPDATE_WIPE_STATE", value=case["wipe"])
        monkeypatch.setattr(name="_make", target=self_update, value=make)

        record = self_update.Pending(
            attempts=1,
            images=(),
            last_try=datetime(2026, 1, 2, tzinfo=UTC),
            source=None,
            target="2.2.0",
        )

        self_update._apply(pending=record, repo_dir=tmp_path, version="2.2.0")

        assert steps == case["expected"]


class TestDemoHold:
    @pytest.mark.parametrize("case", DEMO_CASES)
    def test_matches_expected(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        case: DemoCase,
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        ran = _fake_demo(
            age_hours=case["age_hours"], monkeypatch=monkeypatch, stops=case["stops"]
        )
        monkeypatch.setenv(name=self_update.STOP_DEMO_AFTER_ENV, value=case["after"])

        code = _main(dry_run=case["dry_run"], monkeypatch=monkeypatch, repo=repo)

        out = capsys.readouterr().out
        assert code == case["expected_code"]
        assert applied == case["expected_applied"]
        # A held tick runs nothing, the self test included
        leaves = bool(case["expected_applied"] or case["expected_make"])
        tested = [" ".join(self_update._HEALTH_TARGET)] if leaves else []
        if case["age_hours"] is not None:
            assert ran == [*tested, *case["expected_make"]]
        for line in case["expected_log"]:
            assert line in out

    def test_a_held_update_pins_nothing_so_the_next_tick_is_held_too(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def make(*, repo_dir: Path, target: Sequence[str]) -> None:
            if target[0] == "stack":
                version = target[1].removeprefix("VERSION=")
                (repo_dir / ".env").write_text(
                    f"{stack.STACK_VERSION_KEY}={version}\n", encoding="utf-8"
                )

        def refresh(*, repo_dir: Path) -> None:
            pass

        def stream(*, repo_dir: Path) -> tuple[str, datetime]:
            return _DEMO_NAME, datetime.now(UTC) - timedelta(hours=30)

        real_apply = self_update._apply
        repo = _checkout(applied="", pinned="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        monkeypatch.setattr(name="_apply", target=self_update, value=real_apply)
        monkeypatch.setattr(name="_make", target=self_update, value=make)
        monkeypatch.setattr(name="_refresh_checkout", target=self_update, value=refresh)
        monkeypatch.setattr(
            name="_demo_stream", raising=False, target=self_update, value=stream
        )

        codes = [
            _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) for _ in range(2)
        ]

        assert codes == [1, 1]
        assert (repo / ".env").read_text(encoding="utf-8") == (
            f"{stack.STACK_VERSION_KEY}=2.2.0-rc.13\n"
        )
        assert capsys.readouterr().out.count(_DEMO_NAME) == 2

    @pytest.mark.parametrize("step", ["refresh", "init"])
    def test_an_update_that_cannot_start_leaves_the_demo_running(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, step: str
    ) -> None:
        def make(*, repo_dir: Path, target: Sequence[str]) -> None:
            ran.append(" ".join(target))
            if target[0] == step:
                raise self_update.UpdateError("'make init' failed (exit 2)")

        def refresh(*, repo_dir: Path) -> None:
            if step == "refresh":
                raise self_update.UpdateError("the checkout has uncommitted changes")

        ran = []
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        _fake_demo(age_hours=30.0, monkeypatch=monkeypatch)
        monkeypatch.setenv(name=self_update.STOP_DEMO_AFTER_ENV, value="0")
        monkeypatch.setattr(name="_make", target=self_update, value=make)
        monkeypatch.setattr(name="_refresh_checkout", target=self_update, value=refresh)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert "demo-clear" not in ran
        assert applied == []

    def test_a_demo_that_starts_during_the_refresh_holds_the_update(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def stream(*, repo_dir: Path) -> tuple[str, datetime] | None:
            reads.append(1)
            return (_DEMO_NAME, datetime.now(UTC)) if len(reads) > 1 else None

        reads = []
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        ran = _fake_post(monkeypatch=monkeypatch)
        monkeypatch.setattr(name="_demo_stream", target=self_update, value=stream)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert "demo-clear" not in ran
        assert applied == []

    def test_a_held_update_starts_no_proof(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Exit 0 is what starts the proof, whose `make ci` removes the pack."""
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        _fake_demo(age_hours=1.0, monkeypatch=monkeypatch)
        monkeypatch.setenv(name=self_update.REQUIRE_PROOF_ENV, value="1")

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert applied == []
        assert "is streaming" in capsys.readouterr().out

    @pytest.mark.parametrize("goal", ["ci", "clean", "down"])
    @pytest.mark.parametrize("updating", [True, False])
    def test_a_demo_that_starts_during_the_pull_is_removed_by_hand_only(
        self,
        make_checkout: Path,
        goal: str,
        updating: bool,
    ) -> None:
        flag = [f"{stack.UPDATE_RUNNING_ENV}=1"] if updating else []

        result = _run_make(args=[goal, *flag], cwd=make_checkout)

        ran = (make_checkout / "ran").read_text(encoding="utf-8").split("\n")
        assert (result.returncode != 0) is updating
        assert ("demo.py --remove" in ran) is not updating
        assert any(" down" in line for line in ran) is not updating

    @pytest.mark.parametrize("raw", ["24h", "-1", "inf"])
    def test_a_bad_age_limit_fails_the_tick_with_no_demo_running(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        raw: str,
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.14", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        monkeypatch.setenv(name=self_update.STOP_DEMO_AFTER_ENV, value=raw)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert "not a number of hours" in capsys.readouterr().out


class TestDemoStream:
    @pytest.mark.parametrize(
        "project", ["", "box"], ids=["the-directory-name", "compose-project-name"]
    )
    def test_the_container_name_is_the_makefiles(
        self, make_checkout: Path, monkeypatch: pytest.MonkeyPatch, project: str
    ) -> None:
        monkeypatch.setenv(name="COMPOSE_PROJECT_NAME", value=project)

        name = self_update._demo_container(repo_dir=make_checkout)

        assert name == f"{project or make_checkout.name}-demo-syslog-stream"

    def test_a_checkout_without_the_target_fails(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text("", encoding="utf-8")

        with pytest.raises(self_update.UpdateError, match="print-demo-container"):
            self_update._demo_container(repo_dir=tmp_path)

    @pytest.mark.parametrize(
        "case",
        [
            pytest.param(("", 0, False), id="no-stream"),
            pytest.param(("abc123", 0, True), id="streaming"),
            pytest.param(("", 1, None), id="docker-ps-fails"),
        ],
    )
    def test_reads_the_stream_from_docker(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        case: tuple[str, int, bool | None],
    ) -> None:
        listed, code, running = case

        def container(*, repo_dir: Path) -> str:
            return _DEMO_NAME

        def docker(
            *, args: Sequence[str], repo_dir: Path
        ) -> subprocess.CompletedProcess:
            out = listed if args[0] == "ps" else "2026-01-02T03:04:05.123456789Z\n"
            return subprocess.CompletedProcess(
                args=args, returncode=code, stderr="boom", stdout=out
            )

        monkeypatch.setattr(name="_demo_container", target=self_update, value=container)
        monkeypatch.setattr(name="_docker", target=self_update, value=docker)

        if running is None:
            with pytest.raises(self_update.UpdateError, match="docker ps failed"):
                self_update._demo_stream(repo_dir=tmp_path)
            return
        stream = self_update._demo_stream(repo_dir=tmp_path)

        created = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
        assert stream == ((_DEMO_NAME, created) if running else None)

    @pytest.mark.parametrize(
        ("code", "created", "error", "expected"),
        [
            pytest.param(1, "", "Error: No such object: abc123", None, id="just-gone"),
            pytest.param(1, "", "boom", "docker inspect", id="docker-fails"),
            pytest.param(
                1,
                "",
                "dial unix /var/run/docker.sock: connect: no such file or directory",
                "docker inspect",
                id="no-daemon",
            ),
            pytest.param(0, "", "", "gave no creation time", id="no-date"),
        ],
    )
    def test_a_stream_docker_cannot_inspect(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        code: int,
        created: str,
        error: str,
        expected: str | None,
    ) -> None:
        def docker(
            *, args: Sequence[str], repo_dir: Path
        ) -> subprocess.CompletedProcess:
            if args[0] == "ps":
                return subprocess.CompletedProcess(
                    args=args, returncode=0, stderr="", stdout="abc123\n"
                )
            return subprocess.CompletedProcess(
                args=args, returncode=code, stderr=error, stdout=created
            )

        monkeypatch.setattr(
            name="_demo_container", target=self_update, value=lambda **_: _DEMO_NAME
        )
        monkeypatch.setattr(name="_docker", target=self_update, value=docker)

        if expected is None:
            assert self_update._demo_stream(repo_dir=tmp_path) is None
            return
        with pytest.raises(self_update.UpdateError, match=expected):
            self_update._demo_stream(repo_dir=tmp_path)


def _box(
    *, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Path, list[str], dict[str, str]]:
    """A box on 2.2.0-rc.13 with 2.2.0-rc.14 published, whose real apply runs a fake make.

    Returns the checkout, each target make ran and the failure to set: `at` names the target that fails, `killed` makes it die as a stopped unit does.
    """

    def make(*, repo_dir: Path, target: Sequence[str]) -> None:
        ran.append(" ".join(target))
        if target[0] == "stack":
            version = target[1].removeprefix("VERSION=")
            dotenv = repo_dir / ".env"
            kept = [
                line
                for line in dotenv.read_text(encoding="utf-8").splitlines()
                if not line.startswith(f"{stack.STACK_VERSION_KEY}=")
            ]
            kept.append(f"{stack.STACK_VERSION_KEY}={version}")
            dotenv.write_text("\n".join(kept) + "\n", encoding="utf-8")
        # A half updated stack cannot pass its self test
        down = target[0] == "post" and (repo_dir / stack.UPDATE_PENDING_NAME).is_file()
        if down or target[0] == fail.get("at"):
            if fail.get("killed"):
                raise KeyboardInterrupt
            raise self_update.UpdateError(f"'make {' '.join(target)}' failed (exit 2)")

    def refresh(*, repo_dir: Path) -> None:
        pass

    ran = []
    fail = {}
    real_apply = self_update._apply
    repo = _checkout(applied="", pinned="2.2.0-rc.13", tmp_path=tmp_path)
    _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
    monkeypatch.delenv(name="DFE_UPDATE_WIPE_STATE", raising=False)
    monkeypatch.setattr(name="_apply", target=self_update, value=real_apply)
    monkeypatch.setattr(name="_make", target=self_update, value=make)
    monkeypatch.setattr(name="_refresh_checkout", target=self_update, value=refresh)
    return repo, ran, fail


def _rewind(*, hours: float, repo: Path) -> None:
    """Move the unfinished update's last try into the past."""
    path = repo / stack.UPDATE_PENDING_NAME
    record = json.loads(path.read_text(encoding="utf-8"))
    last = datetime.fromisoformat(record["last_try"]) - timedelta(hours=hours)
    record["last_try"] = last.isoformat()
    path.write_text(json.dumps(record), encoding="utf-8")


class TestFailedUpdate:
    @pytest.mark.parametrize(
        ("step", "wipe", "killed"),
        [
            pytest.param("stack", "", False, id="make-stack-after-writing-env"),
            pytest.param("clean", "1", False, id="make-clean"),
            pytest.param("ci", "", False, id="make-ci"),
            pytest.param("ci", "", True, id="killed-during-make-ci"),
        ],
    )
    def test_the_next_tick_retries_it(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        step: str,
        wipe: str,
        killed: bool,
    ) -> None:
        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        monkeypatch.setenv(name="DFE_UPDATE_WIPE_STATE", value=wipe)
        removed = _fake_docker(
            configured=[{"app:old"}, {"app:new"}], monkeypatch=monkeypatch
        )
        fail.update(at=step, killed=killed)
        if killed:
            with pytest.raises(KeyboardInterrupt):
                _main(dry_run=False, monkeypatch=monkeypatch, repo=repo)
        else:
            assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
            out = capsys.readouterr().out
            assert "failed on attempt 1: 'make " + step in out

        assert _state(repo=repo) == ""
        assert self_update._applied_version(repo_dir=repo) == "2.2.0-rc.13"
        assert removed == []

        fail.clear()
        ran.clear()
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert "stack VERSION=2.2.0-rc.14" in ran
        assert ran[-1] == "ci"
        assert ("clean" in ran) is bool(wipe)
        assert not [target for target in ran if target.startswith("post")]
        assert _state(repo=repo) == "2.2.0-rc.14"
        assert not (repo / stack.UPDATE_PENDING_NAME).exists()
        # The images of the stack the box left, not only of the half made pins
        assert removed == ["app:old"]

    def test_a_failure_before_the_pin_leaves_no_record(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        fail["at"] = "init"
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert not (repo / stack.UPDATE_PENDING_NAME).exists()
        fail.clear()
        ran.clear()
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0
        # The stack is whole, so its self test still guards the move
        assert ran[0] == "post DFE_POST_INGEST_ONLY=1"
        assert _state(repo=repo) == "2.2.0-rc.14"

    def test_a_permanent_failure_waits_longer_and_restarts_nothing(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def tick() -> list[str]:
            ran.clear()
            assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
            return list(ran)

        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        fail["at"] = "ci"
        assert "ci" in tick()
        assert "ci" in tick()
        capsys.readouterr()

        assert tick() == []
        assert "has failed 2 times, next try after" in capsys.readouterr().out
        assert _main(dry_run=True, monkeypatch=monkeypatch, repo=repo) == 0
        assert "dry-run: update" in capsys.readouterr().out

        _rewind(hours=2.1, repo=repo)
        assert "ci" in tick()
        _rewind(hours=2.1, repo=repo)
        assert tick() == []

    @pytest.mark.parametrize(
        ("attempts", "hours"),
        [(1, 0), (2, 2), (3, 4), (4, 8), (5, 16), (6, 24), (200, 24)],
    )
    def test_the_wait_grows_to_a_day(self, attempts: int, hours: int) -> None:
        last = datetime(2026, 1, 2, tzinfo=UTC)
        pending = self_update.Pending(
            attempts=attempts, images=(), last_try=last, source="1", target="2"
        )

        assert self_update._retry_after(pending=pending) == last + timedelta(
            hours=hours
        )

    def test_a_tick_that_finds_no_way_on_still_fails(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def no_route(*, repo: str, version: str) -> self_update.Graph:
            return self_update._parse_graph(
                text=_graph(("2.2.0-rc.1", "2.2.0-rc.14", True)), where=version
            )

        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        fail["at"] = "ci"
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        monkeypatch.setattr(name="_upgrade_graph", target=self_update, value=no_route)
        ran.clear()
        capsys.readouterr()

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert ran == []
        out = capsys.readouterr().out
        assert "refusing" in out
        assert "'2.2.0-rc.13' -> '2.2.0-rc.14' is still unfinished" in out

    @pytest.mark.parametrize("step", ["stack", "ci"])
    @pytest.mark.parametrize("case", WITHDRAWN_CASES)
    def test_a_failed_stack_that_is_withdrawn(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        case: WithdrawnCase,
        step: str,
    ) -> None:
        def latest_tag(*, prereleases: str, repo: str) -> str:
            return case["latest"]

        def list_tags(*, repo: str) -> list[str]:
            return json.loads(case["graph"])["nodes"]

        def withdrawn(*, repo: str, version: str) -> self_update.Graph:
            return self_update._parse_graph(text=case["graph"], where=version)

        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        fail["at"] = step
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        ran.clear()
        monkeypatch.setattr(name="latest_tag", target=self_update, value=latest_tag)
        monkeypatch.setattr(name="list_tags", target=self_update, value=list_tags)
        monkeypatch.setattr(name="_upgrade_graph", target=self_update, value=withdrawn)
        if case["moves_to"]:
            # The new target fails once too, and the box still counts as on the last stack it finished
            assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
            assert self_update._applied_version(repo_dir=repo) == "2.2.0-rc.13"
            assert "attempt 1" in capsys.readouterr().out
        fail.clear()
        ran.clear()

        code = _main(dry_run=False, monkeypatch=monkeypatch, repo=repo)

        assert case["expected_log"] in capsys.readouterr().out
        pinned = [target for target in ran if target.startswith("stack")]
        if case["moves_to"]:
            assert code == 0
            assert pinned == [f"stack VERSION={case['moves_to']}"]
            assert _state(repo=repo) == case["moves_to"]
            assert not (repo / stack.UPDATE_PENDING_NAME).exists()
        else:
            assert code == 1
            assert ran == []
            assert self_update._applied_version(repo_dir=repo) == "2.2.0-rc.13"

    def test_the_stack_it_left_becoming_the_newest_again_is_not_current(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def latest_tag(*, prereleases: str, repo: str) -> str:
            return "2.2.0-rc.13"

        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        fail["at"] = "ci"
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        monkeypatch.setattr(name="latest_tag", target=self_update, value=latest_tag)
        ran.clear()
        capsys.readouterr()

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert ran == []
        out = capsys.readouterr().out
        assert "already current" not in out
        assert "the one it left for '2.2.0-rc.14'" in out
        assert _main(dry_run=True, monkeypatch=monkeypatch, repo=repo) == 0
        assert "already current" not in capsys.readouterr().out

    def test_a_hand_upgrade_that_never_started_is_not_current(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo, ran, _fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        for module in (_common, stack):
            monkeypatch.setattr(name="DOTENV_FILE", target=module, value=repo / ".env")
        stack._record_hand_pin(requested="2.2.0-rc.14", version="2.2.0-rc.14")
        # What `make stack` writes next, with the `make ci` after it never passing
        (repo / ".env").write_text(
            f"{stack.STACK_VERSION_KEY}=2.2.0-rc.14\n", encoding="utf-8"
        )

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert "ci" in ran

    @pytest.mark.parametrize(
        ("key", "environment", "dotenv", "kept"),
        [
            pytest.param(
                "DFE_POST_ENABLED", "false", "", True, id="off-in-the-environment"
            ),
            pytest.param("DFE_POST_ENABLED", "", "false", True, id="off-in-env"),
            pytest.param(
                "DFE_POST_ENABLED",
                "false",
                "true",
                False,
                id="env-wins-as-it-does-under-make",
            ),
            pytest.param(
                "DFE_POST_INGEST_ONLY", "1", "", True, id="ingest-only-environment"
            ),
            pytest.param(
                "DFE_POST_INGEST_ONLY", "", "1", True, id="ingest-only-in-env"
            ),
        ],
    )
    def test_it_settles_only_on_a_whole_self_test(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        key: str,
        environment: str,
        dotenv: str,
        kept: bool,
    ) -> None:
        repo, ran, _fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        monkeypatch.delenv(name="DFE_POST_ENABLED", raising=False)
        monkeypatch.delenv(name="DFE_POST_INGEST_ONLY", raising=False)
        if environment:
            monkeypatch.setenv(name=key, value=environment)
        pinned = (repo / ".env").read_text(encoding="utf-8")
        if dotenv:
            (repo / ".env").write_text(f"{pinned}{key}={dotenv}\n", "utf-8")
        removed = _fake_docker(
            configured=[{"app:old"}, {"app:new"}], monkeypatch=monkeypatch
        )

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == int(kept)

        out = capsys.readouterr().out
        assert (repo / stack.UPDATE_PENDING_NAME).exists() is kept
        assert (f"stays on record: {key} " in out) is kept
        if not kept:
            assert _state(repo=repo) == "2.2.0-rc.14"
            return
        assert self_update._applied_version(repo_dir=repo) == "2.2.0-rc.13"
        assert _state(repo=repo) == ""
        assert removed == []

        # Another restart would only repeat a start nothing can prove
        ran.clear()
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        assert ran == []

        monkeypatch.delenv(name=key, raising=False)
        (repo / ".env").write_text(f"{stack.STACK_VERSION_KEY}=2.2.0-rc.14\n", "utf-8")
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert ran[-1] == "ci"
        assert _state(repo=repo) == "2.2.0-rc.14"
        assert not (repo / stack.UPDATE_PENDING_NAME).exists()
        assert removed == ["app:old"]

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(None, id="not-json"),
            pytest.param({"last_try": "2026-01-02T00:00:00"}, id="no-time-zone"),
            pytest.param({"target": 5}, id="target-not-text"),
            pytest.param({"images": "app:1"}, id="images-not-a-list"),
        ],
    )
    def test_an_unreadable_record_changes_nothing(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        change: dict[str, object] | None,
    ) -> None:
        repo, ran, _fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        record = {
            "attempts": 1,
            "images": [],
            "last_try": "2026-01-02T00:00:00+00:00",
            "source": "2.2.0-rc.13",
            "target": "2.2.0-rc.14",
        }
        text = "{" if change is None else json.dumps(record | change)
        (repo / stack.UPDATE_PENDING_NAME).write_text(text, encoding="utf-8")

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert ran == []
        assert "is unreadable" in capsys.readouterr().out


def _fake_stack(*, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the updater's `make post` run post.py against a stack that takes events in and gives them back."""

    def make(*, repo_dir: Path, target: Sequence[str]) -> None:
        goal, *assignments = target
        if goal != "post":
            return
        with monkeypatch.context() as scoped:
            for assignment in assignments:
                name, _, value = assignment.partition("=")
                scoped.setenv(name=name, value=value)
            code = post.main()
        if code:
            raise self_update.UpdateError(f"'make {' '.join(target)}' failed ({code})")

    def login(*, base: str) -> post.Login:
        return post.Login(fault="", status=200, token="t", username="u")

    stubs = {
        "_broker_enterprise_features": lambda: None,
        "_broker_licence_info": lambda: None,
        "_cleanup": lambda *args: None,
        "_ingest_target": lambda *, table: ("dfe-receiver", "http://ingest/ingest"),
        # No profile, so the developer's own never narrows which secrets are checked
        "_resolved_profiles": list,
        "_resolved_services": list,
        "_wait_schema_converged": lambda: 0,
        "_weak_secrets": _REAL_WEAK_SECRETS,
        "ch_count": lambda *args: 0,
        "ch_marker_count": lambda *args: post.EVENT_COUNT,
        "http_post": lambda **kwargs: 200,
        "ingest_token": lambda **kwargs: "ingest-token",
        "login": login,
    }
    for claim in (
        "_verify_hunt",
        "_verify_hyperdx",
        "_verify_loader_subscription",
        "_verify_routing_applied",
        "_verify_self_monitoring",
        "_verify_ui_query",
    ):
        stubs[claim] = lambda **kwargs: post.HELD
    for name, stub in stubs.items():
        monkeypatch.setattr(name=name, target=post, value=stub)
    # A secret no volume keeps is blank, as on a box whose .env predates the key
    for name in (
        "CLICKHOUSE_HOST",
        "DFE_DATA_ROOT",
        "DFE_POST_ENABLED",
        "DFE_UPDATE_WIPE_STATE",
        post.BROKER_LICENCE_VAR,
        *post.WEAK_SECRET_DEFAULTS,
    ):
        monkeypatch.delenv(name=name, raising=False)
    for name in ("CLICKHOUSE_PASSWORD", "HYPERDX_DOCUMENTDB_PASSWORD"):
        monkeypatch.setenv(name=name, value="minted")
    monkeypatch.setattr(name="_make", target=self_update, value=make)


def _newer_claim_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A claim the checkout gained, which the running stack cannot make."""
    monkeypatch.setattr(
        name="_verify_self_monitoring",
        target=post,
        value=lambda: post.Claim(asserted=True, failed=1),
    )


def _licence(info: dict | Exception) -> Callable[[pytest.MonkeyPatch], None]:
    """A broker answering `info` when asked about its licence, or failing with it."""

    def fault(monkeypatch: pytest.MonkeyPatch) -> None:
        def answer() -> dict:
            if isinstance(info, Exception):
                raise info
            return info

        monkeypatch.setattr(name="_broker_licence_info", target=post, value=answer)

    return fault


def _broker_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """A profile that runs the bundled broker."""
    monkeypatch.setattr(
        name="_resolved_profiles", target=post, value=lambda: [post.BROKER_SERVICE]
    )


def _env(**settings: str) -> Callable[[pytest.MonkeyPatch], None]:
    """A box whose environment holds `settings`."""

    def fault(monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in settings.items():
            monkeypatch.setenv(name=name, value=value)

    return fault


def _all(
    *faults: Callable[[pytest.MonkeyPatch], None],
) -> Callable[[pytest.MonkeyPatch], None]:
    """Every one of `faults` at once."""

    def fault(monkeypatch: pytest.MonkeyPatch) -> None:
        for each in faults:
            each(monkeypatch)

    return fault


def _token_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An engine that is down and a token file this user cannot read, on a receiver that asks for none."""

    def login(*, base: str) -> post.Login:
        raise _ENGINE_DOWN

    monkeypatch.setattr(name="login", target=post, value=login)
    # Reading a directory fails as reading another user's 0600 file does
    monkeypatch.setattr(
        name="INGEST_TOKEN_FILE", target=post, value=Path(__file__).parent
    )


def _takes_only_the_minted_token(
    monkeypatch: pytest.MonkeyPatch, *, recorded: str
) -> None:
    """A receiver that takes the box's minted token alone, with `recorded` on record."""
    monkeypatch.setattr(
        name="_recorded_ingest_token", target=post, value=lambda: recorded
    )
    monkeypatch.setattr(
        name="http_post",
        target=post,
        value=lambda **kwargs: 200 if kwargs["token"] == "minted-token" else 401,
    )


def _engine(
    error: Exception, *, recorded: str = "minted-token"
) -> Callable[[pytest.MonkeyPatch], None]:
    """An engine the login fails against with `error`."""

    def fault(monkeypatch: pytest.MonkeyPatch) -> None:
        def login(*, base: str) -> post.Login:
            raise error

        monkeypatch.setattr(name="login", target=post, value=login)
        _takes_only_the_minted_token(monkeypatch, recorded=recorded)

    return fault


def _compose_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkout whose compose file needs a pin this box's .env lacks, so a `docker compose` command given no stand-in for it fails."""
    pin = "REDPANDA_VERSION"
    monkeypatch.delenv(name=pin, raising=False)

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert args[:2] == ["docker", "compose"], args
        resolves = bool(kwargs.get("env", os.environ).get(pin))
        return subprocess.CompletedProcess(
            args=args,
            returncode=0 if resolves else 1,
            stderr="" if resolves else f"{pin} is missing",
            stdout="",
        )

    fake = SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    monkeypatch.setattr(name="subprocess", target=post, value=fake)
    monkeypatch.setattr(name="login", target=post, value=_REAL_LOGIN)
    monkeypatch.setattr(
        name="_broker_licence_info", target=post, value=_REAL_LICENCE_INFO
    )
    monkeypatch.setenv(name=post.ADMIN_PASSWORD_KEY, value="set")
    monkeypatch.delenv(name=_common.IN_STACK_KEY, raising=False)
    post.api_container.cache_clear()
    _takes_only_the_minted_token(monkeypatch, recorded="minted-token")


def _no_ingest_component(monkeypatch: pytest.MonkeyPatch) -> None:
    """A profile with nothing to send to, whose other claim the running stack cannot make."""

    def none(*, table: str) -> tuple[str, str]:
        raise post.NoIngestComponent("active profile has no ingest component")

    monkeypatch.setattr(name="_ingest_target", target=post, value=none)
    _newer_claim_fails(monkeypatch)


def _nothing_lands(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stack that accepts events and never gives them back."""
    monkeypatch.setattr(name="ch_marker_count", target=post, value=lambda *args: 0)
    monkeypatch.setattr(name="LAND_TIMEOUT_SECONDS", target=post, value=0.0)


_ENGINE_DOWN = post.ApiUnreachable("no running 'dfe-engine'")
_ENGINE_HUNG = subprocess.TimeoutExpired(cmd="docker exec", timeout=1)
_ENGINE_REFUSES = post.IngestCredentialError("GET returned HTTP 500")
_VIOLATION = {"license_violation": True, "license_status": "expired"}
_WIPE = "DFE_UPDATE_WIPE_STATE"
_WIPES = "DFE_UPDATE_WIPES"


def _dotenv_says(text: str) -> Callable[[pytest.MonkeyPatch], None]:
    """A box whose .env holds `text` and whose daemon environment names no wipe."""

    def fault(monkeypatch: pytest.MonkeyPatch) -> None:
        # Registers the restore, as reading .env sets the variable for good
        monkeypatch.setenv(name=_WIPE, value="")
        monkeypatch.delenv(name=_WIPE)
        _common.DOTENV_FILE.write_text(text, encoding="utf-8")

    return fault


@pytest.mark.usefixtures("dotenv")
class TestLeavingAStack:
    @pytest.mark.parametrize(
        ("fault", "leaves"),
        [
            pytest.param(_newer_claim_fails, True, id="newer-claim"),
            pytest.param(_no_ingest_component, True, id="no-ingest-component"),
            pytest.param(_env(NEXTAUTH_SECRET=""), True, id="blank-secret"),
            pytest.param(
                _licence(
                    {"license_violation": False, "enterprise_features_in_use": ["x"]}
                ),
                True,
                id="features-in-use",
            ),
            pytest.param(
                _licence(post.BrokerLicenceError("rpk exited 1")),
                False,
                id="licence-unread",
            ),
            pytest.param(_licence(_ENGINE_HUNG), False, id="licence-read-hung"),
            pytest.param(
                _licence(FileNotFoundError("docker")), False, id="licence-no-docker"
            ),
            pytest.param(_licence({}), False, id="licence-not-reported"),
            pytest.param(_broker_tier, False, id="broker-not-running"),
            pytest.param(
                _all(_env(**{_WIPE: "1"}), _broker_tier),
                True,
                id="wipe-needs-no-running-broker",
            ),
            pytest.param(_engine(_ENGINE_DOWN), True, id="engine-down"),
            pytest.param(_engine(_ENGINE_HUNG), True, id="engine-hung"),
            pytest.param(_engine(_ENGINE_REFUSES), True, id="engine-refuses"),
            pytest.param(_compose_fails, True, id="compose-needs-a-new-pin"),
            pytest.param(
                _engine(_ENGINE_DOWN, recorded=""), False, id="engine-down-no-token"
            ),
            pytest.param(_token_unreadable, True, id="token-unreadable"),
            pytest.param(_licence(_VIOLATION), False, id="licence-violation"),
            pytest.param(
                _all(_env(DFE_POST_ENABLED="false"), _licence(_VIOLATION)),
                False,
                id="licence-violation-with-the-self-test-off",
            ),
            pytest.param(_env(CLICKHOUSE_PASSWORD=""), False, id="blank-clickhouse"),
            pytest.param(
                _env(CLICKHOUSE_HOST="clickhouse", CLICKHOUSE_PASSWORD=""),
                False,
                id="blank-clickhouse-named-host",
            ),
            pytest.param(
                _env(CLICKHOUSE_HOST="db.example", CLICKHOUSE_PASSWORD=""),
                True,
                id="blank-external-clickhouse",
            ),
            pytest.param(
                _env(HYPERDX_DOCUMENTDB_PASSWORD=""), False, id="blank-documentdb"
            ),
            pytest.param(
                _env(HYPERDX_DOCUMENTDB_PASSWORD="hyperdx"),
                False,
                id="published-documentdb-password",
            ),
            pytest.param(
                _env(DFE_ENGINE_API_JWT_SECRET="dev-secret-key-change-in-production"),
                False,
                id="published-jwt-secret",
            ),
            pytest.param(
                _all(_env(**{_WIPE: "1"}), _licence(_VIOLATION)),
                True,
                id="wipe-clears-violation",
            ),
            pytest.param(
                _env(**{_WIPE: "1"}, CLICKHOUSE_PASSWORD=""),
                True,
                id="wipe-clears-blank-clickhouse",
            ),
            pytest.param(
                _env(**{_WIPE: "1"}, HYPERDX_DOCUMENTDB_PASSWORD=""),
                True,
                id="wipe-clears-blank-documentdb",
            ),
            pytest.param(
                _env(**{_WIPE: "1"}, HYPERDX_DOCUMENTDB_PASSWORD="hyperdx"),
                False,
                id="wipe-keeps-published-default",
            ),
            pytest.param(
                _env(**{_WIPE: "1"}, DFE_DATA_ROOT="/srv/dfe", CLICKHOUSE_PASSWORD=""),
                False,
                id="wipe-over-data-root",
            ),
            pytest.param(
                _all(_env(**{_WIPE: "1"}), _nothing_lands),
                False,
                id="wipe-still-needs-ingest",
            ),
            pytest.param(
                _all(
                    _env(**{_WIPES: "0"}, HYPERDX_DOCUMENTDB_PASSWORD=""),
                    _dotenv_says(f"{_WIPE}=1\n"),
                ),
                False,
                id="wipe-only-dotenv-names",
            ),
        ],
    )
    def test_what_holds_a_box(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fault: Callable[[pytest.MonkeyPatch], None],
        leaves: bool,
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        _fake_stack(monkeypatch=monkeypatch)
        fault(monkeypatch)

        code = _main(dry_run=False, monkeypatch=monkeypatch, repo=repo)

        assert (code, applied) == ((0, ["2.2.0-rc.14"]) if leaves else (1, []))

    @pytest.mark.parametrize(
        ("fault", "says"),
        [
            pytest.param(_licence(_VIOLATION), "load a licence", id="licence"),
            pytest.param(
                _licence(post.BrokerLicenceError("rpk exited 1")),
                "licence unreadable",
                id="licence-unread",
            ),
            pytest.param(
                _env(CLICKHOUSE_PASSWORD=""), "ALTER USER default", id="clickhouse"
            ),
            pytest.param(
                _env(HYPERDX_DOCUMENTDB_PASSWORD=""),
                "give the DocumentDB user the same",
                id="documentdb",
            ),
        ],
    )
    def test_a_hold_says_what_clears_it(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        fault: Callable[[pytest.MonkeyPatch], None],
        says: str,
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        _fake_stack(monkeypatch=monkeypatch)
        fault(monkeypatch)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        captured = capsys.readouterr()
        assert says in captured.out + captured.err

    def test_the_makefile_forwards_the_health_checks_setting(
        self, tmp_path: Path
    ) -> None:
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        shutil.copy(dst=tmp_path / "Makefile", src=UPDATER_DIR.parents[1] / "Makefile")
        (scripts / "resolve_profile.py").write_text(_RESOLVER, encoding="utf-8")
        (scripts / "post.py").write_text(
            "import os\nprint(os.environ.get('DFE_POST_INGEST_ONLY', 'unset'))\n",
            encoding="utf-8",
        )

        result = _run_make(args=list(self_update._HEALTH_TARGET), cwd=tmp_path)

        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["1"]

    def test_the_self_test_is_told_the_daemons_own_wipe_decision(
        self,
        capfd: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        shutil.copy(dst=tmp_path / "Makefile", src=UPDATER_DIR.parents[1] / "Makefile")
        (scripts / "resolve_profile.py").write_text(_RESOLVER, encoding="utf-8")
        (scripts / "post.py").write_text(
            f"import os\nprint('wipes', os.environ.get('{_WIPES}', 'unset'))\n",
            encoding="utf-8",
        )
        (tmp_path / ".env").write_text(f"{_WIPE}=1\n", encoding="utf-8")
        monkeypatch.delenv(name=_WIPE, raising=False)
        monkeypatch.setenv(name="DFE_PROXY_TLS", value="false")

        self_update._make(repo_dir=tmp_path, target=self_update._HEALTH_TARGET)

        assert "wipes 0" in capfd.readouterr().out

    @pytest.mark.parametrize(
        ("dirty", "expected_pulled", "expected_log"),
        [
            pytest.param(False, True, "its self test failed", id="clean"),
            pytest.param(True, False, "uncommitted changes", id="dirty"),
        ],
    )
    def test_a_held_box_still_gets_the_newer_checkout(
        self,
        capsys: pytest.CaptureFixture[str],
        clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        dirty: bool,
        expected_pulled: bool,
        expected_log: str,
    ) -> None:
        seed = tmp_path / "seed"
        (seed / "fix.txt").write_text("fix\n", encoding="utf-8")
        _git("add", "fix.txt", cwd=seed)
        _git("commit", "-qm", "fix", cwd=seed)
        _git("push", "-q", "origin", "HEAD:main", cwd=seed)
        if dirty:
            (clone / "tracked.txt").write_text("edited\n", encoding="utf-8")
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=clone)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        _fake_stack(monkeypatch=monkeypatch)
        _nothing_lands(monkeypatch)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        assert applied == []
        assert (repo / "fix.txt").is_file() is expected_pulled
        assert expected_log in capsys.readouterr().out


class TestImageReleases:
    @pytest.mark.parametrize("case", IMAGE_RELEASES_CASES)
    def test_matches_expected(
        self,
        capsys: pytest.CaptureFixture[str],
        clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: ImageReleasesCase,
    ) -> None:
        def latest_tag(*, prereleases: str, repo: str) -> str:
            asked.append(prereleases)
            return "2.2.1"

        def pins(*, prereleases: str) -> dict[str, str]:
            asked.append(prereleases)
            return _IMAGE_PINS

        def refresh(*, repo_dir: Path) -> None:
            refreshed.append(repo_dir)

        asked = []
        refreshed = []
        repo = _checkout(applied=case["applied"], tmp_path=clone)
        applied = _discover(latest="unused", monkeypatch=monkeypatch)
        monkeypatch.setenv(name=stack.REPIN_ENV, value="1")
        monkeypatch.setenv(
            name="DFE_UPDATE_ALLOW_PRERELEASE", value=case["allow_prerelease"]
        )
        monkeypatch.setattr(name="latest_tag", target=self_update, value=latest_tag)
        monkeypatch.setattr(name="_latest_image_pins", target=stack, value=pins)
        monkeypatch.setattr(name="_refresh_checkout", target=self_update, value=refresh)

        code = _main(dry_run=case["dry_run"], monkeypatch=monkeypatch, repo=repo)

        assert code == 0
        assert applied == case["expected_applied"]
        assert asked == case["expected_prereleases"]
        assert bool(refreshed) is case["expected_refreshed"]
        assert case["expected_log"] in capsys.readouterr().out
        assert _state(repo=repo) == case["expected_state"]

    def test_a_failed_apply_records_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def fail(*, pending: self_update.Pending, repo_dir: Path, version: str) -> None:
            raise self_update.UpdateError("'make ci' failed (exit 2)")

        def pins(*, prereleases: str) -> dict[str, str]:
            return _IMAGE_PINS

        repo = _checkout(applied=_OLD_IMAGE_TARGET, tmp_path=tmp_path)
        _discover(latest="2.2.1", monkeypatch=monkeypatch)
        monkeypatch.setenv(name=stack.REPIN_ENV, value="1")
        monkeypatch.setattr(name="_apply", target=self_update, value=fail)
        monkeypatch.setattr(name="_latest_image_pins", target=stack, value=pins)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert _state(repo=repo) == _OLD_IMAGE_TARGET

    def test_the_running_stack_is_checked_before_it_is_left(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = _checkout(applied=_OLD_IMAGE_TARGET, tmp_path=tmp_path)
        applied = _discover(latest="2.2.1", monkeypatch=monkeypatch)
        posts = _fake_post(failing=True, monkeypatch=monkeypatch)
        monkeypatch.setenv(name=stack.REPIN_ENV, value="1")
        monkeypatch.setattr(
            name="_latest_image_pins",
            target=stack,
            value=lambda *, prereleases: _IMAGE_PINS,
        )

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert posts == ["post DFE_POST_INGEST_ONLY=1"]
        assert applied == []

    def test_a_failed_release_lookup_fails_the_tick(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def pins(*, prereleases: str) -> dict[str, str]:
            raise RegistryError("GitHub answered 403")

        repo = _checkout(applied=_OLD_IMAGE_TARGET, tmp_path=tmp_path)
        applied = _discover(latest="2.2.1", monkeypatch=monkeypatch)
        monkeypatch.setenv(name=stack.REPIN_ENV, value="1")
        monkeypatch.setattr(name="_latest_image_pins", target=stack, value=pins)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert applied == []
        assert _state(repo=repo) == _OLD_IMAGE_TARGET


class TestPruneImages:
    @pytest.mark.parametrize("case", PRUNE_CASES)
    def test_matches_expected(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        case: PruneCase,
    ) -> None:
        removed = _fake_docker(
            configured=[case["new_stack"]],
            failing=case["failing"],
            in_use=case["in_use"],
            monkeypatch=monkeypatch,
        )

        self_update._prune_images(previous=case["previous"], repo_dir=tmp_path)

        assert removed == case["expected_removed"]
        assert case["expected_log"] in capsys.readouterr().out

    def test_an_unreadable_container_list_removes_nothing(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def broken(*, args: Sequence[str], repo_dir: Path) -> None:
            raise FileNotFoundError("docker")

        monkeypatch.setattr(name="_docker", target=self_update, value=broken)

        self_update._prune_images(previous={"a:1@sha256:a"}, repo_dir=tmp_path)

        assert "image prune skipped" in capsys.readouterr().out

    def test_a_successful_update_removes_the_previous_stacks_images(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        old, new = {"a:1@sha256:a", "b:1@sha256:b"}, {"b:1@sha256:b", "a:2@sha256:c"}
        removed = _fake_docker(configured=[old, new], monkeypatch=monkeypatch)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert removed == ["a:1@sha256:a"]

    def test_a_removal_error_does_not_fail_the_update(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        removed = _fake_docker(
            configured=[{"a:1@sha256:a"}, {"a:2@sha256:c"}],
            failing={"a:1@sha256:a"},
            monkeypatch=monkeypatch,
        )

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert removed == ["a:1@sha256:a"]
        assert _state(repo=repo) == "2.2.0-rc.14"

    def test_a_failed_update_removes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def fail(*, pending: self_update.Pending, repo_dir: Path, version: str) -> None:
            raise self_update.UpdateError("'make ci' failed (exit 2)")

        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        removed = _fake_docker(
            configured=[{"a:1@sha256:a"}, {"a:2@sha256:c"}], monkeypatch=monkeypatch
        )
        monkeypatch.setattr(name="_apply", target=self_update, value=fail)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert removed == []

    def test_a_dry_run_removes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        removed = _fake_docker(configured=[{"a:1@sha256:a"}], monkeypatch=monkeypatch)

        assert _main(dry_run=True, monkeypatch=monkeypatch, repo=repo) == 0

        assert removed == []


class TestIsDowngrade:
    @pytest.mark.parametrize("case", IS_DOWNGRADE_CASES)
    def test_matches_expected(self, case: IsDowngradeCase) -> None:
        downgrade = self_update._is_downgrade(
            applied=case["applied"], target=case["target"]
        )

        assert downgrade is case["expected"]


class TestMake:
    @pytest.mark.parametrize(
        ("by_updater", "passes", "kept"),
        [
            pytest.param(False, True, False, id="by-hand-and-passes"),
            pytest.param(False, False, True, id="by-hand-and-fails"),
            pytest.param(True, True, True, id="the-updater-removes-its-own"),
        ],
    )
    def test_make_ci_settles_an_unfinished_update_once_it_passes(
        self,
        make_checkout: Path,
        by_updater: bool,
        passes: bool,
        kept: bool,
    ) -> None:
        record = make_checkout / stack.UPDATE_PENDING_NAME
        record.write_text("{}\n", encoding="utf-8")
        (make_checkout / ".env").write_text("DFE_STACK_VERSION=2.2.1\n", "utf-8")
        post_script = make_checkout / "scripts" / "post.py"
        post_script.write_text(f"raise SystemExit({int(not passes)})\n", "utf-8")
        if by_updater:
            # The half after the teardown, which the checkout's streaming demo would hold
            self_update._make(repo_dir=make_checkout, target=["ci", "STACK_DOWN=true"])
        else:
            result = _run_make(args=["ci"], cwd=make_checkout)
            assert (result.returncode == 0) is passes, result.stderr

        assert record.exists() is kept

    def test_a_part_start_leaves_the_record(self, make_checkout: Path) -> None:
        record = make_checkout / stack.UPDATE_PENDING_NAME
        record.write_text("{}\n", encoding="utf-8")
        (make_checkout / ".env").write_text("DFE_STACK_VERSION=2.2.1\n", "utf-8")

        result = _run_make(args=["ci", "SERVICES=dfe-loader"], cwd=make_checkout)

        assert result.returncode == 0, result.stderr
        assert record.exists()

    @pytest.mark.parametrize(("goal", "script"), [("ci", "post"), ("demo-run", "demo")])
    def test_a_goal_run_by_hand_holds_the_stack_lock(
        self, make_checkout: Path, goal: str, script: str
    ) -> None:
        # The goal's script stands in for the daemon's tick, which must find the lock held
        (make_checkout / "scripts" / f"{script}.py").write_text(
            "from pathlib import Path\n"
            "import _stack_lock\n"
            "with _stack_lock.stack_lock(directory=Path.cwd()) as free:\n"
            "    raise SystemExit(int(free))\n",
            "utf-8",
        )

        result = _run_make(args=[goal], cwd=make_checkout)

        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("goal", ["ci", "demo-run"])
    def test_a_goal_runs_nothing_while_the_lock_is_held(
        self, make_checkout: Path, goal: str
    ) -> None:
        with _stack_lock.stack_lock(directory=make_checkout) as held:
            assert held
            # A process of its own, without the holder's mark
            os.environ.pop(_stack_lock.HELD_ENV)
            result = _run_make(args=[goal], cwd=make_checkout)

        assert result.returncode != 0
        assert "nothing was run" in result.stderr
        assert not (make_checkout / "ran").exists()

    def test_a_run_of_an_updater_from_before_the_mark_goes_through(
        self, make_checkout: Path
    ) -> None:
        with _stack_lock.stack_lock(directory=make_checkout) as held:
            assert held
            os.environ.pop(_stack_lock.HELD_ENV)
            args = ["ci", f"{stack.UPDATE_RUNNING_ENV}=1"]
            result = _run_make(args=args, cwd=make_checkout)

        assert "nothing was run" not in result.stderr
        assert (make_checkout / "ran").exists()

    def test_the_updaters_runs_keep_its_record(self, tmp_path: Path) -> None:
        makefile = tmp_path / "Makefile"
        makefile.write_text(
            f'check:\n\ttest -n "$${stack.UPDATE_RUNNING_ENV}"\n', encoding="utf-8"
        )

        self_update._make(repo_dir=tmp_path, target=["check"])

    def test_output_reaches_the_journal_uncaptured(
        self, capfd: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        (tmp_path / "Makefile").write_text("say:\n\t@echo live\n", encoding="utf-8")

        self_update._make(repo_dir=tmp_path, target=["say"])

        assert "live" in capfd.readouterr().out

    def test_a_failed_target_raises(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text("fail:\n\t@exit 3\n", encoding="utf-8")

        with pytest.raises(self_update.UpdateError, match="'make fail' failed"):
            self_update._make(repo_dir=tmp_path, target=["fail"])


class TestParseGraph:
    @pytest.mark.parametrize("case", PARSE_GRAPH_CASES)
    def test_a_malformed_member_is_refused(self, case: ParseGraphCase) -> None:
        with pytest.raises(self_update.UpdateError, match=case["expected"]):
            self_update._parse_graph(text=case["text"], where="2.2.5")

    def test_an_edge_with_no_tested_field_is_declared(self) -> None:
        graph = self_update._parse_graph(text=_RC_STEP, where="2.2.0-rc.14")

        assert [edge.label for edge in graph.edges] == ["DECLARED"]
        assert graph.withdrawn == frozenset()


class TestRefreshCheckout:
    def test_a_clean_checkout_fast_forwards(self, clone: Path, tmp_path: Path) -> None:
        seed = tmp_path / "seed"
        (seed / "new.txt").write_text("two\n", encoding="utf-8")
        _git("add", "new.txt", cwd=seed)
        _git("commit", "-qm", "next", cwd=seed)
        _git("push", "-q", "origin", "HEAD:main", cwd=seed)

        self_update._refresh_checkout(repo_dir=clone)

        assert (clone / "new.txt").is_file()

    def test_a_dirty_checkout_is_refused(self, clone: Path) -> None:
        (clone / "tracked.txt").write_text("edited\n", encoding="utf-8")

        with pytest.raises(self_update.UpdateError, match="uncommitted changes"):
            self_update._refresh_checkout(repo_dir=clone)

    def test_an_unreachable_remote_fails_the_tick(
        self, clone: Path, tmp_path: Path
    ) -> None:
        (tmp_path / "remote.git").rename(tmp_path / "gone.git")

        with pytest.raises(self_update.UpdateError, match="git pull --ff-only failed"):
            self_update._refresh_checkout(repo_dir=clone)

    def test_a_directory_with_no_git_is_left_alone(self, tmp_path: Path) -> None:
        self_update._refresh_checkout(repo_dir=tmp_path)

        assert list(tmp_path.iterdir()) == []


class TestRefreshPlan:
    @pytest.mark.parametrize("case", REFRESH_PLAN_CASES)
    def test_matches_expected(self, clone: Path, case: RefreshPlanCase) -> None:
        if case["dirty"]:
            (clone / "tracked.txt").write_text("edited\n", encoding="utf-8")

        plan = self_update._refresh_plan(repo_dir=clone)

        assert plan.startswith(case["expected"])

    def test_a_directory_with_no_git_is_skipped(self, tmp_path: Path) -> None:
        plan = self_update._refresh_plan(repo_dir=tmp_path)

        assert plan.startswith("be skipped")


class TestMain:
    @pytest.mark.parametrize("case", MAIN_CASES)
    def test_matches_expected(
        self,
        capsys: pytest.CaptureFixture[str],
        clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: MainCase,
    ) -> None:
        def refresh(*, repo_dir: Path) -> None:
            refreshed.append(repo_dir)

        refreshed = []
        repo = _checkout(applied=case["applied"], tmp_path=clone)
        applied = _discover(latest=case["latest"], monkeypatch=monkeypatch)
        monkeypatch.setattr(name="_refresh_checkout", target=self_update, value=refresh)

        code = _main(dry_run=case["dry_run"], monkeypatch=monkeypatch, repo=repo)

        assert code == 0
        assert applied == case["expected_applied"]
        assert bool(refreshed) is case["expected_refreshed"]
        assert case["expected_log"] in capsys.readouterr().out
        assert _state(repo=repo) == case["expected_state"]

    def test_a_refused_refresh_fails_the_tick(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def refuse(*, repo_dir: Path) -> None:
            raise self_update.UpdateError("the checkout has uncommitted changes")

        repo = _checkout(applied="2.2.1-rc.6", tmp_path=tmp_path)
        _discover(latest="2.2.1-rc.6", monkeypatch=monkeypatch)
        monkeypatch.setattr(name="_refresh_checkout", target=self_update, value=refuse)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

    def test_a_tick_skips_while_a_proof_holds_the_stack_lock(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        applied = _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)

        with _stack_lock.stack_lock(directory=repo) as proof_holds_it:
            assert proof_holds_it
            assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert applied == []
        assert _state(repo=repo) == "2.2.0-rc.13"
        assert "skipping this tick" in capsys.readouterr().out

    def test_a_skipped_tick_still_fails_over_an_unfinished_update(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo, ran, fail = _box(monkeypatch=monkeypatch, tmp_path=tmp_path)
        fail["at"] = "ci"
        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1
        ran.clear()

        with _stack_lock.stack_lock(directory=repo):
            assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 1

        assert ran == []

    def test_the_stack_lock_is_held_while_an_update_applies(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def probing_apply(
            *, pending: self_update.Pending, repo_dir: Path, version: str
        ) -> None:
            with _stack_lock.stack_lock(directory=repo_dir) as other:
                free_during_apply.append(other)

        free_during_apply = []
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)
        monkeypatch.setattr(name="_apply", target=self_update, value=probing_apply)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert free_during_apply == [False]
        with _stack_lock.stack_lock(directory=repo) as after:
            assert after

    def test_a_dry_run_ignores_the_stack_lock(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        repo = _checkout(applied="2.2.0-rc.13", tmp_path=tmp_path)
        _discover(latest="2.2.0-rc.14", monkeypatch=monkeypatch)

        with _stack_lock.stack_lock(directory=repo):
            assert _main(dry_run=True, monkeypatch=monkeypatch, repo=repo) == 0

        assert "dry-run: would update" in capsys.readouterr().out


class TestWalk:
    @pytest.mark.parametrize("case", WALK_CASES)
    def test_matches_expected(
        self,
        capsys: pytest.CaptureFixture[str],
        clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: WalkCase,
    ) -> None:
        def upgrade_graph(*, repo: str, version: str) -> self_update.Graph:
            read.append(version)
            return self_update._parse_graph(text=case["graph"], where=version)

        read = []
        repo = _checkout(
            applied=case["applied"], pinned=case.get("pinned", ""), tmp_path=clone
        )
        if case["proven"]:
            marker = repo / proof.PROVEN_MARKER.name
            marker.write_text(f"{case['proven']}\n", encoding="utf-8")
        if "started" in case:
            unfinished = self_update.Pending(
                attempts=1,
                images=(),
                last_try=datetime(2026, 1, 2, tzinfo=UTC),
                source=None,
                target=case["started"],
            )
            self_update._write_pending(pending=unfinished, repo_dir=repo)
        applied = _discover(
            graph=case["graph"], latest=case["latest"], monkeypatch=monkeypatch
        )
        posts = _fake_post(failing=case["post_fails"], monkeypatch=monkeypatch)
        monkeypatch.setenv(
            name="DFE_UPDATE_ALLOW_PRERELEASE", value=case["allow_prerelease"]
        )
        monkeypatch.setenv(
            name=self_update.REQUIRE_PROOF_ENV, value=case["require_proof"]
        )
        monkeypatch.setattr(
            name="_upgrade_graph", target=self_update, value=upgrade_graph
        )

        code = _main(dry_run=case["dry_run"], monkeypatch=monkeypatch, repo=repo)

        out = capsys.readouterr().out
        assert code == case["expected_code"]
        assert applied == case["expected_applied"]
        assert posts.count("post DFE_POST_INGEST_ONLY=1") == case["expected_posts"]
        assert read == case["expected_graphs"]
        for line in case["expected_log"]:
            assert line in out
        assert _state(repo=repo) == case["expected_state"]

    def test_a_two_hop_gap_takes_two_runs(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        repo = _checkout(applied="2.2.3", tmp_path=tmp_path)
        applied = _discover(graph=_TWO_HOPS, latest="2.2.5", monkeypatch=monkeypatch)
        monkeypatch.delenv(name="DFE_UPDATE_ALLOW_PRERELEASE")

        codes = [
            _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) for _ in range(3)
        ]

        assert codes == [0, 0, 0]
        assert applied == ["2.2.4", "2.2.5"]
        assert _state(repo=repo) == "2.2.5"
        assert "already current" in capsys.readouterr().out

    def test_a_withdrawn_target_has_no_route_even_from_itself(self) -> None:
        graph = self_update._parse_graph(text=_WITHDRAWN_NEWEST, where="2.2.5")

        route = self_update._route(
            allow_prerelease=False, graph=graph, source="2.2.5", target="v2.2.5"
        )

        assert route is None

    def test_following_image_releases_refuses_a_withdrawn_newest_stack(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def pins(*, prereleases: str) -> dict[str, str]:
            return _IMAGE_PINS

        repo = _checkout(applied=_OLD_IMAGE_TARGET, tmp_path=tmp_path)
        withdrawn = _graph(("2.2.0", "2.2.1", True), withdrawn=["2.2.1"])
        applied = _discover(graph=withdrawn, latest="2.2.1", monkeypatch=monkeypatch)
        monkeypatch.setenv(name=stack.REPIN_ENV, value="1")
        monkeypatch.setattr(name="_latest_image_pins", target=stack, value=pins)

        assert _main(dry_run=False, monkeypatch=monkeypatch, repo=repo) == 0

        assert applied == []
        assert _state(repo=repo) == _OLD_IMAGE_TARGET
        assert (
            f"refusing {_IMAGE_TARGET!r}: '2.2.1' is withdrawn, and following image releases always takes the newest stack"
            in capsys.readouterr().out
        )
