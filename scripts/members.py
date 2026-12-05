"""Manage who may use kitchen-inventory and on which plan (task 16).

    uv run scripts/members.py list       --source-url "$DATABASE_URL"
    uv run scripts/members.py add        --source-url ... --user <id or email> [--plan free|recipes] [--until YYYY-MM-DD]
    uv run scripts/members.py set-plan   --source-url ... --user <id or email> --plan free|recipes [--until YYYY-MM-DD]
    uv run scripts/members.py remove     --source-url ... --user <id or email>

--source-url is the connection string of the server's database (neondb).
--user takes a Neon Auth user id, or an email looked up in neon_auth."user":
a new person signs in once (and is told they're not allowed), then can be
added by email. set-plan without --until clears the end date (no end).
remove deletes only the members row; their recipes and home cooks stay.
--dry-run shows what would change and writes nothing. The server sees a
change within 30 seconds, no restart needed.
"""
import argparse
import datetime
import pathlib
import sys

import psycopg

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import kitchen_members  # noqa: E402


def _row(conn, user_id: str) -> str:
    row = conn.execute(
        "SELECT user_id, plan, paid_until, added_at, updated_at FROM members WHERE user_id = %s",
        (user_id,),
    ).fetchone()
    if row is None:
        return "(no members row)"
    member = kitchen_members.Member(row[0], row[1], row[2])
    return (f"user_id={row[0]} plan={row[1]} paid_until={row[2] or 'none'} "
            f"effective={member.effective_plan()} added_at={row[3]:%Y-%m-%d} "
            f"updated_at={row[4]:%Y-%m-%d %H:%M}")


def _date(s: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--until must be YYYY-MM-DD, got {s!r}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("list", "add", "set-plan", "remove"))
    parser.add_argument("--source-url", required=True, help="connection string of the server's database")
    parser.add_argument("--user", help="Neon Auth user id, or an email")
    parser.add_argument("--plan", choices=kitchen_members.PLANS)
    parser.add_argument("--until", type=_date, help="last paid day, YYYY-MM-DD (default: no end)")
    parser.add_argument("--dry-run", action="store_true", help="show the change, write nothing")
    args = parser.parse_args(argv)

    if args.command != "list" and not args.user:
        parser.error(f"{args.command} needs --user")
    if args.command == "set-plan" and not args.plan:
        parser.error("set-plan needs --plan free|recipes")
    if args.command == "remove" and (args.plan or args.until):
        parser.error("remove takes no --plan or --until")

    with psycopg.connect(args.source_url) as conn:
        kitchen_members.init_schema(conn)
        if args.command == "list":
            people = (
                'LEFT JOIN neon_auth."user" u ON u.id::text = m.user_id'
                if kitchen_members.has_neon_auth(conn)
                else "LEFT JOIN (SELECT NULL::text AS id, NULL AS name, NULL AS email) u ON false"
            )
            rows = conn.execute(
                f"""
                SELECT m.user_id, m.plan, m.paid_until, coalesce(u.name, ''), coalesce(u.email, '')
                FROM members m {people}
                ORDER BY m.added_at, m.user_id
                """
            ).fetchall()
            for user_id, plan, until, name, email in rows:
                effective = kitchen_members.Member(user_id, plan, until).effective_plan()
                print(f"{user_id}  {plan:<7}  until={until or 'none':<10}  effective={effective:<7}  "
                      f"{name} <{email}>".rstrip(" <>"))
            print(f"{len(rows)} members")
            return 0

        user_id = kitchen_members.resolve_user(conn, args.user)
        if user_id is None:
            print(f"No Neon Auth user has the email {args.user!r}. They need to sign in once first.",
                  file=sys.stderr)
            return 1
        before = _row(conn, user_id)
        print(f"before: {before}")
        exists = before != "(no members row)"

        if args.command == "add":
            if exists:
                print("Already a member; use set-plan to change the plan. Nothing changed.", file=sys.stderr)
                return 1
            conn.execute(
                "INSERT INTO members (user_id, plan, paid_until) VALUES (%s, %s, %s)",
                (user_id, args.plan or "free", args.until),
            )
        elif args.command == "set-plan":
            if not exists:
                print("Not a member; use add first. Nothing changed.", file=sys.stderr)
                return 1
            conn.execute(
                "UPDATE members SET plan = %s, paid_until = %s, updated_at = now() WHERE user_id = %s",
                (args.plan, args.until, user_id),
            )
        elif args.command == "remove":
            if not exists:
                print("Not a member. Nothing changed.", file=sys.stderr)
                return 1
            conn.execute("DELETE FROM members WHERE user_id = %s", (user_id,))

        print(f"after:  {_row(conn, user_id)}")
        if args.dry_run:
            conn.rollback()
            print("dry run: nothing was written.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
