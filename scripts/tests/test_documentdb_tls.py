#  Project:      dfe-docker
#  File:         scripts/tests/test_documentdb_tls.py
#  Purpose:      Assert the DocumentDB TLS one-shot renews its pair without breaking the containers that mount it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""hyperdx-documentdb and dfe-hyperdx mount the one-shot's ca and server directories by subpath.

Removing a directory leaves a running container holding the deleted one, so dfe-hyperdx then fails to open its CA file. The one-shot keeps the directories, leaves a valid pair alone and renames each new file into place whole. These run the one-shot's own script against a temp directory, with chown stubbed because the test user is not root.
"""

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


def __plain_tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> None:
    """Read a compose tag such as !override or !reset as no value."""
    return None


ONE_SHOTS = Path(__file__).resolve().parents[2] / "compose" / "one-shots.yml"
FILES = ("ca/ca.crt", "server/tls.key", "server/tls.crt")
REWRITE = "wrote a new CA and gateway certificate"

# The script passes -noenc, which macOS's own openssl lacks
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("openssl") is None,
    reason="needs Linux and its openssl",
)


class _Tags(yaml.SafeLoader):
    """Reads compose's !override and !reset tags as plain values."""


_Tags.add_multi_constructor("!", __plain_tag)


def _digests(*, tls: Path) -> dict[str, str]:
    """Each certificate file's SHA-256, by its path under `tls`."""
    return {
        name: hashlib.sha256((tls / name).read_bytes()).hexdigest() for name in FILES
    }


def _run(*, shims: Path, tls: Path) -> str:
    """Run the one-shot's script against `tls`, with `shims` first on PATH, and return what it printed."""
    services = yaml.load(ONE_SHOTS.read_text(encoding="utf-8"), Loader=_Tags)[
        "services"
    ]
    command = services["hyperdx-documentdb-tls"]["command"][0]
    # compose reads $$ as $
    script = command.replace("cd /tls", f"cd {tls}").replace("$$", "$")
    result = subprocess.run(
        ["sh", "-c", script],
        capture_output=True,
        check=True,
        encoding="utf-8",
        env={"PATH": f"{shims}:/usr/bin:/bin"},
        errors="replace",
        text=True,
    )
    return result.stdout


@pytest.fixture
def tls(tmp_path: Path) -> tuple[Path, Path]:
    """An empty TLS volume and a shim directory whose chown does nothing."""
    shims = tmp_path / "shims"
    shims.mkdir()
    chown = shims / "chown"
    chown.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    chown.chmod(0o755)
    volume = tmp_path / "tls"
    volume.mkdir()
    return volume, shims


def test_a_valid_pair_is_left_alone(tls: tuple[Path, Path]) -> None:
    volume, shims = tls
    assert REWRITE in _run(shims=shims, tls=volume)
    before = _digests(tls=volume)

    assert REWRITE not in _run(shims=shims, tls=volume)
    assert _digests(tls=volume) == before


@pytest.mark.parametrize(
    ("broken", "anothers"),
    [
        pytest.param("ca/ca.crt", False, id="no-ca"),
        pytest.param("server/tls.key", False, id="no-key"),
        pytest.param("server/tls.crt", False, id="no-leaf"),
        pytest.param("ca/ca.crt", True, id="another-ca"),
        pytest.param("server/tls.key", True, id="another-key"),
    ],
)
def test_a_broken_set_is_renewed_in_the_same_directories(
    tls: tuple[Path, Path], tmp_path: Path, broken: str, anothers: bool
) -> None:
    volume, shims = tls
    _run(shims=shims, tls=volume)
    inodes = {name: (volume / name).stat().st_ino for name in ("ca", "server")}
    content = b""
    if anothers:
        other = tmp_path / "other"
        other.mkdir()
        _run(shims=shims, tls=other)
        content = (other / broken).read_bytes()
    before = _digests(tls=volume)
    (volume / broken).write_bytes(content)

    said = _run(shims=shims, tls=volume)
    assert {name: (volume / name).stat().st_ino for name in ("ca", "server")} == inodes
    assert all(_digests(tls=volume)[name] != before[name] for name in FILES)
    assert REWRITE in said
    assert not (list(volume.rglob("*.new")))
    verify = subprocess.run(
        [
            "openssl",
            "verify",
            "-CAfile",
            str(volume / "ca/ca.crt"),
            str(volume / "server/tls.crt"),
        ],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
    )
    assert verify.returncode == 0, verify.stderr
