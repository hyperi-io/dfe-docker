#  Project:      dfe-docker
#  File:         tests/tool_gate.py
#  Purpose:      Skip a test that needs a missing tool on a laptop, fail it in CI
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The gate a test takes before it runs `make` or `docker`."""

import os
import shutil

import pytest


def need_tools(*tools: str) -> None:
    """Fail in CI, where a skip reads as a pass, and skip elsewhere, when a tool is not on PATH."""
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if not missing:
        return
    reason = f"not on PATH: {', '.join(missing)}"
    if os.environ.get("CI"):
        pytest.fail(reason)
    pytest.skip(reason)
