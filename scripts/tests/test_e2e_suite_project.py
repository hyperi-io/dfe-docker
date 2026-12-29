#  Project:      dfe-docker
#  File:         scripts/tests/test_e2e_suite_project.py
#  Purpose:      Assert the e2e suite clears a leftover suite project before it starts
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""A killed run can leave `<project>-e2e` and its volumes behind, so the next run removes them first.

The suite's steps around the stacks are stood in for at the suite's own function
boundaries, and every command it would run is recorded in order.
"""

import contextlib
import ipaddress
import json
import subprocess
from pathlib import Path

import pytest
import yaml

import test_e2e


_HERE = f"{test_e2e.PROJECT_DIR}\n"


@pytest.mark.parametrize(
    ("containers", "volumes", "recorded", "removed"),
    [
        pytest.param("", "", None, True, id="nothing-held"),
        pytest.param(_HERE, "data\n", "dfe-e2e", True, id="a-killed-run"),
        pytest.param("", "data\n", "dfe-e2e", True, id="volumes-of-a-killed-run"),
        pytest.param("", "data\n", None, False, id="someone-elses-volumes"),
        pytest.param(_HERE, "", None, False, id="not-made-by-the-suite"),
        pytest.param("/elsewhere\n", "", "dfe-e2e", False, id="another-directory"),
    ],
)
def test_only_a_suite_project_of_this_checkout_is_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    containers: str,
    volumes: str,
    recorded: str | None,
    removed: bool,
) -> None:
    steps: list[object] = []
    record = tmp_path / "suite-project"
    if recorded:
        record.write_text(recorded, encoding="utf-8")
    listings = {("docker", "ps"): containers, ("docker", "volume"): volumes}

    def _run_cmd(args, capture=False, cwd=None):
        steps.append(list(args))
        out = listings.get(tuple(args[:2]), "")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=out)

    monkeypatch.setattr(test_e2e, "SUITE_PROJECT_FILE", record)
    monkeypatch.setattr(test_e2e, "run_cmd", _run_cmd)
    monkeypatch.setattr(test_e2e, "project_containers", lambda: [])
    monkeypatch.setattr(test_e2e, "running_engine_environment", lambda: {})
    monkeypatch.setattr(test_e2e, "expected_hashes", lambda found: {})
    monkeypatch.setattr(test_e2e, "found_project", lambda: "dfe")
    monkeypatch.setattr(test_e2e, "stack_is_up", lambda: False)
    monkeypatch.setattr(test_e2e, "isolate_suite", lambda project: f"{project}-e2e")
    monkeypatch.setattr(test_e2e, "build_images", lambda **kwargs: None)
    monkeypatch.setattr(
        test_e2e, "run_test", lambda ctx, mode, test, persistent: steps.append("test")
    )
    monkeypatch.setattr(
        test_e2e,
        "put_back",
        lambda ctx, found, expected, suite_project: steps.append("put_back"),
    )
    for key in ("COMPOSE_PROJECT_NAME", "DFE_CONTAINER_PREFIX"):
        monkeypatch.delenv(key, raising=False)

    with contextlib.nullcontext() if removed else pytest.raises(SystemExit):
        test_e2e.run_suite(
            test_e2e.TestContext(), "ci", [_Test()], persistent_services=["clickhouse"]
        )

    leftover = [
        "docker",
        "compose",
        "--project-name",
        "dfe-e2e",
        "--profile",
        "*",
        "down",
        "--volumes",
        "--remove-orphans",
    ]
    if removed:
        assert steps.index(leftover) < steps.index("test") < steps.index("put_back")
    else:
        assert leftover not in steps
        assert "test" not in steps


def test_a_listing_docker_cannot_inspect_is_not_read_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _run_cmd(args, capture=False, cwd=None):
        failed = args[1] == "inspect"
        out = "" if failed else "a\n"
        return subprocess.CompletedProcess(
            args=args, returncode=int(failed), stderr="", stdout=out
        )

    monkeypatch.setattr(test_e2e, "run_cmd", _run_cmd)

    assert test_e2e.project_containers() is None


def test_stack_down_reaches_the_profiles_services_inherit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _run_cmd(args, capture=False, cwd=None):
        commands.append(list(args))
        return subprocess.CompletedProcess(
            args=args, returncode=0, stderr="", stdout=""
        )

    commands = []
    monkeypatch.setattr(name="run_cmd", target=test_e2e, value=_run_cmd)

    test_e2e.stack_down()
    test_e2e.stack_down(keep_services=["clickhouse"])

    assert [command[:4] for command in commands] == [
        ["docker", "compose", "--profile", "*"]
    ] * 3
    assert [command[4] for command in commands] == ["down", "stop", "rm"]


def test_each_config_check_reads_the_config_its_service_mounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(name="TMP_DIR", target=test_e2e, value=tmp_path)

    written = test_e2e.generate_compose_override(
        engine_environment={},
        engine_volumes=[],
        rendered_services=["dfe-loader"],
        services={
            "dfe-loader": "config/loader/grpc.yaml",
            "dfe-receiver": "tests/e2e/configs/receiver-e2e-org.yaml",
        },
    )

    services = yaml.safe_load(Path(written).read_text(encoding="utf-8"))["services"]
    for name in ("dfe-loader", "dfe-receiver"):
        assert services[f"config-check-{name}"]["volumes"] == services[name]["volumes"]
    assert services["config-check-dfe-loader"]["command"] == [
        *services["dfe-loader"]["command"],
        "config-check",
    ]
    assert "command" not in services["config-check-dfe-receiver"]


def test_every_mounted_service_has_the_config_check_the_override_names() -> None:
    one_shots = (test_e2e.PROJECT_DIR / "compose" / "one-shots.yml").read_text(
        encoding="utf-8"
    )

    for name in test_e2e.SERVICE_CONFIG_MOUNTS:
        assert f"  config-check-{name}:\n" in one_shots


def test_isolation_keeps_a_rotated_password_out_of_dotenv_until_it_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(test_e2e, "SUITE_ENV_DIR", tmp_path / "suite-env")
    monkeypatch.setattr(test_e2e.post, "RECORD_ROTATION", True)
    for key in (
        "COMPOSE_PROJECT_NAME",
        "DFE_CONTAINER_PREFIX",
        "DFE_NETWORK_SUBNET",
        "DFE_PROXY_IP",
        "DFE_NETWORK_IP_RANGE",
    ):
        monkeypatch.delenv(key, raising=False)

    test_e2e.isolate_suite("dfe")
    isolated = test_e2e.post.RECORD_ROTATION
    test_e2e.end_isolation()

    assert isolated is False
    assert test_e2e.post.RECORD_ROTATION is True


def test_the_suite_network_avoids_every_subnet_the_daemon_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    held = ["10.207.0.0/24", "10.207.1.0/24", "10.206.255.0/24"]

    def _run_cmd(args, capture=False, cwd=None):
        out = (
            "a\nb\nc\n"
            if args[2] == "ls"
            else json.dumps(
                [{"IPAM": {"Config": [{"Subnet": subnet}]}} for subnet in held]
            )
        )
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=out)

    monkeypatch.setattr(test_e2e, "run_cmd", _run_cmd)
    monkeypatch.setattr(test_e2e, "SUITE_ENV_DIR", tmp_path / "suite-env")
    for key in ("COMPOSE_PROJECT_NAME", "DFE_CONTAINER_PREFIX", "DFE_PROXY_IP"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DFE_NETWORK_SUBNET", "10.207.0.0/24")
    monkeypatch.setenv("DFE_NETWORK_IP_RANGE", "10.207.0.0/25")

    test_e2e.isolate_suite("dfe")
    test_e2e.end_isolation()

    subnet = ipaddress.IPv4Network(test_e2e.os.environ["DFE_NETWORK_SUBNET"])
    assert not any(subnet.overlaps(ipaddress.IPv4Network(net)) for net in held)


class _Test:
    """The fields run_suite reads off a test case."""

    services: dict[str, str] = {}
    sources: tuple = ()
