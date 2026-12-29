#  Project:      dfe-docker
#  File:         tests/test_proxy_tls_guard.py
#  Purpose:      Assert DFE_PROXY_TLS refuses to start without what console TLS needs
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The console TLS prechecks, driven through make itself.

Most of them are parse-time `$(error)`s, reachable from a copy of the Makefile in a directory of its own as in test_origin_guard.py. The auth refusal runs in the .tmp/profile.mk recipe once the resolver has written this run's answer, so the copy gets a stub resolver that writes the footprint a test asks for. It also gets the real helper the Makefile runs while it parses, a real throwaway certificate pair and a stub `docker` that reports the networks a test writes, so no daemon decides an answer.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import proxy_tls
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

# The sentences each guard is recognised by, quoted from the Makefile and scripts/proxy_tls.py.
_BARE_CERT_DIR = "must be a path starting with"
_CLOSED_CERT_DIR = "exists but this user cannot open it"
_CRASHED = "precheck failed before it could check the console TLS setup"
_HTTPS_INGEST = "publishes dfe-proxy's TLS ingest listener"
_HTTP_HYPERDX = "DFE_HYPERDX_APP_URL must start with https://"
_HTTP_OAUTH2 = "DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN must start with https://"
_HTTP_ORIGIN = "DFE_EXTERNAL_ORIGIN must start with https://"
_MINT_NOTICE = "Trust ./certs/ca.crt once"
_MISSING_CERT = "needs the certificate ./certs/console.crt"
_MISSING_KEY = "needs the private key ./certs/console.key"
_NOT_A_DIR = "is not a directory"
_NOT_A_KEY = "is not an unencrypted PEM private key"
_OVERLAP = "overlaps Docker network"
_STALE_NETWORK = "Run `make down` first"
_SUBNET = "cannot hold the TLS network"
_SYMLINK = "is a symlink"
_TYPO = "DFE_PROXY_TLS must be `true` or `false`"
_UNREADABLE_KEY = "./certs/console.key exists but"
_GUARDS = (
    _BARE_CERT_DIR,
    _CLOSED_CERT_DIR,
    _CRASHED,
    _HTTPS_INGEST,
    _HTTP_HYPERDX,
    _HTTP_OAUTH2,
    _HTTP_ORIGIN,
    _MISSING_CERT,
    _MISSING_KEY,
    _NOT_A_DIR,
    _NOT_A_KEY,
    _OVERLAP,
    _STALE_NETWORK,
    _SUBNET,
    _SYMLINK,
    _TYPO,
    _UNREADABLE_KEY,
)

# ORIGIN_GOALS in the Makefile: start, self-test, print env
_GUARDED_GOALS = [
    "dev",
    "ci",
    "up",
    "apply",
    "infra",
    "post",
    "test-source",
    "test-flows",
    "print-compose-env",
]
# The e2e suites, which start a stack per test and join ORIGIN_GOALS under console TLS only.
_E2E_GOALS = ["test-e2e", "test-resilience"]
_TLS_START_GOALS = _GUARDED_GOALS + _E2E_GOALS
# The goals that recreate services on the live network with no `make down` first.
_REUSE_GOALS = ["apply", "apply-services", "infra", *_E2E_GOALS]
# Stopping a stack, checking a file and reading the chain must work whatever TLS needs.
_UNGUARDED_GOALS = [
    "down",
    "clean",
    "creds",
    "init",
    "help",
    "check-compose",
    "print-compose-file",
]

_PROJECT = "dfe-docker"
_TLS_ON = {
    "COMPOSE_PROJECT_NAME": _PROJECT,
    "DFE_EXTERNAL_ORIGIN": "https://dfe.example.test",
    "DFE_PROXY_TLS": "true",
}

# Answers `docker network ls -q` and `docker network inspect` from docker-networks.json in the working directory.
_STUB_DOCKER = """\
#!/usr/bin/env python3
import json
import sys
from pathlib import Path

source = Path("docker-networks.json")
networks = json.loads(source.read_text(encoding="utf-8")) if source.exists() else []
if sys.argv[1:4] == ["network", "ls", "-q"]:
    print("\\n".join(network["Id"] for network in networks))
elif sys.argv[1:3] == ["network", "inspect"]:
    print(json.dumps([network for network in networks if network["Id"] in sys.argv[3:]]))
else:
    sys.exit(1)
"""

# Writes only on a change, as the real resolver does: a FORCE target rewritten on every pass would restart make forever.
_STUB_RESOLVER = """\
from pathlib import Path

target = Path(".tmp/profile.mk")
text = "export DFE_AUTH_RESOLVED := {auth}\\n"
if (not (target.exists())) or (target.read_text(encoding="utf-8") != text):
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(text, encoding="utf-8")
"""

# A goal the copy alone carries, to read back what the Makefile exports to compose.
_PRINT_TLS_ENV = """
.PHONY: print-tls-env
print-tls-env:
\t@echo "$$DFE_PROXY_IP $$DFE_NETWORK_IP_RANGE $$DFE_NETWORK_SUBNET $$DFE_PROXY_CERT_DIR"

.PHONY: print-tls-answer
print-tls-answer:
\t@echo "tls=$$DFE_PROXY_TLS origin=$$DFE_EXTERNAL_ORIGIN bundle=$$DFE_PROXY_CA_BUNDLE"
"""


def _make(
    *, cwd: Path, dry_run: bool = True, goal: str, **overrides: str
) -> subprocess.CompletedProcess[str]:
    """Run one goal with the stub docker first on PATH, then the overrides applied.

    Every DFE_* key, the project name, an outer make's flags and everything it exports to its children are dropped, so a `make check-tests` run passes on none of its own chain.
    """
    dropped = (
        "CLICKHOUSE_HOST",
        "CLICKHOUSE_HTTP_PORT",
        "CLICKHOUSE_PASSWORD",
        "CLICKHOUSE_URL",
        "CLICKHOUSE_USERNAME",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "DEV",
        "LIVE_ENGINE",
        "LIVE_UI",
        "LOCAL",
        "MAKEFLAGS",
        "MAKELEVEL",
        "MFLAGS",
        "PYTHONPYCACHEPREFIX",
        "SERVICES",
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not ((key.startswith("DFE_")) or (key in dropped))
    }
    environment["PATH"] = f"{cwd / 'bin'}{os.pathsep}{environment.get('PATH', '')}"
    environment.update(overrides)
    return subprocess.run(
        ["make", "--no-print-directory", *(["-n"] if dry_run else []), goal],
        capture_output=True,
        check=False,
        cwd=cwd,
        encoding="utf-8",
        env=environment,
        errors="replace",
        text=True,
    )


def _networks(*, cwd: Path, networks: list[tuple[str, str, str]]) -> None:
    """Give the stub docker these (name, subnet, ip_range) networks to report."""
    described = [
        {
            "IPAM": {"Config": [{"IPRange": rng, "Subnet": subnet}]},
            "Id": f"id{index}",
            "Name": name,
        }
        for index, (name, subnet, rng) in enumerate(networks)
    ]
    (cwd / "docker-networks.json").write_text(
        json.dumps(described), encoding="utf-8", newline="\n"
    )


def _resolve_auth(*, auth: bool, cwd: Path) -> None:
    """Point the copy's stub resolver at an auth footprint."""
    (cwd / "scripts" / "resolve_profile.py").write_text(
        _STUB_RESOLVER.format(auth="true" if auth else "false"),
        encoding="utf-8",
        newline="\n",
    )


@pytest.fixture
def makefile(tmp_path: Path) -> Path:
    """A copy of the Makefile with an empty .env, the TLS helper, a stub resolver, a stub docker and a real certificate pair."""
    shutil.copy(dst=tmp_path / "Makefile", src=REPO_ROOT / "Makefile")
    with (tmp_path / "Makefile").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(_PRINT_TLS_ENV)
    (tmp_path / ".env").write_text("", encoding="utf-8", newline="\n")
    (tmp_path / "scripts").mkdir()
    for name in ("_stack_lock.py", "proxy_tls.py"):
        shutil.copy(dst=tmp_path / "scripts" / name, src=REPO_ROOT / "scripts" / name)
    _resolve_auth(auth=False, cwd=tmp_path)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").write_text(
        _STUB_DOCKER, encoding="utf-8", newline="\n"
    )
    (tmp_path / "bin" / "docker").chmod(0o755)
    proxy_tls.throwaway_pair(directory=tmp_path / "certs")
    return tmp_path


@pytest.mark.parametrize("goal", _TLS_START_GOALS)
def test_a_prepared_start_passes_every_guard(goal: str, makefile: Path) -> None:
    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])


@pytest.mark.parametrize("goal", _TLS_START_GOALS)
def test_a_missing_certificate_stops_the_start(goal: str, makefile: Path) -> None:
    (makefile / "certs" / "console.crt").unlink()

    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode != 0
    assert _MISSING_CERT in result.stderr


def test_a_missing_key_stops_the_start(makefile: Path) -> None:
    (makefile / "certs" / "console.key").unlink()

    result = _make(cwd=makefile, goal="ci", **_TLS_ON)

    assert result.returncode != 0
    assert _MISSING_KEY in result.stderr


def test_an_empty_key_stops_the_start(makefile: Path) -> None:
    (makefile / "certs" / "console.key").write_text("", encoding="utf-8", newline="\n")

    result = _make(cwd=makefile, goal="ci", **_TLS_ON)

    assert result.returncode != 0
    assert _NOT_A_KEY in result.stderr


def test_a_symlinked_key_stops_the_start(makefile: Path) -> None:
    (makefile / "certs" / "console.key").rename(makefile / "real.key")
    (makefile / "certs" / "console.key").symlink_to(makefile / "real.key")

    result = _make(cwd=makefile, goal="ci", **_TLS_ON)

    assert result.returncode != 0
    assert _SYMLINK in result.stderr
    assert "cp -L" in result.stderr


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a 0000 file, so nothing is unreadable"
)
def test_an_unreadable_key_is_named_as_unreadable_not_missing(makefile: Path) -> None:
    (makefile / "certs" / "console.key").chmod(0o000)

    result = _make(cwd=makefile, goal="ci", **_TLS_ON)

    assert result.returncode != 0
    assert _UNREADABLE_KEY in result.stderr
    assert _MISSING_KEY not in result.stderr


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root enters a 0000 directory, so nothing is closed"
)
def test_a_cert_dir_this_user_cannot_open_stops_the_start(makefile: Path) -> None:
    (makefile / "certs").chmod(0o000)
    try:
        result = _make(cwd=makefile, goal="ci", **_TLS_ON)
    finally:
        (makefile / "certs").chmod(0o700)

    assert result.returncode != 0
    assert _CLOSED_CERT_DIR in result.stderr


# Answers `network` as the real helper does and dies on `precheck`, before printing anything.
_CRASHING_HELPER = """\
import sys

if sys.argv[1] == "network":
    print("10.207.0.254 10.207.0.0/25")
    raise SystemExit(0)
raise RuntimeError("precheck could not run")
"""


@pytest.mark.parametrize("goal", ["ci", "apply"])
def test_a_precheck_that_crashes_stops_the_start(goal: str, makefile: Path) -> None:
    (makefile / "scripts" / "proxy_tls.py").write_text(
        _CRASHING_HELPER, encoding="utf-8", newline="\n"
    )

    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode != 0
    assert _CRASHED in result.stderr


@pytest.mark.parametrize(
    ("cert_dir", "said"),
    [("certs", _BARE_CERT_DIR), ("./certs/console.crt", _NOT_A_DIR)],
)
def test_a_cert_dir_that_is_no_directory_stops_the_start(
    cert_dir: str, makefile: Path, said: str
) -> None:
    result = _make(
        cwd=makefile, goal="ci", **{**_TLS_ON, "DFE_PROXY_CERT_DIR": cert_dir}
    )

    assert result.returncode != 0
    assert said in result.stderr


@pytest.mark.parametrize("goal", ["ci", *_E2E_GOALS])
def test_an_http_origin_stops_the_start_and_names_the_plain_stack(
    goal: str, makefile: Path
) -> None:
    result = _make(
        cwd=makefile,
        goal=goal,
        **{**_TLS_ON, "DFE_EXTERNAL_ORIGIN": "http://dfe.example.test"},
    )

    assert result.returncode != 0
    assert _HTTP_ORIGIN in result.stderr
    assert "DFE_PROXY_TLS=false to serve plain http" in result.stderr


@pytest.mark.parametrize("goal", _TLS_START_GOALS)
@pytest.mark.parametrize("origin", ["", "  "])
def test_an_unset_origin_takes_https_localhost_and_starts(
    goal: str, makefile: Path, origin: str
) -> None:
    result = _make(
        cwd=makefile,
        goal=goal,
        **{**_TLS_ON, "DFE_EXTERNAL_ORIGIN": origin},
    )

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])


def test_a_schemeless_origin_under_tls_is_told_to_use_https(makefile: Path) -> None:
    result = _make(
        cwd=makefile,
        goal="ci",
        **{**_TLS_ON, "DFE_EXTERNAL_ORIGIN": "dfe.example.test"},
    )

    assert result.returncode != 0
    assert "Set DFE_EXTERNAL_ORIGIN=https://dfe.example.test" in result.stderr


@pytest.mark.parametrize(
    ("url", "refused"),
    [("http://hyperdx.example.test", True), ("https://hyperdx.example.test", False)],
)
def test_a_hyperdx_url_must_be_https_when_set(
    makefile: Path, url: str, refused: bool
) -> None:
    result = _make(cwd=makefile, goal="ci", **{**_TLS_ON, "DFE_HYPERDX_APP_URL": url})

    assert (_HTTP_HYPERDX in result.stderr) == refused
    assert (result.returncode != 0) == refused


@pytest.mark.parametrize("goal", _TLS_START_GOALS)
def test_the_auth_profile_starts_under_tls(goal: str, makefile: Path) -> None:
    _resolve_auth(auth=True, cwd=makefile)

    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])
    assert "cannot start with the auth profile" not in result.stderr


@pytest.mark.parametrize(
    ("url", "refused"),
    [
        ("http://edge.example.test", True),
        ("https://edge.example.test", False),
        ("", False),
    ],
)
def test_an_oauth2_proxy_origin_must_be_https_when_set(
    makefile: Path, refused: bool, url: str
) -> None:
    result = _make(
        cwd=makefile,
        goal="ci",
        **{**_TLS_ON, "DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN": url},
    )

    assert (_HTTP_OAUTH2 in result.stderr) == refused
    assert (result.returncode != 0) == refused


@pytest.mark.parametrize(
    "subnet", ["172.16.1.5/24", "172.16.1.0/26", "10.0.0.0/8", "8.8.8.0/24", "bogus"]
)
def test_a_subnet_that_cannot_hold_the_network_stops_the_start(
    makefile: Path, subnet: str
) -> None:
    result = _make(cwd=makefile, goal="ci", **{**_TLS_ON, "DFE_NETWORK_SUBNET": subnet})

    assert result.returncode != 0
    assert _SUBNET in result.stderr
    assert f"DFE_NETWORK_SUBNET={subnet!r}" in result.stderr


def test_a_subnet_another_network_holds_stops_the_start(makefile: Path) -> None:
    _networks(cwd=makefile, networks=[("other_default", "10.207.0.0/16", "")])

    result = _make(cwd=makefile, goal="ci", **_TLS_ON)

    assert result.returncode != 0
    assert _OVERLAP in result.stderr
    assert "DFE_NETWORK_SUBNET='10.207.0.0/24'" in result.stderr


@pytest.mark.parametrize("goal", _REUSE_GOALS)
@pytest.mark.parametrize(
    ("tls", "pool", "refused"),
    [
        ("true", ("172.16.1.0/24", ""), True),
        ("true", ("10.207.0.0/24", "10.207.0.0/25"), False),
        ("false", ("10.207.0.0/24", "10.207.0.0/25"), True),
        ("false", ("172.16.1.0/24", ""), False),
    ],
)
def test_a_dial_flip_on_a_live_network_needs_a_down_first(
    makefile: Path, goal: str, tls: str, pool: tuple[str, str], refused: bool
) -> None:
    _networks(cwd=makefile, networks=[(f"{_PROJECT}_default", *pool)])

    result = _make(cwd=makefile, goal=goal, **{**_TLS_ON, "DFE_PROXY_TLS": tls})

    assert (_STALE_NETWORK in result.stderr) == refused
    assert (result.returncode != 0) == refused


@pytest.mark.parametrize("goal", ["dev", "ci", "up"])
def test_goals_that_run_down_first_may_meet_the_old_network(
    goal: str, makefile: Path
) -> None:
    _networks(cwd=makefile, networks=[(f"{_PROJECT}_default", "172.16.1.0/24", "")])

    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode == 0, result.stderr
    assert _STALE_NETWORK not in result.stderr


class _ComposeTags(yaml.SafeLoader):
    """Reads a compose merge tag as (tag, items), since `ports: []` without `!reset` unpublishes nothing."""


_ComposeTags.add_multi_constructor(
    "!", lambda loader, tag, node: (tag, loader.construct_sequence(node))
)


def _e2e_chain(*, stdout: str) -> list[str]:
    """Return the compose files a dry-run e2e recipe hands the suite, in order."""
    match = re.search(r"DFE_E2E_COMPOSE_FILES='([^']*)'", stdout)
    assert match, stdout
    return [name for name in match.group(1).split(":") if name]


@pytest.mark.parametrize("goal", _E2E_GOALS)
def test_the_e2e_suites_start_on_the_tls_chain(goal: str, makefile: Path) -> None:
    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode == 0, result.stderr
    assert _e2e_chain(stdout=result.stdout) == ["compose/tls.yml"]


@pytest.mark.parametrize("goal", _E2E_GOALS)
def test_the_e2e_suites_take_the_exposure_opt_outs_under_tls(
    goal: str, makefile: Path
) -> None:
    result = _make(
        cwd=makefile, goal=goal, **{**_TLS_ON, "DFE_INFRA_UIS_EXTERNAL": "false"}
    )

    assert result.returncode == 0, result.stderr
    assert _e2e_chain(stdout=result.stdout) == [
        ".tmp/docker-compose.unpublish.yml",
        "compose/tls.yml",
    ]
    fragment = (makefile / ".tmp" / "docker-compose.unpublish.yml").read_text(
        encoding="utf-8"
    )
    loopback = "${DFE_UI_BIND_HOST:-127.0.0.1}:${DFE_UI_PORT:-3000}:8080"
    assert yaml.load(fragment, Loader=_ComposeTags) == {
        "services": {
            "dfe-hyperdx-proxy": {"ports": ("reset", [])},
            "dfe-proxy": {"ports": ("override", [loopback])},
            "dfe-ui": {"environment": {"HYPERDX_PORT": ""}},
            "kafka-ui": {"ports": ("reset", [])},
        }
    }


@pytest.mark.parametrize("goal", _E2E_GOALS)
def test_the_e2e_suites_keep_their_own_files_with_the_dial_off(
    goal: str, makefile: Path
) -> None:
    shutil.rmtree(makefile / "certs")

    result = _make(
        cwd=makefile,
        goal=goal,
        DFE_EXTERNAL_ORIGIN="http://dfe.example.test",
        DFE_INFRA_UIS_EXTERNAL="false",
        DFE_PROXY_TLS="false",
    )

    assert result.returncode == 0, result.stderr
    assert _e2e_chain(stdout=result.stdout) == []


@pytest.mark.parametrize("tls", ["true", "false"])
def test_the_operators_e2e_files_come_last(makefile: Path, tls: str) -> None:
    result = _make(
        cwd=makefile,
        goal="test-e2e",
        **{**_TLS_ON, "DFE_E2E_COMPOSE_FILES": "rename.yml", "DFE_PROXY_TLS": tls},
    )

    assert result.returncode == 0, result.stderr
    assert _e2e_chain(stdout=result.stdout)[-1] == "rename.yml"


@pytest.mark.parametrize("goal", ["ci", "down", "help"])
@pytest.mark.parametrize("value", ["yes", "1", "True", "TRUE", "true false"])
def test_anything_but_true_or_false_fails_every_goal(
    goal: str, makefile: Path, value: str
) -> None:
    result = _make(cwd=makefile, goal=goal, DFE_PROXY_TLS=value)

    assert result.returncode != 0
    assert _TYPO in result.stderr


def test_an_empty_dial_reads_as_false(makefile: Path) -> None:
    shutil.rmtree(makefile / "certs")

    result = _make(
        cwd=makefile,
        goal="ci",
        DFE_EXTERNAL_ORIGIN="http://dfe.example.test",
        DFE_PROXY_TLS="",
    )
    chain = _make(cwd=makefile, goal="print-compose-file", DFE_PROXY_TLS="")

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])
    assert "compose/tls.yml" not in chain.stdout


@pytest.mark.parametrize(
    ("goal", "tls", "refused"),
    [
        *[(goal, "false", True) for goal in _GUARDED_GOALS],
        *[(goal, "true", False) for goal in _GUARDED_GOALS],
        *[(goal, "false", False) for goal in _UNGUARDED_GOALS],
    ],
)
def test_the_https_ingest_key_needs_the_tls_dial_to_start(
    makefile: Path, goal: str, tls: str, refused: bool
) -> None:
    result = _make(
        cwd=makefile,
        goal=goal,
        **{**_TLS_ON, "DFE_PROXY_TLS": tls, "DFE_RECEIVER_HTTPS_PORT": "8443"},
    )

    assert (result.returncode != 0) == refused, result.stderr
    assert (_HTTPS_INGEST in result.stderr) == refused


@pytest.mark.parametrize(("key", "chained"), [("8443", True), ("", False)])
def test_the_https_ingest_key_chains_its_fragment_only_under_the_dial(
    makefile: Path, key: str, chained: bool
) -> None:
    result = _make(
        cwd=makefile,
        goal="print-compose-file",
        **{**_TLS_ON, "DFE_RECEIVER_HTTPS_PORT": key},
    )

    assert (".tmp/docker-compose.receiver-https.yml" in result.stdout) == chained


@pytest.mark.parametrize("goal", _UNGUARDED_GOALS)
def test_stopping_and_checking_never_need_what_tls_needs(
    goal: str, makefile: Path
) -> None:
    shutil.rmtree(makefile / "certs")
    _resolve_auth(auth=True, cwd=makefile)
    _networks(cwd=makefile, networks=[(f"{_PROJECT}_default", "172.16.1.0/24", "")])

    result = _make(
        cwd=makefile,
        goal=goal,
        COMPOSE_PROJECT_NAME=_PROJECT,
        DFE_EXTERNAL_ORIGIN="http://dfe.example.test",
        DFE_PROXY_TLS="true",
    )

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])


def test_with_the_dial_off_nothing_is_needed(makefile: Path) -> None:
    shutil.rmtree(makefile / "certs")
    _resolve_auth(auth=True, cwd=makefile)

    result = _make(
        cwd=makefile,
        goal="ci",
        DFE_EXTERNAL_ORIGIN="http://dfe.example.test",
        DFE_PROXY_TLS="false",
    )

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])


@pytest.mark.parametrize("goal", _TLS_START_GOALS)
def test_a_start_with_no_dial_set_serves_tls(goal: str, makefile: Path) -> None:
    result = _make(cwd=makefile, goal=goal)

    assert result.returncode == 0, result.stderr
    assert not ([guard for guard in _GUARDS if guard in result.stderr])


def test_with_no_dial_set_make_chains_the_tls_overlay_and_exports_the_answer(
    makefile: Path,
) -> None:
    chain = _make(cwd=makefile, goal="print-compose-file")
    answer = _make(cwd=makefile, dry_run=False, goal="print-tls-answer")

    assert "compose/tls.yml" in chain.stdout
    assert answer.returncode == 0, answer.stderr
    assert answer.stdout.strip() == "tls=true origin=https://localhost bundle="


@pytest.mark.parametrize(
    ("overrides", "want"),
    [
        ({"DFE_PROXY_TLS": "false"}, "tls=false origin= bundle="),
        ({"DFE_PROXY_TLS": ""}, "tls= origin= bundle="),
        (
            {"DFE_EXTERNAL_ORIGIN": "https://dfe.example.test"},
            "tls=true origin=https://dfe.example.test bundle=",
        ),
        (
            {"DFE_PROXY_CA_BUNDLE": "/srv/ca-chain.pem"},
            "tls=true origin=https://localhost bundle=/srv/ca-chain.pem",
        ),
    ],
    ids=["opt-out", "empty", "named-origin", "operators-bundle"],
)
def test_make_exports_what_it_decided_and_adds_no_origin_off_the_dial(
    makefile: Path, overrides: dict[str, str], want: str
) -> None:
    result = _make(cwd=makefile, dry_run=False, goal="print-tls-answer", **overrides)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == want


def test_the_ca_make_minted_is_the_e2e_bundle_unless_the_operator_names_one(
    makefile: Path,
) -> None:
    (makefile / "certs" / "ca.crt").write_text("ca\n", encoding="utf-8", newline="\n")

    result = _make(cwd=makefile, dry_run=False, goal="print-tls-answer")

    assert (
        result.stdout.strip()
        == "tls=true origin=https://localhost bundle=./certs/ca.crt"
    )


@pytest.mark.parametrize("goal", _TLS_START_GOALS)
def test_a_start_with_no_pair_mints_one_for_the_origin_host(
    goal: str, makefile: Path
) -> None:
    shutil.rmtree(makefile / "certs")

    result = _make(cwd=makefile, goal=goal, **_TLS_ON)
    san = subprocess.run(
        ["openssl", "x509", "-noout", "-ext", "subjectAltName"]
        + ["-in", str(makefile / "certs" / "console.crt")],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert _MINT_NOTICE in result.stderr
    assert sorted(path.name for path in (makefile / "certs").iterdir()) == [
        "ca.crt",
        "console.crt",
        "console.key",
    ]
    assert proxy_tls.cert_problem(cert_dir=str(makefile / "certs")) == ""
    assert "DNS:dfe.example.test" in san.stdout


@pytest.mark.parametrize("goal", ["ci", "up"])
def test_a_start_with_a_pair_replaces_nothing_and_says_nothing(
    goal: str, makefile: Path
) -> None:
    before = {path.name: path.read_bytes() for path in (makefile / "certs").iterdir()}

    result = _make(cwd=makefile, goal=goal, **_TLS_ON)

    assert result.returncode == 0, result.stderr
    assert _MINT_NOTICE not in result.stderr
    assert {
        path.name: path.read_bytes() for path in (makefile / "certs").iterdir()
    } == before


@pytest.mark.parametrize(
    ("present", "said"),
    [
        ("ca.crt", "./certs already holds ca.crt"),
        ("console.crt", _MISSING_KEY),
        ("console.key", _MISSING_CERT),
    ],
)
def test_a_start_never_completes_a_directory_that_holds_part_of_a_set(
    makefile: Path, present: str, said: str
) -> None:
    shutil.rmtree(makefile / "certs")
    (makefile / "certs").mkdir()
    (makefile / "certs" / present).write_text("keep\n", encoding="utf-8", newline="\n")

    result = _make(cwd=makefile, goal="ci", **_TLS_ON)

    assert result.returncode != 0
    assert said in result.stderr
    assert [path.name for path in (makefile / "certs").iterdir()] == [present]
    assert (makefile / "certs" / present).read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize(("tls", "chained"), [("true", True), ("false", False)])
def test_the_dial_chains_the_tls_overlay(
    chained: bool, makefile: Path, tls: str
) -> None:
    result = _make(cwd=makefile, goal="print-compose-file", DFE_PROXY_TLS=tls)

    assert ("compose/tls.yml" in result.stdout) == chained


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "10.207.0.254 10.207.0.0/25 10.207.0.0/24 ./certs"),
        (
            {
                "DFE_NETWORK_SUBNET": "10.20.30.0/24",
                "DFE_PROXY_CERT_DIR": "/srv/dfe/certs",
            },
            "10.20.30.254 10.20.30.0/25 10.20.30.0/24 /srv/dfe/certs",
        ),
    ],
)
def test_compose_gets_the_derived_network(
    expected: str, makefile: Path, overrides: dict[str, str]
) -> None:
    result = _make(
        cwd=makefile,
        dry_run=False,
        goal="print-tls-env",
        DFE_PROXY_TLS="true",
        **overrides,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    ("origin", "names"),
    [
        (
            "https://dfe.example.test",
            "DNS:dfe.example.test, DNS:localhost, IP Address:127.0.0.1",
        ),
        (
            "https://[::1]",
            "IP Address:0:0:0:0:0:0:0:1, DNS:localhost, IP Address:127.0.0.1",
        ),
        ("", "DNS:localhost, IP Address:127.0.0.1"),
    ],
)
def test_make_certs_names_the_origin_host(
    makefile: Path, origin: str, names: str
) -> None:
    result = _make(
        cwd=makefile,
        dry_run=False,
        goal="certs",
        DFE_EXTERNAL_ORIGIN=origin,
        DFE_PROXY_CERT_DIR="./minted",
    )
    san = subprocess.run(
        [
            "openssl",
            "x509",
            "-noout",
            "-ext",
            "subjectAltName",
            "-in",
            str(makefile / "minted" / "console.crt"),
        ],
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert names in san.stdout


def test_make_certs_writes_where_a_tls_start_reads_with_the_dial_off(
    makefile: Path,
) -> None:
    result = _make(
        cwd=makefile,
        dry_run=False,
        goal="certs",
        DFE_EXTERNAL_ORIGIN="https://dfe.example.test",
    )

    assert result.returncode != 0
    assert "./certs already holds console.crt, console.key." in result.stderr
