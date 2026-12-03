import unittest

from backend.downloader import DownloadManager
from backend.filemanager import _derive_metadata_updates, generate_filename
from backend.songlink import is_music_url, parse_music_url
from backend.tidal import TidalDownloader, TidalSearchClient
from backend.youtube import YouTubeDownloader


class ProviderSupportTests(unittest.TestCase):
    def test_provider_health_order(self):
        manager = DownloadManager()

        names = [provider["name"] for provider in manager.get_provider_health()]

        self.assertEqual(names, [
            "Tidal",
            "Spotify",
            "Deezer",
            "Qobuz",
            "Amazon",
            "Pandora",
            "Monochrome",
            "slsknet.org",
            "SoundCloud",
            "YouTube",
        ])

    def test_pandora_url_is_recognized_and_parsed(self):
        url = "https://www.pandora.com/TR:123"

        self.assertTrue(is_music_url(url))
        self.assertEqual(parse_music_url(url)["platform"], "pandora")

    def test_monochrome_url_is_recognized_and_parsed(self):
        url = "https://eu-central.monochrome.tf"

        self.assertTrue(is_music_url(url))
        self.assertEqual(parse_music_url(url)["platform"], "monochrome")

    def test_slsknet_url_is_recognized_and_parsed(self):
        url = "https://www.slsknet.org"

        self.assertTrue(is_music_url(url))
        self.assertEqual(parse_music_url(url)["platform"], "slsknet")

    def test_tidal_search_handles_no_endpoint_pool(self):
        client = TidalSearchClient()
        client.APIS = []

        self.assertEqual(client.search_tracks("test"), [])
        self.assertEqual(client.last_status, "error")
        self.assertEqual(client.last_error, "No Tidal endpoints available")

    def test_tidal_downloader_handles_no_endpoint_pool(self):
        downloader = TidalDownloader()
        downloader.api_pool = []

        with self.assertRaisesRegex(ValueError, "No Tidal proxy endpoints available"):
            downloader._get_download_url_parallel(123, "LOSSLESS")

    def test_youtube_metadata_normalizes_track_info(self):
        meta = YouTubeDownloader._metadata_from_info({
            "track": "Song Title",
            "artist": "Test Artist",
            "album": "Test Album",
            "thumbnail": "https://i.ytimg.com/cover.jpg",
            "duration": 245,
            "release_date": "20241103",
        })

        self.assertEqual(meta["title"], "Song Title")
        self.assertEqual(meta["artist"], "Test Artist")
        self.assertEqual(meta["album"], "Test Album")
        self.assertEqual(meta["year"], "2024")
        self.assertEqual(meta["duration_ms"], 245000)

    def test_rename_template_derives_embedded_metadata(self):
        meta = {
            "title": "Old Title",
            "artist": "Old Artist",
            "album": "Old Album",
            "album_artist": "Old Artist",
            "track_number": 1,
            "disc_number": 1,
            "year": "2020",
        }
        fmt = "{track} {title} - {artist}"
        new_name = generate_filename(meta, fmt, ".flac")

        updated = _derive_metadata_updates(meta, fmt, new_name, ".flac")

        self.assertEqual(updated["title"], "Old Title")
        self.assertEqual(updated["artist"], "Old Artist")
        self.assertEqual(updated["track_number"], 1)


if __name__ == "__main__":
    unittest.main()
