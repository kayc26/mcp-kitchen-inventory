"""Copy saved recipes and home cooks from food-journal's database (kayfoodlab)
into kitchen's (neondb), owned by one person (task 16).

    DATABASE_URL=<neondb url> uv run scripts/import_from_kayfoodlab.py \\
        --owner <user id> --source-url <kayfoodlab url> [--dry-run]

Reads kayfoodlab (in a read-only transaction; it's never modified) and writes
the database in DATABASE_URL:
  - every saved recipe and home cook, with user_id = --owner, and the dish's
    canonical_name as dish plus its name_zh, cuisine and dish_family (aliases
    and dish notes aren't copied; dine-out links aren't either),
  - ids remapped, so saved_recipe_id and cooked_home_cook_id still point to
    the right rows.

Safe to run twice. A row counts as already copied when the owner has a row
with the same stable key, made of columns no tool can edit:
  saved recipe: logged_at, saved_at, url_key, title
  home cook:    logged_at, cooked_at, dish
(logged_at alone isn't enough: rows inserted in one transaction share it.)
The script stops if two source rows share a key. Links are only set on rows
inserted by this run, so edits made in kitchen since aren't overwritten.

--dry-run does everything in a transaction and rolls it back: counts are
real, nothing is written. Before and after counts are printed either way.
"""
import argparse
import os
import pathlib
import sys
from urllib.parse import urlsplit

import psycopg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import kitchen_recipes  # noqa: E402

RECIPE_COLUMNS = ("url", "url_key", "title", "source", "saved_at", "logged_at", "why", "ingredients",
                  "techniques", "status", "note", "recipe", "queued_at", "servings", "calories",
                  "protein_g", "carbs_g", "fat_g", "fiber_g", "total_minutes")
HOME_COOK_COLUMNS = ("cooked_at", "logged_at", "rating", "source", "changes", "note", "techniques",
                     "ingredients", "photo_description", "photo_date")
DISH_COLUMNS = ("dish", "name_zh", "cuisine", "dish_family")


def recipe_key(row: dict) -> tuple:
    return (row["logged_at"], row["saved_at"], row["url_key"] or "", row["title"] or "")


def home_cook_key(row: dict) -> tuple:
    return (row["logged_at"], row["cooked_at"], row["dish"])


def _read(conn, sql: str, params=None) -> list[dict]:
    cur = conn.execute(sql, params)
    names = [d.name for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def read_source(conn) -> tuple[list[dict], list[dict]]:
    recipes = _read(conn, f"""
        SELECT r.id, r.cooked_home_cook_id, {', '.join('r.' + c for c in RECIPE_COLUMNS)},
            d.canonical_name AS dish, d.name_zh, d.cuisine, d.dish_family
        FROM saved_recipes r JOIN dishes d ON d.id = r.dish_id ORDER BY r.id
    """)
    home_cooks = _read(conn, f"""
        SELECT h.id, h.saved_recipe_id, {', '.join('h.' + c for c in HOME_COOK_COLUMNS)},
            d.canonical_name AS dish, d.name_zh, d.cuisine, d.dish_family
        FROM home_cooks h JOIN dishes d ON d.id = h.dish_id ORDER BY h.id
    """)
    return recipes, home_cooks


def counts(conn, owner: str | None = None) -> dict:
    where = "WHERE user_id = %(o)s" if owner else ""
    params = {"o": owner} if owner else None
    q = lambda sql: conn.execute(sql.format(where=where), params).fetchone()[0]
    and_ = "AND" if owner else "WHERE"
    return {
        "saved_recipes": q("SELECT count(*) FROM saved_recipes {where}"),
        "this_week": q(f"SELECT count(*) FROM saved_recipes {{where}} {and_} queued_at IS NOT NULL"),
        "home_cooks": q("SELECT count(*) FROM home_cooks {where}"),
        "home_cooks_linked": q(f"SELECT count(*) FROM home_cooks {{where}} {and_} saved_recipe_id IS NOT NULL"),
        "recipes_with_first_cook": q(
            f"SELECT count(*) FROM saved_recipes {{where}} {and_} cooked_home_cook_id IS NOT NULL"),
    }


def _unique(rows: list[dict], key, label: str) -> None:
    seen = {}
    for row in rows:
        k = key(row)
        if k in seen:
            sys.exit(f"Two source {label} share the key {k!r} (ids {seen[k]} and {row['id']}). "
                     "Nothing was written.")
        seen[k] = row["id"]


def run(owner: str, source_url: str, target_url: str, dry_run: bool) -> dict:
    with psycopg.connect(source_url) as src:
        src.read_only = True
        recipes, home_cooks = read_source(src)
        source_counts = counts(src)
    _unique(recipes, recipe_key, "saved recipes")
    _unique(home_cooks, home_cook_key, "home cooks")

    with psycopg.connect(target_url) as dst:
        kitchen_recipes.init_schema(dst)
        member = dst.execute("SELECT plan FROM members WHERE user_id = %s", (owner,)).fetchone() \
            if dst.execute("SELECT to_regclass('members')").fetchone()[0] else None
        if member is None:
            print(f"warning: {owner} has no members row yet; the rows are theirs either way.")
        before_owner, before_all = counts(dst, owner), counts(dst)

        existing_recipes = {recipe_key(r): r["id"] for r in _read(
            dst, "SELECT id, logged_at, saved_at, url_key, title FROM saved_recipes WHERE user_id = %s",
            (owner,))}
        existing_cooks = {home_cook_key(r): r["id"] for r in _read(
            dst, "SELECT id, logged_at, cooked_at, dish FROM home_cooks WHERE user_id = %s", (owner,))}

        cook_ids, new_cooks = {}, []
        for row in home_cooks:
            if (found := existing_cooks.get(home_cook_key(row))) is not None:
                cook_ids[row["id"]] = found
                continue
            cols = ("user_id", *DISH_COLUMNS, *HOME_COOK_COLUMNS)
            (cook_ids[row["id"]],) = dst.execute(
                f"INSERT INTO home_cooks ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                "RETURNING id",
                (owner, *(row[c] for c in cols[1:])),
            ).fetchone()
            new_cooks.append(row)

        recipe_ids, new_recipes = {}, []
        for row in recipes:
            if (found := existing_recipes.get(recipe_key(row))) is not None:
                recipe_ids[row["id"]] = found
                continue
            cols = ("user_id", *DISH_COLUMNS, *RECIPE_COLUMNS)
            (recipe_ids[row["id"]],) = dst.execute(
                f"INSERT INTO saved_recipes ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                "RETURNING id",
                (owner, *(row[c] for c in cols[1:])),
            ).fetchone()
            new_recipes.append(row)

        # Links, remapped, on the rows this run inserted.
        for row in new_cooks:
            if row["saved_recipe_id"] is not None:
                dst.execute("UPDATE home_cooks SET saved_recipe_id = %s WHERE id = %s",
                            (recipe_ids[row["saved_recipe_id"]], cook_ids[row["id"]]))
        for row in new_recipes:
            if row["cooked_home_cook_id"] is not None:
                dst.execute("UPDATE saved_recipes SET cooked_home_cook_id = %s WHERE id = %s",
                            (cook_ids[row["cooked_home_cook_id"]], recipe_ids[row["id"]]))

        after_owner, after_all = counts(dst, owner), counts(dst)
        if dry_run:
            dst.rollback()

    return {
        "source": source_counts,
        "target_owner_before": before_owner, "target_owner_after": after_owner,
        "target_all_before": before_all, "target_all_after": after_all,
        "inserted": {"saved_recipes": len(new_recipes), "home_cooks": len(new_cooks)},
        "skipped": {"saved_recipes": len(recipes) - len(new_recipes),
                    "home_cooks": len(home_cooks) - len(new_cooks)},
        "dry_run": dry_run,
    }


def _where(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.hostname}{parts.path}"  # host and database only, never the password


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--owner", required=True, help="the kitchen user id that will own every row")
    parser.add_argument("--source-url", required=True, help="kayfoodlab connection string")
    parser.add_argument("--dry-run", action="store_true", help="count and roll back; write nothing")
    args = parser.parse_args(argv)
    target_url = os.environ.get("DATABASE_URL")
    if not target_url:
        parser.error("set DATABASE_URL to the kitchen database (neondb)")
    print(f"source: {_where(args.source_url)}\ntarget: {_where(target_url)}\nowner:  {args.owner}")
    result = run(args.owner.strip(), args.source_url, target_url, args.dry_run)
    print(f"source (kayfoodlab):         {result['source']}")
    print(f"target, owner, before:       {result['target_owner_before']}")
    print(f"target, owner, after:        {result['target_owner_after']}")
    print(f"target, everyone, before:    {result['target_all_before']}")
    print(f"target, everyone, after:     {result['target_all_after']}")
    print(f"inserted: {result['inserted']}  already there: {result['skipped']}")
    if args.dry_run:
        print("dry run: rolled back, nothing was written.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
