#  Project:      dfe-docker
#  File:         tests/test_installer_upgrade.py
#  Purpose:      Assert what installer.py's copy of the tree leaves in a folder it upgrades
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""`init --upgrade` copies the image's tree over an install."""

from pathlib import Path

import pytest

import installer


def test_an_upgrade_leaves_only_the_images_own_replay_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    shipped = tree / "demo-generator" / "dfe-transform-elastic-v2"
    shipped.mkdir(parents=True)
    (shipped / "replay.py").write_text("new\n", encoding="utf-8")
    folder = tmp_path / "folder"
    previous = folder / "demo-generator" / "dfe-transform-elastic-v1"
    previous.mkdir(parents=True)
    (previous / "replay.py").write_text("old\n", encoding="utf-8")
    own = folder / "notes.txt"
    own.write_text("mine\n", encoding="utf-8")
    monkeypatch.setattr(installer, "REPO_ROOT", tree)

    installer._copy_tree(target=folder)

    held = sorted(path.name for path in (folder / "demo-generator").iterdir())
    assert held == ["dfe-transform-elastic-v2"]
    assert own.read_text(encoding="utf-8") == "mine\n"
