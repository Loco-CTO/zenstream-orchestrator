<div align="center">
  <a href="./assets/icons/icon.png">
    <img src="./assets/icons/icon.png" alt="Logo" width="120" height="120">
  </a>
  <h1 align="center">ZenStream Orchestrator</h1>
  <p align="center">
    A backend application server for <a href="https://zenstream.dev/">ZenStream</a>.
    <br />
    <br />
    <a href="https://github.com/Loco-CTO/zenstream-orchestrator/issues">Submit Issues</a>
    ·
    <a href="https://zenstream.dev/download/installer/">Releases</a> · <a href="https://zenstream.dev/docs/">Documentation</a>
  </p>
</div>

<div align="center">

[![GitHub Forks](https://img.shields.io/github/forks/Loco-CTO/zenstream-orchestrator.svg?style=for-the-badge)](https://github.com/Loco-CTO/zenstream-orchestrator)
[![GitHub Stars](https://img.shields.io/github/stars/Loco-CTO/zenstream-orchestrator.svg?style=for-the-badge)](https://github.com/Loco-CTO/zenstream-orchestrator)
[![License](https://img.shields.io/github/license/Loco-CTO/zenstream-orchestrator.svg?style=for-the-badge)](https://github.com/Loco-CTO/zenstream-orchestrator/blob/main/LICENSE)
[![Github Watchers](https://img.shields.io/github/watchers/Loco-CTO/zenstream-orchestrator.svg?style=for-the-badge)](https://github.com/Loco-CTO/zenstream-orchestrator)

</div>

## How it fits together

[Orchestrator](https://github.com/Loco-CTO/zenstream-orchestrator) serves the same library to three ZenStream clients.

- [Web](https://github.com/Loco-CTO/zenstream) runs in your browser and provides the interface and player bundled with Desktop.
- [Mobile](https://github.com/Loco-CTO/zenstream-mobile) supports streaming and offline playback on Android.
- [Desktop](https://github.com/Loco-CTO/zenstream-desktop) runs on Windows with offline downloads, native picture-in-picture and media controls.

## Configuration

Copy `.env.example` to `.env`. The main settings are:

- `SECRET_KEY`: required secret used to protect sessions and credentials.
- `LIBRARY_PATH`: host media directory. Docker mounts it read-only at `/media`.
- `METADATA_PATH`: writable persistent directory for the database and caches. Docker mounts it at `/app/sqlite`.
- `ORCHESTRATOR_HOST` and `ORCHESTRATOR_PORT`: server bind address and port.
- `ZENSTREAM_PUBLIC_WEB_URL` and `CORS_ORIGINS`: optional settings for a separately hosted web client.
- NetEase lyrics are off by default. When enabled, the fallback runs when a client opens Lyrics or saves a music download. The server checks embedded and sidecar lyrics first and sends the artist and track title to NetEase only on a miss. Use **Admin → Providers** to enable it. Explicit legacy settings are preserved.
- [Deezer and UtaiteDB](METADATA.md#optional-artist-artwork) are off by default. Each provider has one switch for all of its capabilities in **Admin → Providers**.
- `ZENSTREAM_UTAITE_METADATA=1` enables optional [UtaiteDB artist aliases and profile links](METADATA.md#optional-utaitedb-artist-enrichment). It is off by default.

Before upgrading, follow [server settings and installation recovery](docs/server-settings.md) to preserve the database, deployment secret and offline identity.

Do not commit `.env` files or credentials. See `.env.example` for the complete list of settings.

## Install ZenStream Server

Start with the [Windows bundles or release Compose file](docs/unified-server.md). Both include the Web player at `/` and administration at `/admin/`.

## Quick start for standalone development

Requires Python 3.14 and FFmpeg/FFprobe. For the administrator dashboard, you also need Node.js 24+ and npm.

Copy `.env.example` to `.env`, replace `SECRET_KEY` with a random secret, and set `METADATA_PATH` to a writable directory. To serve the dashboard from a source checkout, build it before starting the backend:

```sh
npm --prefix frontend ci --ignore-scripts --no-audit --no-fund
npm --prefix frontend run build
```

Create and activate a virtual environment, install the backend dependencies, and start Orchestrator:

```sh
python -m venv .venv
# Activate .venv before running the next two commands.
python -m pip install -r requirements.txt
python orchestrator/init.py
```

With the port from `.env.example`, open the dashboard at `http://127.0.0.1:9088/admin/`. Existing `/web/` links remain available. Administrators can manage [metadata provider keys](METADATA.md#bundled-metadata-plugins) at `/admin/providers/`. Root administrators can review and save [server settings](docs/server-settings.md) at `/admin/settings/`. The backend can run without the frontend build, but `/web/` will return 503 until the dashboard assets are built and the backend is restarted.

## Deployment

For the player, API and dashboard on one origin, use the [unified Compose deployment and upgrade guide](docs/unified-server.md). Existing standalone deployments remain supported.

### Docker for standalone Orchestrator

Copy `.env.example` to `.env`. Set `SECRET_KEY`, an existing host `LIBRARY_PATH`, and a writable `METADATA_PATH`, then run:

```sh
docker compose up -d --build
```

Docker mounts media read-only at `/media` and metadata at `/app/sqlite`. Add `/media` (or a child directory) as the library path in the administrator dashboard. The dashboard is available at `http://localhost:9088/admin/` by default. Use `docker compose logs -f orchestrator` to view startup output and `docker compose down` to stop the service without deleting the host directories.

### Native

Use the Quick start setup to run the Orchestrator directly on the host. Native libraries use their host filesystem paths.

### First run

1. Start the Orchestrator with Docker or the native Quick start setup.
2. Open `/web/` locally or over HTTPS. Fresh servers open the setup guide.
3. Read `.zenstream-setup-code` from the server metadata directory (the host `METADATA_PATH` for Docker). Enter the code and choose your root administrator name and password. The code expires after 15 minutes. Restart the unclaimed server to replace an expired code.
4. Add a library and select **Finish setup**. Use `/media` for Docker and the actual host path for a native run.
5. Connect Web, Mobile and Desktop to the same Orchestrator server. In Desktop, enter the server address and select **Connect**.

### Windows launcher

The Windows x64 launcher starts Orchestrator, administration and the Web player together. An optional native client is available as the [Desktop player](https://zenstream.dev/docs/desktop/). Download the [installer](https://zenstream.dev/download/installer/) or [portable executable](https://zenstream.dev/download/portable/).

On a new Windows profile, complete setup in the launcher. Confirm the data folder and connection settings, start the server, create your root administrator or enter the existing administrator sign-in, then connect your first media folder. The launcher queues a library scan and offers to open the dashboard when setup finishes. The installer's **Open first-run configuration** option opens this guide for new profiles and the Configuration tab for existing profiles.

Use the launcher's Configuration tab to set the server host and port, public web URL, metadata path, and secret key. The launcher opens `http://127.0.0.1:9088/admin/` by default. Sign-in leads to the central dashboard. Use the Logs tab when the backend needs attention.

Use **Admin → Providers** for lyrics. Leave the launcher override blank for server management. Existing explicit 0/1 overrides are retained.

To build the launcher from Windows with Node.js 24 and Python 3.14:

```powershell
./scripts/build-windows.ps1 -PythonExecutable python
```

The installer, portable executable, and `SHA256SUMS.txt` are written to `launcher/release/`.

### Search indexing and referrers

On Docker and Windows, the Orchestrator sets `X-Robots-Tag: noindex, nofollow, noarchive, nosnippet, noimageindex` and `Referrer-Policy: no-referrer` on HTTP responses by default. The policy covers the dashboard and its assets, Swagger and ReDoc, account and administrator endpoints, artwork, and media streams and downloads, including redirects and HTTP errors. The policy adds response headers without changing authentication, CORS, range delivery, or cache validators. Browser authentication uses `Origin` and cookies or authorization tokens, and integrations continue to use their existing credentials.

Keep crawler access to public responses open in `robots.txt` so compliant engines can discover the directives. Proxies should preserve the headers when forwarding or caching the responses. Responses generated by external proxies, upstream media hosts, or the HTTP server before dispatch to the application are outside this policy. Previously indexed URLs may remain visible until recrawled. Authentication and access grants protect private content, and browser referrer suppression cannot prevent URLs from being explicitly shared or recorded in logs. See [Google's noindex guidance](https://developers.google.com/search/docs/crawling-indexing/block-indexing).

## Development checks

Run the Python tests from the repository root:

```sh
python -m unittest discover -s orchestrator/test -p '*_test.py'
python -m unittest discover -s tests -p 'test*.py'
```

Run the launcher tests from `launcher/`:

```sh
npm ci
npm test
```

## Developer documentation

- [Contributing](CONTRIBUTING.md)
- [Issue and pull request triage](docs/triage.md)

- [Documentation index](docs/README.md)
- [Architecture and ownership](docs/architecture.md)
- [Administrator and launcher interface design](docs/ui-design.md)
- [Catalog scanning](docs/catalog-scanning.md)
- [Accounts and playback access](docs/auth-and-playback.md)
- [Discord webhooks](docs/discord-webhooks.md)
- [Calendar and jobs](docs/calendar.md)
- [Offline access](docs/offline.md)
- [API contracts](contracts/README.md)

## Troubleshooting

- If no media appears, confirm that `LIBRARY_PATH` exists and is readable, the Docker dashboard path is `/media`, and `METADATA_PATH` is writable.
- For web or CORS errors, check `ZENSTREAM_PUBLIC_WEB_URL`, `CORS_ORIGINS`, and the web client's `NEXT_PUBLIC_ZSO_URL`; rebuild the web container after changing its public URL.
- For Android connectivity, use `10.0.2.2:<port>` from an emulator or the host's LAN address from a physical device. Bind the Orchestrator to a reachable address and check the firewall.
- If the launcher does not start, inspect its Logs tab. After moving a portable executable, disable and re-enable Start with Windows.

## Releases

The [Windows installer](https://zenstream.dev/download/installer/) and [portable server](https://zenstream.dev/download/portable/) ship with `SHA256SUMS.txt`. The Windows player has [separate Desktop releases](https://zenstream.dev/download/desktop/).

Run **Version and Release** with **prepare-stable** or **prepare-rc**. Choose the version bump and, for a new RC, its sequence number. The Actions summary links to the draft after the artifacts pass verification.

Edit and save the draft's highlights, upgrade notes, features, fixes, and known issues in GitHub. The generated PR history starts at the previous stable release and appears at the bottom. To publish the reviewed notes and verified artifacts, run **publish-draft** with the draft's tag in `retry_version`. To retry preparation while keeping edits, use the matching prepare action with the same tag.

RCs are GitHub prereleases with Windows artifacts signed when signing is configured. To test a published RC on Windows, use its versioned installer or portable executable. Stable publication checks the recorded `main` and `stable` branch bases before promotion.

To stage the Linux image for a sealed RC, run **Prepare server image** with `publish` enabled on its release-candidate branch. To use the workflow from `main`, also set `draft_tag` to the sealed draft's tag. The workflow builds the exact candidate and its pinned Web revision, exercises them together, and checks the draft seal before pushing the image.

After publication, the workflow updates the `preview` branch to the highest published RC that includes the current `stable` commit and has a higher version. When no RC qualifies, `preview` points to `stable`. Use this workflow-managed branch for source deployments and keep independent changes on a separate branch.

## License

AGPL-3.0-or-later. See [LICENSE](LICENSE).
