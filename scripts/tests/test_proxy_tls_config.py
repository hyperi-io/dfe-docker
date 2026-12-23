#  Project:      dfe-docker
#  File:         tests/test_proxy_tls_config.py
#  Purpose:      Hold each console TLS proxy config to its plain config plus marked blocks
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The *.tls.yaml proxy configs are their plain configs with marked TLS blocks added and nothing else.

The plain config is what every stack runs and the TLS one is what DFE_PROXY_TLS=true mounts instead, so an edit made to one alone would leave the two stacks routing differently without any check noticing. Past each file's own header comment, stripping the blocks between the markers has to give back the plain file exactly.

dfe-hyperdx-proxy's TLS chains repeat the filters of the plain chain that follows each one, because YAML cannot point at a node that carries no anchor, so those copies are held equal too.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PROXY_DIR = REPO_ROOT / "config" / "proxy"

_BEGIN = "# BEGIN TLS"
_END = "# END TLS"
_PAIRS = [("envoy.yaml", "envoy.tls.yaml"), ("hyperdx.yaml", "hyperdx.tls.yaml")]
# Per config: shared listeners, TLS-only ones, dual HTTP/TLS
_LISTENERS = [
    (
        "envoy.yaml",
        "envoy.tls.yaml",
        {"hyperdx-embed": "8091", "ingress": "8080"},
        {"receiver-ingest": "8443"},
        False,
    ),
    (
        "hyperdx.yaml",
        "hyperdx.tls.yaml",
        {"hyperdx-api": "8000", "hyperdx-app": "8090"},
        {},
        True,
    ),
]
# The listener whose TLS settings every other TLS listener of both configs repeats
_CONSOLE_TLS_LISTENER = "ingress"
# Every listener that terminates TLS, by config
_TLS_LISTENERS = [
    ("envoy.tls.yaml", "ingress"),
    ("envoy.tls.yaml", "hyperdx-embed"),
    ("envoy.tls.yaml", "receiver-ingest"),
    ("hyperdx.tls.yaml", "hyperdx-app"),
    ("hyperdx.tls.yaml", "hyperdx-api"),
]
# What every TLS listener takes: TLS 1.3 only, so no suite list, and the hybrid post-quantum groups ahead of P-384
_CONSOLE_TLS_PARAMS = {
    "ecdh_curves": ["MLKEM1024", "X25519MLKEM768", "P-384"],
    "tls_minimum_protocol_version": "TLSv1_3",
}
_LISTENER_ITEM = "    - "
_LISTENER_NAME = re.compile(r"^    [ -] name: (\S+)$")
# The key a filter chain's network filters sit under, with or without the list dash.
_FILTERS_KEYS = ("filters:", "- filters:")


def _filters_blocks(*, text: str) -> list[tuple[bool, list[str]]]:
    """Return every `filters:` block in file order, each with whether it sits inside a TLS block."""
    lines = text.splitlines()
    blocks = []
    inside = False
    for index, line in enumerate(lines):
        marker = line.strip()
        if marker == _BEGIN:
            inside = True
        elif marker == _END:
            inside = False
        if marker not in _FILTERS_KEYS:
            continue
        column = len(line) - len(line.lstrip(" -"))
        body = []
        for following in lines[index + 1 :]:
            indent = len(following) - len(following.lstrip(" "))
            if following.strip() and indent <= column:
                break
            body.append(following)
        blocks.append((inside, body))
    return blocks


def _listeners(*, text: str) -> dict[str, list[str]]:
    """Return each listener's lines by listener name, from `listeners:` to the next key at its level."""
    blocks = {}
    current = []
    inside = False
    for line in text.splitlines():
        if line == "  listeners:":
            inside = True
            continue
        if not (inside):
            continue
        if line.strip() and not (line.startswith("   ")):
            break
        if line.startswith(_LISTENER_ITEM):
            current = []
        current.append(line)
        match = _LISTENER_NAME.match(line)
        if match:
            blocks[match.group(1)] = current
    return blocks


def _past_header(*, text: str) -> str:
    """Return text from its first line that is not a comment, so each file keeps a header of its own."""
    lines = text.splitlines(keepends=True)
    start = next(
        (index for index, line in enumerate(lines) if not (line.startswith("#"))),
        len(lines),
    )
    return "".join(lines[start:])


def _strip_tls(*, text: str) -> str:
    """Return text with every block from a BEGIN TLS line to its END TLS line removed, both markers included."""
    kept = []
    inside = False
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        marker = line.strip()
        if marker == _BEGIN:
            if inside:
                raise ValueError(f"line {number}: {_BEGIN!r} inside an open block")
            inside = True
        elif marker == _END:
            if not (inside):
                raise ValueError(f"line {number}: {_END!r} with no block open")
            inside = False
        elif not (inside):
            kept.append(line)
    if inside:
        raise ValueError(f"{_BEGIN!r} is never closed")
    return "".join(kept)


@pytest.mark.parametrize(("plain", "tls"), _PAIRS)
def test_stripping_the_tls_blocks_gives_back_the_plain_config(
    plain: str, tls: str
) -> None:
    plain_text = (PROXY_DIR / plain).read_text(encoding="utf-8")
    tls_text = (PROXY_DIR / tls).read_text(encoding="utf-8")

    assert _past_header(text=_strip_tls(text=tls_text)) == _past_header(text=plain_text)


@pytest.mark.parametrize(("plain", "tls", "listeners", "tls_only", "dual"), _LISTENERS)
def test_every_listener_terminates_tls_once_and_only_in_the_tls_config(
    plain: str,
    tls: str,
    listeners: dict[str, str],
    tls_only: dict[str, str],
    dual: bool,
) -> None:
    encrypted = _listeners(text=(PROXY_DIR / tls).read_text(encoding="utf-8"))
    unencrypted = _listeners(text=(PROXY_DIR / plain).read_text(encoding="utf-8"))

    assert sorted(encrypted) == sorted({**listeners, **tls_only})
    assert sorted(unencrypted) == sorted(listeners)
    for name, port in {**listeners, **tls_only}.items():
        block = "\n".join(encrypted[name])
        assert f"port_value: {port}" in block
        assert block.count("transport_socket:") == 1, name
        assert ("transport_protocol: tls" in block) == dual, name
        assert ("tls_inspector" in block) == dual, name
        if name in unencrypted:
            assert "transport_socket:" not in "\n".join(unencrypted[name])


def _tls_socket(*, listener: str, name: str = "envoy.tls.yaml") -> dict:
    """Return the downstream TLS settings one listener of a TLS config serves, anchors resolved."""
    loaded = yaml.safe_load((PROXY_DIR / name).read_text(encoding="utf-8"))
    named = {item["name"]: item for item in loaded["static_resources"]["listeners"]}
    return named[listener]["filter_chains"][0]["transport_socket"]


@pytest.mark.parametrize(("name", "listener"), _TLS_LISTENERS)
def test_a_listener_on_the_console_certificate_serves_the_console_tls_settings(
    listener: str, name: str
) -> None:
    settings = _tls_socket(listener=_CONSOLE_TLS_LISTENER)

    assert _tls_socket(listener=listener, name=name) == settings


@pytest.mark.parametrize(("name", "listener"), _TLS_LISTENERS)
def test_every_tls_listener_refuses_anything_below_tls_13(
    listener: str, name: str
) -> None:
    settings = _tls_socket(listener=listener, name=name)
    params = settings["typed_config"]["common_tls_context"]["tls_params"]

    assert params == _CONSOLE_TLS_PARAMS


def test_each_tls_chain_repeats_the_plain_filters_after_it() -> None:
    blocks = _filters_blocks(
        text=(PROXY_DIR / "hyperdx.tls.yaml").read_text(encoding="utf-8")
    )
    copies = [index for index, (inside, _) in enumerate(blocks) if inside]

    assert copies, "no TLS chain carries filters of its own, so nothing was compared"
    for index in copies:
        assert index + 1 < len(blocks)
        assert not (blocks[index + 1][0])
        assert blocks[index][1] == blocks[index + 1][1]


@pytest.mark.parametrize(
    "text",
    [
        f"{_BEGIN}\nkept: no\n",
        f"{_END}\n",
        f"{_BEGIN}\n{_BEGIN}\n{_END}\n",
    ],
)
def test_an_unbalanced_marker_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        _strip_tls(text=text)
