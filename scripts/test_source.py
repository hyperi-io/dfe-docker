#!/usr/bin/env python3

#  Project:   dfe-docker
#  File:      scripts/test_source.py
#  Purpose:   Run dfe-infra's post-deploy source acceptance runner against this compose stack
#  Language:  Python
#
#  License:   BUSL-1.1
#  Copyright: (c) 2026 HYPERI PTY LIMITED
#
#  Usage:
#    ./scripts/test_source.py                                   # the filebeat case
#    ./scripts/test_source.py --case cloudwatch --aws-service cloudtrail
#    ./scripts/test_source.py --case elastic                    # dfe-transform-elastic
#    ./scripts/test_source.py --case vector                     # dfe-transform-vector
#    ./scripts/test_source.py -- --keep --per-module 5          # flags for the runner
#    DFE_INFRA_DIR=../dfe-infra ./scripts/test_source.py

"""The post-deploy source test, on the compose stack, over its published ports.

An operator's first real act on a working deployment is to add a source and see
data land. The runner that drives that -- the console in a browser, the engine
API, the datastore, the archive -- lives in dfe-infra
(``scripts/acceptance/source/run.py``) and is the same one the Kubernetes lanes
call through ``dfe-ops acceptance --suite source``. A copy here would be a
second definition of what the test IS, and the two would answer differently the
first time a step changed.

What this repo owns is the wiring: which ports the stack publishes, which
container the archive assertion runs inside, and where this deployment's admin
login comes from. The Kubernetes lane reads those from the cluster; here they
come from ``.env``, which is this deployment's own record of them.

It owns the Compose side of the walk's cleanup too. The runner deletes the
sources it created, and nothing here removes a deleted source's container on
its own, so the wrapper runs ``make apply`` with no services once the runner
returns, pass or fail.
"""

import argparse
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

# Bytecode for the repo modules imported below goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

from _common import (  # noqa: E402
    ENGINE_COMPONENT,
    _load_dotenv,
    _load_env_file,
    _print,
    _published_url,
)
import post  # noqa: E402
from _pipeline import env_or  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent
_ADMIN_NAME_KEY = "DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME"
_ADMIN_PASSWORD_KEY = "DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD"
# Container names are daemon-wide and DFE_CONTAINER_PREFIX moves them, so the
# archiver is reached through compose.
ARCHIVER_SERVICE = "dfe-archiver"
# The runner appends the hinted service as $1; $0 is the checkout make runs in.
APPLY_SCRIPT = 'exec make -C "$0" --no-print-directory apply SERVICES="$1"'
RUNNER_PATH = Path("scripts") / "acceptance" / "source" / "run.py"
# Only filebeat uploads a pipeline from dfe-transform-vrl
VRL_CASES = ("filebeat",)
VRL_REPO_ENV_VAR = "DFE_TRANSFORM_VRL_REPO"
VRL_MARKER = Path("pipelines") / "filebeat" / "filebeat.vrl"
# The checkout the vector case uploads its own app's pipeline from, else the runner looks beside the engine repo
PROGRAM_CASES = ("vector",)
PROGRAM_REPO_ENV_VAR = "DFE_TRANSFORM_VECTOR_REPO"
PROGRAM_MARKER = Path("pipelines") / "filebeat" / "filebeat.yaml"
# The flow case sends UDP from this machine, so the receiver's ports must be published: each runner flag takes the host port the .env key names
FLOW_PORT_KEYS = (
    ("--flow-netflow-port", "DFE_RECEIVER_NETFLOW_PORT"),
    ("--flow-sflow-port", "DFE_RECEIVER_SFLOW_PORT"),
)


def _infra_repo(flag: str | None) -> Path:
    """The dfe-infra checkout holding the runner, named explicitly.

    Same explicit-local-only rule as ``make stack``: nothing here probes
    for a sibling directory it was not told about.
    """
    candidate = flag or os.environ.get("DFE_INFRA_DIR")
    if not candidate:
        sys.exit(
            "test_source: the runner lives in dfe-infra; point at a checkout with "
            "--infra-repo or DFE_INFRA_DIR"
        )
    repo = Path(candidate).expanduser().resolve()
    if not ((repo / RUNNER_PATH).is_file()):
        sys.exit(f"test_source: {repo} carries no {RUNNER_PATH}")
    return repo


def _engine_repo(flag: str | None) -> Path:
    """Where the corpus and its reader live, without hardcoding one developer's tree."""
    candidate = flag or os.environ.get("DFE_ENGINE_REPO")
    if not candidate:
        sibling = PROJECT_DIR.parent / "dfe-engine"
        if not (sibling.is_dir()):
            sys.exit(
                "test_source: the corpus wrapper lives in dfe-engine; point at a "
                "checkout with --engine-repo or DFE_ENGINE_REPO"
            )
        candidate = str(sibling)
    repo = Path(candidate).expanduser().resolve()
    if not ((repo / "tests" / "e2e" / "filebeat_corpus.py").is_file()):
        sys.exit(f"test_source: {repo} carries no tests/e2e/filebeat_corpus.py")
    return repo


def _case_repo(
    *, case: str, cases: tuple[str, ...], env_var: str, flag: str | None, marker: Path
) -> Path | None:
    """The checkout ``flag`` or ``env_var`` names for a case in ``cases``, else None to let the runner find it."""
    if case not in cases:
        return None
    candidate = (flag) or (os.environ.get(env_var))
    if not (candidate):
        return None
    repo = Path(candidate).expanduser().resolve()
    if not ((repo / marker).is_file()):
        sys.exit(f"test_source: {repo} carries no {marker}")
    return repo


def _flow_flags(*, case: str, host: str) -> list[str]:
    """The runner flags that point the flow case at the receiver's published UDP ports, empty for every other case."""
    if case != "flow":
        return []
    flags = ["--flow-host", host]
    for flag, key in FLOW_PORT_KEYS:
        port = os.environ.get(key, "").strip()
        if not port:
            sys.exit(
                f"test_source: the flow case sends UDP at the receiver, so set {key} "
                "in .env to publish its port, then run "
                "`make apply SERVICES=dfe-receiver`"
            )
        flags += [flag, port]
    return flags


def _runner_python(flag: str | None) -> str:
    """An interpreter carrying Playwright, which the runner drives a browser with.

    Defaults to the one running this script; a machine whose system python is
    externally managed points at its own virtualenv instead.
    """
    python = flag or os.environ.get("DFE_ACCEPTANCE_PYTHON") or sys.executable
    probe = subprocess.run(
        [python, "-c", "import playwright"], capture_output=True, check=False
    )
    if probe.returncode != 0:
        sys.exit(
            f"test_source: {python} has no playwright -- install it with "
            "`python3 -m pip install -r scripts/acceptance/requirements.txt && "
            "python3 -m playwright install chrome` in dfe-infra, and name that "
            "interpreter with --python or DFE_ACCEPTANCE_PYTHON"
        )
    return python


def restart_exec(*, project_dir: Path = PROJECT_DIR) -> str:
    """The prefix the runner appends a hinted service to, running that hint's own command.

    dfe-engine's restart and recreate hints both name ``make apply
    SERVICES=<service>``. That target re-resolves the stack before it starts
    anything, so it creates a per-source container the engine has only just
    declared, and it recreates rather than restarts, so a changed env file reaches
    the container. A plain ``docker compose restart`` does neither: the new
    service is in a fragment only make chains, and Compose answers "no such
    service".
    """
    return shlex.join(["sh", "-c", APPLY_SCRIPT, str(project_dir)])


def prune_command(*, project_dir: Path = PROJECT_DIR) -> list[str]:
    """``make apply`` with no services, which removes deleted sources' containers and starts nothing."""
    return ["make", "-C", str(project_dir), "--no-print-directory", "apply"]


def walk(
    runner: list[str], env: dict[str, str], *, project_dir: Path = PROJECT_DIR
) -> int:
    """Run the source walk, then remove the containers of the sources it deleted.

    A transformed source the walk creates gets a container of its own, which the
    engine stops declaring when the walk deletes the source.
    A delete names no command, so that container keeps running until an apply
    removes it, and the next run that reads the stack finds it.

    Returns:
        The walk's exit code, or the prune's when the walk passed.
    """
    try:
        walked = subprocess.run(runner, env=env, check=False).returncode
    finally:
        pruned = subprocess.run(
            prune_command(project_dir=project_dir), env=env, check=False
        ).returncode
    if pruned != 0:
        _print(
            msg=f"`make apply` exited {pruned}, so a source the walk deleted may "
            "still have a container running"
        )
    return walked or pruned


def _archive_exec() -> list[str]:
    """The command prefix that runs a shell inside the archiver, or nothing.

    One replica, because compose runs one archiver; the runner reports the
    archive step as skipped when the profile deploys none.
    """
    running = subprocess.run(
        [
            "docker",
            "compose",
            "--profile",
            "*",
            "ps",
            "--status",
            "running",
            "--quiet",
            ARCHIVER_SERVICE,
        ],
        capture_output=True,
        check=False,
        cwd=PROJECT_DIR,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    ids = running.stdout.split()
    if running.returncode != 0 or not ids:
        return []
    return ["--archive-exec", f"docker exec {ids[0]}"]


def _ui_host(*, bound: str, host: str) -> str:
    """The address the console and the engine API answer on.

    The UI ports carry their own audience: the Makefile resolves DFE_BIND_SCOPE
    into DFE_UI_BIND_HOST and exports it, so they can sit on a different address
    from ingest and the backing services. A scope of `all` binds 0.0.0.0, which is
    what a server listens on rather than what a client dials, so that falls back
    to the address the rest of the stack is reached at.
    """
    scope = os.environ.get("DFE_BIND_SCOPE", "localhost").strip()
    resolved = bound or ("127.0.0.1" if scope == "localhost" else "0.0.0.0")
    return host if resolved == "0.0.0.0" else resolved


def _ui_urls(*, bound: str, host: str) -> tuple[str, str]:
    """The console URL and the engine API URL the suite drives.

    DFE_EXTERNAL_ORIGIN is the address this deployment hands to browsers, so the
    suite drives the console there: the URL testers use is the one worth testing,
    and it is the one the stack builds its own absolute URLs from. It falls back
    to the published address where no such origin is set.

    Under console TLS the console is https while the engine's own port stays http, the split creds.py hands the operator.
    """
    fallback = _ui_host(bound=bound, host=host)
    console = _published_url(
        default_port="3000",
        host=fallback,
        port_key="DFE_UI_PORT",
        proxied=True,
        values=os.environ,
    )
    engine = _published_url(
        default_port="8003",
        host=fallback,
        port_key="DFE_ENGINE_PORT",
        proxied=False,
        values=os.environ,
    )
    return console, engine


def _suite_env(
    *,
    engine_url: str,
    found: Mapping[str, str],
    host: str,
    receiver_token: str = "",
) -> dict[str, str]:
    """The DFE_E2E_* block, the same one dfe-ops exports for the Kubernetes lanes.

    There it comes from the cluster's secrets and port-forwards. Here it comes from
    .env, env/engine.env and the published ports, where a compose deployment keeps
    them.

    The block is laid over ``found``, the environment the script was started
    with, never over .env: make re-reads .env and exports a key it finds in the
    environment with the spaces before that line's comment, which turns any
    value written with an inline comment into one Docker refuses.

    ``receiver_token`` is the ingest credential's token, which the runner sends as
    a bearer on every receiver post. The receiver's HTTP listener refuses a post
    without one once that credential exists, and the runner sets no header when
    DFE_E2E_RECEIVER_TOKEN is absent.
    """
    password = os.environ.get(_ADMIN_PASSWORD_KEY, "")
    if not (password):
        sys.exit(
            "test_source: the runner signs in as this deployment's admin, so it "
            f"needs {_ADMIN_PASSWORD_KEY} from this stack's env/engine.env"
        )
    env = dict(found)
    env.update(
        {
            "DFE_E2E_RECEIVER_URL": _receiver_url(host=host),
            "DFE_E2E_CH_HOST": host,
            "DFE_E2E_CH_PORT": env_or("CLICKHOUSE_HTTP_PORT", "8123"),
            "DFE_E2E_CH_USER": env_or("CLICKHOUSE_USERNAME", "default"),
            "DFE_E2E_CH_PASSWORD": os.environ.get("CLICKHOUSE_PASSWORD", ""),
            # The data-path database the loader writes to (config/loader/*.yaml
            # all pin `database: dfe`), never DFE_OTEL_DATABASE's.
            "DFE_E2E_CH_DB": env_or("DFE_E2E_CH_DB", "dfe"),
            "DFE_E2E_ENGINE_URL": engine_url,
            "DFE_E2E_ENGINE_USER": env_or(_ADMIN_NAME_KEY, "admin"),
            "DFE_E2E_ENGINE_PASSWORD": password,
            "DFE_E2E_ADMIN_PASSWORD": password,
        }
    )
    if receiver_token:
        env["DFE_E2E_RECEIVER_TOKEN"] = receiver_token
    return env


def _receiver_url(*, host: str) -> str:
    """The receiver's ingest URL the runner posts to."""
    return env_or(
        "DFE_RECEIVER_INGEST_URL",
        f"http://{host}:{env_or('DFE_RECEIVER_HTTP_PORT', '8080')}/ingest",
    )


def _receiver_token(*, host: str) -> str | None:
    """The ingest token the runner sends receiver posts with, None after a FAIL line when it cannot be had."""
    try:
        return post._ingest_bearer(
            base=post._engine_base(), ingest_url=_receiver_url(host=host)
        )
    except (post.ApiUnreachable, post.IngestCredentialError) as reason:
        _print(msg=f"FAIL  {reason}")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="test_source.py",
        description="Run dfe-infra's post-deploy source acceptance runner against this compose stack.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--infra-repo", default=None, help="dfe-infra checkout holding the runner"
    )
    parser.add_argument(
        "--engine-repo",
        default=None,
        help="dfe-engine checkout holding the synthetic corpus and its reader",
    )
    parser.add_argument(
        "--transform-repo",
        default=None,
        help="dfe-transform-vrl checkout whose pipeline the filebeat case uploads",
    )
    parser.add_argument(
        "--program-repo",
        default=None,
        help="dfe-transform-vector checkout whose pipeline the vector case uploads",
    )
    parser.add_argument(
        "--python", default=None, help="interpreter carrying Playwright"
    )
    parser.add_argument(
        "--case",
        default="filebeat",
        choices=(
            "filebeat",
            "cloudwatch",
            "elastic",
            "vector",
            "edgestream-hub",
            "flow",
        ),
        help="filebeat, elastic and vector push real lines at the receiver, through "
        "dfe-transform-vrl, dfe-transform-elastic and dfe-transform-vector; "
        "cloudwatch lets a fetcher pull an AWS upstream; edgestream-hub posts an "
        "EdgeStream Hub's syslog events; flow sends NetFlow, IPFIX and sFlow "
        "captures over UDP (needs DFE_RECEIVER_NETFLOW_PORT and DFE_RECEIVER_SFLOW_PORT)",
    )
    parser.add_argument(
        "--aws-service",
        default=None,
        help="the AWS service the cloudwatch case's fetcher polls (runner default: cloudwatch_logs)",
    )
    parser.add_argument(
        "--shots-dir", default=".tmp/source", help="where the per-step screenshots go"
    )
    # Anything this wrapper does not own goes to the runner untouched, so its own
    # flags (--keep, --per-module, --headed) need no twin here.
    args, runner_args = parser.parse_known_args(argv)

    # Read before .env is merged: the Makefile exports the address it bound the UI
    # ports to, and .env's own copy is inert by design (.env.example says not to
    # set it by hand, because a raw `docker compose` gets the loopback default).
    ui_bind = os.environ.get("DFE_UI_BIND_HOST", "").strip()
    found = dict(os.environ)
    _load_env_file(
        component=ENGINE_COMPONENT, keys=(_ADMIN_NAME_KEY, _ADMIN_PASSWORD_KEY)
    )
    _load_dotenv()
    infra = _infra_repo(args.infra_repo)
    engine = _engine_repo(args.engine_repo)
    transform = _case_repo(
        case=args.case,
        cases=VRL_CASES,
        env_var=VRL_REPO_ENV_VAR,
        flag=args.transform_repo,
        marker=VRL_MARKER,
    )
    program = _case_repo(
        case=args.case,
        cases=PROGRAM_CASES,
        env_var=PROGRAM_REPO_ENV_VAR,
        flag=args.program_repo,
        marker=PROGRAM_MARKER,
    )
    python = _runner_python(args.python)

    # The address the stack publishes on, which is `localhost` for one stack on a
    # box and something else for a second one beside it. The same variable
    # `make post` reads, so the two runners reach the same containers.
    host = env_or("DFE_POST_HOST", "localhost")
    ui_url, engine_url = _ui_urls(bound=ui_bind, host=host)

    runner = [
        python,
        str(infra / RUNNER_PATH),
        "--ui-url",
        ui_url,
        # No gateway here, so the console and the API are two ports on one host
        # rather than one hostname; the runner takes them separately for this.
        "--engine-url",
        engine_url,
        "--engine-repo",
        str(engine),
        "--shots-dir",
        args.shots_dir,
        "--case",
        args.case,
    ]
    if args.aws_service:
        runner += ["--aws-service", args.aws_service]
    if transform:
        runner += ["--transform-repo", str(transform)]
    if program:
        runner += ["--program-repo", str(program)]
    # The upstream a fetched case polls is a property of the DEPLOYMENT, so it
    # comes from .env rather than from this script.
    for flag, key in (
        ("--aws-region", "DFE_AWS_REGION"),
        ("--aws-log-group", "DFE_AWS_LOG_GROUP"),
    ):
        if os.environ.get(key):
            runner += [flag, os.environ[key]]
    runner += _flow_flags(case=args.case, host=host)
    runner += _archive_exec()
    # No controller here restarts an app after a config write, which is why the
    # flag is passed at all.
    runner += ["--restart-exec", restart_exec()]
    runner += [arg for arg in runner_args if arg != "--"]

    _print(msg=f"case {args.case}, console {ui_url}, runner from {infra}")
    receiver_token = _receiver_token(host=host)
    if receiver_token is None:
        return 1
    return walk(
        runner,
        _suite_env(
            engine_url=engine_url,
            found=found,
            host=host,
            receiver_token=receiver_token,
        ),
    )


if __name__ == "__main__":
    sys.exit(main())
