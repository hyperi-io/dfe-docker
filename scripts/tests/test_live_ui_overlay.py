#  Project:      dfe-docker
#  File:         scripts/tests/test_live_ui_overlay.py
#  Purpose:      Assert what the live-ui overlay's start script runs in the checkout, and where it caches
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The live-ui overlay's start script, run in a fake checkout with stand-in npx and node."""

import os
import stat
import subprocess
from pathlib import Path, PurePosixPath

import yaml


def __plain_tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> None:
    """Read a compose tag such as !override or !reset as no value."""
    return None


class _Tags(yaml.SafeLoader):
    """Reads compose's !override and !reset tags as plain values."""


_Tags.add_multi_constructor("!", __plain_tag)

REPO_ROOT = Path(__file__).resolve().parents[2]

_APP = Path("apps") / "dfe-core-ui"
# Logs each call, and whether Turbopack's dev cache is still there as the dev server starts
_NPX = """\
#!/bin/sh
echo "$*" >> calls
if [ "$6" = "dev" ]; then
  if [ -e apps/dfe-core-ui/.next/dev ]; then echo kept; else echo cleared; fi > started
fi
"""
_NODE = "#!/bin/sh\nexit 0\n"
_OVERLAY = REPO_ROOT / "compose" / "live-ui.yml"


def _service() -> dict:
    """The console service as the overlay writes it."""
    overlay = yaml.load(_OVERLAY.read_text(encoding="utf-8"), Loader=_Tags)
    return overlay["services"]["dfe-ui"]


def _stand_in(*, directory: Path, name: str, text: str) -> None:
    """Write one executable stand-in for a binary the start script calls."""
    path = directory / name
    path.write_text(encoding="utf-8", newline="\n", data=text)
    path.chmod(mode=path.stat().st_mode | stat.S_IXUSR)


def test_start_installs_then_runs_next_dev_on_a_cleared_cache(tmp_path: Path) -> None:
    cache = tmp_path / _APP / ".next" / "dev"
    cache.mkdir(parents=True)
    (cache / "stale").write_text(encoding="utf-8", data="built from older source")
    build = tmp_path / _APP / ".next" / "server"
    build.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stand_in(directory=bin_dir, name="npx", text=_NPX)
    _stand_in(directory=bin_dir, name="node", text=_NODE)

    result = subprocess.run(
        args=["sh", "-c", _service()["command"][2]],
        capture_output=True,
        check=False,
        cwd=tmp_path,
        encoding="utf-8",
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        errors="replace",
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    install, dev = (call.split()[2:] for call in calls)
    assert install == ["yarn", "install", "--immutable"]
    assert dev[:4] == ["yarn", "workspace", "dfe-core-ui", "dev"]
    assert (tmp_path / "started").read_text(encoding="utf-8").strip() == "cleared"
    # A host `next build` writes beside the dev cache and is left alone
    assert build.is_dir()


def test_npx_caches_in_the_checkout() -> None:
    service = _service()
    kept = PurePosixPath(service["working_dir"]) / ".yarn"
    cache = PurePosixPath(service["environment"]["NPM_CONFIG_CACHE"])

    # A recreated container keeps only what is in the mounted checkout
    assert cache.is_relative_to(kept)
