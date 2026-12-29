#  Project:      dfe-docker
#  File:         tests/test_make_clean.py
#  Purpose:      Assert `make clean` drops what outlives the volumes it deletes
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The files `make clean` removes, by running the real recipe over a stand-in `docker`.

A demo install record left behind has the next `make demo-stop` delete whatever source the operator has since created under a demo's name.
"""

import os
import shutil
import subprocess
from pathlib import Path

import demo
from _common import REPO_ROOT
from tool_gate import need_tools


def test_make_clean_removes_the_demo_record_and_the_instance_indexes(
    tmp_path: Path,
) -> None:
    need_tools("make")
    checkout = tmp_path / "dfe"
    bindir = tmp_path / "bin"
    record = checkout / demo.INSTALLED_FILE.relative_to(REPO_ROOT)
    index = checkout / "env" / "dfe-loader.instances"
    kept = checkout / "env" / "engine.env"
    for written in (record, index, kept):
        written.parent.mkdir(parents=True, exist_ok=True)
        written.write_text("{}\n", encoding="utf-8")
    shutil.copy(REPO_ROOT / "Makefile", checkout / "Makefile")
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    docker.chmod(0o755)
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COMPOSE_", "DFE_", "MAKE")) and key != "MFLAGS"
    }
    environment["PATH"] = f"{bindir}{os.pathsep}{environment['PATH']}"

    # -o leaves demo-clear, which needs the engine, unrun
    result = subprocess.run(
        ["make", "-o", "demo-clear", "clean"],
        capture_output=True,
        check=False,
        cwd=checkout,
        encoding="utf-8",
        env=environment,
        errors="replace",
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert not record.exists()
    assert not index.exists()
    assert kept.exists()
