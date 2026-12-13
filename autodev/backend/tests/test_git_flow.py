"""Worktree creation, commit and push against real temporary git repositories (no network)."""
import os
import subprocess
import uuid

import pytest

from app.agents.orchestrator import _create_worktree, _cleanup_worktree
from app.services.github_service import commit_to_feature_branch, push_to_remote


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    git(d, "config", "user.email", "t@example.com")
    git(d, "config", "user.name", "Tester")
    (d / "base.txt").write_text("base\n")
    git(d, "add", ".")
    git(d, "commit", "-qm", "base")
    return d


async def test_worktree_starts_from_base_branch_not_current_checkout(repo):
    # The main working copy is parked on an unrelated feature branch with its own commit
    git(repo, "checkout", "-q", "-b", "someone-elses-feature")
    (repo / "other.txt").write_text("unrelated\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "unrelated work")

    run_id = str(uuid.uuid4())
    wt = await _create_worktree(str(repo), run_id, "main")
    assert wt and (repo / ".autodev_worktrees").exists()
    assert os.path.exists(f"{wt}/base.txt")
    assert not os.path.exists(f"{wt}/other.txt")  # branched from main, not from the parked feature branch
    # the worktrees dir must not pollute `git status` of the main checkout
    assert ".autodev_worktrees" not in git(repo, "status", "--porcelain")

    await _cleanup_worktree(str(repo), wt, run_id)
    assert "autodev/" not in git(repo, "branch")


async def test_commit_in_worktree_needs_no_stash_and_push_reaches_remote(repo, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)

    run_id = str(uuid.uuid4())
    wt = await _create_worktree(str(repo), run_id, "main")
    branch = git(wt, "rev-parse", "--abbrev-ref", "HEAD")
    open(f"{wt}/feature.txt", "w").write("new feature\n")

    # another pipeline's / the user's stash must survive untouched
    (repo / "scratch.txt").write_text("wip\n")
    git(repo, "stash", "push", "-u", "-m", "users-own-stash")

    ok, msg = await commit_to_feature_branch(wt, branch, "main", "feat: add feature")
    assert ok, msg
    assert "users-own-stash" in git(repo, "stash", "list")
    assert git(wt, "log", "-1", "--format=%s") == "feat: add feature"

    ok, msg = await push_to_remote(wt, branch, str(remote), remote_label="local")
    assert ok, msg
    assert branch in git(remote, "branch", "--list")


async def test_commit_to_other_branch_reapplies_changes_with_own_stash(repo):
    (repo / "change.txt").write_text("dirty\n")
    ok, msg = await commit_to_feature_branch(str(repo), "autodev/task-1", "main", "chore: dirty")
    assert ok, msg
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "autodev/task-1"
    assert "change.txt" in git(repo, "show", "--name-only", "--format=", "HEAD")
    assert git(repo, "stash", "list") == ""  # our stash was popped, nothing left behind


async def test_push_error_never_leaks_token(repo):
    ok, msg = await push_to_remote(
        str(repo), "main", "https://oauth2:glpat-SECRETSECRET1234@127.0.0.1:9/nope.git", secret="glpat-SECRETSECRET1234",
    )
    assert not ok and "SECRETSECRET" not in msg
