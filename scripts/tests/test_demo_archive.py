#  Project:      dfe-docker
#  File:         tests/test_demo_archive.py
#  Purpose:      Assert the demo's archive tool keeps the archive small, clears a source and names what it holds, and that the pack manifest matches the source files
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on the demo packs that need no stack: resources/demo/archive.py over a temporary archive, each pack's demo.json against its files, and the removal of its hunts and rules over HTTP."""

import argparse
import importlib.util
import json
import os
import threading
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

pytestmark = pytest.mark.usefixtures("engine_python_here")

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
    def test_each_pack_carries_each_rule_its_hunts_run(self, pack: str) -> None:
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
    def test_installs_hunts_and_warns_rather_than_failing(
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

        def get_json(**_: object) -> tuple[int, dict]:
            return answer(kind="get")

        def post_json(**_: object) -> tuple[int, dict]:
            return answer(kind="post")

        for kind, body in (
            ("rules", {"name": "r", "user_sql": "SELECT 1"}),
            ("hunts", {"name": "h", "rules": ["r"]}),
        ):
            (tmp_path / kind).mkdir()
            (tmp_path / kind / f"{body['name']}.yaml").write_text(
                json.dumps(body), encoding="utf-8"
            )
        answers = {"get": list(gets), "post": list(posts)}
        calls = {"get": 0, "post": 0}

        monkeypatch.setattr(demo, "_api_get_json", get_json)
        monkeypatch.setattr(demo, "_api_post_json", post_json)
        monkeypatch.setattr(demo, "HUNT_INSTALL_TIMEOUT_SECONDS", 0.2)
        monkeypatch.setattr(demo, "HUNT_INSTALL_INTERVAL_SECONDS", 0.01)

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
                "r", {"name": "other", "rules": ["r"]}, ["h"], "named for", id="name"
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
                assert body["name"].startswith(demo.CONSOLE_PREFIX)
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


class TestInstalledSources:
    def test_deletes_only_what_this_checkouts_demo_created(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        marker = tmp_path / "installed.json"
        monkeypatch.setattr(demo, "INSTALLED_FILE", marker)
        manifest = {"sources": ["cisco-asa", "fortinet", "feodo-c2"]}

        assert demo._installed_sources(manifest=manifest) == []

        marker.write_text('{"sources": ["fortinet", "elsewhere"]}', encoding="utf-8")

        assert demo._installed_sources(manifest=manifest) == ["fortinet"]

    def test_an_unreadable_marker_deletes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        marker = tmp_path / "installed.json"
        marker.write_text("[", encoding="utf-8")
        monkeypatch.setattr(demo, "INSTALLED_FILE", marker)

        assert demo._installed_sources(manifest={"sources": ["fortinet"]}) == []


class _Engine:
    """A loopback dfe-engine that answers DELETE as the real one does: 409 for `refused`, 200 for a source it holds, 204 for a hunt or rule it holds and 404 for any other. A `dropped` path loses the connection with no answer."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.dropped = ""
        self.held: set[str] = set()
        self.refused = ""
        self.url = ""


@pytest.fixture
def engine() -> Iterator[_Engine]:
    state = _Engine()

    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self) -> None:
            state.asked.append(self.path)
            if self.path == state.dropped:
                self.close_connection = True
                return
            if self.path == state.refused:
                status = 409
            elif self.path in state.held:
                state.held.remove(self.path)
                status = 200 if self.path.startswith("/sources/") else 204
            else:
                status = 404
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


def _paths(*, pack: str) -> tuple[list[str], list[str]]:
    """The engine paths of a pack's hunts and of its rules, read from its files."""
    root = demo_pack_dir(pack=pack)
    return tuple(
        [f"/{kind}/{path.stem}" for path in sorted((root / kind).glob("*.yaml"))]
        for kind in ("hunts", "rules")
    )


class TestRemoveHunts:
    @pytest.mark.parametrize("pack", ["", *demo_pack_names()])
    def test_removes_a_packs_hunts_then_its_rules_and_nothing_else(
        self, engine: _Engine, pack: str
    ) -> None:
        hunts, rules = _paths(pack=pack)
        others = {"/hunts/someone-elses", "/rules/someone-elses"}
        engine.held = {*hunts, *rules, *others}

        lines = demo.remove_hunts(
            base=engine.url, root=demo_pack_dir(pack=pack), token="t"
        )

        assert hunts and rules
        assert engine.asked == [*hunts, *rules]
        assert engine.held == others
        assert len(lines) == len(hunts) + len(rules)

    def test_a_gone_object_is_silent_and_a_refused_one_warns_without_stopping(
        self, engine: _Engine
    ) -> None:
        hunts, rules = _paths(pack="")
        engine.held = {hunts[0], *rules}
        engine.refused = hunts[0]

        lines = demo.remove_hunts(base=engine.url, root=demo.DEMO_DIR, token="t")

        refused = hunts[0].rsplit("/", 1)[-1]
        assert lines[0].startswith(f"WARNING hunt '{refused}' not removed")
        assert lines[1:] == [f"deleted rule '{p.rsplit('/', 1)[-1]}'" for p in rules]
        assert engine.asked == [*hunts, *rules]


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        pytest.param("refused", "'second' returned HTTP 409", id="refused"),
        pytest.param("dropped", "deleting source 'second' failed", id="lost"),
    ],
)
def test_a_failed_source_delete_does_not_keep_the_sources_after_it(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch, fault: str, message: str
) -> None:
    monkeypatch.setenv(IN_STACK_KEY, "true")
    engine.held = {"/sources/first", "/sources/second", "/sources/third"}
    setattr(engine, fault, "/sources/second")

    with pytest.raises(demo.DemoError, match=message):
        demo._delete_sources(
            base=engine.url, names=["first", "second", "third"], token="t"
        )

    assert engine.held == {"/sources/second"}


@pytest.mark.parametrize(
    ("installed", "stays"),
    [
        pytest.param(False, "", id="never-ran-here"),
        pytest.param(True, "", id="installed"),
        pytest.param(True, "hunt", id="a-hunt-stays"),
        pytest.param(True, "console", id="a-dashboard-stays"),
    ],
)
def test_removes_the_packs_objects_only_where_the_demo_was_installed(
    engine: _Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    installed: bool,
    stays: str,
) -> None:
    console_removals: list[str] = []

    def container(*, service: str) -> str:
        return service if service in (demo.ENGINE_SERVICE, demo.HYPERDX_SERVICE) else ""

    def remove_console(*, token: str) -> int:
        console_removals.append(token)
        if stays == "console":
            raise demo.DemoError("the console refused a delete")
        return 1

    def docker(*, args: list[str], **_: object) -> demo.subprocess.CompletedProcess:
        return demo.subprocess.CompletedProcess(
            args=args, returncode=0, stderr="", stdout=""
        )

    def session(**_: object) -> demo.Session:
        return demo.Session(password="pw", token="t")

    def nothing(**_: object) -> None:
        return None

    record = tmp_path / "installed.json"
    manifest = demo._read_manifest(path=demo.MANIFEST_FILE)
    hunts, rules = _paths(pack="")
    mine = {*hunts, *rules}
    engine.held = set(mine)
    if installed:
        record.write_text(
            json.dumps({"sources": manifest["sources"]}), encoding="utf-8"
        )
        engine.held |= {f"/sources/{name}" for name in manifest["sources"]}
    engine.refused = hunts[0] if stays == "hunt" else ""
    # No docker, login or `make apply` behind the removal
    monkeypatch.setenv(IN_STACK_KEY, "true")
    monkeypatch.setattr(demo, "INSTALLED_FILE", record)
    monkeypatch.setattr(demo, "_apply", nothing)
    monkeypatch.setattr(demo, "_container", container)
    monkeypatch.setattr(demo, "_docker", docker)
    monkeypatch.setattr(demo, "_engine_base", lambda: engine.url)
    monkeypatch.setattr(demo, "_load_dotenv", nothing)
    monkeypatch.setattr(demo, "_load_env_file", nothing)
    monkeypatch.setattr(demo, "_remove_console", remove_console)
    monkeypatch.setattr(demo, "_session", session)
    args = argparse.Namespace(
        container="stream", dev=False, image="image", pruner="pruner"
    )

    demo._remove_pack(args=args, manifest=manifest)

    if stays == "hunt":
        assert engine.held == {hunts[0]}
    else:
        assert engine.held == (set() if installed else mine)
    assert console_removals == (["t"] if installed else [])
    # A record kept is what lets the next `make demo-stop` try again
    assert record.exists() is bool(stays)
