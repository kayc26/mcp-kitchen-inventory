"""Sign-in tests (task 15, members since task 16): token verification, the
members allowlist, per-plan tool lists, fail-closed startup, access-log
filter, and the pages.

Uses a locally generated Ed25519 key and a fake JWKS; no real tokens. The MCP
tests call /mcp on the real server app, so they read the database in
DATABASE_URL (a test branch, never production).
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import datetime
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm
from starlette.testclient import TestClient

import kitchen_auth
import kitchen_members
import kitchen_recipes
import server
from conftest import TEST_AUTH_ENV, remove_member, set_member

ISSUER = TEST_AUTH_ENV["AUTH_ISSUER"]
RESOURCE = TEST_AUTH_ENV["AUTH_RESOURCE"]
KEY = Ed25519PrivateKey.generate()
OTHER_KEY = Ed25519PrivateKey.generate()
ROOT = Path(__file__).resolve().parent.parent


class FakeJWKClient:
    """Stands in for PyJWKClient: knows one key id."""

    def get_signing_key_from_jwt(self, token):
        if jwt.get_unverified_header(token).get("kid") != "k1":
            raise jwt.PyJWKClientError("unknown kid")
        return type("SigningKey", (), {"key": KEY.public_key()})()


def _token(key=KEY, kid="k1", drop=(), **overrides) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": [RESOURCE, f"{ISSUER}/oauth2/userinfo"], "sub": "user-allowed",
              "client_id": "https://claude.ai/oauth/claude-code-client-metadata", "scope": "openid",
              "iat": now, "exp": now + 3600}
    claims.update(overrides)
    for k in drop:
        claims.pop(k)
    return jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": kid})


def _verifier() -> kitchen_auth.NeonTokenVerifier:
    return kitchen_auth.NeonTokenVerifier(ISSUER, RESOURCE, "unused", jwk_client=FakeJWKClient())


def _verify(token):
    return asyncio.run(_verifier().verify_token(token))


# --- Verifier -----------------------------------------------------------------

def test_valid_token_accepted():
    result = _verify(_token())
    assert result is not None and result.subject == "user-allowed"


def test_aud_as_single_string_accepted():
    assert _verify(_token(aud=RESOURCE)) is not None


@pytest.mark.parametrize("token", [
    _token(iss="https://ep-other.neonauth.example.test/neondb/auth"),
    _token(iss="https://issuer.test"),                      # the origin alone isn't the issuer
    _token(aud="https://elsewhere.test/mcp"),               # wrong audience, single
    _token(aud=["https://elsewhere.test/mcp", f"{ISSUER}/oauth2/userinfo"]),  # wrong audience, list
    _token(exp=int(time.time()) - 10),                      # expired
    _token(drop=("exp",)),                                  # no expiry
    _token(drop=("sub",)),                                  # missing sub
    _token(sub=""),                                         # empty sub
    _token(key=OTHER_KEY),                                  # bad signature
    _token(kid="k-unknown"),                                # unknown kid
    "not-a-jwt",
], ids=["wrong-iss", "iss-origin-only", "wrong-aud-single", "wrong-aud-list", "expired", "no-exp",
        "missing-sub", "empty-sub", "bad-signature", "unknown-kid", "garbage"])
def test_bad_tokens_rejected(token):
    assert _verify(token) is None


def test_rejection_log_has_no_token(capsys):
    token = _token(key=OTHER_KEY)
    _verify(token)
    out = capsys.readouterr().out
    assert "token_rejected" in out and token not in out


def test_jwks_cached_and_refetched_on_unknown_kid(monkeypatch):
    """The real PyJWKClient: one fetch for repeated tokens, a refetch when a
    token names a key it hasn't seen (key rotation)."""
    jwks = {"keys": [{**OKPAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "kid": "k1"}]}
    calls = []
    client = jwt.PyJWKClient("https://issuer.test/jwks.json", cache_keys=True)
    monkeypatch.setattr(client, "fetch_data", lambda: calls.append(1) or jwks)
    verifier = kitchen_auth.NeonTokenVerifier(ISSUER, RESOURCE, "unused", jwk_client=client)

    assert asyncio.run(verifier.verify_token(_token())) is not None
    assert asyncio.run(verifier.verify_token(_token())) is not None
    assert len(calls) == 1

    jwks["keys"].append({**OKPAlgorithm.to_jwk(OTHER_KEY.public_key(), as_dict=True), "kid": "k2"})
    assert asyncio.run(verifier.verify_token(_token(key=OTHER_KEY, kid="k2"))) is not None
    assert len(calls) == 2


# --- /mcp on the real server app ----------------------------------------------

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0"}}}


TAG = uuid.uuid4().hex[:8]
ALLOWED = f"user-allowed-{TAG}"
ALSO_ALLOWED = f"user-also-allowed-{TAG}"
PAID = f"user-paid-{TAG}"
STRANGER = f"user-stranger-{TAG}"


@pytest.fixture(scope="module")
def client():
    server.mcp._token_verifier.jwk_client = FakeJWKClient()  # fake JWKS for the real verifier
    set_member(ALLOWED)
    set_member(ALSO_ALLOWED)
    set_member(PAID, "recipes")
    # One client for the module: the MCP session manager can only start once per process.
    with TestClient(server.build_app()) as c:
        yield c
    for user_id in (ALLOWED, ALSO_ALLOWED, PAID, STRANGER):
        remove_member(user_id)


@pytest.fixture(autouse=True)
def no_stale_members():
    kitchen_members.clear_cache()


def _bearer(token):
    return {**HEADERS, "Authorization": f"Bearer {token}"}


def _rpc_result(resp) -> dict:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in resp.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])
    return resp.json()


def test_no_token_401_with_metadata_header(client):
    r = client.post("/mcp", json=INIT, headers=HEADERS)
    assert r.status_code == 401
    assert ('resource_metadata="https://kitchen.test/.well-known/oauth-protected-resource/mcp"'
            in r.headers["www-authenticate"])


def test_invalid_token_401(client):
    r = client.post("/mcp", json=INIT, headers=_bearer(_token(key=OTHER_KEY)))
    assert r.status_code == 401


def test_metadata_names_issuer(client):
    body = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert body["resource"] == RESOURCE
    assert [s.rstrip("/") for s in body["authorization_servers"]] == [ISSUER]


def test_valid_token_not_a_member_403(client, capsys):
    r = client.post("/mcp", json=INIT, headers=_bearer(_token(sub=STRANGER)))
    assert r.status_code == 403
    assert r.json()["error"] == "forbidden"
    log = capsys.readouterr().out
    assert '"auth": "not_allowed"' in log and f'"sub": "{STRANGER}"' in log


def _session(client, sub: str) -> dict:
    """Headers for an initialized MCP session as sub."""
    headers = _bearer(_token(sub=sub))
    r = client.post("/mcp", json=INIT, headers=headers)
    assert r.status_code == 200, r.text
    session = {"mcp-session-id": r.headers["mcp-session-id"]} if "mcp-session-id" in r.headers else {}
    headers = {**headers, **session, "mcp-protocol-version": "2025-06-18"}
    r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
    assert r.status_code in (200, 202)
    return headers


def _call(client, headers: dict, method: str, params: dict) -> dict:
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
                    headers=headers)
    assert r.status_code == 200, r.text
    return _rpc_result(r)["result"]


def test_allowed_token_list_inventory_works(client):
    headers = _session(client, ALSO_ALLOWED)
    result = _call(client, headers, "tools/call", {"name": "list_inventory", "arguments": {}})
    assert not result.get("isError"), result
    assert result["content"][0]["text"] == server.list_inventory()


INVENTORY_TOOLS = {"add_item", "remove_item", "use_item", "update_item", "remove_location",
                   "list_inventory", "check_low_stock", "get_expiring"}


def test_free_member_sees_only_inventory_tools(client):
    names = {t["name"] for t in _call(client, _session(client, ALLOWED), "tools/list", {})["tools"]}
    assert names == INVENTORY_TOOLS


def test_recipes_member_sees_all_20_tools(client):
    names = {t["name"] for t in _call(client, _session(client, PAID), "tools/list", {})["tools"]}
    assert names == INVENTORY_TOOLS | kitchen_recipes.tool_names()
    assert len(names) == 20


def test_lapsed_member_sees_only_inventory_tools(client):
    set_member(PAID, "recipes", kitchen_members.today() - datetime.timedelta(days=1))
    try:
        names = {t["name"] for t in _call(client, _session(client, PAID), "tools/list", {})["tools"]}
        assert names == INVENTORY_TOOLS
    finally:
        set_member(PAID, "recipes")


def test_free_member_calling_recipe_tool_by_name_is_refused(client):
    headers = _session(client, ALLOWED)
    result = _call(client, headers, "tools/call",
                   {"name": "save_recipe", "arguments": {"dish": "x", "title": "y"}})
    assert result["content"][0]["text"] == kitchen_recipes.PAID_PLAN_MESSAGE
    with kitchen_members.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM saved_recipes WHERE user_id = %s",
                            (ALLOWED,)).fetchone()[0] == 0


def test_adding_and_removing_a_member_needs_no_restart(client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(kitchen_members, "_clock", lambda: now[0])
    newcomer = f"user-newcomer-{TAG}"
    try:
        assert client.post("/mcp", json=INIT, headers=_bearer(_token(sub=newcomer))).status_code == 403
        with kitchen_members.get_conn() as conn:  # add without touching the cache
            conn.execute("INSERT INTO members (user_id) VALUES (%s)", (newcomer,))
        assert client.post("/mcp", json=INIT, headers=_bearer(_token(sub=newcomer))).status_code == 403
        now[0] += kitchen_members.CACHE_SECONDS + 1
        assert client.post("/mcp", json=INIT, headers=_bearer(_token(sub=newcomer))).status_code == 200

        with kitchen_members.get_conn() as conn:  # remove without touching the cache
            conn.execute("DELETE FROM members WHERE user_id = %s", (newcomer,))
        assert client.post("/mcp", json=INIT, headers=_bearer(_token(sub=newcomer))).status_code == 200
        now[0] += kitchen_members.CACHE_SECONDS + 1
        assert client.post("/mcp", json=INIT, headers=_bearer(_token(sub=newcomer))).status_code == 403
    finally:
        remove_member(newcomer)


def test_database_error_refuses_the_request(client, monkeypatch, capsys):
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(kitchen_members, "get_conn", boom)
    r = client.post("/mcp", json=INIT, headers=_bearer(_token(sub=ALLOWED)))
    assert r.status_code == 503
    assert r.json()["error"] == "temporarily_unavailable"
    assert '"auth": "member_check_failed"' in capsys.readouterr().out


def test_stats_answers_without_token(client):
    r = client.get("/stats")
    assert r.status_code == 200
    assert r.json()["server"] == "kitchen-inventory"


# --- Pages --------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/login", "/consent"])
def test_pages_block_framing(client, path):
    r = client.get(path + "?client_id=x&response_type=code")
    assert r.status_code == 200
    assert r.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert '"/static/neon-auth-client.js"' in r.text
    assert json.dumps(ISSUER) in r.text
    assert "google" not in r.text.lower()


def test_login_page_doesnt_reveal_accounts(client):
    assert "If this email can sign in, a code was sent" in client.get("/login").text


def test_vendored_client_served(client):
    r = client.get("/static/neon-auth-client.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    assert "createAuthClient" in r.text or "neon_auth_session_verifier" in r.text


# --- Access log ---------------------------------------------------------------

def test_access_log_drops_query_strings():
    kitchen_auth.install_access_log_filter()
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/login?client_id=x&sig=SECRET&neon_auth_session_verifier=V", "1.1", 200), None)
    for f in logging.getLogger("uvicorn.access").filters:
        f.filter(record)
    assert record.getMessage() == '1.2.3.4:5 - "GET /login HTTP/1.1" 200'


# --- Fail closed ----------------------------------------------------------------

def _start_server(env_overrides: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in TEST_AUTH_ENV and k != "DATABASE_URL"}
    env.update({k: v for k, v in {**TEST_AUTH_ENV, **env_overrides}.items() if v is not None})
    return subprocess.run([sys.executable, "-c", "import server"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("name", kitchen_auth.REQUIRED_ENV)
@pytest.mark.parametrize("value", [None, "", "  "], ids=["unset", "empty", "blank"])
def test_startup_refuses_without_env_var(name, value):
    result = _start_server({name: value})
    assert result.returncode != 0
    assert "refuses to start" in result.stderr and name in result.stderr


def test_allowed_user_ids_no_longer_required():
    assert "ALLOWED_USER_IDS" not in kitchen_auth.REQUIRED_ENV
    config = kitchen_auth.load_config(TEST_AUTH_ENV)
    assert config.issuer == ISSUER


def test_startup_without_allowed_user_ids():
    """The real server starts (imports, creates tables) with no ALLOWED_USER_IDS."""
    env = {k: v for k, v in os.environ.items() if k != "ALLOWED_USER_IDS"}
    env.update(TEST_AUTH_ENV)
    result = subprocess.run([sys.executable, "-c", "import server"], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
