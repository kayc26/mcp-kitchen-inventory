"""Members and plans (ADR-0004, task 16).

One table, members, says who may use the server and what they get:
  free     the 8 inventory tools
  recipes  those plus the recipe box (saved recipes, "this week", home cooks)

A member is on recipes when plan = 'recipes' and paid_until is NULL or on or
after today (America/New_York); otherwise free. When a plan lapses, their
recipes and home cooks stay.

Lookups are cached per user for CACHE_SECONDS (30), so adding, removing or
changing a member takes effect within 30 seconds, without a restart. Database
errors are never cached and always raise: callers refuse the request.

No side effects on import, so scripts/ can use this without starting the server.
"""
import datetime
import os
import threading
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import psycopg

PLANS = ("free", "recipes")
CACHE_SECONDS = 30
LOCAL_TZ = ZoneInfo("America/New_York")

_clock = time.monotonic  # tests advance this
_cache: dict[str, tuple[float, "Member | None"]] = {}
_cache_lock = threading.Lock()


def get_conn():
    return psycopg.connect(os.environ["DATABASE_URL"])


def today() -> datetime.date:
    return datetime.datetime.now(LOCAL_TZ).date()


@dataclass(frozen=True)
class Member:
    user_id: str
    plan: str
    paid_until: datetime.date | None

    def effective_plan(self, on: datetime.date | None = None) -> str:
        on = on or today()
        if self.plan == "recipes" and (self.paid_until is None or self.paid_until >= on):
            return "recipes"
        return "free"


def init_schema(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS members (
            user_id TEXT PRIMARY KEY,
            plan TEXT NOT NULL DEFAULT 'free' CHECK (plan IN ('free', 'recipes')),
            paid_until DATE,
            added_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)


def seed_from_allowed_ids(conn, raw: str | None) -> int:
    """One-time seed: if members is empty and raw (ALLOWED_USER_IDS) names
    ids, insert them as free members. Returns how many were inserted; 0 if
    the table already has rows or raw is empty."""
    ids = list(dict.fromkeys(u.strip() for u in (raw or "").split(",") if u.strip()))
    if not ids:
        return 0
    # Lock so two instances starting at once can't both see an empty table.
    conn.execute("LOCK TABLE members IN SHARE ROW EXCLUSIVE MODE")
    if conn.execute("SELECT EXISTS (SELECT 1 FROM members)").fetchone()[0]:
        return 0
    for user_id in ids:
        conn.execute("INSERT INTO members (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (user_id,))
    return len(ids)


def fetch(conn, user_id: str) -> Member | None:
    row = conn.execute(
        "SELECT user_id, plan, paid_until FROM members WHERE user_id = %s", (user_id,)
    ).fetchone()
    return Member(*row) if row else None


def lookup(user_id: str) -> Member | None:
    """The member row for user_id, or None if there isn't one. Cached for
    CACHE_SECONDS. Raises if the database can't be read."""
    now = _clock()
    with _cache_lock:
        hit = _cache.get(user_id)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    with get_conn() as conn:
        member = fetch(conn, user_id)
    with _cache_lock:
        _cache[user_id] = (now, member)
    return member


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def is_member(user_id: str) -> bool:
    return lookup(user_id) is not None


def plan_of(user_id: str) -> str:
    """'recipes' or 'free'. A user with no row counts as free."""
    member = lookup(user_id)
    return member.effective_plan() if member else "free"


# --- People: Neon Auth names and emails, members only ---------------------------

def has_neon_auth(conn) -> bool:
    """True if this database has Neon Auth's user table (a branch copied
    before Neon Auth was set up doesn't)."""
    return conn.execute("SELECT to_regclass('neon_auth.\"user\"')").fetchone()[0] is not None


def _people(conn) -> list[tuple[str, str, str]]:
    """(user_id, name, email) for every member. Members with no Neon Auth
    user row get empty name and email."""
    if not has_neon_auth(conn):
        return conn.execute("SELECT user_id, '', '' FROM members ORDER BY user_id").fetchall()
    return conn.execute(
        """
        SELECT m.user_id, coalesce(u.name, ''), coalesce(u.email, '')
        FROM members m LEFT JOIN neon_auth."user" u ON u.id::text = m.user_id
        ORDER BY lower(coalesce(nullif(u.name, ''), u.email, m.user_id))
        """
    ).fetchall()


def _label(name: str, email: str, user_id: str) -> str:
    return name or email or user_id


def display_name(conn, user_id: str) -> str:
    if not has_neon_auth(conn):
        return user_id
    row = conn.execute(
        'SELECT name, email FROM neon_auth."user" WHERE id::text = %s', (user_id,)
    ).fetchone()
    return _label(row[0], row[1], user_id) if row else user_id


def find_person(conn, person: str) -> tuple[str | None, str]:
    """(user_id, label) for the member whose Neon Auth name or email equals
    person, ignoring case. (None, message) if there's no such member or the
    name is shared, listing the names that do exist."""
    wanted = person.strip().lower()
    people = _people(conn)
    matches = [p for p in people if wanted in (p[1].strip().lower(), p[2].strip().lower())]
    if len(matches) == 1:
        user_id, name, email = matches[0]
        return user_id, _label(name, email, user_id)
    if len(matches) > 1:
        return None, (f"More than one member is called '{person}'. Use their email instead: "
                      + ", ".join(p[2] or p[0] for p in matches) + ".")
    names = ", ".join(_label(n, e, u) for u, n, e in people) or "(none)"
    return None, f"There's no member called '{person}'. Members: {names}."


def resolve_user(conn, user: str) -> str | None:
    """A user id from an id or an email (looked up in neon_auth."user")."""
    user = user.strip()
    if "@" not in user:
        return user
    if not has_neon_auth(conn):
        return None
    row = conn.execute(
        'SELECT id::text FROM neon_auth."user" WHERE lower(email) = lower(%s)', (user,)
    ).fetchone()
    return row[0] if row else None
