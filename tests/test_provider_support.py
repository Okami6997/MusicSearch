import os
import tempfile
import unittest
from unittest.mock import patch

from mutagen.id3 import ID3, TALB, TIT2, TPE1

import app as app_module
from backend.downloader import DownloadManager, DownloadTask
from backend.filemanager import _derive_metadata_updates, generate_filename, read_audio_metadata, rename_files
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

    def test_youtube_download_command_uses_sabr_compatible_clients(self):
        downloader = YouTubeDownloader()
        with tempfile.TemporaryDirectory() as directory:
            output_path = os.path.join(directory, "track.mp3")

            def fake_run(command, **_kwargs):
                with open(output_path, "wb") as audio_file:
                    audio_file.write(b"audio")
                return type("Result", (), {"returncode": 0, "stderr": ""})()

            with patch("subprocess.run", side_effect=fake_run) as run:
                self.assertEqual(
                    downloader._download_with_ytdlp("zAiIgYOH4Ys", output_path),
                    output_path,
                )

        command = run.call_args.args[0]
        self.assertIn("youtube:player_client=default,tv", command)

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

    def test_literal_rename_updates_mp3_title_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "old-name.mp3")
            tags = ID3()
            tags.add(TIT2(encoding=3, text="Old Title"))
            tags.add(TPE1(encoding=3, text="Test Artist"))
            tags.add(TALB(encoding=3, text="Test Album"))
            tags.save(path)

            result = rename_files([path], "Updated Title")

            self.assertTrue(result[0]["success"], result[0]["error"])
            self.assertEqual(
                read_audio_metadata(result[0]["new_path"])["title"],
                "Updated Title",
            )

    def test_selected_youtube_source_is_first_download_attempt(self):
        manager = DownloadManager()
        manager.preferred_source = "tidal"
        task = DownloadTask(
            url="https://music.youtube.com/watch?v=abcdefghijk",
            title="Track",
            artist="Artist",
            requested_source="youtube",
        )

        sources = manager._ordered_sources({
            "tidal_url": "https://tidal.com/track/1",
            "youtube_url": task.url,
            "soundcloud_url": "https://soundcloud.com/artist/track",
        }, "", task)

        self.assertEqual(sources[0][0], "YouTube")
        self.assertEqual([name for name, _ in sources], ["YouTube"])

    def test_global_youtube_preference_is_honored_without_soundcloud_url(self):
        manager = DownloadManager()
        manager.preferred_source = "youtube"
        task = DownloadTask(title="Track", artist="Artist")

        sources = manager._ordered_sources({
            "tidal_url": "https://tidal.com/track/1",
            "youtube_url": "https://music.youtube.com/watch?v=abcdefghijk",
        }, "", task)

        names = [name for name, _ in sources]
        self.assertEqual(names[0], "YouTube")
        self.assertNotIn("SoundCloud", names)

    def test_youtube_resolve_includes_provider_metadata(self):
        app_module.app.config["TESTING"] = True
        client = app_module.app.test_client()
        with (
            patch.object(
                app_module.songlink_client,
                "check_availability",
                return_value={"title": "", "artist": "", "album": ""},
            ),
            patch.object(
                app_module.download_manager.youtube,
                "fetch_track_metadata",
                return_value={
                    "title": "Resolved Title",
                    "artist": "Resolved Artist",
                    "album": "Resolved Album",
                    "cover_url": "https://example.test/cover.jpg",
                    "duration_ms": 180000,
                    "year": "2024",
                },
            ),
            patch.object(app_module.history, "add_fetch"),
        ):
            response = client.get(
                "/api/resolve?url=https%3A%2F%2Fmusic.youtube.com%2Fwatch%3Fv%3Dabcdefghijk"
            )

        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["title"], "Resolved Title")
        self.assertEqual(result["artist"], "Resolved Artist")
        self.assertEqual(result["cover_url"], "https://example.test/cover.jpg")
        self.assertEqual(result["duration_ms"], 180000)

    def test_download_api_passes_requested_source(self):
        app_module.app.config["TESTING"] = True
        client = app_module.app.test_client()
        with patch.object(app_module.download_manager, "add_track", return_value="task-id") as add_track:
            response = client.post("/api/download", json={
                "url": "https://music.youtube.com/watch?v=abcdefghijk",
                "source": "youtube",
                "title": "Resolved Title",
                "artist": "Resolved Artist",
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(add_track.call_args.kwargs["requested_source"], "youtube")


if __name__ == "__main__":
    unittest.main()
