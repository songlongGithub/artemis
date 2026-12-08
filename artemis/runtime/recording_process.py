# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Owned recorder processes with bounded logs and actual video readiness."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from artemis.runtime.adb_endpoint import AdbSession, current_adb_endpoint

FIRST_FRAME_MARKER = "ARTEMIS_FIRST_VIDEO_FRAME"
STARTUP_TIMEOUT = 8.0
MAX_LOG_BYTES = 2 * 1024 * 1024
COMPAT_WARNING = (
    "Screenshot recording compatibility mode: video only, up to 2 fps (no audio track)."
)


class RecordingStartupError(RuntimeError):
    """The recorder did not produce a real frame."""


class RecorderProcess:
    def __init__(self, process, output_path: Path, command: list[str]):
        self.process = process
        self.output_path = output_path
        self.log_path = output_path.with_suffix(output_path.suffix + ".recorder.log")
        self.spawned_at = time.time()
        self.first_frame_at: float | None = None
        self.warning: str | None = None
        self.tail: deque[str] = deque(maxlen=40)
        self._log_bytes = 0
        self._ready = asyncio.Event()
        self._stop_lock = asyncio.Lock()
        self._log("spawn " + json.dumps({"pid": process.pid, "command": command}))
        self._collect_task = asyncio.create_task(self._collect())

    def __getattr__(self, name):
        return getattr(self.process, name)

    def _log(self, message: str) -> None:
        line = f"{time.time():.6f} {message.rstrip()}\n"
        self.tail.append(line.rstrip())
        if self._log_bytes < MAX_LOG_BYTES or message.startswith(("exit ", "first_encoded_frame")):
            try:
                with self.log_path.open("a", encoding="utf-8") as log:
                    log.write(line)
                self._log_bytes += len(line.encode())
            except OSError:
                pass  # A log write must not prevent draining recorder pipes.

    async def _drain(self, reader, channel: str) -> None:
        if not isinstance(reader, asyncio.StreamReader):
            return
        # read() also drains lines longer than StreamReader's line limit.
        pending = b""
        while chunk := await reader.read(4096):
            pending += chunk
            while b"\n" in pending or len(pending) >= 8192:
                if b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                else:
                    line, pending = pending[:8192], pending[8192:]
                self._on_line(line.decode(errors="replace"), channel)
        if pending:
            self._on_line(pending.decode(errors="replace"), channel)

    def _on_line(self, line: str, channel: str) -> None:
        self._log(f"{channel}: {line}")
        if line.strip().endswith(FIRST_FRAME_MARKER) and self.first_frame_at is None:
            self.first_frame_at = time.time()
            self._ready.set()

    async def _collect(self) -> None:
        try:
            await asyncio.gather(
                self._drain(self.process.stdout, "stdout"),
                self._drain(self.process.stderr, "stderr"),
                self.process.wait(),
            )
        finally:
            self._log(f"exit code={self.process.returncode} first_frame={self.first_frame_at}")
            self._ready.set()

    async def first_frame(self, timeout: float = STARTUP_TIMEOUT) -> float:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
            if self.first_frame_at is None or self.returncode is not None:
                raise RecordingStartupError("Recorder exited without a live video frame")
            return self.first_frame_at
        except (TimeoutError, RecordingStartupError) as error:
            await self.stop()
            raise RecordingStartupError(
                f"No real video frame within {timeout:.1f}s; exit={self.returncode}; "
                f"log={self.log_path}\n" + "\n".join(self.tail)[-2500:]
            ) from error
        except asyncio.CancelledError:
            await self.stop()
            raise

    async def stop(self) -> None:
        async with self._stop_lock:
            if self.returncode is None:
                try:
                    self.process.send_signal(
                        signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
                    )
                    await asyncio.wait_for(self.process.wait(), 8)
                except (ProcessLookupError, TimeoutError):
                    if self.returncode is None:
                        self.process.terminate()
                        try:
                            await asyncio.wait_for(self.process.wait(), 3)
                        except TimeoutError:
                            self.process.kill()
                            await self.process.wait()
            await self._collect_task


async def spawn_scrcpy(command: list[str]) -> RecorderProcess:
    kwargs = {"stdout": asyncio.subprocess.PIPE, "stderr": asyncio.subprocess.PIPE}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    output = Path(command[command.index("--record") + 1])
    process = await asyncio.create_subprocess_exec(*command, **kwargs)
    return RecorderProcess(process, output, command)


class ScreenshotRecorderProcess(RecorderProcess):
    """Decode real ADB screenshots into a timestamped, low-frame-rate video.

    Shell/sync-only ADB relays do not expose scrcpy sockets. This compatibility
    path keeps static screens recordable without changing device state.
    """

    def __init__(self, process, output_path, command, adb):
        self.adb = adb
        self._stopping = False
        self._first_capture_at: float | None = None
        self._png: bytes | None = None
        self._image_ready = asyncio.Event()
        super().__init__(process, output_path, command)
        self.warning = COMPAT_WARNING
        self._log(self.warning)
        self._capture_task = asyncio.create_task(self._capture())
        self._feed_task = asyncio.create_task(self._feed())

    def _on_line(self, line: str, channel: str) -> None:
        super()._on_line(line, channel)
        if channel == "stdout" and line.startswith("frame="):
            value = line.partition("=")[2].strip()
            if value.isdecimal() and int(value) > 0 and self.first_frame_at is None:
                self.first_frame_at = self._first_capture_at or time.time()
                self._ready.set()
                self._log(
                    f"first_encoded_frame capture_time={self.first_frame_at} ready_time={time.time()}"
                )

    async def _screenshot(self) -> bytes:
        capture = await asyncio.create_subprocess_exec(
            *self.adb,
            "exec-out",
            "screencap",
            "-p",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            png, error = await asyncio.wait_for(capture.communicate(), 5)
        except BaseException:
            if capture.returncode is None:
                capture.kill()
            await capture.communicate()
            raise
        if capture.returncode or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError(
                f"Screenshot capture failed: {error.decode(errors='replace')[-500:]}"
            )
        return png

    async def _capture(self) -> None:
        failures = 0
        try:
            while not self._stopping and self.returncode is None:
                tick = time.monotonic()
                try:
                    png = await self._screenshot()
                except (RuntimeError, OSError, TimeoutError) as error:
                    failures += 1
                    self._log(f"capture retry={failures}/3: {type(error).__name__}: {error}")
                    if "Capture gaps" not in self.warning:
                        self.warning += (
                            " Capture gaps occurred; repeated the last image, see recorder log."
                        )
                    if failures >= 3:
                        raise RecordingStartupError(
                            "Screenshot capture failed three consecutive times"
                        ) from error
                    await asyncio.sleep(0.25)
                    continue
                failures = 0
                self._png = png
                if self._first_capture_at is None:
                    self._first_capture_at = time.time()
                self._image_ready.set()
                await asyncio.sleep(max(0, 0.5 - (time.monotonic() - tick)))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._log(f"capture failed: {type(error).__name__}: {error}")
            self._stopping = True
            self._image_ready.set()

    async def _feed(self) -> None:
        try:
            await self._image_ready.wait()
            while not self._stopping and self.returncode is None:
                tick = time.monotonic()
                # Repeat the latest real image during a bounded ADB retry so
                # the video timeline keeps pace with the task's wall clock.
                self.process.stdin.write(self._png)
                await self.process.stdin.drain()
                await asyncio.sleep(max(0, 0.5 - (time.monotonic() - tick)))
        except asyncio.CancelledError:
            raise
        except (BrokenPipeError, ConnectionResetError) as error:
            self._log(f"encoder input closed: {error}")
        finally:
            self.process.stdin.close()

    async def stop(self) -> None:
        async with self._stop_lock:
            self._stopping = True
            self._capture_task.cancel()
            self._feed_task.cancel()
            await asyncio.gather(self._capture_task, self._feed_task, return_exceptions=True)
            if self.returncode is None:
                self.process.stdin.close()
                try:
                    await asyncio.wait_for(self.process.wait(), 8)
                except TimeoutError:
                    self.process.kill()
                    await self.process.wait()
            await self._collect_task


async def spawn_screenshot_recording(device_id: str, output: Path) -> ScreenshotRecorderProcess:
    from artemis.toolchain import find_ffmpeg

    adb = AdbSession(current_adb_endpoint()).command(["-s", device_id])
    output = output.with_suffix(".compat.mkv")
    command = [
        find_ffmpeg(),
        "-hide_banner",
        "-loglevel",
        "warning",
        "-y",
        "-probesize",
        "32",
        "-analyzeduration",
        "0",
        "-f",
        "image2pipe",
        "-framerate",
        "2",
        "-c:v",
        "png",
        "-use_wallclock_as_timestamps",
        "1",
        "-i",
        "pipe:0",
        "-copyts",
        "-start_at_zero",
        "-fps_mode",
        "vfr",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-vf",
        "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-pix_fmt",
        "yuv420p",
        "-flush_packets",
        "1",
        "-f",
        "matroska",
        "-progress",
        "pipe:1",
        "-stats_period",
        "0.25",
        str(output),
    ]
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    return ScreenshotRecorderProcess(process, output, command, adb)


async def start_recording(
    command: list[str], *, spawn=spawn_scrcpy, prefer_compat: bool = False
) -> RecorderProcess:
    """Try scrcpy once, then the explicit video-only screenshot compatibility path."""
    output = Path(command[command.index("--record") + 1])
    device_id = command[command.index("--serial") + 1]
    failure = ""
    if not prefer_compat:
        try:
            recorder = await spawn(command)
            await recorder.first_frame()
            return recorder
        except (RecordingStartupError, OSError) as error:
            failure = str(error)
    recorder = await spawn_screenshot_recording(device_id, output)
    if failure:
        recorder._log("scrcpy startup failed: " + failure)
        recorder.warning += f" scrcpy log: {output.with_suffix(output.suffix + '.recorder.log')}"
    await recorder.first_frame()
    return recorder
