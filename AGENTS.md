# agentsview-cold-archive — handoff for coding agents

Read this before touching code, deployment, or scheduling in this repo.
User-facing docs live in `README.md`; deploy values live in `.env.example`
and `compose.yaml`. This file carries only what no file confesses: the
gate invariants, the verification steps, and why past choices were made.

## What this is

Center-side cold backup for the AgentsView raw session archive. A separate
container shares `/opt/agentsview/archive` with the AgentsView stack
(read-write here, `:ro` there) and rests encrypted, deduped snapshots on
Dropbox via restic → `rclone serve restic`. Sibling repos:
`../agentsview-shipper` (pushes sessions here), `../AI-Stacks/agentsview`
(the viewer). Keep `AGENTSVIEW_ARCHIVE_DIR` / `AGENTSVIEW_ARCHIVE_GID`
in sync with that stack.

## Interface map (every file, one line)

| Path | Owns |
|---|---|
| `src/agentsview_cold_archive/cli.py` | The whole CLI: `serve` (resident scheduler), `backup`, `forget`, `check`, `prune-local`; state load/save. Stdlib only — zero third-party runtime deps. |
| `tests/test_cli.py` | Gate, scheduler math, state persistence. |
| `Dockerfile` | `alpine:3.25` + apk `restic rclone python3 py3-pip tzdata`; no cron. |
| `compose.yaml` | Service, mounts, schedule env. Runtime `user:` = `0:${GID}` so pruning can unlink. |
| `.env.example` | Host paths/UID/GID and schedule env defaults (source of truth — do not restate values here). |
| `.github/workflows/docker-publish.yml` | Tag-push CI: dual-arch (amd64/arm64) build → GHCR `:version` + `:latest`; branch/PR builds verify only. |

## Invariants (the gate)

- **Gate before delete.** `prune-local` unlinks a file only when all hold:
  mtime older than cutoff (default 45d), path confirmed in the latest
  restic snapshot, not under `.agentsview-partial`, never the live
  `opencode/opencode.db`. Snapshot listing failure aborts the whole run.
- **The live tree is never deleted by default.** Pruning stays off
  (`COLD_PRUNE_LOCAL=0`) until shadow-validated on the center. Do not flip
  the default, and do not schedule it without an explicit user decision.
- **Never back up AgentsView's own databases** (`sessions.db*`,
  `vectors.db`) or `.agentsview-partial` — they are derived/in-flight,
  not archive input. `EXCLUDE_DIRS` in `cli.py` is the only exclusion list.
- **Secrets stay out of git and out of env-in-compose.** Restic password
  and `rclone.conf` live host-side under `secrets/` (mode 0600), mounted
  read-only at `/run/secrets`. Password loss = repo unrecoverable; that
  warning belongs in `README.md` setup, kept current there.
- **rclone.conf must be writable.** Dropbox tokens expire ~hourly and
  rclone rewrites the config on refresh; it lives on its own rw mount
  (`/run/rclone`), never inside the read-only secrets mount. The restic
  password alone stays read-only.
- **State is advisory.** A missing/corrupt `serve-state.json` falls back
  to in-memory scheduling. Never let state IO raise out of `serve`.

## Why (one line each — change the code only with the reason in hand)

- Restic over plain `rclone copy`: rclone has no delta; restic CDC uploads
  only new chunks, so the single-file `opencode.db` stays cheap to archive.
- Resident `serve` over cron: inherits the container env intact, logs to
  stderr, precise env-configured times. No crontab anywhere — keep it gone.
- Persisted last-run state: a restart must not re-run today's passed slots;
  a missed slot still catches up on the next poll.
- `opencode.db` exemption: it is the shipper's rsync delta basis and
  AgentsView's ingest source; deleting it breaks both until replaced.

## Working steps (each ends at its criterion)

1. **Change CLI/scheduler logic.** Edit `cli.py`; update or add a test in
   `tests/test_cli.py` for the branch you touched. Done when `uv run pytest`
   passes and every touched rule has a test naming it.
2. **Verify.** Run `uv run pytest -q` and `docker compose config --quiet`.
   Done when both are green after your last edit — re-run, never assume.
3. **No Docker on this dev host.** `coder` is not in the `docker` group and
   rootless/BuildKit paths are blocked here. Simulate the image instead:
   Alpine 3.25 rootfs under `unshare --user --map-root-user --mount` +
   `chroot`, `apk add` the Dockerfile package set, `pip3 install`, then run
   the real `serve`/backup/restore against a local restic repo. Done when
   the simulated run prints a clean `check` and a byte-identical restore.
   Never claim a real `docker build` you did not run.
4. **Deploy changes.** Values go in `.env.example`, wiring in `compose.yaml`,
   explanation in `README.md` — one home each. Done when `compose config`
   renders your change and README still describes it truthfully.
5. **Commit.** Conventional Commits, atomic per logical change, explicit
   paths only (never `git add -A`); source only — no `.env`, secrets, logs,
   or `uv.lock` churn from unrelated commands. Done when `git status` is
   clean and each commit reviews at a glance.

## Gotchas

- Weekday numbering is Python's: Monday=0 … Sunday=6 (`COLD_FORGET_WEEKDAY=6`
  means Sunday). Getting this wrong silently moves the weekly prune.
- `serve` polls every 20s and runs a passed slot once, then records it.
  Long backups block the poll loop — expected, not a hang.
- `restic forget` without `--prune` only drops snapshot pointers; reclaim
  needs the prune pass `cmd_forget` already runs.
- The shipper's 30-day incremental window must stay shorter than any
  prune cutoff here; the 45-day default preserves that ordering.
