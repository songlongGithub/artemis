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

"""Run a diagnosis on another ADB server without changing the MCP process."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

from artemis.runtime.adb_endpoint import AdbEndpoint, AdbSession

ADB_CHECK_TIMEOUT_SECONDS = 3.0
WORKER_TIMEOUT_SECONDS = 95.0


def _scoped_guidance(endpoint: AdbEndpoint) -> str:
    return (
        f"Check the requested device with adb -H {endpoint.host} -P {endpoint.port} devices -l. "
        "Keep its ADB Remote lease active if applicable and retry with the same adb_server_port."
    )


def _blocked(
    endpoint: AdbEndpoint, serial: str, probe_device: bool, message: str
) -> dict[str, Any]:
    from mcp_server.tools.diagnose import _probe_unavailable

    return {
        "verdict": "blocked",
        "summary": message,
        "next_steps": [_scoped_guidance(endpoint)],
        "checks": [],
        "host": {},
        "device": None,
        "emulator": None,
        "tasks": {"active": [], "queued": []},
        "credentials": None,
        "device_probe": _probe_unavailable(serial, message) if probe_device else None,
        "fixes_applied": [],
        "logs": {},
        "adb_server": endpoint.to_dict(),
    }


async def _adb_answering(endpoint: AdbEndpoint) -> bool:
    """Check the ADB smart socket without letting the adb client start a server."""
    try:
        async with asyncio.timeout(ADB_CHECK_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
            try:
                writer.write(b"000chost:version")
                await writer.drain()
                version = await reader.readexactly(12)
                return re.fullmatch(rb"OKAY0004[0-9a-fA-F]{4}", version) is not None
            finally:
                writer.close()
    except (OSError, TimeoutError, asyncio.IncompleteReadError):
        return False


async def run_on_adb_server(
    endpoint: AdbEndpoint, serial: str, *, probe_device: bool, verify_credentials: bool
) -> dict[str, Any]:
    if not await _adb_answering(endpoint):
        return _blocked(
            endpoint,
            serial,
            probe_device,
            f"No ADB server answered at {endpoint.host}:{endpoint.port}.",
        )

    # Several dependencies cache settings, adbutils clients, or helper forwards
    # per process. Setting env on the child before imports keeps all of them on
    # the requested instance, even across concurrent MCP requests.
    request = json.dumps(
        {
            "serial": serial,
            "probe_device": probe_device,
            "verify_credentials": verify_credentials,
        }
    ).encode()
    with tempfile.TemporaryDirectory(prefix="artemis-adb-diagnose-") as directory:
        path = Path(directory) / "result.json"
        try:
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "mcp_server.adb_diagnosis",
                str(endpoint.port),
                str(path),
                env=AdbSession(endpoint).environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return _blocked(
                endpoint, serial, probe_device, "Could not start the ADB diagnosis worker."
            )

        try:
            await asyncio.wait_for(worker.communicate(request), timeout=WORKER_TIMEOUT_SECONDS)
        except TimeoutError:
            return _blocked(endpoint, serial, probe_device, "The ADB diagnosis worker timed out.")
        finally:
            if worker.returncode is None:
                try:
                    worker.kill()
                except ProcessLookupError:
                    pass
                await worker.wait()

        try:
            if worker.returncode == 0:
                result = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(result, dict):
                    return result
        except (OSError, ValueError):
            pass
        return _blocked(
            endpoint, serial, probe_device, "The ADB diagnosis worker did not return a report."
        )


async def _run_worker(endpoint: AdbEndpoint, request: dict[str, Any]) -> dict[str, Any]:
    from artemis.config.settings import settings
    from artemis.runtime.helper_manager import helper_manager
    from mcp_server.tools.diagnose import _diagnose

    serial = request["serial"]
    probe_device = request["probe_device"]
    # Reassert the selection after startup configuration has loaded.
    endpoint.apply_to_environment()
    settings.ADB_HOST, settings.ADB_PORT = endpoint.host, endpoint.port
    if not await _adb_answering(endpoint):
        return _blocked(
            endpoint,
            serial,
            probe_device,
            f"No ADB server answered at {endpoint.host}:{endpoint.port}.",
        )
    try:
        result = await _diagnose(
            serial,
            probe_device=probe_device,
            verify_credentials=request["verify_credentials"],
            lock_scope=endpoint.identity,
        )
    finally:
        helper_manager.detach_all()

    result["adb_server"] = endpoint.to_dict()
    if result["verdict"] == "ready":
        result["next_steps"] = ["The requested device is ready on this ADB server."]
    else:
        # A generic repair command can reach default ADB or affect another
        # device. Keep problem summaries and include explicitly scoped guidance.
        result["next_steps"] = [
            step for step in result["next_steps"] if step.startswith(("[REQUIRED]", "[OPTIONAL]"))
        ] + [_scoped_guidance(endpoint)]
        for check in result["checks"]:
            if check["id"] == "android_adb" and "fix" in check:
                check["fix"] = []
        if result["device_probe"] and not result["device_probe"]["ok"]:
            result["device_probe"]["fix"] = [_scoped_guidance(endpoint)]
    return result


def main() -> None:
    port, output = sys.argv[1:]
    endpoint = AdbEndpoint.create("127.0.0.1", int(port))
    result = asyncio.run(_run_worker(endpoint, json.load(sys.stdin)))
    Path(output).write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    main()
