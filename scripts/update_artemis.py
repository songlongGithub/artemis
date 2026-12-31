#!/usr/bin/env python3
"""Fast-forward the tracked branch, reconcile tools, and cache successful checks."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
STATE_SCHEMA = 2
UPDATER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
TESTS = [
    "tests/unit/agents/test_planner_node.py",
    "tests/unit/agents/test_outputter.py",
    "tests/unit/agents/test_outputter_verification_guard.py",
    "tests/unit/test_terra_model.py",
    "tests/unit/runtime/test_queue_handoff.py",
    "tests/unit/runtime/test_daemon_client.py",
    "tests/unit/mcp/test_mcp_tools.py",
    "tests/unit/mcp/test_spawn_watchdog.py",
    "tests/unit/mcp/test_background_task_runner.py",
    "tests/unit/admin_console/test_task_queue_service.py",
    "tests/unit/runtime/test_device_lock.py",
    "tests/unit/runtime/test_helper_manager.py",
    "tests/unit/sdk/test_agent_trace_finalization.py",
    "tests/unit/mcp/test_diagnose_tool.py",
    "tests/unit/config/test_optional_llm_roles.py",
    "tests/unit/agents/test_local_model_routing.py",
    "tests/unit/test_personal_fork_scripts.py",
    "tests/unit/test_scrcpy_build.py",
    "tests/unit/test_recording_process.py",
    "tests/unit/test_unified_controller_video.py",
    "tests/unit/utils/test_video_manifest.py",
    "tests/unit/admin_console/test_media_recording_lifecycle.py",
    "tests/unit/runtime/test_trace_retention.py",
]


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def read_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, **value) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"schema": STATE_SCHEMA, **value}, indent=2) + "\n")
    temporary.replace(path)


def file_identity(path: Path) -> dict | None:
    try:
        stat = path.stat()
        return {
            "path": str(path.resolve()),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "mode": stat.st_mode & 0o777,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    except FileNotFoundError:
        return None


def validation_key() -> str:
    """Bind a pass to code, config, interpreter and reconciled distributions.

    No secret values or file contents are persisted; only the final digest is.
    Installation metadata includes timestamps so a same-version reinstall also
    invalidates the cache. Bytecode and test caches are deliberately excluded.
    """
    environment = Path(os.environ.get("UV_PROJECT_ENVIRONMENT", ROOT / ".venv")).expanduser()
    if not environment.is_absolute():
        environment = ROOT / environment
    environment = environment.resolve()
    files = [environment / "pyvenv.cfg", environment / "bin/python", ROOT / ".env"]
    for site in sorted(environment.glob("lib/python*/site-packages")):
        files.extend(sorted(site.glob("*.dist-info/METADATA")))
        files.extend(sorted(site.glob("*.dist-info/RECORD")))
        files.extend(sorted(site.glob("*.pth")))
    native = ROOT / ".cache/toolchains/scrcpy-recorder-fix"
    files.extend(
        [
            native / "build-receipt.json",
            native / "bin/scrcpy",
            native / "share/scrcpy/scrcpy-server",
        ]
    )
    for key in ("ARTEMIS_SCRCPY_PATH", "SCRCPY_SERVER_PATH"):
        if path := os.environ.get(key):
            files.append(Path(path))
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required for dependency checks and tests.")
    value = {
        "schema": STATE_SCHEMA,
        "root": str(ROOT),
        "environment_root": str(environment),
        "head": git("rev-parse", "HEAD"),
        "updater_sha256": UPDATER_SHA256,
        "tests": TESTS,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "macos": platform.mac_ver()[0],
        },
        # The tested interpreter is the project environment, not whichever
        # system Python launched this stdlib-only updater. PATH ordering and
        # activation labels likewise do not change resolved tool identities.
        "uv": file_identity(Path(uv)),
        "git": file_identity(Path(shutil.which("git"))),
        "files": [file_identity(p) for p in files],
        "environment": {
            key: os.environ.get(key)
            for key in (
                "PYTHONPATH",
                "PYTHONHOME",
                "ARTEMIS_SCRCPY_PATH",
                "SCRCPY_SERVER_PATH",
                "ARTEMIS_MOCK_DRIVER",
                "PYTEST_ADDOPTS",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
            )
        },
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def require_clean_checkout() -> None:
    if git("status", "--porcelain"):
        raise ValueError(
            "Working tree has local changes. Commit or preserve them before updating; nothing changed."
        )
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        if Path(git("rev-parse", "--git-path", name)).exists():
            raise ValueError("Finish the existing Git operation before updating.")


def update(state_path: Path, expected_head: str | None = None, force_check: bool = False) -> int:
    require_clean_checkout()
    if expected_head is not None and git("rev-parse", "HEAD") != expected_head:
        raise ValueError("Deployment HEAD changed since upstream validation; nothing updated.")
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
    try:
        remote = git("config", "--get", f"branch.{branch}.remote")
        merge_ref = git("config", "--get", f"branch.{branch}.merge")
    except subprocess.CalledProcessError as exc:
        raise ValueError("The current branch must track a remote branch.") from exc
    if not remote or not merge_ref.startswith("refs/heads/"):
        raise ValueError("The current branch must track a remote branch.")
    previous = read_state(state_path)
    # Invalidate even an older matching success before attempting work. Failed
    # syncs, builds, tests and interrupted runs must not inherit that success.
    save_state(state_path, status="pending")
    try:
        print(f"Fetching {remote} {merge_ref}...", flush=True)
        subprocess.run(["git", "fetch", remote, merge_ref], check=True)
        if expected_head is not None and git("rev-parse", "FETCH_HEAD") != expected_head:
            raise ValueError("Remote changed since upstream validation; deployment stopped.")
        subprocess.run(["git", "merge", "--ff-only", "FETCH_HEAD"], check=True)
        key = validation_key()
        cached = (
            not force_check
            and previous.get("schema") == STATE_SCHEMA
            and previous.get("status") == "passed"
            and previous.get("key") == key
        )
        if cached:
            print(
                "Code, environment and scrcpy unchanged; previous validation passed. "
                "Skipping repeated tests, dependency sync and native build checks.",
                flush=True,
            )
            require_clean_checkout()
            if validation_key() != key:
                raise RuntimeError(
                    "Validation inputs changed during cached check; retry the update."
                )
            save_state(
                state_path,
                status="passed",
                key=key,
                checked_at=datetime.now(UTC).isoformat(),
                validated_at=previous.get("validated_at") or previous.get("checked_at"),
            )
            print("Artemis is up to date; verified inputs unchanged.", flush=True)
            return 0
        reason = (
            "forced verification requested"
            if force_check
            else "no matching successful validation (inputs changed, legacy receipt or prior failure)"
        )
        print(f"Validation required: {reason}.", flush=True)
        if not shutil.which("uv"):
            raise RuntimeError("uv is required for dependency checks and tests.")
        # Reconciliation is cheap when unchanged and repairs failed syncs.
        subprocess.run(["uv", "sync", "--dev", "--locked"], check=True)
        subprocess.run(
            [
                "uv",
                "run",
                "--locked",
                "--no-sync",
                "python",
                "scripts/build_scrcpy_recorder_fix.py",
                "--ensure",
                "--activate",
            ],
            check=True,
        )
        require_clean_checkout()
        key = validation_key()
        subprocess.run(
            ["uv", "run", "--locked", "--no-sync", "python", "-m", "pytest", *TESTS],
            check=True,
        )
        # A test must not validate one input and cache a different one.
        if validation_key() != key:
            raise RuntimeError("Validation inputs changed during tests; success was not cached.")
        require_clean_checkout()
        now = datetime.now(UTC).isoformat()
        save_state(
            state_path,
            status="passed",
            key=key,
            checked_at=now,
            validated_at=now,
        )
        print("Artemis tracked branch updated and focused checks passed.", flush=True)
        return 0
    except BaseException:
        save_state(state_path, status="failed")
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-head", help="Deploy only this verified local/remote commit")
    parser.add_argument(
        "--force-check",
        action="store_true",
        help="Reconcile tools and rerun checks even when unchanged",
    )
    args = parser.parse_args()
    os.chdir(ROOT)
    lock_path = Path(git("rev-parse", "--git-path", "artemis-update.lock"))
    state_path = Path(git("rev-parse", "--git-path", "artemis-update-state.json"))
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another Artemis update is running; nothing changed.", file=sys.stderr)
            return 75
        try:
            return update(
                state_path, expected_head=args.expected_head, force_check=args.force_check
            )
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        except subprocess.CalledProcessError as exc:
            return exc.returncode if exc.returncode > 0 else 1
        except KeyboardInterrupt:
            return 130
        except (OSError, RuntimeError) as exc:
            print(exc, file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
