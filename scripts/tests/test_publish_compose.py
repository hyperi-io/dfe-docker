#  Project:      dfe-docker
#  File:         tests/test_publish_compose.py
#  Purpose:      Assert the published compose files lose every bind mount, profile and open port and the demo waits for its sources
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on scripts/publish_compose.py that need no docker: the model rewrite, the demo overlay and the findings a release refuses on."""

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

import demo
import init
import publish_compose
import secrets_init
from _common import REPO_ROOT, demo_pack_dir, demo_pack_names

COLLECTOR_CONFIG = "config/otel-collector/config.yaml"
CHOSEN_NAME = "${DFE_ADMIN_NAME:-}"
CHOSEN_PASSWORD = "${DFE_ADMIN_PASSWORD:-}"
BROKER_MEMORY = "${DFE_BROKER_MEMORY:-2560M}"
BROKER_BYTES = "2684354560"
SYSLOG_LINE = "%ASA-6-302013: x\n"
BEATS_LINE = '{"data_stream": {"dataset": "okta.system"}, "message": "{}"}\n'
# The committed packs with sources to seed
SEEDED_PACKS = [
    pack
    for pack in ["", *demo_pack_names()]
    if any((demo_pack_dir(pack=pack) / "sources").glob("*.yaml"))
]
ROLES = {
    "beats": [],
    "fetcher": ["releases"],
    "intake": ["demo-syslog"],
    "json": [],
    "replay": [],
    "vendor": ["cisco-asa", "fortinet"],
}


def _tree(*, root: Path) -> Path:
    """A scratch tree holding one config file, one config directory, the collector config and env/."""
    (root / "config" / "proxy").mkdir(parents=True)
    (root / "config" / "proxy" / "envoy.yaml").write_text(
        "path: ${HOME}\n", encoding="utf-8"
    )
    (root / "config" / "clickhouse").mkdir()
    for name in ("a.xml", "b.xml"):
        (root / "config" / "clickhouse" / name).write_text("<x/>\n", encoding="utf-8")
    (root / "config" / "otel-collector").mkdir()
    (root / COLLECTOR_CONFIG).write_text(
        "# CPUs, from its /proc at /hostfs\nhost_metrics:\n    root_path: /hostfs\n    scrapers: {}\n",
        encoding="utf-8",
    )
    (root / "env").mkdir()
    return root


def _bind(*, source: Path | str, target: str) -> dict:
    return {"type": "bind", "source": str(source), "target": target, "read_only": True}


def _model(*, tree: Path) -> dict:
    return {
        "name": "scratch",
        "networks": {"default": {"name": "scratch_default", "ipam": {}}},
        "services": {
            "dfe-engine": {
                "container_name": "dfe-engine",
                "deploy": {"placement": {}, "resources": {"limits": {"cpus": 2}}},
                "depends_on": {
                    "clickhouse": {"condition": "service_healthy"},
                    "kafka-apache": {"condition": "service_healthy", "required": False},
                },
                "entrypoint": None,
                "environment": {
                    publish_compose.APP_ENV_DIR_KEY: "/app/app-env",
                    "DFE_ENGINE_ENV": "production",
                },
                "group_add": ["1000"],
                "ports": [{"host_ip": "0.0.0.0", "published": "8003", "target": 8000}],
                "profiles": ["core"],
                "volumes": [
                    {"type": "volume", "source": "dfe-engine-config", "target": "/c"},
                    _bind(source=tree / "env", target="/app/app-env"),
                    _bind(
                        source=tree / "config" / "proxy" / "envoy.yaml",
                        target="/etc/envoy.yaml",
                    ),
                ],
            },
            "clickhouse": {
                "container_name": "dfe-clickhouse",
                "volumes": [
                    _bind(source=tree / "config" / "clickhouse", target="/etc/ch/")
                ],
            },
            "otel-collector": {
                "environment": {
                    "DFE_USAGE_CPU_LIMITS": '{"clickhouse":4.0}',
                    "DFE_USAGE_NODE_NAME": "build-runner",
                },
                "volumes": [
                    _bind(
                        source=tree / COLLECTOR_CONFIG,
                        target="/etc/otelcol/config.yaml",
                    ),
                    _bind(source="/proc", target="/hostfs/proc"),
                ],
            },
        },
        "volumes": {"dfe-engine-config": {"name": "scratch_dfe-engine-config"}},
    }


class TestPublished:
    def test_rewrites_the_model_into_a_file_a_host_with_only_docker_runs(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(root=tmp_path)

        model = publish_compose.published(
            container_prefix="demo-", model=_model(tree=tree), name="dfe", tree=tree
        )

        engine = model["services"]["dfe-engine"]
        assert model["name"] == "dfe"
        assert model["networks"] == {"default": {"ipam": {}}}
        assert model["volumes"] == {"dfe-engine-config": {}}
        assert engine["container_name"] == "demo-dfe-engine"
        assert engine["ports"] == [
            {"host_ip": "127.0.0.1", "published": "8003", "target": 8000}
        ]
        assert engine["depends_on"] == {"clickhouse": {"condition": "service_healthy"}}
        assert engine["environment"][publish_compose.APP_ENV_DIR_KEY] == ""
        # A stack that runs the file isn't on the machine that published it
        assert model["services"]["otel-collector"]["environment"] == {
            "DFE_USAGE_CPU_LIMITS": "",
            "DFE_USAGE_NODE_NAME": "docker-host",
        }
        # No checkout means no `make creds` and no per-source instance
        assert engine["environment"][publish_compose.CREDENTIAL_COMMAND_KEY] == (
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose "
            "run --rm secrets-init login"
        )
        assert engine["environment"][publish_compose.HOSTED_INSTANCES_KEY] == ""
        assert engine["environment"][publish_compose.APPLY_COMMAND_KEY] == (
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose up -d "
            "--force-recreate {service}"
        )
        # No env/engine.env here: secrets-init stores the new password
        assert engine["environment"][publish_compose.ROTATION_COMMAND_KEY] == (
            "DFE_ADMIN_PASSWORD='<new password>' docker compose -f "
            "oci://ghcr.io/hyperi-io/dfe-docker:compose up -d --force-recreate "
            "secrets-init dfe-engine"
        )
        assert engine["deploy"] == {"resources": {"limits": {"cpus": 2}}}
        for gone in ("profiles", "group_add", "entrypoint"):
            assert gone not in engine
        assert engine["volumes"] == [
            {"type": "volume", "source": "dfe-engine-config", "target": "/c"}
        ]
        assert engine["configs"] == [
            {"source": "config-proxy-envoy.yaml", "target": "/etc/envoy.yaml"}
        ]
        assert model["configs"]["config-proxy-envoy.yaml"] == {
            "content": "path: $${HOME}\n"
        }

    @pytest.mark.parametrize(
        ("service", "expected"),
        [
            # Above any kernel reserve up to 7 GiB, so redpanda/start.sh keeps --memory
            pytest.param("kafka-redpanda", "8589934592", id="kafka-redpanda"),
            pytest.param("kafka-apache", BROKER_BYTES, id="kafka-apache"),
            pytest.param("clickhouse", BROKER_BYTES, id="clickhouse"),
        ],
    )
    def test_a_memory_limit_is_fixed_in_the_file(
        self, tmp_path: Path, service: str, expected: str
    ) -> None:
        tree = _tree(root=tmp_path)
        model = _model(tree=tree)
        model["services"][service] = {
            "deploy": {"resources": {"limits": {"memory": BROKER_BYTES}}}
        }

        published = publish_compose.published(
            container_prefix="", model=model, name="dfe", tree=tree
        )

        limits = published["services"][service]["deploy"]["resources"]["limits"]
        assert limits["memory"] == expected
        resolved = model["services"][service]["deploy"]["resources"]["limits"]
        assert resolved["memory"] == BROKER_BYTES

    def test_a_bound_directory_becomes_one_config_per_file(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(root=tmp_path)

        model = publish_compose.published(
            container_prefix="", model=_model(tree=tree), name="dfe", tree=tree
        )

        assert model["services"]["clickhouse"]["configs"] == [
            {"source": "config-clickhouse-a.xml", "target": "/etc/ch/a.xml"},
            {"source": "config-clickhouse-b.xml", "target": "/etc/ch/b.xml"},
        ]
        assert model["services"]["clickhouse"]["container_name"] == "dfe-clickhouse"

    def test_the_collector_loses_the_host_proc_and_reads_its_own(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(root=tmp_path)

        model = publish_compose.published(
            container_prefix="", model=_model(tree=tree), name="dfe", tree=tree
        )

        collector = model["services"]["otel-collector"]
        assert collector["volumes"] == []
        assert (
            "root_path"
            not in (model["configs"]["config-otel-collector-config.yaml"]["content"])
        )

    @pytest.mark.parametrize(
        ("source", "match"),
        [
            ("/var/run/docker.sock", "neither in the tree"),
            ("/etc/passwd", "neither in the tree"),
        ],
        ids=["docker-socket", "host-file"],
    )
    def test_refuses_a_bind_mount_it_cannot_publish(
        self, tmp_path: Path, source: str, match: str
    ) -> None:
        tree = _tree(root=tmp_path)
        model = _model(tree=tree)
        model["services"]["clickhouse"]["volumes"].append(
            _bind(source=source, target="/x")
        )

        with pytest.raises(publish_compose.PublishError, match=match):
            publish_compose.published(
                container_prefix="", model=model, name="dfe", tree=tree
            )


class TestConfigContent:
    @pytest.mark.parametrize(
        ("relative", "text", "expected"),
        [
            ("config/a.yaml", "plain\n", "plain\n"),
            ("config/a.yaml", "${env:X} $$ $y\n", "$${env:X} $$$$ $$y\n"),
            (
                COLLECTOR_CONFIG,
                "  # CPUs, from its /proc at /hostfs\n  m:\n    root_path: /hostfs\n",
                "  # CPUs, from the collector's own /proc\n  m:\n",
            ),
        ],
        ids=["untouched", "every-dollar-escaped", "collector-edit"],
    )
    def test_matches_expected(self, relative: str, text: str, expected: str) -> None:
        assert publish_compose.config_content(relative=relative, text=text) == expected

    def test_refuses_a_collector_config_the_edit_no_longer_fits(self) -> None:
        with pytest.raises(publish_compose.PublishError, match="no longer holds"):
            publish_compose.config_content(relative=COLLECTOR_CONFIG, text="a: 1\n")


class TestInterpolations:
    @pytest.mark.parametrize(
        ("text", "allowed", "count"),
        [
            ("", (), 0),
            ("a$", (), 0),
            ("$$code", (), 0),
            ("$${HOME}", (), 0),
            ("${HOME}", (), 1),
            ("$HOME", (), 1),
            ("$$${HOME} and $X", (), 2),
            (CHOSEN_NAME, (), 1),
            (CHOSEN_NAME, (CHOSEN_NAME,), 0),
            (CHOSEN_PASSWORD, (CHOSEN_PASSWORD,), 0),
            (CHOSEN_PASSWORD, (CHOSEN_NAME,), 1),
            ("${DFE_ADMIN_PASSWORD}", (CHOSEN_PASSWORD,), 1),
            ("${DFE_ADMIN_NAME:-root}", (CHOSEN_NAME,), 1),
            (f"{CHOSEN_PASSWORD} ${{HOME}}", (CHOSEN_PASSWORD,), 1),
            (f"{CHOSEN_PASSWORD} {CHOSEN_PASSWORD}", (CHOSEN_PASSWORD,), 1),
            (f"${CHOSEN_PASSWORD}", (CHOSEN_PASSWORD,), 0),
        ],
    )
    def test_counts_what_compose_would_interpolate(
        self, text: str, allowed: tuple[str, ...], count: int
    ) -> None:
        found = publish_compose.interpolations(allowed=allowed, text=text)

        assert len(found) == count


class TestFindings:
    def test_a_clean_model_has_none(self) -> None:
        model = {
            "services": {
                "a": {
                    "image": "x@sha256:" + "0" * 64,
                    "ports": [{"host_ip": "127.0.0.1", "target": 1}],
                    "volumes": [{"type": "volume", "source": "v", "target": "/v"}],
                }
            }
        }

        found = publish_compose.findings(model=model, text="a: $$x\n")

        assert {kind: hits for kind, hits in found.items() if hits} == {}

    def test_names_each_thing_that_blocks_publishing(self) -> None:
        model = {
            "services": {
                "a": {
                    "env_file": [{"path": "a.env"}],
                    "environment": {
                        "CLICKHOUSE_PASSWORD": "hyperdx",
                        "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD": "letmein",
                        "DFE_ENGINE_SECRETS_PATH": "/app/config/.secrets",
                        "KEY_FILE": "/etc/tls/tls.key",
                        "MONGO_URI": "mongodb://u:p@h/db",
                        "NEXTAUTH_SECRET": "",
                    },
                    "image": "x:latest",
                    "ports": [{"host_ip": "0.0.0.0", "target": 1}, "8080:8080"],
                    "profiles": ["core"],
                    "volumes": [{"type": "bind", "source": "/s", "target": "/t"}],
                }
            }
        }

        found = publish_compose.findings(model=model, text="${X}\n")

        assert {kind: len(hits) for kind, hits in found.items()} == {
            "bind mounts": 1,
            "env_file": 1,
            "interpolation": 1,
            "literal secrets": 3,
            "profiles": 1,
            "undigested images": 1,
            "unlooped ports": 2,
        }

    @pytest.mark.parametrize(
        ("service", "key", "value", "kind"),
        [
            ("secrets-init", "DFE_ADMIN_PASSWORD", "${DFE_ADMIN_PASSWORD:-}", None),
            ("secrets-init", "DFE_ADMIN_NAME", "${DFE_ADMIN_NAME:-}", None),
            (
                "dfe-engine",
                "DFE_ADMIN_PASSWORD",
                "${DFE_ADMIN_PASSWORD:-}",
                "interpolation",
            ),
            (
                "dfe-engine",
                "DFE_ADMIN_NAME",
                "${DFE_ADMIN_NAME:-}",
                "interpolation",
            ),
            (
                "secrets-init",
                "DFE_ADMIN_PASSWORD",
                "${DFE_ADMIN_PASSWORD:-letmein}",
                "literal secrets",
            ),
            ("secrets-init", "DFE_ADMIN_PASSWORD", "a-literal", "literal secrets"),
            (
                "dfe-engine",
                "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD",
                "a-literal",
                "literal secrets",
            ),
        ],
    )
    def test_only_secrets_init_may_read_the_chosen_login_from_the_shell(
        self, service: str, key: str, value: str, kind: str | None
    ) -> None:
        model = {
            "services": {
                service: {
                    "environment": {key: value},
                    "image": "x@sha256:" + "0" * 64,
                }
            }
        }

        found = publish_compose.findings(model=model, text="")

        assert {k: len(hits) for k, hits in found.items() if hits} == (
            {kind: 1} if kind else {}
        )

    @pytest.mark.parametrize(
        ("service", "value", "hits"),
        [
            ("demo-feed", "${DFE_SRC_REMOTE:-}", 0),
            ("dfe-engine", "${DFE_SRC_REMOTE:-}", 1),
            ("demo-feed", "${DFE_SRC_REMOTE:-https://example.test}", 1),
        ],
    )
    def test_only_the_demo_feed_may_read_its_clone_remote_from_the_shell(
        self, service: str, value: str, hits: int
    ) -> None:
        model = {
            "services": {
                service: {
                    "environment": {"DFE_SRC_REMOTE": value},
                    "image": "x@sha256:" + "0" * 64,
                }
            }
        }

        found = publish_compose.findings(model=model, text=f"DFE_SRC_REMOTE: {value}\n")

        assert len(found["interpolation"]) == hits

    @pytest.mark.parametrize(
        ("service", "memory", "hits"),
        [
            ("kafka-redpanda", BROKER_BYTES, 0),
            ("kafka-apache", BROKER_BYTES, 0),
            ("kafka-redpanda", BROKER_MEMORY, 1),
            ("kafka-apache", BROKER_MEMORY, 1),
            ("kafka-redpanda", "${DFE_BROKER_MEMORY}", 1),
            ("clickhouse", BROKER_MEMORY, 1),
        ],
    )
    def test_no_service_may_read_its_memory_limit_from_the_shell(
        self, service: str, memory: str, hits: int
    ) -> None:
        model = {
            "services": {
                service: {
                    "deploy": {"resources": {"limits": {"memory": memory}}},
                    "image": "x@sha256:" + "0" * 64,
                }
            }
        }

        found = publish_compose.findings(
            model=model, text=f"{service}: memory: {memory}\n"
        )

        assert len(found["interpolation"]) == hits

    @pytest.mark.parametrize(
        ("memory", "code"),
        [(BROKER_BYTES, 0), (BROKER_MEMORY, 1)],
        ids=["resolved-size", "variable"],
    )
    def test_check_refuses_a_file_whose_memory_limit_is_a_variable(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        memory: str,
        tmp_path: Path,
        code: int,
    ) -> None:
        model = {
            "services": {
                "kafka-redpanda": {
                    "deploy": {"resources": {"limits": {"memory": memory}}},
                    "image": "x@sha256:" + "0" * 64,
                }
            }
        }
        published = tmp_path / "dfe-demo.yaml"
        published.write_text(
            f"services:\n  kafka-redpanda:\n    deploy:\n      resources:\n        limits:\n          memory: {memory}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(publish_compose, "_file_model", lambda *, path: model)

        result = publish_compose._check(paths=[published], require_digests=True)

        assert result == code
        assert ("FAIL" in capsys.readouterr().err) == bool(code)

    @pytest.mark.parametrize(
        ("where", "refused"),
        [
            ("secrets-init-env", False),
            ("secrets-init-command", True),
            ("secrets-init-other-key", True),
            ("secrets-init-image", True),
            ("another-service-command", True),
            ("another-service-env", True),
            ("another-service-image", True),
            ("config-body", True),
            ("secrets-init-twice", True),
        ],
    )
    def test_the_chosen_login_reference_is_read_nowhere_but_secrets_init_env(
        self, where: str, refused: bool
    ) -> None:
        digest = "@sha256:" + "0" * 64
        model = {
            "configs": {"c": {"content": "x: 1\n"}},
            "services": {
                "secrets-init": {
                    "environment": {
                        "DFE_ADMIN_NAME": CHOSEN_NAME,
                        "DFE_ADMIN_PASSWORD": CHOSEN_PASSWORD,
                    },
                    "image": f"i{digest}",
                },
                "dfe-engine": {"image": f"e{digest}"},
            },
        }
        services = model["services"]
        match where:
            case "secrets-init-command":
                services["secrets-init"]["command"] = ["echo", CHOSEN_PASSWORD]
            case "secrets-init-other-key":
                services["secrets-init"]["environment"]["OTHER"] = CHOSEN_NAME
            case "secrets-init-image":
                services["secrets-init"]["image"] = f"{CHOSEN_NAME}{digest}"
            case "another-service-command":
                services["dfe-engine"]["command"] = ["echo", CHOSEN_PASSWORD]
            case "another-service-env":
                services["dfe-engine"]["environment"] = {"X": CHOSEN_PASSWORD}
            case "another-service-image":
                services["dfe-engine"]["image"] = f"{CHOSEN_PASSWORD}{digest}"
            case "config-body":
                model["configs"]["c"]["content"] = f"x: {CHOSEN_PASSWORD}\n"
            case "secrets-init-twice":
                services["secrets-init"]["environment"]["DFE_ADMIN_PASSWORD"] = (
                    f"{CHOSEN_PASSWORD}{CHOSEN_PASSWORD}"
                )

        found = publish_compose.findings(model=model, text=json.dumps(model))

        blocking = [
            kind
            for kind, hits in found.items()
            if hits and kind in ("interpolation", "literal secrets")
        ]
        assert bool(blocking) is refused


class TestDemoRoles:
    @pytest.mark.usefixtures("engine_python_here")
    # Every committed pack shape (vendors, Beats, JSON, fetchers)
    @pytest.mark.parametrize(
        "pack",
        ["", "cyber", "telco", "theatre"],
        ids=["demo", "cyber", "telco", "theatre"],
    )
    def test_reads_each_committed_pack_as_its_seeding_does(self, pack: str) -> None:
        root = demo_pack_dir(pack=pack)
        roles = publish_compose.demo_roles(
            events=root / "events", sources=root / "sources"
        )
        loaded = demo.load_demo(events=root / "events", sources=root / "sources")

        assert pack in SEEDED_PACKS
        assert roles == {
            "beats": sorted(body["source"] for body in loaded.beats),
            "fetcher": sorted(body["source"] for body in loaded.fetchers),
            "intake": [] if loaded.intake is None else [loaded.intake["source"]],
            "json": sorted(body["source"] for body in loaded.json),
            "replay": sorted(body["source"] for body in loaded.replay),
            "vendor": sorted(body["source"] for body in loaded.vendors),
        }

    @pytest.mark.parametrize(
        ("tool", "expected"),
        [
            (
                True,
                {
                    "beats": ["okta"],
                    "fetcher": [],
                    "intake": ["intake"],
                    "json": [],
                    "replay": [],
                    "vendor": ["cisco-asa"],
                },
            ),
            (False, None),
        ],
        ids=["replayed", "no-replay-tool"],
    )
    def test_a_source_with_beats_events_is_replayed_not_detected(
        self, tmp_path: Path, tool: bool, expected: dict | None
    ) -> None:
        (tmp_path / "sources").mkdir()
        for name in ("cisco-asa", "intake", "okta"):
            (tmp_path / "sources" / f"{name}.yaml").write_text(
                "x: 1\n", encoding="utf-8"
            )
        for name, line in (("cisco-asa", SYSLOG_LINE), ("okta", BEATS_LINE)):
            (tmp_path / "events" / name).mkdir(parents=True)
            (tmp_path / "events" / name / "demo.log").write_text(line, encoding="utf-8")
        if tool:
            (tmp_path / "events" / "generate.py").write_text("", encoding="utf-8")

        if expected is None:
            with pytest.raises(publish_compose.PublishError, match="generate.py"):
                publish_compose.demo_roles(
                    events=tmp_path / "events", sources=tmp_path / "sources"
                )
            return
        roles = publish_compose.demo_roles(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )
        assert roles == expected
        assert publish_compose.demo_instances(roles=roles) == {
            "dfe-transform-elastic": ["intake", "okta"]
        }
        assert publish_compose.demo_hosted(roles=roles) == (
            "dfe-transform-elastic=intake,cisco-asa,okta"
        )

    @pytest.mark.parametrize(
        ("sources", "events"),
        [
            ({"a": "x: 1\n", "b": "x: 1\n"}, ["a", "b"]),
            ({"a": "x: 1\n", "f": "fetcher:\n  x: 1\n"}, []),
            ({"a": "x: 1\n", "b": "y: 1\n", "c": "z: 1\n"}, ["a"]),
        ],
        ids=["no-intake", "no-vendor", "two-intakes"],
    )
    def test_refuses_a_demo_make_demo_would_refuse(
        self, tmp_path: Path, sources: dict[str, str], events: list[str]
    ) -> None:
        (tmp_path / "sources").mkdir()
        (tmp_path / "events").mkdir()
        for name, text in sources.items():
            (tmp_path / "sources" / f"{name}.yaml").write_text(text, encoding="utf-8")
        for name in events:
            (tmp_path / "events" / name).mkdir()

        with pytest.raises(
            publish_compose.PublishError, match="one intake and at least one vendor"
        ):
            publish_compose.demo_roles(
                events=tmp_path / "events", sources=tmp_path / "sources"
            )

    @pytest.mark.parametrize("dirs", [[], ["sources", "events"]], ids=["bare", "empty"])
    def test_a_pack_with_no_source_files_has_no_roles(
        self, tmp_path: Path, dirs: list[str]
    ) -> None:
        for name in dirs:
            (tmp_path / name).mkdir()

        roles = publish_compose.demo_roles(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert roles == {
            "beats": [],
            "fetcher": [],
            "intake": [],
            "json": [],
            "replay": [],
            "vendor": [],
        }
        assert publish_compose.demo_instances(roles=roles) == {}
        assert publish_compose.demo_hosted(roles=roles) == ""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("match:\n  field: kind\n", {"json": ["kpis"], "vendor": []}),
            ("match:\n  field: kind\ntransform:\n  x: 1\n", None),
            ("x: 1\n", None),
        ],
        ids=["matched-no-transform", "matched-with-transform", "unmatched"],
    )
    def test_a_matched_source_with_no_transform_replays_its_json_and_needs_no_intake(
        self, tmp_path: Path, text: str, expected: dict | None
    ) -> None:
        (tmp_path / "sources").mkdir()
        (tmp_path / "sources" / "kpis.yaml").write_text(text, encoding="utf-8")
        (tmp_path / "sources" / "bgp.yaml").write_text(
            "fetcher:\n  x: 1\n", encoding="utf-8"
        )
        (tmp_path / "events" / "kpis").mkdir(parents=True)
        # A fetcher's events are its replay, never a vendor's
        (tmp_path / "events" / "bgp").mkdir()
        (tmp_path / "events" / "generate.py").write_text("", encoding="utf-8")

        if expected is None:
            # A vendor needs an intake to detect its events
            with pytest.raises(publish_compose.PublishError, match="needs one intake"):
                publish_compose.demo_roles(
                    events=tmp_path / "events", sources=tmp_path / "sources"
                )
            return
        roles = publish_compose.demo_roles(
            events=tmp_path / "events", sources=tmp_path / "sources"
        )

        assert roles == {
            "beats": [],
            "fetcher": ["bgp"],
            "intake": [],
            "replay": ["bgp"],
            **expected,
        }
        assert publish_compose.demo_instances(roles=roles) == {}
        assert publish_compose.demo_hosted(roles=roles) == ""

    def test_refuses_json_sources_with_no_replay_tool(self, tmp_path: Path) -> None:
        (tmp_path / "sources").mkdir()
        (tmp_path / "sources" / "kpis.yaml").write_text(
            "match:\n  field: kind\n", encoding="utf-8"
        )
        (tmp_path / "events" / "kpis").mkdir(parents=True)

        with pytest.raises(
            publish_compose.PublishError, match=r"\['kpis'\].*generate.py"
        ):
            publish_compose.demo_roles(
                events=tmp_path / "events", sources=tmp_path / "sources"
            )


class TestDemoFile:
    @pytest.mark.parametrize(
        ("pack", "expected"),
        [
            ("", ("dfe-demo.yaml", "demo-", "dfe-demo", "demo")),
            (
                "cyber",
                ("dfe-demo-cyber.yaml", "demo-cyber-", "dfe-demo-cyber", "demo-cyber"),
            ),
            (
                "theatre",
                (
                    "dfe-demo-theatre.yaml",
                    "demo-theatre-",
                    "dfe-demo-theatre",
                    "demo-theatre",
                ),
            ),
        ],
        ids=["demo", "cyber", "theatre"],
    )
    def test_a_pack_renders_its_own_project_and_prefix(
        self, tmp_path: Path, pack: str, expected: tuple[str, str, str, str]
    ) -> None:
        target = publish_compose.demo_file(pack=pack)
        tree = _tree(root=tmp_path)

        model = publish_compose.published(
            container_prefix=target.prefix,
            model=_model(tree=tree),
            name=target.project,
            tree=tree,
        )

        assert (target.file, target.prefix, target.project, target.tag) == expected
        assert model["name"] == target.project
        assert model["services"]["dfe-engine"]["container_name"] == (
            f"{target.prefix}dfe-engine"
        )

    @pytest.mark.parametrize(
        "argv",
        [["--pack", "nope"], ["--pack", "../demo"], ["--pack", "Cyber"]],
        ids=["no-directory", "path", "upper-case"],
    )
    def test_an_unknown_pack_exits_2_naming_the_packs_that_exist(
        self, capsys: pytest.CaptureFixture[str], argv: list[str]
    ) -> None:
        with pytest.raises(SystemExit) as exited:
            publish_compose.main(argv=argv)

        assert exited.value.code == 2
        assert "resources/demo-cyber" in capsys.readouterr().err


def _stack(*, services: list[str]) -> dict:
    service = {"deploy": {"resources": {}}, "dns_search": ["."], "image": "i"}
    model = {"services": {name: dict(service) for name in services}}
    model["services"]["dfe-engine"]["environment"] = {
        publish_compose.BREAKGLASS_PASSWORD_KEY: "bg"
    }
    model["services"][publish_compose.TRANSFORM_ELASTIC_CONTRACT]["image"] = (
        "ghcr.io/hyperi-io/dfe-transform-elastic:v1.1.31@sha256:" + "a" * 64
    )
    return model


DEMO_STACK = [
    "dfe-engine",
    "dfe-hunt-runner",
    "dfe-receiver",
    "dfe-hyperdx",
    "dlq-init",
    publish_compose.TRANSFORM_ELASTIC_CONTRACT,
    "dfe-transform-elastic-demo-syslog",
    "dfe-fetcher",
]
ARCHIVE = {
    "max_megabytes": 1,
    "retention_minutes": 2,
    "sources": ["demo-syslog"],
    "sweep_minutes": 3,
}


class TestDemoOverlay:
    def test_holds_the_data_path_until_the_sources_exist(self) -> None:
        model = publish_compose.demo_overlay(
            archive=ARCHIVE,
            image="ghcr.io/hyperi-io/dfe-docker@sha256:" + "b" * 64,
            model=_stack(services=DEMO_STACK),
            roles=ROLES,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        services = model["services"]
        for held in (
            "dfe-receiver",
            "dfe-transform-elastic-demo-syslog",
            "dfe-fetcher",
        ):
            assert services[held]["depends_on"]["demo-sources"] == {
                "condition": "service_completed_successfully",
                "required": True,
            }
        assert services["demo-sources"]["environment"] == {
            "DFE_IN_STACK": "true",
            publish_compose.BREAKGLASS_PASSWORD_KEY: "bg",
        }
        assert services["demo-feed"]["environment"][demo.TRANSFORM_VERSION_KEY] == (
            "v1.1.31@sha256:" + "a" * 64
        )
        # Unset on the host, the feed fetches from github.com as before
        assert services["demo-feed"]["environment"][demo.SRC_REMOTE_KEY] == (
            "${DFE_SRC_REMOTE:-}"
        )
        stream = services["demo-stream"]["entrypoint"]
        assert stream[:3] == ["python3", "-I", "/demo/scripts/replay_syslog.py"]
        assert stream[stream.index("--target") + 1] == "tcp://dfe-receiver:514"
        assert stream[stream.index("--sources") + 1] == "cisco-asa,fortinet"
        assert services["demo-stream"]["volumes"][0]["volume"] == {"subpath": "feed"}
        assert services["demo-prune"]["entrypoint"][2] == (
            "/opt/dfe-docker/resources/demo/archive.py"
        )
        assert model["volumes"][publish_compose.DEMO_FEED_VOLUME] == {}
        assert "demo-beats" not in services
        # Only the demo's transformed sources, a console one is refused
        assert (
            services["dfe-engine"]["environment"][publish_compose.HOSTED_INSTANCES_KEY]
            == "dfe-transform-elastic=demo-syslog,cisco-asa,fortinet"
        )
        assert services["dfe-engine"]["environment"][
            publish_compose.APPLY_COMMAND_KEY
        ] == (
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo up -d "
            "--force-recreate {service}"
        )

    def test_caps_the_detections_a_rule_writes_each_run(self) -> None:
        model = publish_compose.demo_overlay(
            archive=ARCHIVE,
            image="ghcr.io/hyperi-io/dfe-docker@sha256:" + "b" * 64,
            model=_stack(services=DEMO_STACK),
            roles=ROLES,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        runner = model["services"]["dfe-hunt-runner"]["environment"]
        assert runner[publish_compose.MAX_DETECTIONS_KEY] == str(
            publish_compose.DEMO_MAX_DETECTIONS
        )

    def test_refuses_a_stack_with_no_hunt_runner(self) -> None:
        with pytest.raises(publish_compose.PublishError, match="dfe-hunt-runner"):
            publish_compose.demo_overlay(
                archive=ARCHIVE,
                image="ghcr.io/hyperi-io/dfe-docker@sha256:" + "b" * 64,
                model=_stack(
                    services=[name for name in DEMO_STACK if name != "dfe-hunt-runner"]
                ),
                roles=ROLES,
                stream=["scripts/replay_syslog.py", "tcp", "20"],
            )

    def test_a_pack_with_no_sources_seeds_itself_and_replays_nothing(self) -> None:
        stack = _stack(
            services=[
                name
                for name in DEMO_STACK
                if name != "dfe-transform-elastic-demo-syslog"
            ]
        )
        roles = {
            "beats": [],
            "fetcher": [],
            "intake": [],
            "json": [],
            "replay": [],
            "vendor": [],
        }

        model = publish_compose.demo_overlay(
            archive={**ARCHIVE, "sources": []},
            image="i",
            model=stack,
            pack="cyber",
            roles=roles,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        services = model["services"]
        for helper in ("demo-sources", "demo-console"):
            assert services[helper]["entrypoint"] == [
                "python3",
                "/opt/dfe-docker/scripts/demo_seed.py",
                "--pack",
                "cyber",
            ]
        for absent in (
            "demo-feed",
            "demo-stream",
            "demo-prune",
            "demo-beats",
            "demo-replay",
        ):
            assert absent not in services
        assert publish_compose.DEMO_FEED_VOLUME not in model.get("volumes", {})
        assert "demo-sources" in services["dfe-receiver"]["depends_on"]
        assert "demo-sources" not in services["dfe-fetcher"].get("depends_on", {})
        engine = services["dfe-engine"]["environment"]
        assert engine[publish_compose.HOSTED_INSTANCES_KEY] == ""
        assert engine[publish_compose.APPLY_COMMAND_KEY] == (
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-cyber up -d "
            "--force-recreate {service}"
        )
        assert engine[publish_compose.ROTATION_COMMAND_KEY] == (
            "DFE_ADMIN_PASSWORD='<new password>' docker compose -f "
            "oci://ghcr.io/hyperi-io/dfe-docker:demo-cyber up -d --force-recreate "
            "secrets-init dfe-engine"
        )

    def test_a_pack_with_beats_sources_replays_them_and_hosts_their_transforms(
        self,
    ) -> None:
        beats = ["crowdstrike", "okta"]
        instances = [f"dfe-transform-elastic-{name}" for name in beats]
        roles = {**ROLES, "beats": beats}

        model = publish_compose.demo_overlay(
            archive=ARCHIVE,
            image="i",
            model=_stack(services=[*DEMO_STACK, *instances]),
            pack="cyber",
            roles=roles,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        services = model["services"]
        replay = services["demo-beats"]
        assert replay["entrypoint"] == [
            "python3",
            "-I",
            "/opt/dfe-docker/resources/demo-cyber/events/generate.py",
            "replay",
            "--target",
            "http://dfe-receiver:8080/ingest",
            "--sources",
            "crowdstrike,okta",
            "--loop",
            "--duration",
            str(demo.STREAM_SECONDS),
        ]
        assert replay["depends_on"] == {
            "demo-console": {"condition": "service_completed_successfully"},
            "demo-sources": {"condition": "service_completed_successfully"},
            "dfe-receiver": {"condition": "service_healthy"},
        }
        assert replay["restart"] == "unless-stopped"
        for held in instances:
            assert "demo-sources" in services[held]["depends_on"]
        assert services["dfe-engine"]["environment"][
            publish_compose.HOSTED_INSTANCES_KEY
        ] == ("dfe-transform-elastic=demo-syslog,cisco-asa,fortinet,crowdstrike,okta")
        assert publish_compose.demo_instances(roles=roles) == {
            "dfe-transform-elastic": ["demo-syslog", "crowdstrike", "okta"]
        }

    def test_a_pack_of_json_sources_replays_them_with_no_transform_or_stream(
        self,
    ) -> None:
        stack = _stack(
            services=[
                name
                for name in DEMO_STACK
                if name != "dfe-transform-elastic-demo-syslog"
            ]
        )
        roles = {
            "beats": [],
            "fetcher": ["bgp-updates"],
            "intake": [],
            "json": ["core-probes", "ran-kpis"],
            "replay": [],
            "vendor": [],
        }

        model = publish_compose.demo_overlay(
            archive={**ARCHIVE, "sources": []},
            image="i",
            model=stack,
            pack="telco",
            roles=roles,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        services = model["services"]
        replay = services["demo-beats"]["entrypoint"]
        assert replay[2:4] == [
            "/opt/dfe-docker/resources/demo-telco/events/generate.py",
            "replay",
        ]
        assert replay[replay.index("--sources") + 1] == "core-probes,ran-kpis"
        assert services["demo-beats"]["depends_on"]["demo-console"] == {
            "condition": "service_completed_successfully"
        }
        for absent in ("demo-feed", "demo-stream", "demo-prune"):
            assert absent not in services
        assert "demo-sources" in services["dfe-fetcher"]["depends_on"]
        assert publish_compose.demo_instances(roles=roles) == {}
        assert (
            services["dfe-engine"]["environment"][publish_compose.HOSTED_INSTANCES_KEY]
            == ""
        )

    def test_refuses_a_stack_missing_a_beats_transform(self) -> None:
        with pytest.raises(publish_compose.PublishError, match="okta"):
            publish_compose.demo_overlay(
                archive=ARCHIVE,
                image="i",
                model=_stack(services=DEMO_STACK),
                pack="cyber",
                roles={**ROLES, "beats": ["okta"]},
                stream=["scripts/replay_syslog.py", "tcp", "20"],
            )

    def test_a_pack_of_fetchers_alone_serves_their_replay_and_streams_nothing(
        self,
    ) -> None:
        stack = _stack(
            services=[
                name
                for name in DEMO_STACK
                if name != "dfe-transform-elastic-demo-syslog"
            ]
        )
        fetchers = ["adsb-tracks", "ais-tracks"]
        roles = {
            "beats": [],
            "fetcher": fetchers,
            "intake": [],
            "json": [],
            "replay": fetchers,
            "vendor": [],
        }

        model = publish_compose.demo_overlay(
            archive={**ARCHIVE, "sources": []},
            image="i",
            model=stack,
            pack="theatre",
            roles=roles,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        services = model["services"]
        replay = services[publish_compose.REPLAY_SERVICE]
        assert replay["entrypoint"] == [
            "python3",
            "/opt/dfe-docker/scripts/replay_fetch.py",
            "--pack",
            "theatre",
        ]
        assert (replay["image"], replay["restart"]) == ("i", "unless-stopped")
        for absent in ("demo-feed", "demo-stream", "demo-prune"):
            assert absent not in services
        assert services["dfe-fetcher"]["depends_on"]["demo-replay"] == {
            "condition": "service_started",
            "required": True,
        }
        assert "demo-sources" in services["dfe-fetcher"]["depends_on"]
        assert (
            services["dfe-engine"]["environment"][publish_compose.HOSTED_INSTANCES_KEY]
            == ""
        )

    def test_the_demo_seeds_with_no_pack_argument(self) -> None:
        model = publish_compose.demo_overlay(
            archive=ARCHIVE,
            image="i",
            model=_stack(services=DEMO_STACK),
            roles=ROLES,
            stream=["scripts/replay_syslog.py", "tcp", "20"],
        )

        for helper in ("demo-sources", "demo-feed", "demo-console"):
            assert model["services"][helper]["entrypoint"] == [
                "python3",
                "/opt/dfe-docker/scripts/demo_seed.py",
            ]
        assert publish_compose.REPLAY_SERVICE not in model["services"]

    def test_declares_no_fetcher_instance(self) -> None:
        # Every fetcher source runs in the one committed dfe-fetcher
        assert publish_compose.demo_instances(roles=ROLES) == {
            "dfe-transform-elastic": ["demo-syslog"]
        }

    def test_refuses_a_stack_that_declares_no_demo_instance(self) -> None:
        stack = _stack(
            services=[
                name
                for name in DEMO_STACK
                if name != "dfe-transform-elastic-demo-syslog"
            ]
        )

        with pytest.raises(publish_compose.PublishError, match="demo-syslog"):
            publish_compose.demo_overlay(
                archive=ARCHIVE,
                image="i",
                model=stack,
                roles=ROLES,
                stream=["scripts/replay_syslog.py", "tcp", "20"],
            )


class TestTags:
    @pytest.mark.parametrize(
        ("moving", "expected"),
        [(False, ["compose-1.0.5"]), (True, ["compose-1.0.5", "compose"])],
        ids=["pre-release", "release"],
    )
    def test_matches_expected(self, moving: bool, expected: list[str]) -> None:
        assert (
            publish_compose.published_tags(
                moving=moving, release="1.0.5", tag="compose"
            )
            == expected
        )


class TestDryRunPublish:
    @pytest.mark.parametrize(
        ("dry_run", "flags"),
        [
            (True, ["--dry-run", "--yes", "--with-env"]),
            (False, ["--yes", "--with-env"]),
        ],
        ids=["dry-run", "push"],
    )
    def test_compose_gets_its_dry_run_flag_only_when_asked(
        self,
        dry_run: bool,
        flags: list[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        calls = []
        monkeypatch.setattr(
            publish_compose,
            "_compose",
            lambda *, args, cwd: calls.append(args) or "",
        )
        file = tmp_path / "dfe.yaml"

        publish_compose._publish(
            dry_run=dry_run,
            files={"compose": file},
            moving=False,
            release="1.0.5",
            repository="registry.example/dfe-docker",
        )

        assert calls == [
            [
                "-f",
                str(file.resolve()),
                "publish",
                *flags,
                "registry.example/dfe-docker:compose-1.0.5",
            ]
        ]

    def test_main_dry_run_takes_an_image_not_pinned_by_digest_and_pushes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen = {}
        monkeypatch.setattr(
            publish_compose, "_generate", lambda **_: {"compose": tmp_path / "x.yaml"}
        )
        monkeypatch.setattr(
            publish_compose,
            "_check",
            lambda *, paths, require_digests: seen.update(digests=require_digests) or 0,
        )
        monkeypatch.setattr(
            publish_compose, "_publish", lambda **kwargs: seen.update(publish=kwargs)
        )

        code = publish_compose.main(argv=["--dry-run", "--stack", "2.2.5"])

        assert code == 0
        assert seen["digests"] is False
        assert seen["publish"]["dry_run"] is True
        assert seen["publish"]["release"] == "dry-run"
        assert seen["publish"]["repository"] == publish_compose.DEFAULT_IMAGE

    @pytest.mark.parametrize("moving", [[], ["--moving"]], ids=["pre-release", "ga"])
    def test_a_release_file_names_its_own_tag_in_the_commands_it_prints(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moving: list[str]
    ) -> None:
        """A moving tag would recreate a running service from a newer release's file."""
        environment = {
            publish_compose.APPLY_COMMAND_KEY: publish_compose._apply_command(
                tag=publish_compose.PUBLISHED_STACK_TAG
            )
        }
        model = json.dumps({"services": {"dfe-engine": {"environment": environment}}})
        # Stands in for the scratch install and for compose, which only re-writes the model
        for name, stub in {
            "_check": lambda **_: 0,
            "_compose": lambda *, args, cwd: Path(args[1]).read_text(encoding="utf-8"),
            "_compose_model": lambda **_: {},
            "_declare_instances": lambda **_: None,
            "_install": lambda **_: None,
            "_make_print": lambda **_: ["apps"],
            "_stage_tree": lambda **_: None,
            "demo_overlay": lambda **kwargs: kwargs["model"],
            "minted_secrets": lambda **_: {},
            "published": lambda **_: json.loads(model),
            "secure": lambda **kwargs: kwargs["model"],
        }.items():
            monkeypatch.setattr(publish_compose, name, stub)
        pushed = {}
        monkeypatch.setattr(
            publish_compose, "_publish", lambda **kwargs: pushed.update(kwargs["files"])
        )

        code = publish_compose.main(
            argv=[
                "--publish",
                "registry.example/dfe-docker",
                "--release",
                "v1.0.5",
                "--stack",
                "2.2.5",
                "--out-dir",
                str(tmp_path),
                *moving,
            ]
        )

        assert code == 0
        assert sorted(pushed) == ["compose", "demo"]
        for tag, path in pushed.items():
            text = path.read_text(encoding="utf-8")
            assert f"dfe-docker:{tag}-1.0.5 up -d --force-recreate" in text
            assert f"dfe-docker:{tag} " not in text

    def test_main_fails_on_a_file_compose_will_not_publish(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        def refuse(**_: object) -> None:
            raise publish_compose.PublishError("invalid size")

        monkeypatch.setattr(
            publish_compose, "_generate", lambda **_: {"compose": tmp_path / "x.yaml"}
        )
        monkeypatch.setattr(publish_compose, "_check", lambda **_: 0)
        monkeypatch.setattr(publish_compose, "_publish", refuse)

        code = publish_compose.main(argv=["--dry-run", "--stack", "2.2.5"])

        assert code == 1
        assert "invalid size" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["--dry-run", "--publish", "registry.example/x", "--release", "1"],
            ["--dry-run", "--check", "dfe.yaml"],
        ],
        ids=["publish", "check"],
    )
    def test_main_refuses_a_dry_run_that_also_publishes_or_checks(
        self, argv: list[str]
    ) -> None:
        with pytest.raises(SystemExit) as exited:
            publish_compose.main(argv=argv)

        assert exited.value.code == 2


CH_SECRET = "c" * 24
OTEL_SECRET = "o" * 24
JWT_SECRET = "j" * 48
ADMIN_SECRET = "a" * 32
MINTED = {
    CH_SECRET: "CLICKHOUSE_PASSWORD",
    OTEL_SECRET: "DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD",
    JWT_SECRET: "DFE_ENGINE_API_JWT_SECRET",
    ADMIN_SECRET: "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD",
}
# What each image's registry config runs, in place of a read
IMAGE_COMMANDS = {
    "clickhouse": (["/entrypoint.sh"], []),
    "documentdb": (["/bin/bash", "-c", 'run.sh "$@"', "--"], []),
}


def _image_command(*, image: str) -> tuple[list[str], list[str]]:
    return IMAGE_COMMANDS[image]


def _secret_stack() -> dict:
    sidecar = {"deploy": {"resources": {}}, "dns_search": ["."], "image": "i"}
    return {
        "configs": {
            "config-otel-collector-config.yaml": {
                "content": "password: $${env:CLICKHOUSE_PASSWORD}\nhost: $${env:CLICKHOUSE_HOST}\n"
            }
        },
        "services": {
            "clickhouse": {
                "environment": {
                    "CLICKHOUSE_PASSWORD": CH_SECRET,
                    "CLICKHOUSE_DB": "default",
                },
                "healthcheck": {
                    "test": [
                        "CMD-SHELL",
                        'clickhouse-client --password "$$CLICKHOUSE_PASSWORD"',
                    ]
                },
                "image": "clickhouse",
            },
            "dfe-engine": {
                "command": ["serve"],
                "entrypoint": ["dfe-engine"],
                "environment": {
                    "DFE_ENGINE_API_JWT_SECRET": JWT_SECRET,
                    "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD": ADMIN_SECRET,
                },
                "image": "engine",
            },
            "dfe-hunt-runner": {
                "command": ["run"],
                "entrypoint": ["dfe-hunt-runner"],
                "environment": {"DFE_ENGINE_API_JWT_SECRET": JWT_SECRET},
                "image": "engine",
            },
            "dlq-init": sidecar,
            "hyperdx-documentdb": {
                "environment": {"URI": f"mongodb://u:{CH_SECRET}@h/db?tls=true"},
                "healthcheck": {"test": ["CMD", "/usr/local/bin/check"]},
                "image": "documentdb",
            },
            "otel-collector": {
                "environment": {
                    "CLICKHOUSE_PASSWORD": OTEL_SECRET,
                    "CLICKHOUSE_HOST": "clickhouse",
                },
                "image": "otel",
            },
            "dfe-receiver": {"environment": {"LOG_LEVEL": "info"}, "image": "receiver"},
        },
    }


class TestSecure:
    def _secured(self) -> dict:
        return publish_compose.secure(
            image="dfe-docker@sha256:" + "d" * 64,
            image_command=_image_command,
            minted=MINTED,
            model=_secret_stack(),
        )

    def test_no_minted_value_is_left_and_secrets_init_holds_the_templates(self) -> None:
        model = self._secured()

        text = json.dumps(model)
        assert all(secret not in text for secret in MINTED)
        plan = json.loads(
            model["configs"]["secrets-plan.json"]["content"].replace("$$", "$")
        )
        assert plan["consumers"]["clickhouse"]["env"] == {
            "CLICKHOUSE_PASSWORD": "@@CLICKHOUSE_PASSWORD@@"
        }
        assert plan["consumers"]["hyperdx-documentdb"]["env"] == {
            "URI": "mongodb://u:@@CLICKHOUSE_PASSWORD@@@h/db?tls=true"
        }
        assert plan["consumers"]["otel-collector"]["files"] == {
            "CLICKHOUSE_PASSWORD": "@@DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD@@"
        }
        init = model["services"]["secrets-init"]
        assert (init["user"], init["image"]) == ("0:0", "dfe-docker@sha256:" + "d" * 64)
        assert init["environment"] == {
            "DFE_ADMIN_NAME": "${DFE_ADMIN_NAME:-}",
            "DFE_ADMIN_PASSWORD": "${DFE_ADMIN_PASSWORD:-}",
        }
        assert model["volumes"]["dfe-secrets"] == {}
        assert plan["consumers"]["dfe-engine"]["env"] == {
            "DFE_ENGINE_API_JWT_SECRET": "@@DFE_ENGINE_API_JWT_SECRET@@",
            "DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME": "@@DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME@@",
            "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD": "@@DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD@@",
        }

    def test_a_consumer_sources_its_own_directory_and_then_runs_what_it_ran(
        self,
    ) -> None:
        services = self._secured()["services"]

        clickhouse = services["clickhouse"]
        assert clickhouse["environment"] == {"CLICKHOUSE_DB": "default"}
        assert clickhouse["entrypoint"][:2] == ["/bin/sh", "-c"]
        assert clickhouse["command"] == ["/entrypoint.sh"]
        assert clickhouse["healthcheck"]["test"][1].startswith(
            "set -a && . /run/dfe-secrets/env && set +a && clickhouse-client"
        )
        assert services["dfe-hunt-runner"]["command"] == ["dfe-hunt-runner", "run"]
        assert services["hyperdx-documentdb"]["command"] == [
            "/bin/bash",
            "-c",
            'run.sh "$$@"',
            "--",
        ]
        assert services["hyperdx-documentdb"]["healthcheck"]["test"][-1] == (
            "/usr/local/bin/check"
        )
        gids = {
            name: services[name]["group_add"]
            for name in ("clickhouse", "otel-collector")
        }
        assert len({gid[0] for gid in gids.values()}) == 2
        mount = services["clickhouse"]["volumes"][-1]
        assert (mount["source"], mount["read_only"], mount["volume"]) == (
            "dfe-secrets",
            True,
            {"subpath": "clickhouse"},
        )
        assert services["clickhouse"]["depends_on"]["secrets-init"]["condition"] == (
            "service_completed_successfully"
        )
        assert "group_add" not in services["dfe-receiver"]

    def test_the_collector_reads_its_password_through_its_file_provider(self) -> None:
        model = self._secured()

        collector = model["services"]["otel-collector"]
        assert "entrypoint" not in collector
        assert collector["environment"] == {"CLICKHOUSE_HOST": "clickhouse"}
        assert model["configs"]["config-otel-collector-config.yaml"]["content"] == (
            "password: $${file:/run/dfe-secrets/CLICKHOUSE_PASSWORD}\nhost: $${env:CLICKHOUSE_HOST}\n"
        )

    def test_refuses_a_collector_config_that_reads_the_secret_another_way(self) -> None:
        stack = _secret_stack()
        stack["configs"]["config-otel-collector-config.yaml"]["content"] = (
            "password: x\n"
        )

        with pytest.raises(publish_compose.PublishError, match="some other way"):
            publish_compose.secure(
                image="i", image_command=_image_command, minted=MINTED, model=stack
            )

    def test_a_stack_with_no_secret_gets_no_secrets_init(self) -> None:
        stack = {"services": {"a": {"environment": {"X": "1"}, "image": "a"}}}

        assert (
            publish_compose.secure(
                image="i", image_command=_image_command, minted=MINTED, model=stack
            )
            == stack
        )


class TestMintedSecrets:
    def test_reads_every_generated_secret_the_admin_password_too(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "env").mkdir()
        (tmp_path / ".env").write_text(
            "CLICKHOUSE_PASSWORD=ch\nOTHER=x\n", encoding="utf-8"
        )
        for name in ("engine.env", "hyperdx.env", "ui.env"):
            (tmp_path / "env" / name).write_text("", encoding="utf-8")
        (tmp_path / "env" / "engine.env").write_text(
            "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD=adm\nDFE_ENGINE_AUTH_BREAKGLASS_PASSWORD=bg\n",
            encoding="utf-8",
        )

        assert publish_compose.minted_secrets(tree=tmp_path) == {
            "adm": "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD",
            "bg": "DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD",
            "ch": "CLICKHOUSE_PASSWORD",
        }


class TestSecretsInit:
    def _plan(self) -> dict:
        gid = os.getgid()
        return {
            "consumers": {
                "dfe-hyperdx": {
                    "env": {
                        "MONGO_URI": "mongodb://u:@@HYPERDX_DOCUMENTDB_PASSWORD@@@h/db?a=1&b=2"
                    },
                    "gid": gid,
                },
                "otel-collector": {
                    "files": {
                        "CLICKHOUSE_PASSWORD": "@@DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD@@"
                    },
                    "gid": gid,
                },
            }
        }

    def test_mints_once_and_writes_each_service_only_its_own(
        self, tmp_path: Path
    ) -> None:
        secrets_init.apply(plan=self._plan(), root=tmp_path)
        first = (tmp_path / "otel-collector" / "CLICKHOUSE_PASSWORD").read_text(
            encoding="utf-8"
        )
        secrets_init.apply(plan=self._plan(), root=tmp_path)

        assert (tmp_path / "otel-collector" / "CLICKHOUSE_PASSWORD").read_text(
            encoding="utf-8"
        ) == first
        assert re.fullmatch(rf"[A-Za-z0-9]{{{init._LEN_CREDENTIAL}}}", first)
        env = (tmp_path / "dfe-hyperdx" / "env").read_text(encoding="utf-8")
        assert re.fullmatch(
            rf"MONGO_URI='mongodb://u:[A-Za-z0-9]{{{init._LEN_CREDENTIAL}}}@h/db\?a=1&b=2'\n",
            env,
        )
        assert stat.S_IMODE((tmp_path / "dfe-hyperdx" / "env").stat().st_mode) == 0o440
        assert stat.S_IMODE((tmp_path / "dfe-hyperdx").stat().st_mode) == 0o750
        assert sorted(path.name for path in (tmp_path / ".minted").iterdir()) == [
            "DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD",
            "HYPERDX_DOCUMENTDB_PASSWORD",
        ]

    def test_the_env_file_sources_back_to_the_rendered_value(
        self, tmp_path: Path
    ) -> None:
        secrets_init.apply(plan=self._plan(), root=tmp_path)

        sourced = subprocess.run(
            [
                "sh",
                "-c",
                '. "$0" && printf %s "$MONGO_URI"',
                str(tmp_path / "dfe-hyperdx" / "env"),
            ],
            capture_output=True,
            check=True,
            text=True,
        ).stdout

        assert re.fullmatch(
            rf"mongodb://u:[A-Za-z0-9]{{{init._LEN_CREDENTIAL}}}@h/db\?a=1&b=2", sourced
        )

    @pytest.mark.parametrize(
        "template", ["@@NOT_A_SECRET@@", "x@@lower@@"], ids=["unknown-key", "not-a-key"]
    )
    def test_refuses_a_plan_naming_a_key_init_does_not_mint(
        self, tmp_path: Path, template: str
    ) -> None:
        plan = {"consumers": {"a": {"env": {"X": template}, "gid": os.getgid()}}}

        if template == "x@@lower@@":
            secrets_init.apply(plan=plan, root=tmp_path)
            assert (tmp_path / "a" / "env").read_text(
                encoding="utf-8"
            ) == "X=x@@lower@@\n"
        else:
            with pytest.raises(secrets_init.SecretsError, match="does not mint"):
                secrets_init.apply(plan=plan, root=tmp_path)


class TestAdminLogin:
    def _plan(self) -> dict:
        return {
            "consumers": {
                "dfe-engine": {
                    "env": {
                        "DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME": "@@DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME@@",
                        "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD": "@@DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD@@",
                    },
                    "gid": os.getgid(),
                }
            }
        }

    def _engine_env(self, root: Path) -> dict[str, str]:
        sourced = subprocess.run(
            [
                "sh",
                "-c",
                '. "$0" && printf "%s\\n%s" "$DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME" "$DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD"',
                str(root / "dfe-engine" / "env"),
            ],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
        name, password = sourced.split("\n")
        return {"name": name, "password": password}

    def test_mints_a_password_for_admin_and_login_prints_what_the_engine_reads(
        self, tmp_path: Path
    ) -> None:
        printed = secrets_init.login(root=tmp_path)
        secrets_init.apply(plan=self._plan(), root=tmp_path)

        engine = self._engine_env(root=tmp_path)
        assert engine["name"] == "admin"
        assert re.fullmatch(
            rf"[A-Za-z0-9]{{{init._LEN_CREDENTIAL}}}", engine["password"]
        )
        assert printed == (
            f"Console login: admin / {engine['password']}\n"
            "The console makes you change this password at first login.\n"
        )
        assert secrets_init.login(root=tmp_path) == printed

    def test_a_chosen_login_is_used_kept_and_replaced_by_a_later_choice(
        self, tmp_path: Path
    ) -> None:
        chosen = {"DFE_ADMIN_NAME": "kerry", "DFE_ADMIN_PASSWORD": "a chosen phrase 1"}
        secrets_init.apply(environ=chosen, plan=self._plan(), root=tmp_path)
        assert self._engine_env(root=tmp_path) == {
            "name": "kerry",
            "password": "a chosen phrase 1",
        }

        secrets_init.apply(environ={}, plan=self._plan(), root=tmp_path)
        assert self._engine_env(root=tmp_path)["password"] == "a chosen phrase 1"
        assert "kerry / a chosen phrase 1" in secrets_init.login(root=tmp_path)

        secrets_init.apply(
            environ={"DFE_ADMIN_PASSWORD": "another phrase 22"},
            plan=self._plan(),
            root=tmp_path,
        )
        assert self._engine_env(root=tmp_path) == {
            "name": "kerry",
            "password": "another phrase 22",
        }

    def test_login_ignores_the_shell_so_it_prints_what_the_engine_was_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        secrets_init.apply(plan=self._plan(), root=tmp_path)
        before = secrets_init.login(root=tmp_path)
        monkeypatch.setenv("DFE_ADMIN_PASSWORD", "never printed 123")

        assert secrets_init.login(root=tmp_path) == before

    @pytest.mark.parametrize(
        ("variable", "value", "why"),
        [
            ("DFE_ADMIN_PASSWORD", "short", "at least 12 characters"),
            ("DFE_ADMIN_PASSWORD", "x" * 11, "at least 12 characters"),
            ("DFE_ADMIN_PASSWORD", "x" * 73, "at most 72 bytes"),
            ("DFE_ADMIN_PASSWORD", "\u00e9" * 37, "at most 72 bytes"),
            ("DFE_ADMIN_PASSWORD", "changeme", "at least 12 characters"),
            ("DFE_ADMIN_PASSWORD", "  changeme  ", "shipped placeholder"),
            ("DFE_ADMIN_PASSWORD", " " * 12, "is blank"),
            ("DFE_ADMIN_PASSWORD", " " * 5, "is blank"),
            ("DFE_ADMIN_PASSWORD", "twelve chars\nand more", "control character"),
            ("DFE_ADMIN_PASSWORD", "twelve\tchars here", "control character"),
            ("DFE_ADMIN_NAME", "-admin", "letters, digits"),
            ("DFE_ADMIN_NAME", "two words", "letters, digits"),
            ("DFE_ADMIN_NAME", "a/b", "letters, digits"),
            ("DFE_ADMIN_NAME", "a" * 129, "letters, digits"),
        ],
    )
    def test_refuses_a_login_the_engine_would_not_take_naming_the_variable_only(
        self, tmp_path: Path, variable: str, value: str, why: str
    ) -> None:
        with pytest.raises(secrets_init.SecretsError, match=why) as refused:
            secrets_init.apply(
                environ={variable: value}, plan=self._plan(), root=tmp_path
            )

        assert variable in str(refused.value)
        assert not (value.strip()) or (value.strip() not in str(refused.value))
        assert not (
            tmp_path / ".minted" / "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD"
        ).exists()

    def test_main_prints_the_login_and_fails_a_refused_choice_with_a_message(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps(self._plan()), encoding="utf-8")
        root = tmp_path / "root"
        root.mkdir()
        args = ["--plan", str(plan), "--root", str(root)]

        assert secrets_init.main(argv=[*args, "login"]) == 0
        out = capsys.readouterr().out
        assert re.fullmatch(
            r"Console login: admin / [A-Za-z0-9]{32}\nThe console makes you change this password at first login\.\n",
            out,
        )

        monkeypatch.setenv("DFE_ADMIN_PASSWORD", "short")
        assert secrets_init.main(argv=args) == 1
        assert "DFE_ADMIN_PASSWORD must be at least 12 characters" in (
            capsys.readouterr().err
        )


def test_the_scratch_tree_holds_what_the_image_carries() -> None:
    allowlist = publish_compose.image_allowlist(
        dockerignore=(REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    )

    assert {"scripts", "resources", "config", "docker-compose.yml"} <= set(allowlist)
    assert all((REPO_ROOT / name).exists() for name in allowlist)
