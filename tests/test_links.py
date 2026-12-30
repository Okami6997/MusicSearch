import threading
import unittest
from unittest.mock import MagicMock, patch

import requests

from backend import songlink, tidal
from backend.downloader import DownloadManager, DownloadTask
from backend.songlink import SongLinkClient, is_music_url, parse_music_url
from backend.spotify import SpotifyDownloader
from backend.youtube import VIDEO_ID
from helpers import TestCase, fake_response, run_in_threads, write_work_file

SPOTIFY = "https://open.spotify.com/track/69kOkLUCkxIZYexIgSG8rq"
DEEZER = "https://www.deezer.com/track/67238735"
AMAZON = "https://music.amazon.com/tracks/B00BXHVT6E"


def row(title, artist="Daft Punk, Pharrell Williams", seconds=369, album="Random Access Memories",
        url="https://example.test/1", isrc=""):
    return {"title": title, "artist": artist, "album": album, "duration_ms": seconds * 1000,
            "url": url, "isrc": isrc}


LUCKY = row("Get Lucky (feat. Pharrell Williams and Nile Rodgers)", url="")


APPLE = "https://audio-ssl.itunes.apple.com/a.m4a"
SPOT = "https://p.scdn.co/mp3-preview/abc"


class PreviewTests(TestCase):
    def setUp(self):
        self.start("builtins.print")
        self.block_network()
        self.client = SongLinkClient()
        self.apple = self.start_object(self.client.apple, "search_track", return_value=[])
        self.search = self.start_object(SongLinkClient, "_search_spotify", return_value=[])
        self.page = self.start_object(self.client.spotify, "fetch_track_metadata",
                                      return_value={"title": "Get Lucky", "preview_url": SPOT})
        self.track = {"title": "Get Lucky", "artist": "Daft Punk", "duration_ms": 369000}

    def itunes(self, title="Get Lucky", ms=369000):
        return [{"trackName": title, "artistName": "Daft Punk", "trackTimeMillis": ms,
                 "trackViewUrl": "https://music.apple.com/x", "previewUrl": APPLE}]

    def test_a_spotify_result_needs_no_search(self):
        self.assertEqual(self.client.find_preview({**self.track, "url": SPOTIFY}), SPOT)
        self.page.assert_called_once_with("spotify:track:69kOkLUCkxIZYexIgSG8rq")
        self.apple.assert_not_called()
        self.search.assert_not_called()

    def test_apple_first_and_found_is_cached(self):
        self.apple.return_value = self.itunes()
        for _ in range(2):
            self.assertEqual(self.client.find_preview(self.track), APPLE)
        self.assertEqual(self.apple.call_count, 1)
        self.search.assert_not_called()

    def test_spotify_when_apple_has_none(self):
        self.search.return_value = [row("Get Lucky", "Daft Punk", url=SPOTIFY)]
        self.assertEqual(self.client.find_preview(self.track), SPOT)
        self.assertEqual(self.apple.call_count, 1)

    def test_another_recording_gives_nothing_and_that_is_cached(self):
        self.apple.return_value = self.itunes("Get Lucky (Live)") + self.itunes(ms=250000)
        self.search.return_value = [row("Get Lucky - Remix", "Daft Punk", url=SPOTIFY)]
        for _ in range(2):
            self.assertEqual(self.client.find_preview(self.track), "")
        self.assertEqual((self.apple.call_count, self.search.call_count), (1, 1))
        self.page.assert_not_called()

    def test_readings_of_video_titles(self):
        for title, artist, expected in (
            ("Daft Punk - Get Lucky (Official Audio) ft. Pharrell Williams, Nile Rodgers", "Daft Punk",
             "Get Lucky (feat. Pharrell Williams, Nile Rodgers)"),
            ("FISHER - Losing It (Official Audio)", "FISHER", "Losing It"),
            ("Arijit Singh - Tum Hi Ho (Full Song) | Official Video", "Arijit Singh", "Tum Hi Ho"),
            ("Nirvana \u2013 Come As You Are (Official Live Video)", "Nirvana", "Come As You Are (live)"),
            ("Song - Remastered 2011", "Channel", "Song - Remastered 2011"),
            ("Artist - Title (Remix) [HD]", "Artist", "Title (Remix)"),
            ("Tum Hi Ho (Lyrics) | Sad Reprise", "Channel", "Tum Hi Ho (Lyrics) | Sad Reprise"),
            ("Get Lucky", "Channel", "Get Lucky"),
            ("Nirvana (Unplugged) - Come As You Are", "Channel", "Nirvana (Unplugged) - Come As You Are"),
        ):
            with self.subTest(title):
                reading = songlink._video_reading({"title": title, "artist": "Channel"})
                self.assertEqual((reading["artist"], reading["title"]),
                                 (artist if artist != "Channel" else "Channel", expected))

    def test_a_video_title_is_searched_once_and_live_never_gets_the_studio_preview(self):
        video = {"title": "Daft Punk - Get Lucky (Official Video)", "artist": "DaftPunkVEVO",
                 "duration_ms": 369000}
        self.apple.return_value = self.itunes()
        self.assertEqual(self.client.find_preview(video), APPLE)
        self.apple.assert_called_once_with("Get Lucky Daft Punk", limit=25)
        featured = {**video, "title": "Daft Punk - Get Lucky (Official Audio) ft. Pharrell Williams, Nile Rodgers"}
        self.apple.return_value = self.itunes("Get Lucky (feat. Pharrell Williams & Nile Rodgers)")
        self.assertEqual(self.client.find_preview(featured), APPLE)
        self.apple.return_value = self.itunes()
        live = {**video, "title": "Daft Punk - Get Lucky (Official Live Video)"}
        self.assertEqual(self.client.find_preview(live), "")

    def test_a_part_after_a_bar_must_be_explained_by_the_found_row(self):
        for title, found, artist, album, match in (
            ("Doja Cat - Juicy | A COLORS SHOW", "Juicy", "Doja Cat", "Hot Pink", False),
            ("Billie Eilish - idontwannabeyouanymore | A COLORS SHOW", "idontwannabeyouanymore", "Billie Eilish", "", False),
            ("Billie Eilish - ocean eyes | Vevo DSCVR", "ocean eyes", "Billie Eilish", "", False),
            ("Adele - Hello | Piano", "Hello", "Adele", "25", False),
            ("Dua Lipa - Levitating | Flute", "Levitating", "Dua Lipa", "", False),
            ("Dua Lipa - Levitating | Acapella", "Levitating", "Dua Lipa", "", False),
            ("The Weeknd - Blinding Lights | Nightcore", "Blinding Lights", "The Weeknd", "", False),
            ("The Weeknd - Blinding Lights | 8D Audio", "Blinding Lights", "The Weeknd", "", False),
            ("Avicii - Levels | Extended Mix", "Levels", "Avicii", "", False),
            ("Arijit Singh - Kesariya | Dance Mix", "Kesariya", "Arijit Singh", "", False),
            ("Arijit Singh - Tum Hi Ho | लाइव", "Tum Hi Ho", "Arijit Singh", "", False),
            ("LiSA - 紅蓮華 | 歌ってみた", "紅蓮華", "LiSA", "", False),
            ("Black Sabbath | Paranoid", "Black Sabbath", "Black Sabbath", "Black Sabbath", False),
            ("Arijit Singh - Tum Hi Ho (Full Song) | Aashiqui 2", "Tum Hi Ho", "Arijit Singh",
             "Aashiqui 2 (Original Motion Picture Soundtrack)", True),
            ("Arijit Singh - Tum Hi Ho | Arijit Singh | HD", "Tum Hi Ho", "Arijit Singh", "", True),
            ("Queen - We Will Rock You", "We Will Rock You", "Queen", "Live at Wembley", False),
        ):
            with self.subTest(title):
                self.apple.return_value = [{
                    "trackName": found, "artistName": artist, "collectionName": album,
                    "trackTimeMillis": 200000, "trackViewUrl": "u", "previewUrl": APPLE}]
                video = {"title": title, "artist": "Channel", "duration_ms": 200000}
                self.assertEqual(self.client.find_preview(video), APPLE if match else "")

    def test_a_live_or_remix_album_is_not_the_album_of_the_plain_recording(self):
        for album, found, match in (
            ("News of the World", "Live at Wembley", False),
            ("Nevermind", "In Concert", False),
            ("Levels (Remixes)", "Levels", False),
            ("Live at Wembley", "Live at Wembley", True),
            ("25", "25 (Deluxe)", True),
        ):
            with self.subTest(album=album, found=found):
                self.apple.return_value = [{**self.itunes()[0], "collectionName": found}]
                self.assertEqual(self.client.find_preview({**self.track, "album": album}), APPLE if match else "")

    def test_a_preview_never_pauses_the_spotify_search_of_downloads(self):
        self.client.find_preview(self.track)
        self.assertIs(self.search.call_args.kwargs["pause"], False)

    def test_the_cache_key_has_the_length_and_the_cache_has_a_limit(self):
        self.start("backend.songlink.PREVIEW_CACHE_SIZE", 2)
        for ms in (1000, 2000, 2000, 3000, 1000):
            self.client.find_preview({**self.track, "duration_ms": ms})
        # 2000 was cached, and 1000 was removed as the oldest.
        self.assertEqual(self.apple.call_count, 4)

    def test_a_miss_and_a_failure_are_kept_for_a_shorter_time_than_a_hit(self):
        clock = self.start("backend.songlink.time.monotonic", return_value=0)
        for rows, seconds in ((self.itunes(), 3600), ([], 600), (requests.ConnectionError("x"), 20)):
            with self.subTest(seconds):
                self.client = SongLinkClient()
                apple = self.start_object(self.client.apple, "search_track", side_effect=[rows, rows])
                for now, calls in ((0, 1), (seconds - 1, 1), (seconds, 2)):
                    clock.return_value = now
                    try:
                        self.client.find_preview(self.track)
                    except requests.RequestException:
                        self.assertEqual(seconds, 20)
                    self.assertEqual(apple.call_count, calls)

    def test_links_do_not_use_the_reading_of_a_video_title(self):
        video = {"title": "Daft Punk - Get Lucky (Official Video)", "artist": "DaftPunkVEVO",
                 "duration_ms": 369000}
        self.apple.return_value = self.itunes()
        self.assertEqual(self.client._searches("youtube", video, apple=True)["apple"](), {})

    def test_only_a_whole_spotify_track_address_is_read(self):
        for url in ("https://open.spotify.com/on.soundcloud.com/x", "http://open.spotify.com/track/" + "a" * 22,
                    "https://open.spotify.com/track/" + "a" * 22 + "/on.soundcloud.com/x",
                    "https://evil.test/?u=" + SPOTIFY):
            with self.subTest(url):
                self.assertEqual(songlink._spotify_track_id(url), "")
        self.assertTrue(songlink._spotify_track_id(SPOTIFY + "?si=a-b_c"))

    def test_a_failure_is_kept_for_a_short_time(self):
        self.apple.side_effect = requests.ConnectionError("offline")
        for _ in range(2):
            with self.assertRaises(requests.RequestException):
                self.client.find_preview(self.track)
        self.assertEqual(self.apple.call_count, 1)


class RuleTests(unittest.TestCase):
    def same(self, a, b):
        return songlink._same_track(a, {**b, "url": "u"})

    def test_credits_in_the_title_do_not_count(self):
        self.assertTrue(self.same(LUCKY, row("Get Lucky", seconds=367)))
        self.assertTrue(self.same(LUCKY, row("Get Lucky [with Nile Rodgers]")))

    def test_radio_edit_and_karaoke_are_other_songs(self):
        self.assertFalse(self.same(LUCKY, row("Get Lucky (Radio Edit)", seconds=247)))
        self.assertFalse(self.same(LUCKY, row("Get Lucky", seconds=247)))
        self.assertFalse(self.same(LUCKY, row("Get Lucky (Karaoke Version)", artist="Daft Punk")))

    def test_length_limit_is_three_seconds(self):
        self.assertTrue(self.same(LUCKY, row("Get Lucky", seconds=372)))
        self.assertFalse(self.same(LUCKY, row("Get Lucky", seconds=373)))

    def test_film_name_and_lofi(self):
        track = row('Kesariya (From "Brahmastra")', artist="Pritam, Arijit Singh", seconds=268)
        self.assertTrue(self.same(track, row("Kesariya", artist="Arijit Singh", seconds=268)))
        self.assertFalse(self.same(track, row("Kesariya - Lofi Flip", artist="Arijit Singh", seconds=268)))
        self.assertFalse(self.same(track, row("Kesariya (Lo-Fi)", artist="Arijit Singh", seconds=268)))

    def test_other_scripts_keep_their_vowel_signs(self):
        for title in ("तुम ही हो", "تم ہی ہو", "がらくた"):
            self.assertTrue(self.same(row(title, "अरिजीत सिंह"), row(title, "अरिजीत सिंह")), title)
        self.assertNotEqual(songlink._normalize("तुम ही हो"), songlink._normalize("तम ह ह"))
        self.assertNotEqual(songlink._normalize("がらくた"), songlink._normalize("からくた"))

    def test_accents_case_and_punctuation_do_not_count(self):
        self.assertTrue(self.same(row("Déjà Vu!", "Beyoncé"), row("deja vu", "BEYONCE")))
        self.assertTrue(self.same(row("Don’t Stop", "M.I.A."), row("Dont Stop", "MIA")))

    def test_live_with_the_same_length(self):
        self.assertFalse(self.same(LUCKY, row("Get Lucky (Live)")))
        self.assertFalse(self.same(row("Song (feat. X - Remix)"), row("Song")))

    def test_remastered_may_differ(self):
        for title in ("Get Lucky - Remastered 2011", "Get Lucky (2011 Remaster)", "Get Lucky [Remastered]"):
            self.assertTrue(self.same(LUCKY, row(title)), title)
        self.assertTrue(self.same(LUCKY, row("Get Lucky (Remastered Version)")))
        self.assertTrue(self.same(row("Song - 2011 Remaster"), row("Song - Remastered Version")))

    def test_a_named_guest_must_be_on_the_other_side(self):
        solo = row("Levitating", "Dua Lipa", 203)
        guest = row("Levitating (feat. DaBaby)", "Dua Lipa", 203)
        for a, b in ((solo, guest), (guest, solo), (guest, row("Levitating [with Elton John]", "Dua Lipa", 203))):
            self.assertFalse(self.same(a, b), (a["title"], b["title"]))
        both = row("Levitating", "Dua Lipa, DaBaby", 203)
        for a, b in ((guest, both), (both, guest), (guest, guest),
                     (guest, row("Levitating (ft DaBaby)", "Dua Lipa", 203))):
            self.assertTrue(self.same(a, b), (a["title"], b["title"]))
        self.assertTrue(self.same(LUCKY | {"artist": "Daft Punk"},
                                  row("Get Lucky", "Daft Punk, Pharrell Williams & Nile Rodgers")))
        self.assertTrue(self.same(row('Kesariya (From "Brahmastra")', "Pritam"), row("Kesariya", "Pritam")))

    def test_equal_title_by_another_artist(self):
        self.assertFalse(self.same(LUCKY, row("Get Lucky", artist="Halsey")))

    def test_no_length_needs_an_equal_isrc(self):
        track = {**LUCKY, "duration_ms": 0}
        self.assertFalse(self.same(track, row("Get Lucky")))
        self.assertFalse(self.same(LUCKY, {**row("Get Lucky"), "duration_ms": 0}))
        self.assertTrue(self.same({**track, "isrc": "USQX91300108"}, row("x", isrc="usqx91300108")))

    def test_same_album_is_preferred_then_the_first(self):
        rows = [row("Get Lucky", album="Hits", url="a"), row("Get Lucky", url="b")]
        self.assertEqual(songlink._best_match(LUCKY, rows)["url"], "b")
        self.assertEqual(songlink._best_match({**LUCKY, "album": ""}, rows)["url"], "a")
        self.assertEqual(songlink._best_match(LUCKY, [row("Get Lucky", artist="Halsey")]), {})


FILM = 'Saami Saami [From "Pushpa - The Rise (Part - 01)"]'
SRIVALLI = 'Srivalli (From "Pushpa the Rise Part - 01")'
RISE = "Pushpa - The Rise"


def film(title, artist, ms, album="", url="u"):
    return {"title": title, "artist": artist, "album": album, "duration_ms": ms, "url": url, "isrc": ""}


class LanguageVersionTests(unittest.TestCase):
    """Rows as Apple Music and Spotify give them: the composer is on each language version."""

    def same(self, a, b):
        self.assertEqual(songlink._same_track(a, b), songlink._same_track(b, a))
        return songlink._same_track(a, b)

    def test_one_common_composer_is_not_enough(self):
        telugu = film("Saami Saami", "Devi Sri Prasad, Mounika Yadav", 223757, RISE)
        for singer in ("Rajalakshmi Senthilganesh", "Ananya Bhat", "Sithara Krishnakumar"):
            apple = film(FILM, f"{singer} & Devi Sri Prasad", 224016, f"{FILM} - Single")
            self.assertFalse(self.same(apple, telugu), singer)
        self.assertTrue(self.same(film(FILM, "Mounika Yadav & Devi Sri Prasad", 223961), telugu))
        hindi = film(SRIVALLI, "Javed Ali & Devi Sri Prasad", 224072)
        self.assertTrue(self.same(hindi, film("Srivalli", "Javed Ali, Devi Sri Prasad", 224000, RISE)))
        self.assertEqual(songlink._best_match(
            hindi, [film("Srivalli", "Devi Sri Prasad, Sid Sriram", 221081, RISE)]), {})

    def test_names_with_other_spellings(self):
        apple = film('Naatu Naatu (From "RRR")', "Rahul Sipligunj, Kaala Bhairava & M.M. Keeravani", 214400)
        self.assertTrue(self.same(apple, film(
            "Naatu Naatu", "Rahul Sipligunj, Kala Bhairava, M. M. Keeravaani, Chandrabose", 214000, "RRR")))
        names = "Pritam, Arijit Singh & Amitabh Bhattacharya"
        self.assertTrue(self.same(film("Kesariya", names, 268000),
                                  film("Kesariya", names.replace(" &", ","), 268000)))
        self.assertFalse(self.same(film("Song", "Javed Ali", 200000), film("Song", "Javed Akhtar", 200000)))
        self.assertTrue(self.same(film("Song", "K. K.", 200000), film("Song", "KK", 200000)))
        self.assertTrue(self.same(film("Song (feat. Kaala Bhairava)", "A", 200000),
                                  film("Song", "A, Kala Bhairava", 200000)))

    def test_similar_names_are_other_artists(self):
        for a, b in (("Hariharan", "Haricharan"), ("Anu Malik", "Abu Malik"), ("Mano", "Manoj"),
                     ("Julia", "Julian"), ("Javed Ali", "Javed Akhtar"), ("Blink 1", "Blink 11")):
            self.assertFalse(self.same(film("Song", a, 200000), film("Song", b, 200000)), (a, b))
        self.assertTrue(self.same(film("Song", "M.M. Keeravani", 200000),
                                  film("Song", "M. M. Keeravaani", 200000)))

    def test_one_common_artist_needs_more_proof(self):
        composer = film("Srivalli", "Devi Sri Prasad", 221000, "Hits")
        singer = film("Srivalli", "Sid Sriram, Devi Sri Prasad", 221000, RISE)
        self.assertFalse(self.same(composer, singer))
        self.assertTrue(self.same({**composer, "album": "Pushpa: The Rise"}, {**singer, "album": "Pushpa The Rise"}))
        self.assertFalse(self.same({**composer, "album": ""}, {**singer, "album": ""}))
        self.assertTrue(self.same({**composer, "title": "Srivalli (feat. Sid Sriram)"}, singer))
        self.assertFalse(self.same({**composer, "title": "Srivalli (feat. Sid Sriram)"},
                                   {**singer, "artist": "Sid Sriram, Devi Sri Prasad, Javed Ali"}))
        self.assertTrue(self.same(film("Song", "A, B", 200000), film("Song", "A, B, C", 200000, "Other")))

    def test_language_in_a_film_name(self):
        tamil, telugu = (film(f'Song (From "Pushpa ({language})")', "A", 200000)
                         for language in ("Tamil", "Telugu"))
        self.assertFalse(self.same(tamil, telugu))
        self.assertFalse(self.same({**tamil, "title": "Song", "album": 'X (From "Pushpa (Tamil)")'},
                                   {**telugu, "title": "Song", "album": "X"}))

    def test_a_language_word_of_the_title_in_an_album(self):
        single = film("Russian Roulette", "Rihanna", 227000, "Russian Roulette - Single")
        self.assertTrue(self.same(single, film("Russian Roulette", "Rihanna", 227000, "Rated R")))
        self.assertFalse(self.same(single, film("Russian Roulette", "Rihanna", 227000, "Rated R (Hindi)")))

    def test_two_singers_for_the_source_give_no_match(self):
        source = film("Srivalli", "Devi Sri Prasad", 223000, "Pushpa Hits")
        source["title"] = "Srivalli (feat. Javed Ali, Sid Sriram)"
        rows = [film(SRIVALLI, "Javed Ali & Devi Sri Prasad", 224072, "Hindi film songs", url="hindi"),
                film(SRIVALLI, "Sid Sriram & Devi Sri Prasad", 221081, "Telugu film songs", url="telugu")]
        source["album"] = ""
        self.assertEqual(songlink._best_match(source, rows), {})
        self.assertEqual(songlink._best_match(source, rows[:1])["url"], "hindi")
        other = film(source["title"], "Devi Sri Prasad", 223000, RISE)
        rows = [film("Srivalli", "Devi Sri Prasad, Javed Ali", 224000, "Other", url="a"),
                film("Srivalli", "Devi Sri Prasad, Sid Sriram", 221000, RISE, url="b")]
        self.assertEqual(songlink._best_match(other, rows)["url"], "b")
        rows[0]["album"] = RISE
        self.assertEqual(songlink._best_match(other, rows), {})

    def test_language_of_the_title_and_of_the_album(self):
        tamil = film("Saami Saami", "Devi Sri Prasad", 223767, "Pushpa - The Rise (Tamil)")
        telugu = film("Saami Saami", "Devi Sri Prasad, Mounika Yadav", 223757, RISE)
        self.assertFalse(self.same(tamil, telugu))
        self.assertTrue(self.same({**tamil, "album": "", "artist": telugu["artist"]}, telugu))
        push = 'Pushpa Pushpa (From "Pushpa 2 The Rule") '
        self.assertFalse(self.same(film(push + "[HINDI]", "Nakash Aziz", 256040),
                                   film(push + "[TELUGU]", "Nakash Aziz", 256032)))
        for word in ("Tamil", "Live"):
            self.assertFalse(self.same(film(f"Song (feat. X, {word})", "A, X", 200000),
                                       film("Song (feat. X)", "A, X", 200000)), word)


class NormalisationTests(unittest.TestCase):
    def same(self, a, b, artist="A", other="A"):
        return songlink._same_track(row(a, artist, url="u"), row(b, other, url="u"))

    def test_equal_forms(self):
        for a, b in (("Rock & Roll", "Rock and Roll"), ("Rock + Roll", "Rock & Roll"),
                     ("Song, Pt. 2", "Song, Part 2"), ("Song Pt.2", "Song Pt. 2"),
                     ("Song", 'Song - From "Film"'), ("Song", "Song - feat. A")):
            self.assertTrue(self.same(a, b), (a, b))
        self.assertTrue(self.same("S", "S", "The Beatles", "Beatles"))
        self.assertTrue(self.same("S", "S", "Florence + The Machine", "Florence and the Machine"))
        self.assertFalse(self.same("Song", "Song - feat. B"))
        self.assertTrue(self.same("Song - feat. B", "Song", "A", "A, B"))
        self.assertTrue(self.same("Song - feat. B - Demo", "Song - Demo", "A", "A, B"))
        self.assertFalse(self.same("Song - feat. B - Demo", "Song", "A", "A, B"))

    def test_forms_that_differ(self):
        for a, b in (("Мой", "Мои"), ("Song", "Song (From The Basement)"), ("1.5", "15"), ("Song+", "Song")):
            self.assertFalse(self.same(a, b), (a, b))


class ClientTestCase(TestCase):
    KNOWN = {"title": "Get Lucky", "artist": "Daft Punk", "duration_ms": 369000}
    SOURCE = {"title": "Get Lucky", "artist": "Daft Punk", "album": "Random Access Memories",
              "duration_ms": 369000, "cover_url": "c", "year": "2013"}

    def setUp(self):
        SongLinkClient._spotify_search = None
        SongLinkClient._spotify_skip_until = 0.0
        self.sent = self.block_network()
        self.spotify = self.start_object(songlink, "SpotifySearchClient")
        self.spotify.return_value.search_tracks.return_value = [row("Get Lucky", "Daft Punk", url="spotify-url")]
        self.client = SongLinkClient()
        deezer = {"title": "Get Lucky", "artist": {"name": "Daft Punk"}, "duration": 369,
                  "album": {"title": "Random Access Memories"}, "isrc": "USQX91300108", "link": DEEZER,
                  "release_date": "2013-05-17"}
        self.fetch = self.start_object(self.client.deezer, "fetch_track", return_value=deezer)
        self.search = self.start_object(self.client.deezer_search, "search_tracks",
                                 return_value=[row("Get Lucky", "Daft Punk", url=DEEZER, isrc="USQX91300108")])
        self.itunes = self.start_object(self.client.apple, "search_track", return_value=[{
            "trackName": "Get Lucky", "collectionName": "Random Access Memories", "artistName": "Daft Punk & Pharrell Williams",
            "trackTimeMillis": 369000, "trackViewUrl": "apple-url"}])
        self.sent.clear()  # the clients read the endpoint registry when they are made



class SearchTests(ClientTestCase):
    def spotify_source(self, **extra):
        return self.start_object(self.client.spotify, "fetch_track_metadata",
                          return_value={**self.SOURCE, **extra})

    def test_spotify_link(self):
        self.spotify_source()
        data = self.client.check_availability(SPOTIFY)
        self.assertEqual(
            (data["spotify_url"], data["deezer_url"], data["apple_url"], data["isrc"]),
            (SPOTIFY, DEEZER, "apple-url", "USQX91300108"))
        self.assertEqual([data[k] for k in ("spotify", "deezer", "apple", "youtube", "tidal",
                                            "amazon", "qobuz", "soundcloud")],
                         [True] * 4 + [False] * 4)
        self.assertEqual((data["youtube_url"], data["cover_url"], data["duration_ms"], data["year"]),
                         ("", "c", 369000, "2013"))
        self.assertNotIn("entitiesByUniqueId", data)
        self.assertNotIn("metadata_error", data)
        self.assertFalse([u for u in self.sent if "song.link" in u])

    def test_isrc_uses_the_exact_deezer_endpoint(self):
        self.spotify_source(isrc="USQX91300108")
        self.assertEqual(self.client.check_availability(SPOTIFY)["deezer_url"], DEEZER)
        self.fetch.assert_called_once_with("isrc:USQX91300108")
        self.search.assert_not_called()

    def test_no_match_gives_no_link(self):
        self.spotify_source()
        self.search.return_value = [row("Get Lucky (Karaoke Version)")]
        self.itunes.return_value = []
        data = self.client.check_availability(SPOTIFY)
        self.assertEqual((data["deezer"], data["deezer_url"], data["apple"], data["isrc"]),
                         (False, "", False, ""))

    def test_one_service_fails(self):
        self.spotify_source()
        self.search.side_effect = ValueError("closed in this region")
        data = self.client.check_availability(SPOTIFY)
        self.assertEqual((data["deezer"], data["apple"]), (False, True))

    def test_both_searches_ask_for_25_rows(self):
        self.spotify_source()
        self.client.check_availability(SPOTIFY.replace("69", "71"))
        self.client.get_all_urls(AMAZON, self.KNOWN)
        self.assertEqual(self.itunes.call_args.kwargs, {"limit": 25})
        self.assertEqual(self.spotify.return_value.search_tracks.call_args.kwargs, {"limit": 25})

    def test_complete_is_false_after_a_failed_or_late_search(self):
        self.search.return_value = []
        self.assertTrue(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"])
        self.search.side_effect = requests.ConnectionError("down")
        self.assertFalse(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"])
        release = threading.Event()
        self.addCleanup(release.set)
        self.search.side_effect = lambda *a: release.wait(5) and []
        with patch.object(songlink, "SEARCH_LIMIT", 0.1):
            self.assertFalse(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"])

    def test_tidal_is_read_when_the_isrc_is_missing(self):
        read = self.start_object(tidal, "fetch_track_metadata",
                          return_value={**self.SOURCE, "isrc": "USQX91300108"})
        url = "https://tidal.com/browse/track/19842214"
        self.assertEqual(self.client.get_all_urls(url, self.KNOWN)["isrc"], "USQX91300108")
        self.fetch.assert_called_once_with("isrc:USQX91300108")
        read.reset_mock()
        self.client.get_all_urls(url, {**self.KNOWN, "isrc": "USQX91300108"})
        read.assert_not_called()
        read.side_effect = ValueError("no data")
        self.assertEqual(self.client.get_all_urls(url, self.KNOWN)["deezer_url"], DEEZER)

    def test_time_limit(self):
        self.spotify_source()
        release = threading.Event()
        self.addCleanup(release.set)
        self.search.side_effect = lambda *a: release.wait(5) and []
        with patch.object(songlink, "SEARCH_LIMIT", 0.1):
            data = self.client.check_availability(SPOTIFY)
        self.assertEqual((data["deezer"], data["apple"]), (False, True))

    def test_one_spotify_login_for_many_tracks(self):
        clients = [SongLinkClient() for _ in range(3)]
        self.start_object(songlink.DeezerClient, "search_tracks", return_value=[])
        run_in_threads(*[lambda c=c: c.get_all_urls(AMAZON, self.KNOWN) for c in clients])
        self.assertEqual(self.client.get_all_urls(AMAZON, self.KNOWN)["spotify_url"], "spotify-url")
        self.assertEqual(self.spotify.call_count, 1)
        self.assertEqual(self.spotify.return_value.search_tracks.call_count, 4)

    def test_expired_spotify_login_is_replaced(self):
        self.spotify_source()
        self.client.check_availability(SPOTIFY.replace("69", "70"))
        SongLinkClient._spotify_search = old = MagicMock()
        old.search_tracks.side_effect = requests.HTTPError(response=MagicMock(status_code=401))
        data = self.client.get_all_urls(AMAZON, self.KNOWN)
        self.assertEqual(data["spotify_url"], "spotify-url")

    def test_known_data_is_not_read_again_and_itunes_is_not_searched(self):
        read = self.start_object(self.client.spotify, "fetch_track_metadata")
        data = self.client.get_all_urls(SPOTIFY, dict(self.SOURCE))
        self.assertEqual((data["deezer_url"], data["title"]), (DEEZER, "Get Lucky"))
        read.assert_not_called()
        self.itunes.assert_not_called()

    def test_source_failure_gives_metadata_error(self):
        self.start_object(self.client.spotify, "fetch_track_metadata", side_effect=ValueError("boom"))
        data = self.client.check_availability(SPOTIFY)
        self.assertEqual((data["metadata_error"], data["spotify_url"], data["title"]),
                         ("boom", SPOTIFY, ""))
        self.search.assert_not_called()


class FailureTests(ClientTestCase):
    def test_isrc_without_hyphens_and_in_upper_case(self):
        data = self.client.get_all_urls(AMAZON, {**self.KNOWN, "isrc": "us-qx9-13-00108"})
        self.fetch.assert_called_once_with("isrc:USQX91300108")
        self.assertEqual(data["isrc"], "USQX91300108")
        self.assertTrue(songlink._same_track({"isrc": "USQX91300108"}, {"isrc": "us-qx9-13-00108"}))

    def test_unknown_isrc_uses_the_text_search(self):
        self.fetch.side_effect = ValueError("Failed to fetch Deezer track metadata")
        data = self.client.get_all_urls(AMAZON, {**self.KNOWN, "isrc": "USAAA0000001"})
        self.assertEqual((data["deezer_url"], data["complete"]), (DEEZER, True))

    def test_only_a_temporary_failure_is_not_complete(self):
        self.search.side_effect = ValueError("Deezer sent no rows for 5 results (it is possibly closed in this region)")
        self.assertTrue(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"])
        for error in (ValueError("Deezer API error: Quota limit exceeded"),
                      requests.JSONDecodeError("x", "", 0)):
            self.search.side_effect = error
            self.assertFalse(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"], error)
        self.search.side_effect = None
        self.spotify.return_value.search_tracks.side_effect = ValueError("invalid/HTML response")
        self.assertFalse(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"])
        self.spotify.return_value.search_tracks.side_effect = None
        for error in (requests.HTTPError("x"), requests.JSONDecodeError("x", "", 0)):
            self.fetch.side_effect = error
            data = self.client.get_all_urls(AMAZON, {**self.KNOWN, "isrc": "USAAA0000001"})
            self.assertFalse(data["complete"], error)

    def test_a_failed_lookup_prints_no_url(self):
        response = MagicMock(status_code=404)
        error = requests.HTTPError("404 for url: https://x.test/?app_id=1", response=response)
        response.raise_for_status.side_effect = error
        self.start_object(self.client.qobuz.session, "get", return_value=response)
        self.search.side_effect = error
        with patch("builtins.print") as output:
            self.client.check_availability("https://open.qobuz.com/track/1")
            self.client.get_all_urls(AMAZON, self.KNOWN)
        text = str(output.call_args_list)
        self.assertIn("HTTP 404", text)
        self.assertNotIn("app_id", text)

    def test_one_spotify_search_at_a_time(self):
        running, most, gate = [], [], threading.Event()

        def search(*args, **kwargs):
            running.append(1)
            most.append(len(running))
            gate.wait(0.05)
            running.pop()
            return []

        self.spotify.return_value.search_tracks.side_effect = search
        run_in_threads(*[lambda: SongLinkClient._search_spotify("q")] * 3)
        self.assertEqual(max(most), 1)

    def test_no_wait_for_a_busy_spotify_after_the_limit(self):
        SongLinkClient._spotify_lock.acquire()
        errors = []

        def search():
            try:
                SongLinkClient._search_spotify("q")
            except requests.Timeout as e:
                errors.append(e)

        with patch.object(songlink, "SEARCH_LIMIT", 0.05):
            thread = threading.Thread(target=search, daemon=True)
            thread.start()
            thread.join(0.2)
        SongLinkClient._spotify_lock.release()
        self.assertEqual(len(errors), 1)

    def test_spotify_pauses_after_a_timeout(self):
        ask = self.spotify.return_value.search_tracks
        ask.side_effect = requests.ReadTimeout("slow")
        for _ in range(3):
            self.assertFalse(self.client.get_all_urls(AMAZON, self.KNOWN)["complete"])
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(self.spotify.call_args.kwargs, {"timeout": songlink.SEARCH_LIMIT})
        ask.side_effect = None
        with patch.object(songlink.time, "monotonic", return_value=SongLinkClient._spotify_skip_until + 1):
            SongLinkClient._search_spotify("q")
        self.assertEqual(ask.call_count, 2)


class SourceTests(ClientTestCase):
    def check(self, url):
        data = self.client.check_availability(url)
        self.assertNotIn("metadata_error", data, url)
        self.assertEqual((data["title"], data["artist"]), ("Get Lucky", "Daft Punk"), url)
        self.assertTrue(data["youtube"], url)
        return data

    def test_youtube_and_soundcloud(self):
        self.start_object(self.client.youtube, "fetch_track_metadata", return_value=dict(self.SOURCE))
        for url, key in (("https://music.youtube.com/watch?v=5NV6Rdv1a3I", "youtube_url"),
                         ("https://soundcloud.com/daftpunk/get-lucky", "soundcloud_url")):
            data = self.check(url)
            self.assertEqual((data[key], data["spotify_url"]), (url, "spotify-url"))

    def test_deezer(self):
        data = self.check(DEEZER)
        self.assertEqual((data["deezer_url"], data["isrc"], data["year"]), (DEEZER, "USQX91300108", "2013"))
        self.fetch.assert_called_once_with(67238735)
        self.search.assert_not_called()

    def test_apple_music(self):
        self.start_object(self.client.apple, "lookup_track", return_value={
            "trackName": "Get Lucky", "artistName": "Daft Punk", "trackTimeMillis": 369000,
            "releaseDate": "2013-05-17T12:00:00Z"})
        url = "https://music.apple.com/us/album/x/617154241?i=617154366"
        self.assertEqual(self.check(url)["apple_url"], url)
        self.itunes.assert_not_called()

    def test_amazon_has_no_length_so_no_match(self):
        self.start_object(self.client.amazon, "fetch_track_metadata",
                   return_value={"title": "Get Lucky", "artist": "Daft Punk", "album": "", "cover_url": ""})
        data = self.check("https://music.amazon.com/albums/B00BXHVT6E?trackAsin=B00BXHVT6E")
        self.assertEqual((data["amazon_url"], data["deezer"], data["spotify"]), (AMAZON, False, False))
        for search in (self.search, self.spotify, self.itunes, self.fetch):
            search.assert_not_called()

    def test_search_threads_do_not_stop_the_exit(self):
        daemon = lambda: threading.current_thread().daemon
        self.assertEqual(SongLinkClient._search_all({"a": daemon}), {"a": True})

    def test_tidal(self):
        self.start_object(tidal, "fetch_track_metadata",
                   return_value={**self.SOURCE, "isrc": "USQX91300108"})
        url = "https://tidal.com/browse/track/19842214"
        data = self.check(url)
        self.assertEqual((data["tidal_url"], data["deezer_url"]), (url, DEEZER))

    def qobuz(self, status, body):
        response = fake_response(body, status, "https://example.test/?app_id=1")
        return self.start_object(self.client.qobuz.session, "get", return_value=response)

    def test_qobuz(self):
        self.qobuz(200, {"title": "Get Lucky", "performer": {"name": "Daft Punk"}, "duration": 369,
                         "isrc": "USQX91300108",
                         "album": {"title": "Random Access Memories", "release_date_original": "2013-05-17"}})
        for url in ("https://open.qobuz.com/track/123", "https://www.qobuz.com/us-en/track/x/123"):
            data = self.check(url)
            self.assertEqual((data["qobuz"], data["deezer_url"], data["duration_ms"]), (True, DEEZER, 369000))

    def test_qobuz_without_track_data(self):
        self.qobuz(404, {})
        data = self.client.check_availability("https://open.qobuz.com/track/123")
        self.assertFalse(data["qobuz"])
        self.assertEqual(data["metadata_error"], "HTTP 404")

    def test_album_and_playlist_links_do_not_search(self):
        for url, key in (("https://www.deezer.com/album/42", "deezer_url"),
                         ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "spotify_url"),
                         ("https://tidal.com/browse/album/777", "tidal_url"),
                         ("https://open.qobuz.com/album/abc", None)):
            data = self.client.check_availability(url)
            if key:
                self.assertEqual(data[key], url)
            self.assertFalse(data["youtube"])
        for mock in (self.fetch, self.search, self.itunes, self.spotify):
            mock.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_link_forms(self):
        video, spotify = "dQw4w9WgXcQ", "2Foc5Q5nqNiosCNqttzHof"
        for url, platform, kind, item in (
                ("https://open.qobuz.com/track/123", "qobuz", "track", "123"),
                ("https://play.qobuz.com/album/abc", "qobuz", "album", "abc"),
                ("https://www.qobuz.com/us-en/album/a-name/xyz9", "qobuz", "album", "xyz9"),
                ("https://open.qobuz.com/track/123/", "qobuz", "track", "123"),
                (f"https://www.youtube.com/watch?v={video}", "youtube", "track", video),
                (f"https://m.youtube.com/watch?app=desktop&v={video}&list=RDx", "youtube", "track", video),
                (f"https://youtu.be/{video}?si=x", "youtube", "track", video),
                (f"https://music.youtube.com/watch?v={video}", "youtube", "track", video),
                (f"https://www.youtube.com/shorts/{video}?si=x", "youtube", "track", video),
                (f"https://www.youtube.com/live/{video}", "youtube", "track", video),
                (f"https://www.youtube.com/embed/{video}", "youtube", "track", video),
                ("https://www.youtube.com/playlist?si=x&list=PL-a_1", "youtube", "playlist", "PL-a_1"),
                ("https://music.youtube.com/playlist?list=OLAK5uy_a", "youtube", "album", "OLAK5uy_a"),
                (f"https://open.spotify.com/intl-de/track/{spotify}?si=x", "spotify", "track", spotify),
                (f"https://open.spotify.com/intl-pt-BR/album/{spotify}", "spotify", "album", spotify),
                (f"spotify:track:{spotify}", "spotify", "track", spotify)):
            self.assertTrue(is_music_url(url), url)
            self.assertEqual(parse_music_url(url), {"platform": platform, "type": kind, "id": item})
        for url in ("https://www.youtube.com/@channel", "https://www.youtube.com/watch?list=PLx", "https://youtu.be/",
                    f"https://notyoutube.com/watch?v={video}", f"https://x.test/?u=youtube.com/watch?v={video}",
                    "https://open.spotify.com/artist/abc", "https://open.spotify.com/intl-de/artist/abc"):
            self.assertFalse(is_music_url(url), url)
        self.assertIsNone(VIDEO_ID.search("https://soundcloud.com/live/some-track-title"))
        for url in (f"https://open.spotify.com/intl-de/track/{spotify}/?si=1", f"https://open.spotify.com/track/{spotify}/"):
            self.assertEqual(SpotifyDownloader.extract_track_id(url), spotify)

    def test_pandora(self):
        data = self.client.check_availability("https://www.pandora.com/TR:123")
        self.assertFalse(any(v for k, v in data.items() if k.endswith("_url")))
        self.assertFalse(data["youtube"])


class DownloaderTests(ClientTestCase):
    def setUp(self):
        super().setUp()
        self.manager = DownloadManager(self.temp_dir())
        self.manager.songlink = self.client
        self.manager.auto_resample = False
        self.start_object(self.manager, "_embed")
        self.start_object(self.manager, "_notify")
        self.download = self.start_object(
            self.manager, "_download", side_effect=lambda *a: write_work_file(self.manager.output_dir, "x.flac"))
        self.start("backend.downloader.add_download")

    def deezer_answers(self, **track):
        answer = fake_response({"id": 1, "link": DEEZER, **track})
        self.start_object(requests, "get", return_value=answer)

    def process(self, **kwargs):
        task = DownloadTask(**{"id": "1", **kwargs})
        self.manager._process(task)
        self.assertEqual(task.status, "completed", task.error)
        return self.download.call_args.args[1]

    def test_album_track_is_not_read_again_and_itunes_is_not_called(self):
        read = self.start_object(self.client.spotify, "fetch_track_metadata")
        links = self.process(url=SPOTIFY, **self.KNOWN)
        self.assertEqual((links["deezer_url"], links["spotify_url"]), (DEEZER, SPOTIFY))
        read.assert_not_called()
        self.itunes.assert_not_called()
        self.assertFalse([u for u in self.sent if "itunes" in u or "song.link" in u])

    def test_isrc_with_a_url_searches_one_time(self):
        self.deezer_answers()
        get_all = self.start_object(self.client, "get_all_urls", wraps=self.client.get_all_urls)
        self.process(url=DEEZER, isrc="USQX91300108", title="Get Lucky", artist="Daft Punk",
                     duration_ms=369000)
        self.assertEqual(get_all.call_count, 1)

    def test_isrc_only_task_passes_the_deezer_data(self):
        self.deezer_answers(title="Get Lucky", artist={"name": "Daft Punk"}, duration=369)
        self.start_object(self.manager.qobuz, "search_by_isrc", return_value={})
        links = self.process(isrc="USQX91300108")
        self.assertEqual((links["deezer_url"], links["spotify_url"]), (DEEZER, "spotify-url"))
        self.fetch.assert_not_called()

    def test_a_failed_search_is_not_cached(self):
        known = {"url": SPOTIFY, **self.KNOWN}
        self.search.side_effect = requests.ConnectionError("down")
        self.assertFalse(self.process(**known)["deezer_url"])
        self.search.side_effect = None
        self.assertEqual(self.process(**known)["deezer_url"], DEEZER)
        self.search.reset_mock()
        self.process(**known)
        self.search.assert_not_called()

    def test_a_search_without_a_match_is_cached(self):
        self.search.return_value = []
        for _ in range(2):
            self.process(url=SPOTIFY, **self.KNOWN)
        self.assertEqual(self.search.call_count, 1)

    def test_a_failed_search_is_not_in_the_isrc_cache(self):
        self.deezer_answers(title="Get Lucky", artist={"name": "Daft Punk"}, duration=369)
        self.start_object(self.manager.qobuz, "search_by_isrc", return_value={})
        self.spotify.return_value.search_tracks.side_effect = requests.ConnectionError("down")
        self.process(isrc="USQX91300108")
        self.assertNotIn("isrc:USQX91300108", self.manager._isrc_cache)
        self.spotify.return_value.search_tracks.side_effect = None
        self.process(isrc="USQX91300108")
        self.assertIn("isrc:USQX91300108", self.manager._isrc_cache)

    def test_data_of_the_link_result_fills_the_task(self):
        self.start_object(self.client, "get_all_urls", return_value={
            "title": "Get Lucky", "artist": "Daft Punk", "album": "Random Access Memories",
            "tidal_url": "https://tidal.com/browse/track/1"})
        links = self.process(url="https://open.qobuz.com/track/1", title="https://open.qobuz.com/track/1")
        task = next(iter(self.download.call_args_list))[0][0]
        self.assertEqual((task.title, task.artist, task.album),
                         ("Get Lucky", "Daft Punk", "Random Access Memories"))
        self.assertEqual(links["tidal_url"], "https://tidal.com/browse/track/1")

    def test_apple_link_data_is_read_before_the_search(self):
        self.start_object(self.manager.applemusic, "expand_album", return_value=[
            {"title": "Get Lucky", "artist": "Daft Punk", "duration_ms": 369000}])
        links = self.process(url="https://music.apple.com/us/album/x/617154241?i=617154366")
        self.assertEqual(links["deezer_url"], DEEZER)

    def test_selected_youtube_searches_youtube(self):
        task = DownloadTask(url=SPOTIFY, title="Get Lucky", artist="Daft Punk", requested_source="youtube")
        search = self.start_object(self.manager.youtube, "search_and_download", return_value="p")
        sources = self.manager._ordered_sources({"spotify_url": SPOTIFY, "youtube_url": ""}, "", task)
        self.assertEqual([name for name, _ in sources], ["YouTube"])
        sources[0][1]("d", "f", None)
        search.assert_called_once_with("Get Lucky", "Daft Punk", "d", "f", None)


if __name__ == "__main__":
    unittest.main()
