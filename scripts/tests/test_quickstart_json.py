#  Project:      dfe-docker
#  File:         scripts/tests/test_quickstart_json.py
#  Purpose:      Assert the quickstart.json a release carries reads every value from the files it names
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on scripts/quickstart_json.py, which need make and nothing else."""

import json
import shutil
from pathlib import Path

import pytest

import quickstart_json
import resolve_profile
from _common import SERVICE_PROFILES_FILE, demo_pack_names

IMAGE = "ghcr.io/hyperi-io/dfe-docker"


def _pack(*, manifest: object, name: str, root: Path) -> None:
    (root / name).mkdir()
    text = manifest if isinstance(manifest, str) else json.dumps(manifest)
    (root / name / "demo.json").write_text(text, encoding="utf-8")


def test_schema_2_lists_the_packs_in_directory_order(tmp_path: Path) -> None:
    _pack(manifest={"sources": []}, name="demo", root=tmp_path)
    _pack(
        manifest={"title": "Theatre", "use_case": "/solutions/t/"},
        name="demo-theatre",
        root=tmp_path,
    )
    _pack(
        manifest={"title": " Cyber ", "use_case": "/solutions/"},
        name="demo-cyber",
        root=tmp_path,
    )
    (tmp_path / "demo-notes.json").write_text("{}", encoding="utf-8")

    packs = quickstart_json.demo_packs(image=IMAGE, root=tmp_path, version="1.2.3")

    assert [(pack["name"], pack["title"]) for pack in packs] == [
        ("cyber", "Cyber"),
        ("theatre", "Theatre"),
    ]
    for pack in packs:
        tag = f"demo-{pack['name']}"
        assert pack["latest"] == [
            f"docker compose -f oci://{IMAGE}:{tag} up -d -y",
            f"docker compose -f oci://{IMAGE}:{tag} run --rm secrets-init login",
        ]
        assert pack["pinned"] == [
            f"docker compose -f oci://{IMAGE}:{tag}-1.2.3 up -d -y",
            f"docker compose -f oci://{IMAGE}:{tag}-1.2.3 run --rm secrets-init login",
        ]
    assert (
        quickstart_json.demo_packs(image=IMAGE, root=tmp_path / "x", version="1") == []
    )


@pytest.mark.parametrize(
    ("name", "manifest", "match"),
    [
        pytest.param("demo-a", "[", "not readable JSON", id="malformed"),
        pytest.param("demo-a", [], "no JSON object", id="not-an-object"),
        pytest.param("demo-a", {"use_case": "/solutions/"}, "`title`", id="no-title"),
        pytest.param(
            "demo-a", {"title": " ", "use_case": "/solutions/"}, "`title`", id="blank"
        ),
        pytest.param("demo-a", {"title": "A"}, "`use_case`", id="no-use-case"),
        pytest.param(
            "demo-a",
            {"title": "A", "use_case": "https://hyperi.io/solutions/"},
            "`use_case`",
            id="full-url",
        ),
        pytest.param(
            "demo-a", {"title": "A", "use_case": "solutions"}, "`use_case`", id="bare"
        ),
        pytest.param(
            "demo-Cyber",
            {"title": "A", "use_case": "/solutions/"},
            "lower-case words",
            id="bad-name",
        ),
    ],
)
def test_a_pack_it_cannot_describe_is_refused(
    tmp_path: Path, name: str, manifest: object, match: str
) -> None:
    _pack(manifest=manifest, name=name, root=tmp_path)

    with pytest.raises(quickstart_json.QuickstartJsonError, match=match):
        quickstart_json.demo_packs(image=IMAGE, root=tmp_path, version="1.2.3")


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        pytest.param(["include:\n  - a.yml\n"], "2.20.0", id="include"),
        pytest.param(["ports: !reset []\n", "include:\n"], "2.20.0", id="newest-wins"),
        pytest.param(
            ["    env_file:\n      - path: env/a.env\n        required: false\n"],
            "2.24.0",
            id="env-file",
        ),
        pytest.param(
            ["        volume:\n          subpath: a\n"], "2.26.0", id="subpath"
        ),
    ],
)
def test_min_compose_is_the_newest_feature_used(
    texts: list[str], expected: str
) -> None:
    assert quickstart_json.min_compose(texts=texts) == expected


def test_compose_text_with_no_known_feature_is_refused() -> None:
    with pytest.raises(quickstart_json.QuickstartJsonError):
        quickstart_json.min_compose(texts=["services: {}\n"])


def test_the_console_url_is_the_one_next_auth_is_handed() -> None:
    text = "      NEXTAUTH_URL: ${DFE_EXTERNAL_ORIGIN:-http://localhost}:${DFE_UI_PORT:-3000}\n"

    assert quickstart_json.console_url(compose_text=text) == "http://localhost:3000"


def test_a_release_document_from_the_committed_files() -> None:
    if shutil.which("make") is None:
        pytest.skip("the default profile is read through make")
    profiles = resolve_profile.parse_yaml(
        text=SERVICE_PROFILES_FILE.read_text(encoding="utf-8")
    )["profiles"]

    default = quickstart_json.default_profile()
    document = quickstart_json.quickstart(
        default=default,
        image="ghcr.io/hyperi-io/dfe-docker",
        profiles=profiles,
        stack_version="2.2.2",
        version="9.9.9",
    )

    assert document["schema"] == 2
    assert document["kind"] == "compose"
    assert document["packs"][0] == {
        "name": "cyber",
        "title": "Cyber",
        "use_case": "/solutions/security-monitoring/",
        "latest": [
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-cyber up -d -y",
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-cyber run --rm secrets-init login",
        ],
        "pinned": [
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-cyber-9.9.9 up -d -y",
            "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-cyber-9.9.9 run --rm secrets-init login",
        ],
    }
    assert [pack["name"] for pack in document["packs"]] == demo_pack_names()
    # Each pack lists the same two lines, with only its tag changed
    for pack in document["packs"]:
        for form, suffix in (("latest", ""), ("pinned", "-9.9.9")):
            ref = f"ghcr.io/hyperi-io/dfe-docker:demo-{pack['name']}{suffix}"
            assert pack[form] == [
                f"docker compose -f oci://{ref} up -d -y",
                f"docker compose -f oci://{ref} run --rm secrets-init login",
            ]
    assert [entry["name"] for entry in document["profiles"]] == [default]
    assert document["profiles"][0]["default"] is True
    assert document["profiles"][0]["transport"] in {"grpc", "kafka"}
    assert {key: document[key] for key in ("up", "demo")} == {
        "up": {
            "latest": [
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose up -d -y",
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose run --rm secrets-init login",
            ],
            "pinned": [
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose-9.9.9 up -d -y",
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose-9.9.9 run --rm secrets-init login",
            ],
        },
        "demo": {
            "latest": [
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo up -d -y",
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo run --rm secrets-init login",
            ],
            "pinned": [
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-9.9.9 up -d -y",
                "docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo-9.9.9 run --rm secrets-init login",
            ],
        },
    }
    assert quickstart_json._version_key(document["min_compose"]) >= (2, 34, 0)
    assert document["login"] == "printed by the second command in `up` and `demo`"
    assert "dfe-docker:compose down`" in document["notes"]["up"]
    assert "dfe-docker:demo down -v`" in document["notes"]["demo"]
    for note in document["notes"].values():
        assert "second command prints" in note
        assert "dfe-first-login" not in note
        assert ";" not in note


def test_an_unknown_default_profile_is_refused() -> None:
    with pytest.raises(quickstart_json.QuickstartJsonError, match="default profile"):
        quickstart_json.quickstart(
            default="single",
            image="ghcr.io/hyperi-io/dfe-docker",
            profiles={"slim": {"transport": "grpc"}},
            stack_version="2.2.2",
            version="9.9.9",
        )


def test_print_stack_refuses_a_prerelease_pin(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse() -> str:
        raise quickstart_json.stack.StackError("pins 2.2.2-rc.5, a prerelease")

    monkeypatch.setattr(quickstart_json.stack, "release_pin", refuse)
    monkeypatch.setattr("sys.argv", ["quickstart_json.py", "--print-stack"])
    assert quickstart_json.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "prerelease" in captured.err
