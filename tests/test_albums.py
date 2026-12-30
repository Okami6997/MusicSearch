import json
import unittest
from unittest.mock import patch

import requests

from backend import tidal
from backend.amazon import AmazonDownloader
from backend.applemusic import AppleMusicDownloader
from backend.search import SpotifySearchClient
from backend.spotify import SpotifyDownloader
from backend.youtube import YouTubeDownloader
from helpers import TestCase, fake_response

ROW_KEYS = {"title", "artist", "album", "album_artist", "cover_url", "duration_ms", "track_number",
            "total_tracks", "disc_number", "year", "isrc", "url", "source"}


class PageTestCase(TestCase):
    def setUp(self):
        self.page, self.status, self.urls = "", 200, []

        def send(session, request, **kwargs):
            self.urls.append(request.url)
            self.assertEqual(kwargs["timeout"], 15)
            response = fake_response(self.page, self.status, request.url)
            # What requests assumes for text/html without a charset.
            response.encoding = "ISO-8859-1"
            return response

        self.start_object(requests.Session, "send", send)


def tidal_page(rows, ids=None):
    """rows: (id, index, title, artist, length)."""
    meta = {
        str(i): {"album": "A & B", "artist": artist, "title": title,
                 "artwork": [{"sizes": "80x80", "src": "small"}, {"sizes": "640x640", "src": "big"}]}
        for i, _, title, artist, _ in rows
    }
    if ids is not None:
        meta = {str(i): {} for i in ids}
    items = "".join(
        f'<list-item tabindex="1" product-id="{i}" product-type="track" >'
        f'<span slot="index">{index}</span>'
        f'<span slot="title">{title.replace("&", "&amp;").replace(chr(39), "&#39;")}</span>'
        f'<span slot="artist"></span><time slot="duration">{length}</time></list-item>'
        for i, index, title, _, length in rows
    )
    return (f"<script>window.tidalMediaSessionMetadata={json.dumps(meta, sort_keys=True)};</script>"
            f"<media-item-list>{items}</media-item-list>")


class TidalAlbumTests(PageTestCase):
    def test_rows_in_list_order_with_discs(self):
        self.page = tidal_page([
            (30, 1, "I'm &amp; you", "X, Y", "3:05"),
            (10, 2, "残酷な天使のテーゼ", "高橋洋子", "1:02:03"),
            (20, 1, "Second disc", "X", "0:59"),
        ])
        tracks = tidal.fetch_album_tracks("7")
        self.assertEqual(self.urls, ["https://embed.tidal.com/albums/7"])
        self.assertEqual(set(tracks[0]), ROW_KEYS)
        self.assertEqual([t["title"] for t in tracks],
                         ["I'm &amp; you", "残酷な天使のテーゼ", "Second disc"])
        self.assertEqual([t["artist"] for t in tracks], ["X, Y", "高橋洋子", "X"])
        self.assertEqual([(t["disc_number"], t["track_number"], t["total_tracks"]) for t in tracks],
                         [(1, 1, 3), (1, 2, 3), (2, 1, 3)])
        self.assertEqual([t["duration_ms"] for t in tracks], [185000, 3723000, 59000])
        self.assertEqual(
            {k: tracks[0][k] for k in ("album", "cover_url", "url", "source", "isrc", "year")},
            {"album": "A & B", "cover_url": "big", "url": "https://tidal.com/track/30",
             "source": "tidal", "isrc": "", "year": ""})

    def test_album_artist_for_tracks_with_guests(self):
        artists = ["Tyler, The Creator", "Tyler, The Creator, Kali Uchis", "Tyler, TheX, Y", "Other, Z"]
        self.page = ('<span class="media-artist" title="Artist: Tyler, The Creator">'
                     + tidal_page([(i, i, "t", a, "1:00") for i, a in enumerate(artists, 1)]))
        tracks = tidal.fetch_album_tracks("7")
        self.assertEqual([t["artist"] for t in tracks],
                         ["Tyler, The Creator", "Tyler, The Creator", "Tyler, TheX, Y", "Other, Z"])
        self.assertEqual({t["album_artist"] for t in tracks}, {"Tyler, The Creator"})
        self.page = ('<span class="media-artist" title="Artist: A &amp; B">'
                     + tidal_page([(1, 1, "t", "A & B, C", "1:00")]))
        self.assertEqual(tidal.fetch_album_tracks("7")[0]["artist"], "A & B")

    def test_longer_name_is_not_the_album_artist(self):
        self.page = ('<span class="media-artist" title="Artist: Sam">'
                     + tidal_page([(1, 1, "t", "Sam Smith", "1:00"), (2, 2, "u", "Sam, B", "1:00")]))
        self.assertEqual([t["artist"] for t in tidal.fetch_album_tracks("7")], ["Sam Smith", "Sam"])

    def test_video_is_skipped_but_counts_for_discs(self):
        video = 'product-id="{}" product-type="video"'
        page = tidal_page([(1, 1, "a", "X", "1:00"), (2, 1, "video", "X", "1:00"),
                           (3, 2, "b", "X", "1:00")])
        self.page = page.replace('product-id="2" product-type="track"', video.format(2))
        self.assertEqual([(t["title"], t["disc_number"], t["track_number"], t["total_tracks"])
                          for t in tidal.fetch_album_tracks("7")],
                         [("a", 1, 1, 2), ("b", 2, 2, 2)])

    def test_video_without_a_number_does_not_stop_the_album(self):
        page = tidal_page([(1, 1, "a", "X", "1:00"), (2, 9, "video", "X", "1:00"), (3, 2, "b", "X", "1:00")])
        self.page = page.replace('product-id="2" product-type="track"', 'product-id="2" product-type="video"') \
            .replace('<span slot="index">9</span>', "")
        self.assertEqual([t["title"] for t in tidal.fetch_album_tracks("7")], ["a", "b"])

    def test_discs_with_one_track_each(self):
        self.page = tidal_page([(1, 1, "a", "X", "1:00"), (2, 1, "b", "X", "1:00")])
        self.assertEqual([t["disc_number"] for t in tidal.fetch_album_tracks("7")], [1, 2])

    def test_unusable_pages(self):
        rows = [(1, 1, "One", "X", "1:00"), (2, 2, "Two", "X", "1:00")]
        pages = {
            "no data": "<html></html>",
            "bad data": "<script>window.tidalMediaSessionMetadata={oops</script>",
            "row without data": tidal_page(rows, ids=[1]),
            "data without row": tidal_page(rows, ids=[1, 2, 3]),
            "same id twice": tidal_page([rows[0], rows[0]]),
            "row without title": tidal_page(rows).replace('slot="title">Two', 'slot="name">Two'),
            "no rows": tidal_page(rows).replace("<list-item ", "<new-item "),
        }
        for name, page in pages.items():
            with self.subTest(name):
                self.page = page
                with self.assertRaisesRegex(ValueError, "Tidal album page"):
                    tidal.fetch_album_tracks("7")

    def test_unknown_id(self):
        self.status = 500
        with self.assertRaises(requests.HTTPError):
            tidal.fetch_album_tracks("7")
        with self.assertRaises(requests.HTTPError):
            tidal.fetch_track_metadata("7")

    def test_id_that_is_not_a_number(self):
        for fetch in (tidal.fetch_album_tracks, tidal.fetch_track_metadata):
            with self.subTest(fetch.__name__), self.assertRaises(ValueError):
                fetch("7/../x")
        self.assertEqual(self.urls, [])


class TidalTrackTests(PageTestCase):
    def test_metadata(self):
        data = {"@type": "MusicRecording", "name": 'Say "Hi" & ہیلو', "duration": "PT1H3M5S",
                "byArtist": [{"name": "X"}, {"name": "Y"}], "inAlbum": {"name": "A"},
                "image": "cover", "isrcCode": "GB1"}
        self.page = ('<script type="application/ld+json">{"@graph": []}</script>'
                     f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script>')
        self.assertEqual(tidal.fetch_track_metadata("5"), {
            "title": 'Say "Hi" & ہیلو', "artist": "X, Y", "album": "A",
            "cover_url": "cover", "duration_ms": 3785000, "isrc": "GB1"})
        self.assertEqual(self.urls, ["https://tidal.com/track/5"])

    def test_page_without_data(self):
        self.page = "<html></html>"
        with self.assertRaisesRegex(ValueError, "no track data"):
            tidal.fetch_track_metadata("5")


def amazon_row(asin, number, title, artist):
    return f'''<li class="trackItem albumTrackItem"
        data-asin="{asin}" aria-setsize="SIZE">
        <input class="trackAsin" type="hidden" readonly value="{asin}">
        <div class="trackIndex grey"><div class="indexNumber">
            {number}
        </div></div>
        <div class="trackListTitle truncate"><a href="x" aria-label="song">
            {title}
        </a></div>
        <div class="trackListArtist truncate"><a href="y">
            {artist}
        </a></div>
    </li>'''


def amazon_album(*rows, size=None):
    return ('<img src="https://img/c.jpg" alt="Cover Art">'
            '<a id="contentTitle" href="z" class="refLink">Tom &amp; Jerry&#x27;s</a>'
            '<input id="TYPE" type="hidden" , readonly value="album">'
            + "".join(rows).replace("SIZE", str(size or len(rows))))


class AmazonTests(PageTestCase):
    def setUp(self):
        super().setUp()
        # The constructor loads a proxy list, which is not part of these tests.
        self.start("backend.amazon.provider_overrides", return_value={})

    ROWS = (amazon_row("B000000002", 1, "Don&#39;t &quot;Stop&quot; &amp;amp;", "X &amp; Y"),
            amazon_row("B000000001", 2, "तुम ही हो", "अरिजीत"),
            amazon_row("B000000003", 1, "Disc two", "Z"))

    def test_album(self):
        self.page = amazon_album(*self.ROWS)
        tracks = AmazonDownloader().expand_album(
            "https://music.amazon.in/albums/B0ALBUM000?trackAsin=B000000001")
        self.assertEqual(self.urls, ["https://music.amazon.in/embed/B0ALBUM000"])
        self.assertEqual(set(tracks[0]), ROW_KEYS)
        self.assertEqual([t["title"] for t in tracks],
                         ['Don\'t "Stop" &amp;', "तुम ही हो", "Disc two"])
        self.assertEqual([t["artist"] for t in tracks], ["X & Y", "अरिजीत", "Z"])
        self.assertEqual([(t["disc_number"], t["track_number"], t["total_tracks"]) for t in tracks],
                         [(1, 1, 3), (1, 2, 3), (2, 1, 3)])
        self.assertEqual(
            {k: tracks[0][k] for k in ("album", "cover_url", "url", "source", "duration_ms")},
            {"album": "Tom & Jerry's", "cover_url": "https://img/c.jpg",
             "url": "https://music.amazon.com/tracks/B000000002", "source": "amazon",
             "duration_ms": 0})

    def test_album_artist_for_tracks_with_guests(self):
        guests = [s.join(("Sam &amp; Co", "Y")) for s in
                  (", ", " &amp; ", " and ", " feat. ", " feat ", " ft. ", " featuring ", " [feat")]
        others = ["Sam &amp; Company", "Sam &amp; Co Smith", "Y, Sam &amp; Co", "Z"]
        artists = ["Sam &amp; Co"] + guests + others
        rows = [amazon_row(f"B{i:09}", i, "t", a) for i, a in enumerate(artists, 1)]
        self.page = ('<div class="headerMetaData grey truncate"><a href="x">\n Sam &amp; Co\n </a></div>'
                     + amazon_album(*rows))
        tracks = AmazonDownloader().expand_album("B0ALBUM000")
        self.assertEqual([t["artist"] for t in tracks],
                         ["Sam & Co"] * 9 + ["Sam & Company", "Sam & Co Smith", "Y, Sam & Co", "Z"])
        self.assertEqual({t["album_artist"] for t in tracks}, {"Sam & Co"})

    def test_discs_with_one_track_each(self):
        self.page = amazon_album(self.ROWS[2], amazon_row("B000000004", 1, "b", "Z"))
        self.assertEqual([t["disc_number"] for t in AmazonDownloader().expand_album("B0ALBUM000")], [1, 2])

    def test_only_amazon_hosts_are_asked(self):
        self.page = amazon_album(*self.ROWS)
        hosts = ["music.amazon." + tld for tld in
                 "com in co.uk de fr it es ca co.jp com.au com.br com.mx".split()]
        cases = [(f"https://{host}/albums/B0ALBUM000", host) for host in hosts]
        # Everything else goes to the .com host.
        cases += [(url, "music.amazon.com") for url in (
            "https://music.amazon.xyz/albums/B0ALBUM000", "https://music.amazon.co/albums/B0ALBUM000",
            "https://music.amazon.com.evil/albums/B0ALBUM000",
            "https://music.amazon.evil.test/albums/B0ALBUM000", "B0ALBUM000")]
        for url, host in cases:
            with self.subTest(url):
                AmazonDownloader().expand_album(url)
                self.assertEqual(self.urls[-1], f"https://{host}/embed/B0ALBUM000")
        self.assertEqual(len(self.urls), len(cases))

    def test_page_of_another_type(self):
        self.page = amazon_album(*self.ROWS).replace('value="album"', 'value="playlist"')
        with self.assertRaisesRegex(ValueError, "Amazon"):
            AmazonDownloader().expand_album("B0ALBUM000")

    def test_cover_without_size_part(self):
        for src, cover in (("https://img/I/51FQ9R9IHkL._SY240_.jpg", "https://img/I/51FQ9R9IHkL.jpg"),
                           ("https://img/I/41h-NDU_hVL.jpg", "https://img/I/41h-NDU_hVL.jpg")):
            with self.subTest(src=src):
                self.page = amazon_album(*self.ROWS).replace("https://img/c.jpg", src)
                self.assertEqual(AmazonDownloader().expand_album("B0ALBUM000")[0]["cover_url"], cover)

    def test_unusable_album_pages(self):
        pages = {
            "no data": "<html></html>",
            "no rows": amazon_album(),
            "rows missing": amazon_album(*self.ROWS, size=4),
            "row without title": amazon_album(*self.ROWS).replace("trackListTitle", "name", 1),
            "row without asin": amazon_album(*self.ROWS).replace('class="trackAsin"', 'class="a"', 1),
            "changed row": amazon_album(*self.ROWS).replace('<li class="trackItem', '<li class="item', 1),
        }
        for name, page in pages.items():
            with self.subTest(name):
                self.page = page
                with self.assertRaisesRegex(ValueError, "Amazon"):
                    AmazonDownloader().expand_album("https://music.amazon.com/albums/B0ALBUM000")

    def test_track(self):
        self.page = ('<input id="TYPE" type="hidden" , readonly value="track">'
                     '<input id="ALBUM_TITLE" type="hidden" , readonly value="A &amp; B">'
                     '<img alt="Cover Art" src="https://img/c.jpg">'
                     '<div class="trackTitle white"><a href="x">\n 炎 &#x27;n\n </a></div>'
                     '<div class="trackArtist grey"><a href="y">X</a></div>')
        meta = AmazonDownloader().fetch_track_metadata("https://music.amazon.com/tracks/B000000001")
        self.assertEqual(meta, {
            "title": "炎 'n", "artist": "X", "album": "A & B", "cover_url": "https://img/c.jpg",
            "duration_ms": 0, "isrc": "", "year": ""})
        self.assertEqual(self.urls, ["https://music.amazon.com/embed/B000000001"])

    def test_unusable_track_pages(self):
        for name, page in (("no data", "<html></html>"), ("album page", amazon_album(*self.ROWS)),
                           ("no title", '<input id="TYPE" type="hidden" value="track">')):
            with self.subTest(name):
                self.page = page
                with self.assertRaisesRegex(ValueError, "Amazon"):
                    AmazonDownloader().fetch_track_metadata("B000000001")

    def test_unknown_asin(self):
        self.status = 404
        for call in (AmazonDownloader().expand_album, AmazonDownloader().fetch_track_metadata):
            with self.subTest(call.__name__), self.assertRaises(requests.HTTPError):
                call("B000000001")
        self.assertEqual(self.urls, ["https://music.amazon.com/embed/B000000001"] * 2)


class SpotifyPlaylistTests(TestCase):
    """The full playlist comes in parts. The embed page is the reserve and shows 100 songs at most."""

    def setUp(self):
        self.items = [self.item(f"t{i}") for i in range(5)]
        self.status, self.queries, self.embed, self.most = 200, [], 0, 2
        self.failures = 0
        self.start("backend.spotify.provider_overrides", return_value={})
        self.start("builtins.print")
        self.start_object(SpotifySearchClient, "_fetch_client_token")
        self.start_object(SpotifySearchClient, "PLAYLIST_PAGE", 2)
        self.start_object(requests.Session, "send", self.answer)

    def item(self, name, uri=None, **fields):
        return {"itemV2": {"data": {"name": name, "uri": uri or f"spotify:track:{name}", **fields}}}

    def answer(self, request, **kwargs):
        if "/embed/" in request.url:
            entity = {"trackList": [{"title": f"e{i}", "uri": f"spotify:track:e{i}"} for i in range(self.embed)]}
            page = json.dumps({"props": {"pageProps": {"state": {"data": {"entity": entity}}}}})
            return fake_response(f'<script id="__NEXT_DATA__" type="application/json">{page}</script>')
        query = json.loads(request.body)["variables"]
        self.queries.append((query["uri"], query["offset"]))
        if self.failures:
            self.failures -= 1
            return fake_response("", 503)
        items = self.items[query["offset"]:query["offset"] + min(query["limit"], self.most)]
        return fake_response({"data": {"playlistV2": {"content": {"items": items, "totalCount": 5}}}}, self.status)

    def expand(self):
        self.spotify = SpotifyDownloader()
        return self.spotify.expand_playlist("https://open.spotify.com/playlist/abc?si=x")

    def test_all_parts_in_order(self):
        self.assertEqual([t["title"] for t in self.expand()], ["t0", "t1", "t2", "t3", "t4"])
        self.assertEqual(self.queries, [("spotify:playlist:abc", offset) for offset in (0, 2, 4)])
        self.assertEqual(self.spotify.notice, "")

    def test_smaller_parts_than_asked_for_lose_no_song(self):
        self.most = 1
        self.assertEqual([t["title"] for t in self.expand()], ["t0", "t1", "t2", "t3", "t4"])

    def test_a_short_failure_is_tried_again(self):
        self.failures = 1
        self.assertEqual((len(self.expand()), self.spotify.notice), (5, ""))
        self.assertEqual([offset for _, offset in self.queries], [0, 0, 2, 4])

    def test_fields(self):
        def people(*names):
            return {"items": [{"profile": {"name": name}} for name in names]}

        self.items = [
            self.item("Song", artists=people("A", "B"), trackDuration={"totalMilliseconds": 61000}, trackNumber=7, discNumber=2,
                      albumOfTrack={"name": "Album", "artists": people("A"), "date": {"isoString": "1977-02-04T00:00:00Z"},
                                    "coverArt": {"sources": [{"height": 640, "url": "big"}, {"height": 64, "url": "small"}]}}),
            self.item("Bare", artists=None, trackDuration=None, albumOfTrack=None),
            self.item("Local", "spotify:local:SNSD::Local:205", artistName="SNSD", albumName="Gee",
                      localTrackDuration={"totalMilliseconds": 205000}),
            self.item("Episode", "spotify:episode:1"),
            None,
        ]
        song, bare, local = self.expand()
        self.assertEqual(song, {
            "title": "Song", "artist": "A, B", "album": "Album", "album_artist": "A", "cover_url": "big",
            "duration_ms": 61000, "track_number": 7, "total_tracks": 0, "disc_number": 2, "year": "1977", "isrc": "",
            "url": "https://open.spotify.com/track/Song", "source": "spotify"})
        self.assertEqual((bare["title"], bare["artist"], bare["album"], bare["cover_url"]), ("Bare", "", "", ""))
        self.assertEqual((local["title"], local["artist"], local["album"], local["duration_ms"], local["url"]),
                         ("Local", "SNSD", "Gee", 205000, ""))

    def test_a_missing_part_uses_the_embed_page_and_says_what_can_be_missing(self):
        cut = "Spotify gave only the first 100 songs. The playlist can be longer."
        for name, status, items, embed, notice in (
                ("refused", 412, self.items, 100, cut), ("part missing", 200, self.items[:4], 100, cut),
                ("short playlist", 412, self.items, 30, ""), ("no playlist", 200, [], 0, "")):
            with self.subTest(name):
                self.status, self.items, self.embed = status, items, embed
                self.assertEqual(len(self.expand()), embed)
                self.assertEqual(self.spotify.notice, notice)


class AlbumArtistTests(PageTestCase):
    """The pages with a fixture above are tested there."""

    def test_spotify(self):
        entity = {"title": "Alb", "artists": [{"name": "Daft Punk"}], "trackList": [
            {"title": "One", "subtitle": "Daft Punk, Pharrell Williams"}]}
        data = {"props": {"pageProps": {"state": {"data": {"entity": entity}}}}}
        self.page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        [track] = SpotifyDownloader().expand_album("abc")
        self.assertEqual((track["artist"], track["album_artist"]), ("Daft Punk, Pharrell Williams", "Daft Punk"))

    def test_apple(self):
        song = {"wrapperType": "track", "trackName": "t", "artistName": "A & B", "collectionId": 1}
        other = {**song, "collectionArtistName": "Various Artists"}
        collection = {"wrapperType": "collection", "collectionId": 1, "artistName": "A"}
        for rows, expected in (([collection, song, other], ["A", "A"]), ([other], ["Various Artists"]),
                               # A lookup of one track: its artist is not known to be the album artist.
                               ([song], [""])):
            apple = AppleMusicDownloader()
            with patch.object(apple.session, "get", return_value=fake_response({"results": rows})):
                self.assertEqual([t["album_artist"] for t in apple.expand_album("1")], expected)

    def test_apple_album_has_one_year(self):
        songs = [{"wrapperType": "track", "releaseDate": f"{year}-01-01"} for year in (1999, 2003)]
        collection = {"wrapperType": "collection", "releaseDate": "2005-01-01"}
        apple = AppleMusicDownloader()
        for rows, expected in (([collection, *songs], ["2005", "2005"]), (songs, ["1999", "1999"])):
            with patch.object(apple.session, "get", return_value=fake_response({"results": rows})):
                self.assertEqual([t["year"] for t in apple.expand_album("1")], expected)
        # A playlist has no album year.
        self.assertEqual([t["year"] for t in apple._normalize_tracks(songs, {})], ["1999", "2003"])

    def test_youtube(self):
        for title, artists, expected in (("Album - A", ("B - Topic", "B", "C"), "B"),
                                         ("Album - A", ("B", "C"), "Various Artists"),
                                         ("My mix", ("B", "B"), "")):
            with self.subTest(title, artists=artists), patch("yt_dlp.YoutubeDL") as ytdl:
                extract = ytdl.return_value.__enter__.return_value.extract_info
                extract.return_value = {"title": title, "entries": [{"id": "x", "uploader": a} for a in artists]}
                tracks = YouTubeDownloader().expand_album("PLx")
                self.assertEqual({t["album_artist"] for t in tracks}, {expected})
                self.assertEqual([t["artist"] for t in tracks], [a.removesuffix(" - Topic") for a in artists])


class YouTubeTests(unittest.TestCase):
    def test_only_the_id_of_a_link_is_used(self):
        with patch("yt_dlp.YoutubeDL") as ytdl:
            extract = ytdl.return_value.__enter__.return_value.extract_info
            extract.return_value = {"title": "Album - A", "entries": [{"id": "x", "title": "t"}]}
            for link, path in (("https://www.youtube.com/playlist?si=1&list=PL-a", "playlist?list=PL-a"),
                               ("https://music.youtube.com/browse/MPREb_a?si=1", "browse/MPREb_a"),
                               ("https://x.test/?u=youtube.com/playlist&list=OLAK5", "playlist?list=OLAK5")):
                with self.subTest(link):
                    self.assertEqual(YouTubeDownloader().expand_album(link)[0]["album"], "A")
                    self.assertEqual(extract.call_args.args[0], f"https://music.youtube.com/{path}")
            # yt-dlp must follow a /browse/ link to its playlist.
            self.assertEqual(ytdl.call_args.args[0]["extract_flat"], "in_playlist")
            with self.assertRaises(ValueError):
                YouTubeDownloader().expand_album("https://x.test/")


if __name__ == "__main__":
    unittest.main()
