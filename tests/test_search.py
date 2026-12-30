import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from urllib3.exceptions import ReadTimeoutError

import app as app_module
from backend.qobuz import QobuzDownloader
from backend import search as search_module
from backend.search import AmazonSearchClient
from backend.soundcloud import SoundCloudClient
from backend.tidal import TidalSearchClient
from helpers import TestCase, fake_response

QUERIES = ("tum hi ho", "तुम ही हो", "تاجدار حرم", "ishq jalakar karvaan", "残酷な天使のテーゼ", "Beyoncé")
GATEWAYS = ["https://gw1.test", "https://gw2.test"]
LABELS = (
    "qobuz_tracks", "qobuz_artists", "qobuz_albums", "youtube_tracks", "spotify_tracks",
    "amazon_tracks", "deezer_tracks", "soundcloud_tracks", "tidal_tracks",
    "itunes_tracks", "itunes_artists", "itunes_albums", "deezer_albums",
)
HEALTHY = {label: "healthy" for label in LABELS}
# The first request of each task.
FIRST_REQUEST = {label: label for label in LABELS}
FIRST_REQUEST.update({
    "spotify_tracks": "spotify_page", "amazon_tracks": "amazon_config",
    "soundcloud_tracks": "soundcloud_page", "tidal_tracks": "gw1",
})


def request_key(url):
    parts = urlsplit(url)
    host, path = parts.hostname, parts.path
    if host == "www.qobuz.com" and path.endswith("/search"):
        return f"qobuz_{path.split('/')[-2]}s"
    if host == "itunes.apple.com":
        entity = parse_qs(parts.query)["entity"][0]
        return {"song": "itunes_tracks", "musicArtist": "itunes_artists", "album": "itunes_albums"}[entity]
    if host == "api.deezer.com":
        if path.startswith("/search/"):
            return f"deezer_{path.split('/')[-1]}s"
        return "deezer_track" if path.startswith("/track/") else "other"
    if host in ("gw1.test", "gw2.test"):
        return host.split(".")[0]
    if host == "open.spotify.com":
        return "spotify_token" if path == "/api/token" else "spotify_page"
    return {
        "music.youtube.com": "youtube_tracks",
        "music.amazon.com": "amazon_config",
        "gql.music.amazon.com": "amazon_tracks",
        "clienttoken.spotify.com": "spotify_clienttoken",
        "api-partner.spotify.com": "spotify_tracks",
        "soundcloud.com": "soundcloud_page",
        "api-v2.soundcloud.com": "soundcloud_tracks",
    }.get(host, "other")


def amazon_answer(*nodes):
    return {"data": {"specificationSearch": {"result": [{"edges": [{"node": node} for node in nodes]}]}}}


def bodies(title):
    """Healthy answers of all services, each with one result named title."""
    if title is None:
        rows, youtube = [], []
    else:
        rows = [title]
        youtube = [{"musicResponsiveListItemRenderer": {
            "overlay": {"musicItemThumbnailOverlayRenderer": {"content": {"musicPlayButtonRenderer": {
                "playNavigationEndpoint": {"watchEndpoint": {"videoId": "abcdefghijk"}}}}}},
            "flexColumns": [{"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": title}]}}}],
        }}]
    initial = {"contents": {"tabbedSearchResultsRenderer": {"tabs": [{"tabRenderer": {"content": {
        "sectionListRenderer": {"contents": [{"musicShelfRenderer": {"contents": youtube}}]}}}}]}}}
    spotify_config = base64.b64encode(json.dumps({"clientVersion": "1"}).encode()).decode()
    tidal = {"data": {"items": [
        {"id": 1, "title": t, "artist": {"id": 2, "name": t}, "album": {"id": 3, "title": t, "cover": "aa-bb"}}
        for t in rows
    ]}}
    return {
        "qobuz_tracks": {"tracks": {"items": [{"id": 1, "title": t} for t in rows]}},
        "qobuz_artists": {"artists": {"items": [{"id": 1, "name": t} for t in rows]}},
        "qobuz_albums": {"albums": {"items": [{"id": 1, "title": t} for t in rows]}},
        "itunes_tracks": {"results": [{"trackId": 1, "trackName": t} for t in rows]},
        "itunes_artists": {"results": [{"artistId": 1, "artistName": t} for t in rows]},
        "itunes_albums": {"results": [{"collectionId": 1, "collectionName": t} for t in rows]},
        "deezer_tracks": {"data": [{"id": 1, "title": t} for t in rows], "total": len(rows)},
        "deezer_albums": {"data": [{"id": 1, "title": t} for t in rows], "total": len(rows)},
        "youtube_tracks": f"var ytInitialData = {json.dumps(initial, ensure_ascii=False)};",
        "spotify_page": f'<script id="appServerConfig" type="text/plain">{spotify_config}</script>',
        "spotify_token": {"accessToken": "a", "clientId": "c"},
        "spotify_clienttoken": {"granted_token": {"token": "t"}},
        "spotify_tracks": {"data": {"searchV2": {
            "tracksV2": {"items": [{"item": {"data": {"uri": "spotify:track:1", "name": t}}} for t in rows]},
            "albumsV2": {"items": [{"data": {"uri": "spotify:album:1", "name": t}} for t in rows]},
        }}},
        "amazon_config": {"deviceId": "d", "deviceType": "t"},
        "amazon_tracks": amazon_answer(*({"id": "B1", "title": t} for t in rows)),
        "soundcloud_page": 'window.__sc_hydration = [{"hydratable":"apiClient","data":{"id":"cid"}}];',
        "soundcloud_tracks": {"collection": [{"id": 1, "title": t} for t in rows]},
        "gw1": tidal,
        "gw2": tidal,
    }


class NoYoutubeDL:
    def __init__(self, *args, **kwargs):
        raise OSError("yt-dlp is off in tests")


class SearchTestCase(TestCase):
    title = "song"

    def setUp(self):
        self.requests = []
        self.bad_headers = []
        # key -> status code, exception, or response body; a list gives one entry for each call.
        self.answers = {}
        self.events = []
        self.start_object(requests.Session, "send",
                          lambda session, request, **kwargs: self.answer(session, request, **kwargs))
        self.start("backend.tidal.provider_overrides", return_value={"tidal_stream": GATEWAYS})
        self.start("backend.qobuz.provider_overrides", return_value={})
        self.start("yt_dlp.YoutubeDL", NoYoutubeDL)
        self.start_object(app_module.socketio, "emit", lambda name, data, **kw: self.events.append((name, data)))
        # The loops of the app run beside the tests. With the fake sleep they would never pause and fill the memory.
        self.start_object(app_module, "time", SimpleNamespace(**vars(time)))
        self.sleep = self.start("time.sleep")
        self.client = app_module.app.test_client()

    def answer(self, session, request, **kwargs):
        key = request_key(request.url)
        self.requests.append((key, request, kwargs))
        for name, value in request.headers.items():
            try:
                f"{name}: {value}".encode("latin-1") if isinstance(value, str) else value
            except UnicodeEncodeError:
                self.bad_headers.append((key, name))
                raise
        if key == "spotify_page":
            session.cookies.set("sp_t", "device")
        answer = self.answers.get(key)
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, BaseException):
            raise answer
        status = 200
        if isinstance(answer, int):
            status, answer = answer, "<html>no</html>"
        elif answer is None:
            answer = bodies(self.title).get(key)
            if answer is None:
                status, answer = 404, ""
        response = fake_response(answer, status, request.url)
        response.request = request
        return response

    def count(self, key):
        return sum(1 for k, _, _ in self.requests if k == key)

    def search(self, q="song", **params):
        response = self.client.get("/api/search", query_string={"q": q, **params})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def statuses(self, data):
        return {label: entry["status"] for label, entry in data["source_status"].items()}


class QueryTests(SearchTestCase):
    def sent_queries(self):
        found = {}
        for key, request, _ in self.requests:
            params = parse_qs(urlsplit(request.url).query)
            for name in ("query", "term", "q", "s"):
                if name in params:
                    found.setdefault(key, []).extend(params[name])
            if key == "spotify_tracks":
                found.setdefault(key, []).append(json.loads(request.body)["variables"]["searchTerm"])
            if key == "amazon_tracks":
                found[key] = [json.loads(request.body)["variables"]["text"]]
        return found

    def test_query_and_titles_pass_through_unchanged(self):
        for q in QUERIES:
            with self.subTest(q=q):
                self.requests.clear()
                self.title = f"{q} (live)"
                data = self.search(q)
                self.assertEqual(self.bad_headers, [])
                self.assertEqual(self.statuses(data), HEALTHY)

                sent = self.sent_queries()
                for key in (set(LABELS) | {"soundcloud_page", "gw1"}) - {"tidal_tracks"}:
                    self.assertTrue(sent.get(key), key)
                    self.assertEqual(set(sent[key]), {q}, key)

                for section in ("youtube_tracks", "spotify_tracks", "amazon_tracks", "deezer_tracks",
                                "soundcloud_tracks", "tidal_tracks", "deezer_albums"):
                    self.assertEqual([r["title"] for r in data[section]], [self.title], section)
                for section, field, sources in (
                    ("tracks", "title", {"qobuz", "itunes"}),
                    ("artists", "name", {"qobuz", "itunes"}),
                    ("albums", "title", {"qobuz", "itunes", "deezer", "spotify", "tidal"}),
                ):
                    found = {r["source"] for r in data[section] if r[field] == self.title}
                    self.assertLessEqual(sources, found, section)


class StatusTests(SearchTestCase):
    def test_each_status_value(self):
        for answer, status, attempts in (
            (429, "rate_limited", 3),
            (401, "blocked", 1),
            (403, "blocked", 1),
            (500, "degraded", 3),
            (503, "degraded", 3),
            (504, "degraded", 3),
            (requests.ConnectionError(ReadTimeoutError(None, None, "Read timed out.")), "degraded", 1),
            (requests.ConnectionError("refused"), "degraded", 3),
            (requests.ConnectTimeout("slow"), "degraded", 1),
            (requests.ReadTimeout("slow"), "degraded", 1),
            (404, "error", 1),
            ("<html>not json</html>", "error", 1),
        ):
            with self.subTest(answer=answer):
                self.requests.clear()
                self.answers = {"itunes_tracks": answer}
                data = self.search()
                self.assertEqual(self.statuses(data), {**HEALTHY, "itunes_tracks": status})
                self.assertEqual(self.count("itunes_tracks"), attempts)
                self.assertEqual(self.count("itunes_albums"), 1)
                self.assertTrue(data["deezer_tracks"])

    def test_each_failed_source_has_a_status_and_the_others_work(self):
        for label in LABELS:
            with self.subTest(label=label):
                self.requests.clear()
                self.answers = {FIRST_REQUEST[label]: 403}
                if label == "tidal_tracks":
                    self.answers["gw2"] = 403
                data = self.search()
                self.assertEqual(self.statuses(data), {**HEALTHY, label: "blocked"})
                self.assertEqual(self.count(FIRST_REQUEST[label]), 1)
                entry = data["source_status"][label]
                self.assertEqual(entry["error"], "HTTP 403")
                self.assertIsInstance(entry["latency_ms"], int)

    def test_each_task_is_retried_at_most_twice(self):
        self.answers = {key: 503 for key in (*FIRST_REQUEST.values(), "gw2")}
        self.search()
        for label, key in FIRST_REQUEST.items():
            self.assertEqual(self.count(key), 1 if label == "tidal_tracks" else 3, label)
        self.assertEqual(sorted({c.args[0] for c in self.sleep.call_args_list}), [0.5, 1.0])

    def test_retry_that_succeeds_is_healthy(self):
        self.answers = {"deezer_tracks": [502, None]}
        data = self.search()
        self.assertEqual(data["source_status"]["deezer_tracks"]["status"], "healthy")
        self.assertEqual(self.count("deezer_tracks"), 2)
        self.assertEqual(len(data["deezer_tracks"]), 1)

    def test_all_sources_failed(self):
        self.answers = {key: 403 for key in (*FIRST_REQUEST.values(), "gw2")}
        with self.assertLogs("search", "WARNING") as logs:
            data = self.search("secret words", sid="abc")
        self.assertEqual(self.statuses(data), {label: "blocked" for label in LABELS})
        for section in ("tracks", "artists", "albums"):
            self.assertEqual(data[section], [])
        self.assertEqual(len(logs.output), len(LABELS))
        for label in LABELS:
            line = next(l for l in logs.output if f"{label} failed" in l)
            self.assertIn("status=blocked latency_ms=", line)
        self.assertNotIn("secret", "".join(logs.output))
        done = [payload for name, payload in self.events if name == "search_done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["source_status"], data["source_status"])

    def test_query_without_results_runs_once_and_is_healthy(self):
        self.title = None
        data = self.search(sid="abc")
        self.assertEqual(self.statuses(data), HEALTHY)
        for label in LABELS:
            if label not in ("youtube_tracks", "spotify_tracks", "tidal_tracks"):
                self.assertEqual(self.count(label), 1, label)
        self.assertEqual(self.count("gw1"), 1)
        self.assertEqual(self.count("spotify_tracks"), 2)  # tracks, then albums
        self.assertEqual([name for name, _ in self.events].count("search_done"), 1)
        artists = [p for n, p in self.events if n == "search_partial" and p["section"] == "artists"]
        self.assertEqual(len(artists), 2)

    def test_null_objects_act_like_missing_ones(self):
        nulls = dict.fromkeys(("album", "performer", "image", "artist", "user"))
        spotify_track = {"uri": "spotify:track:1", "name": "n", "albumOfTrack": None,
                         "artists": None, "duration": None}
        spotify_album = {"uri": "spotify:album:1", "name": "n", "artists": None, "coverArt": None, "date": None}
        self.answers = {
            "qobuz_tracks": {"tracks": {"items": [{"id": 1, **nulls}]}},
            "qobuz_artists": {"artists": {"items": [{"id": 1, "image": None}]}},
            "qobuz_albums": {"albums": {"items": [{"id": 1, **nulls}]}},
            "deezer_tracks": {"data": [{"id": 1, **nulls}]},
            "deezer_albums": {"data": [{"id": 1, **nulls}]},
            "soundcloud_tracks": {"collection": [{"id": 1, **nulls}]},
            "spotify_tracks": {"data": {"searchV2": {
                "tracksV2": {"items": [
                    {"item": {"data": spotify_track}},
                    {"item": {"data": {**spotify_track, "albumOfTrack": {"coverArt": {"sources": [None]}}}}},
                ]},
                "albumsV2": {"items": [{"data": {**spotify_album, "coverArt": {"sources": [None]}}}]},
            }}},
            "gw1": {"data": {"items": [{"id": 1, "artist": None, "album": None, "cover": None, "image": None}]}},
        }
        data = self.search()
        self.assertEqual(self.statuses(data), HEALTHY)
        for section in ("youtube_tracks", "deezer_tracks", "deezer_albums", "soundcloud_tracks", "tidal_tracks"):
            self.assertEqual(len(data[section]), 1, section)
        self.assertEqual(len(data["spotify_tracks"]), 2)
        self.assertIn("qobuz", [r["source"] for r in data["artists"]])
        self.assertLessEqual({"qobuz", "spotify"}, {r["source"] for r in data["albums"]})
        tidal = data["tidal_tracks"][0]
        self.assertEqual((tidal["artist"], tidal["album"], tidal["cover_url"]), ("", "", ""))

    def test_null_containers_act_like_missing_ones(self):
        for search in (None, {"tracksV2": None, "albumsV2": None}, {"tracksV2": {"items": None}}):
            with self.subTest(search=search):
                self.answers = {
                    "qobuz_tracks": {"tracks": None}, "qobuz_artists": {"artists": None},
                    "qobuz_albums": {"albums": {"items": None}}, "spotify_tracks": {"data": {"searchV2": search}},
                }
                self.assertEqual(self.statuses(self.search()), HEALTHY)

    def test_error_text_does_not_hold_the_url(self):
        self.answers = {"itunes_tracks": requests.exceptions.InvalidURL("Failed to parse: https://x/?term=secret")}
        entry = self.search("secret")["source_status"]["itunes_tracks"]
        self.assertEqual((entry["status"], entry["error"]), ("error", "InvalidURL"))

    def test_amazon_search_http_error(self):
        self.answers = {"amazon_tracks": 500}
        self.assertEqual(self.search()["source_status"]["amazon_tracks"]["status"], "degraded")
        self.assertEqual(self.count("amazon_tracks"), 3)

    def test_amazon_track_fields(self):
        def artists(*names, role="PRIMARY"):
            return [{"role": role, "node": {"name": name}} for name in names]

        full = {
            "id": "B1", "title": "Song [Explicit]", "duration": 125, "previewUrl": "https://music.amazon.com/getSampleTrack/B1",
            "contributingArtists": {"edges": artists("Tyler, The Creator", "B", "C") + artists("D", role="FEATURED")},
            "album": {"title": "Album [Explicit]", "contributingArtists": {"edges": artists("Tyler, The Creator", "B")}},
            "images": [{"url": "https://img/large.jpg", "width": 2560}, {"url": "https://img/500.jpg", "width": 500}],
        }
        empty = {"id": "B2", "title": "Bare", "duration": None, "previewUrl": None, "contributingArtists": None,
                 "album": None, "images": None}
        # A node without fields is something else than a track. A part that failed is null.
        answer = amazon_answer(full, {}, None, empty)
        result = answer["data"]["specificationSearch"]["result"]
        result.append(None)
        for entries in (result[0]["edges"], full["contributingArtists"]["edges"], full["images"]):
            entries.append(None)
        self.answers = {"amazon_tracks": answer}
        first, second = self.search()["amazon_tracks"]
        names = ("id", "title", "artist", "album", "album_artist", "duration_ms", "cover_url", "preview_url", "url")
        self.assertEqual([first[n] for n in names], [
            "B1", "Song", "Tyler, The Creator, B & C feat. D", "Album [Explicit]", "Tyler, The Creator & B", 125000,
            "https://img/500.jpg", full["previewUrl"], "https://music.amazon.com/tracks/B1"])
        self.assertEqual([second[n] for n in names],
                         ["B2", "Bare", "", "", "", 0, "", "", "https://music.amazon.com/tracks/B2"])

    def test_amazon_request(self):
        self.search(external_limit=7)
        [request] = [request for key, request, _ in self.requests if key == "amazon_tracks"]
        # Without one of these headers Amazon answers with 401.
        self.assertEqual({name: request.headers[name] for name in (
            "x-api-key", "x-amzn-device-id", "x-amzn-device-type", "music-territory")},
            {"x-api-key": AmazonSearchClient.API_KEY, "x-amzn-device-id": "d", "x-amzn-device-type": "t",
             "music-territory": "US"})
        body = json.loads(request.body)
        self.assertEqual(body["variables"]["specifications"], [{"label": "songs", "types": ["track"], "limit": 7}])
        for field in ("id", "title", "duration", "previewUrl", "contributingArtists", "album", "images", "role", "width"):
            self.assertRegex(body["query"], rf"\b{field}\b")

    def test_amazon_error_is_not_an_empty_result(self):
        error = {"errors": [{"message": "Access denied"}]}
        cases = {  # answer: status and number of tracks
            "nothing found": (amazon_answer(), "healthy", 0),
            "error about one field": ({**amazon_answer({"id": "B1", "title": "a"}), **error}, "healthy", 1),
            "error": ({**error, "data": None}, "error", 0),
            "error and empty lists": ({**amazon_answer(), **error}, "error", 0),
            "error and empty tracks": ({**amazon_answer(None, {"id": "B1", "title": None}), **error}, "error", 0),
            "new format": ({"data": {"search": {}}}, "error", 0),
        }
        for name, (answer, status, count) in cases.items():
            with self.subTest(name):
                self.answers = {"amazon_tracks": answer}
                data = self.search()
                self.assertEqual((data["source_status"]["amazon_tracks"]["status"], len(data["amazon_tracks"])),
                                 (status, count))
        self.answers = {"amazon_config": {"deviceId": "d"}}
        self.assertEqual(self.search()["source_status"]["amazon_tracks"]["error"], "Amazon public config has no device ID")

    def test_youtube_null_objects_keep_every_row(self):
        def row(video_id, title, **extra):
            play = {"playNavigationEndpoint": {"watchEndpoint": {"videoId": video_id}}}
            column = {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": title}]}}}
            return {"musicResponsiveListItemRenderer": {
                "overlay": {"musicItemThumbnailOverlayRenderer": {"content": {"musicPlayButtonRenderer": play}}},
                "flexColumns": [column], **extra,
            }}

        null_column = {"musicResponsiveListItemFlexColumnRenderer": {"text": None}}
        second = row("bbbbbbbbbbb", "two")
        second["musicResponsiveListItemRenderer"]["flexColumns"].append(null_column)
        rows = [
            None, {"musicResponsiveListItemRenderer": None},
            {"musicResponsiveListItemRenderer": {"overlay": None}},
            row("aaaaaaaaaaa", "one", thumbnail=None), second,
            row("ccccccccccc", None, thumbnail={"musicThumbnailRenderer": {"thumbnail": {"thumbnails": [None]}}}),
        ]
        sections = [None, {"musicShelfRenderer": None}, {"musicShelfRenderer": {"contents": rows}}]
        initial = {"contents": {"tabbedSearchResultsRenderer": {"tabs": [{"tabRenderer": {"content": {
            "sectionListRenderer": {"contents": sections}}}}]}}}
        self.answers = {"youtube_tracks": f"var ytInitialData = {json.dumps(initial)};"}
        data = self.search()
        self.assertEqual(data["source_status"]["youtube_tracks"]["status"], "healthy")
        self.assertEqual([r["title"] for r in data["youtube_tracks"]], ["one", "two", ""])

    def test_failed_sources_still_send_partial_events(self):
        def sections():
            found = sorted(p["section"] for n, p in self.events if n == "search_partial")
            self.events.clear()
            return found

        self.title = None
        self.search(sid="abc")
        healthy = sections()
        self.answers = {key: 403 for key in (*FIRST_REQUEST.values(), "gw2")}
        self.search(sid="abc")
        self.assertIn("deezer_tracks", healthy)
        self.assertEqual(sections(), healthy)

    def test_soundcloud_set_is_empty_on_an_error(self):
        for answer in (500, requests.ConnectionError("refused")):
            with self.subTest(answer=answer):
                self.answers = {"soundcloud_page": answer}
                self.assertEqual(SoundCloudClient().resolve_set("https://soundcloud.com/a/sets/b"), [])

    def test_slow_failure_is_not_retried(self):
        response = fake_response(status=504)
        for error in (requests.HTTPError(response=response), requests.ConnectionError("reset")):
            for clock, attempts in (([0, 6], 1), ([0, 4, 6], 2), ([0, 1, 2], 3)):
                with self.subTest(error=type(error).__name__, clock=clock):
                    calls = []

                    def fail():
                        calls.append(1)
                        raise error

                    with patch("backend.search.time.monotonic", side_effect=clock):
                        self.assertRaises(type(error), search_module.call_with_retries, fail)
                    self.assertEqual(len(calls), attempts)

    def test_deezer_error_bodies(self):
        for body, text in (
            ({"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}, "Quota limit exceeded"),
            ({"data": [], "total": 68}, "no rows for 68 results"),
        ):
            with self.subTest(text=text):
                self.answers = {"deezer_tracks": body, "deezer_albums": body}
                data = self.search()
                for label in ("deezer_tracks", "deezer_albums"):
                    self.assertEqual(data["source_status"][label]["status"], "error")
                    self.assertIn(text, data["source_status"][label]["error"])

    def test_soundcloud_without_client_id(self):
        self.answers = {"soundcloud_page": "<html></html>"}
        entry = self.search()["source_status"]["soundcloud_tracks"]
        self.assertEqual(entry["status"], "error")
        self.assertIn("client id", entry["error"])

    def test_spotify_albums_failure_keeps_the_tracks(self):
        self.answers = {"spotify_tracks": [None, 500]}
        data = self.search()
        self.assertEqual(data["source_status"]["spotify_tracks"]["status"], "healthy")
        self.assertEqual(len(data["spotify_tracks"]), 1)
        self.assertNotIn("spotify", [a["source"] for a in data["albums"]])


class TidalTests(SearchTestCase):
    def gateway_calls(self):
        return [(k, r.method) for k, r, _ in self.requests if k.startswith("gw")]

    def test_next_gateway_after_a_failed_one(self):
        for answer in (404, 500, "<html></html>", {"detail": "no"}, requests.ReadTimeout("slow")):
            with self.subTest(answer=answer):
                self.requests.clear()
                self.answers = {"gw1": answer}
                data = self.search()
                self.assertEqual(data["source_status"]["tidal_tracks"]["status"], "healthy")
                self.assertEqual(self.gateway_calls(), [("gw1", "GET"), ("gw2", "GET")])
                self.assertEqual(len(data["tidal_tracks"]), 1)
                self.assertEqual([k["timeout"] for key, _, k in self.requests if key == "gw1"], [8])

    def test_status_comes_from_the_last_gateway(self):
        self.answers = {"gw1": 500, "gw2": 429}
        data = self.search()
        self.assertEqual(data["source_status"]["tidal_tracks"]["status"], "rate_limited")
        self.assertEqual(self.gateway_calls(), [("gw1", "GET"), ("gw2", "GET")])

    def test_timed_out_gateways_are_asked_once(self):
        self.answers = {key: requests.ReadTimeout("slow") for key in ("gw1", "gw2")}
        self.assertEqual(self.search()["source_status"]["tidal_tracks"]["error"], "timeout")
        self.assertEqual(self.gateway_calls(), [("gw1", "GET"), ("gw2", "GET")])

    def test_tracks_form_and_list_form(self):
        row = {"id": 1, "title": "t"}
        for answer in ({"tracks": [row]}, [[row]]):  # a list here holds one answer for each call
            with self.subTest(answer=answer):
                self.requests.clear()
                self.answers = {"gw1": answer}
                data = self.search()
                self.assertEqual(data["source_status"]["tidal_tracks"]["status"], "healthy")
                self.assertEqual([r["title"] for r in data["tidal_tracks"]], ["t"])
                self.assertEqual(self.gateway_calls(), [("gw1", "GET")])

    def test_null_text_values_are_empty(self):
        self.answers = {"gw1": {"data": [
            {"id": 1, "title": None, "artist": {"name": None}, "album": {"id": 2, "title": None}},
            {"id": 3, "title": None, "album": None, "albumName": None},
        ]}}
        data = self.search()
        for track in data["tidal_tracks"]:
            self.assertEqual((track["title"], track["artist"], track["album"]), ("", "", ""))
        albums = [(a["title"], a["artist"]) for a in data["albums"] if a["source"] == "tidal"]
        self.assertEqual(albums, [("", "")])

    def test_no_gateways_shows_an_error(self):
        with patch("backend.tidal.provider_overrides", return_value={}):
            entry = self.search()["source_status"]["tidal_tracks"]
        self.assertEqual((entry["status"], entry["error"]), ("error", "No Tidal endpoints available"))

    def test_album_fields_are_strings(self):
        data = self.search()
        cover = "https://resources.tidal.com/images/aa/bb/640x640.jpg"
        track = data["tidal_tracks"][0]
        self.assertEqual((track["album"], track["artist"], track["cover_url"]), ("song", "song", cover))
        self.assertIn(cover, [a["cover_url"] for a in data["albums"] if a["source"] == "tidal"])

    def test_total_time_limit(self):
        self.answers = {key: 500 for key in ("gw1", "gw2", "other")}
        with patch("backend.tidal.provider_overrides", return_value={"tidal_stream": [*GATEWAYS, "https://gw3.test"]}):
            client = TidalSearchClient()
        with patch("backend.tidal.time.monotonic", side_effect=[0, 0, 15, 25]):
            self.assertEqual(client.search_tracks("song"), [])
        self.assertEqual([k["timeout"] for _, _, k in self.requests], [8, 5])
        self.assertEqual(client.last_status, "degraded")


class IsrcTests(SearchTestCase):
    ISRC = "INS181300002"

    def test_deezer_is_asked_first(self):
        self.answers = {"deezer_track": {
            "id": 7, "title": "तुम ही हो", "isrc": self.ISRC, "duration": 2,
            "artist": {"name": "A"}, "album": {"title": "B"},
        }}
        data = self.search(self.ISRC.lower())
        self.assertEqual(data["source"], "deezer")
        track = data["tracks"][0]
        self.assertEqual((track["source"], track["title"], track["duration_ms"]), ("deezer", "तुम ही हो", 2000))
        self.assertEqual([r.url for _, r, _ in self.requests], [f"https://api.deezer.com/track/isrc:{self.ISRC}"])
        self.answers = {}
        self.assertEqual(set(track), set(self.search()["deezer_tracks"][0]))

    def test_qobuz_is_used_when_deezer_fails(self):
        self.answers = {"deezer_track": {"error": {"code": 800}}}
        with patch.object(QobuzDownloader, "search_by_isrc", return_value={"title": "t", "duration": 2}):
            data = self.search(self.ISRC)
        self.assertEqual((data["source"], data["tracks"][0]["duration_ms"]), ("qobuz", 2000))
        self.assertEqual(self.count("deezer_track"), 1)

    def test_text_search_when_both_fail(self):
        self.answers = {"other": 401, "qobuz_tracks": 401, "deezer_track": {"error": {"code": 800}}}
        data = self.search(self.ISRC)
        self.assertEqual(set(data["source_status"]), set(LABELS))
        self.assertEqual(self.count("itunes_tracks"), 1)


# No module here may load ssl or requests before app does, so an audit hook blocks the network.
IMPORT_SCRIPT = '''
import os
import sys
def block(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"):
        raise OSError("network blocked")
sys.addaudithook(block)
sys.path.insert(0, sys.argv[1])
import app
import urllib3.util.ssl_
urllib3.util.ssl_.create_urllib3_context()
print(os.environ.get("EVENTLET_NO_GREENDNS"), app._async_mode)
'''


class ImportOrderTests(unittest.TestCase):
    def test_ssl_context_works_after_app_import(self):
        if app_module._async_mode != "eventlet":
            self.skipTest("eventlet does not work with this Python version")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HOME": tmp, "SONGSFETCH_DATA_DIR": tmp, "SONGSFETCH_OUTPUT_DIR": tmp}
            env.pop("EVENTLET_NO_GREENDNS", None)
            child = subprocess.run(
                [sys.executable, "-B", "-c", IMPORT_SCRIPT, os.path.dirname(app_module.__file__)],
                capture_output=True, text=True, timeout=30, env=env, cwd=tmp,
            )
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        self.assertEqual(child.stdout.split()[-2:], ["yes", "eventlet"])


if __name__ == "__main__":
    unittest.main()
