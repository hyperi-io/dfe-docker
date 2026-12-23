#  Project:      dfe-docker
#  File:         tests/test_hyperdx.py
#  Purpose:      Assert the engine is pointed at dfe-hyperdx, and dfe-hyperdx at the engine
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The two halves of the dfe-hyperdx control surface, and the console's embed, as a profile resolves them.

The engine drives dfe-hyperdx's team, connections and sources over a token it signs
itself, so it has to know dfe-hyperdx is there; dfe-hyperdx has to verify that token
against the engine's JWKS. With either half unset a source added through the
console never gets its dfe-hyperdx view, and the engine answers 503 `hyperdx_absent`.
Its session signing key comes from `make init`, or the fork signs with a key
published upstream; so does its token encryption key, in a format it parses.

Read the way compose reads it: the `.tmp/profile.mk` values resolve_profile writes for a profile, expanded over the `${NAME:-default}` and `${NAME:+value}` forms docker-compose.yml uses.
"""

import re
from pathlib import Path

import pytest

import init
import post
import resolve_profile
from _common import COMPOSE_FILE, RENDERED_PROFILES, REPO_ROOT

_CONSOLE_SERVICE = "dfe-ui"
_ENGINE_SERVICE = "dfe-engine"
_HYPERDX_SERVICE = "dfe-hyperdx"
_SESSION_KEY = "EXPRESS_SESSION_SECRET"
_TOKEN_KEY = "TOKEN_ENCRYPTION_KEY"
# The file `make init` mints dfe-hyperdx's own secrets into, which compose hands the container
_HYPERDX_ENV = "hyperdx.env"
# The hex form of the two the fork's tokenEncryption.ts parseEncryptionKey accepts.
_HEX_AES256 = re.compile(r"[0-9a-f]{64}")
_IN_STACK_HYPERDX = "http://dfe-hyperdx:8000"
_JWKS_URL = "http://dfe-engine:8000/.well-known/jwks.json"

_INTERPOLATION = re.compile(r"\$\{([A-Z0-9_]+):([-+])([^{}]*)\}")

# Every key a profile resolution must decide for itself, whatever the developer's
# own environment says.
_FOOTPRINT_KEYS = (
    "DFE_PROFILE",
    "DFE_HYPERDX_ENABLED",
    "DFE_HYPERDX_BASE_URL",
    "DFE_HYPERDX_RESOLVED",
    "DFE_HYPERDX_RESOLVED_BASE_URL",
    "KAFKA_BACKEND",
)

# The dials for the fixed identity a proxy used to stamp on every dfe-hyperdx request.
# `oidc-proxy` ignores it, so one left anywhere reads as an identity that still
# works. check_compose holds the proxies to adding no identity header at all.
_RETIRED_IDENTITY = "DFE_HYPERDX_IDENTITY_"
_PROXY_CONFIGS = (
    "config/proxy/envoy.yaml",
    "config/proxy/envoy.tls.yaml",
    "config/proxy/hyperdx.yaml",
    "config/proxy/hyperdx.tls.yaml",
)


def _service_environment(*, service: str) -> dict[str, str]:
    """Return one service's `environment:` block as {key: compose template}."""
    found: dict[str, str] = {}
    in_service = False
    in_environment = False
    for raw in COMPOSE_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not (line) or line.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 2:
            in_service = line == f"{service}:"
            in_environment = False
            continue
        if not (in_service):
            continue
        if indent == 4:
            in_environment = line == "environment:"
            continue
        if in_environment and indent == 6:
            key, _, value = line.partition(": ")
            found[key] = value
    if not (found):
        raise AssertionError(
            f"{COMPOSE_FILE.name} gives {service} no environment block"
        )
    return found


def _expand(*, template: str, values: dict[str, str]) -> str:
    """Resolve `${NAME:-default}` and `${NAME:+value}` innermost first, as compose interpolates them."""
    while (match := _INTERPOLATION.search(template)) is not None:
        name, operator, word = match.groups()
        value = values.get(name, "").strip()
        if operator == "-":
            replacement = value or word
        else:
            replacement = word if value else ""
        template = template[: match.start()] + replacement + template[match.end() :]
    return template


def _exports(
    *,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    tmp_path: Path,
    **environment: str,
) -> dict[str, str]:
    """Return the make exports resolve_profile writes for one profile."""
    written = tmp_path / ".tmp" / "profile.mk"
    monkeypatch.setattr(resolve_profile, "PROFILE_MK", written)
    # Set before deleting, so teardown also removes what .env loads during the run.
    for key in _FOOTPRINT_KEYS:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    monkeypatch.setenv("DFE_PROFILE", profile)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)

    assert resolve_profile.main() == 0

    values: dict[str, str] = {}
    for line in written.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition(":=")
        values[name.replace("export", "").strip()] = value.strip()
    return values


def _engine_hyperdx(*, exports: dict[str, str]) -> tuple[str, str]:
    """Return the (enabled, base URL) the engine container receives."""
    environment = _service_environment(service=_ENGINE_SERVICE)
    return (
        _expand(template=environment["DFE_ENGINE_HYPERDX_ENABLED"], values=exports),
        _expand(template=environment["DFE_ENGINE_HYPERDX_BASE_URL"], values=exports),
    )


def _console_hyperdx_port(*, exports: dict[str, str]) -> str:
    """Return the embed port dfe-ui receives, which it reads as dfe-hyperdx being there."""
    environment = _service_environment(service=_CONSOLE_SERVICE)
    return _expand(template=environment["HYPERDX_PORT"], values=exports)


@pytest.mark.parametrize("profile", RENDERED_PROFILES)
def test_every_profile_points_the_engine_at_its_hyperdx(
    dotenv: Path, monkeypatch: pytest.MonkeyPatch, profile: str, tmp_path: Path
) -> None:
    exports = _exports(monkeypatch=monkeypatch, profile=profile, tmp_path=tmp_path)

    assert _engine_hyperdx(exports=exports) == ("true", _IN_STACK_HYPERDX)
    assert _console_hyperdx_port(exports=exports) == "8091"
    moved = {**exports, "DFE_HYPERDX_EMBED_PORT": "18091"}
    assert _console_hyperdx_port(exports=moved) == "18091"


def test_the_operator_toggle_moves_the_engine_with_the_containers(
    dotenv: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One DFE_HYPERDX_ENABLED, whether it comes from the profile or from .env.

    Switched off, the engine is left holding nothing.
    """
    exports = _exports(
        monkeypatch=monkeypatch,
        profile="single",
        tmp_path=tmp_path,
        DFE_HYPERDX_ENABLED="false",
    )

    assert _HYPERDX_SERVICE not in exports["DFE_SERVICES"].split()
    assert _engine_hyperdx(exports=exports) == ("false", "")
    assert _console_hyperdx_port(exports=exports) == ""
    # A port left in .env must not bring the console's HyperDX views back
    moved = {**exports, "DFE_HYPERDX_EMBED_PORT": "18091"}
    assert _console_hyperdx_port(exports=moved) == ""


def test_hyperdx_does_not_start_without_core(
    dotenv: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exports = _exports(
        monkeypatch=monkeypatch,
        profile="single",
        tmp_path=tmp_path,
        DFE_CORE_ENABLED="false",
        DFE_HYPERDX_ENABLED="true",
    )

    assert _HYPERDX_SERVICE not in exports["DFE_SERVICES"].split()
    assert _engine_hyperdx(exports=exports) == ("false", "")
    assert _console_hyperdx_port(exports=exports) == ""


def test_an_external_hyperdx_is_the_one_the_engine_is_given(
    dotenv: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    external = "http://observability.example.test:8000"
    exports = _exports(
        monkeypatch=monkeypatch,
        profile="single",
        tmp_path=tmp_path,
        DFE_HYPERDX_BASE_URL=external,
    )

    assert _engine_hyperdx(exports=exports) == ("true", external)


def test_hyperdx_verifies_the_engines_token() -> None:
    environment = _service_environment(service=_HYPERDX_SERVICE)

    # A literal, so no .env or env/hyperdx.env value can switch the mode
    assert environment["DFE_AUTH_MODE"] == "oidc-proxy"
    assert _expand(template=environment["DFE_ENGINE_JWKS_URL"], values={}) == _JWKS_URL


@pytest.mark.parametrize("key", [_SESSION_KEY, _TOKEN_KEY])
def test_hyperdx_reads_each_key_make_init_mints_from_its_own_file(key: str) -> None:
    # A compose `environment:` entry would outvote the minted value in env/hyperdx.env
    assert key not in _service_environment(service=_HYPERDX_SERVICE)
    assert key in init.GENERATED_SECRETS[_HYPERDX_ENV]
    # Unset is exactly what `make post` refuses on dfe-hyperdx.
    assert post.WEAK_SECRET_DEFAULTS[key] == ("", _HYPERDX_SERVICE)


def test_the_session_key_is_a_signing_key() -> None:
    assert init.GENERATED_SECRETS[_HYPERDX_ENV][_SESSION_KEY] >= 32


def test_the_minted_token_key_is_one_hyperdx_parses() -> None:
    """dfe-hyperdx refuses to start unless the key is 64 hex chars or base64 of 32 bytes."""
    minted = init._mint(_TOKEN_KEY)

    assert _HEX_AES256.fullmatch(minted)
    assert len(bytes.fromhex(minted)) == 32


@pytest.mark.parametrize("key", [_SESSION_KEY, _TOKEN_KEY])
def test_an_env_file_that_predates_a_hyperdx_key_gets_one_and_keeps_it(
    dotenv: Path, key: str
) -> None:
    hyperdx_env = dotenv.parent / "env" / _HYPERDX_ENV
    hyperdx_env.parent.mkdir()
    older = "".join(
        f"{other}=already-minted-value\n"
        for other in init.GENERATED_SECRETS[_HYPERDX_ENV]
        if other != key
    )
    hyperdx_env.write_text(older, encoding="utf-8", newline="\n")

    init._top_up_secrets(dotenv_path=hyperdx_env)
    topped_up = hyperdx_env.read_text(encoding="utf-8")
    init._top_up_secrets(dotenv_path=hyperdx_env)

    assert topped_up.startswith(older)
    minted = [
        line.partition("=")[2]
        for line in topped_up.splitlines()
        if line.startswith(f"{key}=")
    ]
    assert [len(value) for value in minted] == [
        init.GENERATED_SECRETS[_HYPERDX_ENV][key]
    ]
    assert hyperdx_env.read_text(encoding="utf-8") == topped_up


def test_nothing_stamps_an_identity_hyperdx_no_longer_reads() -> None:
    texts = {
        name: (REPO_ROOT / name).read_text(encoding="utf-8") for name in _PROXY_CONFIGS
    }
    texts[COMPOSE_FILE.name] = COMPOSE_FILE.read_text(encoding="utf-8")

    for name, text in sorted(texts.items()):
        assert _RETIRED_IDENTITY not in text, (
            f"{name} still carries {_RETIRED_IDENTITY}"
        )
