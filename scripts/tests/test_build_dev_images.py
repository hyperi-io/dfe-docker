#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         tests/test_build_dev_images.py
#  Purpose:      Prove `make dev` builds each image the way the release does and
#                repoints every service that runs it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Tests for build_dev_images.py against the committed compose files.

Which services run a component's image is read off docker-compose.yml itself,
so a service added there and not to IMAGE_CONSUMERS fails here instead of
running the registry image beside a local build.
"""

import re
from pathlib import Path

import pytest

import build_dev_images
from _common import COMPOSE_FILE, COMPOSE_ONE_SHOTS_FILE

_SERVICE_KEY_RE = re.compile(r"^  ([A-Za-z0-9._-]+):$")
_IMAGE_RE = re.compile(r"^    image: (.+)$")
# A one-shot that runs its app's image by extending the app
_EXTENDS_APP_RE = re.compile(
    r"^    extends: \{file: docker-compose\.yml, service: ([A-Za-z0-9._-]+)\}$"
)
_DEPENDS_ON_RE = re.compile(r"^    depends_on:$")
_DEPENDENCY_RE = re.compile(r"^      (?:- )?([A-Za-z0-9._-]+):?$")
_REGISTRY_IMAGE_RE = re.compile(r"^\$\{IMAGE_REGISTRY:-[^}]*\}/([a-z0-9-]+):")
# One-shots that emit an artefact of the PINNED release (docs/developing.md).
_PINNED_ONE_SHOT_RE = re.compile(r"^contract-")


def _services(path: Path) -> dict[str, dict[str, object]]:
    """Return {service: {"image": str, "depends_on": [str]}} read off a compose file."""
    text = path.read_text(encoding="utf-8")
    block = text.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    services: dict[str, dict[str, object]] = {}
    current: dict[str, object] | None = None
    in_depends_on = False
    for line in block.splitlines():
        if key := _SERVICE_KEY_RE.match(line):
            current = services.setdefault(key.group(1), {"depends_on": []})
            in_depends_on = False
        elif current is None:
            continue
        elif image := _IMAGE_RE.match(line):
            current["image"] = image.group(1)
        elif extended := _EXTENDS_APP_RE.match(line):
            current["extends"] = extended.group(1)
        elif _DEPENDS_ON_RE.match(line):
            in_depends_on = True
        elif in_depends_on and (dependency := _DEPENDENCY_RE.match(line)):
            current["depends_on"].append(dependency.group(1))
        elif line.strip() and len(line) - len(line.lstrip()) <= 4:
            in_depends_on = False
    return services


def _runners(*, component: str) -> set[str]:
    """Return every compose service that runs component's registry image, pinned one-shots aside."""
    image = component
    services = {**_services(COMPOSE_FILE), **_services(COMPOSE_ONE_SHOTS_FILE)}
    runners = set()
    for service, config in services.items():
        extended = services.get(str(config.get("extends", "")), {})
        match = _REGISTRY_IMAGE_RE.match(
            str(config.get("image", extended.get("image", "")))
        )
        if match and match.group(1) == image and not _PINNED_ONE_SHOT_RE.match(service):
            runners.add(service)
    return runners


def test_the_compose_reader_sees_images_and_depends_on():
    """The derived tests below pass vacuously on a reader that finds nothing."""
    services = _services(COMPOSE_FILE)

    assert {"dfe-engine", "dfe-hunt-runner"} <= _runners(component="dfe-engine")
    assert "dlq-init" in services["dfe-fetcher"]["depends_on"]
    assert "clickhouse" in services["dfe-engine"]["depends_on"]


def test_a_local_build_repoints_every_service_that_runs_its_image():
    """dfe-dashboards ran the registry engine beside a local one."""
    wrong = {}
    for component in build_dev_images.buildable_components():
        want = sorted(_runners(component=component))
        got = sorted(build_dev_images.local_image_services([component]))
        if got != want:
            wrong[component] = {"compose runs it as": want, "a local build moves": got}

    assert wrong == {}


def test_a_recorded_build_reads_back_as_the_components_it_put_on_local(
    tmp_path: Path,
) -> None:
    path = tmp_path / "docker-compose.local.yml"
    build_dev_images._record(built=["dfe-engine", "dfe-fetcher"], path=path)

    assert build_dev_images.overlay_components(path=path) == [
        "dfe-engine",
        "dfe-fetcher",
    ]


def test_a_record_of_nothing_built_is_an_empty_overlay(tmp_path: Path) -> None:
    # `make dev` names the record in the compose call after the build, so it must exist
    path = tmp_path / "docker-compose.local.yml"
    path.write_text(
        data=build_dev_images.overlay_text(components=["dfe-engine"]), encoding="utf-8"
    )

    build_dev_images._record(built=[], path=path)

    assert path.read_text(encoding="utf-8").splitlines()[-1] == "services: {}"
    assert build_dev_images.overlay_components(path=path) == []


def test_a_consumer_started_without_its_component_still_gets_it_built():
    """dfe-hyperdx starts dfe-dashboards on a stack whose engine is off."""
    services = _services(COMPOSE_FILE)
    missing = []
    for component in build_dev_images.buildable_components():
        for consumer in sorted(_runners(component=component) - {component}):
            for dependent, config in sorted(services.items()):
                if consumer not in config["depends_on"] or dependent == component:
                    continue
                built = build_dev_images._implicit_components(services=[dependent])
                if built.get(consumer) != component:
                    missing.append(f"{dependent} starts {consumer} ({component})")

    assert missing == []


def test_dev_images_are_packaged_with_no_build_arg_the_release_does_not_set():
    """dfe-hyperdx:local was built in browser-local mode, with authentication off."""
    for component in build_dev_images.buildable_components():
        command = build_dev_images._package_command(
            context=Path("ctx"), dockerfile=Path("ctx/Dockerfile"), service=component
        )

        assert "--build-arg" not in command, component
        assert command[-1] == "ctx"
        assert f"{component}:local" in command


def _engine_block(*, components: list[str]) -> list[str]:
    """The lines of the dfe-engine service in the overlay built for `components`."""
    lines = build_dev_images.overlay_text(components=components).splitlines()
    start = lines.index("  dfe-engine:")
    block = []
    for line in lines[start + 1 :]:
        if not (line.startswith("    ")):
            break
        block.append(line)
    return block


@pytest.mark.parametrize(
    ("components", "engine_image"),
    [
        pytest.param(["dfe-engine"], True, id="the_engine_itself"),
        pytest.param(["dfe-loader"], False, id="another_app"),
        pytest.param(["dfe-ui", "dfe-fetcher"], False, id="several_apps"),
    ],
)
def test_a_local_build_empties_the_engines_stack_images(
    components: list[str], engine_image: bool
) -> None:
    block = _engine_block(components=components)

    assert '      DFE_ENGINE_STACK_IMAGES: ""' in block
    assert ("    image: dfe-engine:local" in block) is engine_image


def test_an_overlay_of_nothing_built_leaves_the_stack_images_alone() -> None:
    text = build_dev_images.overlay_text(components=[])

    assert "DFE_ENGINE_STACK_IMAGES" not in text


def test_a_failed_clone_names_the_url_without_its_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing listens on port 1, so the clone fails at once
    monkeypatch.setenv("DFE_SRC_REMOTE", "http://user:s3cr@t@127.0.0.1:1")
    monkeypatch.setenv("DFE_SRC_CACHE", str(tmp_path))

    with pytest.raises(build_dev_images._BuilderError) as raised:
        build_dev_images._cached_clone(repo_dir="dfe-loader", service="dfe-loader")

    assert "http://127.0.0.1:1/dfe-loader.git" in raised.value.msg
    assert "s3cr" not in raised.value.msg
