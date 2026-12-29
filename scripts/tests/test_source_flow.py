#  Project:      dfe-docker
#  File:         tests/test_source_flow.py
#  Purpose:      Assert test_source.py points the flow case at the receiver's published UDP ports
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The flow case sends UDP from this machine, so the wrapper hands the runner the host ports .env publishes and refuses a run that has none."""

from pathlib import Path

import pytest

import test_source

PORTS = {"DFE_RECEIVER_NETFLOW_PORT": "2055", "DFE_RECEIVER_SFLOW_PORT": "6343"}
FLOW_FLAGS = {
    "--flow-host": "192.0.2.7",
    "--flow-netflow-port": "2055",
    "--flow-sflow-port": "6343",
}


@pytest.mark.parametrize(
    ("case", "expected"), [("flow", FLOW_FLAGS), ("edgestream-hub", {})]
)
def test_the_runner_gets_the_flow_flags_for_the_flow_case_alone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    expected: dict[str, str],
) -> None:
    walked = []

    def walk(runner: list[str], env: dict[str, str]) -> int:
        walked.append(runner)
        return 0

    for key, value in PORTS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DFE_POST_HOST", "192.0.2.7")
    monkeypatch.setenv(test_source._ADMIN_PASSWORD_KEY, "set")
    monkeypatch.setattr(test_source, "_load_env_file", lambda **_: None)
    monkeypatch.setattr(test_source, "_load_dotenv", lambda: None)
    monkeypatch.setattr(test_source, "_infra_repo", lambda flag: tmp_path)
    monkeypatch.setattr(test_source, "_engine_repo", lambda flag: tmp_path)
    monkeypatch.setattr(test_source, "_runner_python", lambda flag: "python3")
    monkeypatch.setattr(test_source, "_archive_exec", list)
    monkeypatch.setattr(test_source, "_receiver_token", lambda **_: "token")
    monkeypatch.setattr(test_source, "walk", walk)

    assert test_source.main(argv=["--case", case]) == 0

    [runner] = walked
    given = {
        flag: runner[index + 1]
        for index, flag in enumerate(runner)
        if flag.startswith("--flow-")
    }
    assert given == expected


@pytest.mark.parametrize("missing", sorted(PORTS))
@pytest.mark.parametrize("blank", [None, "", "  "])
def test_an_unpublished_port_stops_the_run_naming_its_key(
    monkeypatch: pytest.MonkeyPatch, missing: str, blank: str | None
) -> None:
    for key, value in PORTS.items():
        monkeypatch.setenv(key, value)
    if blank is None:
        monkeypatch.delenv(missing)
    else:
        monkeypatch.setenv(missing, blank)
    with pytest.raises(
        SystemExit, match=f"{missing}.*`make apply SERVICES=dfe-receiver`"
    ):
        test_source._flow_flags(case="flow", host="localhost")
