#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         scripts/post.py
#  Purpose:      Power-on self test - prove the running stack moves data end to end
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Power-on self test (POST) for a stack that is ALREADY running.

Seven claims. SUBSCRIPTION: where the tier has a bus, the loader is fetching at
least one topic -- asserted once the injected events land, because a topic nothing
has been written to carries no lag series, and as the diagnosis when they do not.
INGEST: uniquely-marked events put in at the ingest edge come out as those exact
rows in ClickHouse. SELF-MONITORING: when the profile runs a collector, the
stack's own telemetry is landing FRESH in the otel database, every service that
pushes is in it under its own name (the hunt runner with its own hunt metrics),
the collector's Kafka topic metrics are there on a tier with a broker,
and each named service's stdout is landing under its own name. OBSERVABILITY: dfe-hyperdx holds the sources this deployment
seeds it and the dashboards the engine ships, read over the compose network
through the proxy that fronts it. CONSOLE: those same marked rows read back
through the engine query API that dfe-ui uses, so the data is not merely stored but
reachable from the surface an operator works in. HUNTS: a hunt created through the
API while the runner is already running is picked up without a restart, and a run
queued through the API detects exactly the events its rule matches and none of its
near misses, all carrying the tenant id of the org the hunt runs for.
ROUTING: where the engine renders this tier's app config, a source created
through the API reaches the RUNNING receiver, and a record matching its rule
lands in a table of its own. None of the seven is "the containers started" or
"the ports answer".

The INGEST claim is transport-agnostic by construction: it posts to the ingest
edge and reads ClickHouse, so it runs identically on the Kafka and the gRPC
(kafka-less) profiles. A self test that only worked on one transport would be a
self test for the transport, not for the stack. SUBSCRIPTION is the one claim
that is bus-shaped, and it SKIPS where the resolved tier has no bus.

OPT-OUT, not opt-in: it runs unless `DFE_POST_ENABLED=false`. Something that only
runs when you remember to ask for it is not a power-on self test.

`DFE_POST_INGEST_ONLY=1` is what the daemon updater asks of a stack before it
leaves it: the INGEST claim, plus the secrets and the broker licence violation a
restack would not repair. `DFE_POST_ENABLED=false` leaves those two checks on.

An engine that issues its bootstrap admin a password to replace at first login
refuses that account every route but the change itself. POST makes the change,
records the new password in env/engine.env where the engine, `make creds` and the
next run read it, then logs in again.

Exit codes:
  0  every claim the active profile can make, held (or POST is switched off)
  1  a claim failed, could not be checked, or the run asserted nothing at all --
     each SKIP is honest on its own, but a run that proved nothing must not read
     as a pass

Deliberately NOT a Docker HEALTHCHECK or a component entrypoint step. This
assertion is cross-service and needs the whole stack up, which no single
container can see; and a HEALTHCHECK repeats forever, so it would re-inject test
data into a production ingest path on a timer. See docs and the plan for the
per-component preflight (`selftest`) that WOULD belong in a component image --
that is a scalo contract change, not a Compose one.
"""

import datetime
import functools
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import typing
from pathlib import Path
from urllib.parse import quote

# Bytecode for the repo modules imported below goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

import _detection  # noqa: E402
import instances  # noqa: E402
from _common import (  # noqa: E402
    ACCESS_SUMMARY_FILE,
    COMPOSE_FILE,
    DOTENV_CEILING,
    DOTENV_FILE,
    ENGINE_COMPONENT,
    FALSY,
    INGEST_ONLY_KEY,
    INGEST_TOKEN_FILE,
    POST_ENABLED_KEY,
    POST_SERVICES_ENV,
    REPO_ROOT,
    _compose_env,
    _env_file,
    _env_file_values,
    _load_dotenv,
    _load_env_file,
    _print,
    _profile_mk_value,
    _rel_path,
    _resolved_profiles,
    in_stack,
)
from _common import _resolved_services as _profile_services  # noqa: E402
from stack import UPDATE_WIPES_ENV  # noqa: E402
from _pipeline import (  # noqa: E402
    MARKER_EXPRESSIONS,
    _decoded,
    ch_count,
    ch_execute,
    ch_int,
    ch_marker_count,
    ch_query,
    escape_literal,
    http_delete,
    http_delete_json,
    http_get,
    http_get_json,
    http_post,
    http_post_json,
    http_put_json,
    marked_event,
    otel_fresh_counts,
    poll_until,
)
from creds import access_values, write_summary  # noqa: E402
from init import GENERATED_SECRETS, _mint, _setting_key  # noqa: E402

# Kept small on purpose. This proves the path works; the e2e suite is what
# exercises volume. A self test that writes thousands of rows into a production
# landing table every boot is a self test nobody leaves enabled.
EVENT_COUNT = 3

# How long to wait for rows to appear. The pipeline is asynchronous (and via
# Kafka, genuinely so), and the timeout is the stuck-dependency backstop rather
# than an expected duration.
LAND_TIMEOUT_SECONDS = 60.0
LAND_INTERVAL_SECONDS = 3.0

# Both deletes run asynchronously and the rows are polled until gone, so a large
# table cannot hold a request past its timeout.
CLEANUP_TIMEOUT_SECONDS = 60.0
CLEANUP_INTERVAL_SECONDS = 2.0
CLEANUP_STATEMENT_TIMEOUT_SECONDS = 30
# How ClickHouse refuses a lightweight DELETE on a table with projections, under a
# table-level lightweight_mutation_projection_mode that no query setting overrides.
PROJECTION_REFUSAL = ("Code: 344", "projection")

# How long to wait for the ingest component to report ready. `make dev`/`make ci`
# do not pass `--wait` to `docker compose up`, so this runs while containers are
# still warming; a single probe would decide "not ready" a second after boot.
READY_TIMEOUT_SECONDS = 90.0
READY_INTERVAL_SECONDS = 2.0

# Subscription assertion. A loader whose topic resolver matches nothing stays
# healthy and consumes nothing, which surfaces only as rows that never arrive.
LOADER_SERVICE = "dfe-loader"
LOADER_PROMETHEUS_PORT = "9091"
# rdkafka reports a partition's consumer lag only while it is assigned and the
# group holds a committed offset there, so the series appears after the first
# record is consumed and a topic label is the subscription, not the config.
LOADER_TOPIC_METRIC = "rdkafka_topic_partition_consumer_lag"
LOADER_TOPIC_LABEL = "topic"
# How long a new topic can wait for the loader to subscribe: scalo-rs
# `kafka.topic_refresh_secs`, which dfe-loader has no setting for and leaves at 60.
LOADER_TOPIC_REFRESH_SECONDS = 60.0
# rdkafka publishes its statistics every 5s, so this covers two missed refreshes
# rather than an expected duration.
LOADER_TOPIC_TIMEOUT_SECONDS = 2 * LOADER_TOPIC_REFRESH_SECONDS + 30.0
LOADER_TOPIC_INTERVAL_SECONDS = 5.0
# `.tmp/profile.mk`'s resolved answer to "does this deployment have a bus", so the claim is skipped on the gRPC tiers rather than failing on them
TRANSPORT_BUS_KEY = "DFE_TRANSPORT_BUS_PRESENT"

TARGET_DB = "dfe"
# The engine's catch-all landing table behind its core `main` source, which DFE_POST_TABLE overrides
TARGET_TABLE = "main"

# Schema control. dfe-engine applies every ClickHouse object and every bootstrap
# topic at its own startup and names a `schema` check on /readyz that is true
# only once that pass converged. The window covers a cold ClickHouse, which the
# engine retries for DFE_ENGINE_CLICKHOUSE_BOOTSTRAP_WAIT_SECONDS (180) first.
ENGINE_SERVICE = "dfe-engine"
SCHEMA_READY_CHECK = "schema"
READY_STATUS = "ready"
# The route that reports the pass. It arrived with schema control in engine
# v1.21.0, so an engine that 404s it has no schema check to wait on.
SCHEMA_STATUS_PATH = "/api/v1/system/schema"
SCHEMA_TIMEOUT_SECONDS = 300.0
SCHEMA_INTERVAL_SECONDS = 5.0
# What one read of the engine says. None is the fourth answer: nothing replied.
SCHEMA_CONVERGED = "converged"
SCHEMA_PENDING = "pending"
SCHEMA_UNSERVED = "unserved"

# Self-monitoring assertion. The collector batches on a 5s timeout and the SDKs
# export on their own interval, so the window is generous and the timeout is the
# stuck-dependency backstop.
OTEL_SERVICE = "otel-collector"
OTEL_FRESH_WINDOW_SECONDS = 300
OTEL_TIMEOUT_SECONDS = 120.0
OTEL_INTERVAL_SECONDS = 5.0
# Container stdout reaches the collector over Docker's fluentd log driver, which
# the Makefile wires up alongside the collector unless this is false. Named on
# its own because metrics arriving says nothing about whether logs are.
OTEL_LOGS_TABLE = "otel_logs"
CONTAINER_LOGS_KEY = "DFE_CONTAINER_LOGS_ENABLED"
# The services whose logs a stack has to be able to show. Every DFE service ships
# them; these three are the data path plus the control plane.
CONTAINER_LOG_SERVICES = ("dfe-engine", "dfe-loader", "dfe-receiver")

# The services whose OWN metrics have to reach the otel database, as name prefixes
# so a per-source instance (dfe-transform-vrl-filebeat) is covered by its app.
# dfe-ui pushes over OTLP/HTTP like the rest
OTEL_PUSHER_PREFIXES = (
    "dfe-archiver",
    "dfe-engine",
    "dfe-fetcher",
    "dfe-hunt-runner",
    "dfe-loader",
    "dfe-receiver",
    "dfe-transform-elastic",
    "dfe-transform-vector",
    "dfe-transform-vrl",
    "dfe-ui",
)
# The first dfe-ui release that pushes metrics
UI_VERSION_KEY = "DFE_UI_VERSION"
UI_PUSHES_METRICS_FROM = (1, 7, 40)
# Metrics only: traces are sampled at 0.05, so a service missing from them is a
# sampling outcome rather than one that is not exporting.
OTEL_METRICS_TABLES = (
    "otel_metrics_gauge",
    "otel_metrics_histogram",
    "otel_metrics_sum",
)
# The Rust apps push on a 60s export interval, so this outlasts one whole interval
# plus the stagger between a service starting and the check asking.
OTEL_SERVICE_TIMEOUT_SECONDS = 180.0
# The runner records these on every tick, due hunts or none. Its counters wait for a fire.
HUNT_RUNNER_SERVICE = "dfe-hunt-runner"
HUNT_RUNNER_METRICS = ("dfe_hunt_backlog", "dfe_hunt_tick_duration_seconds")
# The ServiceName the collector's kafka_metrics pipeline sets, and two metrics only a topic read produces
KAFKA_METRICS_SERVICE = "kafka"
KAFKA_TOPIC_METRICS = ("kafka.partition.current_offset", "kafka.topic.partitions")

# dfe-hyperdx assertion. The team is created by the first identified request, its
# sources are seeded with it, and the dashboard provisioner runs on a one-minute
# cron -- so this polls rather than probing once.
HYPERDX_SERVICE = "dfe-hyperdx"
HYPERDX_SEEDED_SOURCES = (
    "clickhouse_system",
    "hunts",
    "main",
    "otel_logs",
    "otel_metrics",
    "otel_traces",
)
HYPERDX_TIMEOUT_SECONDS = 180.0
HYPERDX_INTERVAL_SECONDS = 5.0

# dfe-hyperdx and the engine answer on UI-class ports, and whether those reach the
# host is a deployment dial: DFE_HYPERDX_UI_EXTERNAL=false publishes neither
# dfe-hyperdx origin, and a published UI port binds DFE_UI_BIND_HOST rather than the
# ingest address. Both APIs are therefore read over the compose network, where the
# addresses are the container ports and hold on every exposure setting.
API_EXEC_SERVICE = "dfe-engine"
API_REQUEST_KEY = "DFE_POST_API_REQUEST"
ENGINE_NETWORK_ORIGIN = "http://dfe-engine:8000"
ENGINE_NETWORK_BASE = f"{ENGINE_NETWORK_ORIGIN}/api/v1"
HYPERDX_NETWORK_BASE = "http://dfe-hyperdx-proxy:8000"
# Long enough for docker to start the exec on a loaded host, on top of whatever
# the request itself is given.
API_EXEC_MARGIN_SECONDS = 10
# The bundled broker, kept off Redpanda's Enterprise features
BROKER_SERVICE = "kafka-redpanda"
# Set, the broker runs Enterprise features under that licence
BROKER_LICENCE_VAR = "REDPANDA_LICENSE"

# The console login's name, and its password, which a forced change writes back to the same file.
ADMIN_NAME_KEY = "DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME"
ADMIN_PASSWORD_KEY = "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD"
# The owner's own password change, the one call the engine serves an account that
# is still on the password it was issued.
CHANGE_PASSWORD_PATH = "/auth/accounts/reset-password"
_FORCED_CHANGE_BANNER = "## Changed at login when the engine forced a password change"

# Console assertion. dfe-ui holds no ClickHouse credential of its own -- it reads
# through the engine's query API -- so exercising that API with the break-glass
# login is what proves the console can see the data.
UI_QUERY_SERVICES = ("dfe-engine", "dfe-ui")
UI_QUERY_DATASOURCE = "clickhouse:default"
UI_QUERY_TIMEOUT_SECONDS = 30.0
UI_QUERY_INTERVAL_SECONDS = 3.0

# Hunt assertion. The runner runs the engine image off the ENGINE's config volume,
# so a hunt the API writes is a file the runner reads -- which is what makes
# "created while the runner was already up" a claim worth making.
HUNT_SERVICES = ("dfe-engine", "dfe-hunt-runner")
HUNT_TARGET_TABLE = "detection"
# The org the hunt runs for, where a record naming no org lands
HUNT_CUSTOMER = "acme"
# Every script shares it: once one exists, HTTP needs a bearer
INGEST_CREDENTIAL = "dfe-docker"
INGEST_ORG = "acme"
# The receiver re-reads its bearer tokens every 60 seconds
INGEST_TOKEN_WAIT_SECONDS = 150.0
# Failed root logins are the detection, and each near miss breaks one half of it.
HUNT_WHERE = (
    "toString(_json.event_type) = 'login_failure' "
    "AND toString(_json.user_name) = 'root'"
)
HUNT_EVENTS = {
    _detection.MATCHING: ({"event_type": "login_failure", "user_name": "root"},),
    _detection.OTHER: (
        {"event_type": "login_failure", "user_name": "alice"},
        {"event_type": "login_success", "user_name": "root"},
    ),
}

# Routing assertion. A source created through the API compiles a receiver rule,
# and on this target the engine renders that rule into the file the RUNNING
# receiver polls. The receiver re-reads on a 5s mtime poll and rebuilds its
# router in place; nothing here waits on a deploy controller. The window is
# built from those parts in `_routing_timeout_seconds`.
ROUTING_SERVICES = ("dfe-engine", "dfe-receiver", "dfe-loader")
# False keeps a password POST rotates in this process alone: the e2e suite's engines are thrown away and env/engine.env is the found stack's.
RECORD_ROTATION = True
# A volume keeps the password it was made with, so one `make init` mints for a blank locks the app out
VOLUME_KEPT_SECRETS = frozenset({"CLICKHOUSE_PASSWORD", "HYPERDX_DOCUMENTDB_PASSWORD"})
_SECRET_REMEDIES = {
    "CLICKHOUSE_PASSWORD": "set one in .env and give the server the same with ALTER USER default IDENTIFIED BY '<value>' (docs/deploying.md)",
    "HYPERDX_DOCUMENTDB_PASSWORD": "set a new one in .env and give the DocumentDB user the same, or recreate its volume",
}
# A deploy runs DDL, topic creation and app overlay commits, and its restart hints are only ever reported once.
DEPLOY_TIMEOUT_SECONDS = 90
# A name of the run's own, so the claim only ever removes a source it created. Lowercase letters and digits, which both the engine and an unquoted ClickHouse identifier accept.
ROUTING_SOURCE_PREFIX = "postroute"
ROUTING_SOURCE_PATTERN = re.compile(rf"{ROUTING_SOURCE_PREFIX}[0-9a-f]{{8}}")
# A routing source or table of that shape this old was left by a run that died before its cleanup. Well past the longest a run holds one, as two runs can overlap on one stack.
ROUTING_STALE_AFTER_SECONDS = 3600
RECEIVER_CONFIG_POLL_SECONDS = 5.0
ROUTING_INTERVAL_SECONDS = 3.0
# The engine deletes a source's two topics before it answers, each delete allowed
# 30s after a 10s topic listing, which a broker that does not answer uses in full.
ROUTING_DELETE_TIMEOUT_SECONDS = 90
# Twice dfe-loader's default buffer.flush_age_secs of 5, so a batch held at delete time has landed.
ROUTING_QUIET_SECONDS = 10
ROUTING_QUIET_TIMEOUT_SECONDS = 60
# `.tmp/profile.mk`'s answer to "does the engine render this tier's app config": the claim is only makeable where it does
APP_CONFIG_DIR_KEY = "DFE_ENGINE_APP_CONFIG_DIR"

# Values that mean "nobody ran `make init`", a committed compose default or nothing
# at all, so a stack running them has a signing key and a database password that
# anyone with the repo already knows.
#
# Each maps to the service that consumes it, so a secret is only enforced when the
# service using it is actually running. Failing a dfe-hyperdx password on a profile
# with no dfe-hyperdx told an operator "the stack is up, but it did not prove it moves
# data" for a reason with nothing to do with data.
WEAK_SECRET_DEFAULTS = {
    "NEXTAUTH_SECRET": ("", "dfe-ui"),
    "HYPERDX_DOCUMENTDB_PASSWORD": ("hyperdx", "dfe-hyperdx"),
    # Unset, the fork signs sessions with a key published in upstream's source
    "EXPRESS_SESSION_SECRET": ("", "dfe-hyperdx"),
    # Unset, dfe-hyperdx stores third-party tokens in plain text
    "TOKEN_ENCRYPTION_KEY": ("", "dfe-hyperdx"),
    # Unset, the engine signs its tokens with this placeholder from its own published source
    "DFE_ENGINE_API_JWT_SECRET": ("dev-secret-key-change-in-production", "dfe-engine"),
    # Empty leaves the app's user on a password the engine mints, which the app never sees.
    "DFE_HUNT_RUNNER_CLICKHOUSE_PASSWORD": ("", "dfe-hunt-runner"),
    "DFE_LOADER_CLICKHOUSE_PASSWORD": ("", "dfe-loader"),
    "DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD": ("", "otel-collector"),
    "DFE_QUERY_READER_CLICKHOUSE_PASSWORD": ("", "dfe-hyperdx"),
}


class Claim(typing.NamedTuple):
    """One claim's outcome: whether it asserted at all, and what failed.

    A skip and a pass both report no failure, so the two have to stay
    distinguishable somewhere: a run that skipped everything proved nothing.
    """

    asserted: bool
    failed: int


SKIPPED = Claim(asserted=False, failed=0)
HELD = Claim(asserted=True, failed=0)


def _secret_values() -> dict[str, str]:
    """Return the environment with each env/<component>.env secret as the file `make init` mints it into sets it."""
    values = dict(os.environ)
    for name, keys in GENERATED_SECRETS.items():
        if name == DOTENV_FILE.name:
            continue
        found = _env_file_values(component=name.removesuffix(".env"))
        values.update({key: found.get(key, "") for key in keys})
    return values


def _weak_secrets(*, blanks: frozenset[str] | None = None) -> list[tuple[str, str]]:
    """Return (name, value) for every in-use secret still at its built-in default.

    Scoped to the services the resolved profile actually starts. An unset secret
    for a service nobody runs is not a finding, and reporting it as one buries the
    case that matters. With `blanks`, an empty value counts for those keys alone.
    """
    running = set(_resolved_services())
    values = _secret_values()
    weak = []
    for name, (default, service) in sorted(WEAK_SECRET_DEFAULTS.items()):
        if running and service not in running:
            continue
        value = values.get(name, "").strip()
        if not (value) and blanks is not None and name not in blanks:
            continue
        if not (value) or value == default:
            weak.append((name, value or default))

    # ClickHouse is not a DFE service (it comes in via the `clickhouse` profile,
    # not DFE_SERVICES), and its weak default is an EMPTY password, so it does not
    # fit the service-map above. `make init` now generates it. Only enforce it for
    # the Docker ClickHouse: with CLICKHOUSE_HOST set the operator points at an
    # external instance and owns its credential, so an empty value here is theirs
    # to make, not a missed `make init`.
    if os.environ.get("CLICKHOUSE_HOST", "").strip() in ("", "clickhouse"):
        ch = os.environ.get("CLICKHOUSE_PASSWORD", "").strip()
        if not (ch) and (blanks is None or "CLICKHOUSE_PASSWORD" in blanks):
            weak.append(
                (
                    "CLICKHOUSE_PASSWORD",
                    "<empty> -- full-admin ClickHouse with no password",
                )
            )
    return weak


def _enabled() -> bool:
    """Return False only when POST is explicitly switched off."""
    raw = os.environ.get(POST_ENABLED_KEY)
    if raw is None:
        return True
    return raw.strip().lower() not in FALSY


class ApiUnreachable(Exception):
    """An API on the compose network could not be reached at all."""


class ApiNotSent(ApiUnreachable):
    """The request's process never started, so the API was never asked."""


class BrokerLicenceError(Exception):
    """The running broker could not report which Enterprise features it uses."""


# Run inside API_EXEC_SERVICE by `_exec_request`, which is why the request arrives
# in an environment variable rather than on the command line. It prints the status
# on the first line and the body after it, and exits non-zero when there was no
# response at all -- the split urlopen makes, so both transports read alike.
_EXEC_REQUEST_SCRIPT = """
import json
import os
import sys
import urllib.error
import urllib.request

spec = json.loads(os.environ["DFE_POST_API_REQUEST"])
body = spec["body"].encode() if spec["body"] else None
request = urllib.request.Request(spec["url"], data=body, method=spec["method"])
for name, value in spec.get("headers", {}).items():
    request.add_header(name, value)
if body is not None:
    request.add_header("Content-Type", "application/json")
if spec["token"]:
    request.add_header("Authorization", "Bearer " + spec["token"])
try:
    with urllib.request.urlopen(request, timeout=spec["timeout"]) as response:
        print(response.status)
        sys.stdout.write(response.read().decode())
except urllib.error.HTTPError as error:
    print(error.code)
    sys.stdout.write(error.read().decode())
except Exception as error:
    sys.exit(f"{type(error).__name__}: {error}")
"""


def _over_network(url: str) -> bool:
    """Whether this URL names a container, so only a caller inside can reach it."""
    return url.startswith((ENGINE_NETWORK_ORIGIN, HYPERDX_NETWORK_BASE))


@functools.cache
def _container_name(service: str) -> str:
    """This project's container NAME for one compose service.

    The fluentd log tag is `{{.Name}}`, so ServiceName in `otel_logs` is the
    container name -- which an override may prefix. It equals the service name
    only on a stack that did not rename anything.
    """
    result = subprocess.run(
        ["docker", "compose", "ps", "--format", "{{.Name}}", service],
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=API_EXEC_MARGIN_SECONDS,
    )
    names = result.stdout.split()
    return names[0] if result.returncode == 0 and names else service


def _container_started(name: str) -> int | None:
    """The Unix second one container last started in, or None when docker cannot say.

    Floored, because the log driver stamps each line in whole seconds.
    """
    result = subprocess.run(
        ["docker", "container", "inspect", "--format", "{{.State.StartedAt}}", name],
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=API_EXEC_MARGIN_SECONDS,
    )
    if result.returncode != 0:
        return None
    try:
        started = datetime.datetime.strptime(
            result.stdout.strip()[:19], "%Y-%m-%dT%H:%M:%S"
        )
    except ValueError:
        return None
    # Docker reports year 1 for a container that has never started.
    if started.year == 1:
        return None
    return int(started.replace(tzinfo=datetime.UTC).timestamp())


def _broker_licence_info() -> dict | None:
    """Return the bundled broker's `rpk cluster license info` JSON, or None when it is not running. Raises BrokerLicenceError when compose or rpk cannot say."""
    # A newer checkout can require a pin this box's .env lacks, which must not hide its running broker
    compose_files = (COMPOSE_FILE, *sorted((REPO_ROOT / "compose").glob("*.yml")))
    listed = subprocess.run(
        ["docker", "compose", "ps", "--quiet", BROKER_SERVICE],
        capture_output=True,
        check=False,
        encoding="utf-8",
        env=_compose_env(files=compose_files),
        errors="replace",
        text=True,
        timeout=API_EXEC_MARGIN_SECONDS,
    )
    if listed.returncode != 0:
        raise BrokerLicenceError(f"docker compose ps failed: {listed.stderr.strip()!r}")
    ids = listed.stdout.split()
    if not (ids):
        return None
    command = ["rpk", "cluster", "license", "info", "--format", "json"]
    result = subprocess.run(
        ["docker", "exec", ids[0], *command],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=API_EXEC_MARGIN_SECONDS,
    )
    if result.returncode != 0:
        raise BrokerLicenceError(
            f"{' '.join(command)} exited {result.returncode}: {result.stderr.strip()!r}"
        )
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise BrokerLicenceError(
            f"{' '.join(command)} gave no JSON, so no feature list: {error!r}"
        ) from error
    if not (isinstance(info, dict)):
        raise BrokerLicenceError(f"{' '.join(command)} gave no feature list: {info!r}")
    return info


def _broker_enterprise_features() -> list[str] | None:
    """Return the Enterprise features the bundled broker has in use, or None when it is not running. Raises BrokerLicenceError when compose or rpk cannot say."""
    info = _broker_licence_info()
    if info is None:
        return None
    features = info.get("enterprise_features_in_use")
    if not (isinstance(features, list)):
        raise BrokerLicenceError(
            f"rpk cluster license info gave no feature list: {info!r}"
        )
    return [str(feature) for feature in features]


def _log_window(name: str) -> str:
    """The Timestamp clause that scopes one container's log rows to its current run.

    A service that goes quiet once it is up has only its startup lines to show, and
    a fixed freshness window ages them out while the earlier claims run. Rows from
    an earlier container of the same name prove nothing about this one.
    """
    started = _container_started(name)
    if started is None:
        return f"Timestamp > now() - INTERVAL {OTEL_FRESH_WINDOW_SECONDS} SECOND"
    return f"Timestamp >= toDateTime({started})"


def _exec_request(
    *,
    headers: dict[str, str] | None = None,
    method: str,
    payload: dict | None,
    timeout: int,
    token: str,
    url: str,
) -> tuple[int, str]:
    """Make one request from INSIDE the stack, returning (status, body text).

    A caller already on the stack's network runs the request script on its own interpreter rather than in the engine's container.
    """
    spec = {
        "body": json.dumps(payload) if payload is not None else "",
        "headers": (headers) or ({}),
        "method": method,
        "timeout": timeout,
        "token": token,
        "url": url,
    }
    try:
        runner = (
            [sys.executable]
            if in_stack()
            else ["docker", "exec", "-e", API_REQUEST_KEY, api_container(), "python"]
        )
        result = subprocess.run(
            [*runner, "-c", _EXEC_REQUEST_SCRIPT],
            capture_output=True,
            check=False,
            # Named on argv and valued here: argv shows in `ps`, and the spec carries
            # passwords and a bearer token.
            env={**os.environ, API_REQUEST_KEY: json.dumps(spec)},
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + API_EXEC_MARGIN_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        # `str(error)` would print the whole request script
        raise ApiUnreachable(
            f"{method} {url} from {API_EXEC_SERVICE}: no answer in {error.timeout}s"
        ) from error
    except OSError as error:
        raise ApiNotSent(f"{method} {url} from {API_EXEC_SERVICE}: {error}") from error
    if result.returncode != 0:
        raise ApiUnreachable(
            f"{method} {url} from {API_EXEC_SERVICE}: "
            f"{result.stderr.strip() or 'docker exec failed'}"
        )
    status, _, body = result.stdout.partition("\n")
    try:
        return int(status), body
    except ValueError as error:
        raise ApiUnreachable(
            f"{method} {url} from {API_EXEC_SERVICE} answered no status: "
            f"{result.stdout.strip()!r}"
        ) from error


def _api_get(url: str, timeout: int = 5) -> str:
    """GET a URL over whichever transport reaches it, and return the body."""
    if not (_over_network(url)):
        return http_get(url, timeout=timeout)
    status, body = _exec_request(
        method="GET", url=url, payload=None, timeout=timeout, token=""
    )
    if status >= 400:
        raise ApiUnreachable(f"GET {url} returned HTTP {status}")
    return body


def _api_get_json(
    url: str, token: str = "", timeout: int = 30
) -> tuple[int, typing.Any]:
    """GET and return (status, decoded body), over whichever transport reaches it."""
    if not (_over_network(url)):
        return http_get_json(url, token=token, timeout=timeout)
    status, body = _exec_request(
        method="GET", url=url, payload=None, timeout=timeout, token=token
    )
    return status, _decoded(body)


def _api_post_json(
    url: str,
    payload: dict,
    token: str = "",
    timeout: int = 30,
    headers: dict[str, str] | None = None,
) -> tuple[int, typing.Any]:
    """POST JSON and return (status, decoded body), over whichever transport reaches it."""
    if not (_over_network(url)):
        return http_post_json(
            url, payload, token=token, timeout=timeout, headers=headers
        )
    status, body = _exec_request(
        headers=headers,
        method="POST",
        url=url,
        payload=payload,
        timeout=timeout,
        token=token,
    )
    return status, _decoded(body)


def _api_delete(
    url: str,
    token: str = "",
    timeout: int = 10,
    headers: dict[str, str] | None = None,
) -> int:
    """DELETE a resource over whichever transport reaches it, returning the status."""
    if not (_over_network(url)):
        return http_delete(url, token=token, timeout=timeout, headers=headers)
    return _exec_request(
        headers=headers,
        method="DELETE",
        url=url,
        payload=None,
        timeout=timeout,
        token=token,
    )[0]


def _api_delete_json(
    url: str,
    token: str = "",
    timeout: int = 10,
    headers: dict[str, str] | None = None,
) -> tuple[int, typing.Any]:
    """DELETE a resource and return (status, decoded body), over whichever transport reaches it."""
    if not (_over_network(url)):
        return http_delete_json(url, token=token, timeout=timeout, headers=headers)
    status, body = _exec_request(
        headers=headers,
        method="DELETE",
        url=url,
        payload=None,
        timeout=timeout,
        token=token,
    )
    return status, _decoded(body)


# The header an engine reads a re-entered-password grant from, and the 403 code it
# refuses a change with until one arrives.
REAUTH_HEADER = "X-DFE-Reauth"
REAUTH_REQUIRED = "reauth_required"


def earn_grant(
    *, base: str, kind: str, password: str, target: str, token: str
) -> tuple[dict[str, str] | None, int, typing.Any]:
    """Re-enter `password` for the engine, returning (header, status, body) with no header when it gave no grant.

    `kind` and `target` name what is about to change, the bare name of an account, org or ingest credential. The password is the caller's own and is never logged. A refusal comes back as its code alone, because a validation error echoes the request and the request holds the password.
    """
    status, answer = _api_post_json(
        f"{base}/auth/reauth",
        {"kind": kind, "password": password, "target": target},
        token=token,
    )
    grant = answer.get("grant") if isinstance(answer, dict) else None
    if grant:
        return {REAUTH_HEADER: grant}, status, answer
    code = answer.get("code") if isinstance(answer, dict) else None
    return None, status, {"code": code}


def with_grant(
    *,
    base: str,
    kind: str,
    password: str,
    send: typing.Callable[[dict[str, str] | None], tuple[int, typing.Any]],
    target: str,
    token: str,
) -> tuple[int, typing.Any]:
    """Make a guarded request, earning a re-auth grant and sending it once more only if the engine asks for one.

    An engine that predates the grant for this kind never asks, so its request goes out once, as it always did. `send` takes the headers to add (None on the first try) and returns (status, body). When no grant can be earned, or the engine still refuses the retry, the refusal comes back for the caller to report.
    """
    status, answer = send(None)
    asked = (
        status == 403
        and isinstance(answer, dict)
        and answer.get("code") == REAUTH_REQUIRED
    )
    if not (asked and password):
        return status, answer
    headers, grant_status, grant_answer = earn_grant(
        base=base, kind=kind, password=password, target=target, token=token
    )
    if headers is None:
        return (grant_status, grant_answer) if grant_status >= 400 else (status, answer)
    return send(headers)


def _wait_ready(url: str) -> bool:
    """Wait for a readiness endpoint to answer 2xx, up to READY_TIMEOUT_SECONDS.

    A single probe was not enough. `make dev` / `make ci` do not pass `--wait` to
    `docker compose up`, so they return as soon as containers are STARTED, and
    this runs immediately after. A service that is up but still warming answers
    503 on /readyz, which urllib raises. Probing once meant the self test decided
    "not ready" a second after boot, every time.
    """
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while True:
        try:
            http_get(url, timeout=3)
            return True
        except Exception:  # noqa: BLE001 - not-ready and unreachable look the same here
            if time.monotonic() >= deadline:
                return False
            time.sleep(READY_INTERVAL_SECONDS)


def _schema_state() -> str | None:
    """What the engine says about its schema pass right now.

    Read over the compose network, like every other engine call here, so a stack
    whose engine API is unpublished (DFE_ENGINE_API_EXTERNAL=false) still answers.
    The route is asked only when /readyz names no schema check at all, so an
    engine that names one is judged on it and can never be skipped. A body with
    a status and no `checks` key is scalo-py's status-only body, where `ready`
    needs every registered check to pass, the engine's schema check included.
    """
    try:
        _, body = _api_get_json(f"{ENGINE_NETWORK_ORIGIN}/readyz", timeout=5)
    except Exception:  # noqa: BLE001 - unreachable is not-yet-answering here
        return None
    if not isinstance(body, dict):
        return None
    if "checks" not in body and "status" in body:
        return (
            SCHEMA_CONVERGED if body.get("status") == READY_STATUS else SCHEMA_PENDING
        )
    checks = body.get("checks") or {}
    if SCHEMA_READY_CHECK in checks:
        return SCHEMA_CONVERGED if checks[SCHEMA_READY_CHECK] else SCHEMA_PENDING
    try:
        status, _ = _api_get_json(
            f"{ENGINE_NETWORK_ORIGIN}{SCHEMA_STATUS_PATH}", timeout=5
        )
    except Exception:  # noqa: BLE001 - unreachable is not-yet-answering here
        return None
    return SCHEMA_UNSERVED if status == 404 else SCHEMA_PENDING


def _wait_schema_converged() -> int:
    """Hold until dfe-engine reports its schema pass converged. 0 when it did.

    Replaces the ordering the deleted schema-init container gave: nothing else
    creates a table or a topic, so injecting before that pass converges proves
    nothing about the pipeline and fails on an absent table.
    """
    if ENGINE_SERVICE not in _resolved_services():
        _print(
            msg=f"SKIP  {ENGINE_SERVICE} is not in the active profile -- no schema to wait on"
        )
        return 0

    def _report(attempt, result):
        _print(msg=f"  attempt {attempt}: engine schema check = {result}")

    state = poll_until(
        _schema_state,
        timeout=SCHEMA_TIMEOUT_SECONDS,
        interval=SCHEMA_INTERVAL_SECONDS,
        done=lambda result: result in (SCHEMA_CONVERGED, SCHEMA_UNSERVED),
        on_attempt=_report,
    )
    if state == SCHEMA_UNSERVED:
        _print(
            msg=f"SKIP  schema convergence NOT checked: {ENGINE_SERVICE} names no "
            f"'{SCHEMA_READY_CHECK}' check on /readyz and answers 404 on "
            f"{SCHEMA_STATUS_PATH}, so it predates schema control (v1.21.0) and has "
            "no convergence to report"
        )
        _print(
            msg="      the claims below still fail on a table or topic that is absent"
        )
        return 0
    if state != SCHEMA_CONVERGED:
        _print(
            msg=f"FAIL  {ENGINE_SERVICE} did not report its schema converged within "
            f"{SCHEMA_TIMEOUT_SECONDS:.0f}s -- GET {SCHEMA_STATUS_PATH} on the engine, "
            "signed in, carries the cause, object by object"
        )
        return 1
    _print(msg=f"PASS  {ENGINE_SERVICE} reports its schema converged")
    return 0


class NoIngestComponent(Exception):
    """The active profile declares no ingest component -- nothing to prove."""


class IngestNotReady(Exception):
    """The profile DOES declare an ingest component and it never became ready."""


def _ingest_target(*, table: str) -> tuple[str, str]:
    """Find the ingest edge of the ACTIVE profile, or None if it has none.

    Driven by the resolved profile, NOT by probing ports: a stray container from another profile, an older checkout or something started by hand answers a probe while wired to a pipeline that is not running, so a probe would inject into it and report a stale container as a self-test failure.
    """
    bind = os.environ.get("DFE_POST_HOST", "localhost")
    services = _resolved_services()
    if not (services):
        raise IngestNotReady(
            "no resolved profile (.tmp/profile.mk missing), so run a make target first"
        )

    # Not-ready and not-present must NOT collapse into one answer. A profile that
    # DECLARES an ingest component and cannot reach it is a failure; only a
    # profile with no ingest component at all is a legitimate skip. Conflating
    # them means a crash-looping receiver produces a green "nothing to prove",
    # which is the worst outcome available: silence that looks like success.
    if "dfe-receiver" in services:
        port = os.environ.get("DFE_RECEIVER_HTTP_PORT", "8080")
        metrics = os.environ.get("DFE_RECEIVER_PROMETHEUS_PORT", "9090")
        if not (_wait_ready(f"http://{bind}:{metrics}/readyz")):
            raise IngestNotReady(
                "dfe-receiver is in the active profile but never became ready "
                f"within {READY_TIMEOUT_SECONDS:.0f}s"
            )
        return "dfe-receiver", f"http://{bind}:{port}/ingest"

    raise NoIngestComponent(
        f"active profile has no ingest component (services: {', '.join(services)})"
    )


def _run_id() -> str:
    """Return a marker unique to this POST run - pid plus 4 random bytes."""
    return f"post-{os.getpid()}-{os.urandom(4).hex()}"


def _marker_predicate(database: str, table: str, marker: str) -> str | None:
    """The WHERE clause that finds this run's rows, or None when none can be found."""
    escaped = escape_literal(marker)
    for expression in MARKER_EXPRESSIONS:
        where = f"{expression} = '{escaped}'"
        if (ch_int(f"SELECT count() FROM {database}.{table} WHERE {where}") or 0) > 0:
            return where
    return None


def _refused_for_projections(answer: str) -> bool:
    """Whether ClickHouse refused a lightweight DELETE because the table has projections."""
    return all(part in answer for part in PROJECTION_REFUSAL)


def _mutation_failure(database: str, table: str, marker: str) -> str:
    """The last failure of this run's unfinished delete mutation, or empty."""
    return ch_query(
        "SELECT latest_fail_reason FROM system.mutations "
        f"WHERE database = '{escape_literal(database)}' "
        f"AND table = '{escape_literal(table)}' AND NOT is_done "
        f"AND position(command, '{escape_literal(marker)}') > 0 LIMIT 1"
    )


def _cleanup(database: str, table: str, marker: str) -> None:
    """Delete this run's synthetic rows from one table.

    Tidy-up only: what it could not remove is reported, never failed. Writing to
    the real landing table is deliberate, because a dedicated table would prove a
    different pipeline than the one being asserted.
    """
    where = _marker_predicate(database, table, marker)
    if where is None:
        _print(
            msg=f"      note: no row tagged {marker!r} in {database}.{table} to remove"
        )
        return
    _delete_rows(
        database=database,
        marker=marker,
        table=table,
        what=f"synthetic row(s) tagged {marker!r}",
        where=where,
    )


def _delete_rows(
    *, database: str, marker: str, table: str, what: str, where: str
) -> None:
    """Delete the rows `where` selects, by mutation where a lightweight DELETE is refused.

    A table the engine created before it stopped adding the `_timestamp_optimized`
    projection still carries it, and ClickHouse refuses a lightweight DELETE there
    (Code 344) while the table's `lightweight_mutation_projection_mode` is `throw`.
    A mutation (`ALTER TABLE ... DELETE`) rebuilds the projection with the parts it
    rewrites, so it is the fallback, and the table's setting is left alone.

    `marker` is a value in `where`, which finds an unfinished mutation in `system.mutations`. `what` names the rows in what it prints.
    """

    def _gone(count: int | None) -> bool:
        return count == 0

    def _left() -> int | None:
        return ch_int(sql=f"SELECT count() FROM {database}.{table} WHERE {where}")

    how = "lightweight DELETE"
    deleted, answer = ch_execute(
        sql=f"DELETE FROM {database}.{table} WHERE {where} "
        "SETTINGS lightweight_deletes_sync = 0",
        timeout=CLEANUP_STATEMENT_TIMEOUT_SECONDS,
    )
    if not (deleted) and _refused_for_projections(answer):
        how = "mutation, as the table's projections refuse a lightweight DELETE"
        deleted, answer = ch_execute(
            sql=f"ALTER TABLE {database}.{table} DELETE WHERE {where} "
            "SETTINGS mutations_sync = 0",
            timeout=CLEANUP_STATEMENT_TIMEOUT_SECONDS,
        )
    if not (deleted):
        refusal = answer.splitlines()[0] if answer else "no answer"
        _print(
            msg=f"      note: the {what} remain in {database}.{table} -- the {how} "
            f"was refused: {refusal}"
        )
        return

    left = poll_until(
        done=_gone,
        interval=CLEANUP_INTERVAL_SECONDS,
        predicate=_left,
        timeout=CLEANUP_TIMEOUT_SECONDS,
    )
    if left == 0:
        _print(msg=f"      removed the {what} from {database}.{table} by {how}")
        return
    failure = _mutation_failure(database=database, marker=marker, table=table)
    _print(
        msg=f"      note: {left} {what} remain in {database}.{table} "
        f"{CLEANUP_TIMEOUT_SECONDS:.0f}s after the {how}"
        + (f": {failure}" if failure else " -- system.mutations carries its progress")
    )


def _verify_self_monitoring() -> Claim:
    """Prove the stack's OWN telemetry reaches ClickHouse, when a collector runs.

    The second of the two pipelines a complete stack has to land, matching the
    k8s bootstrap smoke. Skipped, not passed, when no collector is in the profile.
    """
    if OTEL_SERVICE not in set(_resolved_services()):
        _print(
            msg=f"SKIP  {OTEL_SERVICE} not in the active profile -- no self-telemetry to prove"
        )
        return SKIPPED

    database = os.environ.get("DFE_OTEL_DATABASE", "dfe")
    _print(
        msg=f"Waiting for self-telemetry in {database} "
        f"(rows newer than {OTEL_FRESH_WINDOW_SECONDS}s)"
    )

    def _fresh():
        return otel_fresh_counts(database, OTEL_FRESH_WINDOW_SECONDS)

    def _report(attempt, result):
        if result is None:
            _print(msg=f"  attempt {attempt}: {database} tables not created yet")
            return
        summary = ", ".join(
            f"{table}={count}" for table, count in sorted(result.items())
        )
        _print(msg=f"  attempt {attempt}: {summary}")

    # Metrics arrive within seconds of a service starting; container logs wait on
    # the collector accepting its first fluentd connection, so both are given the
    # same window and the poll only stops once each half it expects has landed.
    wants_logs = _container_logs_expected()

    def _done(result):
        if result is None or not (any(result.values())):
            return False
        return not (wants_logs) or bool(result.get(OTEL_LOGS_TABLE))

    counts = poll_until(
        _fresh,
        timeout=OTEL_TIMEOUT_SECONDS,
        interval=OTEL_INTERVAL_SECONDS,
        done=_done,
        on_attempt=_report,
    )

    if counts is None:
        _print(
            msg=f"FAIL  no {database} table could be read within "
            f"{OTEL_TIMEOUT_SECONDS:.0f}s -- dfe-engine has not created the otel tables"
        )
        return Claim(asserted=True, failed=1)
    landed = {table: count for table, count in counts.items() if count}
    if not (landed):
        _print(
            msg=f"FAIL  {database} exists but carries no rows newer than "
            f"{OTEL_FRESH_WINDOW_SECONDS}s -- the services are not exporting"
        )
        return Claim(asserted=True, failed=1)
    summary = ", ".join(f"{table}={count}" for table, count in sorted(landed.items()))
    _print(msg=f"PASS  self-telemetry is streaming into {database} ({summary})")
    failed = _verify_service_metrics(database=database)
    failed += _verify_hunt_runner_metrics(database=database)
    failed += _verify_kafka_metrics(database=database)
    if wants_logs:
        failed += _verify_container_logs(database=database)
    else:
        _print(
            msg=f"SKIP  {CONTAINER_LOGS_KEY} is false -- container stdout is not shipped"
        )
    return Claim(asserted=True, failed=failed)


def _otel_expected_services(
    *, services: list[str], unapplied: set[str], ui_version: str = ""
) -> list[str]:
    """The services whose own metrics have to be in the otel database, less the instances `make apply` has not created."""
    skip_ui = not (_ui_pushes_metrics(ui_version=ui_version))
    return sorted(
        service
        for service in services
        if service.startswith(OTEL_PUSHER_PREFIXES)
        and service not in unapplied
        and not (skip_ui and service == "dfe-ui")
    )


def _ui_pushes_metrics(*, ui_version: str) -> bool:
    """Return False only for a dfe-ui release tag older than UI_PUSHES_METRICS_FROM, so a local or unparsed build is still checked."""
    tag = ui_version.split("@", 1)[0].strip().removeprefix("v")
    parts = tag.split(".")
    if (len(parts) != 3) or not (all(part.isdigit() for part in parts)):
        return True
    return tuple(int(part) for part in parts) >= UI_PUSHES_METRICS_FROM


def _otel_reporting_services(*, database: str) -> set[str]:
    """Every ServiceName carrying fresh rows in the otel metrics tables."""
    union = " UNION ALL ".join(
        f"SELECT DISTINCT ServiceName FROM {database}.{table} "
        f"WHERE TimeUnix > now() - INTERVAL {OTEL_FRESH_WINDOW_SECONDS} SECOND"
        for table in OTEL_METRICS_TABLES
    )
    raw = ch_query(f"SELECT DISTINCT ServiceName FROM ({union})")
    return {line.strip() for line in raw.splitlines() if line.strip()}


def _compose_services() -> set[str] | None:
    """The services this compose project holds a container for, running or stopped, or None when compose cannot say."""
    try:
        result = subprocess.run(
            args=["docker", "compose", "ps", "--all", "--format", "{{.Service}}"],
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=API_EXEC_MARGIN_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return set(result.stdout.split())


def _resolved_services() -> list[str]:
    """The profile's services, narrowed to those this project started when `make` was given SERVICES.

    `make ci SERVICES=...` starts the named services and their dependencies, so a
    claim over the rest of the profile would wait on a container nobody started.
    """
    services = _profile_services()
    if not (os.environ.get(POST_SERVICES_ENV, "").strip()):
        return services
    started = _compose_services()
    if started is None:
        return services
    return [service for service in services if service in started]


def _unapplied_instances(*, services: list[str]) -> set[str]:
    """The per-source services among these that this compose project holds no container for, running or stopped."""
    # An index a profile switch left behind names instances this profile does not run.
    declared = set(instances.services(instances=instances.declared())) & set(services)
    if not (declared):
        return set()
    # Without the container list none can be shown missing, so every instance stays expected.
    started = _compose_services()
    if started is None:
        return set()
    return declared - started


def _verify_service_metrics(*, database: str) -> int:
    """Prove every service that pushes is in the otel database under its own name.

    Freshness alone passes on one service exporting, and the engine supplies a row
    immediately, so the apps' own export interval was never waited out.
    """
    services = _resolved_services()
    unapplied = _unapplied_instances(services=services)
    if unapplied:
        names = " ".join(sorted(unapplied))
        _print(
            msg=f"      note: {', '.join(sorted(unapplied))} not created yet, so not "
            f'expected here; `make apply SERVICES="{names}"` creates them, with DEV=1 '
            "on a `make dev` stack"
        )
    expected = _otel_expected_services(
        services=services,
        unapplied=unapplied,
        ui_version=os.environ.get(UI_VERSION_KEY, ""),
    )
    if not (expected):
        _print(
            msg="      note: this profile runs no service that pushes its own metrics"
        )
        return 0

    _print(msg=f"Waiting for per-service metrics in {database} ({', '.join(expected)})")

    def _report(attempt, result):
        _print(
            msg=f"  attempt {attempt}: exporting = {', '.join(sorted(result)) or 'none'}"
        )

    reporting = poll_until(
        lambda: _otel_reporting_services(database=database),
        timeout=OTEL_SERVICE_TIMEOUT_SECONDS,
        interval=OTEL_INTERVAL_SECONDS,
        done=lambda result: set(expected).issubset(result),
        on_attempt=_report,
    )

    silent = sorted(set(expected) - set(reporting))
    if silent:
        _print(
            msg=f"FAIL  nothing in {database} under {', '.join(silent)} within "
            f"{OTEL_SERVICE_TIMEOUT_SECONDS:.0f}s -- those services are not pushing "
            "to the collector"
        )
        return 1
    _print(
        msg=f"PASS  every pushing service is in {database} under its own name "
        f"({', '.join(expected)})"
    )
    return 0


def _otel_reported_metrics(
    *, database: str, service: str, names: tuple[str, ...]
) -> set[str]:
    """The metric names, of those asked for, with fresh rows under one ServiceName."""
    listed = ", ".join(f"'{escape_literal(name)}'" for name in names)
    union = " UNION ALL ".join(
        f"SELECT DISTINCT MetricName FROM {database}.{table} "
        f"WHERE ServiceName = '{escape_literal(service)}' "
        f"AND MetricName IN ({listed}) "
        f"AND TimeUnix > now() - INTERVAL {OTEL_FRESH_WINDOW_SECONDS} SECOND"
        for table in OTEL_METRICS_TABLES
    )
    raw = ch_query(f"SELECT DISTINCT MetricName FROM ({union})")
    return {line.strip() for line in raw.splitlines() if line.strip()}


def _await_metrics(*, database: str, names: tuple[str, ...], service: str) -> list[str]:
    """Wait for every one of `names` under one ServiceName and return those that never arrived."""
    wanted = set(names)

    def _report(attempt, result):
        _print(
            msg=f"  attempt {attempt}: reported = {', '.join(sorted(result)) or 'none'}"
        )

    reported = poll_until(
        lambda: _otel_reported_metrics(database=database, service=service, names=names),
        timeout=OTEL_SERVICE_TIMEOUT_SECONDS,
        interval=OTEL_INTERVAL_SECONDS,
        done=lambda result: wanted.issubset(result),
        on_attempt=_report,
    )
    return sorted(wanted - reported)


def _verify_kafka_metrics(*, database: str) -> int:
    """Prove the collector's topic metrics reach the otel database, on a tier with a broker.

    Broker and group-member counts keep arriving while every topic read fails, so rows under the receiver's name prove nothing about topics.
    """
    if not (_tier_has_bus()):
        _print(
            msg="      note: this tier has no bus, so no Kafka topic metrics are expected"
        )
        return 0

    _print(
        msg=f"Waiting for Kafka topic metrics in {database} "
        f"({', '.join(KAFKA_TOPIC_METRICS)})"
    )
    missing = _await_metrics(
        database=database, names=KAFKA_TOPIC_METRICS, service=KAFKA_METRICS_SERVICE
    )
    if missing:
        _print(
            msg=f"FAIL  nothing in {database} named {', '.join(missing)} within "
            f"{OTEL_SERVICE_TIMEOUT_SECONDS:.0f}s -- the collector reads no Kafka topic, "
            f"see `docker compose logs {OTEL_SERVICE}`"
        )
        return 1
    _print(
        msg=f"PASS  Kafka topic metrics are in {database} "
        f"({', '.join(KAFKA_TOPIC_METRICS)})"
    )
    return 0


def _verify_hunt_runner_metrics(*, database: str) -> int:
    """Prove the hunt runner's own instruments reach the otel database.

    The per-service check passes on any row under the runner's name, and scalo's
    chassis metrics alone would give it one. These are the instruments the runner
    itself records, so a runner that reports its process and not its hunts fails here.
    """
    if HUNT_RUNNER_SERVICE not in set(_resolved_services()):
        _print(
            msg=f"      note: {HUNT_RUNNER_SERVICE} is not in the active profile, so its "
            "metrics are not expected"
        )
        return 0

    _print(
        msg=f"Waiting for {HUNT_RUNNER_SERVICE}'s own metrics in {database} "
        f"({', '.join(HUNT_RUNNER_METRICS)})"
    )
    missing = _await_metrics(
        database=database, names=HUNT_RUNNER_METRICS, service=HUNT_RUNNER_SERVICE
    )
    if missing:
        _print(
            msg=f"FAIL  nothing in {database} named {', '.join(missing)} under "
            f"{HUNT_RUNNER_SERVICE} within {OTEL_SERVICE_TIMEOUT_SECONDS:.0f}s -- the "
            "runner does not report its own hunt instruments to the collector"
        )
        return 1
    _print(
        msg=f"PASS  {HUNT_RUNNER_SERVICE} reports its own metrics in {database} "
        f"({', '.join(HUNT_RUNNER_METRICS)})"
    )
    return 0


def _container_logs_expected() -> bool:
    """Whether this stack ships container stdout to the collector.

    The same two conditions the Makefile chains the log-driver fragment on, so
    the assertion and the wiring cannot disagree about what is running.
    """
    if OTEL_SERVICE not in set(_resolved_services()):
        return False
    return os.environ.get(CONTAINER_LOGS_KEY, "true").strip().lower() not in FALSY


def _verify_container_logs(*, database: str) -> int:
    """Prove each named service's stdout is reaching the otel log table.

    Freshness alone would pass on one container talking, so this asks per service:
    the log driver tags every stream with its container name, and the collector
    turns that tag into ServiceName. Each count covers what that container wrote
    since it last started (`_log_window`).
    """
    names = ", ".join(CONTAINER_LOG_SERVICES)
    _print(
        msg=f"Waiting for container stdout in {database}.{OTEL_LOGS_TABLE} ({names})"
    )

    def _per_service():
        found: dict[str, int] = {}
        for service in CONTAINER_LOG_SERVICES:
            stamped = _container_name(service)
            count = ch_int(
                f"SELECT count() FROM {database}.{OTEL_LOGS_TABLE} "
                f"WHERE ServiceName = '{escape_literal(stamped)}' "
                f"AND {_log_window(stamped)}"
            )
            found[stamped] = 0 if count is None else count
        return found

    def _report(attempt, result):
        summary = ", ".join(f"{name}={count}" for name, count in sorted(result.items()))
        _print(msg=f"  attempt {attempt}: {summary}")

    counts = poll_until(
        _per_service,
        timeout=OTEL_TIMEOUT_SECONDS,
        interval=OTEL_INTERVAL_SECONDS,
        done=lambda result: all(result.values()),
        on_attempt=_report,
    )

    silent = sorted(name for name, count in counts.items() if not (count))
    if silent:
        _print(
            msg=f"FAIL  no rows in {database}.{OTEL_LOGS_TABLE} for {', '.join(silent)} "
            f"since it started, within {OTEL_TIMEOUT_SECONDS:.0f}s -- container stdout "
            "is not reaching the collector"
        )
        return 1
    summary = ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
    _print(msg=f"PASS  container stdout is landing per service ({summary})")
    return 0


def _service_var(service: str, suffix: str) -> str:
    """The .env / .tmp/profile.mk variable naming one service's setting.

    Every per-service key follows it (DFE_LOADER_CONFIG, DFE_ARCHIVER_PROMETHEUS_PORT), so it is derived rather than tabulated.
    """
    return f"DFE_{service.removeprefix('dfe-').upper().replace('-', '_')}_{suffix}"


def _metric_label_values(body: str, name: str, label: str) -> set[str]:
    """Every value one label takes across a labelled metric's samples.

    Topic and partition labels carry no comma or brace, so splitting the label set
    is enough here and a Prometheus parser is not.
    """
    found: set[str] = set()
    for line in body.splitlines():
        if line.startswith("#") or not (line.startswith(f"{name}{{")):
            continue
        for pair in line[len(name) + 1 : line.rfind("}")].split(","):
            key, _, value = pair.partition("=")
            if key.strip() == label:
                found.add(value.strip().strip('"'))
    return found


def _tier_has_bus() -> bool:
    """Whether the resolved tier carries its records over a broker."""
    return _profile_mk_value(key=TRANSPORT_BUS_KEY)[:1] == ["true"]


def _verify_loader_subscription() -> Claim:
    """Prove the loader is fetching a topic, on a tier that has a bus.

    The loader discovers its topics from the broker, so a topic that never appears
    -- or one scalo suppresses in favour of a `_load` sibling -- leaves it ready
    and healthy with nothing to read.

    Asserted after the injection, never before it. rdkafka reports a partition's
    lag only once the group has committed an offset there, so on a stack started
    from empty volumes no series exists until the first record is consumed, and a
    check ahead of the injection fails a loader that is fetching correctly. After
    rows land it confirms the subscription; after they do not, it is the diagnosis.
    """
    if not (_tier_has_bus()):
        _print(msg="SKIP  this tier has no bus -- the loader is handed its events")
        return SKIPPED
    if LOADER_SERVICE not in set(_resolved_services()):
        _print(
            msg=f"SKIP  {LOADER_SERVICE} not in the active profile -- no subscription to prove"
        )
        return SKIPPED

    bind = os.environ.get("DFE_POST_HOST", "localhost")
    port = (
        os.environ.get(_service_var(LOADER_SERVICE, "PROMETHEUS_PORT"), "").strip()
        or LOADER_PROMETHEUS_PORT
    )
    base = f"http://{bind}:{port}"
    _print(msg=f"Waiting for {LOADER_SERVICE} to be fetching a topic at {base}")

    def _fetching():
        try:
            body = http_get(f"{base}/metrics", timeout=5)
        except Exception:  # noqa: BLE001 - unreachable and not-yet-serving are one answer
            return set()
        return _metric_label_values(body, LOADER_TOPIC_METRIC, LOADER_TOPIC_LABEL)

    def _report(attempt, result):
        _print(
            msg=f"  attempt {attempt}: topics fetched = {', '.join(sorted(result)) or 'none'}"
        )

    topics = poll_until(
        _fetching,
        timeout=LOADER_TOPIC_TIMEOUT_SECONDS,
        interval=LOADER_TOPIC_INTERVAL_SECONDS,
        on_attempt=_report,
    )
    if not (topics):
        _print(
            msg=f"FAIL  {LOADER_SERVICE} committed no offset on any topic within "
            f"{LOADER_TOPIC_TIMEOUT_SECONDS:.0f}s -- either it resolved an empty "
            "subscription, so events reach the broker and stop there, or it never "
            "committed what it read. Read its resolved set with `docker compose logs "
            "dfe-loader` (grep 'Resolved Kafka topics') and see the `main_load` entry "
            "in docs/known-issues.md"
        )
        return Claim(asserted=True, failed=1)
    _print(msg=f"PASS  {LOADER_SERVICE} is fetching {', '.join(sorted(topics))}")
    return HELD


def _routing_source_name() -> str:
    """Return a routing source name no other run or operator holds."""
    return f"{ROUTING_SOURCE_PREFIX}{os.urandom(4).hex()}"


def _create_routed_source(*, base: str, name: str, token: str) -> tuple[bool, str]:
    """Create and deploy a source with a rule of its own.

    The deploy is what makes the source live: it creates the landing table, ensures
    the topic and pushes the compiled routing into the apps' overlays.

    Returns:
        Whether the engine may hold the source, which makes it this run's to remove,
        and '' or the fault.
    """
    try:
        status, body = _api_post_json(
            f"{base}/sources",
            {
                "source": name,
                "display_name": "POST routing self test",
                "match": {"field": "_source", "operator": "equals", "value": name},
                "header": {"type": "common-header/timeseries", "version": "1.0.4"},
                "schema": {
                    "meta_schema": "meta/syslog",
                    "meta_schema_version": "1.0.0",
                },
            },
            token=token,
        )
    except (ApiUnreachable, OSError, subprocess.TimeoutExpired) as error:
        # An unanswered write may still have stored the source.
        return True, f"POST /sources was not answered: {error}"
    # 202 is stored with the apps not yet following, which still makes it ours.
    created = status in (201, 202)
    if status != 201:
        return created, f"POST /sources returned HTTP {status}: {body}"
    try:
        status, body = _api_post_json(
            f"{base}/sources/{name}/deploy",
            {},
            token=token,
            timeout=DEPLOY_TIMEOUT_SECONDS,
        )
    except (ApiUnreachable, OSError, subprocess.TimeoutExpired) as error:
        return created, f"POST /sources/{name}/deploy was not answered: {error}"
    if status != 200 or not (isinstance(body, dict) and body.get("applied")):
        return created, f"POST /sources/{name}/deploy returned HTTP {status}: {body}"
    if body.get("apps_sync_error"):
        return (
            created,
            f"the apps could not follow the source: {body['apps_sync_error']}",
        )
    for hint in body.get("restart_required") or []:
        _print(msg=f"      {hint}")
    return created, ""


def _verify_routing_applied(*, catch_all: str, database: str) -> Claim:
    """Prove a source created through the API reaches the RUNNING receiver.

    The artefact is a row in the new source's own table, not a file on a volume:
    a rendered config the receiver never re-read would satisfy any check that
    looked at the write instead of the landing.

    `catch_all` is the table the loader writes a record to when its source's own table does not exist.
    """
    if not (_profile_mk_value(key=APP_CONFIG_DIR_KEY)):
        _print(
            msg="SKIP  the engine does not render this tier's app config -- its apps "
            "read a committed config, so no API write reaches them"
        )
        return SKIPPED
    absent = [
        name for name in ROUTING_SERVICES if name not in set(_resolved_services())
    ]
    if absent:
        _print(
            msg=f"SKIP  {', '.join(absent)} not in the active profile -- no routing to prove"
        )
        return SKIPPED

    base = _engine_base()
    token, status, _, fault = login(base=base)
    if fault and _skip_retired(base=base, status=status, what="the routing"):
        return SKIPPED
    if fault:
        _print(
            msg=f"FAIL  {fault} -- this run cannot create the source it needs to "
            "prove the routing reaches the receiver"
        )
        return Claim(asserted=True, failed=1)

    _sweep_stale_routing(base=base, database=database, token=token)
    name = _routing_source_name()
    _print(msg=f"Creating source {name!r} and posting one event that matches its rule")
    created, fault = _create_routed_source(base=base, name=name, token=token)
    if fault:
        _print(msg=f"FAIL  {fault}")
        if created:
            _remove_routed_source(base=base, database=database, name=name, token=token)
        return Claim(asserted=True, failed=1)

    marker = _run_id()
    try:
        return Claim(
            asserted=True,
            failed=_await_routed_row(
                base=base,
                catch_all=catch_all,
                database=database,
                marker=marker,
                name=name,
                token=token,
            ),
        )
    finally:
        _remove_routed_source(base=base, database=database, name=name, token=token)
        if ch_marker_count(database=database, marker=marker, table=catch_all):
            _cleanup(database=database, marker=marker, table=catch_all)


def _remove_routed_source(*, base: str, database: str, name: str, token: str) -> None:
    """Delete the routing claim's source, then the table its deploy created.

    The engine's source delete takes the topics, the fetcher instance and the
    receiver rule, and leaves the table. It is dropped only once the source is
    gone, because a table pulled from under a live source fails its loads.
    """
    removed = _remove(
        f"{base}/sources/{name}",
        kind="source",
        name=name,
        token=token,
        timeout=ROUTING_DELETE_TIMEOUT_SECONDS,
    )
    if not (removed):
        _print(msg=f"      note: {database}.{name} is kept while its source remains")
        return
    _wait_for_last_insert(database=database, name=name)
    _drop_routing_table(database=database, name=name)


def _wait_for_last_insert(*, database: str, name: str) -> None:
    """Wait until the loader has written nothing to the table for a quiet window.

    The loader drops a deleted source's route on its next reload, so a batch it
    already holds can still land after the delete returns.
    """
    table = f"{escape_literal(database)}.{escape_literal(name)}"
    # The loader inserts asynchronously, so the write that can fail is the later flush.
    sql = (
        "SELECT count() FROM system.query_log "
        "WHERE query_kind IN ('Insert', 'AsyncInsertFlush') "
        f"AND event_time > now() - INTERVAL {ROUTING_QUIET_SECONDS} SECOND "
        f"AND has(tables, '{table}')"
    )
    deadline = time.monotonic() + ROUTING_QUIET_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        # query_log is written on a timer, so the newest inserts show only after a flush.
        ch_query("SYSTEM FLUSH LOGS")
        # A failed probe answers '', and the drop goes ahead as it did before.
        if ch_query(sql).strip() in ("", "0"):
            return
        time.sleep(2)
    _print(
        msg=f"      note: {database}.{name} still took inserts after its source went"
    )


def _drop_routing_table(*, database: str, name: str) -> None:
    """Drop one routing table, saying so when it does not go."""
    # Only a name of the shape this claim makes, so the drop can never reach another table.
    if not (ROUTING_SOURCE_PATTERN.fullmatch(name)):
        return
    dropped, answer = ch_execute(
        f"DROP TABLE IF EXISTS {database}.{name} SYNC",
        timeout=CLEANUP_STATEMENT_TIMEOUT_SECONDS,
    )
    if not (dropped):
        refusal = answer.splitlines()[0] if answer else "no answer"
        _print(msg=f"      note: {database}.{name} was not dropped: {refusal}")


def _stale(*, at: float | None, now: float) -> bool:
    """Whether a routing resource written at `at` was left by a run that died."""
    return at is not None and now - at >= ROUTING_STALE_AFTER_SECONDS


def _routing_sources(*, base: str, token: str) -> dict[str, float | None] | None:
    """Every routing source the engine holds, with when it was last written, or None when it cannot say."""
    sources = {}
    page = ""
    while True:
        try:
            status, body = _api_get_json(
                token=token,
                url=f"{base}/sources?search={ROUTING_SOURCE_PREFIX}&page_size=1000{page}",
            )
        except ApiUnreachable:
            return None
        if (status != 200) or not (isinstance(body, dict)):
            return None
        for item in (body.get("items")) or ([]):
            name = str((item.get("name")) or (""))
            if not (ROUTING_SOURCE_PATTERN.fullmatch(string=name)):
                continue
            try:
                sources[name] = datetime.datetime.fromisoformat(
                    str((item.get("updated_at")) or (""))
                ).timestamp()
            except ValueError:
                sources[name] = None
        next_token = body.get("next_page_token")
        if not (next_token):
            return sources
        page = f"&page_token={quote(safe='', string=str(next_token))}"


def _sweep_stale_routing(*, base: str, database: str, token: str) -> None:
    """Remove the routing sources and tables runs that died before their cleanup left.

    A source or table is swept only when its name has the claim's own shape and it
    is older than ROUTING_STALE_AFTER_SECONDS, so another run's live source stays.
    """
    sources = _routing_sources(base=base, token=token)
    if sources is None:
        _print(
            msg="      note: the engine did not list its sources, so none were swept"
        )
        return
    now = time.time()
    for name, at in sorted(sources.items()):
        if _stale(at=at, now=now):
            _print(msg=f"      removing source {name!r}, left by an earlier run")
            _remove_routed_source(base=base, database=database, name=name, token=token)
    rows = ch_query(
        "SELECT name, toUnixTimestamp(metadata_modification_time) FROM system.tables "
        f"WHERE database = '{escape_literal(database)}' "
        f"AND match(name, '^{ROUTING_SOURCE_PATTERN.pattern}$')"
    )
    for row in rows.splitlines():
        name, _, at = row.partition("\t")
        if name in sources or not (at.strip().isdigit()):
            continue
        if _stale(at=float(at), now=now):
            _print(msg=f"      dropping {database}.{name}, left by an earlier run")
            _drop_routing_table(database=database, name=name)


def _routing_timeout_seconds(*, bus: bool) -> float:
    """How long the routing claim waits for the new source's first row.

    The receiver takes the rule within one config poll. On a tier with a bus the
    record then waits in the source's new landing topic until the loader's next
    topic refresh subscribes to it, which can be a whole interval after the engine
    created the topic. After that it is the trip the INGEST claim is given.

    The loader's subscription itself cannot be waited on: its only per-topic
    series needs a committed offset, and the loader commits once the row is in
    ClickHouse, which is the row this claim is already polling for.
    """
    window = RECEIVER_CONFIG_POLL_SECONDS + LAND_TIMEOUT_SECONDS
    if bus:
        window += LOADER_TOPIC_REFRESH_SECONDS
    return window


def _await_routed_row(
    *, base: str, catch_all: str, database: str, marker: str, name: str, token: str
) -> int:
    """Post to the receiver until a record lands in the new source's own table."""

    def _landed():
        nonlocal accepted
        # Re-posted every attempt: before the receiver has re-read its config the
        # record takes the catch-all, so the early posts are the wait rather than
        # a failure.
        try:
            status = http_post(
                body=marked_event(marker=marker, source=name),
                token=bearer,
                url=ingest_url,
            )
        except Exception:  # noqa: BLE001 - a refused post is another attempt
            return 0
        if 200 <= status < 300:
            accepted += 1
        return ch_marker_count(database=database, marker=marker, table=name) or 0

    def _report(attempt, result):
        _print(msg=f"  attempt {attempt}: rows in {database}.{name} = {result}")

    try:
        service, ingest_url = _ingest_target(table=name)
        bearer = ingest_token(base=base, ingest_url=ingest_url, token=token)
    except (NoIngestComponent, IngestNotReady, IngestCredentialError) as reason:
        _print(msg=f"FAIL  {reason}")
        return 1
    accepted = 0
    bus = _tier_has_bus()
    timeout = _routing_timeout_seconds(bus=bus)

    landed = poll_until(
        _landed,
        timeout=timeout,
        interval=ROUTING_INTERVAL_SECONDS,
        done=lambda result: bool(result),
        on_attempt=_report,
    )
    if not (landed):
        loader = (
            f", or {LOADER_SERVICE} never subscribed to its landing topic across a "
            f"{LOADER_TOPIC_REFRESH_SECONDS:.0f}s topic refresh"
            if bus
            else ""
        )
        _print(
            msg=f"FAIL  nothing reached {database}.{name} within {timeout:.0f}s, so "
            f"the rule the engine compiled for {name!r} never reached the running "
            f"receiver via {service}{loader}"
        )
        return 1
    _print(
        msg=f"PASS  the receiver routed {name!r} into {database}.{name} ({landed} row(s))"
    )
    _await_routing_posts(
        accepted=accepted,
        catch_all=catch_all,
        database=database,
        marker=marker,
        name=name,
    )
    return 0


def _await_routing_posts(
    *, accepted: int, catch_all: str, database: str, marker: str, name: str
) -> None:
    """Wait until every post the receiver accepted has landed, so none is in flight when the source goes.

    A batch the loader still holds when the source's table is dropped is written to the catch-all table instead.
    """

    def _all_in(count: int) -> bool:
        return count >= accepted

    def _landed() -> int:
        own = ch_marker_count(database=database, marker=marker, table=name) or 0
        strays = ch_marker_count(database=database, marker=marker, table=catch_all) or 0
        return own + strays

    landed = poll_until(
        done=_all_in,
        interval=ROUTING_INTERVAL_SECONDS,
        predicate=_landed,
        timeout=LAND_TIMEOUT_SECONDS,
    )
    if landed < accepted:
        _print(
            msg=f"      note: {landed} of the {accepted} accepted post(s) reached "
            f"{database}.{name} or {database}.{catch_all} within "
            f"{LAND_TIMEOUT_SECONDS:.0f}s, so a late one can still land in "
            f"{database}.{catch_all}"
        )


def _hyperdx_base() -> str:
    """The dfe-hyperdx API base URL, on the compose network through its own proxy."""
    return HYPERDX_NETWORK_BASE


def _verify_hyperdx() -> Claim:
    """Prove dfe-hyperdx holds its seeded sources and the release's provisioned dashboards.

    Both are SERVER-side state, which is the whole point: they are what an operator
    finds on a fresh browser, and what a browser-local dfe-hyperdx could never have.
    Read with a console token, because dfe-hyperdx verifies the engine's JWT -- so a
    pass also proves that trust works end to end.
    """
    if HYPERDX_SERVICE not in set(_resolved_services()):
        _print(
            msg=f"SKIP  {HYPERDX_SERVICE} not in the active profile -- nothing to prove"
        )
        return SKIPPED

    engine_base = _engine_base()
    token, status, _, fault = login(base=engine_base)
    if fault and _skip_retired(
        base=engine_base, status=status, what="dfe-hyperdx's seeded state"
    ):
        return SKIPPED
    if fault:
        _print(
            msg=f"FAIL  {fault} -- dfe-hyperdx verifies that token, so this run cannot "
            "read it"
        )
        return Claim(asserted=True, failed=1)

    base = _hyperdx_base()
    # dfe-hyperdx creates the team, its sources and its connections on the first
    # identity-carrying request it serves, and provisions dashboards onto it from a
    # one-minute cron, so the poll below is also what starts the seeding.
    _print(msg=f"Waiting for seeded sources and provisioned dashboards at {base}")

    def _state():
        try:
            source_status, sources = _api_get_json(f"{base}/sources", token=token)
            dash_status, dashboards = _api_get_json(f"{base}/dashboards", token=token)
        except Exception:  # noqa: BLE001 - any failure is "not ready yet"
            return None
        if source_status != 200 or dash_status != 200:
            return (source_status, dash_status)
        names = {s.get("name") for s in sources or [] if isinstance(s, dict)}
        provisioned = [
            d for d in dashboards or [] if isinstance(d, dict) and d.get("provisioned")
        ]
        return (sorted(n for n in names if n), len(provisioned))

    def _report(attempt, result):
        if result is None:
            _print(msg=f"  attempt {attempt}: the API did not answer")
        elif isinstance(result[0], int):
            _print(msg=f"  attempt {attempt}: HTTP {result[0]}/{result[1]}")
        else:
            _print(
                msg=f"  attempt {attempt}: {len(result[0])} source(s), {result[1]} dashboard(s)"
            )

    def _ready(result):
        if result is None or isinstance(result[0], int):
            return False
        names, provisioned = result
        return set(HYPERDX_SEEDED_SOURCES).issubset(names) and provisioned > 0

    state = poll_until(
        _state,
        timeout=HYPERDX_TIMEOUT_SECONDS,
        interval=HYPERDX_INTERVAL_SECONDS,
        done=_ready,
        on_attempt=_report,
    )

    if state is None or isinstance(state[0], int):
        _print(
            msg=f"FAIL  the dfe-hyperdx API at {base} did not accept the console token "
            f"within {HYPERDX_TIMEOUT_SECONDS:.0f}s -- it verifies that token against "
            "the engine's JWKS"
        )
        return Claim(asserted=True, failed=1)

    names, provisioned = state
    missing = sorted(set(HYPERDX_SEEDED_SOURCES) - set(names))
    failed = 0
    if missing:
        _print(
            msg=f"FAIL  dfe-hyperdx is missing seeded source(s) {', '.join(missing)} -- "
            "the shipped dashboards resolve their tiles by these names"
        )
        failed = 1
    else:
        _print(
            msg=f"PASS  dfe-hyperdx holds all {len(HYPERDX_SEEDED_SOURCES)} seeded sources"
        )
    if provisioned < 1:
        _print(
            msg=f"FAIL  dfe-hyperdx has no provisioned dashboard within "
            f"{HYPERDX_TIMEOUT_SECONDS:.0f}s -- the engine's dashboards did not reach it"
        )
        failed = 1
    else:
        _print(msg=f"PASS  dfe-hyperdx carries {provisioned} provisioned dashboard(s)")
    return Claim(asserted=True, failed=failed)


def _engine_base() -> str:
    """The engine's /api/v1 base URL, on the compose network."""
    return ENGINE_NETWORK_BASE


class Login(typing.NamedTuple):
    """One console login: a token to use, or why there is none.

    Status is what the login answered, and 0 means no password was available,
    which is a different fault from a rejected login and reads differently to an
    operator. A token and a fault never both carry a value.
    """

    token: str
    status: int
    username: str
    fault: str


def _console_credential() -> tuple[str, str]:
    """Return (username, password) for POST's login, which is the bootstrap admin's."""
    username = os.environ.get(ADMIN_NAME_KEY, "admin").strip() or "admin"
    return username, os.environ.get(ADMIN_PASSWORD_KEY, "").strip()


def _request_token(*, base: str, username: str, password: str) -> tuple[str, int, bool]:
    """Log in once. Returns (token, status, whether the password must change first).

    An engine that predates the forced change never sends the flag, so it reads as
    False and the token is used as it is.
    """
    status, body = _api_post_json(
        f"{base}/auth/login", {"username": username, "password": password}
    )
    if not (isinstance(body, dict)):
        return "", status, False
    token = body.get("access_token", "")
    return token, status, body.get("password_change_required") is True


def _dotenv_with(
    *, banner: str = _FORCED_CHANGE_BANNER, key: str, text: str, value: str
) -> str:
    """Return dotenv text with every live assignment of key set to value.

    Every live line is rewritten so no reader can pick up a stale duplicate, a
    commented line is left alone and a key with no live line is appended under
    `banner`.
    """
    lines = []
    found = False
    for line in text.splitlines():
        if not (line.lstrip().startswith("#")) and _setting_key(line=line) == key:
            lines.append(f"{key}={value}")
            found = True
            continue
        lines.append(line)
    if not (found):
        lines.append("")
        lines.append(banner)
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def _replace_file(*, path: Path, text: str) -> None:
    """Write text over path through a renamed sibling, keeping the file's mode within DOTENV_CEILING.

    A reader sees the old file or the new one, never a half-written credential. A
    stricter mode is kept; a wider one is narrowed rather than carried over.
    """
    mode = stat.S_IMODE(path.stat().st_mode) & DOTENV_CEILING
    handle, temp = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _refresh_access_summary() -> None:
    """Rewrite access-summary.md where one exists, so it never hands out a dead password."""
    if not (ACCESS_SUMMARY_FILE.is_file()):
        return
    try:
        write_summary(values=access_values(), path=ACCESS_SUMMARY_FILE)
    except OSError as error:
        _print(
            msg=f"      note: {ACCESS_SUMMARY_FILE.name} still names the replaced "
            f"password -- it could not be rewritten ({error.strerror})"
        )


def _without_passwords(text: str, new: str, current: str) -> str:
    """Return text with both passwords of a change masked, since a refusal can echo the request."""
    masked = text.replace(new, "<new password>")
    return masked.replace(current, "<current password>") if current else masked


def _logs_in(*, base: str, username: str, password: str) -> bool:
    """Whether `password` still logs `username` in, False when the engine does not answer."""
    try:
        token, status, _ = _request_token(
            base=base, username=username, password=password
        )
    except ApiUnreachable:
        return False
    return status == 200 and bool(token)


def _replace_issued_password(
    *, base: str, key: str, token: str, username: str, current: str
) -> Login:
    """Replace an issued password with a fresh one, leaving env/engine.env on the one the engine holds.

    The new password reaches env/engine.env BEFORE the engine is asked to take it, so a change the engine applied is never one nothing recorded. When the engine did not take it, env/engine.env is put back as it was. With RECORD_ROTATION off, env/engine.env is never touched and the new password lives in this process's environment.
    """
    replacement = _mint(key=ADMIN_PASSWORD_KEY)
    shown = _rel_path(path=_env_file(component=ENGINE_COMPONENT))
    recorded = _env_file(component=ENGINE_COMPONENT).resolve()
    original = ""
    kept = f"{shown} keeps the new one as {key}"
    if RECORD_ROTATION:
        try:
            original = recorded.read_text(encoding="utf-8")
            _replace_file(
                path=recorded,
                text=_dotenv_with(text=original, key=key, value=replacement),
            )
        except OSError as error:
            return Login(
                "",
                200,
                username,
                f"{username!r} must replace the password it was issued, and {key} cannot "
                f"be recorded in {shown} ({error.strerror}), so nothing was changed",
            )
        _print(
            msg=f"      {username!r} is on an issued password -- replacing it, with the new "
            f"one recorded as {key} in {shown}"
        )
    else:
        kept = "this run keeps the new one in its own environment"
        _print(
            msg=f"      {username!r} is on an issued password -- replacing it for this "
            f"run only, leaving {shown} as it is"
        )

    sent = True
    try:
        status, body = _api_post_json(
            f"{base}{CHANGE_PASSWORD_PATH}",
            {"current_password": current, "new_password": replacement},
            token=token,
        )
        change_fault = (
            ""
            if status == 200
            else f"POST {CHANGE_PASSWORD_PATH} returned HTTP {status}: {body}"
        )
    except ApiNotSent as error:
        change_fault, sent = str(error), False
    except ApiUnreachable as error:
        change_fault = str(error)

    # Whatever the change answered, the password the engine holds is the one that logs in.
    try:
        new_token, new_status, still_required = _request_token(
            base=base, username=username, password=replacement
        )
        login_fault = (
            ""
            if new_status == 200 and new_token
            else f"logging in with the new password returned HTTP {new_status}"
        )
    except ApiUnreachable as error:
        new_token, new_status, still_required, login_fault = "", 0, False, str(error)

    if (
        login_fault
        and change_fault
        and sent
        and not (_logs_in(base=base, username=username, password=current))
    ):
        # Neither password is known to work, so the engine may hold the new one.
        os.environ[key] = replacement
        fault = (
            f"{username!r} must replace the password it was issued, and neither the "
            f"change nor a login settled which one the engine holds: {change_fault} -- "
            f"{kept}"
        )
        if ACCESS_SUMMARY_FILE.is_file():
            fault += f", and {ACCESS_SUMMARY_FILE.name} still holds the old one"
        return Login("", 200, username, _without_passwords(fault, replacement, current))
    if login_fault and change_fault:
        restored = ""
        if RECORD_ROTATION:
            try:
                _replace_file(path=recorded, text=original)
            except OSError as error:
                restored = (
                    f". {shown} could not be put back either ({error.strerror}), "
                    f"so its {key} names a password the engine does not hold"
                )
        fault = (
            f"{username!r} must replace the password it was issued and the engine did "
            f"not take the new one: {change_fault}{restored}"
        )
        return Login("", 200, username, _without_passwords(fault, replacement, current))

    os.environ[key] = replacement
    if RECORD_ROTATION:
        _refresh_access_summary()
    if login_fault:
        fault = f"{username!r} replaced the password it was issued, but {login_fault}"
        return Login("", 200, username, _without_passwords(fault, replacement, current))
    if still_required:
        return Login(
            "",
            new_status,
            username,
            f"{username!r} took a new password and the engine still requires a change",
        )
    held = (
        f"{key} in {shown} holds the new one"
        if RECORD_ROTATION
        else f"this run's environment holds the new one and {shown} is unchanged"
    )
    _print(msg=f"      {username!r} replaced the password it was issued -- {held}")
    return Login(new_token, new_status, username, "")


def _ui_query_count(
    *, base: str, database: str, marker: str, table: str, token: str
) -> int | None:
    """Count this run's rows through the query API, or None if no form was readable.

    Both marker expressions are tried for the same reason ``ch_marker_count`` tries
    them: this repo does not own the landing schema.
    """
    escaped = escape_literal(marker)
    for expression in MARKER_EXPRESSIONS:
        status, body = _api_post_json(
            f"{base}/queries/raw",
            {
                "datasource": UI_QUERY_DATASOURCE,
                "query": (
                    f"SELECT count() AS c FROM {database}.{table} "
                    f"WHERE {expression} = '{escaped}'"
                ),
            },
            token=token,
        )
        if status != 200 or not (isinstance(body, dict)):
            continue
        rows = body.get("rows") or []
        if not (rows):
            continue
        try:
            matched = int(next(iter(rows[0].values())))
        except (StopIteration, TypeError, ValueError):
            continue
        if matched > 0:
            return matched
    return None


def _admin_retired(*, base: str) -> bool:
    """True when the engine's setup-status says the bootstrap admin POST logs in as is retired."""
    return _setup_status(base=base).get("admin_retired") is True


def _setup_status(*, base: str) -> dict:
    """The engine's setup-status, or an empty dict when it cannot be read."""
    try:
        status = json.loads(_api_get(f"{base}/auth/setup-status"))
    except Exception:  # noqa: BLE001
        return {}
    return status if isinstance(status, dict) else {}


def _skip_retired(*, base: str, status: int, what: str) -> bool:
    """Print why a claim is skipped and return True when the login was refused because the bootstrap admin is retired."""
    # A 200 logged in, so a fault after it is the claim's own and is never skipped.
    if (status == 200) or not (_admin_retired(base=base)):
        return False
    _print(
        msg=f"SKIP  the bootstrap admin is retired, so this run has no login to prove {what} with"
    )
    return True


def _verify_ui_query(*, database: str, marker: str, table: str) -> Claim:
    """Prove the console's query path returns THIS run's rows.

    Rows in ClickHouse are not the same claim as rows an operator can see: the
    console reaches them through the engine, which authenticates, resolves a
    datasource and applies row-level scoping the loader never touches.
    """
    absent = [
        name for name in UI_QUERY_SERVICES if name not in set(_resolved_services())
    ]
    if absent:
        _print(
            msg=f"SKIP  {', '.join(absent)} not in the active profile -- no console query path to prove"
        )
        return SKIPPED

    base = _engine_base()
    token, status, username, fault = login(base=base)
    if fault and _skip_retired(base=base, status=status, what="the query path"):
        return SKIPPED
    if status == 0:
        _print(
            msg="FAIL  DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD is unset, so run `make init`"
        )
        return Claim(asserted=True, failed=1)

    _print(msg=f"Querying {database}.{table} through the engine API as {username!r}")
    if fault:
        # An engine seeded before this password was generated holds the old one, so retrying cannot help.
        _print(
            msg=f"FAIL  {fault} -- the console "
            "cannot authenticate, so nobody can read this data through dfe-ui. "
            f"Set {ADMIN_PASSWORD_KEY} in {_rel_path(path=_env_file(component=ENGINE_COMPONENT))} to {username!r}'s current password"
        )
        return Claim(asserted=True, failed=1)

    def _report(attempt, result):
        _print(msg=f"  attempt {attempt}: query API rows = {result}")

    matched = poll_until(
        lambda: _ui_query_count(
            base=base, database=database, marker=marker, table=table, token=token
        ),
        timeout=UI_QUERY_TIMEOUT_SECONDS,
        interval=UI_QUERY_INTERVAL_SECONDS,
        done=lambda result: result is not None and result >= EVENT_COUNT,
        on_attempt=_report,
    )

    if matched is None or matched < EVENT_COUNT:
        _print(
            msg=f"FAIL  the query API returned {matched if matched is not None else 0}"
            f"/{EVENT_COUNT} of this run's rows within {UI_QUERY_TIMEOUT_SECONDS:.0f}s "
            "-- the rows are in ClickHouse but the console cannot read them"
        )
        return Claim(asserted=True, failed=1)

    _print(
        msg=f"PASS  dfe-ui's query path returned {matched}/{EVENT_COUNT} of this run's rows"
    )
    return HELD


def _create_hunt_rule(
    *, base: str, database: str, hunt: str, name: str, table: str, token: str
) -> str:
    """Create the rule the hunt names, held to the hunt's own events. Returns '' or the fault."""
    request = _detection.rule_request(
        name=name, database=database, table=table, marker=hunt, where=HUNT_WHERE
    )
    status, body = _api_post_json(f"{base}/rules", request, token=token)
    return _detection.rule_fault(
        name=name, status=status, body=body, source=f"{database}.{table}"
    )


class HuntOrg(typing.NamedTuple):
    """The org a hunt runs for: the tenant id its events carry, or why there is none.

    `made` says this call created the org, so the caller removes it afterwards and
    leaves an org the engine already held where it was.
    """

    name: str
    display_name: str
    tenant: str
    made: bool
    fault: str


def _ensure_org(*, base: str, token: str, name: str) -> HuntOrg:
    """Read the org a hunt runs for, making it with its name as its tenant id when absent.

    The engine refuses a hunt for an org it does not hold, and the runner reads only
    the rows carrying one of the org's tenant ids.
    """
    url = f"{base}/orgs/{quote(name, safe='')}"
    made = False
    try:
        status, org = _api_get_json(url, token=token, timeout=10)
        if status == 404:
            status, body = _api_post_json(
                f"{base}/orgs", _detection.org_request(name=name), token=token
            )
            if status != 201:
                return HuntOrg(
                    name, "", "", False, f"POST /orgs returned HTTP {status}: {body}"
                )
            made = True
            status, org = _api_get_json(url, token=token, timeout=10)
    except ApiUnreachable as error:
        return HuntOrg(name, "", "", made, f"the org API was unreachable: {error}")
    if status != 200 or not (isinstance(org, dict)):
        return HuntOrg(
            name, "", "", made, f"GET /orgs/{name} returned HTTP {status}: {org}"
        )
    return HuntOrg(
        name, str(org.get("display_name") or name), _detection.org_tenant(org), made, ""
    )


def _create_hunt(
    *, base: str, database: str, name: str, rule: str, table: str, token: str
) -> str:
    """Create the one-rule hunt over the landing table. Returns '' or the fault."""
    request = _detection.hunt_request(
        name=name,
        rule=rule,
        customer=HUNT_CUSTOMER,
        source=f"{database}.{table}",
        target=f"{database}.{HUNT_TARGET_TABLE}",
    )
    status, body = _api_post_json(f"{base}/hunts", request, token=token)
    return "" if status == 201 else f"POST /hunts returned HTTP {status}: {body}"


def _remove(
    url: str,
    *,
    base: str = "",
    grant_kind: str = "",
    kind: str,
    name: str,
    token: str,
    timeout: int = 10,
) -> bool:
    """Delete one thing this run created, say so when it does not go, and return whether it went.

    A `grant_kind` (with `base`) is the re-auth grant an engine may want before it deletes that kind of thing.
    """
    try:
        if grant_kind:
            status, _ = with_grant(
                base=base,
                kind=grant_kind,
                password=_console_credential()[1],
                send=lambda headers: _api_delete_json(
                    url, headers=headers, timeout=timeout, token=token
                ),
                target=name,
                token=token,
            )
        else:
            status = _api_delete(url, token=token, timeout=timeout)
    except (ApiUnreachable, OSError, subprocess.TimeoutExpired) as error:
        _print(msg=f"      note: {kind} {name!r} was not removed: {error}")
        return False
    if status not in (200, 204, 404):
        _print(msg=f"      note: {kind} {name!r} was not removed (HTTP {status})")
        return False
    return True


def _hunt_runner_alive(*, base: str, token: str) -> bool:
    """Wait for GET /hunts/status to report a live runner, and say whether it did."""

    def _alive():
        try:
            status, body = _api_get_json(
                f"{base}/hunts/status", token=token, timeout=10
            )
        except ApiUnreachable:
            return False
        return _detection.runner_alive(status=status, body=body)

    if poll_until(
        _alive,
        timeout=_detection.RUNNER_ALIVE_TIMEOUT_SECONDS,
        interval=_detection.POLL_SECONDS,
    ):
        _print(msg="PASS  GET /hunts/status reports a live hunt runner")
        return True
    _print(
        msg="FAIL  GET /hunts/status reported no live hunt runner within "
        f"{_detection.RUNNER_ALIVE_TIMEOUT_SECONDS:.0f}s, though dfe-hunt-runner is in "
        "the active profile"
    )
    return False


def _hunt_row(*, base: str, hunt: str, token: str) -> dict | None:
    """This hunt's row off the hunts list, which carries its run state, or None."""
    try:
        status, body = _api_get_json(
            f"{base}/hunts?search={quote(hunt, safe='')}", token=token, timeout=10
        )
    except ApiUnreachable:
        return None
    return _detection.hunt_row(status=status, body=body, name=hunt)


def _hunt_http_status(*, base: str, hunt: str, token: str) -> int:
    """Return the HTTP status GET /hunts/<name> answers with: 200 present, 404 absent."""
    status, _ = _api_get_json(
        f"{base}/hunts/{quote(hunt, safe='')}", token=token, timeout=10
    )
    return status


def _assert_hunt_removed(*, base: str, hunt: str, token: str) -> int:
    """Prove the hunt this run created is gone, so a passing run leaves the stack as it found it."""
    status = _hunt_http_status(base=base, hunt=hunt, token=token)
    if status == 404:
        return 0
    if status == 200:
        _print(
            msg=f"FAIL  GET /hunts/{hunt} still returns the hunt after the delete -- "
            "this run left a hunt behind on the stack"
        )
        return 1
    _print(
        msg=f"      note: GET /hunts/{hunt} returned HTTP {status} after the delete, "
        "so whether the hunt is gone could not be read"
    )
    return 0


def _verify_hunt(*, database: str, ingest_url: str, marker: str, table: str) -> Claim:
    """Prove a hunt created while the runner is running detects exactly what it should.

    Two things have to be true and only one of them is about ClickHouse. The
    runner must SEE a hunt written to the shared config volume seconds ago without
    anything being restarted, and a run queued through the API must then write a
    detection for every event the rule matches and none for its near misses. A
    stack where hunts only start working after a bounce is a stack where the hunts
    page lies to whoever just used it.

    The hunt's events carry their own marker, so the rows the other claims count
    stay out of it. They are sent once the hunt's first window has committed, so a
    run queued after them scans them whatever the hunt's phase.
    """
    absent = [name for name in HUNT_SERVICES if name not in set(_resolved_services())]
    if absent:
        _print(
            msg=f"SKIP  {', '.join(absent)} not in the active profile -- no hunt runner to prove"
        )
        return SKIPPED

    base = _engine_base()
    token, status, _, fault = login(base=base)
    if fault and _skip_retired(base=base, status=status, what="the hunt path"):
        return SKIPPED
    if status == 0:
        _print(
            msg="FAIL  no password for the console is available -- set "
            "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD (run `make init`), so this run can create "
            "the hunt it needs"
        )
        return Claim(asserted=True, failed=1)
    if fault:
        _print(msg=f"FAIL  {fault} -- this run cannot create the hunt it needs")
        return Claim(asserted=True, failed=1)

    if not (_hunt_runner_alive(base=base, token=token)):
        return Claim(asserted=True, failed=1)

    org = _ensure_org(base=base, token=token, name=HUNT_CUSTOMER)
    try:
        if org.fault:
            _print(
                msg=f"FAIL  {org.fault} -- the engine runs no hunt for an org it does "
                "not hold"
            )
            return Claim(asserted=True, failed=1)
        return _create_and_judge_hunt(
            base=base,
            database=database,
            ingest_url=ingest_url,
            marker=marker,
            table=table,
            tenant=org.tenant,
            token=token,
        )
    finally:
        if org.made:
            _remove(
                f"{base}/orgs/{quote(org.name, safe='')}",
                base=base,
                grant_kind="org",
                kind="organisation",
                name=org.name,
                token=token,
            )


def _create_and_judge_hunt(
    *,
    base: str,
    database: str,
    ingest_url: str,
    marker: str,
    table: str,
    tenant: str,
    token: str,
) -> Claim:
    """Create the rule and the hunt for `tenant`'s events, judge a run, and remove both."""
    hunt_name = f"{marker}-hunt"
    rule_name = f"{marker}-rule"
    _print(
        msg=f"Creating rule {rule_name!r} and hunt {hunt_name!r} over the hunt's own "
        f"events, which carry {_detection.ORG_ID_FIELD} {tenant!r}"
    )

    fault = _create_hunt_rule(
        base=base,
        database=database,
        hunt=hunt_name,
        name=rule_name,
        table=table,
        token=token,
    )
    if fault:
        _print(msg=f"FAIL  {fault}")
        return Claim(asserted=True, failed=1)

    try:
        fault = _create_hunt(
            base=base,
            database=database,
            name=hunt_name,
            rule=rule_name,
            table=table,
            token=token,
        )
        if fault:
            _print(msg=f"FAIL  {fault}")
            return Claim(asserted=True, failed=1)
        try:
            result = _await_hunt(
                base=base,
                database=database,
                hunt=hunt_name,
                ingest_url=ingest_url,
                rule=rule_name,
                table=table,
                tenant=tenant,
                token=token,
            )
        finally:
            _remove(
                f"{base}/hunts/{hunt_name}", kind="hunt", name=hunt_name, token=token
            )
        return Claim(
            asserted=True,
            failed=result
            or _assert_hunt_removed(base=base, hunt=hunt_name, token=token),
        )
    finally:
        _remove(f"{base}/rules/{rule_name}", kind="rule", name=rule_name, token=token)
        _remove_hunt_rows(database=database, hunt=hunt_name, table=table)


def _remove_hunt_rows(*, database: str, hunt: str, table: str) -> None:
    """Delete the hunt's events and the detections its runs wrote."""
    _cleanup(database=database, marker=hunt, table=table)
    target = f"{database}.{HUNT_TARGET_TABLE}"
    if not (ch_int(sql=_detection.detection_count_sql(hunt=hunt, target=target))):
        return
    _delete_rows(
        database=database,
        marker=hunt,
        table=HUNT_TARGET_TABLE,
        what=f"detection(s) of hunt {hunt!r}",
        where=_detection.hunt_predicate(hunt=hunt),
    )


def _await_hunt(
    *,
    base: str,
    database: str,
    hunt: str,
    ingest_url: str,
    rule: str,
    table: str,
    tenant: str,
    token: str,
) -> int:
    """Wait for the runner to take up the new hunt, then judge a queued run of it."""
    # This run's own hunt, not the global count: a concurrent `make post` or an
    # operator deleting an unrelated hunt moves the count either way.
    present = _hunt_http_status(base=base, hunt=hunt, token=token)
    if present != 200:
        _print(
            msg=f"FAIL  GET /hunts/{hunt} returned HTTP {present} straight after the "
            "engine accepted it -- the hunt was not written where the engine reports "
            "hunts from"
        )
        return 1

    def _report(attempt, row):
        _print(msg=f"  attempt {attempt}: {_detection.run_state(row)}")

    _print(msg=f"Waiting for the running hunt-runner to pick up {hunt!r} (no restart)")
    row = poll_until(
        lambda: _hunt_row(base=base, hunt=hunt, token=token),
        timeout=_detection.PICKUP_TIMEOUT_SECONDS,
        interval=_detection.POLL_SECONDS,
        done=lambda got: got is not None and got.get("last_run") is not None,
        on_attempt=_report,
    )
    if row is None or row.get("last_run") is None:
        _print(
            msg=f"FAIL  the runner committed no window for {hunt!r} within "
            f"{_detection.PICKUP_TIMEOUT_SECONDS:.0f}s ({_detection.run_state(row)}) -- "
            "a hunt created through the API is not reaching the runner, so hunts only "
            "work after a restart"
        )
        return 1
    _print(
        msg=f"PASS  the already-running hunt-runner loaded {hunt!r} and ran it without "
        f"a restart (first window ends {row['last_run']})"
    )

    landed = _send_hunt_events(
        bearer=ingest_token(base=base, ingest_url=ingest_url, token=token),
        database=database,
        hunt=hunt,
        ingest_url=ingest_url,
        table=table,
        tenant=tenant,
    )
    if landed is None:
        return 1
    last_load = _detection.last_load_ms(
        ch_query(_detection.last_load_sql(database=database, table=table, marker=hunt))
    )
    if last_load is None:
        _print(
            msg=f"FAIL  the load time of the hunt's events in {database}.{table} could "
            "not be read, so no run can be judged against them"
        )
        return 1

    failed = 0
    queued = _queue_hunt_run(base=base, hunt=hunt, last_load=last_load, token=token)
    if queued is None:
        failed += 1
    if not (
        _await_hunt_coverage(
            base=base, hunt=hunt, last_load=last_load, queued=queued, token=token
        )
    ):
        return failed + 1
    return failed + _verify_hunt_detections(
        database=database, hunt=hunt, landed=landed, rule=rule
    )


def _send_hunt_events(
    *, bearer: str, database: str, hunt: str, ingest_url: str, table: str, tenant: str
) -> dict[str, list[str]] | None:
    """Send the hunt's labelled events and return their landed rows by label, or None."""
    bodies = _detection.labelled_events(
        marker=hunt, test_name="post", source=table, events=HUNT_EVENTS, org_id=tenant
    )
    refused = []
    for label, body in bodies:
        try:
            status = http_post(body=body, token=bearer, url=ingest_url)
        except OSError:
            status = 0
        if status < 200 or status >= 300:
            refused.append(f"{label} ({status})")
    if refused:
        _print(msg=f"FAIL  ingest refused the hunt's events: {', '.join(refused)}")
        return None

    labels = {label for label, _ in bodies}
    _print(
        msg=f"Sent {len(bodies)} labelled event(s) for {hunt!r}; waiting for them in "
        f"{database}.{table}"
    )
    sql = _detection.landed_sql(database=database, table=table, marker=hunt)

    def _report(attempt, got):
        _print(
            msg=f"  attempt {attempt}: {len(set(got) & labels)}/{len(labels)} landed"
        )

    landed = poll_until(
        lambda: _detection.landed_labels(ch_query(sql)),
        timeout=LAND_TIMEOUT_SECONDS,
        interval=LAND_INTERVAL_SECONDS,
        done=lambda got: labels <= set(got),
        on_attempt=_report,
    )
    missing = sorted(labels - set(landed))
    if missing:
        _print(
            msg=f"FAIL  {len(missing)}/{len(labels)} of the hunt's events never reached "
            f"{database}.{table} within {LAND_TIMEOUT_SECONDS:.0f}s: {', '.join(missing)}"
        )
        return None
    return landed


def _queue_hunt_run(*, base: str, hunt: str, last_load: int, token: str) -> int | None:
    """Queue a run of the hunt that fires past its last event. Returns the fire or None."""
    time.sleep(_detection.queue_delay(last_load_ms=last_load, now=time.time()))
    try:
        status, body = _api_post_json(
            f"{base}/hunts/{quote(hunt, safe='')}/run", {}, token=token
        )
    except ApiUnreachable as error:
        status, body = 0, str(error)
    fire = _detection.queued_fire(status=status, body=body)
    if fire is None:
        _print(
            msg=f"FAIL  POST /hunts/{hunt}/run returned HTTP {status}: {body} -- "
            "waiting on the schedule instead"
        )
        return None
    _print(
        msg=f"PASS  POST /hunts/{hunt}/run queued a run at {fire} "
        f"(runner poll {body.get('poll_seconds')}s)"
    )
    return fire


def _await_hunt_coverage(
    *, base: str, hunt: str, last_load: int, queued: int | None, token: str
) -> bool:
    """Wait until the hunt's committed windows reach past its last event."""

    def _report(attempt, row):
        _print(msg=f"  attempt {attempt}: {_detection.run_state(row)}")

    row = poll_until(
        lambda: _hunt_row(base=base, hunt=hunt, token=token),
        timeout=_detection.COVER_TIMEOUT_SECONDS,
        interval=_detection.POLL_SECONDS,
        done=lambda got: _detection.covers(got, last_load),
        on_attempt=_report,
    )
    if not (_detection.covers(row, last_load)):
        _print(
            msg=f"FAIL  {hunt!r} committed no window past its last event's load time "
            f"within {_detection.COVER_TIMEOUT_SECONDS:.0f}s ({_detection.run_state(row)})"
        )
        return False
    _print(
        msg=f"PASS  {hunt!r} scanned past its last event (last_run {row['last_run']}, "
        f"set by {_detection.set_by(row, queued)})"
    )
    return True


def _verify_hunt_detections(
    *, database: str, hunt: str, landed: dict[str, list[str]], rule: str
) -> int:
    """Prove the hunt's detections are exactly its matching events. 0 when they are."""
    target = f"{database}.{HUNT_TARGET_TABLE}"
    if ch_int(_detection.detection_count_sql(target=target, hunt=hunt)) is None:
        _print(
            msg=f"FAIL  {target} could not be read -- the hunt output table does not "
            "exist, so no hunt on this stack can land anywhere"
        )
        return 1
    found = _detection.detections(
        ch_query(_detection.detections_sql(target=target, hunt=hunt))
    )
    matching = _detection.set_labels(HUNT_EVENTS, _detection.MATCHING)
    other = _detection.set_labels(HUNT_EVENTS, _detection.OTHER)
    problems = _detection.verdict(
        landed=landed, found=found, matching=matching, other=other, rule=rule
    )
    if problems:
        _print(
            msg=f"FAIL  {target} holds {len(found)} detection(s) for {hunt!r}: "
            f"{'; '.join(problems)}"
        )
        return 1
    _print(
        msg=f"PASS  {target} holds exactly the {len(matching)} matching event(s) and "
        f"none of the {len(other)} near miss(es), under rule {rule!r} at severity "
        f"{_detection.SEVERITY}"
    )
    return 0


def _report_claims(*, claims: dict[str, Claim]) -> int:
    """Say what this run actually asserted, and return the exit code.

    A run where every claim skipped exits non-zero: each SKIP is honest on its
    own, but a zero exit over a set of them says only that POST ran.
    """
    asserted = [name for name, claim in claims.items() if claim.asserted]
    skipped = [name for name, claim in claims.items() if not (claim.asserted)]
    _print(
        msg=f"{len(asserted)}/{len(claims)} claim(s) asserted"
        + (f" -- skipped: {', '.join(skipped)}" if skipped else "")
    )
    if not (asserted):
        _print(
            msg="FAIL  this run asserted nothing -- no data moved and no claim was "
            "checked, so there is nothing for the exit code to mean"
        )
        return 1
    return 1 if sum(claim.failed for claim in claims.values()) else 0


@functools.cache
def api_container() -> str:
    """The container running API_EXEC_SERVICE in THIS compose project.

    Container names are daemon-wide, so exec'ing a bare service name reaches whichever stack on the host happens to own it, succeeding against the wrong deployment's credentials. Compose knows which container is ours.
    """
    result = subprocess.run(
        ["docker", "compose", "ps", "--quiet", API_EXEC_SERVICE],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=API_EXEC_MARGIN_SECONDS,
    )
    ids = result.stdout.split()
    if (result.returncode != 0) or not (ids):
        detail = (result.stderr.strip()) or ("docker compose ps named no container")
        raise ApiUnreachable(
            f"no running {API_EXEC_SERVICE!r} in this compose project: {detail}"
        )
    return ids[0]


class IngestCredentialError(Exception):
    """The ingest credential the scripts send through could not be minted, recorded or seen to take effect."""


def _await_ingest_token(*, ingest_url: str, minted: str) -> None:
    """Wait until the receiver refuses a token it does not hold and takes `minted`, so a send lands in the credential's org. A receiver taking any token is restarted once, since the first credential on its HTTP listener applies only from its next start."""
    deadline = time.monotonic() + INGEST_TOKEN_WAIT_SECONDS
    restarted = False
    while True:
        answers = _ingest_answers(ingest_url=ingest_url, minted=minted)
        if answers == (True, True):
            return
        if answers is not None and not (answers[0]) and not (restarted):
            _restart_receiver()
            restarted = True
        if time.monotonic() >= deadline:
            raise IngestCredentialError(
                f"the receiver at {ingest_url!r} did not take ingest credential "
                f"{INGEST_CREDENTIAL!r} within {INGEST_TOKEN_WAIT_SECONDS:.0f}s"
            )
        time.sleep(3)


def _ensure_ingest_org(*, base: str, token: str) -> None:
    """Create the org the ingest credential is bound to when the engine lacks it."""
    url = f"{base}/orgs/{quote(INGEST_ORG, safe='')}"
    status, answer = _api_get_json(timeout=10, token=token, url=url)
    if status == 200:
        return
    if status != 404:
        raise IngestCredentialError(f"GET {url!r} returned HTTP {status}: {answer}")
    status, answer = _api_post_json(
        payload=_detection.org_request(name=INGEST_ORG), token=token, url=f"{base}/orgs"
    )
    if status != 201:
        raise IngestCredentialError(f"POST /orgs returned HTTP {status}: {answer}")


def _ingest_answers(*, ingest_url: str, minted: str) -> tuple[bool, bool] | None:
    """Whether the receiver refuses a token it does not hold and takes `minted`, None while it does not answer."""
    try:
        refused = (
            http_post(body=b"", timeout=10, token="not-a-token", url=ingest_url) == 401
        )
        taken = http_post(body=b"", timeout=10, token=minted, url=ingest_url) != 401
    except OSError:
        return None
    return refused, taken


def _upgrade_bearer(*, base: str, ingest_url: str) -> str:
    """The token for the updater's check: the recorded one when the engine cannot be asked, so the send decides."""
    try:
        return _ingest_bearer(base=base, ingest_url=ingest_url)
    except (
        ApiUnreachable,
        IngestCredentialError,
        OSError,
        subprocess.TimeoutExpired,
    ) as reason:
        _print(msg=f"      engine not asked, sending with any recorded token: {reason}")
    try:
        return _recorded_ingest_token()
    except OSError as reason:
        _print(msg=f"      recorded ingest token unread, sending with none: {reason}")
        return ""


def _ingest_bearer(*, base: str, ingest_url: str) -> str:
    """The token to send marked events with: one minted or recorded through an engine session, else the recorded one, else none."""
    session = login(base=base)
    if session.token:
        return ingest_token(base=base, ingest_url=ingest_url, token=session.token)
    bearer = _recorded_ingest_token()
    held = "the recorded ingest token" if bearer else "no ingest token"
    _print(msg=f"      no engine session, sending with {held}: {session.fault}")
    return bearer


def _record_ingest_token(*, minted: str) -> None:
    """Record the minted token in `INGEST_TOKEN_FILE`, owner-only, through a renamed sibling."""
    path = INGEST_TOKEN_FILE
    path.parent.mkdir(exist_ok=True, parents=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(f"{minted}\n")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _recorded_ingest_token() -> str:
    """The ingest token `INGEST_TOKEN_FILE` records, empty while it holds none."""
    try:
        return INGEST_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _restart_receiver() -> None:
    """Restart dfe-receiver, which reads whether its HTTP listener authenticates only as it starts."""
    # Never by name, which may be another deployment's container
    try:
        listed = subprocess.run(
            ["docker", "compose", "ps", "--quiet", "dfe-receiver"],
            capture_output=True,
            check=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=API_EXEC_MARGIN_SECONDS,
        )
    except subprocess.SubprocessError as error:
        detail = str(getattr(error, "stderr", "") or error).strip()
        raise IngestCredentialError(
            f"dfe-receiver was not restarted, `docker compose ps` failed: {detail}"
        ) from error
    ids = listed.stdout.split()
    if not ids:
        raise IngestCredentialError(
            "dfe-receiver was not restarted, this compose project runs none"
        )
    name = ids[0]
    _print(
        msg=f"      restarting {name!r} so its HTTP listener takes ingest credentials"
    )
    try:
        subprocess.run(
            ["docker", "restart", name],
            capture_output=True,
            check=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
        )
    except subprocess.SubprocessError as error:
        detail = str(getattr(error, "stderr", "") or error).strip()
        raise IngestCredentialError(
            f"{name!r} did not restart: {detail}. Run `docker restart {name}`, then "
            f"run this again"
        ) from error


def _with_credential_grant(
    *,
    base: str,
    password: str,
    send: typing.Callable[[dict[str, str] | None], tuple[int, typing.Any]],
    token: str,
) -> tuple[int, typing.Any]:
    """Send an ingest-credential write, with the re-auth grant an engine that wants one asks for."""
    return with_grant(
        base=base,
        kind="credential",
        password=password,
        send=send,
        target=INGEST_CREDENTIAL,
        token=token,
    )


def ingest_token(*, base: str, ingest_url: str, password: str = "", token: str) -> str:
    """The token the scripts send receiver records with: the one `INGEST_TOKEN_FILE` records while the engine holds the credential, else a newly minted one the receiver has taken.

    `password` belongs to `token`'s account, and empty means the bootstrap admin's.
    """
    password = password or _console_credential()[1]
    url = f"{base}/orgs/{quote(INGEST_ORG, safe='')}/ingest-credentials/{INGEST_CREDENTIAL}"
    recorded = _recorded_ingest_token()
    status, answer = _api_get_json(timeout=10, token=token, url=url)
    if status == 200 and recorded:
        return recorded
    if status == 200:
        status, answer = _with_credential_grant(
            base=base,
            password=password,
            send=lambda headers: _api_post_json(
                headers=headers, payload={}, token=token, url=f"{url}/rotate"
            ),
            token=token,
        )
    elif status == 404:
        _ensure_ingest_org(base=base, token=token)
        status, answer = _with_credential_grant(
            base=base,
            password=password,
            send=lambda headers: api_put_json(
                headers={"If-None-Match": "*", **(headers or {})},
                payload={
                    "default_org": INGEST_ORG,
                    "listeners": ["http"],
                    "orgs": [INGEST_ORG],
                },
                token=token,
                url=url,
            ),
            token=token,
        )
    minted = answer.get("token") if isinstance(answer, dict) else None
    if (status not in (200, 201)) or (not (minted)):
        raise IngestCredentialError(
            f"ingest credential {INGEST_CREDENTIAL!r} was not minted: HTTP {status}: {answer}"
        )
    _record_ingest_token(minted=minted)
    _await_ingest_token(ingest_url=ingest_url, minted=minted)
    return minted


def api_put_json(
    *,
    headers: dict[str, str] | None = None,
    payload: dict,
    timeout: int = 30,
    token: str = "",
    url: str,
) -> tuple[int, typing.Any]:
    """PUT JSON and return (status, decoded body), over whichever transport reaches it."""
    if not (_over_network(url=url)):
        return http_put_json(
            headers=headers, payload=payload, timeout=timeout, token=token, url=url
        )
    status, body = _exec_request(
        headers=headers,
        method="PUT",
        payload=payload,
        timeout=timeout,
        token=token,
        url=url,
    )
    return status, _decoded(raw=body)


def login(base: str) -> Login:
    """Log POST's console account in, replacing an issued password first if it has to."""
    username, password = _console_credential()
    if not (password):
        return Login(
            fault=f"no password for {username!r} is set",
            status=0,
            token="",
            username=username,
        )
    token, status, change_required = _request_token(
        base=base, password=password, username=username
    )
    if (status != 200) or not (token):
        return Login(
            fault=f"login as {username!r} returned HTTP {status}",
            status=status,
            token="",
            username=username,
        )
    if not (change_required):
        return Login(fault="", status=status, token=token, username=username)
    return _replace_issued_password(
        base=base,
        current=password,
        key=ADMIN_PASSWORD_KEY,
        token=token,
        username=username,
    )


def _stack_faults() -> int:
    """Check the stack against this checkout's secrets, broker licence and engine schema. 0 when all hold."""
    weak = _weak_secrets()
    if weak:
        # The compose defaults for these are deterministic, publicly-committed
        # constants, so a stack running them has a signing key anyone can read.
        # Compose cannot hard-fail on them (interpolation is not profile-gated, so
        # it would break `make down` too), which leaves this as the enforcement
        # point -- the self test runs on every `make dev` / `make ci`, which is
        # exactly when an unset secret should be caught.
        for name, value in weak:
            _print(msg=f"FAIL  {name} is still the built-in default ({value!r})")
        _print(msg="      run `make init` to generate real values")
        return 1

    # A licensed broker (beta) is checked for a violation instead
    licensed = bool(os.environ.get(BROKER_LICENCE_VAR))
    # A feature on when the trial lapses blocks broker upgrades
    try:
        features = [] if licensed else _broker_enterprise_features()
        info = _broker_licence_info() if licensed else None
    except BrokerLicenceError as error:
        _print(msg=f"FAIL  {BROKER_SERVICE!r} licence unreadable: {error}")
        return 1
    if info is not None and info.get("license_violation") is not False:
        _print(msg=f"FAIL  {BROKER_SERVICE!r} reports a licence violation: {info!r}")
        return 1
    if features:
        _print(
            msg=f"FAIL  {BROKER_SERVICE!r} has Enterprise features in use: {', '.join(features)}"
        )
        # A stack without dfe-engine never ran the one-shot
        _print(
            msg="      run `docker compose up kafka-redpanda-config`, which turns each off, then this check again"
        )
        return 1

    # Ahead of every claim below, which all read objects this pass makes.
    if _wait_schema_converged():
        return 1

    return 0


def _upgrade_faults() -> int:
    """Check for what a restack would not repair: a secret `make init` cannot put right and a broker in licence violation, or down so it cannot say. 0 when none holds."""
    # The updater's wipe empties every volume, except one bound under DFE_DATA_ROOT
    flag = (
        os.environ.get(UPDATE_WIPES_ENV)
        or os.environ.get("DFE_UPDATE_WIPE_STATE", "").strip()
    )
    wipes = flag in ("1", "true", "yes") and not (os.environ.get("DFE_DATA_ROOT"))

    weak = _weak_secrets(blanks=frozenset() if wipes else VOLUME_KEPT_SECRETS)
    for name, value in weak:
        remedy = _SECRET_REMEDIES.get(name, "change it, as `make init` keeps it")
        _print(msg=f"FAIL  {name} is {value!r}: {remedy}")
    if wipes:
        return 1 if weak else 0

    try:
        info = _broker_licence_info()
    except (BrokerLicenceError, OSError, subprocess.TimeoutExpired) as error:
        _print(msg=f"FAIL  {BROKER_SERVICE!r} licence unreadable: {error}")
        return 1
    # The broker is a Compose profile of its own, not one of the profile's services
    if info is None and BROKER_SERVICE in _resolved_profiles():
        _print(
            msg=f"FAIL  {BROKER_SERVICE!r} is not running, so its licence cannot be read. Start the stack, then run this check again"
        )
        return 1
    # Features in use alone don't count, since the next stack's one-shot turns them off
    violation = info is not None and info.get("license_violation") is not False
    if violation:
        _print(
            msg=f"FAIL  {BROKER_SERVICE!r} reports a licence violation, which blocks its version upgrade. Turn off the features it lists or load a licence: {info!r}"
        )
    return 1 if weak or violation else 0


def main() -> int:
    _load_env_file(
        component=ENGINE_COMPONENT, keys=(ADMIN_NAME_KEY, ADMIN_PASSWORD_KEY)
    )
    _load_dotenv()

    ingest_only = os.environ.get(INGEST_ONLY_KEY, "").strip().lower() not in FALSY

    # A restack would not repair these, so the updater is told of them with the self test off too
    if ingest_only and _upgrade_faults():
        return 1

    if not (_enabled()):
        _print(msg="SKIP  DFE_POST_ENABLED is false -- power-on self test disabled")
        return 0

    database = os.environ.get("DFE_POST_DATABASE", TARGET_DB)
    table = os.environ.get("DFE_POST_TABLE", TARGET_TABLE)

    # The full checks hold a stack to this checkout's settings, which an older running stack need not match
    if not (ingest_only) and _stack_faults():
        return 1

    try:
        service, ingest_url = _ingest_target(table=table)
    except NoIngestComponent as reason:
        # A genuine skip: some profiles run no ingest component at all
        # (loader-only), so there is nothing to prove end to end. Self-monitoring
        # is a separate pipeline and is still worth asserting.
        _print(msg=f"SKIP  {reason} -- nothing to prove end to end")
        if ingest_only:
            return 0
        return _report_claims(
            claims={
                "ingest": SKIPPED,
                "self-monitoring": _verify_self_monitoring(),
                "observability": _verify_hyperdx(),
            }
        )
    except IngestNotReady as reason:
        _print(msg=f"FAIL  {reason}")
        return 1

    try:
        find = _upgrade_bearer if ingest_only else _ingest_bearer
        bearer = find(base=_engine_base(), ingest_url=ingest_url)
    except (ApiUnreachable, IngestCredentialError) as reason:
        _print(msg=f"FAIL  {reason}")
        return 1

    marker = _run_id()
    _print(msg=f"Injecting {EVENT_COUNT} marked event(s) via {service} at {ingest_url}")
    _print(msg=f"Marker: {marker}")

    baseline = ch_count(database, table)
    sent = 0
    for index in range(EVENT_COUNT):
        body = marked_event(marker=marker, source=table, extra={"post_sequence": index})
        try:
            status = http_post(body=body, token=bearer, url=ingest_url)
        except Exception as error:  # noqa: BLE001
            _print(msg=f"FAIL  ingest request raised: {error}")
            return 1
        if status == 401:
            _print(
                msg=f"FAIL  {ingest_url!r} refused the {INGEST_CREDENTIAL!r} token: "
                f"{_rel_path(path=INGEST_TOKEN_FILE)} is missing or stale"
            )
            return 1
        if status < 200 or status >= 300:
            _print(msg=f"FAIL  ingest returned HTTP {status} from {ingest_url}")
            return 1
        sent += 1

    _print(msg=f"Accepted {sent}/{EVENT_COUNT}; waiting for rows in {database}.{table}")

    def _landed():
        return ch_marker_count(database, table, marker)

    def _report(attempt, result):
        _print(msg=f"  attempt {attempt}: marker rows = {result}")

    # `done` is explicit rather than relying on truthiness. The events are three
    # separate POSTs through a batching loader, so seeing 1 of 3 on the first poll
    # is normal -- and 1 is truthy. A truthiness test would stop there and report
    # a failure that another second of waiting resolves.
    matched = poll_until(
        _landed,
        timeout=LAND_TIMEOUT_SECONDS,
        interval=LAND_INTERVAL_SECONDS,
        done=lambda result: result is not None and result >= EVENT_COUNT,
        on_attempt=_report,
    )

    if matched is None:
        # No expression could read a marker. On an EMPTY table that is expected
        # rather than diagnostic -- there is no row for the probe to find, so it
        # cannot tell "schema has no marker column" from "nothing arrived". Say
        # which case this is instead of blaming the schema either way.
        landed = ch_count(database, table) - baseline
        if landed <= 0:
            _print(
                msg=f"FAIL  no rows reached {database}.{table} (row count moved by "
                f"{landed:+d}) within {LAND_TIMEOUT_SECONDS:.0f}s"
            )
        else:
            _print(
                msg=f"FAIL  {landed:+d} row(s) arrived in {database}.{table} but the "
                "marker column could not be read -- this run cannot be identified, "
                "so the schema may not carry `_tags`"
            )
        # A loader subscribed to nothing is the commonest reason nothing lands.
        _verify_loader_subscription()
        return 1

    if matched >= EVENT_COUNT:
        _print(
            msg=f"PASS  {matched}/{EVENT_COUNT} marked event(s) landed in {database}.{table}"
        )
        if ingest_only:
            _cleanup(database, table, marker)
            return _report_claims(claims={"ingest": HELD})
        # Every remaining claim runs even when an earlier one fails, so one boot
        # reports every broken pipeline rather than the first one.
        claims = {
            "ingest": HELD,
            "hunts": _verify_hunt(
                database=database, ingest_url=ingest_url, marker=marker, table=table
            ),
            "subscription": _verify_loader_subscription(),
            "self-monitoring": _verify_self_monitoring(),
            "observability": _verify_hyperdx(),
            "console": _verify_ui_query(database=database, marker=marker, table=table),
            "routing": _verify_routing_applied(catch_all=table, database=database),
        }
        # After the console claim, which reads these same rows back.
        _cleanup(database, table, marker)
        return _report_claims(claims=claims)

    _print(
        msg=f"FAIL  only {matched}/{EVENT_COUNT} marked event(s) reached "
        f"{database}.{table} within {LAND_TIMEOUT_SECONDS:.0f}s"
    )
    _verify_loader_subscription()
    return 1


if __name__ == "__main__":
    sys.exit(main())
