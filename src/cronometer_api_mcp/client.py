"""Cronometer mobile API client.

Reverse-engineered from the Cronometer Android/Flutter app (v4.52.6).
Communicates with mobile.cronometer.com/api/v2/* using clean JSON payloads.

Endpoint catalog was extracted via static analysis of libapp.so (Dart AOT
snapshot) from the APK. See the calorie-estimator project for the original
Frida-based traffic capture that established the auth flow and initial
endpoints.
"""

import base64
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import struct
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .barcode import normalize_barcodes
from .macro import (
    MACRO_SPLIT_PREFS,
    macro_percentages,
    macro_ratios,
    validate_macro_split,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://mobile.cronometer.com"

# Only when the zone can't be resolved at all. UTC, not a plausible zone to
# make fallback more obvious
_FALLBACK_TIMEZONE = "UTC"

# Optional deploy-time override for the account timezone. When set to a valid
# IANA zone name it is authoritative over both the login response and any
# cached value. This is the escape hatch for accounts whose server-side zone
# was clobbered by older builds (see issue #29) or when the resolved zone is
# otherwise wrong.
_ACCOUNT_TZ_ENV = "CRONOMETER_ACCOUNT_TZ"

# Cache the auth token across processes to avoid /api/v2/login rate limits.
# Cronometer throttles repeated logins per account; reusing a sessionKey lets
# short-lived CLI invocations behave like a long-running app.
_DEFAULT_SESSION_PATH = (
    Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
    / "cronometer-mcp"
    / "session.json"
)

# Auth block sent with every request (mimics the Android app)
_APP_AUTH_TEMPLATE = {
    "api": 3,
    "os": "Android",
    "build": "2807",
    "flavour": "free",
}

# Cronometer nutrient IDs (from the login response nutrient list)
NUTRIENT_IDS = {
    "energy": 208,
    "protein": 203,
    "fat": 204,
    "carbs": 205,
    "fiber": 291,
    "sugar": 269,
    "sodium": 307,
    "alcohol": 221,
    "net_carbs": -1205,
    "saturated_fat": 606,
    "cholesterol": 601,
    "trans_fat": 605,
    "omega_3": 10001,
    "omega_6": 10002,
}

# Grams per ounce, matching the value Cronometer's own web client sends for the
# "oz" measure it attaches to every recipe.
_OZ_GRAMS = 28.3495231
_WATER_ID = 255

# Nutrient IDs create_custom_food() already writes via its named macro args
# (including the derived/negative-ID duplicates it sends alongside them).
# extra_nutrients must not reuse one of these -- see create_custom_food().
# A serving name that leads with a plain number, e.g. "2 cookies".
_QUANTITY_LED_NAME = re.compile(r"^\s*(\d+(?:\.\d+)?)\s+(\S.*)$")

_RESERVED_CUSTOM_FOOD_NUTRIENT_IDS = frozenset(
    {
        NUTRIENT_IDS["energy"],
        NUTRIENT_IDS["protein"],
        NUTRIENT_IDS["fat"],
        NUTRIENT_IDS["carbs"],
        NUTRIENT_IDS["fiber"],
        NUTRIENT_IDS["sugar"],
        NUTRIENT_IDS["sodium"],
        NUTRIENT_IDS["saturated_fat"],
        NUTRIENT_IDS["net_carbs"],
        -203,
        -204,
        -205,
        -221,
    }
)

# Macro fields surfaced as a flat convenience block in the daily summary,
# mapped to their nutrient IDs. These are the values most relevant when
# summarizing a day at a glance.
SUMMARY_MACRO_IDS = {
    "energy": 208,
    "protein": 203,
    "carbs": 205,
    "net_carbs": -1205,
    "fat": 204,
    "fiber": 291,
    "alcohol": 221,
}

# Recipe import is the API's one async job: import_recipe returns a future id,
# poll_async_result is polled until it attaches a `result`.
_IMPORT_RECIPE_ENDPOINT = "/api/v2/import_recipe"
_POLL_ASYNC_ENDPOINT = "/api/v2/poll_async_result"
_RECIPE_RESULT_TYPE = "recipe"
_IMPORT_COMPLETE_PROGRESS = 100


# Profile prefs holding the fixed-gram macro targets (each has a `.max` twin).
FIXED_TARGET_PREFS = {
    "protein_g": "targets.fixed.protein",
    "fat_g": "targets.fixed.fats",
    "net_carbs_g": "targets.fixed.net.carbs",
}

# The same macros also live as per-nutrient target rows (get_targets /
# edit_target), which is what the app shows next to the diary totals. The two
# stores are independent, so set_macro_targets writes both.
TARGET_ROW_IDS = {"protein_g": 203, "fat_g": 204, "net_carbs_g": -1205}
SODIUM_ID = 307

# Compatibility defaults for missing DGnn names or DGnnON visibility prefs.
_DIARY_GROUP_DEFAULTS = (
    ("Uncategorized", True),
    ("Breakfast", True),
    ("Lunch", True),
    ("Dinner", True),
    ("Snacks", True),
    ("Group 6", False),
    ("Group 7", False),
    ("Group 8", False),
)

# How long resolved diary group names are reused before the profile is read
# again. A name that isn't found refreshes immediately regardless.
_DIARY_GROUPS_TTL_SECONDS = 300


class CronometerError(Exception):
    """Raised when a Cronometer API call fails."""


def _totp_code(secret: str, for_time: float | None = None) -> str:
    """Current RFC 6238 TOTP code (SHA-1, 30 s period, 6 digits) for `secret`.

    `secret` is the base32 key shown by Cronometer when enabling two-factor
    authentication; authenticator apps display it grouped and sometimes
    lowercased, so whitespace and case are normalized before decoding.
    """
    normalized = "".join(secret.split()).upper()
    normalized += "=" * (-len(normalized) % 8)
    key = base64.b32decode(normalized)
    counter = int((time.time() if for_time is None else for_time) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{code % 1_000_000:06d}"


class CronometerClient:
    """Stateful client for the Cronometer mobile API.

    Caches the auth token in memory and reuses it across requests.
    Re-authenticates automatically when the session expires.

    Thread safety: one instance is shared across MCP tool calls, which the SDK
    dispatches on worker threads. Auth state transitions are serialized (see
    `_auth_lock`), edits to a given custom food are serialized per food id
    (see `_food_lock`), and macro split reads/writes share `_macro_split_lock`.
    Macro target updates share `_macro_targets_lock`, and diary serving edits
    are serialized per serving id (see `_serving_lock`).
    """

    def __init__(self, *, session_path: Path | None = None) -> None:
        self._user_id: int | None = None
        self._token: str | None = None
        # IANA timezone name of the Cronometer account, resolved from the login
        # response (or a restored session cache). Diary timestamps and "today"
        # are computed in this zone so behavior is independent of the host clock.
        self._timezone: str | None = None
        self._session_path: Path = session_path or _DEFAULT_SESSION_PATH
        # Guards (_user_id, _token, _timezone) and the session file mirroring
        # them. Reentrant because the auth paths nest: login -> _save_cached_session.
        self._auth_lock = threading.RLock()

        # Serialize each food's fetch-modify-save cycle because add_food replaces the
        # entire object. `_food_locks_guard` protects the lock registry.
        self._food_locks: dict[int, threading.Lock] = {}
        self._food_locks_guard = threading.Lock()
        self._serving_locks: dict[str, threading.Lock] = {}
        self._serving_locks_guard = threading.Lock()
        self._macro_targets_lock = threading.Lock()
        self._macro_split_lock = threading.Lock()

        # Cache of nutrient definitions (id -> {name, unit, category}).
        # Definitions are stable for an account, so fetch them once.
        self._nutrient_defs: dict[int, dict] | None = None
        # Diary groups (meal slots) are account settings, so they are cached
        # briefly instead of re-reading the profile on every write. See
        # resolve_diary_group.
        self._diary_groups: list[dict] | None = None
        self._diary_groups_at = 0.0
        self._diary_groups_lock = threading.Lock()
        self._http = httpx.Client(
            base_url=BASE_URL,
            headers={
                "user-agent": "Dart/3.9 (dart:io)",
                "content-type": "text/plain; charset=utf-8",
                "accept-encoding": "gzip",
            },
            timeout=30.0,
        )
        self._load_cached_session()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def _cache_key(self) -> str:
        """Tie the cached session to the configured username so
        switching accounts invalidates the cache automatically."""
        return os.getenv("CRONOMETER_USERNAME", "")

    def _load_cached_session(self) -> None:
        """Restore (user_id, token, timezone) from disk if a cache file exists.

        Silently ignores any read/parse error: the worst case is we
        re-login, which is the original behaviour. A cache written by an
        older version that predates timezone persistence is treated as
        invalid so the next login refreshes the account timezone.
        """
        try:
            raw = self._session_path.read_text()
        except FileNotFoundError, OSError:
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if data.get("username") != self._cache_key():
            return
        token = data.get("token")
        user_id = data.get("user_id")
        # Missing key is the pre-timezone schema: re-login to learn the zone.
        # Explicit null means the account has none, so honour the cache instead
        # of re-logging in every start against a rate-limited endpoint.
        if "timezone" not in data:
            return
        timezone = data["timezone"]
        if timezone is not None and not isinstance(timezone, str):
            return
        if isinstance(token, str) and isinstance(user_id, int):
            self._user_id = user_id
            self._token = token
            # A CRONOMETER_ACCOUNT_TZ override wins over the cached value so a
            # session.json poisoned by an older build (issue #29) can't defeat
            # an explicit deploy-time setting without invalidating the cache.
            self._timezone = self._resolve_timezone(timezone)
            logger.debug(
                "Restored Cronometer session for user_id=%d (tz=%s) from %s",
                user_id,
                self._timezone,
                self._session_path,
            )

    def _save_cached_session(self) -> None:
        """Persist (user_id, token, timezone) so future processes can reuse it."""
        with self._auth_lock:
            if self._user_id is None or self._token is None:
                return
            try:
                self._session_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._session_path.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps(
                        {
                            "username": self._cache_key(),
                            "user_id": self._user_id,
                            "token": self._token,
                            "timezone": self._timezone,
                        }
                    )
                )
                os.replace(tmp, self._session_path)
                try:
                    os.chmod(self._session_path, 0o600)
                except OSError:
                    pass
            except OSError as exc:
                logger.warning("Failed to persist Cronometer session: %s", exc)

    def _invalidate_session(self) -> None:
        """Drop the in-memory token and remove the cache file."""
        with self._auth_lock:
            self._token = None
            self._timezone = None
            try:
                self._session_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug("Could not remove cached session: %s", exc)

    def _get_credentials(self) -> tuple[str, str]:
        username = os.getenv("CRONOMETER_USERNAME")
        password = os.getenv("CRONOMETER_PASSWORD")
        if not username or not password:
            raise CronometerError(
                "CRONOMETER_USERNAME and CRONOMETER_PASSWORD env vars must be set"
            )
        return username, password

    @staticmethod
    def _totp_user_code() -> str | None:
        secret = os.getenv("CRONOMETER_TOTP_SECRET")
        return _totp_code(secret) if secret else None

    def login(self) -> None:
        """Authenticate with Cronometer and cache the session token.

        Holds the auth lock throughout, so concurrent callers queue instead of
        each hitting the rate-limited login endpoint (#3).
        """
        username, password = self._get_credentials()

        payload = {
            "email": username,
            "password": password,
            # Must stay null: the login endpoint treats a non-null timezone as
            # a *write* that overwrites the account's server-side zone (verified
            # against the live API — sending "Asia/Tokyo" changed the account
            # setting and it persisted across subsequent logins). Older builds
            # hardcoded "America/New_York" here, silently resetting every user's
            # account zone to Eastern on each login (issue #29). Sending null
            # leaves the account setting untouched and the response echoes the
            # account's real zone.
            "timezone": None,
            # 6-digit TOTP code for accounts with two-factor authentication,
            # derived from CRONOMETER_TOTP_SECRET; null when 2FA is not in use.
            "userCode": self._totp_user_code(),
            "build": "4.48.2 b2807-a",
            "device": "Android 14 (SDK 34), Google Pixel 6 Pro",
            "firebaseToken": "",
            "features": {
                "food_search_config": '{"newSearch": true, "newSpellcheck": true}',
                "use_gpt_autofill": "true",
            },
            "auth": {
                "userId": None,
                "token": None,
                **_APP_AUTH_TEMPLATE,
            },
            "lastSeen": 0,
            "config": {"call_version": 2},
        }

        logger.info("Logging in to Cronometer as %s", username)
        with self._auth_lock:
            resp = self._http.post("/api/v2/login", json=payload)
            resp.raise_for_status()
            data = resp.json()

            if data.get("result") != "SUCCESS" and "sessionKey" not in data:
                if data.get("error") == "TOTP_CODE_REQUIRED":
                    raise CronometerError(
                        "Login failed: the account has two-factor authentication "
                        "enabled; set CRONOMETER_TOTP_SECRET to the base32 key "
                        "shown when 2FA was set up"
                    )
                raise CronometerError(f"Login failed: {data}")

            self._user_id = data["id"]
            self._token = data["sessionKey"]
            # The login response embeds the account profile, including the user's
            # configured IANA timezone. Prefer it over the host clock so diary
            # timestamps are correct regardless of where the server runs. A
            # CRONOMETER_ACCOUNT_TZ override, if set, wins over the response.
            self._timezone = self._resolve_timezone(data.get("timezone"))
            self._save_cached_session()
            logger.info(
                "Cronometer login successful (userId=%d, tz=%s, token=%s...)",
                self._user_id,
                self._timezone,
                self._token[:8] if self._token else "???",
            )

    def _ensure_auth(self) -> None:
        """Login lazily on first use."""
        if self._token is None:
            with self._auth_lock:
                if self._token is None:
                    self.login()

    @property
    def user_id(self) -> int:
        """Authenticated user id; logs in first if needed (#30/#31)."""
        self._ensure_auth()
        assert self._user_id is not None
        return self._user_id

    def _auth_block(self) -> dict:
        return {
            "userId": self._user_id,
            "token": self._token,
            **_APP_AUTH_TEMPLATE,
        }

    # ------------------------------------------------------------------
    # Request helpers
    # ------------------------------------------------------------------

    def _reauthenticate(self, stale_token: str | None) -> None:
        """Re-login, unless another thread already replaced `stale_token`.

        Comparing against the token the caller actually sent collapses a burst
        of concurrent 401s into one login, so no thread discards a fresh token
        a peer just won.
        """
        with self._auth_lock:
            if self._token is not None and self._token != stale_token:
                logger.debug(
                    "Token already refreshed by another thread; skipping login"
                )
                return
            self._invalidate_session()
            self.login()

    def _request(self, endpoint: str, payload: dict, *, _retried: bool = False) -> dict:
        """Send a v2 POST request with JSON auth block. Re-authenticates once on failure.

        Callers must build payloads from authenticated state (read identity via
        self.user_id, not self._user_id) so the retry can safely re-send the dict.
        """
        self._ensure_auth()

        payload["auth"] = self._auth_block()
        payload.setdefault("lastSeen", 0)
        # A 401 is only our stale token's fault if this is still the live one.
        sent_token = payload["auth"]["token"]

        logger.debug("Cronometer v2 request: POST %s", endpoint)
        resp = self._http.post(endpoint, json=payload)

        # Check for auth-related failures and retry once
        if resp.status_code in (401, 403) and not _retried:
            logger.warning(
                "Cronometer auth rejected (%d), re-authenticating",
                resp.status_code,
            )
            self._reauthenticate(sent_token)
            return self._request(endpoint, payload, _retried=True)

        resp.raise_for_status()
        data = resp.json()

        # Some endpoints return errors in the body with an HTTP 200. An expired
        # session comes back as {"result": "FAIL", "error": "..."}; "FAILURE" is
        # kept defensively (never observed in real traffic, but harmless).
        if isinstance(data, dict) and data.get("result") in ("FAIL", "FAILURE"):
            if not _retried:
                logger.warning("Cronometer request failed, re-authenticating: %s", data)
                self._reauthenticate(sent_token)
                return self._request(endpoint, payload, _retried=True)
            raise CronometerError(f"Cronometer API error: {data}")

        return data

    def _v3_headers(self) -> dict:
        """Headers for v3 REST API requests (auth via headers, not JSON body)."""
        return {
            "x-crono-session": self._token,
            "x-crono-app-os": "android",
            "x-crono-app-build-number": "2807",
            "x-crono-app-version": "4.48.2",
            "content-type": "application/json; charset=utf-8",
        }

    def _request_v3(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        _retried: bool = False,
    ) -> httpx.Response:
        """Send a v3 REST API request. Auth is via x-crono-session header.

        The v3 API uses RESTful conventions: HTTP verbs, path-based routing,
        and standard status codes (e.g. 204 for successful deletes).

        Returns the raw httpx.Response (caller handles status interpretation).
        """
        self._ensure_auth()

        url = f"/api/v3/user/{self.user_id}{path}"
        logger.debug("Cronometer v3 request: %s %s", method, url)

        headers = self._v3_headers()
        sent_token = headers["x-crono-session"]
        resp = self._http.request(method, url, json=json_body, headers=headers)

        # Re-authenticate once on auth failures
        if resp.status_code in (401, 403) and not _retried:
            logger.warning(
                "Cronometer v3 auth rejected (%d), re-authenticating",
                resp.status_code,
            )
            self._reauthenticate(sent_token)
            return self._request_v3(method, path, json_body=json_body, _retried=True)

        return resp

    # ------------------------------------------------------------------
    # Date helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _env_timezone() -> str | None:
        """Return a valid IANA zone from CRONOMETER_ACCOUNT_TZ, or None.

        An invalid name is logged and ignored so a typo can't hard-fail
        startup; resolution then falls through to the response/cache value.
        """
        name = os.getenv(_ACCOUNT_TZ_ENV)
        if not name:
            return None
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError, ValueError:
            logger.warning(
                "Ignoring invalid %s=%r (not a known IANA timezone)",
                _ACCOUNT_TZ_ENV,
                name,
            )
            return None
        return name

    def _resolve_timezone(self, response_tz: str | None) -> str | None:
        """Env override, else the login response. None when neither is usable.

        Validates the response: storing an unknown name defers the failure to
        ``_tzinfo``, where it is no longer attributable to Cronometer.
        """
        env = self._env_timezone()
        if env:
            return env
        if isinstance(response_tz, str) and response_tz:
            try:
                ZoneInfo(response_tz)
                return response_tz
            except ZoneInfoNotFoundError, ValueError:
                logger.warning(
                    "Cronometer reported unknown timezone %r; ignoring", response_tz
                )
        return None

    def _tzinfo(self) -> ZoneInfo:
        """The account's zone, logging in if that's the only way to learn it.

        Every consumer funnels through here, so this is where the zone has to
        be guaranteed resolved: callers used to read the clock pre-auth and get
        the fallback, correcting only once something else triggered login.

        Env override first, so an injected zone needs no network.
        """
        name = self._env_timezone()
        if not name:
            self._ensure_auth()
            name = self._timezone
        if not name:
            logger.warning(
                "No account timezone available; stamping in %s", _FALLBACK_TIMEZONE
            )
            return ZoneInfo(_FALLBACK_TIMEZONE)
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError, ValueError:
            logger.warning(
                "Unknown account timezone %r; stamping in %s",
                name,
                _FALLBACK_TIMEZONE,
            )
            return ZoneInfo(_FALLBACK_TIMEZONE)

    def now(self) -> datetime:
        """Current wall-clock time in the account's timezone (aware)."""
        return datetime.now(self._tzinfo())

    def today(self) -> date:
        """Today's date in the account's timezone."""
        return self.now().date()

    def _format_day(self, d: date | None = None) -> str:
        """Format a date as Cronometer expects: non-zero-padded 'YYYY-M-D'.

        Defaults to today in the account's timezone, not the host clock.
        """
        d = d or self.today()
        return f"{d.year}-{d.month}-{d.day}"

    # ------------------------------------------------------------------
    # Food search
    # ------------------------------------------------------------------

    def search_food(self, query: str) -> list[dict]:
        """Search the Cronometer food database.

        Returns a list of food entries, each with keys:
        id, name, measureId, translationId, measureDisplayName, source,
        globalPopularity, score, etc.
        """
        payload = {
            "query": query,
            "tab": "ALL",
            "sources": ["All"],
            "config": {
                "newSearch": True,
                "newSpellcheck": True,
                "call_version": 1,
            },
        }
        data = self._request("/api/v2/find_food", payload)
        foods = data.get("foods", [])
        logger.info("Food search for %r returned %d results", query, len(foods))
        return foods

    def get_recent_foods(self) -> list[dict]:
        """Remembered foods in the app's recent order, with food/serving/count.

        The native list has an observed limit of 50 and no date-range or
        pagination arguments. References can outlive their diary entries.
        """
        data = self._request(
            "/api/v2/get_recent_foods", {"config": {"call_version": 1}}
        )
        rows = data.get("servings", [])
        logger.info("Fetched %d remembered foods", len(rows))
        # The app reverses the response; diary dates can be backdated.
        return list(reversed(rows))

    def get_frequent_foods(self) -> list[dict]:
        """The same remembered foods ranked by Cronometer's frequency counter.

        Counts are ranking signals, not diary totals. Ties retain recent order.
        """
        return sorted(
            self.get_recent_foods(), key=lambda row: row["count"], reverse=True
        )

    def get_my_foods(self) -> dict[str, list[dict]]:
        """List the user's custom foods, recipes, and saved meals.

        Uses the Cronometer "My Foods" library endpoint. Returns the three
        library buckets as the API groups them: foods, recipes, and meals.
        """
        payload = {"config": {"call_version": 1}}
        data = self._request("/api/v2/get_myfoods", payload)
        if not isinstance(data, dict):
            raise CronometerError("Invalid My Foods response: expected an object.")

        result = {}
        for bucket in ("foods", "recipes", "meals"):
            items = data.get(bucket)
            if not isinstance(items, list):
                raise CronometerError(
                    f"Invalid My Foods response: expected a list for '{bucket}'."
                )
            for index, item in enumerate(items):
                if (
                    not isinstance(item, dict)
                    or type(item.get("id")) is not int
                    or not isinstance(item.get("name"), str)
                ):
                    raise CronometerError(
                        f"Invalid My Foods response: {bucket}[{index}] must have "
                        "an integer id and a string name."
                    )
            result[bucket] = items

        logger.info(
            "Fetched my foods: %d foods, %d recipes, %d meals",
            len(result["foods"]),
            len(result["recipes"]),
            len(result["meals"]),
        )
        return result

    # ------------------------------------------------------------------
    # Food details
    # ------------------------------------------------------------------

    def get_food(self, food_id: int) -> dict:
        """Fetch full food details, including server-assigned measure IDs.

        Returns the full food object with keys: id, name, measures,
        defaultMeasureId, nutrients, etc.
        """
        payload = {"id": food_id, "config": {"call_version": 1}}
        data = self._request("/api/v2/get_food", payload)
        logger.info(
            "Fetched food %d: %r (defaultMeasureId=%s)",
            food_id,
            data.get("name"),
            data.get("defaultMeasureId"),
        )
        return data

    def get_foods(self, food_ids: list[int]) -> list[dict]:
        """Batch-fetch full food details for many food IDs in one call.

        Mirrors get_food but resolves a list of IDs at once, which is how the
        Cronometer app resolves an entire day's diary. Returns a list of food
        objects, each with keys: id, name, source, measures, defaultMeasureId,
        nutrients, etc. Nutrients are per batch for Recipe measures and per
        100 g otherwise.

        Returns an empty list if food_ids is empty.
        """
        if not food_ids:
            return []
        payload = {"ids": list(food_ids), "config": {"call_version": 1}}
        data = self._request("/api/v2/get_foods", payload)
        foods = data.get("foods", []) if isinstance(data, dict) else []
        logger.info("Batch-fetched %d/%d foods", len(foods), len(food_ids))
        return foods

    # ------------------------------------------------------------------
    # Custom food creation
    # ------------------------------------------------------------------

    def create_custom_food(
        self,
        name: str,
        *,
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
    ) -> dict:
        """Create a custom food in Cronometer.

        Nutrient amounts are per the full serving (serving_grams).
        They are normalized to per-100g internally, since Cronometer stores
        all nutrient data on a per-100g basis.

        Args:
            extra_nutrients: Additional nutrients beyond the core macros above
                (vitamins, minerals, amino acids, individual fatty acids,
                etc.), keyed by Cronometer nutrient ID and valued per the full
                serving like the named macro args. Use get_nutrient_definitions()
                to look up IDs -- the account's full nutrient catalog (~95
                entries) rather than the small NUTRIENT_IDS convenience map.
                Must not reuse an ID already written by the named macro args
                above; doing so raises ValueError rather than silently
                duplicating or shadowing an entry.
            barcodes: Product barcodes (EAN/UPC/GTIN) to attach; scanning one
                in the app finds this food. Spaces and dashes are stripped and
                the check digit verified; a bad code raises ValueError.

        Returns {"food_id": int, "measure_id": int | None}.
        """
        barcodes = normalize_barcodes(barcodes or [])

        # Cronometer stores nutrients per 100g -- normalize from per-serving.
        scale = 100.0 / serving_grams if serving_grams > 0 else 1.0

        net_carbs = max(0, carbs_g - fiber_g)

        nutrients = [
            {"id": NUTRIENT_IDS["energy"], "amount": round(calories * scale, 2)},
            {"id": NUTRIENT_IDS["protein"], "amount": round(protein_g * scale, 2)},
            {"id": NUTRIENT_IDS["fat"], "amount": round(fat_g * scale, 2)},
            {"id": NUTRIENT_IDS["carbs"], "amount": round(carbs_g * scale, 2)},
            {"id": NUTRIENT_IDS["fiber"], "amount": round(fiber_g * scale, 2)},
            {"id": NUTRIENT_IDS["sugar"], "amount": round(sugar_g * scale, 2)},
            {"id": NUTRIENT_IDS["sodium"], "amount": round(sodium_mg * scale, 2)},
            {
                "id": NUTRIENT_IDS["saturated_fat"],
                "amount": round(saturated_fat_g * scale, 2),
            },
            # Derived / calculated fields the app includes
            {"id": -203, "amount": round(protein_g * scale, 2)},
            {"id": -204, "amount": round(fat_g * scale, 2)},
            {"id": -205, "amount": round(carbs_g * scale, 2)},
            {"id": -221, "amount": 0},  # alcohol
            {"id": NUTRIENT_IDS["net_carbs"], "amount": round(net_carbs * scale, 2)},
        ]

        if extra_nutrients:
            overlap = set(extra_nutrients) & _RESERVED_CUSTOM_FOOD_NUTRIENT_IDS
            if overlap:
                raise ValueError(
                    f"extra_nutrients overlaps IDs already set by the named "
                    f"macro args: {sorted(overlap)}. Use the named args for "
                    f"those instead."
                )
            nutrients.extend(
                {"id": nid, "amount": round(amount * scale, 2)}
                for nid, amount in extra_nutrients.items()
            )

        payload = {
            "data": {
                "id": 0,
                "name": name,
                "category": 0,
                "owner": None,
                "retired": None,
                "source": None,
                "defaultMeasureId": 0,
                "comments": None,
                "alternateId": None,
                # The first measure becomes the server-assigned default.
                "measures": [
                    {
                        "id": 0,
                        "name": serving_name,
                        "value": serving_grams,
                        "amount": 1.0,
                        "type": "Weight",
                    },
                    {
                        "id": 0,
                        "name": "g",
                        "value": 1.0,
                        "amount": 1.0,
                        "type": "Weight",
                    },
                    {
                        "id": 0,
                        "name": "oz",
                        "value": _OZ_GRAMS,
                        "amount": 1.0,
                        "type": "Weight",
                    },
                ],
                "labelType": "AMERICAN_2016",
                "nutrients": nutrients,
                "properties": {},
                "foodTags": [],
                "barcodes": barcodes,
            },
            "config": {"call_version": 1},
        }

        data = self._request("/api/v2/add_food", payload)
        food_id = data.get("id")
        if not food_id:
            raise CronometerError(f"Failed to create custom food: {data}")

        logger.info("Created custom food %r (id=%d)", name, food_id)
        return {"food_id": food_id, "measure_id": None}

    # ------------------------------------------------------------------
    # Custom food edit / retire
    # ------------------------------------------------------------------

    def _save_custom_food(self, food: dict) -> dict:
        """Re-send a full food object to /api/v2/add_food, which upserts.

        Edits can return a replacement ID, with the old version retired and
        pointing at it. update_custom_meal verifies that link for meals; it is
        checked here for foods and recipes. Drop FOOD_CHANGED sync messages
        from get_food responses.
        """
        data = copy.deepcopy(food)
        data.pop("messages", None)
        payload = {"data": data, "config": {"call_version": 1}}
        resp = self._request("/api/v2/add_food", payload)
        saved_id = resp.get("id")
        if type(saved_id) is not int or saved_id <= 0:
            raise CronometerError(f"Failed to save custom food {data['id']}: {resp}")
        if saved_id != data["id"] and data.get("meal") is not True:
            try:
                old = self.get_food(data["id"])
            except Exception as exc:
                raise CronometerError(
                    f"Cronometer saved food {saved_id} but could not verify that it "
                    f"replaces food {data['id']}. Check My Foods before retrying: {exc}"
                ) from exc
            if not old.get("retired") or old.get("duplicateOf") != saved_id:
                raise CronometerError(
                    f"Unexpected ID {saved_id} after saving custom food {data['id']}. "
                    "Check My Foods before retrying."
                )
        return resp

    def _food_lock(self, food_id: int) -> threading.Lock:
        """The lock serializing edits of one custom food; see __init__."""
        with self._food_locks_guard:
            lock = self._food_locks.get(food_id)
            if lock is None:
                lock = self._food_locks[food_id] = threading.Lock()
            return lock

    def _get_custom_food(self, food_id: int) -> dict:
        """Fetch a food and refuse anything that isn't a plain custom food.

        Re-sending a database food through add_food is untested territory (it
        might create a private copy or fail), so only source "Custom" -- what
        get_food reports for user-created foods -- may be edited or retired.

        Recipes and meals report source "Custom" too, but their ingredients
        and serving measures need different handling.
        """
        food = self.get_food(food_id)
        if (
            food.get("id") != food_id
            or food.get("source") != "Custom"
            or (food.get("owner") is not None and food["owner"] != self.user_id)
        ):
            raise CronometerError(
                f"Food {food_id} ({food.get('name')!r}) is not a custom food you created "
                f"(source={food.get('source')!r})"
            )
        if food.get("ingredients") or food.get("meal"):
            raise CronometerError(
                f"Food {food_id} ({food.get('name')!r}) is a recipe or meal; only plain "
                f"custom foods can be edited or deleted"
            )
        return food

    @staticmethod
    def _default_measure(food: dict) -> dict | None:
        measures = food.get("measures") or []
        for m in measures:
            if m.get("id") == food.get("defaultMeasureId"):
                return m
        return measures[0] if measures else None

    def update_custom_food(
        self,
        food_id: int,
        *,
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
    ) -> dict:
        """Edit a user-created custom food in place.

        Only the fields passed (not None) change; everything else is re-sent
        exactly as the server returned it. Nutrient amounts are per serving --
        the default measure's weight, or serving_grams when given -- and are
        normalized to per-100g like create_custom_food. Changing serving_grams
        alone leaves the stored per-100g values as they are, so the food's
        per-serving numbers shift with the new weight.

        A measure is `amount` units of `name` weighing `value` grams in total,
        and the app renders the serving as "<amount> <name>". Setting the
        weight therefore also resets the quantity (to serving_quantity, or 1)
        and makes the measure a named ("Atomic") serving. Otherwise a food
        first saved as "400 g" keeps amount=400 and type "Weight" and shows up
        as "400 <serving_name>" with no weight of its own. A quantity leading
        serving_name ("2 cookies") is moved into the quantity for the same
        reason. A quantity set without serving_grams keeps the total weight,
        so the per-unit weight changes.

        barcodes replaces the food's whole barcode list ([] clears it) and is
        validated like create_custom_food's.

        Returns {"food_id": int, "name": str}.
        """
        if extra_nutrients:
            overlap = set(extra_nutrients) & _RESERVED_CUSTOM_FOOD_NUTRIENT_IDS
            if overlap:
                raise ValueError(
                    f"extra_nutrients overlaps IDs already set by the named "
                    f"macro args: {sorted(overlap)}. Use the named args for "
                    f"those instead."
                )

        # The server splits a leading quantity off a new measure's name
        # ("10 pieces" is stored as amount=10, name="pieces") but not when
        # an existing measure is re-sent, so do the same here. Done before
        # validation so an inferred quantity is checked too.
        quantity_label = "serving_quantity"
        if serving_name is not None:
            led = _QUANTITY_LED_NAME.match(serving_name)
            if led and float(led.group(1)) > 0:
                serving_name = led.group(2)
                if serving_quantity is None:
                    serving_quantity = float(led.group(1))
                    quantity_label = "serving_name quantity"

        for label, v in (
            ("serving_grams", serving_grams),
            (quantity_label, serving_quantity),
        ):
            if v is not None and not (math.isfinite(v) and v > 0):
                raise ValueError(f"{label} must be a positive number, got {v!r}")

        if barcodes is not None:
            barcodes = normalize_barcodes(barcodes)

        with self._food_lock(food_id):
            food = self._get_custom_food(food_id)
            _require_active_food(food, "Food")

            if barcodes is not None:
                food["barcodes"] = barcodes

            if name is not None:
                old_name = food.get("name")
                food["name"] = name
                for t in food.get("translations", []):
                    if t.get("name") == old_name:
                        t["name"] = name

            measure = self._default_measure(food)
            if measure is not None:
                if serving_name is not None:
                    measure["name"] = serving_name
                if serving_grams is not None:
                    measure["value"] = serving_grams
                if serving_grams is not None or serving_quantity is not None:
                    measure["amount"] = (
                        serving_quantity if serving_quantity is not None else 1.0
                    )
                    measure["type"] = "Atomic"
            grams = (measure or {}).get("value") or 100.0
            scale = 100.0 / grams if grams > 0 else 1.0

            per_serving = {
                NUTRIENT_IDS["energy"]: calories,
                NUTRIENT_IDS["protein"]: protein_g,
                NUTRIENT_IDS["fat"]: fat_g,
                NUTRIENT_IDS["carbs"]: carbs_g,
                NUTRIENT_IDS["fiber"]: fiber_g,
                NUTRIENT_IDS["sugar"]: sugar_g,
                NUTRIENT_IDS["sodium"]: sodium_mg,
                NUTRIENT_IDS["saturated_fat"]: saturated_fat_g,
            }
            updates = {
                nid: round(v * scale, 2)
                for nid, v in per_serving.items()
                if v is not None
            }
            for nid, v in (extra_nutrients or {}).items():
                updates[nid] = round(v * scale, 2)

            nutrients = food.setdefault("nutrients", [])
            by_id = {n["id"]: n for n in nutrients}

            def set_amount(nid: int, amount: float) -> None:
                entry = by_id.get(nid)
                if entry is None:
                    entry = {"id": nid, "amount": amount}
                    nutrients.append(entry)
                    by_id[nid] = entry
                else:
                    entry["amount"] = amount

            for nid, amount in updates.items():
                set_amount(nid, amount)

            # Derived duplicates the app stores alongside the macros (see
            # create_custom_food): mirrored protein/fat/carbs and net carbs.
            for src, mirror in ((203, -203), (204, -204), (205, -205)):
                if src in updates:
                    set_amount(mirror, updates[src])
            if NUTRIENT_IDS["carbs"] in updates or NUTRIENT_IDS["fiber"] in updates:
                carbs = by_id.get(NUTRIENT_IDS["carbs"], {}).get("amount", 0)
                fiber = by_id.get(NUTRIENT_IDS["fiber"], {}).get("amount", 0)
                set_amount(NUTRIENT_IDS["net_carbs"], round(max(0, carbs - fiber), 2))

            saved_id = self._save_custom_food(food)["id"]
        logger.info("Updated custom food %r (id=%d)", food["name"], saved_id)
        result = {"food_id": saved_id, "name": food["name"]}
        if saved_id != food_id:
            result["previous_food_id"] = food_id
        return result

    def retire_custom_food(self, food_id: int) -> dict:
        """Retire (soft-delete) a user-created custom food.

        A retired food leaves search and My Foods, stays readable by ID, and
        keeps existing diary entries intact.

        Returns {"food_id": int, "name": str, "retired": True}, plus
        replacement_food_id when an active copy of a retired version remains.
        """
        with self._food_lock(food_id):
            food = self._get_custom_food(food_id)
            if not food.get("retired"):
                self._delete_food(food_id, "custom food", permanent=False)
        logger.info("Retired custom food %r (id=%d)", food.get("name"), food_id)
        result = {"food_id": food_id, "name": food.get("name"), "retired": True}
        if food.get("retired") and food.get("duplicateOf"):
            result["replacement_food_id"] = food["duplicateOf"]
        return result

    def _delete_food(self, food_id: int, kind: str, *, permanent: bool) -> None:
        # Re-saving with retired=True can create an active replacement food.
        payload: dict = {"id": food_id, "config": {"call_version": 1}}
        if not permanent:
            payload["retire"] = True
        data = self._request("/api/v2/del_food", payload)
        if data.get("result") != "SUCCESS":
            raise CronometerError(f"Failed to delete {kind} {food_id}: {data}")

    def delete_recipe(self, food_id: int, *, permanent: bool = False) -> dict:
        """Delete a user-created recipe or saved meal.

        Uses /api/v2/del_food, the app's own delete. By default it sends
        `retire: true`, which is what the app does for a food that is already
        logged: the recipe leaves search and the My Foods lists, but stays
        readable by id and every diary entry that uses it is kept.

        With permanent=True the flag is left off and the server deletes the
        recipe outright. That also removes every diary entry that logged it
        (verified against the live API), so it is only safe for a recipe that
        was never logged. The app then drops the id from the recent-foods
        list via /api/v2/delete_recent_foods; so does this method.

        Plain custom foods are refused here; retire_custom_food handles them.

        Returns {"food_id": int, "name": str, "meal": bool, "permanent": bool},
        with a warning if deletion succeeded but recent-foods cleanup failed.
        """
        return self._delete_recipe_or_meal(
            food_id, permanent=permanent, meal_only=False
        )

    def delete_custom_meal(self, food_id: int, *, permanent: bool = False) -> dict:
        """Retire a saved meal. Permanent deletion also deletes its diary history."""
        return self._delete_recipe_or_meal(food_id, permanent=permanent, meal_only=True)

    def _delete_recipe_or_meal(
        self, food_id: int, *, permanent: bool, meal_only: bool
    ) -> dict:
        with self._food_lock(food_id):
            food = self._get_recipe_or_meal(food_id, meal_only=meal_only)
            kind = "meal" if food.get("meal") else "recipe"
            self._delete_food(food_id, kind, permanent=permanent)
            result = {
                "food_id": food_id,
                "name": food.get("name"),
                "meal": bool(food.get("meal")),
                "permanent": permanent,
            }
            if permanent:
                try:
                    self._request(
                        "/api/v2/delete_recent_foods",
                        {"servingFoodIds": [food_id], "config": {"call_version": 2}},
                    )
                except Exception as exc:
                    logger.warning(
                        "%s %d deleted, but recent-foods cleanup failed: %s",
                        kind.capitalize(),
                        food_id,
                        exc,
                    )
                    result["warning"] = (
                        f"{kind.capitalize()} was permanently deleted, but its recent-foods "
                        "entry could not be cleared."
                    )
        logger.info(
            "%s %s %r (id=%d)",
            "Deleted" if permanent else "Retired",
            kind,
            food.get("name"),
            food_id,
        )
        return result

    # ------------------------------------------------------------------
    # Custom meals and recipes
    # ------------------------------------------------------------------

    def _get_recipe_or_meal(self, food_id: int, *, meal_only: bool = False) -> dict:
        food = self.get_food(food_id)
        if (
            food.get("id") != food_id
            or food.get("source") != "Custom"
            or not isinstance(food.get("ingredients"), list)
            or not food["ingredients"]
            or (meal_only and food.get("meal") is not True)
            or (food.get("owner") is not None and food["owner"] != self.user_id)
        ):
            kind = "custom meal" if meal_only else "recipe or meal"
            raise CronometerError(
                f"Food {food_id} ({food.get('name')!r}) is not a {kind} you created"
            )
        return food

    def add_custom_meal(self, name: str, ingredients: list[tuple]) -> dict:
        """Save a reusable combination of foods without logging it.

        Ingredients are (food_id, grams[, measure_id]). For named units use
        grams = units * measure["value"] / measure["amount"], including mL.
        The returned measure_id, translation_id, and grams log one whole meal.
        """
        name = name.strip()
        if not name:
            raise ValueError("name must not be empty")
        if not ingredients:
            raise ValueError("add_custom_meal requires at least one ingredient")
        rows = self._meal_ingredients(ingredients)
        # A native meal has one reference serving, even if its items use
        # different units. Cronometer derives the nutrition from the rows.
        measures = [
            {
                "id": 0,
                "name": "full recipe",
                "value": 1.0,
                "amount": 1.0,
                "type": "Recipe",
            }
        ]
        food_id = self._create_ingredient_food(
            name, rows, measures, meal=True, nutrients=[]
        )
        return self._verified_meal(food_id, name, rows)

    def _verified_meal(
        self,
        food_id: int,
        name: str,
        rows: list[dict],
        *,
        previous_id: int | None = None,
    ) -> dict:
        """Confirm the saved version and return its current logging IDs."""
        try:
            if previous_id is not None:
                old = self._get_recipe_or_meal(previous_id, meal_only=True)
                if not old.get("retired") or old.get("duplicateOf") != food_id:
                    raise CronometerError(
                        f"Unexpected replacement for meal {previous_id}"
                    )
            food = self._get_recipe_or_meal(food_id, meal_only=True)
            if food.get("retired") or food.get("name") != name:
                raise CronometerError("Expected an active meal with the requested name")
            saved = food["ingredients"]
            if len(saved) != len(rows) or any(
                a["foodId"] != b["foodId"]
                or a["measureId"] != b["measureId"]
                or not math.isclose(a["grams"], b["grams"], rel_tol=1e-6)
                for a, b in zip(saved, rows)
            ):
                raise CronometerError("Saved ingredients differ from the request")
            serving = meal_serving(food)
            if serving is None:
                raise CronometerError("Missing whole-meal measure")
            if not any(item["id"] == food_id for item in self.get_my_foods()["meals"]):
                raise CronometerError("Missing from the Custom Meals list")
        except Exception as exc:
            replaced = (
                f" Meal {previous_id} may now be retired; use food_id {food_id}."
                if previous_id is not None
                else ""
            )
            raise CronometerError(
                f"Cronometer saved food {food_id} but the custom meal could not be "
                f"verified.{replaced} Check My Foods before retrying: {exc}"
            ) from exc
        result = {
            "food_id": food_id,
            "name": food["name"],
            "meal": True,
            "ingredient_count": len(saved),
            **serving,
        }
        if previous_id is not None:
            result["previous_food_id"] = previous_id
        return result

    def update_custom_meal(
        self,
        food_id: int,
        name: str | None = None,
        ingredients: list[tuple] | None = None,
    ) -> dict:
        """Rename or replace meal items. Use the returned IDs for subsequent calls."""
        if name is None and ingredients is None:
            raise ValueError("update_custom_meal needs name or ingredients")
        if name is not None:
            name = name.strip()
            if not name:
                raise ValueError("name must not be empty")
        if ingredients is not None and not ingredients:
            raise ValueError("ingredients must not be empty")

        with self._food_lock(food_id):
            food = self._get_recipe_or_meal(food_id, meal_only=True)
            _require_active_food(food, "Meal")
            if ingredients is not None:
                food["ingredients"] = self._meal_ingredients(ingredients, food_id)
                food["nutrients"] = []
            if name is not None:
                _rename_food(food, name)
            saved_id = self._save_custom_food(food)["id"]
            return self._verified_meal(
                saved_id,
                food["name"],
                food["ingredients"],
                previous_id=food_id if saved_id != food_id else None,
            )

    def create_recipe(
        self,
        name: str,
        *,
        ingredients: list[tuple],
        serving_name: str = "Serving",
        serving_grams: float | None = None,
        cooked_grams: float | None = None,
        comments: str | None = None,
    ) -> dict:
        """Create a recipe -- a food composed of other foods -- in Cronometer.

        Recipes go through the same /api/v2/add_food endpoint as custom foods;
        they have an `ingredients` array and the `meal` flag is unset.
        Each ingredient references another food by ID plus a gram weight, and
        the recipe stores a nutrient profile aggregated from those ingredients.

        This creates a *weight-based* recipe: measures are type "Weight" and
        nutrients are stored per-100g, matching create_custom_food's convention.
        (Cronometer's other mode, "serving-based", uses type "Recipe" measures
        and stores nutrients per full batch. The diary's `grams` field then
        counts units of the selected measure -- see enrich_diary_servings.)

        Args:
            name: Recipe name.
            ingredients: List of (food_id, grams) tuples, or
                (food_id, grams, measure_id) to override the ingredient's
                display measure. The measure only affects how the amount is
                rendered in Cronometer's UI (amount = grams / measure value);
                `grams` is always what the nutrient math uses. When omitted,
                the ingredient's own gram measure is resolved automatically.
            serving_name: Name of the default serving measure. "full recipe"
                can only be used for the whole batch.
            serving_grams: Grams in one serving. Defaults to the full batch
                weight (i.e. one serving = the whole recipe).
            cooked_grams: Weight of the whole batch after cooking.
                total_grams stays the raw weight.
            comments: Free-text recipe notes.

        Returns {"food_id": int, "total_grams": float, "ingredient_count": int}.
        """
        if not ingredients:
            raise ValueError("create_recipe requires at least one ingredient")
        if cooked_grams is not None and (
            not math.isfinite(cooked_grams) or cooked_grams <= 0
        ):
            raise ValueError(
                f"cooked_grams must be positive and finite, got {cooked_grams}"
            )
        ingredient_rows, nutrients, total_grams = self._recipe_ingredients(
            ingredients, cooked_grams
        )
        batch_grams = cooked_grams or total_grams

        # The first measure in the array becomes the server-assigned
        # defaultMeasureId, so the serving measure leads.
        measures = [
            {
                "id": 0,
                "name": serving_name,
                "value": batch_grams if serving_grams is None else serving_grams,
                "amount": 1.0,
                "type": "Weight",
            },
            {"id": 0, "name": "g", "value": 1.0, "amount": 1.0, "type": "Weight"},
            {
                "id": 0,
                "name": "oz",
                "value": _OZ_GRAMS,
                "amount": 1.0,
                "type": "Weight",
            },
        ]
        if serving_name != "full recipe":
            measures.append(
                {**measures[0], "name": "full recipe", "value": batch_grams}
            )
        elif serving_grams is not None and serving_grams != batch_grams:
            raise ValueError(
                'Use a serving_name other than "full recipe" for a partial serving'
            )

        properties = {"advancedServingSize": "false"}
        if cooked_grams is not None:
            properties["cooked_weight"] = str(float(cooked_grams))

        food_id = self._create_ingredient_food(
            name,
            ingredient_rows,
            measures,
            meal=False,
            nutrients=nutrients,
            comments=comments,
            properties=properties,
        )
        logger.info(
            "Created recipe %r (id=%d, %d ingredients, %.1fg batch)",
            name,
            food_id,
            len(ingredient_rows),
            total_grams,
        )
        return {
            "food_id": food_id,
            "total_grams": total_grams,
            "ingredient_count": len(ingredient_rows),
        }

    def _create_ingredient_food(
        self,
        name: str,
        ingredient_rows: list[dict],
        measures: list[dict],
        *,
        meal: bool,
        nutrients: list[dict],
        comments: str | None = None,
        properties: dict | None = None,
    ) -> int:
        payload = {
            "data": {
                "id": 0,
                "name": name,
                "category": 0,
                "owner": None,
                "retired": None,
                "source": None,
                "defaultMeasureId": 0,
                "comments": comments,
                "alternateId": None,
                "ingredients": ingredient_rows,
                "measures": measures,
                "labelType": "AMERICAN_2016",
                "nutrients": nutrients,
                "properties": properties or {},
                "foodTags": [],
            },
            "config": {"call_version": 1},
        }
        if meal:
            payload["data"]["meal"] = True

        data = self._request("/api/v2/add_food", payload)
        food_id = data.get("id")
        if type(food_id) is not int or food_id <= 0:
            kind = "custom meal" if meal else "recipe"
            raise CronometerError(f"Failed to create {kind}: {data}")
        return food_id

    def update_recipe(
        self,
        food_id: int,
        *,
        name: str | None = None,
        ingredients: list[tuple] | None = None,
        serving_grams: float | None = None,
        cooked_grams: float | None = None,
        comments: str | None = None,
    ) -> dict:
        """Edit a recipe created with create_recipe (or in the app) in place.

        Like the app, this re-sends the whole recipe to /api/v2/add_food with
        its id. New ingredients replace the old list, and the nutrient
        profile is recalculated the way create_recipe does it (the server
        stores what it is sent; it doesn't recalculate). The "full recipe"
        measure follows the new batch weight, or the cooked weight if the
        recipe has one, which new ingredients keep. The default serving keeps its
        weight unless serving_grams is given, except when it was the whole
        batch, in which case it stays the whole batch. Existing measures keep
        their ids, so diary entries that logged the recipe stay valid (their
        nutrition changes with the recipe, as in the app).

        Saved meals are refused. Serving-based recipes only support name and
        notes edits. The "full recipe" measure cannot be resized independently
        of the batch; use a separate default serving for that.

        Args:
            food_id: The recipe's food ID.
            name: New name.
            ingredients: New ingredient list, in create_recipe's format.
            serving_grams: New weight of the default serving.
            cooked_grams: Weight of the whole batch after cooking; 0 removes it.
                total_grams stays the raw weight.
            comments: New recipe notes.

        Returns {"food_id", "name", "total_grams", "ingredient_count"}, plus
        "previous_food_id" when Cronometer saved the edit under a new ID.
        """
        if (
            name is None
            and ingredients is None
            and serving_grams is None
            and cooked_grams is None
            and comments is None
        ):
            raise ValueError(
                "update_recipe needs name, ingredients, serving_grams, "
                "cooked_grams or comments"
            )
        if name is not None and not name.strip():
            raise ValueError("name must not be empty")
        if serving_grams is not None and serving_grams <= 0:
            raise ValueError(f"serving_grams must be positive, got {serving_grams}")
        if cooked_grams is not None and (
            not math.isfinite(cooked_grams) or cooked_grams < 0
        ):
            raise ValueError(
                f"cooked_grams must be finite and non-negative, got {cooked_grams}"
            )
        if ingredients is not None and not ingredients:
            raise ValueError("ingredients must not be empty")

        with self._food_lock(food_id):
            food = self._get_recipe_or_meal(food_id)
            if food.get("meal"):
                raise CronometerError(
                    f"Food {food_id} ({food.get('name')!r}) is a saved meal; "
                    "use update_custom_meal"
                )
            _require_active_food(food, "Recipe")

            measures = food.get("measures") or []
            batch_changed = ingredients is not None or cooked_grams is not None
            if (batch_changed or serving_grams is not None) and any(
                m.get("type") == "Recipe" for m in measures
            ):
                raise CronometerError(
                    f"Recipe {food_id} is serving-based; ingredient, serving-size "
                    f"and cooked-weight updates require a weight-based recipe"
                )
            cooked = cooked_grams
            if cooked is None and ingredients is not None:
                cooked = recipe_cooked_grams(food)
            full_measures = [m for m in measures if m.get("name") == "full recipe"]
            full = full_measures[0] if full_measures else None
            old_batch = full.get("value") if full else None
            if cooked is not None and (
                len(full_measures) != 1
                or not isinstance(old_batch, (int, float))
                or not math.isfinite(old_batch)
                or old_batch <= 0
            ):
                raise CronometerError(
                    f'Recipe {food_id} needs exactly one "full recipe" measure '
                    "with a positive weight to edit its cooked weight"
                )
            default = next(
                (m for m in measures if m.get("id") == food.get("defaultMeasureId")),
                None,
            )
            serving_was_batch = (
                default is not None
                and old_batch is not None
                and default.get("value") == old_batch
            )

            total_grams = sum(i.get("grams") or 0 for i in food["ingredients"])
            if ingredients is not None:
                rows, nutrients, total_grams = self._recipe_ingredients(
                    ingredients, cooked
                )
                food["ingredients"] = rows
                food["nutrients"] = nutrients
            elif cooked_grams is not None:
                self._rescale_recipe(food, old_batch, total_grams, cooked_grams)

            if batch_changed:
                batch_grams = cooked or total_grams
                if full is not None:
                    full["value"] = batch_grams
                if serving_was_batch and serving_grams is None:
                    default["value"] = batch_grams
            if cooked_grams is not None:
                properties = food["properties"] = food.get("properties") or {}
                if cooked_grams:
                    properties["cooked_weight"] = str(float(cooked_grams))
                else:
                    properties.pop("cooked_weight", None)
            if serving_grams is not None:
                if default is None:
                    raise CronometerError(
                        f"Recipe {food_id} has no default serving to resize"
                    )
                if default is full and serving_grams != default.get("value"):
                    raise CronometerError(
                        f"Recipe {food_id} uses the full recipe as its default serving; "
                        f"set a separate default serving in Cronometer before resizing it"
                    )
                default["value"] = serving_grams
            if name is not None:
                _rename_food(food, name)
            if comments is not None:
                food["comments"] = comments

            saved_id = self._save_custom_food(food)["id"]
        logger.info("Updated recipe %r (id=%d)", food["name"], saved_id)
        result = {
            "food_id": saved_id,
            "name": food["name"],
            "total_grams": total_grams,
            "ingredient_count": len(food["ingredients"]),
        }
        if saved_id != food_id:
            result["previous_food_id"] = food_id
        return result

    def _rescale_recipe(
        self, food: dict, old_batch: float, raw_grams: float, cooked_grams: float
    ) -> None:
        """Preserve stored batch totals except water when only the weight changes."""
        rows = food["ingredients"]
        foods = self._ingredient_foods([r["foodId"] for r in rows])
        new_batch = cooked_grams or raw_grams
        water = _recipe_water(rows, foods, raw_grams, new_batch)
        for n in food.get("nutrients") or []:
            if not isinstance(n.get("amount"), (int, float)):
                continue
            total = water if n["id"] == _WATER_ID else n["amount"] * old_batch / 100
            n["amount"] = round(total * 100 / new_batch, 6)

    def _ingredient_foods(self, food_ids: list[int]) -> dict[int, dict]:
        ids = list(dict.fromkeys(food_ids))
        foods = self.get_foods(ids)
        food_by_id = {f.get("id"): f for f in foods if isinstance(f, dict)}
        missing = [fid for fid in ids if fid not in food_by_id]
        if missing:
            raise CronometerError(f"Ingredient food IDs not found: {missing}")
        return food_by_id

    def _resolve_ingredients(
        self, ingredients: list[tuple]
    ) -> tuple[list[dict], dict[int, dict]]:
        """Build meal or recipe rows and return the resolved foods by ID."""
        # Normalize to (food_id, grams, measure_id|None) and validate up front so
        # a malformed entry fails before any network call.
        parsed: list[tuple[int, float, int | None]] = []
        for item in ingredients:
            if len(item) == 2:
                food_id, grams = item
                measure_id = None
            elif len(item) == 3:
                food_id, grams, measure_id = item
            else:
                raise ValueError(
                    f"Each ingredient must be (food_id, grams) or "
                    f"(food_id, grams, measure_id); got {item!r}"
                )
            if type(food_id) not in (int, str) or int(food_id) <= 0:
                raise ValueError(f"Invalid ingredient food_id: {food_id!r}")
            if (
                type(grams) not in (int, float)
                or not math.isfinite(grams)
                or grams <= 0
            ):
                raise ValueError(
                    f"Ingredient grams must be positive; food {food_id} got {grams!r}"
                )
            parsed.append((int(food_id), float(grams), measure_id))

        food_by_id = self._ingredient_foods([fid for fid, _, _ in parsed])
        ingredient_rows: list[dict] = []
        for food_id, grams, measure_id in parsed:
            food = food_by_id[food_id]
            if measure_id is None:
                measure_id = _gram_measure_id(food)
            ingredient_rows.append(
                {
                    "id": 0,
                    "foodId": food_id,
                    "measureId": measure_id,
                    "translationId": _translation_id(food),
                    "grams": grams,
                    "value": grams,
                }
            )
        return ingredient_rows, food_by_id

    def _meal_ingredients(
        self, ingredients: list[tuple], meal_id: int | None = None
    ) -> list[dict]:
        rows, foods = self._resolve_ingredients(ingredients)
        for row in rows:
            food_id, measure_id = row["foodId"], row["measureId"]
            if food_id == meal_id:
                raise ValueError("A meal cannot contain itself")
            measures = foods[food_id].get("measures") or []
            if type(measure_id) is not int or not any(
                m.get("id") == measure_id for m in measures
            ):
                raise ValueError(f"Unknown measure {measure_id!r} for food {food_id}")
        return rows

    def _recipe_ingredients(
        self, ingredients: list[tuple], cooked_grams: float | None
    ) -> tuple[list[dict], list[dict], float]:
        """Build weight-based recipe rows and aggregate nutrients per 100 g."""
        ingredient_rows, food_by_id = self._resolve_ingredients(ingredients)
        total_grams = sum(row["grams"] for row in ingredient_rows)
        batch_totals: dict[int, float] = {}
        for row in ingredient_rows:
            food = food_by_id[row["foodId"]]
            grams = row["grams"]
            for n in food.get("nutrients", []):
                if not isinstance(n, dict):
                    continue
                nid = n.get("id")
                amount = n.get("amount")
                if nid is None or not isinstance(amount, (int, float)):
                    continue
                batch_totals[nid] = batch_totals.get(nid, 0.0) + amount * grams / 100.0

        if cooked_grams:
            water = _recipe_water(
                ingredient_rows, food_by_id, total_grams, cooked_grams
            )
            if _WATER_ID in batch_totals:
                batch_totals[_WATER_ID] = water

        # Cronometer stores recipe nutrients per-100g of the finished batch.
        scale = 100.0 / (cooked_grams or total_grams)
        nutrients = [
            {"id": nid, "amount": round(amount * scale, 6)}
            for nid, amount in sorted(batch_totals.items())
        ]

        return ingredient_rows, nutrients, total_grams

    # ------------------------------------------------------------------
    # Recipe import (free-text ingredients)
    # ------------------------------------------------------------------

    def import_recipe(
        self,
        ingredients_text: str,
        *,
        name: str | None = None,
        save: bool = True,
        poll_interval: float = 1.0,
        timeout: float = 60.0,
    ) -> dict:
        """Import a recipe from a free-text ingredient list.

        The app's "Import Recipe" feature. Where create_recipe needs a food ID
        and gram weight per ingredient, this hands raw lines ("2 tbsp ketchup")
        to Cronometer's parser, which does the food matching and unit-to-gram
        conversion. Matching is fuzzy, so callers should review the results.

        The import is async: the server returns a future id which this polls
        until complete. Matches are then saved via create_recipe.

        Args:
            ingredients_text: Ingredient lines separated by newlines.
            name: Recipe name. Defaults to the server-generated one.
            save: When False, parse only and skip persistence.
            poll_interval: Seconds between poll attempts.
            timeout: Give up after this many seconds of polling.

        Returns "recipe_name", "ingredients" (usable matches), and "unmatched".
        When save=True, also create_recipe's "food_id", "total_grams", and
        "ingredient_count".
        """
        if not ingredients_text or not ingredients_text.strip():
            raise ValueError("import_recipe requires at least one ingredient line")

        started = self._start_recipe_import(ingredients_text)
        result = self._await_async_result(
            started,
            poll_interval=poll_interval,
            timeout=timeout,
        )

        recipe = result.get("recipe") or {}
        recipe_name = name or recipe.get("name") or "Imported recipe"

        matched, unmatched = self._split_import_entries(result.get("entries") or [])

        out: dict = {
            "recipe_name": recipe_name,
            "ingredients": matched,
            "unmatched": unmatched,
        }
        if not save:
            return out

        if not matched:
            raise CronometerError(
                "Recipe import matched no usable ingredients; "
                f"unresolved lines: {[u['raw_text'] for u in unmatched]}"
            )

        created = self.create_recipe(
            recipe_name,
            ingredients=[(m["food_id"], m["grams"], m["measure_id"]) for m in matched],
        )
        return out | created

    def _start_recipe_import(self, ingredients_text: str) -> dict:
        """Kick off an async recipe import and return the initial job state."""
        payload = {
            # An empty url means "parse the text"; the app sends both fields.
            "url": "",
            "ingredients": ingredients_text,
            "enable_async": True,
            "config": {"call_version": 1},
        }
        data = self._request(_IMPORT_RECIPE_ENDPOINT, payload)
        self._raise_if_job_failed(data, "start recipe import")

        if not data.get("id"):
            raise CronometerError(f"Recipe import returned no job id: {data}")

        logger.info("Started recipe import (job=%s)", data["id"])
        return data

    def _await_async_result(
        self,
        started: dict,
        *,
        poll_interval: float,
        timeout: float,
    ) -> dict:
        """Poll an async job until it attaches a result, or fail loudly.

        Small imports can complete on the initial response, so it's checked
        before the first sleep.
        """
        future_id = started["id"]
        data = started
        deadline = time.monotonic() + timeout

        while True:
            result = data.get("result")
            if result:
                logger.info("Recipe import job %s completed", future_id)
                return result

            # 100% can arrive on the same response as the result, so only
            # "done but empty" is an error.
            if data.get("progress") == _IMPORT_COMPLETE_PROGRESS:
                raise CronometerError(
                    f"Recipe import job {future_id} finished without a result: {data}"
                )

            if time.monotonic() >= deadline:
                raise CronometerError(
                    f"Recipe import job {future_id} did not finish within "
                    f"{timeout:g}s (last progress: {data.get('progress')!r}, "
                    f"{data.get('message')!r})"
                )

            time.sleep(poll_interval)
            data = self._request(
                _POLL_ASYNC_ENDPOINT,
                {
                    "futureId": future_id,
                    "resultType": _RECIPE_RESULT_TYPE,
                    "config": {"call_version": 1},
                },
            )
            self._raise_if_job_failed(data, f"poll recipe import job {future_id}")
            logger.debug(
                "Recipe import %s: %s%% %s",
                future_id,
                data.get("progress"),
                data.get("message"),
            )

    @staticmethod
    def _raise_if_job_failed(data: dict, action: str) -> None:
        """Async endpoints signal failure with isError plus a message."""
        if data.get("isError"):
            message = data.get("message") or data.get("messages") or data
            raise CronometerError(f"Failed to {action}: {message}")

    @staticmethod
    def _split_import_entries(entries: list) -> tuple[list[dict], list[dict]]:
        """Split parser entries into usable matches and unresolved lines.

        Entries with no food or a non-positive weight are held back, since
        create_recipe's gram validation would reject the whole batch.
        """
        matched: list[dict] = []
        unmatched: list[dict] = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ingredient = entry.get("ingredient") or {}
            food_id = ingredient.get("foodId")
            grams = ingredient.get("grams")
            row = {
                "raw_text": entry.get("rawIngredientImport"),
                "description": entry.get("description"),
                "food_id": food_id,
                "measure_id": ingredient.get("measureId"),
                "grams": grams,
                # False when the server couldn't map the stated unit onto a
                # real serving size and guessed.
                "serving_size_match": entry.get("servingSizeMatchFound"),
                "alternate_food_ids": entry.get("topKFoodIds") or [],
            }

            if food_id and isinstance(grams, (int, float)) and grams > 0:
                matched.append(row)
            else:
                unmatched.append(row)

        return matched, unmatched

    # ------------------------------------------------------------------
    # Diary: add serving
    # ------------------------------------------------------------------

    def serving_amount_for_units(
        self, food_id: int, measure_id: int, measure_unit_count: float
    ) -> float:
        """Convert a count of the selected unit to the API's `grams` field."""
        if not _positive_finite(measure_unit_count):
            raise ValueError("measure_unit_count must be positive and finite")

        food = self.get_food(food_id)
        measure = next(
            (m for m in food.get("measures") or [] if m.get("id") == measure_id), None
        )
        if food.get("id") != food_id or measure is None:
            raise ValueError(
                f"Unknown measure_id {measure_id} for food {food_id}. "
                "Check get_food_details for available measures."
            )

        value = measure.get("value")
        quantity = measure.get("amount", 1)
        if not _positive_finite(value) or not _positive_finite(quantity):
            raise ValueError(f"Invalid value or quantity for measure_id {measure_id}")
        if measure.get("type") == "Recipe":
            if quantity != 1:
                raise ValueError(
                    "measure_unit_count requires a Recipe measure with quantity 1. "
                    "Check get_food_details for another measure."
                )
            return measure_unit_count
        if measure.get("type") not in ("Weight", "Atomic", "Volume"):
            raise ValueError(f"Unsupported measure type for measure_id {measure_id}")
        grams = measure_unit_count * value / quantity
        if not _positive_finite(grams):
            raise ValueError("Converted grams must be positive and finite")
        return grams

    def add_serving(
        self,
        food_id: int,
        measure_id: int | None,
        grams: float,
        translation_id: int = 0,
        day: date | None = None,
        diary_group: int | None = None,
        at: dtime | None = None,
    ) -> dict:
        """Log a food serving to the diary.

        Args:
            food_id: Cronometer food ID.
            measure_id: Measure/unit ID. Get this from search_food() results
                        (measureId field) or get_food() (defaultMeasureId or measures[].id).
                        0 is only valid for user-created custom foods; database-sourced
                        foods (CRDB/NCCDB/FDC) require a real measure ID.
            grams: API amount: grams for weight, scaled measure value for Volume
                or Atomic units, or selected unit count for Recipe measures.
            translation_id: Translation ID (from search results, usually 0).
            day: Date to log to. Defaults to today.
            diary_group: Group number from get_diary_groups, including 0.
                         None picks by time of day and requires unique enabled
                         Breakfast/Lunch/Dinner/Snacks names in the account.
                         resolve_diary_group maps an explicit name to a number.
            at: Time of day to stamp the entry with, in the account timezone.
                Defaults to now. Also drives the auto meal group.

        Returns the serving confirmation dict from the API.
        """
        when = at or self.now().time()
        day_str = self._format_day(day)
        time_str = f"{when.hour}:{when.minute}:{when.second}"

        if diary_group is None:
            diary_group = self._auto_diary_group_for_hour(when.hour)

        serving = {
            "order": (diary_group << 16) | 1,
            "day": day_str,
            "time": time_str,
            "offset": None,
            "source": None,
            "userId": self.user_id,
            "servingId": None,
            "type": "Serving",
            "foodId": food_id,
            "measureId": measure_id or 0,
            "grams": grams,
            "translationId": translation_id,
        }

        payload = {
            "serving": serving,
            "config": {"call_version": 2},
        }

        data = self._request("/api/v2/add_serving", payload)
        logger.info(
            "Logged serving: food_id=%d, grams=%.1f, day=%s (serving_id=%s)",
            food_id,
            grams,
            day_str,
            data.get("id"),
        )
        return data

    def _serving_lock(self, serving_id: str | int) -> threading.Lock:
        """Serialize the fetch-modify-save cycle for one diary serving."""
        key = str(serving_id)
        with self._serving_locks_guard:
            lock = self._serving_locks.get(key)
            if lock is None:
                lock = self._serving_locks[key] = threading.Lock()
            return lock

    def update_serving(
        self,
        serving_id: str | int,
        day: date | None = None,
        *,
        grams: float | None = None,
        measure_id: int | None = None,
        diary_group: int | None = None,
    ) -> dict:
        """Change the amount, measure or meal group of a logged serving.

        Fetches the day's diary, takes the serving as stored and sends it back
        to /api/v2/edit_serving with the changed fields. The server keeps the
        serving id. The meal group lives in the high bits of `order` (see
        add_serving); a moved serving goes to the end of its new group. The
        app moves entries with /api/v2/update_order, but edit_serving accepts
        a new `order` as well (verified against the live API), so one call
        covers both.

        Args:
            serving_id: The servingId from get_diary.
            day: The day the serving is logged on. Defaults to today.
            grams: New weight in grams. Requires a weight-based food or recipe;
                serving-based recipes store reference-serving counts instead.
            measure_id: New display measure (grams stays the amount).
            diary_group: New meal group number, as resolve_diary_group
                returns it for one of the account's enabled groups.

        Returns the updated serving as sent.
        """
        if grams is None and measure_id is None and diary_group is None:
            raise ValueError("update_serving needs grams, measure_id or diary_group")
        if grams is not None and grams <= 0:
            raise ValueError(f"grams must be positive, got {grams}")
        # Group numbers come from the account's layout (resolve_diary_group);
        # they occupy the high 16 bits of `order`.
        if diary_group is not None and not 0 <= diary_group <= 0xFFFF:
            raise ValueError(f"diary_group must be 0-65535, got {diary_group}")

        with self._serving_lock(serving_id):
            entries = self.get_diary(day).get("diary", [])
            serving = next(
                (e for e in entries if str(e.get("servingId")) == str(serving_id)),
                None,
            )
            if serving is None:
                raise CronometerError(
                    f"No serving {serving_id} in the diary for {self._format_day(day)}"
                )

            serving = dict(serving)
            if grams is not None:
                food = self.get_food(serving["foodId"])
                if any(m.get("type") == "Recipe" for m in food.get("measures") or []):
                    raise CronometerError(
                        f"Serving {serving_id} is a serving-based recipe; grams updates "
                        "require a weight-based food or recipe. Change this amount "
                        "in Cronometer instead."
                    )
                serving["grams"] = grams
            if measure_id is not None:
                serving["measureId"] = measure_id
            if diary_group is not None and serving.get("order", 0) >> 16 != diary_group:
                last = max(
                    (
                        e.get("order", 0) & 0xFFFF
                        for e in entries
                        if e.get("order", 0) >> 16 == diary_group
                    ),
                    default=0,
                )
                serving["order"] = (diary_group << 16) | (last + 1)

            payload = {"serving": serving, "config": {"call_version": 2}}
            data = self._request("/api/v2/edit_serving", payload)
            if str(data.get("id")) != str(serving["servingId"]):
                raise CronometerError(f"Failed to update serving {serving_id}: {data}")
            logger.info("Updated serving %s on %s", serving_id, serving.get("day"))
            return serving

    # ------------------------------------------------------------------
    # Diary: notes
    # ------------------------------------------------------------------

    def add_note(
        self,
        text: str,
        day: date | None = None,
        diary_group: int | None = None,
        at: dtime | None = None,
    ) -> dict:
        """Add a note to a diary day.

        Args:
            text: The note text.
            day: Date to add it to. Defaults to today.
            diary_group: Meal group number the note sits in, as for
                add_serving (None = auto, by time of day; 0 is a real group).
            at: Time of day to stamp the note with, in the account timezone.
                Defaults to now. Also drives the auto meal group.

        Returns the stored note: {"noteId", "text", "day", "time", "order", ...}.
        """
        now = self.now()
        when = at or now.time()
        if diary_group is None:
            diary_group = self._auto_diary_group_for_hour(when.hour)
        # The UTC offset in force on the note's own date and time, in the
        # account's zone (not now's offset: they differ across a DST change).
        stamped = datetime.combine(day or now.date(), when, tzinfo=self._tzinfo())
        offset = int((stamped.utcoffset() or timedelta(0)).total_seconds() // 60)
        extra = {
            "time": f"{when.hour:02d}:{when.minute:02d}:{when.second:02d}",
            "offset": str(offset),
        }
        return self._save_note(
            0,
            text,
            self._format_day(day),
            (diary_group << 16) | 1,
            extra=extra,
        )

    def update_note(self, note_id: int, text: str, day: date | None = None) -> dict:
        """Replace the text of an existing diary note, keeping its place.

        Returns the stored note.
        """
        entries = self.get_diary(day).get("diary", [])
        note = next(
            (
                e
                for e in entries
                if e.get("type") == "Note" and str(e.get("noteId")) == str(note_id)
            ),
            None,
        )
        if note is None:
            raise CronometerError(
                f"No note {note_id} in the diary for {self._format_day(day)}"
            )
        # Send the stored time and offset back so an edit doesn't drop them.
        extra = {k: str(note[k]) for k in ("time", "offset") if note.get(k) is not None}
        return self._save_note(
            note["noteId"], text, note["day"], note["order"], extra=extra
        )

    def _save_note(
        self,
        note_id: int,
        text: str,
        day_str: str,
        order: int,
        *,
        extra: dict[str, str] | None = None,
        _retried: bool = False,
    ) -> dict:
        """Create (note_id 0) or overwrite a note via /photoupload.

        The app writes notes through its photo upload endpoint: a multipart
        form, authenticated by the session token in a `sessionKey` field
        rather than the JSON auth block. Text edits preserve existing photos.
        """
        if not text.strip():
            raise ValueError("note text must not be empty")
        self._ensure_auth()
        sent_token = self._token
        fields = {
            "action": "diaryImage",
            "sessionKey": sent_token,
            "noteId": str(note_id),
            "day": day_str,
            "order": str(order),
            "deleteExistingPhoto": "true" if note_id == 0 else "false",
            "noteText": text,
            **(extra or {}),
        }
        form = httpx.Request(
            "POST", "/", files={k: (None, v) for k, v in fields.items()}
        )
        resp = self._http.post(
            "/photoupload",
            content=form.read(),
            headers={"content-type": form.headers["content-type"]},
        )
        if resp.status_code in (401, 403) and not _retried:
            self._reauthenticate(sent_token)
            return self._save_note(
                note_id, text, day_str, order, extra=extra, _retried=True
            )

        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            raise CronometerError(f"Failed to save note: {resp.text[:300]}") from None
        if isinstance(data, dict) and data.get("result") in ("FAIL", "FAILURE"):
            if not _retried:
                self._reauthenticate(sent_token)
                return self._save_note(
                    note_id, text, day_str, order, extra=extra, _retried=True
                )
            raise CronometerError(f"Failed to save note: {data}")
        if not isinstance(data, dict) or "noteId" not in data:
            raise CronometerError(f"Failed to save note: {data}")
        logger.info("Saved note %s on %s", data["noteId"], day_str)
        return data

    # ------------------------------------------------------------------
    # Diary: get diary entries
    # ------------------------------------------------------------------

    def get_diary(self, day: date | None = None) -> dict:
        """Get all diary entries for a given day.

        Args:
            day: Date to fetch. Defaults to today.

        Returns the full diary response from the API.
        """
        payload = {
            "day": self._format_day(day),
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/get_diary", payload)
        logger.info("Fetched diary for %s", self._format_day(day))
        return data

    # ------------------------------------------------------------------
    # Diary: delete entries
    # ------------------------------------------------------------------

    def delete_entries(self, entry_ids: list[str], day: date | None = None) -> dict:
        """Remove diary entries by their IDs.

        Fetches the diary for the given day, matches entries by their ID --
        servingId for foods, exerciseId for exercises, noteId for notes,
        biometricId for biometrics -- and sends them to the v3 DELETE
        endpoint in the shape the app uses (see _v3_diary_entry).

        Uses: DELETE /api/v3/user/{userId}/diary-entries

        Args:
            entry_ids: List of entry IDs to delete (as strings).
            day: The day the entries belong to. Defaults to today.

        Returns dict with removed IDs and count.
        """
        # Fetch the diary to get full entry objects (required by v3 API)
        diary_data = self.get_diary(day)
        diary_entries = diary_data.get("diary", [])

        id_set = {str(eid) for eid in entry_ids}
        to_delete = []
        removed_ids = []
        for entry in diary_entries:
            entry_id = _diary_entry_id(entry)
            if entry_id is not None and str(entry_id) in id_set:
                to_delete.append(_v3_diary_entry(entry))
                removed_ids.append(str(entry_id))

        if not to_delete:
            logger.warning(
                "None of the requested entry IDs found in diary for %s",
                self._format_day(day),
            )
            return {"removed": [], "count": 0}

        resp = self._request_v3(
            "DELETE",
            "/diary-entries",
            json_body={"diaryEntries": to_delete},
        )

        if resp.status_code == 204:
            logger.info(
                "Deleted %d entries for %s: %s",
                len(removed_ids),
                self._format_day(day),
                removed_ids,
            )
            return {"removed": removed_ids, "count": len(removed_ids)}
        else:
            raise CronometerError(
                f"Delete failed with status {resp.status_code}: {resp.text[:300]}"
            )

    # ------------------------------------------------------------------
    # Diary: mark day complete
    # ------------------------------------------------------------------

    def mark_day_complete(self, day: date | None = None, complete: bool = True) -> dict:
        """Mark a diary day as complete or incomplete.

        Args:
            day: Date to mark. Defaults to today.
            complete: True to mark complete, False for incomplete.

        Returns the API response.
        """
        payload = {
            "day": self._format_day(day),
            "complete": complete,
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/set_complete", payload)
        status = "complete" if complete else "incomplete"
        logger.info("Marked %s as %s", self._format_day(day), status)
        return data

    # ------------------------------------------------------------------
    # Diary: copy from yesterday
    # ------------------------------------------------------------------

    def copy_day(
        self, from_day: date | None = None, to_day: date | None = None
    ) -> dict:
        """Copy all diary entries from one day to another.

        Uses: POST /api/v2/copy

        Args:
            from_day: Source date. Defaults to yesterday.
            to_day: Destination date. Defaults to today.

        Returns the API response with the copied entries.
        """
        from datetime import timedelta

        to_day = to_day or self.today()
        from_day = from_day or (to_day - timedelta(days=1))

        payload = {
            "from": self._format_day(from_day),
            "to": self._format_day(to_day),
            "diaryGroupNumber": None,
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/copy", payload)
        logger.info(
            "Copied entries from %s to %s",
            self._format_day(from_day),
            self._format_day(to_day),
        )
        return data

    # ------------------------------------------------------------------
    # Nutrition: get nutrients
    # ------------------------------------------------------------------

    def get_nutrients(self, day: date | None = None) -> dict:
        """Get nutrient totals for a given day.

        Args:
            day: Date to fetch. Defaults to today.

        Returns the nutrient summary from the API.
        """
        payload = {
            "day": self._format_day(day),
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/get_nutrients", payload)
        logger.info("Fetched nutrients for %s", self._format_day(day))
        return data

    def get_nutrition_scores(
        self, day: date | None = None, *, include_supplements: bool = True
    ) -> dict:
        """Get nutrition scores with per-nutrient consumed amounts.

        This is the richest nutrition endpoint -- it returns category scores
        (All Targets, Vitamins, Minerals, Electrolytes, Antioxidants, Immune
        Support, Metabolism, Bone Health, etc.) with the actual consumed amount
        and confidence level for each nutrient.

        Automatically fetches the diary to obtain serving IDs.

        Uses: POST /api/v2/get_nutrition_scores

        Args:
            day: Date to score. Defaults to today.
            include_supplements: Whether to include supplements in scoring.

        Returns the nutrition scores from the API.
        """
        diary_data = self.get_diary(day)
        diary_entries = diary_data.get("diary", [])

        serving_ids = [
            e["servingId"]
            for e in diary_entries
            if e.get("type") == "Serving" and "servingId" in e
        ]

        payload = {
            "startDay": "1900-1-1",
            "endDay": "1900-1-1",
            "servingIds": serving_ids,
            "supplements": "true" if include_supplements else "false",
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/get_nutrition_scores", payload)
        logger.info(
            "Fetched nutrition scores for %s (%d servings)",
            self._format_day(day),
            len(serving_ids),
        )
        return data

    def get_nutrient_definitions(self) -> dict[int, dict]:
        """Get the nutrient definition map (id -> {name, unit, category}).

        The get_nutrients endpoint returns the account's nutrient catalog --
        names, units, RDIs, and categories -- not consumed amounts. We use it
        purely to label nutrient IDs. Cached after the first call since the
        catalog is stable.
        """
        if self._nutrient_defs is None:
            data = self.get_nutrients()
            defs: dict[int, dict] = {}
            for n in data.get("nutrients", []):
                nid = n.get("id")
                if nid is None:
                    continue
                defs[nid] = {
                    "name": n.get("name"),
                    "unit": n.get("unit"),
                    "category": n.get("category"),
                }
            self._nutrient_defs = defs
        return self._nutrient_defs

    def get_consumed_nutrients(self, day: date | None = None) -> dict:
        """Get consumed nutrient totals for a day, labeled and summarized.

        Builds a clean summary from the server-computed per-nutrient totals in
        get_nutrition_scores (the "All Targets" category), which reflect exactly
        the nutrients the user is tracking (i.e. has targets set for). Each
        nutrient is labeled with its name, unit, and category via the nutrient
        definition catalog.

        Returns a dict:
            {
                "macros": {energy, protein, carbs, net_carbs, fat, fiber,
                           alcohol},  # flat amounts (None if not tracked)
                "nutrients": [
                    {id, name, amount, unit, category, confidence}, ...
                ],
            }

        Note: a nutrient only appears if the user tracks it in Cronometer. To
        see e.g. saturated fat, the user must have a target set for it.
        """
        scores = self.get_nutrition_scores(day)

        # The "All Targets" category contains every tracked nutrient.
        all_targets = next(
            (c for c in scores.get("scores", []) if c.get("title") == "All Targets"),
            None,
        )
        components = (all_targets or {}).get("components", []) if all_targets else []

        defs = self.get_nutrient_definitions()

        nutrients: list[dict] = []
        amounts_by_id: dict[int, float] = {}
        for comp in components:
            nid = comp.get("nutrientId")
            if nid is None:
                continue
            amount = comp.get("amount")
            amounts_by_id[nid] = amount
            meta = defs.get(nid, {})
            nutrients.append(
                {
                    "id": nid,
                    "name": meta.get("name"),
                    "amount": amount,
                    "unit": meta.get("unit"),
                    "category": meta.get("category"),
                    "confidence": comp.get("confidence"),
                }
            )

        macros = {key: amounts_by_id.get(nid) for key, nid in SUMMARY_MACRO_IDS.items()}

        logger.info(
            "Built consumed nutrient summary for %s (%d tracked nutrients)",
            self._format_day(day),
            len(nutrients),
        )
        return {"macros": macros, "nutrients": nutrients}

    def label_diary_groups(self, diary: dict) -> dict:
        """Add each diary entry's group (meal slot) name (best-effort).

        Every entry's `order` carries its group in the bits above 16, but the
        number means nothing without the account's group names (see
        get_diary_groups). This adds to each entry:

          diary_group: {"group": int, "name": str | None}

        `name` is None when the number isn't one of the account's groups,
        rather than a guess. Disabled groups are named too, since an entry
        can still sit in one.

        Best-effort like enrich_diary_servings: if the group names can't be
        read the diary is returned unlabeled. The diary dict is mutated in
        place and also returned. The profile is only read when at least one
        entry has an order, and a warm cache makes it free.
        """
        if not isinstance(diary, dict):
            return diary
        entries = diary.get("diary")
        if not isinstance(entries, list):
            return diary

        def entry_group(entry: object) -> int | None:
            order = entry.get("order") if isinstance(entry, dict) else None
            if isinstance(order, int) and not isinstance(order, bool) and order >= 0:
                return order >> 16
            return None

        if all(entry_group(e) is None for e in entries):
            return diary
        try:
            groups, _ = self._diary_groups_for_lookup()
        except Exception as exc:  # best-effort: keep the diary unlabeled
            logger.warning("Diary group labels skipped (profile read failed): %s", exc)
            return diary

        names = {g["group"]: g["name"] for g in groups}
        for entry in entries:
            group = entry_group(entry)
            if group is not None:
                entry["diary_group"] = {"group": group, "name": names.get(group)}
        return diary

    def enrich_diary_servings(self, diary: dict) -> dict:
        """Merge food metadata into a raw get_diary payload (best-effort).

        Diary "Serving" entries carry only numeric IDs (foodId, measureId,
        grams). This resolves each foodId via a single batch get_foods call and
        merges per-entry:

          - name, source, category: from the food object
          - serving_size: {measure_id, quantity, unit, grams} defining one
            portion in the entry's measureId. Only non-Recipe foods fall back
            to defaultMeasureId. Recipe measures have null grams: their value
            gives units per batch.
          - servings: number of those portions consumed, when derivable
          - nutrients: the food's nutrient profile scaled to the entry's amount
            (per batch for Recipe measures, per 100 g otherwise), labeled with
            name/unit/category via the nutrient definitions catalog

        Enrichment is best-effort: if the get_foods call fails or a food is not
        returned, the corresponding entries are left unchanged. The diary dict
        is mutated in place and also returned. Non-Serving entries (Exercise,
        Biometric) already carry a name and are left untouched.
        """
        if not isinstance(diary, dict):
            return diary
        entries = diary.get("diary")
        if not isinstance(entries, list):
            return diary

        food_ids = sorted(
            {
                e["foodId"]
                for e in entries
                if isinstance(e, dict)
                and e.get("type") == "Serving"
                and isinstance(e.get("foodId"), int)
            }
        )
        if not food_ids:
            return diary

        try:
            foods = self.get_foods(food_ids)
        except Exception as exc:  # best-effort: keep diary without names
            logger.warning("Diary enrichment skipped (get_foods failed): %s", exc)
            return diary

        food_by_id = {f.get("id"): f for f in foods if isinstance(f, dict)}
        try:
            defs = self.get_nutrient_definitions()
        except Exception:
            defs = {}

        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "Serving":
                continue
            food = food_by_id.get(entry.get("foodId"))
            if not food:
                continue

            entry["name"] = food.get("name")
            entry["source"] = food.get("source")
            if food.get("category") is not None:
                entry["category"] = food.get("category")

            measures = {
                m.get("id"): m for m in food.get("measures", []) if isinstance(m, dict)
            }
            measure_id = entry.get("measureId")
            measure = measures.get(measure_id) if measure_id is not None else None
            if measure is None:
                # A different Recipe measure can have a different batch divisor.
                if any(m.get("type") == "Recipe" for m in measures.values()):
                    continue
                measure = measures.get(food.get("defaultMeasureId"))
            is_recipe = measure is not None and measure.get("type") == "Recipe"
            value = measure.get("value") if measure else None
            if measure:
                quantity = measure.get("amount", 1)
                entry["serving_size"] = {
                    "measure_id": measure.get("id"),
                    "quantity": quantity if _positive_finite(quantity) else None,
                    "unit": measure.get("name"),
                    "grams": None if is_recipe else value,
                }

            grams = entry.get("grams")
            if isinstance(grams, (int, float)):
                if is_recipe:
                    # Recipe "grams" counts selected units; value is units per batch.
                    entry["servings"] = round(grams, 4)
                    if not _positive_finite(value):
                        continue
                    scale = grams / value
                else:
                    if _positive_finite(value):
                        entry["servings"] = round(grams / value, 4)
                    scale = grams / 100.0
                scaled: list[dict] = []
                for n in food.get("nutrients", []):
                    if not isinstance(n, dict):
                        continue
                    nid = n.get("id")
                    amount = n.get("amount")
                    if nid is None or not isinstance(amount, (int, float)):
                        continue
                    meta = defs.get(nid, {})
                    scaled.append(
                        {
                            "id": nid,
                            "name": meta.get("name"),
                            "amount": round(amount * scale, 4),
                            "unit": meta.get("unit"),
                            "category": meta.get("category"),
                        }
                    )
                entry["nutrients"] = scaled

        logger.info("Enriched %d diary foods with names/nutrients", len(food_by_id))
        return diary

    # ------------------------------------------------------------------
    # Macro targets
    # ------------------------------------------------------------------

    def get_macro_schedules(self) -> dict:
        """Get the weekly macro target schedule.

        Returns the schedule mapping days of week to macro templates.
        """
        payload = {"config": {"call_version": 1}}
        data = self._request("/api/v2/get_macro_schedules", payload)
        logger.info("Fetched macro schedules")
        return data

    def get_macro_target_templates(self) -> dict:
        """Get all saved macro target templates.

        Returns the list of macro target templates with their values.
        """
        payload = {"config": {"call_version": 1}}
        data = self._request("/api/v2/get_macro_target_templates", payload)
        logger.info("Fetched macro target templates")
        return data

    def get_target_rows(self) -> dict[int, dict]:
        """Per-nutrient target rows keyed by nutrient id (/api/v2/get_targets).

        Each row is {"id", "min", "max", "vis", "custom"}.
        """
        data = self._request("/api/v2/get_targets", {"config": {"call_version": 1}})
        return {row["id"]: row for row in data.get("targets") or [] if "id" in row}

    def _edit_target_row(self, current: dict, nutrient_id: int, **changes) -> dict:
        """Write one target row with /api/v2/edit_target.

        edit_target replaces the whole row (a field left out is cleared), so
        the current row is merged first. The write field for `custom` is `cus`.
        """
        body = {
            "id": nutrient_id,
            "min": current.get("min"),
            "max": current.get("max"),
            "vis": current.get("vis", True),
            "cus": current.get("custom", False),
        }
        body.update(changes)
        data = self._request("/api/v2/edit_target", dict(body))
        if data.get("result") != "SUCCESS":
            raise CronometerError(f"edit_target {nutrient_id} failed: {data}")
        return body

    def get_fixed_macro_targets(self) -> dict:
        """Macro targets, weight goal and sodium target.

        Gram targets come from profile prefs (what the diary summary and
        energy target use); `rows` shows the per-nutrient target rows the app
        displays next to the diary totals, which set_macro_targets keeps equal.
        The daily energy target is not stored: Cronometer derives it from BMR,
        activity and `weightGoal` (weight change per week, negative to lose),
        so the weight goal is how the calorie target moves.
        """
        prefs = self._get_profile_prefs()

        def num(key: str) -> float | None:
            val = prefs.get(key)
            try:
                return float(val) if val is not None else None
            except TypeError, ValueError:
                return None

        out = {name: num(key) for name, key in FIXED_TARGET_PREFS.items()}
        out["weight_goal_per_week"] = num("weightGoal")
        out["weight_unit"] = prefs.get("weightUnit")
        rows = self.get_target_rows()
        sodium = rows.get(SODIUM_ID) or {}
        out["sodium_mg_min"] = sodium.get("min")
        out["sodium_mg_max"] = sodium.get("max")
        out["rows"] = {
            name: {
                "min": rows.get(nid, {}).get("min"),
                "max": rows.get(nid, {}).get("max"),
            }
            for name, nid in TARGET_ROW_IDS.items()
        }
        return out

    def set_macro_targets(
        self,
        protein_g: float | None = None,
        fat_g: float | None = None,
        net_carbs_g: float | None = None,
        weight_goal_per_week: float | None = None,
        sodium_mg_min: float | None = None,
        sodium_mg_max: float | None = None,
    ) -> dict:
        """Set macro targets in grams, the weekly weight goal and/or sodium.

        Gram targets are written to both stores the app keeps: the profile
        prefs (/api/v2/set_pref, value plus its `.max` twin) and the
        per-nutrient target row (/api/v2/edit_target, min = max = value,
        marked custom). Sodium is a target row only. Only the arguments passed
        change; a one-sided sodium change keeps the other bound. Gram updates
        require Fixed Targets mode. Validation completes before any write,
        and both stores are read back; raises if a value did not stick.
        """
        grams = {"protein_g": protein_g, "fat_g": fat_g, "net_carbs_g": net_carbs_g}
        for name, val in grams.items():
            if val is not None and not 0 <= val <= 1000:
                raise CronometerError(f"{name} must be between 0 and 1000, got {val}")
        if weight_goal_per_week is not None and not -2 <= weight_goal_per_week <= 2:
            raise CronometerError(
                f"weight_goal_per_week must be between -2 and 2, got {weight_goal_per_week}"
            )
        for name, val in (
            ("sodium_mg_min", sodium_mg_min),
            ("sodium_mg_max", sodium_mg_max),
        ):
            if val is not None and not 0 <= val <= 20000:
                raise CronometerError(f"{name} must be between 0 and 20000, got {val}")
        if (
            sodium_mg_min is not None
            and sodium_mg_max is not None
            and sodium_mg_min > sodium_mg_max
        ):
            raise CronometerError("sodium_mg_min must not be above sodium_mg_max")

        writes: dict[str, str] = {}
        for name, val in grams.items():
            if val is not None:
                key = FIXED_TARGET_PREFS[name]
                writes[key] = f"{float(val):.1f}"
                writes[key + ".max"] = f"{float(val):.1f}"
        if weight_goal_per_week is not None:
            writes["weightGoal"] = f"{float(weight_goal_per_week):.1f}"
        row_changes = {
            TARGET_ROW_IDS[name]: {"min": float(v), "max": float(v), "cus": True}
            for name, v in grams.items()
            if v is not None
        }
        touch_sodium = sodium_mg_min is not None or sodium_mg_max is not None
        if not writes and not touch_sodium:
            raise CronometerError("Pass at least one target to change")

        with self._macro_targets_lock:
            if row_changes and self._get_profile_prefs().get("macroIndex") not in (
                0,
                "0",
            ):
                raise CronometerError(
                    "Gram targets require Fixed Targets mode. Select Fixed Targets "
                    "in Cronometer's Macro & Energy Targets before retrying; "
                    "no targets were changed."
                )
            rows = self.get_target_rows() if row_changes or touch_sodium else {}
            if touch_sodium:
                cur = rows.get(SODIUM_ID) or {}
                lo = (
                    float(sodium_mg_min)
                    if sodium_mg_min is not None
                    else cur.get("min")
                )
                hi = (
                    float(sodium_mg_max)
                    if sodium_mg_max is not None
                    else cur.get("max")
                )
                if lo is not None and hi is not None and lo > hi:
                    raise CronometerError(
                        f"sodium min {lo} would be above max {hi}; pass both bounds"
                    )
                row_changes[SODIUM_ID] = {"min": lo, "max": hi, "cus": True}

            # 1) profile prefs
            for key, val in writes.items():
                data = self._request(
                    "/api/v2/set_pref",
                    {"key": key, "val": val, "config": {"call_version": 1}},
                )
                if data.get("result") != "SUCCESS":
                    raise CronometerError(f"set_pref {key} failed: {data}")
            if writes:
                prefs = self._get_profile_prefs()
                wrong = {
                    k: prefs.get(k) for k, v in writes.items() if str(prefs.get(k)) != v
                }
                if wrong:
                    raise CronometerError(
                        f"Targets did not read back as written: {wrong}"
                    )

            # 2) per-nutrient target rows
            if row_changes:
                for nid, changes in row_changes.items():
                    self._edit_target_row(rows.get(nid) or {}, nid, **changes)
                after = self.get_target_rows()
                wrong_rows = {
                    nid: after.get(nid)
                    for nid, ch in row_changes.items()
                    if (after.get(nid) or {}).get("min") != ch["min"]
                    or (after.get(nid) or {}).get("max") != ch["max"]
                }
                if wrong_rows:
                    raise CronometerError(
                        f"Target rows did not read back as written: {wrong_rows}"
                    )

            logger.info("Set macro targets: prefs=%s rows=%s", writes, row_changes)
            return self.get_fixed_macro_targets()

    def _get_profile_prefs(self) -> dict:
        """Profile prefs as one flat dict (the API returns one-key objects)."""
        profile = self._request("/api/v2/get_profile", {"config": {"call_version": 1}})
        prefs: dict = {}
        for pref in profile.get("prefs") or []:
            if isinstance(pref, dict):
                prefs.update(pref)
        return prefs

    def get_diary_groups(self) -> list[dict]:
        """The account's diary groups (meal slots), in diary order.

        Group names are account settings stored as DG01..DG08 profile prefs
        (name) with a DGnnON twin (visibility). A diary entry's `order` carries
        its group in the bits above 16 (`order >> 16`), and that index is the
        pref number minus one: DG01 is group 0, DG02 is group 1, and so on.
        The names and count are customizable,
        so "lunch" is not always group 2 -- resolve names through this list
        instead of assuming the default Breakfast/Lunch/Dinner/Snacks layout.
        Unset names and visibility flags use compatibility defaults: groups
        0-4 are enabled and groups 5-7 are hidden.

        Returns [{"group": int, "pref": "DG04", "name": str, "enabled": bool}].
        """
        prefs = self._get_profile_prefs()
        groups: list[dict] = []
        for group, (default_name, default_enabled) in enumerate(_DIARY_GROUP_DEFAULTS):
            key = f"DG{group + 1:02}"
            value = prefs.get(key, default_name)
            groups.append(
                {
                    "group": group,
                    "pref": key,
                    "name": str(value) if value else f"Group {group + 1}",
                    "enabled": str(prefs.get(f"{key}ON", default_enabled)).lower()
                    == "true",
                }
            )
        with self._diary_groups_lock:
            self._diary_groups = groups
            self._diary_groups_at = time.monotonic()
        return groups

    def _diary_groups_for_lookup(self) -> tuple[list[dict], bool]:
        """Cached diary groups, or a fresh read if the cache is empty or old.

        Returns (groups, fetched) where `fetched` says this call read the
        profile, so a caller that misses knows a retry would only repeat it.
        """
        with self._diary_groups_lock:
            cached = self._diary_groups
            age = time.monotonic() - self._diary_groups_at
        if cached is not None and age < _DIARY_GROUPS_TTL_SECONDS:
            return cached, False
        return self.get_diary_groups(), True

    def resolve_diary_group(self, diary_group: str) -> dict:
        """Turn a diary group name into the group number the write calls take.

        "auto" (any case) resolves to None, which add_serving, add_note and
        add_exercise treat as "pick by time of day". Any other value is
        matched, ignoring case and whitespace, against the names of the account's
        enabled groups (see get_diary_groups), so "dinner" is group 4 on an
        account with a "Post-workout" slot and 3 on one without.

        A name that isn't in the cached list is looked up again once before
        failing, so groups renamed or added in the app work without a restart.

        Raises ValueError for an unknown, disabled or ambiguous name.
        Group 0 is writable like every other enabled group.

        Returns {"group": int, "name": str}; "auto" gives {"group": None, "name":
        "auto"}.
        """
        key = _diary_group_key(diary_group)
        if key == "auto":
            return {"group": None, "name": "auto"}

        def find(groups: list[dict]) -> list[dict]:
            return [g for g in groups if _diary_group_key(g["name"]) == key]

        groups, fetched = self._diary_groups_for_lookup()
        matches = find(groups)
        if not matches and not fetched:
            groups = self.get_diary_groups()
            matches = find(groups)

        writable = [g for g in matches if g["enabled"]]
        if len(writable) > 1:
            numbers = ", ".join(str(g["group"]) for g in writable)
            raise ValueError(
                f"Ambiguous diary_group '{diary_group}': matches groups {numbers}. "
                "Give these groups distinct names in Cronometer before retrying."
            )
        if writable:
            match = writable[0]
            return {"group": match["group"], "name": match["name"]}
        if not matches:
            names = ["auto"] + [g["name"] for g in groups if g["enabled"]]
            raise ValueError(
                f"Invalid diary_group '{diary_group}'. "
                f"Must be one of: {', '.join(names)}."
            )
        raise ValueError(
            f"Diary group '{matches[0]['name']}' is disabled in the account."
        )

    def _auto_diary_group_for_hour(self, hour: int) -> int:
        """Resolve all four meal names from one account layout before picking."""

        def find(groups: list[dict]) -> dict[str, list[int]]:
            meals: dict[str, list[int]] = {
                name: [] for name in ("breakfast", "lunch", "dinner", "snacks")
            }
            for group in groups:
                key = _diary_group_key(group["name"])
                if group["enabled"] and key in meals:
                    meals[key].append(group["group"])
            return meals

        groups, fetched = self._diary_groups_for_lookup()
        meals = find(groups)
        if any(len(matches) != 1 for matches in meals.values()) and not fetched:
            groups = self.get_diary_groups()
            meals = find(groups)
        if any(len(matches) != 1 for matches in meals.values()):
            names = ", ".join(g["name"] for g in groups if g["enabled"]) or "(none)"
            raise ValueError(
                "Cannot resolve diary_group 'auto': requires unique enabled "
                "Breakfast, Lunch, Dinner and Snacks groups. "
                f"Available groups: {names}. "
                "Choose an explicit diary_group from get_diary_groups."
            )
        return meals[_meal_name_for_hour(hour)][0]

    def get_macro_split(self) -> dict:
        """Saved macro ratios as percentages of energy.

        All shares are None when the total is unknown or zero. These ratios
        are inactive when the account uses fixed targets or the keto calculator.
        """
        with self._macro_split_lock:
            return macro_percentages(macro_ratios(self._get_profile_prefs()))

    def _set_macro_pref(self, key: str, value: str | float) -> None:
        payload = {
            "key": key,
            "val": str(value),
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/set_pref", payload)
        if data.get("result") != "SUCCESS":
            raise CronometerError(f"Failed to set {key}: {data}")

    def _restore_macro_split(self, original: dict, attempted: list[str]) -> str:
        issues = []
        for key in attempted:
            if original.get(key) is None:
                issues.append(f"cannot restore unset {key}")
                continue
            try:
                self._set_macro_pref(key, original[key])
            except Exception as exc:
                issues.append(f"restoring {key} failed: {exc}")
        details = f" Recovery issues: {'; '.join(issues)}." if issues else ""
        try:
            current = macro_ratios(self._get_profile_prefs())
            restored = current == macro_ratios(original)
            percentages = macro_percentages(current)
        except Exception as exc:
            return (
                "Current macro split is unknown; changes may remain "
                f"(readback failed: {exc}).{details}"
            )
        outcome = (
            "Previous macro split restored."
            if restored
            else "Partial macro update remains."
        )
        return (
            f"{outcome} Current raw ratios: {json.dumps(current)}; "
            f"current split (%): {json.dumps(percentages)}.{details}"
        )

    def set_macro_split(self, protein: float, carbs: float, fat: float) -> dict:
        """Set the macro split, in percent of energy.

        Requires ratio mode and shares totaling 100. Writes one preference
        per macro; on failure, attempts restoration and reports the readback.
        Returns the split as written on success.
        """
        split = {"protein": protein, "carbs": carbs, "fat": fat}
        validate_macro_split(split)
        with self._macro_split_lock:
            original = self._get_profile_prefs()
            if original.get("macroIndex") not in (6, "6"):
                raise CronometerError(
                    "Macro split requires Macro Ratios mode. Select Ratios in "
                    "Cronometer's Macro & Energy Targets before retrying; "
                    "no preferences were changed."
                )
            attempted = []
            for name, key in MACRO_SPLIT_PREFS.items():
                # A timeout can occur after the server commits the preference.
                attempted.append(key)
                try:
                    self._set_macro_pref(key, float(split[name]))
                except Exception as exc:
                    outcome = self._restore_macro_split(original, attempted)
                    raise CronometerError(
                        f"Failed to set {key} ({type(exc).__name__}: {exc}). {outcome}"
                    ) from exc
        logger.info("Set macro split to %s", split)
        return split

    # ------------------------------------------------------------------
    # Fasting
    # ------------------------------------------------------------------

    def get_fasting_with_date_range(
        self, start: date | None = None, end: date | None = None
    ) -> dict:
        """Get fasting history for a date range.

        Args:
            start: Start date. Defaults to 30 days ago.
            end: End date. Defaults to today.

        Returns fasting entries from the API.
        """
        from datetime import timedelta

        end = end or self.today()
        start = start or (end - timedelta(days=30))

        payload = {
            "start": self._format_day(start),
            "end": self._format_day(end),
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/get_fasting_with_date_range", payload)
        logger.info("Fetched fasting data %s to %s", start, end)
        return data

    def get_fasting_stats(self) -> dict:
        """Get aggregate fasting statistics.

        Returns total fasting hours, longest fast, averages, etc.
        """
        payload = {"config": {"call_version": 1}}
        data = self._request("/api/v2/get_fasting_stats", payload)
        logger.info("Fetched fasting stats")
        return data

    # ------------------------------------------------------------------
    # Biometrics
    # ------------------------------------------------------------------

    def get_metrics(self) -> list[dict]:
        """Get the biometric metric catalog.

        Each metric describes one trackable biometric (Weight, Body Fat,
        Heart Rate, Blood Glucose, Waist Size, ...) with keys: id, name,
        legacy (bool), and units -- a list of {id, name, ...} the value can
        be expressed in. Cronometer stores every biometric under one of
        these metric IDs.

        Uses: POST /api/v2/get_metrics
        """
        payload = {"config": {"call_version": 1}}
        data = self._request("/api/v2/get_metrics", payload)
        return data.get("metrics", [])

    def get_biometrics(
        self,
        metric_id: int,
        unit_id: int,
        start: date | None = None,
        end: date | None = None,
    ) -> dict:
        """Get a biometric time series (e.g. weight, body fat) over a range.

        Args:
            metric_id: Metric ID from get_metrics (e.g. 1 for Weight).
            unit_id: Unit ID from the metric's units list (e.g. 1 for kg).
            start: Start date. Defaults to 30 days before `end`.
            end: End date. Defaults to today.

        Uses: POST /api/v2/get_biometrics

        Returns the API response: {"data": [{"day": "YYYY-MM-DD", "value": float}, ...]}.
        """
        from datetime import timedelta

        end = end or self.today()
        start = start or (end - timedelta(days=30))

        payload = {
            "metricId": metric_id,
            "unitId": unit_id,
            "start": self._format_day(start),
            "end": self._format_day(end),
            "config": {"call_version": 1},
        }
        data = self._request("/api/v2/get_biometrics", payload)
        logger.info(
            "Fetched biometrics for metric %d (unit %d) %s to %s",
            metric_id,
            unit_id,
            self._format_day(start),
            self._format_day(end),
        )
        return data

    def add_biometric(
        self,
        metric_id: int,
        unit_id: int,
        amount: float,
        day: date | None = None,
    ) -> dict:
        """Record a biometric value (e.g. a weight or body fat reading).

        Args:
            metric_id: Metric ID from get_metrics (e.g. 1 for Weight,
                8 for Body Fat).
            unit_id: Unit ID from that metric's units (e.g. 1 for kg, 2 for
                lbs). The value is stored in this unit.
            amount: The reading.
            day: Date of the reading. Defaults to today.

        Several readings of one metric can share a day; get_biometrics then
        reports their average. A reading on an earlier day doesn't change
        the profile's current weight.

        Uses: POST /api/v2/add_biometric

        Returns {"biometricId": int, "metricId", "unitId", "amount", "day"}.
        """
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(f"amount must be a non-negative number, got {amount}")
        biometric = {
            "biometricId": 0,
            "type": "Biometric",
            "metricId": metric_id,
            "unitId": unit_id,
            "amount": amount,
            "day": self._format_day(day),
            "order": 1,
            "meta": None,
            "externalId": None,
            "source": None,
            "userId": self.user_id,
        }
        payload = {"biometric": biometric, "config": {"call_version": 1}}
        data = self._request("/api/v2/add_biometric", payload)
        if not data.get("id"):
            raise CronometerError(f"Failed to add biometric: {data}")
        logger.info(
            "Recorded metric %d = %s (unit %d) on %s",
            metric_id,
            amount,
            unit_id,
            biometric["day"],
        )
        return {
            "biometricId": data["id"],
            "metricId": metric_id,
            "unitId": unit_id,
            "amount": amount,
            "day": (day or self.today()).isoformat(),
        }

    # ------------------------------------------------------------------
    # Exercise
    # ------------------------------------------------------------------

    def get_activities(self) -> list[dict]:
        """List every activity an exercise can be logged as.

        The app's activity picker merges two catalogs: the current one from
        /api/v2/get_activity_forest (about 200 activities, ids from 1135 up,
        grouped into categories) and the older, more detailed one from
        /api/v2/all_legacy_activities (about 1100, ids 1-1134, e.g. "Walking
        3.0 mph, moderate"). The id ranges don't overlap, and add_exercise
        accepts ids from either.

        Returns [{"id": int, "name": str, "legacy": bool}, ...].
        """
        config = {"config": {"call_version": 1}}
        forest = self._request("/api/v2/get_activity_forest", dict(config))
        legacy = self._request("/api/v2/all_legacy_activities", dict(config))
        activities = [
            {"id": a["id"], "name": a["name"], "legacy": False}
            for a in (forest.get("activitiesMap") or {}).values()
        ]
        activities += [
            {"id": a["id"], "name": a["name"], "legacy": True}
            for a in legacy.get("activities") or []
        ]
        return activities

    def add_exercise(
        self,
        activity_id: int,
        minutes: float,
        calories: float,
        day: date | None = None,
        diary_group: int | None = None,
    ) -> dict:
        """Log an exercise with a given calorie burn.

        The app computes the burn itself from the activity, the minutes and
        the user's weight and sends it with calorieOverride false. Here the
        caller supplies it and calorieOverride is set, so no activity
        intensity data is needed. The server still requires the body weight
        (in lb), which is taken from the profile.

        Args:
            activity_id: Activity ID from get_activities.
            minutes: Duration in minutes.
            calories: Calories burned (a positive number).
            day: Date to log to. Defaults to today.
            diary_group: Meal group, as for add_serving (None = auto).

        Uses: POST /api/v2/add_exercise

        Returns {"exerciseId": int, "activityId", "minutes", "calories", "day"}.
        """
        if not math.isfinite(minutes) or minutes <= 0:
            raise ValueError(f"minutes must be positive, got {minutes}")
        if not math.isfinite(calories) or calories < 0:
            raise ValueError(f"calories must be zero or positive, got {calories}")
        if diary_group is None:
            diary_group = self._auto_diary_group_for_hour(self.now().hour)

        exercise = {
            "exerciseId": None,
            "type": "Exercise",
            "activityId": activity_id,
            "activitySpecId": None,
            "minutes": minutes,
            "calories": -calories,  # stored negative: energy out
            "calorieOverride": True,
            "weight": round(self._profile_weight_kg() / _KG_PER_LB, 1),
            "day": self._format_day(day),
            "order": (diary_group << 16) | 1,
            "name": None,
            "meta": None,
            "externalId": None,
            "source": None,
            "userId": self.user_id,
        }
        payload = {"exercise": exercise, "config": {"call_version": 1}}
        data = self._request("/api/v2/add_exercise", payload)
        if not data.get("id"):
            raise CronometerError(f"Failed to add exercise: {data}")
        logger.info(
            "Logged exercise %d (%.0f min, %.0f kcal) on %s",
            activity_id,
            minutes,
            calories,
            exercise["day"],
        )
        return {
            "exerciseId": data["id"],
            "activityId": activity_id,
            "minutes": minutes,
            "calories": calories,
            "day": (day or self.today()).isoformat(),
        }

    def _profile_weight_kg(self) -> float:
        """The current body weight from the profile's prefs, in kg."""
        profile = self._request("/api/v2/get_profile", {"config": {"call_version": 1}})
        for pref in profile.get("prefs") or []:
            if "weightInKG" in pref:
                return float(pref["weightInKG"])
        raise CronometerError(
            "The profile has no weight; set one in Cronometer before logging exercise"
        )


# ======================================================================
# Helpers
# ======================================================================


def _positive_finite(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def recipe_cooked_grams(food: dict) -> float | None:
    """The cooked batch weight the app stores on a recipe, if it has one."""
    try:
        grams = float((food.get("properties") or {}).get("cooked_weight"))
    except TypeError, ValueError:
        return None
    return grams if math.isfinite(grams) and grams > 0 else None


def _recipe_water(
    rows: list[dict], foods: dict[int, dict], raw_grams: float, batch_grams: float
) -> float:
    """Water lost follows weight lost. A heavier batch keeps its raw water."""
    raw_water = unknown = 0.0
    for row in rows:
        grams = row.get("grams") or 0
        nutrients = foods[row["foodId"]].get("nutrients") or []
        water = next(
            (
                n.get("amount")
                for n in nutrients
                if isinstance(n, dict) and n.get("id") == _WATER_ID
            ),
            None,
        )
        if isinstance(water, (int, float)):
            raw_water += water * grams / 100
        else:
            unknown += grams

    lost = max(0.0, raw_grams - batch_grams)
    if lost > raw_water + unknown:
        raise CronometerError(
            f"cooked_grams {batch_grams:g} is too light: the ingredients weigh "
            f"{raw_grams:.0f} g and only about {raw_water + unknown:.0f} g of that can "
            f"cook off as water. Give the weight of the whole batch in grams"
        )
    return max(0.0, raw_water - lost)


def meal_serving(food: dict) -> dict | None:
    """Resolve one whole meal, preferring the default among duplicate measures."""
    measures = food.get("measures") or []
    for measure in sorted(
        measures, key=lambda m: m.get("id") != food.get("defaultMeasureId")
    ):
        if (
            measure.get("type") == "Recipe"
            and measure.get("value") == 1
            and measure.get("id")
            and measure.get("name") != "g"
        ):
            return {
                "measure_id": measure["id"],
                "translation_id": _translation_id(food),
                "grams": 1.0,
            }
    return None


def _require_active_food(food: dict, kind: str) -> None:
    if food.get("retired"):
        raise CronometerError(
            f"{kind} {food['id']} is retired; check get_my_foods for the current ID"
        )


def _rename_food(food: dict, name: str) -> None:
    food["name"] = name
    for translation in food.get("translations") or []:
        translation["name"] = name


def _gram_measure_id(food: dict) -> int:
    """Return the food's gram measure ID, for use as an ingredient.

    Ingredient measures are display metadata -- Cronometer renders the amount
    as grams / measure value -- so the 1-gram measure makes the UI show the
    gram weight directly. Falls back to the food's default measure when no
    gram measure exists, since `grams` is what the nutrient math uses either
    way.
    """
    for m in food.get("measures", []):
        if isinstance(m, dict) and m.get("name") == "g" and m.get("value") == 1:
            return m["id"]
    return food.get("defaultMeasureId") or 0


def _translation_id(food: dict) -> int:
    """Return the food's primary translation ID, or 0 if it has none."""
    translations = food.get("translations")
    if isinstance(translations, list) and translations:
        first = translations[0]
        if isinstance(first, dict):
            return first.get("translationId") or 0
    return 0


_KG_PER_LB = 0.45359237


# The id key get_diary uses for each diary entry type.
_DIARY_ENTRY_ID_KEYS = {
    "Serving": "servingId",
    "Exercise": "exerciseId",
    "Note": "noteId",
    "Biometric": "biometricId",
}


def _diary_entry_id(entry: dict) -> int | None:
    """The id of a get_diary entry, whatever its type."""
    key = _DIARY_ENTRY_ID_KEYS.get(entry.get("type", "Serving"), "servingId")
    return entry.get(key)


def _v3_diary_entry(entry: dict) -> dict:
    """Reshape a get_diary entry into what the v3 delete accepts.

    Servings and exercises go back as they are. Notes and biometrics are
    keyed by a plain `id` there (with noteId/biometricId the server answers
    204 but deletes nothing, or 400). The v3 endpoint also wants `meta` as a
    JSON string, not the object get_diary returns, or it answers 400 "Not
    able to deserialize data provided". Both verified against the live API
    and matching what the app sends.
    """
    out = dict(entry)
    if out.get("type") in ("Note", "Biometric"):
        out["id"] = out.pop(_DIARY_ENTRY_ID_KEYS[out["type"]])
    if isinstance(out.get("meta"), dict):
        out["meta"] = json.dumps(out["meta"], separators=(",", ":"))
    return out


def _diary_group_key(name: str) -> str:
    """Match account names without translating them or discarding accents."""
    return "".join(unicodedata.normalize("NFC", name).casefold().split())


def _meal_name_for_hour(hour: int) -> str:
    """Pick a meal name; its group number comes from the account's prefs."""
    if 4 <= hour < 10:
        return "breakfast"
    elif 10 <= hour < 14:
        return "lunch"
    elif 14 <= hour < 21:
        return "dinner"
    else:
        return "snacks"
