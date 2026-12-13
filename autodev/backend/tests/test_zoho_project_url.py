import pytest
from app.services.zoho_service import parse_project_url


def test_parse_project_urls():
    assert parse_project_url("https://projects.zoho.in/portal/acme#zp/projects/1234567890") == {
        "portal": "acme", "project_id": "1234567890"}
    assert parse_project_url("https://projects.zoho.com/portal/acme#zp/projects/123/tasks/456")["project_id"] == "123"
    assert parse_project_url("https://projects.zoho.com/portal/acme#taskdetail/1/2/3")["project_id"] == "2"
    assert parse_project_url("https://projects.zoho.com/portal/acme#dashboard/999")["project_id"] == "999"
    assert parse_project_url("https://projects.zoho.com/portal/acme/projects/111")["project_id"] == "111"


def test_parse_project_url_errors():
    with pytest.raises(ValueError):
        parse_project_url("")
    with pytest.raises(ValueError):
        parse_project_url("https://projects.zoho.com/portal/acme")
    with pytest.raises(ValueError):
        parse_project_url("https://example.com/nothing")
