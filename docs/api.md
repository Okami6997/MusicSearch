# HTTP API

The web interface uses this API. It has no login and no version number, so it can change between releases.

- Requests with the method POST use a JSON body.
- Errors have a 4xx or 5xx status and the form `{"error": "..."}`.
- The application refuses write requests with an `Origin` header from another host (status 403).

## Search and links

| Method | Route | Parameters | Description |
|--------|-------|------------|-------------|
| GET | `/api/search` | `q`, optional `track`, `artist`, `album`, `sid` | Searches all services for a title, an artist or an ISRC. |
| GET | `/api/search/expand` | `kind`, `source`, `id` | Lists the tracks of an album (`kind=album`) or the albums of an artist (`kind=artist`). Sources for albums: `qobuz`, `itunes`, `spotify`, `amazon`, `youtube`, `deezer`, `tidal`. Sources for artists: `qobuz`, `itunes`. |
| GET | `/api/resolve` | `url` | Gives the track data of a link, and links to the same track on other services. |
| GET | `/api/resolve/album` | `url` | Lists the tracks of an album link. |
| GET | `/api/resolve/playlist` | `url` | Lists the tracks of a playlist link. `notice` has a text if songs can be missing. |
| GET | `/api/availability` | `url` | Shows which services have the track. |
| GET | `/api/song-preview` | `title`, `artist`, optional `album`, `duration_ms`, `isrc`, `url` | Redirects (302) to a 30-second preview of the same recording. A search needs `duration_ms`. A Spotify track link in `url` needs no search. Status 404: no preview. Status 503: a service failed. Status 403: the request comes from another website. |
| GET | `/api/lyrics` | `track`, `artist`, optional `album` | Gets the lyrics from LRCLIB. |
| GET | `/api/musicbrainz` | `isrc` | Gets genre, label and year from MusicBrainz. |

After a text search, `source_status` contains the state of each search: `healthy`, `rate_limited`, `blocked`, `degraded` or `error`.

With the Socket.IO session ID in `sid`, the server also sends partial results. See [Events](#events).

## Downloads

| Method | Route | Body | Description |
|--------|-------|------|-------------|
| POST | `/api/download` | `url`, `isrc`, or `title` and `artist`. Optional: other track data, `source`, `options` | Adds one track to the queue. |
| POST | `/api/download/batch` | `tracks`, optional `options` | Adds several tracks as one batch. |
| POST | `/api/download/album` | `album_id`, `source`, optional `options` | Adds all tracks of an album. |
| POST | `/api/download/playlist` | `url`, `source`, optional `options` | Adds all tracks of a playlist. For Spotify, `notice` has a text if songs can be missing. |

For `/api/download`, a `source` is the only download source that is used. Without it, the application selects the source. For the album and playlist routes, `source` is the catalog that contains the album or playlist:

- Album: `qobuz` (default), `itunes`, `spotify`, `amazon`, `youtube`, `deezer`, `tidal`
- Playlist: `apple_music` (default), `spotify`, `youtube`

The track data are `title`, `artist`, `album`, `album_artist`, `cover_url`, `duration_ms`, `track_number`, `total_tracks`, `disc_number`, `total_discs` and `year`. `album_artist` names the artist folder and the ALBUMARTIST tag. Without it, `artist` is used.

### Options

All fields of `options` are optional.

| Field | Values | Without a value |
|-------|--------|-----------------|
| `source` | `""` (automatic), `tidal`, `spotify`, `qobuz`, `amazon`, `youtube`, `deezer`, `soundcloud` | `/api/download`: the `source` of the request. Other routes: automatic |
| `quality` | `LOSSLESS`, `HI_RES` | From the settings |
| `format` | `original`, `mp3` | `original` |
| `resample` | `true`, `false` (conversion of FLAC files to 192 kHz / 24-bit) | From the settings |
| `lyrics` | `true`, `false` | From the settings |
| `cover` | `true`, `false` | `true` |
| `details` | `true`, `false` (genre, label and year from MusicBrainz) | `true` |

A wrong name or value gives status 400. A completed task can have a text in its `error` field. If a conversion to MP3 or to Hi-Res fails, the application keeps the original file, and `error` contains the reason. If the song is already in your library, `error` is `Already in your library`.

```bash
curl -X POST http://localhost:3000/api/download \
  -H "Content-Type: application/json" \
  -d '{"url": "https://open.spotify.com/track/...", "options": {"format": "mp3"}}'
```

## Queue

| Method | Route | Description |
|--------|-------|-------------|
| GET | `/api/queue` | Lists all tasks with their state. |
| POST | `/api/queue/cancel/<task_id>` | Stops one task. |
| POST | `/api/queue/cancel-all` | Stops all waiting and active tasks and all planned retries. |
| POST | `/api/queue/retry/<task_id>` | Starts a failed or stopped task again. |
| POST | `/api/queue/clear` | Removes finished tasks from the list. |
| GET | `/api/providers/health` | Shows the state, the pause and the last error of each source. |

A restart keeps the waiting and failed tasks. A download that the restart stops starts again. Each such stop counts as one automatic retry.

## Files

| Method | Route | Parameters or body | Description |
|--------|-------|--------------------|-------------|
| GET | `/api/files/list` | `path` | Lists the content of a folder. |
| GET | `/api/files/audio` | `path`, optional `offset`, `limit` | Lists the audio files of a folder and its subfolders, with their tags. |
| GET | `/api/files/search` | `path`, optional `q`, `title`, `artist`, `album`, `album_artist`, `year`, `offset`, `limit` | Searches audio files by name or tag. |
| POST | `/api/files/metadata` | `path` | Reads the tags of one file. |
| GET | `/api/files/stream` | `path` | Sends an audio file of the download folder, with range requests. Other paths give 404. |
| GET | `/api/files/cover` | `path` | Sends the embedded cover (JPEG, PNG or WebP) of an audio file of the download folder. No cover gives 404. |
| POST | `/api/files/rename/preview` | `files`, `format` | Shows the new names. |
| POST | `/api/files/rename` | `files`, `format` | Renames files and updates their tags. |
| POST | `/api/files/delete` | `files` | Deletes audio files. Other file types are refused. |
| GET | `/api/files/album` | `path` | Shows what the deletion of an album folder removes: `path`, `name`, `songs` and `others` (file names) and `folders` (number of subfolders). |
| POST | `/api/files/album/delete` | `path`, `files` (the names from `songs` and `others`) | Deletes these files of an album folder, also the files that are not audio. Other files and subfolders stay. |

`/api/files/audio` and `/api/files/search` also return `library`, the download folder.

An album folder is a folder inside the download folder that has at least one audio file directly in it. It is not a symlink or a hidden folder. Other paths give 404. While a download writes into the folder, the deletion gives 409. The result has `songs` and `others` (number of deleted files), `kept` (number of songs that were not in `files`), `errors` (`path`, `error`) and `folder_removed`.

Both deletions remove a folder that becomes empty, and its empty parents, only inside the download folder. The download folder stays.

## Analysis and conversion

| Method | Route | Body | Description |
|--------|-------|------|-------------|
| POST | `/api/analysis` | `path` | Analyses one file. |
| POST | `/api/analysis/batch` | `paths` | Analyses several files. |
| POST | `/api/resample` | `files`, `sample_rate`, `bit_depth`, optional `delete_original` | Converts files. |
| POST | `/api/resample/info` | `paths` | Gives the sample rate and bit depth of files. |
| GET | `/api/resample/schedule` | | Lists the scheduled conversions. |
| POST | `/api/resample/schedule` | `files`, `run_at` (ISO date and time), `sample_rate`, `bit_depth`, optional `name` | Schedules a conversion. A restart keeps the schedule. A conversion that the restart stops becomes `failed` and does not run again. |
| DELETE | `/api/resample/schedule/<job_id>` | | Removes a scheduled conversion that is not running. |

## History

| Method | Route | Description |
|--------|-------|-------------|
| GET | `/api/history/downloads` | Lists the downloads. With `?existing=1`, lists at most 500 whose file is in the download folder, newest first. |
| POST | `/api/history/downloads/clear` | Clears this list. The files stay. |
| GET | `/api/history/operations` | Lists conversions, analyses and renames. |
| POST | `/api/history/operations/clear` | Clears this list. |
| GET | `/api/history/fetches` | Lists the opened links. |
| POST | `/api/history/fetches/clear` | Clears this list. |

## System

| Method | Route | Description |
|--------|-------|-------------|
| GET | `/api/settings` | Gives the settings, and `source_list_updated_at` (Unix time of the source list, 0 if unknown). |
| POST | `/api/settings` | Changes `output_dir`, `preferred_source`, `quality`, `embed_lyrics` or `auto_resample`. |
| GET | `/api/health` | Health check. Gives `status` and `version`. `version` comes from `version.txt`, or is `unknown`. |
| GET | `/api/check-update` | Compares the version with the newest GitHub release. Gives `current`, `latest`, `update_available`, `published_at` and `url`. On a failure, gives `current`, `update_available: false` and `error`. |
| POST | `/api/proxies/refresh` | Updates the [source list](source-list.md). |
| POST | `/api/proxies/dispatch` | Same as `/api/proxies/refresh`. |
| POST | `/webhooks/spotiflac-proxies` | Webhook that updates the source list. |

## Events

The server sends these Socket.IO events:

| Event | Content |
|-------|---------|
| `search_partial` | Results of one service, for the session that started the search |
| `search_done` | All results at the end of the search |
| `download_progress` | New state of one task |
