"""Diary amounts and nutrition for the selected food measure."""

import asyncio
import json

import pytest
from mcp import Client
from test_client import make_cold_client

from cronometer_api_mcp import server


@pytest.mark.parametrize(
    "kind,unit,value,quantity,count,grams,servings,kcal",
    [
        ("Weight", "Serving", 50, 1, 1, 50, 1, 34),
        ("Weight", "Serving", 50, 1, 0.5, 25, 0.5, 17),
        ("Atomic", "cookies", 30, 2, 3, 45, 1.5, 30.6),
        ("Volume", "mL", 100, 240, 120, 50, 0.5, 34),
        ("Recipe", "Serving", 4, 1, 1, 1, 1, 34),
        ("Recipe", "Serving", 4, 1, 0.5, 0.5, 0.5, 17),
        ("Recipe", "g", 200, 1, 50, 50, 50, 34),
        ("Recipe", "full recipe", 1, 1, 1, 1, 1, 136),
    ],
)
def test_log_and_read_measure_units(
    tmp_path, monkeypatch, kind, unit, value, quantity, count, grams, servings, kcal
):
    measure = {"id": 2, "type": kind, "name": unit, "value": value, "amount": quantity}
    food = {
        "id": 100,
        "defaultMeasureId": 1,
        "measures": [{"id": 1, "type": kind, "value": 1}, measure],
        "nutrients": [{"id": 208, "amount": 136 if kind == "Recipe" else 68}],
    }
    client, state = make_cold_client(tmp_path, [food, {"prefs": []}, {"id": 7}])
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(client, "get_foods", lambda ids: [food])
    monkeypatch.setattr(client, "get_nutrient_definitions", dict)

    result = json.loads(server.add_food_entry(100, 2, measure_unit_count=count))
    assert result["status"] == "success"
    lookup, _, write = state["payloads"]
    assert lookup["id"] == 100
    entry = write["serving"]
    assert entry["measureId"] == 2
    assert entry["grams"] == grams

    client.enrich_diary_servings({"diary": [entry]})
    assert entry["serving_size"]["grams"] == (None if kind == "Recipe" else value)
    assert entry["servings"] == servings
    assert entry["nutrients"][0]["amount"] == kcal


def test_explicit_grams_skip_measure_lookup(tmp_path, monkeypatch):
    client, state = make_cold_client(tmp_path, [{"prefs": []}, {"id": 7}])
    monkeypatch.setattr(server, "_client", client)

    result = json.loads(server.add_food_entry(100, 2, 50))
    assert result["status"] == "success"
    _, write = state["payloads"]
    assert write["serving"]["grams"] == 50


def test_measure_unit_count_through_mcp(tmp_path, monkeypatch):
    measure = {"id": 2, "type": "Weight", "value": 50, "amount": 1}
    food = {"id": 100, "measures": [measure]}
    client, state = make_cold_client(tmp_path, [food, {"prefs": []}, {"id": 7}])
    monkeypatch.setattr(server, "_client", client)
    ids = {"food_id": 100, "measure_id": 2}

    async def check():
        async with Client(server.mcp) as mcp:
            for count in (0, -1, True, "1"):
                result = await mcp.call_tool(
                    "add_food_entry", {**ids, "measure_unit_count": count}
                )
                assert result.is_error
                assert "measure_unit_count" in result.content[0].text

            for args in ({}, {"grams": 50, "measure_unit_count": 1}):
                result = await mcp.call_tool("add_food_entry", {**ids, **args})
                assert not result.is_error
                assert json.loads(result.content[0].text)["status"] == "error"
            assert not state["payloads"]

            result = await mcp.call_tool(
                "add_food_entry", {**ids, "measure_unit_count": 0.5}
            )
            assert not result.is_error
            assert json.loads(result.content[0].text)["status"] == "success"

    asyncio.run(check())
    assert state["payloads"][-1]["serving"]["grams"] == 25


@pytest.mark.parametrize("quantity", [0.5, 2])
def test_recipe_count_requires_quantity_one(tmp_path, monkeypatch, quantity):
    measure = {"id": 2, "type": "Recipe", "value": 4, "amount": quantity}
    food = {"id": 100, "measures": [measure]}
    client, state = make_cold_client(tmp_path, [food, {"prefs": []}, {"id": 7}])
    monkeypatch.setattr(server, "_client", client)

    result = json.loads(server.add_food_entry(100, 2, measure_unit_count=3))
    assert result["status"] == "error"
    assert "quantity 1" in result["message"]
    assert state["post"] == 1

    result = json.loads(server.add_food_entry(100, 2, grams=1.25))
    assert result["status"] == "success"
    assert state["payloads"][-1]["serving"]["grams"] == 1.25


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"grams": 50, "measure_unit_count": 1},
        {"measure_unit_count": 0},
        {"measure_unit_count": -1},
        {"measure_unit_count": float("nan")},
        {"measure_unit_count": float("inf")},
    ],
)
def test_invalid_amount_does_not_log(tmp_path, monkeypatch, args):
    client, state = make_cold_client(tmp_path, [])
    monkeypatch.setattr(server, "_client", client)
    result = json.loads(server.add_food_entry(100, 2, **args))
    assert result["status"] == "error"
    assert "measure_unit_count" in result["message"]
    assert not state["payloads"]


@pytest.mark.parametrize(
    "override",
    [{"id": 3}, {"value": 0}, {"amount": None}, {"type": "unknown"}],
)
def test_invalid_measure_does_not_log(tmp_path, monkeypatch, override):
    measure = {"id": 2, "type": "Weight", "value": 50, "amount": 1} | override
    food = {"id": 100, "defaultMeasureId": measure["id"], "measures": [measure]}
    client, state = make_cold_client(tmp_path, [food])
    monkeypatch.setattr(server, "_client", client)
    result = json.loads(server.add_food_entry(100, 2, measure_unit_count=1))
    assert result["status"] == "error"
    assert state["post"] == 1


@pytest.mark.parametrize("measure_id", [999, None])
def test_recipe_does_not_use_default_for_unresolved_measure(
    tmp_path, monkeypatch, measure_id
):
    food = {
        "id": 100,
        "name": "Soup",
        "defaultMeasureId": 1,
        "measures": [{"id": 1, "name": "Serving", "type": "Recipe", "value": 4}],
        "nutrients": [{"id": 208, "amount": 136}],
    }
    client, _ = make_cold_client(tmp_path, [])
    monkeypatch.setattr(client, "get_foods", lambda ids: [food])
    monkeypatch.setattr(client, "get_nutrient_definitions", dict)
    entry = {"type": "Serving", "foodId": 100, "measureId": measure_id, "grams": 50}
    client.enrich_diary_servings({"diary": [entry]})
    assert entry["name"] == "Soup"
    assert "serving_size" not in entry
    assert "servings" not in entry
    assert "nutrients" not in entry


@pytest.mark.parametrize(
    "measure",
    [
        {"id": 3, "value": 4},  # No matching measure or default.
        {"id": 2},
        {"id": 2, "value": 0},
        {"id": 2, "value": -1},
        {"id": 2, "value": "bad"},
        {"id": 2, "value": float("nan")},
        {"id": 2, "value": float("inf")},
    ],
)
def test_invalid_recipe_divisor_skips_nutrients(tmp_path, monkeypatch, measure):
    food = {
        "id": 100,
        "measures": [{"type": "Recipe", **measure}],
        "nutrients": [{"id": 208, "amount": 136}],
    }
    client, _ = make_cold_client(tmp_path, [])
    monkeypatch.setattr(client, "get_foods", lambda ids: [food])
    monkeypatch.setattr(client, "get_nutrient_definitions", dict)
    entry = {"type": "Serving", "foodId": 100, "measureId": 2, "grams": 1}
    client.enrich_diary_servings({"diary": [entry]})
    assert "nutrients" not in entry
