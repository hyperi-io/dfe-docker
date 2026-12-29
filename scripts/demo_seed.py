#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         scripts/demo_seed.py
#  Purpose:      Seed the published demo stack from one-shots on its own network: its sources, the replayer's feed and the console
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Seed the published demo stack from containers on its own network.

The demo compose file scripts/publish_compose.py writes runs this from the dfe-docker image with DFE_IN_STACK set, so each engine and dfe-hyperdx call goes to the service by name and the image's own PyYAML reads the source files. `--pack <name>` seeds from resources/demo-<name> in place of resources/demo. One command per one-shot:

  sources  create, deploy and set the state of every source under the pack's sources/, then turn on the receiver's syslog listener where the pack has an intake and create the rules and hunts under the pack's rules/ and hunts/. dfe-receiver and the per-source instances wait for it to exit 0. A pack with no source files only completes the engine's first-run setup.
  bake     put dfe-transform-elastic's replay script and fixtures into the image at the tag DFE_TRANSFORM_ELASTIC_VERSION pins. The image build runs it, outside a stack.
  feed     take the replay script at the tag DFE_TRANSFORM_ELASTIC_VERSION pins, fetching it when the image holds another, and stage it under --feed with the pack's events in place of its fixtures, which the stream replays.
  console  create the pack's dashboards and saved searches, waiting up to CONSOLE_TIMEOUT_SECONDS for dfe-hyperdx to hold the sources they read.

sources and console sign in as `demo-setup`, an admin of the demo's own, because the bootstrap admin keeps its issued password until the person running the demo replaces it. While the engine still asks for a first admin and `demo-setup` can't sign in, the break-glass sign-in makes it through POST /auth/recovery/admin. Once it exists nothing here resets it: a disabled, blocked or re-passworded `demo-setup` leaves the stack as it is, seeds nothing and exits 0. The stack is the demo's own, so every source they touch is one sources created.

Exit codes:
  0  done
  1  a step failed or this is not inside the stack
  2  usage error
"""

import argparse
import os
import sys
import time
from pathlib import Path

# Bytecode goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

import demo  # noqa: E402
import replay_fetch  # noqa: E402
from _common import (  # noqa: E402
    FETCHER_SERVICE,
    IN_STACK_KEY,
    SETUP_ACCOUNT,
    SETUP_PASSWORD_KEY,
    _print,
    demo_pack_dir,
    demo_pack_names,
    in_stack,
)
from _pipeline import problem_code  # noqa: E402
from _reauth import Session  # noqa: E402
from post import ENGINE_NETWORK_BASE, _api_post_json  # noqa: E402
from seed import ENGINE_FAULTS, SeedError  # noqa: E402

BREAKGLASS_USERNAME = "breakglass"
BREAKGLASS_PASSWORD_KEY = "DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD"
# The engine's detail for a name it doesn't hold or a password it refuses. A disabled or blocked account is told apart once its password is right
BAD_CREDENTIALS = "Invalid username or password"
# dfe-hyperdx holds a source once the engine deploys it
CONSOLE_TIMEOUT_SECONDS = 600.0
CONSOLE_INTERVAL_SECONDS = 10.0


def _loaded(*, root: Path) -> demo.Demo | None:
    """The pack's sources by role, None for a pack with no source files, refused unless they and the manifest agree."""
    sources = root / demo.SOURCES_DIR.name
    loaded = (
        demo.load_demo(events=root / demo.EVENTS_DIR.name, sources=sources)
        if any(sources.glob(pattern="*.yaml"))
        else None
    )
    demo.check_manifest(
        demo=loaded,
        manifest=demo._read_manifest(path=root / demo.MANIFEST_FILE.name),
        root=root,
    )
    return loaded


def _password(*, key: str) -> str:
    """The password secrets-init minted under `key`, refused when the container holds none."""
    password = os.environ.get(key, "").strip()
    if not (password):
        raise demo.DemoError(f"{key!r} is unset, so the demo cannot log in")
    return password


def _sign_in(*, base: str, password: str, username: str) -> tuple[int, dict]:
    """One sign-in: its status and the reply, empty when the body is not an object."""
    status, answer = _api_post_json(
        f"{base}/auth/login", {"password": password, "username": username}
    )
    return status, answer if isinstance(answer, dict) else {}


def _session(*, base: str) -> Session | None:
    """A session for `demo-setup`, made on first use, or None when the stack must be left as it is."""
    password = _password(key=SETUP_PASSWORD_KEY)
    status, answer = _sign_in(base=base, password=password, username=SETUP_ACCOUNT)
    if status == 200:
        return Session(password=password, token=answer["access_token"])
    if status == 401 and answer.get("detail") != BAD_CREDENTIALS:
        _print(
            msg=f"{SETUP_ACCOUNT!r} can't sign in ({answer.get('detail')}), so nothing was seeded. What an earlier start seeded stays"
        )
        return None
    if status not in (401, 429):
        raise demo.DemoError(
            f"login as {SETUP_ACCOUNT!r} returned {problem_code(answer=answer, status=status)}"
        )
    refused = status
    recovery = _password(key=BREAKGLASS_PASSWORD_KEY)
    status, answer = _sign_in(
        base=base, password=recovery, username=BREAKGLASS_USERNAME
    )
    if status != 200:
        raise demo.DemoError(
            f"login as {BREAKGLASS_USERNAME!r} returned {problem_code(answer=answer, status=status)}"
        )
    if not (answer.get("recovery_session")):
        # SHORTCUT: an engine before stack 2.2.7 has no recovery session and break-glass is its admin. This branch goes once no published file pins an older stack
        return Session(password=recovery, token=answer["access_token"])
    if refused == 429:
        raise demo.DemoError(
            f"sign-ins for {SETUP_ACCOUNT!r} are throttled after failed attempts, so run this again later"
        )
    # Any admin of the deployment's own means this is not the first start, and the route below would reset the account
    if not (demo._first_user_pending(base=base, token="")):
        _print(
            msg=f"{SETUP_ACCOUNT!r} can't sign in and the engine already has an admin, so nothing was seeded or reset. What an earlier start seeded stays"
        )
        return None
    status, made = _api_post_json(
        f"{base}/auth/recovery/admin",
        {"password": password, "username": SETUP_ACCOUNT},
        token=answer["access_token"],
    )
    if status != 200:
        raise demo.DemoError(
            f"making {SETUP_ACCOUNT!r} returned {problem_code(answer=made, status=status)}"
        )
    _print(msg=f"made account {SETUP_ACCOUNT!r}, the admin the demo seeds as")
    status, answer = _sign_in(base=base, password=password, username=SETUP_ACCOUNT)
    if status != 200:
        raise demo.DemoError(
            f"login as {SETUP_ACCOUNT!r} returned {problem_code(answer=answer, status=status)}"
        )
    return Session(password=password, token=answer["access_token"])


def install_console(*, root: Path) -> None:
    """Create the pack's dashboards and saved searches once dfe-hyperdx holds every source they read."""
    session = _session(base=ENGINE_NETWORK_BASE)
    if session is None:
        return
    token = session.token
    deadline = time.monotonic() + CONSOLE_TIMEOUT_SECONDS
    while True:
        try:
            links = demo._install_console(
                console=root / demo.CONSOLE_DIR.name, token=token
            )
        except demo.DemoError as error:
            if time.monotonic() >= deadline:
                raise
            _print(msg=f"waiting for dfe-hyperdx: {error}")
            time.sleep(CONSOLE_INTERVAL_SECONDS)
            continue
        for line in links:
            _print(msg=f"  console {line}")
        return


def seed_sources(*, root: Path) -> None:
    """Bring every pack source to its file and turn on the syslog listener the intake reads."""
    loaded = _loaded(root=root)
    session = _session(base=ENGINE_NETWORK_BASE)
    if session is None:
        return
    token = session.token
    demo._complete_setup(base=ENGINE_NETWORK_BASE, session=session)
    if loaded is None:
        _print(msg=f"{str(root)!r} holds no source files, so none were created")
        return
    intake = [] if loaded.intake is None else [loaded.intake]
    for body in [*loaded.vendors, *loaded.beats, *loaded.json, *intake]:
        demo._ensure_source(base=ENGINE_NETWORK_BASE, body=body, token=token)
    replayed = {body["source"] for body in loaded.replay}
    demo._ensure_fetchers(
        base=ENGINE_NETWORK_BASE,
        fetchers=[
            replay_fetch.with_replay_unit(body=body)
            if body["source"] in replayed
            else body
            for body in loaded.fetchers
        ],
        per_source_apps=[FETCHER_SERVICE],
        token=token,
    )
    if intake:
        demo._switch_on_syslog(base=ENGINE_NETWORK_BASE, token=token)
    for line in demo.install_hunts(base=ENGINE_NETWORK_BASE, root=root, token=token):
        _print(msg=line)


def stage_feed(*, feed: Path, generator: str, root: Path) -> None:
    """Stage the replay script at the pinned tag under `feed`, each vendor's events in place of its fixtures."""
    loaded = _loaded(root=root)
    if loaded is None:
        raise demo.DemoError(f"{str(root)!r} holds no vendor source to replay")
    checkout = demo._resolve_generator(dev=False, generator=generator)
    staged = demo.stage_feed(
        checkout=checkout,
        events={
            demo.fixture_package(source=body): loaded.events[body["source"]]
            for body in loaded.vendors
        },
        feed=feed,
        generator=generator,
    )
    _print(msg=f"staged {generator!r} and the demo's events in {str(staged)!r}")


def main(*, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--pack",
        default="",
        help="seed the named pack in resources/demo-<pack>, the demo's own when unset",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sources", help="create and deploy the demo's sources")
    bake = commands.add_parser("bake", help="put the replay script into the image")
    feed = commands.add_parser("feed", help="stage the replay script and events")
    feed.add_argument(
        "--feed", help="where the stream reads it", required=True, type=Path
    )
    for command in (bake, feed):
        command.add_argument(
            "--generator",
            help="the replay script's path inside the dfe-transform-elastic checkout",
            required=True,
        )
    commands.add_parser("console", help="create the demo's dashboards and searches")
    args = parser.parse_args(argv)
    if args.pack and args.pack not in demo_pack_names():
        parser.error(
            message=f"no pack {args.pack!r}. The packs are {demo_pack_names()}, each a resources/demo-<pack> directory"
        )
    root = demo_pack_dir(pack=args.pack)
    if args.command != "bake" and not (in_stack()):
        _print(
            msg=f"FAIL {args.command!r} runs in the published demo's own containers, which set {IN_STACK_KEY!r}. On a checkout run `make demo`"
        )
        return 1
    try:
        if args.command == "bake":
            baked = demo.bake_generator(generator=args.generator)
            _print(msg=f"baked {args.generator!r} into {str(baked)!r}")
        elif args.command == "sources":
            seed_sources(root=root)
        elif args.command == "feed":
            stage_feed(feed=args.feed, generator=args.generator, root=root)
        else:
            install_console(root=root)
    except (*ENGINE_FAULTS, demo.DemoError, SeedError) as error:
        _print(msg=f"FAIL {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
