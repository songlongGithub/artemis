"""Integration checks using real local remotes and isolated fake validation tools."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo, message):
    git(repo, "add", ".")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def installation(tmp_path):
    env = dict(os.environ)
    for prefix in ("GIT_", "ARTEMIS_", "UV_", "PYTEST_"):
        for key in list(env):
            if key.startswith(prefix):
                env.pop(key)
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_COMMITTER_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    # Local git operations do not depend on the invoking user's Git identity.
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n name = Test\n email = test@example.invalid\n")
    env["GIT_CONFIG_GLOBAL"] = str(config)
    origin, upstream = tmp_path / "origin.git", tmp_path / "upstream.git"
    for remote in (origin, upstream):
        subprocess.run(
            ["git", "init", "--bare", "--initial-branch=main", str(remote)],
            env=env,
            check=True,
            capture_output=True,
        )
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", str(upstream), str(seed)], env=env, check=True, capture_output=True
    )
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.invalid")
    (seed / "shared.txt").write_text("initial\n")
    base = commit(seed, "official initial")
    git(seed, "push", "origin", "main")
    repo = tmp_path / "deploy"
    git(tmp_path, "clone", str(upstream), str(repo))
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "remote", "rename", "origin", "upstream")
    git(repo, "remote", "add", "origin", str(origin))
    (repo / "scripts").mkdir()
    for name in ("sync_upstream.py", "sync_upstream.sh", "update_artemis.py", "update_artemis.sh"):
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "scripts/build_scrcpy_recorder_fix.py").write_text("# fake native builder\n")
    (repo / ".gitignore").write_text(".venv/\n.cache/\n.env\n")
    (repo / "uv.lock").write_text("test lock\n")
    (repo / "personal.txt").write_text("keep local customization\n")
    personal = commit(repo, "personal customization")
    git(repo, "push", "-u", "origin", "main")
    (repo / ".env").write_text("PERSONAL_SETTING=preserve-me\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        + r"""import json,os,sys
from pathlib import Path
args=sys.argv[1:]
with Path(os.environ['TOOL_LOG']).open('a') as f:
 f.write(json.dumps({'cwd':str(Path.cwd()),'args':args,'venv':os.getenv('UV_PROJECT_ENVIRONMENT')})+'\n')
if args[0]=='sync':
 env=Path(os.getenv('UV_PROJECT_ENVIRONMENT','.venv'));env.mkdir(exist_ok=True)
 (env/'pyvenv.cfg').write_text('test venv')
 raise SystemExit(0)
if '-m' in args and 'pytest' in args:
 if os.getenv('VALIDATE_EXIT'):raise SystemExit(int(os.environ['VALIDATE_EXIT']))
 # A concurrent publisher changes origin while the candidate is being tested.
 if os.getenv('RACE_PRODUCER'):
  import subprocess
  producer=Path(os.environ['RACE_PRODUCER']);(producer/'race.txt').write_text('other publisher')
  subprocess.run(['git','-C',str(producer),'add','.'],check=True)
  subprocess.run(['git','-C',str(producer),'commit','-m','concurrent publisher'],check=True)
  subprocess.run(['git','-C',str(producer),'push','origin','main'],check=True)
 raise SystemExit(0)
if 'scripts/build_scrcpy_recorder_fix.py' in args:
 p=Path('.cache/toolchains/scrcpy-recorder-fix');p.mkdir(parents=True,exist_ok=True)
 (p/'build-receipt.json').write_text('{}')
 raise SystemExit(0)
raise SystemExit(99)
"""
    )
    uv.chmod(0o755)
    env.update(PATH=f"{bin_dir}{os.pathsep}{env['PATH']}", TOOL_LOG=str(tmp_path / "tools.jsonl"))
    return SimpleNamespace(
        repo=repo,
        seed=seed,
        origin=origin,
        upstream=upstream,
        env=env,
        base=base,
        personal=personal,
        tmp=tmp_path,
    )


def official_change(c, path="official.txt", value="new Google implementation\n"):
    (c.seed / path).write_text(value)
    head = commit(c.seed, "official update")
    git(c.seed, "push", "origin", "main")
    return head


def sync(c, *args):
    return subprocess.run(
        [sys.executable, str(c.repo / "scripts/sync_upstream.py"), *map(str, args)],
        env=c.env,
        text=True,
        capture_output=True,
        timeout=30,
    )


def state(c):
    receipts = sorted((c.repo / ".git/artemis-upstream-sync").glob("*/state.json"))
    assert receipts
    path = receipts[-1]
    return path, json.loads(path.read_text())


def test_merges_validates_pushes_and_deploys_without_losing_personal_history(installation):
    c = installation
    official = official_change(c)
    result = sync(c)
    assert result.returncode == 0, result.stdout + result.stderr
    _, s = state(c)
    head = git(c.repo, "rev-parse", "HEAD")
    assert s["phase"] == "complete" and s["pushed"] and s["deployed"]
    assert git(c.origin, "rev-parse", "main") == head == s["validated_commit"]
    for parent in (official, c.personal):
        git(c.repo, "merge-base", "--is-ancestor", parent, head)
    assert (c.repo / "personal.txt").read_text() == "keep local customization\n"
    assert (c.repo / ".env").read_text() == "PERSONAL_SETTING=preserve-me\n"
    assert (c.repo / "official.txt").read_text() == "new Google implementation\n"
    assert git(c.repo, "status", "--porcelain") == ""
    calls = [json.loads(s) for s in Path(c.env["TOOL_LOG"]).read_text().splitlines()]
    validation = next(x for x in calls if "pytest" in x["args"])
    assert validation["cwd"] == s["worktree"] and validation["venv"] == str(
        Path(s["worktree"]) / ".venv"
    )
    assert calls[-1]["cwd"] == str(c.repo)
    dependency_check = next(x for x in calls if x["args"][0] == "sync")
    assert "--python" in dependency_check["args"]
    assert dependency_check["args"][-1] == sys.executable
    # No upstream changes: run again without creating a spurious merge commit.
    again = sync(c)
    assert again.returncode == 0, again.stdout + again.stderr
    assert git(c.repo, "rev-parse", "HEAD") == head


def test_conflict_stays_in_sync_branch_and_can_resume(installation):
    c = installation
    (c.repo / "shared.txt").write_text("personal shared behavior\n")
    before = commit(c.repo, "personal conflicting change")
    git(c.repo, "push", "origin", "main")
    official_change(c, "shared.txt", "official shared behavior\n")
    result = sync(c)
    assert result.returncode != 0
    receipt, s = state(c)
    wt = Path(s["worktree"])
    assert git(c.repo, "rev-parse", "HEAD") == before == git(c.origin, "rev-parse", "main")
    assert "UU shared.txt" in git(wt, "status", "--porcelain")
    assert not Path(c.env["TOOL_LOG"]).exists()
    (wt / "shared.txt").write_text("personal behavior plus official change\n")
    commit(wt, "resolve explicitly")
    resumed = sync(c, "--resume", receipt)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert (c.repo / "shared.txt").read_text() == "personal behavior plus official change\n"


def test_validation_failure_never_promotes_or_pushes(installation):
    c = installation
    official_change(c)
    c.env["VALIDATE_EXIT"] = "23"
    result = sync(c)
    assert result.returncode != 0
    receipt, s = state(c)
    assert s["phase"] == "stopped" and not s["main_promoted"] and not s["pushed"]
    assert git(c.repo, "rev-parse", "HEAD") == c.personal == git(c.origin, "rev-parse", "main")
    c.env.pop("VALIDATE_EXIT")
    assert sync(c, "--resume", receipt).returncode == 0


def test_prepare_only_and_include_selected_personal_branch(installation):
    c = installation
    official_change(c)
    git(c.repo, "branch", "codex/feature")
    wt = c.tmp / "feature"
    git(c.repo, "worktree", "add", str(wt), "codex/feature")
    (wt / "feature.txt").write_text("selected personal feature")
    selected = commit(wt, "selected feature")
    result = sync(c, "--include-ref", selected, "--prepare-only")
    assert result.returncode == 0, result.stdout + result.stderr
    receipt, s = state(c)
    assert s["phase"] == "prepared" and git(c.repo, "rev-parse", "HEAD") == c.personal
    assert not Path(c.env["TOOL_LOG"]).exists()
    assert sync(c, "--resume", receipt).returncode == 0
    assert (c.repo / "feature.txt").read_text() == "selected personal feature"


def test_dirty_main_is_preserved(installation):
    c = installation
    (c.repo / "personal.txt").write_text("uncommitted")
    (c.repo / "untracked").write_text("keep")
    before = git(c.repo, "status", "--porcelain")
    result = sync(c)
    assert result.returncode != 0
    assert git(c.repo, "status", "--porcelain") == before
    assert not (c.repo / ".git/artemis-upstream-sync").exists()


def test_remote_concurrent_change_prevents_main_promotion(installation):
    c = installation
    official_change(c)
    producer = c.tmp / "other"
    git(c.tmp, "clone", str(c.origin), str(producer))
    c.env["RACE_PRODUCER"] = str(producer)
    result = sync(c)
    assert result.returncode != 0
    _, s = state(c)
    assert not s["main_promoted"] and not s["pushed"]
    assert git(c.repo, "rev-parse", "HEAD") == c.personal
    assert git(c.origin, "rev-parse", "main") != c.personal


def test_push_failure_is_not_replayed_on_resume(installation):
    c = installation
    official_change(c)
    hook = c.origin / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    result = sync(c)
    assert result.returncode != 0
    receipt, s = state(c)
    assert s["main_promoted"] and s["push_attempted"] and not s["pushed"] and not s["deployed"]
    assert git(c.origin, "rev-parse", "main") == c.personal
    hook.unlink()
    resumed = sync(c, "--resume", receipt)
    assert resumed.returncode != 0
    assert "do not replay automatically" in resumed.stderr
    assert git(c.origin, "rev-parse", "main") == c.personal


def test_help_does_not_touch_git(installation):
    c = installation
    result = sync(c, "--help")
    assert result.returncode == 0 and "--prepare-only" in result.stdout
    assert not Path(c.env["TOOL_LOG"]).exists()
