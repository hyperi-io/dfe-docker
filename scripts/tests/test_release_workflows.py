#  Project:      dfe-docker
#  File:         scripts/tests/test_release_workflows.py
#  Purpose:      Assert which tags a release moves and which stacks its upgrade job picks
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Workflow steps run as written, against stand-in gh, docker and registry."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

# Answers as RELEASES and GH_EXIT say
_GH = """\
#!/bin/sh
printf '%s\\n' $RELEASES
exit "$GH_EXIT"
"""
_DOCKER = """\
#!/bin/sh
echo "$*" >> "$DOCKER_LOG"
"""
_REGISTRY = """\
import re

_SEMVER = re.compile(r"^v\\d")


def manifest_repo():
    return "repo"


def list_tags(*, repo):
    return ["v1.0.0", "v1.1.0", "v1.2.0-rc.1"]


def latest_tag(*, prereleases, repo):
    return "v1.2.0-rc.1" if prereleases == "include" else "v1.1.0"


def _sort_key(*, version):
    stable = "-" not in version
    return [int(part) for part in version[1:].split("-")[0].split(".")], stable


def _is_stable(*, version):
    return "-" not in version


def _tag_order(tag):
    return _sort_key(version=tag)
"""


def _step(*, workflow: str, job: str, name: str) -> str:
    document = yaml.safe_load((WORKFLOWS / workflow).read_text("utf-8"))
    steps = document["jobs"][job]["steps"]
    return next(step["run"] for step in steps if step.get("name") == name)


@pytest.mark.parametrize(
    ("tag", "releases", "gh_exit", "moving"),
    [
        pytest.param("v2.10.0", "v2.9.0 v2.10.0", 0, True, id="highest"),
        pytest.param("v2.9.0", "v2.10.0 v2.9.0", 0, False, id="older rebuilt"),
        pytest.param("v3.0.0-rc.1", "v2.10.0", 0, False, id="pre-release"),
        pytest.param("v2.10.0", "v2.10.0", 1, None, id="lookup fails"),
    ],
)
def test_only_the_highest_release_moves_the_public_tags(
    tmp_path: Path, tag: str, releases: str, gh_exit: int, moving: bool | None
) -> None:
    for name, text in (("gh", _GH), ("docker", _DOCKER)):
        stand_in = tmp_path / name
        stand_in.write_text(encoding="utf-8", newline="\n", data=text)
        stand_in.chmod(0o755)
    digests = tmp_path / "digests"
    digests.mkdir()
    for name in ("pinned-amd64", "pinned-arm64", "latest-amd64", "latest-arm64"):
        (digests / name).write_text(encoding="utf-8", data="sha256:0\n")
    script = _step(workflow="image.yml", job="publish", name="Tag both architectures")

    result = subprocess.run(
        ["bash", "-e", "-c", script],
        capture_output=True,
        check=False,
        encoding="utf-8",
        env={
            "DOCKER_LOG": str(tmp_path / "docker.log"),
            "GH_EXIT": str(gh_exit),
            "GITHUB_ENV": str(tmp_path / "env"),
            "GITHUB_REPOSITORY": "org/repo",
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "RELEASES": releases,
            "REPOSITORY": "registry/app",
            "RUNNER_TEMP": str(tmp_path),
            "TAG": tag,
        },
        timeout=30,
    )

    if moving is None:
        assert result.returncode != 0
        assert not (tmp_path / "env").exists()
        return
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "env").read_text("utf-8") == f"MOVING={str(moving).lower()}\n"
    made = (tmp_path / "docker.log").read_text("utf-8")
    assert ("registry/app:latest" in made) is moving


@pytest.mark.parametrize(
    ("event", "releasing", "asked", "picked"),
    [
        pytest.param("workflow_dispatch", "true", "", "v1.1.0", id="release"),
        pytest.param("workflow_dispatch", "false", "", "v1.2.0-rc.1", id="dispatch"),
        pytest.param("push", "false", "", "v1.1.0", id="push"),
        pytest.param(
            "workflow_dispatch", "true", "v1.2.0-rc.1", "v1.2.0-rc.1", id="named"
        ),
    ],
)
def test_the_upgrade_job_picks_the_stack_under_judgement(
    tmp_path: Path, event: str, releasing: str, asked: str, picked: str
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "_registry.py").write_text(encoding="utf-8", data=_REGISTRY)
    (tmp_path / "scripts" / "quickstart_json.py").write_text(
        encoding="utf-8", data='print("v1.1.0")\n'
    )
    script = _step(workflow="ci.yml", job="upgrade", name="Pick the two stacks")
    body = script.split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]

    result = subprocess.run(
        [sys.executable, "-c", body],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        encoding="utf-8",
        env={
            "GITHUB_ENV": str(tmp_path / "env"),
            "GITHUB_EVENT_NAME": event,
            "RELEASING": releasing,
            "UPGRADE_TO": asked,
        },
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert f"UPGRADE_TO={picked}\n" in (tmp_path / "env").read_text("utf-8")
