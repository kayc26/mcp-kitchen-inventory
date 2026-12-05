# 16. kitchen-inventory: per-person recipes and home cooks (decided 2026-11-20, see ADR-0001 and ADR-0003; plans added 2026-12-04, see ADR-0004)

Save in the repo as docs/agent-tasks/16-per-person-recipes.md. Moves saved recipes, the
"this week" list, and home cooks from food-journal (database kayfoodlab) into kitchen,
owned per person, without a dish catalog (Kay, 2026-11-20). The recipe tools are a
paid plan: only users on the "recipes" plan see them (ADR-0004). Profiles (ADR-0003
decision 7), packaging kitchen as a plugin, and removing these tools from food-journal
are later prompts.

```
You're working on my MCP server "kitchen-inventory", a shared household food inventory
used by Claude as a connector. It's a Python FastMCP server on Render, database neondb
in Neon project my-fridge-inventory. Every MCP request requires sign-in (task 15,
kitchen_auth.py): the verified access token's sub is the user id, and only ids in
ALLOWED_USER_IDS get through. The inventory stays shared and unchanged.
ALLOWED_USER_IDS stays the list of who gets in; this task doesn't move it.

Goal: each person has their own saved recipes, "this week" list, and home cooks in
kitchen. Today these live in my food-journal server (repo ~/CIS7000/food-journal,
database kayfoodlab in the same Neon project). Port them, scope them per person, and
copy my existing rows in as mine. Only users on the "recipes" plan get these tools;
everyone else keeps just the inventory. Read food-journal's server.py for the current tables
and tools before you start; port behavior as it is unless this prompt says otherwise.

Work on a new branch "recipes" from main.

1. Tables in neondb (created idempotently at startup, like items). No dish catalog:
   kitchen has no dishes or dish_aliases table. Each recipe and home cook carries its
   own dish fields instead.
   - saved_recipes, as in food-journal (every column, including recipe text,
     queued_at, nutrition, total_minutes, status with cook_again), except dish_id,
     plus dish TEXT NOT NULL, name_zh, cuisine, dish_family, and user_id TEXT NOT
     NULL. url_key is unique per user (user_id, url_key), not globally.
   - home_cooks, as in food-journal, except dish_id and inspired_by_dine_out_id
     (dine-outs stay in food-journal; no row uses it), plus dish TEXT NOT NULL,
     name_zh, cuisine, dish_family, and user_id TEXT NOT NULL.
   - Indexes for user_id, plus the text-search and ingredient indexes food-journal has.

2. Who the user is: read it from the verified access token (get_access_token().subject),
   never from a tool argument. A helper returns it and fails loudly if there's no
   token (can't happen behind auth; tests cover it).

3. Tools, ported from food-journal with the same names, parameters, and return shapes
   wherever possible, so the skills keep working when they're pointed at kitchen:
   save_recipe, update_saved_recipe, get_saved_recipe, list_saved_recipes,
   log_home_cook, update_home_cook, delete_home_cook, get_dish_history, get_recent,
   search_experiences, get_explored, get_family_collections.
   - No find_dish and no aliases (no catalog). dish, name_zh, cuisine and dish_family
     are plain fields on each recipe or home cook; the aliases parameter goes away,
     and update_* edits that one row's fields, not a shared dish. A dish matches by
     dish or name_zh, case-insensitively. When nothing matches (get_dish_history), or
     when saving or logging a dish name the user hasn't used before, list up to 5 of
     their similar dish names, the way the inventory tools list similar items, so the
     model can reuse an existing name.
   - Home cooking only: drop dine-out, visit, place, city, and meal parts (get_recent
     domain keeps "home" and "recipes"; get_explored drops the city dimension; history
     and search cover home cooks and saved recipes). Docstrings say "the user", not
     "Kay" or "she".
   - Writes always act on the signed-in user's rows. Updating or deleting someone
     else's recipe or home cook answers "not found", the same as a wrong id.
   - Reads default to the signed-in user's rows. Roommates can read each other's
     recipes (ADR-0003 decision 4): list_saved_recipes, get_recent, search_experiences
     and get_dish_history take an optional person, matched case-insensitively against
     the Neon Auth user's name or email (neon_auth."user" in neondb), and only among
     ALLOWED_USER_IDS. An unknown person answers with the names that do exist.
     get_saved_recipe works for any household member's recipe and says whose it is.
     get_explored and get_family_collections cover the signed-in user only.
   - Linking a home cook to a saved recipe updates that recipe's status the way
     food-journal does now (ADR-0003 decision 5: cooking is one record, the home cook).
     Only your own recipes can be linked.

4. Plans (ADR-0004). Two plans: "free" (the 8 inventory tools) and "recipes" (those
   plus the 12 tools above). Claude loads every tool description it's shown into
   every chat, so free users must not be shown the recipe tools at all.
   - Table user_plans in neondb (created idempotently at startup): user_id TEXT
     PRIMARY KEY, plan TEXT NOT NULL CHECK (plan IN ('free', 'recipes')), paid_until
     DATE (NULL = no end date), updated_at. A user with no row is on free. A user is
     on recipes when plan = 'recipes' and paid_until is NULL or on or after today
     (America/New_York, like the inventory). When it lapses, their rows stay.
   - The tool list the server returns (tools/list) depends on the signed-in user's
     plan: free users get only the 8 inventory tools. Use the SDK's own hooks if it
     has them; explain what you chose.
   - Every recipe tool also checks the plan when called. A free user calling one by
     name gets a short message saying the recipe box is a paid plan, and nothing is
     read or written.
   - GET /stats is unchanged: "tools" still counts every registered tool.
   - A script scripts/set_plan.py with --user (a user id, or an email looked up in
     neon_auth."user"), --plan free|recipes, optional --until YYYY-MM-DD,
     --source-url and --dry-run. It prints the user's plan before and after.

5. Copy my data: a script scripts/import_from_kayfoodlab.py with --owner <user id>,
   --source-url and --dry-run. It reads kayfoodlab and writes neondb:
   - all saved recipes (254, 1 on "this week") and home cooks (10), owned by --owner,
     each with its dish's canonical_name as dish, plus name_zh, cuisine and
     dish_family copied from the dish (aliases and dish notes aren't copied),
   - ids remapped, so saved_recipe_id and cooked_home_cook_id links still point to the
     right rows.
   It's safe to run twice (skips rows already copied, matched on a stable key you
   choose and explain). --dry-run prints counts and changes nothing. It doesn't modify
   kayfoodlab. It prints before and after counts so I can compare.

6. README: the new tools, that recipes and home cooks are per person, how roommates
   read each other's, the two plans and how to set one, and how to run the import.
   Update the tool count in the README and keep GET /stats unchanged.

Do not build: profiles or a profile tool, a households table, item owners, editing
another person's recipes, a shared recipe box, name translation or normalization,
roles or admins, payments or Stripe, prices, trials, other plans, gating inventory
tools, moving ALLOWED_USER_IDS into the database, meals or check-ins, dine-outs,
places or lists, a dish catalog or aliases, removing anything from food-journal,
moving kayfoodlab to a new project, packaging kitchen as a plugin or moving skills,
changes to the inventory tools or /stats, or anything else new.

Constraints:
- Never run tests, the import or experiments against the production branch. Use the
  Neon "test" branch (it has a copy of kayfoodlab from 2026-10-26, so its counts are
  lower than production's) for the import dry run and tests.
- Never paste secrets or live URLs into committed files.
- Existing tools and tests keep working.
- Tests: each ported tool's main behavior; a second user can't see my recipes by
  default, can read them with person, and gets "not found" when updating or deleting
  them; linking a home cook to someone else's recipe is refused; url_key uniqueness is
  per user; person matching and the unknown-person message; dish matching by dish or
  name_zh and the similar-names hint; the import on a test copy
  (counts match, links remapped, running twice adds nothing, --dry-run writes nothing).
  Plans: a free user's tool list has only the inventory tools and a recipes user's
  has all 20; a free user calling a recipe tool is refused and nothing changes; a
  lapsed paid_until counts as free; no row counts as free; set_plan.py by id and by
  email, and --dry-run writes nothing.
  Every existing test passes.
- Commit this task file as docs/agent-tasks/16-per-person-recipes.md on recipes.

Rollout, one step at a time. Before each, tell me exactly what will change and wait for
my go:
a. Merge recipes to main and deploy. The new tables are created empty.
b. Run the import with --dry-run against production, show me the counts, then run it
   for real with --owner set to my user id (Render's ALLOWED_USER_IDS has it).
   Then set my plan to recipes with no end date (set_plan.py, dry run first). Every
   other user stays on free.
c. I reconnect the connector so my tool list includes the recipe tools, then check
   from the Claude app: list my saved recipes, my "this week" list, and my
   recent home cooks, and compare with food-journal.
d. Until food-journal's copies of these tools are removed (the next prompt), both
   connectors offer tools with the same names. Tell me which connector to turn off for
   recipes in the meantime so new recipes don't land in the old database.

When done, give me: a summary of changes, full test results, the skill text that still
mentions find_dish or aliases (for the packaging prompt to update), the import's before and
after counts, each rollout step with what happened, and anything you ported differently
from food-journal and why.
```
