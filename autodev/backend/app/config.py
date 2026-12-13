from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://autodev:autodev_password@localhost:5432/autodev_db"

    # Redis
    REDIS_URL: str = "redis://localhost:6379"

    # Security
    SECRET_KEY: str = "change-me-in-production-min-32-chars-long"
    ENCRYPTION_KEY: str = "change-me-32-byte-base64-encoded-key="
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    # CORS
    CORS_ORIGINS: str = "http://localhost:3000"

    # Zoho OAuth
    ZOHO_CLIENT_ID: str = ""
    ZOHO_CLIENT_SECRET: str = ""
    ZOHO_REDIRECT_URI: str = "http://localhost:3000/zoho-callback"
    # Zoho data-centre accounts host used for the OAuth *authorize* step. Change for non-US
    # accounts, e.g. https://accounts.zoho.in, https://accounts.zoho.eu, https://accounts.zoho.com.au
    ZOHO_ACCOUNTS_URL: str = "https://accounts.zoho.com"

    # GitHub OAuth
    GITHUB_CLIENT_ID: str = ""
    GITHUB_CLIENT_SECRET: str = ""
    GITHUB_REDIRECT_URI: str = "http://localhost:3000/github-callback"
    # GitHub Webhook — set this to the secret you enter in GitHub → repo → Settings → Webhooks
    GITHUB_WEBHOOK_SECRET: str = ""

    # Shared secret for inbound webhooks that cannot be signed by the sender (POST /task-assign and
    # POST /api/v1/webhooks/zoho). Send it as header `X-AutoDev-Token` or query param `token`.
    # When empty, those endpoints only accept direct local requests (no proxy/tunnel headers).
    TASK_ASSIGN_SECRET: str = ""

    # Pinned so a new upstream release can't silently change test behaviour / run unreviewed code.
    PLAYWRIGHT_MCP_VERSION: str = "0.0.87"

    # Pipelines
    PIPELINE_JOB_TIMEOUT: int = 7200          # seconds an rq pipeline job may run
    STUCK_RUN_GRACE_SECONDS: int = 300        # a run with no live job for this long is marked failed

    # App
    APP_ENV: str = "development"
    DEBUG: bool = True
    # Log every SQL statement. Off by default — even with DEBUG on — because it is very noisy.
    # Parameters (which can contain tokens / password hashes) are always hidden.
    SQL_ECHO: bool = False
    # Where multi-repo (VS Code workspace) runs create their per-run staging directory of git worktrees
    WORKSPACES_DIR: str = "~/.autodev/workspaces"

    @property
    def cors_origins_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]


settings = Settings()
