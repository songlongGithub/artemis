"""Race coverage for reservation custody across worker and daemon startup."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest
import psutil

from artemis.runtime import device_lock
from artemis.runtime.device_lock import DeviceBusyError, DeviceExecutionLock


@pytest.fixture(autouse=True)
def isolated_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(device_lock, "get_temp_dir", lambda _: tmp_path)


@pytest.mark.parametrize("startup", [True, False])
def test_cleanup_cannot_delete_a_concurrently_transferred_ticket(monkeypatch, startup):
    ticket = DeviceExecutionLock.reserve(device_id="phone")
    reading = threading.Event()
    finish_read = threading.Event()
    transferred = threading.Event()
    results = []
    original = DeviceExecutionLock._owner_is_alive

    def probe(owner):
        if threading.current_thread().name == "cleanup":
            reading.set()
            assert finish_read.wait(5)
        return original(owner)

    monkeypatch.setattr(DeviceExecutionLock, "_owner_is_alive", staticmethod(probe))
    cleaner = DeviceExecutionLock("other")
    reap = (
        DeviceExecutionLock.cleanup_stale_locks if startup else cleaner._remove_stale_queue_entries
    )
    cleanup = threading.Thread(target=lambda: results.append(reap()), name="cleanup")
    cleanup.start()
    assert reading.wait(5)

    def transfer():
        results.append(
            DeviceExecutionLock.transfer_reservation(ticket, os.getpid(), device_id="phone")
        )
        transferred.set()

    writer = threading.Thread(target=transfer)
    writer.start()
    try:
        assert not transferred.wait(0.1), "transfer must wait for the stale scan transaction"
    finally:
        finish_read.set()
        cleanup.join(5)
        writer.join(5)
    assert results == [0, True]
    worker = DeviceExecutionLock("phone", queue_ticket=ticket)
    worker.acquire(blocking=False)
    worker.release()


def test_cross_process_cleanup_and_handoff_use_the_same_guard(tmp_path):
    ticket = DeviceExecutionLock.reserve(device_id="phone")
    ready, finish = tmp_path / "ready", tmp_path / "finish"
    script = r"""
import sys, time
from pathlib import Path
from artemis.runtime import device_lock as d
root = Path(sys.argv[1])
d.get_temp_dir = lambda _: root
original = d.DeviceExecutionLock._owner_is_alive
def probe(owner):
    (root / 'ready').touch()
    deadline = time.monotonic() + 8
    while not (root / 'finish').exists():
        if time.monotonic() > deadline: raise TimeoutError('parent did not release scan')
        time.sleep(.01)
    return original(owner)
d.DeviceExecutionLock._owner_is_alive = staticmethod(probe)
assert d.DeviceExecutionLock.cleanup_stale_locks() == 0
"""
    with subprocess.Popen([sys.executable, "-c", script, str(tmp_path)]) as child:
        import time

        deadline = time.monotonic() + 8
        while not ready.exists():
            assert child.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.01)
        done = threading.Event()
        result = []

        def transfer():
            result.append(
                DeviceExecutionLock.transfer_reservation(ticket, os.getpid(), device_id="phone")
            )
            done.set()

        thread = threading.Thread(target=transfer)
        thread.start()
        try:
            assert not done.wait(0.15)
        finally:
            finish.touch()
            thread.join(8)
            assert child.wait(timeout=8) == 0
        assert result == [True]
    worker = DeviceExecutionLock("phone", queue_ticket=ticket)
    worker.acquire(blocking=False)
    worker.release()


def test_late_transfer_does_not_overwrite_a_claimed_device():
    ticket = DeviceExecutionLock.reserve()
    worker = DeviceExecutionLock("leased-endpoint:1234", queue_ticket=ticket, session_id="s")
    path = worker._claim_or_create_queue_ticket()
    assert DeviceExecutionLock.transfer_reservation(ticket, os.getpid(), session_id="s")
    assert json.loads(path.read_text())["device_id"] == "leased-endpoint:1234"
    assert not DeviceExecutionLock.transfer_reservation(ticket, os.getpid(), session_id="other")


def test_late_transfer_recognizes_worker_that_already_acquired():
    ticket = DeviceExecutionLock.reserve(device_id="phone", session_id="s")
    worker = DeviceExecutionLock("phone", queue_ticket=ticket, session_id="s")
    worker.acquire(blocking=False)
    try:
        assert DeviceExecutionLock.transfer_reservation(
            ticket, os.getpid(), device_id="phone", session_id="s"
        )
        assert not DeviceExecutionLock.transfer_reservation(
            ticket, os.getpid(), device_id="phone", session_id="other"
        )
    finally:
        worker.release()


def test_cancelled_ticket_is_never_resurrected_by_transfer_or_claim():
    ticket = DeviceExecutionLock.reserve(device_id="phone")
    assert DeviceExecutionLock.cancel_reservation(ticket)
    assert not DeviceExecutionLock.transfer_reservation(ticket, os.getpid(), device_id="phone")
    worker = DeviceExecutionLock("phone", queue_ticket=ticket)
    with pytest.raises(DeviceBusyError, match="cancelled or expired"):
        worker.acquire(blocking=False)
    assert not list(worker.queue_dir.glob("*.wait"))


def test_access_denied_does_not_reap_legacy_live_owner(monkeypatch):
    ticket = DeviceExecutionLock.reserve(device_id="phone")
    path = next(device_lock.get_temp_dir("device-locks").glob("*.queue/*.wait"))
    payload = json.loads(path.read_text())
    payload["process_created_at"] = 0
    path.write_text(json.dumps(payload))
    monkeypatch.setattr(psutil, "Process", lambda _: (_ for _ in ()).throw(psutil.AccessDenied()))
    assert DeviceExecutionLock.cleanup_stale_locks() == 0
    assert path.exists()


def test_claim_cannot_steal_a_ticket_claimed_by_another_worker():
    ticket = DeviceExecutionLock.reserve(device_id="phone")
    worker = DeviceExecutionLock("phone", queue_ticket=ticket)
    path = worker._claim_or_create_queue_ticket()
    payload = json.loads(path.read_text())
    payload["pid"] = os.getpid() + 100000
    path.write_text(json.dumps(payload))
    with pytest.raises(DeviceBusyError, match="another worker"):
        worker.acquire(blocking=False)
    assert json.loads(path.read_text())["pid"] == payload["pid"]
