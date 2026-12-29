#  Project:      dfe-docker
#  File:         tests/test_check_hardfail.py
#  Purpose:      Assert no image the tree names can resolve to an undigested reference
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Every image the tree names resolves to a digest.

The hard-fail run beside this proves an unpinned stack aborts, but compose stops at the FIRST missing variable, so it says nothing about the images behind it. These cases pin which references the reader finds and which it refuses, and that the committed files are clean.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest

import check_hardfail
from _common import REPO_ROOT

_DIGEST = "@sha256:" + "a" * 64


def test_the_committed_tree_has_no_undigested_image() -> None:
    references = check_hardfail._image_references()

    assert [reference for reference in references if not reference[3]] == []
    # One file of each kind, so a reader that stops matching one is seen
    assert {
        "Makefile",
        "docker-compose.yml",
        "docker/dfe-docker.Dockerfile",
        "examples/syslog/README.md",
        "scripts/stack.py",
    } <= {name for name, *_ in references}


def _custom_digests(*, name: str, text: str) -> set[str]:
    """The digests renovate.json's custom managers read out of one file."""
    config = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
    found = set()
    for manager in config["customManagers"]:
        files = [pattern.strip("/") for pattern in manager["managerFilePatterns"]]
        if not any(re.search(pattern, name) for pattern in files):
            continue
        for expression in manager["matchStrings"]:
            # RE2 writes a named group without Python's P
            python = expression.replace("(?<", "(?P<")
            found |= {match["currentDigest"] for match in re.finditer(python, text)}
    return found


def test_renovate_reads_every_image_pinned_in_the_tree() -> None:
    unread = []
    for name, line, reference, _ in check_hardfail._image_references():
        digest = reference.partition("@")[2].rstrip("}")
        base = name.rsplit("/", 1)[-1]
        # Renovate's own dockerfile and docker-compose managers read these
        if not digest or "Dockerfile" in base:
            continue
        if base == "compose.yml" and reference.startswith("${"):
            continue
        text = (REPO_ROOT / name).read_text(encoding="utf-8", errors="replace")
        if digest not in _custom_digests(name=name, text=text):
            unread.append(f"{name}:{line} {reference}")

    assert unread == []


def _automerged(*, dep_name: str, update_type: str) -> bool:
    """Whether renovate.json's rules, later ones winning, merge this image update."""
    config = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
    automerge = False
    for rule in config["packageRules"]:
        # The rules that name a manager are all for GitHub Actions
        if "matchManagers" in rule or "automerge" not in rule:
            continue
        if (
            dep_name in rule.get("matchDepNames", [dep_name])
            and "docker" in rule.get("matchDatasources", ["docker"])
            and update_type in rule.get("matchUpdateTypes", [update_type])
        ):
            automerge = rule["automerge"]
    return automerge


@pytest.mark.parametrize("update_type", ["digest", "patch"])
@pytest.mark.parametrize(
    ("dep_name", "merged"),
    [
        ("clickhouse/clickhouse-server", False),
        ("ghcr.io/documentdb/documentdb/documentdb-local", False),
        ("quay.io/strimzi/kafka", False),
        ("redpandadata/redpanda", False),
        ("fluent/fluent-bit", True),
    ],
)
def test_renovate_leaves_a_database_image_to_a_person(
    dep_name: str, merged: bool, update_type: str
) -> None:
    assert _automerged(dep_name=dep_name, update_type=update_type) is merged


@pytest.mark.parametrize(
    ("name", "text", "refused"),
    [
        ("a.yml", "    image: quay.io/x/proxy:v7.15.4\n", ["quay.io/x/proxy:v7.15.4"]),
        ("a.yml", "    image: ch/server:${CH:?pin it}\n", []),
        ("a.yml", '    image: "ch/server:${CH:?pin it}"  # pinned\n', []),
        # A required registry says nothing about the tag
        ("a.yml", "    image: ${R:?set it}/app:latest\n", ["${R:?set it}/app:latest"]),
        ("a.yml", f"    image: ${{R:?set it}}/app:v1{_DIGEST}\n", []),
        ("a.yml", f"    image: quay.io/proxy:${{V:-v7{_DIGEST}}}\n", []),
        ("a.yml", "    image: ghcr.io/ui:${V:-latest}\n", ["ghcr.io/ui:${V:-latest}"]),
        # A digest in the registry prefix is not the tag's
        (
            "a.yml",
            f"    image: ${{R:-ghcr.io{_DIGEST}}}/e:${{V:-latest}}\n",
            [f"${{R:-ghcr.io{_DIGEST}}}/e:${{V:-latest}}"],
        ),
        ("x.Dockerfile", "ARG B=py:3.1\nFROM ${B} AS s\nFROM s\n", ["py:3.1"]),
        ("x.Dockerfile", f"ARG B=py:3{_DIGEST}\nFROM ${{B}}\nFROM scratch\n", []),
        (
            "x.Dockerfile",
            "FROM ubuntu\nCOPY --from=oras:v1 /a /a\n",
            ["ubuntu", "oras:v1"],
        ),
        ("x.Dockerfile", "ARG IMAGE=ghcr.io/org/own\n", []),
        ("Makefile", "LINT_IMAGE := lint/lint:v2\n", ["lint/lint:v2"]),
        ("Makefile", "PUBLISH_IMAGE ?= ghcr.io/org/own\nA_IMAGE := $(if x,y)\n", []),
        ("a.py", 'ORAS_IMAGE = "ghcr.io/oras:v1.4.0"\n', ["ghcr.io/oras:v1.4.0"]),
        ("a.py", 'A_IMAGE = (\n    "a/b:1.2"\n)\nIMAGE_KEY = "K"\n', ["a/b:1.2"]),
        (
            "a.md",
            "```bash\nL=debian:13-slim\ndocker run fb/fb:5.1.5 kafka:9092 env:A\n```\n",
            ["debian:13-slim", "fb/fb:5.1.5"],
        ),
        ("a.md", "```mermaid\nstroke-width:1.5px\n```\nrun a/b:1.2\n", []),
    ],
)
def test_each_kind_of_file_is_held_to_a_digest(
    name: str, text: str, refused: list[str]
) -> None:
    found = check_hardfail._file_images(name, text)

    assert [reference for _, reference, pinned in found if not pinned] == refused


def test_the_tree_is_read_from_git_and_names_file_and_line(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], check=True, cwd=tmp_path)
    for name in (
        ".gitignore",
        "compose/new.yml",
        "scripts/tests/fixture.yml",
        "out/a.yml",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = (
            "out/\n"
            if name == ".gitignore"
            else "services:\n  k:\n    image: a/k:4.1\n"
        )
        path.write_text(text, encoding="utf-8", newline="\n")

    assert check_hardfail._image_references(root=tmp_path) == [
        ("compose/new.yml", 3, "a/k:4.1", False)
    ]


def test_a_variable_only_a_part_file_requires_is_scrubbed(
    tmp_path: Path, monkeypatch
) -> None:
    compose = tmp_path / "docker-compose.yml"
    part = tmp_path / "part.yml"
    compose.write_text("image: a:${MAIN:?}\n", encoding="utf-8", newline="\n")
    part.write_text("image: a:${PART_ONLY:?}\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(check_hardfail, "COMPOSE_FILE", compose)
    monkeypatch.setattr(check_hardfail, "COMPOSE_PART_FILES", (part,))
    monkeypatch.setenv("PART_ONLY", "1.0")

    assert "PART_ONLY" not in check_hardfail._scrubbed_env()


def test_a_prerelease_pin_fails_before_the_compose_checks(capsys, monkeypatch) -> None:
    def refuse() -> str:
        raise check_hardfail.StackError(
            "'deployment.example.yaml' pins 2.2.2-rc.5, a prerelease."
        )

    monkeypatch.setattr(check_hardfail, "release_pin", refuse)
    assert check_hardfail.main() == 1
    captured = capsys.readouterr()
    assert "prerelease" in captured.out + captured.err


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        ("2.2.2", "the stack pin is 2.2.2\n"),
        ("2.2.2-fix.1", "the stack pin is 2.2.2-fix.1\n"),
        (
            "2.2.2-rc.5",
            "the stack pin is 2.2.2-rc.5 (prerelease allowed for this branch)",
        ),
    ],
    ids=["release", "fix-recut", "rc-opted-in"],
)
def test_a_release_pin_is_reported_before_the_compose_checks(
    capsys, monkeypatch, pin: str, expected: str
) -> None:
    def no_required_vars(*, files: tuple[Path, ...]) -> set[str]:
        return set()

    def pinned() -> str:
        return pin

    monkeypatch.setattr(check_hardfail, "release_pin", pinned)
    monkeypatch.setattr(check_hardfail, "_required_compose_vars", no_required_vars)
    assert check_hardfail.main() == 1
    captured = capsys.readouterr()
    assert expected in captured.out + captured.err
