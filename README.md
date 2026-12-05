# kitchen-inventory

An MCP server that tracks the food in a shared household: fridge, freezer,
pantry, or any other place you name. Claude uses it as a connector, so you can
say *"we used half the milk"* or *"what expires this week?"* and it updates or
reads the real inventory. Members on the paid "recipes" plan also get their own
recipe box: saved recipes, a "this week" list, and the dishes they've cooked.

- **Live:** `https://sous-chef-3zoz.onrender.com/mcp` (Render service `sous-chef`)
- **Database:** Neon project `my-fridge-inventory`, database `neondb`, branch `production`
- **Sign-in required:** every request needs a signed-in member (see [Sign-in](#sign-in) and [Members and plans](#members-and-plans))

Started from the CIS 7000 (Penn, Fall 2026) MCP starter template.

## Tools

20 tools: 8 inventory tools for every member, and 12 recipe tools for members
on the "recipes" plan. Tools never take a user argument: the server knows who's
calling from the sign-in token.

### Inventory (every member)

All members share one inventory.

| Tool | What it does |
|---|---|
| `list_inventory` | List items, in one location or all |
| `add_item` | Add an item; numeric quantities are summed with what's there |
| `use_item` | Subtract an amount used, in the item's stored unit; removes it when none is left |
| `update_item` | Change one field: quantity, expiry, location, name, details, made_date or low_threshold |
| `remove_item` | Remove an item |
| `remove_location` | Remove an empty location |
| `check_low_stock` | List items at or below their `low_threshold` |
| `get_expiring` | Items expiring within N days, expired ones included by default |

Behavior worth knowing:

- Items have a short generic name plus a free-form `details` field.
  Names match regardless of singular or plural, and against details.
  When nothing matches, the tool lists up to 5 similar names.
- Locations are free-form and persist until removed.
- A leftover added with a `made_date` and no `expiry` gets
  `expiry = made_date + 4 days`.
- Dates are `YYYY-MM-DD`; "today" is America/New_York.

### Recipe box ("recipes" plan)

Ported from the food-journal server (task 16), same names and parameters
where possible, so skills keep working when pointed here.

| Tool | What it does |
|---|---|
| `save_recipe` | Save a recipe (link, title, dish, ingredients, optional full text and nutrition) |
| `update_saved_recipe` | Change one field: status, queued ("this week"), ingredients, url, dish fields... |
| `get_saved_recipe` | One recipe with its full text; works for any member's recipe and says whose |
| `list_saved_recipes` | Saved recipes by status, cuisine, family, technique, ingredient; `queued=true` is "this week" |
| `log_home_cook` | Record cooking a dish; can link the saved recipe it came from |
| `update_home_cook` | Change one field on a home cook |
| `delete_home_cook` | Delete a home cook |
| `get_dish_history` | Every home cook and saved recipe of one dish |
| `get_recent` | Home cooks and saved recipes from the last N days, with ids |
| `search_experiences` | Search notes, changes, ingredients, titles and dish names |
| `get_explored` | Home cooking grouped by cuisine, technique, ingredient or dish family |
| `get_family_collections` | Dish families cooked many ways, plus saved recipes planned for them |

Behavior worth knowing:

- **Per person.** Each recipe and home cook belongs to the member who saved or
  logged it. Writes only ever touch your own rows: someone else's id answers
  "not found", the same as a wrong id. You can only link your own recipes.
- **Reading a roommate's.** `list_saved_recipes`, `get_recent`,
  `search_experiences` and `get_dish_history` take an optional `person`: a
  member's name or email as they signed up with Neon Auth, any case. An
  unknown name answers with the members' names. `get_saved_recipe` works on any
  member's recipe id. `get_explored` and `get_family_collections` are yours only.
- **No dish catalog.** Each recipe and home cook carries its own `dish`,
  `name_zh`, `cuisine` and `dish_family`. A dish matches by `dish` or
  `name_zh`, any case. Logging or saving a name you've used before reuses its
  spelling and fills in blank name_zh, cuisine and family from your latest
  entry of it. A name you haven't used before, or a `get_dish_history` miss,
  lists up to 5 of your similar dish names.
- **Cooking a saved recipe** (`saved_recipe_id`, or a `source` that is its
  link) marks it cooked unless it's `cook_again`, and takes it off "this week".
- **Free members don't see these tools at all** (they aren't in their tool
  list), and calling one by name returns a short "paid plan" message without
  reading or writing anything.

## Files

| Path | What |
|---|---|
| `server.py` | The MCP server: tools, Postgres storage, `/stats` |
| `kitchen_auth.py` | Token verification and the members allowlist |
| `kitchen_members.py` | The members table, plans, and person lookup |
| `kitchen_recipes.py` | The recipe box: tables and the 12 recipe tools |
| `static/neon-auth-client.js` | Neon's browser auth client for `/login` and `/consent`, built from `auth-client/` |
| `tests/` | pytest suite |
| `scripts/backfill_leftover_expiry.py` | One-off backfill of leftover expiry dates |
| `scripts/members.py` | List, add, remove members and set their plan |
| `scripts/import_from_kayfoodlab.py` | One-time copy of recipes and home cooks from food-journal |
| `docs/adr/` | Decisions and their reasons |
| `docs/agent-tasks/` | The prompt for each task, in order |
| `render.yaml` | Blueprint for a first-time Render deploy (the live service doesn't use it, see [Deploy](#deploy)) |

## Run locally

Needs [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
uv run server.py     # serves http://localhost:8000/mcp
```

The server refuses to start unless `DATABASE_URL` and the three auth variables
are set (see [Sign-in](#sign-in)). For local sign-in, point them at a Neon
branch with Neon Auth and the OAuth server set up for your local or tunnel URL.

## Tests

```bash
DATABASE_URL='<Neon test branch connection string>' uv run --with pytest python -m pytest -q
```

Use the Neon `test` branch, never `production`: tests write to the database.
The auth variables are faked in `tests/conftest.py`. A full run takes several
minutes because of the many small database calls.

## Deploy

The live service, `sous-chef`, is a Render **Web Service created by hand**,
not from the Blueprint. So Render ignores `render.yaml`; its settings live in
the Render dashboard:

| Setting | Value |
|---|---|
| Branch | `main` |
| Runtime | Python 3, free instance |
| Build command | `pip install "mcp[cli]>=1.17,<2" "psycopg[binary]>=3.1,<4" "pyjwt[crypto]>=2.8,<3"` |
| Start command | `python server.py` |
| Env vars | the four in [Sign-in](#sign-in) |

**To ship a code change:** merge it to `main` and push. Render redeploys on
push (Auto-Deploy), or use **Manual Deploy → Deploy latest commit**.

**If you add a Python dependency:** add it to `pyproject.toml` *and* to the
build command in Render → `sous-chef` → Settings, before or with the push.
Keep `render.yaml`'s build command matching too.

**If the URL ever changes:** sign-in is tied to it. Update `AUTH_RESOURCE`,
Neon's login page, consent page, MCP resource and trusted domain, then every
user removes the connector and signs in again.

Free tier: the instance sleeps when idle, so the first call after a nap takes ~30s.

## Sign-in

Every MCP request needs a signed-in, allowed user (ADR-0002 in
personal-ai-system). Sign-in is OAuth, with Neon Auth as the issuer and a
6-digit code sent by email. Neon sends it from its shared address,
`auth@mail.myneon.app`, so check spam.

How it works:

1. Claude calls `/mcp` without a token and gets `401` pointing to
   `/.well-known/oauth-protected-resource/mcp`, which names the Neon issuer.
2. Claude identifies itself to the issuer with a Client ID Metadata Document
   (no setup) and sends you to this server's `/login` page.
3. You enter your email, then the code, then approve Claude on `/consent`.
   The pages use Neon's browser client, served from
   `static/neon-auth-client.js` (rebuild: `auth-client/README.md`).
4. Claude calls `/mcp` with the access token. The server checks its signature
   (issuer's JWKS), issuer, audience and expiry (`kitchen_auth.py`), then
   checks that its user id has a row in the `members` table. If it doesn't,
   `403`. If the table can't be read, `503`: the request is refused, never let
   through.

Members share the inventory. Tools take no user argument: recipe tools act as
the token's user. `GET /stats` stays public.

Env vars (Render → the service → Environment). The server **refuses to
start** if any is missing or empty:

| Variable | Value |
|---|---|
| `DATABASE_URL` | Neon connection string |
| `AUTH_ISSUER` | the Neon branch's Auth URL, exactly, e.g. `https://ep-….neonauth.….neon.tech/neondb/auth` |
| `AUTH_RESOURCE` | this server's MCP URL: `https://<service>.onrender.com/mcp` |
| `AUTH_JWKS_URL` | `<AUTH_ISSUER>/.well-known/jwks.json` |

`ALLOWED_USER_IDS` is gone: the members table replaces it. If it's still set
when the server starts and `members` is empty, its ids are added once as free
members (the log says how many); otherwise it's ignored.

Neon settings, on the same branch: Neon Auth with email OTP sign-in, the
OAuth server enabled with login page `<Render URL>/login`, consent page
`<Render URL>/consent`, MCP resource `<Render URL>/mcp`, CIMD on, DCR off,
and the Render URL as a trusted domain.

### Add a user

1. They add the connector (`<Render URL>/mcp`) in Claude and sign in with
   their email. Claude reports the server as not allowed (`403`). That's
   expected: they now exist in Neon Auth.
2. Add them by email (see [Members and plans](#members-and-plans)):
   `uv run scripts/members.py add --user them@example.com --source-url "$DATABASE_URL"`
3. They reconnect in Claude. No restart needed.

Once everyone has signed up, close sign-ups in Neon:
`neon neon-auth config email-password update --disable-sign-up` (Neon CLI,
on the server's branch). New emails then get no code, while existing users
still sign in.

Running locally needs the same three auth variables, pointed at a Neon branch
with Neon Auth and the OAuth server set up for your local or tunnel URL.

## Members and plans

The `members` table in `neondb` says who may sign in and what they get:

| Column | |
|---|---|
| `user_id` | Neon Auth user id (the token's `sub`) |
| `plan` | `free` (the 8 inventory tools) or `recipes` (those plus the 12 recipe tools) |
| `paid_until` | last day of the recipes plan, or empty for no end date |
| `added_at`, `updated_at` | timestamps |

A member is on recipes when `plan = 'recipes'` and `paid_until` is empty or
today or later (America/New_York). After that they're treated as free; their
recipes and home cooks stay, and come back if the plan is renewed. The plan
decides the tool list (`tools/list`), so after changing someone's plan they
reconnect the connector in Claude to see the new list. Every recipe tool also
checks the plan when called.

Changes take effect within **30 seconds**, without a restart: the server
caches each user's row for 30 seconds.

`scripts/members.py` manages the table. `--source-url` is the `neondb`
connection string (the server's `DATABASE_URL`). `--user` takes a user id or
the email they signed in with. Every command prints the member's row before
and after; `--dry-run` writes nothing.

```bash
uv run scripts/members.py list     --source-url "$DATABASE_URL"
uv run scripts/members.py add      --source-url "$DATABASE_URL" --user them@example.com [--plan recipes] [--until 2027-06-30]
uv run scripts/members.py set-plan --source-url "$DATABASE_URL" --user them@example.com --plan recipes [--until 2027-06-30]
uv run scripts/members.py set-plan --source-url "$DATABASE_URL" --user them@example.com --plan free
uv run scripts/members.py remove   --source-url "$DATABASE_URL" --user them@example.com
```

`add` defaults to free with no end date. `set-plan` without `--until` clears
the end date. `remove` deletes only the members row: the person is locked out
within 30 seconds, and their recipes and home cooks stay.

## Importing from food-journal

`scripts/import_from_kayfoodlab.py` copies every saved recipe and home cook
from food-journal's database (`kayfoodlab`) into `neondb`, owned by one
member. Each row gets its dish's name, `name_zh`, cuisine and family (aliases
and dish notes aren't copied), and links between recipes and home cooks are
remapped to the new ids. `kayfoodlab` is read in a read-only transaction.

```bash
DATABASE_URL='<neondb connection string>' uv run scripts/import_from_kayfoodlab.py \
    --owner <user id> --source-url '<kayfoodlab connection string>' --dry-run
```

Drop `--dry-run` to write. It prints source counts and the target's counts
before and after. Running it again adds nothing: a row is skipped when the
owner already has one with the same key (recipes: `logged_at`, `saved_at`,
`url_key`, `title`; home cooks: `logged_at`, `cooked_at`, `dish`).

## Stats endpoint

`GET /stats` returns aggregate counts for a public stats page: counts only,
never names, notes, places, or any row content. No sign-in needed, GET only, no CORS
(it's called server to server). Errors return 500 with a short message,
never partial data.

```json
{
  "server": "kitchen-inventory",
  "as_of": "2026-10-05",
  "tools": 20,
  "totals": {"items_tracked": 95, "locations": 4, "expired_now": 3},
  "monthly": []
}
```

- `as_of` — today in America/New_York, the server's timezone.
- `tools` — number of MCP tools registered, read from the server's registry
  (all 20, whatever any one member's plan shows them).
- `totals.items_tracked` — rows currently in the inventory, all locations, expired included.
- `totals.locations` — every known storage location, empty ones included.
- `totals.expired_now` — items whose expiry is a YYYY-MM-DD date before
  `as_of`; items with no expiry don't count.
- `monthly` — always `[]`. Items have no created timestamp, so this server
  keeps no history; inventory history comes from daily snapshots taken by the
  showcase repo, not from this server.

## License

MPL-2.0 with a Template Output Grant — the template stays open with attribution; what YOU build from it may be Apache-2.0 (open, attributed) or fully closed. See LICENSE + TEMPLATE-GRANT.md.
