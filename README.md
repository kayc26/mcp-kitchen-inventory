# kitchen-inventory

An MCP server that tracks the food in a shared household: fridge, freezer,
pantry, or any other place you name. Claude uses it as a connector, so you can
say *"we used half the milk"* or *"what expires this week?"* and it updates or
reads the real inventory.

- **Live:** `https://sous-chef-3zoz.onrender.com/mcp` (Render service `sous-chef`)
- **Database:** Neon project `my-fridge-inventory`, database `neondb`, branch `production`
- **Sign-in required:** every request needs an allowed, signed-in user (see [Sign-in](#sign-in))

Started from the CIS 7000 (Penn, Fall 2026) MCP starter template.

## Tools

All allowed users share one inventory. Tools take no user argument.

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

## Files

| Path | What |
|---|---|
| `server.py` | The MCP server: tools, Postgres storage, `/stats` |
| `kitchen_auth.py` | Token verification and the user allowlist |
| `static/neon-auth-client.js` | Neon's browser auth client for `/login` and `/consent`, built from `auth-client/` |
| `tests/` | pytest suite |
| `scripts/backfill_leftover_expiry.py` | One-off backfill of leftover expiry dates |
| `docs/adr/` | Decisions and their reasons |
| `docs/agent-tasks/` | The prompt for each task, in order |
| `render.yaml` | Blueprint for a first-time Render deploy (the live service doesn't use it, see [Deploy](#deploy)) |

## Run locally

Needs [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
uv run server.py     # serves http://localhost:8000/mcp
```

The server refuses to start unless `DATABASE_URL` and the four auth variables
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
| Env vars | the five in [Sign-in](#sign-in) |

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
   checks that its user id is in `ALLOWED_USER_IDS`. If it isn't, `403`.

Everyone allowed shares the same inventory. Tools take no user argument.
`GET /stats` stays public.

Env vars (Render → the service → Environment). The server **refuses to
start** if any is missing or empty:

| Variable | Value |
|---|---|
| `DATABASE_URL` | Neon connection string |
| `AUTH_ISSUER` | the Neon branch's Auth URL, exactly, e.g. `https://ep-….neonauth.….neon.tech/neondb/auth` |
| `AUTH_RESOURCE` | this server's MCP URL: `https://<service>.onrender.com/mcp` |
| `AUTH_JWKS_URL` | `<AUTH_ISSUER>/.well-known/jwks.json` |
| `ALLOWED_USER_IDS` | comma-separated Neon user ids, e.g. `id1,id2` |

Neon settings, on the same branch: Neon Auth with email OTP sign-in, the
OAuth server enabled with login page `<Render URL>/login`, consent page
`<Render URL>/consent`, MCP resource `<Render URL>/mcp`, CIMD on, DCR off,
and the Render URL as a trusted domain.

### Add a user

1. They add the connector (`<Render URL>/mcp`) in Claude and sign in with
   their email. Claude reports the server as not allowed (`403`). That's
   expected.
2. Find their user id: Render logs show `{"auth": "not_allowed", "sub": "<id>"}`,
   or look them up in Neon's SQL Editor on the same branch:
   `SELECT id, email FROM neon_auth."user"`.
3. Append the id to `ALLOWED_USER_IDS` in Render (comma-separated) and save.
   Render restarts the service.
4. They reconnect in Claude.

Once everyone has signed up, close sign-ups in Neon:
`neon neon-auth config email-password update --disable-sign-up` (Neon CLI,
on the server's branch). New emails then get no code, while existing users
still sign in.

Running locally needs the same four auth variables, pointed at a Neon branch
with Neon Auth and the OAuth server set up for your local or tunnel URL.

## Stats endpoint

`GET /stats` returns aggregate counts for a public stats page: counts only,
never names, notes, places, or any row content. No sign-in needed, GET only, no CORS
(it's called server to server). Errors return 500 with a short message,
never partial data.

```json
{
  "server": "kitchen-inventory",
  "as_of": "2026-10-05",
  "tools": 8,
  "totals": {"items_tracked": 95, "locations": 4, "expired_now": 3},
  "monthly": []
}
```

- `as_of` — today in America/New_York, the server's timezone.
- `tools` — number of MCP tools registered, read from the server's registry.
- `totals.items_tracked` — rows currently in the inventory, all locations, expired included.
- `totals.locations` — every known storage location, empty ones included.
- `totals.expired_now` — items whose expiry is a YYYY-MM-DD date before
  `as_of`; items with no expiry don't count.
- `monthly` — always `[]`. Items have no created timestamp, so this server
  keeps no history; inventory history comes from daily snapshots taken by the
  showcase repo, not from this server.

## License

MPL-2.0 with a Template Output Grant — the template stays open with attribution; what YOU build from it may be Apache-2.0 (open, attributed) or fully closed. See LICENSE + TEMPLATE-GRANT.md.
