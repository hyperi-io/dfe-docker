#  Project:      dfe-docker
#  File:         scripts/tests/test_replay_fetch.py
#  Purpose:      Tests for scripts/replay_fetch.py, the captured-poll server a pack's fetcher sources replay from
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The checks on scripts/replay_fetch.py: the time shift, the silenced poll, the live feed check, the committed packs it loads and a real round trip over HTTP."""

import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import replay_fetch
from _common import demo_pack_dir

POLLED_MS = 1_794_605_497_000
REPLAY_UNIT = {
    "base_url": "{{ vars.replay_url }}",
    "path": "/air",
    "rows": {"at": "/ac", "decoder": "json_at"},
    "unit": "replay",
}
LIVE_UNIT = {
    "path": "/v2/point/{{ vars.lat }}",
    "query": {"from": "{{ int(window.end) - 600000 }}", "radius": "{{ vars.radius }}"},
    "rows": {"at": "/ac", "decoder": "json_at"},
    "unit": "point",
}


def _source(*, endpoints: list[dict]) -> str:
    """A fetcher source file whose live feed is api.example and whose profile has these endpoints."""
    body = {
        "fetcher": {
            "config": {
                "profile": {
                    "base_url": "{{ vars.api_url }}",
                    "endpoints": endpoints,
                    "headers": {"Accept": "application/json"},
                },
                "vars": {
                    "api_url": "https://api.example",
                    "lat": "-33.9",
                    "radius": "100",
                },
            }
        },
        "source": "air",
    }
    return json.dumps(body)


def _pack(*, endpoints: list[dict], lines: list[str], root: Path) -> Path:
    """A pack holding one fetcher source `air` and its captured polls."""
    (root / "sources").mkdir(parents=True)
    (root / "sources" / "air.yaml").write_text(
        _source(endpoints=endpoints), encoding="utf-8"
    )
    (root / "events" / "air").mkdir(parents=True)
    (root / "events" / "air" / "demo.log").write_text(
        "".join(f"{line}\n" for line in lines), encoding="utf-8"
    )
    return root


def _replay(
    *, min_live_rows: int = 1, url: str = "http://127.0.0.1:1/air"
) -> replay_fetch.Replay:
    """Two captured polls, silenced while `url` answers with `min_live_rows` rows or more at /ac."""
    polls = [
        (POLLED_MS, {"ac": [{"hex": "a"}], "now": POLLED_MS}),
        (POLLED_MS + 10_000, {"ac": [{"hex": "b"}], "now": POLLED_MS + 10_000}),
    ]
    probe = replay_fetch.Probe(headers={}, rows_at="/ac", url=url)
    return replay_fetch.Replay(
        live=("127.0.0.1", 1),
        min_live_rows=min_live_rows,
        polls=polls,
        probe=probe,
        rows_at="/ac",
        step_ms=10_000,
    )


def _closed_port() -> int:
    """A loopback port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def _live_feed(*, payload: bytes, status: int) -> Iterator[tuple[str, dict]]:
    """A local live feed answering every GET with `answer`, which a test may change."""
    answer = {"status": status, "payload": payload}

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(answer["status"])
            self.send_header("Content-Length", str(len(answer["payload"])))
            self.end_headers()
            self.wfile.write(answer["payload"])

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
    thread = threading.Thread(daemon=True, target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v2", answer
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def served() -> Iterator[tuple[replay_fetch.ThreadingHTTPServer, dict]]:
    replays = {}
    server = replay_fetch.serve(port=0, replays=replays)
    thread = threading.Thread(daemon=True, target=server.serve_forever)
    thread.start()
    try:
        yield server, replays
    finally:
        server.shutdown()
        server.server_close()


def _get(*, path: str, server: replay_fetch.ThreadingHTTPServer) -> tuple[int, object]:
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"
    try:
        with urllib.request.urlopen(url, timeout=10) as answer:  # noqa: S310
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as error:
        return error.code, None


class TestShifted:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (POLLED_MS, POLLED_MS + 60_000),
            (POLLED_MS - 86_400_000, POLLED_MS - 86_400_000 + 60_000),
            (POLLED_MS - 86_400_001, POLLED_MS - 86_400_001),
            (230_987_940, 230_987_940),
            (0, 0),
            (True, True),
            (float(POLLED_MS), float(POLLED_MS)),
            ("2026-11-13T21:31:47Z", "2026-11-13T21:31:47Z"),
            (None, None),
        ],
        ids=[
            "poll-time",
            "a-day-before",
            "past-a-day",
            "mmsi",
            "zero",
            "bool",
            "float",
            "text",
            "null",
        ],
    )
    def test_moves_only_epoch_milliseconds_near_the_poll(
        self, value: object, expected: object
    ) -> None:
        body = {"features": [{"properties": {"t": value}}]}

        moved = replay_fetch.shifted(body=body, offset_ms=60_000, polled_ms=POLLED_MS)

        assert moved == {"features": [{"properties": {"t": expected}}]}


class TestEmptied:
    @pytest.mark.parametrize(
        ("pointer", "body", "expected"),
        [
            ("/ac", {"ac": [1, 2], "now": 5}, {"ac": [], "now": 5}),
            ("/features", {"features": [{"a": 1}]}, {"features": []}),
            ("/a/0/b", {"a": [{"b": [1]}]}, {"a": [{"b": []}]}),
            ("/a~1b", {"a/b": [1]}, {"a/b": []}),
            ("", [{"ip_address": "192.0.2.1"}], []),
        ],
        ids=["top", "geojson", "nested", "escaped", "whole-body"],
    )
    def test_blanks_the_rows_and_keeps_the_rest(
        self, pointer: str, body: dict, expected: dict
    ) -> None:
        assert replay_fetch.emptied(body=body, pointer=pointer) == expected
        assert body != expected

    @pytest.mark.parametrize(
        ("pointer", "body", "message"),
        [
            ("ac", {"ac": []}, "not a JSON pointer"),
            ("/n/x", {"n": 3}, "leads into a int"),
        ],
        ids=["relative", "into-a-number"],
    )
    def test_refuses_a_pointer_it_cannot_follow(
        self, pointer: str, body: dict, message: str
    ) -> None:
        with pytest.raises(replay_fetch.ReplayError, match=message):
            replay_fetch.emptied(body=body, pointer=pointer)


class TestPollAt:
    @pytest.mark.parametrize(
        ("elapsed_ms", "hex_code"),
        [(0, "a"), (9_999, "a"), (10_000, "b"), (20_000, "a"), (35_000, "b")],
    )
    def test_serves_the_capture_as_far_in_as_the_replay_has_run(
        self, elapsed_ms: int, hex_code: str
    ) -> None:
        now_ms = POLLED_MS + 3_600_000
        replay = _replay()

        body = replay_fetch.poll_at(
            now_ms=now_ms, replay=replay, started_ms=now_ms - elapsed_ms
        )

        assert isinstance(body, dict)
        assert body["ac"] == [{"hex": hex_code}]
        assert body["now"] == now_ms


class TestLoadReplays:
    def test_reads_the_committed_demo_pack(self) -> None:
        replays = replay_fetch.load_replays(root=demo_pack_dir(pack=""))

        assert sorted(replays) == ["feodo-c2"]
        assert replays["feodo-c2"].rows_at == ""
        assert replays["feodo-c2"].min_live_rows == 2
        assert replays["feodo-c2"].live == ("feodotracker.abuse.ch", 443)
        assert replays["feodo-c2"].probe.url == (
            "https://feodotracker.abuse.ch/downloads/ipblocklist.json"
        )
        body = replays["feodo-c2"].polls[0][1]
        assert isinstance(body, list)
        assert body
        assert replay_fetch.emptied(body=body, pointer="") == []

    def test_reads_the_committed_theatre_pack(self) -> None:
        replays = replay_fetch.load_replays(root=demo_pack_dir(pack="theatre"))

        assert sorted(replays) == ["adsb-tracks", "ais-tracks"]
        assert replays["adsb-tracks"].rows_at == "/ac"
        assert replays["adsb-tracks"].min_live_rows == 28
        assert replays["ais-tracks"].min_live_rows == 45
        assert replays["adsb-tracks"].live == ("api.adsb.lol", 443)
        assert replays["ais-tracks"].rows_at == "/features"
        assert replays["ais-tracks"].live == ("meri.digitraffic.fi", 443)
        assert replays["adsb-tracks"].probe.url == (
            "https://api.adsb.lol/v2/point/-33.94/151.18/100"
        )
        assert replays["adsb-tracks"].probe.rows_at == "/ac"
        # The poll window's value is filled at each probe, not part of the fixed url
        assert replays["ais-tracks"].probe.behind_ms == (("from", 600_000),)
        assert replays["ais-tracks"].probe.url == (
            "https://meri.digitraffic.fi/api/ais/v1/locations"
            "?latitude=60.1&longitude=24.95&radius=60"
        )
        assert replays["ais-tracks"].probe.headers["Accept-Encoding"] == "gzip"
        for replay in replays.values():
            # Ten minutes of polls ten seconds apart
            assert replay.step_ms == pytest.approx(10_000, abs=1_000)
            assert len(replay.polls) >= 55

    def test_the_live_feed_must_carry_half_the_captured_median_to_silence_it(
        self, tmp_path: Path
    ) -> None:
        lines = [
            json.dumps({"polled_ms": POLLED_MS + n, "body": {"ac": [{}] * rows}})
            for n, rows in enumerate([4, 10, 12, 2, 40])
        ]
        root = _pack(endpoints=[REPLAY_UNIT, LIVE_UNIT], lines=lines, root=tmp_path)

        replays = replay_fetch.load_replays(root=root)

        # The median of 2, 4, 10, 12, 40 is 10
        assert replays["air"].min_live_rows == 5

    def test_asks_the_live_unit_with_what_vars_can_fill(self, tmp_path: Path) -> None:
        line = f'{{"polled_ms": {POLLED_MS}, "body": {{}}}}'
        root = _pack(endpoints=[REPLAY_UNIT, LIVE_UNIT], lines=[line], root=tmp_path)

        replays = replay_fetch.load_replays(root=root)

        assert replays["air"].probe == replay_fetch.Probe(
            behind_ms=(("from", 600_000),),
            headers={"Accept": "application/json"},
            rows_at="/ac",
            url="https://api.example/v2/point/-33.9?radius=100",
        )

    def test_a_json_array_unit_with_no_at_reads_the_whole_body(
        self, tmp_path: Path
    ) -> None:
        unit = {**LIVE_UNIT, "rows": {"decoder": "json_array"}}
        line = f'{{"polled_ms": {POLLED_MS}, "body": [{{"a": 1}}]}}'
        root = _pack(endpoints=[unit], lines=[line], root=tmp_path)

        replays = replay_fetch.load_replays(root=root)

        assert replays["air"].rows_at == ""
        assert replays["air"].probe.rows_at == ""

    def test_adds_the_replay_unit_a_live_only_source_lacks(
        self, tmp_path: Path
    ) -> None:
        line = f'{{"polled_ms": {POLLED_MS}, "body": [1]}}'
        root = _pack(endpoints=[LIVE_UNIT], lines=[line], root=tmp_path)

        replays = replay_fetch.load_replays(root=root)

        assert replays["air"].rows_at == "/ac"
        assert replays["air"].probe.rows_at == "/ac"
        derived = replay_fetch.with_replay_unit(
            body=json.loads(_source(endpoints=[LIVE_UNIT]))
        )
        assert derived["fetcher"]["config"]["vars"]["replay_url"] == (
            replay_fetch.REPLAY_URL
        )
        assert [
            e["unit"] for e in derived["fetcher"]["config"]["profile"]["endpoints"]
        ] == [
            "replay",
            "point",
        ]
        assert derived["fetcher"]["config"]["profile"]["endpoints"][0]["path"] == "/air"
        assert replay_fetch.with_replay_unit(body=derived) == derived

    def test_skips_a_fetcher_with_no_capture(self, tmp_path: Path) -> None:
        root = _pack(endpoints=[REPLAY_UNIT, LIVE_UNIT], lines=["{}"], root=tmp_path)
        (root / "events" / "air" / "demo.log").unlink()

        assert replay_fetch.load_replays(root=root) == {}

    @pytest.mark.parametrize(
        ("endpoints", "lines", "message"),
        [
            ([REPLAY_UNIT, LIVE_UNIT], [], "holds no captured polls"),
            ([REPLAY_UNIT, LIVE_UNIT], ["{"], "line 1 is not a captured poll"),
            (
                [REPLAY_UNIT, LIVE_UNIT],
                ['{"body": {}}'],
                "line 1 is not a captured poll",
            ),
            ([], [f'{{"polled_ms": {POLLED_MS}, "body": {{}}}}'], "no 'replay' unit"),
            (
                [
                    {**REPLAY_UNIT, "rows": {"decoder": "document"}},
                    LIVE_UNIT,
                ],
                [f'{{"polled_ms": {POLLED_MS}, "body": {{}}}}'],
                "not a JSON pointer",
            ),
            (
                [{**LIVE_UNIT, "rows": {"decoder": "document"}}],
                [f'{{"polled_ms": {POLLED_MS}, "body": {{}}}}'],
                "not a JSON pointer",
            ),
            (
                [REPLAY_UNIT],
                [f'{{"polled_ms": {POLLED_MS}, "body": {{}}}}'],
                "no live unit to ask",
            ),
            (
                [REPLAY_UNIT, {**LIVE_UNIT, "path": "/{{ int(window.end) }}"}],
                [f'{{"polled_ms": {POLLED_MS}, "body": {{}}}}'],
                "need more than `vars`",
            ),
        ],
        ids=[
            "empty",
            "malformed",
            "no-poll-time",
            "no-units",
            "document-replay-unit-with-no-at",
            "document-live-unit-with-no-at",
            "no-live-unit",
            "unfillable-path",
        ],
    )
    def test_refuses_a_replay_it_cannot_serve(
        self, tmp_path: Path, endpoints: list[dict], lines: list[str], message: str
    ) -> None:
        root = _pack(endpoints=endpoints, lines=lines, root=tmp_path)

        with pytest.raises(replay_fetch.ReplayError, match=message):
            replay_fetch.load_replays(root=root)


class TestServe:
    @pytest.mark.parametrize(
        ("status", "payload", "silent"),
        [
            (200, b'{"ac": [{"hex": "z"}]}', True),
            (200, b'{"ac": []}', False),
            (200, b'{"msg": "No error"}', False),
            (200, b"not json", False),
            (503, b'{"ac": [{"hex": "z"}]}', False),
            (None, b"", False),
        ],
        ids=[
            "answers-with-rows",
            "answers-empty",
            "answers-without-the-rows-key",
            "answers-text",
            "answers-an-error",
            "unreachable",
        ],
    )
    def test_serves_the_capture_unless_the_live_feed_has_rows(
        self,
        served: tuple[replay_fetch.ThreadingHTTPServer, dict],
        status: int | None,
        payload: bytes,
        silent: bool,
    ) -> None:
        server, replays = served
        # None stands for a feed nothing listens for
        with _live_feed(payload=payload, status=(status) or (200)) as (url, _):
            replays["air"] = _replay(
                url=url if status else f"http://127.0.0.1:{_closed_port()}/v2"
            )

            code, body = _get(path="/air", server=server)

        assert code == 200
        assert isinstance(body, dict)
        assert body["ac"] == ([] if silent else [{"hex": "a"}])
        assert body["now"] > POLLED_MS

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("true", True),
            ("TRUE", True),
            (" true ", True),
            ("1", False),
            ("", False),
            (None, False),
        ],
        ids=["true", "upper", "padded", "one", "empty", "unset"],
    )
    def test_only_true_turns_replay_only_on(
        self, value: str | None, expected: bool
    ) -> None:
        environ = {} if value is None else {replay_fetch.REPLAY_ONLY_KEY: value}

        assert replay_fetch.replay_only_set(environ=environ) is expected

    def test_replay_only_serves_the_capture_and_never_asks_the_feed(self) -> None:
        asked: list[str] = []

        class Feed(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                asked.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ac": [{"hex": "z"}]}')

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        feed = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
        threading.Thread(daemon=True, target=feed.serve_forever).start()
        replays = {"air": _replay(url=f"http://127.0.0.1:{feed.server_address[1]}/v2")}
        server = replay_fetch.serve(port=0, replay_only=True, replays=replays)
        threading.Thread(daemon=True, target=server.serve_forever).start()
        try:
            _, body = _get(path="/air", server=server)
        finally:
            for running in (server, feed):
                running.shutdown()
                running.server_close()

        assert body["ac"] == [{"hex": "a"}]
        assert asked == []

    @pytest.mark.parametrize(
        ("rows", "silent"),
        [(2, False), (3, True), (9, True)],
        ids=["thin", "enough", "busy"],
    )
    def test_a_feed_thinner_than_the_capture_does_not_silence_it(
        self,
        served: tuple[replay_fetch.ThreadingHTTPServer, dict],
        rows: int,
        silent: bool,
    ) -> None:
        server, replays = served
        payload = json.dumps({"ac": [{"hex": str(n)} for n in range(rows)]}).encode()
        with _live_feed(payload=payload, status=200) as (url, _):
            replays["air"] = _replay(min_live_rows=3, url=url)

            _, body = _get(path="/air", server=server)

        assert body["ac"] == ([] if silent else [{"hex": "a"}])

    @pytest.mark.parametrize(
        ("minimum", "rows", "silent"),
        [(0, 0, False), (0, 1, True), (-3, 1, True)],
        ids=["zero-minimum-needs-a-row", "zero-minimum-one-row", "negative-minimum"],
    )
    def test_a_minimum_below_one_still_needs_a_row(
        self,
        served: tuple[replay_fetch.ThreadingHTTPServer, dict],
        minimum: int,
        rows: int,
        silent: bool,
    ) -> None:
        server, replays = served
        payload = json.dumps({"ac": [{"hex": str(n)} for n in range(rows)]}).encode()
        with _live_feed(payload=payload, status=200) as (url, _):
            replays["air"] = _replay(min_live_rows=minimum, url=url)

            _, body = _get(path="/air", server=server)

        assert body["ac"] == ([] if silent else [{"hex": "a"}])

    def test_a_thin_feed_is_asked_again_on_the_longer_wait(
        self, served: tuple[replay_fetch.ThreadingHTTPServer, dict]
    ) -> None:
        server, replays = served
        with _live_feed(payload=b'{"ac": [{"hex": "z"}]}', status=200) as (url, answer):
            replays["air"] = _replay(min_live_rows=3, url=url)
            assert _get(path="/air", server=server)[1]["ac"] == [{"hex": "a"}]

            # Three rows now, but the thin answer holds for the wait of a feed with rows
            answer["payload"] = b'{"ac": [{}, {}, {}]}'
            replays["air"].checked -= replay_fetch.NO_ROWS_CHECK_SECONDS
            assert _get(path="/air", server=server)[1]["ac"] == [{"hex": "a"}]

            replays["air"].checked -= replay_fetch.LIVE_ROWS_CHECK_SECONDS
            assert _get(path="/air", server=server)[1]["ac"] == []

    def test_the_probe_asks_for_the_window_the_live_unit_reads(self) -> None:
        seen = []

        class Feed(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                seen.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "11")
                self.end_headers()
                self.wfile.write(b'{"ac": [1]}')

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Feed)
        threading.Thread(daemon=True, target=server.serve_forever).start()
        try:
            probe = replay_fetch.Probe(
                behind_ms=(("from", 600_000),),
                headers={},
                rows_at="/ac",
                url=f"http://127.0.0.1:{server.server_address[1]}/v1?radius=60",
            )
            count = replay_fetch._live_rows(now_ms=1_000_000, probe=probe)
        finally:
            server.shutdown()
            server.server_close()

        assert count == 1
        assert seen == ["/v1?radius=60&from=400000"]

    def test_asks_the_live_feed_again_on_the_wait_its_last_answer_sets(
        self, served: tuple[replay_fetch.ThreadingHTTPServer, dict]
    ) -> None:
        server, replays = served
        with _live_feed(payload=b'{"ac": []}', status=200) as (url, answer):
            replays["air"] = _replay(url=url)
            assert _get(path="/air", server=server)[1]["ac"] == [{"hex": "a"}]

            # Rows appear, but the empty answer holds until its wait ends
            answer["payload"] = b'{"ac": [{"hex": "z"}]}'
            assert _get(path="/air", server=server)[1]["ac"] == [{"hex": "a"}]

            replays["air"].checked -= replay_fetch.NO_ROWS_CHECK_SECONDS
            assert _get(path="/air", server=server)[1]["ac"] == []

            # Rows gone, the longer wait of a feed with rows holds silence
            answer["payload"] = b'{"ac": []}'
            replays["air"].checked -= replay_fetch.NO_ROWS_CHECK_SECONDS
            assert _get(path="/air", server=server)[1]["ac"] == []

            replays["air"].checked -= replay_fetch.LIVE_ROWS_CHECK_SECONDS
            assert _get(path="/air", server=server)[1]["ac"] == [{"hex": "a"}]

    def test_refuses_a_source_it_holds_no_capture_for(
        self, served: tuple[replay_fetch.ThreadingHTTPServer, dict]
    ) -> None:
        server, _ = served

        assert _get(path="/sea", server=server) == (404, None)
