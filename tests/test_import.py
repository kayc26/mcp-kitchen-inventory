"""scripts/import_from_kayfoodlab.py on the test branch (task 16).

Source: the kayfoodlab database on the same branch as DATABASE_URL (the test
branch's copy from 2026-10-26). Imports into a throwaway owner and deletes
their rows afterwards. Never run against production.
"""
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

import kitchen_recipes

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import import_from_kayfoodlab as imp  # noqa: E402

OWNER = f"import-test-{uuid.uuid4().hex[:8]}"


def _kayfoodlab_url() -> str:
    parts = urlsplit(os.environ["DATABASE_URL"])
    return urlunsplit(parts._replace(path="/kayfoodlab"))


@pytest.fixture(scope="module")
def source():
    with psycopg.connect(_kayfoodlab_url()) as conn:
        conn.read_only = True
        return {
            "counts": imp.counts(conn),
            "links": {tuple(r) for r in conn.execute(
                """
                SELECT h.logged_at, h.cooked_at, r.logged_at, r.saved_at
                FROM home_cooks h JOIN saved_recipes r ON r.id = h.saved_recipe_id
                """).fetchall()},
            "first_cooks": {tuple(r) for r in conn.execute(
                """
                SELECT r.logged_at, r.saved_at, h.logged_at, h.cooked_at
                FROM saved_recipes r JOIN home_cooks h ON h.id = r.cooked_home_cook_id
                """).fetchall()},
            "fingerprint": conn.execute(
                "SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM saved_recipes t").fetchone()[0],
            "home_fingerprint": conn.execute(
                "SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM home_cooks t").fetchone()[0],
        }


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    with kitchen_recipes.get_conn() as conn:
        conn.execute("UPDATE saved_recipes SET cooked_home_cook_id = NULL WHERE user_id = %s", (OWNER,))
        conn.execute("DELETE FROM home_cooks WHERE user_id = %s", (OWNER,))
        conn.execute("DELETE FROM saved_recipes WHERE user_id = %s", (OWNER,))


def _run(dry_run: bool) -> dict:
    return imp.run(OWNER, _kayfoodlab_url(), os.environ["DATABASE_URL"], dry_run)


def _owner_counts() -> dict:
    with kitchen_recipes.get_conn() as conn:
        return imp.counts(conn, OWNER)


def test_dry_run_writes_nothing(source):
    result = _run(dry_run=True)
    assert result["inserted"]["saved_recipes"] == source["counts"]["saved_recipes"]
    assert result["target_owner_after"] == source["counts"]  # what it would have done
    assert _owner_counts()["saved_recipes"] == 0 and _owner_counts()["home_cooks"] == 0


def test_import_counts_match_and_links_remapped(source):
    result = _run(dry_run=False)
    assert source["counts"]["saved_recipes"] > 0 and source["counts"]["home_cooks"] > 0
    assert result["target_owner_before"]["saved_recipes"] == 0
    assert _owner_counts() == source["counts"]
    with kitchen_recipes.get_conn() as conn:
        links = {tuple(r) for r in conn.execute(
            """
            SELECT h.logged_at, h.cooked_at, r.logged_at, r.saved_at
            FROM home_cooks h JOIN saved_recipes r ON r.id = h.saved_recipe_id
            WHERE h.user_id = %(o)s
            """, {"o": OWNER}).fetchall()}
        first_cooks = {tuple(r) for r in conn.execute(
            """
            SELECT r.logged_at, r.saved_at, h.logged_at, h.cooked_at
            FROM saved_recipes r JOIN home_cooks h ON h.id = r.cooked_home_cook_id
            WHERE r.user_id = %(o)s
            """, {"o": OWNER}).fetchall()}
        # Every link points inside the owner's own rows.
        (stray,) = conn.execute(
            """
            SELECT count(*) FROM home_cooks h JOIN saved_recipes r ON r.id = h.saved_recipe_id
            WHERE h.user_id = %(o)s AND r.user_id <> %(o)s
            """, {"o": OWNER}).fetchone()
        dish_ok = conn.execute(
            "SELECT bool_and(dish <> '') FROM saved_recipes WHERE user_id = %s", (OWNER,)).fetchone()[0]
    assert links == source["links"]
    assert first_cooks == source["first_cooks"]
    assert stray == 0 and dish_ok


def test_running_twice_adds_nothing(source):
    before = _owner_counts()
    result = _run(dry_run=False)
    assert result["inserted"] == {"saved_recipes": 0, "home_cooks": 0}
    assert result["skipped"] == {"saved_recipes": source["counts"]["saved_recipes"],
                                 "home_cooks": source["counts"]["home_cooks"]}
    assert _owner_counts() == before


def test_source_not_modified(source):
    with psycopg.connect(_kayfoodlab_url()) as conn:
        assert imp.counts(conn) == source["counts"]
        assert conn.execute(
            "SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM saved_recipes t"
        ).fetchone()[0] == source["fingerprint"]
        assert conn.execute(
            "SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM home_cooks t"
        ).fetchone()[0] == source["home_fingerprint"]
