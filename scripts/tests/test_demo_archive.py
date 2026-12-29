#  Project:      dfe-docker
#  File:         tests/test_demo_archive.py
#  Purpose:      Assert the demo's archive tool keeps the archive small, clears a source and names what it holds, and that the pack manifest matches the source files
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on the demo packs that need no stack: resources/demo/archive.py over a temporary archive, each pack's demo.json against its files, and what the demo creates, records and deletes over HTTP."""

import argparse
import importlib.util
import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import demo
import demo_seed
from _common import (
    DEMO_PACK_NAME,
    IN_STACK_KEY,
    REPO_ROOT,
    demo_pack_dir,
    demo_pack_names,
)

pytestmark = pytest.mark.usefixtures("engine_python_here", "record")


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The demo's record, kept out of the checkout."""
    path = tmp_path / "record" / "installed.json"
    monkeypatch.setattr(demo, "INSTALLED_FILE", path)
    # The stack the record is written on, read through docker in a real run
    monkeypatch.setattr(demo, "_store_id", lambda: "this-stack")
    return path


_SPEC = importlib.util.spec_from_file_location(
    "demo_archive", REPO_ROOT / "resources" / "demo" / "archive.py"
)
archive = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(archive)

NOW = 1_800_000_000.0


def _object(root: Path, name: str, *, age_minutes: float, size: int = 10) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = NOW - age_minutes * 60
    os.utime(path, (stamp, stamp))
    return path


def test_prune_removes_what_is_older_than_the_retention_and_empty_directories(
    tmp_path: Path,
) -> None:
    old = _object(tmp_path, "a_land/default/2026/old.jsonl", age_minutes=20)
    new = _object(tmp_path, "a_land/default/2026/new.jsonl", age_minutes=5)
    _object(tmp_path, "b_land/default/old.jsonl", age_minutes=30)

    removed = archive.prune(
        max_age_seconds=15 * 60,
        max_bytes=10**9,
        now=NOW,
        root=tmp_path,
        sources=["a", "b"],
    )

    assert removed == 2
    assert not old.exists()
    assert new.exists()
    assert not any((tmp_path / "b_land").iterdir())


def test_prune_leaves_the_files_of_sources_it_was_not_given(tmp_path: Path) -> None:
    _object(tmp_path, "demo-syslog_land/old.jsonl", age_minutes=60)
    theirs = _object(tmp_path, "main_land/old.jsonl", age_minutes=600, size=10**6)

    removed = archive.prune(
        max_age_seconds=15 * 60,
        max_bytes=10,
        now=NOW,
        root=tmp_path,
        sources=["demo-syslog"],
    )

    assert removed == 1
    assert theirs.exists()


def test_prune_drops_the_oldest_files_until_the_archive_fits_its_cap(
    tmp_path: Path,
) -> None:
    oldest = _object(tmp_path, "a_land/1.jsonl", age_minutes=10, size=60)
    middle = _object(tmp_path, "a_land/2.jsonl", age_minutes=5, size=60)
    newest = _object(tmp_path, "a_land/3.jsonl", age_minutes=1, size=60)

    removed = archive.prune(
        max_age_seconds=15 * 60, max_bytes=100, now=NOW, root=tmp_path, sources=["a"]
    )

    assert removed == 2
    assert [oldest.exists(), middle.exists(), newest.exists()] == [False, False, True]


def test_purge_empties_only_the_named_sources(tmp_path: Path) -> None:
    _object(tmp_path, "demo-syslog_land/default/1.jsonl", age_minutes=1)
    _object(tmp_path, "demo-syslog_land/default/2.jsonl", age_minutes=1)
    kept = _object(tmp_path, "main_land/default/1.jsonl", age_minutes=1)

    removed = archive.purge(root=tmp_path, sources=["demo-syslog", "absent"])

    assert removed == 2
    assert not (tmp_path / "demo-syslog_land").exists()
    assert kept.exists()


@pytest.mark.parametrize("action", ["prune", "purge"])
def test_files_from_before_the_demo_made_a_source_stay(
    tmp_path: Path, action: str
) -> None:
    earlier = _object(tmp_path, "a_land/earlier.jsonl", age_minutes=20)
    still_open = _object(tmp_path, "a_land/open.jsonl", age_minutes=20)
    # A file's creation time cannot be set, so the demo's time falls between real creations
    time.sleep(0.05)
    since = {"a": time.time()}
    time.sleep(0.05)
    with still_open.open("ab") as handle:
        handle.write(b"appended by the archiver after the demo began")
    own = _object(tmp_path, "a_land/own.jsonl", age_minutes=20)
    unmade = _object(tmp_path, "b_land/theirs.jsonl", age_minutes=20)
    given = {"root": tmp_path, "since": since, "sources": ["a", "b"]}

    if action == "purge":
        removed = archive.purge(**given)
    else:
        removed = archive.prune(
            max_age_seconds=15 * 60, max_bytes=0, now=time.time(), **given
        )

    assert removed == 1
    kept = [earlier.exists(), still_open.exists(), own.exists(), unmade.exists()]
    assert kept == [True, True, False, True]


@pytest.mark.parametrize(
    ("action", "given"),
    [
        pytest.param("prune", {"max_age_seconds": 0, "max_bytes": 10**9}, id="age"),
        pytest.param("prune", {"max_age_seconds": 10**9, "max_bytes": 0}, id="cap"),
        pytest.param("purge", {}, id="purge"),
        pytest.param("purge", {"since": {"a": 0.0}}, id="creation-time"),
        pytest.param("show", {"limit": 3}, id="show"),
    ],
)
def test_a_file_the_archiver_rolls_away_mid_sweep_is_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str, given: dict
) -> None:
    rolled = _object(tmp_path, "a_land/1.jsonl", age_minutes=10)
    _object(tmp_path, "a_land/2.jsonl", age_minutes=5)
    listed = archive.objects

    def _listed_then_rolled(**asked) -> list:
        found = listed(**asked)
        rolled.unlink(missing_ok=True)
        return found

    monkeypatch.setattr(archive, "objects", _listed_then_rolled)
    if action == "prune":
        given = given | {"now": NOW}

    result = getattr(archive, action)(root=tmp_path, sources=["a"], **given)

    if action == "show":
        assert result[-1].startswith("first line of the newest")
    else:
        assert result == 1
        assert not (tmp_path / "a_land" / "2.jsonl").exists()


class _Stopped(Exception):
    """Ends the pruner's loop, which otherwise runs until its container goes."""


@pytest.mark.parametrize(("interval", "sweeps"), [("1", 2), ("0", 1)])
def test_one_failed_sweep_ends_only_a_pruner_with_no_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interval: str, sweeps: int
) -> None:
    ran = []

    def _prune(**_asked) -> int:
        ran.append(True)
        if len(ran) == 1:
            raise PermissionError("the file is busy")
        return 0

    def _sleep(_seconds: float) -> None:
        if len(ran) == 2:
            raise _Stopped

    monkeypatch.setattr(archive, "prune", _prune)
    monkeypatch.setattr(archive.time, "sleep", _sleep)
    stopped = _Stopped if interval != "0" else PermissionError

    with pytest.raises(stopped):
        archive.main(["prune", "--root", str(tmp_path), "--interval-minutes", interval])

    assert len(ran) == sweeps


def test_show_names_the_newest_objects_and_a_sample_line(tmp_path: Path) -> None:
    for index in range(5):
        path = _object(
            tmp_path, f"s_land/default/{index}.jsonl", age_minutes=10 - index
        )
        path.write_text(f'{{"n": {index}}}\n', encoding="utf-8")
        os.utime(path, (NOW - (10 - index) * 60, NOW - (10 - index) * 60))

    lines = archive.show(limit=3, root=tmp_path, sources=["s"])

    assert [line.split("  ")[0] for line in lines[:3]] == [
        "s_land/default/2.jsonl",
        "s_land/default/3.jsonl",
        "s_land/default/4.jsonl",
    ]
    assert lines[3] == 'first line of the newest: {"n": 4}'
    assert archive.show(limit=3, root=tmp_path, sources=["none"]) == []


class TestManifest:
    @pytest.mark.parametrize(
        "pack", ["", *demo_pack_names()], ids=["demo", *demo_pack_names()]
    )
    def test_each_committed_manifest_matches_its_pack(self, pack: str) -> None:
        root = demo_pack_dir(pack=pack)
        manifest = demo._read_manifest(path=root / "demo.json")

        # What the published file's seeding one-shots load and refuse on
        demo_seed._loaded(root=root)

        assert not (pack) or (DEMO_PACK_NAME.fullmatch(string=pack))
        assert manifest["archive"]["retention_minutes"] <= 15
        assert manifest["archive"]["max_megabytes"] <= 200

    @pytest.mark.usefixtures("engine_python_here")
    @pytest.mark.parametrize(
        ("pack", "units"),
        [
            (
                "",
                {
                    "feodo-c2": ["replay", "blocklist"],
                    "component-releases": ["latest"],
                },
            ),
            (
                "theatre",
                {
                    "adsb-tracks": ["replay", "point"],
                    "ais-tracks": ["replay", "locations"],
                },
            ),
            ("telco", {"bgp-updates": ["updates"]}),
        ],
        ids=["demo", "theatre", "telco"],
    )
    def test_seeding_gives_a_fetcher_with_captured_polls_its_replay_unit(
        self, monkeypatch: pytest.MonkeyPatch, pack: str, units: dict[str, list[str]]
    ) -> None:
        def nothing(**_: object) -> list:
            return []

        def record(*, fetchers: list[dict], **_: object) -> tuple[list, list]:
            for body in fetchers:
                endpoints = body["fetcher"]["config"]["profile"]["endpoints"]
                seeded[body["source"]] = [e["unit"] for e in endpoints]
            return [], []

        def session(**_: object) -> demo.Session:
            return demo.Session(password="pw", token="token")

        seeded = {}
        monkeypatch.setattr(demo, "_ensure_fetchers", record)
        for name in ("_ensure_source", "_complete_setup", "_switch_on_syslog"):
            monkeypatch.setattr(demo, name, nothing)
        monkeypatch.setattr(demo, "install_hunts", nothing)
        monkeypatch.setattr(demo_seed, "_session", session)

        demo_seed.seed_sources(root=demo_pack_dir(pack=pack))

        assert seeded == units

    def test_a_pack_with_no_source_files_must_list_none(self, tmp_path: Path) -> None:
        manifest = json.loads(
            demo_pack_dir(pack="cyber")
            .joinpath("demo.json")
            .read_text(encoding="utf-8")
        )
        manifest["sources"] = ["okta"]
        (tmp_path / "demo.json").write_text(json.dumps(manifest), encoding="utf-8")

        with pytest.raises(demo.DemoError, match="Make them the same set"):
            demo_seed._loaded(root=tmp_path)

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            pytest.param(
                lambda m: m["sources"].append("extra"),
                "Make them the same set",
                id="extra",
            ),
            pytest.param(
                lambda m: m["sources"].remove("fortinet"),
                "Make them the same set",
                id="missing",
            ),
            pytest.param(
                lambda m: m["archive"]["sources"].append("fortinet"),
                "lists archive sources",
                id="archive_mismatch",
            ),
        ],
    )
    def test_refuses_a_manifest_that_disagrees_with_the_sources(
        self, change, message: str
    ) -> None:
        manifest = json.loads(demo.MANIFEST_FILE.read_text(encoding="utf-8"))
        change(manifest)
        loaded = demo.load_demo(events=demo.EVENTS_DIR, sources=demo.SOURCES_DIR)

        with pytest.raises(demo.DemoError, match=message):
            demo.check_manifest(demo=loaded, manifest=manifest)

    @pytest.mark.parametrize("pack", ["", *demo_pack_names()])
    def test_each_pack_carries_each_rule_its_hunts_run(
        self, monkeypatch: pytest.MonkeyPatch, pack: str
    ) -> None:
        # A host's python3 may carry no PyYAML, so only the engine's may be read with
        monkeypatch.setitem(sys.modules, "yaml", None)
        root = demo_pack_dir(pack=pack)
        manifest = json.loads((root / "demo.json").read_text(encoding="utf-8"))

        hunts = demo.pack_hunts(root=root)

        assert sorted(name for name, _ in hunts.hunts) == sorted(manifest["hunts"])
        assert manifest["hunts"], f"{root.name} ships no hunt"
        ran = {rule for _, body in hunts.hunts for rule in body["rules"]}
        assert ran == {name for name, _ in hunts.rules}
        assert all(body["user_sql"] for _, body in hunts.rules)

    @pytest.mark.parametrize(
        ("gets", "posts", "expected", "post_calls"),
        [
            pytest.param(
                [404],
                [201],
                ["created rule", "created hunt"],
                2,
                id="created",
            ),
            pytest.param(
                [200],
                [],
                ["rule 'r' already exists", "hunt 'h' already exists"],
                0,
                id="held",
            ),
            pytest.param(
                [503, 404],
                [502, 201],
                ["created rule", "created hunt"],
                3,
                id="5xx_retried",
            ),
            pytest.param(
                [404],
                [500],
                ["WARNING rule 'r' not installed", "WARNING hunt 'h' skipped"],
                None,
                id="5xx_to_deadline",
            ),
            pytest.param(
                [404],
                [422],
                ["WARNING rule 'r' not installed", "WARNING hunt 'h' skipped"],
                1,
                id="4xx_not_retried",
            ),
            pytest.param(
                ["down"],
                [],
                [
                    "WARNING rule 'r' not installed: looking up it got HTTP 0",
                    "WARNING hunt 'h' skipped",
                ],
                0,
                id="unreachable",
            ),
        ],
    )
    def test_installs_hunts_or_fails_naming_each_that_did_not_install(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        gets: list,
        posts: list,
        expected: list,
        post_calls: int | None,
    ) -> None:
        def answer(*, kind: str) -> tuple[int, dict]:
            calls[kind] += 1
            queue = answers[kind]
            status = queue.pop(0) if len(queue) > 1 else queue[0]
            if status == "down":
                raise demo.ENGINE_FAULTS[0]("dfe-engine: timed out")
            return status, {"detail": f"HTTP {status}"}

        def get_json(*, url: str, **_: object) -> tuple[int, dict]:
            if url.rsplit("/", 1)[-1] in made:
                return 200, made[url.rsplit("/", 1)[-1]]
            return answer(kind="get")

        def post_json(*, payload: dict, **_: object) -> tuple[int, dict]:
            status, reply = answer(kind="post")
            if status == 201:
                made[payload["name"]] = payload
            return status, reply

        for kind, body in (
            ("rules", {"name": "r", "user_sql": "SELECT 1"}),
            ("hunts", {"name": "h", "rules": ["r"]}),
        ):
            (tmp_path / kind).mkdir()
            (tmp_path / kind / f"{body['name']}.yaml").write_text(
                json.dumps(body), encoding="utf-8"
            )
        made: dict[str, dict] = {}
        answers = {"get": list(gets), "post": list(posts)}
        calls = {"get": 0, "post": 0}

        monkeypatch.setattr(demo, "_api_get_json", get_json)
        monkeypatch.setattr(demo, "_api_post_json", post_json)
        monkeypatch.setattr(demo, "HUNT_INSTALL_TIMEOUT_SECONDS", 0.2)
        monkeypatch.setattr(demo, "HUNT_INSTALL_INTERVAL_SECONDS", 0.01)

        if gets == [200]:
            for kind, name in (("rules", "r"), ("hunts", "h")):
                mark = demo._mark(held={}, kind=kind)
                demo._record(item=name, kind=kind, mark=mark)

        if any(line.startswith("WARNING") for line in expected):
            with pytest.raises(demo.DemoError) as failed:
                demo.install_hunts(base="http://engine", root=tmp_path, token="t")
            lines = str(failed.value).splitlines()
        else:
            lines = demo.install_hunts(base="http://engine", root=tmp_path, token="t")

        assert len(lines) == len(expected)
        for line, start in zip(lines, expected, strict=True):
            assert line.startswith(start)
        if post_calls is None:
            assert calls["post"] > 1
        else:
            assert calls["post"] == post_calls

    @pytest.mark.parametrize(
        ("rule", "hunt", "listed", "message"),
        [
            pytest.param("r", {"name": "h", "rules": ["r"]}, ["h"], "", id="agrees"),
            pytest.param(
                "r", {"name": "h", "rules": ["r"]}, [], "lists hunts", id="unlisted"
            ),
            pytest.param(
                "r", {"name": "h", "rules": ["gone"]}, ["h"], "does not hold", id="rule"
            ),
            pytest.param(
                "r", {"name": "other", "rules": ["r"]}, ["h"], "named after", id="name"
            ),
        ],
    )
    def test_refuses_hunts_that_disagree_with_the_manifest_or_rules(
        self, tmp_path: Path, rule: str, hunt: dict, listed: list, message: str
    ) -> None:
        for kind, name, body in (
            ("rules", rule, {"name": rule, "user_sql": "SELECT 1"}),
            ("hunts", "h", hunt),
        ):
            (tmp_path / kind).mkdir()
            (tmp_path / kind / f"{name}.yaml").write_text(
                json.dumps(body), encoding="utf-8"
            )
        manifest = {
            "archive": {"sources": []},
            "console": {"dashboards": [], "searches": []},
            "hunts": listed,
            "sources": [],
        }

        if not (message):
            demo.check_manifest(demo=None, manifest=manifest, root=tmp_path)
            return
        with pytest.raises(demo.DemoError, match=message):
            demo.check_manifest(demo=None, manifest=manifest, root=tmp_path)

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("[", id="malformed"),
            pytest.param('{"sources": []}', id="no_archive"),
            pytest.param(
                '{"sources": ["a"], "archive": {"sources": [], "max_megabytes": 0, "retention_minutes": 1, "sweep_minutes": 1}}',
                id="zero_cap",
            ),
        ],
    )
    def test_refuses_an_unreadable_manifest(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "demo.json"
        path.write_text(text, encoding="utf-8")

        with pytest.raises(demo.DemoError):
            demo._read_manifest(path=path)


class TestConsole:
    SOURCES = {
        "cisco-asa": {"id": "a1", "connection": "c1", "name": "cisco-asa"},
        "all_sources": {"id": "a2", "connection": "c1", "name": "all_sources"},
    }

    def test_resolves_source_names_to_ids_and_gives_sql_tiles_their_connection(
        self,
    ) -> None:
        body = {
            "name": "demo-x",
            "tiles": [
                {"id": "t", "config": {"configType": "sql", "source": "cisco-asa"}},
                {"id": "u", "config": {"source": "all_sources", "displayType": "line"}},
            ],
        }

        resolved = demo.resolve_console(body=body, sources=self.SOURCES)

        assert resolved["tiles"][0]["config"] == {
            "configType": "sql",
            "connection": "c1",
            "source": "a1",
        }
        assert "connection" not in resolved["tiles"][1]["config"]
        assert body["tiles"][0]["config"]["source"] == "cisco-asa"

    def test_resolves_a_saved_search_source(self) -> None:
        resolved = demo.resolve_console(
            body={"name": "demo-s", "source": "cisco-asa"}, sources=self.SOURCES
        )

        assert resolved["source"] == "a1"

    def test_refuses_a_source_the_console_lacks(self) -> None:
        with pytest.raises(demo.DemoError, match="does not hold"):
            demo.resolve_console(
                body={"name": "demo-s", "source": "absent"}, sources=self.SOURCES
            )

    def test_every_committed_console_object_is_named_for_the_demo_and_finds_its_source(
        self,
    ) -> None:
        manifest = demo._read_manifest(path=demo.MANIFEST_FILE)
        known = {name: {"id": name, "connection": "c"} for name in manifest["sources"]}
        known["all_sources"] = {"id": "all_sources", "connection": "c"}
        for kind in ("dashboards", "searches"):
            for body in demo._console_files(kind=kind):
                assert body["name"].startswith("demo-")
                assert "demo" in body["tags"]
                demo.resolve_console(body=body, sources=known)

    def test_every_committed_tile_is_sql_over_the_demo_tables(self) -> None:
        for body in demo._console_files(kind="dashboards"):
            ids = [tile["id"] for tile in body["tiles"]]
            assert len(ids) == len(set(ids)), body["name"]
            for tile in body["tiles"]:
                assert tile["config"]["configType"] == "sql", tile["id"]
                sql = tile["config"]["sqlTemplate"]
                assert (
                    ("$__timeFilter" in sql)
                    or ("component-releases" in sql)
                    or ("feodo-c2" in sql)
                ), tile["id"]


class _Engine:
    """A loopback dfe-engine and dfe-hyperdx. It holds objects by path, answers `faults` first, one status a request, and loses the connection on a 0. A create that is in `lost` is kept but answered with that status."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.faults: dict[tuple[str, str], int] = {}
        self.held: dict[str, dict] = {}
        self.lost: dict[str, int] = {}
        self.racing: dict[str, tuple[str, dict]] = {}
        self.url = ""

    def answer(self, *, body: dict, method: str, path: str) -> tuple[int, object]:
        kind, _, name = path.strip("/").partition("/")
        console = kind in ("dashboards", "saved-search")
        if method == "GET":
            if not (name):
                return 200, [
                    v for k, v in self.held.items() if k.startswith(f"{path}/")
                ]
            return (200, self.held[path]) if path in self.held else (404, {})
        if method == "DELETE":
            gone = self.held.pop(path, None) is None
            return (404 if gone else 200 if kind == "sources" else 204), {}
        if name.endswith("/deploy"):
            return 200, {"applied": True}
        if method == "PATCH":
            return 200, {}
        if path in self.racing:
            # Another writer takes the name while this create gets no answer
            theirs, held = self.racing.pop(path)
            self.held[theirs] = held
            return 0, {}
        key = (
            f"id-{len(self.asked)}" if console else body.get("name", body.get("source"))
        )
        made = f"{path}/{key}"
        if made in self.held:
            return 409, {"code": "exists"}
        written = {"id": key, "updatedAt": "made"} if console else {}
        self.held[made] = {**body, **written}
        return self.lost.pop(path, 200 if console else 201), {"id": key, **written}


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Engine]:
    state = _Engine()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size) or b"{}")
            state.asked.append((self.command, self.path))
            status = state.faults.get((self.command, self.path))
            answer: object = {}
            if status is None:
                status, answer = state.answer(
                    body=body, method=self.command, path=self.path
                )
            if status == 0:
                self.close_connection = True
                return
            raw = b"" if status == 204 else json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_DELETE = do_GET = do_PATCH = do_POST = _reply

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    # Requests go straight to the loopback server, not through a container
    monkeypatch.setenv(IN_STACK_KEY, "true")
    monkeypatch.setattr(demo, "HYPERDX_API", state.url)
    monkeypatch.setattr(demo, "HUNT_INSTALL_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(demo, "HUNT_INSTALL_INTERVAL_SECONDS", 0.01)
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def stack(engine: _Engine, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Stand in for docker, the login and `make apply` behind a removal, and return the docker commands it runs."""
    commands: list[list[str]] = []

    def container(*, service: str) -> str:
        return service

    def docker(*, args: list[str], **_: object) -> demo.subprocess.CompletedProcess:
        commands.append(args)
        return demo.subprocess.CompletedProcess(
            args=args, returncode=0, stderr="", stdout="volume"
        )

    def session(**_: object) -> demo.Session:
        return demo.Session(password="pw", token="t")

    def apply(*, services: list[str], **_: object) -> None:
        commands.append(["apply", *services])

    def nothing(**_: object) -> None:
        return None

    monkeypatch.setattr(demo, "_apply", apply)
    monkeypatch.setattr(demo, "_container", container)
    monkeypatch.setattr(demo, "_docker", docker)
    monkeypatch.setattr(demo, "_engine_base", lambda: engine.url)
    monkeypatch.setattr(demo, "_load_dotenv", nothing)
    monkeypatch.setattr(demo, "_load_env_file", nothing)
    monkeypatch.setattr(
        demo,
        "_resolved_services",
        lambda: [demo.ARCHIVER_SERVICE, demo.HYPERDX_SERVICE, "dfe-engine"],
    )
    monkeypatch.setattr(demo, "_session", session)
    return commands


ARGS = argparse.Namespace(container="stream", dev=False, image="image", pruner="pruner")
SOURCE = {"source": "fortinet", "display_name": "FortiGate"}
# One object of each kind as a user of the stack would hold it, under a name the pack uses
TAKEN = {
    "source 'fortinet'": ("/sources/fortinet", {"source": "fortinet"}),
    "rule 'demo-asa-logon-failed'": ("/rules/demo-asa-logon-failed", {}),
    "hunt 'demo-asa-logon-failed'": ("/hunts/demo-asa-logon-failed", {}),
    "dashboard 'demo-syslog'": (
        "/dashboards/theirs",
        {"id": "theirs", "name": "demo-syslog"},
    ),
    "saved search 'demo-fortinet-live'": (
        "/saved-search/theirs",
        {"id": "theirs", "name": "demo-fortinet-live"},
    ),
}


def _install(*, engine: _Engine, source: dict = SOURCE) -> None:
    """Create one source, the pack's hunts and rules and its console objects."""
    # The console files name the pack's own sources, which dfe-hyperdx lists
    listed = [*demo._read_manifest(path=demo.MANIFEST_FILE)["sources"], "all_sources"]
    for name in listed:
        engine.held[f"/sources/{name}"] = {"id": name, "connection": "c", "name": name}
    del engine.held["/sources/fortinet"]
    demo._ensure_source(base=engine.url, body=source, token="t")
    engine.held["/sources/fortinet"] |= {
        "name": "fortinet",
        "id": "f",
        "connection": "c",
    }
    demo._install_console(token="t")
    demo.install_hunts(base=engine.url, root=demo.DEMO_DIR, token="t")


class TestTakenNames:
    @pytest.mark.usefixtures("stack")
    @pytest.mark.parametrize("label", TAKEN)
    def test_a_name_someone_else_has_stops_the_demo_before_it_writes(
        self, engine: _Engine, label: str, record: Path
    ) -> None:
        path, body = TAKEN[label]
        engine.held[path] = body

        with pytest.raises(demo.TakenError, match=label):
            demo._refuse_taken(base=engine.url, sources=["fortinet"], token="t")
        demo._remove_pack(args=ARGS)

        assert engine.held == {path: body}
        assert {method for method, _ in engine.asked} == {"GET"}
        assert not record.exists()

    @pytest.mark.usefixtures("stack")
    def test_the_demos_own_objects_are_not_taken(self, engine: _Engine) -> None:
        _install(engine=engine)

        demo._refuse_taken(base=engine.url, sources=["fortinet"], token="t")

    @pytest.mark.usefixtures("stack")
    def test_the_install_checks_names_before_it_makes_the_org_and_accounts(
        self, engine: _Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def made(**_: object) -> None:
            raise AssertionError("the org and accounts were made first")

        def profile(*, key: str) -> object:
            apps = [demo.TRANSFORM_APP, demo.FETCHER_SERVICE]
            return apps if key == demo.PER_SOURCE_APPS_VAR else "rendered"

        engine.held["/sources/fortinet"] = {"source": "fortinet"}
        monkeypatch.setattr(demo, "_complete_setup", made)
        monkeypatch.setattr(demo, "_profile_mk_value", profile)
        monkeypatch.setattr(demo, "_resolve_generator", lambda **_: Path())
        monkeypatch.setattr(demo, "_network", lambda **_: "network")
        monkeypatch.setattr(demo, "_check_catalogue", lambda **_: None)
        manifest = demo._read_manifest(path=demo.MANIFEST_FILE)

        with pytest.raises(demo.TakenError, match="source 'fortinet'"):
            demo._install(
                args=argparse.Namespace(**vars(ARGS), generator="g"),
                manifest=manifest,
            )

        assert {method for method, _ in engine.asked} == {"GET"}

    def test_a_fetcher_the_engine_never_answers_for_is_skipped(
        self, engine: _Engine
    ) -> None:
        engine.faults["GET", "/sources/fortinet"] = 0

        kept, replies = demo._ensure_fetchers(
            base=engine.url,
            fetchers=[SOURCE],
            per_source_apps=[demo.FETCHER_SERVICE],
            token="t",
        )

        assert (kept, replies) == ([], [])

    @pytest.mark.parametrize("deployed", [None, "1.0.0"])
    def test_the_published_demo_never_deploys_or_enables_a_held_source(
        self, engine: _Engine, deployed: str | None
    ) -> None:
        held = {
            "source": "fortinet",
            "display_name": "FortiGate",
            "state": "dormant",
            "current": "1.0.0",
            "deployed_version": deployed,
        }
        engine.held["/sources/fortinet"] = held

        demo._ensure_source(base=engine.url, body=SOURCE, published=True, token="t")

        assert {method for method, _ in engine.asked} == {"GET"}

    def test_a_source_made_after_the_check_stops_a_fetcher_step_too(
        self, engine: _Engine
    ) -> None:
        engine.held["/sources/fortinet"] = {"source": "fortinet"}

        with pytest.raises(demo.TakenError):
            demo._ensure_fetchers(
                base=engine.url,
                fetchers=[SOURCE],
                per_source_apps=[demo.FETCHER_SERVICE],
                token="t",
            )

        assert engine.held == {"/sources/fortinet": {"source": "fortinet"}}

    def test_the_published_demo_leaves_what_is_there(self, engine: _Engine) -> None:
        mine = {"source": "fortinet", "display_name": "Mine"}
        engine.held["/sources/fortinet"] = mine
        for path, body in TAKEN.values():
            engine.held.setdefault(path, body)
        engine.held["/dashboards/mine"] = {"id": "mine", "name": "demo-mine"}
        for name in demo._read_manifest(path=demo.MANIFEST_FILE)["sources"]:
            engine.held.setdefault(f"/sources/{name}", {})
            engine.held[f"/sources/{name}"] |= {
                "id": name,
                "connection": "c",
                "name": name,
            }
        engine.held["/sources/all_sources"] = {
            "id": "a",
            "connection": "c",
            "name": "all_sources",
        }
        before = dict(engine.held)

        demo._ensure_source(base=engine.url, body=SOURCE, published=True, token="t")
        demo.install_hunts(
            base=engine.url, published=True, root=demo.DEMO_DIR, token="t"
        )
        links = demo._install_console(published=True, token="t")

        assert {path: engine.held[path] for path in before} == before
        assert any("/dashboards/theirs" in line for line in links)
        assert {method for method, _ in engine.asked} == {"GET", "POST"}


class TestRecord:
    @pytest.mark.parametrize(
        ("status", "kept"),
        [
            pytest.param(None, ["fortinet"], id="created"),
            pytest.param(0, ["fortinet"], id="made-with-no-answer"),
            pytest.param(502, ["fortinet"], id="made-behind-a-5xx"),
        ],
    )
    def test_a_source_is_recorded_before_its_deploy(
        self, engine: _Engine, status: int | None, kept: list[str]
    ) -> None:
        if status is not None:
            engine.lost["/sources"] = status
        engine.faults["POST", "/sources/fortinet/deploy"] = 500

        with pytest.raises((*demo.ENGINE_FAULTS, demo.DemoError)):
            demo._ensure_source(base=engine.url, body=SOURCE, token="t")

        assert demo._recorded()["sources"] == kept

    def test_a_refused_create_is_not_recorded(
        self, engine: _Engine, record: Path
    ) -> None:
        engine.faults["POST", "/sources"] = 422

        with pytest.raises(demo.DemoError, match="HTTP 422"):
            demo._ensure_source(base=engine.url, body=SOURCE, token="t")

        assert not record.exists()

    def test_a_rule_made_by_a_try_with_no_answer_is_recorded(
        self, engine: _Engine
    ) -> None:
        engine.lost["/rules"] = 0

        lines = demo.install_hunts(base=engine.url, root=demo.DEMO_DIR, token="t")

        assert all(line.startswith("created") for line in lines)
        assert len(demo._recorded()["rules"]) == 2

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("[", id="malformed"),
            pytest.param("[]", id="no-mapping"),
            pytest.param('{"sources": ["fortinet"]}', id="no-created"),
            pytest.param('{"created": {"sources": "fortinet"}}', id="no-list"),
            pytest.param('{"created": {"sources": [1]}}', id="no-name"),
            pytest.param('{"created": {"tables": ["main"]}}', id="unknown-kind"),
            pytest.param('{"created": {}, "marks": []}', id="no-marks"),
        ],
    )
    @pytest.mark.usefixtures("stack")
    def test_an_unreadable_record_deletes_nothing(
        self, engine: _Engine, record: Path, text: str
    ) -> None:
        record.parent.mkdir()
        record.write_text(text, encoding="utf-8")
        engine.held["/sources/fortinet"] = {"source": "fortinet"}

        assert demo._remove_pack(args=ARGS) == 1

        assert "/sources/fortinet" in engine.held
        assert engine.asked == []
        assert record.read_text(encoding="utf-8") == text

    @pytest.mark.usefixtures("stack")
    @pytest.mark.parametrize(
        ("path", "theirs"),
        [
            pytest.param("/sources/fortinet", {"display_name": "Mine"}, id="source"),
            pytest.param(
                "/rules/demo-asa-logon-failed",
                {"created_at": "2026-12-30T00:00:00"},
                id="rule",
            ),
            pytest.param(
                "/hunts/demo-asa-logon-failed", {"cron": "0 * * * *"}, id="hunt"
            ),
        ],
    )
    def test_an_object_made_again_under_a_demo_name_is_left(
        self, engine: _Engine, path: str, theirs: dict
    ) -> None:
        _install(engine=engine, source=SOURCE | {"archive": True})
        engine.held[path] = engine.held[path] | theirs
        replaced = engine.held[path]

        assert demo._remove_pack(args=ARGS) == 1
        assert engine.held[path] == replaced
        assert ("DELETE", path) not in engine.asked

        assert demo._remove_pack(args=ARGS) == 0
        assert engine.held[path] == replaced

    @pytest.mark.parametrize(
        ("path", "status"),
        [
            pytest.param("/dashboards", 0, id="dashboard-no-answer"),
            pytest.param("/saved-search", 502, id="search-behind-a-5xx"),
        ],
    )
    def test_a_console_create_with_no_clear_answer_is_recorded(
        self, engine: _Engine, path: str, status: int
    ) -> None:
        engine.lost[path] = status

        with pytest.raises((*demo.ENGINE_FAULTS, demo.DemoError)):
            _install(engine=engine)

        made = [held for held in engine.held if held.startswith(f"{path}/")]
        ids = demo._recorded()["dashboards"] + demo._recorded()["searches"]
        assert made
        assert {held.rsplit("/", 1)[-1] for held in made} <= set(ids)

    def test_another_writers_rule_after_a_lost_try_is_not_claimed(
        self, engine: _Engine
    ) -> None:
        theirs = {"name": "demo-asa-logon-failed", "display_name": "Mine"}
        engine.racing["/rules"] = ("/rules/demo-asa-logon-failed", theirs)

        with pytest.raises(demo.DemoError, match="demo-asa-logon-failed"):
            demo.install_hunts(base=engine.url, root=demo.DEMO_DIR, token="t")

        assert "demo-asa-logon-failed" not in demo._recorded()["rules"]


class TestRemovePack:
    @pytest.mark.parametrize(
        ("archived", "archiver_runs", "purged"),
        [
            pytest.param(True, True, ["fortinet"], id="archived"),
            pytest.param(False, True, ["fortinet"], id="its-file-says-no-archive"),
            pytest.param(False, False, [], id="no-archiver"),
        ],
    )
    def test_deletes_what_it_created_and_leaves_the_rest(
        self,
        engine: _Engine,
        monkeypatch: pytest.MonkeyPatch,
        record: Path,
        stack: list[list[str]],
        archived: bool,
        archiver_runs: bool,
        purged: list,
    ) -> None:
        if not archiver_runs:
            monkeypatch.setattr(demo, "_resolved_services", lambda: ["dfe-engine"])
        theirs = {
            "/dashboards/mine": {"id": "mine", "name": "demo-mine"},
            "/hunts/mine": {},
            "/rules/mine": {},
            "/saved-search/mine": {"id": "mine", "name": "demo-mine"},
        }
        engine.held |= theirs
        _install(engine=engine, source=SOURCE | {"archive": archived})
        theirs |= {
            path: body
            for path, body in engine.held.items()
            if path.startswith("/sources/") and path != "/sources/fortinet"
        }
        engine.asked.clear()

        assert demo._remove_pack(args=ARGS) == 0

        assert engine.held == theirs
        assert not record.exists()
        deleted = [path.split("/")[1] for method, path in engine.asked]
        assert list(dict.fromkeys(deleted)) == [
            "hunts",
            "rules",
            "dashboards",
            "saved-search",
            "sources",
        ]
        purges = [args for args in stack if "purge" in args]
        assert ["apply"] in stack
        assert [args[args.index("--sources") + 1] for args in purges] == purged
        floors = [args[args.index("--since") + 1] for args in purges]
        assert [floor.split("=")[0] for floor in floors] == purged
        restart = ["restart", demo.ARCHIVER_SERVICE]
        assert (restart in stack) is bool(purged)
        assert not purged or stack.index(restart) < stack.index(purges[0])

    @pytest.mark.parametrize(
        ("owner", "removed", "code"),
        [
            pytest.param(str(REPO_ROOT), ["stream", "pruner"], 0, id="its-own"),
            pytest.param("", [], 1, id="unlabelled"),
            pytest.param("/elsewhere", [], 1, id="another-checkouts"),
            pytest.param(None, [], 0, id="none-runs"),
        ],
    )
    def test_with_nothing_recorded_it_removes_only_containers_it_started(
        self,
        engine: _Engine,
        stack: list[list[str]],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        owner: str | None,
        removed: list[str],
        code: int,
    ) -> None:
        engine.held["/sources/fortinet"] = {"source": "fortinet"}
        docker = demo._docker

        def listing(*, args: list[str]) -> demo.subprocess.CompletedProcess:
            answer = docker(args=args)
            if args[0] == "ps" and owner is not None:
                name = args[args.index("--filter") + 1].removeprefix("name=")
                # docker's name filter also matches a longer name
                answer.stdout = f"{name}\t{owner}\n{name}-2\t{REPO_ROOT}\n"
            return answer

        monkeypatch.setattr(demo, "_docker", listing)

        assert demo._remove_pack(args=ARGS) == code

        assert engine.asked == []
        assert [args[-1] for args in stack if args[0] == "rm"] == removed
        said = "".join(capsys.readouterr())
        assert said.count("so it is left") == (2 if code else 0)

    @pytest.mark.usefixtures("stack")
    @pytest.mark.parametrize(
        ("path", "change", "kept"),
        [
            pytest.param(
                "/dashboards", {"updatedAt": "later"}, True, id="dashboard-edited"
            ),
            pytest.param(
                "/saved-search", {"updatedAt": "later"}, True, id="search-edited"
            ),
            pytest.param("/saved-search", {"alerts": [{}]}, True, id="search-alert"),
            pytest.param(
                "/dashboards",
                {"tiles": [{"config": {"alert": {"threshold": 1}}}]},
                True,
                id="tile-alert",
            ),
            pytest.param("/dashboards", {}, False, id="untouched"),
        ],
    )
    def test_a_console_object_a_person_edited_is_left_and_named(
        self,
        engine: _Engine,
        record: Path,
        capsys: pytest.CaptureFixture[str],
        path: str,
        change: dict,
        kept: bool,
    ) -> None:
        _install(engine=engine)
        held = next(k for k in engine.held if k.startswith(f"{path}/"))
        engine.held[held] |= change
        name = engine.held[held]["name"]

        assert demo._remove_pack(args=ARGS) == 0

        left = [k for k in engine.held if k.startswith(("/dashboards/", "/saved-"))]
        assert left == ([held] if kept else [])
        assert (f"{name!r}: it was edited" in "".join(capsys.readouterr())) is kept
        assert not record.exists()

    @pytest.mark.usefixtures("stack")
    @pytest.mark.parametrize("path", ["/dashboards", "/saved-search"])
    def test_a_console_object_recorded_with_no_mark_is_deleted(
        self, engine: _Engine, record: Path, path: str
    ) -> None:
        _install(engine=engine)
        written = json.loads(record.read_text())
        for kind, *_ in demo.CONSOLE_KINDS:
            written["marks"].pop(kind, None)
        record.write_text(json.dumps(written))
        for key in engine.held:
            if key.startswith(f"{path}/"):
                engine.held[key]["updatedAt"] = "later"

        assert demo._remove_pack(args=ARGS) == 0

        assert not [k for k in engine.held if k.startswith(f"{path}/")]

    @pytest.mark.usefixtures("stack")
    def test_a_second_install_links_an_edited_dashboard_and_keeps_it(
        self, engine: _Engine
    ) -> None:
        _install(engine=engine)
        held = next(k for k in engine.held if k.startswith("/dashboards/"))
        engine.held[held] |= {"updatedAt": "later"}
        edited = dict(engine.held[held])

        links = demo._install_console(token="t")

        assert engine.held[held] == edited
        names = [v["name"] for k, v in engine.held.items() if k.startswith("/dash")]
        assert sorted(names) == sorted(set(names))
        assert any(f"/dashboards/{edited['id']}" in line for line in links)
        assert edited["id"] in demo._recorded()["dashboards"]

    @pytest.mark.usefixtures("stack")
    def test_an_edit_that_cannot_be_looked_for_keeps_the_object(
        self, engine: _Engine
    ) -> None:
        _install(engine=engine)
        recorded = demo._recorded()["dashboards"]
        engine.faults["GET", "/dashboards"] = 503

        assert demo._remove_pack(args=ARGS) == 1

        assert demo._recorded()["dashboards"] == recorded
        assert ("DELETE", f"/dashboards/{recorded[0]}") not in engine.asked

    @pytest.mark.usefixtures("stack")
    @pytest.mark.parametrize(
        ("kind", "status"),
        [
            pytest.param("dashboards", 503, id="dashboard-5xx"),
            pytest.param("hunts", 0, id="hunt-no-answer"),
            pytest.param("hunts", 503, id="hunt-5xx"),
            pytest.param("rules", 409, id="rule-refused"),
            pytest.param("searches", 0, id="search-no-answer"),
            pytest.param("sources", 409, id="source-refused"),
        ],
    )
    def test_an_object_that_was_not_deleted_stays_in_the_record(
        self, engine: _Engine, kind: str, record: Path, status: int
    ) -> None:
        _install(engine=engine)
        item = demo._recorded()[kind][0]
        route = {name: path for name, _, path, _ in demo.CONSOLE_KINDS}.get(
            kind, f"/{kind}"
        )
        engine.faults["DELETE", f"{route}/{item}"] = status

        assert demo._remove_pack(args=ARGS) == 1

        left = demo._recorded()
        assert left == {**dict.fromkeys(demo.RECORD_KINDS, []), kind: [item]}
        assert engine.asked.count(("DELETE", f"{route}/{item}")) == 1

        engine.faults.clear()
        assert demo._remove_pack(args=ARGS) == 0

        assert f"{route}/{item}" not in engine.held
        assert not record.exists()

    @pytest.mark.usefixtures("stack")
    @pytest.mark.parametrize(
        ("store", "kept"),
        [
            pytest.param("another-stack", False, id="another-stack"),
            pytest.param("", False, id="engine-with-no-commit"),
            pytest.param(None, True, id="store-unreadable"),
        ],
    )
    def test_a_name_is_deleted_only_on_the_stack_that_recorded_it(
        self,
        engine: _Engine,
        monkeypatch: pytest.MonkeyPatch,
        record: Path,
        store: str | None,
        kept: bool,
    ) -> None:
        _install(engine=engine)
        later = {
            path: body
            for path, body in engine.held.items()
            if path.split("/")[1] in demo.NAMED_KINDS
        }
        engine.asked.clear()
        monkeypatch.setattr(demo, "_store_id", lambda: store)

        demo._remove_pack(args=ARGS)

        assert later.items() <= engine.held.items()
        deleted = {p.split("/")[1] for m, p in engine.asked if m == "DELETE"}
        assert not deleted & set(demo.NAMED_KINDS)
        assert record.exists() is kept

    @pytest.mark.parametrize(
        ("store", "lookup", "stays"),
        [
            pytest.param("another-stack", None, False, id="another-stack"),
            pytest.param("this-stack", 401, True, id="lookup-refused"),
            pytest.param("this-stack", 500, True, id="lookup-5xx"),
        ],
    )
    def test_a_deleted_source_is_purged_only_once_the_engine_says_it_is_gone(
        self,
        engine: _Engine,
        record: Path,
        stack: list[list[str]],
        store: str,
        lookup: int | None,
        stays: bool,
    ) -> None:
        record.parent.mkdir()
        record.write_text(
            json.dumps(
                {
                    "created": {"purge": ["fortinet"]},
                    "since": {"fortinet": "1"},
                    "store": store,
                }
            ),
            encoding="utf-8",
        )
        if lookup is not None:
            engine.faults["GET", "/sources/fortinet"] = lookup

        demo._remove_pack(args=ARGS)

        assert not [
            args for args in stack if {"purge", demo.CURSOR_REMOVER} & set(args)
        ]
        assert record.exists() is stays

    @pytest.mark.usefixtures("stack")
    def test_the_removal_hands_make_no_value_it_read_from_dotenv(
        self, engine: _Engine, monkeypatch: pytest.MonkeyPatch, record: Path
    ) -> None:
        key = "DFE_TEST_DOTENV_VALUE"
        monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(
            demo, "_load_dotenv", lambda: monkeypatch.setenv(key, "from .env")
        )
        handed: list[dict[str, str]] = []
        monkeypatch.setattr(
            demo, "_apply", lambda *, environ, **_: handed.append(environ)
        )
        _install(engine=engine)

        demo._remove_pack(args=ARGS)

        assert [key in environ for environ in handed] == [False]

    @pytest.mark.usefixtures("stack")
    def test_a_name_recorded_on_another_stack_is_taken(
        self, engine: _Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install(engine=engine)
        monkeypatch.setattr(demo, "_store_id", lambda: "another-stack")

        with pytest.raises(demo.TakenError, match="source 'fortinet'"):
            demo._refuse_taken(base=engine.url, sources=["fortinet"], token="t")
        assert demo._recorded()["dashboards"]

    @pytest.mark.parametrize("failing", ["cursors", "purge", "restart", "no-engine"])
    def test_what_stays_fails_the_removal_until_a_later_run_clears_it(
        self,
        engine: _Engine,
        monkeypatch: pytest.MonkeyPatch,
        record: Path,
        stack: list[list[str]],
        failing: str,
    ) -> None:
        _install(engine=engine, source=SOURCE | {"archive": True})
        working = demo._docker

        def broken(*, args: list[str], **given: object):
            done = working(args=args, **given)
            word = demo.CURSOR_REMOVER if failing == "cursors" else failing
            done.returncode = 1 if word in args else 0
            return done

        with monkeypatch.context() as patched:
            if failing == "no-engine":
                patched.setattr(demo, "_container", lambda **_: "")
            else:
                patched.setattr(demo, "_docker", broken)

            assert demo._remove_pack(args=ARGS) == 1

        left = [name for names in demo._recorded().values() for name in names]
        assert "fortinet" in left

        assert demo._remove_pack(args=ARGS) == 0
        assert not record.exists()

    @pytest.mark.usefixtures("stack")
    def test_a_name_recorded_with_no_mark_stays_recorded_and_undeleted(
        self, engine: _Engine, record: Path
    ) -> None:
        engine.held["/sources/fortinet"] = {}
        record.parent.mkdir()
        record.write_text(
            '{"created": {"sources": ["fortinet"]}, "store": "this-stack"}',
            encoding="utf-8",
        )

        assert demo._remove_pack(args=ARGS) == 1

        assert "/sources/fortinet" in engine.held
        assert demo._recorded()["sources"] == ["fortinet"]

    def test_a_new_source_takes_the_store_over_from_a_console_only_record(
        self, record: Path
    ) -> None:
        record.parent.mkdir()
        record.write_text(
            '{"created": {"dashboards": ["d"]}, "store": "a-gone-stack"}',
            encoding="utf-8",
        )

        demo._record(item="fortinet", kind="sources")

        assert demo._read_record()["store"] == "this-stack"

    @pytest.mark.usefixtures("stack")
    def test_one_failed_source_does_not_keep_the_others(self, engine: _Engine) -> None:
        for name in ("first", "second", "third"):
            engine.held[f"/sources/{name}"] = {}
            mark = demo._mark(held={}, kind="sources")
            demo._record(item=name, kind="sources", mark=mark)
        engine.faults["DELETE", "/sources/second"] = 0

        demo._remove_pack(args=ARGS)

        assert list(engine.held) == ["/sources/second"]
        assert demo._recorded()["sources"] == ["second"]


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({}, id="no-setup"),
        pytest.param({"initial_setup": None}, id="null-setup"),
        pytest.param({"initial_setup": {}}, id="no-steps"),
        pytest.param([], id="no-mapping"),
    ],
)
def test_an_unexpected_setup_status_is_one_error(
    engine: _Engine, answer: object
) -> None:
    engine.held["/auth/setup-status"] = answer

    with pytest.raises(demo.DemoError, match="no list of pending setup steps"):
        demo._first_user_pending(base=engine.url, token="t")
