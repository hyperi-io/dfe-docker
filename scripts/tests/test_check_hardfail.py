#  Project:      dfe-docker
#  File:         tests/test_check_hardfail.py
#  Purpose:      Assert no compose image can resolve to an undigested reference
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Every `image:` in docker-compose.yml and its part files resolves to a digest.

The hard-fail run beside this proves an unpinned stack aborts, but compose stops at the FIRST missing variable, so it says nothing about the images behind it. These cases pin the shapes instead: which references the reader accepts, which it refuses, and that the committed files are clean.
"""

from pathlib import Path

import pytest

import check_hardfail


def _compose(tmp_path: Path, monkeypatch, body: str) -> None:
    """Point the checker at a compose file carrying `body`, with no part files."""
    path = tmp_path / "docker-compose.yml"
    path.write_text(f"services:\n{body}", encoding="utf-8", newline="\n")
    monkeypatch.setattr(check_hardfail, "COMPOSE_FILE", path)
    monkeypatch.setattr(check_hardfail, "COMPOSE_PART_FILES", (), raising=False)


_DIGEST = "@sha256:" + "a" * 64


def test_the_committed_compose_files_have_no_undigested_image() -> None:
    assert check_hardfail._undigested_images() == []


def test_an_image_in_a_part_file_is_held_to_the_same_rule(
    tmp_path: Path, monkeypatch
) -> None:
    _compose(tmp_path, monkeypatch, "  kafka: {}\n")
    part = tmp_path / "compose" / "oauth2-proxy.yml"
    part.parent.mkdir()
    part.write_text(
        "services:\n  proxy:\n    image: quay.io/oauth2-proxy:v7.15.4\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(check_hardfail, "COMPOSE_PART_FILES", (part,), raising=False)

    assert check_hardfail._undigested_images() == [
        "compose/oauth2-proxy.yml:3: quay.io/oauth2-proxy:v7.15.4"
    ]


def test_a_mandatory_pin_is_accepted(tmp_path: Path, monkeypatch) -> None:
    _compose(
        tmp_path,
        monkeypatch,
        "  ch:\n    image: clickhouse/clickhouse-server:${CLICKHOUSE_VERSION:?pin it}\n",
    )

    assert check_hardfail._undigested_images() == []


def test_a_default_carrying_a_digest_is_accepted(tmp_path: Path, monkeypatch) -> None:
    _compose(
        tmp_path,
        monkeypatch,
        f"  proxy:\n    image: quay.io/oauth2-proxy:${{PROXY_VERSION:-v7.15.4{_DIGEST}}}\n",
    )

    assert check_hardfail._undigested_images() == []


def test_a_default_tag_with_no_digest_is_refused(tmp_path: Path, monkeypatch) -> None:
    _compose(
        tmp_path,
        monkeypatch,
        "  ui:\n    image: ghcr.io/hyperi-io/dfe-ui:${DFE_UI_VERSION:-latest}\n",
    )

    findings = check_hardfail._undigested_images()

    assert len(findings) == 1
    assert "dfe-ui" in findings[0]


def test_a_literal_tag_is_refused(tmp_path: Path, monkeypatch) -> None:
    _compose(tmp_path, monkeypatch, "  kafka:\n    image: apache/kafka:4.1.0\n")

    assert len(check_hardfail._undigested_images()) == 1


def test_a_registry_default_does_not_stand_in_for_the_tag(
    tmp_path: Path, monkeypatch
) -> None:
    """The tag is the LAST interpolation -- a digest in the registry prefix is not one."""
    _compose(
        tmp_path,
        monkeypatch,
        f"  engine:\n    image: ${{IMAGE_REGISTRY:-ghcr.io/hyperi-io{_DIGEST}}}"
        "/dfe-engine:${DFE_ENGINE_VERSION:-latest}\n",
    )

    assert len(check_hardfail._undigested_images()) == 1


def test_the_finding_names_the_file_and_line(tmp_path: Path, monkeypatch) -> None:
    _compose(tmp_path, monkeypatch, "  kafka:\n    image: apache/kafka:4.1.0\n")

    assert check_hardfail._undigested_images()[0].startswith("docker-compose.yml:3:")


def test_a_prerelease_pin_fails_before_the_compose_checks(capsys, monkeypatch) -> None:
    def refuse() -> str:
        raise check_hardfail.StackError(
            "'deployment.example.yaml' pins 2.2.2-rc.5, a prerelease."
        )

    monkeypatch.setattr(check_hardfail, "release_pin", refuse)
    assert check_hardfail.main() == 1
    captured = capsys.readouterr()
    assert "prerelease" in captured.out + captured.err


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        ("2.2.2", "the stack pin is 2.2.2\n"),
        ("2.2.2-fix.1", "the stack pin is 2.2.2-fix.1\n"),
        (
            "2.2.2-rc.5",
            "the stack pin is 2.2.2-rc.5 (prerelease allowed for this branch)",
        ),
    ],
    ids=["release", "fix-recut", "rc-opted-in"],
)
def test_a_release_pin_is_reported_before_the_compose_checks(
    capsys, monkeypatch, pin: str, expected: str
) -> None:
    def no_required_vars() -> list[str]:
        return []

    def pinned() -> str:
        return pin

    monkeypatch.setattr(check_hardfail, "release_pin", pinned)
    monkeypatch.setattr(check_hardfail, "_required_compose_vars", no_required_vars)
    assert check_hardfail.main() == 1
    captured = capsys.readouterr()
    assert expected in captured.out + captured.err
