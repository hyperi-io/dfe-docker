#  Project:      dfe-docker
#  File:         scripts/tests/test_kafka_start.py
#  Purpose:      Assert how the Apache Kafka broker starts and how it is judged healthy
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""kafka/start.sh run against stand-in Kafka scripts, and the compose health check against a local server."""

import os
import socket
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

_START = REPO_ROOT / "kafka" / "start.sh"

# Stands in for Kafka's setup class: answers as SETUP_EXIT and SETUP_SAYS say
_RUN_CLASS = """\
#!/bin/sh
echo "${KAFKA_HOME-unset} ${KAFKA_EXPORTER_HOME-unset}" > "$(dirname "$0")/setup-env"
echo "$SETUP_SAYS" >&2
exit "$SETUP_EXIT"
"""
_SERVER_START = '#!/bin/sh\necho "started $*"\n'

_CLUSTER = "this-cluster"
_FORMATTED = (
    "Log directory {data} is already formatted. "
    "Use --ignore-formatted to ignore this directory and format the others."
)

# ApiVersions version 0, correlation id 1, no client id
_API_VERSIONS = bytes.fromhex("0000000a0012000000000001ffff")
# Size, correlation id 1, error code 0 and one API's key and versions
_ANSWER = bytes.fromhex("0000001000000001000000000001001200000003")
# UNSUPPORTED_VERSION in the same frame
_ERROR = bytes.fromhex("0000001000000001002300000001001200000003")


def _start(
    tmp_path: Path, *, setup_exit: int, says: str, args: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """Run start.sh with its image paths moved under tmp_path."""
    kafka = tmp_path / "kafka"
    (kafka / "bin").mkdir(parents=True)
    for name, text in (
        ("kafka-run-class.sh", _RUN_CLASS),
        ("kafka-server-start.sh", _SERVER_START),
    ):
        stand_in = kafka / "bin" / name
        stand_in.write_text(encoding="utf-8", newline="\n", data=text)
        stand_in.chmod(0o755)

    says = says.replace("{data}", str(tmp_path / "data"))
    script = _START.read_text(encoding="utf-8")
    for image_path, here in (
        ("/opt/kafka", kafka),
        ("/var/lib/kafka/data", tmp_path / "data"),
        ("/tmp/kafka-config", tmp_path / "config"),
    ):
        assert image_path in script
        script = script.replace(image_path, str(here))
    (tmp_path / "start.sh").write_text(encoding="utf-8", newline="\n", data=script)

    return subprocess.run(
        ["bash", str(tmp_path / "start.sh"), *args],
        capture_output=True,
        check=False,
        encoding="utf-8",
        env={
            "PATH": os.environ["PATH"],
            "KAFKA_HOME": "/image/kafka",
            "KAFKA_EXPORTER_HOME": "/image/exporter",
            "SETUP_EXIT": str(setup_exit),
            "SETUP_SAYS": says,
            "CLUSTER_ID": _CLUSTER,
        },
        timeout=30,
    )


def _volume(tmp_path: Path, *, cluster: str | None) -> None:
    """Make the data directory, formatted for a cluster when one is named."""
    (tmp_path / "data").mkdir()
    if cluster is not None:
        (tmp_path / "data" / "meta.properties").write_text(
            encoding="utf-8",
            newline="\n",
            data=f"#\nnode.id=1\nversion=1\ncluster.id={cluster}\n",
        )


@pytest.mark.parametrize(
    ("setup_exit", "says", "cluster"),
    [
        pytest.param(0, "Formatting metadata directory", None, id="new volume"),
        pytest.param(1, _FORMATTED, _CLUSTER, id="formatted volume"),
    ],
)
def test_the_broker_starts(
    tmp_path: Path, setup_exit: int, says: str, cluster: str | None
) -> None:
    _volume(tmp_path, cluster=cluster)

    result = _start(
        tmp_path, setup_exit=setup_exit, says=says, args=("--override", "a=b c")
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        f"started {tmp_path}/config/server.properties --override a=b c\n"
    )
    # setup would write either variable into server.properties
    assert (tmp_path / "kafka" / "bin" / "setup-env").read_text() == "unset unset\n"


@pytest.mark.parametrize(
    ("says", "cluster"),
    [
        pytest.param("Invalid cluster.id", _CLUSTER, id="another failure"),
        pytest.param(_FORMATTED, "another-cluster", id="another cluster"),
        pytest.param(_FORMATTED, f"{_CLUSTER}-2", id="longer cluster id"),
        pytest.param(_FORMATTED, None, id="no meta.properties"),
        pytest.param(
            "The listener is already formatted wrongly",
            _CLUSTER,
            id="other text saying already formatted",
        ),
    ],
)
def test_a_setup_failure_stops_the_start_and_shows_why(
    tmp_path: Path, says: str, cluster: str | None
) -> None:
    _volume(tmp_path, cluster=cluster)

    result = _start(tmp_path, setup_exit=1, says=says)

    assert result.returncode == 1
    assert says.replace("{data}", str(tmp_path / "data")) in result.stderr
    assert result.stdout == ""


def test_an_unwritable_data_dir_stops_the_start(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes any directory")
    (tmp_path / "data").mkdir(mode=0o500)

    result = _start(tmp_path, setup_exit=0, says="")

    assert result.returncode == 1
    assert "cannot write" in result.stderr
    assert not (tmp_path / "kafka" / "bin" / "setup-env").exists()


def _probe(*, port: int) -> int:
    """Run the Apache broker's compose health check against a port, returning its exit code."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text("utf-8"))
    test = compose["services"]["kafka-apache"]["healthcheck"]["test"]
    assert test[:3] == ["CMD", "/bin/bash", "-c"]
    assert "/dev/tcp/localhost/9092" in test[3]
    script = test[3].replace("$$", "$").replace("localhost/9092", f"127.0.0.1/{port}")
    return subprocess.run(
        ["/bin/bash", "-c", script], capture_output=True, check=False, timeout=30
    ).returncode


@pytest.mark.parametrize(
    ("answer", "healthy"),
    [
        pytest.param(_ANSWER, True, id="answers"),
        pytest.param(None, False, id="accepts and never answers"),
        pytest.param(b"HTTP/1.0 400 Bad Request\r\n\r\n", False, id="not Kafka"),
        pytest.param(_ANSWER[:-1], False, id="cut answer"),
        pytest.param(_ERROR, False, id="error code"),
    ],
)
def test_the_broker_is_healthy_only_when_it_answers(
    answer: bytes | None, healthy: bool
) -> None:
    asked: list[bytes] = []
    done = threading.Event()

    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.1)

        def serve() -> None:
            while not done.is_set():
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    received = b""
                    while len(received) < len(_API_VERSIONS):
                        chunk = connection.recv(64)
                        if not chunk:
                            break
                        received += chunk
                    asked.append(received)
                    if answer is None:
                        done.wait(20)
                    else:
                        connection.sendall(answer)

        thread = threading.Thread(target=serve)
        thread.start()
        code = _probe(port=server.getsockname()[1])
        done.set()
        thread.join(timeout=20)

    assert set(asked) == {_API_VERSIONS}
    assert (code == 0) is healthy


def test_a_closed_port_is_unhealthy() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]

    assert _probe(port=port) != 0
