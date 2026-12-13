import json, os, subprocess
import pytest
from app.services import workspace as ws


def sh(cwd, *a):
    subprocess.run(a, cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def make_repo(root, name, remote):
    p = root / name
    p.mkdir()
    sh(p, "git", "init", "-q", "-b", "main")
    (p / "a.txt").write_text("a")
    sh(p, "git", "add", "-A"); sh(p, "git", "commit", "-qm", "init")
    sh(p, "git", "remote", "add", "origin", remote)
    return p


def test_strip_jsonc():
    s = '{\n // c\n "folders": [ {"path": "a/b", /* x */ "name": "h//ttp"}, ], }'
    assert json.loads(ws.strip_jsonc(s))["folders"][0]["name"] == "h//ttp"


def test_parse_remote():
    assert ws.parse_remote("git@github.com:acme/orders.git")[:3] == ("github", "github.com", "acme/orders")
    assert ws.parse_remote("https://gitlab.example.com/grp/sub/proj.git")[2] == "grp/sub/proj"
    assert ws.parse_remote(None)[0] is None


def test_select():
    repos = [ws.WorkspaceRepo(name=n, path="/x/" + n) for n in ("orders", "billing", "shared-lib")]
    plan = "## Affected Repositories\n- orders — add endpoint\n- shared-lib — types\n\n## Backend\nbilling is untouched"
    picked, how = ws.select_affected_repos(plan, repos)
    assert [r.name for r in picked] == ["orders", "shared-lib"]
    picked, _ = ws.select_affected_repos("change billing/api.py", repos)
    assert [r.name for r in picked] == ["billing"]
    picked, how = ws.select_affected_repos("nothing", repos)
    assert len(picked) == 3 and "did not name" in how


@pytest.mark.asyncio
async def test_scan_and_worktrees(tmp_path, monkeypatch):
    monkeypatch.setattr(ws.settings, "WORKSPACES_DIR", str(tmp_path / "stage"))
    a = make_repo(tmp_path, "orders", "git@github.com:acme/orders.git")
    b = make_repo(tmp_path, "pkg", "https://gitlab.com/g/pkg.git")
    (a / "sub").mkdir()
    wsf = tmp_path / "be.code-workspace"
    wsf.write_text(json.dumps({"folders": [{"path": "orders"}, {"path": "orders/sub"}, {"path": "pkg"}, {"path": "missing"}]}))
    scan = await ws.scan_workspace(str(wsf))
    assert [r.name for r in scan.repos] == ["orders", "pkg"]
    assert scan.repos[0].provider == "github" and scan.repos[1].repo_full_name == "g/pkg"
    assert any("missing" in w for w in scan.warnings)

    staging, entries, warns = await ws.create_workspace_worktrees("12345678-aaaa-bbbb-cccc-1234567890ab", scan.repos, "main")
    assert len(entries) == 2 and not warns
    assert not await ws.has_changes(entries[0])
    (tmp_path / "stage" / "123456781234" / "orders" / "new.txt")
    open(os.path.join(entries[0]["worktree_path"], "new.txt"), "w").write("x")
    assert await ws.has_changes(entries[0]) and not await ws.has_changes(entries[1])
    await ws.cleanup_workspace(entries, staging)
    assert not os.path.exists(staging)
    _, branches, _ = await ws.git(str(a), "branch", "--list", entries[0]["branch"])
    assert branches == ""


def test_parse_vscode_tasks_compound(tmp_path):
    api = tmp_path / "api"
    web = tmp_path / "web"
    api.mkdir(); web.mkdir()
    wsf = tmp_path / "app.code-workspace"
    wsf.write_text(json.dumps({"folders": [{"path": "api", "name": "api"}, {"path": "web", "name": "web"}]}))
    vscode = tmp_path / ".vscode"
    vscode.mkdir()
    (vscode / "tasks.json").write_text(json.dumps({
        "version": "2.0.0",
        "tasks": [
            {
                "label": "Start all",
                "dependsOn": ["API", "Web"],
                "dependsOrder": "parallel",
            },
            {
                "label": "API",
                "type": "shell",
                "command": "uvicorn app:app --reload",
                "options": {"cwd": "${workspaceFolder:api}"},
                "isBackground": True,
            },
            {
                "label": "Web",
                "type": "shell",
                "command": "npm run dev",
                "options": {"cwd": "${workspaceFolder:web}"},
                "isBackground": True,
            },
            {
                "label": "Build",
                "type": "shell",
                "command": "npm run build",
            },
        ],
    }))
    services, warnings = ws.parse_vscode_tasks(str(wsf))
    assert not any("No .vscode" in w for w in warnings)
    names = {s["name"] for s in services}
    assert names == {"API", "Web"}
    by = {s["name"]: s for s in services}
    assert by["API"]["command"] == "uvicorn app:app --reload"
    assert by["API"]["cwd"] == str(api.resolve())
    assert by["Web"]["cwd"] == str(web.resolve())
    assert by["API"]["port"] is None


def test_map_services_to_worktree():
    services = [{"name": "API", "repo": "api", "command": "x", "port": 8001, "cwd": "/src/api"}]
    repos = [{"name": "api", "repo_path": "/src/api", "worktree_path": "/stage/api"}]
    mapped = ws.map_services_to_worktree(services, repos, "/stage")
    assert mapped[0]["cwd"] == "/stage/api"
