"""Minimal orchestration CLI around restic.

Restic does backup/encryption/dedup itself; this CLI only decides *what*
to back up and *when* local files may be removed. No states are kept here:
delete gating re-checks restic snapshots each run.

Subcommands:
  serve        resident scheduler: run backup/forget/check (and optionally
               prune-local) at env-configured times, in-process, forever.
               Environment stays intact (unlike cron), logs go to stderr
               (container logs), no crontab expressions to maintain.
  backup       restic backup of the shared archive tree (default daily job)
  forget       restic forget + prune under a fixed retention policy
  check        restic check (metadata always, data subset rotating)
  prune-local  unlink local files older than N days that are confirmed
               present in a restic snapshot taken before the cutoff.
               NEVER touches the live opencode.db (rsync delta basis).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

EXCLUDE_DIRS = (".agentsview-partial",)
LIVE_DB_NAMES = {"opencode.db"}
SECONDS_PER_DAY = 86400

# --- resident scheduler defaults (overridable via env, see serve) ---
# Weekday numbering: Monday=0 .. Sunday=6 (Python weekday()).
DEFAULT_BACKUP_TIME = "03:17"
DEFAULT_FORGET_WEEKDAY = 6  # Sunday
DEFAULT_FORGET_TIME = "04:23"
DEFAULT_CHECK_DAY = 1  # day of month
DEFAULT_CHECK_TIME = "05:31"
DEFAULT_PRUNE_TIME = "04:10"  # only if COLD_PRUNE_LOCAL=1
POLL_SECONDS = 20


def state_dir() -> Path:
    """Persistent scheduler state dir (bind-mounted in compose)."""
    return Path(os.environ.get("COLD_STATE_DIR", "/var/lib/cold-archive"))


def state_file() -> Path:
    return state_dir() / "serve-state.json"


def load_state(tz) -> dict[str, datetime]:
    """Load last-run timestamps; corrupt/missing state => empty (safe)."""
    path = state_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, datetime] = {}
    if isinstance(raw, dict):
        for job, value in raw.get("last_run", {}).items():
            try:
                out[job] = datetime.fromisoformat(value).astimezone(tz)
            except (TypeError, ValueError):
                continue
    return out


def save_state(last_run: dict[str, datetime]) -> None:
    """Atomically persist last-run map (tmp + rename); failure is non-fatal."""
    path = state_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"last_run": {k: v.isoformat() for k, v in last_run.items()}}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(
            f"serve: state save failed (continuing in-memory): {exc}",
            file=sys.stderr,
            flush=True,
        )


def run(cmd: list[str], *, dry_run: bool = False) -> int:
    print("+ " + " ".join(cmd), file=sys.stderr, flush=True)
    if dry_run:
        return 0
    return subprocess.run(cmd, check=False).returncode


def repo() -> str:
    return os.environ.get("RESTIC_REPOSITORY", "rclone:dropbox:agentsview-cold")


def archive_dir() -> Path:
    return Path(
        os.environ.get(
            "COLD_ARCHIVE_DIR",
            os.environ.get("AGENTSVIEW_ARCHIVE_DIR", "/opt/agentsview/archive"),
        )
    )


def _restic(*args: str) -> list[str]:
    return ["restic", "-r", repo(), *args]


def cmd_backup(args: argparse.Namespace) -> int:
    root = archive_dir()
    cmd = _restic("backup", "--tag", "agentsview-archive")
    for d in EXCLUDE_DIRS:
        cmd += ["--exclude", f"{root}/{d}"]
    cmd.append(str(root))
    if args.verbose:
        cmd.append("--verbose=2")
    rc = run(cmd, dry_run=args.dry_run)
    if rc == 0 and not args.dry_run and not args.skip_check:
        rc = run(_restic("check"), dry_run=False)
    return rc


def cmd_forget(args: argparse.Namespace) -> int:
    cmd = _restic(
        "forget",
        "--keep-daily",
        str(args.keep_daily),
        "--keep-weekly",
        str(args.keep_weekly),
        "--keep-monthly",
        str(args.keep_monthly),
        "--prune",
    )
    return run(cmd, dry_run=args.dry_run)


def cmd_check(args: argparse.Namespace) -> int:
    cmd = _restic("check")
    if args.subset:
        cmd.append(f"--read-data-subset={args.subset}")
    return run(cmd, dry_run=args.dry_run)


def _snapshot_files() -> set[Path]:
    """All absolute paths present in any restic snapshot (via `ls --json`)."""
    out = subprocess.run(
        _restic("ls", "--json", "latest"), capture_output=True, text=True, check=False
    )
    if out.returncode != 0:
        raise RuntimeError(f"restic ls failed: {out.stderr.strip()}")
    root = archive_dir()
    seen: set[Path] = set()
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        name = obj.get("name")
        if name:
            seen.add(root / name.lstrip("/"))
    return seen


def cmd_prune_local(args: argparse.Namespace) -> int:
    root = archive_dir()
    cutoff = time.time() - args.older_than_days * SECONDS_PER_DAY
    # Gate: file must exist in a restic snapshot taken at/after its mtime.
    try:
        confirmed = _snapshot_files()
    except RuntimeError as exc:
        print(f"prune-local aborted: {exc}", file=sys.stderr)
        return 1
    deleted = skipped = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if any(part in EXCLUDE_DIRS for part in path.relative_to(root).parts):
            skipped += 1
            continue
        if path.name in LIVE_DB_NAMES:
            skipped += 1
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue
        if path not in confirmed:
            skipped += 1
            continue
        print(f"{'would delete' if args.dry_run else 'delete'} {path}")
        if not args.dry_run:
            path.unlink()
        deleted += 1
    print(f"pruned={deleted} skipped={skipped} cutoff_days={args.older_than_days}")
    return 0


def _parse_hm(value: str) -> dtime:
    hh, _, mm = value.partition(":")
    return dtime(int(hh), int(mm))


def _tz() -> ZoneInfo:
    name = os.environ.get("TZ") or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - fall back, never crash scheduler start
        print(f"serve: unknown TZ {name!r}, using UTC", file=sys.stderr, flush=True)
        return ZoneInfo("UTC")


def schedule_config() -> dict:
    """Env-configurable schedule; no crontab expressions."""
    return {
        "tz": _tz(),
        "backup_time": _parse_hm(
            os.environ.get("COLD_BACKUP_TIME", DEFAULT_BACKUP_TIME)
        ),
        "forget_weekday": int(
            os.environ.get("COLD_FORGET_WEEKDAY", DEFAULT_FORGET_WEEKDAY)
        ),
        "forget_time": _parse_hm(
            os.environ.get("COLD_FORGET_TIME", DEFAULT_FORGET_TIME)
        ),
        "check_day": int(os.environ.get("COLD_CHECK_DAY", DEFAULT_CHECK_DAY)),
        "check_time": _parse_hm(os.environ.get("COLD_CHECK_TIME", DEFAULT_CHECK_TIME)),
        "prune_time": _parse_hm(os.environ.get("COLD_PRUNE_TIME", DEFAULT_PRUNE_TIME)),
        "prune_enabled": os.environ.get("COLD_PRUNE_LOCAL", "0") == "1",
        "prune_days": int(os.environ.get("COLD_PRUNE_OLDER_THAN_DAYS", "45")),
    }


def _today_at(now: datetime, t: dtime) -> datetime:
    return now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)


def next_run(cfg: dict, job: str, now: datetime) -> datetime:
    """Next occurrence of *job* strictly after *now* (aware, cfg tz)."""
    candidate = _today_at(now, cfg[f"{job}_time"])
    if job == "backup" or job == "prune":
        if candidate <= now:
            candidate += timedelta(days=1)
    elif job == "forget":
        days_ahead = (cfg["forget_weekday"] - now.weekday()) % 7
        candidate += timedelta(days=days_ahead)
        if candidate <= now:
            candidate += timedelta(days=7)
    elif job == "check":
        if now.day < cfg["check_day"] or (
            now.day == cfg["check_day"] and candidate > now
        ):
            candidate = candidate.replace(day=cfg["check_day"])
        elif now.day == cfg["check_day"] and candidate <= now:
            # this month's slot passed; next month, clamping the day
            y, m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
            import calendar

            day = min(cfg["check_day"], calendar.monthrange(y, m)[1])
            candidate = candidate.replace(year=y, month=m, day=day)
        else:  # now.day > check_day: next month
            y, m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
            import calendar

            day = min(cfg["check_day"], calendar.monthrange(y, m)[1])
            candidate = candidate.replace(year=y, month=m, day=day)
    return candidate


def due_jobs(cfg: dict, now: datetime, last_run: dict[str, datetime]) -> list[str]:
    """Jobs whose slot has passed since last_run (or process start)."""
    jobs = []
    for job in ("backup", "forget", "check", "prune"):
        if job == "prune" and not cfg["prune_enabled"]:
            continue
        slot = _today_at(now, cfg[f"{job}_time"])
        if job == "forget" and now.weekday() != cfg["forget_weekday"]:
            continue
        if job == "check" and now.day != cfg["check_day"]:
            continue
        last = last_run.get(job)
        if now >= slot and (last is None or last < slot):
            jobs.append(job)
    return jobs


def _run_job(job: str, cfg: dict) -> int:
    print(f"serve: running {job} at {datetime.now(cfg['tz']).isoformat()}", flush=True)
    if job == "backup":
        return cmd_backup(
            argparse.Namespace(dry_run=False, skip_check=False, verbose=False)
        )
    if job == "forget":
        return cmd_forget(
            argparse.Namespace(
                keep_daily=7, keep_weekly=4, keep_monthly=12, dry_run=False
            )
        )
    if job == "check":
        return cmd_check(argparse.Namespace(subset="", dry_run=False))
    if job == "prune":
        return cmd_prune_local(
            argparse.Namespace(older_than_days=cfg["prune_days"], dry_run=False)
        )
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = schedule_config()
    tz = cfg["tz"]
    stop = {"flag": False}

    def _handle(signum, frame):  # noqa: ANN001 - signal handler signature
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    print(
        "serve: started "
        f"tz={tz.key} backup={cfg['backup_time']} forget=wd{cfg['forget_weekday']}@{cfg['forget_time']} "
        f"check=day{cfg['check_day']}@{cfg['check_time']} prune={'on@' + str(cfg['prune_time']) if cfg['prune_enabled'] else 'off'} "
        f"archive={archive_dir()} repo={repo()} state={state_dir()}",
        flush=True,
    )
    restored = load_state(tz)
    last_run: dict[str, datetime] = dict(restored)
    if restored:
        print(
            f"serve: restored state from {state_file()}: {sorted(restored)}", flush=True
        )
    if args.run_backup_now or args.run_all_now:
        _run_job("backup", cfg)
        last_run["backup"] = datetime.now(tz)
        save_state(last_run)
    if args.run_all_now:
        for job in ("forget", "check"):
            _run_job(job, cfg)
            last_run[job] = datetime.now(tz)
            save_state(last_run)
    poll = max(1, args.poll_seconds)
    while not stop["flag"]:
        now = datetime.now(tz)
        for job in due_jobs(cfg, now, last_run):
            rc = _run_job(job, cfg)
            last_run[job] = datetime.now(tz)
            save_state(last_run)
            print(f"serve: {job} finished rc={rc}", flush=True)
        # sleep in short slices so SIGTERM is honoured promptly
        slept = 0
        while slept < poll and not stop["flag"]:
            time.sleep(min(1.0, poll - slept))
            slept += 1
    save_state(last_run)
    print("serve: shutting down", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentsview-cold-archive")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("backup", help="restic backup of the shared archive")
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--skip-check", action="store_true")
    b.add_argument("--verbose", action="store_true")
    b.set_defaults(func=cmd_backup)

    f = sub.add_parser("forget", help="apply retention policy and prune repo")
    f.add_argument("--keep-daily", type=int, default=7)
    f.add_argument("--keep-weekly", type=int, default=4)
    f.add_argument("--keep-monthly", type=int, default=12)
    f.add_argument("--dry-run", action="store_true")
    f.set_defaults(func=cmd_forget)

    c = sub.add_parser("check", help="restic repository check")
    c.add_argument("--subset", default="")
    c.add_argument("--dry-run", action="store_true")
    c.set_defaults(func=cmd_check)

    pl = sub.add_parser(
        "prune-local",
        help="unlink confirmed-old local files (never the live opencode.db)",
    )
    pl.add_argument("--older-than-days", type=int, default=45)
    pl.add_argument("--dry-run", action="store_true")
    pl.set_defaults(func=cmd_prune_local)
    s = sub.add_parser(
        "serve",
        help="resident scheduler (foreground; env-configured times, no crontab)",
    )
    s.add_argument("--poll-seconds", type=int, default=POLL_SECONDS)
    s.add_argument(
        "--run-backup-now", action="store_true", help="backup once at startup"
    )
    s.add_argument(
        "--run-all-now", action="store_true", help="backup+forget+check at startup"
    )
    s.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
