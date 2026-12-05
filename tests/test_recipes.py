"""Recipe box tests (task 16): the 12 ported tools, per-person rows, reading a
roommate's recipes with person, and the recipes plan.

Runs against DATABASE_URL (the Neon test branch). Uses three throwaway users
(Neon Auth rows plus members rows) and deletes everything they own afterwards.
"""
import datetime
import re
import uuid

import pytest

import kitchen_members
import kitchen_recipes as kr
import server  # noqa: F401  (creates the tables)
from conftest import NeonAuthUsers, remove_member, set_member, signed_in

TAG = uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def people():
    auth = NeonAuthUsers()
    me = auth.add(f"Kay Test {TAG}", f"kay-{TAG}@example.test")
    roomie = auth.add(f"Robin Test {TAG}", f"robin-{TAG}@example.test")
    free = auth.add(f"Frankie Test {TAG}", f"frankie-{TAG}@example.test")
    outsider = auth.add(f"Olive Test {TAG}", f"olive-{TAG}@example.test")  # signed up, not a member
    set_member(me, "recipes")
    set_member(roomie, "recipes")
    set_member(free, "free")
    yield {"me": me, "roomie": roomie, "free": free, "outsider": outsider}
    with kr.get_conn() as conn:
        ids = [me, roomie, free, outsider]
        conn.execute("UPDATE saved_recipes SET cooked_home_cook_id = NULL WHERE user_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM home_cooks WHERE user_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM saved_recipes WHERE user_id = ANY(%s)", (ids,))
    for user_id in (me, roomie, free):
        remove_member(user_id)
    auth.cleanup()


@pytest.fixture(autouse=True)
def fresh_rows(people):
    """Each test starts with no recipes or home cooks for the test users."""
    with kr.get_conn() as conn:
        ids = list(people.values())
        conn.execute("UPDATE saved_recipes SET cooked_home_cook_id = NULL WHERE user_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM home_cooks WHERE user_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM saved_recipes WHERE user_id = ANY(%s)", (ids,))
    kitchen_members.clear_cache()


def _id(text: str, kind: str) -> str:
    return re.search(rf"{kind} #(\d+)", text).group(1)


def _save(**kw) -> str:
    args = {"dish": "miso chicken", "title": "Miso Chicken", "url": f"https://example.test/{uuid.uuid4().hex}"}
    args.update(kw)
    return _id(kr.save_recipe(**args), "Saved recipe")


def _row(table: str, row_id: str) -> dict:
    with kr.get_conn() as conn:
        cur = conn.execute(f"SELECT * FROM {table} WHERE id = %s", (int(row_id),))
        row = cur.fetchone()
        return dict(zip([d.name for d in cur.description], row)) if row else None


def _count(user_id: str) -> tuple[int, int]:
    with kr.get_conn() as conn:
        return conn.execute(
            "SELECT (SELECT count(*) FROM saved_recipes WHERE user_id = %(u)s), "
            "(SELECT count(*) FROM home_cooks WHERE user_id = %(u)s)", {"u": user_id}
        ).fetchone()


# --- Saved recipes ----------------------------------------------------------------

def test_save_and_get_recipe(people):
    with signed_in(people["me"]):
        out = kr.save_recipe("Miso Chicken", title="Sheet-pan miso chicken",
                             url="https://cooking.nytimes.com/recipes/1234-miso-chicken?smid=share",
                             ingredients="miso, chicken thighs", why="weeknight", cuisine="japanese",
                             dish_family="sheet pan", name_zh="味噌鸡", recipe="1. Mix miso.",
                             servings="4", calories="410", protein_g="32.25")
        recipe_id = _id(out, "Saved recipe")
        assert "source: nyt" in out and "serves 4" in out and "410 kcal" in out
        row = _row("saved_recipes", recipe_id)
        assert row["user_id"] == people["me"] and row["url_key"] == "nyt:1234"
        assert (row["dish"], row["name_zh"], row["cuisine"], row["dish_family"]) == \
            ("Miso Chicken", "味噌鸡", "japanese", "sheet pan")
        got = kr.get_saved_recipe(recipe_id)
        assert f"Saved recipe #{recipe_id} (yours)" in got and "1. Mix miso." in got


def test_save_requires_dish_and_title_or_url(people):
    with signed_in(people["me"]):
        assert kr.save_recipe("") == "dish can't be empty."
        assert kr.save_recipe("x") == "Pass title or url (or both)."


def test_same_link_twice_fills_blanks(people):
    with signed_in(people["me"]):
        first = _save(url="https://cooking.nytimes.com/recipes/555-a")
        out = kr.save_recipe("miso chicken", url="http://cooking.nytimes.com/recipes/555-renamed/",
                             why="filled later")
        assert out.startswith("already_saved: true") and f"#{first}" in out
        assert _row("saved_recipes", first)["why"] == "filled later"
        assert _count(people["me"])[0] == 1


def test_url_key_unique_per_user(people):
    url = "https://cooking.nytimes.com/recipes/777-shared"
    with signed_in(people["me"]):
        mine = _save(url=url)
    with signed_in(people["roomie"]):
        out = kr.save_recipe("miso chicken", url=url)
        assert "already_saved" not in out
        theirs = _id(out, "Saved recipe")
    assert mine != theirs
    assert _row("saved_recipes", theirs)["user_id"] == people["roomie"]


def test_update_saved_recipe_fields_and_queue(people):
    with signed_in(people["me"]):
        rid = _save()
        assert "Updated ingredients" in kr.update_saved_recipe(rid, "ingredients", "Miso, Honey")
        assert _row("saved_recipes", rid)["ingredients"] == ["miso", "honey"]
        kr.update_saved_recipe(rid, "cuisine", "japanese")
        assert _row("saved_recipes", rid)["cuisine"] == "japanese"
        kr.update_saved_recipe(rid, "queued", "yes")
        assert _row("saved_recipes", rid)["queued_at"] == kitchen_members.today()
        this_week = kr.list_saved_recipes(queued="true")
        assert f"#{rid}" in this_week and "days_queued: 0" in this_week
        kr.update_saved_recipe(rid, "status", "dropped")
        assert _row("saved_recipes", rid)["queued_at"] is None
        assert "is dropped" in kr.update_saved_recipe(rid, "queued", "yes")
        assert "field must be one of" in kr.update_saved_recipe(rid, "aliases", "x")


def test_update_url_refuses_own_duplicate(people):
    with signed_in(people["me"]):
        a = _save(url="https://example.test/a")
        b = _save(url="https://example.test/b")
        assert kr.update_saved_recipe(b, "url", "https://example.test/a/") == \
            f"That link is already saved as recipe #{a}."


def test_list_saved_recipes_filters(people):
    with signed_in(people["me"]):
        a = _save(dish="bibimbap", cuisine="korean", ingredients="gochujang, rice")
        b = _save(dish="carbonara", cuisine="italian", ingredients="guanciale")
        out = kr.list_saved_recipes(ingredient="Gochujang")
        assert f"#{a}" in out and f"#{b}" not in out
        out = kr.list_saved_recipes(cuisine="ITALIAN")
        assert f"#{b}" in out and "cuisine: italian" in out
        assert "showing 1" in kr.list_saved_recipes(limit="1")
        assert kr.list_saved_recipes(status="cooked") == "No saved recipes match."


# --- Home cooks and links -------------------------------------------------------------

def test_log_home_cook_links_recipe_and_unqueues(people):
    with signed_in(people["me"]):
        rid = _save()
        kr.update_saved_recipe(rid, "queued", "yes")
        out = kr.log_home_cook("miso chicken", rating="4", note="good", saved_recipe_id=rid)
        hid = _id(out, "home cook")
        assert "attempt 1" in out and "marked cooked" in out
        recipe = _row("saved_recipes", rid)
        assert recipe["status"] == "cooked" and recipe["queued_at"] is None
        assert recipe["cooked_home_cook_id"] == int(hid)
        out = kr.delete_home_cook(hid)
        assert out.startswith(f"Deleted home cook #{hid}")
        assert _row("saved_recipes", rid)["status"] == "saved"


def test_log_home_cook_links_by_source_url(people):
    with signed_in(people["me"]):
        rid = _save(url="https://cooking.nytimes.com/recipes/42-x")
        out = kr.log_home_cook("miso chicken", source="https://cooking.nytimes.com/recipes/42")
        assert f"Linked to saved recipe #{rid}" in out


def test_cook_again_keeps_status(people):
    with signed_in(people["me"]):
        rid = _save()
        kr.update_saved_recipe(rid, "status", "cook_again")
        assert "still cook_again" in kr.log_home_cook("miso chicken", saved_recipe_id=rid)


def test_update_home_cook_fields(people):
    with signed_in(people["me"]):
        hid = _id(kr.log_home_cook("pho", cooked_at="2026-11-01"), "home cook")
        assert "rating: 5" in kr.update_home_cook(hid, "rating", "5")
        kr.update_home_cook(hid, "techniques", "simmer, char")
        kr.update_home_cook(hid, "dish_family", "noodle soup")
        row = _row("home_cooks", hid)
        assert row["techniques"] == ["simmer", "char"] and row["dish_family"] == "noodle soup"
        assert "rating must be" in kr.update_home_cook(hid, "rating", "9")
        assert kr.update_home_cook(hid, "dish", " ") == "dish can't be empty."
        kr.update_home_cook(hid, "dish", "beef pho")
        assert _row("home_cooks", hid)["dish"] == "beef pho"
        rid = _save(dish="beef pho")
        kr.update_home_cook(hid, "saved_recipe_id", rid)
        assert _row("saved_recipes", rid)["status"] == "cooked"
        assert "Unlinked" in kr.update_home_cook(hid, "saved_recipe_id", "")
        assert _row("saved_recipes", rid)["status"] == "saved"


def test_attempts_count_by_dish_or_name_zh(people):
    with signed_in(people["me"]):
        kr.log_home_cook("red braised pork", name_zh="红烧肉", cooked_at="2026-10-01", cuisine="chinese")
        out = kr.log_home_cook("红烧肉", cooked_at="2026-10-08")
        assert "attempt 2" in out and "red braised pork (红烧肉)" in out
        # The second entry took the known spelling and filled cuisine.
        row = _row("home_cooks", _id(out, "home cook"))
        assert (row["dish"], row["cuisine"]) == ("red braised pork", "chinese")


# --- Dish names --------------------------------------------------------------------

def test_dish_history_matches_dish_or_name_zh(people):
    with signed_in(people["me"]):
        kr.log_home_cook("Mapo Tofu", name_zh="麻婆豆腐", rating="4", changes="less oil",
                         cooked_at="2026-10-01")
        kr.log_home_cook("mapo tofu", cooked_at="2026-10-10")
        _save(dish="mapo tofu", title="Fuchsia's mapo")
        for query in ("MAPO TOFU", "麻婆豆腐"):
            out = kr.get_dish_history(query)
            assert "attempt 1" in out and "attempt 2" in out and "less oil" in out
            assert "Saved recipes:" in out and "Fuchsia's mapo" in out


def test_dish_history_unknown_lists_similar(people):
    with signed_in(people["me"]):
        kr.log_home_cook("mapo tofu")
        kr.log_home_cook("tofu skin salad")
        out = kr.get_dish_history("mapo tofus")
        assert out.startswith("No dish called 'mapo tofus'") and "mapo tofu" in out
        assert "Similar dish names: (none)" in kr.get_dish_history("zzz")


def test_new_dish_name_lists_similar_names(people):
    with signed_in(people["me"]):
        kr.log_home_cook("chicken adobo")
        out = kr.log_home_cook("chicken adobo rice")
        assert "haven't used before" in out and "chicken adobo" in out
        assert "update_home_cook(id=" in out
        out = kr.save_recipe("chiken adobo", title="Adobo")
        assert "haven't used before" in out and "chicken adobo" in out
        # A name already used gets no hint.
        assert "haven't used before" not in kr.log_home_cook("Chicken Adobo")
        # At most 5 names.
        for i in range(7):
            kr.log_home_cook(f"noodle soup {i}")
        out = kr.log_home_cook("noodle soup")
        assert len(out.split("used: ")[1].split(". If")[0].split(", ")) == 5


# --- Reading: recent, search, explored, families ----------------------------------------

def test_get_recent(people):
    with signed_in(people["me"]):
        kr.log_home_cook("dal", ingredients="lentils")
        rid = _save(dish="dal")
        out = kr.get_recent()
        assert "Home cooking (1)" in out and "[missing: rating, note]" in out
        assert f"saved recipe #{rid}" in out and "[missing: ingredients]" in out
        assert "Saved recipes" not in kr.get_recent(domain="home")
        assert "domain must be" in kr.get_recent(domain="out")


def test_search_experiences(people):
    with signed_in(people["me"]):
        kr.log_home_cook("dal", note="added tamarind", ingredients="red lentils")
        kr.log_home_cook("红烧肉", note="冰糖多一点")
        _save(dish="laksa", title="Curry laksa", why="rainy day")
        assert "1 matches" in kr.search_experiences("tamarind")
        assert "1 matches" in kr.search_experiences("lentil")
        assert "1 matches" in kr.search_experiences("冰糖")
        assert "Curry laksa" in kr.search_experiences("rainy", domain="recipes")
        assert "1 matches" in kr.search_experiences("laksa")  # dish name
        assert kr.search_experiences("nothinglikethis") == "Nothing matches 'nothinglikethis'."


def test_get_explored_and_families(people):
    with signed_in(people["me"]):
        for i, dish in enumerate(("tomato egg", "tomato beef", "tomato tofu")):
            kr.log_home_cook(dish, cuisine="Chinese", dish_family="tomato stir fry",
                             techniques="stir fry", cooked_at=f"2026-10-0{i + 1}")
        kr.log_home_cook("toast")
        _save(dish="tomato shrimp", dish_family="tomato stir fry", title="Shrimp version")
        out = kr.get_explored("cuisine")
        assert "Chinese: home 3 (3 dishes" in out and "(unknown): home 1" in out
        assert "stir fry: home 3" in kr.get_explored("techniques")
        assert "dimension must be" in kr.get_explored("city")
        out = kr.get_family_collections()
        assert "tomato stir fry: 3 attempts, 3 dishes" in out
        assert "planned: tomato shrimp, saved recipe Shrimp version" in out
        assert "1 home cooks have no dish_family" in out


# --- Per person ----------------------------------------------------------------------

def test_roommate_cant_see_mine_by_default_but_can_with_person(people):
    with signed_in(people["me"]):
        rid = _save(dish="secret stew", title="My stew")
        kr.log_home_cook("secret stew", note="mine")
    with signed_in(people["roomie"]):
        assert kr.list_saved_recipes(status="all") == "No saved recipes match."
        assert "Home cooking (0)" in kr.get_recent()
        assert kr.search_experiences("stew") == "Nothing matches 'stew'."
        assert kr.get_dish_history("secret stew").startswith("No dish called")
        for person in (f"kay test {TAG}", f"KAY-{TAG}@example.test"):
            out = kr.list_saved_recipes(person=person)
            assert f"Kay Test {TAG}'s saved recipes" in out and f"#{rid}" in out
        assert f"#{rid}" in kr.get_recent(person=f"Kay Test {TAG}")
        assert "mine" in kr.search_experiences("stew", person=f"kay-{TAG}@example.test")
        assert "attempt 1" in kr.get_dish_history("Secret Stew", person=f"kay test {TAG}")
        got = kr.get_saved_recipe(rid)
        assert f"(Kay Test {TAG}'s)" in got and "My stew" in got


def test_writes_to_someone_elses_rows_are_not_found(people):
    with signed_in(people["me"]):
        rid = _save()
        hid = _id(kr.log_home_cook("miso chicken"), "home cook")
    with signed_in(people["roomie"]):
        assert kr.update_saved_recipe(rid, "note", "hi") == \
            f"There's no saved recipe #{rid}. Call list_saved_recipes to find the id."
        assert kr.update_home_cook(hid, "note", "hi") == \
            f"There's no home cook #{hid}. Call get_recent to find the id."
        assert kr.delete_home_cook(hid) == \
            f"There's no home cook #{hid}. Call get_recent to find the id."
    assert _row("saved_recipes", rid)["note"] is None
    assert _row("home_cooks", hid) is not None


def test_linking_to_someone_elses_recipe_is_refused(people):
    with signed_in(people["me"]):
        rid = _save(url="https://cooking.nytimes.com/recipes/9090-x")
    with signed_in(people["roomie"]):
        refused = f"There's no saved recipe #{rid}. Call list_saved_recipes to find the id."
        assert kr.log_home_cook("miso chicken", saved_recipe_id=rid) == refused
        hid = _id(kr.log_home_cook("miso chicken"), "home cook")
        assert kr.update_home_cook(hid, "saved_recipe_id", rid) == refused
        # A source link to my recipe doesn't link it for them either.
        assert "Linked" not in kr.log_home_cook("miso chicken",
                                                source="https://cooking.nytimes.com/recipes/9090")
    assert _row("saved_recipes", rid)["status"] == "saved"


def test_unknown_person_lists_members(people):
    with signed_in(people["roomie"]):
        out = kr.list_saved_recipes(person="Nobody Here")
        assert out.startswith("There's no member called 'Nobody Here'. Members: ")
        assert f"Kay Test {TAG}" in out and f"Robin Test {TAG}" in out
        # Signed up with Neon Auth but not a member: not readable, not listed.
        out = kr.get_recent(person=f"Olive Test {TAG}")
        assert out.startswith("There's no member called") and f"Olive Test {TAG}" not in out.split("Members: ")[1]


def test_person_is_me_reads_my_own(people):
    with signed_in(people["me"]):
        rid = _save()
        out = kr.list_saved_recipes(person=f"kay test {TAG}")
        assert out.startswith("1 saved recipes") and f"#{rid}" in out


# --- Plans -----------------------------------------------------------------------------

def test_free_member_is_refused_and_nothing_changes(people):
    with signed_in(people["me"]):
        rid = _save()
    before = _count(people["free"]), _row("saved_recipes", rid)
    with signed_in(people["free"]):
        for call in (lambda: kr.save_recipe("x", title="y"),
                     lambda: kr.log_home_cook("x"),
                     lambda: kr.list_saved_recipes(person=f"Kay Test {TAG}"),
                     lambda: kr.get_saved_recipe(rid),
                     lambda: kr.update_saved_recipe(rid, "note", "x"),
                     lambda: kr.get_explored("cuisine")):
            assert call() == kr.PAID_PLAN_MESSAGE
    assert (_count(people["free"]), _row("saved_recipes", rid)) == before


def test_lapsed_plan_counts_as_free(people):
    yesterday = kitchen_members.today() - datetime.timedelta(days=1)
    set_member(people["roomie"], "recipes", yesterday)
    try:
        assert kitchen_members.plan_of(people["roomie"]) == "free"
        with signed_in(people["roomie"]):
            assert kr.get_recent() == kr.PAID_PLAN_MESSAGE
        set_member(people["roomie"], "recipes", kitchen_members.today())
        assert kitchen_members.plan_of(people["roomie"]) == "recipes"
    finally:
        set_member(people["roomie"], "recipes")


def test_non_member_counts_as_free(people):
    assert kitchen_members.plan_of(people["outsider"]) == "free"


def test_no_token_fails_loudly():
    with pytest.raises(RuntimeError, match="no signed-in user"):
        kr.list_saved_recipes()
