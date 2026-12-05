"""Members and plans (task 16): the one-time seed, plan rules, the lookup
cache, and scripts/members.py. Runs against DATABASE_URL (the test branch).
"""
import datetime
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

import kitchen_members
import server  # noqa: F401  (creates the tables)
from conftest import NeonAuthUsers, remove_member

ROOT = Path(__file__).resolve().parent.parent
TAG = uuid.uuid4().hex[:8]
TODAY = kitchen_members.today()


# --- Plan rules ------------------------------------------------------------------

@pytest.mark.parametrize("plan, until, expected", [
    ("free", None, "free"),
    ("recipes", None, "recipes"),
    ("recipes", TODAY, "recipes"),
    ("recipes", TODAY + datetime.timedelta(days=30), "recipes"),
    ("recipes", TODAY - datetime.timedelta(days=1), "free"),
    ("free", TODAY + datetime.timedelta(days=30), "free"),
])
def test_effective_plan(plan, until, expected):
    assert kitchen_members.Member("u", plan, until).effective_plan(TODAY) == expected


# --- Seed ----------------------------------------------------------------------------

@pytest.fixture
def scratch_conn():
    """A connection whose changes are always rolled back, so the seed can be
    tried on an empty members table without touching real rows."""
    conn = psycopg.connect(os.environ["DATABASE_URL"])
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _ids(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT user_id FROM members").fetchall()}


def test_seed_runs_when_empty_and_never_twice(scratch_conn):
    conn = scratch_conn
    conn.execute("DELETE FROM members")
    assert kitchen_members.seed_from_allowed_ids(conn, " a-id, b-id ,, a-id") == 2
    assert _ids(conn) == {"a-id", "b-id"}
    assert {r[0] for r in conn.execute("SELECT plan FROM members").fetchall()} == {"free"}
    assert kitchen_members.seed_from_allowed_ids(conn, "a-id,b-id,c-id") == 0
    assert _ids(conn) == {"a-id", "b-id"}


@pytest.mark.parametrize("raw", [None, "", " , ,"])
def test_seed_needs_allowed_user_ids(scratch_conn, raw):
    scratch_conn.execute("DELETE FROM members")
    assert kitchen_members.seed_from_allowed_ids(scratch_conn, raw) == 0
    assert _ids(scratch_conn) == set()


def test_seed_skipped_when_table_has_rows(scratch_conn):
    scratch_conn.execute("DELETE FROM members")
    scratch_conn.execute("INSERT INTO members (user_id) VALUES ('existing')")
    assert kitchen_members.seed_from_allowed_ids(scratch_conn, "new-id") == 0
    assert _ids(scratch_conn) == {"existing"}


# --- Lookup cache ----------------------------------------------------------------------

def test_lookup_is_cached_for_cache_seconds(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(kitchen_members, "_clock", lambda: now[0])
    kitchen_members.clear_cache()
    user = f"cache-{TAG}"
    try:
        assert kitchen_members.lookup(user) is None
        with kitchen_members.get_conn() as conn:
            conn.execute("INSERT INTO members (user_id, plan) VALUES (%s, 'recipes')", (user,))
        now[0] += kitchen_members.CACHE_SECONDS - 1
        assert kitchen_members.lookup(user) is None
        now[0] += 2
        assert kitchen_members.plan_of(user) == "recipes"
    finally:
        remove_member(user)


def test_lookup_errors_are_raised_not_cached(monkeypatch):
    kitchen_members.clear_cache()
    real = kitchen_members.get_conn
    monkeypatch.setattr(kitchen_members, "get_conn", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(RuntimeError):
        kitchen_members.is_member("anyone")
    monkeypatch.setattr(kitchen_members, "get_conn", real)
    assert kitchen_members.is_member("anyone") is False


# --- scripts/members.py --------------------------------------------------------------

def _script(*args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/members.py", *args, "--source-url", os.environ["DATABASE_URL"]],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )


def _member(user_id: str):
    with kitchen_members.get_conn() as conn:
        return kitchen_members.fetch(conn, user_id)


@pytest.fixture(scope="module")
def auth_user():
    auth = NeonAuthUsers()
    email = f"script-{TAG}@example.test"
    user_id = auth.add(f"Script Test {TAG}", email)
    yield user_id, email
    remove_member(user_id)
    auth.cleanup()


def test_script_by_id_each_subcommand():
    user = f"script-id-{TAG}"
    try:
        r = _script("add", "--user", user)
        assert r.returncode == 0, r.stderr
        assert "before: (no members row)" in r.stdout and "plan=free" in r.stdout
        assert _member(user).plan == "free"

        assert _script("add", "--user", user).returncode == 1  # already a member

        r = _script("set-plan", "--user", user, "--plan", "recipes", "--until", "2099-01-31")
        assert r.returncode == 0, r.stderr
        assert "before: user_id=" in r.stdout and "after:  user_id=" in r.stdout
        assert _member(user) == kitchen_members.Member(user, "recipes", datetime.date(2099, 1, 31))

        r = _script("set-plan", "--user", user, "--plan", "recipes")
        assert _member(user).paid_until is None and "paid_until=none" in r.stdout

        r = _script("list")
        assert r.returncode == 0 and user in r.stdout and "members" in r.stdout

        r = _script("remove", "--user", user)
        assert r.returncode == 0 and "after:  (no members row)" in r.stdout
        assert _member(user) is None
        assert _script("remove", "--user", user).returncode == 1
    finally:
        remove_member(user)


def test_script_by_email(auth_user):
    user_id, email = auth_user
    r = _script("add", "--user", email.upper(), "--plan", "recipes")
    assert r.returncode == 0, r.stderr
    assert _member(user_id).plan == "recipes"
    r = _script("set-plan", "--user", email, "--plan", "free")
    assert r.returncode == 0 and _member(user_id).plan == "free"
    r = _script("list")
    assert f"Script Test {TAG}" in r.stdout and email in r.stdout
    assert _script("remove", "--user", email).returncode == 0
    assert _member(user_id) is None


def test_script_unknown_email():
    r = _script("add", "--user", f"nobody-{TAG}@example.test")
    assert r.returncode == 1 and "sign in once first" in r.stderr


def test_script_dry_run_writes_nothing():
    user = f"script-dry-{TAG}"
    try:
        r = _script("add", "--user", user, "--plan", "recipes", "--dry-run")
        assert r.returncode == 0 and "plan=recipes" in r.stdout and "nothing was written" in r.stdout
        assert _member(user) is None
        _script("add", "--user", user)
        _script("set-plan", "--user", user, "--plan", "recipes", "--dry-run")
        assert _member(user).plan == "free"
        _script("remove", "--user", user, "--dry-run")
        assert _member(user) is not None
    finally:
        remove_member(user)


def test_script_set_plan_needs_plan():
    r = _script("set-plan", "--user", "x")
    assert r.returncode != 0 and "--plan" in r.stderr


def test_removing_a_member_keeps_their_rows():
    import kitchen_recipes
    user = f"script-keep-{TAG}"
    try:
        _script("add", "--user", user, "--plan", "recipes")
        with kitchen_recipes.get_conn() as conn:
            conn.execute("INSERT INTO saved_recipes (user_id, dish, title) VALUES (%s, 'x', 'y')", (user,))
        _script("remove", "--user", user)
        with kitchen_recipes.get_conn() as conn:
            assert conn.execute("SELECT count(*) FROM saved_recipes WHERE user_id = %s",
                                (user,)).fetchone()[0] == 1
    finally:
        with kitchen_recipes.get_conn() as conn:
            conn.execute("DELETE FROM saved_recipes WHERE user_id = %s", (user,))
        remove_member(user)
