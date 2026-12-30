# MusicSearch

[![Tests](https://github.com/Okami6997/MusicSearch/actions/workflows/test.yml/badge.svg?event=pull_request)](https://github.com/Okami6997/MusicSearch/actions/workflows/test.yml)
[![Release](https://github.com/Okami6997/MusicSearch/actions/workflows/release.yml/badge.svg)](https://github.com/Okami6997/MusicSearch/actions/workflows/release.yml)
[![Newest version](https://img.shields.io/github/v/release/Okami6997/MusicSearch)](https://github.com/Okami6997/MusicSearch/releases/latest)

MusicSearch is a self-hosted web application that searches several music services at the same time, downloads tracks with complete metadata, and manages the resulting audio files. The files work directly in media servers such as Navidrome.

The web interface uses the name SongsFetch.

![Start page with recent downloads](docs/images/start-page.webp)

## Contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Supported services](#supported-services)
- [Installation](#installation)
- [Configuration](#configuration)
- [Security](#security)
- [Documentation](#documentation)
- [Development](#development)
- [Responsible use](#responsible-use)
- [License](#license)

## Features

**Search**

- One field for titles, artists, ISRC codes and links
- Parallel search on all available services, with results as they arrive
- Filters for services and result types, and separate fields for track, artist and album
- 30-second previews for search results, where Apple Music, Spotify or the result itself has one (not for Amazon Music results)

**Download**

- Automatic change to the next source when a source fails, with a pause for unstable sources. If you select a source for a download, only that source is used
- Lossless audio (FLAC, 16-bit or 24-bit) where the source has it, and the original stream from YouTube and SoundCloud
- Options for each download: source, quality, format (original or MP3 at 320 kbit/s), conversion and tags
- Albums and playlists as one batch, with five parallel downloads and automatic retries
- A length check that rejects preview clips

**Metadata**

- Title, artist, album, track and disc number, year, genre, label, ISRC and cover art
- Synchronised or plain lyrics from LRCLIB, embedded in the file
- FLAC, Opus, MP3 and M4A
- Folder layout `Artist/Album (Year)/01 - Title`. A download of an album puts all tracks under the album artist
- A download never replaces a file. A song that is already in your library in the same format does not get a second copy.

**Library**

- A player for downloaded music on desktop and phone, with lock screen controls
- Search by file name or tag, tag view, and deletion with confirmation
- Batch rename with patterns, which also updates the tags
- Analysis of codec, sample rate, bit depth and channels
- Conversion of sample rate and bit depth, immediately or at a scheduled time

## Screenshots

![Library with a list of downloaded tracks and the music player](docs/images/library.webp)

<img src="docs/images/phone.webp" width="600" alt="The start page and the Library on a phone, each with the music player and the bottom navigation">

## Supported services

| Service | Search | Links | Download |
|---------|--------|-------|----------|
| Spotify | Yes | Track, album, playlist | FLAC |
| Tidal | Yes | Track, album | FLAC |
| Qobuz | Yes | Track, album | FLAC |
| Deezer | Yes | Track, album | FLAC |
| Amazon Music | Not at the moment | Track, album | FLAC or M4A |
| YouTube and YouTube Music | Yes | Track, album, playlist | Original stream |
| SoundCloud | Yes | Track, playlist | Original stream |
| Apple Music | Yes | Track, album, playlist | No, another source is used |
| Pandora | No | Track | Yes |

Lossless downloads use third-party gateways. This project does not control them, and they can change or stop without notice. See [Known limitations](docs/limitations.md).

## Installation

### Docker

The project publishes images for AMD64 and ARM64 on GitHub Container Registry and Docker Hub. Each release publishes one image with these tags:

| Tag | Content |
|-----|---------|
| `latest` | The newest release |
| `1.5.0` | One version (example) |

Create a `docker-compose.yml`:

```yaml
services:
  musicsearch:
    image: ghcr.io/okami6997/musicsearch:latest
    container_name: musicsearch
    ports:
      - "3000:3000"
    volumes:
      - ./music:/music
      - musicsearch-data:/data
    restart: unless-stopped

volumes:
  musicsearch-data:
```

The container does not run as root. On Linux, give its user write access to the music folder. This is necessary one time only. After this step, you need `sudo` to change files in the folder on the host:

```bash
docker compose run --rm --no-deps --user root musicsearch chown songsfetch:songsfetch /music
```

Start the container and open http://localhost:3000:

```bash
docker compose up -d
```

`/music` contains the downloads. `/data` contains the history, the settings, the source list, the download queue and the schedules.

To update, run:

```bash
docker compose pull
docker compose up -d
```

[Deployment](docs/deployment.md) describes local builds, reverse proxies, outbound proxies and the upgrade of old containers.

### From source

Requirements:

- Python 3.12 or 3.13
- FFmpeg
- Node.js (recommended, yt-dlp uses it for YouTube)

```bash
git clone https://github.com/Okami6997/MusicSearch.git
cd MusicSearch
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

With Python 3.12, use `python3.12` in the third command. Open http://localhost:4000. The application accepts connections from the same computer only. To change this, read [Security](#security) first.

## Configuration

### Settings

The web interface saves these settings:

| Setting | Values | Default |
|---------|--------|---------|
| Download folder | Any writable path | `SONGSFETCH_OUTPUT_DIR`, or `~/Music/SongsFetch` |
| Preferred source | Tidal, Spotify, Qobuz, Amazon Music, YouTube Music, Deezer, SoundCloud | Tidal |
| Quality | Lossless (FLAC 16-bit), Hi-Res (FLAC 24-bit) | Lossless |
| Convert lossless files to 192 kHz / 24-bit | On, off | On |
| Embed lyrics | On, off | On |

### Environment variables

| Variable | Description |
|----------|-------------|
| `SONGSFETCH_OUTPUT_DIR` | Default download folder. The folder in the settings has priority. |
| `SONGSFETCH_DATA_DIR` | Folder for the history, the settings, the source list, the download queue and the schedules. The Docker image uses `/data`. |
| `SONGSFETCH_HOST` | Address for `python app.py`. The default is `127.0.0.1`. Docker does not use it. |
| `QOBUZ_AUTH_TOKEN` | Your own Qobuz user token for direct requests. |
| `AMAZON_DEBUG_KEY` | Replaces the built-in value that one Amazon Music gateway needs. |
| `FLASK_DEBUG` | `1` starts `python app.py` in debug mode. The debugger can run code, so use it only on `127.0.0.1`. |

The variables for outbound proxies are in [Deployment](docs/deployment.md#outbound-proxy), and the variables for webhooks are in [Source list](docs/source-list.md#webhooks).

## Security

MusicSearch has no login. Each person who can reach the port can search, download, rename and delete files.

- Do not expose the application to the internet. Use a VPN, or a reverse proxy with authentication.
- The Docker example publishes port 3000 on all network interfaces. Use `127.0.0.1:3000:3000` to limit it to the host.
- The application refuses write requests and socket connections from other origins. It does not protect against DNS rebinding.
- A reverse proxy must pass the original host name and the protocol. See [Deployment](docs/deployment.md#reverse-proxy).

## Documentation

- [Deployment](docs/deployment.md): builds, reverse proxies, outbound proxies, upgrades
- [HTTP API](docs/api.md): all routes and the download options
- [Source list](docs/source-list.md): how the gateway addresses stay up to date
- [Known limitations](docs/limitations.md): services, links and matching rules
- [Changelog](CHANGELOG.md)

## Development

```
app.py          HTTP routes and socket events
backend/        Service clients, download queue, metadata, conversion, history
scripts/        Check and update of the source list
static/         Style sheet and browser code (no build step)
templates/      Page template
tests/          Python tests (test_*.py) and browser tests (*.test.js)
docs/           Documentation
```

Run the tests before you open a pull request:

```bash
SONGSFETCH_DATA_DIR="$(mktemp -d)" SONGSFETCH_OUTPUT_DIR="$(mktemp -d)" \
  .venv/bin/python -m unittest discover -s tests
node --test tests/*.test.js
```

For one Python file, add `-p test_queue.py` to the first command. The temporary folders are necessary. An import of `app.py` starts the service clients, which can contact the gateways and update the source list. The test for MP3 conversion needs FFmpeg.

To contribute:

1. Open an issue that describes the problem or the idea.
2. Create a branch and keep the change small.
3. Add or change tests for new behaviour.
4. Open a pull request. The title follows [Conventional Commits](https://www.conventionalcommits.org), for example `fix: open localised Spotify links`. The title becomes the line in the changelog.

### Releases

[release-please](https://github.com/googleapis/release-please) writes the changelog and the version from the pull request titles. Do not change them by hand.

- `fix:` gives a patch version, `feat:` a minor version, and `!` (for example `feat!:`) a major version.
- release-please keeps a release pull request open. Merge it to publish the release.
- A release has the source code and the Docker image as `musicsearch.tar.gz`. It stays a hidden draft until both are ready.
- If the newest release stays a draft after an error, start the workflow **Release** by hand and enter its tag, for example `v1.5.0`. Delete a draft that is older than the newest release.

## Responsible use

MusicSearch is for personal use. You are responsible for compliance with copyright law and with the terms of each service. Support the artists: buy their music, or use a licensed service.

This project is not affiliated with, or endorsed by, any of the services in this document. All names and trademarks belong to their owners.

## License

MusicSearch is available under the [MIT License](LICENSE).
