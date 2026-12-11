# Lab Server Deployment (Phase 0)

This directory holds the deployment tooling, systemd user units, installer, and nginx template for hosting the compiled `agents4bio.com` bundle directly under an unprivileged Linux service account (no containers).

## Architecture

1. GitHub Actions (`.github/workflows/pages.yml`) builds the static site (`site/`), open-core claims SQLite (`map/a4b_map.sqlite`), and offline wheelhouse (`wheels/`, holding the CI-built `a4b` wheel and hash-locked third-party `a4b[server]` wheels from `requirements/server-lock.txt` for CPython 3.13 `manylinux2014_x86_64`), packs them with `scripts/pack_site_bundle.py`, and uploads `site-bundle.tar.gz` followed by `site-bundle.json` (the commit point) to the rolling `site-latest` GitHub release.
2. On the server, `server/deploy_site.py` polls `site-latest` every 5 minutes via `a4b-deploy.timer`. Because each bundle carries both static site/map assets and the `a4b` wheelhouse, merges to `main` automatically roll out both site content and new `a4b` server code on the next 5-minute deploy tick (while `deploy_site.py`, systemd units, and the host-pinned `server-lock.txt` update only on explicit `install.sh` re-runs):
   - Acquires a non-blocking exclusive lock on `<root>/.deploy.lock`.
   - Fetches and strictly validates `site-bundle.json`.
   - Exits as a no-op if `current` already serves a release matching `build_commit`.
   - Skips any bundle whose `bundle_sha256` already failed live activation and rolled back.
   - Streams `site-bundle.tar.gz` with a 2 GiB cap and verifies its SHA-256 and byte length (waiting up to 2 consecutive mismatches before marking the deploy failed on the 3rd mismatch).
   - Unpacks into `.staging-*` under `releases/`, enforcing member count (`100,000`) and PAX header (`16,384` chars) caps and refusing absolute paths, `..` traversal, symlinks, hardlinks, special files, abnormal permission modes (`mode & 0o7002`), duplicate members, oversize payloads, and members outside `site/`, `map/`, `wheels/`, and `meta/`.
   - Verifies every wheel against `meta/bundle_meta.json`, the bundle's `wheels/requirements-lock.txt`, and (for every third-party wheel other than `a4b-*.whl`) the host-pinned `server-lock.txt` installed by `install.sh` (`--pinned-lock`).
   - Creates `releases/<commit>/venv` and installs `a4b[server]` strictly offline from `wheels/` (`pip install --isolated --no-index --no-deps --only-binary=:all: --require-hashes --find-links`), followed by `pip check`.
   - Runs a read-only smoke check on `site/index.html`, `map/a4b_map.sqlite` (`mode=ro&immutable=1`, checking `meta` and confirming `claims` has no `quote` column), Python `sqlite3` FTS5 support, and starts `a4b.server` (`python -P`) on `127.0.0.1:8091` with `--status-file` and `--limit-concurrency` to verify `GET /health`.
   - Atomically switches `current`, updates `state.json`, restarts `a4b-server.service` on `127.0.0.1:8090` (or the configured `A4B_PORT`), and polls `http://127.0.0.1:<A4B_PORT>/health` for up to 30s before recording `"ok"` in `status.json`. If any step after the switch fails (including `SIGTERM` on timeout), `deploy_site.py` rolls back `current` and `state.json`, removes the failed release directory, restarts and health-checks the previous release, records `"failed"` in `status.json`, and exits non-zero.
   - Keeps the 5 newest good release directories (always preserving the active `current` target and the immediately previous known-good release).
3. `a4b-server.service` runs FastAPI + uvicorn (`python -m a4b.server`) bound strictly to `127.0.0.1:8090` (configurable via `--port` at install time), serving `current/site/` and public `GET /health` behind the admin's nginx (`server/nginx/agents4bio-staging.conf` and `server/nginx/agents4bio-apex.conf`).

## Directory Layout Under `--root`

```text
<deploy-root>/
  .deploy.lock
  current -> releases/<commit12>-<sha8>
  releases/
    <commit12>-<sha8>/
      site/
      map/
      wheels/
      meta/
      venv/
  state.json
  status.json
```

## One-Command Installation (Service Account)

Under `sudo -iu <service-account>`, `XDG_RUNTIME_DIR` may be unset; export it before invoking `install.sh` or `systemctl --user`:

```bash
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
bash server/install.sh \
  --commit <40-hex-commit> \
  --deploy-sha256 <64-hex-sha256> \
  --server-service-sha256 <64-hex-sha256> \
  --deploy-service-sha256 <64-hex-sha256> \
  --deploy-timer-sha256 <64-hex-sha256> \
  --server-lock-sha256 <64-hex-sha256>
```

The server Python installation must include `venv` and `ensurepip` (on Debian 13, install `python3.13-venv`). Pass `--port <N>` (`1024`–`65535`, excluding smoke port `8091`; default `8090`) to override the local serve port; `install.sh` checks that `127.0.0.1:8091` is free and that `127.0.0.1:<port>` is free or already served by an active `a4b-server.service` before enabling units or deploying, and writes `A4B_PORT=<port>` to `<service-home>/.config/a4b/deploy.env`. If you pass a non-default `--port`, also update `proxy_pass http://127.0.0.1:<port>;` in `agents4bio-staging.conf` and `agents4bio-apex.conf` to match (`install.sh` prints a reminder when `A4B_PORT != 8090`).

When running from a local repository checkout:

```bash
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
bash server/install.sh --source-dir .
```

## Reverse Proxy & TLS (Admin)

Send `server/nginx/a4b-rate-limit.conf` (`/etc/nginx/conf.d/a4b-rate-limit.conf`), `server/nginx/agents4bio-staging.conf` (`/etc/nginx/sites-available/agents4bio-staging.conf`), and at apex cutover `server/nginx/agents4bio-apex.conf` (`/etc/nginx/sites-available/agents4bio-apex.conf`) to the server admin. They proxy `staging.agents4bio.com` (with `X-Robots-Tag: noindex, nofollow`) and `agents4bio.com` on IPv4 port 80 to `http://127.0.0.1:8090` (update `proxy_pass` if using a non-default `--port`) with per-IP rate limiting; certificates are provisioned with `certbot --nginx --redirect` once DNS points at the server.

## Manual and Offline Usage

Run an offline deploy from a local bundle directory (containing `site-bundle.json` and `site-bundle.tar.gz`), skipping `systemctl --user restart`:

```bash
python3 -I server/deploy_site.py \
  --source-dir ./bundle_out \
  --root ./deploy_root \
  --pinned-lock ./requirements/server-lock.txt \
  --skip-restart
```

Run the FastAPI server locally against an unpacked bundle directory:

```bash
python -m a4b.server --bundle <bundle-dir> --host 127.0.0.1 --port 8090
```
