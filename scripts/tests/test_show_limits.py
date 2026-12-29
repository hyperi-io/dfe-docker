#  Project:      dfe-docker
#  File:         scripts/tests/test_show_limits.py
#  Purpose:      Assert the ceiling `make limits` prints counts one Kafka backend
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""`make limits` with both Kafka backends named: the ceiling is one of them, sidecars and all."""

import shutil
from pathlib import Path

import pytest
import show_limits

_GIB = 2**30


def _printed(*, out: str, label: str) -> float:
    """Return the GiB figure on the line starting with label."""
    line = next(line for line in out.splitlines() if line.startswith(label))
    return float(line.removeprefix(label).split()[0].removesuffix("G"))


def _totals(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, profiles: str
) -> str:
    """Run `make limits` for the profiles and return what it printed."""
    monkeypatch.setenv("PROFILES", profiles)
    assert show_limits.main() == 0
    return capsys.readouterr().out


def test_the_ceiling_leaves_out_the_other_backends_services(
    dotenv: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    if shutil.which("docker") is None:
        pytest.skip("`docker compose config` renders the model this totals")
    alone = [
        _printed(out=_totals(monkeypatch, capsys, backend), label="sum of all limits")
        for backend in ("kafka-apache", "kafka-redpanda")
    ]

    both = _totals(monkeypatch, capsys, "kafka-apache kafka-redpanda")

    assert _printed(out=both, label="realistic ceiling") == max(alone)


def test_the_ceiling_keeps_the_heavier_backend(
    dotenv: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    def service(profile: str, gib: int) -> dict:
        limits = {"memory": str(gib * _GIB)}
        return {"profiles": [profile], "deploy": {"resources": {"limits": limits}}}

    model = {
        "services": {
            "clickhouse": service("clickhouse", 8),
            "kafka-apache": service("kafka-apache", 4),
            "kafka-apache-init": service("kafka-apache", 1),
            "kafka-redpanda": service("kafka-redpanda", 2),
        }
    }
    monkeypatch.setattr(show_limits, "_compose_model", lambda **_: model)

    out = _totals(monkeypatch, capsys, "clickhouse kafka-apache kafka-redpanda")

    assert _printed(out=out, label="realistic ceiling") == 13.0
