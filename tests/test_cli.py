"""Gate logic for prune-local.

The real restic binary is not exercised here; we verify that (a) only
files confirmed in restic `ls` output AND past the age cutoff are
removed, (b) the live opencode.db and .agentsview-partial are never
touched, and (c) argparse defaults wire the right subcommands.
"""

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentsview_cold_archive import cli  # noqa: E402 (late sys.path insert)


def make_tree(tmp_path: Path) -> Path:
    """Create a miniature archive: old+new files, live db, partial dir."""
    root = tmp_path / "archive"
    (root / "machine-a" / "omp").mkdir(parents=True)
    (root / "machine-a" / "opencode").mkdir(parents=True)
    (root / "machine-a" / ".agentsview-partial").mkdir(parents=True)
    old = root / "machine-a" / "omp" / "old.jsonl"
    new = root / "machine-a" / "omp" / "new.jsonl"
    db = root / "machine-a" / "opencode" / "opencode.db"
    partial = root / "machine-a" / ".agentsview-partial" / "inflight.json"
    for p in (old, new, db, partial):
        p.write_text("x")
    now = time.time()
    os.utime(old, (now - 60 * 86400, now - 60 * 86400))  # 60d old
    os.utime(new, (now, now))  # fresh
    os.utime(db, (now - 90 * 86400, now - 90 * 86400))  # 90d old but live
    os.utime(partial, (now - 90 * 86400, now - 90 * 86400))  # old but excluded dir
    return root


def test_prune_local_only_deletes_confirmed_old_files(tmp_path, monkeypatch):
    root = make_tree(tmp_path)
    monkeypatch.setenv("COLD_ARCHIVE_DIR", str(root))

    confirmed = {root / "machine-a/omp/old.jsonl", root / "machine-a/omp/new.jsonl"}
    monkeypatch.setattr(cli, "_snapshot_files", lambda: confirmed)

    args = argparse.Namespace(older_than_days=45, dry_run=False)
    assert cli.cmd_prune_local(args) == 0
    assert not (root / "machine-a/omp/old.jsonl").exists()  # deleted
    assert (root / "machine-a/omp/new.jsonl").exists()  # too new
    assert (root / "machine-a/opencode/opencode.db").exists()  # live db, never
    assert (root / "machine-a/.agentsview-partial/inflight.json").exists()


def test_prune_local_aborts_without_snapshot(tmp_path, monkeypatch):
    root = make_tree(tmp_path)
    monkeypatch.setenv("COLD_ARCHIVE_DIR", str(root))

    def boom():
        raise RuntimeError("restic ls failed: boom")

    monkeypatch.setattr(cli, "_snapshot_files", boom)

    args = argparse.Namespace(older_than_days=45, dry_run=False)
    assert cli.cmd_prune_local(args) == 1
    assert (root / "machine-a/omp/old.jsonl").exists()  # untouched on abort


def test_parser_defaults():
    p = cli.build_parser()
    a = p.parse_args(["backup"])
    assert a.func is cli.cmd_backup and a.dry_run is False
    a = p.parse_args(["prune-local"])
    assert a.func is cli.cmd_prune_local and a.older_than_days == 45
    a = p.parse_args(["forget"])
    assert a.func is cli.cmd_forget and a.keep_daily == 7


def test_excludes_and_live_db_constants():
    assert ".agentsview-partial" in cli.EXCLUDE_DIRS
    assert "opencode.db" in cli.LIVE_DB_NAMES


def _cfg(**over):
    base = {
        "tz": cli.ZoneInfo("UTC"),
        "backup_time": cli._parse_hm("03:17"),
        "forget_weekday": 6,
        "forget_time": cli._parse_hm("04:23"),
        "check_day": 1,
        "check_time": cli._parse_hm("05:31"),
        "prune_time": cli._parse_hm("04:10"),
        "prune_enabled": False,
        "prune_days": 45,
    }
    base.update(over)
    return base


def test_next_run_backup_today_and_tomorrow():
    from datetime import datetime

    cfg = _cfg()
    tz = cfg["tz"]
    before = datetime(2026, 12, 9, 2, 0, tzinfo=tz)
    after = datetime(2026, 12, 9, 4, 0, tzinfo=tz)
    assert cli.next_run(cfg, "backup", before) == datetime(
        2026, 12, 9, 3, 17, tzinfo=tz
    )
    assert cli.next_run(cfg, "backup", after) == datetime(
        2026, 12, 10, 3, 17, tzinfo=tz
    )


def test_next_run_forget_weekday():
    from datetime import datetime

    cfg = _cfg()  # Sunday=6
    tz = cfg["tz"]
    wed = datetime(2026, 12, 9, 2, 0, tzinfo=tz)  # Wed
    assert wed.weekday() == 2
    assert cli.next_run(cfg, "forget", wed) == datetime(2026, 12, 13, 4, 23, tzinfo=tz)
    sun_after = datetime(2026, 12, 13, 5, 0, tzinfo=tz)
    assert cli.next_run(cfg, "forget", sun_after) == datetime(
        2026, 12, 20, 4, 23, tzinfo=tz
    )


def test_next_run_check_month_rollover():
    from datetime import datetime

    cfg = _cfg()
    tz = cfg["tz"]
    mid = datetime(2026, 12, 15, 0, 0, tzinfo=tz)
    assert cli.next_run(cfg, "check", mid) == datetime(2027, 1, 1, 5, 31, tzinfo=tz)
    dec31 = datetime(2026, 12, 31, 23, 0, tzinfo=tz)
    assert cli.next_run(cfg, "check", dec31) == datetime(2027, 1, 1, 5, 31, tzinfo=tz)


def test_due_jobs_respects_last_run_and_prune_gate():
    from datetime import datetime, timedelta

    cfg = _cfg()
    tz = cfg["tz"]
    now = datetime(2026, 12, 9, 4, 0, tzinfo=tz)  # Wed, past 03:17 backup
    assert cli.due_jobs(cfg, now, {}) == ["backup"]
    ran = {"backup": now - timedelta(minutes=20)}
    assert cli.due_jobs(cfg, now, ran) == []
    # prune disabled by default even though 04:10 > now is not yet due either way;
    # after 04:10 prune must stay off unless enabled.
    later = datetime(2026, 12, 9, 5, 0, tzinfo=tz)
    assert "prune" not in cli.due_jobs(cfg, later, {})
    cfg_on = _cfg(prune_enabled=True)
    assert "prune" in cli.due_jobs(cfg_on, later, {"backup": later})


def test_schedule_config_env_override(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    monkeypatch.setenv("COLD_BACKUP_TIME", "01:02")
    monkeypatch.setenv("COLD_PRUNE_LOCAL", "1")
    cfg = cli.schedule_config()
    assert str(cfg["tz"].key) == "Asia/Shanghai"
    assert (cfg["backup_time"].hour, cfg["backup_time"].minute) == (1, 2)
    assert cfg["prune_enabled"] is True


def test_parser_serve_defaults():
    p = cli.build_parser()
    a = p.parse_args(["serve"])
    assert a.func is cli.cmd_serve and a.run_backup_now is False
    a = p.parse_args(["serve", "--run-backup-now", "--poll-seconds", "5"])
    assert a.run_backup_now is True and a.poll_seconds == 5


def test_state_roundtrip_and_restart_no_repeat(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    monkeypatch.setenv("COLD_STATE_DIR", str(tmp_path / "state"))
    tz = cli.ZoneInfo("Asia/Shanghai")
    t0 = datetime(2026, 12, 9, 4, 0, tzinfo=tz)
    cli.save_state({"backup": t0})
    assert cli.state_file().exists()

    restored = cli.load_state(tz)
    assert restored["backup"] == t0

    # Restart at 05:00 same day: backup slot 03:17 already done -> not due.
    cfg = _cfg(tz=tz)
    now = datetime(2026, 12, 9, 5, 0, tzinfo=tz)
    assert cli.due_jobs(cfg, now, restored) == []
    # Next day it is due again.
    tomorrow = now + timedelta(days=1)
    assert "backup" in cli.due_jobs(cfg, tomorrow, restored)


def test_state_corrupt_falls_back_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("COLD_STATE_DIR", str(tmp_path / "state"))
    cli.state_file().parent.mkdir(parents=True, exist_ok=True)
    cli.state_file().write_text("{not json", encoding="utf-8")
    assert cli.load_state(cli.ZoneInfo("UTC")) == {}
    cli.state_file().write_text('{"last_run": {"backup": "bogus"}}', encoding="utf-8")
    assert cli.load_state(cli.ZoneInfo("UTC")) == {}
