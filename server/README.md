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

## Direct Submission Fast-Path (Feature-Flagged Off by Default)

Direct submission endpoints (`POST /api/v1/submit` and `GET /api/v1/submit/{submission_id}`) are disabled by default (`A4B_SUBMIT_ENABLE=0`), and `server/install.sh` does not install or enable `a4b-submit-flush.timer`.

When enabled (`A4B_SUBMIT_ENABLE=1`, with `A4B_SUBMIT_QUEUE_DB=/var/lib/a4b-submit/submit_queue.sqlite` and `A4B_SUBMIT_REPO_ROOT=<repo-checkout>`):

- **Writable state directory:** `a4b-server.service` keeps `ProtectHome=read-only` while granting `StateDirectory=a4b-submit`, `ReadWritePaths=-/var/lib/a4b-submit`, and `A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite` (matching `a4b-submit-flush.service`'s default `A4B_SUBMIT_QUEUE_DB=/var/lib/a4b-submit/submit_queue.sqlite`). Note that in a `systemctl --user` unit, `StateDirectory=a4b-submit` resolves under the user state directory (`$XDG_STATE_HOME/a4b-submit`), whereas `/var/lib/a4b-submit` must be pre-created once by root (`0700`, owned by the service account) before setting `A4B_SUBMIT_ENABLE=1` in `<service-home>/.config/a4b/deploy.env`; pre-build the registry index (`A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite python -c "from a4b.registry import Registry; Registry.load()"`) so the first `/api/v1/submit` request does not spend ~3 minutes indexing.
- **Process isolation:** The public `a4b-server` process holds zero GitHub repo write credentials (`InaccessiblePaths=` blocks `submit-flush.env` and the flusher repo checkout). It authenticates the caller's `Authorization: Bearer <github_token>` against `https://api.github.com/user` (positive + short negative SHA-256-keyed caches) before reading the request stream, enforces per-account active queue quotas (`429`), accepts up to `5` papers per request, runs gate-parity schema/licence/copied-text/data-source/soft-limit/path-leak checks (`A4B_SUBMIT_FETCH_TEXT=1`, refused if set to `0` without a test provider; licence & source verification on by default) in an isolated temp directory, and writes validated new-paper snapshots (`paper.yaml`, `experiments.yaml`, `claims.yaml`, optional `data.yaml`; `reviews/`, `confirmations/`, `reproductions/` refused) to `submit_queue.sqlite` (`0600`, WAL mode). Clients (`a4b submit-api`) should pass a zero-scope GitHub personal access token (`A4B_SUBMIT_TOKEN`), because the server only verifies identity via `GET /user`.
- **Privileged flusher:** A separate systemd oneshot timer (`server/systemd/a4b-submit-flush.service` and `server/systemd/a4b-submit-flush.timer`, every 5 minutes) invokes `server/flush_submissions.py` under `.flush.lock`. It reconciles every `batched` row independently against `origin/main` blob hashes (`merged`), closed PRs (`rejected`), `A4B_FLUSH_PR_ALERT_S` (default `21600`s / 6h, filing one owner alert issue per stalled open batch PR without contributor text), and `A4B_FLUSH_PR_TIMEOUT_S` (default `86400`s, closing stale open PRs and retrying failed closes via `pending_pr_closes`). It inspects `origin/main` in a single `git cat-file --batch` pass (falling back to `extract_paper_ids_regex` for unparseable legacy `paper.yaml` files), re-verifies SHA-256 hashes and PMCID/PMID/DOI uniqueness, pushes up to 25 submissions over HTTPS via GitHub App installation token (`http.extraheader`) to `bot/batch-merge-submit-<batch_id>` with canonical `A4B-Source-Submit` and `A4B-Submit-Paper: <folder> <uid>` commit trailers, and opens the batch PR (`--create-pr`) using `A4B_APP_ID` + `A4B_APP_PRIVATE_KEY_PATH` (failing loudly if `A4B_FLUSH_GITHUB_TOKEN` is set while `A4B_SUBMIT_ENABLE=1`; App installation permissions required: `Contents: write`, `Pull requests: write`, and `Issues: write` for `90.5b` stalled-batch owner alerts).
- **Repository & registry index sync:** `server/systemd/a4b-repo-sync.service` and `server/systemd/a4b-repo-sync.timer` (every 5 minutes, not installed by `server/install.sh`) invoke `server/sync_repo.py` under `<git-dir>/a4b-repo-sync.lock` with `ProtectHome=read-only`, `ReadWritePaths=%h/a4b-repo -/var/lib/a4b-submit`, and `InaccessiblePaths=-%h/.config/a4b/submit-flush.env -%h/a4b-submit/repo -%h/.git-credentials -%h/.ssh` (`A4B_SUBMIT_REPO_ROOT` in `a4b-server.service` must equal `A4B_SYNC_REPO_ROOT`). It cleans stale `.registry_sync_*` staging directories, verifies a clean `main` checkout, reads `<git-dir>/a4b-repo-sync-pending.json` before merging, disables local git hooks and fsmonitor (`-c core.hooksPath=/dev/null -c core.fsmonitor=false`), runs `git fetch --prune --no-tags origin` and `git merge --ff-only refs/remotes/origin/main`, and checks post-merge `HEAD == refs/remotes/origin/main` as a rewind guard (failing loudly if dirty, diverged, rewound, or if `pending.json` is corrupt/symlinked). It rebuilds `/var/lib/a4b-submit/registry_v1.sqlite` only when `HEAD:registry` changed, the index is missing, a prior rebuild is pending in `pending.json`, or SQLite verification (`PRAGMA quick_check`, required `a4b.registry` tables matching `verify_index_file`, and `meta['snapshot_sha256_format']` vs `compute_v1_index_plan`) detects staleness or corruption, running `<deploy_root>/current/venv/bin/python -P` strictly against the deployed `a4b` package (never falling back to `repo_root/src`) into a `0700` staging directory + `os.replace` before clearing `pending.json`.
- **Reverse proxy limits:** `server/nginx/a4b-rate-limit.conf` defines `a4b_submit_per_ip` (`1r/s`, burst 5) and `location ^~ /api/v1/submit` raises `client_max_body_size 2m;` and `proxy_read_timeout 120s;` strictly for `/api/v1/submit` while keeping the `64k` / `30s` defaults everywhere else.

## Incremental Local Updates

`server/incremental_update.py` applies data-only git deltas (`papers/`, `reviews/`, and `trusted_verifications/`) in `O(delta)` time to persistent WAL-mode stores (`incremental_map.sqlite`, `incremental_reviews.sqlite`, and `map_layout.sqlite` plus `tiles/`) inside `<state-dir>` (default `<deploy-root>/incremental_state`), tracks `last_applied_commit` in `incremental_state.json`, and snapshots WAL-consistent read copies (SQLite backup API + `.tmp` + `os.replace`) into generation-stamped release directories (`<deploy-root>/releases/<short_sha>-<gen>/`).

- **Single-owner contract:** `incremental_update.py` acquires the same `<deploy-root>/.deploy.lock` as `server/deploy_site.py` and `server/build_local_site.py`. Disable `a4b-deploy.timer` and `a4b-local-build.timer` before enabling `a4b-incremental-update.timer` so only one updater flips `<deploy-root>/current`.
- **Fail-closed fallback:** Before flipping `current`, smoke validation checks SHA-256 sidecars, required tables, non-empty counts, forbidden claim columns, `PRAGMA quick_check`, zero `pending_tiles`, and tile file integrity. If non-data files changed (code, registry, schemas, etc.), history diverged, or `--force-full` is passed, it records `fallback_full_build_required` and exits non-zero unless `--allow-full-fallback` is specified to delegate to `build_local_site.py`.
- **Systemd units:** `server/systemd/a4b-incremental-update.service` (`MemoryMax=4G`, `TimeoutStartSec=300`) and `server/systemd/a4b-incremental-update.timer` (every 3 minutes, `Persistent=true`). Pass `--no-restart` when running manually without restarting `a4b-server.service`.

## Local Cached Builds

`server/build_local_site.py` (driven by `server/systemd/a4b-local-build.service` / `a4b-local-build.timer`, `TimeoutStartSec=7200`, per-step timeout `5400`s) builds releases directly from a local git checkout under the shared `<deploy-root>/.deploy.lock`:

- **Build cache (`--cache-dir` / `A4B_BUILD_CACHE_DIR`):** Passes `--cache-dir` to `a4b export-site-data` (refusing symlinks and creating the directory with `0700` if absent). `a4b-local-build.service` sets `A4B_BUILD_CACHE_DIR=%h/a4b-site/build-cache` (already writable under `ReadWritePaths=%h/a4b-site`).
- **Prebuilt FTS5 index (`map/a4b_map_fts.sqlite`):** After `export-site-data` and `web/build.py`, builds and validates `map/a4b_map_fts.sqlite` (`--fts-timeout`, default `1200`s) via `a4b.server.fts` using the reusable server venv (`current/venv/bin/python`) when present so `a4b.server`'s `fastapi`/`uvicorn` imports resolve (falling back to `--python` only when `--skip-venv-link` is used). Failures abort the build unless `--skip-fts` is explicitly passed.
