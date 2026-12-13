"""Pure helpers in the orchestrator: ports, Mongo filter sanitising, test directory resolution."""
from types import SimpleNamespace

from app.agents import orchestrator as o


def test_run_port_is_stable_and_never_protected():
    ids = [f"{i:08x}-0000-0000-0000-000000000000" for i in range(0, 5000, 7)]
    for base in (8000, 7100, 3000, 5400):
        ports = {o._get_run_port(i, base) for i in ids}
        assert ports.isdisjoint(o.PROTECTED_PORTS), (base, ports & o.PROTECTED_PORTS)
    a = o._get_run_port("aaaaaaaa-0000-0000-0000-000000000000", 9000)
    assert a == o._get_run_port("aaaaaaaa-0000-0000-0000-000000000000", 9000)


async def test_kill_port_refuses_protected_ports(monkeypatch):
    called = []

    async def fake_exec(*a, **k):  # must never be reached for a protected port
        called.append(a)
        raise AssertionError("subprocess spawned for a protected port")

    monkeypatch.setattr(o.asyncio, "create_subprocess_exec", fake_exec)
    for port in (5001, 8000, 3000, 5432, 6379):
        await o._kill_port(port)
    assert not called


def test_mongo_filter_only_accepts_plain_documents():
    assert o._normalise_mongo_filter('{"email": "a@b.c"}') == '{"email": "a@b.c"}'
    assert o._normalise_mongo_filter("{ email: 'a@b.c', n: {$gt: 3} }") == '{"email": "a@b.c", "n": {"$gt": 3}}'
    for evil in ['{$where: "sleep(5000)"}', "db.dropDatabase()", "{}); db.dropDatabase(); ({", '{"a": {"$function": {}}}', ""]:
        assert o._normalise_mongo_filter(evil) is None


def test_mongo_identifier_validation():
    assert o._MONGO_NAME_RE.match("users") and o._MONGO_NAME_RE.match("app_db-1")
    for bad in ["a b", "x');drop", "", "a" * 70, "$cmd"]:
        assert not o._MONGO_NAME_RE.match(bad)


def test_resolve_test_cwd_prefers_worktree():
    mono = SimpleNamespace(monolithic_dir="/p/app", backend_dir=None, frontend_dir=None)
    assert o.resolve_test_cwd(SimpleNamespace(worktree_path=None, workspace_repos=None), mono) == "/p/app"
    assert o.resolve_test_cwd(SimpleNamespace(worktree_path="/p/app/.autodev_worktrees/pipeline-x", workspace_repos=None), mono) == "/p/app/.autodev_worktrees/pipeline-x"
    split = SimpleNamespace(monolithic_dir=None, backend_dir="/p/be", frontend_dir="/p/fe")
    assert o.resolve_test_cwd(SimpleNamespace(worktree_path=None, workspace_repos=None), split) == "/p/be"


def test_resolve_test_cwd_workspace_uses_staging_dir():
    from types import SimpleNamespace
    import app.agents.orchestrator as o
    proj = SimpleNamespace(monolithic_dir=None, backend_dir=None, frontend_dir=None)
    run = SimpleNamespace(worktree_path="/stage/abc", workspace_repos=[{"name": "x"}])
    assert o.resolve_test_cwd(run, proj) == "/stage/abc"
