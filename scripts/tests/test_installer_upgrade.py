#  Project:      dfe-docker
#  File:         tests/test_installer_upgrade.py
#  Purpose:      Assert what `init --upgrade` removes from a folder, and that a failed one changes nothing
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""`init --upgrade` copies the image's tree over an install and runs the copy."""

import errno
import fcntl
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _stack_lock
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
# A process of the copy's own, as make or stack.py is, which writes after the copy dies
_LATE_WRITE_SECONDS = 1
_INIT_WITH_A_LATE_WRITER = _INIT_THAT_WAITS.replace(
    "Path(sys.argv[1]).touch()\n",
    "import subprocess\n"
    "subprocess.Popen([sys.executable, '-c', "
    f'\'import time; time.sleep({_LATE_WRITE_SECONDS}); open(".env", "w").write("late")\'])\n'
    "Path(sys.argv[1]).touch()\n",
)
# The writer's own parent exits at once, so nothing links the writer to the copy
_INIT_WITH_AN_ORPHANED_WRITER = _INIT_THAT_WAITS.replace(
    "Path(sys.argv[1]).touch()\n",
    "import subprocess\n"
    "late = 'import time; time.sleep("
    f'{_LATE_WRITE_SECONDS}); open(".env", "w").write("late")\'\n'
    "parent = 'import subprocess, sys; subprocess.Popen([sys.executable, \"-c\", sys.argv[1]])'\n"
    "subprocess.run([sys.executable, '-c', parent, late])\n"
    "Path(sys.argv[1]).touch()\n",
)
_INIT_THAT_NAMES_THE_LOCK = _INIT_THAT_EXITS.replace(
    "sys.exit(",
    "import os\nPath('seen-lock').write_text(os.environ.get('DFE_STACK_LOCK_HELD', ''))\nsys.exit(",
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
        if path.name != _stack_lock.LOCK_FILENAME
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


def _upgrade_until_init_waits(
    *, init: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[subprocess.Popen, dict[str, str]]:
    """Start an upgrade in its own process and return it, once `init` waits, with what the folder held before."""
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    ready = tmp_path / "ready"
    _write(files={"config/a.yaml": "old\n"}, root=old)
    _write(
        files={
            "config/a.yaml": "new\n",
            "config/new/b.yaml": "new\n",
            "scripts/installer.py": init,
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
    deadline = time.monotonic() + 30
    while not ready.exists() and upgrade.poll() is None:
        assert time.monotonic() < deadline, "the upgrade never reached init"
        time.sleep(0.05)
    return upgrade, before


@pytest.mark.parametrize(
    "init",
    [
        pytest.param(_INIT_THAT_WAITS, id="init-waits"),
        pytest.param(_INIT_WITH_A_LATE_WRITER, id="a-grandchild-writes-late"),
        pytest.param(_INIT_WITH_AN_ORPHANED_WRITER, id="an-orphan-writes-late"),
    ],
)
def test_an_upgrade_stopped_by_sigterm_leaves_the_folder_as_it_was(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, init: str
) -> None:
    upgrade, before = _upgrade_until_init_waits(
        init=init, monkeypatch=monkeypatch, tmp_path=tmp_path
    )
    try:
        with _stack_lock.stack_lock(directory=tmp_path / "folder") as free:
            assert not free, "the upgrade does not hold the stack lock"
        upgrade.send_signal(signal.SIGTERM)
        code = upgrade.wait(timeout=30)
    finally:
        upgrade.kill()

    assert code == 128 + signal.SIGTERM
    with _stack_lock.stack_lock(directory=tmp_path / "folder") as free:
        assert free
    time.sleep(_LATE_WRITE_SECONDS * 2)
    assert _held(root=tmp_path / "folder") == before


def test_a_killed_upgrade_keeps_what_it_replaced_until_one_finishes(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    upgrade, before = _upgrade_until_init_waits(
        init=_INIT_THAT_WAITS, monkeypatch=monkeypatch, tmp_path=tmp_path
    )
    upgrade.kill()
    upgrade.wait(timeout=30)
    folder, new = tmp_path / "folder", tmp_path / "new"
    assert _held(root=folder) != before
    monkeypatch.setattr(installer, "REPO_ROOT", new)
    _write(files={"scripts/installer.py": _INIT_THAT_EXITS}, root=new)
    since = {".env": "mine\n", "env/mine.env": "mine\n"}
    _write(files=since, root=folder)

    assert installer._upgrade(argv=["1"], image="image", target=folder) == 1

    [aside] = folder.glob(".dfe-upgrade-replaced-*")
    assert aside.stat().st_mode & 0o777 == 0o700
    assert {name: _held(root=aside).get(name) for name in since} == since
    assert f"{aside.name}/" in capsys.readouterr().out
    held = _held(root=folder)
    assert {k: v for k, v in held.items() if not k.startswith(aside.name)} == before


def test_a_kill_while_the_backup_is_removed_leaves_no_part_of_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    _write(files={"config/a.yaml": "old\n"}, root=old)
    _write(
        files={"config/a.yaml": "new\n", "scripts/installer.py": _INIT_THAT_EXITS},
        root=new,
    )
    folder.mkdir()
    monkeypatch.setattr(installer, "REPO_ROOT", old)
    installer._copy_tree(target=folder)
    _write(files={".env": "old\n"}, root=folder)
    monkeypatch.setattr(installer, "REPO_ROOT", new)
    remove = shutil.rmtree

    def killed_partway(path: Path, **kwargs: bool) -> None:
        if kwargs or not Path(path).name.startswith(installer.KEPT_DIR):
            remove(path, **kwargs)
            return
        (Path(path) / ".env").unlink()
        raise KeyboardInterrupt

    signals = (signal.SIGINT, signal.SIGTERM)
    handlers = {number: signal.getsignal(number) for number in signals}
    try:
        with monkeypatch.context() as patched:
            patched.setattr(installer.shutil, "rmtree", killed_partway)
            with pytest.raises(KeyboardInterrupt):
                installer._upgrade(argv=["0"], image="image", target=folder)
    finally:
        # The interrupted run never reached the lines that put these back
        for number, handler in handlers.items():
            signal.signal(number, handler)
    upgraded = {
        name: text
        for name, text in _held(root=folder).items()
        if not name.startswith(installer.KEPT_DIR)
    }

    assert installer._upgrade(argv=["1"], image="image", target=folder) == 1

    assert _held(root=folder) == upgraded


@pytest.mark.parametrize(
    ("lock", "said"),
    [
        pytest.param("free", "", id="free"),
        pytest.param("absent", "had no", id="no-lock-file-yet"),
        pytest.param("unsupported", "cannot lock", id="a-filesystem-without-locks"),
        pytest.param("held", "", id="held-by-another"),
    ],
)
def test_an_upgrade_runs_under_the_stack_lock(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lock: str,
    said: str,
) -> None:
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    _write(files={"config/a.yaml": "old\n"}, root=old)
    _write(
        files={
            "config/a.yaml": "new\n",
            "scripts/installer.py": _INIT_THAT_NAMES_THE_LOCK,
        },
        root=new,
    )
    folder.mkdir()
    monkeypatch.setattr(installer, "REPO_ROOT", old)
    installer._copy_tree(target=folder)
    if lock != "absent":
        (folder / _stack_lock.LOCK_FILENAME).touch()
    before = _held(root=folder)
    monkeypatch.setattr(installer, "REPO_ROOT", new)
    monkeypatch.delenv(_stack_lock.HELD_ENV, raising=False)

    if lock == "held":
        with _stack_lock.stack_lock(directory=folder):
            with pytest.raises(installer.InstallerError, match="nothing was changed"):
                installer._upgrade(argv=["0"], image="image", target=folder)
        assert _held(root=folder) == before
        return
    if lock == "unsupported":

        def no_locks(_descriptor: int, _operation: int) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(fcntl, "flock", no_locks)

    assert installer._upgrade(argv=["0"], image="image", target=folder) == 0

    seen = (folder / "seen-lock").read_text(encoding="utf-8")
    assert seen == "1"
    assert _stack_lock.HELD_ENV not in os.environ
    out = capsys.readouterr().out
    assert ("warning:" in out) is bool(said)
    assert said in out


@pytest.mark.parametrize(
    "folder",
    [
        installer.KEPT_DIR,
        f"{installer.KEPT_DIR}.partial",
        f"{installer.KEPT_DIR}.done",
        ".dfe-upgrade-replaced-20260101T000000000000Z",
    ],
)
def test_git_ignores_the_copies_an_upgrade_makes_of_secrets(folder: str) -> None:
    ignored = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", f"{folder}/held"],
        check=False,
        cwd=Path(installer.__file__).parent.parent,
    )

    assert ignored.returncode == 0


def test_a_second_ctrl_c_does_not_cut_the_restore_short(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old, new, folder = tmp_path / "old", tmp_path / "new", tmp_path / "folder"
    _write(files={"config/a.yaml": "old\n", "config/b.yaml": "old\n"}, root=old)
    _write(
        files={
            "config/a.yaml": "new\n",
            "config/b.yaml": "new\n",
            "scripts/installer.py": _INIT_THAT_EXITS,
        },
        root=new,
    )
    folder.mkdir()
    monkeypatch.setattr(installer, "REPO_ROOT", old)
    installer._copy_tree(target=folder)
    before = _held(root=folder)
    monkeypatch.setattr(installer, "REPO_ROOT", new)
    copy = shutil.copy2

    def copy_then_ctrl_c(source: Path, destination: Path) -> None:
        copy(source, destination)
        if installer.KEPT_DIR in Path(source).parts:
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(installer.shutil, "copy2", copy_then_ctrl_c)

    try:
        code = installer._upgrade(argv=["1"], image="image", target=folder)
    except KeyboardInterrupt:
        pytest.fail("Ctrl-C stopped the restore")

    assert code == 1

    monkeypatch.undo()
    assert _held(root=folder) == before
