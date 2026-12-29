#  Project:      dfe-docker
#  File:         tests/test_post.py
#  Purpose:      Assert what the power-on self test claims, and how it reaches the stack
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The parts of POST that decide whether a run means anything.

Three things are asserted here and nothing else needs a stack to check them: the
UI-class APIs are read over the compose network rather than a host port that a
deployment dial can take away, the order the claims run in (the loader's
subscription is only visible once events have landed), and that a run which
skipped every claim exits non-zero. The hunt claim's own steps are driven against
a stand-in engine and ClickHouse, so its verdict is shown failing as well as holding.
"""

import datetime
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import TypedDict

import pytest

import _common
import _pipeline
import init
import post
import seed

# Kept before the autouse fixture replaces it in every test
_REAL_INGEST_TOKEN = post.ingest_token

_HOST_URL = "http://localhost:8003/api/v1/auth/login"


def _fixed_ingest_token(*, base: str, ingest_url: str, token: str) -> str:
    """Answer every ingest token request with one fixed token."""
    return "ingest-token"


def _logged_in(*, base: str) -> post.Login:
    """Answer every login with a session token."""
    return post.Login(fault="", status=200, token="t", username="u")


@pytest.fixture(autouse=True)
def ingest_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the senders a fixed ingest token and session, so no test reaches an engine for them."""
    monkeypatch.setattr(post, "ingest_token", _fixed_ingest_token)
    monkeypatch.setattr(post, "login", _logged_in)


def test_the_ui_class_apis_are_read_over_the_compose_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moved host port or an unpublished UI cannot move either API."""
    monkeypatch.setenv("DFE_POST_HOST", "127.0.0.2")
    monkeypatch.setenv("DFE_HYPERDX_API_PORT", "18000")
    monkeypatch.setenv("DFE_ENGINE_PORT", "18003")

    assert post._hyperdx_base() == "http://dfe-hyperdx-proxy:8000"
    assert post._engine_base() == "http://dfe-engine:8000/api/v1"


def test_a_container_address_takes_the_in_network_transport() -> None:
    assert post._over_network(f"{post.HYPERDX_NETWORK_BASE}/sources")
    assert post._over_network(f"{post.ENGINE_NETWORK_BASE}/auth/login")
    assert post._over_network(f"{post.ENGINE_NETWORK_ORIGIN}/readyz")
    assert not post._over_network(_HOST_URL)
    assert not post._over_network("http://localhost:8003/readyz")


def test_the_exec_script_reads_the_key_the_request_is_passed_in() -> None:
    """The script runs in another process, so the two halves of the name must agree."""
    assert post.API_REQUEST_KEY in post._EXEC_REQUEST_SCRIPT


def test_a_request_over_the_network_carries_the_method_body_and_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}

    def _run(args, **kwargs):
        if args[:3] == ["docker", "compose", "ps"]:
            return _completed(stdout="c0ffee\n")
        recorded["args"] = args
        recorded["env"] = kwargs["env"]
        return _completed(stdout='200\n{"access_token": "t"}')

    monkeypatch.setattr(post.subprocess, "run", _run)
    post.api_container.cache_clear()

    status, body = post._api_post_json(
        f"{post.ENGINE_NETWORK_BASE}/auth/login",
        {"username": "admin", "password": "hunter2"},
        token="bearer",
    )

    assert (status, body) == (200, {"access_token": "t"})
    args = recorded["args"]
    assert args[:4] == ["docker", "exec", "-e", post.API_REQUEST_KEY]
    spec = json.loads(recorded["env"][post.API_REQUEST_KEY])
    assert spec["method"] == "POST"
    assert spec["token"] == "bearer"
    assert json.loads(spec["body"]) == {"username": "admin", "password": "hunter2"}


def test_neither_the_password_nor_the_token_reaches_the_exec_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any local user can read another process's argv through `ps`."""
    recorded: dict[str, object] = {}

    def _run(args, **kwargs):
        if args[:3] == ["docker", "compose", "ps"]:
            return _completed(stdout="c0ffee\n")
        recorded["args"] = args
        return _completed(stdout="200\n{}")

    monkeypatch.setattr(post.subprocess, "run", _run)
    post.api_container.cache_clear()

    post._api_post_json(
        f"{post.ENGINE_NETWORK_BASE}/auth/login",
        {"password": "pw-7c1e0b"},
        token="tok-3f9a2d",
    )

    argv = " ".join(recorded["args"])
    assert "pw-7c1e0b" not in argv
    assert "tok-3f9a2d" not in argv


def test_the_exec_addresses_the_container_compose_names_not_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare service name is daemon-wide, so it reaches another stack's container."""
    recorded: dict[str, object] = {}

    def _run(args, **kwargs):
        if args[:3] == ["docker", "compose", "ps"]:
            assert post.API_EXEC_SERVICE in args
            return _completed(stdout="c0ffee\n")
        recorded["args"] = args
        return _completed(stdout="200\n{}")

    monkeypatch.setattr(post.subprocess, "run", _run)
    post.api_container.cache_clear()

    post._api_post_json(f"{post.ENGINE_NETWORK_BASE}/auth/login", {})

    args = recorded["args"]
    assert "c0ffee" in args
    assert post.API_EXEC_SERVICE not in args


def test_no_container_for_this_project_is_reported_not_guessed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Testing the wrong stack is the defect; finding no stack is a fine answer."""
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda args, **kwargs: _completed(stdout="", stderr="no such service"),
    )
    post.api_container.cache_clear()

    with pytest.raises(post.ApiUnreachable, match="no running"):
        post._api_post_json(f"{post.ENGINE_NETWORK_BASE}/auth/login", {})


def test_a_host_address_never_reaches_for_docker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(post, "http_post_json", lambda *args, **kwargs: (200, {}))
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("a host URL must not shell out"),
    )

    assert post._api_post_json(_HOST_URL, {}) == (200, {})


def test_an_exec_that_did_not_run_is_not_a_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A docker failure must not read as an API answer."""
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda *args, **kwargs: _completed(code=1, stderr="No such container"),
    )

    with pytest.raises(post.ApiUnreachable):
        post._api_get_json(f"{post.HYPERDX_NETWORK_BASE}/sources")


def test_only_the_services_that_push_their_own_metrics_are_expected() -> None:
    services = [
        "dfe-engine",
        "dfe-hunt-runner",
        "dfe-hyperdx",
        "dfe-loader",
        "dfe-transform-elastic",
        "dfe-transform-vrl-filebeat",
        "dfe-ui",
        "otel-collector",
    ]

    assert post._otel_expected_services(services=services, unapplied=set()) == [
        "dfe-engine",
        "dfe-hunt-runner",
        "dfe-loader",
        "dfe-transform-elastic",
        "dfe-transform-vrl-filebeat",
        "dfe-ui",
    ]


@pytest.mark.parametrize(
    ("ui_version", "expects_ui"),
    [
        ("v1.7.34@sha256:" + "0" * 64, False),
        ("v1.7.39", False),
        ("v1.7.40", True),
        ("1.7.44@sha256:" + "0" * 64, True),
        ("v2.0.0", True),
        ("", True),
        ("local", True),
    ],
    ids=[
        "2.2.1 pin",
        "just before",
        "first pusher",
        "unprefixed",
        "major",
        "unset",
        "local build",
    ],
)
def test_dfe_ui_is_expected_only_from_the_release_that_pushes_metrics(
    ui_version: str, expects_ui: bool
) -> None:
    expected = post._otel_expected_services(
        services=["dfe-engine", "dfe-ui"], unapplied=set(), ui_version=ui_version
    )

    assert ("dfe-ui" in expected) is expects_ui
    assert "dfe-engine" in expected


def test_an_instance_make_apply_has_not_created_is_not_expected() -> None:
    services = [
        "dfe-fetcher-aws-cloudtrail",
        "dfe-fetcher-aws-guardduty",
        "dfe-loader",
    ]

    expected = post._otel_expected_services(
        services=services, unapplied={"dfe-fetcher-aws-guardduty"}
    )

    assert expected == ["dfe-fetcher-aws-cloudtrail", "dfe-loader"]


def test_the_per_service_read_covers_the_metrics_tables_and_not_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Traces are sampled, so a service missing from them says nothing."""
    queries: list[str] = []
    monkeypatch.setattr(post, "ch_query", lambda sql: queries.append(sql) or "")

    post._otel_reporting_services(database="dfe")

    assert len(queries) == 1
    for table in post.OTEL_METRICS_TABLES:
        assert f"dfe.{table}" in queries[0]
    assert "otel_traces" not in queries[0]


def test_a_service_that_never_exported_fails_the_self_monitoring_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(post, "OTEL_SERVICE_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(
        post, "_resolved_services", lambda: ["dfe-loader", "dfe-engine"]
    )
    monkeypatch.setattr(post, "ch_query", lambda sql: "dfe-loader\n")

    assert post._verify_service_metrics(database="dfe") == 1


def test_every_pushing_service_in_the_tables_holds_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(post, "OTEL_SERVICE_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(
        post, "_resolved_services", lambda: ["dfe-loader", "dfe-engine"]
    )
    monkeypatch.setattr(
        post, "ch_query", lambda sql: "dfe-loader\ndfe-engine\nclickhouse\n"
    )

    assert post._verify_service_metrics(database="dfe") == 0


def test_a_run_that_asserted_nothing_exits_non_zero() -> None:
    assert (
        post._report_claims(claims={"ingest": post.SKIPPED, "hunts": post.SKIPPED}) == 1
    )


def test_a_run_that_held_every_claim_it_made_exits_zero() -> None:
    assert post._report_claims(claims={"ingest": post.HELD, "hunts": post.SKIPPED}) == 0


def test_one_failed_claim_fails_the_run() -> None:
    claims = {"ingest": post.HELD, "hunts": post.Claim(asserted=True, failed=1)}

    assert post._report_claims(claims=claims) == 1


@pytest.mark.usefixtures("dotenv")
@pytest.mark.parametrize(
    ("licence", "needle"),
    [
        (["core_balancing_continuous"], "docker compose up kafka-redpanda-config"),
        (post.BrokerLicenceError("rpk exited 1"), "licence unreadable"),
    ],
    ids=["feature-in-use", "unreadable"],
)
def test_a_broker_enterprise_feature_fails_post_before_any_claim(
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    licence: list[str] | Exception,
    needle: str,
) -> None:
    def licence_info() -> list[str]:
        if isinstance(licence, Exception):
            raise licence
        return licence

    def no_claim() -> None:
        pytest.fail("a claim ran")

    _stub_main(monkeypatch=monkeypatch)
    monkeypatch.setattr(post, "_broker_enterprise_features", licence_info)
    monkeypatch.setattr(post, "_wait_schema_converged", no_claim)

    assert post.main() == 1
    assert needle in capsys.readouterr().err


@pytest.mark.usefixtures("dotenv")
def test_a_licensed_broker_is_not_held_to_the_trial_features(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def licence_info() -> dict:
        return {"license_violation": False}

    def schema_wait() -> int:
        return 1

    def trial_features() -> None:
        pytest.fail("a licensed broker was checked for trial features")

    _stub_main(monkeypatch=monkeypatch)
    monkeypatch.setenv(post.BROKER_LICENCE_VAR, "licence")
    monkeypatch.setattr(post, "_broker_enterprise_features", trial_features)
    monkeypatch.setattr(post, "_broker_licence_info", licence_info)
    monkeypatch.setattr(post, "_wait_schema_converged", schema_wait)

    # 1 is the stubbed schema wait, past the broker check
    assert post.main() == 1


@pytest.mark.usefixtures("dotenv")
def test_a_licensed_broker_with_a_violation_fails_post(
    capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def licence_info() -> dict:
        return {"license_violation": True}

    def no_claim() -> None:
        pytest.fail("a claim ran")

    _stub_main(monkeypatch=monkeypatch)
    monkeypatch.setenv(post.BROKER_LICENCE_VAR, "licence")
    monkeypatch.setattr(post, "_broker_licence_info", licence_info)
    monkeypatch.setattr(post, "_wait_schema_converged", no_claim)

    assert post.main() == 1
    assert "licence violation" in capsys.readouterr().err


@pytest.mark.usefixtures("dotenv")
def test_a_profile_that_can_prove_nothing_does_not_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stack with no ingest component and every other claim skipped."""
    _stub_main(monkeypatch)

    def _no_ingest(*, table):
        raise post.NoIngestComponent("active profile has no ingest component")

    monkeypatch.setattr(post, "_ingest_target", _no_ingest)
    for name in ("_verify_self_monitoring", "_verify_hyperdx"):
        monkeypatch.setattr(post, name, lambda: post.SKIPPED)

    assert post.main() == 1


@pytest.mark.usefixtures("dotenv")
def test_the_subscription_is_asked_once_the_events_have_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A topic nothing has been written to has no lag series, so asking first fails a working loader."""
    calls = _stub_claims(monkeypatch)
    _stub_main(monkeypatch)
    monkeypatch.setattr(
        post,
        "_ingest_target",
        lambda *, table: ("dfe-receiver", "http://ingest/ingest"),
    )

    def _posted(*args, **kwargs) -> int:
        calls.append("http_post")
        return 200

    monkeypatch.setattr(post, "http_post", _posted)

    assert post.main() == 0
    assert calls.index("http_post") < calls.index("_verify_loader_subscription")


@pytest.mark.usefixtures("dotenv")
def test_events_that_never_land_ask_the_subscription_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_claims(monkeypatch)
    _stub_main(monkeypatch)
    monkeypatch.setattr(
        post,
        "_ingest_target",
        lambda *, table: ("dfe-receiver", "http://ingest/ingest"),
    )
    monkeypatch.setattr(post, "ch_marker_count", lambda *args, **kwargs: 0)
    monkeypatch.setattr(post, "LAND_TIMEOUT_SECONDS", 0.0)

    def _posted(*args, **kwargs) -> int:
        calls.append("http_post")
        return 200

    monkeypatch.setattr(post, "http_post", _posted)

    assert post.main() == 1
    assert calls == ["http_post"] * post.EVENT_COUNT + ["_verify_loader_subscription"]


class _Clock:
    """Time that passes only when the code under test sleeps."""

    EPOCH = 1790000000.0

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.EPOCH + self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _routed_row_at(
    monkeypatch: pytest.MonkeyPatch, *, bus: bool, lands_at: float | None
) -> _Clock:
    """Make every post land in the new source's table from `lands_at` seconds into the wait, or never."""

    def _post(**kwargs) -> int:
        posts.append(clock.now)
        return 200

    def _rows(*, database: str, marker: str, table: str) -> int:
        if (lands_at is None) or (table != _ROUTED) or (clock.now < lands_at):
            return 0
        return len(posts)

    clock = _Clock()
    posts = []
    monkeypatch.setattr(_pipeline, "time", clock)
    monkeypatch.setattr(post, "_tier_has_bus", lambda: bus)
    monkeypatch.setattr(
        post,
        "_ingest_target",
        lambda *, table: ("dfe-receiver", "http://ingest/ingest"),
    )
    monkeypatch.setattr(post, "http_post", _post)
    monkeypatch.setattr(post, "ch_marker_count", _rows)
    return clock


def _await_routed_name() -> int:
    return post._await_routed_row(
        base="http://engine.invalid",
        catch_all="main",
        database="dfe",
        marker="m",
        name=_ROUTED,
        token="t",
    )


@pytest.mark.parametrize(
    "lands_at",
    [
        # The loader subscribes 44s after the topic is made, then flushes.
        50.0,
        # It subscribes a whole refresh after the topic is made, then flushes.
        post.LOADER_TOPIC_REFRESH_SECONDS + 15.0,
    ],
)
def test_the_routing_wait_outlasts_the_loaders_next_topic_refresh(
    monkeypatch: pytest.MonkeyPatch, lands_at: float
) -> None:
    _routed_row_at(monkeypatch, bus=True, lands_at=lands_at)

    assert _await_routed_name() == 0


def test_a_loader_that_never_subscribes_fails_the_claim_and_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _routed_row_at(monkeypatch, bus=True, lands_at=None)

    assert _await_routed_name() == 1
    window = post._routing_timeout_seconds(bus=True)
    assert window <= clock.now < window + post.ROUTING_INTERVAL_SECONDS
    assert "never subscribed to its landing topic" in capsys.readouterr().err


def test_only_a_tier_with_a_bus_waits_out_a_topic_refresh(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a bus the receiver hands the loader its records, so no topic is listed."""
    gave_up_at: dict[bool, float] = {}
    for bus in (True, False):
        clock = _routed_row_at(monkeypatch, bus=bus, lands_at=None)
        capsys.readouterr()
        assert _await_routed_name() == 1
        gave_up_at[bus] = clock.now

    assert "subscribed" not in capsys.readouterr().err
    assert gave_up_at[True] - gave_up_at[False] >= (
        post.LOADER_TOPIC_REFRESH_SECONDS - post.ROUTING_INTERVAL_SECONDS
    )


@pytest.mark.parametrize(
    ("own", "strays", "late"),
    [
        pytest.param(3, 0, False, id="all-in-its-own-table"),
        pytest.param(2, 1, False, id="one-in-the-catch-all"),
        pytest.param(4, 0, False, id="one-delivered-twice"),
        pytest.param(2, 0, True, id="one-never-lands"),
    ],
)
def test_the_routing_claim_waits_for_every_accepted_post(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    own: int,
    strays: int,
    late: bool,
) -> None:
    def _rows(*, database: str, marker: str, table: str) -> int:
        return own if table == _ROUTED else strays

    clock = _Clock()
    monkeypatch.setattr(_pipeline, "time", clock)
    monkeypatch.setattr(post, "ch_marker_count", _rows)

    post._await_routing_posts(
        accepted=3, catch_all="main", database="dfe", marker="m", name=_ROUTED
    )

    assert ("2 of the 3 accepted post(s)" in capsys.readouterr().err) == late
    assert (clock.now >= post.LAND_TIMEOUT_SECONDS) == late


def test_a_routing_pass_waits_on_only_the_posts_the_receiver_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _post(**kwargs) -> int:
        statuses.append(503 if len(statuses) % 2 else 200)
        return statuses[-1]

    def _record(**kwargs) -> None:
        waits.append(kwargs)

    def _rows(*, database: str, marker: str, table: str) -> int:
        return int(clock.now >= 50.0)

    statuses = []
    waits = []
    clock = _routed_row_at(monkeypatch, bus=True, lands_at=50.0)
    monkeypatch.setattr(post, "_await_routing_posts", _record)
    monkeypatch.setattr(post, "ch_marker_count", _rows)
    monkeypatch.setattr(post, "http_post", _post)

    assert _await_routed_name() == 0
    assert 503 in statuses
    assert waits == [
        {
            "accepted": statuses.count(200),
            "catch_all": "main",
            "database": "dfe",
            "marker": "m",
            "name": _ROUTED,
        }
    ]


@pytest.mark.parametrize(
    ("resolved", "bus"), [(["true"], True), (["false"], False), ([], False)]
)
def test_the_bus_is_read_off_the_resolved_profile(
    monkeypatch: pytest.MonkeyPatch, resolved: list[str], bus: bool
) -> None:
    monkeypatch.setattr(post, "_profile_mk_value", lambda *, key: resolved)

    assert post._tier_has_bus() is bus


def _no_host_port(url, **kwargs):
    pytest.fail(f"the schema wait dialled {url} on the host")


def _engine_answers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    readyz: dict,
    schema_status: int,
    readyz_status: int = 200,
) -> list[str]:
    """Serve /readyz and the schema route in-network; return the URLs asked."""
    asked: list[str] = []

    def _run(args, **kwargs):
        if args[:3] == ["docker", "compose", "ps"]:
            return _completed(stdout="c0ffee\n")
        url = json.loads(kwargs["env"][post.API_REQUEST_KEY])["url"]
        asked.append(url)
        if url.endswith("/readyz"):
            return _completed(stdout=f"{readyz_status}\n{json.dumps(readyz)}")
        return _completed(stdout=f"{schema_status}\n{{}}")

    monkeypatch.setattr(post.subprocess, "run", _run)
    monkeypatch.setattr(post, "http_get_json", _no_host_port)
    post.api_container.cache_clear()
    monkeypatch.setattr(post, "_resolved_services", lambda: [post.ENGINE_SERVICE])
    monkeypatch.setattr(post, "SCHEMA_TIMEOUT_SECONDS", 0.0)
    return asked


def test_the_schema_wait_reads_the_engine_over_the_compose_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DFE_ENGINE_API_EXTERNAL=false leaves no host port, and a moved one is moot."""
    monkeypatch.setenv("DFE_POST_HOST", "127.0.0.2")
    monkeypatch.setenv("DFE_ENGINE_PORT", "18003")
    asked = _engine_answers(
        monkeypatch, readyz={"checks": {"schema": True}}, schema_status=404
    )

    assert post._schema_state() == post.SCHEMA_CONVERGED
    assert asked == ["http://dfe-engine:8000/readyz"]


def test_the_schema_route_is_asked_over_the_compose_network_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _engine_answers(
        monkeypatch, readyz={"checks": {"clickhouse": True}}, schema_status=404
    )

    assert post._schema_state() == post.SCHEMA_UNSERVED
    assert asked == [
        "http://dfe-engine:8000/readyz",
        "http://dfe-engine:8000/api/v1/system/schema",
    ]


def test_an_engine_container_not_up_yet_reads_as_not_answering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait starts while compose is still starting the engine."""
    monkeypatch.setattr(
        post.subprocess, "run", lambda args, **kwargs: _completed(stdout="")
    )
    monkeypatch.setattr(post, "http_get_json", _no_host_port)
    post.api_container.cache_clear()

    assert post._schema_state() is None


def test_an_engine_that_predates_schema_control_is_skipped_loudly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The v1.20 shape: no schema check on /readyz and no route to report one."""
    _engine_answers(
        monkeypatch, readyz={"checks": {"clickhouse": True}}, schema_status=404
    )

    assert post._wait_schema_converged() == 0
    assert "SKIP  schema convergence NOT checked" in capsys.readouterr().err


def test_a_named_schema_check_that_is_false_fails_even_where_the_route_404s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The skip keys on the check being absent, never on the route alone."""
    asked = _engine_answers(
        monkeypatch,
        readyz={"checks": {"clickhouse": True, "schema": False}},
        schema_status=404,
    )

    assert post._wait_schema_converged() == 1
    assert not any(url.endswith(post.SCHEMA_STATUS_PATH) for url in asked)


def test_an_engine_serving_the_route_without_the_check_is_waited_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 401 means the route exists, so the check is still to come."""
    _engine_answers(
        monkeypatch, readyz={"checks": {"clickhouse": True}}, schema_status=401
    )

    assert post._schema_state() == post.SCHEMA_PENDING
    assert post._wait_schema_converged() == 1


@pytest.mark.parametrize(
    ("status", "code", "state"),
    [
        ("ready", 200, post.SCHEMA_CONVERGED),
        ("not_ready", 503, post.SCHEMA_PENDING),
        ("starting", 503, post.SCHEMA_PENDING),
    ],
)
def test_a_status_only_readyz_is_judged_on_its_status_alone(
    monkeypatch: pytest.MonkeyPatch, status: str, code: int, state: str
) -> None:
    """The route needs a login, so asking it would read a 401 as pending forever."""
    asked = _engine_answers(
        monkeypatch, readyz={"status": status}, readyz_status=code, schema_status=401
    )

    assert post._schema_state() == state
    assert asked == ["http://dfe-engine:8000/readyz"]


def test_an_engine_with_no_readyz_route_is_still_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Engines before v1.7.2 serve no health router, so /readyz 404s with a detail body."""
    _engine_answers(
        monkeypatch,
        readyz={"detail": "Not Found"},
        readyz_status=404,
        schema_status=404,
    )

    assert post._schema_state() == post.SCHEMA_UNSERVED


def test_a_converged_schema_check_passes_without_asking_the_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _engine_answers(
        monkeypatch,
        readyz={"checks": {"clickhouse": True, "schema": True}},
        schema_status=404,
    )

    assert post._wait_schema_converged() == 0
    assert not any(url.endswith(post.SCHEMA_STATUS_PATH) for url in asked)


def test_an_engine_that_never_answers_fails_rather_than_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _refused(args, **kwargs):
        if args[:3] == ["docker", "compose", "ps"]:
            return _completed(stdout="c0ffee\n")
        return _completed(code=1, stderr="ConnectionRefusedError: [Errno 111]")

    monkeypatch.setattr(post.subprocess, "run", _refused)
    monkeypatch.setattr(post, "http_get_json", _no_host_port)
    post.api_container.cache_clear()
    monkeypatch.setattr(post, "_resolved_services", lambda: [post.ENGINE_SERVICE])
    monkeypatch.setattr(post, "SCHEMA_TIMEOUT_SECONDS", 0.0)

    assert post._schema_state() is None
    assert post._wait_schema_converged() == 1


class _Completed:
    """Stand-in for a finished `docker exec`."""

    def __init__(self, *, code: int, stdout: str, stderr: str) -> None:
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


def _completed(*, code: int = 0, stdout: str = "", stderr: str = "") -> _Completed:
    return _Completed(code=code, stdout=stdout, stderr=stderr)


_LICENCE = '{"type":"free_trial","enterprise_features_in_use":%s}'


@pytest.mark.parametrize(
    ("ps", "rpk", "expected"),
    [
        (_completed(stdout=""), None, None),
        (_completed(stdout="b0b\n"), _completed(stdout=_LICENCE % "[]"), []),
        (
            _completed(stdout="b0b\n"),
            _completed(stdout=_LICENCE % '["core_balancing_continuous"]'),
            ["core_balancing_continuous"],
        ),
        (_completed(code=1, stderr="no project"), None, "docker compose ps failed"),
        (_completed(stdout="b0b\n"), _completed(code=1, stderr="refused"), "exited 1"),
        (
            _completed(stdout="b0b\n"),
            _completed(stdout="LICENSE INFORMATION"),
            "no feature list",
        ),
        (
            _completed(stdout="b0b\n"),
            _completed(stdout='{"type":"free_trial"}'),
            "no feature list",
        ),
    ],
    ids=[
        "no-broker",
        "none-in-use",
        "in-use",
        "ps-fails",
        "rpk-fails",
        "not-json",
        "no-field",
    ],
)
def test_the_broker_licence_check_reads_rpk_json_from_this_projects_broker(
    monkeypatch: pytest.MonkeyPatch,
    ps: _Completed,
    rpk: _Completed | None,
    expected: list[str] | str | None,
) -> None:
    def run(args: list[str], **kwargs: object) -> _Completed | None:
        if args[:3] == ["docker", "compose", "ps"]:
            assert post.BROKER_SERVICE in args
            return ps
        assert args[:3] == ["docker", "exec", "b0b"]
        return rpk

    monkeypatch.setattr(post.subprocess, "run", run)

    if isinstance(expected, str):
        with pytest.raises(post.BrokerLicenceError, match=expected):
            post._broker_enterprise_features()
    else:
        assert post._broker_enterprise_features() == expected


def _stub_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let main() run without a stack or the developer's own environment, its caller holding the `dotenv` fixture so their .env is never read."""

    def no_broker() -> None:
        return None

    monkeypatch.delenv("DFE_POST_ENABLED", raising=False)
    monkeypatch.setattr(post, "_weak_secrets", list)
    monkeypatch.setattr(post, "_broker_enterprise_features", no_broker)
    monkeypatch.setattr(post, "_cleanup", lambda *args: None)
    # Unstubbed, this polls the engine's /readyz for 300s against whatever the
    # developer happens to have on the host, and passes on a live stack.
    monkeypatch.setattr(post, "_wait_schema_converged", lambda: 0)
    monkeypatch.setattr(post, "http_post", lambda *args, **kwargs: 200)
    monkeypatch.setattr(post, "ch_count", lambda *args, **kwargs: 0)
    monkeypatch.setattr(
        post, "ch_marker_count", lambda *args, **kwargs: post.EVENT_COUNT
    )


def _stub_claims(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace every claim with one that records that it ran, in order."""
    calls: list[str] = []

    def _recorder(name: str):
        def _claim(*args, **kwargs) -> post.Claim:
            calls.append(name)
            return post.HELD

        return _claim

    for name in (
        "_verify_loader_subscription",
        "_verify_hunt",
        "_verify_self_monitoring",
        "_verify_hyperdx",
        "_verify_ui_query",
        "_verify_routing_applied",
    ):
        monkeypatch.setattr(post, name, _recorder(name))
    return calls


def test_the_log_query_matches_the_container_name_not_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ServiceName in otel_logs is the fluentd `{{.Name}}` tag, which an override renames."""
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda args, **kwargs: _completed(stdout="accept-dfe-engine\n"),
    )
    post._container_name.cache_clear()

    assert post._container_name("dfe-engine") == "accept-dfe-engine"


def test_a_container_start_is_floored_to_the_second_the_log_driver_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda args, **kwargs: _completed(stdout="2026-09-26T19:29:57.911126595Z\n"),
    )

    started = post._container_started("dfe-loader")

    assert started == int(
        datetime.datetime(2026, 9, 26, 19, 29, 57, tzinfo=datetime.UTC).timestamp()
    )


@pytest.mark.parametrize(
    ("code", "stdout"),
    [(1, ""), (0, "0001-01-01T00:00:00Z\n"), (0, "not a time\n")],
)
def test_a_start_docker_cannot_state_is_none(
    monkeypatch: pytest.MonkeyPatch, code: int, stdout: str
) -> None:
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda args, **kwargs: _completed(code=code, stdout=stdout),
    )

    assert post._container_started("dfe-loader") is None


def _count_log_queries(
    monkeypatch: pytest.MonkeyPatch, started: int | None
) -> list[str]:
    """Run the container-log claim once and return every query it sent."""
    queries: list[str] = []
    monkeypatch.setattr(post, "OTEL_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(post, "_container_name", lambda service: service)
    monkeypatch.setattr(post, "_container_started", lambda name: started)
    monkeypatch.setattr(post, "ch_int", lambda sql: queries.append(sql) or 1)
    assert post._verify_container_logs(database="dfe") == 0
    return queries


def test_a_quiet_service_is_counted_from_its_own_start_not_a_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loader logs at startup and then nothing, so a 300s window ages it out."""
    queries = _count_log_queries(monkeypatch, 1790000000)

    assert len(queries) == len(post.CONTAINER_LOG_SERVICES)
    for sql in queries:
        assert "Timestamp >= toDateTime(1790000000)" in sql
        assert "now() - INTERVAL" not in sql


def test_a_container_with_no_readable_start_falls_back_to_freshness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries = _count_log_queries(monkeypatch, None)

    for sql in queries:
        assert f"now() - INTERVAL {post.OTEL_FRESH_WINDOW_SECONDS} SECOND" in sql


def test_an_unresolvable_service_falls_back_to_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stack that renames nothing, or a compose that cannot answer, still reads."""
    monkeypatch.setattr(
        post.subprocess,
        "run",
        lambda args, **kwargs: _completed(code=1, stdout="", stderr="no such service"),
    )
    post._container_name.cache_clear()

    assert post._container_name("dfe-engine") == "dfe-engine"


# The row each of the hunt's events lands as.
_HUNT_UUIDS = {"matching-000": "u-m0", "other-000": "u-o0", "other-001": "u-o1"}


class _HuntStack:
    """The engine's hunt routes and the ClickHouse reads the hunt claim makes.

    The first window the runner commits ends half a second before the hunt's
    events load, so only a later window scans them: the queued run, or the
    scheduled fire a minute on. `detected` names the events the hunt writes a
    detection for. `orgs` are the orgs the engine already holds, and `org_status`
    is what POST /orgs answers.
    """

    FIRST_WINDOW = int(_Clock.EPOCH)
    SCHEDULED_FIRE = FIRST_WINDOW + 60
    LAST_LOAD_MS = FIRST_WINDOW * 1000 + 500

    def __init__(
        self,
        clock: _Clock,
        *,
        detected: list[str],
        running: bool = True,
        picks_up: bool = True,
        run_status: int = 202,
        orgs: dict[str, dict] | None = None,
        org_status: int = 201,
    ) -> None:
        self.clock = clock
        self.detected = detected
        self.running = running
        self.picks_up = picks_up
        self.run_status = run_status
        self.orgs = dict(orgs or {})
        self.org_status = org_status
        self.org_requests: list[dict] = []
        self.hunt_requests: list[dict] = []
        self.hunts: dict[str, int | None] = {}
        self.rules: list[dict] = []
        self.sent: list[dict] = []
        self.queued: list[int] = []
        self.statements: list[str] = []

    def _last_run(self, name: str) -> int | None:
        last_run = self.hunts[name]
        if last_run is not None and self.clock.time() >= self.SCHEDULED_FIRE:
            return max(last_run, self.SCHEDULED_FIRE)
        return last_run

    def get_json(self, url: str, token: str = "", timeout: int = 30):
        route = url.removeprefix(post.ENGINE_NETWORK_BASE)
        if route == "/hunts/status":
            return 200, {"running": self.running, "runners": int(self.running)}
        if route.startswith("/hunts?search="):
            items = [
                {"name": name, "last_run": self._last_run(name), "run_requested": False}
                for name in self.hunts
            ]
            return 200, {"items": items}
        if route.startswith("/orgs/"):
            org = self.orgs.get(route.removeprefix("/orgs/"))
            return (200, org) if org is not None else (404, {})
        name = route.removeprefix("/hunts/")
        return (200, {"name": name}) if name in self.hunts else (404, {})

    def post_json(self, url: str, payload: dict, token: str = "", timeout: int = 30):
        route = url.removeprefix(post.ENGINE_NETWORK_BASE)
        if route == "/auth/login":
            return 200, {"access_token": "t"}
        if route == "/orgs":
            self.org_requests.append(payload)
            if self.org_status != 201:
                return self.org_status, {"detail": {"code": "conflict"}}
            self.orgs[payload["name"]] = dict(payload)
            return 201, payload
        if route == "/rules":
            self.rules.append(payload)
            stored = {"source_db": "dfe", "source_table": "main"}
            return 201, {"rule": stored, "sql_errors": []}
        if route == "/hunts":
            self.hunt_requests.append(payload)
            self.hunts[payload["name"]] = self.FIRST_WINDOW if self.picks_up else None
            return 201, payload
        name = route.removeprefix("/hunts/").removesuffix("/run")
        if self.run_status != 202:
            return self.run_status, {"detail": "not implemented"}
        fire = int(self.clock.time())
        self.queued.append(fire)
        self.hunts[name] = fire
        return 202, {"queued": True, "requested_fire": fire, "poll_seconds": 15.0}

    def delete(self, url: str, token: str = "", timeout: int = 10) -> int:
        name = url.rsplit("/", 1)[-1]
        if "/orgs/" in url:
            self.orgs.pop(name, None)
        else:
            self.hunts.pop(name, None)
        return 204

    def delete_json(
        self,
        url: str,
        token: str = "",
        timeout: int = 10,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, object]:
        return self.delete(url, token, timeout), ""

    def ingest(self, url: str, body: str, *args, **kwargs) -> int:
        self.sent.append(json.loads(body))
        return 200

    def query(self, sql: str) -> str:
        if "toUnixTimestamp64Milli" in sql:
            return str(self.LAST_LOAD_MS)
        if "matched_uuid" in sql:
            rule = self.rules[-1]["name"]
            return "".join(f"{_HUNT_UUIDS[e]}\t{rule}\thigh\n" for e in self.detected)
        return "".join(f"{uuid}\t{label}\n" for label, uuid in _HUNT_UUIDS.items())

    def count(self, sql: str) -> int:
        """Count the detections or the hunt's events, until a delete of that table lands."""
        table = sql.split(" FROM ", 1)[1].split()[0]
        if any(
            statement.startswith(f"DELETE FROM {table} ")
            for statement in self.statements
        ):
            return 0
        if table == f"dfe.{post.HUNT_TARGET_TABLE}":
            return len(self.detected)
        return len(self.sent)

    def execute(self, sql: str, *, timeout: int) -> tuple[bool, str]:
        self.statements.append(sql)
        return True, ""

    def deleted_from(self) -> list[str]:
        """The table each DELETE named, in order."""
        return [sql.split()[2] for sql in self.statements if sql.startswith("DELETE")]


def _hunt_stack(monkeypatch: pytest.MonkeyPatch, **kwargs) -> _HuntStack:
    """Serve the hunt claim from a stand-in stack, on a clock only its sleeps move."""
    clock = _Clock()
    monkeypatch.setattr(_pipeline, "time", clock)
    monkeypatch.setattr(post, "time", clock)
    stack = _HuntStack(clock, **kwargs)
    monkeypatch.setattr(post, "_resolved_services", lambda: list(post.HUNT_SERVICES))
    monkeypatch.setattr(post, "_api_get_json", stack.get_json)
    monkeypatch.setattr(post, "_api_post_json", stack.post_json)
    monkeypatch.setattr(post, "_api_delete", stack.delete)
    monkeypatch.setattr(post, "_api_delete_json", stack.delete_json)
    monkeypatch.setattr(post, "http_post", stack.ingest)
    monkeypatch.setattr(post, "ch_query", stack.query)
    monkeypatch.setattr(post, "ch_int", stack.count)
    monkeypatch.setattr(post, "ch_execute", stack.execute)
    monkeypatch.setenv(post.ADMIN_PASSWORD_KEY, "a-password")
    return stack


def _hunt_claim() -> post.Claim:
    return post._verify_hunt(
        database="dfe", ingest_url="http://ingest/ingest", marker="m", table="main"
    )


def test_the_hunt_claim_holds_on_exactly_the_matching_event(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stack = _hunt_stack(monkeypatch, detected=["matching-000"])

    assert _hunt_claim() == post.HELD
    assert len(stack.queued) == 1
    assert stack.hunts == {}
    assert stack.deleted_from() == ["dfe.main", f"dfe.{post.HUNT_TARGET_TABLE}"]
    assert "'m-hunt'" in stack.statements[0]
    assert "hunt_name = 'm-hunt'" in stack.statements[1]
    assert "set by the queued run" in capsys.readouterr().err


def test_the_hunt_runs_for_an_org_it_makes_and_removes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine refuses a hunt for an org it does not hold."""
    stack = _hunt_stack(monkeypatch, detected=["matching-000"])

    assert _hunt_claim() == post.HELD
    assert stack.org_requests == [post._detection.org_request(name=post.HUNT_CUSTOMER)]
    assert [request["customers"] for request in stack.hunt_requests] == [
        [post.HUNT_CUSTOMER]
    ]
    assert {event["_org_id"] for event in stack.sent} == {post.HUNT_CUSTOMER}
    assert stack.orgs == {}


def test_an_org_the_engine_holds_is_read_for_its_tenant_and_left_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = {
        post.HUNT_CUSTOMER: {
            "name": post.HUNT_CUSTOMER,
            "display_name": "Default",
            "org_ids": ["acme"],
        }
    }
    stack = _hunt_stack(monkeypatch, detected=["matching-000"], orgs=held)

    assert _hunt_claim() == post.HELD
    assert stack.org_requests == []
    assert {event["_org_id"] for event in stack.sent} == {"acme"}
    assert stack.orgs == held


def test_an_org_the_engine_will_not_make_fails_before_any_rule(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stack = _hunt_stack(monkeypatch, detected=[], org_status=409)

    assert _hunt_claim() == post.Claim(asserted=True, failed=1)
    assert "POST /orgs returned HTTP 409" in capsys.readouterr().err
    assert stack.rules == []
    assert stack.hunt_requests == []


def test_the_hunt_reads_only_its_own_events_not_the_ingest_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The console claim counts the ingest marker's rows, so the hunt's carry their own."""
    stack = _hunt_stack(monkeypatch, detected=["matching-000"])

    _hunt_claim()

    assert "= 'm-hunt'" in stack.rules[0]["user_sql"]
    assert {event["_tags"]["marker"] for event in stack.sent} == {"m-hunt"}
    assert len(stack.sent) == sum(len(events) for events in post.HUNT_EVENTS.values())


def test_a_detected_near_miss_fails_the_hunt_claim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An over-broad rule: every failed login, root or not."""
    stack = _hunt_stack(monkeypatch, detected=["matching-000", "other-000"])

    assert _hunt_claim() == post.Claim(asserted=True, failed=1)
    assert (
        "events the rule must not match were detected: other-000"
        in capsys.readouterr().err
    )
    assert stack.deleted_from() == ["dfe.main", f"dfe.{post.HUNT_TARGET_TABLE}"]


def test_a_missed_matching_event_fails_the_hunt_claim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _hunt_stack(monkeypatch, detected=[])

    assert _hunt_claim() == post.Claim(asserted=True, failed=1)
    assert "matching events with no detection: matching-000" in capsys.readouterr().err


def test_a_run_now_that_does_not_queue_fails_and_the_schedule_is_still_judged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _hunt_stack(monkeypatch, detected=["matching-000"], run_status=501)

    assert _hunt_claim() == post.Claim(asserted=True, failed=1)
    err = capsys.readouterr().err
    assert "POST /hunts/m-hunt/run returned HTTP 501" in err
    assert "set by a scheduled fire" in err
    assert "holds exactly the 1 matching event(s)" in err


def test_a_hunt_the_runner_never_takes_up_fails_the_claim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stack = _hunt_stack(monkeypatch, detected=[], picks_up=False)

    assert _hunt_claim() == post.Claim(asserted=True, failed=1)
    assert "the runner committed no window for 'm-hunt'" in capsys.readouterr().err
    assert stack.sent == []
    assert stack.hunts == {}
    assert stack.statements == []


def test_no_live_runner_fails_the_claim_before_anything_is_created(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stack = _hunt_stack(monkeypatch, detected=[], running=False)

    assert _hunt_claim() == post.Claim(asserted=True, failed=1)
    assert "reported no live hunt runner" in capsys.readouterr().err
    assert stack.rules == []


def test_the_hunt_events_carry_a_match_and_near_misses() -> None:
    """Without both sets the verdict cannot tell an exact rule from an over-broad one."""
    assert post.HUNT_EVENTS[post._detection.MATCHING]
    assert post.HUNT_EVENTS[post._detection.OTHER]


_RUNNER_PASSWORD_KEY = "DFE_HUNT_RUNNER_CLICKHOUSE_PASSWORD"


def _only_the_runner_password_in_play(
    monkeypatch: pytest.MonkeyPatch, services: list[str]
) -> None:
    """The bundled ClickHouse with its admin password set, every env/<component>.env secret minted and these services running."""
    monkeypatch.setattr(post, "_resolved_services", lambda: services)
    monkeypatch.delenv("CLICKHOUSE_HOST", raising=False)
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "aMintedAdminValue123")
    # Minted into .env, which a clean checkout does not have
    monkeypatch.setenv("DFE_ENGINE_API_JWT_SECRET", "aMintedSigningValue123")
    _mint_env_file_secrets()


def test_an_unset_hunt_runner_password_fails_the_self_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty leaves dfe_hunt_runner on a password the engine mints and the runner never sees."""
    _only_the_runner_password_in_play(monkeypatch, ["dfe-engine", "dfe-hunt-runner"])
    monkeypatch.delenv(_RUNNER_PASSWORD_KEY, raising=False)

    assert [name for name, _value in post._weak_secrets()] == [_RUNNER_PASSWORD_KEY]


def test_a_minted_hunt_runner_password_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _only_the_runner_password_in_play(monkeypatch, ["dfe-engine", "dfe-hunt-runner"])
    monkeypatch.setenv(_RUNNER_PASSWORD_KEY, "aMintedRunnerValue123")

    assert post._weak_secrets() == []


def test_a_stack_without_the_runner_needs_no_runner_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _only_the_runner_password_in_play(monkeypatch, ["dfe-engine"])
    monkeypatch.delenv(_RUNNER_PASSWORD_KEY, raising=False)

    assert post._weak_secrets() == []


# Each app's own ClickHouse password and the service that connects with it.
_APP_PASSWORDS = {
    "DFE_LOADER_CLICKHOUSE_PASSWORD": "dfe-loader",
    "DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD": "otel-collector",
    "DFE_QUERY_READER_CLICKHOUSE_PASSWORD": "dfe-hyperdx",
}


def _mint_env_file_secrets(*, skip: str = "") -> None:
    """Write every env/<component>.env secret `make init` mints, but `skip`, into the throwaway env/."""
    _common.ENV_DIR.mkdir(exist_ok=True)
    for name, keys in init.GENERATED_SECRETS.items():
        if name == ".env":
            continue
        (_common.ENV_DIR / name).write_text(
            "".join(f"{key}=aMintedOtherValue123\n" for key in keys if key != skip),
            encoding="utf-8",
            newline="\n",
        )


def _only_this_app_password_in_play(
    monkeypatch: pytest.MonkeyPatch, key: str, service: str
) -> None:
    """Every other secret the service's run checks is minted, so only `key` can fail."""
    _only_the_runner_password_in_play(monkeypatch, ["dfe-engine", service])
    for other in post.WEAK_SECRET_DEFAULTS:
        monkeypatch.setenv(other, "aMintedOtherValue123")


# Each env/<component>.env secret POST enforces and the service that reads it
_ENV_FILE_SECRETS = {
    "EXPRESS_SESSION_SECRET": "dfe-hyperdx",
    "NEXTAUTH_SECRET": "dfe-ui",
    "TOKEN_ENCRYPTION_KEY": "dfe-hyperdx",
}


@pytest.mark.parametrize(("key", "service"), sorted(_ENV_FILE_SECRETS.items()))
def test_an_env_file_secret_is_read_from_its_file_not_the_environment(
    monkeypatch: pytest.MonkeyPatch, key: str, service: str
) -> None:
    _only_this_app_password_in_play(
        key="HYPERDX_DOCUMENTDB_PASSWORD", monkeypatch=monkeypatch, service=service
    )
    _mint_env_file_secrets(skip=key)

    assert [name for name, _value in post._weak_secrets()] == [key]


@pytest.mark.parametrize(("key", "service"), sorted(_ENV_FILE_SECRETS.items()))
def test_a_minted_env_file_secret_passes(
    monkeypatch: pytest.MonkeyPatch, key: str, service: str
) -> None:
    _only_this_app_password_in_play(
        key="HYPERDX_DOCUMENTDB_PASSWORD", monkeypatch=monkeypatch, service=service
    )

    assert post._weak_secrets() == []


def test_the_engines_published_jwt_placeholder_fails_the_self_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _only_the_runner_password_in_play(monkeypatch, ["dfe-engine"])
    monkeypatch.setenv(
        "DFE_ENGINE_API_JWT_SECRET", "dev-secret-key-change-in-production"
    )

    assert post._weak_secrets() == [
        ("DFE_ENGINE_API_JWT_SECRET", "dev-secret-key-change-in-production")
    ]


@pytest.mark.parametrize(("key", "service"), sorted(_APP_PASSWORDS.items()))
def test_an_unset_app_password_fails_the_self_test(
    monkeypatch: pytest.MonkeyPatch, key: str, service: str
) -> None:
    """Empty leaves the app's user on a password the engine mints and the app never sees."""
    _only_this_app_password_in_play(monkeypatch, key, service)
    monkeypatch.delenv(key, raising=False)

    assert [name for name, _value in post._weak_secrets()] == [key]


@pytest.mark.parametrize(("key", "service"), sorted(_APP_PASSWORDS.items()))
def test_a_minted_app_password_passes(
    monkeypatch: pytest.MonkeyPatch, key: str, service: str
) -> None:
    _only_this_app_password_in_play(monkeypatch, key, service)
    monkeypatch.setenv(key, "aMintedAppValue123")

    assert post._weak_secrets() == []


# ClickHouse 26.3's answer to a lightweight DELETE on a table with a projection.
_PROJECTION_REFUSAL = (
    "Code: 344. DB::Exception: DELETE query is not allowed for table dfe.main "
    "because as it has projections and setting lightweight_mutation_projection_mode "
    "is set to THROW. User should change lightweight_mutation_projection_mode OR "
    "drop all the projections manually before running the query. "
    "(SUPPORT_IS_DISABLED) (version 26.3.42.3 (official build))"
)


class _ClickHouse:
    """A stand-in ClickHouse whose marked rows go once a delete is accepted and lands."""

    def __init__(
        self, *, refuse_lightweight: str = "", rows: int = 3, deletes_land: bool = True
    ) -> None:
        self.refuse_lightweight = refuse_lightweight
        self.rows = rows
        self.deletes_land = deletes_land
        self.statements: list[str] = []

    def execute(self, sql: str, *, timeout: int) -> tuple[bool, str]:
        self.statements.append(sql)
        if sql.startswith("DELETE") and self.refuse_lightweight:
            return False, self.refuse_lightweight
        if self.deletes_land:
            self.rows = 0
        return True, ""

    def count(self, sql: str, **kwargs) -> int:
        return self.rows


def _stub_clickhouse(monkeypatch: pytest.MonkeyPatch, clickhouse: _ClickHouse) -> None:
    monkeypatch.setattr(post, "ch_execute", clickhouse.execute)
    monkeypatch.setattr(post, "ch_int", clickhouse.count)
    monkeypatch.setattr(post, "ch_query", lambda sql: "")
    monkeypatch.setattr(post, "CLEANUP_TIMEOUT_SECONDS", 0.0)


def test_a_table_with_projections_is_cleaned_by_a_mutation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    clickhouse = _ClickHouse(refuse_lightweight=_PROJECTION_REFUSAL)
    _stub_clickhouse(monkeypatch, clickhouse)

    post._cleanup("dfe", "main", "post-1-abcd")

    assert [sql.split()[0] for sql in clickhouse.statements] == ["DELETE", "ALTER"]
    assert clickhouse.statements[1].startswith("ALTER TABLE dfe.main DELETE WHERE ")
    assert "'post-1-abcd'" in clickhouse.statements[1]
    assert "by mutation" in capsys.readouterr().err


def test_a_table_without_projections_takes_the_lightweight_delete(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    clickhouse = _ClickHouse()
    _stub_clickhouse(monkeypatch, clickhouse)

    post._cleanup("dfe", "main", "post-1-abcd")

    assert len(clickhouse.statements) == 1
    assert clickhouse.statements[0].startswith("DELETE FROM dfe.main WHERE ")
    assert "by lightweight DELETE" in capsys.readouterr().err


def test_any_other_refusal_is_reported_and_not_retried_as_a_mutation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    clickhouse = _ClickHouse(
        refuse_lightweight="Code: 497. DB::Exception: default: Not enough privileges."
    )
    _stub_clickhouse(monkeypatch, clickhouse)

    post._cleanup("dfe", "main", "post-1-abcd")

    assert len(clickhouse.statements) == 1
    assert "Not enough privileges" in capsys.readouterr().err


def test_rows_still_there_at_the_deadline_are_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    clickhouse = _ClickHouse(refuse_lightweight=_PROJECTION_REFUSAL, deletes_land=False)
    _stub_clickhouse(monkeypatch, clickhouse)

    post._cleanup("dfe", "main", "post-1-abcd")

    assert "3 synthetic row(s) tagged 'post-1-abcd' remain" in capsys.readouterr().err


def test_no_marked_row_means_nothing_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clickhouse = _ClickHouse(rows=0)
    _stub_clickhouse(monkeypatch, clickhouse)

    post._cleanup("dfe", "main", "post-1-abcd")

    assert clickhouse.statements == []


@pytest.mark.usefixtures("dotenv")
def test_the_rows_are_deleted_after_the_console_reads_them_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_claims(monkeypatch)
    _stub_main(monkeypatch)
    monkeypatch.setattr(
        post,
        "_ingest_target",
        lambda *, table: ("dfe-receiver", "http://ingest/ingest"),
    )
    monkeypatch.setattr(post, "_cleanup", lambda *args: calls.append("_cleanup"))

    assert post.main() == 0
    assert calls[-1] == "_cleanup"
    assert calls.index("_verify_ui_query") < calls.index("_cleanup")


# A name of the shape the routing claim gives its own source.
_ROUTED = "postroute1a2b3c4d"


def _stub_routed_removal(
    monkeypatch: pytest.MonkeyPatch, delete
) -> tuple[list[tuple[str, int]], list[str]]:
    """Record each source DELETE (url, timeout) and each ClickHouse statement."""
    deletes: list[tuple[str, int]] = []
    statements: list[str] = []

    def _delete(url: str, token: str = "", timeout: int = 10) -> int:
        deletes.append((url, timeout))
        return delete()

    def _execute(sql: str, *, timeout: int) -> tuple[bool, str]:
        statements.append(sql)
        return True, ""

    monkeypatch.setattr(post, "_api_delete", _delete)
    monkeypatch.setattr(post, "ch_execute", _execute)
    # A quiet table, so no case reaches a ClickHouse on the test host.
    monkeypatch.setattr(post, "ch_query", lambda sql: "0")
    return deletes, statements


@pytest.mark.parametrize("status", [204, 404])
def test_the_routing_table_is_dropped_once_its_source_is_gone(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    deletes, statements = _stub_routed_removal(monkeypatch, lambda: status)

    post._remove_routed_source(
        base="http://engine/api/v1", database="dfe", name=_ROUTED, token="t"
    )

    assert deletes == [
        (
            f"http://engine/api/v1/sources/{_ROUTED}",
            post.ROUTING_DELETE_TIMEOUT_SECONDS,
        )
    ]
    assert statements == ["DROP TABLE IF EXISTS dfe.postroute1a2b3c4d SYNC"]


@pytest.mark.parametrize(
    ("answers", "timeout", "probes", "noted"),
    [(["3", "1", "0"], 60, 3, False), (["2"] * 50, 0.05, None, True)],
    ids=["waits-for-quiet", "drops-after-timeout"],
)
def test_the_drop_waits_until_the_loader_stops_writing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    answers: list[str],
    timeout: float,
    probes: int | None,
    noted: bool,
) -> None:
    _, statements = _stub_routed_removal(monkeypatch, lambda: 204)
    asked: list[str] = []
    flushes: list[str] = []
    replies = iter(answers)

    def answer(sql: str) -> str:
        if sql == "SYSTEM FLUSH LOGS":
            flushes.append(sql)
            return ""
        asked.append(sql)
        return next(replies, "2")

    monkeypatch.setattr(post, "ch_query", answer)
    monkeypatch.setattr(post.time, "sleep", lambda _s: None)
    monkeypatch.setattr(post, "ROUTING_QUIET_TIMEOUT_SECONDS", timeout)

    post._remove_routed_source(
        base="http://engine/api/v1", database="dfe", name=_ROUTED, token="t"
    )

    assert statements == ["DROP TABLE IF EXISTS dfe.postroute1a2b3c4d SYNC"]
    assert f"has(tables, 'dfe.{_ROUTED}')" in asked[0]
    assert "'AsyncInsertFlush'" in asked[0]
    assert len(flushes) == len(asked)
    if probes is not None:
        assert len(asked) == probes
    assert ("still took inserts" in capsys.readouterr().err) is noted


def test_the_routing_table_stays_while_its_source_remains(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _, statements = _stub_routed_removal(monkeypatch, lambda: 500)

    post._remove_routed_source(
        base="http://engine/api/v1", database="dfe", name=_ROUTED, token="t"
    )

    assert statements == []
    assert f"dfe.{_ROUTED} is kept while its source remains" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize(
    "name", ["main", "postroute", "postroute1a2b3c4dx", "postroute; x"]
)
def test_a_table_this_claim_did_not_name_is_never_dropped(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _, statements = _stub_routed_removal(monkeypatch, lambda: 204)

    post._remove_routed_source(
        base="http://engine/api/v1", database="dfe", name=name, token="t"
    )

    assert statements == []


def test_a_source_delete_with_no_answer_keeps_the_table_and_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _unanswered() -> int:
        raise post.ApiUnreachable("DELETE timed out")

    _, statements = _stub_routed_removal(monkeypatch, _unanswered)

    post._remove_routed_source(
        base="http://engine/api/v1", database="dfe", name=_ROUTED, token="t"
    )

    assert statements == []


def _ago(seconds: float) -> float:
    return datetime.datetime.now(datetime.UTC).timestamp() - seconds


class _RoutingEngine:
    """An engine that already holds an operator's source, recording what POST does.

    `sources` maps each source to the Unix second it was last written, and
    `tables` each table of the routing database to the second its metadata was.
    """

    def __init__(
        self,
        *,
        create_status: int,
        sources: dict[str, float | None] | None = None,
        strays: int = 0,
        tables: dict[str, float] | None = None,
    ) -> None:
        self.create_status = create_status
        self.sources = {"postroute": _ago(7200)} if sources is None else dict(sources)
        self.strays = strays
        self.tables = dict(tables or {})
        self.cleaned: list[tuple[str, list[str]]] = []
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.deploy_limits: list[int] = []
        self.statements: list[str] = []
        # The write the engine takes and never answers: its url suffix and the error the caller sees
        self.unanswered: tuple[str, Exception] | None = None

    def cleanup(self, database: str, table: str, marker: str) -> None:
        """Record the table cleaned and the sources already deleted by then."""
        self.cleaned.append((table, list(self.deleted)))

    def marker_count(self, *, database: str, marker: str, table: str) -> int:
        """The routing posts the loader wrote to the catch-all table."""
        return self.strays if table == "main" else 0

    def get_json(self, url: str, token: str = "", timeout: int = 30):
        items = [
            {
                "name": name,
                "updated_at": ""
                if written is None
                else datetime.datetime.fromtimestamp(written, datetime.UTC).isoformat(),
            }
            for name, written in self.sources.items()
        ]
        return 200, {"items": items}

    def query(self, sql: str, **kwargs) -> str:
        if "system.query_log" in sql:
            return "0"
        return "\n".join(f"{name}\t{int(at)}" for name, at in self.tables.items())

    def post_json(self, url: str, payload: dict, token: str = "", timeout: int = 30):
        if url.endswith("/deploy"):
            self.deploy_limits.append(timeout)
            self._drop_answer(url)
            return 200, {"applied": True}
        if payload["source"] in self.sources:
            return 409, {"detail": {"code": "conflict"}}
        if self.create_status not in (201, 202):
            return self.create_status, {"detail": {"code": "validation_error"}}
        self.sources[payload["source"]] = _ago(0)
        self.created.append(payload["source"])
        self._drop_answer(url)
        return self.create_status, {"source": payload["source"]}

    def _drop_answer(self, url: str) -> None:
        if self.unanswered and url.endswith(self.unanswered[0]):
            raise self.unanswered[1]

    def delete(self, url: str, token: str = "", timeout: int = 10) -> int:
        name = url.rsplit("/", 1)[-1]
        self.deleted.append(name)
        self.sources.pop(name, None)
        return 204

    def execute(self, sql: str, *, timeout: int) -> tuple[bool, str]:
        self.statements.append(sql)
        return True, ""


def _routing_engine(
    monkeypatch: pytest.MonkeyPatch, *, create_status: int = 201, **state
) -> _RoutingEngine:
    def app_config_dir(*, key: str) -> str:
        return "/etc/dfe/apps"

    def landed(
        *, base: str, catch_all: str, database: str, marker: str, name: str, token: str
    ) -> int:
        return 0

    def routing_services() -> list[str]:
        return list(post.ROUTING_SERVICES)

    engine = _RoutingEngine(create_status=create_status, **state)
    monkeypatch.setattr(post, "_cleanup", engine.cleanup)
    monkeypatch.setattr(post, "ch_marker_count", engine.marker_count)
    monkeypatch.setattr(post, "_api_get_json", engine.get_json)
    monkeypatch.setattr(post, "ch_query", engine.query)
    monkeypatch.setattr(post, "_profile_mk_value", app_config_dir)
    monkeypatch.setattr(post, "_resolved_services", routing_services)
    monkeypatch.setattr(post, "login", _logged_in)
    monkeypatch.setattr(post, "_api_post_json", engine.post_json)
    monkeypatch.setattr(post, "_api_delete", engine.delete)
    monkeypatch.setattr(post, "ch_execute", engine.execute)
    monkeypatch.setattr(post, "_await_routed_row", landed)
    return engine


@pytest.mark.parametrize(
    ("create_status", "failed"),
    [
        pytest.param(201, 0, id="created"),
        pytest.param(202, 1, id="stored-apps-behind"),
        pytest.param(422, 1, id="refused"),
    ],
)
def test_the_routing_claim_removes_only_the_source_it_created(
    monkeypatch: pytest.MonkeyPatch, create_status: int, failed: int
) -> None:
    engine = _routing_engine(monkeypatch, create_status=create_status)

    claim = post._verify_routing_applied(catch_all="main", database="dfe")

    assert claim.failed == failed
    assert "postroute" in engine.sources
    assert engine.deleted == engine.created
    dropped = [sql.removesuffix(" SYNC").rsplit(" ", 1)[1] for sql in engine.statements]
    assert dropped == [f"dfe.{name}" for name in engine.created]


@pytest.mark.parametrize(
    "unanswered",
    [
        pytest.param(
            ("/sources", post.ApiUnreachable("POST timed out")), id="create-unreachable"
        ),
        pytest.param(
            ("/deploy", post.ApiUnreachable("POST timed out")), id="deploy-unreachable"
        ),
        pytest.param(
            ("/deploy", subprocess.TimeoutExpired("docker", 45)), id="deploy-exec-hung"
        ),
        pytest.param(("/deploy", TimeoutError("timed out")), id="deploy-socket"),
    ],
)
def test_a_routing_write_with_no_answer_fails_and_removes_the_source(
    monkeypatch: pytest.MonkeyPatch, unanswered: tuple[str, Exception]
) -> None:
    engine = _routing_engine(monkeypatch)
    engine.unanswered = unanswered

    claim = post._verify_routing_applied(catch_all="main", database="dfe")

    assert claim.failed == 1
    assert engine.deleted == engine.created
    assert len(engine.created) == 1
    dropped = [sql.removesuffix(" SYNC").rsplit(" ", 1)[1] for sql in engine.statements]
    assert dropped == [f"dfe.{name}" for name in engine.created]


def test_the_self_test_and_the_seed_give_a_deploy_the_same_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _routing_engine(monkeypatch)
    seeded: list[int] = []

    def seed_post(url: str, payload: dict, token: str = "", timeout: int = 30):
        seeded.append(timeout)
        return 200, {"applied": True}

    monkeypatch.setattr(seed, "_api_post_json", seed_post)

    post._verify_routing_applied(catch_all="main", database="dfe")
    seed._deploy(base="http://engine/api/v1", name="syslog", token="t")

    assert engine.deploy_limits == seeded


def test_each_routing_run_makes_a_source_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _routing_engine(monkeypatch)

    post._verify_routing_applied(catch_all="main", database="dfe")
    post._verify_routing_applied(catch_all="main", database="dfe")

    assert len(set(engine.created)) == 2
    assert all(post.ROUTING_SOURCE_PATTERN.fullmatch(n) for n in engine.created)


@pytest.mark.parametrize(
    ("strays", "cleaned"),
    [
        pytest.param(0, False, id="none-in-the-catch-all"),
        pytest.param(1, True, id="one-in-the-catch-all"),
    ],
)
def test_routing_posts_in_the_catch_all_go_once_the_source_has(
    monkeypatch: pytest.MonkeyPatch, strays: int, cleaned: bool
) -> None:
    engine = _routing_engine(monkeypatch, strays=strays)

    post._verify_routing_applied(catch_all="main", database="dfe")

    assert engine.cleaned == ([("main", engine.created)] if cleaned else [])


@pytest.mark.parametrize(
    ("source", "written", "swept"),
    [
        pytest.param("postroute0badf00d", _ago(7200), True, id="stale"),
        pytest.param("postroutecafe0001", _ago(60), False, id="another-run-in-flight"),
        pytest.param("postroute0badf00d", None, False, id="age-unknown"),
        pytest.param("postroute", _ago(7200), False, id="operator-name"),
        pytest.param("postroute0BADF00D", _ago(7200), False, id="not-the-shape"),
    ],
)
def test_a_routing_run_sweeps_only_stale_sources_of_its_own_shape(
    monkeypatch: pytest.MonkeyPatch, source: str, written: float | None, swept: bool
) -> None:
    engine = _routing_engine(monkeypatch, sources={source: written})

    post._verify_routing_applied(catch_all="main", database="dfe")

    assert (source not in engine.sources) == swept
    assert (f"dfe.{source} SYNC" in " ".join(engine.statements)) == swept


@pytest.mark.parametrize(
    ("table", "written", "swept"),
    [
        pytest.param("postroutedeadbeef", _ago(7200), True, id="stale-orphan"),
        pytest.param("postroutedeadbeef", _ago(60), False, id="fresh-orphan"),
        pytest.param("postroute", _ago(7200), False, id="operator-name"),
    ],
)
def test_a_routing_run_drops_only_stale_tables_no_source_holds(
    monkeypatch: pytest.MonkeyPatch, table: str, written: float, swept: bool
) -> None:
    engine = _routing_engine(monkeypatch, sources={}, tables={table: written})

    post._verify_routing_applied(catch_all="main", database="dfe")

    assert (f"dfe.{table} SYNC" in " ".join(engine.statements)) == swept


def test_the_sweep_waits_out_the_longest_a_run_holds_its_source() -> None:
    longest = (
        post._routing_timeout_seconds(bus=True)
        + 2 * post.ROUTING_DELETE_TIMEOUT_SECONDS
    )

    assert post.ROUTING_STALE_AFTER_SECONDS > 2 * longest


def _reported(monkeypatch: pytest.MonkeyPatch, *, names: set[str]) -> list[str]:
    """Answer the metric-name query with `names`, and keep the SQL it was asked."""
    asked: list[str] = []

    def _query(sql: str, **kwargs) -> str:
        asked.append(sql)
        return "\n".join(sorted(names))

    monkeypatch.setattr(post, "ch_query", _query)
    monkeypatch.setattr(post, "_resolved_services", lambda: ["dfe-hunt-runner"])
    return asked


def test_the_runner_is_asked_for_its_own_instruments_in_every_metrics_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _reported(monkeypatch, names=set(post.HUNT_RUNNER_METRICS))

    found = post._otel_reported_metrics(
        database="dfe", service="dfe-hunt-runner", names=post.HUNT_RUNNER_METRICS
    )

    assert found == set(post.HUNT_RUNNER_METRICS)
    assert len(asked) == 1
    for table in post.OTEL_METRICS_TABLES:
        assert f"FROM dfe.{table} WHERE ServiceName = 'dfe-hunt-runner'" in asked[0]
    for name in post.HUNT_RUNNER_METRICS:
        assert f"'{name}'" in asked[0]


def test_a_runner_reporting_both_instruments_holds_the_claim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _reported(monkeypatch, names=set(post.HUNT_RUNNER_METRICS))

    assert post._verify_hunt_runner_metrics(database="dfe") == 0

    assert "PASS  dfe-hunt-runner reports its own metrics" in capsys.readouterr().err


def test_a_runner_missing_an_instrument_fails_and_names_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Chassis metrics under its name are not enough: the hunt instruments are the claim."""
    clock = _Clock()
    monkeypatch.setattr(_pipeline, "time", clock)
    _reported(monkeypatch, names={"dfe_hunt_backlog"})

    assert post._verify_hunt_runner_metrics(database="dfe") == 1

    err = capsys.readouterr().err
    assert "FAIL  nothing in dfe named dfe_hunt_tick_duration_seconds" in err
    assert "dfe_hunt_backlog" not in err.split("FAIL")[1]


def test_a_profile_without_the_runner_is_not_asked_for_its_metrics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = _reported(monkeypatch, names=set())
    monkeypatch.setattr(post, "_resolved_services", lambda: ["dfe-loader"])

    assert post._verify_hunt_runner_metrics(database="dfe") == 0

    assert asked == []
    assert "dfe-hunt-runner is not in the active profile" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("bus", "reported", "failed", "says"),
    [
        (
            True,
            {"kafka.partition.current_offset", "kafka.topic.partitions"},
            0,
            "PASS  Kafka topic metrics are in dfe",
        ),
        (
            True,
            {"kafka.topic.partitions"},
            1,
            "FAIL  nothing in dfe named kafka.partition.current_offset within",
        ),
        (
            True,
            set(),
            1,
            "FAIL  nothing in dfe named kafka.partition.current_offset, kafka.topic.partitions",
        ),
        (False, set(), 0, "this tier has no bus"),
    ],
    ids=["arrived", "offsets-missing", "none", "no-bus"],
)
def test_a_tier_with_a_broker_has_to_report_its_topics(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bus: bool,
    reported: set[str],
    failed: int,
    says: str,
) -> None:
    monkeypatch.setattr(_pipeline, "time", _Clock())
    asked = _reported(monkeypatch, names=reported)
    monkeypatch.setattr(post, "_tier_has_bus", lambda: bus)

    assert post._verify_kafka_metrics(database="dfe") == failed

    assert says in capsys.readouterr().err
    assert bool(asked) is bus
    assert all("ServiceName = 'kafka'" in sql for sql in asked)


def test_missing_topic_metrics_fail_the_self_monitoring_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(post, "_resolved_services", lambda: [post.OTEL_SERVICE])
    monkeypatch.setattr(
        post, "otel_fresh_counts", lambda *_, **__: {"otel_metrics_gauge": 1}
    )
    monkeypatch.setattr(post, "_container_logs_expected", lambda: False)
    monkeypatch.setattr(post, "_verify_service_metrics", lambda **_: 0)
    monkeypatch.setattr(post, "_verify_hunt_runner_metrics", lambda **_: 0)
    monkeypatch.setattr(post, "_verify_kafka_metrics", lambda **_: 1)

    assert post._verify_self_monitoring().failed == 1


@pytest.mark.parametrize(
    ("selected", "started", "expected"),
    [
        pytest.param(
            "",
            None,
            ["dfe-engine", "dfe-loader", "dfe-receiver", "dfe-ui"],
            id="whole-profile",
        ),
        pytest.param(
            "dfe-loader dfe-ui",
            {"dfe-engine", "dfe-loader", "dfe-ui", "clickhouse"},
            ["dfe-engine", "dfe-loader", "dfe-ui"],
            id="subset-and-its-dependencies",
        ),
        pytest.param(
            "dfe-loader dfe-ui",
            None,
            ["dfe-engine", "dfe-loader", "dfe-receiver", "dfe-ui"],
            id="containers-unreadable",
        ),
    ],
)
def test_a_subset_start_scopes_post_to_what_it_started(
    monkeypatch: pytest.MonkeyPatch,
    selected: str,
    started: set[str] | None,
    expected: list[str],
) -> None:
    """`make ci SERVICES=...` starts a subset, and POST waits only on what is there."""
    monkeypatch.setattr(
        post,
        "_profile_services",
        lambda: ["dfe-engine", "dfe-loader", "dfe-receiver", "dfe-ui"],
        raising=False,
    )
    monkeypatch.setattr(post, "_compose_services", lambda: started, raising=False)
    monkeypatch.setenv("DFE_POST_SERVICES", selected)

    assert post._resolved_services() == expected


def test_a_subset_without_the_receiver_has_no_ingest_edge_to_wait_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        post,
        "_profile_services",
        lambda: ["dfe-engine", "dfe-loader", "dfe-receiver"],
        raising=False,
    )
    monkeypatch.setattr(
        post, "_compose_services", lambda: {"dfe-engine", "dfe-loader"}, raising=False
    )
    monkeypatch.setenv("DFE_POST_SERVICES", "dfe-loader")

    with pytest.raises(post.NoIngestComponent):
        post._ingest_target(table="main")


class _CredentialEngine:
    """The engine's credential routes: GET answers `held`, a rotate or mint answers `minted` with `status`.

    With `ask` it answers a write 403 `reauth_required` until the request carries the grant its re-auth route hands out, as an engine that guards ingest credentials does.
    """

    GRANT = {"X-DFE-Reauth": "grant-1"}

    def __init__(
        self,
        *,
        held: int,
        ask: bool = False,
        grant_status: int = 200,
        minted: str = "minted",
        status: int = 201,
    ) -> None:
        self.ask = ask
        self.grant_status = grant_status
        self.held = held
        self.minted = minted
        self.status = status
        self.calls = []

    def _guarded(self, headers: dict[str, str] | None) -> tuple[int, object] | None:
        """The refusal an unguarded write meets, None once the grant is attached."""
        if self.ask and not (self.GRANT.items() <= (headers or {}).items()):
            return 403, {"code": "reauth_required"}
        return None

    def get_json(
        self, *, timeout: int = 30, token: str = "", url: str
    ) -> tuple[int, object]:
        """Answer the credential read with `held`."""
        self.calls.append(("get", url))
        return self.held, {}

    def post_json(
        self,
        url: str,
        payload: dict,
        token: str = "",
        timeout: int = 30,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, object]:
        """Answer a re-auth with a grant, or a rotate with the minted token."""
        self.calls.append(("post", url, payload, headers))
        if url.endswith("/auth/reauth"):
            if self.grant_status != 200:
                return self.grant_status, {"code": "invalid_password"}
            return 200, {"grant": self.GRANT["X-DFE-Reauth"], "expires_in": 600}
        return self._guarded(headers) or (200, {"token": self.minted})

    def put_json(
        self,
        *,
        headers: dict[str, str] | None = None,
        payload: dict,
        timeout: int = 30,
        token: str = "",
        url: str,
    ) -> tuple[int, object]:
        """Answer a mint with `status` and the minted token."""
        self.calls.append(("put", headers, payload))
        guarded = self._guarded(headers)
        if guarded:
            return guarded
        return self.status, (
            {"token": self.minted} if self.status == 201 else {"code": "conflict"}
        )


def _credential_engine(
    *, engine: _CredentialEngine, monkeypatch: pytest.MonkeyPatch, recorded: str
) -> list[str]:
    """Route ingest_token's engine calls to `engine`, with `recorded` in the token file, and return the tokens it records."""

    def held_org(*, base: str, token: str) -> None:
        """Hold the seed org already."""

    def record(*, minted: str) -> None:
        recorded_tokens.append(minted)

    def taken(*, ingest_url: str, minted: str) -> None:
        """Take the token as soon as it is minted."""

    recorded_tokens = []
    monkeypatch.setattr(post, "_api_get_json", engine.get_json)
    monkeypatch.setattr(post, "_api_post_json", engine.post_json)
    monkeypatch.setattr(post, "api_put_json", engine.put_json)
    monkeypatch.setattr(post, "_recorded_ingest_token", lambda: recorded)
    monkeypatch.setattr(post, "_record_ingest_token", record)
    monkeypatch.setattr(post, "_await_ingest_token", taken)
    monkeypatch.setattr(post, "_ensure_ingest_org", held_org)
    return recorded_tokens


class TestIngestToken:
    def test_reuses_the_recorded_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _CredentialEngine(held=200)
        recorded = _credential_engine(
            engine=engine, monkeypatch=monkeypatch, recorded="kept"
        )

        token = _REAL_INGEST_TOKEN(
            base="http://engine.invalid", ingest_url="http://r.invalid", token="t"
        )

        assert (token, recorded, [call[0] for call in engine.calls]) == (
            "kept",
            [],
            ["get"],
        )

    def test_rotates_a_credential_whose_token_was_not_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _CredentialEngine(held=200)
        recorded = _credential_engine(
            engine=engine, monkeypatch=monkeypatch, recorded=""
        )

        token = _REAL_INGEST_TOKEN(
            base="http://engine.invalid", ingest_url="http://r.invalid", token="t"
        )

        assert (token, recorded, engine.calls[-1][1].endswith("/rotate")) == (
            "minted",
            ["minted"],
            True,
        )

    def test_mints_one_bound_to_the_seed_org(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _CredentialEngine(held=404)
        recorded = _credential_engine(
            engine=engine, monkeypatch=monkeypatch, recorded=""
        )

        token = _REAL_INGEST_TOKEN(
            base="http://engine.invalid", ingest_url="http://r.invalid", token="t"
        )

        assert (token, recorded, engine.calls[-1]) == (
            "minted",
            ["minted"],
            (
                "put",
                {"If-None-Match": "*"},
                {"default_org": "acme", "listeners": ["http"], "orgs": ["acme"]},
            ),
        )

    def test_rejects_a_refused_mint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = _CredentialEngine(held=404, status=409)
        _credential_engine(engine=engine, monkeypatch=monkeypatch, recorded="")

        with pytest.raises(
            post.IngestCredentialError, match="was not minted: HTTP 409"
        ):
            _REAL_INGEST_TOKEN(
                base="http://engine.invalid", ingest_url="http://r.invalid", token="t"
            )


class TestIngestTokenReauth:
    """An engine that guards ingest-credential writes gets the caller's password once, only after it asks."""

    @pytest.mark.parametrize(
        ("held", "kinds", "given", "sent"),
        [
            (200, ["get", "post", "post", "post"], "", "pw"),
            (404, ["get", "put", "post", "put"], "", "pw"),
            (200, ["get", "post", "post", "post"], "typed", "typed"),
            (404, ["get", "put", "post", "put"], "typed", "typed"),
        ],
        ids=["rotate", "mint", "rotate-as-another", "mint-as-another"],
    )
    def test_a_write_refused_for_a_grant_is_sent_again_with_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        held: int,
        kinds: list[str],
        given: str,
        sent: str,
    ) -> None:
        engine = _CredentialEngine(held=held, ask=True)
        recorded = _credential_engine(
            engine=engine, monkeypatch=monkeypatch, recorded=""
        )
        monkeypatch.setenv(post.ADMIN_PASSWORD_KEY, "pw")

        token = _REAL_INGEST_TOKEN(
            base="http://engine.invalid",
            ingest_url="http://r.invalid",
            password=given,
            token="t",
        )

        reauth = [call for call in engine.calls if "/auth/reauth" in str(call[1])]
        assert (token, recorded, [call[0] for call in engine.calls]) == (
            "minted",
            ["minted"],
            kinds,
        )
        assert [call[2] for call in reauth] == [
            {"kind": "credential", "password": sent, "target": post.INGEST_CREDENTIAL}
        ]

    @pytest.mark.parametrize(
        ("password", "grant_status", "refusal"),
        [
            ("pw", 403, "HTTP 403: {'code': 'invalid_password'}"),
            ("", 200, "HTTP 403: {'code': 'reauth_required'}"),
        ],
        ids=["wrong-password", "no-password"],
    )
    def test_a_grant_that_cannot_be_earned_fails_the_mint_with_the_refusal(
        self,
        monkeypatch: pytest.MonkeyPatch,
        password: str,
        grant_status: int,
        refusal: str,
    ) -> None:
        engine = _CredentialEngine(held=404, ask=True, grant_status=grant_status)
        _credential_engine(engine=engine, monkeypatch=monkeypatch, recorded="")
        monkeypatch.setenv(post.ADMIN_PASSWORD_KEY, password)

        with pytest.raises(post.IngestCredentialError, match="was not minted") as err:
            _REAL_INGEST_TOKEN(
                base="http://engine.invalid", ingest_url="http://r.invalid", token="t"
            )

        assert refusal in str(err.value)
        assert "pw" not in str(err.value)


class TestRemoveOrganisation:
    """An org delete the engine guards is sent again with the grant it asks for, and a refusal stays visible."""

    @pytest.mark.parametrize(
        ("answers", "expected", "note"),
        [
            ([(204, "")], True, ""),
            ([(403, {"code": "reauth_required"}), (204, "")], True, ""),
            ([(404, "")], True, ""),
            (
                [
                    (403, {"code": "reauth_required"}),
                    (403, {"code": "reauth_required"}),
                ],
                False,
                "(HTTP 403)",
            ),
        ],
        ids=["engine-never-asks", "asks-then-removed", "already-gone", "still-refused"],
    )
    def test_the_delete_follows_the_engines_answer(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        answers: list[tuple[int, object]],
        expected: bool,
        note: str,
    ) -> None:
        seen: list[dict[str, str] | None] = []
        replies = iter(answers)

        def delete(
            url: str,
            token: str = "",
            timeout: int = 10,
            headers: dict[str, str] | None = None,
        ) -> tuple[int, object]:
            seen.append(headers)
            return next(replies)

        def reauth(
            url: str, payload: dict, token: str = "", headers=None
        ) -> tuple[int, object]:
            return 200, {"grant": "g1", "expires_in": 600}

        monkeypatch.setattr(post, "_api_delete_json", delete)
        monkeypatch.setattr(post, "_api_post_json", reauth)
        monkeypatch.setenv(post.ADMIN_PASSWORD_KEY, "pw")

        removed = post._remove(
            "http://engine.invalid/api/v1/orgs/e2e",
            base="http://engine.invalid/api/v1",
            grant_kind="org",
            kind="organisation",
            name="e2e",
            token="t",
        )

        assert removed is expected
        assert note in capsys.readouterr().err
        assert seen == [None, *([{"X-DFE-Reauth": "g1"}] * (len(answers) - 1))]


class TestIngestTokenFile:
    def test_round_trips_and_is_owner_only(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        token_file = tmp_path / ".tmp" / "ingest-token"
        monkeypatch.setattr(post, "INGEST_TOKEN_FILE", token_file)

        absent = post._recorded_ingest_token()
        post._record_ingest_token(minted="first")
        post._record_ingest_token(minted="second")

        assert (absent, post._recorded_ingest_token()) == ("", "second")
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert [path.name for path in token_file.parent.iterdir()] == ["ingest-token"]


class TestAwaitIngestToken:
    def test_returns_once_the_receiver_takes_the_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def authenticating(*, body: bytes, timeout: int, token: str, url: str) -> int:
            return 401 if token == "not-a-token" else 400

        monkeypatch.setattr(post, "http_post", authenticating)

        post._await_ingest_token(ingest_url="http://r.invalid", minted="minted")

    def test_restarts_a_receiver_that_takes_any_token_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def receiver(*, body: bytes, timeout: int, token: str, url: str) -> int:
            if restarts == [1] and not (answered):
                answered.append(1)
                raise ConnectionResetError("restarting")
            if restarts and token == "not-a-token":
                return 401
            return 400

        def restart() -> None:
            restarts.append(1)

        def no_wait(seconds: float) -> None:
            """Skip the wait between probes."""

        answered = []
        restarts = []
        monkeypatch.setattr(post, "http_post", receiver)
        monkeypatch.setattr(post, "_restart_receiver", restart)
        monkeypatch.setattr(post.time, "sleep", no_wait)

        post._await_ingest_token(ingest_url="http://r.invalid", minted="minted")

        assert (restarts, answered) == ([1], [1])

    def test_rejects_a_receiver_that_never_takes_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refusing(*, body: bytes, timeout: int, token: str, url: str) -> int:
            return 401

        monkeypatch.setattr(post, "http_post", refusing)
        monkeypatch.setattr(post, "INGEST_TOKEN_WAIT_SECONDS", 0.0)

        with pytest.raises(
            post.IngestCredentialError, match="did not take ingest credential"
        ):
            post._await_ingest_token(ingest_url="http://r.invalid", minted="minted")

    def test_a_failed_receiver_restart_leaves_the_recorded_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def bearer(**_: object) -> str:
            post._restart_receiver()
            return "minted"

        docker = tmp_path / "docker"
        docker.write_text(
            '#!/bin/sh\nif [ "$1" = compose ]; then echo 0123456789ab; exit 0; fi\n'
            "echo no such container >&2\nexit 1\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        monkeypatch.setattr(post, "_ingest_bearer", bearer)
        monkeypatch.setattr(post, "_recorded_ingest_token", lambda: "kept")

        with pytest.raises(post.IngestCredentialError, match="no such container"):
            post._restart_receiver()
        assert post._upgrade_bearer(base="http://e", ingest_url="http://r") == "kept"


class IngestBearerCase(TypedDict):
    """The engine session, the token file's token and the bearer the marked events go with."""

    expected: str
    recorded: str
    session: post.Login


_NO_SESSION = post.Login(
    fault="no password for 'admin' is set", status=0, token="", username="admin"
)

INGEST_BEARER_CASES = [
    pytest.param(
        IngestBearerCase(
            expected="ingest-token",
            recorded="kept",
            session=post.Login(fault="", status=200, token="t", username="admin"),
        ),
        id="session-goes-through-the-engine",
    ),
    pytest.param(
        IngestBearerCase(expected="kept", recorded="kept", session=_NO_SESSION),
        id="no-session-sends-the-recorded-token",
    ),
    pytest.param(
        IngestBearerCase(expected="", recorded="", session=_NO_SESSION),
        id="no-session-and-none-recorded-sends-none",
    ),
]


class TestIngestBearer:
    @pytest.mark.parametrize("case", INGEST_BEARER_CASES)
    def test_matches_expected(
        self, monkeypatch: pytest.MonkeyPatch, case: IngestBearerCase
    ) -> None:
        def logged(*, base: str) -> post.Login:
            return case["session"]

        monkeypatch.setattr(post, "_recorded_ingest_token", lambda: case["recorded"])
        monkeypatch.setattr(post, "login", logged)

        bearer = post._ingest_bearer(
            base="http://engine.invalid", ingest_url="http://r.invalid"
        )

        assert bearer == case["expected"]


@pytest.mark.parametrize(
    ("listing", "restarted"),
    [
        pytest.param("echo 0123456789ab", ["restart 0123456789ab"], id="ours"),
        pytest.param("", [], id="none-in-this-project"),
        pytest.param("exit 1", [], id="compose-cannot-say"),
    ],
)
def test_only_this_projects_receiver_is_restarted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, listing: str, restarted: list[str]
) -> None:
    calls = tmp_path / "docker.log"
    docker = tmp_path / "docker"
    docker.write_text(
        f'#!/bin/sh\necho "$@" >> "{calls}"\nif [ "$1" = compose ]; then\n:\n{listing}\nfi\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    if restarted:
        post._restart_receiver()
    else:
        with pytest.raises(post.IngestCredentialError, match="was not restarted"):
            post._restart_receiver()

    asked, *ran = calls.read_text(encoding="utf-8").splitlines()
    assert asked.startswith("compose ps ") and asked.endswith(" dfe-receiver")
    assert ran == restarted
