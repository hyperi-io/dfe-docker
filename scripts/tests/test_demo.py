#  Project:      dfe-docker
#  File:         tests/test_demo.py
#  Purpose:      Assert the demo's Sources and events hold together and how the demo reads its pins, the socket table, the catalogue and the engine's records
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on `make demo` that need no stack: its committed Sources and events and the pure steps between the engine, the pins and docker."""

import contextlib
import functools
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import TypedDict

import pytest
import yaml

import demo
import demo_seed
import test_seed
from _common import REPO_ROOT, SOURCE_NAME
from test_seed import ClickHouse

pytestmark = pytest.mark.usefixtures("engine_python_here")

ENGINE_PYTHON = demo._engine_python
clickhouse = test_seed.clickhouse

TCP_LISTEN_514 = (
    "   0: 00000000:0202 00000000:0000 0A 00000000:00000000 00:00000000 00000000"
)
UDP_514 = "  12: 00000000:0202 00000000:0000 07 00000000:00000000 00:00000000 00000000"
TCP_ESTABLISHED_514 = (
    "   1: AC120005:0202 AC120001:9C40 01 00000000:00000000 00:00000000 00000000"
)
TCP6_LISTEN_514 = "   0: 00000000000000000000000000000000:0202 00000000000000000000000000000000:0000 0A"
TCP_LISTEN_5140 = (
    "   2: 00000000:1414 00000000:0000 0A 00000000:00000000 00:00000000 00000000"
)
ASA_VARIANT = "filebeat.cisco_asa.default"
FORTINET_VARIANT = "filebeat.fortinet.default"
# The cisco-asa catalogue entry as dfe-schemas ships it
CATALOGUE_ENTRY = {
    "catalogue": {
        "data_stream": "log",
        "framing": "line",
        "intakes": ["beats", "receiver"],
        "package": "cisco_asa",
        "variants": [ASA_VARIANT],
    },
    "description": "The log data stream of the Elastic cisco_asa integration.",
    "display_name": "cisco_asa.log",
    "match": {"field": "_source", "operator": "equals", "value": "cisco-asa"},
    "schema": {"meta_schema": "meta/elastic/ecs"},
    "source": "cisco-asa",
    "transform": {"engine": "elastic", "variant": ASA_VARIANT},
}
# That entry as `from-catalogue` writes it on the receiver intake, set dormant
CATALOGUE_SOURCE = {
    "description": "The log data stream of the Elastic cisco_asa integration.",
    "display_name": "cisco_asa.log",
    "from_catalogue_intake": "receiver",
    "from_catalogue_item": "cisco-asa",
    "match": {"field": "_source", "operator": "equals", "value": "cisco-asa"},
    "schema": {"meta_schema": "meta/elastic/ecs"},
    "source": "cisco-asa",
    "state": "dormant",
    "transform": {"engine": "elastic", "variant": ASA_VARIANT},
}
FETCHER = {
    "fetcher": {
        "config": {"interval_secs": 60},
        "source_type": "crates_io",
        "topic": "own",
    },
    "source": "registry",
}
INTAKE = {
    "source": "intake",
    "transform": {
        "detect": {"candidates": [ASA_VARIANT]},
        "engine": "elastic",
        "mode": "agentless",
    },
}
VENDOR = {
    "source": "cisco-asa",
    "state": "dormant",
    "transform": {"engine": "elastic", "variant": ASA_VARIANT},
}
EVENTS = {"cisco-asa": ["demo.log"]}
BEATS = {
    "match": {
        "field": "data_stream.dataset",
        "operator": "equals",
        "value": "okta.system",
    },
    "source": "okta",
    "transform": {"engine": "elastic", "variant": "filebeat.okta.default"},
}
BEATS_LINE = '{"data_stream": {"dataset": "okta.system"}, "message": "{}"}\n'
# A receiver source with no transform, so its JSON lands as sent
JSON_SOURCE = {
    "match": {"field": "demo.kind", "operator": "equals", "value": "kpis"},
    "source": "kpis",
}
JSON_LINE = '{"demo": {"kind": "kpis"}, "timestamp": "2026-11-16T00:00:00Z"}\n'
# GET /sources/registry as the engine answers it, the fetcher deployed and active
HELD_FETCHER = {
    "archive": False,
    "current": "1.0.0",
    "deployed_version": "1.0.0",
    "enabled": True,
    "from_catalogue_intake": None,
    "from_catalogue_item": None,
    "match": None,
    "origin": "fetcher",
    "source": "registry",
    "state": "active",
    "transform": None,
    "versions": {
        "1.0.0": {
            "aliases": {},
            "archive": False,
            "fetcher": {
                "config": {"interval_secs": 60},
                "org": None,
                "routes": [],
                "source_type": "crates_io",
                "topic": "own",
            },
            "origin": "fetcher",
            "source_deployment": {"applied": True},
        }
    },
}
# GET /sources/cisco-asa as the engine answers it, the vendor deployed and dormant
HELD_VENDOR = {
    "archive": False,
    "current": "1.0.0",
    "deployed_version": "1.0.0",
    "enabled": False,
    "match": None,
    "source": "cisco-asa",
    "state": "dormant",
    "transform": {"engine": "elastic", "mode": None, "variant": ASA_VARIANT},
    "versions": {
        "1.0.0": {
            "aliases": {},
            "transform": {"engine": "elastic", "mode": None, "variant": ASA_VARIANT},
            "views": [],
        }
    },
}
# A held vendor whose working version 2.0.0 matches its file while the top-level copy is still the deployed 1.0.0's
HELD_VENDOR_DRAFT = {
    **HELD_VENDOR,
    "current": "2.0.0",
    "transform": {"engine": "elastic", "variant": "filebeat.cisco_asa.v1"},
    "versions": {
        "1.0.0": {
            "transform": {"engine": "elastic", "variant": "filebeat.cisco_asa.v1"}
        },
        "2.0.0": {"transform": {"engine": "elastic", "variant": ASA_VARIANT}},
    },
}


class CatalogueDriftCase(TypedDict):
    """A catalogue entry, a source file and the top-level keys where the file is not what `from-catalogue` writes."""

    catalogue: dict
    expected: list[str]
    source: dict


class EnsureStepsCase(TypedDict):
    """A source file, the engine's record of it if any and the calls that bring the source to the file."""

    body: dict
    expected: list[str]
    held: dict | None


class EventsDirSourceCase(TypedDict):
    """One committed events directory, the pattern that reads each line's kind and the prefix every line opens with."""

    kind: re.Pattern[str]
    prefix: str
    source: str


class FetcherWarningsCase(TypedDict):
    """The rows each fetcher table holds, the fetcher files and a fragment of each WARNING line they give."""

    counts: dict[str, int | None]
    expected: list[str]
    fetchers: list[dict]


class FixturePackageCase(TypedDict):
    """A vendor source's transform variant and the replayer fixture package it names."""

    expected: str
    variant: str


class FixturePackageRefusalCase(TypedDict):
    """A vendor source the fixture package cannot be read from and what the refusal says."""

    message: str
    source: dict


class GeneratorTagCase(TypedDict):
    """An image pin and the git tag read from it, empty when it names none."""

    expected: str
    pin: str


class HeldDriftCase(TypedDict):
    """A source file, the engine's record of it and the top-level keys where the record holds otherwise."""

    body: dict
    expected: list[str]
    held: dict


class ListeningProtocolsCase(TypedDict):
    """The lines of a /proc/net socket table and the protocols listening on 514 in it."""

    expected: set[str]
    lines: list[str]


class LoadDemoRefusalCase(TypedDict):
    """Demo source files and events directories the loader refuses and what the refusal says."""

    events: dict[str, list[str]]
    message: str
    sources: dict[str, dict | str]


class RefusalReasonCase(TypedDict):
    """The per-source apps a profile runs, whether its tier renders and what the refusal says."""

    message: str
    per_source_apps: list[str]
    renders: bool


class RunnableCase(TypedDict):
    """The instances still declared, the services the engine hints and the ones `make apply` can create."""

    declared: set[str]
    expected: list[str]
    hinted: list[str]


class ApplyFailureFilesCase(TypedDict):
    """The make exit code, whether `make apply` raised, the files kept beside the failure, whether make left the profile in place, and the report text the kept files print."""

    kept: list[str]
    printed: list[str]
    profile_present: bool
    raised: bool
    returncode: int


CATALOGUE_DRIFT_CASES = [
    CatalogueDriftCase(catalogue=CATALOGUE_ENTRY, expected=[], source=CATALOGUE_SOURCE),
    CatalogueDriftCase(
        catalogue=CATALOGUE_ENTRY,
        expected=[],
        source=demo.create_body(body=CATALOGUE_SOURCE),
    ),
    CatalogueDriftCase(
        catalogue=CATALOGUE_ENTRY,
        expected=[],
        source={**CATALOGUE_SOURCE, "archive": False, "transport": None},
    ),
    CatalogueDriftCase(
        catalogue=CATALOGUE_ENTRY,
        expected=["archive"],
        source={**CATALOGUE_SOURCE, "archive": True},
    ),
    CatalogueDriftCase(
        catalogue=CATALOGUE_ENTRY,
        expected=["description"],
        source={**CATALOGUE_SOURCE, "description": "Edited by hand"},
    ),
    CatalogueDriftCase(
        catalogue={
            **CATALOGUE_ENTRY,
            "transform": {"engine": "elastic", "variant": "filebeat.cisco_asa.v2"},
        },
        expected=["transform"],
        source=CATALOGUE_SOURCE,
    ),
    CatalogueDriftCase(
        catalogue={
            **CATALOGUE_ENTRY,
            "match": {
                "field": "data_stream.dataset",
                "operator": "equals",
                "value": "cisco_asa.log",
            },
        },
        expected=[],
        source=CATALOGUE_SOURCE,
    ),
    CatalogueDriftCase(
        catalogue=CATALOGUE_ENTRY,
        expected=["from_catalogue_intake", "from_catalogue_item", "match"],
        source={
            key: value
            for key, value in CATALOGUE_SOURCE.items()
            if not (key.startswith("from_catalogue")) and key != "match"
        },
    ),
    CatalogueDriftCase(
        catalogue=CATALOGUE_ENTRY,
        expected=["source"],
        source={**CATALOGUE_SOURCE, "source": "edge-firewall"},
    ),
]
ENSURE_STEPS_CASES = [
    EnsureStepsCase(body=VENDOR, expected=["create", "deploy", "state"], held=None),
    EnsureStepsCase(
        body=VENDOR,
        expected=["deploy", "state"],
        held={**HELD_VENDOR, "deployed_version": None, "state": "active"},
    ),
    EnsureStepsCase(
        body=VENDOR, expected=["state"], held={**HELD_VENDOR, "state": "active"}
    ),
    EnsureStepsCase(
        body=VENDOR, expected=["state"], held={**HELD_VENDOR, "state": "disabled"}
    ),
    EnsureStepsCase(body=VENDOR, expected=[], held=HELD_VENDOR),
    EnsureStepsCase(
        body={
            **VENDOR,
            "transform": {"engine": "elastic", "variant": "filebeat.cisco_asa.v2"},
        },
        expected=["update", "deploy"],
        held=HELD_VENDOR,
    ),
    EnsureStepsCase(body=VENDOR, expected=["deploy"], held=HELD_VENDOR_DRAFT),
    EnsureStepsCase(body=VENDOR, expected=["update", "deploy", "state"], held={}),
    EnsureStepsCase(body=INTAKE, expected=["create", "deploy"], held=None),
    EnsureStepsCase(body=FETCHER, expected=["create", "deploy"], held=None),
    EnsureStepsCase(body=FETCHER, expected=[], held=HELD_FETCHER),
    EnsureStepsCase(
        body={
            **FETCHER,
            "fetcher": {**FETCHER["fetcher"], "config": {"interval_secs": 300}},
        },
        expected=["update", "deploy"],
        held=HELD_FETCHER,
    ),
    EnsureStepsCase(
        body=FETCHER, expected=["state"], held={**HELD_FETCHER, "state": "dormant"}
    ),
]
EVENTS_DIR_SOURCE_CASES = [
    EventsDirSourceCase(
        kind=re.compile(r"^%ASA-\d-(\d{6}):"), prefix="%ASA-", source="cisco-asa"
    ),
    EventsDirSourceCase(
        kind=re.compile(r'action="(\w+)"'), prefix="date=", source="fortinet"
    ),
]
FETCHER_WARNINGS_CASES = [
    FetcherWarningsCase(counts={"registry": 5}, expected=[], fetchers=[FETCHER]),
    FetcherWarningsCase(
        counts={"registry": 0},
        expected=["no rows in 'dfe.registry' yet. A fetcher's first poll waits 60s"],
        fetchers=[FETCHER],
    ),
    FetcherWarningsCase(
        counts={"registry": 0},
        expected=["first poll waits one interval"],
        fetchers=[{"fetcher": {"source_type": "crates_io"}, "source": "registry"}],
    ),
    FetcherWarningsCase(
        counts={"registry": None},
        expected=["'dfe.registry' cannot be read"],
        fetchers=[FETCHER],
    ),
    FetcherWarningsCase(
        counts={}, expected=["'dfe.registry' cannot be read"], fetchers=[FETCHER]
    ),
    FetcherWarningsCase(
        counts={"registry": 3, "releases": None},
        expected=["'dfe.releases' cannot be read"],
        fetchers=[FETCHER, {**FETCHER, "source": "releases"}],
    ),
]
FIXTURE_PACKAGE_CASES = [
    FixturePackageCase(expected="cisco_asa", variant=ASA_VARIANT),
    FixturePackageCase(expected="fortinet", variant=FORTINET_VARIANT),
]
FIXTURE_PACKAGE_REFUSAL_CASES = [
    FixturePackageRefusalCase(
        message="needs a `transform.variant`", source={"source": "x"}
    ),
    FixturePackageRefusalCase(
        message="needs a `transform.variant`",
        source={"source": "x", "transform": {"engine": "elastic", "variant": ""}},
    ),
    FixturePackageRefusalCase(
        message="not <shipper>.<package>.<name>",
        source={"source": "x", "transform": {"variant": "cisco_asa"}},
    ),
    FixturePackageRefusalCase(
        message="not <shipper>.<package>.<name>",
        source={"source": "x", "transform": {"variant": "filebeat.cisco_asa"}},
    ),
    FixturePackageRefusalCase(
        message="not <shipper>.<package>.<name>",
        source={"source": "x", "transform": {"variant": "filebeat..default"}},
    ),
]
GENERATOR_TAG_CASES = [
    GeneratorTagCase(expected="v1.1.18", pin="v1.1.18@sha256:" + "a" * 64),
    GeneratorTagCase(expected="v1.2.0", pin="'v1.2.0'"),
    GeneratorTagCase(expected="v1.2.0-rc.1", pin="v1.2.0-rc.1"),
    GeneratorTagCase(expected="", pin=""),
    GeneratorTagCase(expected="", pin="@sha256:" + "a" * 64),
    GeneratorTagCase(expected="", pin="v1;rm -rf /"),
    GeneratorTagCase(expected="", pin="--upload-pack=x"),
]
HELD_DRIFT_CASES = [
    HeldDriftCase(body=FETCHER, expected=[], held=HELD_FETCHER),
    HeldDriftCase(
        body={
            **FETCHER,
            "fetcher": {**FETCHER["fetcher"], "config": {"interval_secs": 300}},
        },
        expected=["fetcher"],
        held=HELD_FETCHER,
    ),
    HeldDriftCase(body=VENDOR, expected=[], held=HELD_VENDOR),
    HeldDriftCase(body={**VENDOR, "state": "active"}, expected=[], held=HELD_VENDOR),
    HeldDriftCase(
        body={**VENDOR, "description": "Cisco ASA"},
        expected=["description"],
        held=HELD_VENDOR,
    ),
    HeldDriftCase(body=VENDOR, expected=["source", "transform"], held={}),
    HeldDriftCase(body=VENDOR, expected=[], held=HELD_VENDOR_DRAFT),
    HeldDriftCase(
        body={
            **VENDOR,
            "transform": {"engine": "elastic", "variant": "filebeat.cisco_asa.v1"},
        },
        expected=["transform"],
        held=HELD_VENDOR_DRAFT,
    ),
    HeldDriftCase(
        body=INTAKE,
        expected=["transform"],
        held={
            "current": "1.0.0",
            "source": "intake",
            "versions": {
                "1.0.0": {
                    "transform": {
                        "detect": {
                            "candidates": [ASA_VARIANT, FORTINET_VARIANT],
                            "unmatched": "passthrough",
                        },
                        "engine": "elastic",
                        "mode": "agentless",
                    }
                }
            },
        },
    ),
]
LISTENING_PROTOCOLS_CASES = [
    ListeningProtocolsCase(expected={"tcp", "udp"}, lines=[TCP_LISTEN_514, UDP_514]),
    ListeningProtocolsCase(expected={"tcp", "udp"}, lines=[TCP6_LISTEN_514, UDP_514]),
    ListeningProtocolsCase(expected={"udp"}, lines=[UDP_514]),
    ListeningProtocolsCase(expected=set(), lines=[TCP_ESTABLISHED_514]),
    ListeningProtocolsCase(expected=set(), lines=[TCP_LISTEN_5140]),
    ListeningProtocolsCase(expected=set(), lines=[]),
    ListeningProtocolsCase(
        expected=set(), lines=["sl  local_address rem_address   st"]
    ),
]
LOAD_DEMO_REFUSAL_CASES = [
    LoadDemoRefusalCase(events={}, message="holds no source files", sources={}),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="not readable YAML",
        sources={"intake.yaml": "source: [\n"},
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="not readable YAML",
        sources={"intake.yaml": "source: 2026-11-03\n"},
    ),
    LoadDemoRefusalCase(
        events=EVENTS, message="which is a mapping", sources={"intake.yaml": "- a\n"}
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="names source 'intake'",
        sources={"cisco-asa.yaml": VENDOR, "other.yaml": INTAKE},
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="exactly one intake",
        sources={"cisco-asa.yaml": VENDOR},
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="exactly one intake",
        sources={
            "cisco-asa.yaml": VENDOR,
            "intake.yaml": INTAKE,
            "second.yaml": {**INTAKE, "source": "second"},
        },
    ),
    LoadDemoRefusalCase(
        events={},
        message="no vendor source",
        sources={"intake.yaml": INTAKE, "registry.yaml": FETCHER},
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="needs a `transform.variant`",
        sources={
            "cisco-asa.yaml": {
                "source": "cisco-asa",
                "transform": {"engine": "elastic"},
            },
            "intake.yaml": INTAKE,
        },
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="'registry' needs a `transform.variant`",
        sources={
            "cisco-asa.yaml": VENDOR,
            "intake.yaml": INTAKE,
            "registry.yaml": {"fetcher": None, "source": "registry"},
        },
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="transform.detect.candidates",
        sources={
            "cisco-asa.yaml": VENDOR,
            "intake.yaml": {
                **INTAKE,
                "transform": {
                    "detect": {"candidates": [FORTINET_VARIANT]},
                    "mode": "agentless",
                },
            },
        },
    ),
    LoadDemoRefusalCase(
        events=EVENTS,
        message="transform.detect.candidates",
        sources={
            "cisco-asa.yaml": VENDOR,
            "intake.yaml": {**INTAKE, "transform": {"mode": "agentless"}},
        },
    ),
    LoadDemoRefusalCase(
        events={**EVENTS, "edge": ["demo.log"]},
        message="both replay over fixture package 'cisco_asa'",
        sources={
            "cisco-asa.yaml": VENDOR,
            "edge.yaml": {
                "source": "edge",
                "transform": {"variant": "filebeat.cisco_asa.edge"},
            },
            "intake.yaml": {
                **INTAKE,
                "transform": {
                    "detect": {"candidates": [ASA_VARIANT, "filebeat.cisco_asa.edge"]},
                    "mode": "agentless",
                },
            },
        },
    ),
    LoadDemoRefusalCase(
        events={},
        message="no events to replay",
        sources={"cisco-asa.yaml": VENDOR, "intake.yaml": INTAKE},
    ),
    LoadDemoRefusalCase(
        events={"cisco-asa": []},
        message="no events to replay",
        sources={"cisco-asa.yaml": VENDOR, "intake.yaml": INTAKE},
    ),
    LoadDemoRefusalCase(
        events={**EVENTS, "fortinet": ["demo.log"]},
        message="no vendor, Beats, JSON or fetcher source of that name",
        sources={"cisco-asa.yaml": VENDOR, "intake.yaml": INTAKE},
    ),
    LoadDemoRefusalCase(
        events={"registry": ["demo.log"], "stray": ["demo.log"]},
        message="events for 'stray' with no vendor, Beats, JSON or fetcher source",
        sources={"registry.yaml": FETCHER},
    ),
    LoadDemoRefusalCase(
        events={},
        message="'kpis' have no events to replay",
        sources={"kpis.yaml": JSON_SOURCE},
    ),
]
REFUSAL_REASON_CASES = [
    RefusalReasonCase(
        message="runs no 'dfe-transform-elastic'",
        per_source_apps=["dfe-fetcher"],
        renders=True,
    ),
    RefusalReasonCase(
        message="committed config",
        per_source_apps=["dfe-fetcher", "dfe-transform-elastic"],
        renders=False,
    ),
]
RUNNABLE_CASES = [
    RunnableCase(
        declared={"dfe-transform-elastic-demo-syslog"},
        expected=["dfe-transform-elastic-demo-syslog", "dfe-receiver"],
        hinted=[
            "dfe-transform-elastic-cisco-asa",
            "dfe-transform-elastic-demo-syslog",
            "dfe-receiver",
        ],
    ),
    RunnableCase(declared=set(), expected=["dfe-receiver"], hinted=["dfe-receiver"]),
    RunnableCase(declared={"dfe-fetcher-okta"}, expected=[], hinted=[]),
]
APPLY_INDEX_FILE = "dfe-transform-elastic.instances"
APPLY_PROFILE_FILE = "profile.mk"
APPLY_FAILURE_FILES_CASES = [
    ApplyFailureFilesCase(
        kept=[APPLY_INDEX_FILE, APPLY_PROFILE_FILE],
        printed=[f"kept {APPLY_INDEX_FILE}, {APPLY_PROFILE_FILE} in "],
        profile_present=True,
        raised=True,
        returncode=2,
    ),
    ApplyFailureFilesCase(
        kept=[APPLY_INDEX_FILE],
        printed=[
            f"kept {APPLY_INDEX_FILE} in ",
            f"already gone: {APPLY_PROFILE_FILE}",
        ],
        profile_present=False,
        raised=True,
        returncode=2,
    ),
    ApplyFailureFilesCase(
        kept=[], printed=[], profile_present=True, raised=False, returncode=0
    ),
]


def _committed() -> demo.Demo:
    """The committed demo, as `make demo` loads it."""
    return demo.load_demo(events=demo.EVENTS_DIR, sources=demo.SOURCES_DIR)


def _unsorted(*, node: object, path: str) -> list[str]:
    """Every mapping under node whose keys are out of alphabetical order, named by its path."""
    found = []
    if isinstance(node, dict):
        keys = [str(key) for key in node]
        if keys != sorted(keys):
            found.append(f"{path}: {keys}")
        for key, value in node.items():
            found += _unsorted(node=value, path=f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _unsorted(node=value, path=f"{path}[{index}]")
    return found


def _write_demo(
    *, events: dict[str, list[str]], root: Path, sources: dict[str, dict | str]
) -> None:
    """Write each source file under root/sources and each events directory, with its files, under root/events."""
    (root / "sources").mkdir(parents=True)
    for name, body in sources.items():
        text = body if isinstance(body, str) else yaml.safe_dump(data=body)
        (root / "sources" / name).write_text(data=text, encoding="utf-8")
    for name, files in events.items():
        (root / "events" / name).mkdir(parents=True)
        for file in files:
            (root / "events" / name / file).write_text(
                data="%ASA-6-302013: x\n", encoding="utf-8"
            )


def _write_beats(*, line: str = BEATS_LINE, root: Path, tool: bool = True) -> None:
    """Write the Beats source okta's events under root/events and the pack's replay tool unless `tool` is false."""
    (root / "events" / "okta").mkdir(parents=True)
    (root / "events" / "okta" / "demo.log").write_text(data=line, encoding="utf-8")
    if tool:
        (root / "events" / demo.REPLAY_TOOL).write_text(data="", encoding="utf-8")


class TestEnginePython:
    def test_refuses_an_engine_that_is_not_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_container(*, service: str) -> str:
            return ""

        monkeypatch.setattr(demo, "_container", no_container)

        with pytest.raises(demo.DemoError, match="is not running"):
            ENGINE_PYTHON(code="", stdin="")

    @pytest.mark.parametrize(
        ("text", "parsed", "refused"),
        [
            ("source: demo-syslog\n", {"source": "demo-syslog"}, False),
            ("when: 2026-11-12\n", None, True),
            ("a: [\n", None, True),
        ],
        ids=["mapping", "date-refused", "broken-yaml"],
    )
    def test_reads_yaml_on_its_own_interpreter_inside_the_stack(
        self,
        monkeypatch: pytest.MonkeyPatch,
        text: str,
        parsed: dict | None,
        refused: bool,
    ) -> None:
        def no_container(*, service: str) -> str:
            return ""

        monkeypatch.setattr(demo, "_container", no_container)
        monkeypatch.setenv("DFE_IN_STACK", "true")

        result = ENGINE_PYTHON(code=demo.YAML_TO_JSON, stdin=text)

        assert (result.returncode != 0) is refused
        if not (refused):
            assert yaml.safe_load(result.stdout) == parsed


class TestPrunerCommand:
    def test_prunes_the_committed_archive_sources_to_the_manifest(self) -> None:
        archive = demo._read_manifest(path=demo.MANIFEST_FILE)["archive"]

        command = demo.pruner_command(archive=archive, tool="/archive.py")

        assert command[:4] == ["python3", "-I", "/archive.py", "prune"]
        flags = dict(zip(command[4::2], command[5::2], strict=True))
        assert flags == {
            "--root": demo.ARCHIVE_ROOT,
            "--sources": ",".join(archive["sources"]),
            "--interval-minutes": str(archive["sweep_minutes"]),
            "--max-age-minutes": str(archive["retention_minutes"]),
            "--max-megabytes": str(archive["max_megabytes"]),
        }


_SESSION = demo.Session(password="pw", token="t")


class TestCompleteSetup:
    def test_a_refused_account_create_does_not_echo_its_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(
            url: str,
            payload: dict,
            token: str = "",
            headers: dict[str, str] | None = None,
        ) -> tuple[int, dict]:
            return 422, {"code": "value_error", "detail": [{"input": payload}]}

        monkeypatch.setattr(demo, "_ensure", lambda **_: None)
        monkeypatch.setattr(demo, "_name_your_org", lambda **_: None)
        monkeypatch.setattr(demo, "_api_post_json", refuse)
        monkeypatch.setattr(demo._reauth, "account_grant", lambda **_: None)

        with pytest.raises(demo.DemoError) as refused:
            demo._complete_setup(base="http://engine", session=_SESSION)

        assert "HTTP 422 (value_error)" in str(refused.value)
        assert "password" not in str(refused.value)

    @pytest.mark.parametrize(
        ("org_fault", "status", "refused"),
        [
            ("", 201, None),
            ("", 409, None),
            ("", 500, (demo.DemoError, "returned HTTP 500")),
            ("POST '/orgs' returned HTTP 403: no", 201, (demo.SeedError, "HTTP 403")),
        ],
        ids=["created", "already-there", "account-refused", "org-refused"],
    )
    def test_makes_the_org_then_the_account(
        self,
        monkeypatch: pytest.MonkeyPatch,
        org_fault: str,
        status: int,
        refused: tuple[type[Exception], str] | None,
    ) -> None:
        def ensure(
            *, base: str, body: dict, kind: str, name: str, session: demo.Session
        ) -> None:
            if org_fault:
                raise demo.SeedError(org_fault)
            ensured.append((kind, body))

        def post(
            url: str,
            payload: dict,
            token: str = "",
            headers: dict[str, str] | None = None,
        ) -> tuple[int, dict]:
            posted.append(payload)
            sent.append(headers)
            return status, {}

        ensured = []
        named = []
        posted = []
        sent = []
        monkeypatch.setattr(demo, "_ensure", ensure)
        monkeypatch.setattr(
            demo, "_name_your_org", lambda **kwargs: named.append(kwargs)
        )
        monkeypatch.setattr(demo, "_api_post_json", post)
        monkeypatch.setattr(demo, "_first_user_pending", lambda **_: False)
        monkeypatch.setattr(
            demo._reauth,
            "account_grant",
            lambda *, account, base, session: {
                "X-DFE-Reauth": f"grant-for-{account}-{session.password}"
            },
        )

        if refused is not None:
            error, match = refused
            with pytest.raises(error, match=match):
                demo._complete_setup(base="http://engine", session=_SESSION)
            return
        demo._complete_setup(base="http://engine", session=_SESSION)

        org = {
            "display_name": "Demo",
            "name": demo.DEMO_ORG,
            "org_ids": [demo.DEMO_ORG],
        }
        assert ensured == [("orgs", org)]
        assert named == [{"base": "http://engine", "name": demo.DEMO_ORG, "token": "t"}]
        assert [p["username"] for p in posted] == [demo.DEMO_ANALYST]
        assert posted[0]["org"] == demo.DEMO_ORG
        assert posted[0]["groups"] == [f"{demo.DEMO_ORG}-viewers"]
        assert sent == [{"X-DFE-Reauth": f"grant-for-{demo.DEMO_ANALYST}-pw"}]
        assert len(posted[0]["password"]) >= 32

    @pytest.mark.parametrize(
        ("answers", "published", "creates", "refused"),
        [
            ([["first_user"], []], False, True, None),
            ([[]], False, False, None),
            ([["first_user"], []], True, True, None),
            ([["first_user"], ["first_user"]], False, True, "still asks for a first"),
            ([None], False, False, "returned HTTP 500"),
        ],
        ids=["fresh", "set-up", "published-demo", "still-pending", "unreadable"],
    )
    def test_creates_the_starter_admin_only_while_the_engine_asks_for_one(
        self,
        monkeypatch: pytest.MonkeyPatch,
        answers: list[list[str] | None],
        published: bool,
        creates: bool,
        refused: str | None,
    ) -> None:
        left = list(answers)
        ensured = []

        def setup_status(*, token: str, url: str) -> tuple[int, dict]:
            assert url == "http://engine/auth/setup-status"
            pending = left.pop(0)
            if pending is None:
                return 500, {}
            return 200, {"initial_setup": {"pending_steps": pending}}

        def ensure(
            *, base: str, body: dict, kind: str, name: str, session: demo.Session
        ) -> None:
            if kind == "accounts":
                ensured.append((name, body))

        monkeypatch.setattr(demo, "_api_get_json", setup_status)

        def post(url: str, body: dict, **_: object) -> tuple[int, dict]:
            assert url == "http://engine/auth/accounts"
            if body["username"] != demo.DEMO_ANALYST:
                ensured.append((body["username"], body))
            return 201, {}

        monkeypatch.setattr(demo, "_api_post_json", post)
        monkeypatch.setattr(demo, "_ensure", ensure)
        monkeypatch.setattr(demo, "_name_your_org", lambda **_: None)
        monkeypatch.setattr(demo, "in_stack", lambda: published)
        monkeypatch.setattr(demo._reauth, "account_grant", lambda **_: None)

        if refused is None:
            demo._complete_setup(base="http://engine", session=_SESSION)
        else:
            with pytest.raises(demo.DemoError, match=refused):
                demo._complete_setup(base="http://engine", session=_SESSION)

        assert left == []
        assert [name for name, _ in ensured] == (["ops"] if creates else [])
        for _, body in ensured:
            assert "dfe-admins" in body["groups"]
            # Minted into env/engine.env, which the published demo does not have
            assert len(body.get("password", "")) >= (32 if published else 0)
            assert ("password" in body) is published


class TestEventsDir:
    def test_the_cases_cover_every_committed_vendor(self) -> None:
        sources = sorted(case["source"] for case in EVENTS_DIR_SOURCE_CASES)

        assert sources == sorted(_committed().events)

    @pytest.mark.parametrize("case", EVENTS_DIR_SOURCE_CASES)
    def test_the_committed_events_are_varied_lines_on_private_and_documentation_addresses(
        self, case: EventsDirSourceCase
    ) -> None:
        lines = (
            (demo.EVENTS_DIR / case["source"] / "demo.log")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        kinds = {
            found.group(1)
            for line in lines
            if (found := case["kind"].search(string=line))
        }
        addresses = set(
            re.findall(pattern=r"\d+\.\d+\.\d+\.\d+", string="\n".join(lines))
        )

        assert len(lines) >= 5000
        assert len(set(lines)) >= 0.95 * len(lines)
        assert all(line.startswith(case["prefix"]) for line in lines)
        assert len(kinds) >= 4
        assert len(addresses) >= 300
        assert all(
            address.startswith(
                ("10.", "192.168.", "192.0.2.", "198.51.100.", "203.0.113.")
            )
            for address in addresses
        ), sorted(addresses)


class TestCatalogueDrift:
    @pytest.mark.parametrize("case", CATALOGUE_DRIFT_CASES)
    def test_matches_expected(self, case: CatalogueDriftCase) -> None:
        drift = demo.catalogue_drift(catalogue=case["catalogue"], source=case["source"])

        assert drift == case["expected"]


class TestCreateBody:
    def test_drops_state_and_keeps_the_rest_without_touching_the_file(self) -> None:
        body = demo.create_body(body=VENDOR)

        assert body == {"source": "cisco-asa", "transform": VENDOR["transform"]}
        assert VENDOR["state"] == "dormant"


class TestEnsureSteps:
    @pytest.mark.parametrize("case", ENSURE_STEPS_CASES)
    def test_matches_expected(self, case: EnsureStepsCase) -> None:
        steps = demo.ensure_steps(body=case["body"], held=case["held"])

        assert steps == case["expected"]


class TestFetcherWarnings:
    @pytest.mark.parametrize("case", FETCHER_WARNINGS_CASES)
    def test_matches_expected(self, case: FetcherWarningsCase) -> None:
        warnings = demo.fetcher_warnings(
            counts=case["counts"], fetchers=case["fetchers"]
        )

        assert len(warnings) == len(case["expected"])
        assert all(warning.startswith("WARNING ") for warning in warnings)
        assert all(
            fragment in warning
            for fragment, warning in zip(case["expected"], warnings, strict=True)
        )


class TestFixturePackage:
    @pytest.mark.parametrize("case", FIXTURE_PACKAGE_CASES)
    def test_matches_expected(self, case: FixturePackageCase) -> None:
        package = demo.fixture_package(
            source={"source": "x", "transform": {"variant": case["variant"]}}
        )

        assert package == case["expected"]

    @pytest.mark.parametrize("case", FIXTURE_PACKAGE_REFUSAL_CASES)
    def test_refuses_a_source_whose_variant_names_no_package(
        self, case: FixturePackageRefusalCase
    ) -> None:
        with pytest.raises(demo.DemoError, match=re.escape(pattern=case["message"])):
            demo.fixture_package(source=case["source"])


def _docker_on_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    ps: tuple[int, str, str],
    rm: tuple[int, str, str] = (0, "", ""),
) -> Path:
    """Put a docker on PATH that answers `ps` and `rm` as given, and return the file listing the commands it got."""
    said = tmp_path / "docker.args"
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    script = ["#!/bin/sh", f"echo \"$@\" >> '{said}'"]
    for verb, (code, out, err) in (("ps", ps), ("rm", rm)):
        (tmp_path / f"{verb}.out").write_text(out, encoding="utf-8")
        (tmp_path / f"{verb}.err").write_text(err, encoding="utf-8")
        script.append(
            f"if [ \"$1\" = {verb} ]; then cat '{tmp_path / verb}.out'; "
            f"cat '{tmp_path / verb}.err' >&2; exit {code}; fi"
        )
    docker.write_text("\n".join([*script, ""]), encoding="utf-8")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{docker.parent}{os.pathsep}{os.environ['PATH']}")
    return said


class TestGeneratorCommand:
    def test_streams_the_generator_detached_and_read_only_on_the_stack_network(
        self,
    ) -> None:
        image = "python:3@sha256:" + "b" * 64
        command = demo.generator_command(
            container="make-demo-demo-syslog-stream",
            feed=Path("/src/feed"),
            generator="scripts/replay_syslog.py",
            image=image,
            network="make-demo_default",
            protocol="tcp",
            rate=2.5,
            sources=["cisco-asa", "fortinet"],
        )

        assert command[:4] == ["docker", "run", "--detach", "--init"]
        assert "--rm" not in command
        assert command[command.index("--name") + 1] == "make-demo-demo-syslog-stream"
        label = f"com.docker.compose.project.working_dir={REPO_ROOT}"
        assert command[command.index("--label") + 1] == label
        assert command[command.index("--network") + 1] == "make-demo_default"
        assert command[command.index("--volume") + 1] == "/src/feed:/demo:ro"
        assert command[command.index("python3") - 1] == image
        assert command[command.index("-I") + 1] == "/demo/scripts/replay_syslog.py"
        assert command[command.index("--target") + 1] == "tcp://dfe-receiver:514"
        assert command[command.index("--sources") + 1] == "cisco-asa,fortinet"
        assert command[command.index("--rate") + 1] == "2.5"
        assert command[command.index("--duration") + 1] == str(demo.STREAM_SECONDS)
        assert "--loop" in command

    @pytest.mark.parametrize(
        "owner",
        [
            pytest.param(None, id="name-free"),
            pytest.param("/elsewhere", id="another-checkouts-has-it"),
        ],
    )
    def test_the_pruner_starts_labelled_and_replaces_no_other_checkouts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owner: str | None
    ) -> None:
        listed = "" if owner is None else f"pruner\t{owner}\n"
        said = _docker_on_path(monkeypatch, tmp_path, ps=(0, listed, ""))
        outcome = contextlib.nullcontext()
        if owner is not None:
            outcome = pytest.raises(demo.DemoError, match="'pruner' is there")

        with outcome:
            demo._start_pruner(
                archive=demo._read_manifest(path=demo.MANIFEST_FILE)["archive"],
                container="pruner",
                image="image",
                since={"a": "1.0"},
                storage="volume",
            )

        commands = said.read_text(encoding="utf-8").splitlines()
        assert [line for line in commands if line.startswith("rm ")] == []
        label = f"--label com.docker.compose.project.working_dir={REPO_ROOT}"
        started = [line for line in commands if line.startswith("run ")]
        assert [label in line for line in started] == ([True] if owner is None else [])

    @pytest.mark.parametrize(
        ("ps", "rm", "gone", "warned"),
        [
            pytest.param(
                (1, "", "no daemon"), (0, "", ""), False, "no daemon", id="ps"
            ),
            pytest.param(
                (0, f"stream\t{REPO_ROOT}\n", ""),
                (1, "", "device busy"),
                False,
                "device busy",
                id="rm",
            ),
            pytest.param(
                (0, f"stream\t{REPO_ROOT}\n", ""),
                (1, "", "removal of container stream is already in progress"),
                True,
                "",
                id="already-going",
            ),
        ],
    )
    def test_a_stop_that_docker_fails_is_said(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        ps: tuple[int, str, str],
        rm: tuple[int, str, str],
        gone: bool,
        warned: str,
    ) -> None:
        _docker_on_path(monkeypatch, tmp_path, ps=ps, rm=rm)

        assert demo._stop_stream(container="stream") is gone
        said = "".join(capsys.readouterr())
        assert (warned in said) if warned else ("WARNING" not in said)


class TestGeneratorTag:
    @pytest.mark.parametrize("case", GENERATOR_TAG_CASES)
    def test_matches_expected(self, case: GeneratorTagCase) -> None:
        assert demo.generator_tag(pin=case["pin"]) == case["expected"]


class TestHeldDrift:
    @pytest.mark.parametrize("case", HELD_DRIFT_CASES)
    def test_matches_expected(self, case: HeldDriftCase) -> None:
        drift = demo.held_drift(body=case["body"], held=case["held"])

        assert drift == case["expected"]


class TestPipelineState:
    """A stream that landed nothing prints the transform's and broker's own account before cleanup removes the transform."""

    @pytest.mark.parametrize(
        ("running", "expected"),
        [
            (
                {"demo-syslog": "t1", "kafka-redpanda": "b1"},
                [
                    ["logs", "--tail", "50", "t1"],
                    ["exec", "b1", "rpk", "cluster", "health"],
                    ["exec", "b1", "df", "-h", "/var/lib/redpanda/data"],
                    ["logs", "--tail", "50", "b1"],
                ],
            ),
            (
                {"kafka-redpanda": "b1"},
                [
                    ["exec", "b1", "rpk", "cluster", "health"],
                    ["exec", "b1", "df", "-h", "/var/lib/redpanda/data"],
                    ["logs", "--tail", "50", "b1"],
                ],
            ),
            ({}, []),
        ],
        ids=["all-running", "transform-gone", "nothing-running"],
    )
    def test_reads_each_running_service(
        self,
        monkeypatch: pytest.MonkeyPatch,
        running: dict[str, str],
        expected: list[list[str]],
    ) -> None:
        def container(*, service: str) -> str:
            return running.get(service, "")

        def docker(*, args: list[str], **_: object) -> demo.subprocess.CompletedProcess:
            calls.append(args)
            return demo.subprocess.CompletedProcess(
                args=args, returncode=0, stderr="", stdout=f"out {args[0]}"
            )

        calls = []
        monkeypatch.setattr(demo, "_container", container)
        monkeypatch.setattr(demo, "_docker", docker)

        state = demo._pipeline_state(instance="demo-syslog")

        assert calls == expected
        assert state.count("--- ") == 4
        for service in ("demo-syslog", "kafka-redpanda"):
            assert (f"no {service} container" in state) == (service not in running)


class TestListeningProtocols:
    @pytest.mark.parametrize("case", LISTENING_PROTOCOLS_CASES)
    def test_matches_expected(self, case: ListeningProtocolsCase) -> None:
        protocols = demo.listening_protocols(
            port=514, proc_net="\n".join(case["lines"])
        )

        assert protocols == case["expected"]


class TestLoadDemo:
    def test_sorts_each_source_into_its_role_and_pairs_each_vendor_with_its_events(
        self, tmp_path: Path
    ) -> None:
        _write_demo(
            events=EVENTS,
            root=tmp_path,
            sources={
                "cisco-asa.yaml": VENDOR,
                "intake.yaml": INTAKE,
                "registry.yaml": FETCHER,
            },
        )

        loaded = demo.load_demo(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert loaded.intake == INTAKE
        assert loaded.vendors == [VENDOR]
        assert loaded.fetchers == [FETCHER]
        assert loaded.events == {"cisco-asa": tmp_path / "events" / "cisco-asa"}

    @pytest.mark.parametrize(
        "events", [{}, {"registry": ["demo.log"]}], ids=["live", "replayed"]
    )
    def test_a_pack_of_fetchers_alone_needs_no_intake(
        self, tmp_path: Path, events: dict[str, list[str]]
    ) -> None:
        _write_demo(events=events, root=tmp_path, sources={"registry.yaml": FETCHER})

        loaded = demo.load_demo(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert loaded == demo.Demo(
            beats=[],
            events={},
            fetchers=[FETCHER],
            intake=None,
            json=[],
            replay=[FETCHER] if events else [],
            vendors=[],
        )
        demo.check_manifest(
            demo=loaded,
            manifest={
                "archive": {"sources": []},
                "console": {"dashboards": [], "searches": []},
                "sources": ["registry"],
            },
            root=tmp_path,
        )

    def test_accepts_candidates_in_any_order(self, tmp_path: Path) -> None:
        fortinet = {"source": "fortinet", "transform": {"variant": FORTINET_VARIANT}}
        intake = {
            **INTAKE,
            "transform": {
                "detect": {"candidates": [FORTINET_VARIANT, ASA_VARIANT]},
                "mode": "agentless",
            },
        }
        _write_demo(
            events={**EVENTS, "fortinet": ["demo.log"]},
            root=tmp_path,
            sources={
                "cisco-asa.yaml": VENDOR,
                "fortinet.yaml": fortinet,
                "intake.yaml": intake,
            },
        )

        loaded = demo.load_demo(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert loaded.vendors == [VENDOR, fortinet]

    def test_a_pack_of_json_and_fetcher_sources_needs_no_intake(
        self, tmp_path: Path
    ) -> None:
        _write_demo(
            events={},
            root=tmp_path,
            sources={"kpis.yaml": JSON_SOURCE, "registry.yaml": FETCHER},
        )
        (tmp_path / "events" / "kpis").mkdir(parents=True)
        (tmp_path / "events" / "kpis" / "demo.log").write_text(
            data=JSON_LINE, encoding="utf-8"
        )
        (tmp_path / "events" / demo.REPLAY_TOOL).write_text(data="", encoding="utf-8")

        loaded = demo.load_demo(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert loaded == demo.Demo(
            beats=[],
            events={"kpis": tmp_path / "events" / "kpis"},
            fetchers=[FETCHER],
            intake=None,
            json=[JSON_SOURCE],
            replay=[],
            vendors=[],
        )
        demo.check_manifest(
            demo=loaded,
            manifest={
                "archive": {"sources": []},
                "console": {"dashboards": [], "searches": []},
                "sources": ["kpis", "registry"],
            },
            root=tmp_path,
        )

    @pytest.mark.parametrize(
        ("line", "tool", "message"),
        [
            ('{"demo": {"kind": "other"}}\n', True, "carries 'other'"),
            ('{"kind": "kpis"}\n', True, "carries None"),
            ("%ASA-6-302013: x\n", True, "carries None"),
            (JSON_LINE, False, "need"),
        ],
        ids=["other-value", "field-missing", "not-json", "no-replay-tool"],
    )
    def test_refuses_a_json_source_the_receiver_would_not_route_its_events_to(
        self, tmp_path: Path, line: str, tool: bool, message: str
    ) -> None:
        _write_demo(events={}, root=tmp_path, sources={"kpis.yaml": JSON_SOURCE})
        (tmp_path / "events" / "kpis").mkdir(parents=True)
        (tmp_path / "events" / "kpis" / "demo.log").write_text(
            data=line, encoding="utf-8"
        )
        if tool:
            (tmp_path / "events" / demo.REPLAY_TOOL).write_text(
                data="", encoding="utf-8"
            )

        with pytest.raises(demo.DemoError, match=message):
            demo.load_demo(events=tmp_path / "events", sources=tmp_path / "sources")

    def test_a_source_matched_on_the_beats_dataset_is_replayed_not_detected(
        self, tmp_path: Path
    ) -> None:
        _write_demo(
            events=EVENTS,
            root=tmp_path,
            sources={
                "cisco-asa.yaml": VENDOR,
                "intake.yaml": INTAKE,
                "okta.yaml": BEATS,
            },
        )
        _write_beats(root=tmp_path)

        loaded = demo.load_demo(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert loaded.beats == [BEATS]
        assert loaded.vendors == [VENDOR]
        assert loaded.events["okta"] == tmp_path / "events" / "okta"

    @pytest.mark.parametrize(
        ("body", "line", "tool", "message"),
        [
            pytest.param(
                BEATS,
                '{"data_stream": {"dataset": "o365.audit"}}\n',
                True,
                "carry 'o365.audit'",
                id="other-dataset",
            ),
            pytest.param(BEATS, "%ASA-6-302013: x\n", True, "carry None", id="syslog"),
            pytest.param(
                {"source": "okta", "transform": {"variant": "filebeat.okta.default"}},
                BEATS_LINE,
                True,
                "Match the source on data_stream.dataset",
                id="vendor-with-beats-events",
            ),
            pytest.param(
                {**BEATS, "transform": {"engine": "vrl"}},
                BEATS_LINE,
                True,
                "transform engine 'vrl'",
                id="other-engine",
            ),
            pytest.param(BEATS, BEATS_LINE, False, "to replay them", id="no-tool"),
        ],
    )
    def test_refuses_a_beats_source_the_receiver_would_not_route_its_events_to(
        self, tmp_path: Path, body: dict, line: str, tool: bool, message: str
    ) -> None:
        intake = INTAKE
        if body.get("match") is None:
            intake = {
                **INTAKE,
                "transform": {
                    "detect": {"candidates": [ASA_VARIANT, "filebeat.okta.default"]},
                    "mode": "agentless",
                },
            }
        _write_demo(
            events=EVENTS,
            root=tmp_path,
            sources={
                "cisco-asa.yaml": VENDOR,
                "intake.yaml": intake,
                "okta.yaml": body,
            },
        )
        _write_beats(line=line, root=tmp_path, tool=tool)

        with pytest.raises(demo.DemoError, match=re.escape(pattern=message)):
            demo.load_demo(events=tmp_path / "events", sources=tmp_path / "sources")

    @pytest.mark.parametrize(
        ("lines", "expected"),
        [
            (["\n", BEATS_LINE], "okta.system"),
            (["%ASA-6-302013: x\n"], None),
            (['{"message": "x"}\n'], None),
            (['{"data_stream": {"dataset": ""}}\n'], None),
            (["[1]\n"], None),
            ([], None),
        ],
        ids=["beats", "syslog", "no-stream", "blank-dataset", "not-an-object", "empty"],
    )
    def test_beats_dataset_reads_the_first_event(
        self, tmp_path: Path, lines: list[str], expected: str | None
    ) -> None:
        if lines:
            (tmp_path / "demo.log").write_text(data="".join(lines), encoding="utf-8")

        assert demo.beats_dataset(events=tmp_path) == expected

    def test_a_fetcher_mapping_outranks_agentless_mode(self, tmp_path: Path) -> None:
        polled = {**FETCHER, "transform": {"mode": "agentless"}}
        _write_demo(
            events=EVENTS,
            root=tmp_path,
            sources={
                "cisco-asa.yaml": VENDOR,
                "intake.yaml": INTAKE,
                "registry.yaml": polled,
            },
        )

        loaded = demo.load_demo(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert loaded.fetchers == [polled]
        assert loaded.intake == INTAKE

    def test_the_committed_intake_detects_agentless_and_passes_unmatched_lines_through(
        self,
    ) -> None:
        intake = _committed().intake

        assert intake["source"] == "demo-syslog"
        assert intake["match"] == {
            "field": "_source",
            "operator": "equals",
            "value": "syslog",
        }
        assert intake["transform"]["engine"] == "elastic"
        assert intake["transform"]["mode"] == "agentless"
        assert intake["transform"]["detect"]["unmatched"] == "passthrough"

    def test_the_committed_vendors_are_dormant_receiver_tables_of_their_own(
        self,
    ) -> None:
        vendors = _committed().vendors

        assert [body["source"] for body in vendors] == ["cisco-asa", "fortinet"]
        assert all(body["state"] == "dormant" for body in vendors)
        assert all(
            body["match"]
            == {"field": "_source", "operator": "equals", "value": body["source"]}
            for body in vendors
        )
        assert [demo.fixture_package(source=body) for body in vendors] == [
            "cisco_asa",
            "fortinet",
        ]

    def test_the_committed_fetchers_land_in_their_own_tables_inside_their_rate_limits(
        self,
    ) -> None:
        loaded = _committed()
        fetchers = {body["source"]: body["fetcher"] for body in loaded.fetchers}
        releases = fetchers["component-releases"]["config"]

        assert sorted(fetchers) == ["component-releases", "feodo-c2"]
        assert all(fetcher["topic"] == "own" for fetcher in fetchers.values())
        # Unauthenticated GitHub allows 60 requests an hour per IP and each poll spends one per repo
        assert releases["interval_secs"] >= 60 * len(releases["vars"]["repos"])
        for name in [loaded.intake["source"], *loaded.events, *fetchers]:
            assert SOURCE_NAME.fullmatch(string=name), name

    def test_the_feodo_fetcher_polls_the_blocklist_no_faster_than_the_tracker_asks(
        self,
    ) -> None:
        feodo = {b["source"]: b for b in _committed().fetchers}["feodo-c2"]
        config = feodo["fetcher"]["config"]
        profile = config["profile"]
        units = {endpoint["unit"]: endpoint for endpoint in profile["endpoints"]}

        # The tracker rebuilds its list every five minutes
        assert config["interval_secs"] >= 300
        assert profile["shape"] == "dump"
        # make demo has no demo-replay service, so no replay unit
        assert sorted(units) == ["blocklist"]
        assert units["blocklist"]["path"] == "/downloads/ipblocklist.json"
        # The fetcher refuses a request timeout on a streaming decoder
        assert "timeout_secs" not in units["blocklist"]
        assert feodo["schema"]["meta_schema"] == "meta/abusech/feodo_c2"
        agent = profile["headers"]["User-Agent"]
        assert agent.startswith("DFE-demo")
        assert "https://github.com/hyperi-io/dfe-docker" in agent

    def test_the_committed_sources_keep_their_keys_alphabetical(self) -> None:
        unsorted = []
        for path in sorted(demo.SOURCES_DIR.glob(pattern="*.yaml")):
            body = yaml.safe_load(stream=path.read_text(encoding="utf-8"))
            unsorted += _unsorted(node=body, path=path.name)

        assert unsorted == []

    @pytest.mark.parametrize("case", LOAD_DEMO_REFUSAL_CASES)
    def test_refuses_a_demo_it_cannot_run(
        self, tmp_path: Path, case: LoadDemoRefusalCase
    ) -> None:
        _write_demo(events=case["events"], root=tmp_path, sources=case["sources"])

        with pytest.raises(demo.DemoError, match=re.escape(pattern=case["message"])):
            demo.load_demo(events=tmp_path / "events", sources=tmp_path / "sources")


class TestRefusal:
    def test_a_profile_that_runs_the_transform_has_no_reason(self) -> None:
        reason = demo.refusal(per_source_apps=["dfe-transform-elastic"], renders=True)

        assert reason == ""

    @pytest.mark.parametrize("case", REFUSAL_REASON_CASES)
    def test_names_why_a_profile_cannot_run_it(self, case: RefusalReasonCase) -> None:
        reason = demo.refusal(
            per_source_apps=case["per_source_apps"], renders=case["renders"]
        )

        assert case["message"] in reason


class TestRunnable:
    @pytest.mark.parametrize("case", RUNNABLE_CASES)
    def test_matches_expected(self, case: RunnableCase) -> None:
        services = demo.runnable(declared=case["declared"], hinted=case["hinted"])

        assert services == case["expected"]


class TestApplyFailureFiles:
    @pytest.mark.parametrize("case", APPLY_FAILURE_FILES_CASES)
    def test_keeps_the_index_and_profile_only_when_make_apply_fails(
        self,
        case: ApplyFailureFilesCase,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        contents = {
            APPLY_INDEX_FILE: "dfe-transform-elastic-demo-syslog\n",
            APPLY_PROFILE_FILE: "export DFE_SERVICES := dfe-transform-elastic-demo-syslog\n",
        }
        env_dir = tmp_path / "env"
        env_dir.mkdir()
        (env_dir / APPLY_INDEX_FILE).write_text(
            contents[APPLY_INDEX_FILE], encoding="utf-8"
        )
        profile = tmp_path / ".tmp" / APPLY_PROFILE_FILE
        profile.parent.mkdir()
        if case["profile_present"]:
            profile.write_text(contents[APPLY_PROFILE_FILE], encoding="utf-8")
        monkeypatch.setattr(demo, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(demo, "ENV_DIR", env_dir)
        monkeypatch.setattr(demo, "PROFILE_MK", profile)

        def run(args: list[str], **kwargs: object):
            if args[0] != "docker":
                return demo.subprocess.CompletedProcess(args, case["returncode"])
            stdout = "abc123\n" if args[1] == "ps" else f"{args[1]} output\n"
            return demo.subprocess.CompletedProcess(args, 0, stdout, "")

        monkeypatch.setattr(demo.subprocess, "run", run)

        raised = False
        try:
            demo._apply(
                dev=False, environ={}, services=["dfe-transform-elastic-demo-syslog"]
            )
        except demo.DemoError:
            raised = True
        kept_dirs = sorted((tmp_path / ".tmp").glob("demo-failure-*"))
        kept = {
            path.name: path.read_text(encoding="utf-8")
            for directory in kept_dirs
            for path in directory.iterdir()
        }
        printed = capsys.readouterr().err

        assert raised == case["raised"]
        engine = {"engine.log": "logs output\n", "deploy-repo.log": "exec output\n"}
        expected = {name: contents[name] for name in case["kept"]}
        assert kept == expected | (engine if case["raised"] else {})
        assert all(directory.name in printed for directory in kept_dirs)
        assert all(text in printed for text in case["printed"])
        assert ("kept" in printed) == bool(case["kept"])

    def test_a_second_failure_in_the_same_instant_keeps_its_own_copy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        class FrozenClock(demo.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 24, 1, 2, 3, 456789, tzinfo=tz)

        env_dir = tmp_path / "env"
        env_dir.mkdir()
        (env_dir / APPLY_INDEX_FILE).write_text("first\n", encoding="utf-8")
        profile = tmp_path / ".tmp" / APPLY_PROFILE_FILE
        profile.parent.mkdir()
        profile.write_text("profile\n", encoding="utf-8")
        monkeypatch.setattr(demo, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(demo, "ENV_DIR", env_dir)
        monkeypatch.setattr(demo, "PROFILE_MK", profile)
        monkeypatch.setattr(demo, "datetime", FrozenClock)
        monkeypatch.setattr(demo, "_container", lambda *, service: "")

        demo._keep_failure_files()
        (env_dir / APPLY_INDEX_FILE).write_text("second\n", encoding="utf-8")
        demo._keep_failure_files()

        copies = {
            directory.name: (directory / APPLY_INDEX_FILE).read_text(encoding="utf-8")
            for directory in (tmp_path / ".tmp").glob("demo-failure-*")
        }
        assert copies == {
            "demo-failure-20261124T010203456789Z": "first\n",
            "demo-failure-20261124T010203456789Z-2": "second\n",
        }

    @pytest.mark.parametrize(
        ("container", "fault", "kept", "printed"),
        [
            pytest.param(
                "abc123",
                None,
                {"engine.log", "deploy-repo.log"},
                "",
                id="engine-running",
            ),
            pytest.param("", None, set(), "no engine container", id="no-engine"),
            pytest.param(
                "abc123",
                demo.subprocess.TimeoutExpired(cmd="docker logs", timeout=30),
                set(),
                "WARNING could not keep the engine's log",
                id="docker-hangs",
            ),
        ],
    )
    def test_keeps_the_engines_log_and_history(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        container: str,
        fault: Exception | None,
        kept: set[str],
        printed: str,
    ) -> None:
        ran = []

        def docker(*, args: list[str]) -> demo.subprocess.CompletedProcess:
            if fault is not None:
                raise fault
            ran.append(args)
            return demo.subprocess.CompletedProcess(
                args=args, returncode=0, stderr="", stdout=f"{args[0]} output\n"
            )

        monkeypatch.setattr(demo, "_container", lambda *, service: container)
        monkeypatch.setattr(demo, "_docker", docker)

        demo._keep_engine_evidence(kept=tmp_path)

        history = ["exec", "abc123", "python", "-c", demo.DEPLOY_HISTORY]
        assert ([*history, demo.DEPLOY_REPO] in ran) is bool(kept)
        assert {path.name for path in tmp_path.iterdir()} == kept
        assert printed in capsys.readouterr().err
        if kept:
            assert {path.stat().st_mode & 0o777 for path in tmp_path.iterdir()} == {
                0o600
            }
            assert (tmp_path / "engine.log").read_text() == "logs output\n"
            assert (tmp_path / "deploy-repo.log").read_text() == "exec output\n"


class TestDeployRepo:
    """The scripts the demo runs in the engine container, here over a real repo."""

    @staticmethod
    def _repo(*, path: Path, subjects: list[str]) -> list[str]:
        """A repo holding one commit per subject, and their ids oldest first."""
        from dulwich import porcelain

        porcelain.init(str(path)).close()
        author = b"engine <engine@example.invalid>"
        return [
            porcelain.commit(
                str(path), author=author, committer=author, message=subject.encode()
            ).decode()
            for subject in subjects
        ]

    @staticmethod
    def _script(*, repo: Path, script: str) -> str:
        return subprocess.run(
            [sys.executable, "-c", script, str(repo)],
            capture_output=True,
            check=True,
            encoding="utf-8",
        ).stdout

    def test_history_lists_commits_newest_first(self, tmp_path: Path) -> None:
        ids = self._repo(path=tmp_path, subjects=["create source", "delete source"])

        lines = self._script(repo=tmp_path, script=demo.DEPLOY_HISTORY).splitlines()

        assert [line.split(" ", 2)[1:] for line in lines] == [
            [ids[1][:12], "delete source"],
            [ids[0][:12], "create source"],
        ]

    @pytest.mark.parametrize(
        "subjects",
        [
            pytest.param([], id="no-commit"),
            pytest.param(["first"], id="one"),
            pytest.param(["first", "second", "third"], id="several"),
        ],
    )
    def test_the_store_id_is_the_first_commit(
        self, tmp_path: Path, subjects: list[str]
    ) -> None:
        ids = self._repo(path=tmp_path, subjects=subjects)

        printed = self._script(repo=tmp_path, script=demo.STORE_ID)

        assert printed.strip() == (ids[0] if ids else "")

    @pytest.mark.parametrize(
        ("container", "path", "read"),
        [
            pytest.param("abc123", "repo", True, id="read"),
            pytest.param("", "repo", False, id="no-engine"),
            pytest.param("abc123", "gone", False, id="no-repo"),
        ],
    )
    def test_the_store_id_is_read_in_the_engine_container(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        container: str,
        path: str,
        read: bool,
    ) -> None:
        (tmp_path / "repo").mkdir()
        ids = self._repo(path=tmp_path / "repo", subjects=["first"])

        def docker(*, args: list[str]) -> subprocess.CompletedProcess:
            assert args[:4] == ["exec", "abc123", "python", "-c"]
            assert args[5:] == [demo.DEPLOY_REPO]
            return subprocess.run(
                [sys.executable, "-c", args[4], str(tmp_path / path)],
                capture_output=True,
                check=False,
                encoding="utf-8",
            )

        monkeypatch.setattr(demo, "_container", lambda *, service: container)
        monkeypatch.setattr(demo, "_docker", docker)

        assert demo._store_id() == (ids[0] if read else None)


class TestResolveGenerator:
    GENERATOR = "scripts/replay_syslog.py"

    @pytest.fixture
    def baked(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
        """The image's copy at v1.2.3, with a remote no fetch can reach."""
        checkout = tmp_path / "baked" / f"{demo.TRANSFORM_REPO}-v1.2.3"
        script = checkout / self.GENERATOR
        script.parent.mkdir(parents=True)
        script.write_text(data="print()\n", encoding="utf-8")
        for part in demo.GENERATOR_INPUTS:
            (checkout / part).mkdir(parents=True)
        monkeypatch.setattr(demo, "BAKED_ROOT", checkout.parent)
        monkeypatch.setattr(demo, "FETCH_ROOT", tmp_path / "fetched")
        monkeypatch.setenv(demo.SRC_REMOTE_KEY, str(tmp_path / "no-remote"))
        return checkout

    def test_the_images_copy_at_the_pinned_tag_needs_no_fetch(
        self, monkeypatch: pytest.MonkeyPatch, baked: Path
    ) -> None:
        monkeypatch.setenv(demo.TRANSFORM_VERSION_KEY, "v1.2.3@sha256:" + "a" * 64)

        assert demo._resolve_generator(dev=False, generator=self.GENERATOR) == baked

    @pytest.mark.usefixtures("baked")
    def test_another_tag_is_fetched(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(demo.TRANSFORM_VERSION_KEY, "v9.9.9@sha256:" + "a" * 64)

        with pytest.raises(demo.DemoError, match="no-remote"):
            demo._resolve_generator(dev=False, generator=self.GENERATOR)
        assert (tmp_path / "fetched").is_dir()

    @pytest.mark.parametrize("part", demo.GENERATOR_INPUTS)
    def test_a_copy_lacking_an_input_is_fetched_again(
        self, monkeypatch: pytest.MonkeyPatch, baked: Path, part: str
    ) -> None:
        (baked / part).rmdir()
        monkeypatch.setenv(demo.TRANSFORM_VERSION_KEY, "v1.2.3@sha256:" + "a" * 64)

        with pytest.raises(demo.DemoError, match="no-remote"):
            demo._resolve_generator(dev=False, generator=self.GENERATOR)

    @pytest.mark.parametrize("part", demo.GENERATOR_INPUTS)
    def test_a_checkout_of_your_own_lacking_an_input_is_refused_naming_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        baked: Path,
        tmp_path: Path,
        part: str,
    ) -> None:
        source = tmp_path / "src" / demo.TRANSFORM_REPO
        source.parent.mkdir()
        baked.rename(source)
        (source / part).rmdir()
        monkeypatch.setenv("DFE_SRC_ROOT", str(source.parent))

        with pytest.raises(demo.DemoError, match=f"has no {part}:"):
            demo._resolve_generator(dev=True, generator=self.GENERATOR)

    def _upstream(
        self,
        *,
        annotated: bool = False,
        monkeypatch: pytest.MonkeyPatch,
        moved: bool = False,
        recorded: bool = True,
        tmp_path: Path,
    ) -> Path:
        """A remote tagged v1.2.3 and a stand-in oras answering with its commit. Return the oras."""
        upstream = tmp_path / "remote" / f"{demo.TRANSFORM_REPO}.git"
        inputs = [f"{part}/kept" for part in demo.GENERATOR_INPUTS]
        for path in (self.GENERATOR, *inputs):
            (upstream / path).parent.mkdir(exist_ok=True, parents=True)
            (upstream / path).write_text(data="kept\n", encoding="utf-8")
        git = ["git", "-C", str(upstream), "-c", "user.name=t", "-c", "user.email=t@t"]
        git += ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
        tag = [*git, "tag", "--force", "v1.2.3"]
        if annotated:
            tag += ["--annotate", "--message", "release"]
        commit = [*git, "commit", "--quiet", "--allow-empty", "--message", "x"]
        subprocess.run(["git", "init", "--quiet", str(upstream)], check=True)
        subprocess.run([*git, "add", "--all"], check=True)
        subprocess.run(commit, check=True)
        subprocess.run(tag, check=True)
        built = subprocess.run(
            [*git, "rev-parse", "HEAD"], capture_output=True, check=True, text=True
        ).stdout.strip()
        if moved:
            subprocess.run(commit, check=True)
            subprocess.run(tag, check=True)
        revision = {"org.opencontainers.image.revision": built} if recorded else {}
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"annotations": revision}), encoding="utf-8")
        # The registry's answer, so a fetch needs no network
        oras = tmp_path / "bin" / "oras"
        oras.parent.mkdir()
        oras.write_text(f"#!/bin/sh\ncat '{manifest}'\n", encoding="utf-8")
        oras.chmod(0o755)
        monkeypatch.setenv("PATH", f"{oras.parent}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv(demo.SRC_REMOTE_KEY, (tmp_path / "remote").as_uri())
        monkeypatch.setattr(demo, "BAKED_ROOT", tmp_path / "baked")
        monkeypatch.setattr(demo, "FETCH_ROOT", tmp_path / "fetched")
        return oras

    @pytest.mark.parametrize(
        ("annotated", "moved", "recorded", "digest", "refusal"),
        [
            pytest.param(False, False, True, True, None, id="the-built-commit"),
            pytest.param(True, False, True, True, None, id="an-annotated-tag"),
            pytest.param(False, True, True, True, "was built from", id="a-moved-tag"),
            pytest.param(False, False, False, True, "records no", id="no-commit"),
            pytest.param(False, False, True, False, "no digest", id="no-digest"),
        ],
    )
    def test_a_fetch_must_be_the_commit_the_pinned_image_was_built_from(
        self,
        annotated: bool,
        moved: bool,
        recorded: bool,
        digest: bool,
        refusal: str | None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        self._upstream(
            annotated=annotated,
            monkeypatch=monkeypatch,
            moved=moved,
            recorded=recorded,
            tmp_path=tmp_path,
        )
        pin = "v1.2.3@sha256:" + "a" * 64 if digest else "v1.2.3"
        monkeypatch.setenv(demo.TRANSFORM_VERSION_KEY, pin)
        fetched = tmp_path / "fetched" / f"{demo.TRANSFORM_REPO}-v1.2.3"

        if refusal:
            with pytest.raises(demo.DemoError, match=refusal):
                demo._resolve_generator(dev=False, generator=self.GENERATOR)
            assert not (fetched.exists())
            return
        assert demo._resolve_generator(dev=False, generator=self.GENERATOR) == fetched

    @pytest.mark.parametrize(
        ("change", "refusal"),
        [
            pytest.param("nothing", None, id="untouched"),
            pytest.param("commit", "cannot read", id="at-another-commit"),
            pytest.param("pin", "cannot read", id="under-another-pin"),
            pytest.param("record", "cannot read", id="never-checked"),
            pytest.param("edit", "differs from", id="an-edited-script"),
            pytest.param("add", "differs from", id="an-added-file"),
        ],
    )
    def test_a_reused_checkout_asks_the_registry_only_when_unrecorded(
        self,
        change: str,
        refusal: str | None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        oras = self._upstream(monkeypatch=monkeypatch, tmp_path=tmp_path)
        monkeypatch.setenv(demo.TRANSFORM_VERSION_KEY, "v1.2.3@sha256:" + "a" * 64)
        fetched = demo._resolve_generator(dev=False, generator=self.GENERATOR)
        oras.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        if change == "commit":
            git = ["git", "-C", str(fetched), "-c", "user.name=t"]
            git += ["-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            git += ["commit", "--quiet", "--allow-empty", "--message", "x"]
            subprocess.run(git, check=True)
        elif change == "pin":
            monkeypatch.setenv(demo.TRANSFORM_VERSION_KEY, "v1.2.3@sha256:" + "b" * 64)
        elif change == "record":
            (fetched / demo.SOURCE_CHECKED).unlink()
        elif change == "edit":
            (fetched / self.GENERATOR).write_text("edited\n", encoding="utf-8")
        elif change == "add":
            (fetched / self.GENERATOR).with_name("json.py").write_text("")

        if refusal:
            with pytest.raises(demo.DemoError, match=refusal):
                demo._resolve_generator(dev=False, generator=self.GENERATOR)
            # A checkout at another commit goes, and one holding edits is kept
            assert fetched.exists() == (change in ("edit", "add"))
            return
        assert demo._resolve_generator(dev=False, generator=self.GENERATOR) == fetched

    @pytest.mark.usefixtures("baked")
    def test_a_bake_with_no_pin_is_refused(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(demo.TRANSFORM_VERSION_KEY, raising=False)

        assert demo_seed.main(argv=["bake", "--generator", self.GENERATOR]) == 1
        assert "names no version to bake" in capsys.readouterr().err


class TestStageFeed:
    def test_an_events_directory_replaces_its_package_fixtures_and_leaves_the_rest(
        self, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        fixtures = checkout / demo.FIXTURES
        for path, text in {
            "scripts/replay_syslog.py": "print()\n",
            "src/detect/labels.rs": "// labels\n",
            f"{demo.FIXTURES}/cisco_asa/upstream.log": "upstream asa\n",
            f"{demo.FIXTURES}/fortinet/fortigate.log": "upstream fortigate\n",
        }.items():
            (checkout / path).parent.mkdir(exist_ok=True, parents=True)
            (checkout / path).write_text(data=text, encoding="utf-8")
        events = tmp_path / "events" / "cisco-asa"
        events.mkdir(parents=True)
        (events / "demo.log").write_text(data="%ASA-6-302013: x\n", encoding="utf-8")
        feed = tmp_path / "feed"
        (feed / "stale").mkdir(parents=True)

        staged = demo.stage_feed(
            checkout=checkout,
            events={"cisco_asa": events},
            feed=feed,
            generator="scripts/replay_syslog.py",
        )

        asa = sorted(
            path.name for path in (staged / demo.FIXTURES / "cisco_asa").iterdir()
        )
        assert asa == ["demo.log"]
        assert (staged / demo.FIXTURES / "fortinet" / "fortigate.log").is_file()
        assert (staged / "scripts" / "replay_syslog.py").is_file()
        assert (staged / "src" / "detect" / "labels.rs").is_file()
        assert not ((staged / "stale").exists())
        assert (fixtures / "cisco_asa" / "upstream.log").is_file()

    def test_refuses_events_for_a_package_the_checkout_ships_no_fixtures_for(
        self, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        for path in ("scripts/replay_syslog.py", f"{demo.FIXTURES}/cisco_asa/x.log"):
            (checkout / path).parent.mkdir(exist_ok=True, parents=True)
            (checkout / path).write_text(data="x\n", encoding="utf-8")
        (checkout / "src" / "detect").mkdir(parents=True)
        events = tmp_path / "events" / "fortinet"
        events.mkdir(parents=True)
        (events / "demo.log").write_text(data="date=x\n", encoding="utf-8")

        with pytest.raises(demo.DemoError, match="ships no"):
            demo.stage_feed(
                checkout=checkout,
                events={"fortinet": events},
                feed=tmp_path / "feed",
                generator="scripts/replay_syslog.py",
            )


class TestArchivable:
    @pytest.mark.parametrize(
        ("archiver_runs", "kept", "dropped"),
        [
            pytest.param(True, True, [], id="kafka_profile_archives"),
            pytest.param(False, False, ["archiving"], id="grpc_profile_drops_it"),
        ],
    )
    def test_keeps_archive_only_where_an_archiver_runs(
        self, archiver_runs: bool, kept: bool, dropped: list[str]
    ) -> None:
        archiving = {**VENDOR, "source": "archiving", "archive": True}

        bodies, names = demo.archivable(
            archiver_runs=archiver_runs, bodies=[VENDOR, archiving]
        )

        assert [body.get("archive", False) for body in bodies] == [False, kept]
        assert names == dropped
        assert archiving["archive"] is True

    def test_the_committed_demo_archives_the_raw_intake(self) -> None:
        loaded = demo.load_demo(events=demo.EVENTS_DIR, sources=demo.SOURCES_DIR)
        bodies = [*loaded.vendors, loaded.intake, *loaded.fetchers]

        assert [b["source"] for b in bodies if b.get("archive")] == ["demo-syslog"]


class TestReceiverInstances:
    @pytest.mark.parametrize(
        ("page", "names"),
        [
            pytest.param(
                {
                    "items": [
                        {"service": "dfe-loader", "instances": ["default"]},
                        {"service": "dfe-receiver", "instances": ["default", "edge"]},
                    ],
                    "next_page_token": "",
                },
                ["default", "edge"],
                id="page",
            ),
            pytest.param(
                {"items": [{"service": "dfe-loader", "instances": ["default"]}]},
                [],
                id="no-receiver",
            ),
            pytest.param(
                {"items": [{"service": "dfe-receiver", "instances": None}]},
                [],
                id="no-instances",
            ),
            pytest.param(
                [{"service": "dfe-receiver", "instances": ["default"]}],
                [],
                id="bare-list",
            ),
            pytest.param({"type": "about:blank", "status": 401}, [], id="problem"),
            pytest.param("", [], id="no-body"),
        ],
    )
    def test_reads_the_receiver_from_the_apps_page(
        self, page: object, names: list[str]
    ) -> None:
        assert demo.receiver_instances(page=page) == names


class TestThisRunsRows:
    @pytest.mark.parametrize(
        ("rows", "counted"),
        [
            pytest.param([1, 4_999], 0, id="only-an-earlier-run"),
            pytest.param([1, 5_000, 6_000], 2, id="this-run"),
            pytest.param(None, None, id="unreadable"),
        ],
    )
    def test_earlier_rows_are_not_counted(
        self,
        clickhouse: ClickHouse,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[int] | None,
        counted: int | None,
    ) -> None:
        if rows is not None:
            clickhouse.tables["a"] = [(loaded, "") for loaded in rows]
        monkeypatch.setattr(demo, "LAND_TIMEOUT_SECONDS", 0)

        gained = demo._await_rows(
            container="c", since=demo._clock(), tables=["a"], vendors=["a"]
        )

        assert gained == {"a": counted}

    def test_a_clickhouse_with_no_time_stops_the_demo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CLICKHOUSE_URL", "http://127.0.0.1:1")

        with pytest.raises(demo.DemoError, match="did not answer with its time"):
            demo._clock()

    @pytest.mark.parametrize(("age", "counted"), [(3600, 0), (0, 1)])
    def test_an_archive_file_from_an_earlier_run_is_not_counted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        age: int,
        counted: int,
    ) -> None:
        held = tmp_path / "a_land" / "default" / "1.jsonl"
        held.parent.mkdir(parents=True)
        held.write_text("{}", encoding="utf-8")
        started = time.time()
        os.utime(held, (started - age, started - age))
        tool = REPO_ROOT / "resources" / "demo" / "archive.py"

        def run_here(*, args: list[str], **_: object) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-I", str(tool), *args, "--root", str(tmp_path)],
                capture_output=True,
                check=False,
                text=True,
            )

        monkeypatch.setattr(demo, "_archive_storage", lambda: "volume")
        monkeypatch.setattr(demo, "_archive_tool", run_here)
        monkeypatch.setattr(demo, "ARCHIVE_TIMEOUT_SECONDS", 0)

        since = int((started - 60) * 1000)
        assert demo._await_archive(image="i", since=since, sources=["a"]) == counted


class TestDemoSeed:
    @pytest.mark.parametrize(
        "argv",
        [["sources"], ["console"], ["feed", "--feed", "/f", "--generator", "g.py"]],
        ids=["sources", "console", "feed"],
    )
    def test_refuses_to_run_outside_the_published_demo(
        self, monkeypatch: pytest.MonkeyPatch, argv: list[str]
    ) -> None:
        monkeypatch.delenv("DFE_IN_STACK", raising=False)

        assert demo_seed.main(argv=argv) == 1

    @pytest.mark.parametrize("password", ["", "  "], ids=["unset", "blank"])
    def test_needs_the_break_glass_password_to_log_in(
        self, monkeypatch: pytest.MonkeyPatch, password: str
    ) -> None:
        monkeypatch.setenv(demo_seed.BREAKGLASS_PASSWORD_KEY, password)

        with pytest.raises(demo.DemoError, match="is unset"):
            demo_seed._session(base="http://dfe-engine:8000/api/v1")


# The telco pack generator, loaded from beside its events
_TELCO_SPEC = importlib.util.spec_from_file_location(
    "telco_generate", demo.DEMO_DIR.parent / "demo-telco" / "events" / demo.REPLAY_TOOL
)
assert _TELCO_SPEC is not None and _TELCO_SPEC.loader is not None
telco = importlib.util.module_from_spec(_TELCO_SPEC)
_TELCO_SPEC.loader.exec_module(telco)


@functools.cache
def _fault_row_minutes() -> frozenset[int]:
    """The minutes holding a fault row: an RSRP-drop or backhaul row, or an S6a burst probe."""
    kpis, probes = _telco_day()
    kpi_faults = {
        telco.RSRP_DROP[0]: telco.RSRP_DROP[1:],
        telco.BACKHAUL[0]: telco.BACKHAUL[1:],
    }
    minutes = {
        _minute(record=record)
        for record in kpis
        if record["cell"] in kpi_faults
        and telco._in(minute=_minute(record=record), window=kpi_faults[record["cell"]])
    }
    minutes |= {
        _minute(record=record)
        for record in probes
        if record["procedure"] == "Update-Location"
        and telco._in(minute=_minute(record=record), window=telco.HSS_BURST)
    }
    return frozenset(minutes)


def _minute(*, record: dict) -> int:
    """The minute of the generated day a record's timestamp falls in."""
    when = telco.datetime.fromisoformat(record["timestamp"]).timestamp()
    return int((when - telco.START.timestamp()) // 60)


@functools.cache
def _telco_day() -> tuple[list[dict], list[dict]]:
    """The generated ran-kpis and core-probes records, built once for the telco tests."""
    rng = telco.random.Random(telco.SEED)
    return telco.ran_kpis(rng=rng), telco.core_probes(rng=rng)


def _window_id(start: int) -> str:
    """The test id of the 15-minute window starting at `start`."""
    return f"minute-{start}"


class TestTelcoGenerator:
    @staticmethod
    def _kpis(*, lines: list[str], root: Path) -> Path:
        """Write lines as ran-kpis/demo.log under root and return root."""
        (root / "ran-kpis").mkdir(parents=True)
        (root / "ran-kpis" / "demo.log").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        return root

    def test_the_committed_events_are_what_the_generator_writes(self) -> None:
        rng = telco.random.Random(telco.SEED)
        expected = {
            "ran-kpis": telco.ran_kpis(rng=rng),
            "core-probes": telco.core_probes(rng=rng),
        }
        for source, records in expected.items():
            lines = [json.dumps(record, separators=(",", ":")) for record in records]
            committed = (telco.HERE / source / "demo.log").read_text(encoding="utf-8")
            assert committed == "\n".join(lines) + "\n", source

    def test_counters_stay_inside_what_a_cell_can_report(self) -> None:
        records = telco.ran_kpis(rng=telco.random.Random(telco.SEED))

        assert len(records) == 288 * 20 - 2 * (
            telco.DAY_MINUTES // telco.FAULT_CYCLE_MINUTES
        )
        for record in records:
            assert 0 < record["prb_util_dl_pct"] <= 100
            assert -140 <= record["rsrp_dbm"] <= -44
            assert record["dl_throughput_mbps"] >= 0
            assert record["ul_throughput_mbps"] >= 0
            assert record["active_users"] >= 0

    def test_each_fault_lands_in_its_window_in_every_cycle(self) -> None:
        def inside(*, record: dict, window: tuple[int, int]) -> bool:
            return telco._in(minute=_minute(record=record), window=window)

        kpis, probes = _telco_day()
        cycles = telco.DAY_MINUTES // telco.FAULT_CYCLE_MINUTES

        nth = [r for r in kpis if r["cell"] == "NTH03-B"]
        dropped = [r for r in nth if inside(record=r, window=telco.RSRP_DROP[1:])]
        healthy = [r for r in nth if not (inside(record=r, window=telco.RSRP_DROP[1:]))]
        assert (
            max(r["rsrp_dbm"] for r in dropped)
            < min(r["rsrp_dbm"] for r in healthy) - 8
        )

        air = [r for r in kpis if r["cell"] == "AIR07-A"]
        for cycle in range(cycles):
            # Load moves throughput over the day, so compare within a cycle
            in_cycle = [
                r
                for r in air
                if _minute(record=r) // telco.FAULT_CYCLE_MINUTES == cycle
            ]
            collapsed = [
                r["dl_throughput_mbps"]
                for r in in_cycle
                if inside(record=r, window=telco.BACKHAUL[1:])
            ]
            healthy = [
                r["dl_throughput_mbps"]
                for r in in_cycle
                if not (inside(record=r, window=telco.BACKHAUL[1:]))
            ]
            assert max(collapsed) < 0.2 * min(healthy), cycle

        silent = [r for r in kpis if r["cell"] == "CBD01-C"]
        assert not ([r for r in silent if inside(record=r, window=telco.SILENT[1:])])
        assert len(silent) == 288 - 2 * cycles

        refused = [
            r
            for r in probes
            if r["procedure"] == "Update-Location" and r["cause"] == "DIAMETER_TOO_BUSY"
        ]
        assert len(refused) == cycles
        assert all(inside(record=r, window=telco.HSS_BURST) for r in refused)
        for record in probes:
            assert 0 < record["latency_ms"] <= telco.TIMEOUT_MS

    @pytest.mark.parametrize("start", range(0, telco.DAY_MINUTES, 15), ids=_window_id)
    def test_every_fifteen_minute_window_holds_a_fault_row(self, start: int) -> None:
        held = _fault_row_minutes()

        assert any(minute in held for minute in range(start, start + 15)), (
            f"minutes {start} to {start + 15} hold no fault row"
        )

    def test_reads_records_oldest_first(self, tmp_path: Path) -> None:
        root = self._kpis(
            lines=[
                '{"timestamp":"2026-11-16T00:10:00.000Z","n":2}',
                "",
                '{"timestamp":"2026-11-16T00:00:00+00:00","n":1}',
            ],
            root=tmp_path,
        )

        records = telco.read_records(root=root, sources=["ran-kpis"])

        assert [record["n"] for _, record in records] == [1, 2]
        assert records[1][0] - records[0][0] == 600

    @pytest.mark.parametrize(
        ("lines", "sources", "message"),
        [
            (["not json"], ["ran-kpis"], "demo.log:1 has no RFC 3339 timestamp"),
            (['{"n": 1}'], ["ran-kpis"], "demo.log:1 has no RFC 3339 timestamp"),
            (['{"timestamp": "yesterday"}'], ["ran-kpis"], "no RFC 3339 timestamp"),
            (['{"timestamp": "2026-11-16T00:00:00"}'], ["ran-kpis"], "no offset"),
            ([""], ["ran-kpis"], "no records"),
            (['{"timestamp": "2026-11-16T00:00:00Z"}'], ["bgp-updates"], "Pick from"),
        ],
        ids=["not-json", "no-timestamp", "not-rfc3339", "naive", "empty", "unknown"],
    )
    def test_refuses_records_it_cannot_place_in_time(
        self, tmp_path: Path, lines: list[str], sources: list[str], message: str
    ) -> None:
        root = self._kpis(lines=lines, root=tmp_path)

        with pytest.raises(ValueError, match=message):
            telco.read_records(root=root, sources=sources)

    @pytest.mark.parametrize(
        ("span", "period"),
        [(0.0, 3600.0), (3600.0, 3600.0), (3601.0, 7200.0), (86_340.0, 86_400.0)],
        ids=["one-record", "exact-hour", "just-over", "a-day"],
    )
    def test_a_round_is_the_span_rounded_up_to_whole_hours(
        self, span: float, period: float
    ) -> None:
        assert telco.round_seconds(times=[100.0, 100.0 + span]) == period

    def test_backfills_the_first_round_then_sends_each_record_as_its_time_comes(
        self,
    ) -> None:

        def clock() -> float:
            return now[0]

        def post(*, batch: list[dict], target: str) -> None:
            batches.append(list(batch))

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        now = [10_000.0]
        sleeps = []
        batches = []
        # 2,000 records a minute apart: 1,999 minutes, a 34 hour round
        records = [
            (60.0 * index, {"timestamp": "", "n": index}) for index in range(2000)
        ]

        sent = telco.replay(
            clock=clock,
            duration=34 * 3600.0 + 60.0,
            loop=True,
            post=post,
            records=records,
            sleep=sleep,
            target="http://r/ingest",
        )

        sent_records = [record for batch in batches for record in batch]
        assert sent == len(sent_records) == 4000
        assert all(len(batch) <= telco.REPLAY_BATCH for batch in batches)
        # The newest lands at the start, the oldest 1,999 minutes before
        assert sent_records[1999] == telco.stamped(
            record=records[1999][1], when=10_000.0
        )
        assert sent_records[0] == telco.stamped(
            record=records[0][1], when=10_000.0 - 60.0 * 1999
        )
        # The first round goes at once, the second 41 minutes on
        assert sleeps[:4] == [0.0, 0.0, 0.0, 41 * 60.0]
        assert set(sleeps[4:]) == {60.0}

    def test_stops_at_the_duration_and_sends_one_round_without_loop(self) -> None:

        def clock() -> float:
            return now[0]

        def post(*, batch: list[dict], target: str) -> None:
            sent_batches.append(len(batch))

        def sleep(seconds: float) -> None:
            now[0] += seconds

        now = [0.0]
        sent_batches = []
        records = [(60.0 * index, {"timestamp": "", "n": index}) for index in range(10)]

        once = telco.replay(
            clock=clock,
            duration=10_000.0,
            loop=False,
            post=post,
            records=records,
            sleep=sleep,
            target="t",
        )
        now[0] = 0.0
        bounded = telco.replay(
            clock=clock,
            duration=3600.0 - 540.0 + 120.0,
            loop=True,
            post=post,
            records=records,
            sleep=sleep,
            target="t",
        )

        assert once == 10
        # One backfilled round, then three records of the second
        assert bounded == 10 + 3
