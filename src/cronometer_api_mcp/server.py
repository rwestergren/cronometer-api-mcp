"""MCP server for Cronometer nutrition data via the mobile REST API."""

import asyncio
import json
import logging
import os
import re
import sys
import threading
from datetime import date, time, timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Annotated, Literal

from mcp.extensions.skills.server import Skills
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import CronometerClient, meal_serving, recipe_cooked_grams

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
_WRITE_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)


def _server_version() -> str:
    """Version reported in serverInfo.

    Read from installed package metadata so the release tag (which publish.yml
    stamps into pyproject.toml) is the single source of truth. The field is
    display-only, so a missing distribution degrades to "" rather than failing.
    """
    try:
        return _pkg_version("cronometer-api-mcp")
    except PackageNotFoundError:
        return ""


mcp = MCPServer(
    "cronometer",
    instructions=(
        "Cronometer MCP server for nutrition tracking via the mobile REST API. "
        "Provides access to food search, diary management, daily nutrition data, "
        "macro targets, biometrics, and fasting history from Cronometer. "
        "Use get_recent_foods or get_frequent_foods to find remembered foods for "
        "'my usual' requests; fall back to search_foods when none fits. "
        "Use get_food_details for nutrition info "
        "and serving sizes, add_food_entry to log meals, and get_food_log to "
        "review what was eaten. For relative-date questions, prefer relative inputs "
        "(today, yesterday, N days ago) in get_food_log, get_daily_nutrition, and "
        "get_nutrition_scores instead of calculating dates from conversation history. "
        "Use get_daily_nutrition(days=N) for calories or nutrients over the "
        "last N calendar days, including today; set date='yesterday' for complete "
        "days only. Relative dates are resolved at call time in the account timezone."
    ),
    version=_server_version(),
    extensions=[Skills(Path(__file__).parent / "skills")],
)

_client: CronometerClient | None = None
# Guards the lazy construction below. SDK 2.x dispatches sync tool handlers on
# worker threads, so concurrent first-calls would otherwise build a client each,
# meaning two logins against a rate-limited endpoint (#3).
_client_lock = threading.Lock()


def _get_client() -> CronometerClient:
    global _client
    if _client is None:
        with _client_lock:
            # Re-check: another thread may have won the race to the lock.
            if _client is None:
                _client = CronometerClient()
    return _client


def _parse_date(d: str | None) -> date | None:
    if d is None:
        return None
    return date.fromisoformat(d)


def _parse_time(t: str | None) -> time | None:
    """Parse an optional 24h time-of-day, "HH:MM" or "HH:MM:SS"."""
    if t is None:
        return None
    try:
        value = t.strip()
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", value):
            raise ValueError
        return time.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"Invalid time '{t}'. Use 24-hour HH:MM or HH:MM:SS, e.g. '08:30'."
        ) from None


def _resolve_read_days(d: str | None, days: int = 1) -> list[date]:
    if type(days) is not int or not 1 <= days <= 31:
        raise ValueError("days must be an integer between 1 and 31.")
    value = d.strip().lower() if d is not None else "today"
    relative = re.fullmatch(r"([0-9]+) days? ago", value)
    try:
        if value in ("today", "yesterday") or relative:
            offset = int(relative[1]) if relative else int(value == "yesterday")
            end = date_module_today() - timedelta(days=offset)
        else:
            end = date.fromisoformat(value)
        return [end - timedelta(days=i) for i in range(days - 1, -1, -1)]
    except (ValueError, OverflowError) as e:
        raise ValueError(
            "Use a valid YYYY-MM-DD date, 'today', 'yesterday', or 'N days ago'; "
            "the entire range must fit within years 1–9999."
        ) from e


def _read_days_response(results: list[dict]) -> str:
    if len(results) == 1:
        return _ok(results[0])
    return _ok(
        {
            "start_date": results[0]["date"],
            "end_date": results[-1]["date"],
            "days": results,
        }
    )


def _ok(data: dict) -> str:
    """Wrap a successful response."""
    return json.dumps({"status": "success", **data}, indent=2)


def _group_echo(group: dict) -> dict:
    """Response field naming the diary group a write was sent to.

    Only for an explicitly named group: "auto" is chosen from the time of day
    inside the client, so there is nothing resolved to report.
    """
    if group["group"] is None:
        return {}
    return {"diary_group": group}


def _err(e: Exception) -> str:
    """Wrap an error response with actionable messages."""
    import httpx

    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        if status == 401 or status == 403:
            msg = "Authentication failed. Cronometer session may have expired -- try again."
        elif status == 429:
            msg = "Rate limit exceeded. Wait a few minutes before retrying."
        elif status == 404:
            msg = f"Resource not found (HTTP {status})."
        else:
            msg = f"Cronometer API error (HTTP {status})."
    elif isinstance(e, httpx.TimeoutException):
        msg = "Request timed out. Cronometer may be slow -- try again."
    elif isinstance(e, httpx.ConnectError):
        msg = "Could not connect to Cronometer. Check network connectivity."
    else:
        msg = f"{type(e).__name__}: {e}"

    return json.dumps({"status": "error", "message": msg})


# ------------------------------------------------------------------
# Diary: read
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
def get_food_log(
    date: str | None = None,
    days: Annotated[int, Field(ge=1, le=31, strict=True)] = 1,
    detail: Literal["full", "compact"] = "full",
    food_id: int | None = None,
) -> str:
    """Get diary entries for one day or the last N calendar days.

    Prefer relative inputs for relative questions, rather than dates calculated
    from conversation history. For calorie/nutrient totals without individual
    entries, prefer get_daily_nutrition(days=N).

    Returns every food entry logged for the day. Each "Serving" entry is
    enriched (best-effort) with the food's name, source, serving_size, servings,
    and that food's own nutrient profile scaled to the amount eaten. Non-food
    entries (exercise, biometrics) carry their own name.

    serving_size defines one portion: quantity units weighing grams in total.
    servings is how many of those portions were consumed. For example,
    serving_size={quantity: 2, unit: "cookies", grams: 30} with servings=1
    means two cookies eaten; servings=0.5 means one cookie eaten. An invalid
    serving_size.quantity is reported as null.

    For serving-based recipes, serving_size.grams is null and the servings
    field counts selected units (e.g. 1 for one Serving or 50 for 50 g via
    the g measure). If the selected measure is unavailable, serving size,
    count, and per-entry nutrients are omitted for these recipes. Other foods
    fall back to their default measure.

    Every diary entry carries diary_group: {group, name}, the meal slot it sits
    in (e.g. {"group": 4, "name": "Dinner"}). Group names are customizable per
    account, so read the meal from this field rather than inferring it from
    the entry's order or time. name is null for a group number the account
    doesn't define. See get_diary_groups for the full list.

    A busy day in "full" detail can be ~170,000 characters, which can exceed
    a client's output limit. Use detail="compact" (and/or food_id) to keep the
    response small.

    Note: the per-entry "nutrients" are each food's individual contribution,
    which is distinct from the day-level nutrition_summary aggregate below.

    Also returns a top-level energy_summary field with pre-computed
    values most relevant to the user:

      - total_target_kcal: daily calorie target dynamically adjusted
        for expenditure and weight goal (equivalent to Cronometer's
        "Total Target" in the Energy Summary screen)
      - consumed_kcal: total calories consumed
      - remaining_kcal: calories remaining to stay on target
        (total_target_kcal - consumed_kcal). Always report this
        when summarizing the user's day. Prefer this over manually
        deriving values from the burn breakdown fields.

    Also returns a nutrition_summary field with consumed totals for every
    nutrient the user tracks in Cronometer (macros plus any tracked
    micronutrients such as saturated fat, cholesterol, or omega-3/6):

      - macros: flat macro totals (energy, protein, carbs, net_carbs, fat,
        fiber, alcohol)
      - nutrients: the full list of tracked nutrients with amounts and units

    Args:
        date: Inclusive end date: YYYY-MM-DD, today, yesterday, or N days ago.
              Defaults to today in the account timezone, resolved at call time.
        days: Number of calendar days, 1–31 (default 1). Includes the end date;
              days=3 includes today, date='yesterday', days=3 excludes today.
        detail: "full" (default) returns every entry as described above.
                "compact" replaces each diary entry with a small object
                without per-entry nutrient arrays: entry_id (the servingId,
                noteId, exerciseId or biometricId that remove_food_entry
                takes), type, name, food_id, measure_id, grams, servings,
                time, order (raw), diary_group ({group, name}, as above),
                kcal, protein_g, carbs_g, fat_g, sodium_mg. Notes also carry
                their text. grams is passed through as-is (null stays null;
                for serving-based recipes it counts selected units). Values that
                cannot be derived are null. energy_summary and
                nutrition_summary are unchanged. Applies to each day.
        food_id: Only entries for this Cronometer food ID (non-food entries
                 are excluded). It narrows the diary list only;
                 energy_summary and nutrition_summary still describe the
                 whole day. Applies in both detail modes and to each day.

    One day returns the usual date/diary/summaries. Multiple days return
    start_date, end_date, and a days list of those objects, oldest first.
    """
    try:
        resolved_days = _resolve_read_days(date, days)
        client = _get_client()
        return _read_days_response(
            [_food_log_for_day(client, day, detail, food_id) for day in resolved_days]
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_diary_groups() -> str:
    """Get the account's diary groups (meal slots) and their names.

    Group names are customizable, so "Lunch" is not always the same slot:
    an account with extra groups such as "Post-workout" shifts every later
    group. Use this to interpret entries from get_food_log, whose `order`
    field carries the group in its upper bits (`order >> 16`):
    `group` here is that number, so an entry with order 196609 is in group 3.

    Returns each group as {group, pref, name, enabled}, in diary order. Group 0
    is a regular slot whose name depends on the account. A group with
    enabled=false is hidden in the app but may still contain older entries.
    """
    try:
        client = _get_client()
        return _ok({"groups": client.get_diary_groups()})
    except Exception as e:
        return _err(e)


# Nutrient ids used by compact entries: key -> nutrient id.
_COMPACT_NUTRIENTS = {
    "kcal": 208,
    "protein_g": 203,
    "carbs_g": 205,
    "fat_g": 204,
    "sodium_mg": 307,
}


def _entry_id(entry: dict):
    """The ID remove_food_entry takes for this entry, whatever its type."""
    for key in ("servingId", "noteId", "exerciseId", "biometricId"):
        if entry.get(key) is not None:
            return entry[key]
    return None


def _compact_entry(entry: dict) -> dict:
    amounts = {
        n.get("id"): n.get("amount")
        for n in entry.get("nutrients") or []
        if isinstance(n, dict)
    }
    out = {
        "entry_id": _entry_id(entry),
        "type": entry.get("type"),
        "name": entry.get("name"),
        "food_id": entry.get("foodId"),
        "measure_id": entry.get("measureId"),
        "grams": entry.get("grams"),
        "servings": entry.get("servings"),
        "time": entry.get("time"),
        "order": entry.get("order"),
        "diary_group": entry.get("diary_group"),
    }
    for key, nid in _COMPACT_NUTRIENTS.items():
        amount = amounts.get(nid)
        out[key] = round(amount, 1) if isinstance(amount, (int, float)) else None
    if entry.get("type") == "Note":
        out["text"] = entry.get("text")
    return out


def _food_log_for_day(
    client: CronometerClient,
    day: date,
    detail: str = "full",
    food_id: int | None = None,
) -> dict:
    if detail not in ("full", "compact"):
        raise ValueError("detail must be 'full' or 'compact'.")
    data = client.get_diary(day)
    # Filter before enriching so only the kept entries' foods are looked up.
    if (
        food_id is not None
        and isinstance(data, dict)
        and isinstance(data.get("diary"), list)
    ):
        data["diary"] = [
            e
            for e in data["diary"]
            if isinstance(e, dict) and e.get("foodId") == food_id
        ]
    data = client.enrich_diary_servings(data)
    data = client.label_diary_groups(data)
    if (
        detail == "compact"
        and isinstance(data, dict)
        and isinstance(data.get("diary"), list)
    ):
        data["diary"] = [
            _compact_entry(e) for e in data["diary"] if isinstance(e, dict)
        ]

    summary = (data or {}).get("summary") or {}
    target = (summary.get("macros") or {}).get("energy")
    consumed = (summary.get("consumed") or {}).get("total")
    energy_summary: dict | None = None
    if target is not None and consumed is not None:
        energy_summary = {
            "total_target_kcal": target,
            "consumed_kcal": consumed,
            "remaining_kcal": round(target - consumed),
        }

    return {
        "date": day.isoformat(),
        "energy_summary": energy_summary,
        "nutrition_summary": client.get_consumed_nutrients(day),
        "diary": data,
    }


# ------------------------------------------------------------------
# Diary: write
# ------------------------------------------------------------------


@mcp.tool(annotations=_WRITE)
def add_food_entry(
    food_id: int,
    measure_id: int,
    grams: float | None = None,
    date: str | None = None,
    translation_id: int = 0,
    diary_group: str = "auto",
    time: str | None = None,
    measure_unit_count: Annotated[float, Field(gt=0, strict=True)] | None = None,
) -> str:
    """Add a food entry to the Cronometer diary.

    Supply exactly one of grams or measure_unit_count. For a weight-based
    recipe with a 50 g Serving, use measure_unit_count=1 or grams=50 to log
    one serving. With that same measure_id, grams=1 logs one gram.

    For saved meals and remembered foods, reuse food_id and reference_serving's
    measure_id, translation_id, and grams from get_food_details, get_recent_foods,
    or get_frequent_foods. Log a whole meal once, without its individual items.
    Otherwise use search_foods and get_food_details to resolve a serving.

    Args:
        food_id: Numeric food ID from search, My Foods, or a newly saved item.
        measure_id: Measure/unit ID from food details or reference_serving.
        grams: API amount: weight in grams, scaled measure value for Volume or
               Atomic, or selected unit count for Recipe measures.
               Reuse a remembered serving's value unchanged to repeat its amount.
        measure_unit_count: Number of units named by measure_id, including
               fractions (e.g. 0.5 servings or 3 cookies). Looks up the measure
               and converts the count automatically. For Recipe measures,
               select one with quantity 1 in get_food_details.
        date: Date to log as YYYY-MM-DD (defaults to today).
        translation_id: Translation ID from search results (usually 0).
        diary_group: Meal slot: "auto" (default, picks by time of day) or the
                     name of one of the account's diary groups, matched
                     ignoring case and whitespace. "auto" requires unique
                     enabled Breakfast, Lunch, Dinner and Snacks groups;
                     otherwise choose an explicit name from get_diary_groups.
        time: Time of day to log at, 24-hour HH:MM or HH:MM:SS in the account
              timezone (defaults to now). With diary_group "auto", this also
              picks the meal slot, so logging lunch late still lands in lunch.
    """
    try:
        if (grams is None) == (measure_unit_count is None):
            raise ValueError("Supply exactly one of grams or measure_unit_count.")
        client = _get_client()
        group = client.resolve_diary_group(diary_group)
        day = _parse_date(date)
        at = _parse_time(time)
        if measure_unit_count is not None:
            grams = client.serving_amount_for_units(
                food_id, measure_id, measure_unit_count
            )
        result = client.add_serving(
            food_id=food_id,
            measure_id=measure_id,
            grams=grams,
            translation_id=translation_id,
            day=day,
            diary_group=group["group"],
            at=at,
        )
        return _ok(
            {
                "entry": result,
                **_group_echo(group),
                "note": "Use the serving ID to remove this entry with remove_food_entry.",
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def update_food_entry(
    entry_id: str,
    date: str | None = None,
    grams: float | None = None,
    measure_id: int | None = None,
    diary_group: str | None = None,
) -> str:
    """Change a logged food entry: its amount, its measure, or its meal.

    Use get_food_log to find the entry ID. Pass only what should change.

    Args:
        entry_id: Serving/entry ID from get_food_log.
        date: Date the entry is logged on as YYYY-MM-DD (defaults to today).
        grams: New weight of the serving in grams. Only supported for weight-based
            foods and recipes; change serving-based recipe amounts in Cronometer.
        measure_id: New measure/unit ID from get_food_details (the amount is
            still given in grams).
        diary_group: Move to another meal: the name of one of the account's
            enabled diary groups (see get_diary_groups), matched ignoring case
            and whitespace. "auto" is not accepted here.
    """
    try:
        client = _get_client()
        group = None
        if diary_group is not None:
            group = client.resolve_diary_group(diary_group)
            if group["group"] is None:
                raise ValueError(
                    'diary_group "auto" cannot move an entry; name the target '
                    "group (see get_diary_groups)."
                )
        entry = client.update_serving(
            entry_id,
            _parse_date(date),
            grams=grams,
            measure_id=measure_id,
            diary_group=group["group"] if group else None,
        )
        return _ok({"entry": entry, **(_group_echo(group) if group else {})})
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def remove_food_entry(
    entry_ids: list[str],
    date: str | None = None,
) -> str:
    """Remove one or more entries from the Cronometer diary.

    Works for every entry type in get_food_log's diary: foods (servingId),
    exercises (exerciseId), notes (noteId) and biometrics such as a weight
    (biometricId).

    Args:
        entry_ids: List of entry IDs to remove.
        date: Date the entries belong to as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        day = _parse_date(date)
        result = client.delete_entries(entry_ids, day)
        return _ok(
            {
                "removed": result.get("removed", []),
                "count": result.get("count", 0),
                "date": date or str(date_module_today()),
            }
        )
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Diary: notes
# ------------------------------------------------------------------


@mcp.tool(annotations=_WRITE)
def add_note(
    text: str,
    date: str | None = None,
    diary_group: str = "auto",
    time: str | None = None,
) -> str:
    """Add a note to a diary day.

    Notes show up in get_food_log's diary as entries of type "Note". Remove
    one with remove_food_entry and its noteId.

    Args:
        text: The note text.
        date: Date as YYYY-MM-DD (defaults to today).
        diary_group: Meal slot the note sits in: "auto" (default, picks by
            time of day) or the name of one of the account's diary groups,
            matched ignoring case and whitespace. "auto" requires unique
            enabled Breakfast, Lunch, Dinner and Snacks groups; otherwise
            choose an explicit name from get_diary_groups.
        time: Time of day for the note, 24-hour HH:MM or HH:MM:SS in the
            account timezone (defaults to now). With diary_group "auto", this
            also picks the meal slot.
    """
    try:
        client = _get_client()
        group = client.resolve_diary_group(diary_group)
        note = client.add_note(
            text, _parse_date(date), group["group"], at=_parse_time(time)
        )
        return _ok({"note": note, **_group_echo(group)})
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def update_note(note_id: int, text: str, date: str | None = None) -> str:
    """Replace the text of a diary note.

    Args:
        note_id: noteId of the note, from get_food_log.
        text: The new note text.
        date: Date the note is on as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        return _ok({"note": client.update_note(note_id, text, _parse_date(date))})
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Diary: management
# ------------------------------------------------------------------


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def mark_day_complete(date: str, complete: bool = True) -> str:
    """Mark a diary day as complete or incomplete.

    Args:
        date: Date to mark as YYYY-MM-DD.
        complete: True to mark complete, False for incomplete.
    """
    try:
        client = _get_client()
        day = _parse_date(date)
        result = client.mark_day_complete(day, complete)
        status = "complete" if complete else "incomplete"
        return _ok(
            {
                "date": date,
                "marked": status,
                "result": result,
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE)
def copy_day(date: str | None = None) -> str:
    """Copy all diary entries from the previous day to the given date.

    Additive -- does not remove existing entries on the destination date.

    Args:
        date: Destination date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        day = _parse_date(date)
        result = client.copy_day(to_day=day)
        return _ok(
            {
                "destination_date": date or str(date_module_today()),
                "result": result,
            }
        )
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Nutrition
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
def get_daily_nutrition(
    date: str | None = None,
    days: Annotated[int, Field(ge=1, le=31, strict=True)] = 1,
) -> str:
    """Get consumed macro and micronutrient totals for one or more days.

    Use days=N for calories/nutrients over the last N calendar days. Prefer
    relative inputs over dates calculated from conversation history.

    Returns the amounts actually consumed for the day, covering every nutrient
    the user tracks in Cronometer (i.e. has a target set for). The response has:

      - summary: flat macro totals (energy, protein, carbs, net_carbs, fat,
        fiber, alcohol). A value is null if that macro isn't tracked.
      - nutrients: the full list of tracked nutrients, each with id, name,
        amount, unit, category, and confidence.

    A nutrient only appears if it's tracked in Cronometer. To surface e.g.
    saturated fat, cholesterol, or trans fat, set a target for it in Cronometer
    and it will flow through automatically.

    Args:
        date: Inclusive end date: YYYY-MM-DD, today, yesterday, or N days ago.
              Defaults to today in the account timezone, resolved at call time.
        days: Number of calendar days, 1–31 (default 1). Includes the end date;
              days=3 includes today, date='yesterday', days=3 excludes today.

    One day returns date, summary, and nutrients. Multiple days return
    start_date, end_date, and a days list of those objects, oldest first.
    """
    try:
        resolved_days = _resolve_read_days(date, days)
        client = _get_client()
        results = []
        for day in resolved_days:
            data = client.get_consumed_nutrients(day)
            results.append(
                {
                    "date": day.isoformat(),
                    "summary": data["macros"],
                    "nutrients": data["nutrients"],
                }
            )
        return _read_days_response(results)
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_nutrition_scores(date: str | None = None) -> str:
    """Get nutrition scores with per-nutrient consumed amounts and category grades.

    Returns category scores (All Targets, Vitamins, Minerals, Electrolytes,
    Antioxidants, Immune Support, Metabolism, Bone Health) with the actual
    consumed amount and confidence level for each tracked nutrient.

    This is the richest nutrition endpoint -- use it when you need to know
    both how much of each nutrient was consumed AND how close each is to
    the target.

    Args:
        date: YYYY-MM-DD, today, yesterday, or N days ago. Defaults to today
              in the account timezone, resolved at call time. Prefer relative
              inputs for relative questions over dates from conversation history.
    """
    try:
        client = _get_client()
        day = _resolve_read_days(date)[0]
        data = client.get_nutrition_scores(day)
        return _ok(
            {
                "date": day.isoformat(),
                "scores": data,
            }
        )
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Food search and details
# ------------------------------------------------------------------


def _remembered_foods(
    sort: Literal["recent", "frequent"], query: str | None, limit: int
) -> dict:
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer between 1 and 50.")
    client = _get_client()
    rows = (
        client.get_recent_foods() if sort == "recent" else client.get_frequent_foods()
    )
    available_count = len(rows)
    if query:
        needle = query.strip().casefold()
        rows = [
            row for row in rows if needle in (row["food"].get("name") or "").casefold()
        ]

    foods = []
    for row in rows[:limit]:
        food = row["food"]
        serving = row["serving"]
        measure = next(
            (
                m
                for m in food.get("measures", [])
                if m.get("id") == serving.get("measureId")
            ),
            None,
        )
        order = serving.get("order")
        group = order >> 16 if type(order) is int and order >= 0 else None
        foods.append(
            {
                "food_id": food.get("id"),
                "name": food.get("name"),
                "source": food.get("source"),
                "retired": food.get("retired"),
                "recent_count": row["count"],
                "reference_serving": {
                    "measure_id": serving.get("measureId"),
                    "translation_id": serving.get("translationId"),
                    "grams": serving.get("grams"),
                    "measure": {
                        "name": measure.get("name"),
                        "type": measure.get("type"),
                        "quantity": measure.get("amount"),
                        "value": measure.get("value"),
                    }
                    if measure is not None
                    else None,
                    "date": serving.get("day"),
                    "time": serving.get("time"),
                    "diary_group_number": group,
                },
            }
        )
    return {
        "sort": sort,
        "query": query,
        "available_count": available_count,
        "count": len(foods),
        "foods": foods,
    }


def _my_food_items(items: list[dict], kind: str) -> list[dict]:
    return [
        {"food_id": item["id"], "name": item["name"], "kind": kind} for item in items
    ]


@mcp.tool(annotations=_READ_ONLY)
def get_recent_foods(
    query: str | None = None,
    limit: Annotated[int, Field(ge=1, le=50, strict=True)] = 50,
) -> str:
    """Find remembered foods in Cronometer's Most Recent order.

    Prefer this for "my usual X"; fall back to search_foods if nothing fits.
    Reverses the native response rather than sorting diary dates. The native
    list is limited (observed 50 foods), with no date window or pagination.

    Each food has recent_count (a ranking counter, not an exact use total)
    and reference_serving. Its IDs and grams can be reused with add_food_entry;
    the reference is not necessarily the latest existing or most common entry.
    For Recipe measures, grams counts units of the selected measure.
    measure contains the selected measure's name/type/quantity and native value;
    null means unresolved: use get_food_details. Resolve diary_group_number to
    an enabled name with get_diary_groups when reusing the meal slot.

    Args:
        query: Optional case-insensitive name substring, filtered before limit.
        limit: Maximum results, 1–50 (default 50). Applies to the native list only.

    Returns foods, count, and available_count (native size before filtering).
    """
    try:
        return _ok(_remembered_foods("recent", query, limit))
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_frequent_foods(
    query: str | None = None,
    limit: Annotated[int, Field(ge=1, le=50, strict=True)] = 50,
) -> str:
    """Find remembered foods ranked by Cronometer's frequency counter.

    Uses the same native candidate list as get_recent_foods (observed 50 foods),
    sorted by descending recent_count; ties retain recent order. Counts are
    ranking signals, not lifetime or N-day diary totals. No date window or
    pagination is available. Fall back to search_foods if nothing fits.

    Each food includes reference_serving's IDs, grams, selected measure, date,
    time, and diary_group_number. Reuse the IDs and grams with add_food_entry;
    for Recipe measures, grams counts units of the selected measure.
    References may be stale and are not computed usual amounts. A null measure
    needs get_food_details; use get_diary_groups to resolve a meal group name.

    Args:
        query: Optional case-insensitive name substring, filtered before limit.
        limit: Maximum results, 1–50 (default 50). Applies to the native list only.

    Returns foods, count, and available_count (native size before filtering).
    """
    try:
        return _ok(_remembered_foods("frequent", query, limit))
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_my_foods() -> str:
    """List your Cronometer library: custom foods, recipes, and saved meals.

    Uses the account's "My Foods" library (not the public food database and
    not the limited recent/frequent remembered-food lists). Returns each
    library bucket with item id and name. Use get_food_details for full
    nutrition/serving info, or add_food_entry to log an item by food_id.
    """
    try:
        client = _get_client()
        data = client.get_my_foods()
        foods = _my_food_items(data["foods"], "custom_food")
        recipes = _my_food_items(data["recipes"], "recipe")
        meals = _my_food_items(data["meals"], "meal")
        return _ok(
            {
                "count": len(foods) + len(recipes) + len(meals),
                "foods": foods,
                "recipes": recipes,
                "meals": meals,
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def search_foods(query: str) -> str:
    """Search Cronometer's food database by name.

    Returns matching foods with their IDs and source information.
    Use the food_id and measure_id from results with add_food_entry,
    or pass food_id to get_food_details for full nutrition info.

    Args:
        query: Food name or keyword (e.g. "eggs", "chicken breast").
    """
    try:
        client = _get_client()
        foods = client.search_food(query)

        # Slim down results to the most useful fields
        results = []
        for f in foods:
            results.append(
                {
                    "food_id": f.get("id"),
                    "name": f.get("name"),
                    "source": f.get("source"),
                    "measure_id": f.get("measureId"),
                    "translation_id": f.get("translationId"),
                    "measure_display": f.get("measureDisplayName"),
                    "score": f.get("score"),
                }
            )

        return _ok(
            {
                "query": query,
                "count": len(results),
                "foods": results,
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_food_details(food_id: int) -> str:
    """Get detailed food information including nutrition and serving sizes.

    Pass a measure_id and measure_unit_count to add_food_entry to log named
    units (including mL). For Weight, Atomic, and Volume, measure.grams covers
    measure.quantity units and nutrients are per 100 g. For Recipe measures,
    measure.grams gives units per batch and nutrients are for the whole batch.
    Use measure_unit_count only with quantity 1 for Recipe measures.
    To log a whole meal, reuse its reference_serving when available.

    Args:
        food_id: Food ID from search_foods or get_my_foods.
    """
    try:
        client = _get_client()
        data = client.get_food(food_id)

        # Extract measures for easy reference
        measures = []
        for m in data.get("measures", []):
            measures.append(
                {
                    "measure_id": m.get("id"),
                    "name": m.get("name"),
                    "grams": m.get("value"),
                    "quantity": m.get("amount"),
                    "type": m.get("type"),
                }
            )

        result = {
            "food_id": data.get("id"),
            "name": data.get("name"),
            "default_measure_id": data.get("defaultMeasureId"),
            "measures": measures,
            "barcodes": data.get("barcodes", []),
            "nutrients": data.get("nutrients", []),
        }
        if data.get("retired"):
            result["retired"] = True
            if data.get("duplicateOf"):
                result["replacement_food_id"] = data["duplicateOf"]
        if data.get("ingredients"):
            result["meal"] = bool(data.get("meal"))
            if (cooked := recipe_cooked_grams(data)) is not None:
                result["cooked_grams"] = cooked
            if result["meal"] and not data.get("retired"):
                result["reference_serving"] = meal_serving(data)
            result["ingredients"] = [
                {
                    "food_id": i.get("foodId"),
                    "grams": i.get("grams"),
                    "measure_id": i.get("measureId"),
                }
                for i in data["ingredients"]
            ]
        return _ok(result)
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Custom food creation
# ------------------------------------------------------------------


@mcp.tool(annotations=_WRITE)
def add_custom_food(
    name: str,
    calories: float,
    protein_g: float,
    fat_g: float,
    carbs_g: float,
    fiber_g: float = 0,
    sugar_g: float = 0,
    sodium_mg: float = 0,
    saturated_fat_g: float = 0,
    extra_nutrients: dict[int, float] | None = None,
    serving_name: str = "1 serving",
    serving_grams: float = 100.0,
    barcodes: list[str] | None = None,
) -> str:
    """Save a missing product or food with explicitly supplied nutrition.

    Check search_foods and get_my_foods first. Use add_custom_meal for a
    reusable combination of existing foods. Amounts are per full serving.
    After creation, use the returned food_id with add_food_entry to log it.

    Args:
        name: Food name.
        calories: Calories per serving (kcal).
        protein_g: Protein per serving (g).
        fat_g: Fat per serving (g).
        carbs_g: Carbs per serving (g).
        fiber_g: Fiber per serving (g, default 0).
        sugar_g: Sugar per serving (g, default 0).
        sodium_mg: Sodium per serving (mg, default 0).
        saturated_fat_g: Saturated fat per serving (g, default 0).
        extra_nutrients: Additional nutrients beyond the core macros above
            (vitamins, minerals, amino acids, etc.), keyed by Cronometer
            nutrient ID (from get_daily_nutrition, which pairs each id with
            its name) and valued per the full serving. IDs aren't validated,
            so a wrong one writes the wrong nutrient; must not reuse an ID the
            named macro args already cover.
        serving_name: Name for the serving size (default "1 serving").
        serving_grams: Weight of one serving in grams (default 100).
        barcodes: Product barcodes (EAN-13, UPC-A, EAN-8, UPC-E or GTIN-14),
            e.g. the digits printed under the bars on the package; spaces and
            dashes are ignored. Scanning one of them in the Cronometer app
            then finds this food (search_foods does not match barcodes). The
            check digit is verified, so a misread digit is rejected rather
            than saved.
    """
    try:
        client = _get_client()
        result = client.create_custom_food(
            name,
            calories=calories,
            protein_g=protein_g,
            fat_g=fat_g,
            carbs_g=carbs_g,
            fiber_g=fiber_g,
            sugar_g=sugar_g,
            sodium_mg=sodium_mg,
            saturated_fat_g=saturated_fat_g,
            extra_nutrients=extra_nutrients,
            serving_name=serving_name,
            serving_grams=serving_grams,
            barcodes=barcodes,
        )

        # Fetch back to get the server-assigned measure_id
        food_data = client.get_food(result["food_id"])
        result["measure_id"] = food_data.get("defaultMeasureId")

        return _ok(
            {
                "food_id": result["food_id"],
                "measure_id": result["measure_id"],
                "name": name,
                "note": "Use food_id and measure_id with add_food_entry to log this food.",
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def update_custom_food(
    food_id: int,
    name: str | None = None,
    calories: float | None = None,
    protein_g: float | None = None,
    fat_g: float | None = None,
    carbs_g: float | None = None,
    fiber_g: float | None = None,
    sugar_g: float | None = None,
    sodium_mg: float | None = None,
    saturated_fat_g: float | None = None,
    extra_nutrients: dict[int, float] | None = None,
    serving_name: str | None = None,
    serving_grams: float | None = None,
    serving_quantity: float | None = None,
    barcodes: list[str] | None = None,
) -> str:
    """Edit an existing custom food (one you created) in place.

    Only the arguments you pass change; everything else keeps its current
    value. Find the food_id with search_foods (source "Custom") or
    get_food_details. Diary entries that already use the food pick up the
    new values. Use update_recipe or update_custom_meal for items with ingredients.
    Use the returned food_id afterward: Cronometer may save the edit under a new ID.

    Nutrient amounts are per serving: the food's default serving, or
    serving_grams when you pass it. To change the serving weight without
    re-entering nutrition, pass serving_grams alone; the stored per-100g
    values stay put, so the per-serving numbers scale with the new weight.

    Args:
        food_id: ID of the custom food to edit.
        name: New food name.
        calories: Calories per serving (kcal).
        protein_g: Protein per serving (g).
        fat_g: Fat per serving (g).
        carbs_g: Carbs per serving (g).
        fiber_g: Fiber per serving (g).
        sugar_g: Sugar per serving (g).
        sodium_mg: Sodium per serving (mg).
        saturated_fat_g: Saturated fat per serving (g).
        extra_nutrients: Additional nutrients keyed by Cronometer nutrient ID
            (from get_daily_nutrition) and valued per serving; must not reuse
            an ID the named args already cover.
        serving_name: New name for the default serving. The app shows the
            serving as "<quantity> <name>"; a leading number ("2 cookies")
            is taken as the quantity (see serving_quantity).
        serving_grams: New total weight of the default serving in grams.
            Also resets the quantity to serving_quantity (or 1).
        serving_quantity: How many units make up the default serving
            (default 1 whenever serving_grams is passed). Without
            serving_grams the serving's total weight stays the same, so each
            unit gets lighter or heavier: changing "2 cookies = 30 g" to 3
            gives "3 cookies = 30 g". To keep the per-unit weight, also pass
            serving_grams (45 here). Check the result with get_food_details,
            which lists each measure's quantity.
        barcodes: Replaces the food's barcodes (see add_custom_food for the
            accepted formats); pass [] to remove them all. To add one, pass
            the current barcodes from get_food_details plus the new one.
    """
    try:
        client = _get_client()
        result = client.update_custom_food(
            food_id,
            name=name,
            calories=calories,
            protein_g=protein_g,
            fat_g=fat_g,
            carbs_g=carbs_g,
            fiber_g=fiber_g,
            sugar_g=sugar_g,
            sodium_mg=sodium_mg,
            saturated_fat_g=saturated_fat_g,
            extra_nutrients=extra_nutrients,
            serving_name=serving_name,
            serving_grams=serving_grams,
            serving_quantity=serving_quantity,
            barcodes=barcodes,
        )
        return _ok(result)
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def delete_custom_food(food_id: int) -> str:
    """Delete a custom food (one you created) by retiring it.

    The food disappears from search and from the Custom Foods list. Diary
    entries that already use it are kept, and get_food_details can still read
    it by ID. Only plain custom foods can be retired with this tool.

    Args:
        food_id: ID of the custom food to delete.
    """
    try:
        client = _get_client()
        result = client.retire_custom_food(food_id)
        return _ok(result)
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def delete_recipe(food_id: int, permanent: bool = False) -> str:
    """Delete a recipe or saved meal that you created.

    By default the recipe is retired, as the app does for a recipe that has
    been logged: it disappears from search and from the recipe and meal
    lists, and diary entries that already use it are kept.

    permanent=True deletes it outright. This ALSO REMOVES THE DIARY ENTRIES
    that logged it. Use it only for a recipe that was never logged, or when
    the user has explicitly asked for those entries to go.

    Plain custom foods are not accepted; use delete_custom_food for those.

    Args:
        food_id: ID of the recipe or meal to delete.
        permanent: Delete outright instead of retiring (see above).
    """
    try:
        client = _get_client()
        return _ok(client.delete_recipe(food_id, permanent=permanent))
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Custom meals and recipes
# ------------------------------------------------------------------


@mcp.tool(annotations=_WRITE)
def add_custom_meal(name: str, ingredients: list[dict]) -> str:
    """Save a reusable combination of existing foods as a Cronometer Custom Meal.

    Check get_my_foods first. Each ingredient needs food_id and grams, plus
    optional measure_id from get_food_details. Cronometer derives nutrition.
    To log one meal, pass the returned food_id, measure_id, translation_id,
    and grams to add_food_entry. Saving alone leaves the diary unchanged.
    """
    try:
        parsed = _parse_ingredients(ingredients)
        return _ok(_get_client().add_custom_meal(name, ingredients=parsed))
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def update_custom_meal(
    food_id: int, name: str | None = None, ingredients: list[dict] | None = None
) -> str:
    """Rename a Custom Meal or replace its entire ingredient list.

    Read get_food_details first. Each ingredient needs food_id and grams,
    with optional measure_id. Omitted fields keep their current values.
    Use the returned IDs: Cronometer may retire the old version.
    """
    try:
        parsed = _parse_ingredients(ingredients) if ingredients is not None else None
        return _ok(
            _get_client().update_custom_meal(food_id, name=name, ingredients=parsed)
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def delete_custom_meal(food_id: int, permanent: bool = False) -> str:
    """Retire a Custom Meal, preserving diary entries by default.

    Only use permanent=True on explicit request: it also removes all diary
    entries that logged this meal.
    """
    try:
        return _ok(_get_client().delete_custom_meal(food_id, permanent=permanent))
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE)
def add_recipe(
    name: str,
    ingredients: list[dict],
    serving_name: str = "Serving",
    serving_grams: float | None = None,
    cooked_grams: float | None = None,
    comments: str | None = None,
) -> str:
    """Create a weight-based recipe with batch portions or recipe notes.

    For a reusable combination of foods, use add_custom_meal. Find ingredients
    with search_foods. After creation, use add_food_entry to log a portion.

    Args:
        name: Recipe name.
        ingredients: List of {"food_id": int, "grams": float} objects, one per
            ingredient. An optional "measure_id" overrides the unit shown in
            Cronometer's UI; "grams" always drives the nutrition math.
        serving_name: Name of the default serving measure (default "Serving").
            Reserve "full recipe" for a serving equal to the whole batch.
        serving_grams: Grams in one serving. Defaults to the full batch weight
            (one serving = the whole recipe).
        cooked_grams: Weight of the whole batch after cooking. Nutrition then
            applies to the cooked food, so portions are logged by cooked weight.
        comments: Free-text recipe notes.
    """
    try:
        parsed = _parse_ingredients(ingredients)
        client = _get_client()
        result = client.create_recipe(
            name,
            ingredients=parsed,
            serving_name=serving_name,
            serving_grams=serving_grams,
            cooked_grams=cooked_grams,
            comments=comments,
        )

        # Fetch back to get the server-assigned measure_id
        food_data = client.get_food(result["food_id"])
        return _ok(
            {
                "food_id": result["food_id"],
                "measure_id": food_data.get("defaultMeasureId"),
                "name": name,
                "total_grams": result["total_grams"],
                "ingredient_count": result["ingredient_count"],
                "note": "Use food_id and measure_id with add_food_entry to log this recipe.",
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_DESTRUCTIVE)
def update_recipe(
    food_id: int,
    name: str | None = None,
    ingredients: list[dict] | None = None,
    serving_grams: float | None = None,
    cooked_grams: float | None = None,
    comments: str | None = None,
) -> str:
    """Edit a recipe you created: rename it, change its ingredients or
    amounts, resize its default serving, set its cooked weight, or change
    its notes.

    Pass only what should change. A new ingredient list replaces the whole
    old one (use get_food_details to read the current ingredients first), and
    the nutrition is recalculated from it. Diary entries that already logged
    the recipe keep pointing at it and follow the new nutrition, as in the
    app. Saved meals cannot be edited with this tool. Use the returned food_id
    afterward: Cronometer may save the edit under a new ID.

    Ingredient, serving-size and cooked-weight edits require a weight-based recipe;
    serving-based recipes only support name and notes edits. Cooked weight
    requires exactly one "full recipe" measure. If the default
    serving is "full recipe", set a separate default serving in Cronometer
    before resizing it independently of the batch.

    Args:
        food_id: The recipe's food ID.
        name: New recipe name.
        ingredients: New list of {"food_id": int, "grams": float} objects,
            with an optional "measure_id", as for add_recipe.
        serving_grams: New weight of the default serving in grams. If omitted
            and the serving was the whole batch, it follows the new batch.
        cooked_grams: Weight of the whole batch after cooking, e.g. 1900 for
            "it came out to 1,900 g". Nutrition then applies to the cooked
            food, so portions are logged by cooked weight. 0 removes it. New
            ingredients keep the current cooked weight unless this is given.
        comments: New free-text recipe notes.
    """
    try:
        parsed = _parse_ingredients(ingredients) if ingredients is not None else None
        client = _get_client()
        result = client.update_recipe(
            food_id,
            name=name,
            ingredients=parsed,
            serving_grams=serving_grams,
            cooked_grams=cooked_grams,
            comments=comments,
        )
        return _ok(result)
    except Exception as e:
        return _err(e)


def _parse_ingredients(ingredients: list[dict]) -> list[tuple]:
    """Turn the tools' ingredient dicts into meal and recipe tuples."""
    parsed = []
    for item in ingredients:
        if "food_id" not in item or "grams" not in item:
            raise ValueError(
                f"Each ingredient needs 'food_id' and 'grams'; got {item!r}"
            )
        if item.get("measure_id") is not None:
            parsed.append((item["food_id"], item["grams"], item["measure_id"]))
        else:
            parsed.append((item["food_id"], item["grams"]))
    return parsed


@mcp.tool(annotations=_WRITE)
def import_recipe(ingredients: str, name: str | None = None) -> str:
    """Create a recipe from a free-text ingredient list.

    Cronometer's "Import Recipe" feature: pass ingredients as plain text, one
    per line, and the server matches each to a food and converts the amount to
    grams. No need to call search_foods first.

    Use this for a recipe supplied as text. With known food IDs and weights,
    use add_recipe for a batch or add_custom_meal for a saved combination.

    Matching is fuzzy, so report the returned matches back to the user for
    confirmation. Unresolved lines are listed under "unmatched" and excluded
    from the recipe. This saves to My Foods; use add_food_entry to log it.

    Args:
        ingredients: Ingredient lines separated by newlines, e.g.
            "2 tbsp olive oil\\n200g chicken". Include quantities where known,
            since bare names can match surprising amounts.
        name: Recipe name. Defaults to a server-generated one.
    """
    try:
        client = _get_client()
        result = client.import_recipe(ingredients, name=name)

        # Fetch back to get the server-assigned measure_id
        food_data = client.get_food(result["food_id"])
        return _ok(
            {
                "food_id": result["food_id"],
                "measure_id": food_data.get("defaultMeasureId"),
                "name": result["recipe_name"],
                "total_grams": result["total_grams"],
                "ingredient_count": result["ingredient_count"],
                "ingredients": result["ingredients"],
                "unmatched": result["unmatched"],
                "note": (
                    "Matching is automatic -- show the ingredients list to the "
                    "user to confirm. Use food_id and measure_id with "
                    "add_food_entry to log this recipe."
                ),
            }
        )
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Macro targets
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
def get_macro_targets() -> str:
    """Get current macro targets including weekly schedule and templates.

    Returns fixed-gram targets, weight goal, sodium range, the macro split
    (percent of energy for protein, carbs and fat), the weekly macro schedule
    (which template applies to each day) and all saved macro target templates
    with their values. The split describes saved ratios, which are inactive
    in fixed-target or keto mode; shares are null when the ratio total is
    unknown or zero.
    """
    try:
        client = _get_client()
        schedules = client.get_macro_schedules()
        templates = client.get_macro_target_templates()
        return _ok(
            {
                "fixed_targets": client.get_fixed_macro_targets(),
                "macro_split": client.get_macro_split(),
                "schedules": schedules,
                "templates": templates,
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def set_macro_targets(
    protein_g: float | None = None,
    fat_g: float | None = None,
    net_carbs_g: float | None = None,
    weight_goal_per_week: float | None = None,
    sodium_mg_min: float | None = None,
    sodium_mg_max: float | None = None,
) -> str:
    """Set the daily macro targets in grams, the weekly weight goal and/or sodium.

    Confirm the new values with the user first, and read the current ones
    with get_macro_targets so they can be put back. Only the arguments you
    pass change.

    Gram targets require Fixed Targets mode in Cronometer's Macro & Energy
    Targets settings.

    The calorie target cannot be set directly: Cronometer computes it from
    BMR, activity level and the weight goal. Move it with
    weight_goal_per_week (in the account's weight unit per week, negative to
    lose; each 1 lb/week is about 500 kcal/day). Check the result with
    get_food_log's energy_summary.total_target_kcal.

    Args:
        protein_g: Daily protein target in grams.
        fat_g: Daily fat target in grams.
        net_carbs_g: Daily net-carb target in grams.
        weight_goal_per_week: Weight change per week, -2 to 2 (e.g. -1.5).
        sodium_mg_min: Daily sodium target (lower bound) in mg.
        sodium_mg_max: Daily sodium upper limit in mg.

    Gram targets are written to both places the app keeps them (profile
    prefs and the per-nutrient target rows), so the diary summary and the
    target bars agree.
    """
    try:
        client = _get_client()
        return _ok(
            {
                "fixed_targets": client.set_macro_targets(
                    protein_g=protein_g,
                    fat_g=fat_g,
                    net_carbs_g=net_carbs_g,
                    weight_goal_per_week=weight_goal_per_week,
                    sodium_mg_min=sodium_mg_min,
                    sodium_mg_max=sodium_mg_max,
                )
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def set_macro_split(protein: float, carbs: float, fat: float) -> str:
    """Set how the energy target is split between protein, carbs and fat.

    This changes the user's real targets: confirm the numbers with the user
    first, and read the current split with get_macro_targets so it can be
    put back. Values are percent of energy and must add up to 100.
    Requires Macro Ratios mode; fixed-target and keto modes are rejected.
    Failed writes attempt restoration and report the resulting state, which
    may remain partially changed or unknown if recovery fails.

    Args:
        protein: Protein share in percent (e.g. 30).
        carbs: Carbohydrate share in percent (e.g. 40).
        fat: Fat share in percent (e.g. 30).
    """
    try:
        client = _get_client()
        return _ok({"macro_split": client.set_macro_split(protein, carbs, fat)})
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Fasting
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
def get_fasting_history(
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Get fasting history from Cronometer.

    Returns fasts within the date range including status, timestamps,
    and duration.

    Args:
        start_date: Start date as YYYY-MM-DD (defaults to 30 days ago).
        end_date: End date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        start = _parse_date(start_date)
        end = _parse_date(end_date)
        data = client.get_fasting_with_date_range(start, end)
        return _ok(
            {
                "start_date": start_date
                or str(date_module_today() - timedelta(days=30)),
                "end_date": end_date or str(date_module_today()),
                "fasting": data,
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_fasting_stats() -> str:
    """Get aggregate fasting statistics.

    Returns total fasting hours, longest fast, average fast duration,
    and completed fast count.
    """
    try:
        client = _get_client()
        data = client.get_fasting_stats()
        return _ok({"stats": data})
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Biometrics
# ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
def list_biometrics() -> str:
    """List the biometric metrics tracked in Cronometer.

    Returns every metric type the account can record (Weight, Body Fat,
    Heart Rate, Blood Glucose, Waist Size, Sleep, blood panels, body
    measurements, etc.). Use the metric_id and a unit_id from the results
    with get_biometrics.
    """
    try:
        client = _get_client()
        metrics = client.get_metrics()

        # Slim down results to the fields needed to call get_biometrics
        results = []
        for m in metrics:
            results.append(
                {
                    "metric_id": m.get("id"),
                    "name": m.get("name"),
                    "units": [
                        {"unit_id": u.get("id"), "name": u.get("name")}
                        for u in m.get("units", [])
                    ],
                }
            )

        return _ok({"count": len(results), "metrics": results})
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def get_biometrics(
    metric_id: int,
    unit_id: int,
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Get a biometric time series such as weight or body fat from Cronometer.

    Returns the recorded values over the date range as a list of
    {day, value} points.

    Use list_biometrics to find metric_id and unit_id (e.g. Weight is
    metric_id 1, with unit_id 1 for kg or 2 for lbs).

    Args:
        metric_id: Numeric metric ID from list_biometrics.
        unit_id: Numeric unit ID from the metric's units in list_biometrics.
        start_date: Start date as YYYY-MM-DD (defaults to 30 days ago).
        end_date: End date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        data = client.get_biometrics(
            metric_id,
            unit_id,
            start=_parse_date(start_date),
            end=_parse_date(end_date),
        )
        return _ok(
            {
                "metric_id": metric_id,
                "unit_id": unit_id,
                "start_date": start_date
                or str(date_module_today() - timedelta(days=30)),
                "end_date": end_date or str(date_module_today()),
                "biometrics": data,
            }
        )
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE)
def add_biometric(
    metric_id: int,
    unit_id: int,
    amount: float,
    date: str | None = None,
) -> str:
    """Record a biometric reading such as a weight or body fat.

    Use list_biometrics for metric_id and unit_id (e.g. Weight is metric_id 1
    with unit_id 1 for kg; Body Fat is metric_id 8 with unit_id 13 for %).
    The reading appears in get_food_log's diary as a "Biometric" entry;
    remove_food_entry with its biometricId deletes it.

    Args:
        metric_id: Numeric metric ID from list_biometrics.
        unit_id: Numeric unit ID from the metric's units; the amount is in
            this unit.
        amount: The reading.
        date: Date as YYYY-MM-DD (defaults to today).
    """
    try:
        client = _get_client()
        result = client.add_biometric(metric_id, unit_id, amount, _parse_date(date))
        return _ok({"biometric": result})
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_READ_ONLY)
def search_activities(query: str) -> str:
    """Find activities to log with add_exercise, by name.

    Searches Cronometer's two activity catalogs: the current one ("General
    Walking", "HIIT") and the older, more specific one ("Walking 3.0 mph,
    moderate"). Every word of the query must appear in the name.

    Args:
        query: Activity name or keywords (e.g. "walking", "cycling").
    """
    try:
        client = _get_client()
        words = query.lower().split()
        matches = [
            {"activity_id": a["id"], "name": a["name"], "legacy": a["legacy"]}
            for a in client.get_activities()
            if all(w in a["name"].lower() for w in words)
        ]
        return _ok({"query": query, "count": len(matches), "activities": matches})
    except Exception as e:
        return _err(e)


@mcp.tool(annotations=_WRITE)
def add_exercise(
    activity_id: int,
    minutes: float,
    calories: float,
    date: str | None = None,
    diary_group: str = "auto",
) -> str:
    """Log an exercise to the Cronometer diary.

    Use search_activities to find activity_id. The calorie burn is not
    calculated for you: pass it (estimate it from the activity's MET value,
    the minutes and the user's weight if the user doesn't know it). The
    exercise appears in get_food_log's diary as an "Exercise" entry;
    remove_food_entry with its exerciseId deletes it.

    Args:
        activity_id: Activity ID from search_activities.
        minutes: Duration in minutes.
        calories: Calories burned, as a positive number.
        date: Date as YYYY-MM-DD (defaults to today).
        diary_group: Meal slot: "auto" (default, picks by time of day) or the
            name of one of the account's diary groups, matched
            ignoring case and whitespace. "auto" requires unique enabled
            Breakfast, Lunch, Dinner and Snacks groups; otherwise choose an
            explicit name from get_diary_groups.
    """
    try:
        client = _get_client()
        group = client.resolve_diary_group(diary_group)
        result = client.add_exercise(
            activity_id, minutes, calories, _parse_date(date), group["group"]
        )
        return _ok({"exercise": result, **_group_echo(group)})
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def date_module_today() -> date:
    """Return today's date in the account's timezone.

    Uses the authenticated client's timezone (resolved from the Cronometer
    account) so response echoes match the diary day an entry actually lands
    on, independent of the host clock. Extracted for easy mocking in tests.
    """
    return _get_client().today()


# ------------------------------------------------------------------
# Tool allow-list
# ------------------------------------------------------------------

TOOLS_ENV = "CRONOMETER_MCP_TOOLS"


def _apply_tool_allowlist(server: MCPServer, raw: str | None) -> None:
    """Unregister every tool not named in the comma-separated `raw` list.

    Unset or blank keeps all tools. A nonblank list must name at least one
    tool, and all names are validated before any tool is removed.
    """
    if raw is None or not raw.strip():
        return

    allowed = {name.strip() for name in raw.split(",") if name.strip()}
    if not allowed:
        raise ValueError(f"{TOOLS_ENV} contains no tool names")

    registered = {tool.name for tool in asyncio.run(server.list_tools())}
    unknown = allowed - registered
    if unknown:
        raise ValueError(
            f"{TOOLS_ENV} names unknown tools: {', '.join(sorted(unknown))}"
        )

    for name in sorted(registered - allowed):
        server.remove_tool(name)
    logger.info("%s: serving %d of %d tools", TOOLS_ENV, len(allowed), len(registered))


# ------------------------------------------------------------------
# Entrypoint (stdio only)
# ------------------------------------------------------------------


def main():
    """Run the MCP server over stdio.

    stdio is the only supported transport. For remote/hosted use the
    stdio process is wrapped by supergateway (see Dockerfile), which owns
    the HTTP listener; any HTTP exposure must sit behind an authenticating
    gateway/proxy.
    """
    # Load .env for local development (credentials). No-op if the file is
    # missing. override=False keeps real environment variables (Docker,
    # systemd, MCP client `env` blocks, etc.) authoritative over .env.
    from dotenv import find_dotenv, load_dotenv

    dotenv_path = find_dotenv(usecwd=True)
    if dotenv_path and load_dotenv(dotenv_path, override=False):
        logger.info("Loaded .env from %s", dotenv_path)

    try:
        _apply_tool_allowlist(mcp, os.environ.get(TOOLS_ENV))
    except ValueError as exc:
        # stdout is the MCP stream; the error goes to stderr via logging.
        logger.error("%s", exc)
        sys.exit(1)

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
