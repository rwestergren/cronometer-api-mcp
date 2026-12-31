"""Custom food and recipe edits, retirement, and deletion."""

from __future__ import annotations

import json
import threading

import httpx
import pytest
from test_client import make_cold_client

from cronometer_api_mcp.client import CronometerError

FOOD_ID = 81460655
OK = {"result": "SUCCESS", "id": FOOD_ID}
DELETED = {"result": "SUCCESS", "messages": []}


def custom_food(**overrides) -> dict:
    """A get_food body shaped like the real one for a user-created food.

    Nutrients are per-100g; the default measure is a 50 g serving, so
    per-serving values are half of what is stored.
    """
    food = {
        "id": FOOD_ID,
        "name": "Test Food",
        "source": "Custom",
        "owner": 42,
        "retired": False,
        "category": 0,
        "labelType": "AMERICAN_2016",
        "foodTags": [],
        "barcodes": [],
        "properties": {},
        "meal": False,
        "defaultMeasureId": 900,
        "measures": [
            {
                "id": 900,
                "name": "serving",
                "amount": 1,
                "value": 50,
                "type": "Atomic",
                "hidden": False,
                "derivable": False,
                "derived": False,
            }
        ],
        "translations": [
            {"translationId": 1, "name": "Test Food", "languageCode": "en"}
        ],
        "nutrients": [
            {"id": 208, "amount": 200, "type": "PRIMARY"},
            {"id": 203, "amount": 20, "type": "PRIMARY"},
            {"id": 204, "amount": 10, "type": "PRIMARY"},
            {"id": 205, "amount": 40, "type": "PRIMARY"},
            {"id": 291, "amount": 4, "type": "PRIMARY"},
            {"id": 269, "amount": 0, "type": "PRIMARY"},
            {"id": 307, "amount": 0, "type": "PRIMARY"},
            {"id": 606, "amount": 0, "type": "PRIMARY"},
            {"id": -203, "amount": 20, "type": "PRIMARY"},
            {"id": -204, "amount": 10, "type": "PRIMARY"},
            {"id": -205, "amount": 40, "type": "PRIMARY"},
            {"id": -221, "amount": 0, "type": "PRIMARY"},
            {"id": -1205, "amount": 36, "type": "PRIMARY"},
            {"id": 601, "amount": 30, "type": "PRIMARY"},  # cholesterol (extra)
        ],
        # Server-side sync events that ride along on get_food; not food data.
        "messages": [
            {"id": 1, "type": "FOOD_CHANGED", "text": '{"id":1,"type":"ADD"}'}
        ],
    }
    food.update(overrides)
    return food


def recipe(**overrides) -> dict:
    """A user-created recipe: same shape as a custom food (get_food reports
    source "Custom" for both) plus an `ingredients` array."""
    return custom_food(
        name="Test Recipe",
        ingredients=[
            {"id": 1, "foodId": 12345, "grams": 100, "measureId": 0, "amount": 1}
        ],
        **overrides,
    )


def nutrients_by_id(payload: dict) -> dict[int, float]:
    return {n["id"]: n["amount"] for n in payload["data"]["nutrients"]}


# ---------------------------------------------------------------------------
# update_custom_food
# ---------------------------------------------------------------------------


def test_update_custom_food_resends_food_with_same_id_and_new_name(tmp_path):
    """The fetched food goes back to add_food with its id intact, the new name
    applied to both the name and its translation, and the sync messages
    stripped."""
    client, state = make_cold_client(tmp_path, [custom_food(), OK])

    result = client.update_custom_food(FOOD_ID, name="Renamed")

    get_payload, add_payload = state["payloads"]
    assert get_payload["id"] == FOOD_ID
    data = add_payload["data"]
    assert data["id"] == FOOD_ID
    assert data["name"] == "Renamed"
    assert [t["name"] for t in data["translations"]] == ["Renamed"]
    assert data["retired"] is False
    assert "messages" not in data
    assert add_payload["config"] == {"call_version": 1}
    assert result == {"food_id": FOOD_ID, "name": "Renamed"}


def test_update_custom_food_scales_macros_by_default_serving(tmp_path):
    """Nutrient args are per serving; storage is per-100g, so a 50 g default
    measure doubles them. Nutrients not passed keep their stored values."""
    client, state = make_cold_client(tmp_path, [custom_food(), OK])

    client.update_custom_food(FOOD_ID, calories=150, sodium_mg=30)

    by_id = nutrients_by_id(state["payloads"][1])
    assert by_id[208] == 300.0  # 150 kcal per 50 g serving
    assert by_id[307] == 60.0
    assert by_id[203] == 20  # untouched
    assert by_id[204] == 10


def test_update_custom_food_refreshes_derived_fields(tmp_path):
    """The app mirrors protein/fat/carbs into -203/-204/-205 and keeps
    net carbs (-1205) = carbs - fiber; an edit must keep those consistent."""
    client, state = make_cold_client(tmp_path, [custom_food(), OK])

    client.update_custom_food(FOOD_ID, protein_g=15, carbs_g=10, fiber_g=4)

    by_id = nutrients_by_id(state["payloads"][1])
    assert by_id[203] == 30.0
    assert by_id[-203] == 30.0
    assert by_id[205] == 20.0
    assert by_id[-205] == 20.0
    assert by_id[291] == 8.0
    assert by_id[-1205] == 12.0  # 20 - 8
    assert by_id[-204] == 10  # fat untouched


def test_update_custom_food_serving_overrides_measure_and_scale(tmp_path):
    """serving_grams / serving_name edit the default measure, and nutrient
    args are interpreted against the new serving size."""
    client, state = make_cold_client(tmp_path, [custom_food(), OK])

    client.update_custom_food(
        FOOD_ID, serving_name="1 cup", serving_grams=200, calories=400
    )

    data = state["payloads"][1]["data"]
    (measure,) = data["measures"]
    assert measure["id"] == 900
    assert measure["name"] == "cup"  # the leading 1 is the quantity
    assert measure["amount"] == 1.0
    assert measure["value"] == 200
    assert nutrients_by_id(state["payloads"][1])[208] == 200.0  # 400 per 200 g


def test_update_custom_food_preserves_weight_units(tmp_path):
    food = custom_food()
    food["measures"][0]["type"] = "Weight"
    weight_units = [
        {"id": 901, "name": "g", "amount": 1, "value": 1, "type": "Weight"},
        {
            "id": 902,
            "name": "oz",
            "amount": 1,
            "value": 28.3495231,
            "type": "Weight",
        },
    ]
    food["measures"].extend(dict(unit) for unit in weight_units)
    client, state = make_cold_client(tmp_path, [food, OK])

    client.update_custom_food(
        FOOD_ID, serving_name="plate", serving_grams=200, calories=400
    )

    data = state["payloads"][1]["data"]
    assert data["defaultMeasureId"] == 900
    assert data["measures"][0]["id"] == 900
    assert data["measures"][0]["value"] == 200
    assert data["measures"][1:] == weight_units
    assert nutrients_by_id(state["payloads"][1])[208] == 200


def weight_default_food() -> dict:
    """A food first saved as "400 g": its default measure is 400 units of a
    Weight measure, which the app renders as "400 <name>"."""
    food = custom_food()
    food["measures"][0].update(name="1 serving", amount=400, value=250, type="Weight")
    return food


def test_update_custom_food_serving_grams_resets_quantity_and_type(tmp_path):
    """Setting the weight makes the default measure one named serving, so a
    food first saved as "400 g" stops rendering as "400 <name>"."""
    client, state = make_cold_client(tmp_path, [weight_default_food(), OK])

    client.update_custom_food(FOOD_ID, serving_name="serving", serving_grams=250)

    (measure,) = state["payloads"][1]["data"]["measures"]
    assert measure["id"] == 900
    assert measure["name"] == "serving"
    assert measure["value"] == 250
    assert measure["amount"] == 1.0
    assert measure["type"] == "Atomic"


def test_update_custom_food_serving_quantity(tmp_path):
    """serving_quantity sets how many units the default serving is, alone or
    together with the weight."""
    client, state = make_cold_client(
        tmp_path, [weight_default_food(), OK, custom_food(), OK]
    )

    client.update_custom_food(FOOD_ID, serving_quantity=1)
    (measure,) = state["payloads"][1]["data"]["measures"]
    assert (measure["amount"], measure["value"], measure["type"]) == (1, 250, "Atomic")

    client.update_custom_food(FOOD_ID, serving_grams=30, serving_quantity=2)
    (measure,) = state["payloads"][3]["data"]["measures"]
    assert (measure["amount"], measure["value"]) == (2, 30)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"serving_name": "2 cookies"},
        {"serving_name": "cookies", "serving_quantity": 2},
    ],
)
@pytest.mark.parametrize(
    ("measure_id", "quantity", "unit", "grams", "counts"),
    [
        (900, 2, "cookies", 30, (0.5, 1, 1.5)),
        (901, 1, "cookie", 15, (1, 2, 3)),
    ],
)
def test_update_custom_food_serving_size_in_diary(
    tmp_path, monkeypatch, kwargs, measure_id, quantity, unit, grams, counts
):
    food = custom_food()
    food["measures"].append(
        {"id": 901, "name": "cookie", "amount": 1, "value": 15, "type": "Atomic"}
    )
    client, state = make_cold_client(tmp_path, [food, OK])
    client.update_custom_food(FOOD_ID, serving_grams=30, **kwargs)

    saved = state["payloads"][1]["data"]
    monkeypatch.setattr(client, "get_foods", lambda ids: [saved])
    monkeypatch.setattr(client, "get_nutrient_definitions", dict)
    diary = client.enrich_diary_servings(
        {
            "diary": [
                {
                    "type": "Serving",
                    "foodId": FOOD_ID,
                    "measureId": measure_id,
                    "grams": consumed_grams,
                }
                for consumed_grams in (15, 30, 45)
            ]
        }
    )

    for entry, count, calories in zip(diary["diary"], counts, (30, 60, 90)):
        assert entry["serving_size"] == {
            "measure_id": measure_id,
            "quantity": quantity,
            "unit": unit,
            "grams": grams,
        }
        assert entry["servings"] == count
        assert "measure" not in entry
        assert "quantity" not in entry
        energy = next(n for n in entry["nutrients"] if n["id"] == 208)
        assert energy["amount"] == calories


@pytest.mark.parametrize(
    ("given", "kwargs", "name", "amount"),
    [
        ("1 serving", {}, "serving", 1.0),
        ("10 pieces", {}, "pieces", 10.0),
        ("1.5 cups", {}, "cups", 1.5),
        ("2 cookies", {"serving_quantity": 3}, "cookies", 3),
        ("1/2 cup", {"serving_grams": 120}, "1/2 cup", 1.0),
        ("0 calorie syrup", {"serving_grams": 15}, "0 calorie syrup", 1.0),
    ],
)
def test_update_custom_food_quantity_led_serving_name(
    tmp_path, given, kwargs, name, amount
):
    """A plain number leading serving_name becomes the quantity, as the server
    does for a new measure; an explicit serving_quantity wins."""
    client, state = make_cold_client(tmp_path, [weight_default_food(), OK])

    client.update_custom_food(FOOD_ID, serving_name=given, **kwargs)

    (measure,) = state["payloads"][1]["data"]["measures"]
    assert (measure["name"], measure["amount"], measure["type"]) == (
        name,
        amount,
        "Atomic",
    )


def test_update_custom_food_serving_name_alone_keeps_quantity(tmp_path):
    client, state = make_cold_client(tmp_path, [weight_default_food(), OK])

    client.update_custom_food(FOOD_ID, serving_name="portion")

    (measure,) = state["payloads"][1]["data"]["measures"]
    assert (measure["name"], measure["amount"], measure["type"]) == (
        "portion",
        400,
        "Weight",
    )


@pytest.mark.parametrize("field", ["serving_grams", "serving_quantity"])
@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_update_custom_food_rejects_bad_serving_numbers(tmp_path, field, bad):
    client, state = make_cold_client(tmp_path, [])

    with pytest.raises(ValueError, match=field):
        client.update_custom_food(FOOD_ID, **{field: bad})
    assert state["payloads"] == []


def test_update_custom_food_rejects_overflowing_name_quantity(tmp_path):
    """A leading number too large for a float would become inf; it is
    rejected before anything is fetched or saved."""
    client, state = make_cold_client(tmp_path, [])

    with pytest.raises(ValueError, match="serving_name quantity"):
        client.update_custom_food(FOOD_ID, serving_name="9" * 400 + " cookies")
    assert state["payloads"] == []


def test_update_custom_food_quantity_alone_keeps_total_weight(tmp_path):
    """Without serving_grams, a new quantity keeps the serving's total weight:
    "2 cookies = 30 g" becomes "3 cookies = 30 g"."""
    food = custom_food()
    food["measures"][0].update(name="cookies", amount=2, value=30)
    client, state = make_cold_client(tmp_path, [food, OK])

    client.update_custom_food(FOOD_ID, serving_quantity=3)

    (measure,) = state["payloads"][1]["data"]["measures"]
    assert (measure["name"], measure["amount"], measure["value"]) == (
        "cookies",
        3,
        30,
    )


def test_update_custom_food_extra_nutrients(tmp_path):
    """extra_nutrients are set (scaled) by id, replacing an existing entry or
    appending a new one, and may not overlap the named macro args."""
    client, state = make_cold_client(tmp_path, [custom_food(), OK])

    client.update_custom_food(FOOD_ID, extra_nutrients={601: 2.5, 430: 10.0})

    by_id = nutrients_by_id(state["payloads"][1])
    assert by_id[601] == 5.0  # cholesterol, replaced in place
    assert by_id[430] == 20.0  # vitamin K, appended
    ids = [n["id"] for n in state["payloads"][1]["data"]["nutrients"]]
    assert ids.count(601) == 1

    client2, _ = make_cold_client(tmp_path, [custom_food(), OK])
    with pytest.raises(ValueError):
        client2.update_custom_food(FOOD_ID, extra_nutrients={204: 1.0})


def test_update_custom_food_replaces_barcodes(tmp_path):
    """barcodes replaces the whole list, normalized; nothing else changes."""
    client, state = make_cold_client(tmp_path, [custom_food(barcodes=["96385074"]), OK])

    client.update_custom_food(FOOD_ID, barcodes=["0 49000 05010 3"])

    data = state["payloads"][1]["data"]
    assert data["barcodes"] == ["049000050103"]
    assert data["nutrients"] == custom_food()["nutrients"]
    assert data["measures"] == custom_food()["measures"]


def test_update_custom_food_empty_barcodes_clears_them(tmp_path):
    client, state = make_cold_client(tmp_path, [custom_food(barcodes=["96385074"]), OK])

    client.update_custom_food(FOOD_ID, barcodes=[])

    assert state["payloads"][1]["data"]["barcodes"] == []


def test_update_custom_food_keeps_barcodes_when_not_passed(tmp_path):
    client, state = make_cold_client(tmp_path, [custom_food(barcodes=["96385074"]), OK])

    client.update_custom_food(FOOD_ID, name="Renamed")

    assert state["payloads"][1]["data"]["barcodes"] == ["96385074"]


def test_update_custom_food_rejects_bad_barcode_before_fetch(tmp_path):
    client, state = make_cold_client(tmp_path, [])

    with pytest.raises(ValueError, match="check digit"):
        client.update_custom_food(FOOD_ID, barcodes=["4006381333932"])
    assert state["payloads"] == []


def test_update_custom_food_refuses_database_foods(tmp_path):
    """Only user-created foods may be edited; a database food is rejected
    before anything is sent to add_food."""
    client, state = make_cold_client(
        tmp_path, [custom_food(source="CRDB", owner=None), OK]
    )

    with pytest.raises(CronometerError, match="not a custom food"):
        client.update_custom_food(FOOD_ID, name="Renamed")

    assert len(state["payloads"]) == 1  # only the get_food


def test_update_custom_food_refuses_recipes(tmp_path):
    """A recipe also reports source "Custom", but its nutrients are derived
    from its ingredients and its measures mean something else, so editing it
    as a plain food would corrupt it. Reject before anything is sent."""
    client, state = make_cold_client(tmp_path, [recipe(), OK])

    with pytest.raises(CronometerError, match="recipe"):
        client.update_custom_food(FOOD_ID, calories=100)

    assert len(state["payloads"]) == 1  # only the get_food


@pytest.mark.parametrize(
    ("tool", "make_food"),
    [("update_custom_food", custom_food), ("update_recipe", recipe)],
)
@pytest.mark.parametrize("replacement", [None, FOOD_ID + 1])
def test_edit_refuses_retired_version(tmp_path, tool, make_food, replacement):
    retired = make_food(retired=True, duplicateOf=replacement)
    client, state = make_cold_client(tmp_path, [retired])

    with pytest.raises(CronometerError, match="is retired"):
        getattr(client, tool)(FOOD_ID, name="Renamed")

    assert state["post"] == 1


@pytest.mark.parametrize(
    ("tool", "make_food"),
    [("update_custom_food", custom_food), ("update_recipe", recipe)],
)
def test_edit_readback_timeout_preserves_saved_id(
    tmp_path, monkeypatch, tool, make_food
):
    from cronometer_api_mcp import server

    saved_id = FOOD_ID + 1
    client, state = make_cold_client(tmp_path, [make_food(), OK | {"id": saved_id}])
    real_post = client._http.post

    def post(endpoint, json=None):
        if endpoint == "/api/v2/get_food" and state["post"]:
            raise httpx.ReadTimeout("Verification timed out")
        return real_post(endpoint, json=json)

    monkeypatch.setattr(client._http, "post", post)
    monkeypatch.setattr(server, "_client", client)

    result = json.loads(getattr(server, tool)(FOOD_ID, name="Renamed"))

    assert result["status"] == "error"
    assert f"saved food {saved_id}" in result["message"]
    assert "Check My Foods before retrying" in result["message"]
    assert sum("data" in body for body in state["payloads"]) == 1


@pytest.mark.parametrize(
    "old_version",
    [{}, {"retired": True}, {"retired": True, "duplicateOf": FOOD_ID + 2}],
)
def test_update_custom_food_raises_on_unexplained_new_id(tmp_path, old_version):
    """A different id that the old food doesn't point at means add_food created
    a copy; surface that rather than report success."""
    client, _ = make_cold_client(
        tmp_path,
        [
            custom_food(),
            {"result": "SUCCESS", "id": FOOD_ID + 1},
            custom_food(**old_version),
        ],
    )

    with pytest.raises(
        CronometerError, match=f"Unexpected ID {FOOD_ID + 1}.*before retrying"
    ):
        client.update_custom_food(FOOD_ID, name="Renamed")


def test_update_custom_food_follows_a_replacement_id(tmp_path):
    """Cronometer can save an edit as a new version and retire the old one."""
    client, state = make_cold_client(
        tmp_path,
        [
            custom_food(),
            {"result": "SUCCESS", "id": FOOD_ID + 1},
            custom_food(retired=True, duplicateOf=FOOD_ID + 1),
        ],
    )

    result = client.update_custom_food(FOOD_ID, name="Renamed")

    assert state["payloads"][2]["id"] == FOOD_ID
    assert result == {
        "food_id": FOOD_ID + 1,
        "name": "Renamed",
        "previous_food_id": FOOD_ID,
    }


# ---------------------------------------------------------------------------
# retire_custom_food
# ---------------------------------------------------------------------------


def test_retire_custom_food_skips_upsert_to_avoid_creating_a_copy(tmp_path):
    client, state = make_cold_client(tmp_path, [custom_food(), DELETED])

    result = client.retire_custom_food(FOOD_ID)

    _, delete = state["payloads"]
    assert delete["id"] == FOOD_ID
    assert delete["retire"] is True
    assert "data" not in delete
    assert result == {"food_id": FOOD_ID, "name": "Test Food", "retired": True}


def test_retire_custom_food_leaves_retired_versions_alone(tmp_path):
    food = custom_food(retired=True, duplicateOf=FOOD_ID + 1)
    client, state = make_cold_client(tmp_path, [food])
    result = client.retire_custom_food(FOOD_ID)
    assert result["retired"] is True
    assert result["replacement_food_id"] == FOOD_ID + 1
    assert state["post"] == 1


@pytest.mark.parametrize("food", [custom_food(source="USDA"), custom_food(owner=43)])
def test_retire_custom_food_refuses_other_foods(tmp_path, food):
    client, state = make_cold_client(tmp_path, [food, OK])

    with pytest.raises(CronometerError, match="not a custom food"):
        client.retire_custom_food(FOOD_ID)

    assert len(state["payloads"]) == 1


def test_retire_custom_food_refuses_recipes(tmp_path):
    client, state = make_cold_client(tmp_path, [recipe(), OK])

    with pytest.raises(CronometerError, match="recipe"):
        client.retire_custom_food(FOOD_ID)

    assert len(state["payloads"]) == 1


# ---------------------------------------------------------------------------
# delete_recipe
# ---------------------------------------------------------------------------


def test_delete_recipe_retires_by_default(tmp_path):
    client, state = make_cold_client(tmp_path, [recipe(), DELETED])

    result = client.delete_recipe(FOOD_ID)

    sent = state["payloads"][1]
    assert sent["id"] == FOOD_ID
    assert sent["retire"] is True
    assert sent["config"] == {"call_version": 1}
    assert len(state["payloads"]) == 2  # recent foods untouched
    assert result == {
        "food_id": FOOD_ID,
        "name": "Test Recipe",
        "meal": False,
        "permanent": False,
    }


def test_delete_recipe_permanent_deletes_and_clears_recent_foods(tmp_path):
    client, state = make_cold_client(tmp_path, [recipe(), DELETED, DELETED])

    result = client.delete_recipe(FOOD_ID, permanent=True)

    assert "retire" not in state["payloads"][1]
    assert state["payloads"][1]["id"] == FOOD_ID
    assert state["payloads"][2]["servingFoodIds"] == [FOOD_ID]
    assert state["payloads"][2]["config"] == {"call_version": 2}
    assert result["permanent"] is True


def test_delete_recipe_accepts_saved_meals(tmp_path):
    client, _ = make_cold_client(tmp_path, [recipe(meal=True), DELETED])

    assert client.delete_recipe(FOOD_ID)["meal"] is True


@pytest.mark.parametrize("failure", ["timeout", "api_error"])
def test_delete_recipe_cleanup_failure_preserves_tool_success(
    tmp_path, monkeypatch, failure
):
    from cronometer_api_mcp import server

    client, _ = make_cold_client(
        tmp_path, [recipe(), DELETED, {"result": "FAIL", "error": "cleanup failed"}]
    )
    real_post = client._http.post
    endpoints = []

    def post(endpoint, json=None):
        endpoints.append(endpoint)
        if endpoint == "/api/v2/delete_recent_foods" and failure == "timeout":
            raise httpx.ReadTimeout("Cleanup timed out")
        return real_post(endpoint, json=json)

    monkeypatch.setattr(client._http, "post", post)
    monkeypatch.setattr(server, "_get_client", lambda: client)

    result = json.loads(server.delete_recipe(FOOD_ID, permanent=True))

    assert result == {
        "status": "success",
        "food_id": FOOD_ID,
        "name": "Test Recipe",
        "meal": False,
        "permanent": True,
        "warning": (
            "Recipe was permanently deleted, but its recent-foods "
            "entry could not be cleared."
        ),
    }
    assert endpoints[:3] == [
        "/api/v2/get_food",
        "/api/v2/del_food",
        "/api/v2/delete_recent_foods",
    ]
    assert endpoints.count("/api/v2/del_food") == 1


@pytest.mark.parametrize(
    "food",
    [custom_food(), recipe(source="USDA")],
    ids=["plain custom food", "database food"],
)
def test_delete_recipe_refuses_non_recipes(tmp_path, food):
    client, state = make_cold_client(tmp_path, [food, DELETED])

    with pytest.raises(CronometerError, match="not a recipe or meal"):
        client.delete_recipe(FOOD_ID)

    assert len(state["payloads"]) == 1


def test_delete_recipe_raises_when_server_fails(tmp_path):
    client, state = make_cold_client(
        tmp_path, [recipe(), {"result": "FAIL", "error": "nope"}]
    )
    # A FAIL triggers one re-login and retry; keep failing so it surfaces.
    with pytest.raises(CronometerError):
        client.delete_recipe(FOOD_ID)

    assert all("servingFoodIds" not in p for p in state["payloads"])


# ---------------------------------------------------------------------------
# Per-food locking
# ---------------------------------------------------------------------------


def test_edit_holds_the_food_lock_from_fetch_through_save(tmp_path):
    """Hold the lock across each read and write, then release it."""
    client, _ = make_cold_client(tmp_path, [custom_food(), OK, custom_food(), DELETED])
    lock = client._food_lock(FOOD_ID)
    seen: list[tuple[str, bool]] = []
    real_post = client._http.post

    def spying_post(endpoint, json=None):
        seen.append((endpoint, lock.locked()))
        return real_post(endpoint, json=json)

    client._http.post = spying_post  # type: ignore[method-assign]

    client.update_custom_food(FOOD_ID, name="Renamed")
    client.retire_custom_food(FOOD_ID)

    assert seen == [
        ("/api/v2/get_food", True),
        ("/api/v2/add_food", True),
        ("/api/v2/get_food", True),
        ("/api/v2/del_food", True),
    ]
    assert not lock.locked()
    assert client._food_lock(FOOD_ID) is lock  # one lock per food id


def test_concurrent_edits_of_one_food_are_serialized(tmp_path):
    """add_food replaces the whole object, so two interleaved
    fetch-modify-save cycles would clobber each other (or resurrect a food
    the other just retired). The second caller must not fetch until the first
    has saved."""
    client, state = make_cold_client(
        tmp_path, [custom_food(), OK, custom_food(), DELETED]
    )
    first_fetched = threading.Event()
    release_first = threading.Event()
    calls: list[tuple[str, str]] = []
    real_post = client._http.post

    def stalling_post(endpoint, json=None):
        me = threading.current_thread().name
        calls.append((me, endpoint))
        if me == "first" and endpoint == "/api/v2/get_food":
            first_fetched.set()
            release_first.wait(timeout=5)
        return real_post(endpoint, json=json)

    client._http.post = stalling_post  # type: ignore[method-assign]

    first = threading.Thread(
        target=client.update_custom_food,
        args=(FOOD_ID,),
        kwargs={"name": "A"},
        name="first",
    )
    second = threading.Thread(
        target=client.retire_custom_food, args=(FOOD_ID,), name="second"
    )
    first.start()
    assert first_fetched.wait(timeout=5)
    second.start()
    second.join(timeout=0.2)
    assert second.is_alive()  # blocked on the lock, has not fetched
    assert calls == [("first", "/api/v2/get_food")]

    release_first.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not first.is_alive() and not second.is_alive()
    assert calls == [
        ("first", "/api/v2/get_food"),
        ("first", "/api/v2/add_food"),
        ("second", "/api/v2/get_food"),
        ("second", "/api/v2/del_food"),
    ]
    assert state["payloads"][1]["data"]["name"] == "A"
    assert state["payloads"][3]["retire"] is True


# ---------------------------------------------------------------------------
# update_recipe
# ---------------------------------------------------------------------------

APPLE = {
    "id": 5442,
    "measures": [{"id": 14990, "name": "g", "value": 1, "amount": 1}],
    "translations": [{"translationId": 8463}],
    "nutrients": [{"id": 208, "amount": 52}, {"id": 203, "amount": 0.3}],
}
BANANA = {
    "id": 5433,
    "measures": [{"id": 14965, "name": "g", "value": 1, "amount": 1}],
    "translations": [{"translationId": 8445}],
    "nutrients": [{"id": 208, "amount": 89}, {"id": 203, "amount": 1.1}],
}


def stored_recipe(**overrides) -> dict:
    """A recipe as get_food returns it after create_recipe: 100 g apple +
    100 g banana, default serving = the whole 200 g batch."""
    food = recipe()
    food.update(
        defaultMeasureId=1,
        measures=[
            {"id": 1, "name": "Serving", "value": 200, "amount": 1, "type": "Weight"},
            {"id": 2, "name": "full recipe", "value": 200, "amount": 1},
            {"id": 3, "name": "g", "value": 1, "amount": 1, "type": "Weight"},
        ],
        ingredients=[
            {"id": 11, "foodId": 5442, "measureId": 14990, "grams": 100},
            {"id": 12, "foodId": 5433, "measureId": 14965, "grams": 100},
        ],
        translations=[
            {"translationId": 1, "name": "Test Recipe", "languageCode": "en"}
        ],
    )
    food.update(overrides)
    return food


def test_update_recipe_recalculates_nutrients_and_batch_measures(tmp_path):
    client, state = make_cold_client(
        tmp_path, [stored_recipe(), {"foods": [APPLE, BANANA]}, OK]
    )

    result = client.update_recipe(FOOD_ID, ingredients=[(5442, 150), (5433, 100)])

    data = state["payloads"][2]["data"]
    assert data["id"] == FOOD_ID
    assert [(i["foodId"], i["grams"]) for i in data["ingredients"]] == [
        (5442, 150.0),
        (5433, 100.0),
    ]
    energy = {n["id"]: n["amount"] for n in data["nutrients"]}[208]
    assert energy == pytest.approx((52 * 1.5 + 89) / 250 * 100)
    values = {m["name"]: (m["id"], m["value"]) for m in data["measures"]}
    assert values["full recipe"] == (2, 250)
    assert values["Serving"] == (1, 250)  # was the whole batch, stays so
    assert values["g"] == (3, 1)  # never dropped: the server refuses that
    assert result == {
        "food_id": FOOD_ID,
        "name": "Test Recipe",
        "total_grams": 250,
        "ingredient_count": 2,
    }


def test_update_recipe_follows_a_replacement_id(tmp_path):
    client, _ = make_cold_client(
        tmp_path,
        [
            stored_recipe(),
            {"result": "SUCCESS", "id": FOOD_ID + 1},
            stored_recipe(retired=True, duplicateOf=FOOD_ID + 1),
        ],
    )

    result = client.update_recipe(FOOD_ID, name="Renamed")

    assert result["food_id"] == FOOD_ID + 1
    assert result["previous_food_id"] == FOOD_ID


def test_update_recipe_keeps_a_partial_serving(tmp_path):
    food = stored_recipe()
    food["measures"][0]["value"] = 50  # a quarter of the batch
    client, state = make_cold_client(tmp_path, [food, {"foods": [APPLE, BANANA]}, OK])

    client.update_recipe(FOOD_ID, ingredients=[(5442, 150), (5433, 100)])

    serving = state["payloads"][2]["data"]["measures"][0]
    assert serving["value"] == 50


def test_update_recipe_rename_only_touches_name_and_translation(tmp_path):
    client, state = make_cold_client(tmp_path, [stored_recipe(), OK])

    client.update_recipe(FOOD_ID, name="Renamed", serving_grams=80)

    data = state["payloads"][1]["data"]
    assert data["name"] == "Renamed"
    assert data["translations"][0]["name"] == "Renamed"
    assert data["ingredients"] == stored_recipe()["ingredients"]
    assert data["measures"][0]["value"] == 80
    assert "messages" not in data


def serving_based_recipe() -> dict:
    return stored_recipe(
        meal=False,
        nutrients=[{"id": 208, "amount": 141}],
        measures=[
            {"id": 1, "name": "Serving", "value": 1, "amount": 1, "type": "Recipe"},
            {
                "id": 2,
                "name": "full recipe",
                "value": 1,
                "amount": 1,
                "type": "Recipe",
            },
        ],
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ingredients": [(5442, 100), (5433, 100)]},
        {"serving_grams": 50},
        {"ingredients": [(5442, 150), (5433, 100)], "serving_grams": 50},
    ],
)
def test_update_recipe_refuses_serving_based_nutrition_edits(tmp_path, kwargs):
    responses = [serving_based_recipe()]
    if "ingredients" in kwargs:
        responses.append({"foods": [APPLE, BANANA]})
    client, state = make_cold_client(tmp_path, [*responses, OK])

    with pytest.raises(CronometerError, match="serving-based"):
        client.update_recipe(FOOD_ID, **kwargs)

    assert len(state["payloads"]) == 1  # only get_food; no ingredient fetch or save


def test_update_recipe_serving_based_metadata_keeps_nutrition(tmp_path):
    client, state = make_cold_client(tmp_path, [serving_based_recipe(), OK])

    client.update_recipe(FOOD_ID, name="Renamed", comments="New instructions")

    data = state["payloads"][1]["data"]
    assert data["name"] == data["translations"][0]["name"] == "Renamed"
    assert data["comments"] == "New instructions"
    for key in ("ingredients", "nutrients", "measures", "defaultMeasureId"):
        assert data[key] == serving_based_recipe()[key]


@pytest.mark.parametrize("ingredients", [None, [(5442, 150), (5433, 100)]])
def test_update_recipe_refuses_resizing_full_recipe(tmp_path, ingredients):
    responses = [stored_recipe(defaultMeasureId=2)]
    if ingredients is not None:
        responses.append({"foods": [APPLE, BANANA]})
    client, state = make_cold_client(tmp_path, [*responses, OK])

    with pytest.raises(CronometerError, match="full recipe.*default serving"):
        client.update_recipe(FOOD_ID, ingredients=ingredients, serving_grams=50)

    assert all("data" not in payload for payload in state["payloads"])


@pytest.mark.parametrize(
    ("ingredients", "serving_grams", "expected_grams", "expected_energy"),
    [
        (None, 200, 200, 141),
        ([(5442, 150), (5433, 100)], None, 250, 167),
        ([(5442, 150), (5433, 100)], 250, 250, 167),
    ],
)
def test_update_recipe_full_recipe_default_keeps_batch_nutrition(
    tmp_path, monkeypatch, ingredients, serving_grams, expected_grams, expected_energy
):
    food = stored_recipe(defaultMeasureId=2, nutrients=[{"id": 208, "amount": 70.5}])
    responses = [food]
    if ingredients is not None:
        responses.append({"foods": [APPLE, BANANA]})
    client, state = make_cold_client(tmp_path, [*responses, OK])

    result = client.update_recipe(
        FOOD_ID, ingredients=ingredients, serving_grams=serving_grams
    )

    saved = state["payloads"][-1]["data"]
    measures = {m["id"]: m for m in saved["measures"]}
    assert saved["defaultMeasureId"] == 2
    assert measures[2]["value"] == result["total_grams"] == expected_grams
    assert measures[3]["value"] == 1
    monkeypatch.setattr(client, "get_foods", lambda ids: [saved])
    monkeypatch.setattr(client, "get_nutrient_definitions", dict)
    diary = client.enrich_diary_servings(
        {
            "diary": [
                {
                    "type": "Serving",
                    "foodId": FOOD_ID,
                    "measureId": 2,
                    "grams": measures[2]["value"],
                }
            ]
        }
    )
    energy = next(n for n in diary["diary"][0]["nutrients"] if n["id"] == 208)
    assert energy["amount"] == pytest.approx(expected_energy)


@pytest.mark.parametrize(
    ("food", "message"),
    [
        (custom_food(), "not a recipe"),
        (stored_recipe(meal=True), "saved meal"),
    ],
    ids=["plain food", "meal"],
)
def test_update_recipe_refuses_non_recipes(tmp_path, food, message):
    client, state = make_cold_client(tmp_path, [food, OK])

    with pytest.raises(CronometerError, match=message):
        client.update_recipe(FOOD_ID, name="x")
    assert len(state["payloads"]) == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "needs name"),
        ({"name": " "}, "empty"),
        ({"serving_grams": 0}, "positive"),
        ({"ingredients": []}, "empty"),
    ],
)
def test_update_recipe_validates_before_any_request(tmp_path, kwargs, message):
    client, state = make_cold_client(tmp_path, [stored_recipe(), OK])

    with pytest.raises(ValueError, match=message):
        client.update_recipe(FOOD_ID, **kwargs)
    assert state["payloads"] == []


# ---------------------------------------------------------------------------
# cooked weight
# ---------------------------------------------------------------------------

WET_APPLE = {**APPLE, "nutrients": [*APPLE["nutrients"], {"id": 255, "amount": 86}]}
WET_BANANA = {**BANANA, "nutrients": [*BANANA["nutrients"], {"id": 255, "amount": 75}]}
FOODS = {"foods": [WET_APPLE, WET_BANANA]}


def wet_recipe(**overrides) -> dict:
    """stored_recipe with the nutrients its 200 g of ingredients add up to."""
    nutrients = [{"id": 208, "amount": 70.5}, {"id": 255, "amount": 80.5}]
    return stored_recipe(nutrients=nutrients, **overrides)


def cooked_recipe() -> dict:
    food = wet_recipe(properties={"cooked_weight": "150.0"})
    for measure in food["measures"][:2]:
        measure["value"] = 150
    food["nutrients"] = [{"id": 208, "amount": 94}, {"id": 255, "amount": 74}]
    return food


def batch_totals(data: dict) -> dict[int, float]:
    full = next(m["value"] for m in data["measures"] if m["name"] == "full recipe")
    return {n["id"]: n["amount"] * full / 100 for n in data["nutrients"]}


def test_cooked_weight_is_stored_the_way_the_app_does(tmp_path):
    client, state = make_cold_client(tmp_path, [wet_recipe(), FOODS, OK])

    client.update_recipe(FOOD_ID, cooked_grams=150)

    data = state["payloads"][2]["data"]
    assert data["properties"] == {"cooked_weight": "150.0"}
    values = {m["name"]: m["value"] for m in data["measures"]}
    assert values == {"Serving": 150, "full recipe": 150, "g": 1}
    totals = batch_totals(data)
    assert totals[208] == pytest.approx(141)
    assert totals[255] == pytest.approx(161 - 50)


@pytest.mark.parametrize(
    ("grams", "full"), [(150, 150), (180, 180), (260, 260), (0, 200)]
)
def test_cooked_weight_can_be_changed_and_removed(tmp_path, grams, full):
    client, state = make_cold_client(tmp_path, [cooked_recipe(), FOODS, OK])

    client.update_recipe(FOOD_ID, cooked_grams=grams)

    data = state["payloads"][2]["data"]
    assert data["properties"] == ({"cooked_weight": f"{grams}.0"} if grams else {})
    assert [m["value"] for m in data["measures"][:2]] == [full, full]
    totals = batch_totals(data)
    assert totals[208] == pytest.approx(141, abs=1e-4)
    assert totals[255] == pytest.approx(161 - max(0, 200 - full), abs=1e-4)


def test_cooked_weight_keeps_a_partial_serving(tmp_path):
    food = wet_recipe()
    food["measures"][0]["value"] = 50
    client, state = make_cold_client(tmp_path, [food, FOODS, OK])

    client.update_recipe(FOOD_ID, cooked_grams=150)

    assert state["payloads"][2]["data"]["measures"][0]["value"] == 50


def test_new_ingredients_keep_the_cooked_weight(tmp_path):
    client, state = make_cold_client(tmp_path, [cooked_recipe(), FOODS, OK])

    client.update_recipe(FOOD_ID, ingredients=[(5442, 200), (5433, 100)])

    assert len(state["payloads"]) == 3
    data = state["payloads"][2]["data"]
    assert data["properties"] == {"cooked_weight": "150.0"}
    assert [m["value"] for m in data["measures"][:2]] == [150, 150]
    totals = batch_totals(data)
    assert totals[208] == pytest.approx(52 * 2 + 89, abs=1e-4)
    assert totals[255] == pytest.approx(86 * 2 + 75 - 150, abs=1e-4)


@pytest.mark.parametrize(("cooked", "batch"), [(None, 150), (80, 80)])
def test_partial_serving_equal_to_new_raw_weight_stays_partial(tmp_path, cooked, batch):
    food = cooked_recipe()
    food["measures"][0]["value"] = 100
    client, state = make_cold_client(tmp_path, [food, FOODS, OK])

    client.update_recipe(FOOD_ID, ingredients=[(5442, 100)], cooked_grams=cooked)

    data = state["payloads"][-1]["data"]
    assert [m["value"] for m in data["measures"][:2]] == [100, batch]
    assert batch_totals(data)[208] == pytest.approx(52)


@pytest.mark.parametrize("duplicate", [False, True], ids=["missing", "duplicate"])
def test_cooked_weight_requires_one_full_recipe_measure(tmp_path, duplicate):
    food = cooked_recipe()
    if duplicate:
        food["measures"][0].update(name="full recipe", value=50)
    else:
        food["measures"].pop(1)
    client, state = make_cold_client(tmp_path, [food, FOODS, OK])

    with pytest.raises(CronometerError, match="full recipe"):
        client.update_recipe(FOOD_ID, cooked_grams=150)

    assert len(state["payloads"]) == 1


@pytest.mark.parametrize("grams", [30, 0])
def test_cooked_weight_refuses_incomplete_ingredient_lookup(tmp_path, grams):
    client, state = make_cold_client(
        tmp_path, [cooked_recipe(), {"foods": [WET_APPLE]}, OK]
    )

    with pytest.raises(CronometerError, match="5433"):
        client.update_recipe(FOOD_ID, cooked_grams=grams)

    assert len(state["payloads"]) == 2


def test_too_light_a_cooked_weight_saves_nothing(tmp_path):
    client, state = make_cold_client(tmp_path, [wet_recipe(), FOODS, OK])

    with pytest.raises(CronometerError, match="too light"):
        client.update_recipe(FOOD_ID, cooked_grams=30)

    assert len(state["payloads"]) == 2  # get_food and get_foods only


def test_ingredients_without_water_data_do_not_block_a_cooked_weight(tmp_path):
    client, state = make_cold_client(
        tmp_path, [wet_recipe(), {"foods": [APPLE, BANANA]}, OK]
    )

    client.update_recipe(FOOD_ID, cooked_grams=30)

    assert batch_totals(state["payloads"][2]["data"])[255] == 0


def test_cooked_weight_needs_a_weight_based_recipe(tmp_path):
    food = wet_recipe()
    food["measures"][0]["type"] = "Recipe"
    client, state = make_cold_client(tmp_path, [food, OK])

    with pytest.raises(CronometerError, match="weight-based"):
        client.update_recipe(FOOD_ID, cooked_grams=150)

    assert len(state["payloads"]) == 1


@pytest.mark.parametrize("grams", [-1, float("inf"), float("nan")])
def test_invalid_cooked_weight_is_rejected_before_any_request(tmp_path, grams):
    client, state = make_cold_client(tmp_path, [])
    with pytest.raises(ValueError, match="cooked_grams"):
        client.update_recipe(FOOD_ID, cooked_grams=grams)
    with pytest.raises(ValueError, match="cooked_grams"):
        client.create_recipe("Soup", ingredients=[(5442, 100)], cooked_grams=grams)
    assert not state["payloads"]


def test_create_recipe_rejects_zero_cooked_weight(tmp_path):
    client, state = make_cold_client(tmp_path, [])
    with pytest.raises(ValueError, match="cooked_grams"):
        client.create_recipe("Soup", ingredients=[(5442, 100)], cooked_grams=0)
    assert not state["payloads"]


@pytest.mark.parametrize(("serving_grams", "serving"), [(None, 150), (50, 50)])
def test_create_recipe_with_a_cooked_weight(tmp_path, serving_grams, serving):
    client, state = make_cold_client(tmp_path, [FOODS, OK])

    result = client.create_recipe(
        "Compote",
        ingredients=[(5442, 100), (5433, 100)],
        serving_grams=serving_grams,
        cooked_grams=150,
    )

    assert len(state["payloads"]) == 2
    data = state["payloads"][1]["data"]
    assert data["properties"] == {
        "advancedServingSize": "false",
        "cooked_weight": "150.0",
    }
    values = {m["name"]: m["value"] for m in data["measures"]}
    assert (values["Serving"], values["full recipe"]) == (serving, 150)
    assert batch_totals(data)[208] == pytest.approx(141, abs=1e-4)
    assert result["total_grams"] == 200


def test_create_recipe_can_use_full_recipe_as_default(tmp_path):
    client, state = make_cold_client(tmp_path, [FOODS, OK])

    client.create_recipe(
        "Compote",
        ingredients=[(5442, 100), (5433, 100)],
        serving_name="full recipe",
        cooked_grams=150,
    )

    data = state["payloads"][-1]["data"]
    assert data["measures"][0]["name"] == "full recipe"
    assert [m["value"] for m in data["measures"] if m["name"] == "full recipe"] == [150]
    assert batch_totals(data)[208] == pytest.approx(141)


def test_create_recipe_refuses_partial_serving_named_full_recipe(tmp_path):
    client, state = make_cold_client(tmp_path, [FOODS, OK])

    with pytest.raises(ValueError, match="full recipe"):
        client.create_recipe(
            "Compote",
            ingredients=[(5442, 100), (5433, 100)],
            serving_name="full recipe",
            serving_grams=50,
            cooked_grams=150,
        )

    assert all("data" not in payload for payload in state["payloads"])
