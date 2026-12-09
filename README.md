# agentsview-cold-archive

Center-side cold backup for the AgentsView raw session archive. Runs as a
separate container sharing the same host archive directory as the
[AgentsView](https://github.com/kenn-io/agentsview) stack
(`/opt/agentsview/archive`, mounted `:ro` there, read-write here).

Restic does the work — AES-256 encrypted, content-defined chunking with
cross-snapshot deduplication — and stores encrypted packs on Dropbox
through rclone's `restic` backend. This repo adds only a thin Python CLI
(in-process scheduler + local-prune gating) and the Alpine image.

```
shipper ──rsync──▶ /opt/agentsview/archive ──restic backup──▶ Dropbox (encrypted repo)
                        ▲ AgentsView reads :ro        └── prune-local (gated, ≥45d, opt-in)
```

## Image

- Base `alpine:3.25` (latest stable): `restic 0.20.0`, `rclone 1.76.0`,
  `python3`, `tzdata`, `ca-certificates` — all from Alpine repos.
- Python CLI (stdlib only, no deps):
  `agentsview-cold-archive serve|backup|forget|check|prune-local`

## Scheduling (`serve`, resident)

The container's default command is the resident Python scheduler
(`serve`). It inherits the full container environment (no cron-style env
loss), logs to stderr (`docker logs`), and exits cleanly on SIGTERM.
Times are env-configured — no crontab expressions:

| Env | Default | Meaning |
|---|---|---|
| `TZ` | `Asia/Shanghai` | Schedule timezone |
| `COLD_BACKUP_TIME` | `03:17` | Daily backup `HH:MM` |
| `COLD_FORGET_WEEKDAY` | `6` | Forget weekday 0=Mon..6=Sun |
| `COLD_FORGET_TIME` | `04:23` | Forget `HH:MM` |
| `COLD_CHECK_DAY` | `1` | Monthly check day-of-month |
| `COLD_CHECK_TIME` | `05:31` | Check `HH:MM` |
| `COLD_PRUNE_LOCAL` | `0` | Set `1` to enable gated local pruning |
| `COLD_PRUNE_TIME` | `04:10` | Prune `HH:MM` (when enabled) |
| `COLD_PRUNE_OLDER_THAN_DAYS` | `45` | Prune age cutoff |

Catch-up: last-run timestamps persist in `/var/lib/cold-archive/serve-state.json`
(bind-mounted from `COLD_STATE_DIR_HOST`, default `/opt/agentsview-cold-archive/state`).
If the container restarts after a slot, a job whose last run is recorded
will not repeat; a missed job runs on the next poll. State writes are
atomic (tmp + rename) and corrupt state falls back to in-memory only.
```sh
docker compose run --rm cold-archive backup
docker compose run --rm cold-archive serve --run-backup-now
```

## One-time setup (on the center)

```sh
# 1. Dropbox app (own App Key to avoid rclone's shared public limit pool)
#    https://www.dropbox.com/developers/apps  → create "Scoped app",
#    grant Files.Content.Read, Files.Content.Write, Sharing.Read.
# 2. rclone config on the host (interactive OAuth once):
rclone config            # remote name: dropbox  (own app_key/app_secret)
# 3. Host dirs, then create the restic repo. NOTE the split: password is
#    read-only; rclone.conf is on its own writable mount (token refresh
#    rewrites it, Dropbox tokens expire ~hourly).
sudo install -d -m 0700 /opt/agentsview-cold-archive/secrets
sudo install -d -o 0 -g 995 -m 0700 /opt/agentsview-cold-archive/rclone
sudo cp ~/.config/rclone/rclone.conf /opt/agentsview-cold-archive/rclone/rclone.conf
printf '%s\n' "$RESTIC_PASSWORD" > /opt/agentsview-cold-archive/secrets/restic-password
chmod 0600 /opt/agentsview-cold-archive/secrets/* /opt/agentsview-cold-archive/rclone/rclone.conf
# Repo location comes from .env RESTIC_REPOSITORY (default below).
# Always include a subpath: bare rclone:dropbox fails on App-folder
# (sandbox) apps because Dropbox rejects root-path operations.
docker compose run --rm --entrypoint restic cold-archive \
  -r "${RESTIC_REPOSITORY:-rclone:dropbox:agentsview-cold}" --password-file /run/secrets/restic-password init
#    ^^^ keep a second copy of the password off-host; loss = repo unrecoverable.
```

## Deploy

Images are published to GHCR by CI
(`.github/workflows/docker-publish.yml`) on tag push: `v0.1.0` builds
`linux/amd64` + `linux/arm64` and tags `ghcr.io/etnperlong/agentsview-cold-archive:0.1.0`
and `:latest`. Pin a version via `COLD_ARCHIVE_IMAGE` in `.env`.

```sh
cp .env.example .env   # set AGENTSVIEW_ARCHIVE_DIR to match AgentsView stack
docker compose pull    # or: docker compose build  (local build)
docker compose up -d
docker compose exec cold-archive agentsview-cold-archive backup --dry-run
docker compose logs -f cold-archive
```

Release: bump `version` in `pyproject.toml`, then `git tag v0.1.0 && git push origin v0.1.0`.

## Local pruning (opt-in, gated)

`prune-local` unlinks local files only when **all** hold: mtime older than
45 days, path present in a confirmed restic snapshot, not under
`.agentsview-partial`, and not the live `opencode/opencode.db` (the shipper's
rsync delta basis and AgentsView's ingest source — deleting it forces a
full re-upload next sync and breaks ingest until replaced). Keep
`COLD_PRUNE_LOCAL=0` (default) until shadow-validated; enable deliberately:

```sh
COLD_PRUNE_LOCAL=1 COLD_PRUNE_OLDER_THAN_DAYS=45
```

AgentsView keeps ingested sessions in its own database when raw files
disappear, so pruned sessions stay browsable; only re-parse/rebuild needs
the Dropbox copy back. Restore:

```sh
restic -r rclone:dropbox:agentsview-cold restore latest --target /restore
```

## Tests

```sh
uv run pytest
```

## License

MIT
