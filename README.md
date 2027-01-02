# cronometer-api-mcp

<!-- mcp-name: io.github.rwestergren/cronometer-api-mcp -->

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![CI](https://github.com/rwestergren/cronometer-api-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/rwestergren/cronometer-api-mcp/actions/workflows/ci.yml)
[![Build Docker image](https://github.com/rwestergren/cronometer-api-mcp/actions/workflows/docker.yml/badge.svg)](https://github.com/rwestergren/cronometer-api-mcp/actions/workflows/docker.yml)
[![PyPI](https://img.shields.io/pypi/v/cronometer-api-mcp.svg)](https://pypi.org/project/cronometer-api-mcp/)

> **Hosted version for Claude.ai, ChatGPT, and Grok coming soon.** [**Join the waitlist →**](https://tally.so/r/A7WVge?ref=cronometer-api-mcp)

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) server for [Cronometer](https://cronometer.com/) nutrition tracking, built on the reverse-engineered mobile REST API.

Unlike [cronometer-mcp](https://github.com/cphoskins/cronometer-mcp), which takes a comprehensive GWT-RPC approach against Cronometer's web backend, this server talks to the same JSON REST API used by the Cronometer Android app -- with clean payloads and stable, versioned endpoints.

## Features

- **Food log** -- diary entries with food names, amounts, meal groups
- **Nutrition data** -- daily macro/micro totals and nutrition scores with per-nutrient confidence
- **Food search** -- search the Cronometer food database, get detailed nutrition info
- **Diary management** -- add/remove entries, copy days, mark days complete
- **My Foods** -- manage custom foods, native Custom Meals, and recipes
- **Skills over MCP** -- on-demand food logging guidance for compatible clients
- **Macro targets** -- read weekly schedule and saved templates
- **Fasting** -- view history and aggregate statistics
- **Biometrics** -- weight, body fat, heart rate, and other tracked metrics over a date range

## Quick Start

### 1. Install [uv](https://docs.astral.sh/uv/)

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. Set credentials

```bash
export CRONOMETER_USERNAME="your@email.com"
export CRONOMETER_PASSWORD="your-password"
```

#### Optional: two-factor authentication

If the account has two-factor authentication enabled, `/api/v2/login`
answers `TOTP_CODE_REQUIRED` unless the request carries the current 6-digit
code. Give the server the base32 key that Cronometer showed when 2FA was set
up (the same key you scanned into your authenticator app) and it derives the
code itself at every login (RFC 6238, SHA-1, 30 s period):

```bash
export CRONOMETER_TOTP_SECRET="ABCD EFGH IJKL MNOP QRST UVWX YZ23 4567"
```

Spaces and lowercase are fine. Leave it unset for accounts without 2FA.

#### Optional: override the account timezone

Diary entries are stamped in your Cronometer account's timezone, which the
server reports at login. If that zone is wrong (for example, an older build
had reset it) you can force a specific IANA zone without changing your account
settings:

```bash
export CRONOMETER_ACCOUNT_TZ="America/Los_Angeles"
```

When set, this takes precedence over both the value reported at login and any
cached session, so it also overrides a stale cached timezone.

#### Optional: limit the exposed tools

By default every tool is registered. To expose only some of them, for example
when the server is hosted for a client that should log food but never delete
recipes or custom foods, list the allowed tool names, comma-separated:

```bash
export CRONOMETER_MCP_TOOLS="search_foods,get_food_details,add_food_entry,get_food_log"
```

All other tools are removed at startup, so they appear neither in `tools/list`
nor as callable tools. An unknown name in the list stops the server with an
error that names it. A value with commas but no tool names also stops the
server. Leave the variable unset or blank for the full tool set.

### 3. Configure your MCP client

`uvx` downloads and runs the server on demand -- no separate install step.

#### OpenCode (`opencode.json`)

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "cronometer": {
      "type": "local",
      "command": ["uvx", "cronometer-api-mcp"],
      "environment": {
        "CRONOMETER_USERNAME": "{env:CRONOMETER_USERNAME}",
        "CRONOMETER_PASSWORD": "{env:CRONOMETER_PASSWORD}",
        "CRONOMETER_TOTP_SECRET": "{env:CRONOMETER_TOTP_SECRET}",
        "CRONOMETER_ACCOUNT_TZ": "{env:CRONOMETER_ACCOUNT_TZ}"
      },
      "enabled": true
    }
  }
}
```

#### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "cronometer": {
      "command": "uvx",
      "args": ["cronometer-api-mcp"],
      "env": {
        "CRONOMETER_USERNAME": "your@email.com",
        "CRONOMETER_PASSWORD": "your-password",
        "CRONOMETER_TOTP_SECRET": "your-base32-key",
        "CRONOMETER_ACCOUNT_TZ": "America/Los_Angeles"
      }
    }
  }
}
```

## Food logging skill

The server publishes [food-logging](src/cronometer_api_mcp/skills/food-logging/SKILL.md)
through the official [`io.modelcontextprotocol/skills` extension](https://modelcontextprotocol.io/extensions/skills/overview).
Clients discover the name and description first and read the instructions on
demand. With the configuration above, [OpenCode](https://opencode.ai/docs/skills/#mcp-skills)
exposes `cronometer:food-logging`. No separate skill installation is required.

The skill covers finding saved items, converting portions, deciding what to
save, and avoiding duplicate entries. It remains readable with a tool allowlist;
`CRONOMETER_MCP_TOOLS` still controls which tools are listed and callable.
Clients without Skills support can use the same tools directly.

## Available Tools

### Food Log & Nutrition

| Tool | Description |
|------|-------------|
| `get_food_log` | Diary entries for a date, each enriched with food name, source, serving measure/count, that food's per-entry nutrient contribution, and the diary group (meal slot) it sits in, plus an energy_summary (target/consumed/remaining kcal) and a nutrition_summary of consumed totals for every tracked nutrient. `detail="compact"` returns a small object per entry instead of the nutrient arrays, and `food_id` narrows the entries to one food |
| `get_daily_nutrition` | Consumed macro and micronutrient totals for every nutrient tracked in Cronometer |
| `get_nutrition_scores` | Category scores (Vitamins, Minerals, etc.) with per-nutrient consumed amounts and confidence levels |

### Food Search & Details

| Tool | Description |
|------|-------------|
| `search_foods` | Search the Cronometer food database by name |
| `get_food_details` | Full nutrition profile and serving sizes for a food |
| `get_my_foods` | List your custom foods, recipes, and saved meals from My Foods |
| `get_recent_foods` | List remembered foods and their servings in the app's Most Recent order |
| `get_frequent_foods` | Rank the same foods by Cronometer's frequency counter |

### Diary Management

| Tool | Description |
|------|-------------|
| `get_diary_groups` | The account's diary groups (meal slots) and their names, for interpreting the group in each entry's `order` |
| `add_food_entry` | Log a food using either `grams` or `measure_unit_count`, optionally at a given time of day. For a 50 g weight-based Serving, `measure_unit_count=1` and `grams=50` log the same amount |
| `update_food_entry` | Change a logged entry's amount or measure, or move it to another diary group |
| `remove_food_entry` | Remove one or more diary entries: foods, exercises, notes or biometrics |
| `add_custom_food` | Create a custom food with specified nutrition and optional barcodes |
| `update_custom_food` | Edit a custom food in place: name, nutrition, serving size, or barcodes |
| `delete_custom_food` | Retire a custom food so it leaves search and the Custom Foods list (existing diary entries are kept) |
| `add_custom_meal` | Save a reusable combination of existing foods and return the IDs and amount for logging one meal |
| `update_custom_meal` | Rename a saved meal or replace its ingredients and return the current logging IDs |
| `delete_custom_meal` | Retire a saved meal by default, keeping diary entries. `permanent=true` also deletes its diary history |
| `delete_recipe` | Delete a recipe or saved meal: retired by default (diary entries are kept), or permanently, which also removes the diary entries that logged it |
| `add_recipe` | Create a recipe from existing foods referenced by ID and gram weight, optionally with the batch's cooked weight |
| `update_recipe` | Edit a recipe in place: name, ingredients and amounts, serving size, cooked weight, or notes; nutrition is recalculated |
| `import_recipe` | Create a recipe from a free-text ingredient list; Cronometer matches each line to a database food and converts the amount to grams |
| `copy_day` | Copy all entries from the previous day |
| `mark_day_complete` | Mark a diary day as complete or incomplete |
| `add_note` | Add a note to a diary day, optionally at a given time of day |
| `update_note` | Replace the text of a diary note |

### Targets & Tracking

| Tool | Description |
|------|-------------|
| `search_activities` | Find activities to log as exercise, by name |
| `add_exercise` | Log an exercise with its duration and calories burned |
| `get_macro_targets` | Fixed-gram macro targets, weight goal, macro split (percent of energy), weekly macro schedule and saved target templates |
| `set_macro_targets` | Set protein / fat / net-carb targets in grams, the weekly weight goal (which moves the calorie target) and the sodium range; writes both the profile prefs and the per-nutrient target rows |
| `set_macro_split` | Set the protein / carbs / fat split in percent of energy |
| `get_fasting_history` | Fasting history within a date range |
| `get_fasting_stats` | Aggregate fasting statistics |
| `list_biometrics` | List trackable biometric metrics and their units |
| `get_biometrics` | Biometric time series (e.g. weight, body fat) within a date range |
| `add_biometric` | Record a biometric reading such as a weight or body fat |

All date parameters use `YYYY-MM-DD` format and default to today when omitted.

### Custom Meals

`add_custom_meal` saves foods you eat together without logging them.
Cronometer calculates nutrition from the ingredients.

Find food IDs with `get_my_foods` or `search_foods` and measures with
`get_food_details`. Replace the sample IDs below with yours:

```json
{
  "name": "Breakfast",
  "ingredients": [
    {"food_id": 101, "grams": 150},
    {"food_id": 202, "grams": 30, "measure_id": 303}
  ]
}
```

For named units (including mL), use
`grams = units × measure.grams / measure.quantity`. If the server can't verify
the save, check `get_my_foods` before retrying.

- **Log:** Pass the returned `food_id`, `measure_id`, `translation_id`, and `grams`
  to `add_food_entry`. One whole meal uses `grams=1`. For an existing meal,
  use `reference_serving` from `get_food_details`.
- **Edit:** Supplying `ingredients` to `update_custom_meal` replaces the entire
  list. Use the returned IDs because Cronometer may retire the old version.
- **Delete:** `delete_custom_meal` preserves diary entries by default.
  `permanent=true` deletes them too.

### Diary groups

`add_food_entry`, `add_note`, and `add_exercise` accept `diary_group="auto"`
or an enabled group name from `get_diary_groups`. Names match ignoring case
and whitespace, in any language. Group 0 and Uncategorized are writable;
duplicate enabled names must be made distinct in Cronometer.

`"auto"` requires unique enabled groups named Breakfast, Lunch, Dinner, and
Snacks, in any positions. It picks by the entry's time in the account timezone
(`time=` for food and notes, or now). If any of those names is missing,
disabled, or ambiguous, choose an explicit group name. Missing profile prefs
use compatibility defaults; explicit names and visibility flags take precedence.

Python client callers: omit `diary_group` or pass `None` for automatic selection.
An integer, including `0`, always selects that actual group number.

### Relative dates and recent days

`get_food_log`, `get_daily_nutrition`, and `get_nutrition_scores` also accept
`"today"`, `"yesterday"`, and `"N days ago"` as their `date`. These are resolved
at call time using your Cronometer account timezone, so Claude can pass relative
inputs without relying on dates from earlier in a long conversation.

`get_food_log` and `get_daily_nutrition` accept `days` (1–31, default 1), counting
back from the inclusive end `date`:

```python
get_food_log(date="yesterday")
get_nutrition_scores(date="3 days ago")
get_daily_nutrition(days=3)  # Last 3 days, including today
get_daily_nutrition(date="yesterday", days=3)  # Previous 3 complete calendar days
get_food_log(days=7)  # Recent meals, including today
```

For “my calories the last few days,” use `get_daily_nutrition(days=3)`.
Single-day responses retain their existing shape. Multi-day responses contain
`start_date`, `end_date`, and a `days` list of daily results, oldest first.
Returned dates are always concrete `YYYY-MM-DD` values.

## Transport

stdio only. For remote/hosted use, the stdio server is wrapped by
[supergateway](https://github.com/supercorp-ai/supergateway) (see `Dockerfile`),
which owns the HTTP listener and exposes MCP streamable-HTTP at `/mcp`. The
server has **no built-in authentication** — any remote deployment must sit
behind an authenticating gateway or reverse proxy.

## Development

For local development, copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
# edit .env
uv run cronometer-api-mcp
```

The CLI auto-loads `.env` on startup (dev convenience only). Real environment variables always win over `.env`, so production deployments and MCP client `env` blocks are unaffected.

### Releases

Open **Actions → Release → Run workflow**, select **main**, and choose **patch**
(default), **minor**, or **major**. CI must have passed for the selected commit;
if it is still running, wait for it to finish before starting the release.

The workflow increments the highest stable `vX.Y.Z` tag, tags the selected commit,
and creates a GitHub Release with generated notes. Prerelease tags are ignored.
For example, `v0.2.7` becomes `v0.2.8` for a patch or `v0.3.0` for a minor release.
Release runs are serialized, and an already-released commit cannot be released again.

The release workflow then dispatches **Publish to PyPI** (including the MCP Registry)
and **Build Docker image** at the new tag. Check their separate runs for publishing
completion; a successful Release run only confirms they were dispatched. Version
fields in `pyproject.toml` and `server.json` are set from the tag during publishing.

This uses the built-in `GITHUB_TOKEN` and existing OIDC publishing configuration;
no PAT or GitHub App is needed. Explicit dispatch is necessary because releases
created with `GITHUB_TOKEN` do not trigger `release: published` workflows.

If dispatch or publishing fails, rerun the failed jobs in that workflow run rather
than starting a new release. Existing PyPI uploads are skipped on retry so an MCP
Registry failure can be retried. Manually published GitHub Releases also continue
to trigger publishing.

## How It Works

This server communicates with `mobile.cronometer.com` -- the same REST API used by the Cronometer Android/Flutter app. The API was reverse-engineered through:

1. Static analysis of `libapp.so` (Dart AOT snapshot) from the APK to discover endpoint names
2. Traffic interception via Frida + mitmproxy to capture exact request/response formats
3. Trial-and-error against the live API to confirm payload shapes

The API uses two protocols:

- **v2 (`POST /api/v2/*`)** -- JSON-body auth, used for most operations (food search, diary read/write, nutrition, fasting, macros, biometrics)
- **v3 (`DELETE /api/v3/user/{id}/*`)** -- Header-based auth (`x-crono-session`), used for diary entry deletion

Recipe import is the one asynchronous operation: `import_recipe` returns a job id, and `poll_async_result` is polled until the server reports 100% progress and attaches the parsed ingredients.

## Python API

You can use the client directly:

```python
from cronometer_api_mcp.client import CronometerClient
from datetime import date

client = CronometerClient()

# Search for foods
results = client.search_food("chicken breast")

# Get food details
food = client.get_food(results[0]["id"])

# Log a serving
client.add_serving(
    food_id=food["id"],
    measure_id=food["defaultMeasureId"],
    grams=200,
)

# Get today's diary
diary = client.get_diary()

# Save a meal using (food_id, grams[, measure_id]) tuples (example IDs)
meal = client.add_custom_meal("Breakfast", [(101, 150), (202, 30, 303)])
meal = client.update_custom_meal(meal["food_id"], name="Weekday breakfast")

# Log one meal, then retire it while keeping the diary entry
client.add_serving(
    food_id=meal["food_id"],
    measure_id=meal["measure_id"],
    translation_id=meal["translation_id"],
    grams=meal["grams"],
)
client.delete_custom_meal(meal["food_id"])

# Import a recipe from a free-text ingredient list
recipe = client.import_recipe("one hot dog\nketchup\nbun")
print(recipe["food_id"], recipe["ingredients"])

# Parse without saving, to review the matches first
preview = client.import_recipe("2 tbsp olive oil\n200g chicken", save=False)

# Get nutrition scores
scores = client.get_nutrition_scores()
```

## License

MIT
