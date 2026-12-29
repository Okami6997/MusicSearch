# Source list

Tidal, Qobuz, Amazon Music and Deezer downloads use third-party gateways. Their addresses are in `.upstream-proxy-registry.json`. The application reads this file at the start.

The addresses come from the public registry of [SpotiFLAC](https://github.com/BartolomeoRusso9/SpotiFLAC-Module-Version).

## How the list is updated

- **At the start:** the application gets the list from the registry if its copy is older than 1 hour.
- **When a download starts:** if the list of the download workers is older than 6 hours, the application gets it again in the background. The download does not wait, so it can still use the old list. If this fails, the old list stays. The next try is 30 minutes later at the earliest.
- **By hand:** select **Refresh source list** in the settings, or call `POST /api/proxies/refresh`. The new addresses apply immediately. If the update fails, the application shows an error and keeps the old list.

An answer without addresses is a failed update.

The settings show the time of the last update. Opened links and album or playlist requests can fetch a newer list than the download workers use (up to 6 hours).

The committed file is the start copy. With `SONGSFETCH_DATA_DIR`, the application writes updates to that folder and does not change the committed file. It always uses the newer copy. The fallback addresses always come from the committed file.

In the repository, two workflows use the registry. They do not commit the list.

- `check-source-list.yml` checks the registry once a day. It fails if the list does not open, cannot be decrypted, or has no addresses for Tidal, Qobuz, Amazon Music or Deezer.
  GitHub switches off scheduled workflows in a public repository after 60 days without activity.
- `release.yml` puts the newest list into the Docker image. If the registry is not available, the image gets the committed copy.

## Webhooks

`POST /webhooks/spotiflac-proxies` receives a GitHub webhook and updates the list.

| Variable | Description |
|----------|-------------|
| `SPOTIFLAC_WEBHOOK_SECRET` | Shared secret. If it is set, the application checks the `X-Hub-Signature-256` header. |

Set the secret if the internet can reach the webhook.
