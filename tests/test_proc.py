"""Cross-platform process helpers and the single-worker guarantee."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

import config
from common import alarm_store
from common.proc import FileLock, LockBusy, pid_alive
from scripts import live_feed, run_worker
from scripts.generate_data import generate_dataset


def test_pid_alive_never_harms_and_detects_dead_processes():
    assert pid_alive(os.getpid())
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert not pid_alive(proc.pid)
    assert not pid_alive(-5)


def test_live_feed_status_cleans_stale_pid_file():
    config.LIVE_PID_FILE.write_text("999999")
    assert live_feed.is_running() is None and not config.LIVE_PID_FILE.exists()
    config.LIVE_PID_FILE.write_text(str(os.getpid()))
    assert live_feed.is_running() == os.getpid()


def test_file_lock_is_exclusive_and_takes_over_stale_locks(tmp_path):
    path = tmp_path / "x.lock"
    with FileLock(path):
        with pytest.raises(LockBusy):
            FileLock(path, timeout_s=0).acquire()
    assert not path.exists()
    path.write_text(json.dumps({"pid": 999999, "ts": time.time()}))  # crashed owner
    with FileLock(path, timeout_s=0):
        assert json.loads(path.read_text())["pid"] == os.getpid()


def test_concurrent_workers_never_double_process():
    truths = generate_dataset(seed=5, n_scenarios=4)
    results: list = []
    threads = [threading.Thread(target=lambda: results.append(run_worker.process_new())) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    batches = [b for r in results for b in r]
    assert len(batches) == len(truths)  # each storm processed exactly once
    assert alarm_store.counts_by_state() == {"processed": sum(t["alarm_count"] for t in truths)}
    assert all(b["raw_alarms"] > 0 for b in batches)


def test_lock_file_without_owner_yet_is_not_stolen(tmp_path):
    """Regression: a lock created a moment ago but not yet written (empty file) is busy, not stale."""
    from common.proc import FileLock, LockBusy
    lock_path = tmp_path / "worker.lock"
    lock_path.write_text("")  # what a competing worker sees between O_EXCL create and its write
    with pytest.raises(LockBusy):
        FileLock(lock_path, timeout_s=0).acquire()
    assert lock_path.exists()
