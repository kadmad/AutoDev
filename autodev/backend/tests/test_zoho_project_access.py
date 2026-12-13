
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock
from app.services.zoho_service import verify_project_access, ZohoImportError


def _cfg():
    return SimpleNamespace(api_domain="https://www.zohoapis.com", access_token="t",
                           refresh_token="r", token_expiry=None, token_expired=False)


@pytest.mark.asyncio
async def test_verify_ok():
    cfg = _cfg()
    resp = MagicMock(status_code=200, is_success=True, content=b"{}")
    resp.json.return_value = {"projects": [{"name": "Orders", "id": "123"}]}
    with patch("app.services.zoho_service.refresh_zoho_token", AsyncMock(return_value="tok")), \
         patch("app.services.zoho_service.get_portals", AsyncMock(return_value=[{"name": "acme", "id": "1"}])), \
         patch("app.services.zoho_service.get_projects_for_portal", AsyncMock(return_value=[{"id": "123", "name": "Orders"}])), \
         patch("app.services.zoho_service.httpx.AsyncClient") as Client:
        Client.return_value.__aenter__.return_value.get = AsyncMock(return_value=resp)
        out = await verify_project_access(cfg, MagicMock(), "acme", "123")
    assert out == {"portal": "acme", "project_id": "123", "project_name": "Orders"}


@pytest.mark.asyncio
async def test_verify_portal_denied():
    with patch("app.services.zoho_service.refresh_zoho_token", AsyncMock(return_value="tok")), \
         patch("app.services.zoho_service.get_portals", AsyncMock(return_value=[{"name": "other"}])):
        with pytest.raises(ZohoImportError, match="not in your Zoho account"):
            await verify_project_access(_cfg(), MagicMock(), "acme", "123")


@pytest.mark.asyncio
async def test_verify_project_forbidden():
    resp = MagicMock(status_code=403, is_success=False, text="forbidden", content=b"")
    with patch("app.services.zoho_service.refresh_zoho_token", AsyncMock(return_value="tok")), \
         patch("app.services.zoho_service.get_portals", AsyncMock(return_value=[{"name": "acme"}])), \
         patch("app.services.zoho_service.httpx.AsyncClient") as Client:
        Client.return_value.__aenter__.return_value.get = AsyncMock(return_value=resp)
        with pytest.raises(ZohoImportError, match="do not have access"):
            await verify_project_access(_cfg(), MagicMock(), "acme", "123")


@pytest.mark.asyncio
async def test_verify_not_in_list():
    resp = MagicMock(status_code=200, is_success=True, content=b"{}")
    resp.json.return_value = {"projects": [{"name": "X", "id": "123"}]}
    with patch("app.services.zoho_service.refresh_zoho_token", AsyncMock(return_value="tok")), \
         patch("app.services.zoho_service.get_portals", AsyncMock(return_value=[{"name": "acme"}])), \
         patch("app.services.zoho_service.get_projects_for_portal", AsyncMock(return_value=[{"id": "999", "name": "Other"}])), \
         patch("app.services.zoho_service.httpx.AsyncClient") as Client:
        Client.return_value.__aenter__.return_value.get = AsyncMock(return_value=resp)
        with pytest.raises(ZohoImportError, match="not among the projects"):
            await verify_project_access(_cfg(), MagicMock(), "acme", "123")


@pytest.mark.asyncio
async def test_verify_needs_token():
    with patch("app.services.zoho_service.refresh_zoho_token", AsyncMock(return_value=None)):
        with pytest.raises(ZohoImportError, match="expired"):
            await verify_project_access(_cfg(), MagicMock(), "acme", "123")
