#  Project:      dfe-docker
#  File:         scripts/tests/test_check_docs.py
#  Purpose:      Pin which documents the link check reads
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""A broken relative link fails the check wherever a shipped document holds it."""

from pathlib import Path

import pytest

import check_docs


@pytest.mark.parametrize(
    "page",
    [
        "README.md",
        "docs/page.md",
        "examples/README.md",
        "examples/syslog/README.md",
    ],
)
@pytest.mark.parametrize(("target", "code"), [("here.txt", 0), ("gone.md", 1)])
def test_a_broken_link_fails_in_every_shipped_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    page: str,
    target: str,
    code: int,
) -> None:
    monkeypatch.setattr(check_docs, "REPO_ROOT", tmp_path)
    (tmp_path / "README.md").write_text("# readme\n", encoding="utf-8")
    document = tmp_path / page
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text(f"[link]({target}#part)\n", encoding="utf-8")
    (document.parent / "here.txt").touch()

    assert check_docs.main() == code
