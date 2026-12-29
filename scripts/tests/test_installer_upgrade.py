#  Project:      dfe-docker
#  File:         tests/test_installer_upgrade.py
#  Purpose:      Assert what `init --upgrade` removes from a folder, and that a failed one changes nothing
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""`init --upgrade` copies the image's tree over an install and runs the copy."""

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import installer

_REPLAY = "demo-generator/dfe-transform-elastic-{}/replay.py"
# Stands in for the folder's copy of installer.py: it writes what init writes, then exits as told
_INIT_THAT_EXITS = """\
import sys
from pathlib import Path

for name in (".env", ".dfe-update-pending", "env/engine.env", "env/minted.env", ".tmp/profile.mk", "access-summary.md"):
    Path(name).parent.mkdir(exist_ok=True)
    Path(name).write_text("new\\n", encoding="utf-8")
sys.exit(int(sys.argv[1]))
"""


_INIT_THAT_WAITS = _INIT_THAT_EXITS.replace(
    "sys.exit(int(sys.argv[1]))\n",
    "import time\nPath(sys.argv[1]).touch()\ntime.sleep(10)\n",
)
_UPGRADE_PROCESS = """\
import sys
from pathlib import Path

scripts, new, folder, ready = sys.argv[1:]
sys.path.insert(0, scripts)
import installer

installer.REPO_ROOT = Path(new)
raise SystemExit(installer._upgrade(argv=[ready], image="image", target=Path(folder)))
"""


def _write(*, files: dict[str, str], root: Path) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(exist_ok=True, parents=True)
        (root / name).write_text(text, encoding="utf-8")


def _held(*, root: Path) -> dict[str, str]:
    """Return every file under `root` and every directory, so a leftover of either shows."""
    return {
        path.relative_to(root).as_posix(): (
            "" if path.is_dir() else path.read_text(encoding="utf-8")
        )
        for path in root.rglob("*")
    }


@pytest.mark.parametrize(
    ("listed", "old_replay_stays"),
    [
        pytest.param(True, False, id="the-last-copy-left-a-list"),
        pytest.param(False, True, id="an-install-older-than-the-list"),
    ],
)
def test_an_upgrade_removes_only_what_the_last_copy_installed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    listed: bool,
    old_replay_stays: bool,
) -> None:
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    _write(files={_REPLAY.format("v1"): "old\n"}, root=old)
    _write(files={_REPLAY.format("v2"): "new\n"}, root=new)
    folder.mkdir()
    monkeypatch.setattr(installer, "REPO_ROOT", old)
    installer._copy_tree(target=folder)
    if not listed:
        (folder / installer.INSTALLED_LIST).unlink()
    own = {
        "demo-generator/dfe-transform-elastic-v1/mine.py": "mine\n",
        "demo-generator/notes.txt": "mine\n",
        "notes.txt": "mine\n",
    }
    _write(files=own, root=folder)
    monkeypatch.setattr(installer, "REPO_ROOT", new)

    installer._copy_tree(target=folder)

    held = _held(root=folder)
    assert {name: held.get(name) for name in own} == own
    assert held[_REPLAY.format("v2")] == "new\n"
    assert (_REPLAY.format("v1") in held) is old_replay_stays


@pytest.mark.parametrize(
    "code", [pytest.param(1, id="init-fails"), pytest.param(0, id="init-passes")]
)
def test_an_upgrade_is_whole_or_not_at_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    _write(files={"config/a.yaml": "old\n", _REPLAY.format("v1"): "old\n"}, root=old)
    _write(
        files={
            "config/a.yaml": "new\n",
            "config/new/b.yaml": "new\n",
            "scripts/installer.py": _INIT_THAT_EXITS,
            _REPLAY.format("v2"): "new\n",
        },
        root=new,
    )
    folder.mkdir()
    monkeypatch.setattr(installer, "REPO_ROOT", old)
    installer._copy_tree(target=folder)
    _write(files={".env": "old\n", "env/engine.env": "old\n"}, root=folder)
    before = _held(root=folder)
    monkeypatch.setattr(installer, "REPO_ROOT", new)

    done = installer._upgrade(argv=[str(code)], image="image", target=folder)

    assert done == code
    after = _held(root=folder)
    if code:
        assert after == before
        return
    assert after[".env"] == after["config/a.yaml"] == "new\n"
    assert _REPLAY.format("v1") not in after


def test_an_upgrade_stopped_by_sigterm_leaves_the_folder_as_it_was(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    ready = tmp_path / "ready"
    _write(files={"config/a.yaml": "old\n"}, root=old)
    _write(
        files={
            "config/a.yaml": "new\n",
            "config/new/b.yaml": "new\n",
            "scripts/installer.py": _INIT_THAT_WAITS,
        },
        root=new,
    )
    folder.mkdir()
    monkeypatch.setattr(installer, "REPO_ROOT", old)
    installer._copy_tree(target=folder)
    _write(files={".env": "old\n", "env/engine.env": "old\n"}, root=folder)
    before = _held(root=folder)
    scripts = str(Path(installer.__file__).parent)
    upgrade = subprocess.Popen(
        [sys.executable, "-c", _UPGRADE_PROCESS, scripts, new, folder, ready]
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists() and upgrade.poll() is None:
            assert time.monotonic() < deadline, "the upgrade never reached init"
            time.sleep(0.05)
        upgrade.send_signal(signal.SIGTERM)
        code = upgrade.wait(timeout=30)
    finally:
        upgrade.kill()

    assert code == 128 + signal.SIGTERM
    assert _held(root=folder) == before
