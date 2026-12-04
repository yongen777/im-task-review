from datetime import timedelta
import time
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from app import state as state_module
from app.api import admin as admin_api
from app.api.events import create_events_router
from app.api.wecom_callback import create_wecom_router
from app.config import Config, format_dt
from app.main import create_apps
from app.scheduler import FakeNotifier
from test_20261117_manual_mark_submitted import NOW, PERIOD, PHONE, PNG, ctx
from test_wecom_callback import AES_KEY, CORPID, TOKEN, _encrypt, _post_body, _sign, _text_plain


def login(client, username="admin", password="Admin@2026", **kwargs):
    return client.post("/api/admin/login", json={"username": username, "password": password}, **kwargs)


@pytest.mark.parametrize(("mode", "scheme", "peer", "proto", "secure"), [
    ("0", "https", "192.0.2.10", "https", False),
    ("1", "http", "192.0.2.11", "", True),
    ("auto", "http", "192.0.2.10", "https", True),
    ("auto", "http", "192.0.2.11", "https", False),
    ("auto", "http", "192.0.2.10", "", False),
    ("auto", "https", "192.0.2.11", "", True),
])
def test_cookie_modes(ctx, monkeypatch, mode, scheme, peer, proto, secure):
    _, _, _, admin, *_ = ctx
    monkeypatch.setenv("IMT_COOKIE_SECURE", mode)
    monkeypatch.setenv("IMT_TRUSTED_PROXIES", "192.0.2.10")
    with TestClient(admin.app, base_url=f"{scheme}://testserver", client=(peer, 12345)) as client:
        response = login(client, headers={"X-Forwarded-Proto": proto})
    assert response.status_code == 200
    assert ("secure" in response.headers["set-cookie"].lower().split("; ")) is secure


def test_password_change_rotates_and_revokes(ctx):
    store, _, _, admin, owner, *_ = ctx
    old_sid = owner.cookies["sid"]
    old_csrf = owner.headers["X-CSRF-Token"]
    other = store.create_admin_session(owner.get("/api/admin/me").json()["id"])
    response = owner.post("/api/admin/change-password", json={
        "old_password": "Sub@2026Ready", "new_password": "SessionRotate@2026",
    })
    assert response.status_code == 200
    assert owner.cookies["sid"] != old_sid
    new_csrf = response.json()["csrf_token"]
    assert new_csrf != old_csrf
    assert store.get_admin_session(old_sid) is None
    assert store.get_admin_session(other["sid"]) is None
    assert admin.get("/api/admin/me").status_code == 200
    assert owner.get("/api/admin/me").json()["csrf_token"] == new_csrf
    assert owner.post("/api/admin/logout").status_code == 403
    assert owner.post("/api/admin/logout", headers={"X-CSRF-Token": new_csrf}).status_code == 200


def test_unassume_and_assumed_logout_revoke_sessions(ctx, monkeypatch):
    store, _, _, admin, owner, *_ = ctx
    owner_id = owner.get("/api/admin/me").json()["id"]
    monkeypatch.setenv("IMT_COOKIE_SECURE", "auto")
    parent = admin.cookies["sid"]
    parent_csrf = admin.headers["X-CSRF-Token"]
    path = f"/api/admin/accounts/{owner_id}/assume"
    with TestClient(admin.app, base_url="https://testserver") as client:
        client.cookies.set("sid", parent, domain="testserver.local", path="/")
        assumed = client.post(path, headers={"X-CSRF-Token": parent_csrf})
        assert assumed.status_code == 200
        assert "secure" in assumed.headers["set-cookie"].lower().split("; ")
        child = client.cookies["sid"]
        back = client.post("/api/admin/accounts/unassume", headers={"X-CSRF-Token": assumed.json()["csrf_token"]})
        assert back.status_code == 200
        assert "secure" in back.headers["set-cookie"].lower().split("; ")
        assert client.cookies["sid"] == parent
        assert store.get_admin_session(child) is None
        assert client.get("/api/admin/me").json()["csrf_token"] == parent_csrf

    sibling = store.create_admin_session(owner_id, parent_sid=parent)
    assumed = admin.post(path)
    child = admin.cookies["sid"]
    assert admin.post("/api/admin/logout", headers={"X-CSRF-Token": assumed.json()["csrf_token"]}).status_code == 200
    for sid in (parent, child, sibling["sid"]):
        assert store.get_admin_session(sid) is None


def test_idle_timeout_deletes_inactive_session(ctx, monkeypatch):
    store, _, _, _, owner, *_ = ctx
    sid = owner.cookies["sid"]
    monkeypatch.setenv("IMT_SESSION_IDLE_MINUTES", "30")
    monkeypatch.setattr(store, "_now_fn", lambda: NOW + timedelta(minutes=30))
    assert store.get_admin_session(sid)["last_seen"] == format_dt(store.now())
    monkeypatch.setattr(store, "_now_fn", lambda: NOW + timedelta(minutes=60, seconds=1))
    assert owner.get("/api/admin/me").status_code == 401
    monkeypatch.setenv("IMT_SESSION_IDLE_MINUTES", "0")
    assert store.get_admin_session(sid) is None


def test_idle_timeout_disabled_by_default(ctx, monkeypatch):
    store, _, _, _, owner, *_ = ctx
    monkeypatch.delenv("IMT_SESSION_IDLE_MINUTES", raising=False)
    monkeypatch.setattr(store, "_now_fn", lambda: NOW + timedelta(days=2))
    assert owner.get("/api/admin/me").status_code == 200


def test_login_lock_is_case_insensitive_and_uses_trusted_ip(ctx, monkeypatch):
    _, _, _, admin, *_ = ctx
    monkeypatch.setattr(admin_api, "_LOGIN_FAILURES", {})
    monkeypatch.setenv("IMT_LOGIN_MAX_FAILS", "5")
    monkeypatch.setenv("IMT_TRUSTED_PROXIES", "192.0.2.10")
    with TestClient(admin.app, client=("192.0.2.10", 12345)) as client:
        first = {"X-Forwarded-For": "192.0.2.11"}
        second = {"X-Forwarded-For": "192.0.2.12"}
        for name in ("Admin", " ADMIN ", "admin", "Admin", "ADMIN"):
            assert login(client, name, "wrong", headers=first).status_code == 401
        assert login(client, headers=first).status_code == 429
        assert login(client, headers=second).status_code == 200


def test_unknown_login_uses_password_kdf(ctx, monkeypatch):
    store, *_ = ctx
    pbkdf2 = Mock(wraps=state_module.hashlib.pbkdf2_hmac)
    monkeypatch.setattr(state_module.hashlib, "pbkdf2_hmac", pbkdf2)
    assert store.verify_admin_credentials("unknown_test_account", "test-password") is None
    pbkdf2.assert_called_once()
    assert pbkdf2.call_args.args[3] == 260_000


def test_like_filters_treat_wildcards_as_literals(ctx):
    store, _, _, _, owner, _, template, _ = ctx
    literal = store.ensure_instance(template["template_id"], PHONE, r"甲%_\乙", None,
                                    "custom%_#1", PERIOD + " 18:00:00")
    store.ensure_instance(template["template_id"], PHONE, "甲XY乙", None,
                          "customXY#1", PERIOD + " 18:00:00")
    for params in ({"q": "%_\\"}, {"period_key": "custom%_"}):
        response = owner.get("/api/admin/instances", params=params)
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["items"]] == [literal["id"]]
    for query in ("%", "_"):
        response = owner.get("/api/admin/instances", params={"period_key": query})
        assert response.status_code == 200 and response.json()["items"] == []


def test_upload_auth_and_length_are_checked_before_parsing(ctx, monkeypatch):
    store, _, _, _, owner, _, template, instance = ctx
    form = Mock(side_effect=AssertionError("提前解析了上传表单"))
    monkeypatch.setattr(Request, "form", form)
    url = "/api/h5/task/upload"
    token = store.issue_h5_token(PHONE, template["template_id"], PERIOD, instance["id"])
    assert owner.post(url, data={"token": token}, files={"file": ("test.png", PNG)}).status_code == 401
    assert owner.post(url, headers={"X-H5-Token": "invalid"}).status_code == 401
    too_large = str(25 * 1024 * 1024)
    assert owner.post(url, params={"token": token}, headers={"Content-Length": too_large}).status_code == 413
    form.assert_not_called()


@pytest.mark.parametrize("transport", ["header", "bearer", "query"])
def test_upload_accepts_out_of_band_token(ctx, transport):
    store, _, _, _, owner, _, template, instance = ctx
    token = store.issue_h5_token(PHONE, template["template_id"], PERIOD, instance["id"])
    kwargs = {
        "header": {"headers": {"X-H5-Token": token}},
        "bearer": {"headers": {"Authorization": f"Bearer {token}"}},
        "query": {"params": {"token": token}},
    }[transport]
    response = owner.post("/api/h5/task/upload", files={"file": ("test.png", PNG, "image/png")}, **kwargs)
    assert response.status_code == 200, response.text


def test_callback_time_window_and_body_limits(ctx):
    store, _, notifier, *_ = ctx
    app = FastAPI()
    app.include_router(create_wecom_router(store, notifier, token=TOKEN, aes_key=AES_KEY, corpid=CORPID))
    app.include_router(create_events_router(store, None, "http://test", notifier))
    now = int(time.time())
    with TestClient(app) as client:
        for stamp in (str(now - 301), str(now + 301), "invalid"):
            echo = _encrypt("fixture-echo")
            ciphertext = _encrypt(_text_plain("fixture", msg_id="900001"))
            nonce = "fixture-nonce"
            params = {"timestamp": stamp, "nonce": nonce}
            assert client.get("/api/wecom/callback", params={
                **params, "echostr": echo, "msg_signature": _sign(stamp, nonce, echo),
            }).status_code == 401
            assert client.post("/api/wecom/callback", params={
                **params, "msg_signature": _sign(stamp, nonce, ciphertext),
            }, content=_post_body(ciphertext)).status_code == 401
        for route in ("/api/wecom/callback", "/api/app-events"):
            params = {"timestamp": str(now)}
            limit = 512 * 1024
            assert client.post(route, params=params, content=b"x" * (limit + 1)).status_code == 413
            chunks = iter((b"x" * limit, b"x"))
            assert client.post(route, params=params, content=chunks).status_code == 413
    assert not notifier.sent_messages


@pytest.mark.parametrize("purpose", ["notice_receipt", "adhoc_submit"])
def test_short_token_expiry_is_applied_to_new_and_existing_tokens(ctx, purpose):
    store, _, _, _, _, _, template, instance = ctx
    raw = store.issue_h5_token(PHONE, template["template_id"], PERIOD, instance["id"], purpose=purpose)
    token = store.get_h5_token(raw)
    expected = format_dt(NOW + timedelta(hours=168))
    with store.lock, store.conn:
        select = "SELECT expires_at FROM h5_token WHERE token_id=?"
        assert store.conn.execute(select, (token["token_id"],)).fetchone()["expires_at"] == expected
        store.conn.execute("UPDATE h5_token SET expires_at=? WHERE token_id=?",
                           (format_dt(NOW + timedelta(days=30)), token["token_id"]))
    assert store.get_h5_token(raw)["expires_at"] == expected


def test_dual_app_security_headers(ctx, tmp_path):
    store, _, _, authenticated, *_ = ctx
    cfg = Config(public_port=9020, admin_port=9013, public_base_url="http://test", data_dir=tmp_path)
    public, admin, *_ = create_apps(config=cfg, state=store, notifier=FakeNotifier(), manage_kb_lifespan=False)
    @admin.get("/api/admin/header-test-cache")
    def existing_cache_header():
        return PlainTextResponse("fixture", headers={"Cache-Control": "no-store"})

    @public.get("/header-test-error")
    def unhandled_error():
        raise RuntimeError("fixture")

    admin_client = TestClient(admin)
    public_client = TestClient(public, raise_server_exceptions=False)
    admin_response = admin_client.get("/api/admin/me")
    public_response = public_client.get("/h5/task")
    assert admin_response.status_code == 401
    assert public_response.status_code == 200
    admin_client.cookies.update(authenticated.cookies)
    explicit_cache = admin_client.get("/api/admin/header-test-cache")
    assert explicit_cache.status_code == 200 and explicit_cache.headers["cache-control"] == "no-store"
    error_response = public_client.get("/header-test-error")
    assert error_response.status_code == 500
    for response in (admin_response, public_response, error_response, explicit_cache):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
    assert admin_response.headers["x-frame-options"] == "DENY"
    assert admin_response.headers["cache-control"] == "private, no-store"
    assert "x-frame-options" not in public_response.headers
