# Source list

Tidal, Qobuz, Amazon Music and Deezer downloads use third-party gateways. Their addresses are in `.upstream-proxy-registry.json`. The application reads this file at the start.

The addresses come from the public registry of [SpotiFLAC](https://github.com/BartolomeoRusso9/SpotiFLAC-Module-Version).

## How the list is updated

- **In the application:** select **Refresh source list** in the settings, or call `POST /api/proxies/refresh`. The new addresses apply immediately. If the update fails, the application shows an error and keeps the old list.
- **In the repository:** the workflow `sync-upstream-proxies.yml` checks the registry every 20 minutes and commits changes.

The committed file is the start copy. With `SONGSFETCH_DATA_DIR`, the application writes updates to that folder and does not change the committed file. It always uses the newer copy. The fallback addresses always come from the committed file.

## Webhooks

### Update the application

`POST /webhooks/spotiflac-proxies` receives a GitHub webhook and updates the list.

| Variable | Description |
|----------|-------------|
| `SPOTIFLAC_WEBHOOK_SECRET` | Shared secret. If it is set, the application checks the `X-Hub-Signature-256` header. |

### Start the repository workflow

`POST /webhooks/spotiflac-dispatch` forwards a webhook to GitHub as a `repository_dispatch` event. This event starts `sync-upstream-proxies.yml`.

| Variable | Description |
|----------|-------------|
| `SPOTIFLAC_DISPATCH_TOKEN` | GitHub token with access to the repository. Without it, the application tries `gh auth token`. |
| `SPOTIFLAC_DISPATCH_TARGET_REPO` | Target repository. The default is `Okami6997/MusicSearch`. |
| `SPOTIFLAC_DISPATCH_EVENT` | Event type. The default is `spotiflac_proxy_update`. |
| `SPOTIFLAC_DISPATCH_WEBHOOK_SECRET` | Shared secret for the signature check. Without it, `SPOTIFLAC_WEBHOOK_SECRET` applies. |

Set a secret for each webhook that the internet can reach.
