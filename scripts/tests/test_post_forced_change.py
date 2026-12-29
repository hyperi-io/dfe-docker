#  Project:      dfe-docker
#  File:         tests/test_post_forced_change.py
#  Purpose:      Assert POST replaces an issued admin password and keeps env/engine.env on the live one
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""POST's login against both engine shapes and what it leaves in env/engine.env.

An engine that issues its bootstrap admin a password to replace at first login
answers that login with `password_change_required` and refuses every route but
the owner's own change. An older engine sends no flag at all. POST has to work
against both. On the newer one env/engine.env has to end on whichever
password the engine holds, whatever the change answered, because nothing else
records it.
"""

import errno
import json
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

import _common
import init
import post

_ISSUED = "IssuedByMakeInit0123456789"
_BASE = post.ENGINE_NETWORK_BASE
_ENV = f"""\
## The bootstrap admin.
# {post.ADMIN_PASSWORD_KEY}=commented-out-example
{post.ADMIN_PASSWORD_KEY}={_ISSUED}
DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD=untouched-breakglass-value
"""


class _Engine:
    """The engine's login and own-password change, served from one account's state.

    `sends_flag=False` is an engine from before the forced change: the login body
    carries no flag and nothing is refused.
    """

    def __init__(
        self,
        *,
        password: str,
        sends_flag: bool,
        change_status: int = 200,
        change_body: object = None,
    ) -> None:
        self.password = password
        self.sends_flag = sends_flag
        self.change_required = sends_flag
        self.change_status = change_status
        self.change_body = change_body
        self.changes: list[dict] = []
        self.logins: list[str] = []

    def post_json(self, url: str, payload: dict, token: str = "", timeout: int = 30):
        route = url.removeprefix(_BASE)
        if route == "/auth/login":
            self.logins.append(payload["password"])
            if payload["password"] != self.password:
                return 401, {"detail": {"code": "invalid_credentials"}}
            body: dict = {"access_token": f"token-{len(self.logins)}"}
            if self.sends_flag:
                body["password_change_required"] = self.change_required
            return 200, body
        if route == post.CHANGE_PASSWORD_PATH:
            self.changes.append({"token": token, **payload})
            if "current_password" not in payload:
                return 422, {
                    "detail": [{"loc": ["body", "current_password"], "type": "missing"}]
                }
            if payload["current_password"] != self.password:
                return 403, {"detail": {"code": "invalid_current_password"}}
            if self.change_status != 200:
                return self.change_status, self.change_body
            self.password = payload["new_password"]
            self.change_required = False
            return 200, {"message": "password reset", "git": {}}
        raise AssertionError(f"unexpected route {route}")


@pytest.fixture
def issued(engine_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An env/engine.env holding the issued admin password at 0600 with nothing else steering POST."""
    engine_env.write_text(_ENV, encoding="utf-8", newline="\n")
    engine_env.chmod(0o600)
    monkeypatch.setenv("DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME", "admin")
    monkeypatch.setenv(post.ADMIN_PASSWORD_KEY, _ISSUED)
    monkeypatch.setattr(post, "_setup_status", _setup_unread)
    return engine_env


def _serve(monkeypatch: pytest.MonkeyPatch, engine: _Engine) -> _Engine:
    monkeypatch.setattr(post, "_api_post_json", engine.post_json)
    return engine


def _recorded(path: Path, key: str = post.ADMIN_PASSWORD_KEY) -> str:
    """The live value the file gives key: the last assignment, as every reader takes it."""
    values = [
        line.partition("=")[2]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"{key}=")
    ]
    return values[-1]


def _hunt_services() -> list[str]:
    """A resolved profile holding every service the hunt claim needs."""
    return list(post.HUNT_SERVICES)


def _setup_retired(*, base: str) -> dict:
    """The setup-status of an engine whose bootstrap admin is retired."""
    return {"admin_retired": True}


def _setup_unread(*, base: str) -> dict:
    """The setup-status POST gets when it cannot read one, so no test reaches a running engine."""
    return {}


def test_an_engine_without_the_flag_is_logged_into_as_it_is(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=False))

    login = post.login(base=_BASE)

    assert login == post.Login("token-1", 200, "admin", "")
    assert engine.changes == []
    assert issued.read_text(encoding="utf-8") == _ENV


def test_an_issued_password_is_replaced_recorded_and_logged_in_again(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    login = post.login(base=_BASE)

    recorded = _recorded(issued)
    assert login == post.Login("token-2", 200, "admin", "")
    assert engine.changes == [
        {"token": "token-1", "current_password": _ISSUED, "new_password": recorded}
    ]
    assert engine.password == recorded != _ISSUED
    assert len(recorded) == init._LEN_CREDENTIAL
    assert recorded.isalnum()
    assert post.os.environ[post.ADMIN_PASSWORD_KEY] == recorded


def test_the_next_login_in_the_same_run_uses_the_new_password(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every claim logs in on its own, so only the first may make the change."""
    engine = _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    post.login(base=_BASE)
    second = post.login(base=_BASE)

    assert second.fault == ""
    assert len(engine.changes) == 1


def test_only_the_password_line_changes_and_the_mode_stays(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    post.login(base=_BASE)

    recorded = _recorded(issued)
    assert issued.read_text(encoding="utf-8") == _ENV.replace(
        f"{post.ADMIN_PASSWORD_KEY}={_ISSUED}",
        f"{post.ADMIN_PASSWORD_KEY}={recorded}",
    )
    assert stat.S_IMODE(issued.stat().st_mode) == 0o600
    assert sorted(path.name for path in issued.parent.iterdir()) == ["engine.env"]


def test_a_dotenv_left_open_to_others_is_closed_by_the_rewrite(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rewrite narrows to the documented mode rather than carrying a wide one over."""
    issued.chmod(0o644)
    _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    post.login(base=_BASE)

    assert _recorded(issued) != _ISSUED
    assert stat.S_IMODE(issued.stat().st_mode) == 0o644 & _common.DOTENV_MODE


def test_neither_password_is_printed(
    issued: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    post.login(base=_BASE)

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert _ISSUED not in output
    assert _recorded(issued) not in output
    assert post.ADMIN_PASSWORD_KEY in output


def test_no_dotenv_to_record_it_in_means_nothing_is_changed(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A password the engine holds and nothing recorded is a lost admin."""
    engine = _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))
    issued.unlink()

    login = post.login(base=_BASE)

    assert login.token == ""
    assert "nothing was changed" in login.fault
    assert engine.changes == []
    assert engine.password == _ISSUED


def test_a_refused_change_puts_dotenv_back(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _serve(
        monkeypatch,
        _Engine(
            password=_ISSUED,
            sends_flag=True,
            change_status=500,
            change_body={"detail": "boom"},
        ),
    )

    login = post.login(base=_BASE)

    assert login.token == ""
    assert "HTTP 500" in login.fault
    assert issued.read_text(encoding="utf-8") == _ENV
    assert engine.password == _ISSUED
    assert post.os.environ[post.ADMIN_PASSWORD_KEY] == _ISSUED


def test_a_refusal_that_echoes_the_new_password_does_not_print_it(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request validation error carries the submitted body back in `input`."""
    engine = _Engine(password=_ISSUED, sends_flag=True, change_status=422)

    def _echoing(url: str, payload: dict, token: str = "", timeout: int = 30):
        if url.endswith(post.CHANGE_PASSWORD_PATH):
            engine.change_body = {"detail": [{"input": payload["new_password"]}]}
        return engine.post_json(url, payload, token=token, timeout=timeout)

    monkeypatch.setattr(post, "_api_post_json", _echoing)

    login = post.login(base=_BASE)

    submitted = engine.changes[0]["new_password"]
    assert "HTTP 422" in login.fault
    assert submitted not in login.fault
    assert "<new password>" in login.fault


def test_a_refusal_that_echoes_the_current_password_does_not_print_it(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The current password rides in the same request body, so it can come back too."""
    engine = _Engine(password=_ISSUED, sends_flag=True, change_status=422)

    def _echoing(url: str, payload: dict, token: str = "", timeout: int = 30):
        if url.endswith(post.CHANGE_PASSWORD_PATH):
            engine.change_body = {"detail": [{"input": payload}]}
        return engine.post_json(url, payload, token=token, timeout=timeout)

    monkeypatch.setattr(post, "_api_post_json", _echoing)

    login = post.login(base=_BASE)

    assert "HTTP 422" in login.fault
    assert _ISSUED not in login.fault
    assert engine.changes[0]["new_password"] not in login.fault
    assert "<current password>" in login.fault
    assert "<new password>" in login.fault


def test_a_change_that_applied_without_an_answer_is_kept(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _Engine(password=_ISSUED, sends_flag=True)

    def _applied_then_lost(url: str, payload: dict, token: str = "", timeout: int = 30):
        answer = engine.post_json(url, payload, token=token, timeout=timeout)
        if url.endswith(post.CHANGE_PASSWORD_PATH):
            raise post.ApiUnreachable(f"POST {url} from dfe-engine: timed out")
        return answer

    monkeypatch.setattr(post, "_api_post_json", _applied_then_lost)

    login = post.login(base=_BASE)

    assert login.fault == ""
    assert _recorded(issued) == engine.password != _ISSUED


def test_a_change_the_engine_took_is_kept_when_the_next_login_fails(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _Engine(password=_ISSUED, sends_flag=True)
    calls: list[str] = []

    def _second_login_lost(url: str, payload: dict, token: str = "", timeout: int = 30):
        calls.append(url)
        if url.endswith("/auth/login") and len(calls) > 1:
            raise post.ApiUnreachable(f"POST {url} from dfe-engine: timed out")
        return engine.post_json(url, payload, token=token, timeout=timeout)

    monkeypatch.setattr(post, "_api_post_json", _second_login_lost)

    login = post.login(base=_BASE)

    assert login.token == ""
    assert login.status == 200
    assert "replaced the password" in login.fault
    assert _recorded(issued) == engine.password != _ISSUED


def test_a_change_that_leaves_the_flag_set_fails(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))
    change = engine.post_json

    def _sticky(url: str, payload: dict, token: str = "", timeout: int = 30):
        answer = change(url, payload, token=token, timeout=timeout)
        engine.change_required = True
        return answer

    monkeypatch.setattr(post, "_api_post_json", _sticky)

    login = post.login(base=_BASE)

    assert login.token == ""
    assert "still requires a change" in login.fault
    assert _recorded(issued) == engine.password


def test_an_existing_access_summary_is_rewritten(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = post.ACCESS_SUMMARY_FILE
    summary.write_text(f"| Admin | `admin` | `{_ISSUED}` |\n", encoding="utf-8")
    _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    post.login(base=_BASE)

    text = summary.read_text(encoding="utf-8")
    assert _recorded(issued) in text
    assert _ISSUED not in text
    assert stat.S_IMODE(summary.stat().st_mode) == 0o600


def test_no_access_summary_is_created_where_there_was_none(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is a plaintext copy the operator was told to delete."""
    _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))

    post.login(base=_BASE)

    assert not (post.ACCESS_SUMMARY_FILE.exists())


def test_every_live_assignment_is_rewritten_and_a_comment_is_not() -> None:
    text = "# KEY=example\nKEY=one\nOTHER=x\nKEY=two\n"

    assert (
        post._dotenv_with(text=text, key="KEY", value="new")
        == "# KEY=example\nKEY=new\nOTHER=x\nKEY=new\n"
    )


def test_a_key_with_no_live_line_is_appended() -> None:
    rendered = post._dotenv_with(text="# KEY=example\n", key="KEY", value="new")

    assert rendered.startswith("# KEY=example\n")
    assert rendered.endswith("\nKEY=new\n")


def test_a_rejected_login_is_not_a_forced_change(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _serve(monkeypatch, _Engine(password="something-else", sends_flag=True))

    login = post.login(base=_BASE)

    assert login == post.Login("", 401, "admin", "login as 'admin' returned HTTP 401")
    assert engine.changes == []
    assert issued.read_text(encoding="utf-8") == _ENV


def test_the_hunt_claim_reports_a_failed_change_as_its_fault(
    issued: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _serve(
        monkeypatch,
        _Engine(password=_ISSUED, sends_flag=True, change_status=500, change_body={}),
    )
    monkeypatch.setattr(post, "_resolved_services", lambda: list(post.HUNT_SERVICES))

    claim = post._verify_hunt(
        database="dfe", ingest_url="http://ingest/ingest", marker="m", table="main"
    )

    assert claim == post.Claim(asserted=True, failed=1)
    assert "FAIL  'admin' must replace the password" in capsys.readouterr().err


def test_a_failed_change_still_fails_the_hunt_claim_once_the_admin_is_retired(
    issued: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The login answered 200, so the fault is the change's and retirement cannot excuse it.
    _serve(
        monkeypatch,
        _Engine(password=_ISSUED, sends_flag=True, change_status=500, change_body={}),
    )
    monkeypatch.setattr(post, "_resolved_services", _hunt_services)
    monkeypatch.setattr(post, "_setup_status", _setup_retired)

    claim = post._verify_hunt(
        database="dfe", ingest_url="http://ingest/ingest", marker="m", table="main"
    )

    assert claim == post.Claim(asserted=True, failed=1)
    assert "FAIL  'admin' must replace the password" in capsys.readouterr().err


def test_a_refused_login_skips_the_hunt_claim_once_the_admin_is_retired(
    issued: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _serve(monkeypatch, _Engine(password="not-the-env-password", sends_flag=True))
    monkeypatch.setattr(post, "_resolved_services", _hunt_services)
    monkeypatch.setattr(post, "_setup_status", _setup_retired)

    claim = post._verify_hunt(
        database="dfe", ingest_url="http://ingest/ingest", marker="m", table="main"
    )

    assert claim == post.SKIPPED
    assert "SKIP  the bootstrap admin is retired" in capsys.readouterr().err


def _no_response(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args, 1, "", "TimeoutError: timed out")


def _exec_hangs(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    raise subprocess.TimeoutExpired(args, timeout)


def _exec_cannot_start(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    raise OSError(errno.ENOMEM, os.strerror(errno.ENOMEM))


_UNANSWERED = pytest.mark.parametrize(
    "unanswered",
    [_no_response, _exec_hangs, _exec_cannot_start],
    ids=["no-response", "exec-hung", "exec-not-started"],
)


def _over_the_transport(
    monkeypatch: pytest.MonkeyPatch,
    serve: Callable[[str, dict, str], tuple[int, object] | None],
    unanswered: Callable[[list[str], float], subprocess.CompletedProcess],
) -> None:
    """Carry each request through the real transport, `serve` giving None for one that gets no answer."""

    def _run(args: list[str], **kwargs):
        spec = json.loads(kwargs["env"][post.API_REQUEST_KEY])
        answer = serve(spec["url"], json.loads(spec["body"]), spec["token"])
        if answer is None:
            return unanswered(args, kwargs["timeout"])
        status, body = answer
        return subprocess.CompletedProcess(args, 0, f"{status}\n{json.dumps(body)}", "")

    monkeypatch.setattr(post.subprocess, "run", _run)
    monkeypatch.setattr(post, "in_stack", lambda: True)


def test_a_change_that_never_started_puts_dotenv_back(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine was never asked, so it still holds the issued password even with every later request unanswered."""
    engine = _Engine(password=_ISSUED, sends_flag=True)
    calls: list[str] = []

    def _logged_in_then_nothing(url: str, payload: dict, token: str):
        calls.append(url)
        if len(calls) == 1:
            return engine.post_json(url, payload, token=token)
        return None

    _over_the_transport(monkeypatch, _logged_in_then_nothing, _exec_cannot_start)

    login = post.login(base=_BASE)

    assert login.token == ""
    assert "did not take the new one" in login.fault
    assert issued.read_text(encoding="utf-8") == _ENV
    assert engine.password == _ISSUED


@pytest.mark.parametrize(
    "unanswered", [_no_response, _exec_hangs], ids=["no-response", "exec-hung"]
)
def test_a_change_with_no_answer_and_no_login_after_keeps_the_new_password(
    issued: Path,
    monkeypatch: pytest.MonkeyPatch,
    unanswered: Callable[[list[str], float], subprocess.CompletedProcess],
) -> None:
    """With neither answer the engine may hold the new password, so env/engine.env keeps it."""
    summary = post.ACCESS_SUMMARY_FILE
    summary.write_text(f"| Admin | `admin` | `{_ISSUED}` |\n", encoding="utf-8")
    engine = _Engine(password=_ISSUED, sends_flag=True)
    calls: list[str] = []

    def _applied_then_silent(url: str, payload: dict, token: str):
        calls.append(url)
        if len(calls) == 1:
            return engine.post_json(url, payload, token=token)
        if url.endswith(post.CHANGE_PASSWORD_PATH):
            engine.post_json(url, payload, token=token)
        return None

    _over_the_transport(monkeypatch, _applied_then_silent, unanswered)

    login = post.login(base=_BASE)

    assert login.token == ""
    assert _recorded(issued) == engine.password != _ISSUED
    assert "access-summary.md still holds the old one" in login.fault
    assert "import urllib" not in login.fault
    assert _ISSUED in summary.read_text(encoding="utf-8")


@_UNANSWERED
def test_a_lost_change_the_engine_did_not_take_puts_dotenv_back(
    issued: Path,
    monkeypatch: pytest.MonkeyPatch,
    unanswered: Callable[[list[str], float], subprocess.CompletedProcess],
) -> None:
    """The issued password still logs in, which settles that the change never landed."""
    engine = _Engine(password=_ISSUED, sends_flag=True)

    def _lost(url: str, payload: dict, token: str):
        if url.endswith(post.CHANGE_PASSWORD_PATH):
            return None
        return engine.post_json(url, payload, token=token)

    _over_the_transport(monkeypatch, _lost, unanswered)

    login = post.login(base=_BASE)

    assert login.token == ""
    assert "import urllib" not in login.fault
    assert issued.read_text(encoding="utf-8") == _ENV
    assert engine.password == _ISSUED


def test_a_run_that_records_nothing_leaves_dotenv_alone_and_still_logs_in(
    issued: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The e2e suite's engine is thrown away, so its rotated password must not reach the found env/engine.env."""
    engine = _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))
    monkeypatch.setattr(post, "RECORD_ROTATION", False, raising=False)

    login = post.login(base=_BASE)
    again = post.login(base=_BASE)

    assert login.fault == ""
    assert login.token
    assert again.fault == ""
    assert issued.read_text(encoding="utf-8") == _ENV
    assert post.os.environ[post.ADMIN_PASSWORD_KEY] == engine.password != _ISSUED


@pytest.mark.parametrize(
    ("record", "where"),
    [
        (True, f"{post.ADMIN_PASSWORD_KEY} in env/engine.env holds the new one"),
        (
            False,
            "this run's environment holds the new one and env/engine.env is unchanged",
        ),
    ],
    ids=["recorded", "this-run-only"],
)
def test_the_replacement_names_where_the_new_password_is(
    issued: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record: bool,
    where: str,
) -> None:
    _serve(monkeypatch, _Engine(password=_ISSUED, sends_flag=True))
    monkeypatch.setattr(post, "RECORD_ROTATION", record)

    assert post.login(base=_BASE).fault == ""

    out = capsys.readouterr()
    assert where in out.out + out.err
