from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import text
import logging
from app.config import settings

logger = logging.getLogger(__name__)


engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.SQL_ECHO,
    hide_parameters=True,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


_SCHEMA_PATCHES = [
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS monolithic_dir TEXT;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS zoho_portal_name VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS zoho_project_id VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS server_start_command TEXT;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS server_port INTEGER;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS zoho_project_name VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS human_intervention BOOLEAN NOT NULL DEFAULT TRUE;",
    "ALTER TABLE test_results ADD COLUMN IF NOT EXISTS scenarios TEXT;",
    "ALTER TABLE test_results ADD COLUMN IF NOT EXISTS browser_test_output TEXT;",
    "ALTER TABLE test_results ADD COLUMN IF NOT EXISTS browser_test_status VARCHAR(20);",
    "ALTER TABLE zoho_configs ADD COLUMN IF NOT EXISTS api_domain VARCHAR(255);",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS zoho_task_number VARCHAR(100);",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS archived BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS human_intervention BOOLEAN NOT NULL DEFAULT TRUE;",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS browser_headless BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS zoho_status VARCHAR(100);",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS zoho_priority VARCHAR(50);",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS zoho_synced_at TIMESTAMP;",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS worktree_path TEXT;",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS worktree_branch VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS frontend_repo_full_name VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS backend_repo_full_name VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS frontend_base_branch VARCHAR(100);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS backend_base_branch VARCHAR(100);",
    "ALTER TABLE merge_requests ADD COLUMN IF NOT EXISTS repo_type VARCHAR(20);",
    "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS claude_session_id VARCHAR(255);",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS workspace_file TEXT;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS workspace_services JSON;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS import_open_tasks BOOLEAN NOT NULL DEFAULT false;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS zoho_import_statuses TEXT;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS create_feature_branch BOOLEAN NOT NULL DEFAULT true;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS auto_create_pr BOOLEAN NOT NULL DEFAULT false;",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS test_instructions TEXT;",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS workspace_repos JSON;",
    "ALTER TABLE merge_requests ADD COLUMN IF NOT EXISTS repo_name VARCHAR(255);",
]


async def init_db():
    # Step 1 — create any missing tables (its own transaction, so it is never rolled back by
    # a later patch failing).
    async with engine.begin() as conn:
        from app.models import user, project, pipeline_run, plan, agent_run, test_result, merge_request, git_config  # noqa
        await conn.run_sync(Base.metadata.create_all)

    # Step 2 — additive column patches for databases created by older versions. Each statement
    # runs in its own SAVEPOINT: one failure (e.g. a lock timeout when two reloader processes
    # start at once) no longer aborts the rest of the batch.
    async with engine.begin() as conn:
        await conn.execute(text("SET LOCAL lock_timeout = '3s';"))
        for stmt in _SCHEMA_PATCHES:
            try:
                async with conn.begin_nested():
                    await conn.execute(text(stmt))
            except Exception as exc:  # noqa: BLE001
                logger.warning("schema patch skipped (%s): %s", stmt, exc)

        # Fix legacy pipeline runs with old status values
        try:
            async with conn.begin_nested():
                await conn.execute(text(
                    "UPDATE pipeline_runs SET status='task_received', current_stage='task_received' "
                    "WHERE status='pending' OR status IS NULL OR status='';"
                ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("legacy status fix skipped: %s", exc)
