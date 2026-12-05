"""The recipe box (task 16): saved recipes, the "this week" list, and home
cooks, each owned by one person.

Ported from food-journal (database kayfoodlab) with the same tool names,
parameters and return shapes where possible, minus the dish catalog: each
recipe and home cook carries its own dish, name_zh, cuisine and dish_family.
A dish matches by dish or name_zh, ignoring case.

Who's calling comes from the verified access token (kitchen_auth.current_user_id),
never from an argument. Writes act on the caller's rows only; someone else's
id answers "not found", the same as a wrong id. Reads default to the caller's
rows; list_saved_recipes, get_recent, search_experiences and get_dish_history
take an optional person (a member's Neon Auth name or email) to read a
roommate's. get_saved_recipe reads any member's recipe and says whose it is.

These tools are the paid "recipes" plan (kitchen_members.py). Every tool
checks the plan when called; server.py also hides them from free members'
tool lists. No side effects on import.
"""
import difflib
import functools
import math
import os
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import psycopg

import kitchen_members
from kitchen_auth import current_user_id

LOCAL_TZ = ZoneInfo("America/New_York")

RECIPE_STATUSES = ("saved", "cook_again", "cooked", "dropped")

# The text each table is full-text searched over. Must match the index
# expressions in init_schema exactly so the indexes get used.
HOME_COOK_TEXT = (
    "coalesce(note, '') || ' ' || coalesce(changes, '') || ' ' || "
    "coalesce(source, '') || ' ' || coalesce(photo_description, '')"
)
RECIPE_TEXT = (
    "coalesce(title, '') || ' ' || coalesce(why, '') || ' ' || coalesce(note, '') || ' ' || "
    "coalesce(recipe, '')"
)

PAID_PLAN_MESSAGE = (
    "The recipe box (saved recipes, the \"this week\" list, and home cooks) is part of "
    "the paid \"recipes\" plan, and this account is on the free plan. Nothing was read "
    "or saved. The inventory tools work as usual."
)


def get_conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


def init_schema(conn) -> None:
    """Idempotent: creates the tables and indexes if they're missing."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS home_cooks (
            id SERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            dish TEXT NOT NULL,
            name_zh TEXT,
            cuisine TEXT,
            dish_family TEXT,
            cooked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            logged_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            rating INTEGER CHECK (rating BETWEEN 1 AND 5),
            source TEXT,
            changes TEXT,
            note TEXT,
            techniques TEXT[] NOT NULL DEFAULT '{}',
            ingredients TEXT[] NOT NULL DEFAULT '{}',
            photo_description TEXT,
            photo_date DATE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS saved_recipes (
            id SERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            dish TEXT NOT NULL,
            name_zh TEXT,
            cuisine TEXT,
            dish_family TEXT,
            url TEXT,
            url_key TEXT,
            title TEXT,
            source TEXT,
            saved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            logged_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            why TEXT,
            ingredients TEXT[] NOT NULL DEFAULT '{}',
            techniques TEXT[] NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'saved'
                CHECK (status IN ('saved', 'cook_again', 'cooked', 'dropped')),
            cooked_home_cook_id INTEGER REFERENCES home_cooks(id) ON DELETE SET NULL,
            note TEXT,
            recipe TEXT,
            queued_at DATE,
            servings INTEGER,
            calories INTEGER,
            protein_g NUMERIC(6,1),
            carbs_g NUMERIC(6,1),
            fat_g NUMERIC(6,1),
            fiber_g NUMERIC(6,1),
            total_minutes INTEGER,
            UNIQUE (user_id, url_key)
        )
    """)
    conn.execute(
        "ALTER TABLE home_cooks ADD COLUMN IF NOT EXISTS saved_recipe_id INTEGER "
        "REFERENCES saved_recipes(id) ON DELETE SET NULL"
    )
    for statement in (
        "CREATE INDEX IF NOT EXISTS home_cooks_user ON home_cooks (user_id, cooked_at)",
        "CREATE INDEX IF NOT EXISTS saved_recipes_user ON saved_recipes (user_id, saved_at)",
        "CREATE INDEX IF NOT EXISTS home_cooks_ingredients ON home_cooks USING gin (ingredients)",
        "CREATE INDEX IF NOT EXISTS saved_recipes_ingredients ON saved_recipes USING gin (ingredients)",
        "CREATE INDEX IF NOT EXISTS home_cooks_fts ON home_cooks "
        f"USING gin (to_tsvector('simple', {HOME_COOK_TEXT}))",
        "CREATE INDEX IF NOT EXISTS saved_recipes_text ON saved_recipes "
        f"USING gin (to_tsvector('simple', {RECIPE_TEXT}))",
    ):
        conn.execute(statement)


# ---------------------------------------------------------------------------
# The paid plan.

TOOLS: list = []


def recipe_tool(fn):
    """Marks fn as a recipe-box tool: refused (nothing read or written)
    unless the caller is on the recipes plan. server.py registers TOOLS."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if kitchen_members.plan_of(current_user_id()) != "recipes":
            return PAID_PLAN_MESSAGE
        return fn(*args, **kwargs)
    TOOLS.append(wrapper)
    return wrapper


def tool_names() -> set[str]:
    return {fn.__name__ for fn in TOOLS}


# ---------------------------------------------------------------------------
# Parsing. Every tool param is a loose string; these turn them into values,
# returning (value, None) or (None, error message).

def _clean(s: str | None) -> str | None:
    s = (s or "").strip()
    return s or None

def _parse_rating(s: str) -> tuple[int | None, str | None]:
    s = (s or "").strip()
    if not s:
        return None, None
    match = re.fullmatch(r"([1-5])(\s*/\s*5)?", s)
    if not match:
        return None, f"rating must be a whole number from 1 to 5 (got \"{s}\")."
    return int(match.group(1)), None

def _parse_bool(s: str, field: str) -> tuple[bool | None, str | None]:
    s = (s or "").strip().lower()
    if not s:
        return None, None
    if s in ("yes", "y", "true", "1", "是", "会"):
        return True, None
    if s in ("no", "n", "false", "0", "否", "不", "不会"):
        return False, None
    return None, f"{field} must be yes or no (got \"{s}\")."

def _parse_when(s: str, field: str) -> tuple[datetime | None, str | None]:
    """A timestamp from "", "today", "yesterday", YYYY-MM-DD, or an ISO datetime.

    "" means now (returned as None so the column default applies). Values
    without a time zone are read as local (Philadelphia) time.
    """
    s = (s or "").strip()
    if not s or s.lower() in ("now", "today"):
        return None, None
    if s.lower() == "yesterday":
        return datetime.now(LOCAL_TZ) - timedelta(days=1), None
    try:
        parsed = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", s))
    except ValueError:
        return None, f"{field} must be YYYY-MM-DD, an ISO datetime, \"today\", or \"yesterday\" (got \"{s}\")."
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TZ)
    return parsed, None

def _parse_date(s: str, field: str) -> tuple[date | None, str | None]:
    s = (s or "").strip().lower()
    if not s:
        return None, None
    if s == "today":
        return datetime.now(LOCAL_TZ).date(), None
    if s == "yesterday":
        return datetime.now(LOCAL_TZ).date() - timedelta(days=1), None
    try:
        return date.fromisoformat(s[:10]), None
    except ValueError:
        return None, f"{field} must be YYYY-MM-DD (got \"{s}\")."

def _parse_amount(s: str, field: str, whole: bool) -> tuple[int | float | None, str | None]:
    """A non-negative number: whole, or rounded to one decimal. "" is None."""
    s = (s or "").strip()
    if not s:
        return None, None
    kind = "whole number" if whole else "number"
    try:
        value = float(s)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0 or (whole and not value.is_integer()):
        return None, f"{field} must be a non-negative {kind} (got \"{s}\")."
    return (int(value), None) if whole else (round(value, 1), None)

def _parse_list(s: str) -> list[str]:
    """Comma-separated (English or Chinese commas), trimmed, lowercased, deduped."""
    parts = (p.strip().lower() for p in re.split(r"[,，、;]", s or ""))
    return list(dict.fromkeys(p for p in parts if p))

def _parse_id(s: str, field: str = "id") -> tuple[int | None, str | None]:
    s = (s or "").strip().lstrip("#")
    if not s.isdigit():
        return None, f"{field} must be a number (got \"{s}\")."
    return int(s), None

def _parse_days(s: str) -> tuple[int | None, str | None]:
    s = (s or "").strip() or "7"
    if not s.isdigit() or int(s) < 1:
        return None, f"days must be a positive whole number (got \"{s}\")."
    return int(s), None

def _parse_domain(s: str) -> tuple[str | None, str | None]:
    s = (s or "").strip().lower()
    if not s or s in ("all", "both"):
        return None, None
    if s in ("home", "home_cook", "cook"):
        return "home", None
    if s in ("recipes", "recipe", "saved", "saved_recipes"):
        return "recipes", None
    return None, f"domain must be \"home\", \"recipes\", or empty for both (got \"{s}\")."

def _parse_count(s: str, default: str, field: str) -> tuple[int | None, str | None]:
    s = (s or "").strip() or default
    if not s.isdigit() or int(s) < 1:
        return None, f"{field} must be a positive whole number (got \"{s}\")."
    return int(s), None

def _is_cjk(s: str) -> bool:
    return bool(re.search(r"[㐀-鿿]", s))


# ---------------------------------------------------------------------------
# Formatting.

def _fmt_date(value: datetime | date | None) -> str:
    if value is None:
        return "?"
    if isinstance(value, datetime):
        return value.astimezone(LOCAL_TZ).date().isoformat()
    return value.isoformat()

def _fmt_fields(pairs: list[tuple[str, object]]) -> str:
    """ "label: value" pairs joined with "; ", skipping empty values."""
    shown = []
    for label, value in pairs:
        if value is None or value == "" or value == []:
            continue
        if isinstance(value, list):
            value = ", ".join(value)
        shown.append(f"{label}: {value}")
    return "; ".join(shown)

def _fmt_dish_name(dish: str, name_zh: str | None) -> str:
    if name_zh and name_zh != dish:
        return f"{dish} ({name_zh})"
    return dish

def _missing(pairs: list[tuple[str, object]]) -> str:
    missing = [label for label, value in pairs if value is None]
    return f" [missing: {', '.join(missing)}]" if missing else ""


# ---------------------------------------------------------------------------
# Dish names. No catalog: a dish is the name on each row. These keep one
# person's names consistent by suggesting the ones they already use.

DISH_MATCH = "(lower({t}dish) = lower(%(dish)s) OR lower({t}name_zh) = lower(%(dish)s))"

def _dish_names(conn, user_id: str) -> list[tuple[str, str | None]]:
    """(dish, name_zh) for every dish name the user has used, one per
    lowercased dish, most recently used spelling first."""
    rows = conn.execute(
        """
        SELECT dish, name_zh, at FROM (
            SELECT dish, name_zh, logged_at AS at FROM home_cooks WHERE user_id = %(u)s
            UNION ALL
            SELECT dish, name_zh, logged_at FROM saved_recipes WHERE user_id = %(u)s
        ) t ORDER BY at DESC
        """,
        {"u": user_id},
    ).fetchall()
    seen, names = set(), []
    for dish, zh, _ in rows:
        if dish.lower() not in seen:
            seen.add(dish.lower())
            names.append((dish, zh))
    return names

def _similar_dishes(conn, user_id: str, name: str, limit: int = 5) -> list[str]:
    """Up to limit of the user's dish names that look like name, closest
    first, the way the inventory lists similar items: one name's words
    contain the other's, the spelling is close, or (for Chinese) one
    contains the other. Exact matches are left out."""
    q = " ".join(name.split()).lower()
    words = set(q.split())
    scored = []
    for dish, zh in _dish_names(conn, user_id):
        best = 0.0
        for cand in filter(None, (dish, zh)):
            c = " ".join(cand.split()).lower()
            if c == q:
                best = -1
                break
            cw = set(c.split())
            score = difflib.SequenceMatcher(None, q, c).ratio()
            if words and cw and (words <= cw or cw <= words):
                score = max(score, 0.9)
            if not q.isascii() and (q in c or c in q):
                score = max(score, 0.8)
            best = max(best, score)
        if best >= 0.6:
            scored.append((best, _fmt_dish_name(dish, zh)))
    scored.sort(key=lambda s: -s[0])
    return [label for _, label in scored[:limit]]

def _latest_of_dish(conn, user_id: str, dish: str, name_zh: str | None):
    """(dish, name_zh, cuisine, dish_family) from the user's most recent row
    whose dish or name_zh matches dish or name_zh, or None."""
    for q in filter(None, (dish, name_zh)):
        row = conn.execute(
            f"""
            SELECT dish, name_zh, cuisine, dish_family, at FROM (
                SELECT dish, name_zh, cuisine, dish_family, logged_at AS at FROM home_cooks
                WHERE user_id = %(u)s AND {DISH_MATCH.format(t='')}
                UNION ALL
                SELECT dish, name_zh, cuisine, dish_family, logged_at FROM saved_recipes
                WHERE user_id = %(u)s AND {DISH_MATCH.format(t='')}
            ) t ORDER BY at DESC LIMIT 1
            """,
            {"u": user_id, "dish": q},
        ).fetchone()
        if row:
            return row[:4]
    return None

def _dish_fields(conn, user_id: str, dish: str, name_zh, cuisine, dish_family) -> tuple[dict, bool]:
    """The dish fields for a new row, and whether the name is new to the user.

    A name the user has used before (as dish or name_zh) takes that row's
    spelling, and fills in name_zh, cuisine and dish_family left blank, so
    their entries of one dish stay together. A new Chinese-only name is also
    its name_zh.
    """
    known = _latest_of_dish(conn, user_id, dish, name_zh)
    if known:
        return {"dish": known[0], "name_zh": name_zh or known[1],
                "cuisine": cuisine or known[2], "dish_family": dish_family or known[3]}, False
    if name_zh is None and _is_cjk(dish):
        name_zh = dish
    return {"dish": dish, "name_zh": name_zh, "cuisine": cuisine, "dish_family": dish_family}, True

def _new_name_notice(conn, user_id: str, dish: str, update_tool: str, entry_id: int) -> str:
    similar = _similar_dishes(conn, user_id, dish)
    if not similar:
        return ""
    return (
        f"\n🔎 '{dish}' is a dish name you haven't used before. Similar dish names already "
        f"used: {', '.join(similar)}. If it's the same dish, call {update_tool}(id=\"{entry_id}\", "
        "field=\"dish\", value=\"<that name>\") so the names match."
    )


# ---------------------------------------------------------------------------
# Whose rows.

def _reader(conn, person: str) -> tuple[str | None, str, str | None]:
    """(user_id, heading prefix, error) for a read: the caller, or the
    member named by person."""
    me = current_user_id()
    if not _clean(person):
        return me, "", None
    user_id, label = kitchen_members.find_person(conn, person)
    if user_id is None:
        return None, "", label
    if user_id == me:
        return me, "", None
    return user_id, f"{label}'s ", None


# ---------------------------------------------------------------------------
# Saved recipes.

def _url_key(url: str | None) -> str | None:
    """The identity of a recipe link, so share links with tracking params,
    http vs https, or a trailing slash match. NYT Cooking keys by recipe
    number, so a renamed slug still matches."""
    url = (url or "").strip()
    if not url:
        return None
    parts = urlsplit(url if "://" in url else "https://" + url)
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    if host.endswith("cooking.nytimes.com"):
        match = re.match(r"/recipes/(\d+)", path)
        if match:
            return f"nyt:{match.group(1)}"
    if host.endswith("xiaohongshu.com"):
        match = re.search(r"/(?:explore|discovery/item|item)/([0-9a-f]{16,})", path)
        if match:
            return f"xhs:{match.group(1)}"
    return f"{host}{path}" if host else None

def _source_from_url(url: str | None) -> str | None:
    key = _url_key(url)
    if not key:
        return None
    if key.startswith("nyt:"):
        return "nyt"
    if key.startswith("xhs:"):
        return "xhs"
    host = key.split("/")[0]
    for short, pattern in (("youtube", "youtube.com|youtu.be"), ("xhs", "xiaohongshu.com|xhslink.com")):
        if re.search(pattern, host):
            return short
    return host

def _find_recipe_by_url(conn, user_id: str, url: str | None):
    key = _url_key(url)
    if not key:
        return None
    return conn.execute(
        "SELECT id FROM saved_recipes WHERE user_id = %s AND url_key = %s", (user_id, key)
    ).fetchone()

def _own_recipe(conn, user_id: str, recipe_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM saved_recipes WHERE id = %s AND user_id = %s", (recipe_id, user_id)
    ).fetchone() is not None

def _refresh_recipe(conn, recipe_id: int | None) -> None:
    """Keeps a recipe's cooked status and first home cook in step with the
    home cooks linked to it: linked means cooked (with the earliest cook)
    unless it's already cook_again, and a cooked recipe with no links left
    goes back to saved."""
    if recipe_id is None:
        return
    first = conn.execute(
        "SELECT id FROM home_cooks WHERE saved_recipe_id = %s ORDER BY cooked_at, id LIMIT 1",
        (recipe_id,),
    ).fetchone()
    if first:
        conn.execute(
            "UPDATE saved_recipes SET cooked_home_cook_id = %s, "
            "status = CASE WHEN status = 'cook_again' THEN status ELSE 'cooked' END WHERE id = %s",
            (first[0], recipe_id),
        )
    else:
        conn.execute(
            "UPDATE saved_recipes SET cooked_home_cook_id = NULL, "
            "status = CASE WHEN status = 'cooked' THEN 'saved' ELSE status END WHERE id = %s",
            (recipe_id,),
        )

def _link_recipe(conn, home_cook_id: int, recipe_id: int) -> str:
    conn.execute("UPDATE home_cooks SET saved_recipe_id = %s WHERE id = %s", (recipe_id, home_cook_id))
    _refresh_recipe(conn, recipe_id)
    (title, source, status) = conn.execute(
        "SELECT title, source, status FROM saved_recipes WHERE id = %s", (recipe_id,)
    ).fetchone()
    return (f"\nLinked to saved recipe #{recipe_id}" + (f" ({title}, {source})" if title else "")
            + ("; still cook_again." if status == "cook_again" else "; marked cooked."))

# Per-serving nutrition and total time, as the recipe's source states them:
# field -> whole number or not.
NUTRITION_FIELDS = {"servings": True, "calories": True, "protein_g": False, "carbs_g": False,
                    "fat_g": False, "fiber_g": False, "total_minutes": True}

def _fmt_nutrition(servings, calories, protein, carbs, fat, fiber, minutes) -> str:
    """One compact segment, "null" where the source gave nothing."""
    def n(value):
        if value is None:
            return "null"
        return f"{value:g}" if isinstance(value, float) else str(value)
    as_float = lambda v: None if v is None else float(v)
    protein, carbs, fat, fiber = map(as_float, (protein, carbs, fat, fiber))
    return (f"serves {n(servings)} · per serving: {n(calories)} kcal, {n(protein)} P, "
            f"{n(carbs)} C, {n(fat)} F, {n(fiber)} fiber · {n(minutes)} min")

def _fmt_recipe(conn, recipe_id: int) -> str:
    row = conn.execute(
        """
        SELECT dish, name_zh, title, source, status, saved_at, why,
            ingredients, techniques, url, note, cooked_home_cook_id, recipe,
            queued_at, servings, calories, protein_g, carbs_g, fat_g, fiber_g,
            total_minutes
        FROM saved_recipes WHERE id = %s
        """,
        (recipe_id,),
    ).fetchone()
    queued = row[13]
    days = (datetime.now(LOCAL_TZ).date() - queued).days if queued else None
    return f"{_fmt_dish_name(row[0], row[1])}; " + _fmt_fields([
        ("title", row[2]), ("source", row[3]), ("status", row[4]),
        ("saved", _fmt_date(row[5])), ("why", row[6]), ("ingredients", row[7]),
        ("techniques", row[8]), ("note", row[10]),
        ("first cook", row[11] and f"home cook #{row[11]}"),
        ("full recipe", row[12] and "stored (get_saved_recipe)"), ("url", row[9]),
    ]) + (f"; queued_at: {_fmt_date(queued) if queued else 'null'}"
          f"; days_queued: {days if queued else 'null'}"
          f"; {_fmt_nutrition(*row[14:21])}")

def _fmt_home_cook(conn, entry_id: int) -> str:
    """One-line summary of a home cook, for update and delete responses."""
    row = conn.execute(
        """
        SELECT dish, name_zh, cooked_at, rating, source, changes, note, techniques,
            photo_description, photo_date, ingredients, saved_recipe_id, cuisine, dish_family
        FROM home_cooks WHERE id = %s
        """,
        (entry_id,),
    ).fetchone()
    return f"{_fmt_dish_name(row[0], row[1])}, {_fmt_date(row[2])}; " + _fmt_fields([
        ("rating", row[3]), ("source", row[4]), ("changes", row[5]), ("note", row[6]),
        ("ingredients", row[10]), ("techniques", row[7]), ("photo", row[8]),
        ("photo_date", row[9] and _fmt_date(row[9])),
        ("saved recipe", row[11] and f"#{row[11]}"),
        ("cuisine", row[12]), ("family", row[13]),
    ])


# ---------------------------------------------------------------------------
# Tools: home cooks.

@recipe_tool
def log_home_cook(
    dish: str,
    cooked_at: str = "",
    rating: str = "",
    source: str = "",
    changes: str = "",
    note: str = "",
    cuisine: str = "",
    dish_family: str = "",
    techniques: str = "",
    ingredients: str = "",
    photo_description: str = "",
    photo_date: str = "",
    name_zh: str = "",
    saved_recipe_id: str = "",
) -> str:
    """Record one home cooking attempt by the user. Only dish is required.

    dish is the generic dish name. A name the user has used before (as a
    dish or name_zh, any case) is matched, and its name_zh, cuisine and
    dish_family fill in what's left blank. A name they haven't used before
    gets a list of their similar dish names: if one is the same dish, change
    dish to it with update_home_cook, so their entries of a dish stay together.
    Log each attempt once; to add thoughts later, call update_home_cook
    with the returned id instead of logging again.

    cooked_at: YYYY-MM-DD, ISO datetime, "today", or "yesterday" (default
    now). rating: 1 to 5. source: recipe link, book, "own", or free text.
    changes: what was different this attempt. techniques: comma-separated
    (e.g. "braise, air fry"). ingredients: comma-separated key ingredients
    (e.g. "pork belly, rock sugar"). photo_description: a short description
    of the photo so it can be found later. photo_date: YYYY-MM-DD. name_zh:
    the Chinese name. cuisine and dish_family describe the dish.

    saved_recipe_id: the user's own saved recipe they cooked from
    (list_saved_recipes finds it; ask if one fits). A source that is the
    link of one of their saved recipes links it too. Either way a saved or
    dropped recipe is marked cooked; a cook_again or cooked recipe keeps its
    status. A linked recipe also comes off the "this week" list (queued_at
    is cleared).
    """
    dish = (dish or "").strip()
    if not dish:
        return "dish can't be empty."
    when, error = _parse_when(cooked_at, "cooked_at")
    rating_value, error2 = _parse_rating(rating)
    photo_day, error3 = _parse_date(photo_date, "photo_date")
    recipe_pk, error4 = _parse_id(saved_recipe_id, "saved_recipe_id") if _clean(saved_recipe_id) else (None, None)
    if error := error or error2 or error3 or error4:
        return error
    me = current_user_id()
    with get_conn() as conn:
        if recipe_pk is not None and not _own_recipe(conn, me, recipe_pk):
            return f"There's no saved recipe #{recipe_pk}. Call list_saved_recipes to find the id."
        fields, new_name = _dish_fields(conn, me, dish, _clean(name_zh), _clean(cuisine),
                                        _clean(dish_family))
        (entry_id, cooked) = conn.execute(
            """
            INSERT INTO home_cooks (user_id, dish, name_zh, cuisine, dish_family, cooked_at,
                rating, source, changes, note, techniques, ingredients, photo_description,
                photo_date)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s, now()), %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, cooked_at
            """,
            (me, fields["dish"], fields["name_zh"], fields["cuisine"], fields["dish_family"],
             when, rating_value, _clean(source), _clean(changes), _clean(note),
             _parse_list(techniques), _parse_list(ingredients), _clean(photo_description),
             photo_day),
        ).fetchone()
        # Exact matches are left out, so the new row doesn't suggest itself.
        notice = _new_name_notice(conn, me, dish, "update_home_cook", entry_id) if new_name else ""
        (attempt,) = conn.execute(
            f"SELECT count(*) FROM home_cooks WHERE user_id = %(u)s AND {DISH_MATCH.format(t='')} "
            "AND (cooked_at, id) <= (%(c)s, %(i)s)",
            {"u": me, "dish": fields["dish"], "c": cooked, "i": entry_id},
        ).fetchone()
        effects = ""
        if recipe_pk is None:
            by_url = _find_recipe_by_url(conn, me, source)
            recipe_pk = by_url[0] if by_url else None
        if recipe_pk is not None:
            # Cooking it takes it off the "this week" list.
            conn.execute("UPDATE saved_recipes SET queued_at = NULL WHERE id = %s", (recipe_pk,))
            effects += _link_recipe(conn, entry_id, recipe_pk)
    msg = (
        f"Logged home cook #{entry_id}: {_fmt_dish_name(fields['dish'], fields['name_zh'])}, "
        f"attempt {attempt}, {_fmt_date(cooked)}"
        + (f", rating {rating_value}/5" if rating_value else "")
        + (f", changes: {changes.strip()}" if _clean(changes) else "")
        + "."
    )
    return msg + notice + effects

HOME_COOK_FIELDS = ("dish", "cooked_at", "rating", "source", "changes", "note", "techniques",
                    "ingredients", "photo_description", "photo_date", "saved_recipe_id",
                    "cuisine", "dish_family", "name_zh")

@recipe_tool
def update_home_cook(id: str, field: str, value: str) -> str:
    """Add or change one field on one of the user's home cook entries. Use
    this (not log_home_cook) to add thoughts later or fix a mistake.

    field is one of: dish, cooked_at, rating, source, changes, note,
    techniques, ingredients, saved_recipe_id (links the user's own saved
    recipe they cooked from; empty unlinks), photo_description, photo_date,
    cuisine, dish_family, name_zh. These change this entry only. An empty
    value clears the field. Setting dish renames this entry's dish, e.g.
    after the user says it's the same as a name they already use.
    """
    entry_id, error = _parse_id(id)
    if error:
        return error
    field = (field or "").strip().lower()
    if field not in HOME_COOK_FIELDS:
        return f"field must be one of: {', '.join(HOME_COOK_FIELDS)} (got \"{field}\")."
    me = current_user_id()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT saved_recipe_id FROM home_cooks WHERE id = %s AND user_id = %s", (entry_id, me)
        ).fetchone()
        if not row:
            return f"There's no home cook #{entry_id}. Call get_recent to find the id."
        extra = ""
        if field == "dish":
            if not _clean(value):
                return "dish can't be empty."
            new_name = _latest_of_dish(conn, me, value.strip(), None) is None
            conn.execute("UPDATE home_cooks SET dish = %s WHERE id = %s", (value.strip(), entry_id))
            if new_name:
                extra = _new_name_notice(conn, me, value.strip(), "update_home_cook", entry_id)
        elif field == "saved_recipe_id":
            old_recipe = row[0]
            if not _clean(value):
                conn.execute("UPDATE home_cooks SET saved_recipe_id = NULL WHERE id = %s", (entry_id,))
                _refresh_recipe(conn, old_recipe)
                extra = " Unlinked from the saved recipe."
            else:
                recipe_pk, error = _parse_id(value, "saved_recipe_id")
                if error:
                    return error
                if not _own_recipe(conn, me, recipe_pk):
                    return f"There's no saved recipe #{recipe_pk}. Call list_saved_recipes to find the id."
                extra = _link_recipe(conn, entry_id, recipe_pk)
                if old_recipe and old_recipe != recipe_pk:
                    _refresh_recipe(conn, old_recipe)
        else:
            if field == "rating":
                parsed, error = _parse_rating(value)
            elif field == "cooked_at":
                parsed, error = _parse_when(value, field)
                parsed = parsed or datetime.now(LOCAL_TZ)
            elif field == "photo_date":
                parsed, error = _parse_date(value, field)
            elif field in ("techniques", "ingredients"):
                parsed, error = _parse_list(value), None
            else:
                parsed, error = _clean(value), None
            if error:
                return error
            conn.execute(f"UPDATE home_cooks SET {field} = %s WHERE id = %s", (parsed, entry_id))
        summary = _fmt_home_cook(conn, entry_id)
    return f"Updated {field} on home cook #{entry_id}.{extra}\nNow: {summary}"

@recipe_tool
def delete_home_cook(id: str) -> str:
    """Permanently delete one of the user's home cook entries. Only call
    this when the user asks, after confirming which entry (show them the
    summary from get_recent first). To fix an entry, use update_home_cook
    instead.

    A saved recipe it was cooked from goes back to saved if no other home
    cook links to it.
    """
    entry_id, error = _parse_id(id)
    if error:
        return error
    me = current_user_id()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT saved_recipe_id FROM home_cooks WHERE id = %s AND user_id = %s", (entry_id, me)
        ).fetchone()
        if not row:
            return f"There's no home cook #{entry_id}. Call get_recent to find the id."
        summary = _fmt_home_cook(conn, entry_id)
        conn.execute("DELETE FROM home_cooks WHERE id = %s", (entry_id,))
        _refresh_recipe(conn, row[0])
    return f"Deleted home cook #{entry_id}: {summary}"


# ---------------------------------------------------------------------------
# Tools: saved recipes.

@recipe_tool
def save_recipe(
    dish: str,
    title: str = "",
    url: str = "",
    source: str = "",
    why: str = "",
    ingredients: str = "",
    techniques: str = "",
    cuisine: str = "",
    dish_family: str = "",
    name_zh: str = "",
    saved_at: str = "",
    note: str = "",
    recipe: str = "",
    servings: str = "",
    calories: str = "",
    protein_g: str = "",
    carbs_g: str = "",
    fat_g: str = "",
    fiber_g: str = "",
    total_minutes: str = "",
) -> str:
    """Save a recipe the user wants to cook (NYT Cooking, Serious Eats, XHS,
    YouTube, a blog, a book) to their own recipe box. By default it stores
    a pointer (title, link, dish, main ingredients). recipe is the optional
    full text: ingredients with amounts and the steps, copied faithfully
    (not rewritten). Fill it for posts that can vanish or hide the recipe in
    images (RedNote, videos, screenshots); leave it empty for stable sites
    like NYT Cooking unless the user asks.

    dish is required (the generic dish, e.g. "miso chicken", not the
    recipe's full title), plus title or url. A dish name the user has used
    before is matched like log_home_cook; a new one gets a list of their
    similar dish names to reuse. source: nyt, seriouseats.com, xhs,
    youtube, a book name... (filled from the url if empty). why: what made
    the user save it. ingredients and techniques: comma-separated;
    ingredients are optional (a paywalled link may only give the title;
    fill them in later with update_saved_recipe). name_zh, cuisine,
    dish_family describe the dish. saved_at: YYYY-MM-DD for imports
    (default now).

    servings, calories, protein_g, carbs_g, fat_g, fiber_g, total_minutes:
    optional numbers. Nutrition is per serving and total_minutes is total
    time, exactly as the recipe's source states them (e.g. the page's
    schema.org Recipe nutrition and totalTime). Fill only from the source;
    never estimate. Leave empty when the source doesn't give them.

    The same link saved twice by the same user (tracking params and
    http/https don't matter; NYT matches by recipe number) returns
    already_saved: true and fills in blanks instead of duplicating.
    """
    dish = (dish or "").strip()
    if not dish:
        return "dish can't be empty."
    if not _clean(title) and not _clean(url):
        return "Pass title or url (or both)."
    when, error = _parse_when(saved_at, "saved_at")
    if error:
        return error
    fields = {
        "title": _clean(title), "why": _clean(why), "note": _clean(note),
        "ingredients": _parse_list(ingredients), "techniques": _parse_list(techniques),
        "recipe": (recipe or "").strip() or None,
    }
    given = {"servings": servings, "calories": calories, "protein_g": protein_g,
             "carbs_g": carbs_g, "fat_g": fat_g, "fiber_g": fiber_g, "total_minutes": total_minutes}
    for field, whole in NUTRITION_FIELDS.items():
        fields[field], error = _parse_amount(given[field], field, whole)
        if error:
            return error
    me = current_user_id()
    with get_conn() as conn:
        existing = _find_recipe_by_url(conn, me, url)
        if existing:
            conn.execute(
                """
                UPDATE saved_recipes SET title = COALESCE(title, %(title)s),
                    why = COALESCE(why, %(why)s), note = COALESCE(note, %(note)s),
                    recipe = COALESCE(recipe, %(recipe)s),
                    servings = COALESCE(servings, %(servings)s),
                    calories = COALESCE(calories, %(calories)s),
                    protein_g = COALESCE(protein_g, %(protein_g)s),
                    carbs_g = COALESCE(carbs_g, %(carbs_g)s),
                    fat_g = COALESCE(fat_g, %(fat_g)s),
                    fiber_g = COALESCE(fiber_g, %(fiber_g)s),
                    total_minutes = COALESCE(total_minutes, %(total_minutes)s),
                    ingredients = CASE WHEN ingredients = '{}' THEN %(ingredients)s ELSE ingredients END,
                    techniques = CASE WHEN techniques = '{}' THEN %(techniques)s ELSE techniques END
                WHERE id = %(id)s
                """,
                {**fields, "id": existing[0]},
            )
            return (f"already_saved: true\nSaved recipe #{existing[0]} was already saved; blanks were "
                    f"filled in.\nNow: {_fmt_recipe(conn, existing[0])}")
        dish_fields, new_name = _dish_fields(conn, me, dish, _clean(name_zh), _clean(cuisine),
                                             _clean(dish_family))
        (recipe_id,) = conn.execute(
            """
            INSERT INTO saved_recipes (user_id, dish, name_zh, cuisine, dish_family, url, url_key,
                title, source, saved_at, why, ingredients, techniques, note, recipe, servings,
                calories, protein_g, carbs_g, fat_g, fiber_g, total_minutes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now()), %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (me, dish_fields["dish"], dish_fields["name_zh"], dish_fields["cuisine"],
             dish_fields["dish_family"], _clean(url), _url_key(url), fields["title"],
             _clean(source) or _source_from_url(url), when, fields["why"],
             fields["ingredients"], fields["techniques"], fields["note"], fields["recipe"],
             *(fields[f] for f in NUTRITION_FIELDS)),
        ).fetchone()
        notice = _new_name_notice(conn, me, dish, "update_saved_recipe", recipe_id) if new_name else ""
        (cooked,) = conn.execute(
            f"SELECT count(*) FROM home_cooks WHERE user_id = %(u)s AND {DISH_MATCH.format(t='')}",
            {"u": me, "dish": dish_fields["dish"]},
        ).fetchone()
        summary = _fmt_recipe(conn, recipe_id)
    msg = f"Saved recipe #{recipe_id}: {summary}"
    if cooked:
        msg += f"\nThe user has cooked this dish {cooked} times before."
    return msg + notice

RECIPE_FIELDS = ("dish", "title", "url", "source", "why", "ingredients", "techniques",
                 "status", "saved_at", "note", "recipe", "queued", *NUTRITION_FIELDS,
                 "cuisine", "dish_family", "name_zh")

@recipe_tool
def update_saved_recipe(id: str, field: str, value: str) -> str:
    """Add or change one field on one of the user's saved recipes, e.g.
    filling in ingredients after a paywall, or dropping a recipe they've
    lost interest in (field "status", value "dropped"; there's no delete).

    field is one of: dish, title, url, source, why, ingredients,
    techniques, status, saved_at, note, recipe (the full text:
    ingredients with amounts and steps), queued, servings, calories,
    protein_g, carbs_g, fat_g, fiber_g, total_minutes, cuisine,
    dish_family, name_zh. These change this recipe only. An empty value
    clears the field.

    Nutrition is per serving and total_minutes is total time, exactly as
    the recipe's source states them (e.g. the page's schema.org Recipe
    nutrition and totalTime). Fill only from the source; never estimate.
    Leave empty when the source doesn't give them.

    status is one of: saved (want to try), cook_again (cooked it, would
    make it again), cooked (tried it, wouldn't make it again), dropped
    (lost interest). Dropping also takes it off the "this week" list.

    queued puts the recipe on the user's "this week" list (recipes they
    mean to cook soon, no day assigned); empty takes it off.
    """
    recipe_id, error = _parse_id(id)
    if error:
        return error
    field = (field or "").strip().lower()
    if field not in RECIPE_FIELDS:
        return f"field must be one of: {', '.join(RECIPE_FIELDS)} (got \"{field}\")."
    me = current_user_id()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM saved_recipes WHERE id = %s AND user_id = %s", (recipe_id, me)
        ).fetchone()
        if not row:
            return f"There's no saved recipe #{recipe_id}. Call list_saved_recipes to find the id."
        if field == "queued" and _clean(value) and row[0] == "dropped":
            return f"Saved recipe #{recipe_id} is dropped; set its status first to queue it."
        extra = ""
        if field == "dish":
            if not _clean(value):
                return "dish can't be empty."
            new_name = _latest_of_dish(conn, me, value.strip(), None) is None
            conn.execute("UPDATE saved_recipes SET dish = %s WHERE id = %s", (value.strip(), recipe_id))
            if new_name:
                extra = _new_name_notice(conn, me, value.strip(), "update_saved_recipe", recipe_id)
        elif field == "url":
            other = _find_recipe_by_url(conn, me, value)
            if other and other[0] != recipe_id:
                return f"That link is already saved as recipe #{other[0]}."
            conn.execute(
                "UPDATE saved_recipes SET url = %s, url_key = %s WHERE id = %s",
                (_clean(value), _url_key(value), recipe_id),
            )
        elif field == "queued":
            # Re-queuing keeps the original date.
            conn.execute(
                "UPDATE saved_recipes SET queued_at = "
                "CASE WHEN %s THEN COALESCE(queued_at, %s) END WHERE id = %s",
                (bool(_clean(value)), datetime.now(LOCAL_TZ).date(), recipe_id),
            )
        else:
            if field == "status":
                parsed = (value or "").strip().lower().replace(" ", "_").replace("-", "_")
                if parsed not in RECIPE_STATUSES:
                    return f"status must be one of: {', '.join(RECIPE_STATUSES)} (got \"{value}\")."
            elif field == "saved_at":
                parsed, error = _parse_when(value, field)
                if error:
                    return error
                parsed = parsed or datetime.now(LOCAL_TZ)
            elif field in ("ingredients", "techniques"):
                parsed = _parse_list(value)
            elif field == "recipe":
                parsed = (value or "").strip() or None
            elif field in NUTRITION_FIELDS:
                parsed, error = _parse_amount(value, field, NUTRITION_FIELDS[field])
                if error:
                    return error
            else:
                parsed = _clean(value)
            conn.execute(f"UPDATE saved_recipes SET {field} = %s WHERE id = %s", (parsed, recipe_id))
            if field == "status" and parsed == "dropped":
                conn.execute("UPDATE saved_recipes SET queued_at = NULL WHERE id = %s", (recipe_id,))
        summary = _fmt_recipe(conn, recipe_id)
    return f"Updated {field} on saved recipe #{recipe_id}.{extra}\nNow: {summary}"

@recipe_tool
def get_saved_recipe(id: str) -> str:
    """One saved recipe with everything stored for it, including the full
    recipe text (ingredients with amounts and steps) when there is one.
    Use it when the user wants to cook from a saved recipe, or to compare
    amounts across variations of a dish. Works for any household member's
    recipe (e.g. an id from list_saved_recipes with person) and says whose
    it is."""
    recipe_id, error = _parse_id(id)
    if error:
        return error
    me = current_user_id()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT r.recipe, r.user_id FROM saved_recipes r "
            "JOIN members m ON m.user_id = r.user_id WHERE r.id = %s",
            (recipe_id,),
        ).fetchone()
        if not row:
            return f"There's no saved recipe #{recipe_id}. Call list_saved_recipes to find the id."
        owner = "yours" if row[1] == me else f"{kitchen_members.display_name(conn, row[1])}'s"
        summary = _fmt_recipe(conn, recipe_id)
    text = row[0] or "(no full recipe stored; the link has it)"
    return f"Saved recipe #{recipe_id} ({owner}): {summary}\n\n{text}"

@recipe_tool
def list_saved_recipes(
    status: str = "saved", cuisine: str = "", dish_family: str = "", technique: str = "",
    ingredient: str = "", limit: str = "", queued: str = "", person: str = "",
) -> str:
    """The user's saved recipes with their id, dish, family, cuisine,
    ingredients, techniques, why, saved date, URL, queued_at, days_queued,
    and one line of servings, per-serving nutrition, and total time (null
    where the source gave none), newest saved first.

    status: saved (default; want to try), cook_again (cooked it, would
    make it again), cooked (tried it, wouldn't make it again), dropped
    (lost interest), or all.
    queued=true is the "this week" list: every queued recipe whatever its
    status, oldest queued first (status is ignored).
    cuisine, dish_family, technique, and ingredient filter
    (case-insensitive; ingredient matches any of the recipe's
    ingredients, e.g. "gochujang"). limit caps how many are listed.
    person: a household member's name or email, to list their recipes
    instead (read only); empty means the user's own.
    """
    queued_only = False
    if _clean(queued):
        queued_only, error = _parse_bool(queued, "queued")
        if error:
            return error
    status_value = (status or "").strip().lower().replace(" ", "_").replace("-", "_") or "saved"
    if queued_only:
        status_value = "all"
    if status_value not in (*RECIPE_STATUSES, "all"):
        return f"status must be one of: {', '.join(RECIPE_STATUSES)}, all (got \"{status}\")."
    cap = None
    if _clean(limit):
        cap, error = _parse_count(limit, "", "limit")
        if error:
            return error
    order = "queued_at, id" if queued_only else "saved_at DESC, id DESC"
    with get_conn() as conn:
        owner, whose, error = _reader(conn, person)
        if error:
            return error
        params = {
            "u": owner,
            "status": None if status_value == "all" else status_value,
            "cuisine": _clean(cuisine), "family": _clean(dish_family),
            "technique": (_clean(technique) or "").lower() or None,
            "ingredient": (_clean(ingredient) or "").lower() or None,
            "queued": queued_only,
        }
        rows = conn.execute(
            f"""
            SELECT id, cuisine, dish_family FROM saved_recipes r
            WHERE user_id = %(u)s
              AND (%(status)s::text IS NULL OR status = %(status)s)
              AND (%(cuisine)s::text IS NULL OR lower(cuisine) = lower(%(cuisine)s))
              AND (%(family)s::text IS NULL OR lower(dish_family) = lower(%(family)s))
              AND (%(technique)s::text IS NULL OR %(technique)s = ANY(techniques))
              AND (%(ingredient)s::text IS NULL OR EXISTS (
                    SELECT 1 FROM unnest(r.ingredients) i WHERE strpos(i, %(ingredient)s) > 0))
              AND (NOT %(queued)s OR queued_at IS NOT NULL)
            ORDER BY {order}
            """,
            params,
        ).fetchall()
        total = len(rows)
        rows = rows[:cap] if cap else rows
        lines = []
        for recipe_id, r_cuisine, family in rows:
            lines.append(f"- saved recipe #{recipe_id}: {_fmt_recipe(conn, recipe_id)}"
                         + (f"; cuisine: {r_cuisine}" if r_cuisine else "")
                         + (f"; family: {family}" if family else ""))
    if not lines:
        return f"No {whose}saved recipes match." if whose else "No saved recipes match."
    shown = f"{total} {whose}saved recipes" + (f", showing {len(rows)}" if len(rows) < total else "")
    return f"{shown}:\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# Tools: reading.

@recipe_tool
def get_dish_history(dish: str, person: str = "") -> str:
    """Every home cook of a dish in date order, with changes, ratings,
    sources and ingredients, then its saved recipes. dish matches a dish
    name or name_zh, ignoring case; if nothing matches, the response lists
    up to 5 similar dish names. person: a household member's name or
    email, to read their history instead; empty means the user's own."""
    dish = (dish or "").strip()
    if not dish:
        return "dish can't be empty."
    with get_conn() as conn:
        owner, whose, error = _reader(conn, person)
        if error:
            return error
        params = {"u": owner, "dish": dish}
        rows = conn.execute(
            f"""
            SELECT id, cooked_at, rating, changes, source, note, techniques, ingredients,
                dish, name_zh, cuisine, dish_family, saved_recipe_id
            FROM home_cooks WHERE user_id = %(u)s AND {DISH_MATCH.format(t='')}
            ORDER BY cooked_at, id
            """,
            params,
        ).fetchall()
        recipes = conn.execute(
            f"SELECT id, dish, name_zh, cuisine, dish_family FROM saved_recipes "
            f"WHERE user_id = %(u)s AND {DISH_MATCH.format(t='')} ORDER BY saved_at",
            params,
        ).fetchall()
        if not rows and not recipes:
            similar = _similar_dishes(conn, owner, dish)
            return (f"No {whose}dish called '{dish}'. Similar dish names: "
                    f"{', '.join(similar) or '(none)'}.")
        recipe_lines = [f"- saved recipe #{r[0]}: {_fmt_recipe(conn, r[0])}" for r in recipes]
    # The header describes the most recent entry's dish fields.
    latest = (rows[-1][8:12] if rows else recipes[-1][1:5])
    names = sorted({r[8] for r in rows} | {r[1] for r in recipes}, key=str.lower)
    lines = [f"{whose}{_fmt_dish_name(latest[0], latest[1])}: " + _fmt_fields([
        ("names", names if len(names) > 1 else None),
        ("family", latest[3]), ("cuisine", latest[2]),
    ])]
    if not rows:
        lines.append("No home cooks logged yet.")
    for attempt, (entry_id, when, rating, changes, source, note, techniques, ingredients,
                  *_, recipe_id) in enumerate(rows, 1):
        details = _fmt_fields([
            ("rating", rating), ("changes", changes), ("source", source), ("note", note),
            ("ingredients", ingredients), ("techniques", techniques),
            ("saved recipe", recipe_id and f"#{recipe_id}"),
        ])
        lines.append(f"- {_fmt_date(when)} home cook #{entry_id} (attempt {attempt})"
                     + (f": {details}" if details else ""))
    if recipe_lines:
        lines.append("Saved recipes:")
        lines += recipe_lines
    return "\n".join(lines)

@recipe_tool
def get_recent(days: str = "7", domain: str = "", person: str = "") -> str:
    """Recent entries (cooked, saved, or logged in the last N days), each
    with its id and ingredients, flagging home cooks missing a rating or
    note and saved recipes missing ingredients.

    Use this to find the id to pass to an update tool. domain: "home"
    (home cooks), "recipes" (saved recipes), or empty for both. person: a
    household member's name or email, to read their entries instead; empty
    means the user's own.
    """
    day_count, error = _parse_days(days)
    domain_value, error2 = _parse_domain(domain)
    if error := error or error2:
        return error
    since = datetime.now(LOCAL_TZ) - timedelta(days=day_count)
    lines = []
    with get_conn() as conn:
        owner, whose, error = _reader(conn, person)
        if error:
            return error
        params = {"u": owner, "s": since}
        if domain_value in (None, "home"):
            rows = conn.execute(
                """
                SELECT id, dish, name_zh, cooked_at, rating, changes, note, ingredients
                FROM home_cooks
                WHERE user_id = %(u)s AND (cooked_at >= %(s)s OR logged_at >= %(s)s)
                ORDER BY cooked_at DESC, id DESC
                """,
                params,
            ).fetchall()
            lines.append(f"Home cooking ({len(rows)}):")
            for entry_id, name, zh, when, rating, changes, note, ingredients in rows:
                details = _fmt_fields([("rating", rating), ("changes", changes), ("note", note),
                                       ("ingredients", ingredients)])
                lines.append(
                    f"- home cook #{entry_id}: {_fmt_dish_name(name, zh)}, {_fmt_date(when)}"
                    + (f"; {details}" if details else "")
                    + _missing([("rating", rating), ("note", note)])
                )
        if domain_value in (None, "recipes"):
            recipes = conn.execute(
                "SELECT id, ingredients FROM saved_recipes "
                "WHERE user_id = %(u)s AND (saved_at >= %(s)s OR logged_at >= %(s)s) "
                "ORDER BY saved_at DESC, id DESC",
                params,
            ).fetchall()
            lines.append(f"Saved recipes ({len(recipes)}):")
            for recipe_id, ingredients in recipes:
                lines.append(f"- saved recipe #{recipe_id}: {_fmt_recipe(conn, recipe_id)}"
                             + (" [missing: ingredients]" if not ingredients else ""))
    return f"{whose}Last {day_count} days.\n" + "\n".join(lines)

@recipe_tool
def search_experiences(query: str, domain: str = "", person: str = "") -> str:
    """Search the user's home cooks (notes, changes, sources, ingredients,
    photo descriptions, dish names) and saved recipes (title, why, note,
    full text, ingredients, dish names). Matches whole words, and any
    substring, so Chinese text works too. domain: "home", "recipes", or
    empty for both. person: a household member's name or email, to search
    their entries instead; empty means the user's own."""
    query = (query or "").strip()
    if not query:
        return "query can't be empty."
    domain_value, error = _parse_domain(domain)
    if error:
        return error
    lines = []
    with get_conn() as conn:
        owner, whose, error = _reader(conn, person)
        if error:
            return error
        params = {"u": owner, "q": query}
        name_match = ("(strpos(lower(dish), lower(%(q)s)) > 0 "
                      "OR strpos(lower(coalesce(name_zh, '')), lower(%(q)s)) > 0)")
        if domain_value in (None, "home"):
            rows = conn.execute(
                f"""
                SELECT id, dish, name_zh, cooked_at, rating, changes, note, source,
                    photo_description, ingredients
                FROM home_cooks h
                WHERE user_id = %(u)s AND (
                    to_tsvector('simple', {HOME_COOK_TEXT}) @@ websearch_to_tsquery('simple', %(q)s)
                    OR strpos(lower({HOME_COOK_TEXT}), lower(%(q)s)) > 0
                    OR EXISTS (SELECT 1 FROM unnest(h.ingredients) i WHERE strpos(i, lower(%(q)s)) > 0)
                    OR {name_match})
                ORDER BY cooked_at DESC LIMIT 50
                """,
                params,
            ).fetchall()
            for entry_id, name, zh, when, rating, changes, note, source, photo, ingredients in rows:
                lines.append(
                    f"- {_fmt_date(when)} home cook #{entry_id}: {_fmt_dish_name(name, zh)}; "
                    + _fmt_fields([("rating", rating), ("changes", changes), ("note", note),
                                   ("ingredients", ingredients), ("source", source),
                                   ("photo", photo)])
                )
        if domain_value in (None, "recipes"):
            rows = conn.execute(
                f"""
                SELECT id, saved_at FROM saved_recipes r
                WHERE user_id = %(u)s AND (
                    to_tsvector('simple', {RECIPE_TEXT}) @@ websearch_to_tsquery('simple', %(q)s)
                    OR strpos(lower({RECIPE_TEXT}), lower(%(q)s)) > 0
                    OR EXISTS (SELECT 1 FROM unnest(r.ingredients) i WHERE strpos(i, lower(%(q)s)) > 0)
                    OR {name_match})
                ORDER BY saved_at DESC LIMIT 50
                """,
                params,
            ).fetchall()
            for recipe_id, when in rows:
                lines.append(f"- {_fmt_date(when)} saved recipe #{recipe_id}: {_fmt_recipe(conn, recipe_id)}")
    if not lines:
        return f"Nothing {whose}matches '{query}'." if whose else f"Nothing matches '{query}'."
    return f"{len(lines)} {whose}matches for '{query}':\n" + "\n".join(lines)

EXPLORED_DIMENSIONS = ("cuisine", "technique", "ingredient", "dish_family")

@recipe_tool
def get_explored(dimension: str) -> str:
    """What the user has explored in home cooking, grouped by one
    dimension: entry counts, distinct dishes, and last dates. Facts for
    "what's new to me": a value missing here is unexplored.

    dimension is one of: cuisine, technique, ingredient, dish_family.
    Entries missing the dimension are counted under "(unknown)". Covers
    the signed-in user's home cooks only.
    """
    dimension = (dimension or "").strip().lower().replace(" ", "_")
    dimension = {"techniques": "technique", "ingredients": "ingredient",
                 "family": "dish_family", "cuisines": "cuisine"}.get(dimension, dimension)
    if dimension not in EXPLORED_DIMENSIONS:
        return f"dimension must be one of: {', '.join(EXPLORED_DIMENSIONS)} (got \"{dimension}\")."
    value_sql = {
        "cuisine": "cuisine",
        "dish_family": "dish_family",
        "technique": "unnest(CASE WHEN techniques = '{}' THEN ARRAY[NULL] ELSE techniques END)",
        "ingredient": "unnest(CASE WHEN ingredients = '{}' THEN ARRAY[NULL] ELSE ingredients END)",
    }[dimension]
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT {value_sql}, lower(dish), cooked_at FROM home_cooks WHERE user_id = %s",
            (current_user_id(),),
        ).fetchall()
    if not rows:
        return "Nothing logged yet."
    # Group case-insensitively, labeled with the first spelling seen.
    merged: dict[str, list[tuple]] = {}
    labels: dict[str, str] = {}
    for row in rows:
        label = (row[0] or "(unknown)").strip()
        labels.setdefault(label.lower(), label)
        merged.setdefault(label.lower(), []).append(row)
    groups = {labels[k]: v for k, v in merged.items()}
    ordered = sorted(groups.items(), key=lambda kv: (kv[0] == "(unknown)", -len(kv[1]), kv[0]))
    lines = []
    for label, items in ordered:
        dishes = len({r[1] for r in items})
        lines.append(f"- {label}: home {len(items)} ({dishes} dishes, last "
                     f"{_fmt_date(max(r[2] for r in items))})")
    return f"Explored by {dimension} ({len(groups)} values):\n" + "\n".join(lines)

@recipe_tool
def get_family_collections(min_variations: str = "3") -> str:
    """Dish families with at least min_variations of the user's home
    cooking attempts (default 3), with each attempt's dish, date, rating,
    changes, and ingredients, plus the user's saved recipes not cooked yet
    in that family (planned variations). Facts for formula posts (万能公式)
    on a cooking account: many variations of one dish type. Home cooks
    without a dish_family aren't counted; set one with update_home_cook
    (field dish_family).
    """
    minimum, error = _parse_count(min_variations, "3", "min_variations")
    if error:
        return error
    me = current_user_id()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT dish_family, dish, name_zh, id, cooked_at, rating, changes, ingredients, techniques
            FROM home_cooks WHERE user_id = %s AND dish_family IS NOT NULL
            ORDER BY lower(dish_family), cooked_at
            """,
            (me,),
        ).fetchall()
        (unfamilied,) = conn.execute(
            "SELECT count(*) FROM home_cooks WHERE user_id = %s AND dish_family IS NULL", (me,)
        ).fetchone()
        planned_rows = conn.execute(
            """
            SELECT dish_family, title, source, dish, name_zh FROM saved_recipes
            WHERE user_id = %s AND status = 'saved' AND dish_family IS NOT NULL ORDER BY saved_at
            """,
            (me,),
        ).fetchall()
    families: dict[str, list[tuple]] = {}
    labels: dict[str, str] = {}
    for row in rows:
        key = row[0].lower()
        labels.setdefault(key, row[0])
        families.setdefault(key, []).append(row)
    ready = {k: v for k, v in families.items() if len(v) >= minimum}
    note = (f"\n({unfamilied} home cooks have no dish_family and aren't counted.)"
            if unfamilied else "")
    planned: dict[str, list[tuple]] = {}
    for family, title, source, name, zh in planned_rows:
        planned.setdefault(family.lower(), []).append((title, source, name, zh))
    if not ready:
        counts = ", ".join(
            f"{labels[k]} {len(v)}" + (f" (+{len(planned[k])} saved recipes)" if planned.get(k) else "")
            for k, v in sorted(families.items(), key=lambda kv: -len(kv[1]))[:10]
        )
        return (f"No dish family has {minimum}+ home attempts yet."
                + (f" Closest: {counts}." if counts else "") + note)
    lines = []
    for key, items in sorted(ready.items(), key=lambda kv: -len(kv[1])):
        dishes = len({r[1].lower() for r in items})
        rated = [r[5] for r in items if r[5] is not None]
        avg = f", avg rating {sum(rated) / len(rated):.1f}" if rated else ""
        lines.append(f"- {labels[key]}: {len(items)} attempts, {dishes} dishes{avg}, "
                     f"{_fmt_date(items[0][4])} to {_fmt_date(items[-1][4])}")
        for (_, name, zh, entry_id, when, rating, changes, ingredients, techniques) in items:
            details = _fmt_fields([("rating", rating), ("changes", changes),
                                   ("ingredients", ingredients), ("techniques", techniques)])
            lines.append(f"    - {_fmt_date(when)} home cook #{entry_id} {_fmt_dish_name(name, zh)}"
                         + (f": {details}" if details else ""))
        for title, source, name, zh in planned.get(key, []):
            lines.append(f"    - planned: {_fmt_dish_name(name, zh)}, saved recipe "
                         + ", ".join(x for x in (title, source) if x))
    return f"{len(ready)} dish families with {minimum}+ attempts:\n" + "\n".join(lines) + note
