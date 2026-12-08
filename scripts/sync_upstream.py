#!/usr/bin/env python3
"""Merge Google main in an isolated worktree, verify, publish and update deployment."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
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
    "tests/unit/test_sync_upstream.py",
    "tests/unit/test_personal_fork_scripts.py",
    "tests/unit/test_scrcpy_build.py",
    "tests/unit/test_recording_process.py",
    "tests/unit/test_unified_controller_video.py",
    "tests/unit/utils/test_video_manifest.py",
    "tests/unit/admin_console/test_media_recording_lifecycle.py",
    "tests/unit/runtime/test_trace_retention.py",
    "tests/unit/runtime/test_device_lock.py",
    "tests/unit/config/test_optional_llm_roles.py",
    "tests/unit/agents/test_local_model_routing.py",
    "tests/unit/test_llm_gateway.py",
    "tests/unit/agents/test_flash_runner.py",
    "tests/unit/agents/test_flash_runner_ledger.py",
    "tests/unit/agents/flash",
    "tests/unit/mcp/test_diagnose_tool.py",
]


class SyncError(RuntimeError):
    pass


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, timeout=120).strip()


def run(repo: Path, args: list[str], *, env=None, log: Path | None = None) -> None:
    print(f"  {subprocess.list2cmdline(args)}", flush=True)
    if log:
        with log.open("w") as output:
            result = subprocess.run(
                args, cwd=repo, env=env, stdout=output, stderr=subprocess.STDOUT
            )
        if result.returncode:
            print(log.read_text(errors="replace")[-6000:], file=sys.stderr)
    else:
        result = subprocess.run(args, cwd=repo, env=env)
    if result.returncode:
        raise SyncError(f"Exit {result.returncode}: {args[0]}; log: {log or 'console'}")


def clean(repo: Path) -> None:
    if git(repo, "status", "--porcelain"):
        raise SyncError(f"Dirty worktree; preserve local changes first: {repo}")
    for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        if Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise SyncError(f"Finish existing Git operation first: {repo} ({name})")


def ancestor(repo: Path, older: str, newer: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer], timeout=120
    )
    if result.returncode not in (0, 1):
        raise SyncError("Could not check Git ancestry")
    return result.returncode == 0


def endpoint(repo: Path) -> str:
    urls = git(repo, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or git_optional(repo, "remote.origin.mirror") == "true":
        raise SyncError("origin must have exactly one non-mirror push endpoint")
    if git_optional(repo, "remote.origin.push") or git_optional(repo, "push.pushOption"):
        raise SyncError("Unexpected configured push refspec/options; inspect before publishing")
    return urls[0]


def git_optional(repo: Path, key: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "config", "--get-all", key], capture_output=True, text=True
    )
    if result.returncode not in (0, 1):
        raise SyncError(f"Cannot read Git config {key}")
    return result.stdout.strip()


def remote_head(repo: Path, url: str) -> str:
    lines = git(repo, "ls-remote", "--heads", url, "refs/heads/main").splitlines()
    if len(lines) != 1 or lines[0].split()[1] != "refs/heads/main":
        raise SyncError("Cannot uniquely read remote main")
    return lines[0].split()[0]


@contextmanager
def lock(path: Path):
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SyncError(f"Another sync/update is running: {path}") from exc
        yield


def save(path: Path, state: dict, phase: str, **values) -> None:
    state.update(values, phase=phase, updated_at=datetime.now(UTC).isoformat())
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)
    print(f"[{phase}] receipt: {path}", flush=True)


def check_deployment(repo: Path) -> None:
    clean(repo)
    if git(repo, "branch", "--show-current") != "main":
        raise SyncError("Deployment worktree must remain on main")
    if (
        git_optional(repo, "branch.main.remote") != "origin"
        or git_optional(repo, "branch.main.merge") != "refs/heads/main"
    ):
        raise SyncError("main must track origin/main")


def prepare(repo: Path, common: Path, include: str | None) -> tuple[Path, dict]:
    check_deployment(repo)
    push_url = endpoint(repo)
    upstream_url = git(repo, "remote", "get-url", "upstream")
    print(f"origin: {push_url}\nupstream: {upstream_url}", flush=True)
    run(repo, ["git", "fetch", "--no-tags", "origin", "refs/heads/main"])
    origin = git(repo, "rev-parse", "FETCH_HEAD")
    run(repo, ["git", "fetch", "--no-tags", "upstream", "refs/heads/main"])
    upstream = git(repo, "rev-parse", "FETCH_HEAD")
    base = git(repo, "rev-parse", "HEAD")
    if not ancestor(repo, origin, base) and not ancestor(repo, base, origin):
        raise SyncError("Local and origin main diverged; reconcile personal commits first")
    included = git(repo, "rev-parse", "--verify", f"{include}^{{commit}}") if include else base
    if not ancestor(repo, base, included):
        raise SyncError("--include-ref must contain deployment main")
    name = datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    directory = common / "artemis-upstream-sync" / name
    directory.mkdir(parents=True)
    receipt = directory / "state.json"
    worktree = directory / "worktree"
    state = dict(
        schema=1,
        repo=str(repo),
        origin_url=push_url,
        upstream_url=upstream_url,
        original_main=base,
        origin_main=origin,
        upstream_main=upstream,
        include_commit=included,
        branch=f"codex/sync-google-{name}",
        worktree=str(worktree),
        main_promoted=False,
        pushed=False,
        deployed=False,
    )
    save(receipt, state, "preparing")
    run(repo, ["git", "worktree", "add", "-b", state["branch"], str(worktree), base])
    try:
        for label, commit in (("personal", included), ("origin", origin), ("google", upstream)):
            save(receipt, state, f"merging_{label}")
            # Merge preserves all personal commit identities. Conflicts stay here.
            run(worktree, ["git", "merge", "--no-edit", commit])
    except BaseException as exc:
        save(receipt, state, "stopped", error=str(exc))
        print(f"Preserved merge worktree: {worktree}\nResume: --resume {receipt}", file=sys.stderr)
        raise
    save(receipt, state, "prepared", candidate=git(worktree, "rev-parse", "HEAD"))
    return receipt, state


def validate(receipt: Path, state: dict) -> str:
    worktree = Path(state["worktree"])
    clean(worktree)
    for parent in ("include_commit", "origin_main", "upstream_main"):
        if not ancestor(worktree, state[parent], git(worktree, "rev-parse", "HEAD")):
            run(worktree, ["git", "merge", "--no-edit", state[parent]])
    candidate = git(worktree, "rev-parse", "HEAD")
    for parent in ("original_main", "origin_main", "upstream_main", "include_commit"):
        if not ancestor(worktree, state[parent], candidate):
            raise SyncError(f"Candidate lost required history: {parent}")
    save(receipt, state, "validating", candidate=candidate)
    deployment_python = Path(state["repo"]) / ".venv" / "bin" / "python"
    python = str(deployment_python) if deployment_python.is_file() else sys.executable
    environment = {
        **os.environ,
        "UV_PYTHON": python,
        "UV_PROJECT_ENVIRONMENT": str(worktree / ".venv"),
        "ARTEMIS_APP_DIR": str(receipt.parent / "test-runtime"),
        "ARTEMIS_TRACES_DIR": str(receipt.parent / "test-traces"),
        "ARTEMIS_KEEP_DEVICE_AWAKE": "false",
        "ARTEMIS_FLASH_DECISIONS": "0",
        "GOOGLE_API_KEY": "unit-test-only",
        "GEMINI_API_KEY": "unit-test-only",
        "OPENAI_API_KEY": "unit-test-only",
    }
    # Never inherit an external model-config override or production virtualenv.
    for key in list(environment):
        if key.startswith("ARTEMIS_") and (key.endswith("_JSON") or key.endswith("_JSONC")):
            environment.pop(key)
    for key in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "VIRTUAL_ENV"):
        environment.pop(key, None)
    run(
        worktree,
        ["uv", "sync", "--dev", "--locked", "--python", python],
        env=environment,
        log=receipt.parent / "dependencies.log",
    )
    run(
        worktree,
        ["uv", "run", "--locked", "--no-sync", "python", "-m", "pytest", "-q", *TESTS],
        env=environment,
        log=receipt.parent / "validation.log",
    )
    clean(worktree)
    if git(worktree, "rev-parse", "HEAD") != candidate:
        raise SyncError("Candidate changed during validation")
    save(receipt, state, "validated", validated_commit=candidate)
    return candidate


def publish(receipt: Path, state: dict, candidate: str) -> None:
    repo = Path(state["repo"])
    check_deployment(repo)
    if endpoint(repo) != state["origin_url"]:
        raise SyncError("origin push endpoint changed; stopped")
    if git(repo, "remote", "get-url", "upstream") != state["upstream_url"]:
        raise SyncError("upstream endpoint changed; stopped")
    current = git(repo, "rev-parse", "HEAD")
    allowed = {state["original_main"]}
    if state.get("main_promoted"):
        allowed.add(candidate)
    if current not in allowed:
        raise SyncError("Deployment main changed concurrently; stopped")
    actual = remote_head(repo, state["origin_url"])
    if state.get("push_attempted") and actual == candidate:
        save(receipt, state, "pushed", pushed=True)
        return
    if state.get("push_attempted") and not state.get("pushed"):
        raise SyncError("Previous push unconfirmed. Inspect remote; do not replay automatically")
    if actual != state["origin_main"]:
        raise SyncError("Remote main changed during validation; start a new sync")
    clean(Path(state["worktree"]))
    if git(Path(state["worktree"]), "rev-parse", "HEAD") != candidate:
        raise SyncError("Validated worktree changed before promotion")
    save(receipt, state, "promoting")
    run(repo, ["git", "merge", "--ff-only", candidate])
    save(receipt, state, "promoted", main_promoted=True)
    if actual != candidate:
        save(receipt, state, "pushing", push_attempted=True)
        # Ordinary fast-forward push. No tags, force-push, remote config edits or PR.
        try:
            run(
                repo,
                [
                    "git",
                    "push",
                    "--no-follow-tags",
                    "--recurse-submodules=no",
                    "--",
                    "origin",
                    f"{candidate}:refs/heads/main",
                ],
            )
        except SyncError:
            if remote_head(repo, state["origin_url"]) != candidate:
                raise
    if remote_head(repo, state["origin_url"]) != candidate:
        raise SyncError("Remote main does not equal the validated commit")
    save(receipt, state, "pushed", pushed=True)


def execute(args) -> Path:
    repo = Path(args.repo).resolve()
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    receipt = Path(args.resume).resolve() if args.resume else None
    state = None
    with lock(common / "artemis-upstream-sync.lock"):
        try:
            # Use the deploy updater's lock during main/push changes as well.
            update_lock = Path(
                git(
                    repo, "rev-parse", "--path-format=absolute", "--git-path", "artemis-update.lock"
                )
            )
            with lock(update_lock):
                if receipt:
                    state = json.loads(receipt.read_text())
                    if state.get("schema") != 1 or state["repo"] != str(repo):
                        raise SyncError("Receipt belongs to another repository or schema")
                else:
                    receipt, state = prepare(repo, common, args.include_ref)
                if args.prepare_only:
                    print(f"Inspect/resolve in {state['worktree']}; resume with --resume {receipt}")
                    return receipt
                candidate = validate(receipt, state)
                publish(receipt, state, candidate)
            # Child updater acquires its own lock. Keep the sync lock throughout.
            save(receipt, state, "deploying")
            if git(repo, "rev-parse", "HEAD") != candidate:
                raise SyncError("Deployment checkout changed before dependency update")
            run(
                repo,
                ["bash", str(repo / "scripts/update_artemis.sh"), "--expected-head", candidate],
                log=receipt.parent / "deployment.log",
            )
            if git(repo, "rev-parse", "HEAD") != candidate:
                raise SyncError("Remote/main moved during deployment; revalidate before completion")
            save(receipt, state, "complete", deployed=True)
            print(
                f"SUCCESS: main / origin/main / deployment = {candidate}\n"
                "Reload long-lived MCP/daemon when idle to load changed modules.",
                flush=True,
            )
            return receipt
        except BaseException as exc:
            if receipt and state:
                save(receipt, state, "stopped", error=str(exc))
                print(f"STOPPED. Preserved worktree: {state['worktree']}", file=sys.stderr)
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(ROOT), help="Deployment worktree on main")
    parser.add_argument(
        "--include-ref", help="Also integrate a selected personal branch containing main"
    )
    parser.add_argument(
        "--prepare-only", action="store_true", help="Fetch/merge only; do not publish or deploy"
    )
    parser.add_argument(
        "--resume",
        metavar="STATE_JSON",
        help="Continue preserved worktree after resolving conflicts",
    )
    args = parser.parse_args()
    if args.resume and args.include_ref:
        parser.error("--resume cannot be combined with --include-ref")
    try:
        execute(args)
        return 0
    except (SyncError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
