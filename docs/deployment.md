# Deployment

## Published images

Each release publishes one image for AMD64 and ARM64 to `ghcr.io/okami6997/musicsearch` and to Docker Hub.

| Tag | Content |
|-----|---------|
| `latest` | The newest release |
| `1.5.0` | One version (example) |

## Install from the tarball

Each [release](https://github.com/Okami6997/MusicSearch/releases/latest) has the file `musicsearch.tar.gz`. It contains the AMD64 image only.

```bash
docker load < musicsearch.tar.gz
```

The image has the name `ghcr.io/okami6997/musicsearch` and the tags `latest` and the version. The compose file in the [README](../README.md#docker) works with it without a change.

## Build the image

Build and start the container from the repository. The second command is necessary on Linux only, one time, because the container does not run as root:

```bash
docker compose build
docker compose run --rm --no-deps --user root songsfetch chown songsfetch:songsfetch /music
docker compose up -d
```

Build for AMD64 and ARM64, and publish the image to a registry:

```bash
docker buildx build --platform linux/amd64,linux/arm64 -t <registry>/musicsearch:latest --push .
```

The `docker-compose.yml` file in the repository uses the container name `songsfetch`, the folder `./music` and the named volume `songsfetch-data`.

## Data

| Path in the container | Content |
|-----------------------|---------|
| `/music` | Downloaded files (`SONGSFETCH_OUTPUT_DIR`) |
| `/data` | History (`history.db`), settings, source list, download queue and schedules (`SONGSFETCH_DATA_DIR`) |

The container runs as the user `songsfetch`, not as root. If you set another user with `user:` in the compose file, use folders for `/music` and `/data` that this user can write to.

Without `SONGSFETCH_DATA_DIR`, the settings, the source list, the download queue and the schedules stay next to `app.py`. The history goes to the first of these folders that is writable: `SONGSFETCH_OUTPUT_DIR`, `~/.songsfetch`, `/tmp/songsfetch`.

## Upgrade a container without a data volume

Old containers kept `/data` inside the container. A new volume starts empty, so copy the data before the upgrade. Keep the copy outside the repository, because the image build includes the files in the repository folder.

```bash
docker compose stop
docker cp songsfetch:/data ../songsfetch-data-backup
docker compose up --no-start --build
docker cp ../songsfetch-data-backup/. songsfetch:/data
docker compose run --rm --no-deps --user root songsfetch chown -R songsfetch:songsfetch /data
docker compose up -d
```

## Reverse proxy

The application compares the origin of each write request with the host name of the request. The proxy must send these headers:

- `Host` or `X-Forwarded-Host` with the original host name and port
- `X-Forwarded-Proto: https`, if the proxy uses HTTPS

Without them, write requests get status 403, or the download progress does not update. The proxy must also support WebSocket connections.

The application has no login, so add authentication in the proxy.

## Outbound proxy

These variables send the requests to the music services, and the downloads of `yt-dlp`, through a proxy such as Cloudflare WARP. The application uses the first variable that is set:

1. `WARP_PROXY`
2. `SONGSFETCH_PROXY`
3. `ALL_PROXY`

HTTP and SOCKS5 addresses are possible, for example `http://127.0.0.1:40000` or `socks5h://127.0.0.1:1080`.

```yaml
    environment:
      - WARP_PROXY=socks5h://warp:1080
```

## Media servers

Use the download folder as the music folder of the media server.

- **Navidrome** shows the files after its next scan. It reads the tags and the embedded lyrics.
- **Lidarr** can watch the folder and sort the files. The ISRC, genre and year tags help it to identify a track.
