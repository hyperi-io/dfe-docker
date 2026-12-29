#  Project:      dfe-docker
#  File:         tests/test_seed.py
#  Purpose:      Assert the seed files hold together and how the seeder reads the engine's answers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on the seed set that need no stack: its files, their references to each other, the seeder's reading of the engine's answers and the passwords it records for the accounts it creates."""

import json
import re
import stat
import string
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TypedDict

import pytest

import _common
import init
import seed

# The key `make accounts` records the `ops` seed account's password under
_OPS_KEY = "DFE_SEED_ACCOUNT_OPS_PASSWORD"

# The credential rule dfe-engine applies to a fetcher config (source/models.py), so a seed file it would refuse fails here first.
_CREDENTIAL_FRAGMENTS = ("password", "secret", "token")
_CREDENTIAL_KEYS = frozenset(
    {
        "access_key_id",
        "account_key",
        "api_key",
        "client_secret",
        "integration_key",
        "private_key",
        "secret_access_key",
        "secret_key",
        "token",
    }
)
_CREDENTIAL_REFERENCES = ("bao:", "env:", "file:", "openbao:", "vault:")
# A rule names the table it reads as `FROM <database>.<table>`, quoted in backticks when the source name carries a `-`.
_FROM_TABLE = re.compile(r"\bFROM\s+(\w+)\.(?:`([\w-]+)`|(\w+)\b)")
# The starter GuardDuty rule's threshold, which the fake findings sit either side of.
_SEVERITY_FLOOR = re.compile(r"\bseverity\s*>=\s*(\d+(?:\.\d+)?)")


class ActionCase(TypedDict):
    """One status a GET can answer and what the seeder does about it."""

    expected: str
    status: int


class DeployFaultCase(TypedDict):
    """One deploy answer and whether the seeder reads its source as live."""

    answer: object
    live: bool
    status: int


class DeployedCase(TypedDict):
    """One GET /sources/{name} body and whether it names a deployed version."""

    body: object
    expected: bool


class HuntTableCase(TypedDict):
    """One hunt body and the database and table the seeder reads from it."""

    body: dict
    expected: tuple[str, str]


class RefusalCase(TypedDict):
    """One refused login and the fault the seeder reports for it."""

    expected: str
    prompted: bool
    status: int


class SkipReasonCase(TypedDict):
    """One seed object, the per-source apps the profile runs and why the seeder leaves the object alone."""

    body: dict
    expected: str
    kind: str
    per_source_apps: list[str]


_ADMIN_401 = "refused; DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD in env/engine.env is not the bootstrap admin's current password, so set it to that and run this again"
_ADMIN_UNSET = "refused; set DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD in env/engine.env, which `make init` generates"
_FETCHER = "dfe-fetcher"
_FETCHER_BODY = {"fetcher": {"source_type": "aws"}, "source": "aws-guardduty"}
_FETCHER_VRL_BODY = {
    "fetcher": {"source_type": "okta"},
    "source": "okta-audit",
    "transform": {"engine": "vrl"},
}
_NO_FETCHER = "this profile sets no fetcher_enabled: true, so no dfe-fetcher runs it"
_NO_VRL = (
    "this profile sets no transform_vrl_enabled: true, so no dfe-transform-vrl runs it"
)
_VRL = "dfe-transform-vrl"
_VRL_BODY = {
    "match": {"field": "_source"},
    "source": "filebeat",
    "transform": {"engine": "vrl"},
}
_PROMPTED_401 = "refused; log in as an account that can write what this target seeds, with its current password"
_RECEIVER_BODY = {"match": {"field": "_source"}, "source": "syslog"}

ACTION_CASES = [
    ActionCase(expected="exists", status=200),
    ActionCase(expected="create", status=404),
    ActionCase(expected="fault", status=401),
    ActionCase(expected="fault", status=409),
    ActionCase(expected="fault", status=500),
]
DEPLOY_FAULT_CASES = [
    DeployFaultCase(answer={"applied": True}, live=True, status=200),
    DeployFaultCase(
        answer={"applied": True, "apps_sync_error": "overlay"}, live=True, status=200
    ),
    DeployFaultCase(
        answer={"applied": True, "topics_failed": []}, live=True, status=200
    ),
    DeployFaultCase(
        answer={"applied": True, "topics_failed": ["aws-guardduty_land"]},
        live=False,
        status=200,
    ),
    DeployFaultCase(answer={"applied": False}, live=False, status=200),
    DeployFaultCase(answer={}, live=False, status=200),
    DeployFaultCase(answer={"applied": True}, live=False, status=404),
    DeployFaultCase(answer="no_schema", live=False, status=200),
]
DEPLOYED_CASES = [
    DeployedCase(body={"deployed_version": "1.0.0"}, expected=True),
    DeployedCase(body={"deployed_version": None}, expected=False),
    DeployedCase(body={"deployed_version": ""}, expected=False),
    DeployedCase(body={}, expected=False),
    DeployedCase(body="not found", expected=False),
    DeployedCase(body=None, expected=False),
]
HUNT_TABLE_CASES = [
    HuntTableCase(
        body={"global_source_table_name": "dfe.aws-guardduty"},
        expected=("dfe", "aws-guardduty"),
    ),
    HuntTableCase(
        body={"global_source_table_name": "dfe.syslog"}, expected=("dfe", "syslog")
    ),
    HuntTableCase(
        body={"global_source_table_name": "Data_2.a"}, expected=("Data_2", "a")
    ),
]
REFUSAL_CASES = [
    RefusalCase(expected=_PROMPTED_401, prompted=True, status=401),
    RefusalCase(expected="refused", prompted=True, status=0),
    RefusalCase(expected="refused", prompted=True, status=500),
    RefusalCase(expected=_ADMIN_UNSET, prompted=False, status=0),
    RefusalCase(expected="refused", prompted=False, status=200),
    RefusalCase(expected=_ADMIN_401, prompted=False, status=401),
    RefusalCase(expected="refused", prompted=False, status=503),
]
SKIP_REASON_CASES = [
    SkipReasonCase(
        body=_FETCHER_BODY, expected=_NO_FETCHER, kind="sources", per_source_apps=[]
    ),
    SkipReasonCase(
        body=_FETCHER_BODY, expected="", kind="sources", per_source_apps=[_FETCHER]
    ),
    SkipReasonCase(
        body=_RECEIVER_BODY, expected="", kind="sources", per_source_apps=[]
    ),
    SkipReasonCase(
        body=_RECEIVER_BODY, expected="", kind="sources", per_source_apps=[_FETCHER]
    ),
    SkipReasonCase(body=_FETCHER_BODY, expected="", kind="rules", per_source_apps=[]),
    SkipReasonCase(
        body=_VRL_BODY, expected=_NO_VRL, kind="sources", per_source_apps=[_FETCHER]
    ),
    SkipReasonCase(body=_VRL_BODY, expected="", kind="sources", per_source_apps=[_VRL]),
    SkipReasonCase(
        body=_FETCHER_VRL_BODY,
        expected=_NO_VRL,
        kind="sources",
        per_source_apps=[_FETCHER],
    ),
    SkipReasonCase(
        body=_FETCHER_VRL_BODY,
        expected=_NO_FETCHER,
        kind="sources",
        per_source_apps=[_VRL],
    ),
    SkipReasonCase(
        body=_FETCHER_VRL_BODY,
        expected="",
        kind="sources",
        per_source_apps=[_FETCHER, _VRL],
    ),
    SkipReasonCase(
        body={"source": "wasm", "transform": {"engine": "wasm"}},
        expected="no profile runs dfe-transform-wasm",
        kind="sources",
        per_source_apps=[_FETCHER, _VRL],
    ),
]


def _landing_tables() -> set[str]:
    """The `database.table` every seeded source's deploy creates."""
    return {f"dfe.{name}" for name, _ in _seeded(kind="sources")}


def _plaintext_credentials(*, path: str, value: object) -> list[str]:
    """The dot-path of every credential-shaped key holding something other than a reference."""
    found = []
    if isinstance(value, dict):
        for key, inner in value.items():
            here = f"{path}.{key}"
            lowered = str(key).lower()
            credential = (lowered in _CREDENTIAL_KEYS) or (
                any(fragment in lowered for fragment in _CREDENTIAL_FRAGMENTS)
            )
            if credential and not (
                isinstance(inner, str) and inner.startswith(_CREDENTIAL_REFERENCES)
            ):
                found.append(here)
            found.extend(_plaintext_credentials(path=here, value=inner))
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            found.extend(_plaintext_credentials(path=f"{path}[{index}]", value=inner))
    return found


def _seeded(*, kind: str) -> list[tuple[str, dict]]:
    """The committed seed objects of one kind."""
    return seed._objects(directory=seed.SEED_DIR / kind, key=seed.KINDS[kind].key)


def _seeded_events() -> list[tuple[str, list[dict]]]:
    """The committed fake events, per source."""
    return seed._events(directory=seed.SEED_DIR / seed.EVENTS)


def _write(*, directory: Path, name: str, text: str) -> None:
    """Write one seed file into a scratch seed directory."""
    (directory / name).write_text(data=text, encoding="utf-8")


_SESSION = seed.Session(password="pw", token="token")


class _AccountsEngine:
    """The engine's account routes, holding no account and answering a create with `status`, echoing the request when it refuses."""

    def __init__(self, *, status: int = 201) -> None:
        self.created = []
        self.headers = []
        self.status = status

    def get_json(
        self, *, token: str, url: str, timeout: int = 30
    ) -> tuple[int, object]:
        """Answer every account read as missing."""
        return 404, {"detail": {"code": "not_found"}}

    def post_json(
        self,
        *,
        headers: dict[str, str] | None = None,
        payload: dict,
        token: str,
        url: str,
        timeout: int = 30,
    ) -> tuple[int, object]:
        """Record the create and its headers, and answer it with `status`."""
        self.created.append(payload)
        self.headers.append(headers)
        if self.status == 201:
            return 201, {"username": payload["username"]}
        return self.status, {"detail": [{"input": payload, "type": "value_error"}]}


class _HomeEngine:
    """The engine's your-organisation route, naming `held` (None for none) or answering every read with `read_status`, and every write with `write_status`."""

    def __init__(
        self,
        *,
        held: str | None = None,
        read_status: int = 200,
        write_status: int = 200,
    ) -> None:
        self.held = held
        self.read_status = read_status
        self.writes = []
        self.write_status = write_status

    def get_json(
        self, *, token: str, url: str, timeout: int = 30
    ) -> tuple[int, object]:
        """Answer the read with the org held, or the configured status."""
        if self.read_status != 200:
            return self.read_status, {"detail": "unavailable"}
        return 200, {"display_name": None, "name": self.held}

    def put_json(
        self,
        *,
        headers: dict[str, str] | None = None,
        payload: dict,
        timeout: int = 30,
        token: str = "",
        url: str,
    ) -> tuple[int, object]:
        """Record the write with its headers and answer it with `write_status`."""
        self.writes.append((headers, payload))
        if self.write_status == 200:
            return 200, {"display_name": "Default", "name": payload["name"]}
        return self.write_status, {"code": "unknown_org"}


@pytest.fixture
def accounts_engine(monkeypatch: pytest.MonkeyPatch) -> _AccountsEngine:
    """Answer the seeder's engine calls from a stand-in that holds no account."""
    engine = _AccountsEngine()
    monkeypatch.setattr(seed, "_api_get_json", engine.get_json)
    monkeypatch.setattr(seed, "_api_post_json", engine.post_json)
    monkeypatch.setattr(
        seed._reauth,
        "account_grant",
        lambda *, account, base, session: {
            "X-DFE-Reauth": f"grant-for-{account}-{session.password}"
        },
    )
    return engine


@pytest.fixture
def home_engine(monkeypatch: pytest.MonkeyPatch) -> _HomeEngine:
    """Answer the seeder's your-organisation calls from a stand-in that names none."""
    engine = _HomeEngine()
    monkeypatch.setattr(seed, "_api_get_json", engine.get_json)
    monkeypatch.setattr(seed, "api_put_json", engine.put_json)
    return engine


class _SharedFetcherEngine:
    """The engine's source create, refusing it the way a full shared fetcher does."""

    REFUSAL = (
        "source 'aws-guardduty' cannot share the one dfe-fetcher this deployment runs: "
        "its config.sources.aws.topic is already set by another source"
    )

    def __init__(self, *, detail: str) -> None:
        self.detail = detail

    def post_json(
        self,
        *,
        headers: dict[str, str] | None = None,
        payload: dict,
        token: str,
        url: str,
        timeout: int = 30,
    ) -> tuple[int, object]:
        """Refuse every create with the detail given."""
        return 422, {"detail": self.detail}


class TestASourceTheSharedFetcherCannotTake:
    def test_is_skipped_with_the_engine_s_reason(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        engine = _SharedFetcherEngine(detail=_SharedFetcherEngine.REFUSAL)
        monkeypatch.setattr(seed, "_api_post_json", engine.post_json)

        seed._create(
            base="http://engine.invalid",
            body={"source": "aws-guardduty"},
            kind="sources",
            name="aws-guardduty",
            session=_SESSION,
        )

        err = capsys.readouterr().err
        assert "WARNING source 'aws-guardduty' is skipped" in err
        assert "already set by another source" in err

    def test_any_other_refusal_still_stops_the_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = _SharedFetcherEngine(detail="source 'x' asks for the bus transport")
        monkeypatch.setattr(seed, "_api_post_json", engine.post_json)

        with pytest.raises(seed.SeedError, match="HTTP 422"):
            seed._create(
                base="http://engine.invalid",
                body={"source": "x"},
                kind="sources",
                name="x",
                session=_SESSION,
            )


class TestAccountPassword:
    def test_mints_and_records_a_password_the_engine_env_lacks(
        self, engine_env: Path
    ) -> None:
        engine_env.write_text("DFE_ENGINE_API_JWT_SECRET=kept\n", encoding="utf-8")
        engine_env.chmod(0o640)

        password = seed._account_password(username="ops")

        assert len(password) == init._LEN_CREDENTIAL
        assert set(password) <= set(string.ascii_letters + string.digits)
        values = _common._env_file_values(component=_common.ENGINE_COMPONENT)
        assert values == {"DFE_ENGINE_API_JWT_SECRET": "kept", _OPS_KEY: password}
        assert stat.S_IMODE(engine_env.stat().st_mode) == 0o640

    def test_reuses_the_password_the_engine_env_records(self, engine_env: Path) -> None:
        recorded = f"{_OPS_KEY}=RecordedBeforeAVolumeWipe1\n"
        engine_env.write_text(recorded, encoding="utf-8")

        assert seed._account_password(username="ops") == "RecordedBeforeAVolumeWipe1"
        assert engine_env.read_text(encoding="utf-8") == recorded

    def test_refuses_when_the_password_cannot_be_recorded(self, dotenv: Path) -> None:
        with pytest.raises(
            seed.SeedError, match="cannot be recorded in env/engine.env"
        ):
            seed._account_password(username="ops")

    @pytest.mark.parametrize(
        ("username", "expected"),
        [
            ("ops", "DFE_SEED_ACCOUNT_OPS_PASSWORD"),
            ("ops-team.2", "DFE_SEED_ACCOUNT_OPS_TEAM_2_PASSWORD"),
        ],
    )
    def test_names_the_key_for_the_username(self, username: str, expected: str) -> None:
        assert seed.seed_password_key(username=username) == expected


class TestAction:
    @pytest.mark.parametrize("case", ACTION_CASES)
    def test_matches_expected(self, case: ActionCase) -> None:
        assert seed._action(status=case["status"]) == case["expected"]


class TestDeployFault:
    @pytest.mark.parametrize("case", DEPLOY_FAULT_CASES)
    def test_matches_expected(self, case: DeployFaultCase) -> None:
        fault = seed.deploy_fault(answer=case["answer"], status=case["status"])

        assert (fault == "") is case["live"], fault


class TestDeployed:
    @pytest.mark.parametrize("case", DEPLOYED_CASES)
    def test_matches_expected(self, case: DeployedCase) -> None:
        assert seed._deployed(body=case["body"]) is case["expected"]


class TestEnsure:
    def test_creates_an_absent_account_on_the_password_it_recorded(
        self,
        accounts_engine: _AccountsEngine,
        capsys: pytest.CaptureFixture[str],
        engine_env: Path,
    ) -> None:
        engine_env.write_text("DFE_ENGINE_API_JWT_SECRET=kept\n", encoding="utf-8")

        seed._ensure(
            base="http://engine.invalid",
            body={"groups": ["dfe-admins"], "username": "ops"},
            kind="accounts",
            name="ops",
            session=_SESSION,
        )

        recorded = _common._env_file_values(component=_common.ENGINE_COMPONENT)
        assert accounts_engine.headers == [{"X-DFE-Reauth": "grant-for-ops-pw"}]
        assert accounts_engine.created == [
            {
                "groups": ["dfe-admins"],
                "password": recorded[_OPS_KEY],
                "username": "ops",
            }
        ]
        err = capsys.readouterr().err
        assert f"its password is {_OPS_KEY} in env/engine.env" in err
        assert recorded[_OPS_KEY] not in err

    def test_a_refused_create_does_not_echo_the_password(
        self, accounts_engine: _AccountsEngine, engine_env: Path
    ) -> None:
        engine_env.write_text(
            f"{_OPS_KEY}=RecordedBeforeAVolumeWipe1\n", encoding="utf-8"
        )
        accounts_engine.status = 422

        with pytest.raises(seed.SeedError) as refused:
            seed._ensure(
                base="http://engine.invalid",
                body={"username": "ops"},
                kind="accounts",
                name="ops",
                session=_SESSION,
            )
        assert "HTTP 422" in str(refused.value)
        assert "RecordedBeforeAVolumeWipe1" not in str(refused.value)

    def test_refuses_an_account_file_that_carries_a_password(
        self, accounts_engine: _AccountsEngine, engine_env: Path
    ) -> None:
        with pytest.raises(seed.SeedError, match="sets a password"):
            seed._ensure(
                base="http://engine.invalid",
                body={"password": "committed", "username": "ops"},
                kind="accounts",
                name="ops",
                session=_SESSION,
            )
        assert accounts_engine.created == []


class TestEvents:
    def test_reads_files_in_name_order(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="b.yaml", text="- Id: b\n")
        _write(directory=tmp_path, name="a.yaml", text="- Id: a\n")

        events = seed._events(directory=tmp_path)

        assert events == [("a", [{"Id": "a"}]), ("b", [{"Id": "b"}])]

    def test_rejects_a_file_not_named_for_a_source(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="aws_guardduty.yaml", text="- Id: a\n")

        with pytest.raises(seed.SeedError, match="not named for a valid source"):
            seed._events(directory=tmp_path)

    def test_rejects_a_file_that_is_not_a_list(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="Id: a\n")

        with pytest.raises(seed.SeedError, match="list of records"):
            seed._events(directory=tmp_path)

    def test_rejects_a_record_that_is_not_a_mapping(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="- a\n")

        with pytest.raises(seed.SeedError, match="list of records"):
            seed._events(directory=tmp_path)


class TestHuntTable:
    @pytest.mark.parametrize("case", HUNT_TABLE_CASES)
    def test_matches_expected(self, case: HuntTableCase) -> None:
        assert seed._hunt_table(body=case["body"]) == case["expected"]

    @pytest.mark.parametrize(
        "value",
        [
            None,
            5,
            "",
            "aws-guardduty",
            "dfe.",
            "dfe.Aws",
            "dfe.aws-",
            "dfe.aws_guardduty",
            "dfe.`aws`",
            "dfe.a.b",
            "dfe.a' OR '1",
        ],
    )
    def test_rejects_a_value_that_is_not_a_table(self, value: object) -> None:
        with pytest.raises(seed.SeedError, match="not a <database>.<source> table"):
            seed._hunt_table(body={"global_source_table_name": value})

    def test_rejects_a_hunt_that_names_no_table(self) -> None:
        with pytest.raises(seed.SeedError, match="not a <database>.<source> table"):
            seed._hunt_table(body={})


class TestNameYourOrg:
    def test_names_the_seed_org_when_none_is_named(
        self, capsys: pytest.CaptureFixture[str], home_engine: _HomeEngine
    ) -> None:
        seed._name_your_org(base="http://engine.invalid", token="token")

        assert home_engine.writes == [({"If-None-Match": "*"}, {"name": "acme"})]
        assert "named org 'acme' as your organisation" in capsys.readouterr().err

    def test_names_the_org_it_is_given(self, home_engine: _HomeEngine) -> None:
        seed._name_your_org(base="http://engine.invalid", token="token", name="demo")

        assert home_engine.writes == [({"If-None-Match": "*"}, {"name": "demo"})]

    def test_leaves_an_org_already_named(self, home_engine: _HomeEngine) -> None:
        home_engine.held = "acme"

        seed._name_your_org(base="http://engine.invalid", token="token")

        assert home_engine.writes == []

    def test_an_engine_without_the_route_is_skipped(
        self, capsys: pytest.CaptureFixture[str], home_engine: _HomeEngine
    ) -> None:
        home_engine.read_status = 404

        seed._name_your_org(base="http://engine.invalid", token="token")

        assert home_engine.writes == []
        assert "SKIP your organisation" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("read_status", "write_status", "message"),
        [
            (503, 200, "GET '/system/organisation' returned HTTP 503"),
            (200, 422, "PUT '/system/organisation' returned HTTP 422"),
        ],
        ids=["read", "write"],
    )
    def test_rejects(
        self,
        home_engine: _HomeEngine,
        read_status: int,
        write_status: int,
        message: str,
    ) -> None:
        home_engine.read_status = read_status
        home_engine.write_status = write_status

        with pytest.raises(seed.SeedError, match=re.escape(message)):
            seed._name_your_org(base="http://engine.invalid", token="token")


class TestObjects:
    def test_ignores_files_that_are_not_yaml(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.json", text='{"name": "a"}')

        assert seed._objects(directory=tmp_path, key="name") == []

    def test_reads_files_in_name_order(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="b.yaml", text="name: b\n")
        _write(directory=tmp_path, name="a.yaml", text="name: a\n")

        names = [name for name, _ in seed._objects(directory=tmp_path, key="name")]

        assert names == ["a", "b"]

    def test_reads_nothing_from_an_empty_directory(self, tmp_path: Path) -> None:
        assert seed._objects(directory=tmp_path, key="name") == []

    def test_rejects_a_body_that_is_not_a_mapping(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="- name: a\n")

        with pytest.raises(seed.SeedError, match="not a request body"):
            seed._objects(directory=tmp_path, key="name")

    def test_rejects_a_file_that_is_not_yaml(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="name: [a\n")

        with pytest.raises(seed.SeedError, match="not readable YAML"):
            seed._objects(directory=tmp_path, key="name")

    def test_rejects_a_value_json_cannot_carry(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="name: a\nwhen: 2026-10-13\n")

        with pytest.raises(seed.SeedError, match="JSON cannot carry"):
            seed._objects(directory=tmp_path, key="name")

    def test_rejects_an_empty_file(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="")

        with pytest.raises(seed.SeedError, match="not a request body"):
            seed._objects(directory=tmp_path, key="name")

    def test_rejects_a_missing_name(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="other: a\n")

        with pytest.raises(seed.SeedError, match="must be named for"):
            seed._objects(directory=tmp_path, key="name")

    def test_rejects_a_name_that_differs_from_its_file(self, tmp_path: Path) -> None:
        _write(directory=tmp_path, name="a.yaml", text="name: b\n")

        with pytest.raises(seed.SeedError, match="must be named for"):
            seed._objects(directory=tmp_path, key="name")


class TestPromptedSession:
    def test_refuses_without_a_terminal(self) -> None:
        with pytest.raises(seed.SeedError, match="no terminal"):
            seed._prompted_session(base="http://engine.invalid", terminal=False)


class TestRefusal:
    @pytest.mark.parametrize("case", REFUSAL_CASES)
    def test_matches_expected(self, dotenv: Path, case: RefusalCase) -> None:
        refusal = seed._refusal(
            fault="refused", prompted=case["prompted"], status=case["status"]
        )

        assert refusal == case["expected"]


class TestSendEvents:
    def test_skips_the_events_of_a_source_the_profile_cannot_run(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        failed = seed._send_events(
            base="http://engine.invalid",
            events=[("aws-guardduty", [{"Id": "a"}])],
            per_source_apps=[],
            session=_SESSION,
            sources={"aws-guardduty": _FETCHER_BODY},
        )

        assert failed == 0
        assert f"SKIP events for source 'aws-guardduty': {_NO_FETCHER}" in (
            capsys.readouterr().err
        )

    @pytest.mark.parametrize(
        ("added", "later_run", "table_rows", "sent"),
        [
            pytest.param(None, False, 0, [], id="left-out"),
            pytest.param(None, False, 1, [], id="table-left-behind"),
            pytest.param({}, False, 1, [], id="held-undeployed"),
            pytest.param(
                {"deployed_version": "1"},
                False,
                1,
                ["aws-guardduty"],
                id="added-since",
            ),
            pytest.param(
                {"deployed_version": "1"},
                True,
                0,
                ["aws-guardduty"],
                id="taken-by-a-later-run",
            ),
        ],
    )
    def test_leaves_out_a_source_the_sources_run_left_out(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        added: dict | None,
        later_run: bool,
        table_rows: int,
        sent: list[str],
    ) -> None:
        refusal = _SharedFetcherEngine(detail=_SharedFetcherEngine.REFUSAL)
        held = []
        posted = []

        def get_json(*, token: str, url: str) -> tuple[int, object]:
            return (200, held[0]) if held else (404, {})

        def post_json(*, url: str, **request: object) -> tuple[int, object]:
            if url.endswith("/reconcile-apps"):
                return 200, {}
            return refusal.post_json(url=url, **request)

        monkeypatch.setattr(seed, "REFUSED_SOURCES_FILE", tmp_path / "t" / "r.json")
        monkeypatch.setattr(seed, "_api_get_json", get_json)
        monkeypatch.setattr(seed, "_api_post_json", post_json)
        monkeypatch.setattr(seed, "ch_int", lambda *, sql: table_rows)
        monkeypatch.setattr(seed, "_send", lambda *, source, **_: posted.append(source))
        sources_run = {
            "base": "http://engine.invalid",
            "kind": "sources",
            "objects": [("aws-guardduty", _FETCHER_BODY)],
            "per_source_apps": [_common.FETCHER_SERVICE],
            "session": _SESSION,
        }
        seed._seed_kind(**sources_run)
        if added is not None:
            held.append(added)
        if later_run:
            seed._seed_kind(**sources_run)
        capsys.readouterr()

        failed = seed._send_events(
            base="http://engine.invalid",
            events=[("aws-guardduty", [{"Id": "a"}])],
            per_source_apps=[_common.FETCHER_SERVICE],
            session=_SESSION,
            sources={"aws-guardduty": _FETCHER_BODY},
        )

        line = f"SKIP events for source 'aws-guardduty': {refusal.REFUSAL}"
        assert (failed, posted) == (0, sent)
        assert (line in capsys.readouterr().err) is not bool(sent)

    def test_an_unreachable_engine_is_one_line_naming_the_source(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def ingest_token(**_: str) -> str:
            raise seed.ApiUnreachable("GET /orgs: Error response\nno container")

        monkeypatch.setattr(seed, "_profile_mk_value", lambda *, key: "apps")
        monkeypatch.setattr(seed, "_ingest_target", lambda *, table: ("r", "http://r"))
        monkeypatch.setattr(seed, "ingest_token", ingest_token)

        failed = seed._send_events(
            base="http://engine.invalid",
            events=[("syslog", [{"Id": "a"}])],
            per_source_apps=[],
            session=_SESSION,
            sources={},
        )

        assert failed == 1
        (line,) = capsys.readouterr().err.splitlines()
        assert line.endswith(
            "FAIL events for source 'syslog': GET /orgs: Error response no container"
        )

    def test_an_engine_unreachable_at_login_is_one_line(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def retired(**_: str) -> bool:
            raise seed.ApiUnreachable("GET /setup: Error response\nno container")

        monkeypatch.setattr(seed.sys, "argv", ["seed.py", "events"])
        monkeypatch.setattr(seed, "_load_env_file", lambda **_: None)
        monkeypatch.setattr(seed, "_load_dotenv", lambda: None)
        monkeypatch.setattr(seed, "_resolved_services", lambda: {"dfe-engine"})
        monkeypatch.setattr(seed, "_profile_mk_value", lambda *, key: [])
        monkeypatch.setattr(seed, "_admin_retired", retired)

        assert seed.main() == 1
        (line,) = capsys.readouterr().err.splitlines()
        assert line.endswith("FAIL GET /setup: Error response no container")

    def test_asks_for_the_ingest_token_with_the_session_s_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = []

        def ingest_token(**request: str) -> str:
            asked.append(request["password"])
            raise seed.IngestCredentialError("no further")

        monkeypatch.setattr(seed, "_profile_mk_value", lambda *, key: "apps")
        monkeypatch.setattr(seed, "_ingest_target", lambda *, table: ("r", "http://r"))
        monkeypatch.setattr(seed, "ingest_token", ingest_token)

        seed._send_events(
            base="http://engine.invalid",
            events=[("syslog", [{"Id": "a"}])],
            per_source_apps=[],
            session=_SESSION,
            sources={},
        )

        assert asked == [_SESSION.password]


class TestSkipReason:
    @pytest.mark.parametrize("case", SKIP_REASON_CASES)
    def test_matches_expected(self, case: SkipReasonCase) -> None:
        reason = seed.skip_reason(
            body=case["body"],
            kind=case["kind"],
            per_source_apps=case["per_source_apps"],
        )

        assert reason == case["expected"]


class TestTagged:
    def test_labels_the_record_with_its_source(self) -> None:
        body = seed._tagged(
            record={"Id": "a", "_tags": {"team": "soc"}},
            marker="run1",
            source="aws-guardduty",
        )

        assert json.loads(s=body) == {
            "Id": "a",
            "_source": "aws-guardduty",
            "_tags": {"team": "soc", "marker": "run1"},
        }

    def test_overrides_a_source_the_record_carries(self) -> None:
        body = seed._tagged(
            record={"_source": "main"}, marker="run1", source="aws-guardduty"
        )

        assert json.loads(s=body)["_source"] == "aws-guardduty"


class ClickHouse:
    """A local server answering the counts the seeder and the demo ask for, and taking the events posted to it."""

    def __init__(self) -> None:
        self.delivers = True
        self.now = 5_000
        # Each table's rows as (load time in ms, run marker)
        self.tables: dict[str, list[tuple[int, str]]] = {}
        self.url = ""

    def count(self, *, sql: str) -> str | None:
        if sql == "SELECT toUnixTimestamp64Milli(now64(3))":
            return str(self.now)
        found = re.fullmatch(r"SELECT count\(\) FROM dfe\.`([\w-]+)`(.*)", sql)
        if found is None or found[1] not in self.tables:
            return None
        rows = self.tables[found[1]]
        where = found[2]
        if since := re.search(r"fromUnixTimestamp64Milli\((\d+)\)", where):
            rows = [row for row in rows if row[0] >= int(since[1])]
        elif where.endswith("!= ''"):
            rows = [row for row in rows if row[1]]
        elif where:
            rows = [row for row in rows if where.endswith(f"'{row[1]}'")]
        return str(len(rows))

    def take(self, *, event: dict) -> None:
        # An event not delivered is matched by a row another writer lands
        marker = event.get("_tags", {}).get("marker", "") if self.delivers else ""
        self.tables[event["_source"]].append((self.now, marker))


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> Iterator[ClickHouse]:
    state = ClickHouse()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if self.path == "/ingest":
                state.take(event=json.loads(body))
                answer = ""
            else:
                answer = state.count(sql=body)
            self.send_response(404 if answer is None else 200)
            self.end_headers()
            self.wfile.write((answer or "").encode())

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("CLICKHOUSE_URL", state.url)
    yield state
    server.shutdown()
    server.server_close()


class TestSend:
    @pytest.mark.parametrize(("delivers", "code"), [(True, 0), (False, 1)])
    def test_only_the_rows_of_this_run_count_as_landed(
        self,
        clickhouse: ClickHouse,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        delivers: bool,
        code: int,
    ) -> None:
        clickhouse.delivers = delivers
        clickhouse.tables["aws-guardduty"] = [(1, "")]
        edge = ("dfe-receiver", f"{clickhouse.url}/ingest")
        monkeypatch.setattr(seed, "_ingest_target", lambda **_: edge)
        monkeypatch.setattr(seed, "_profile_mk_value", lambda **_: "rendered")
        monkeypatch.setattr(seed, "ingest_token", lambda **_: "token")
        monkeypatch.setattr(seed, "LANDING_TIMEOUT_SECONDS", 0)
        monkeypatch.setattr(seed, "REFUSED_SOURCES_FILE", tmp_path / "refused.json")

        returned = seed._send_events(
            base="",
            events=[("aws-guardduty", [{"Id": "a"}, {"Id": "b"}])],
            per_source_apps=[],
            session=seed.Session(password="", token=""),
            sources={},
        )

        assert returned == code


class TestSeedSet:
    @pytest.mark.parametrize("kind", sorted(seed.KINDS))
    def test_every_kind_has_files(self, kind: str) -> None:
        assert _seeded(kind=kind)

    def test_every_account_leaves_its_password_to_the_seeder(self) -> None:
        for name, body in _seeded(kind="accounts"):
            assert not (_plaintext_credentials(path=name, value=body)), name

    def test_every_org_an_account_or_hunt_names_is_seeded(self) -> None:
        orgs = {name for name, _ in _seeded(kind="orgs")}
        for name, body in _seeded(kind="accounts"):
            assert body.get("org", "") in orgs | {""}, name
        for name, body in _seeded(kind="hunts"):
            assert set(body["customers"]) <= orgs, name

    def test_your_org_is_a_seeded_org(self) -> None:
        orgs = {name for name, _ in _seeded(kind="orgs")}
        assert seed._read(path=seed.YOUR_ORG_FILE) == {"name": "acme"}
        assert "acme" in orgs

    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            ("accounts", ("orgs", "accounts")),
            ("hunts", ("orgs", "rules", "hunts")),
        ],
    )
    def test_a_target_naming_orgs_creates_them_first(
        self, target: str, expected: tuple[str, ...]
    ) -> None:
        assert seed.TARGETS[target] == expected

    def test_every_events_file_names_a_seeded_source(self) -> None:
        sources = {name for name, _ in _seeded(kind="sources")}
        for source, records in _seeded_events():
            assert source in sources
            assert records, source

    def test_every_fetcher_config_holds_credentials_only_as_references(self) -> None:
        for name, body in _seeded(kind="sources"):
            config = (body.get("fetcher") or {}).get("config") or {}
            assert not (_plaintext_credentials(path=name, value=config))

    def test_every_fetcher_config_leaves_the_engine_keys_alone(self) -> None:
        for name, body in _seeded(kind="sources"):
            config = (body.get("fetcher") or {}).get("config") or {}
            assert not ({"enabled", "topic"} & config.keys()), name

    def test_every_hunt_names_seeded_rules(self) -> None:
        rules = {name for name, _ in _seeded(kind="rules")}
        for name, body in _seeded(kind="hunts"):
            assert body["rules"], name
            assert set(body["rules"]) <= rules, name

    def test_every_hunt_reads_a_seeded_landing_table(self) -> None:
        tables = _landing_tables()
        for name, body in _seeded(kind="hunts"):
            assert body["global_source_table_name"] in tables, name

    def test_every_hunt_names_its_table_in_the_form_the_seeder_checks(self) -> None:
        for name, body in _seeded(kind="hunts"):
            database, table = seed._hunt_table(body=body)
            assert f"{database}.{table}" == body["global_source_table_name"], name

    def test_every_rule_reads_a_seeded_landing_table(self) -> None:
        tables = _landing_tables()
        for name, body in _seeded(kind="rules"):
            found = _FROM_TABLE.search(string=body["user_sql"])
            assert found, name
            table = found.group(2) or found.group(3)
            assert f"{found.group(1)}.{table}" in tables, name

    def test_every_seed_file_is_yaml(self) -> None:
        for path in seed.SEED_DIR.glob(pattern="*/*"):
            assert path.suffix == ".yaml", path

    def test_the_guardduty_events_straddle_the_rules_floor(self) -> None:
        rule = dict(_seeded(kind="rules"))["aws-guardduty-high-severity"]
        found = _SEVERITY_FLOOR.search(string=rule["user_sql"])
        assert found
        floor = float(found.group(1))
        severities = []
        for source, records in _seeded_events():
            if source == "aws-guardduty":
                severities.extend(record["Severity"] for record in records)

        assert any(severity >= floor for severity in severities)
        assert any(severity < floor for severity in severities)


class TestSeedYourOrg:
    def test_creates_the_seed_orgs_then_names_the_seed_s_own(
        self, home_engine: _HomeEngine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ensured = []

        def ensure(
            *, base: str, body: dict, kind: str, name: str, session: seed.Session
        ) -> None:
            ensured.append((kind, name))

        monkeypatch.setattr(seed, "_ensure", ensure)

        seed.seed_your_org(base="http://engine.invalid", session=_SESSION)

        assert ensured == [("orgs", "acme")]
        assert home_engine.writes == [({"If-None-Match": "*"}, {"name": "acme"})]

    def test_leaves_an_org_the_engine_already_names(
        self, home_engine: _HomeEngine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home_engine.held = "something-else"
        monkeypatch.setattr(seed, "_ensure", lambda **_: None)

        seed.seed_your_org(base="http://engine.invalid", session=_SESSION)

        assert home_engine.writes == []
