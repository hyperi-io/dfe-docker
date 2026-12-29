#!/usr/bin/env -S uv run --locked --script

#  Project:   dfe-docker
#  File:      scripts/test-e2e.py
#  Purpose:   Config-driven e2e test runner for the DFE Docker stack
#  Language:  Python
#
#  License:   BUSL-1.1
#  Copyright: (c) 2026 HYPERI PTY LIMITED
#
#  Usage:
#    ./scripts/test-e2e.py                                       # Run all tests from config
#    ./scripts/test-e2e.py clickhouse-outage                     # Run specific test by name
#    ./scripts/test-e2e.py clickhouse-outage loader-kill-grpc    # Run multiple named tests
#    ./scripts/test-e2e.py --outages                             # Run the outage tests instead
#    TEST_CONFIG=tests/e2e/e2e-tests.yaml ./scripts/test-e2e.py  # Custom config
#    LOG_LEVEL=debug ./scripts/test-e2e.py                       # Verbose service logs

# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "playwright==1.63.0",
#     "pyyaml==6.0.4",
# ]
# ///

import argparse
import functools
import gzip
import json
import logging
import os
import secrets
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import typing

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - environment guard
    # An interpreter that skipped the inline metadata above, such as a bare
    # `python3 scripts/test_e2e.py`, otherwise dies with a ModuleNotFoundError
    # that does not say how to proceed.
    sys.exit(
        "test_e2e: PyYAML is not installed in this interpreter.\n"
        "  Run it through uv, which installs what the script locks:\n"
        "    make test-e2e\n"
        "    uv run --locked --script scripts/test_e2e.py"
    )

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from shutil import rmtree, which
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

# Bytecode for the repo modules imported below goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

import _console_tls  # noqa: E402
import _detection  # noqa: E402
import _outage  # noqa: E402
import _reauth  # noqa: E402
import _search_rule  # noqa: E402
import _sources  # noqa: E402
import _stack_state  # noqa: E402
import instances  # noqa: E402
import post  # noqa: E402
import resolve_profile  # noqa: E402
import seed  # noqa: E402
from _common import (  # noqa: E402
    ENGINE_COMPONENT,
    FALSY,
    _config_argument,
    _load_dotenv,
    _load_env_file,
    _use_mounted_configs,
    log_line,
)
from _pipeline import MARKER_EXPRESSIONS  # noqa: E402, F401 - re-exported for callers
from _pipeline import ch_marker_count as _ch_marker_count  # noqa: E402
from _pipeline import (  # noqa: E402
    ch_int,
    clickhouse_url,
    env_or,
    escape_literal,
    expand_env,
    http_post,
    otel_fresh_counts,
    poll_until,
    post_all,
    problem_code,
)
from build_dev_images import local_image_services, overlay_components  # noqa: E402


# ==============================================================================
# Global Variables
# ==============================================================================

# ------------------------------------------------------------------------------
# Project Related
# - Paths and identifiers for the project and test run
# ------------------------------------------------------------------------------
PROJECT_DIR = Path(__file__).resolve().parent.parent
RUN_ID = f"e2e-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
TMP_DIR = PROJECT_DIR / ".tmp" / "e2e" / RUN_ID
# The test engine's custom keys and instance indexes, kept out of the found stack's env/
SUITE_ENV_DIR = TMP_DIR / "env"
# Names the compose project this checkout's suite made, until its volumes are removed
SUITE_PROJECT_FILE = PROJECT_DIR / ".tmp" / "e2e" / "suite-project"
# What the client reads of it: the engine writes on the daemon's side of that bind, so each read starts from a copy taken out of the engine container
SUITE_ENV_MIRROR = TMP_DIR / "env-mirror"

# ------------------------------------------------------------------------------
# Config Related
# - Supported config values
# ------------------------------------------------------------------------------
MODES = ["dev", "ci"]
# Written by this run's dev build and chained in dev mode, putting what it built on its local image
DEV_OVERLAY_FILE = TMP_DIR / "docker-compose.local.yml"
DEFAULTS = {
    "data_file": "tests/e2e/data/events.jsonl",
    "mode": "ci",
    "persistent_services": ["clickhouse"],
}

# ------------------------------------------------------------------------------
# Service Layout
# - Source of truth for service_profiles.yaml resolution
#   - SERVICE_PROFILES_FILE: path to service_profiles.yaml at the repo root
#   - SERVICE_CONFIG_MOUNTS: where each DFE service expects its config in-container
#   - SERVICE_TO_COMPOSE_PROFILE: docker-compose profile name for each DFE service
# ------------------------------------------------------------------------------
SERVICE_PROFILES_FILE = Path(__file__).resolve().parent.parent / "service_profiles.yaml"

SERVICE_CONFIG_MOUNTS = {
    "dfe-archiver": "/etc/dfe/archiver.yaml",
    "dfe-loader": "/etc/dfe/loader.yaml",
    "dfe-receiver": "/etc/dfe/receiver.yaml",
}

KNOWN_DFE_SERVICES = set(SERVICE_CONFIG_MOUNTS.keys())

# Where a generated config lands in its container, beside the committed mounts
SHIPPED_CONFIG_DIR = "/etc/dfe/e2e"

# Extra compose files chained onto every `up`, e.g. one renaming the containers
# so this stack can run beside another on the same daemon.
EXTRA_COMPOSE_FILES_ENV_VAR = "DFE_E2E_COMPOSE_FILES"

# ------------------------------------------------------------------------------
# Schema Authority
# - dfe-engine is brought up as INFRA, health-gated before the DFE services,
#   because the loader pre-warms the schemas it registers. The harness sends with
#   _source = the target table, so rows land in the engine-provisioned main
#   table. docs/testing.md#the-e2e-suite-runs-one-stack-per-test
# ------------------------------------------------------------------------------
SCHEMA_AUTHORITY_SERVICE = "dfe-engine"
SCHEMA_AUTHORITY_PROFILE = "core"
READY_POLL_SECONDS = 2
# Attempts spanning the engine's compose start period, since an engine waiting out a removed engine's schema lease does not listen
ENGINE_READY_ATTEMPTS = 270
# resolve_profile.py's `core` footprint, less dfe-engine, which starts first.
HUNT_RUNNER_SERVICE = "dfe-hunt-runner"
CORE_SURFACE_SERVICES = [HUNT_RUNNER_SERVICE, "dfe-ui", "dfe-proxy"]
OTEL_PROFILE = "otel"
OTEL_SERVICE = "otel-collector"
OTEL_ENDPOINT_ENV_VAR = "DFE_OTEL_EXPORTER_ENDPOINT"
OTEL_BUNDLED_ENDPOINT = "http://otel-collector:4317"
OTEL_FRESH_WINDOW_SECONDS = 300
OTEL_TIMEOUT_SECONDS = 120.0
OTEL_INTERVAL_SECONDS = 5.0
# dfe-archiver writes a batch only once it is big or old enough, so the archive
# check waits this long before it calls the archive missing.
ARCHIVE_TIMEOUT_SECONDS = 180
ARCHIVE_INTERVAL_SECONDS = 10
TARGET_DB = "dfe"
TARGET_TABLE = "main"
# The receiver answers each request once the loader has flushed it, which one
# sender at a time waits out per event, so a data file goes in this many at once.
SEND_WORKERS = 16
# How long the services the run found have, together, to come back healthy.
RESTORE_TIMEOUT_SECONDS = 300

# Marker lookup lives in _pipeline, shared with the power-on self test.


# ------------------------------------------------------------------------------
# Load Dotenv
# - Shared via _common, so .env parses as docker compose does
# - Every rendered-config variable is then blanked. `make` exports the engine's
#   render paths, and compose inherits them unless each service is sent back to
#   the config this suite mounts for it.
# - FOUND_ENVIRON keeps the environment as the run received it, the one the
#   services it found are started again under.
# ------------------------------------------------------------------------------
FOUND_ENVIRON = dict(os.environ)
_load_env_file(
    component=ENGINE_COMPONENT, keys=(post.ADMIN_NAME_KEY, post.ADMIN_PASSWORD_KEY)
)
_load_dotenv()
_use_mounted_configs(environ=os.environ)

# ------------------------------------------------------------------------------
# Endpoint Related
# - Configurable URLs for services, with appropriate defaults
# - The Makefile exports these keys even when .env leaves them unset, so an
#   empty value must fall back like an absent one (env_or / clickhouse_url).
# ------------------------------------------------------------------------------
CLICKHOUSE_URL = clickhouse_url()
CLICKHOUSE_USERNAME = env_or("CLICKHOUSE_USERNAME", "default")
CLICKHOUSE_PASSWORD = os.environ.get("CLICKHOUSE_PASSWORD", "")
# Readiness, not liveness -- the harness needs "usable", not "the process exists".
# Every service uses /readyz, matching the compose healthchecks. The
# /health/live|ready|startup aliases are gone from the scalo-py in the pinned
# dfe-engine and 404, which reads as an engine that never comes ready.
DFE_LOADER_HEALTH_URL = env_or(
    "DFE_LOADER_HEALTH_URL",
    f"http://localhost:{env_or('DFE_LOADER_PROMETHEUS_PORT', '9091')}/readyz",
)
DFE_RECEIVER_HEALTH_URL = env_or(
    "DFE_RECEIVER_HEALTH_URL",
    f"http://localhost:{env_or('DFE_RECEIVER_PROMETHEUS_PORT', '9090')}/readyz",
)
DFE_ARCHIVER_HEALTH_URL = env_or(
    "DFE_ARCHIVER_HEALTH_URL",
    f"http://localhost:{env_or('DFE_ARCHIVER_PROMETHEUS_PORT', '9093')}/readyz",
)
DFE_ENGINE_HEALTH_URL = env_or(
    "DFE_ENGINE_HEALTH_URL",
    f"http://localhost:{env_or('DFE_ENGINE_PORT', '8003')}/readyz",
)
DFE_RECEIVER_INGEST_URL = env_or(
    "DFE_RECEIVER_INGEST_URL",
    f"http://localhost:{env_or('DFE_RECEIVER_HTTP_PORT', '8080')}/ingest",
)
# dfe-proxy's port, which serves the console and the dfe-hyperdx it embeds, at DFE_EXTERNAL_ORIGIN or localhost
DFE_UI_URL = _console_tls.console_url(environ=os.environ)
# The HTTP checks in the test definitions name it as ${DFE_UI_URL}.
os.environ[_console_tls.UI_URL_VAR] = DFE_UI_URL
TEST_CONFIG = Path(
    os.environ.get("TEST_CONFIG", str(PROJECT_DIR / "tests" / "e2e" / "e2e-tests.yaml"))
)

# ------------------------------------------------------------------------------
# Kafka Backend
# - Mirrors scripts/resolve_profile.py: KAFKA_BACKEND selects BOTH the compose
#   profile and the broker service for kafka-transport tests. Profile name and
#   service name are identical (service 'kafka-apache' lives in profile
#   'kafka-apache'; likewise 'kafka-redpanda'). The in-network alias is always
#   'kafka:9092', so downstream services and `--bootstrap-server` address that,
#   but `docker compose exec` needs the real SERVICE name -> KAFKA_SERVICE.
#   Unknown backend falls back to redpanda (the stack default).
# ------------------------------------------------------------------------------
KAFKA_BACKEND = os.environ.get("KAFKA_BACKEND", "redpanda").strip().lower()
KAFKA_BACKEND_PROFILES = {
    "apache": "kafka-apache",
    "redpanda": "kafka-redpanda",
}
KAFKA_BACKEND_PROFILE = KAFKA_BACKEND_PROFILES.get(KAFKA_BACKEND, "kafka-redpanda")
KAFKA_SERVICE = KAFKA_BACKEND_PROFILE
KAFKA_UI_PROFILE = "kafka-ui"
KAFKA_BOOTSTRAP = "kafka:9092"

# ------------------------------------------------------------------------------
# Outage Tests
# - A test with an `outage:` block stops or kills one service under steady load
#   and starts it again. docs/checks.md#outage-tests-stop-a-service-under-load
# ------------------------------------------------------------------------------
OUTAGE_DEFAULT_SECONDS = 60
OUTAGE_WORKERS = 4
OUTAGE_INTERVAL_SECONDS = 0.5
# Longer than the outage, so a request the receiver holds gets its real answer.
OUTAGE_REQUEST_TIMEOUT = 120
OUTAGE_READY_TIMEOUT = 180
OUTAGE_LEAD_SECONDS = 20
OUTAGE_TAIL_SECONDS = 30
OUTAGE_RECOVERY_TIMEOUT = 180
OUTAGE_SETTLE_TIMEOUT = 300
OUTAGE_POLL_SECONDS = 5

# ------------------------------------------------------------------------------
# Detection Tests
# - A test with a `detection:` block creates a rule and a hunt through the engine
#   API and asserts the hunt detects exactly the events that match.
#   docs/testing.md#rules-and-hunts-detect-exactly-the-matching-events
# ------------------------------------------------------------------------------
DETECTION_TABLE = "detection"
DETECTION_CUSTOMER = "e2e"
DETECTION_LAND_TIMEOUT = 60

# ------------------------------------------------------------------------------
# Source Tests
# - A `sources:` block makes each source through the dfe-engine API
# ------------------------------------------------------------------------------
# Only the engine knows where each source's records go, so the receiver reads its render
SOURCE_RENDERED_SERVICES = ["dfe-receiver"]
SOURCE_INDEX_TIMEOUT = 60
SOURCE_READY_TIMEOUT = 180
SOURCE_POLL_SECONDS = 3
# Every DFE app answers readiness on this port inside its own container
INSTANCE_READY_URL = "http://localhost:9090/readyz"

# ------------------------------------------------------------------------------
# Search Rule Tests
# - A detection test whose `detection:` block carries `from_search` makes its rule
#   the way an analyst does: a dfe-hyperdx search in the console, a side-panel filter
#   and Create Rule, then a hunt added from the console's own form and run
#   through the engine API.
#   docs/testing.md#search-to-rule-to-hunt-drives-the-console
# ------------------------------------------------------------------------------
# resolve_profile.py's dfe-hyperdx footprint, and the engine settings it exports for it.
HYPERDX_PROFILE = "hyperdx"
HYPERDX_SERVICES = [
    "dfe-dashboards",
    "dfe-hyperdx",
    "dfe-hyperdx-proxy",
    "hyperdx-documentdb",
    "hyperdx-documentdb-tls",
]
HYPERDX_ENGINE_ENVIRONMENT = {
    "DFE_ENGINE_HYPERDX_ENABLED": "true",
    "DFE_ENGINE_HYPERDX_BASE_URL": "http://dfe-hyperdx:8000",
}
# Compose leaves dfe-ui's embed port empty unless make exported the dfe-hyperdx URL
HYPERDX_UI_ENVIRONMENT = {"HYPERDX_PORT": "${DFE_HYPERDX_EMBED_PORT:-8091}"}
# dfe-hyperdx seeds a team's sources on the first request that carries an identity.
HYPERDX_READY_TIMEOUT = 180
# The source the search runs on, which is the table the rule has to scan.
SEARCH_SOURCE = "main"
# The console holds every page behind its setup wizard until an organisation and
# a user of the deployment's own exist.
SETUP_FIRST_USER = "e2e-analyst"
# The group every engine seeds for an analyst, which an engine that requires a group puts the first user in
SETUP_FIRST_GROUP = "dfe-analysts"
SHOTS_DIR_ENV_VAR = "DFE_E2E_SHOTS_DIR"
HEADED_ENV_VAR = "DFE_E2E_HEADED"

# ------------------------------------------------------------------------------
# Logging Related
# - Custom log levels for test results (skip/pass/fail) and coloured output
# ------------------------------------------------------------------------------
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").upper()
LOGGER = logging.getLogger("e2e")
SKIP_LEVEL = 24
PASS_LEVEL = 25
FAIL_LEVEL = 26


# ==============================================================================
# Class Initialisation
# ==============================================================================


# ------------------------------------------------------------------------------
# Test Context
# - For tracking test results and shared state across test phases
# ------------------------------------------------------------------------------
@dataclass
class TestContext:
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    total_sent: int = 0
    # Failure labels, so a known issue absorbs only its own
    failures: list[str] = field(default_factory=list)


# ------------------------------------------------------------------------------
# Test Case
# - Represents a single test case with required parameters and defaults
#   - profile: service_profiles.yaml profile name (slim or single)
#   - compose_profiles: resolved compose profiles including infra (clickhouse, kafka backend profile, kafka-ui)
#   - services: resolved {dfe-service: project-relative config path}
#   - outage: what a test does to a service under load
#   - detection: {where, matching, other} for a test that proves a rule and a hunt,
#     or {from_search, matching, other} for one whose rule comes from a search
#   - engine_environment: settings this test's stack hands dfe-engine
# ------------------------------------------------------------------------------
@dataclass
class TestCase:
    name: str
    profile: str
    compose_profiles: list[str]
    services: dict[str, str]
    data_file: str
    database: str
    table: str
    marker: str
    persistent_services: list[str] = field(default_factory=list)
    expected_topics: list[str] = field(default_factory=list)
    extra_services: list[str] = field(default_factory=list)
    expected_http: list[dict] = field(default_factory=list)
    outage: _outage.OutagePlan | None = None
    detection: dict = field(default_factory=dict)
    engine_environment: dict = field(default_factory=dict)
    # Made through the engine API
    sources: list[_sources.Source] = field(default_factory=list)
    # Run on the config dfe-engine renders for them rather than one this test mounts
    rendered_services: list[str] = field(default_factory=list)
    transport: str = ""


# ------------------------------------------------------------------------------
# Source Run
# ------------------------------------------------------------------------------
@dataclass
class SourceRun:
    """What one test's sources left to undo, the COMPOSE_FILE they swapped included."""

    compose_file: str | None = None
    made: list[_sources.Source] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    swapped: bool = False


# ------------------------------------------------------------------------------
# Coloured Formatter
# - Custom logging formatter to add colours based on log level
# ------------------------------------------------------------------------------
class ColouredFormatter(logging.Formatter):
    COLOURS = {
        logging.DEBUG: "\033[36m",
        logging.INFO: "",
        SKIP_LEVEL: "\033[1;33m",
        PASS_LEVEL: "\033[1;32m",
        FAIL_LEVEL: "\033[1;31m",
        logging.WARNING: "\033[33m",
        logging.ERROR: "\033[31m",
        logging.CRITICAL: "\033[35m",
    }

    def format(self, record):
        colour = self.COLOURS.get(record.levelno, "") if sys.stderr.isatty() else ""
        return log_line(
            colour=colour,
            level=record.levelname,
            msg=super().format(record=record),
            name=Path(sys.argv[0]).stem,
            now=datetime.fromtimestamp(timestamp=record.created, tz=timezone.utc),
        )


# ==============================================================================
# Test Markers
# - Helper functions to mark test results and log with appropriate levels
# ==============================================================================


# ------------------------------------------------------------------------------
# Skip Marker
# - Log a skipped test and increment skip count
# ------------------------------------------------------------------------------
def mark_skip(ctx, label):
    LOGGER.log(SKIP_LEVEL, label)
    ctx.skipped += 1


# ------------------------------------------------------------------------------
# Pass Marker
# - Log a passed test and increment pass count
# ------------------------------------------------------------------------------
def mark_pass(ctx, label):
    LOGGER.log(PASS_LEVEL, label)
    ctx.passed += 1


# ------------------------------------------------------------------------------
# Fail Marker
# - Log a failed test and increment fail count
# ------------------------------------------------------------------------------
def mark_fail(ctx, label):
    LOGGER.log(FAIL_LEVEL, label)
    ctx.failed += 1
    ctx.failures.append(label)


# ==============================================================================
# Connection Functions
# - Helpers for making HTTP requests and querying ClickHouse
# ==============================================================================


# ------------------------------------------------------------------------------
# HTTP Get
# - Helper to perform a HTTP GET request and return the response body
# ------------------------------------------------------------------------------
def http_get(url, timeout=5):
    request = Request(url, method="GET")
    with urlopen(request, timeout=timeout) as response:
        return response.read().decode()


# ------------------------------------------------------------------------------
# ClickHouse Query
# - Execute a SQL query against ClickHouse via HTTP and return the result
# ------------------------------------------------------------------------------
def ch_query(sql):
    LOGGER.debug(f"Executing ClickHouse query: `{sql}`")
    data = sql.encode()
    request = Request(CLICKHOUSE_URL, data=data, method="POST")
    request.add_header("X-ClickHouse-User", CLICKHOUSE_USERNAME)
    request.add_header("X-ClickHouse-Key", CLICKHOUSE_PASSWORD)
    try:
        with urlopen(request, timeout=10) as response:
            return response.read().decode().strip()
    except Exception as e:
        LOGGER.debug(f"ClickHouse query failed. Error message: {e}")
        return ""


# ------------------------------------------------------------------------------
# Console Context
# - Verifies the console's certificate by chain and by name, or None over plain
#   http. Raises ConsoleTrustError for a CA bundle that does not load.
# ------------------------------------------------------------------------------
@functools.cache
def console_context():
    return _console_tls.tls_context(environ=os.environ, url=DFE_UI_URL)


# ==============================================================================
# Config Functions
# - Helpers for loading test configuration and extracting fields with defaults
# ==============================================================================


# ------------------------------------------------------------------------------
# Load Config
# - Load test configuration from a YAML file
# ------------------------------------------------------------------------------
def load_config(path):
    with open(path, encoding="utf-8") as config_file:
        return yaml.safe_load(config_file)


# ------------------------------------------------------------------------------
# Get Config
# - Resolves a config value: test_config -> global_config -> DEFAULTS
#   Each tier is searched independently - no merging or combining
# ------------------------------------------------------------------------------
def get_config(
    path, test_config, global_config, default_value=None, required=False, is_list=False
):
    keys = path.split(".") if ("." in path) else [path]
    for config in [test_config, global_config, DEFAULTS]:
        value = config
        for key in keys:
            if isinstance(value, dict) and key in value:
                value = value[key]
            else:
                value = None
                break
        if value is not None:
            if is_list:
                return value if (isinstance(value, list)) else []
            return value
    if default_value is not None:
        return default_value
    if required:
        error(f"Missing required config field '{path}'")
    return [] if (is_list) else None


# ------------------------------------------------------------------------------
# Generate Temporary Loader Config
# - Generates a temporary loader config file with the tests database and table
# ------------------------------------------------------------------------------
def generate_tmp_loader_config(
    *,
    database: str,
    loader_config: str,
    own_tables: Collection[str] = (),
    sources: Iterable[str] = (),
    table: str,
) -> str:
    TMP_DIR.mkdir(parents=True, exist_ok=True)

    with open(PROJECT_DIR / loader_config, encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file)

    config.setdefault("clickhouse", {})["database"] = database
    config.setdefault("routing", {})["default_db"] = database
    config.setdefault("routing", {})["default_table"] = table
    # A test's extra sources land beside main, unless the engine deployed a table for one
    for source in sources:
        if source != TARGET_TABLE and source not in own_tables:
            config["routing"].setdefault("source_to_table", {})[source] = TARGET_TABLE

    generated_path = TMP_DIR / f"loader-{RUN_ID}-{table}.yaml"
    with open(generated_path, "w", encoding="utf-8", newline="\n") as generated_file:
        yaml.safe_dump(config, generated_file, default_flow_style=False)

    LOGGER.debug(f"Generated loader config: '{generated_path}'")
    return str(generated_path.relative_to(PROJECT_DIR))


# ==============================================================================
# Services / Compose Resolution
# - Resolve service_profiles.yaml profiles into compose profiles + DFE service configs
# ==============================================================================

# ------------------------------------------------------------------------------
# Load Services YAML
# - Caches the parsed service_profiles.yaml on first read
# ------------------------------------------------------------------------------
_SERVICES_YAML_CACHE = None


def load_services_yaml():
    global _SERVICES_YAML_CACHE
    if _SERVICES_YAML_CACHE is None:
        if not (SERVICE_PROFILES_FILE.exists()):
            error(f"service_profiles.yaml not found at '{SERVICE_PROFILES_FILE}'")
        with open(SERVICE_PROFILES_FILE, encoding="utf-8") as services_file:
            _SERVICES_YAML_CACHE = yaml.safe_load(services_file)
    return _SERVICES_YAML_CACHE


# ------------------------------------------------------------------------------
# Resolve Services Profile
# - Resolve a service_profiles.yaml profile into (compose_profiles, services_dict)
#   - compose_profiles always includes 'clickhouse'; kafka backend profile + 'kafka-ui' when transport=kafka
#   - services_dict maps {dfe-service: project-relative config path}
# ------------------------------------------------------------------------------
def resolve_services_profile(profile_name, otel=None):
    data = load_services_yaml()
    profiles = data.get("profiles") or {}
    if profile_name not in profiles:
        available = ", ".join(sorted(profiles.keys()))
        error(
            f"Profile '{profile_name}' not found in 'service_profiles.yaml'. Available: {available}"
        )

    profile = profiles[profile_name]
    transport = profile.get("transport", "")
    if transport not in ("kafka", "grpc"):
        error(
            f"Profile '{profile_name}': transport must be 'kafka' or 'grpc', got '{transport}'"
        )

    raw_services = profile.get("services") or {}
    if not (raw_services):
        error(f"Profile '{profile_name}': no services defined")

    compose_profiles = ["clickhouse", SCHEMA_AUTHORITY_PROFILE]
    if transport == "kafka":
        compose_profiles += [KAFKA_BACKEND_PROFILE, KAFKA_UI_PROFILE]

    # Footprint keys from service_profiles.yaml, defaults matching
    # scripts/resolve_profile.py. dfe-engine already starts as the schema
    # authority; `core` adds the UI and the proxy, `otel` the collector, so a
    # complete-stack profile is tested whole. `clickhouse` and `hyperdx` are
    # ignored: the suite owns the warehouse it asserts against and carries no
    # dfe-hyperdx assertions.
    extra_services = []
    if str(profile.get("core", "true")).strip().lower() not in FALSY:
        extra_services += CORE_SURFACE_SERVICES
    if (
        transport == "kafka"
        and str(profile.get("kafbat", "true")).strip().lower() not in FALSY
    ):
        extra_services.append("kafka-ui")
    # The test's own `otel` key wins, then DFE_OTEL_ENABLED, then the profile's key
    if otel is None:
        env_otel = os.environ.get("DFE_OTEL_ENABLED", "").strip()
        otel = env_otel or profile.get("otel", "false")
    if str(otel).strip().lower() not in FALSY:
        compose_profiles.append(OTEL_PROFILE)
        extra_services.append(OTEL_SERVICE)
        # The harness drives compose directly, so it sets what resolve_profile.py
        # would have exported through make.
        os.environ.setdefault(OTEL_ENDPOINT_ENV_VAR, OTEL_BUNDLED_ENDPOINT)

    services = {}
    for svc_name, svc_conf in raw_services.items():
        if svc_name not in KNOWN_DFE_SERVICES:
            error(f"Profile '{profile_name}': unknown service '{svc_name}'")
        if not (isinstance(svc_conf, dict)) or "config_path" not in svc_conf:
            error(
                f"Profile '{profile_name}': service '{svc_name}' missing 'config_path'"
            )
        services[svc_name] = f"config/{svc_conf['config_path']}"

    return compose_profiles, services, extra_services


# ==============================================================================
# Docker Compose Parsing/Setup
# - Docker-compose-wide helpers used for teardown and log dumping
# ==============================================================================


# ------------------------------------------------------------------------------
# Parse Compose Services
# - Returns the list of every service defined in docker-compose.yml
# ------------------------------------------------------------------------------
def parse_compose_services():
    compose_path = PROJECT_DIR / "docker-compose.yml"
    with open(compose_path, encoding="utf-8") as compose_file:
        compose_data = yaml.safe_load(compose_file)
    return list(compose_data.get("services", {}).keys())


# ------------------------------------------------------------------------------
# Shipped Config
# - A config this run generated reaches its container as compose `configs:` content, which compose copies into the container through the daemon's API, so the daemon needs no path to the file. Mounting it by host path fails on a remote DOCKER_HOST, where the daemon creates an empty root-owned directory at the missing path
# ------------------------------------------------------------------------------
def shipped_config_target(*, service: str) -> str:
    return f"{SHIPPED_CONFIG_DIR}/{Path(SERVICE_CONFIG_MOUNTS[service]).name}"


def is_shipped_config(*, path: str) -> bool:
    return (PROJECT_DIR / path).resolve().is_relative_to(TMP_DIR.resolve())


# ------------------------------------------------------------------------------
# Missing Bind Sources
# - Checks the override's own mounts only, never the base file's. The sources a compose volume list names that do not exist here, `src:dst[:mode]` entries with a relative source taken from the project directory. A source not starting with `.`, `/` or `~` is a named volume, which compose creates
# ------------------------------------------------------------------------------
def missing_bind_sources(*, volumes: Iterable[str]) -> list[Path]:
    missing = []
    for volume in volumes:
        name = volume.split(":", 1)[0]
        if not name.startswith((".", "/", "~")):
            continue
        source = Path(name).expanduser()
        path = source if source.is_absolute() else PROJECT_DIR / source
        if not path.exists():
            missing.append(path)
    return missing


# ------------------------------------------------------------------------------
# Generate Compose Override
# - Creates a temp docker-compose override file giving each service its test-specific config
#   services: dict {dfe-service-name: project-relative config path}
# - A committed config is bind-mounted from the checkout, a generated one is shipped as `configs:` content
# ------------------------------------------------------------------------------
def generate_compose_override(
    *,
    engine_environment: Mapping[str, str],
    engine_volumes: Sequence[str],
    rendered_services: Collection[str],
    services: Mapping[str, str],
) -> str:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    override_file = TMP_DIR / f"docker-compose.{RUN_ID}.e2e.yaml"

    content = "services:\n"
    shipped = {}
    binds = list(engine_volumes)
    for svc_name in sorted(services):
        config_command = None
        if is_shipped_config(path=services[svc_name]):
            config_name = f"{svc_name}-e2e-config"
            # Compose interpolates `$` in content, so each one is doubled to arrive as written
            text = (PROJECT_DIR / services[svc_name]).read_text(encoding="utf-8")
            shipped[config_name] = text.replace("$", "$$")
            config_command = shipped_config_target(service=svc_name)
            attach = (
                f"    configs:\n      - source: {config_name}\n"
                f"        target: {config_command}\n"
            )
        else:
            mount = SERVICE_CONFIG_MOUNTS[svc_name]
            binds.append(f"./{services[svc_name]}:{mount}:ro")
            attach = f"    volumes:\n      - ./{services[svc_name]}:{mount}:ro\n"
        if svc_name in rendered_services:
            config_command = _sources.rendered_config(service=svc_name)
        content += f"  {svc_name}:\n{attach}"
        # The one-shot extends the service's compose entry, which this override does not reach
        check = f"  config-check-{svc_name}:\n{attach}"
        if config_command:
            content += f"    command: {json.dumps(obj=['--config', config_command], ensure_ascii=False)}\n"
            check += f"    command: {json.dumps(obj=['--config', config_command, 'config-check'], ensure_ascii=False)}\n"
        content += check
    content += _sources.engine_override(
        environment=engine_environment,
        service=SCHEMA_AUTHORITY_SERVICE,
        volumes=engine_volumes,
    )
    if engine_environment.get("DFE_ENGINE_HYPERDX_ENABLED") == "true":
        content += _sources.engine_override(
            environment=HYPERDX_UI_ENVIRONMENT, service="dfe-ui", volumes=[]
        )
    if shipped:
        content += "configs:\n"
        for config_name, text in sorted(shipped.items()):
            content += f"  {config_name}:\n    content: {json.dumps(obj=text, ensure_ascii=False)}\n"

    missing = missing_bind_sources(volumes=binds)
    if missing:
        error(
            f"Bind mount source missing: {', '.join(str(path) for path in missing)}. "
            "A docker daemon creates an empty root-owned directory at a missing source, "
            "and the service then fails with 'Is a directory'"
        )

    override_file.write_text(content, encoding="utf-8", newline="\n")
    LOGGER.debug(f"Generated compose override: '{override_file}'")
    return str(override_file)


# ==============================================================================
# Docker Stack Lifecycle
# - Starting and stopping the stack, waiting for services to be healthy
# ==============================================================================


# ------------------------------------------------------------------------------
# Filter Build Output
# - Filters Docker build output to show only relevant lines
# ------------------------------------------------------------------------------
def filter_build_output(text):
    if not (text):
        return ""
    output_lines = []

    for line in text.splitlines():
        stripped_line = line.strip()
        if not (stripped_line):
            continue

        # Step Headers: "#N [service stage N/M] CMD"
        if (
            stripped_line.startswith("#")
            and " [" in stripped_line
            and "]" in stripped_line
        ):
            output_lines.append(line)
        # Completion: "DONE", "CACHED", "ERROR"
        elif (
            ("DONE" in stripped_line)
            or ("CACHED" in stripped_line)
            or ("ERROR" in stripped_line)
        ):
            output_lines.append(line)
        # curl/wget Failures
        elif ("curl:" in stripped_line) or ("wget:" in stripped_line):
            output_lines.append(line)
        # Exit Codes from Failed Commands
        elif (stripped_line.startswith("ERROR:")) or (
            "process" in stripped_line
            and "did not complete successfully" in stripped_line
        ):
            output_lines.append(line)
    return "\n".join(output_lines)


# ------------------------------------------------------------------------------
# Build Images
# - Builds DFE service images once on startup
#   dfe_services: iterable of DFE service names (dfe-loader, dfe-receiver, ...)
# ------------------------------------------------------------------------------
def build_images(mode, dfe_services):
    """Build the dev images, or explain why there is nothing to build.

    Not `docker compose build`: no service in either compose file declares a `build:` key, so compose builds nothing and exits 0. The real builder is scripts/build_dev_images.py, which compiles each Rust component from local source and packages it by the component's own Dockerfile.
    """
    dfe_services = sorted(dfe_services)
    if not (dfe_services):
        LOGGER.info("No DFE services to build")
        return

    if mode == "ci":
        # Registry images. `stack_up` pulls them as part of `up`; there is no
        # local build step, and pretending otherwise is what this replaced.
        LOGGER.info(
            f"Mode 'ci': using registry images for {len(dfe_services)} service(s)"
        )
        return

    if len(dfe_services) > 1:
        services_str = f"'{"', '".join(dfe_services[:-1])}' and '{dfe_services[-1]}'"
    else:
        services_str = f"'{dfe_services[0]}'"
    LOGGER.info(f"Building images from local source for {services_str}...")

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    build_result = run_cmd(
        [
            sys.executable,
            str(Path(__file__).resolve().parent / "build_dev_images.py"),
            "--record",
            str(DEV_OVERLAY_FILE),
            *dfe_services,
        ],
        capture=not (LOG_LEVEL == "DEBUG"),
    )
    if build_result.returncode != 0:
        filtered = filter_build_output(build_result.stderr or build_result.stdout or "")
        error(
            f"Docker image build failed: {filtered if (filtered) else (build_result.stderr or build_result.stdout)}"
        )


# ------------------------------------------------------------------------------
# Run Command
# - Runs a subprocess command with logging and error handling
# ------------------------------------------------------------------------------
def run_cmd(args, capture=False, cwd=None):
    """Run a command and hand back the CompletedProcess; callers judge the result.

    `encoding`/`errors` are explicit because `text=True` alone decodes with the
    LOCALE encoding, so one non-UTF-8 byte in captured container output would
    raise UnicodeDecodeError and take down a test run instead of degrading.
    """
    LOGGER.debug(f"Executing command: `$ {' '.join(args)}`...")
    kwargs = {"cwd": cwd or PROJECT_DIR}
    if capture:
        kwargs["capture_output"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
        kwargs["text"] = True
    return subprocess.run(args, **kwargs)


# ------------------------------------------------------------------------------
# Compose Profile Flags
# - The `--profile` flags that enable each compose profile one test runs
# ------------------------------------------------------------------------------
def compose_profile_flags(*, test: TestCase) -> list[str]:
    flags = []
    for profile in test.compose_profiles:
        flags += ["--profile", profile]
    return flags


# ------------------------------------------------------------------------------
# Pull Suite Env
# - Replaces SUITE_ENV_MIRROR with the engine's /app/app-env, copied out through the daemon API so it works the same on a local and a remote DOCKER_HOST
# - Raises SuiteEnvError when the engine has no container or the copy fails, so a file the engine wrote is never read as absent
# ------------------------------------------------------------------------------
class SuiteEnvError(RuntimeError):
    pass


def pull_suite_env() -> None:
    container = container_id(SCHEMA_AUTHORITY_SERVICE)
    if not container:
        raise SuiteEnvError(
            f"'{SCHEMA_AUTHORITY_SERVICE}' has no container to read its env files from"
        )
    rmtree(SUITE_ENV_MIRROR, ignore_errors=True)
    SUITE_ENV_MIRROR.mkdir(parents=True)
    result = run_cmd(
        [
            "docker",
            "cp",
            f"{container}:{_sources.APP_ENV_MOUNT}/.",
            str(SUITE_ENV_MIRROR),
        ],
        capture=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SuiteEnvError(
            f"could not copy {_sources.APP_ENV_MOUNT} out of '{SCHEMA_AUTHORITY_SERVICE}': {detail}"
        )


# ------------------------------------------------------------------------------
# Read Index
# - The sources dfe-engine's instance index lists now, read from a fresh copy of what the engine wrote
# ------------------------------------------------------------------------------
def read_index(*, sources: Sequence[_sources.Source]) -> dict[str, list[str]]:
    pull_suite_env()
    return _sources.indexed(env_dir=SUITE_ENV_MIRROR, sources=sources)


# ------------------------------------------------------------------------------
# Stack Up
# - Starts the Docker stack with the appropriate compose files and profile
# - Returns the `-f` arguments it started the stack from, None on a failure
# ------------------------------------------------------------------------------
def stack_up(mode, test, services):
    LOGGER.info("Starting stack...")
    LOGGER.debug(f"Compose profiles for test '{test.name}':")
    for profile in test.compose_profiles:
        LOGGER.debug(f"  - {profile}")

    # The engine renders over the configs this test's profile commits, not make's
    engine_volumes = (
        _sources.engine_base_volumes(services=test.services) if (test.sources) else []
    ) + [_sources.app_env_volume(env_dir=SUITE_ENV_DIR)]
    override_file = generate_compose_override(
        engine_environment=test.engine_environment,
        engine_volumes=engine_volumes,
        rendered_services=test.rendered_services,
        services=services,
    )

    compose_files = ["-f", "docker-compose.yml"]
    if mode not in MODES:
        error(f"Unknown mode: '{mode}'. Supported modes: '{MODES}'")
    elif mode == "dev" and DEV_OVERLAY_FILE.exists():
        compose_files += ["-f", str(DEV_OVERLAY_FILE)]

    for extra in os.environ.get(EXTRA_COMPOSE_FILES_ENV_VAR, "").split(os.pathsep):
        if extra.strip():
            compose_files += ["-f", extra.strip()]
    compose_files += ["-f", override_file]
    env_override = TMP_DIR / f"docker-compose.{RUN_ID}.env.yaml"
    env_override.write_text(
        _sources.suite_env_override(
            compose_text=(PROJECT_DIR / "docker-compose.yml").read_text(
                encoding="utf-8"
            ),
            env_dir=SUITE_ENV_MIRROR,
        ),
        encoding="utf-8",
        newline="\n",
    )
    compose_files += ["-f", str(env_override)]

    # Kafka first: dfe-engine on Kafka stays unready until the broker holds its dead-letter topics.
    # The loader fails on startup if no matching topics exist on the broker.
    has_kafka = KAFKA_BACKEND_PROFILE in test.compose_profiles
    if has_kafka and test.expected_topics:
        infra_cmd = (
            ["docker", "compose"]
            + compose_files
            + [
                "--profile",
                "clickhouse",
                "--profile",
                KAFKA_BACKEND_PROFILE,
                "--profile",
                KAFKA_UI_PROFILE,
            ]
        )
        infra_up = infra_cmd + ["up", "-d"]

        LOGGER.info("Preparing 'Kafka' service...")
        infra_result = run_cmd(infra_up, capture=not (LOG_LEVEL == "DEBUG"))
        if infra_result.returncode != 0:
            filtered = filter_build_output(
                infra_result.stderr or infra_result.stdout or ""
            )
            LOGGER.error(
                f"'Kafka' infrastructure failed to start: {filtered if (filtered) else (infra_result.stderr or infra_result.stdout)}"
            )
            return None

        # Named services, never the whole profile: `--wait` counts an EXITED
        # container as a failure even on exit 0, and topic-init is a one-shot.
        # docs/testing.md#the-e2e-suite-runs-one-stack-per-test
        LOGGER.debug("Waiting for 'Kafka' to be healthy...")
        wait_cmd = (
            ["docker", "compose"]
            + compose_files
            + [
                "--profile",
                "clickhouse",
                "--profile",
                KAFKA_BACKEND_PROFILE,
                "up",
                "--wait",
                "--wait-timeout",
                "60",
                "-d",
                "clickhouse",
                KAFKA_SERVICE,
            ]
        )
        wait_result = run_cmd(wait_cmd, capture=not (LOG_LEVEL == "DEBUG"))
        if wait_result.returncode != 0:
            detail = (wait_result.stderr or wait_result.stdout or "").strip()
            LOGGER.error(
                f"'Kafka' broker not healthy within timeout{f': {detail}' if detail else ''}"
            )
            return None
        LOGGER.debug("'Kafka' is healthy")

        clean_topics(test.expected_topics)
        if not (create_topics(test.expected_topics)):
            return None

    # dfe-engine must be healthy before the DFE services start, else the loader dead-letters records it has no schema for yet
    LOGGER.info("Preparing schema authority (ClickHouse + dfe-engine)...")
    authority_up = (
        ["docker", "compose"]
        + compose_files
        + [
            "--profile",
            "clickhouse",
            "--profile",
            SCHEMA_AUTHORITY_PROFILE,
            "up",
            "-d",
            "clickhouse",
            SCHEMA_AUTHORITY_SERVICE,
        ]
    )
    authority_result = run_cmd(authority_up, capture=not (LOG_LEVEL == "DEBUG"))
    if authority_result.returncode != 0:
        filtered = filter_build_output(
            authority_result.stderr or authority_result.stdout or ""
        )
        LOGGER.error(
            f"Schema authority failed to start: {filtered if (filtered) else (authority_result.stderr or authority_result.stdout)}"
        )
        return None
    if not (
        wait_for_service(
            "dfe-engine", DFE_ENGINE_HEALTH_URL, max_attempts=ENGINE_READY_ATTEMPTS
        )
    ):
        return None

    try:
        pull_suite_env()
    except SuiteEnvError as problem:
        LOGGER.error(f"Apps cannot read the custom keys the engine wrote: {problem}")
        return None

    base_cmd = ["docker", "compose"] + compose_files + compose_profile_flags(test=test)
    up_args = base_cmd + ["up", "-d"] + sorted(set(services) | set(test.extra_services))

    up_result = run_cmd(up_args, capture=not (LOG_LEVEL == "DEBUG"))
    if up_result.returncode != 0:
        filtered = filter_build_output(up_result.stderr or up_result.stdout or "")
        LOGGER.error(
            f"Docker compose up failed: {filtered if (filtered) else (up_result.stderr or up_result.stdout)}"
        )
        return None
    return compose_files


# ------------------------------------------------------------------------------
# Stack Is Up
# - Checks if the stack is up
# ------------------------------------------------------------------------------
def stack_is_up():
    base_cmd = ["docker", "compose", "ps"]
    result = run_cmd(base_cmd, capture=not (LOG_LEVEL == "DEBUG"))
    if result.stdout is None:
        return result.returncode == 0
    return result.returncode == 0 and "Up" in result.stdout


# ------------------------------------------------------------------------------
# Stack Down
# - Stops the Docker stack
# ------------------------------------------------------------------------------
def stack_down(keep_services=None):
    # `down` skips a service whose profile is off, and the apps inherit theirs through `extends`
    base_cmd = ["docker", "compose", "--profile", "*"]

    if keep_services:
        all_services = set(parse_compose_services())
        stop_services = [
            service for service in all_services if (service not in keep_services)
        ]

        if not (stop_services):
            LOGGER.info(
                "All running services are in persistent_services, skipping teardown"
            )
            return

        if len(keep_services) > 1:
            keep_services_str = (
                f"{', '.join(keep_services[:-1])} and {keep_services[-1]}"
            )
        else:
            keep_services_str = keep_services[0]
        LOGGER.info(f"Stopping services (keeping {keep_services_str})...")
        stop_args = base_cmd + ["stop"] + stop_services
        run_cmd(stop_args, capture=not (LOG_LEVEL == "DEBUG"))
        rm_args = base_cmd + ["rm", "-f"] + stop_services
        run_cmd(rm_args, capture=not (LOG_LEVEL == "DEBUG"))
    else:
        LOGGER.info("Stopping stack...")
        down_args = base_cmd + ["down", "--remove-orphans"]
        run_cmd(down_args, capture=not (LOG_LEVEL == "DEBUG"))


# ------------------------------------------------------------------------------
# Dump Logs
# - Dumps recent logs from all containers in the stack for debugging purposes
# ------------------------------------------------------------------------------
def dump_logs():
    logs_args = ["docker", "compose", "--profile", "*", "logs", "--tail=50"]

    if LOG_LEVEL == "DEBUG":
        print("--------------- CONTAINER LOGS (50 TAIL LOGS) --------------")
        run_cmd(logs_args, capture=(not (LOG_LEVEL == "DEBUG")))
        print("------------------------- END LOGS -------------------------")


# ------------------------------------------------------------------------------
# Container Id
# - The container one service runs as in THIS compose project, stopped or not,
#   or empty when the project has none
# ------------------------------------------------------------------------------
def container_id(service):
    result = run_cmd(
        ["docker", "compose", "--profile", "*", "ps", "--all", "--quiet", service],
        capture=True,
    )
    ids = (result.stdout or "").split()
    return ids[0] if (result.returncode == 0 and ids) else ""


# ------------------------------------------------------------------------------
# Project Containers
# - Every service container in THIS compose project, stopped or not, as
#   _stack_state reads them, or None when docker could not say
# ------------------------------------------------------------------------------
def project_containers():
    listed = run_cmd(
        ["docker", "compose", "--profile", "*", "ps", "--all", "--quiet"], capture=True
    )
    if listed.returncode != 0:
        LOGGER.error(f"Could not list this project's containers: {listed.stderr}")
        return None
    ids = (listed.stdout or "").split()
    if not (ids):
        return []
    inspected = run_cmd(["docker", "inspect", *ids], capture=True)
    if inspected.returncode != 0:
        LOGGER.error(f"Could not inspect this project's containers: {inspected.stderr}")
        return None
    try:
        return _stack_state.containers(json.loads(inspected.stdout or "[]"))
    except ValueError:
        LOGGER.error(f"Could not inspect this project's containers: {inspected.stderr}")
        return None


# ------------------------------------------------------------------------------
# Running Engine Environment
# - The running dfe-engine's environment, empty when none runs
# ------------------------------------------------------------------------------
def running_engine_environment() -> dict[str, str]:
    listed = run_cmd(
        [
            "docker",
            "compose",
            "--profile",
            "*",
            "ps",
            "--quiet",
            SCHEMA_AUTHORITY_SERVICE,
        ],
        capture=True,
    )
    ids = (listed.stdout or "").split()
    if (listed.returncode != 0) or (not (ids)):
        return {}
    inspected = run_cmd(
        ["docker", "inspect", "--format", "{{json .Config.Env}}", ids[0]], capture=True
    )
    try:
        pairs = json.loads(inspected.stdout or "[]")
    except ValueError:
        return {}
    return dict(pair.partition("=")[::2] for pair in pairs)


# ------------------------------------------------------------------------------
# Wait Settled
# - Polls until one service is back as it was found: running and healthy, or a
#   one-shot that has finished, or the deadline passes
# ------------------------------------------------------------------------------
def wait_settled(container, deadline):
    while True:
        state = container_state(container.service)
        if state and container.running:
            if state.status == "running" and state.health in ("healthy", ""):
                return
        elif state and state.status != "running":
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(2)


# ------------------------------------------------------------------------------
# Restore Compose
# - Runs one compose command for a restore, from the directory and environment
#   the services it names were started with
# ------------------------------------------------------------------------------
def restore_compose(restore, command):
    return subprocess.run(
        command,
        cwd=restore.working_dir or PROJECT_DIR,
        env=FOUND_ENVIRON,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# ------------------------------------------------------------------------------
# Restore Profiles
# - The restore narrowed to the services the files it came from still define,
#   and the profiles those belong to, read from those files
# - The restore as given, None and compose's error when the files do not resolve
# ------------------------------------------------------------------------------
def restore_profiles(restore):
    config = restore_compose(restore, restore.config())
    try:
        model = json.loads(config.stdout) if (config.returncode == 0) else None
    except ValueError:
        model = None
    if model is None:
        return restore, None, config.stderr.strip()
    narrowed = _stack_state.still_defined(restore, model)
    return narrowed, _stack_state.profiles_of(model, narrowed.services), ""


# ------------------------------------------------------------------------------
# Expected Hashes
# - The config hash each service this run found gets from the compose files and
#   environment it was started with, read before anything is stopped
# - A container keeps the hash it was created with after its .env or compose
#   files move on, and any `up` recreates it on theirs, so the end of the run is
#   held to these
# - Files that do not resolve end the run before anything stops
# - Only the services the files still define, the ones put_back starts
# ------------------------------------------------------------------------------
def expected_hashes(found):
    expected = {}
    for found_restore in _stack_state.restores(found, exists=os.path.exists):
        restore, profiles, problem = restore_profiles(found_restore)
        if profiles is None:
            error(
                msg=f"compose cannot resolve the files {', '.join(restore.services)} came from, so nothing was stopped. Run the suite with the make flags the stack was started with, such as LIVE_UI=1: {problem}"
            )
        hashed = restore_compose(restore, restore.hashes(profiles))
        if hashed.returncode == 0:
            expected |= _stack_state.config_hashes(hashed.stdout, restore.services)
            continue
        LOGGER.warning(
            f"Could not read the config {', '.join(restore.services)} get from "
            f"their files, so each is held to its running container: {(hashed.stderr or '').strip()}"
        )
    stale = _stack_state.stale(found, expected)
    if stale:
        LOGGER.warning(
            "Found on a config other than its compose files and environment give "
            "now, so it comes back on theirs:"
        )
        for line in stale:
            LOGGER.warning(f"    {line}")
    return expected


# ------------------------------------------------------------------------------
# Found Project
# - The compose project the found stack resolves to
# ------------------------------------------------------------------------------
def found_project():
    result = run_cmd(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "config",
            "--no-interpolate",
            "--format",
            "json",
        ],
        capture=True,
    )
    try:
        name = json.loads(result.stdout or "{}").get("name", "")
    except ValueError:
        name = ""
    if (result.returncode != 0) or not (name):
        error(
            msg=f"compose could not name this checkout's project, so nothing was stopped: {(result.stderr or '').strip()}"
        )
    return name


# ------------------------------------------------------------------------------
# Isolate Suite
# - Test stacks get a project of their own, as their topic deletes would erase the found broker's records
# ------------------------------------------------------------------------------
def isolate_suite(project):
    # Group-writable and setgid: the engine writes here as UID 1000 through the make user's group.
    SUITE_ENV_DIR.mkdir(parents=True, exist_ok=True)
    SUITE_ENV_DIR.chmod(0o2770)
    taken = daemon_subnets() if os.environ.get("DFE_NETWORK_SUBNET", "").strip() else []
    os.environ.update(
        _stack_state.suite_environ(os.environ, project=project, taken=taken)
    )
    # env/engine.env belongs to the found stack, so a password rotated on a test engine stays in memory.
    post.RECORD_ROTATION = False
    suite_project = os.environ["COMPOSE_PROJECT_NAME"]
    LOGGER.info(f"Test stacks run as compose project '{suite_project}'")
    return suite_project


# ------------------------------------------------------------------------------
# Daemon Subnets
# - The IPv4 subnets every network on the daemon holds, none when docker cannot list them
# ------------------------------------------------------------------------------
def daemon_subnets():
    listing = run_cmd(args=["docker", "network", "ls", "-q"], capture=True)
    ids = (listing.stdout or "").split()
    if (listing.returncode != 0) or not (ids):
        LOGGER.warning(
            "docker listed no networks, so the suite's subnet is checked against none"
        )
        return []
    inspected = run_cmd(args=["docker", "network", "inspect", *ids], capture=True)
    return _stack_state.network_subnets(inspected.stdout or "")


# ------------------------------------------------------------------------------
# End Isolation
# - Points `docker compose` back at the found project
# ------------------------------------------------------------------------------
def end_isolation():
    post.RECORD_ROTATION = True
    for key in ("COMPOSE_PROJECT_NAME", "DFE_CONTAINER_PREFIX"):
        if key in FOUND_ENVIRON:
            os.environ[key] = FOUND_ENVIRON[key]
        else:
            os.environ.pop(key, None)


# ------------------------------------------------------------------------------
# Foreign Suite Project
# - Why the named project is not this checkout's suite to remove, empty when it
#   is or when docker holds nothing under the name
# ------------------------------------------------------------------------------
def foreign_suite_project(suite_project):
    label = f"label={_stack_state.PROJECT_LABEL}={suite_project}"
    owner = f'{{{{.Label "{_stack_state.WORKING_DIR_LABEL}"}}}}'
    containers = run_cmd(
        ["docker", "ps", "--all", "--filter", label, "--format", owner], capture=True
    )
    volumes = run_cmd(
        ["docker", "volume", "ls", "--quiet", "--filter", label], capture=True
    )
    if containers.returncode != 0 or volumes.returncode != 0:
        return "docker could not list what it holds"
    owners = set(containers.stdout.splitlines())
    if owners - {str(PROJECT_DIR)}:
        return "it has containers started from another directory"
    if not (owners) and not (volumes.stdout.split()):
        return ""
    try:
        recorded = SUITE_PROJECT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        recorded = ""
    return "" if recorded == suite_project else "no suite run here made it"


# ------------------------------------------------------------------------------
# Suite Down
# - Removes the suite's project and its volumes, named so it never reaches the found one
# ------------------------------------------------------------------------------
def suite_down(suite_project):
    LOGGER.info(f"Removing compose project '{suite_project}' and its volumes...")
    result = run_cmd(
        [
            "docker",
            "compose",
            "--project-name",
            suite_project,
            "--profile",
            "*",
            "down",
            "--volumes",
            "--remove-orphans",
        ],
        capture=not (LOG_LEVEL == "DEBUG"),
    )
    if result.returncode != 0:
        LOGGER.warning(
            f"Compose project '{suite_project}' was not removed: {(result.stderr or result.stdout or '').strip()}"
        )
        return
    SUITE_PROJECT_FILE.unlink(missing_ok=True)


# ------------------------------------------------------------------------------
# Put Back
# - Leaves the project as the run found it: the test stack down, then each service
#   that was running, or had run to completion, started again from the compose
#   files, project and environment it was started with, and checked against the
#   config hash those gave it when the run found it
# - A service those files no longer define stays down, as a deleted source's
#   instance does once its fragment is gone
# ------------------------------------------------------------------------------
def put_back(ctx, found, expected, suite_project):
    print()
    if suite_project:
        suite_down(suite_project)
    end_isolation()

    left_out = set()
    for found_restore in _stack_state.restores(found, exists=os.path.exists):
        restore, profiles, problem = restore_profiles(found_restore)
        LOGGER.info(
            f"Starting the {len(restore.services)} service(s) this run found, from "
            f"{len(restore.config_files)} compose file(s)..."
        )
        if restore.missing:
            LOGGER.warning(
                f"    Left out, as they no longer exist: {', '.join(restore.missing)}"
            )
        if restore.undefined:
            LOGGER.warning(
                "    Left out, as its files no longer define it: "
                f"{', '.join(restore.undefined)}"
            )
            left_out.update(restore.undefined)
        if profiles is None:
            mark_fail(
                ctx,
                "the services this run found are not started again: compose could "
                f"not resolve the files they came from: {problem}",
            )
            continue
        # An `up` naming no service starts every service its files define.
        if not (restore.services):
            continue
        result = restore_compose(restore, restore.command(profiles))
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            mark_fail(ctx, f"the services this run found did not start again: {detail}")

    restored = [container for container in found if container.service not in left_out]
    deadline = time.monotonic() + RESTORE_TIMEOUT_SECONDS
    for container in restored:
        if container.restored:
            wait_settled(container, deadline)

    after = project_containers()
    problems = (
        ["the project could not be read back"]
        if (after is None)
        else _stack_state.differences(found, after, expected, left_out)
    )
    running = sum(1 for container in restored if container.running)
    completed = sum(1 for container in restored if container.run_to_completion)
    if problems:
        mark_fail(ctx, f"the stack is not as this run found it: {'; '.join(problems)}")
    elif running or completed:
        mark_pass(
            ctx,
            f"the stack is as this run found it: {running} service(s) running and "
            f"{completed} one-shot(s) completed, each on the config its files gave "
            "when the run started",
        )
    elif left_out:
        mark_pass(
            ctx,
            "this run found only services their files no longer define, and leaves none",
        )
    else:
        mark_pass(ctx, "this run found no stack running and leaves none")


# ------------------------------------------------------------------------------
# Report Unready Service
# - Dumps what a timed-out service was actually doing, before teardown removes it
#
#   A bare timeout cannot distinguish the three states it might have been in: no
#   container, a container whose port is published but not yet listening, or a
#   process that is running and not answering. They call for different fixes, and
#   the container is gone by the time anyone reads the failure.
#
#   The container is looked up through compose, never by name: names are
#   daemon-wide, so a bare one reaches whichever stack on the host owns it.
# ------------------------------------------------------------------------------
def report_unready(name):
    container = container_id(name)
    if not (container):
        LOGGER.error(f"    '{name}' container: not found in this compose project")
        return
    inspect = run_cmd(
        [
            "docker",
            "inspect",
            "-f",
            "status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} restarts={{.RestartCount}}",
            container,
        ],
        capture=True,
    )
    state = (inspect.stdout or inspect.stderr or "").strip()
    LOGGER.error(f"    '{name}' container: {state or 'not found'}")
    if inspect.returncode != 0:
        return

    health = run_cmd(
        [
            "docker",
            "inspect",
            "-f",
            "{{range .State.Health.Log}}{{.ExitCode}} {{.Output}}{{end}}",
            container,
        ],
        capture=True,
    )
    if (health.stdout or "").strip():
        LOGGER.error(f"    '{name}' healthcheck log: {health.stdout.strip()[:400]}")

    logs = run_cmd(["docker", "logs", "--tail", "20", container], capture=True)
    tail = ((logs.stdout or "") + (logs.stderr or "")).strip()
    if tail:
        LOGGER.error(f"    '{name}' last lines:\n{tail[-2000:]}")


# ------------------------------------------------------------------------------
# Wait For Service
# - Waits for a service to become healthy by polling its endpoint
# ------------------------------------------------------------------------------
def wait_for_service(name, url, max_attempts=30):
    LOGGER.info(f"Waiting for '{name}' at '{url}'...")
    time.sleep(READY_POLL_SECONDS)
    for attempt in range(1, max_attempts + 1):
        try:
            http_get(url, timeout=3)
            LOGGER.info(
                f"'{name}' ready after {attempt} attempt{'s' if (attempt > 1) else ''}"
            )
            return True
        except Exception:
            LOGGER.debug(
                f"    Attempt {attempt}/{max_attempts}: '{name}' not ready, retrying in {READY_POLL_SECONDS}s..."
            )
            time.sleep(READY_POLL_SECONDS)
    LOGGER.error(
        f"'{name}' not ready after {max_attempts} attempt{'s' if (attempt > 1) else ''}"
    )
    if name.startswith("dfe-"):
        report_unready(name)
    return False


# ------------------------------------------------------------------------------
# Wait For Stack
# - Waits for all required services in the stack to become healthy
# ------------------------------------------------------------------------------
def wait_for_stack(services):
    """Wait for ClickHouse (always) and each DFE service in `services` to be healthy."""
    health_map = {
        "dfe-archiver": ("dfe-archiver", DFE_ARCHIVER_HEALTH_URL),
        "dfe-loader": ("dfe-loader", DFE_LOADER_HEALTH_URL),
        "dfe-receiver": ("dfe-receiver", DFE_RECEIVER_HEALTH_URL),
    }

    required_services = {"ClickHouse": f"{CLICKHOUSE_URL}/ping"}
    for svc_name in services:
        if svc_name in health_map:
            name, url = health_map[svc_name]
            required_services[name] = url

    for name, url in required_services.items():
        if not (wait_for_service(name, url)):
            return False
    return True


# ------------------------------------------------------------------------------
# Verify Config Mounts
# - Each DFE service's process runs `--config` on the file this test mounts or ships for it, or the one dfe-engine renders for a service that reads its render, read off `docker inspect`. The mount alone proves nothing: an inherited DFE_*_CONFIG_FILE runs the service on another file beside it.
# ------------------------------------------------------------------------------
def verify_config_mounts(ctx, test, services):
    verified = True
    for service in sorted(test.services):
        want = SERVICE_CONFIG_MOUNTS[service]
        what = "the file this test mounts"
        if is_shipped_config(path=services[service]):
            want = shipped_config_target(service=service)
            what = "the file this test ships"
        if service in test.rendered_services:
            want = _sources.rendered_config(service=service)
            what = "the file dfe-engine renders for it"
        container = container_id(service)
        result = (
            run_cmd(["docker", "inspect", container], capture=True)
            if (container)
            else None
        )
        try:
            documents = json.loads(result.stdout or "[]") if (result) else []
        except ValueError:
            documents = []
        if not (documents):
            mark_fail(ctx, f"[{test.name}] '{service}' has no container to inspect")
            verified = False
            continue
        got = _config_argument(args=documents[0].get("Args") or [])
        if got == want:
            mark_pass(ctx, f"[{test.name}] '{service}' runs --config {got}")
        else:
            mark_fail(
                ctx,
                f"[{test.name}] '{service}' runs --config {got or 'nothing'}, not "
                f"{what} at {want!r}",
            )
            verified = False
    return verified


# ==============================================================================
# Data Helpers
# - Functions for preparing test data, sending events, and verifying results
# ==============================================================================


# ---------------------------------------------------------------------------
# Send Events
# - Reads events from a file and sends to the receiver, with no token: the
#   receiver here reads its mounted config, which sets no auth, so it takes
#   a send without one and never enforces an ingest credential
# ---------------------------------------------------------------------------
def send_events(ctx, test_name, marker, data_file_name, database, table, ingest_url):
    data_file_path = PROJECT_DIR / data_file_name
    if not (data_file_path.exists()):
        error(f"Data file '{data_file_path}' could not be found", test_name)

    events = data_file_path.read_text(encoding="utf-8").splitlines()
    num_events = len(events)

    LOGGER.info(
        f"Sending {num_events} events to '{ingest_url}' ({SEND_WORKERS} at a time)..."
    )
    LOGGER.debug(f"Marker: '{marker}'")

    bodies = []
    for line in events:
        event = json.loads(line)
        event["_source"] = table
        event["_tags"] = {"marker": marker, "test_name": test_name}
        bodies.append(json.dumps(event, separators=(",", ":")))

    send_errors = 0
    for body, status in zip(
        bodies,
        post_all(bodies=bodies, url=ingest_url, workers=SEND_WORKERS),
        strict=True,
    ):
        if status < 200 or status >= 300:
            LOGGER.debug(f"Response code '{status}' received for '{body}'")
            send_errors += 1
    ctx.total_sent = len(bodies)

    LOGGER.info(f"Sent {ctx.total_sent} events (errors = {send_errors})")

    if send_errors == 0:
        mark_pass(
            ctx,
            f"[{test_name}] All {ctx.total_sent} ingest requests successful (200 response codes)",
        )
    else:
        mark_fail(
            ctx,
            f"[{test_name}] {send_errors}/{ctx.total_sent} ingest requests failed (non-200 response codes)",
        )


# ---------------------------------------------------------------------------
# ClickHouse Row Count
# - Returns the current row count of a table (0 if it cannot be read)
# ---------------------------------------------------------------------------
def ch_count(database, table):
    raw = ch_query(f"SELECT count() FROM {database}.{table}")
    try:
        return int(raw.strip())
    except (ValueError, AttributeError):
        return 0


# ---------------------------------------------------------------------------
# ClickHouse Marker Count
# - Counts rows carrying THIS run's marker.
#
#   The landing table is shared and persistent (clickhouse is in
#   persistent_services), so a bare count-delta cannot tell our rows from a
#   concurrent writer's, a retry's, or a previous run's. Every event is already
#   stamped with a unique marker in send_events; this is what reads it back.
#
#   The marker lands in the _tags map. Which column that becomes is the engine's
#   business, not ours, so this asks ClickHouse where it is rather than hardcoding
#   a schema this repo does not own - and returns None (not 0) when the column
#   cannot be found, so "I could not check" stays distinguishable from "nothing
#   arrived".
# ---------------------------------------------------------------------------
def ch_marker_count(database, table, marker):
    # Shared with the power-on self test (scripts/post.py) via _pipeline. The
    # subtlety it encapsulates -- that a fallback expression which RUNS is not
    # one that WORKS, so a clean 0 can mean "cannot read markers" rather than
    # "nothing arrived" -- is exactly the kind of thing that must not exist in
    # two places and drift.
    return _ch_marker_count(database, table, marker, debug=LOGGER.debug)


# ---------------------------------------------------------------------------
# Verify Table
# - Confirms `expected` new rows landed in the engine-provisioned landing table
#
#   Two assertions, deliberately not one. The count delta proves the right VOLUME
#   arrived; the marker proves the rows are OURS. A delta alone passes when
#   somebody else's rows make up the numbers, which on a shared persistent table
#   is not hypothetical.
# ---------------------------------------------------------------------------
def verify_table(
    ctx, test_name, database, table, baseline, expected, marker, max_attempts=12
):
    target = baseline + expected
    LOGGER.info(
        f"Verifying {expected} new rows in ClickHouse table '{database}.{table}' (baseline {baseline})..."
    )
    time.sleep(3)

    actual = baseline
    matched = None
    for attempt in range(1, max_attempts + 1):
        actual = ch_count(database, table)
        matched = ch_marker_count(database, table, marker)
        got = actual - baseline
        if actual >= target and (matched is None or matched >= expected):
            LOGGER.info(f"    Attempt {attempt}/{max_attempts}: got +{got}/{expected}")
            break
        LOGGER.info(
            f"    Attempt {attempt}/{max_attempts}: got +{got}/{expected} (marker matches: {matched}), retrying in 5s..."
        )
        time.sleep(5)

    got = actual - baseline
    if actual >= target:
        mark_pass(ctx, f"[{test_name}] '{database}.{table}': +{got}/{expected} rows")
    else:
        mark_fail(
            ctx, f"[{test_name}] '{database}.{table}': expected +{expected}, got +{got}"
        )

    # A missing marker column is reported, never silently passed. If it cannot be
    # located the delta check is all we have, and the run should say so rather
    # than imply a stronger guarantee than it verified.
    if matched is None:
        mark_skip(
            ctx,
            f"[{test_name}] marker column not found in '{database}.{table}' - only the row-count delta was verified",
        )
    elif matched >= expected:
        mark_pass(
            ctx,
            f"[{test_name}] '{database}.{table}': {matched}/{expected} rows carry this run's marker",
        )
    else:
        mark_fail(
            ctx,
            f"[{test_name}] '{database}.{table}': expected {expected} rows with marker '{marker}', got {matched}",
        )


# ---------------------------------------------------------------------------
# Kafka Topic Commands
# - Backend-aware topic ops. The broker service name AND the CLI both differ by
#   backend: redpanda ships `rpk`, Apache Kafka ships kafka-topics.sh. Each is
#   execed inside the running broker service (KAFKA_SERVICE) and addresses the
#   in-network alias 'kafka:9092'. Mirrors scripts/resolve_profile.py.
# ---------------------------------------------------------------------------
def _topic_exec_base():
    return ["docker", "compose", "exec", "-T", KAFKA_SERVICE]


def _topic_create_cmd(topic):
    if KAFKA_BACKEND == "apache":
        return _topic_exec_base() + [
            "/opt/kafka/bin/kafka-topics.sh",
            "--bootstrap-server",
            KAFKA_BOOTSTRAP,
            "--create",
            "--if-not-exists",
            "--topic",
            topic,
            "--partitions",
            "1",
            "--replication-factor",
            "1",
        ]
    return _topic_exec_base() + [
        "rpk",
        "topic",
        "create",
        topic,
        "--partitions",
        "1",
        "--replicas",
        "1",
        "-X",
        f"brokers={KAFKA_BOOTSTRAP}",
    ]


def _topic_delete_cmd(topic):
    if KAFKA_BACKEND == "apache":
        return _topic_exec_base() + [
            "/opt/kafka/bin/kafka-topics.sh",
            "--bootstrap-server",
            KAFKA_BOOTSTRAP,
            "--delete",
            "--if-exists",
            "--topic",
            topic,
        ]
    return _topic_exec_base() + [
        "rpk",
        "topic",
        "delete",
        topic,
        "-X",
        f"brokers={KAFKA_BOOTSTRAP}",
    ]


def _topic_list_cmd():
    if KAFKA_BACKEND == "apache":
        return _topic_exec_base() + [
            "/opt/kafka/bin/kafka-topics.sh",
            "--bootstrap-server",
            KAFKA_BOOTSTRAP,
            "--list",
        ]
    return _topic_exec_base() + [
        "rpk",
        "topic",
        "list",
        "-X",
        f"brokers={KAFKA_BOOTSTRAP}",
    ]


def _parse_topic_list(stdout):
    # kafka-topics.sh --list prints one topic per line; rpk topic list prints a
    # table with a 'NAME PARTITIONS REPLICAS' header, so take the first column
    # and drop that header row.
    topics = []
    for line in (stdout or "").splitlines():
        parts = line.split()
        if not (parts):
            continue
        if parts[0] == "NAME":
            continue
        topics.append(parts[0])
    return topics


# ---------------------------------------------------------------------------
# Suppressing Topics
# - Expands a topic list with the siblings that would SUPPRESS it on the broker
#
#   A `<base>_load` topic removes `<base>_land` from the loader's subscription,
#   and broker volumes outlive containers, so the sibling is deleted per run and
#   never re-created. docs/testing.md#the-e2e-suite-runs-one-stack-per-test
# ---------------------------------------------------------------------------
KAFKA_SUPPRESSION_PAIRS = (("_land", "_load"),)


def suppressing_topics(expected_topics):
    extra = []
    for topic in expected_topics or []:
        if not (topic):
            continue
        for suppressed_suffix, preferred_suffix in KAFKA_SUPPRESSION_PAIRS:
            if topic.endswith(suppressed_suffix):
                base = topic[: -len(suppressed_suffix)]
                sibling = f"{base}{preferred_suffix}"
                if sibling not in expected_topics and sibling not in extra:
                    extra.append(sibling)
    return extra


# ---------------------------------------------------------------------------
# Create Topics
# - Pre-creates expected Kafka topics before dfe-loader starts consuming
# ---------------------------------------------------------------------------
def clean_topics(expected_topics):
    if not (expected_topics):
        return True

    delete_topics = list(expected_topics) + suppressing_topics(expected_topics)
    topics_label = f"{'s' if (len(delete_topics) > 1) else ''}"
    LOGGER.debug(f"Cleaning {len(delete_topics)} 'Kafka' topic{topics_label}...")
    for topic in delete_topics:
        if not (topic):
            continue
        LOGGER.debug(f"Deleting topic: '{topic}'...")
        result = run_cmd(_topic_delete_cmd(topic), capture=True)
        if result.returncode != 0:
            # A suppressing sibling usually does NOT exist, and "not found" is the
            # expected answer for it -- so this stays a debug line rather than a
            # warning that cries wolf on every clean run.
            LOGGER.debug(
                f"Could not delete topic '{topic}' (may not exist): {result.stderr or result.stdout}"
            )
    LOGGER.debug(f"{len(delete_topics)} topic{topics_label} cleaned")
    return True


# ---------------------------------------------------------------------------
# Create Topics
# - Pre-creates expected Kafka topics before dfe-loader starts consuming
# ---------------------------------------------------------------------------
def create_topics(expected_topics):
    if not (expected_topics):
        return True

    LOGGER.debug(
        f"Creating {len(expected_topics)} 'Kafka' topic{'s' if (len(expected_topics) > 1) else ''}..."
    )
    for topic in expected_topics:
        if not (topic):
            continue
        LOGGER.debug(f"Creating topic: '{topic}'...")
        result = run_cmd(_topic_create_cmd(topic), capture=True)
        if result.returncode != 0:
            LOGGER.error(
                f"Failed to create topic '{topic}': {result.stderr or result.stdout}"
            )
            return False
    LOGGER.debug(
        f"{len(expected_topics)} topic{'s' if (len(expected_topics) > 1) else ''} created"
    )
    return True


# ---------------------------------------------------------------------------
# Verify Topics
# - Checks if the expected Kafka topics exist in the Kafka container
# ---------------------------------------------------------------------------
def verify_topics(ctx, test_name, expected_topics):
    LOGGER.info("Verifying 'Kafka' topics...")

    result = run_cmd(_topic_list_cmd(), capture=True)
    topics = _parse_topic_list(result.stdout) if (result.returncode == 0) else []

    for topic in expected_topics:
        if not (topic):
            continue
        if topic in topics:
            mark_pass(ctx, f"[{test_name}] 'Kafka' topic '{topic}' exists")
        else:
            mark_fail(ctx, f"[{test_name}] 'Kafka' topic '{topic}' not found")


# ---------------------------------------------------------------------------
# Archive Targets
# - {archiver service: container directory} for every archiver this test's
#   records reach: it subscribes to the test's landing topic and archives to a
#   file:// destination
# ---------------------------------------------------------------------------
def archive_targets(test, services):
    landing = f"{test.table}_land"
    targets = {}
    for service, config_path in sorted(services.items()):
        if not (service.startswith("dfe-archiver")):
            continue
        with open(PROJECT_DIR / config_path, encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        topics = (config.get("kafka") or {}).get("topics") or []
        destination = str((config.get("archive") or {}).get("destination", ""))
        # An archiver that names no topics discovers every one, the landing topic included
        reads_landing = (not (topics)) or (landing in topics)
        if reads_landing and destination.startswith("file://"):
            targets[service] = destination[len("file://") :]
    return targets


# {path: bytes} under a service's directory, {} if absent
def container_contents(*, directory, service):
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / "copy"
        result = run_cmd(
            [
                "docker",
                "compose",
                "--profile",
                "*",
                "cp",
                f"{service}:{directory}",
                str(target),
            ],
            capture=True,
        )
        if result.returncode != 0:
            detail = (result.stderr) or (result.stdout) or ("")
            LOGGER.debug(f"Could not copy '{directory}' out of '{service}': {detail}")
            return {} if ("Could not find the file" in detail) else None
        return {
            str(path.relative_to(target)): path.read_bytes()
            for path in target.rglob("*")
            if path.is_file()
        }


# {path: size} as container_contents gives it
def container_files(*, directory, service):
    contents = container_contents(directory=directory, service=service)
    if contents is None:
        return None
    return {path: len(data) for path, data in contents.items()}


# ---------------------------------------------------------------------------
# Verify Archive
# - Each archiver this test's records reach wrote to its archive during the
#   test: a file that is new since the baseline, or one that grew
# ---------------------------------------------------------------------------
def verify_archive(ctx, test_name, baselines):
    for service, (directory, before) in sorted(baselines.items()):
        LOGGER.info(f"Verifying '{service}' archives to '{directory}'...")

        def _written(service=service, directory=directory, before=before):
            after = container_files(directory=directory, service=service)
            if after is None:
                return None
            return _outage.grown(after=after, before=before)

        written = poll_until(
            _written,
            timeout=ARCHIVE_TIMEOUT_SECONDS,
            interval=ARCHIVE_INTERVAL_SECONDS,
            done=bool,
        )
        if written:
            mark_pass(
                ctx,
                f"[{test_name}] '{service}' wrote {len(written)} archive file(s) "
                f"under '{directory}' (first: '{written[0]}')",
            )
        elif written is None:
            mark_fail(
                ctx, f"[{test_name}] '{directory}' could not be read out of '{service}'"
            )
        else:
            mark_fail(
                ctx,
                f"[{test_name}] '{service}' wrote nothing under '{directory}' within "
                f"{ARCHIVE_TIMEOUT_SECONDS}s -- read its log for the write error",
            )


# ---------------------------------------------------------------------------
# Verify HTTP
# - Asserts the user-facing surface answers: the proxy origin, and what it routes
#   to. A complete-stack profile is only proven when the UI and the engine API
#   both answer on ONE origin, which is the whole reason dfe-proxy exists.
# ---------------------------------------------------------------------------
def verify_http(ctx, test_name, checks):
    LOGGER.info("Verifying HTTP surface...")

    for check in checks:
        url = expand_env((check or {}).get("url") or "")
        if not (url):
            continue
        want = int(check.get("status", 200))
        needle = check.get("contains", "")
        try:
            with urlopen(
                Request(url), timeout=15, context=console_context()
            ) as response:
                got = response.status
                body = response.read().decode("utf-8", errors="replace")
        except HTTPError as error:
            got, body = error.code, ""
        except URLError as error:
            if isinstance(error.reason, ssl.SSLCertVerificationError):
                problem = _console_tls.trust_problem(
                    environ=os.environ, error=error.reason, url=url
                )
                mark_fail(ctx, f"[{test_name}] {problem}")
            else:
                mark_fail(ctx, f"[{test_name}] {url} unreachable: {error}")
            continue
        except OSError as error:
            mark_fail(ctx, f"[{test_name}] {url} unreachable: {error}")
            continue

        if got != want:
            mark_fail(ctx, f"[{test_name}] {url} returned {got}, wanted {want}")
        elif needle and needle not in body:
            mark_fail(ctx, f"[{test_name}] {url} is {got} but lacks {needle!r}")
        else:
            mark_pass(ctx, f"[{test_name}] {url} -> {got}")


# ---------------------------------------------------------------------------
# Verify Self-Monitoring
# - Asserts the stack's OWN telemetry reaches ClickHouse, the second of the two
#   pipelines a complete stack has to land. Freshness, not existence: the claim
#   is that it is streaming now.
# ---------------------------------------------------------------------------
def verify_self_monitoring(ctx, test_name):
    database = os.environ.get("DFE_OTEL_DATABASE", "dfe")
    LOGGER.info(f"Verifying self-telemetry in '{database}'...")

    def _fresh():
        return otel_fresh_counts(
            database, OTEL_FRESH_WINDOW_SECONDS, debug=LOGGER.debug
        )

    def _report(attempt, result):
        LOGGER.debug(f"    Attempt {attempt}: {result}")

    counts = poll_until(
        _fresh,
        timeout=OTEL_TIMEOUT_SECONDS,
        interval=OTEL_INTERVAL_SECONDS,
        done=lambda result: result is not None and any(result.values()),
        on_attempt=_report,
    )

    if counts is None:
        mark_fail(
            ctx,
            f"[{test_name}] no '{database}' table readable within "
            f"{OTEL_TIMEOUT_SECONDS:.0f}s - dfe-engine has not created the otel tables",
        )
        return
    landed = {table: count for table, count in counts.items() if count}
    if not (landed):
        mark_fail(
            ctx,
            f"[{test_name}] '{database}' has no rows newer than "
            f"{OTEL_FRESH_WINDOW_SECONDS}s - the services are not exporting",
        )
        return
    summary = ", ".join(f"{table}={count}" for table, count in sorted(landed.items()))
    mark_pass(
        ctx, f"[{test_name}] self-telemetry streaming into '{database}' ({summary})"
    )


# ==============================================================================
# Outage Tests
# - One service stopped or killed under steady load, then started again: every
#   other DFE app may refuse work meanwhile, never exit, restart, drop a request,
#   lose an accepted record or stop consuming
# ==============================================================================


# ------------------------------------------------------------------------------
# Container State
# - `docker inspect` of one service's container in this project, or None
# ------------------------------------------------------------------------------
def container_state(service):
    container = container_id(service)
    if not (container):
        return None
    result = run_cmd(["docker", "inspect", container], capture=True)
    if result.returncode != 0:
        return None
    try:
        documents = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    return _outage.container_state(documents[0]) if (documents) else None


# ------------------------------------------------------------------------------
# Wait Healthy
# - Polls a service's container until it runs and its healthcheck passes
# ------------------------------------------------------------------------------
def wait_healthy(service, timeout):
    deadline = time.monotonic() + timeout
    while True:
        state = container_state(service)
        if state and state.status == "running" and state.health in ("healthy", ""):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


# ------------------------------------------------------------------------------
# Outage Service
# - The compose service an `outage.service` names, where `kafka` means whichever
#   broker KAFKA_BACKEND selects
# ------------------------------------------------------------------------------
def outage_service(name):
    return KAFKA_SERVICE if (name == "kafka") else name


# ------------------------------------------------------------------------------
# Compose Lifecycle
# - Runs one `docker compose` lifecycle command, given as its arguments, on one
#   service of this project, whichever profile declares it
# ------------------------------------------------------------------------------
def compose_lifecycle(action, service):
    return run_cmd(
        ["docker", "compose", "--profile", "*", *action, service], capture=True
    )


# One compose lifecycle command, failing the test if it fails
def lifecycle_step(*, action, ctx, service, test):
    result = compose_lifecycle(action=action, service=service)
    if result.returncode == 0:
        return True
    detail = ((result.stderr) or (result.stdout) or ("")).strip()
    mark_fail(
        ctx=ctx,
        label=f"[{test.name}] could not {' '.join(action)} '{service}': {detail}",
    )
    return False


# ------------------------------------------------------------------------------
# On Kafka
# - Whether the test's records travel through the broker, which owes an outage a
#   proof the load reached Kafka before it and a consumer catch-up after it
# ------------------------------------------------------------------------------
def on_kafka(test):
    return KAFKA_BACKEND_PROFILE in test.compose_profiles and bool(test.expected_topics)


# ------------------------------------------------------------------------------
# Stack Services
# - Every DFE service the test runs: its profile's, then each source's instance
# ------------------------------------------------------------------------------
def stack_services(*, test: TestCase) -> list[str]:
    return sorted(set(test.services) | {source.instance for source in test.sources})


# ------------------------------------------------------------------------------
# Outage Records
# - The records the load cycles through, per `_source`: the test's data file for
#   its own table unless `outage.sources` names data files of its own
# ------------------------------------------------------------------------------
def outage_records(test):
    declared = (test.outage.sources) or ({test.table: test.data_file})
    events = {}
    for source, data_file in declared.items():
        path = PROJECT_DIR / data_file
        if not (path.exists()):
            error(f"Data file '{path}' could not be found", test.name)
        lines = path.read_text(encoding="utf-8").splitlines()
        events[source] = [json.loads(line) for line in lines if line.strip()]
    return _outage.interleave(events)


# ------------------------------------------------------------------------------
# Landed Records
# - Rows per load record that has reached the test's table, or None if unreadable
# ------------------------------------------------------------------------------
def landed_records(test):
    return _outage.landed_rows(
        test.database, test.table, test.marker, debug=LOGGER.debug
    )


# ------------------------------------------------------------------------------
# Consumer Group Lag
# - {group: {topic: lag}} from the broker, or None when it cannot say
# ------------------------------------------------------------------------------
def consumer_group_lag():
    described = describe_groups()
    if described is None:
        return None
    try:
        if KAFKA_BACKEND == "apache":
            return _outage.group_lag_table(described=described)
        return _outage.group_lag_json(described=described)
    except ValueError:
        return None


# ------------------------------------------------------------------------------
# Group Assignments
# - {group: {topic}} a live member holds, from the broker, None when it cannot say
# ------------------------------------------------------------------------------
def group_assignments() -> dict[str, set[str]] | None:
    described = describe_groups()
    if described is None:
        return None
    try:
        if KAFKA_BACKEND == "apache":
            return _outage.group_assignments_table(described=described)
        return _outage.group_assignments_json(described=described)
    except ValueError:
        return None


# ------------------------------------------------------------------------------
# Describe Groups
# - What the broker prints about every consumer group, None when it cannot say
# ------------------------------------------------------------------------------
def describe_groups() -> str | None:
    if KAFKA_BACKEND == "apache":
        command = _topic_exec_base() + [
            "/opt/kafka/bin/kafka-consumer-groups.sh",
            "--bootstrap-server",
            KAFKA_BOOTSTRAP,
            "--describe",
            "--all-groups",
        ]
    else:
        command = _topic_exec_base() + [
            "rpk",
            "group",
            "describe",
            "--regex",
            ".*",
            "--format",
            "json",
            "-X",
            f"brokers={KAFKA_BOOTSTRAP}",
        ]
    result = run_cmd(command, capture=True)
    if result.returncode != 0:
        LOGGER.debug(
            f"Consumer group describe failed: {result.stderr or result.stdout}"
        )
        return None
    return (result.stdout) or ("")


# ------------------------------------------------------------------------------
# Topic High Watermark
# - The records ever produced to one topic, summed over its partitions, or None
#   when the broker cannot say
# ------------------------------------------------------------------------------
def topic_high_watermark(topic):
    if KAFKA_BACKEND == "apache":
        command = _topic_exec_base() + [
            "/opt/kafka/bin/kafka-get-offsets.sh",
            "--bootstrap-server",
            KAFKA_BOOTSTRAP,
            "--topic",
            topic,
        ]
    else:
        command = _topic_exec_base() + [
            "rpk",
            "topic",
            "describe",
            topic,
            "-p",
            "-X",
            f"brokers={KAFKA_BOOTSTRAP}",
        ]
    result = run_cmd(command, capture=True)
    if result.returncode != 0:
        LOGGER.debug(f"Topic describe failed: {result.stderr or result.stdout}")
        return None
    if KAFKA_BACKEND == "apache":
        return _outage.high_watermark_offsets(result.stdout or "", topic)
    return _outage.high_watermark_text(result.stdout or "")


# ------------------------------------------------------------------------------
# Kafka Unreached
# - Why the load is not yet proven to run through the broker: a landing topic
#   with no record, or a subscriber with no commit. Polled before the broker is
#   stopped, so a path that bypasses Kafka fails as never having reached it
#   rather than later as a consumer left behind.
# ------------------------------------------------------------------------------
def kafka_unreached(test, services):
    expected = expected_consumers(services=services, test=test)
    bindings = _sources.bindings(sources=test.sources)
    landing = [topic for topic in test.expected_topics if topic.endswith("_land")]

    def _unreached():
        lag = consumer_group_lag()
        if lag is None:
            return ["the broker did not describe its consumer groups"]
        watermarks = {topic: topic_high_watermark(topic) for topic in landing}
        unreached = _outage.kafka_unreached(
            expected=expected, lag=lag, watermarks=watermarks
        )
        return unreached + _sources.bindings_uncommitted(bindings=bindings, lag=lag)

    return poll_until(
        _unreached,
        timeout=OUTAGE_READY_TIMEOUT,
        interval=OUTAGE_POLL_SECONDS,
        done=lambda problems: problems == [],
        on_attempt=report_changes(
            lambda problems: "; ".join(problems) or "load reached Kafka"
        ),
    )


# ------------------------------------------------------------------------------
# Expected Consumers
# - How many services subscribe to each topic: the profile's configs, then the transform instance dfe-engine binds to each source's landing topic
# ------------------------------------------------------------------------------
def expected_consumers(*, services: Mapping[str, str], test: TestCase) -> Counter[str]:
    expected = _outage.expected_consumers(
        configs=(PROJECT_DIR / path for path in services.values()),
        topics=test.expected_topics,
    )
    return expected + _sources.binding_consumers(sources=test.sources)


# ------------------------------------------------------------------------------
# Report Changes
# - A poll_until on_attempt callback that logs the rendered state only when it moves
# ------------------------------------------------------------------------------
def report_changes(render):
    previous = None

    def _report(attempt, result):
        nonlocal previous
        line = render(result)
        if line != previous:
            LOGGER.info(f"    Attempt {attempt}: {line}")
            previous = line

    return _report


# ------------------------------------------------------------------------------
# Group Uncommitted
# - Records one consumer group has not committed across its topics, which a
#   consumer killed now has to read again, or None when the broker cannot say
# ------------------------------------------------------------------------------
def group_uncommitted(group):
    lag = consumer_group_lag()
    if lag is None or group not in lag:
        return None
    return sum(lag[group].values())


# ------------------------------------------------------------------------------
# Exit Time
# - When one service's process exited, read off its container once it has
#   stopped running, or None when the container cannot say
# ------------------------------------------------------------------------------
def exit_time(service, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        state = container_state(service)
        if state and state.status != "running":
            return _outage.unix_time(state.finished_at)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


# A service's /metrics text, None when it has no port or is down
METRICS_PORTS = {
    "dfe-archiver": ("DFE_ARCHIVER_PROMETHEUS_PORT", "9093"),
    "dfe-loader": ("DFE_LOADER_PROMETHEUS_PORT", "9091"),
    "dfe-receiver": ("DFE_RECEIVER_PROMETHEUS_PORT", "9090"),
}


def scrape_metrics(*, service):
    port = METRICS_PORTS.get(service)
    if port is None:
        return None
    try:
        return http_get(timeout=5, url=f"http://localhost:{env_or(*port)}/metrics")
    except (URLError, OSError) as problem:
        LOGGER.debug(f"Could not scrape '{service}': {problem}")
        return None


# One metric's total on a service's /metrics, else None
def scrape_metric(*, name, service):
    exposition = scrape_metrics(service=service)
    return (
        None
        if exposition is None
        else _outage.metric_total(exposition=exposition, name=name)
    )


# Under a pause a graceful stop sends SIGTERM, thaws, then stops
def take_down(*, backing, ctx, paused, test):
    method = _outage.method_of(plan=test.outage)
    if not (method.drains):
        return lifecycle_step(
            action=method.compose, ctx=ctx, service=backing, test=test
        ), bool(paused)
    if not (paused):
        return lifecycle_step(
            action=method.compose, ctx=ctx, service=backing, test=test
        ), False
    signalled = lifecycle_step(
        action=("kill", "--signal", "SIGTERM"), ctx=ctx, service=backing, test=test
    )
    thawed = lifecycle_step(action=("unpause",), ctx=ctx, service=paused, test=test)
    frozen = not (thawed)
    return signalled and lifecycle_step(
        action=method.compose, ctx=ctx, service=backing, test=test
    ), frozen


# ------------------------------------------------------------------------------
# Break And Restore
# - Pauses, takes down, thaws and starts as the plan says, always
#   thawing and starting. Returns an _outage.Outage, else None
# - `group` is the consumer group of a killed Kafka consumer, whose uncommitted
#   records are read just before the kill
# ------------------------------------------------------------------------------
def break_and_restore(*, ctx, group=None, load, test):
    plan = test.outage
    backing = outage_service(name=plan.service)
    paused = outage_service(name=plan.pause_service)
    method = _outage.method_of(plan=plan)
    started = time.time()
    issued = None
    down_at = None
    uncommitted = None
    spool_at_peak = None
    dropped_at_peak = None
    froze = False
    frozen = False
    down = False
    restarted = False
    load.phase = "during"
    try:
        try:
            if paused:
                froze = frozen = lifecycle_step(
                    action=("pause",), ctx=ctx, service=paused, test=test
                )
                if froze:
                    LOGGER.info(
                        f"'{paused}' paused, holding it for {plan.pause_seconds}s under load..."
                    )
                    time.sleep(plan.pause_seconds)
            if (froze) or not (paused):
                if plan.spool_service:
                    spool_at_peak = container_contents(
                        directory=plan.spool_path, service=plan.spool_service
                    )
                if plan.dead_letter_service:
                    dropped_at_peak = scrape_metric(
                        name=_outage.DEAD_LETTERS_DROPPED,
                        service=plan.dead_letter_service,
                    )
                if group:
                    uncommitted = group_uncommitted(group=group)
                if backing:
                    issued = time.time()
                    down, frozen = take_down(
                        backing=backing,
                        ctx=ctx,
                        paused=paused if frozen else "",
                        test=test,
                    )
                    if down:
                        down_at = exit_time(service=backing)
                        if down_at is None:
                            LOGGER.info(
                                f"'{backing}' did not report when it exited; timing "
                                "the outage from when the command returned"
                            )
                            down_at = time.time()
        finally:
            if frozen:
                thawed = lifecycle_step(
                    action=("unpause",), ctx=ctx, service=paused, test=test
                )
                frozen = not (thawed)
        if down:
            LOGGER.info(
                f"'{backing}' {method.done}; holding it down for {plan.seconds}s "
                "under load..."
            )
            time.sleep(plan.seconds)
    finally:
        if backing:
            restarted = lifecycle_step(
                action=("start",), ctx=ctx, service=backing, test=test
            )
        load.phase = "after"

    paused_as_planned = not (paused) or (froze and not (frozen))
    downed_as_planned = not (backing) or (down and restarted)
    if not (paused_as_planned and downed_as_planned):
        return None
    for service in (name for name in (backing, paused) if name):
        if not (wait_healthy(service=service, timeout=OUTAGE_RECOVERY_TIMEOUT)):
            mark_fail(
                ctx=ctx,
                label=f"[{test.name}] '{service}' not healthy {OUTAGE_RECOVERY_TIMEOUT}s after "
                "it was brought back",
            )
            return None
    healthy = time.time()
    outage = _outage.Outage(
        issued=issued if issued is not None else started,
        down=down_at if down_at is not None else started,
        healthy=healthy,
        uncommitted=uncommitted,
        started=started,
        spool_at_peak=spool_at_peak,
        dropped_at_peak=dropped_at_peak,
    )
    touched = " and ".join(f"'{name}'" for name in (backing, paused) if name)
    LOGGER.info(
        f"{touched} healthy again {healthy - started:.0f}s after the outage began"
    )
    return outage


# ------------------------------------------------------------------------------
# Verify Answers
# - Every request gets an HTTP answer: a refusal is backpressure and passes,
#   silence means nothing was there to refuse it
# - `edge_down`, the ingress outage, excuses a request sent in it
#   and one in flight only after a kill. Refusals need one
# ------------------------------------------------------------------------------
def verify_answers(ctx, test, sent, edge_down=None):
    slowest = _outage.slowest_by_phase(sent)
    for phase, counts in _outage.outcomes_by_phase(sent).items():
        answers = ", ".join(f"{outcome} x{n}" for outcome, n in counts.most_common())
        LOGGER.info(
            f"[{test.name}] {phase}: {answers or 'nothing sent'}"
            f" (slowest {slowest.get(phase, 0.0):.1f}s)"
        )

    killed = not (_outage.method_of(plan=test.outage).drains)
    excused, silent = _outage.unanswered(in_flight=killed, sent=sent, window=edge_down)
    if excused:
        LOGGER.info(
            f"[{test.name}] {len(excused)} request(s) "
            f"{'open' if killed else 'sent'} while the ingress was down got no "
            "answer, which is allowed: nothing was there to answer them"
        )
    if silent:
        by_phase = _outage.outcomes_by_phase(silent)
        where = "; ".join(
            f"{phase}: {', '.join(f'{o} x{n}' for o, n in counts.items())}"
            for phase, counts in by_phase.items()
            if counts
        )
        mark_fail(
            ctx,
            f"[{test.name}] {len(silent)}/{len(sent)} requests got no HTTP answer ({where})",
        )
    else:
        refused = sum(1 for record in sent if _outage.refused(record=record))
        mark_pass(
            ctx,
            f"[{test.name}] the receiver answered all {len(sent) - len(excused)} "
            f"requests it was up for ({refused} refused, the rest accepted)",
        )

    if test.outage.expect_refusals:
        refused_during = Counter(
            record.outcome
            for record in sent
            if record.phase == "during" and _outage.refused(record=record)
        )
        if refused_during:
            answers = ", ".join(f"{o} x{n}" for o, n in refused_during.most_common())
            mark_pass(
                ctx=ctx,
                label=f"[{test.name}] requests were refused while the outage ran ({answers})",
            )
        else:
            mark_fail(
                ctx=ctx,
                label=f"[{test.name}] no request was refused while the outage ran, so no "
                "answer was held for the frozen destination",
            )


# ------------------------------------------------------------------------------
# Verify Outage Landing
# - Every good accepted record reaches the table, duplicates counted
#   not failed. Returns {record: rows}, None when unreadable
# ------------------------------------------------------------------------------
def verify_outage_landing(ctx, test, sent):
    accepted = _outage.accepted_by_seq(sent, test.table)
    if not (accepted):
        mark_fail(
            ctx, f"[{test.name}] the receiver accepted no record for '{test.table}'"
        )
        return None

    def _render(rows):
        got = len(accepted.keys() & rows.keys()) if rows is not None else "unreadable"
        return f"{got}/{len(accepted)} accepted records landed"

    rows = poll_until(
        lambda: landed_records(test),
        timeout=OUTAGE_SETTLE_TIMEOUT,
        interval=OUTAGE_POLL_SECONDS,
        done=lambda got: got is not None and accepted.keys() <= got.keys(),
        on_attempt=report_changes(_render),
    )
    if rows is None:
        mark_fail(
            ctx,
            f"[{test.name}] no marker readable in '{test.database}.{test.table}', "
            "so landing could not be checked",
        )
        return None

    tally = _outage.landing(
        accepted=accepted, phases=_outage.phase_by_seq(sent=sent), rows=rows
    )
    LOGGER.info(
        f"[{test.name}] '{test.table}': sent "
        f"{sum(1 for record in sent if record.source == test.table)}, accepted "
        f"{tally.accepted}, landed {tally.landed}, lost {len(tally.lost)}, "
        f"duplicated {tally.duplicated} ({tally.duplicates} extra rows, by phase "
        f"sent: {dict(tally.duplicated_by_phase)}), landed but never accepted "
        f"{tally.unaccepted}"
    )
    if tally.lost:
        LOGGER.info(f"    first lost sequence numbers: {list(tally.lost[:20])}")
    judge_loss(
        ctx=ctx, landing=tally, test=test, where=f"'{test.database}.{test.table}'"
    )
    return rows


# The verdict on a lost accepted record, by the plan's `loss`
def judge_loss(*, ctx, landing, test, where):
    lost = len(landing.lost)
    count = f"{lost}/{landing.accepted} accepted records never reached {where}"
    mode = test.outage.loss
    if mode == "forbidden":
        if lost:
            mark_fail(
                ctx=ctx,
                label=f"[{test.name}] {count} within {OUTAGE_SETTLE_TIMEOUT}s "
                f"(by phase sent: {landing.lost_by_phase}; first: {landing.lost[:5]})",
            )
        else:
            mark_pass(
                ctx=ctx,
                label=f"[{test.name}] all {landing.accepted} accepted records reached {where}",
            )
    elif mode == "tolerated":
        LOGGER.info(f"[{test.name}] LOSS RECORDED, tolerated here: {count}")
    elif lost:
        mark_pass(
            ctx=ctx,
            label=f"[{test.name}] LOSS SHOWN, as this control requires: {count} "
            f"(by phase sent: {landing.lost_by_phase})",
        )
    elif mode == "required":
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] NON-DISCRIMINATING: the control lost nothing, so it cannot "
            "show that this outage loses records when acknowledgements are off",
        )
    else:
        mark_skip(
            ctx=ctx,
            label=f"[{test.name}] NON-DISCRIMINATING this run: the control lost nothing, "
            "and it does not lose reliably",
        )


# What a service spooled to disk: reported, or judged per plan
def verify_spool(*, before, ctx, landed, peak_contents, test):
    plan = test.outage
    after = container_files(directory=plan.spool_path, service=plan.spool_service)
    where = f"'{plan.spool_path}' in '{plan.spool_service}'"
    at_peak = (
        None
        if peak_contents is None
        else {path: len(data) for path, data in peak_contents.items()}
    )
    readings = {"before the load": before, "mid-outage": at_peak, "at the end": after}
    unread = [label for label, files in readings.items() if files is None]
    if unread:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] could not read the spool {where} {', '.join(unread)}",
        )
        return

    LOGGER.info(
        f"[{test.name}] spool {where}: "
        + "; ".join(
            f"{len(files)} file(s), {sum(files.values())} bytes {label}"
            for label, files in readings.items()
        )
    )
    if plan.spool_must_replay:
        verify_replay(
            ctx=ctx, landed=landed, peak_contents=peak_contents, test=test, where=where
        )
    if not (plan.spool_must_stay_empty):
        return
    written = sorted(
        set(_outage.grown(after=at_peak, before=before))
        | set(_outage.grown(after=after, before=before))
    )
    if written:
        mark_fail(
            ctx,
            f"[{test.name}] records were spooled under {where}, which this test "
            f"requires to stay empty ({', '.join(written[:5])})",
        )
    else:
        mark_pass(ctx=ctx, label=f"[{test.name}] nothing was spooled under {where}")


# Every record the spool held at the signal lands after restart
def verify_replay(*, ctx, landed, peak_contents, test, where):
    spooled = set()
    for data in ((peak_contents) or ({})).values():
        spooled |= _outage.markers_in(data=data, prefix=test.marker)
        spooled |= _outage.markers_in(
            data=_outage.zstd_frames(data=data), prefix=test.marker
        )
    if landed is None:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] landing unreadable, so the replay is unchecked",
        )
        return
    if not (spooled):
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] the spool {where} held none of this load's records at the "
            "signal, so nothing tested the replay",
        )
        return
    unreplayed = sorted(spooled - landed.keys())
    if unreplayed:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] {len(unreplayed)}/{len(spooled)} records the spool held at "
            f"the signal never landed after the restart (first: {unreplayed[:5]})",
        )
    else:
        mark_pass(
            ctx,
            f"[{test.name}] all {len(spooled)} records the spool held at the signal "
            "were replayed and landed",
        )


# A file's bytes with any compression undone
def readable_bytes(*, data, path):
    if path.endswith(".gz"):
        try:
            return gzip.decompress(data)
        except (OSError, EOFError):
            return data
    if path.endswith(".zst"):
        return (_outage.zstd_frames(data=data)) or (data)
    return data


# Each accepted poison record is named in the files or counted
def verify_dead_letters(*, ctx, dropped, landed, sent, test):
    def _account():
        lettered = set()
        if plan.dead_letter_path:
            contents = container_contents(
                directory=plan.dead_letter_path, service=plan.dead_letter_service
            )
            if contents is None:
                return None
            for path, data in contents.items():
                text = readable_bytes(data=data, path=path).decode(
                    "utf-8", errors="replace"
                )
                lettered |= _outage.dead_letter_markers(ndjson=text, prefix=test.marker)
        exposition = (scrape_metrics(service=plan.dead_letter_service)) or ("")
        now = _outage.metric_total(
            exposition=exposition, name=_outage.DEAD_LETTERS_DROPPED
        )
        rose = None
        if (before, at_signal, now) != (None, None, None):
            rose = (
                ((at_signal) or (0.0)) - ((before) or (0.0)) + ((now) or (0.0))
                if restarted
                else ((now) or (0.0)) - ((before) or (0.0))
            )
        reasons = _outage.metric_by_label(
            exposition=exposition, label="reason", name=_outage.DEAD_LETTERS_DROPPED
        )
        counted, gone = _outage.account_poison(
            accepted=owed, dropped=rose, lettered=lettered, sent=poison_sent
        )
        return lettered & owed, counted, gone, rose, reasons

    def _settled(got):
        return got is not None and not (got[2])

    plan = test.outage
    poison = _outage.poison_by_seq(sent=sent)
    poison_sent = sum(1 for record in sent if record.poison)
    if not (poison):
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] the receiver accepted no poison record, so nothing tested "
            "the dead-letter path",
        )
        return
    took = sorted(set(poison) & ((landed) or ({})).keys())
    if took:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] the sink took {len(took)} poison record(s), so the poison "
            f"data file is not refused by it (first: {took[:5]})",
        )
    owed = set(poison) - set(took)
    before, at_signal = dropped
    restarted = outage_service(name=plan.service) == plan.dead_letter_service

    result = poll_until(
        done=_settled,
        interval=OUTAGE_POLL_SECONDS,
        predicate=_account,
        timeout=OUTAGE_POLL_SECONDS * 12,
    )
    where = f"'{plan.dead_letter_path}' in '{plan.dead_letter_service}'"
    if result is None:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] the dead letters under {where} could not be read",
        )
        return
    lettered, counted, gone, rose, reasons = result
    metric = "not exported" if rose is None else f"rose {rose:.0f}"
    LOGGER.info(
        f"[{test.name}] poison: {poison_sent} sent, {len(poison)} accepted, "
        f"{len(lettered)} in the dead-letter files"
        f"{f' under {where}' if plan.dead_letter_path else ' (none configured)'}, "
        f"{len(counted)} accounted for by {_outage.DEAD_LETTERS_DROPPED} ({metric}, "
        f"by reason since the last start: {(reasons) or ('none')})"
    )
    if not (gone):
        mark_pass(
            ctx=ctx,
            label=f"[{test.name}] every accepted poison record is accounted for, "
            f"{len(lettered)} by name in the dead-letter files and {len(counted)} as "
            "the only poison record sent, counted as dropped",
        )
    elif poison_sent == 1:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] the only poison record sent ({sorted(gone)[0]}) is gone "
            "without a trace: not named in the dead-letter files, and "
            f"{_outage.DEAD_LETTERS_DROPPED} did not rise ({metric})",
        )
    else:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] {len(gone)}/{len(poison)} accepted poison records are "
            "gone without a trace: not named in the dead-letter files, and the drop "
            f"count ({metric}) names no record, so it stands for one only when the "
            f"load sent one poison record alone (first: {sorted(gone)[:5]})",
        )


# {record: lines naming it} across the archive, None if unread
def archived_records(*, test):
    plan = test.outage
    contents = container_contents(
        directory=plan.archive_path, service=plan.archive_services[0]
    )
    if contents is None:
        return None
    found = Counter()
    for path, data in contents.items():
        found += _outage.count_markers(
            data=readable_bytes(data=data, path=path), prefix=test.marker
        )
    return dict(found)


# Every accepted record is archived once the archivers stop
def verify_archived(*, ctx, sent, test):
    def _progress(got):
        if got is None:
            return "archive unreadable"
        archived = len(set(accepted) & got.keys())
        return f"{archived}/{len(accepted)} accepted records archived"

    def _read():
        return archived_records(test=test)

    def _settled(got):
        return got is not None and set(accepted) <= got.keys()

    plan = test.outage
    accepted = _outage.accepted_by_seq(sent=sent, source=test.table)
    if not (accepted):
        return
    counts = poll_until(
        done=_settled,
        interval=OUTAGE_POLL_SECONDS * 2,
        on_attempt=report_changes(render=_progress),
        predicate=_read,
        timeout=OUTAGE_SETTLE_TIMEOUT,
    )
    if (counts is None) or not (set(accepted) <= counts.keys()):
        for service in plan.archive_services:
            lifecycle_step(action=("stop",), ctx=ctx, service=service, test=test)
        counts = archived_records(test=test)
    where = f"the archive under '{plan.archive_path}'"
    if counts is None:
        mark_fail(ctx=ctx, label=f"[{test.name}] {where} could not be read")
        return
    landing = _outage.landing(
        accepted=accepted, phases=_outage.phase_by_seq(sent=sent), rows=counts
    )
    LOGGER.info(
        f"[{test.name}] archive: {landing.accepted} accepted, {landing.landed} archived, "
        f"{len(landing.lost)} lost, {landing.duplicated} duplicated "
        f"({landing.duplicates} extra copies)"
    )
    judge_loss(ctx=ctx, landing=landing, test=test, where=where)


# ------------------------------------------------------------------------------
# Verify Consumers
# - Every Kafka consumer caught up after the outage: each subscribed
#   topic has a committing group per subscriber, and no group on any of the
#   test's topics is behind
# ------------------------------------------------------------------------------
def verify_consumers(ctx, test, services):
    expected = expected_consumers(services=services, test=test)
    if not (expected):
        mark_fail(ctx, f"[{test.name}] no service in the profile subscribes to a topic")
        return
    watched = set(expected) | set(test.expected_topics)
    bindings = _sources.bindings(sources=test.sources)

    def _behind():
        lag = consumer_group_lag()
        if lag is None:
            return None
        behind = _outage.consumers_behind(
            expected=expected, lag=lag, watched=test.expected_topics
        )
        return behind + _sources.bindings_uncommitted(bindings=bindings, lag=lag)

    def _render(problems):
        if problems is None:
            return "broker did not answer"
        return "; ".join(problems) or "caught up"

    problems = poll_until(
        _behind,
        timeout=OUTAGE_SETTLE_TIMEOUT,
        interval=OUTAGE_POLL_SECONDS,
        done=lambda got: got == [],
        on_attempt=report_changes(_render),
    )
    if problems == []:
        lag = consumer_group_lag() or {}
        groups = sorted(g for g, topics in lag.items() if set(topics) & watched)
        mark_pass(
            ctx,
            f"[{test.name}] every consumer caught up after the outage ({', '.join(groups)})",
        )
    else:
        mark_fail(
            ctx,
            f"[{test.name}] consumers still behind {OUTAGE_SETTLE_TIMEOUT}s after the "
            f"outage: {'; '.join(problems) if problems else 'broker did not answer'}",
        )


# ------------------------------------------------------------------------------
# Watch Exits
# - Streams die and OOM events for the given containers while the test runs,
#   because the daemon replays only a short window of past events
# ------------------------------------------------------------------------------
def watch_exits(container_ids):
    containers = [f"container={container}" for container in container_ids]
    if not (containers):
        return None
    command = ["docker", "events", "--format", "{{json .}}"]
    command += ["--filter", "event=die", "--filter", "event=oom"]
    for container in containers:
        command += ["--filter", container]
    return subprocess.Popen(
        command,
        cwd=PROJECT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# ------------------------------------------------------------------------------
# Stop Watching
# - Ends the event stream and returns every exit it saw
# ------------------------------------------------------------------------------
def stop_watching(watcher):
    if watcher is None:
        return []
    watcher.terminate()
    try:
        out, _ = watcher.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        watcher.kill()
        out, _ = watcher.communicate()
    return _outage.exits(out or "")


# ------------------------------------------------------------------------------
# Verify Survivors
# - Each DFE service ran straight through, one process with no die, OOM or
#   restart, and a dead one's log up to its first exit prints with the failure
# ------------------------------------------------------------------------------
def verify_survivors(ctx, test, before, exited, since, stopped_at):
    for service, earlier in sorted(before.items()):
        died = [(at, label) for cid, at, label in exited if cid == earlier.container_id]
        later = container_state(service)
        changes = (
            _outage.state_changes(earlier, later) if later else ["container is gone"]
        )
        if not (died) and not (changes):
            mark_pass(
                ctx,
                f"[{test.name}] '{service}' ran straight through "
                f"(pid {later.pid}, restarts {later.restarts})",
            )
            continue

        timed = [
            f"{label} {at - stopped_at:+.0f}s from the outage" if stopped_at else label
            for at, label in died
        ]
        mark_fail(
            ctx,
            f"[{test.name}] '{service}' did not survive: {'; '.join(timed + changes)}",
        )
        window = ["--since", str(int(since))]
        if died:
            window += ["--until", str(died[0][0] + 1)]
        logs = run_cmd(["docker", "logs", *window, earlier.container_id], capture=True)
        log = (logs.stdout or "") + (logs.stderr or "")
        lines = _outage.failure_lines(log, 12) or log.strip().splitlines()[-12:]
        if lines:
            LOGGER.error(
                f"    '{service}' logged, up to its exit:\n" + "\n".join(lines)
            )


# ------------------------------------------------------------------------------
# Drive Outage
# - Steady load, a pre-outage landing gate (plus, on Kafka, proof the load went
#   through the broker), then the outage itself, returning every request sent
#   and the _outage.Outage, None when no outage ran
# ------------------------------------------------------------------------------
def drive_outage(*, ctx, group=None, ingest_url, services, test):
    plan = test.outage
    poison = []
    if plan.poison_file:
        lines = (
            (PROJECT_DIR / plan.poison_file).read_text(encoding="utf-8").splitlines()
        )
        poison = [json.loads(line) for line in lines if line.strip()]
    load = _outage.SteadyLoad(
        url=ingest_url,
        prefix=test.marker,
        records=outage_records(test),
        workers=plan.workers,
        interval=plan.interval,
        timeout=OUTAGE_REQUEST_TIMEOUT,
        poison=poison,
        poison_every=plan.poison_every,
        poison_limit=plan.poison_limit,
    )
    started = time.time()
    outage = None
    LOGGER.info(
        f"Sending steady load to '{ingest_url}' ({plan.workers} workers, "
        f"{plan.interval}s between each one's requests)..."
    )
    load.start()
    try:
        path_lands = poll_until(
            lambda: landed_records(test),
            timeout=OUTAGE_READY_TIMEOUT,
            interval=OUTAGE_POLL_SECONDS,
            done=bool,
        )
        if path_lands:
            time.sleep(max(0.0, OUTAGE_LEAD_SECONDS - (time.time() - started)))
            unreached = kafka_unreached(test, services) if (on_kafka(test)) else []
            if unreached:
                mark_fail(
                    ctx,
                    f"[{test.name}] the load never reached Kafka, so no outage was "
                    f"run: {'; '.join(unreached)}",
                )
            else:
                outage = break_and_restore(ctx=ctx, group=group, load=load, test=test)
            if outage is not None:
                time.sleep(OUTAGE_TAIL_SECONDS)
        else:
            mark_fail(
                ctx,
                f"[{test.name}] nothing landed in '{test.database}.{test.table}' within "
                f"{OUTAGE_READY_TIMEOUT}s of load, so the path was broken before the "
                "outage",
            )
    finally:
        load.stop()
    sent = load.sent()
    elapsed = max(time.time() - started, 1.0)
    LOGGER.info(
        f"[{test.name}] load: {len(sent)} requests in {elapsed:.0f}s, "
        f"{len(sent) / elapsed:.0f} req/s"
    )
    return sent, outage


# ------------------------------------------------------------------------------
# Verify Kill Caught
# - A kill proves something only if it caught records in flight: requests out
#   the instant the service died, or for a killed Kafka consumer (`group` set)
#   records its group had not committed just before the kill. Zero fails.
# ------------------------------------------------------------------------------
def verify_kill_caught(ctx, test, backing, sent, outage, group):
    if group == "":
        mark_fail(
            ctx,
            f"[{test.name}] '{backing}' names no consumer group in its config, so "
            "what the kill caught is unknown",
        )
        return
    if group is None:
        caught = len(_outage.overlapping(sent, outage.down, outage.down))
        what = "request(s) out the instant it died"
    else:
        caught = outage.uncommitted
        what = f"record(s) group '{group}' had not committed just before the kill"
    if caught is None:
        mark_fail(
            ctx,
            f"[{test.name}] the broker did not say what group '{group}' had not "
            "committed, so what the kill caught is unknown",
        )
    elif caught > 0:
        mark_pass(ctx, f"[{test.name}] the kill of '{backing}' caught {caught} {what}")
    else:
        mark_fail(
            ctx,
            f"[{test.name}] the kill of '{backing}' caught nothing in flight (0 {what}), "
            "so it proved nothing about a crash: give the outage a denser load",
        )


# ------------------------------------------------------------------------------
# Run Outage
# - Every service healthy, then the outage under load, then the verdicts:
#   answers, what a kill caught, landing, consumers (Kafka only) and survivors
# ------------------------------------------------------------------------------
def run_outage(ctx, test, services, ingest_url, ingest_service):
    plan = test.outage
    backing = outage_service(name=plan.service)
    method = _outage.method_of(plan=plan)
    # A killed Kafka consumer holds no request open, so what it caught is its lag.
    group = None
    killed_consumer = backing in services and backing != ingest_service
    if backing and not (method.drains) and on_kafka(test=test):
        group = _sources.instance_group(service=backing, sources=test.sources)
        if group is None and killed_consumer:
            group = _outage.consumer_group(config=PROJECT_DIR / services[backing])
    for service in stack_services(test=test):
        if not (wait_healthy(service, OUTAGE_READY_TIMEOUT)):
            mark_fail(
                ctx,
                f"[{test.name}] '{service}' never became healthy, so no outage was run",
            )
            report_unready(service)
            return
    survivors = [service for service in stack_services(test=test) if service != backing]
    before = {service: container_state(service) for service in survivors}
    spool_before = (
        container_files(directory=plan.spool_path, service=plan.spool_service)
        if (plan.spool_service)
        else None
    )
    dropped_before = (
        scrape_metric(
            name=_outage.DEAD_LETTERS_DROPPED, service=plan.dead_letter_service
        )
        if (plan.dead_letter_service)
        else None
    )

    since = time.time() - 1
    sent = []
    outage = None
    watcher = watch_exits(state.container_id for state in before.values())
    try:
        sent, outage = drive_outage(
            ctx=ctx, group=group, ingest_url=ingest_url, services=services, test=test
        )
        print()
        edge_down = None
        if outage is not None and backing and backing == ingest_service:
            edge_down = (outage.issued, outage.healthy)
        verify_answers(ctx, test, sent, edge_down)
        if outage is not None:
            if not (backing):
                pass
            elif method.drains:
                in_flight = _outage.overlapping(sent, outage.down, outage.down)
                LOGGER.info(
                    f"[{test.name}] {len(in_flight)} request(s) out the instant "
                    f"'{backing}' exited"
                )
            elif plan.loss == "forbidden":
                verify_kill_caught(ctx, test, backing, sent, outage, group)
            print()
            landed = verify_outage_landing(ctx=ctx, sent=sent, test=test)
            if plan.spool_service:
                print()
                verify_spool(
                    before=spool_before,
                    ctx=ctx,
                    landed=landed,
                    peak_contents=outage.spool_at_peak,
                    test=test,
                )
            if plan.dead_letter_service:
                print()
                verify_dead_letters(
                    ctx=ctx,
                    dropped=(dropped_before, outage.dropped_at_peak),
                    landed=landed,
                    sent=sent,
                    test=test,
                )
            if on_kafka(test):
                print()
                verify_consumers(ctx, test, services)
    finally:
        exited = stop_watching(watcher)
    print()
    verify_survivors(
        before=before,
        ctx=ctx,
        exited=exited,
        since=since,
        stopped_at=outage.started if outage else None,
        test=test,
    )
    if plan.archive_services and outage is not None:
        print()
        verify_archived(ctx=ctx, sent=sent, test=test)


# ==============================================================================
# Detection Tests
# - A rule and a hunt created through the engine API, events that must match and
#   events that must not, and the hunt's detections read back as exactly the
#   matching rows
# ==============================================================================


# ------------------------------------------------------------------------------
# Engine Call
# - One engine API request over the compose network, the way `make post` makes
#   it, as (status, body) with status 0 and the reason when nothing answered
# - `grant` is the (kind, name) of what a DELETE changes, for the re-auth grant an
#   engine that guards it asks for
# ------------------------------------------------------------------------------
def engine_call(
    *,
    grant: tuple[str, str] | None = None,
    headers: dict[str, str] | None = None,
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: int | None = None,
    token: str,
) -> tuple[int, typing.Any]:
    base = post._engine_base()
    url = f"{base}{path}"
    # Each helper keeps its own default when the caller names no timeout
    limit = {} if (timeout is None) else {"timeout": timeout}
    try:
        if method == "GET":
            return post._api_get_json(token=token, url=url, **limit)
        if method == "POST":
            return post._api_post_json(
                headers=headers,
                payload=(payload) or ({}),
                token=token,
                url=url,
                **limit,
            )
        if method == "PUT":
            return post.api_put_json(
                payload=(payload) or ({}), token=token, url=url, **limit
            )
        if method == "DELETE" and grant is not None:
            kind, name = grant
            return post.with_grant(
                base=base,
                kind=kind,
                password=admin_session(token=token).password,
                send=lambda extra: post._api_delete_json(
                    url,
                    headers={**(headers or {}), **(extra or {})},
                    token=token,
                    **limit,
                ),
                target=name,
                token=token,
            )
        if method == "DELETE":
            return post._api_delete_json(url, headers=headers, token=token, **limit)
    except seed.ENGINE_FAULTS as error:
        return 0, str(error)
    raise ValueError(f"engine_call has no method {method!r}")


# ------------------------------------------------------------------------------
# Hunt Row
# - This hunt's row off the hunts list, which carries its run state, or None
# ------------------------------------------------------------------------------
def hunt_row(token, hunt):
    status, body = engine_call(
        method="GET", path=f"/hunts?search={quote(hunt)}", token=token
    )
    return _detection.hunt_row(status=status, body=body, name=hunt)


# ------------------------------------------------------------------------------
# Detection Events
# - The events of each set named in the test's `detection:` block
# ------------------------------------------------------------------------------
def detection_events(test):
    events = {}
    for kind in (_detection.MATCHING, _detection.OTHER):
        lines = (PROJECT_DIR / test.detection[kind]).read_text(encoding="utf-8")
        events[kind] = [json.loads(line) for line in lines.splitlines() if line.strip()]
    return events


# ------------------------------------------------------------------------------
# Landed Labels
# - {label: [row uuid]} for every row of this run in the landing table
# ------------------------------------------------------------------------------
def detection_landed(test):
    sql = _detection.landed_sql(
        database=test.database, table=test.table, marker=test.marker
    )
    return _detection.landed_labels(ch_query(sql))


# ------------------------------------------------------------------------------
# Last Load
# - When the last of this run's rows was loaded, in epoch milliseconds, or None
# ------------------------------------------------------------------------------
def detection_last_load(test):
    sql = _detection.last_load_sql(
        database=test.database, table=test.table, marker=test.marker
    )
    return _detection.last_load_ms(ch_query(sql))


# ------------------------------------------------------------------------------
# Runner Alive
# - A hunt runner has beaten within its last two polls, by the engine's account
# ------------------------------------------------------------------------------
def runner_alive(ctx, test, token):
    def _running():
        status, body = engine_call(method="GET", path="/hunts/status", token=token)
        return _detection.runner_alive(status=status, body=body)

    if poll_until(
        _running,
        timeout=_detection.RUNNER_ALIVE_TIMEOUT_SECONDS,
        interval=_detection.POLL_SECONDS,
    ):
        mark_pass(ctx, f"[{test.name}] GET /hunts/status reports a live hunt runner")
        return True
    mark_fail(
        ctx,
        f"[{test.name}] GET /hunts/status reported no live hunt runner within "
        f"{_detection.RUNNER_ALIVE_TIMEOUT_SECONDS:.0f}s, though "
        f"'{HUNT_RUNNER_SERVICE}' was started",
    )
    report_unready(HUNT_RUNNER_SERVICE)
    return False


# ------------------------------------------------------------------------------
# Create Rule
# - The rule over this run's rows, created and checked as the engine stored it
# ------------------------------------------------------------------------------
def create_detection_rule(ctx, test, token, rule):
    request = _detection.rule_request(
        name=rule,
        database=test.database,
        table=test.table,
        marker=test.marker,
        where=test.detection["where"],
    )
    status, body = engine_call(
        method="POST", path="/rules", payload=request, token=token
    )
    source = f"{test.database}.{test.table}"
    fault = _detection.rule_fault(name=rule, status=status, body=body, source=source)
    if fault:
        mark_fail(ctx, f"[{test.name}] {fault}")
        return False
    mark_pass(ctx, f"[{test.name}] POST /rules created '{rule}' over '{source}'")
    return True


# ------------------------------------------------------------------------------
# Create Hunt
# - A one-rule hunt over the landing table into the detection table, which must
#   then be picked up by the runner that is already running
# ------------------------------------------------------------------------------
def create_detection_hunt(ctx, test, token, hunt, rule):
    request = _detection.hunt_request(
        name=hunt,
        rule=rule,
        customer=DETECTION_CUSTOMER,
        source=f"{test.database}.{test.table}",
        target=f"{test.database}.{DETECTION_TABLE}",
    )
    status, body = engine_call(
        method="POST", path="/hunts", payload=request, token=token
    )
    if status != 201:
        mark_fail(ctx, f"[{test.name}] POST /hunts returned HTTP {status}: {body}")
        return False
    mark_pass(ctx, f"[{test.name}] POST /hunts created '{hunt}' on '{request['cron']}'")
    return await_hunt_pickup(ctx, test, token, hunt)


# ------------------------------------------------------------------------------
# Await Pickup
# - The runner that is already running commits the new hunt's first window
# ------------------------------------------------------------------------------
def await_hunt_pickup(ctx, test, token, hunt):
    row = poll_until(
        lambda: hunt_row(token, hunt),
        timeout=_detection.PICKUP_TIMEOUT_SECONDS,
        interval=_detection.POLL_SECONDS,
        done=lambda got: got is not None and got.get("last_run") is not None,
    )
    if row is None or row.get("last_run") is None:
        mark_fail(
            ctx,
            f"[{test.name}] the running hunt runner committed no window for '{hunt}' "
            f"within {_detection.PICKUP_TIMEOUT_SECONDS:.0f}s of its creation "
            f"(hunts list row: {row})",
        )
        return False
    mark_pass(
        ctx,
        f"[{test.name}] the running hunt runner picked up '{hunt}' without a restart "
        f"(first window ends {row['last_run']})",
    )
    return True


# ------------------------------------------------------------------------------
# Send Detection Events
# - Both sets, each event labelled and carrying the hunt's tenant id, until every
#   one has landed in the table
# ------------------------------------------------------------------------------
def send_detection_events(ctx, test, ingest_url, events, tenant):
    bodies = _detection.labelled_events(
        marker=test.marker,
        test_name=test.name,
        source=test.table,
        events=events,
        org_id=tenant,
    )
    refused = []
    for label, body in bodies:
        try:
            status = http_post(body=body, url=ingest_url)
        except OSError:
            status = 0
        if status < 200 or status >= 300:
            refused.append(f"{label} ({status})")
    if refused:
        mark_fail(ctx, f"[{test.name}] ingest refused {', '.join(refused)}")
        return None
    mark_pass(ctx, f"[{test.name}] ingest accepted all {len(bodies)} labelled events")

    labels = {label for label, _ in bodies}
    landed = poll_until(
        lambda: detection_landed(test),
        timeout=DETECTION_LAND_TIMEOUT,
        interval=_detection.POLL_SECONDS,
        done=lambda got: labels <= set(got),
        on_attempt=report_changes(
            lambda got: f"{len(set(got) & labels)}/{len(labels)} landed"
        ),
    )
    missing = sorted(labels - set(landed))
    if missing:
        readable = ch_marker_count(test.database, test.table, test.marker)
        mark_fail(
            ctx,
            f"[{test.name}] {len(missing)}/{len(labels)} events never reached "
            f"'{test.database}.{test.table}' within {DETECTION_LAND_TIMEOUT}s: "
            f"{', '.join(missing)} (rows carrying this run's marker: {readable})",
        )
        return None
    rows = sum(len(uuids) for uuids in landed.values())
    mark_pass(
        ctx,
        f"[{test.name}] all {len(labels)} events landed in "
        f"'{test.database}.{test.table}' ({rows} row(s))",
    )
    return landed


# ------------------------------------------------------------------------------
# Queue Run
# - Asks for a run now, once the requested fire is past the last row's load
#   time, so the queued window covers every event
# ------------------------------------------------------------------------------
def queue_detection_run(ctx, test, token, hunt, last_load_ms):
    time.sleep(_detection.queue_delay(last_load_ms=last_load_ms, now=time.time()))
    status, body = engine_call(
        method="POST", path=f"/hunts/{quote(hunt)}/run", token=token
    )
    by = f"POST /hunts/{hunt}/run"
    fire = _detection.queued_fire(status=status, body=body)
    if fire is None:
        mark_fail(
            ctx,
            f"[{test.name}] {by} returned HTTP {status}: {body} -- "
            "waiting on the schedule instead",
        )
        return None
    mark_pass(
        ctx,
        f"[{test.name}] {by} queued a run at {fire} "
        f"(runner poll {body.get('poll_seconds')}s)",
    )
    return fire


# ------------------------------------------------------------------------------
# Await Coverage
# - The hunt's committed windows reach past the last row's load time, after
#   which every detection this run can produce has been written
# ------------------------------------------------------------------------------
def await_detection_coverage(ctx, test, token, hunt, last_load_ms, queued_fire):
    def _covered(row):
        return _detection.covers(row, last_load_ms)

    row = poll_until(
        lambda: hunt_row(token, hunt),
        timeout=_detection.COVER_TIMEOUT_SECONDS,
        interval=_detection.POLL_SECONDS,
        done=_covered,
        on_attempt=report_changes(_detection.run_state),
    )
    if not (_covered(row)):
        mark_fail(
            ctx,
            f"[{test.name}] '{hunt}' committed no window past the last event's load "
            f"time within {_detection.COVER_TIMEOUT_SECONDS:.0f}s "
            f"({_detection.run_state(row)})",
        )
        return False
    mark_pass(
        ctx,
        f"[{test.name}] '{hunt}' scanned past the last event (last_run "
        f"{row['last_run']}, set by {_detection.set_by(row, queued_fire)}, "
        f"last run wrote {row.get('last_run_rows')})",
    )
    return True


# ------------------------------------------------------------------------------
# Verify Detections
# - The hunt's rows in the detection table are exactly the matching events
# ------------------------------------------------------------------------------
def verify_detections(
    ctx, test, hunt, rule, landed, matching, other, severity=_detection.SEVERITY
):
    target = f"{test.database}.{DETECTION_TABLE}"
    if ch_int(_detection.detection_count_sql(target=target, hunt=hunt)) is None:
        mark_fail(
            ctx,
            f"[{test.name}] '{target}' could not be read, so no hunt on this stack "
            "has anywhere to land",
        )
        return
    found = _detection.detections(
        ch_query(_detection.detections_sql(target=target, hunt=hunt))
    )
    problems = _detection.verdict(
        landed=landed,
        found=found,
        matching=matching,
        other=other,
        rule=rule,
        severity=severity,
    )
    if problems:
        mark_fail(
            ctx,
            f"[{test.name}] '{test.database}.{DETECTION_TABLE}' holds {len(found)} "
            f"detection(s) for '{hunt}': {'; '.join(problems)}",
        )
        return
    mark_pass(
        ctx,
        f"[{test.name}] '{test.database}.{DETECTION_TABLE}' holds exactly the "
        f"{len(matching)} matching event(s) and none of the {len(other)} other(s), "
        f"under rule '{rule}' at severity {severity}",
    )


# ------------------------------------------------------------------------------
# Remove Detection Objects
# - Deletes what the test created in the order given, the hunt before the rule
#   because the engine refuses to delete a rule a hunt still names, and proves
#   each is gone
# ------------------------------------------------------------------------------
DETECTION_OBJECT_PATHS = {
    "account": "/auth/accounts",
    "hunt": "/hunts",
    "organisation": "/orgs",
    "rule": "/rules",
}


def remove_detection_objects(ctx, test, token, created):
    left = []
    for kind, name in created:
        path = f"{DETECTION_OBJECT_PATHS[kind]}/{quote(name)}"
        headers = (
            reauth_headers(token=token, account=name) if kind == "account" else None
        )
        grant = ("org", name) if kind == "organisation" else None
        deleted, _ = engine_call(
            grant=grant, headers=headers, method="DELETE", path=path, token=token
        )
        status, _ = engine_call(method="GET", path=path, token=token)
        if status != 404:
            left.append(f"{kind} '{name}' (DELETE {deleted}, then GET {status})")
    if left:
        mark_fail(ctx, f"[{test.name}] left behind on the stack: {', '.join(left)}")
    elif created:
        mark_pass(
            ctx,
            f"[{test.name}] removed {' and '.join(f'{k} {n!r}' for k, n in created)}",
        )


# ------------------------------------------------------------------------------
# Ensure Detection Org
# - The org the hunt runs for, and an org this run makes is removed after the hunt
# ------------------------------------------------------------------------------
def ensure_detection_org(ctx, test, token, created):
    org = post._ensure_org(
        base=post._engine_base(), token=token, name=DETECTION_CUSTOMER
    )
    if org.made:
        created.insert(0, ("organisation", DETECTION_CUSTOMER))
    if org.fault:
        mark_fail(
            ctx,
            f"[{test.name}] organisation '{DETECTION_CUSTOMER}' could not be read or "
            f"made: {org.fault}",
        )
        return None
    return org


# ------------------------------------------------------------------------------
# Run Detection
# - Org, rule, hunt, first window, events, a queued run, the verdict and the
#   cleanup, each its own verdict line
# ------------------------------------------------------------------------------
def run_detection(ctx, test, ingest_url):
    if HUNT_RUNNER_SERVICE not in test.extra_services:
        mark_skip(
            ctx,
            f"[{test.name}] profile '{test.profile}' runs no '{HUNT_RUNNER_SERVICE}' "
            "(core footprint off), so no hunt can run",
        )
        return

    login = engine_login(ctx=ctx, purpose="make its rule and hunt", test=test)
    if login is None:
        return
    if not (runner_alive(ctx, test, login.token)):
        return
    if test.detection.get("from_search"):
        run_search_detection(ctx, test, ingest_url, login.token)
        return

    events = detection_events(test)
    rule = f"{test.marker}-rule"
    hunt = test.marker
    created = []
    landed = None
    try:
        org = ensure_detection_org(ctx, test, login.token, created)
        if org is None:
            return
        if not (create_detection_rule(ctx, test, login.token, rule)):
            return
        created.insert(0, ("rule", rule))
        if not (create_detection_hunt(ctx, test, login.token, hunt, rule)):
            return
        created.insert(0, ("hunt", hunt))

        print()
        landed = send_detection_events(ctx, test, ingest_url, events, org.tenant)
        if landed is None:
            return
        last_load_ms = detection_last_load(test)
        if last_load_ms is None:
            mark_fail(
                ctx, f"[{test.name}] the landed rows' _timestamp_load could not be read"
            )
            return
        queued = queue_detection_run(ctx, test, login.token, hunt, last_load_ms)
        if not (
            await_detection_coverage(ctx, test, login.token, hunt, last_load_ms, queued)
        ):
            return
        print()
        verify_detections(
            ctx,
            test,
            hunt,
            rule,
            landed,
            matching=_detection.set_labels(events, _detection.MATCHING),
            other=_detection.set_labels(events, _detection.OTHER),
        )
    finally:
        print()
        remove_detection_objects(ctx, test, login.token, created)
        if landed:
            LOGGER.info(
                f"The '{test.table}' and '{DETECTION_TABLE}' rows this test wrote "
                f"remain, tagged {test.marker}"
            )


# ==============================================================================
# Search Rule Tests
# - The rule made from a dfe-hyperdx search in the console, the hunt added and
#   added from the console's form, and the same exact-detections verdict
# ==============================================================================


# ------------------------------------------------------------------------------
# Admin Session
# - The token this run signed in with and the admin password it used, which the
#   engine wants again to change an account
# ------------------------------------------------------------------------------
def admin_session(*, token):
    return _reauth.Session(password=post._console_credential()[1], token=token)


# ------------------------------------------------------------------------------
# Reauth Headers
# - The grant the engine wants before it creates or deletes an account, for the
#   admin this run signed in as
# - None when the engine cannot be reached, so the change reports that itself
#   rather than aborting a cleanup
# ------------------------------------------------------------------------------
def reauth_headers(*, token, account):
    try:
        return _reauth.account_grant(
            account=account,
            base=post._engine_base(),
            session=admin_session(token=token),
        )
    except seed.ENGINE_FAULTS:
        return None


# ------------------------------------------------------------------------------
# Complete Setup
# - The organisation the hunt runs for and a user of the deployment's own, which
#   the console's setup wizard holds every other page back for
# - Each one this run had to make goes to the front of `created`, so the test
#   removes it after the hunt and the rule; one that already existed stays
# - On a fresh stack the seed's own org is named as yours, which the engine cannot un-name
# ------------------------------------------------------------------------------
def complete_setup(ctx, test, token, created):
    org = ensure_detection_org(ctx, test, token, created)
    if org is None:
        return None

    status, setup = engine_call(method="GET", path="/auth/setup-status", token=token)
    pending = ((setup or {}).get("initial_setup") or {}).get("pending_steps") or []
    if "organisations" in pending:
        # The seed's own org, created and named the way `make orgs` does it. The
        # engine cannot un-name your organisation, so a test org named here would
        # stay and make `make orgs` refuse to replace it.
        try:
            seed.seed_your_org(
                base=post._engine_base(), session=admin_session(token=token)
            )
        except (*seed.ENGINE_FAULTS, seed.SeedError) as error:
            LOGGER.error(f"[{test.name}] naming your organisation failed: {error}")
    if "first_user" in pending:
        # A real account nobody signs in as: the password is minted and dropped.
        account = {
            "username": SETUP_FIRST_USER,
            "groups": [SETUP_FIRST_GROUP],
            "password": secrets.token_urlsafe(24),
            "name": "E2E Analyst",
        }
        made, answer = engine_call(
            headers=reauth_headers(token=token, account=SETUP_FIRST_USER),
            method="POST",
            path="/auth/accounts",
            payload=account,
            token=token,
        )
        if made in (200, 201):
            created.insert(0, ("account", SETUP_FIRST_USER))
        else:
            LOGGER.error(
                f"[{test.name}] POST /auth/accounts returned "
                f"{problem_code(answer=answer, status=made)}"
            )
    if pending:
        status, setup = engine_call(
            method="GET", path="/auth/setup-status", token=token
        )
    initial = (setup or {}).get("initial_setup") or {}
    if status != 200 or initial.get("complete") is not True:
        mark_fail(
            ctx,
            f"[{test.name}] setup is still incomplete, so the console serves only its "
            f"wizard (pending: {initial.get('pending_steps')})",
        )
        return None
    mark_pass(
        ctx,
        f"[{test.name}] setup complete, with organisation '{org.display_name}' "
        f"(tenant id '{org.tenant}') for the hunt to run for",
    )
    return org


# ------------------------------------------------------------------------------
# dfe-hyperdx Ready
# - dfe-hyperdx answers the console's token and holds the source the search runs on
# ------------------------------------------------------------------------------
def hyperdx_ready(ctx, test, token):
    url = f"{post._hyperdx_base()}/sources"

    def _names():
        try:
            status, body = post._api_get_json(url, token=token)
        except post.ApiUnreachable:
            return None
        if status != 200 or not (isinstance(body, list)):
            return None
        return {source.get("name") for source in body if isinstance(source, dict)}

    names = poll_until(
        _names,
        timeout=HYPERDX_READY_TIMEOUT,
        interval=_detection.POLL_SECONDS,
        done=lambda got: got is not None and SEARCH_SOURCE in got,
    )
    if names is None or SEARCH_SOURCE not in names:
        mark_fail(
            ctx,
            f"[{test.name}] dfe-hyperdx offered no '{SEARCH_SOURCE}' source within "
            f"{HYPERDX_READY_TIMEOUT}s (sources: {sorted(names or [])})",
        )
        return False
    mark_pass(ctx, f"[{test.name}] dfe-hyperdx serves the '{SEARCH_SOURCE}' source")
    return True


# ------------------------------------------------------------------------------
# Seed Events
# - Both sets once more, sent before the search so the side panel has values
# ------------------------------------------------------------------------------
def seed_events(events):
    return {f"seed-{kind}": sets for kind, sets in events.items()}


# ------------------------------------------------------------------------------
# Verify Search Rule
# - The rule the console made scans the searched table and carries every filter
# ------------------------------------------------------------------------------
def verify_search_rule(ctx, test, token, rule_id, fragments):
    status, stored = engine_call(
        method="GET", path=f"/rules/{quote(rule_id)}", token=token
    )
    if status != 200 or not (isinstance(stored, dict)):
        mark_fail(ctx, f"[{test.name}] GET /rules/{rule_id} returned HTTP {status}")
        return None
    source = f"{test.database}.{test.table}"
    over = f"{stored.get('source_db')}.{stored.get('source_table')}"
    where = str(stored.get("where_clause") or "")
    problems = []
    if over != source:
        problems.append(f"it scans '{over}', not '{source}'")
    if stored.get("sql_errors"):
        problems.append(f"it carries SQL errors {stored['sql_errors']}")
    if not (where.strip()):
        problems.append("it has no WHERE, so it would match every row")
    missing = _search_rule.missing_fragments(where, fragments)
    if missing:
        problems.append(f"its WHERE drops {missing}")
    if problems:
        mark_fail(
            ctx,
            f"[{test.name}] rule '{rule_id}' is not the search: {'; '.join(problems)} "
            f"(WHERE: {where})",
        )
        return None
    mark_pass(
        ctx,
        f"[{test.name}] rule '{rule_id}' scans '{over}' with the search bar and the "
        f"side-panel filter in its WHERE: {where}",
    )
    return stored


# ------------------------------------------------------------------------------
# Open Console
# - A browser signed in as the account the suite's engine calls are made as
# ------------------------------------------------------------------------------
def open_console(ctx, test):
    shots = os.environ.get(SHOTS_DIR_ENV_VAR, "").strip()
    shots_dir = (
        Path(shots) if shots else Path(tempfile.mkdtemp(prefix=f"{RUN_ID}-shots-"))
    )
    headed = os.environ.get(HEADED_ENV_VAR, "").strip().lower() not in FALSY
    username, password = post._console_credential()
    pin = ""
    context = console_context()
    if context is not None:
        try:
            certificate = _console_tls.verify_console(
                context=context, environ=os.environ, url=DFE_UI_URL
            )
            pin = _console_tls.chrome_pin(certificate=certificate)
        except _console_tls.ConsoleTrustError as problem:
            mark_fail(ctx, f"[{test.name}] {problem}")
            return None
        anchors = (
            os.environ.get(_console_tls.CA_BUNDLE_VAR, "").strip()
        ) or "the system store"
        mark_pass(
            ctx,
            f"[{test.name}] {DFE_UI_URL} presents a certificate that verifies "
            f"against {anchors}",
        )
    try:
        console = _search_rule.Console(
            ui_url=DFE_UI_URL, shots_dir=shots_dir, headed=headed, trusted_spki=pin
        )
    except _search_rule.ConsoleError as error:
        mark_fail(ctx, f"[{test.name}] {error}")
        return None
    LOGGER.info(f"Screenshots go to '{shots_dir}'")
    try:
        console.sign_in(username=username, password=password)
    except Exception as error:
        console.shot("sign-in-failed")
        console.close()
        mark_fail(
            ctx, f"[{test.name}] the console did not sign '{username}' in: {error}"
        )
        return None
    mark_pass(ctx, f"[{test.name}] the console signed '{username}' in at {DFE_UI_URL}")
    return console


# ------------------------------------------------------------------------------
# Run Search Detection
# - Seed, search, Create Rule, the stored rule, the hunt form, the first window,
#   events, a run queued through the engine API, the verdict and the cleanup
# ------------------------------------------------------------------------------
def run_search_detection(ctx, test, ingest_url, token):
    search = test.detection["from_search"]
    search_filter = search["filter"]
    events = detection_events(test)
    seeds = seed_events(events)
    hunt = _search_rule.hunt_identifier(test.marker)
    target = f"{test.database}.{DETECTION_TABLE}"
    created = []
    landed = None
    console = None
    try:
        org = complete_setup(ctx, test, token, created)
        if org is None or not (hyperdx_ready(ctx, test, token)):
            return
        print()
        if send_detection_events(ctx, test, ingest_url, seeds, org.tenant) is None:
            return
        console = open_console(ctx, test)
        if console is None:
            return

        try:
            rule = console.create_rule_from_search(
                source=SEARCH_SOURCE,
                search=_search_rule.search_condition(
                    marker=test.marker, where=search["search"]
                ),
                filter_path=search_filter["path"],
                filter_value=search_filter["value"],
                # Held to the run, both filters leave exactly the seeded matches.
                view_rows=len(events[_detection.MATCHING]),
            )
        except _search_rule.ConsoleError as error:
            mark_fail(ctx, f"[{test.name}] {error}")
            return
        created.insert(0, ("rule", rule.rule_id))
        mark_pass(
            ctx,
            f"[{test.name}] Create Rule opened rule '{rule.rule_id}' in the console",
        )
        stored = verify_search_rule(
            ctx,
            test,
            token,
            rule.rule_id,
            fragments=[
                test.marker,
                search["search"],
                search_filter["path"],
                f"'{escape_literal(search_filter['value'])}'",
            ],
        )
        if stored is None:
            return

        picks = [
            _search_rule.HuntPick("Organisations", "", org.display_name),
            _search_rule.HuntPick("Source Table", "", test.table),
            _search_rule.HuntPick("Rules", rule.rule_id, stored["display_name"]),
        ]
        try:
            console.create_hunt(name=hunt, target=target, picks=picks)
        except _search_rule.ConsoleError as error:
            mark_fail(ctx, f"[{test.name}] {error}")
            return
        created.insert(0, ("hunt", hunt))
        mark_pass(ctx, f"[{test.name}] the console's hunt form created '{hunt}'")
        if not (await_hunt_pickup(ctx, test, token, hunt)):
            return

        print()
        landed = send_detection_events(ctx, test, ingest_url, events, org.tenant)
        if landed is None:
            return
        last_load_ms = detection_last_load(test)
        if last_load_ms is None:
            mark_fail(
                ctx, f"[{test.name}] the landed rows' _timestamp_load could not be read"
            )
            return
        # The console has no on-demand trigger, so the run goes through the engine API.
        queued = queue_detection_run(ctx, test, token, hunt, last_load_ms)
        if not (await_detection_coverage(ctx, test, token, hunt, last_load_ms, queued)):
            return
        print()
        verify_detections(
            ctx,
            test,
            hunt,
            rule.rule_id,
            landed,
            matching=_detection.set_labels(events, _detection.MATCHING),
            other=[
                *_detection.set_labels(events, _detection.OTHER),
                *_detection.set_labels(seeds, f"seed-{_detection.OTHER}"),
            ],
            severity=stored["severity"],
        )
    finally:
        if console is not None:
            console.close()
        print()
        remove_detection_objects(ctx, test, token, created)
        if landed:
            LOGGER.info(
                f"The '{test.table}' and '{DETECTION_TABLE}' rows this test wrote "
                f"remain, tagged {test.marker}"
            )


# ==============================================================================
# Source Tests
# - Sources made through the dfe-engine API the way the console makes them, each one's transform run in the instance the engine declares, then removed again
# ==============================================================================


# ------------------------------------------------------------------------------
# Engine Login
# - A login for the engine API, None once the failure is a verdict
# ------------------------------------------------------------------------------
def engine_login(
    *, ctx: TestContext, purpose: str, test: TestCase
) -> post.Login | None:
    # The engine container is new for every test, so no earlier lookup holds
    post.api_container.cache_clear()
    try:
        login = post.login(base=post.ENGINE_NETWORK_BASE)
    except seed.ENGINE_FAULTS as error:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] could not reach the engine API to {purpose}: {error}",
        )
        return None
    if login.fault:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] {login.fault}, so this test cannot {purpose}",
        )
        return None
    return login


# ------------------------------------------------------------------------------
# Make Source
# - One source the console's way: an earlier run's copy removed, the create, the deploy and an upload per fixture, each reply kept for its restart hints
# ------------------------------------------------------------------------------
def make_source(
    *,
    ctx: TestContext,
    replies: list[object],
    run: SourceRun,
    source: _sources.Source,
    test: TestCase,
    token: str,
) -> bool:
    path = _sources.source_path(source=source)
    removed, _ = engine_call(
        method="DELETE",
        path=path,
        timeout=post.ROUTING_DELETE_TIMEOUT_SECONDS,
        token=token,
    )
    if removed not in (200, 204, 404):
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] DELETE {path!r} of an earlier run's copy returned "
            f"HTTP {removed}",
        )
        return False
    request = _sources.create_request(source=source)
    status, body = engine_call(
        method="POST", path="/sources", payload=request, token=token
    )
    if status != 201:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] POST /sources returned HTTP {status}: {body!r}",
        )
        return False
    run.made.append(source)
    replies.append(body)

    deploy = _sources.deploy_path(source=source)
    status, body = engine_call(
        method="POST", path=deploy, timeout=seed.DEPLOY_TIMEOUT_SECONDS, token=token
    )
    fault = seed.deploy_fault(answer=body, status=status)
    if not (fault) and body.get("apps_sync_error"):
        fault = f"the apps could not follow the source: {body['apps_sync_error']!r}"
    if fault:
        mark_fail(ctx=ctx, label=f"[{test.name}] POST {deploy!r}: {fault}")
        return False
    replies.append(body)

    uploads = _sources.upload_requests(project_dir=PROJECT_DIR, source=source)
    for route, upload in uploads:
        status, body = engine_call(
            method="PUT", path=route, payload=upload, token=token
        )
        if status not in (200, 201):
            mark_fail(
                ctx=ctx,
                label=f"[{test.name}] PUT {route!r} returned HTTP {status}: {body!r}",
            )
            return False
        replies.append(body)
    mark_pass(
        ctx=ctx,
        label=f"[{test.name}] made and deployed source {source.name!r} on "
        f"{source.app!r}, {len(uploads)} file(s) uploaded",
    )
    return True


# ------------------------------------------------------------------------------
# Await Index
# - Every source listed in dfe-engine's env/<app>.instances, which it writes as it renders the instance's config, as {app: [source]}, None once one is still missing
# ------------------------------------------------------------------------------
def await_index(*, ctx: TestContext, test: TestCase) -> dict[str, list[str]] | None:
    def _complete(found: dict[str, list[str]]) -> bool:
        return not (_sources.unindexed(found=found, sources=test.sources))

    try:
        found = poll_until(
            done=_complete,
            interval=SOURCE_POLL_SECONDS,
            predicate=functools.partial(read_index, sources=test.sources),
            timeout=SOURCE_INDEX_TIMEOUT,
        )
    except SuiteEnvError as problem:
        mark_fail(ctx=ctx, label=f"[{test.name}] {problem}")
        return None
    missing = _sources.unindexed(found=found, sources=test.sources)
    if not (missing):
        return found
    mark_fail(
        ctx=ctx,
        label=f"[{test.name}] dfe-engine declared no {', '.join(missing)} in "
        f"env/<app>{instances.INDEX_SUFFIX} within {SOURCE_INDEX_TIMEOUT}s",
    )
    return None


# ------------------------------------------------------------------------------
# Start Instances
# - `make apply` for the engine's hints in this test's compose project, which bare compose calls then reach too, returning the services recreated or None on a failure
# ------------------------------------------------------------------------------
def start_instances(
    *,
    ctx: TestContext,
    files: list[str],
    found: dict[str, list[str]],
    hinted: list[str],
    run: SourceRun,
    test: TestCase,
) -> list[str] | None:
    plan = _sources.restart_plan(
        found=found,
        hinted=hinted,
        rendered_services=test.rendered_services,
        transport=test.transport,
    )
    if plan.ignored:
        LOGGER.info(
            f"Restart hint(s) for {', '.join(plan.ignored)} left alone: this test runs "
            "each on a config it mounts or not at all"
        )
    if plan.problems:
        mark_fail(ctx=ctx, label=f"[{test.name}] {'; '.join(plan.problems)}")
        return None

    try:
        pull_suite_env()
    except SuiteEnvError as problem:
        mark_fail(ctx=ctx, label=f"[{test.name}] {problem}")
        return None

    fragment = TMP_DIR / f"docker-compose.{RUN_ID}.{test.name}.instances.yml"
    # `extends` reads the committed service, never the dev overlay, so an instance of an app the dev build made gets its local image here
    built = (
        overlay_components(path=DEV_OVERLAY_FILE)
        if (str(DEV_OVERLAY_FILE) in files)
        else []
    )
    images = local_image_services(components=sorted(set(found) & set(built)))
    instances.write(
        env_dir=SUITE_ENV_MIRROR, images=images, instances=found, path=fragment
    )
    if not (run.swapped):
        run.compose_file = os.environ.get("COMPOSE_FILE")
        run.swapped = True
    os.environ["COMPOSE_FILE"] = os.pathsep.join([*files[1::2], str(fragment)])
    run.started = list(plan.started)

    command = ["docker", "compose", *files, "-f", str(fragment)]
    command += compose_profile_flags(test=test)
    command += ["up", "-d", "--force-recreate", "--no-deps"]
    command += sorted({*plan.started, *plan.recreated})
    result = run_cmd(args=command, capture=not (LOG_LEVEL == "DEBUG"))
    if result.returncode != 0:
        detail = ((result.stderr) or (result.stdout) or ("")).strip()
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] could not start {', '.join(plan.started)}: "
            f"{detail!r}",
        )
        return None
    on_render = (
        f" then recreated {', '.join(plan.recreated)}" if (plan.recreated) else ""
    )
    mark_pass(
        ctx=ctx,
        label=f"[{test.name}] started {', '.join(plan.started)}{on_render}, as the "
        "engine's hints ask",
    )
    return list(plan.recreated)


# ------------------------------------------------------------------------------
# Instance Ready
# - One service answers readiness inside its own container, as no instance publishes a port
# ------------------------------------------------------------------------------
def instance_ready(*, service: str) -> bool:
    result = run_cmd(
        args=[
            "docker",
            "compose",
            "exec",
            "-T",
            service,
            "curl",
            "-sf",
            INSTANCE_READY_URL,
        ],
        capture=True,
    )
    return result.returncode == 0


# ------------------------------------------------------------------------------
# Instance Up
# - One instance's container healthy, then answering readiness inside it
# ------------------------------------------------------------------------------
def instance_up(*, service: str) -> bool:
    if not (wait_healthy(service=service, timeout=SOURCE_READY_TIMEOUT)):
        return False
    ready = poll_until(
        interval=SOURCE_POLL_SECONDS,
        predicate=functools.partial(instance_ready, service=service),
        timeout=SOURCE_READY_TIMEOUT,
    )
    return bool(ready)


# ------------------------------------------------------------------------------
# Await Instances
# - Each recreated service and instance ready, then on the bus each instance's group joined, as a transform's consumer starts at the log end
# ------------------------------------------------------------------------------
def await_instances(
    *, ctx: TestContext, recreated: Sequence[str], test: TestCase
) -> bool:
    def _joined(problems: list[str]) -> bool:
        return problems == []

    def _render(problems: list[str]) -> str:
        return ("; ".join(problems)) or ("every source's consumer group joined")

    def _unjoined() -> list[str]:
        assigned = group_assignments()
        if assigned is None:
            return ["the broker did not describe its consumer groups"]
        return _sources.bindings_unassigned(assigned=assigned, bindings=bindings)

    bindings = _sources.bindings(sources=test.sources)
    if recreated and not (wait_for_stack(services=recreated)):
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] {', '.join(recreated)} never became ready on "
            "dfe-engine's render",
        )
        return False
    for source in test.sources:
        if not (instance_up(service=source.instance)):
            mark_fail(
                ctx=ctx,
                label=f"[{test.name}] {source.instance!r} not ready within "
                f"{SOURCE_READY_TIMEOUT}s",
            )
            report_unready(name=source.instance)
            return False
    names = ", ".join(source.instance for source in test.sources)
    mark_pass(ctx=ctx, label=f"[{test.name}] {names} healthy and ready")
    if test.transport != "kafka":
        return True

    problems = poll_until(
        done=_joined,
        interval=SOURCE_POLL_SECONDS,
        on_attempt=report_changes(render=_render),
        predicate=_unjoined,
        timeout=SOURCE_READY_TIMEOUT,
    )
    if problems:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] not joined within {SOURCE_READY_TIMEOUT}s, so load "
            f"sent now could be skipped: {'; '.join(problems)}",
        )
        return False
    mark_pass(
        ctx=ctx,
        label=f"[{test.name}] {', '.join(sorted(bindings))} joined, each on its "
        "landing topic",
    )
    return True


# ------------------------------------------------------------------------------
# Provision Sources
# - Login, then each source made with its instance declared, started and ready
# ------------------------------------------------------------------------------
def provision_sources(
    *, ctx: TestContext, files: list[str], run: SourceRun, test: TestCase
) -> bool:
    print()
    LOGGER.info(f"Making {len(test.sources)} source(s) through the dfe-engine API...")
    login = engine_login(ctx=ctx, purpose="make its sources", test=test)
    if login is None:
        return False
    replies = []
    for source in test.sources:
        made = make_source(
            ctx=ctx,
            replies=replies,
            run=run,
            source=source,
            test=test,
            token=login.token,
        )
        if not (made):
            return False
    found = await_index(ctx=ctx, test=test)
    if found is None:
        return False
    recreated = start_instances(
        ctx=ctx,
        files=files,
        found=found,
        hinted=_sources.hinted_services(replies=replies),
        run=run,
        test=test,
    )
    if recreated is None:
        return False
    return await_instances(ctx=ctx, recreated=recreated, test=test)


# ------------------------------------------------------------------------------
# Remove Sources
# - Each instance removed, then each source deleted and proved gone from the index, so neither the next test nor the stack this run found starts it
# ------------------------------------------------------------------------------
def remove_sources(*, ctx: TestContext, run: SourceRun, test: TestCase) -> None:
    def _gone(found: dict[str, list[str]]) -> bool:
        return not (found)

    stuck = []
    for service in run.started:
        result = compose_lifecycle(action=["rm", "--stop", "--force"], service=service)
        if result.returncode != 0:
            detail = ((result.stderr) or (result.stdout) or ("")).strip()
            stuck.append(f"{service!r} ({detail!r})")
    if run.swapped and run.compose_file is None:
        os.environ.pop("COMPOSE_FILE", None)
    elif run.swapped:
        os.environ["COMPOSE_FILE"] = run.compose_file
    if stuck:
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] instance(s) not removed: {'; '.join(stuck)}",
        )
    if not (run.made):
        return
    made = ", ".join(source.name for source in run.made)
    login = engine_login(ctx=ctx, purpose="remove its sources", test=test)
    if login is None:
        LOGGER.error(f"    Left on dfe-engine: {made}")
        return

    left = []
    for source in reversed(run.made):
        path = _sources.source_path(source=source)
        deleted, _ = engine_call(
            method="DELETE",
            path=path,
            timeout=post.ROUTING_DELETE_TIMEOUT_SECONDS,
            token=login.token,
        )
        status, _ = engine_call(method="GET", path=path, token=login.token)
        if status != 404:
            left.append(f"source {source.name!r} (DELETE {deleted}, then GET {status})")
    try:
        listed = poll_until(
            done=_gone,
            interval=SOURCE_POLL_SECONDS,
            predicate=functools.partial(read_index, sources=run.made),
            timeout=SOURCE_INDEX_TIMEOUT,
        )
    except SuiteEnvError as problem:
        mark_fail(ctx=ctx, label=f"[{test.name}] {problem}")
        return
    for app, names in sorted(listed.items()):
        index = f"env/{app}{instances.INDEX_SUFFIX}"
        left += [f"{name!r} still listed in {index!r}" for name in names]
    if left:
        mark_fail(ctx=ctx, label=f"[{test.name}] left on dfe-engine: {', '.join(left)}")
    else:
        mark_pass(
            ctx=ctx,
            label=f"[{test.name}] removed source(s) {made}, then dfe-engine declared "
            "none of their instances",
        )
    LOGGER.info(f"The tables of {made} remain, holding rows tagged {test.marker!r}")


# ------------------------------------------------------------------------------
# Verify Transformed
# - Every row this run landed in the test's table carries the `_tags` stamp the program its source uploads sets, which a record sent around the transform lacks
# ------------------------------------------------------------------------------
def verify_transformed(
    *, ctx: TestContext, source: _sources.Source, test: TestCase
) -> None:
    counts = None
    queries = _sources.stamp_queries(
        database=test.database, marker=test.marker, source=source, table=test.table
    )
    for query in queries:
        counts = _sources.stamp_counts(raw=ch_query(sql=query))
        if counts and counts[0]:
            break
    problems = _sources.stamp_problems(counts=counts, source=source, table=test.table)
    if problems:
        mark_fail(ctx=ctx, label=f"[{test.name}] {'; '.join(problems)}")
        return
    mark_pass(
        ctx=ctx,
        label=f"[{test.name}] all {counts[0]} rows of this run in {test.table!r} "
        f"carry the stamp {source.instance!r} sets",
    )


# ==============================================================================
# Test Functions
# - Functions for resolving test cases from config and running the test flow
# ==============================================================================


# ------------------------------------------------------------------------------
# Resolve Test Case
# - Builds a TestCase object from the config
# ------------------------------------------------------------------------------
def resolve_test_case(test_config, global_config):
    test_name = get_config("name", test_config, global_config, required=True)
    profile_name = get_config("profile", test_config, global_config, required=True)

    compose_profiles, services, extra_services = resolve_services_profile(
        profile_name, otel=get_config("otel", test_config, global_config)
    )

    # Apply any per-test config overrides
    overrides = test_config.get("config_overrides") or {}
    for svc_name, override_path in overrides.items():
        if svc_name not in services:
            error(
                f"[{test_name}] config_overrides for '{svc_name}' but service not in profile '{profile_name}'"
            )
        services[svc_name] = override_path

    outage = None
    if test_config.get("outage"):
        if not (isinstance(test_config["outage"], dict)):
            error(msg=f"[{test_name}] 'outage' must be a mapping")
        try:
            outage = _outage.outage_plan(
                default_interval=OUTAGE_INTERVAL_SECONDS,
                default_seconds=OUTAGE_DEFAULT_SECONDS,
                default_workers=OUTAGE_WORKERS,
                outage=test_config["outage"],
            )
        except ValueError as problem:
            error(msg=f"[{test_name}] {problem}")
        named = {
            "spool": [outage.spool_service],
            "dead_letters": [outage.dead_letter_service],
            "archive": list(outage.archive_services),
        }
        for key, names in named.items():
            for name in names:
                if name and name not in services:
                    error(
                        msg=f"[{test_name}] outage '{key}' reads '{name}', which "
                        f"profile '{profile_name}' does not run"
                    )
        if outage.poison_file and not ((PROJECT_DIR / outage.poison_file).is_file()):
            error(
                msg=f"[{test_name}] poison data file '{outage.poison_file}' not found"
            )

    detection = test_config.get("detection") or {}
    engine_environment = {}
    if detection:
        if outage:
            error(f"[{test_name}] a test is an outage or a detection test, not both")
        from_search = detection.get("from_search") or {}
        if from_search:
            search_filter = from_search.get("filter") or {}
            if not (str(from_search.get("search") or "").strip()):
                error(f"[{test_name}] from_search names no 'search' for the search bar")
            if not (search_filter.get("path") and search_filter.get("value")):
                error(
                    f"[{test_name}] from_search names no side-panel 'filter' path and value"
                )
            compose_profiles = [*compose_profiles, HYPERDX_PROFILE]
            extra_services = [*extra_services, *HYPERDX_SERVICES]
            engine_environment = dict(HYPERDX_ENGINE_ENVIRONMENT)
        elif not (str(detection.get("where") or "").strip()):
            error(f"[{test_name}] detection names no 'where' for its rule")
        for kind in (_detection.MATCHING, _detection.OTHER):
            data_file = detection.get(kind)
            if not (data_file) or not ((PROJECT_DIR / data_file).is_file()):
                error(
                    f"[{test_name}] detection '{kind}' names no data file that exists"
                )

    transport = "kafka" if (KAFKA_BACKEND_PROFILE in compose_profiles) else "grpc"
    expected_topics = get_config(
        global_config=global_config,
        is_list=True,
        path="expected_topics",
        test_config=test_config,
    )
    table = get_config(
        default_value=TARGET_TABLE,
        global_config=global_config,
        path="table",
        test_config=test_config,
    ).replace("-", "_")
    sources, problems = _sources.parse(
        project_dir=PROJECT_DIR, raw=test_config.get("sources")
    )
    if problems:
        error(msg=f"[{test_name}] {'; '.join(problems)}")
    rendered_services = []
    if sources:
        try:
            enabled = _sources.enabled_apps(
                profile_name=profile_name,
                text=SERVICE_PROFILES_FILE.read_text(encoding="utf-8"),
            )
        except resolve_profile.ProfileError as refused:
            error(msg=f"[{test_name}] {refused.msg}")
        for source in sources:
            reason = seed.skip_reason(
                body=_sources.create_request(source=source),
                kind="sources",
                per_source_apps=enabled,
            )
            if reason:
                error(
                    msg=f"[{test_name}] profile {profile_name!r} cannot run source "
                    f"{source.name!r}: {reason}"
                )
        problems = _sources.target_problems(
            outage_sources=(outage.sources if outage else None) or ({}),
            sources=sources,
            table=table,
        )
        if outage and outage.service:
            problems += _sources.outage_problems(
                service=outage.service, sources=sources
            )
        if problems:
            error(msg=f"[{test_name}] {'; '.join(problems)}")
        engine_environment |= _sources.engine_environment(
            profile_name=profile_name, transport=transport
        )
        rendered_services = [
            service for service in SOURCE_RENDERED_SERVICES if service in services
        ]
        expected_topics = _sources.merged_topics(
            expected_topics=expected_topics, sources=sources, transport=transport
        )

    return TestCase(
        name=test_name,
        profile=profile_name,
        compose_profiles=compose_profiles,
        services=services,
        data_file=get_config("data_file", test_config, global_config, required=True),
        database=get_config(
            "database", test_config, global_config, default_value=TARGET_DB
        ).replace("-", "_"),
        table=table,
        expected_topics=expected_topics,
        extra_services=extra_services,
        expected_http=get_config(
            "expected_http", test_config, global_config, is_list=True
        ),
        marker=f"{RUN_ID}-{test_name}",
        outage=outage,
        detection=detection,
        engine_environment=engine_environment,
        sources=sources,
        rendered_services=rendered_services,
        transport=transport,
    )


# ------------------------------------------------------------------------------
# Run Test
# - Executes the test flow for a given TestCase
# ------------------------------------------------------------------------------
def run_test(ctx, mode, test, persistent_services):
    # Ensure configuration files exist for services used by this test
    for svc_name, config_path in test.services.items():
        if not ((PROJECT_DIR / config_path).exists()):
            error(
                f"[{test.name}] Config for '{svc_name}' not found: '{PROJECT_DIR / config_path}'"
            )

    # Print header with test details and configuration for visibility
    print()
    print("------------------------------------------------------------")
    print(f"E2E Test: {test.name}")
    print(f"  - Profile: {test.profile}")
    if test.detection:
        print(f"  - Matching: {test.detection[_detection.MATCHING]}")
        print(f"  - Other: {test.detection[_detection.OTHER]}")
    else:
        print(f"  - Data File: {test.data_file}")
    if test.outage:
        plan = test.outage
        if plan.pause_service:
            print(f"  - Pause: '{plan.pause_service}' frozen for {plan.pause_seconds}s")
        if plan.service:
            method = _outage.method_of(plan=plan)
            print(f"  - Outage: '{plan.service}' {method.done}, down {plan.seconds}s")
        print(
            f"  - Load: {plan.workers} workers, {plan.interval}s between each one's requests"
        )
        if plan.loss != "forbidden":
            print(f"  - Loss: {plan.loss}")
        if plan.poison_file:
            limit = f", {plan.poison_limit} at most" if plan.poison_limit else ""
            print(
                f"  - Poison: one in {plan.poison_every}{limit} from {plan.poison_file}"
            )
    if test.detection.get("from_search"):
        search = test.detection["from_search"]
        print(
            f"  - Detection: rule from a search of '{search['search']}' filtered to "
            f"{search['filter']['path']} = {search['filter']['value']}"
        )
    elif test.detection:
        print(f"  - Detection: rule where {test.detection['where']}")
    for source in test.sources:
        variant = f" ({source.variant!r})" if (source.variant) else ""
        print(f"  - Source: {source.name!r}, run by {source.instance!r}{variant}")
    for svc_name in sorted(test.services):
        print(f"  - {svc_name} Config: {test.services[svc_name]}")
    if test.database != RUN_ID.replace("-", "_"):
        print(f"  - ClickHouse Database: {test.database}")
    if test.table != test.name.replace("-", "_"):
        print(f"  - ClickHouse Table: {test.table}")
    print("------------------------------------------------------------")

    # Generate a per-run loader config with the test database and table
    effective_services = dict(test.services)
    if "dfe-loader" in effective_services:
        effective_services["dfe-loader"] = generate_tmp_loader_config(
            database=test.database,
            loader_config=effective_services["dfe-loader"],
            own_tables={source.name for source in test.sources},
            sources=(test.outage.sources if test.outage else None) or ({}),
            table=test.table,
        )

    # The compose broker anchor and dfe-engine's bus settings follow this test's transport rather than make's
    os.environ.update(_sources.engine_transport(transport=test.transport))

    # Start the stack (Kafka profiles: infra first, create topics, then full stack)
    files = stack_up(mode=mode, services=effective_services, test=test)
    if files is None:
        mark_fail(ctx, f"[{test.name}] Stack failed to start")
        stack_down(keep_services=persistent_services or None)
        return

    # Wait for the stack to be healthy before proceeding
    if not (wait_for_stack(test.services)):
        mark_fail(ctx, f"[{test.name}] Stack failed to reach healthy state")
        dump_logs()
        stack_down(keep_services=persistent_services or None)
        return

    # A service on another config tests another path, so nothing after it counts.
    print()
    if not (verify_config_mounts(ctx, test, effective_services)):
        dump_logs()
        stack_down(keep_services=persistent_services or None)
        return

    run = SourceRun()
    try:
        if not (test.sources) or (
            provision_sources(ctx=ctx, files=files, run=run, test=test)
        ):
            run_checks(ctx=ctx, effective_services=effective_services, test=test)
    finally:
        if test.sources:
            print()
            remove_sources(ctx=ctx, run=run, test=test)

    # Dump container logs for debugging purposes, then tear down the stack if configured to do so
    dump_logs()
    print()
    if stack_is_up():
        stack_down(keep_services=(persistent_services) or (None))

    # Print footer for test separation in logs
    print("------------------------------------------------------------")


# A known issue absorbs only answer and landing failures
KNOWN_ISSUE_FAILURES = ("requests got no HTTP answer", "accepted records never reached")


def settle_known_issue(*, ctx, failures_before, test):
    issue = test.outage.known_issue
    new = ctx.failures[failures_before:]
    absorbed = [label for label in new if any(m in label for m in KNOWN_ISSUE_FAILURES)]
    if absorbed:
        del ctx.failures[failures_before:]
        ctx.failures.extend(label for label in new if label not in absorbed)
        ctx.failed -= len(absorbed)
        mark_skip(
            ctx=ctx,
            label=f"[{test.name}] KNOWN ISSUE {issue}: {len(absorbed)} answer or landing "
            "check(s) failed as expected",
        )
    elif not (new):
        mark_fail(
            ctx=ctx,
            label=f"[{test.name}] passed, so {issue} looks fixed: remove its `known_issue`",
        )


# ------------------------------------------------------------------------------
# Run Checks
# - The test's own flow on a healthy stack: an outage, a detection or a send, then the stamp, topic, HTTP and self-monitoring checks it owes
# ------------------------------------------------------------------------------
def run_checks(
    *, ctx: TestContext, effective_services: dict[str, str], test: TestCase
) -> None:
    ingest_service = "dfe-receiver"
    ingest_url = DFE_RECEIVER_INGEST_URL
    if test.outage:
        failures_before = len(ctx.failures)
        run_outage(ctx, test, effective_services, ingest_url, ingest_service)
        if test.outage.known_issue:
            settle_known_issue(ctx=ctx, failures_before=failures_before, test=test)
    elif test.detection:
        run_detection(ctx, test, ingest_url)
    else:
        # Baseline the landing table before send so verification measures the delta
        # this run contributes (the engine-provisioned table is shared, not per-run).
        baseline = ch_count(test.database, test.table)
        # The archive volume outlives the stack, so an archiver is judged on what
        # it writes after this baseline, never on files an earlier run left.
        archive_baselines = {
            service: (
                directory,
                (container_files(directory=directory, service=service)) or ({}),
            )
            for service, directory in archive_targets(test, effective_services).items()
        }
        send_events(
            ctx,
            test.name,
            test.marker,
            test.data_file,
            test.database,
            test.table,
            ingest_url,
        )

        # Verify the events landed in ClickHouse (row-count delta from the baseline)
        print()
        verify_table(
            ctx,
            test.name,
            test.database,
            test.table,
            baseline,
            ctx.total_sent,
            test.marker,
        )

        if archive_baselines:
            print()
            verify_archive(ctx, test.name, archive_baselines)

    # A program the table's source uploads stamps every record it runs on
    stamping = _sources.stamping_source(sources=test.sources, table=test.table)
    if stamping is not None:
        print()
        verify_transformed(ctx=ctx, source=stamping, test=test)

    # If the test runs Kafka and expected topics are defined, verify the topics exist
    if KAFKA_BACKEND_PROFILE in test.compose_profiles and test.expected_topics:
        print()
        verify_topics(ctx, test.name, test.expected_topics)

    if test.expected_http:
        print()
        verify_http(ctx, test.name, test.expected_http)

    if OTEL_SERVICE in test.extra_services:
        print()
        verify_self_monitoring(ctx, test.name)


# ------------------------------------------------------------------------------
# Run Suite
# - Reads the project, stops it, builds and runs every test, then puts the project
#   back as it was found on every way out, a SIGTERM included
# ------------------------------------------------------------------------------
def run_suite(ctx, mode, tests, persistent_services):
    found = project_containers()
    if found is None:
        error("the running stack could not be read, so nothing was stopped")
    change = _stack_state.profile_change(
        engine_environment=running_engine_environment(), environ=FOUND_ENVIRON
    )
    if change:
        error(msg=f"Nothing was stopped: {change}")
    expected = expected_hashes(found)
    project = found_project()
    # A killed run leaves its suite project behind, holding the host ports and its old volumes.
    name = _stack_state.suite_environ(os.environ, project=project)[
        "COMPOSE_PROJECT_NAME"
    ]
    foreign = foreign_suite_project(name)
    if foreign:
        error(
            msg=f"Nothing was stopped: compose project '{name}' is not removed, as {foreign}. If it is a leftover of this suite, run `docker compose --project-name {name} --profile '*' down --volumes`"
        )
    suite_down(name)
    SUITE_PROJECT_FILE.parent.mkdir(exist_ok=True, parents=True)
    SUITE_PROJECT_FILE.write_text(name, encoding="utf-8")
    suite_project = None
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))
    try:
        # Every service, ClickHouse too: the suite's own takes its host ports.
        if stack_is_up():
            print()
            stack_down()
        suite_project = isolate_suite(project)

        # Build only the DFE services the selected tests need, each source's app among them
        needed = set()
        for test in tests:
            needed |= set(test.services) | {source.app for source in test.sources}
        build_images(dfe_services=needed, mode=mode)

        for test in tests:
            run_test(ctx, mode, test, persistent_services)
    finally:
        put_back(ctx, found, expected, suite_project)


# ==============================================================================
# Miscellaneous Functions
# ==============================================================================


# ------------------------------------------------------------------------------
# Cleanup
# - Removes any temporary files and databases created during the test run
# ------------------------------------------------------------------------------
def cleanup(clickhouse_config):
    # Only this run's directory: the rest of `.tmp/` holds other tools' caches
    if TMP_DIR.exists():
        rmtree(TMP_DIR)
    if clickhouse_config.get("drop_database", False):
        ch_query(f"DROP DATABASE IF EXISTS {RUN_ID.replace('-', '_')}")


# ------------------------------------------------------------------------------
# Error
# - Logs an error message and exits with the specified code
# ------------------------------------------------------------------------------
def error(msg, test_name="", code=1, level=50):
    LOGGER.log(level, f"{f'[{test_name}] ' if (test_name) else ''}{msg}")
    sys.exit(code)


# ------------------------------------------------------------------------------
# Require Command
# - Identifies if a command is in the system PATH and exits with an error if not
# ------------------------------------------------------------------------------
def require_command(name):
    if which(name) is None:
        error(f"'{name}' not found. Please install it first")


# ------------------------------------------------------------------------------
# Setup Logging
# - Configures the logging system with custom levels and formatting
# ------------------------------------------------------------------------------
def setup_logging():
    logging.addLevelName(SKIP_LEVEL, "SKIP")
    logging.addLevelName(PASS_LEVEL, "PASS")
    logging.addLevelName(FAIL_LEVEL, "FAIL")
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ColouredFormatter("%(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))


# ==============================================================================
# Main
# ==============================================================================


def parse_args():
    parser = argparse.ArgumentParser(
        description="Config-driven e2e test runner for the DFE Docker stack"
    )
    parser.add_argument(
        "tests",
        nargs="*",
        help="test names to run; every test of the selected kind when omitted",
    )
    parser.add_argument(
        "--outages",
        action="store_true",
        help="run the outage tests, which stop a service under load, instead of the default suite",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # Initial setup with logging, test context and start_time
    setup_logging()
    ctx = TestContext()
    start_time = datetime.now().astimezone()

    # Print header with test suite information and config details
    print("============= DFE Docker End-to-End Test Suite =============")
    print()
    print(f"Config:     {TEST_CONFIG}")
    print(f"Run ID:     {RUN_ID}")
    print(f"Log level:  {LOG_LEVEL}")
    print(f"Start Time: {start_time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    print(f"Console:    {DFE_UI_URL}")
    print()
    print("============================================================")

    # Ensure required commands are available. Not curl -- this harness speaks HTTP
    # through urllib and has not shelled out to curl for some time.
    require_command("docker")

    # A CA bundle that cannot load fails every console check alike, so it stops
    # the run before any stack starts.
    try:
        console_context()
    except _console_tls.ConsoleTrustError as problem:
        error(str(problem))

    # Confirm test configuration file exists and load it
    if not (TEST_CONFIG.exists()):
        error(f"Test configuration file '{TEST_CONFIG}' could not be found")
    config = load_config(TEST_CONFIG)

    # Build global_config from the config sections (global + clickhouse) so that
    # get_config can resolve dotted paths like "clickhouse.drop_database"
    global_config = config.get("global", {}).copy()
    global_config["clickhouse"] = config.get("clickhouse", {})

    persistent_services = get_config("persistent_services", {}, global_config)
    mode = get_config("mode", {}, global_config)

    # Resolve which tests to run - CLI args filter, otherwise every test of the
    # selected kind. Outage tests stop services, so they run only on --outages.
    configured = config.get("tests", [])
    other_target = "make test-e2e" if (args.outages) else "make test-resilience"

    tests_to_run = []
    if args.tests:
        by_name = {test_config.get("name"): test_config for test_config in configured}
        for test_name in args.tests:
            test_config = by_name.get(test_name)
            if test_config is None:
                mark_skip(
                    ctx,
                    f"Test name '{test_name}' could not be found in config '{TEST_CONFIG}'",
                )
            elif bool(test_config.get("outage")) != args.outages:
                mark_skip(
                    ctx, f"Test '{test_name}' runs under '{other_target}', not this one"
                )
            else:
                tests_to_run.append(resolve_test_case(test_config, global_config))
    else:
        for test_config in configured:
            if bool(test_config.get("outage")) == args.outages:
                tests_to_run.append(resolve_test_case(test_config, global_config))

    if tests_to_run:
        run_suite(ctx, mode, tests_to_run, persistent_services)

    # Post test execution cleanup
    cleanup(global_config.get("clickhouse", {}))

    # Capture end time for test suite completion and calculate duration
    end_time = datetime.now().astimezone()
    duration = end_time - start_time

    # Print footer with test results summary and end time
    print()
    print("========================== Results =========================")
    print()
    print(f"Passed:     {ctx.passed}")
    print(f"Failed:     {ctx.failed}")
    print(f"Skipped:    {ctx.skipped}")
    print(f"Total:      {ctx.passed + ctx.failed + ctx.skipped}")
    print(f"End Time:   {end_time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    print(
        f"Duration:   {int(duration.total_seconds()) // 60}m {int(duration.total_seconds()) % 60}s"
    )
    print()
    print("============================================================")

    # A SKIP is not a pass. Both things that skip here mean the suite did not
    # check what it claims to: a marker column it could not locate (so the run
    # silently falls back to the weak row-count delta the marker exists to
    # replace), or a test name that does not exist in the config (so the thing
    # you asked to run never ran). Exiting 0 on either lets CI go green over an
    # assertion that was never made.
    if ctx.failed > 0 or ctx.skipped > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
