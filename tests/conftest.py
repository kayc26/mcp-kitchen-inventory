"""Test-wide auth settings and helpers.

The server refuses to start without the auth settings, so they're set before
any test imports `server`. Fake values: tests that verify tokens use a
locally generated key and a fake JWKS (see test_auth.py); nothing here
reaches a real issuer. ALLOWED_USER_IDS is unset: members come from the
members table, and tests add and remove their own.

Tests write to DATABASE_URL: the Neon test branch, never production.
"""
import contextlib
import os
import uuid

TEST_AUTH_ENV = {
    "AUTH_ISSUER": "https://issuer.test/neondb/auth",
    "AUTH_RESOURCE": "https://kitchen.test/mcp",
    "AUTH_JWKS_URL": "https://issuer.test/neondb/auth/.well-known/jwks.json",
}
os.environ.update(TEST_AUTH_ENV)
os.environ.pop("ALLOWED_USER_IDS", None)


@contextlib.contextmanager
def signed_in(user_id: str):
    """Run tool functions as if user_id's verified token were on the request."""
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    token = AccessToken(token="test", client_id="test", scopes=[], subject=user_id)
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        yield
    finally:
        auth_context_var.reset(reset)


def set_member(user_id: str, plan: str = "free", paid_until=None) -> None:
    import kitchen_members
    with kitchen_members.get_conn() as conn:
        kitchen_members.init_schema(conn)
        conn.execute(
            "INSERT INTO members (user_id, plan, paid_until) VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET plan = EXCLUDED.plan, "
            "paid_until = EXCLUDED.paid_until, updated_at = now()",
            (user_id, plan, paid_until),
        )
    kitchen_members.clear_cache()


def remove_member(user_id: str) -> None:
    import kitchen_members
    with kitchen_members.get_conn() as conn:
        conn.execute("DELETE FROM members WHERE user_id = %s", (user_id,))
    kitchen_members.clear_cache()


class NeonAuthUsers:
    """Rows in neon_auth."user" for tests. On a branch without Neon Auth (the
    test branch was copied before it was set up), creates a minimal table
    and drops it again afterwards."""

    def __init__(self):
        import kitchen_members
        self.conn_factory = kitchen_members.get_conn
        self.ids: list[str] = []
        with self.conn_factory() as conn:
            exists = conn.execute("SELECT to_regclass('neon_auth.\"user\"')").fetchone()[0]
            self.created = exists is None
            if self.created:
                conn.execute("CREATE SCHEMA IF NOT EXISTS neon_auth")
                conn.execute('CREATE TABLE neon_auth."user" (id uuid PRIMARY KEY, '
                             'name text NOT NULL, email text NOT NULL)')
            self.columns = {r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'neon_auth' AND table_name = 'user'").fetchall()}

    def add(self, name: str, email: str) -> str:
        user_id = str(uuid.uuid4())
        values = {"id": user_id, "name": name, "email": email}
        if "emailVerified" in self.columns:
            values["emailVerified"] = True
        for col in ("createdAt", "updatedAt"):
            if col in self.columns:
                values[col] = "now"
        cols = ", ".join(f'"{c}"' for c in values)
        with self.conn_factory() as conn:
            conn.execute(f'INSERT INTO neon_auth."user" ({cols}) VALUES ({", ".join(["%s"] * len(values))})',
                         tuple(values.values()))
        self.ids.append(user_id)
        return user_id

    def cleanup(self) -> None:
        with self.conn_factory() as conn:
            if self.created:
                conn.execute('DROP TABLE IF EXISTS neon_auth."user"')
                conn.execute("DROP SCHEMA IF EXISTS neon_auth")
            elif self.ids:
                conn.execute('DELETE FROM neon_auth."user" WHERE id::text = ANY(%s)', (self.ids,))
