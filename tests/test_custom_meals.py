"""Native saved meals: food upserts, retirement, and reference-serving logging."""

import json

import httpx
import pytest
from test_client import make_cold_client
from test_custom_food_edit import (
    APPLE,
    BANANA,
    DELETED,
    FOOD_ID,
    OK,
    custom_food,
    stored_recipe,
)

from cronometer_api_mcp import server
from cronometer_api_mcp.client import CronometerClient, CronometerError


def saved_meal(**overrides):
    # Shape of mobile-get_food-80069621.json in brandonm/gocronometer/testdata.
    return (
        custom_food(
            name="Breakfast",
            meal=True,
            defaultMeasureId=901,
            measures=[
                {"id": 900, "name": "g", "type": "Recipe", "value": 222, "amount": 1},
                {
                    "id": 901,
                    "name": "full recipe",
                    "type": "Recipe",
                    "value": 1,
                    "amount": 1,
                },
            ],
            translations=[{"translationId": 77, "name": "Breakfast"}],
            ingredients=[
                {
                    "id": 11,
                    "foodId": 5442,
                    "measureId": 14990,
                    "translationId": 8463,
                    "grams": 56,
                    "value": 56,
                },
                {
                    "id": 12,
                    "foodId": 5433,
                    "measureId": 14965,
                    "translationId": 8445,
                    "grams": 166,
                    "value": 166,
                },
            ],
        )
        | overrides
    )


def library(meal):
    return {
        "foods": [],
        "recipes": [],
        "meals": [{"id": meal["id"], "name": meal["name"]}],
    }


def test_save_find_and_log_one_meal(tmp_path, monkeypatch):
    meal = saved_meal()
    calls = []
    responses = {
        "/api/v2/get_foods": {"foods": [BANANA, APPLE]},
        "/api/v2/add_food": OK,
        "/api/v2/get_food": meal,
        "/api/v2/get_myfoods": library(meal),
        "/api/v2/get_profile": {"prefs": []},
        "/api/v2/add_serving": {"id": 111, "result": "SUCCESS"},
    }

    def respond(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=responses[request.url.path])

    client = CronometerClient(session_path=tmp_path / "session.json")
    client._user_id, client._token = 42, "test"
    client._http.close()
    monkeypatch.setattr(server, "_client", client)
    with httpx.Client(
        base_url="https://mobile.cronometer.com", transport=httpx.MockTransport(respond)
    ) as http:
        client._http = http
        ingredients = [
            {"food_id": 5442, "grams": 56},
            {"food_id": 5433, "grams": 166, "measure_id": 14965},
        ]
        created = json.loads(server.add_custom_meal("Breakfast", ingredients))
        assert created["status"] == "success"
        assert created["meal"] is True
        assert created["ingredient_count"] == 2
        assert [path for path, _ in calls] == [
            "/api/v2/get_foods",
            "/api/v2/add_food",
            "/api/v2/get_food",
            "/api/v2/get_myfoods",
        ]
        assert calls[0][1]["ids"] == [5442, 5433]
        sent = calls[1][1]
        assert sent["config"] == {"call_version": 1}
        data = sent["data"]
        assert data["id"] == data["defaultMeasureId"] == 0
        assert data["meal"] is True
        assert data["ingredients"] == [i | {"id": 0} for i in meal["ingredients"]]
        assert data["nutrients"] == []
        assert data["properties"] == {}
        assert data["measures"][0] == meal["measures"][1] | {"id": 0}
        assert calls[2][1]["id"] == created["food_id"] == FOOD_ID

        my_foods = json.loads(server.get_my_foods())
        assert my_foods["meals"] == [
            {"kind": "meal", "name": "Breakfast", "food_id": FOOD_ID}
        ]
        assert my_foods["foods"] == my_foods["recipes"] == []
        details = json.loads(server.get_food_details(FOOD_ID))
        assert details["meal"] is True
        assert details["ingredients"] == [
            ingredients[0] | {"measure_id": 14990},
            ingredients[1],
        ]
        serving = details["reference_serving"]
        assert serving == {"measure_id": 901, "translation_id": 77, "grams": 1.0}
        assert {key: created[key] for key in serving} == serving
        logged = json.loads(
            server.add_food_entry(FOOD_ID, **serving, date="2026-10-27", time="08:00")
        )
        assert logged["status"] == "success"
        assert [
            body["serving"]["foodId"]
            for path, body in calls
            if path == "/api/v2/add_serving"
        ] == [FOOD_ID]
        entry = calls[-1][1]["serving"]
        assert (entry["measureId"], entry["translationId"], entry["grams"]) == (
            901,
            77,
            1,
        )


def test_rename_only_retains_ingredients_nutrition_and_measures(tmp_path):
    expected = saved_meal(
        name="Brunch", translations=[{"translationId": 77, "name": "Brunch"}]
    )
    client, state = make_cold_client(
        tmp_path, [saved_meal(), OK, expected, library(expected)]
    )
    result = client.update_custom_meal(FOOD_ID, name="Brunch")
    assert result["name"] == "Brunch"
    assert result["food_id"] == FOOD_ID and "previous_food_id" not in result
    get, save, readback, _ = state["payloads"]
    assert get["id"] == readback["id"] == FOOD_ID
    del expected["messages"]
    assert save["data"] == expected


def test_replace_meal_items_keeps_order_measures_and_duplicate_foods(
    tmp_path, monkeypatch
):
    apple = APPLE | {
        "measures": [*APPLE["measures"], {"id": 5, "name": "slice", "value": 15}]
    }
    saved = saved_meal(
        ingredients=[
            {"foodId": 5442, "measureId": 5, "grams": 22.5},
            {"foodId": 5442, "measureId": 14990, "grams": 10},
        ]
    )
    client, state = make_cold_client(
        tmp_path, [saved_meal(), {"foods": [apple]}, OK, saved, library(saved)]
    )
    monkeypatch.setattr(server, "_client", client)
    result = json.loads(
        server.update_custom_meal(
            FOOD_ID,
            ingredients=[
                {"food_id": 5442, "grams": 22.5, "measure_id": 5},
                {"food_id": 5442, "grams": 10},
            ],
        )
    )
    assert result["status"] == "success"
    assert result["name"] == "Breakfast"
    assert state["payloads"][1]["ids"] == [5442]
    data = state["payloads"][2]["data"]
    assert data["meal"] is True
    assert data["nutrients"] == []
    assert data["defaultMeasureId"] == 901
    assert data["measures"] == saved_meal()["measures"]
    assert [
        (i["foodId"], i["measureId"], i["grams"], i["value"])
        for i in data["ingredients"]
    ] == [(5442, 5, 22.5, 22.5), (5442, 14990, 10, 10)]


def test_meal_edit_returns_replacement_ids(tmp_path, monkeypatch):
    new_id = FOOD_ID + 1
    milk = {
        "id": 111,
        "measures": [{"id": 222, "type": "Volume", "name": "ml", "value": 100 / 240}],
    }
    whole = saved_meal()["measures"][1]
    saved = saved_meal(
        id=new_id,
        defaultMeasureId=903,
        measures=[whole | {"id": 902}, whole | {"id": 903}],
        translations=[{"translationId": 78}],
        ingredients=[{"foodId": 111, "measureId": 222, "grams": 50}],
    )
    client, state = make_cold_client(
        tmp_path,
        [
            saved_meal(),
            {"foods": [milk]},
            OK | {"id": new_id},
            saved_meal(retired=True, duplicateOf=new_id),
            saved,
            library(saved),
        ],
    )
    monkeypatch.setattr(server, "_client", client)
    result = json.loads(
        server.update_custom_meal(
            FOOD_ID, ingredients=[{"food_id": 111, "measure_id": 222, "grams": 50}]
        )
    )
    assert result == {
        "status": "success",
        "food_id": new_id,
        "previous_food_id": FOOD_ID,
        "name": "Breakfast",
        "meal": True,
        "ingredient_count": 1,
        "measure_id": 903,
        "translation_id": 78,
        "grams": 1,
    }
    _, _, save, old, new, _ = state["payloads"]
    assert save["data"]["id"] == old["id"] == FOOD_ID
    assert save["data"]["ingredients"][0]["grams"] == 50
    assert new["id"] == new_id


def test_meal_edit_rejects_unlinked_replacement(tmp_path):
    client, state = make_cold_client(
        tmp_path, [saved_meal(), OK | {"id": FOOD_ID + 1}, saved_meal()]
    )
    with pytest.raises(
        CronometerError,
        match=f"use food_id {FOOD_ID + 1}.*Unexpected replacement",
    ):
        client.update_custom_meal(FOOD_ID, name="Brunch")
    assert state["post"] == 3


def test_meal_names_are_trimmed_before_save_and_readback(tmp_path):
    client, state = make_cold_client(
        tmp_path, [{"foods": [APPLE, BANANA]}, OK, saved_meal(), library(saved_meal())]
    )
    result = client.add_custom_meal("  Breakfast ", [(5442, 56), (5433, 166)])
    assert result["name"] == "Breakfast"
    assert state["payloads"][1]["data"]["name"] == "Breakfast"


def test_retired_meal_cannot_be_edited_or_reused_as_current(tmp_path, monkeypatch):
    retired = saved_meal(retired=True, duplicateOf=FOOD_ID + 1)
    client, state = make_cold_client(tmp_path, [retired])
    monkeypatch.setattr(server, "_client", client)
    details = json.loads(server.get_food_details(FOOD_ID))
    assert details["retired"] and details["replacement_food_id"] == FOOD_ID + 1
    assert "reference_serving" not in details
    with pytest.raises(CronometerError, match="is retired"):
        client.update_custom_meal(FOOD_ID, name="Changed")
    assert all("data" not in body for body in state["payloads"])


def test_delete_custom_meal_retires_by_default(tmp_path, monkeypatch):
    client, state = make_cold_client(tmp_path, [saved_meal(), DELETED])
    monkeypatch.setattr(server, "_client", client)
    result = json.loads(server.delete_custom_meal(FOOD_ID))
    assert result["status"] == "success"
    assert result["meal"] is True
    assert result["permanent"] is False
    get, delete = state["payloads"]
    assert get["id"] == delete["id"] == FOOD_ID
    assert delete["retire"] is True


def test_delete_custom_meal_permanent_is_explicit(tmp_path):
    client, state = make_cold_client(tmp_path, [saved_meal(), DELETED, DELETED])
    result = client.delete_custom_meal(FOOD_ID, permanent=True)
    assert result["permanent"] is True
    _, delete, cleanup = state["payloads"]
    assert "retire" not in delete
    assert cleanup["servingFoodIds"] == [FOOD_ID]


@pytest.mark.parametrize(
    "food",
    [custom_food(), stored_recipe(), saved_meal(source="USDA"), saved_meal(owner=43)],
)
def test_meal_only_operations_refuse_other_foods(tmp_path, food):
    client, state = make_cold_client(tmp_path, [food])
    with pytest.raises(CronometerError, match="not a custom meal"):
        client.update_custom_meal(FOOD_ID, name="Changed")
    with pytest.raises(CronometerError, match="not a custom meal"):
        client.delete_custom_meal(FOOD_ID, permanent=True)
    assert state["post"] == 2


@pytest.mark.parametrize(
    "food",
    [
        stored_recipe(),
        saved_meal(name="Other"),
        saved_meal(retired=True),
        saved_meal(measures=[]),
        saved_meal(ingredients=[{"foodId": 5442}]),
        saved_meal(
            ingredients=[
                {"foodId": 5442, "measureId": 14990, "grams": 55},
                {"foodId": 5433, "measureId": 14965, "grams": 166},
            ]
        ),
    ],
)
def test_failed_readback_identifies_saved_id_before_retry(tmp_path, food):
    client, state = make_cold_client(tmp_path, [{"foods": [APPLE, BANANA]}, OK, food])
    with pytest.raises(CronometerError, match=f"{FOOD_ID}.*before retrying"):
        client.add_custom_meal("Breakfast", [(5442, 56), (5433, 166)])
    assert state["post"] == 3


def test_creation_requires_membership_in_meals(tmp_path):
    library = {
        "foods": [],
        "recipes": [{"id": FOOD_ID, "name": "Breakfast"}],
        "meals": [{"id": 123, "name": "Breakfast"}],
    }
    client, state = make_cold_client(
        tmp_path, [{"foods": [APPLE, BANANA]}, OK, saved_meal(), library]
    )
    with pytest.raises(CronometerError, match=f"{FOOD_ID}.*Custom Meals list"):
        client.add_custom_meal("Breakfast", [(5442, 56), (5433, 166)])
    assert sum("data" in body for body in state["payloads"]) == 1


def test_meal_refuses_foreign_measure_and_self_reference(tmp_path):
    client, state = make_cold_client(
        tmp_path, [{"foods": [APPLE]}, saved_meal(), {"foods": [saved_meal()]}]
    )
    with pytest.raises(ValueError, match="Unknown measure"):
        client.add_custom_meal("Breakfast", [(5442, 56, 14965)])
    with pytest.raises(ValueError, match="cannot contain itself"):
        client.update_custom_meal(FOOD_ID, ingredients=[(FOOD_ID, 1, 901)])
    assert all("data" not in body for body in state["payloads"])


def test_invalid_meals_never_saved(tmp_path, monkeypatch):
    client, state = make_cold_client(tmp_path, [{"foods": []}])
    monkeypatch.setattr(server, "_client", client)
    for name, ingredients in [
        (" ", [(1, 1)]),
        ("a", []),
        ("a", [(1, 0)]),
        ("a", [(1, float("nan"))]),
    ]:
        with pytest.raises(ValueError):
            client.add_custom_meal(name, ingredients)
    for kwargs in ({}, {"name": " "}, {"ingredients": []}):
        with pytest.raises(ValueError):
            client.update_custom_meal(FOOD_ID, **kwargs)
    assert (
        json.loads(server.add_custom_meal("a", [{"food_id": 1}]))["status"] == "error"
    )
    assert state["post"] == 0
    with pytest.raises(CronometerError, match="IDs not found"):
        client.add_custom_meal("a", [(1, 1)])
    assert state["post"] == 1
