"""Recorder readiness and ownership, verified with real child processes."""

import asyncio
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from artemis.runtime.recording_process import (
    FIRST_FRAME_MARKER,
    MAX_LOG_BYTES,
    RecorderProcess,
    RecordingStartupError,
    start_recording,
)


async def child(tmp_path, script):
    command = [sys.executable, "-u", "-c", script]
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    return RecorderProcess(process, tmp_path / "recording.mkv", command)


@pytest.mark.asyncio
async def test_file_open_is_not_a_first_frame_and_timeout_reaps_child(tmp_path):
    recorder = await child(
        tmp_path, "import time; print('INFO: Recording started to matroska file'); time.sleep(60)"
    )
    with pytest.raises(RecordingStartupError, match="No real video frame"):
        await recorder.first_frame(0.1)
    assert recorder.returncode is not None
    assert "Recording started" in recorder.log_path.read_text()
    assert "exit code=" in recorder.log_path.read_text()


@pytest.mark.asyncio
async def test_real_frame_drains_both_pipes_and_bounds_logs(tmp_path):
    recorder = await child(
        tmp_path,
        f"import sys,time; sys.stderr.write('x'*{MAX_LOG_BYTES + 65536}); sys.stderr.flush(); print('{FIRST_FRAME_MARKER}'); time.sleep(60)",
    )
    try:
        ready = await recorder.first_frame(5)
        assert ready >= recorder.spawned_at
        assert recorder.returncode is None
        assert recorder.log_path.stat().st_size < MAX_LOG_BYTES + 20000
    finally:
        await recorder.stop()
    assert recorder._collect_task.done()


@pytest.mark.asyncio
async def test_exit_zero_without_frame_is_failure(tmp_path):
    recorder = await child(tmp_path, "print('Recording started')")
    with pytest.raises(RecordingStartupError):
        await recorder.first_frame(1)
    assert recorder.returncode == 0


@pytest.mark.asyncio
async def test_cancellation_stops_only_owned_process(tmp_path):
    recorder = await child(tmp_path, "import time; time.sleep(60)")
    task = asyncio.create_task(recorder.first_frame())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert recorder.returncode is not None
    assert recorder._collect_task.done()


@pytest.mark.asyncio
async def test_compatibility_path_retains_primary_failure(monkeypatch, tmp_path):
    primary = MagicMock()
    primary.first_frame = AsyncMock(side_effect=RecordingStartupError("missing frame"))
    compat = MagicMock(warning="video only", log_path=tmp_path / "compat.log")
    compat.first_frame = AsyncMock(return_value=123)
    monkeypatch.setattr(
        "artemis.runtime.recording_process.spawn_screenshot_recording",
        AsyncMock(return_value=compat),
    )
    result = await start_recording(
        ["scrcpy", "--serial", "phone", "--record", str(tmp_path / "recording.mkv")],
        spawn=AsyncMock(return_value=primary),
    )
    assert result is compat
    assert "recorder.log" in result.warning
    assert "missing frame" in compat._log.call_args.args[0]


@pytest.mark.asyncio
async def test_transient_screenshot_failure_keeps_encoder_and_timeline_alive(tmp_path, monkeypatch):
    from artemis.runtime.recording_process import ScreenshotRecorderProcess

    calls = 0

    async def screenshot(self):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError("temporary ADB stall")
        return b"\x89PNG\r\n\x1a\nimage"

    monkeypatch.setattr(ScreenshotRecorderProcess, "_screenshot", screenshot)
    command = [
        sys.executable,
        "-u",
        "-c",
        "import sys; sys.stdin.buffer.read(8); print('frame=1',flush=True); sys.stdin.buffer.read()",
    ]
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    recorder = ScreenshotRecorderProcess(process, tmp_path / "compat.mkv", command, ["unused-adb"])
    try:
        await recorder.first_frame(2)
        await asyncio.sleep(1.1)
        assert calls >= 3
        assert recorder.returncode is None
        assert "Capture gaps" in recorder.warning
        assert "TimeoutError" in recorder.log_path.read_text()
    finally:
        await recorder.stop()
    assert recorder._capture_task.done()
    assert recorder._feed_task.done()
    assert recorder.returncode == 0
