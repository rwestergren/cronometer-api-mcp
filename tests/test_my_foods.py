"""My Foods library listing (custom foods, recipes, saved meals)."""

from __future__ import annotations

import json

import httpx
import pytest

from cronometer_api_mcp import server
from cronometer_api_mcp.client import CronometerClient


def myfoods_payload():
    return {
        "foods": [{"id": 101, "name": "Custom Granola"}],
        "recipes": [{"id": 202, "name": "Bean Chili"}],
        "meals": [{"id": 303, "name": "Breakfast Bowl"}],
        "messages": [],
        "repeat_items": [],
    }


def myfoods_client(tmp_path, payload=None):
    payload = myfoods_payload() if payload is None else payload
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload)

    client = CronometerClient(session_path=tmp_path / "session.json")
    client._user_id = 123
    client._token = "test-token"
    client._http.close()
    with httpx.Client(
        base_url="https://mobile.cronometer.com",
        transport=httpx.MockTransport(respond),
    ) as http:
        client._http = http
        yield client, calls


def test_get_my_foods_requests_myfoods_endpoint(tmp_path, monkeypatch):
    gen = myfoods_client(tmp_path)
    client, calls = next(gen)
    try:
        result = client.get_my_foods()
    finally:
        gen.close()

    assert result == {
        "foods": [{"id": 101, "name": "Custom Granola"}],
        "recipes": [{"id": 202, "name": "Bean Chili"}],
        "meals": [{"id": 303, "name": "Breakfast Bowl"}],
    }
    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert calls[0].url.path == "/api/v2/get_myfoods"
    body = json.loads(calls[0].content)
    assert body["config"] == {"call_version": 1}
    assert body["auth"]["userId"] == 123
    assert set(body) == {"config", "auth", "lastSeen"}


@pytest.mark.parametrize(
    ("payload", "location"),
    [
        ([], "object"),
        ({"messages": []}, "foods"),
        ({"foods": [], "meals": []}, "recipes"),
        (myfoods_payload() | {"meals": None}, "meals"),
        (myfoods_payload() | {"foods": "bad"}, "foods"),
        (myfoods_payload() | {"recipes": [42]}, "recipes[0]"),
        (myfoods_payload() | {"foods": [{"name": "Granola"}]}, "foods[0]"),
        (myfoods_payload() | {"meals": [{"id": 303}]}, "meals[0]"),
    ],
)
def test_get_my_foods_tool_rejects_malformed_response(
    tmp_path, monkeypatch, payload, location
):
    gen = myfoods_client(tmp_path, payload=payload)
    client, _ = next(gen)
    monkeypatch.setattr(server, "_client", client)
    try:
        result = json.loads(server.get_my_foods())
    finally:
        gen.close()

    assert result["status"] == "error"
    assert "Invalid My Foods response" in result["message"]
    assert location in result["message"]
    assert "count" not in result


def test_get_my_foods_tool_returns_slim_buckets(tmp_path, monkeypatch):
    gen = myfoods_client(tmp_path)
    client, _ = next(gen)
    monkeypatch.setattr(server, "_client", client)
    try:
        result = json.loads(server.get_my_foods())
    finally:
        gen.close()

    assert result["status"] == "success"
    assert result["count"] == 3
    assert result["foods"] == [
        {"food_id": 101, "name": "Custom Granola", "kind": "custom_food"}
    ]
    assert result["recipes"] == [
        {"food_id": 202, "name": "Bean Chili", "kind": "recipe"}
    ]
    assert result["meals"] == [
        {"food_id": 303, "name": "Breakfast Bowl", "kind": "meal"}
    ]


def test_get_my_foods_tool_handles_empty_library(tmp_path, monkeypatch):
    gen = myfoods_client(tmp_path, payload={"foods": [], "recipes": [], "meals": []})
    client, _ = next(gen)
    monkeypatch.setattr(server, "_client", client)
    try:
        result = json.loads(server.get_my_foods())
    finally:
        gen.close()

    assert result["status"] == "success"
    assert result["count"] == 0
    assert result["foods"] == []
    assert result["recipes"] == []
    assert result["meals"] == []
