# MusicSearch

A web-based music search and download application. Search or paste any music platform URL in one field, then download audio from Tidal, Spotify, Deezer, Qobuz, Amazon Music, Pandora, YouTube Music, or SoundCloud with embedded metadata, cover art, lyrics, and genre info — optimized for Navidrome and Lidarr compatibility.

> **Note:** Apple Music is not available as a download source. See [Limitations](#limitations) below.

## Features

- **Music Search** — Search by title, artist, or ISRC across Qobuz, iTunes, Spotify, Tidal, Deezer, Amazon Music, YouTube Music, and SoundCloud with concurrent async service fan-out; each search runs in single-call mode (no API pagination), query-scoped incremental updates append incoming chunks as they arrive, and the live track feed merges cross-service tracks with dedupe. Results show on the page at once, in tabs for Tracks, Albums and Artists
- **Advanced Search** — The **Advanced** button shows three input fields (Track, Artist, Album) for more precise, structured queries. Fields are combined into a composite query sent to all services; closing them merges the values back into the main search field
- **Search Filters** — The **Filter** button shows or hides result types (Tracks, Artists, Albums) and individual services (Qobuz, Apple Music, YouTube Music, Deezer, SoundCloud, Tidal, Spotify, Amazon Music)
- **Long Result Lists** — A tab shows 50 results first and adds more when you scroll
- **Album and Artist Views** — The **View** button on album and artist rows opens a dialog with cover art and a list of tracks or albums; each album of an artist has its own **View** button
- **Open Link** — Paste any music URL (Tidal, Amazon, Deezer, Qobuz, Apple Music, Pandora, YouTube Music, Soundcloud), including `on.soundcloud.com` short links, into the search field. The button changes to **Open link** and shows provider metadata where supported. Monochrome and slsknet.org links are recognised only. It also finds the same track on Deezer, Spotify and Apple Music when the match is safe (see [Limitations](#limitations))
- **Album & Playlist Expansion** — Paste an album or playlist URL from Spotify, YouTube Music, Apple Music, or SoundCloud, or an album URL from Tidal, Deezer, or Amazon Music, and expand it into individual tracks with a single-click **Download all** batch action
- **Multi-Source Download** — Downloads from Tidal, Spotify, Deezer, Qobuz, Amazon Music, Pandora, YouTube Music, and SoundCloud with automatic failover; the configured preferred source is attempted first (after the healthy sources while it is in cooldown), while a source that you select for one download (in the link view or in the download options) is used exclusively
- **Download Options** — The options button next to a download button sets these for one download: source, quality, format (original or MP3 320 kbit/s), 192 kHz conversion, lyrics, cover art and details (genre, label and year from MusicBrainz). The choice stays until you reload the page. The normal **Download** button uses the settings. If the MP3 conversion fails, the app keeps the original file and the queue shows a note
- **Provider health and cooldown** — The queue detects failing services and backs them off temporarily. The queue panel lists the paused sources and their wait time.
- **Qobuz/Deezer Resolver Fallbacks** — Download resolvers use multiple provider endpoints with quality fallback for more resilient FLAC retrieval when a single upstream API is unavailable
- **Lossless Audio** — FLAC (16-bit and 24-bit Hi-Res) from Tidal/Qobuz/Amazon; the original stream (Opus, M4A or MP3) via yt-dlp from YouTube Music and SoundCloud, without a second encoding
- **Auto-Resample to Hi-Res FLAC** — Lossless downloads are automatically resampled to 192kHz/24-bit FLAC using FFmpeg (**Convert lossless files** in Settings). Files already at target spec are skipped. Lossy files (Opus, M4A, MP3) stay as they are, because a FLAC of them is larger but not better
- **Preview Playback** — 30-second DRM-free preview buttons appear on Deezer and iTunes search results; a shared audio player auto-stops when a new preview or a new search starts, or when the track dialog closes
- **Rich Metadata Embedding** — Title, artist, album, album artist, track number, disc number, total tracks, year, genre (MusicBrainz), label, ISRC, and cover art (FLAC, Opus, MP3, M4A)
- **Lyrics** — Synced and plain lyrics from LRCLIB, embedded directly into audio files (USLT frames in MP3, ©lyr atoms in M4A, LYRICS tags in FLAC and Opus) for full Subsonic API/Navidrome compatibility
- **Navidrome/Lidarr Compatible** — Full metadata and lyrics embedding ensures downloaded tracks are recognized by media servers without requiring companion files
- **Audio Analysis** — The **Analysis** page shows codec, sample rate, bit depth, channels, duration and size of the selected files (FFprobe)
- **Audio Conversion** — The **Convert** page changes the sample rate and bit depth of the selected files (FFmpeg), now or at a scheduled time. It asks before it deletes originals
- **Library** — Browse and search audio files, view metadata, delete files after a confirmation, and batch rename using format templates; renaming synchronizes embedded title, artist, album, track, disc, and year tags with the template. Library, Analysis and Convert open the download folder automatically
- **Operation History** — SQLite-based history tracking downloads, resampling, renaming, and analysis operations
- **Download Validation** — Duration-based validation to detect preview/sample files, including SoundCloud tracks that expose separate preview and full-length durations
- **Persistent settings** — Download preferences now persist across restarts using a local settings file.
- **Real-time Progress** — WebSocket-based download queue with live progress updates, in a panel on the right side (full screen on a phone)
- **Start Page** — Before the first search, the Search page shows the covers of your recent downloads. A cover opens the Library with the files of that album
- **Dark UI** — Warm, responsive dark-themed web interface. A phone has a navigation bar at the bottom. Dialogs work with the keyboard

## Requirements

- Python 3.12+
- FFmpeg (for audio conversion, decryption, analysis, and resampling)

## Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Run the application
python app.py
```

Open http://localhost:4000 in your browser. Docker uses port 3000.

`python app.py` accepts connections from this computer only. Set `SONGSFETCH_HOST=0.0.0.0` to open it to the network. Read [Security](#security) first.

## Docker

### Build and run locally

```bash
docker compose up --build
```

### Multi-architecture build (AMD64 + ARM64)

```bash
docker buildx build --platform linux/amd64,linux/arm64 -t musicsearch:latest .
```

Downloaded music is saved to the `./music` directory (or `/music` inside the container). History, settings and the gateway list are saved in the named volume `songsfetch-data` (`/data` inside the container).

### Upgrade an existing container

The `songsfetch-data` volume starts empty. To keep the data of an existing container, copy it out before the upgrade. Keep the copy outside the repository, or the image build includes it. Then put the copy into the new container. The app runs there as the user `songsfetch`, so give that user the copied files.

```bash
docker compose stop
docker cp songsfetch:/data ../songsfetch-data-backup
docker compose up --no-start --build
docker cp ../songsfetch-data-backup/. songsfetch:/data
docker compose run --rm --no-deps --user root songsfetch chown -R songsfetch:songsfetch /data
docker compose up -d
```

## Configuration

Open **Settings** (gear icon) in the web UI:

| Setting | Options | Default |
|---------|---------|---------|
| Download folder | Any writable path | `SONGSFETCH_OUTPUT_DIR`, or `~/Music/SongsFetch` |
| Preferred source | Tidal, Spotify, Qobuz, Amazon Music, YouTube Music, Deezer, SoundCloud | Tidal |
| Quality | Lossless (FLAC 16-bit), Hi-Res (FLAC 24-bit) | Lossless |
| Embed lyrics | On/Off | On |
| Convert lossless files (to 192 kHz / 24-bit) | On/Off | On |

Settings also has the **Refresh source list** and **Check for updates** buttons.

### Environment Variables

| Variable | Effect |
|----------|--------|
| `SONGSFETCH_OUTPUT_DIR` | Default download directory. A directory saved in Settings has priority. |
| `SONGSFETCH_DATA_DIR` | Directory for history, settings and the gateway list. Docker sets `/data`. Without it, settings and the gateway list stay next to `app.py`, and history goes to the first writable of `SONGSFETCH_OUTPUT_DIR`, `~/.songsfetch` and `/tmp/songsfetch`. |
| `SONGSFETCH_HOST` | Address for `python app.py`. The default is `127.0.0.1`. Docker does not use it. |
| `FLASK_DEBUG` | `1` switches on debug mode for `python app.py`, with the reloader and the Werkzeug debugger. The debugger can run code, so do not use it with `SONGSFETCH_HOST=0.0.0.0`. |
| `QOBUZ_AUTH_TOKEN` | Your Qobuz user token, for direct Qobuz requests. |
| `AMAZON_DEBUG_KEY` | Replaces the built-in value that one Amazon gateway needs. |

The sections below describe the proxy and webhook variables.

## Security

The app has no login. It refuses write requests and socket connections from other origins, but anyone who can reach the port can use it. Do not expose it to the internet. DNS rebinding is not covered. Docker publishes port 3000 on all network interfaces. A reverse proxy must pass the original host name and port (`Host` or `X-Forwarded-Host`). With HTTPS, it must also send `X-Forwarded-Proto: https`, or live progress does not work.

### Proxy Configuration

To route API queries and download traffic through a custom or local proxy (such as Cloudflare Warp), configure the environment variables prior to start-up or directly in your `docker-compose.yml` configuration:

- `WARP_PROXY` — Principal proxy endpoint (e.g. `http://127.0.0.1:40000`, `socks5h://127.0.0.1:1080`).
- `SONGSFETCH_PROXY` — Used if `WARP_PROXY` is not defined.
- `ALL_PROXY` — Fallback proxy endpoint mapped if `WARP_PROXY` and `SONGSFETCH_PROXY` are not defined.

#### Environment Setup Example

```bash
export WARP_PROXY="http://127.0.0.1:40000"
python app.py
```

This ensures that all service query and metadata scraping requests (for Amazon Music, Tidal, Deezer, Spotify etc.) and command-line external downloads (via `yt-dlp`'s `--proxy` argument) are securely tunnelled through the proxy container/device context.

### Upstream Proxy Auto-Sync (SpotiFLAC Registry)

Provider endpoint pools for Tidal/Qobuz/Amazon/Deezer can now be synced from the upstream SpotiFLAC cloud registry used by:

- `https://github.com/BartolomeoRusso9/SpotiFLAC-Module-Version`

All provider proxy endpoints, including local fallback pools, are stored in
`.upstream-proxy-registry.json`. Provider clients read their endpoint
properties from that file at startup; refreshes update the file atomically and
hot-reload the clients. The **Refresh source list** button in Settings uses the
same refresh path, and shows an error when the refresh fails.

The committed file is the start copy. With `SONGSFETCH_DATA_DIR`, the app writes
updates to that directory and keeps the committed file unchanged. The app uses
the newest copy. The fallback pools always come from the committed file.

Manual refresh endpoint:

- `POST /api/proxies/refresh`

GitHub webhook endpoint (automatic refresh on upstream changes):

- `POST /webhooks/spotiflac-proxies`

Optional webhook signature secret:

```bash
export SPOTIFLAC_WEBHOOK_SECRET="your-shared-secret"
```

If `SPOTIFLAC_WEBHOOK_SECRET` is set, the app validates `X-Hub-Signature-256`.

### Instant GitHub Trigger Bridge

If you want an external webhook to trigger your repository workflow immediately,
use the dispatch bridge endpoint:

- `POST /webhooks/spotiflac-dispatch`

It forwards incoming upstream webhook events to GitHub `repository_dispatch`,
which triggers `.github/workflows/sync-upstream-proxies.yml` (event type
`spotiflac_proxy_update`).

Required environment variables:

```bash
export SPOTIFLAC_DISPATCH_TOKEN="<github_token_with_repo_scope>"
export SPOTIFLAC_DISPATCH_TARGET_REPO="Okami6997/MusicSearch"
# Optional overrides:
export SPOTIFLAC_DISPATCH_EVENT="spotiflac_proxy_update"
export SPOTIFLAC_DISPATCH_WEBHOOK_SECRET="your-shared-secret"
```

If `SPOTIFLAC_DISPATCH_TOKEN` is not set, the app will try `gh auth token`
as a fallback (works when GitHub CLI is installed and authenticated on the host).

Configure the external webhook payload URL as:

- `https://<your-server>/webhooks/spotiflac-dispatch`

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/search?q=...` | Search catalog (title/artist/ISRC); optional `track`, `artist`, `album` params for advanced search. After a text search, `source_status` gives the state of each source: `healthy`, `rate_limited`, `blocked`, `degraded` or `error` |
| GET | `/api/resolve?url=...` | Resolve a music URL to its track data and to links on other platforms |
| GET | `/api/availability?url=...` | Check platform availability |
| GET | `/api/lyrics?track=...&artist=...` | Fetch lyrics from LRCLIB |
| GET | `/api/musicbrainz?isrc=...` | Look up genre/label/year by ISRC |
| POST | `/api/download` | Download a track (url or isrc) |
| POST | `/api/download/batch` | Download multiple tracks |
| GET | `/api/resolve/album?url=...` | Expand album URL into track list |
| GET | `/api/resolve/playlist?url=...` | Expand playlist URL into track list |
| POST | `/api/download/album` | Download all tracks from an album |
| POST | `/api/download/playlist` | Download all tracks from a playlist |
| GET | `/api/queue` | Get download queue |
| POST | `/api/proxies/refresh` | Force-refresh provider proxy endpoints from upstream registry |
| POST | `/webhooks/spotiflac-proxies` | GitHub webhook receiver to auto-refresh proxy endpoints |
| POST | `/webhooks/spotiflac-dispatch` | Webhook bridge that triggers GitHub `repository_dispatch` |
| POST | `/api/queue/clear` | Clear completed downloads |
| POST | `/api/analysis` | Analyze audio file metadata |
| POST | `/api/analysis/batch` | Analyze multiple files |
| POST | `/api/resample` | Resample audio files |
| POST | `/api/resample/info` | Get audio file info (batch) |
| GET | `/api/files/list?path=...` | List directory contents |
| GET | `/api/files/audio?path=...` | List audio files in directory |
| POST | `/api/files/metadata` | Read audio metadata |
| POST | `/api/files/rename/preview` | Preview batch rename |
| POST | `/api/files/rename` | Execute batch rename |
| GET | `/api/history/downloads` | Get download history |
| POST | `/api/history/downloads/clear` | Clear download history |
| GET | `/api/history/operations` | Get operation history (resample, analyze, rename) |
| POST | `/api/history/operations/clear` | Clear operation history |
| GET/POST | `/api/settings` | Get/update settings |
| GET | `/api/search/expand?kind=...&source=...&id=...` | List the tracks of an album, or the albums of an artist |
| GET | `/api/providers/health` | Get the status, cooldown and last error of each provider |
| POST | `/api/queue/cancel/<task_id>` | Cancel one download |
| POST | `/api/queue/cancel-all` | Cancel all queued and active downloads, and planned retries |
| POST | `/api/queue/retry/<task_id>` | Start a failed or cancelled download again |
| GET | `/api/resample/schedule` | List scheduled resample jobs |
| POST | `/api/resample/schedule` | Schedule a resample job (kept in memory until restart) |
| DELETE | `/api/resample/schedule/<job_id>` | Delete a scheduled job that is not running |
| GET | `/api/files/search?path=...&q=...` | Search audio files by name or by `title`, `artist`, `album`, `album_artist`, `year` |
| POST | `/api/files/delete` | Delete files (audio files only) |
| GET | `/api/history/fetches` | Get the history of resolved URLs |
| POST | `/api/history/fetches/clear` | Clear the history of resolved URLs |
| GET | `/api/check-update` | Check PyPI for a newer version |
| GET | `/api/health` | Health check |
| POST | `/api/proxies/dispatch` | Refresh the gateway list (same work as `/api/proxies/refresh`) |
| POST | `/api/proxies/github-dispatch` | Trigger the GitHub sync workflow by hand |

### Download Options

`/api/download`, `/api/download/batch`, `/api/download/album` and `/api/download/playlist` accept an optional `options` object. Each field is optional.

| Field | Values |
|-------|--------|
| `source` | `""` (automatic), `tidal`, `spotify`, `qobuz`, `amazon`, `youtube`, `deezer`, `soundcloud` |
| `quality` | `LOSSLESS`, `HI_RES` |
| `format` | `original`, `mp3` |
| `resample` | `true`, `false` |
| `lyrics` | `true`, `false` |
| `cover` | `true`, `false` |
| `details` | `true`, `false` |

A wrong name or value gives status 400. When you send options, a missing `quality`, `resample` or `lyrics` comes from the settings. A missing `format` is `original`, and a missing `cover` or `details` is `true`.

## Project Structure

```
MusicSearch/
├── app.py                  # Flask application
├── requirements.txt        # Python dependencies
├── Dockerfile              # Docker image (ARM + AMD64)
├── docker-compose.yml      # Docker Compose config
├── backend/
│   ├── songlink.py         # URL parser, finds the same track on other platforms
│   ├── tidal.py            # Tidal downloader (7 proxy APIs) + search client
│   ├── spotify.py          # Spotify downloader (FLAC via SpotiDownloader)
│   ├── search.py           # Amazon Music + Spotify search clients
│   ├── qobuz.py            # Qobuz downloader (ISRC-based search)
│   ├── amazon.py           # Amazon Music downloader
│   ├── youtube.py          # YouTube Music downloader (original stream, MP3 only via proxy APIs)
│   ├── metadata.py         # FLAC/Opus/MP3/M4A metadata embedding (mutagen)
│   ├── lyrics.py           # LRCLIB lyrics client
│   ├── musicbrainz.py      # MusicBrainz genre/label/year lookup
│   ├── analysis.py         # Audio analysis (FFprobe)
│   ├── resample.py         # Audio resampling (FFmpeg)
│   ├── filemanager.py      # File listing, metadata reading, batch rename, delete
│   ├── history.py          # Download & operation history (SQLite)
│   ├── downloader.py       # Download orchestrator & queue
│   ├── applemusic.py       # iTunes metadata, album and playlist expansion
│   ├── deezer.py           # Deezer search client + downloader
│   ├── pandora.py          # Pandora downloader
│   ├── soundcloud.py       # SoundCloud search and set expansion
│   ├── proxy_config.py     # Outbound proxy settings
│   └── upstream_proxy_registry.py  # Gateway list load, refresh and cache
├── scripts/
│   └── sync_upstream_proxies.py    # Updates the committed gateway list
├── tests/
│   ├── test_albums.py              # Tidal and Amazon albums
│   ├── test_audio_format.py        # Original audio format, Opus tags
│   ├── test_api.py                 # HTTP API, origin check, settings
│   ├── test_links.py               # Same track on other platforms
│   ├── test_options.py             # Download options, MP3 conversion
│   ├── test_provider_support.py    # Providers, URL parsing, rename
│   ├── test_queue.py               # Download queue
│   ├── test_registry.py            # Gateway list
│   ├── test_search.py              # Search status, retries, multilingual queries
│   ├── download_options.test.js    # Download options dialog
│   ├── frontend_escaping.test.js   # HTML and JavaScript escaping
│   ├── manage_view.test.js         # Library, Analysis, Convert, History, Settings
│   ├── preview_player.test.js      # Audio preview
│   ├── queue_view.test.js          # Queue buttons and messages
│   ├── resolve_view.test.js        # Link view
│   ├── search_status.test.js       # "Not available" line
│   └── search_view.test.js         # Search field and result tabs
├── templates/
│   └── index.html          # Web UI
└── static/
    ├── css/style.css       # Dark theme styles
    └── js/app.js           # Frontend JavaScript
```

## Tests

Importing `app.py` starts the provider clients. A plain test run can therefore contact third-party gateways and rewrite `.upstream-proxy-registry.json`. Set both directories to temporary folders to keep the committed file unchanged. The run can still use the network.

```bash
SONGSFETCH_DATA_DIR="$(mktemp -d)" SONGSFETCH_OUTPUT_DIR="$(mktemp -d)" python -m unittest discover -s tests
node --test tests/*.test.js
```

## Limitations

### Links to Other Platforms

SongLink closed its public API on 31 July 2026. The app now compares the tracks itself. It accepts an equal ISRC. Without one, the title, the version, the language and the guests must agree, the artists must fit, and the length may differ by 3 seconds at most. If several versions with different singers fit, it shows no link. These rules avoid wrong songs, but they are not perfect: the same singer can record a film song in several languages.

- **Open link** can find Deezer, Spotify and Apple Music links. YouTube Music shows as available without a link, because the app finds the song at download time.
- A Deezer link needs an ISRC in regions where the Deezer search is closed.
- Tidal and Amazon Music links appear only when you paste them.
- Amazon Music pages show no track length. The app finds no other links for these tracks, and it cannot detect a preview or a wrong YouTube video by its length.
- A Qobuz link works only when Qobuz gives the track data.
- When Spotify does not answer, the app stops asking it for 5 minutes.
- Tidal and Amazon albums have no year, so their folder has no year. When guests follow the album artist, only the album artist is in the artist tag. Compilations keep all names.

### Search Sources

- Amazon Music search does not work, because Amazon removed a field from its public configuration.
- Deezer search returns no tracks in regions where Deezer is closed.

The search page names a service when all its searches failed.

### Apple Music Download

Apple Music is not supported as a download source. The public iTunes API only provides 30-second preview clips; full-length tracks are FairPlay DRM-encrypted and can only be decrypted inside Apple's own authenticated clients. There is no valid approach to downloading full tracks via any public API.

Apple Music search results and links continue to work for metadata. When a track is found via iTunes search or an Apple Music URL is pasted, the download will automatically fall through to the next available source. This is often a YouTube Music search by title and artist.

## Media Server Integration

MusicSearch is designed to work seamlessly with Navidrome and Lidarr:

- **Navidrome**: Downloaded tracks appear in your library after a scan. The rich metadata embedding ensures proper artist/album/track organization.
- **Lidarr**: Lidarr can monitor your download folder and automatically organize tracks. The embedded metadata (ISRC, genre, year) helps with identification.

Point your media server to the same download directory configured in MusicSearch settings.

## License

MIT
