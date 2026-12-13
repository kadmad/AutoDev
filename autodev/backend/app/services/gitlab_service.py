import httpx
from typing import Optional
from urllib.parse import quote, urlparse


class GitLabService:
    def __init__(self, base_url: str, token: str, project_id: str):
        # Accept either the instance root ("https://gitlab.com") or a full repo URL
        # ("https://gitlab.com/group/proj(.git)") and normalise to host root + project id/path.
        raw = (base_url or "https://gitlab.com").strip()
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        self.base_url = f"{parsed.scheme}://{parsed.netloc}"
        repo_path = parsed.path.strip("/")
        if repo_path.endswith(".git"):
            repo_path = repo_path[:-4]
        self.token = token
        self.project_id = (project_id or repo_path or "").strip()
        self.headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/json"}

    @property
    def api_url(self) -> str:
        # Numeric ids pass through; "group/project" paths must be URL-encoded
        return f"{self.base_url}/api/v4/projects/{quote(str(self.project_id), safe='')}"

    async def get_project(self) -> dict:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(self.api_url, headers=self.headers)
            resp.raise_for_status()
            return resp.json()

    def authed_remote_url(self, http_url_to_repo: str) -> str:
        """Embed the token in an https clone URL (oauth2:<token>@host/...)."""
        parsed = urlparse(http_url_to_repo)
        return f"{parsed.scheme}://oauth2:{self.token}@{parsed.netloc}{parsed.path}"

    async def create_branch(self, branch_name: str, ref: str) -> dict:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.api_url}/repository/branches",
                headers=self.headers,
                json={"branch": branch_name, "ref": ref},
            )
            resp.raise_for_status()
            return resp.json()

    async def get_branch(self, branch_name: str) -> Optional[dict]:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self.api_url}/repository/branches/{branch_name}",
                headers=self.headers,
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()

    async def create_merge_request(
        self,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str = "",
    ) -> dict:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.api_url}/merge_requests",
                headers=self.headers,
                json={
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                    "title": title,
                    "description": description,
                    "remove_source_branch": True,
                },
            )
            resp.raise_for_status()
            return resp.json()

    async def get_merge_request(self, mr_iid: str) -> Optional[dict]:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self.api_url}/merge_requests/{mr_iid}",
                headers=self.headers,
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
