import unittest

from backend.downloader import DownloadManager
from backend.songlink import is_music_url, parse_music_url
from backend.tidal import TidalDownloader, TidalSearchClient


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


if __name__ == "__main__":
    unittest.main()
