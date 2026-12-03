import base64
import io
import logging
import re
import socket
from dataclasses import replace
from threading import RLock
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_test_helpers import post_verified_admin
from app.api.admin import _check_path_ownership, create_admin_router, register_admin_guard
from app.api.h5 import create_h5_router
from app.channels.zdxlz import ZdxlzChannel
from app.config import Config
from app.kb.settings import KnowledgeSettings, _ProbeTransport, valid_api_url
from app.main import SensitiveLogFilter, setup_logging
from app.state import BizError, generate_initial_password, validate_new_password, verify_password
from test_20261117_manual_mark_submitted import PERIOD, PHONE, PNG, ctx


def _config(data_dir):
    return Config(public_port=9020, admin_port=9013, public_base_url="http://imtask.test", data_dir=data_dir)


def assert_initial_password(password):
    assert len(password) >= 12
    assert re.search("[A-Z]", password)
    assert re.search("[a-z]", password)
    assert re.search("[0-9]", password)
    assert re.search("[^A-Za-z0-9]", password)
    assert not set(password) & set("0O1lI")


def test_random_password_and_one_time_account_responses(ctx):
    store, _, _, admin, *_ = ctx
    assert_initial_password(generate_initial_password(4))
    first = post_verified_admin(admin, {"username": "hardening_new"})
    second = post_verified_admin(admin, {"username": "hardening_other"})
    assert first.status_code == second.status_code == 200
    initial = first.json()["initial_password"]
    account = first.json()["account"]
    assert first.headers["cache-control"] == "no-store"
    assert "initial_password" not in account
    assert_initial_password(initial)
    assert_initial_password(second.json()["initial_password"])
    assert initial != second.json()["initial_password"]
    assert verify_password(initial, store.get_admin_by_id(account["id"])["pwd_hash"])

    session = store.create_admin_session(account["id"])
    reset = admin.post(f"/api/admin/accounts/{account['id']}/reset-password")
    assert reset.status_code == 200
    assert reset.headers["cache-control"] == "no-store"
    replacement = reset.json()["initial_password"]
    assert_initial_password(replacement)
    assert replacement != initial
    assert not store.get_admin_session(session["sid"])
    current_hash = store.get_admin_by_id(account["id"])["pwd_hash"]
    assert verify_password(replacement, current_hash)
    assert not verify_password(initial, current_hash)
    listing = admin.get("/api/admin/accounts")
    assert {"initial_password", "default_password"}.isdisjoint(listing.json())
    assert all("initial_password" not in item for item in listing.json()["items"])
    assert replacement not in listing.text
    assert replacement not in str(store.list_audit_logs())


def test_password_reuse_and_length_checked_by_api(ctx):
    store, _, _, _, owner, *_ = ctx
    password = "Sub@2026Ready"
    for invalid in (password, "lettersOnly", "Short7", "Ab2" + "x" * 126):
        response = owner.post("/api/admin/change-password", json={
            "old_password": password, "new_password": invalid,
        })
        assert response.status_code == 400
        assert response.json()["code"] == "VALIDATION_FAILED"
    assert validate_new_password("A1" + "x" * 126) is None
    current = store.get_admin_by_username("manual_owner")
    assert verify_password(password, current["pwd_hash"])
    assert owner.post("/api/admin/change-password", json={
        "old_password": password, "new_password": "Hardening2026!",
    }).status_code == 200


def test_log_redacts_propagated_messages_arguments_and_exceptions(tmp_path):
    root = logging.getLogger()
    handler_filters = {handler: handler.filters[:] for handler in root.handlers}
    filters = root.filters[:]
    levels = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root.addHandler(handler)
    try:
        setup_logging(_config(tmp_path))
        assert any(isinstance(filt, SensitiveLogFilter) for filt in root.filters)
        assert all(logging.getLogger(name).level == logging.WARNING for name in levels)
        child = logging.getLogger("imtask.security_regression")
        child.warning("request https://gateway.test/?corpsecret=%s&access_token=%s&apikey=%s&other=visible",
                      "hidden-one", "hidden-two", "hidden-three")
        try:
            raise ValueError("https://gateway.test/?token=hidden-four")
        except ValueError:
            child.exception("gateway failed client_secret=%(value)s", {"value": "hidden-five"})
        log = stream.getvalue()
        assert "hidden-" not in log
        assert "other=visible" in log
        for key in ("corpsecret", "access_token", "apikey", "client_secret", "token"):
            assert f"{key}=***" in log
    finally:
        root.removeHandler(handler)
        root.filters[:] = filters
        for existing_handler, original_filters in handler_filters.items():
            existing_handler.filters[:] = original_filters
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)


def make_notice(store, owner_id, name, image_path):
    return store.create_template({
        "name": name, "kind": "notice", "period": "day", "role_ids": [],
        "notice_times": ["10:00"], "text_tpl": "素材测试", "attach_image_path": image_path,
    }, owner_id=owner_id)


def test_notice_attachment_boundary_and_template_purge(ctx):
    store, scheduler, _, _, _, _, base, _ = ctx
    owner_id = base["owner_id"]
    uploads = store.data_dir / "uploads"
    uploads.mkdir()
    protected = uploads / "historical.png"
    protected.write_bytes(PNG)
    store.create_upload_ref(ref="foreign-file", phone=PHONE, template_id=base["template_id"],
                            file_name=protected.name, mime="image/png", size=len(PNG), rel_path=protected.name)
    for invalid in ("uploads/historical.png", "dashboards/secret.png", "notice_attach/file.pdf"):
        with pytest.raises(BizError, match=" notice_attach "):
            make_notice(store, owner_id, "拒绝外部素材", invalid)

    assets = store.data_dir / "notice_attach"
    assets.mkdir()
    image = assets / "shared.gif"
    image.write_bytes(b"GIF89a")
    first = make_notice(store, owner_id, "共用素材甲", "notice_attach/shared.gif")
    second = make_notice(store, owner_id, "共用素材乙", "notice_attach/shared.gif")
    assert store.delete_template(first["template_id"], uploads_dir=uploads)["deleted"]["attachments_removed"] == 0
    assert image.is_file()
    assert store.delete_template(second["template_id"], uploads_dir=uploads)["deleted"]["attachments_removed"] == 1
    assert not image.exists()

    legacy = make_notice(store, owner_id, "历史模板", None)
    with store.lock, store.conn:
        store.conn.execute("UPDATE task_template SET attach_image_path = ? WHERE template_id = ?",
                           (protected.name, legacy["template_id"]))
        store.conn.commit()
    assert list(scheduler._notice_images({**legacy, "attach_image_path": "uploads/historical.png"},
                                         PERIOD, 0, store.now_str(), {})) == []
    assert store.delete_template(legacy["template_id"], uploads_dir=uploads)["deleted"]["attachments_removed"] == 0
    assert protected.read_bytes() == PNG
    assert store.get_upload_ref("foreign-file") is not None


def test_data_snapshot_requires_existing_owned_template(ctx):
    store, _, _, _, owner, sub, template, _ = ctx
    _, outsider = sub("snapshot_outsider")
    path = "/api/admin/data-snapshots"
    payload = {"source_key": template["template_id"], "period_key": PERIOD, "values": {"qty": 1}}
    assert owner.post(path, json=payload).status_code == 200
    assert outsider.post(path, json={**payload, "values": {"qty": 2}}).status_code == 403
    assert owner.post(path, json={**payload, "source_key": "missing_template"}).status_code == 404
    assert store.get_data_snapshot_values(template["template_id"], PERIOD) == {"qty": "1"}


def test_upload_download_requires_owner_and_confines_disk_path(ctx):
    store, _, _, admin, owner, sub, template, _ = ctx
    other_id, outsider = sub("upload_outsider")
    other_role = store.create_role("上传隔离组", owner_id=other_id)["role_id"]
    store.add_role_member(other_role, PHONE, "测试成员", owner_id=other_id)
    uploads = store.data_dir / "uploads"
    uploads.mkdir()
    (uploads / "example.png").write_bytes(PNG)
    (store.data_dir / "outside.png").write_bytes(PNG)
    for ref, rel in (("own-file", "example.png"), ("out-of-scope-file", "../outside.png")):
        store.create_upload_ref(ref=ref, phone=PHONE, template_id=template["template_id"],
                                file_name="test\r\nname.png", mime="image/png", size=len(PNG), rel_path=rel)
    path = "/api/admin/uploads/"
    assert outsider.get(path + "own-file").status_code == 404
    assert owner.get(path + "out-of-scope-file").status_code == 404
    for client in (owner, admin):
        response = client.get(path + "own-file")
        assert response.status_code == 200
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "private, no-store"
        assert "testname.png" in response.headers["content-disposition"]
        assert "%0D" not in response.headers["content-disposition"]
        assert "%0A" not in response.headers["content-disposition"]


def test_member_roles_are_filtered_by_owner_and_platform(ctx):
    store, _, _, admin, owner, sub, template, _ = ctx
    other_id, _ = sub("roles_outsider")
    own_id = template["owner_id"]
    foreign = store.create_role("其它管理员角色", owner_id=other_id)["role_id"]
    wecom = store.create_role("其它平台角色", platform="wecom", owner_id=own_id)["role_id"]
    store.add_role_member(foreign, PHONE, "测试成员", owner_id=other_id)
    store.add_role_member(wecom, PHONE, "测试成员", owner_id=own_id)
    store.update_admin_account(own_id, allowed_platforms=["zdxlz"])
    path = f"/api/admin/members/{PHONE}/roles"
    assert {item["role_id"] for item in owner.get(path).json()["items"]} == set(template["role_ids"])
    assert {item["role_id"] for item in admin.get(path).json()["items"]} == {*template["role_ids"], foreign, wecom}


def test_template_asset_download_requires_owner_and_image(ctx):
    store, _, _, admin, owner, sub, template, _ = ctx
    _, outsider = sub("asset_outsider")
    path = "/api/admin/template-assets"
    upload = owner.post(path, json={"filename": "sample.png", "content_base64": base64.b64encode(PNG).decode()})
    assert upload.status_code == 200
    rel = upload.json()["path"]
    name = rel.split("/")[-1]
    assert owner.get(f"{path}/{name}").content == PNG
    assert outsider.get(f"{path}/{name}").status_code == 404
    assert admin.get(f"{path}/{name}").content == PNG
    claim = outsider.post("/api/admin/templates", json={
        "name": "素材越权校验", "kind": "notice", "period": "day", "role_ids": [],
        "notice_times": ["10:00"], "text_tpl": "素材校验", "attach_image_path": rel,
    })
    assert claim.status_code == 404

    with store.lock, store.conn:
        store.conn.execute("UPDATE task_template SET attach_image_path = ? WHERE template_id = ?",
                           (rel, template["template_id"]))
        store.conn.execute("DELETE FROM admin_audit WHERE target_id = ? AND action = 'template.asset_upload'", (name,))
        store.conn.commit()
    assert owner.get(f"{path}/{name}").status_code == 200
    assert outsider.get(f"{path}/{name}").status_code == 404
    (store.data_dir / "notice_attach" / "invalid.html").write_text("test")
    assert admin.get(path + "/invalid.html").status_code == 404


def test_ownership_check_fails_closed():
    class FailedConnection:
        def execute(self, *_args):
            raise RuntimeError("test DB outage")

    state = SimpleNamespace(lock=RLock(), conn=FailedConnection())
    response = _check_path_ownership(state, {"id": 42, "role_level": "sub_admin"}, "/api/admin/roles/r_test")
    assert response.status_code == 503
    assert b"OWNERSHIP_CHECK_FAILED" in response.body


def test_portal_instances_reject_signed_id_and_direct_review(ctx):
    store, _, _, _, owner, _, _, instance = ctx
    instance_id = instance["id"]
    with store.lock, store.conn:
        store.conn.execute("UPDATE task_instance SET template_id = ?, status = 'submitted' WHERE id = ?",
                           ("pt_test", instance_id))
        store.conn.commit()
    response = owner.post(f"/api/admin/instances/+{instance_id}/review", json={"action": "approve"})
    assert response.status_code == 403
    assert response.json()["code"] == "PORTAL_READONLY"
    with pytest.raises(BizError) as error:
        store.review_instance(instance_id, "approve", "manual_owner")
    assert error.value.code == "PORTAL_READONLY"
    assert store.get_instance(instance_id)["status"] == "submitted"


@pytest.mark.parametrize("url", [
    "http://169.254.70.12", "http://[fe80::12]", "http://[::ffff:169.254.70.12]",
    "http://metadata.google.internal.", "https://user:password@gateway.test",
])
def test_kb_rejects_unsafe_api_urls(url):
    assert not valid_api_url(url)
    assert valid_api_url("http://127.0.0.1:8000")
    assert valid_api_url("https://10.0.0.5:8443")


def test_kb_probe_cannot_reuse_saved_credentials_for_a_new_destination(ctx, monkeypatch):
    store, *_ = ctx
    config = _config(store.data_dir)
    config = replace(config, kb=replace(
        config.kb, api_base="https://original.test", app_secret="stored-test-secret",
        api_url="http://127.0.0.1:8000", sag_user="stored-test-user",
    ))
    with httpx.Client() as http:
        settings = KnowledgeSettings(store, config, ZdxlzChannel(config, http_client=http))
        monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: pytest.fail("探测前应拒绝"))
        with pytest.raises(ValueError, match="须重新填写 AppSecret"):
            settings.probe({"api_base": "https://different.test", "app_secret": " "})
        with pytest.raises(ValueError, match="须重新填写 SAG 固定登录名"):
            settings.probe({"api_url": "http://different.test"})


def test_kb_probe_uses_validated_dns_addresses(monkeypatch):
    resolved = [("10.0.0.5", 443)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", address) for address in resolved
    ])
    seen = []

    def request_stub(_self, request):
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", request_stub)
    with _ProbeTransport(trust_env=False) as transport:
        request = httpx.Request("GET", "https://sag.test/sources")
        assert transport.handle_request(request).status_code == 200
        assert request.url.host == "sag.test"
        assert seen == [("10.0.0.5", "sag.test", "sag.test")]
        resolved.append(("169.254.1.2", 443))
        with pytest.raises(ValueError, match="目标地址不可用"):
            transport.handle_request(request)
        assert len(seen) == 1


def test_kb_probe_does_not_follow_redirects(ctx, monkeypatch):
    store, *_ = ctx
    config = _config(store.data_dir)
    config = replace(config, kb=replace(
        config.kb, app_id="probe-app", app_secret="probe-secret", verify_token="probe-verify",
        encrypt_key="probe-encrypt", api_base="https://gateway.test", api_url="http://sag.test",
        sag_user="probe-user",
    ))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
    ])
    seen = []

    def redirect_stub(_self, request):
        seen.append(request.headers["host"])
        return httpx.Response(307, headers={"Location": "https://moved.test"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", redirect_stub)
    with httpx.Client() as http:
        settings = KnowledgeSettings(store, config, ZdxlzChannel(config, http_client=http))
        assert settings.probe({}) == {"zdxlz": False, "sag": False}
    assert seen == ["gateway.test", "sag.test"]


def test_legacy_h5_bind_is_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("IMT_ENABLE_LEGACY_H5_BIND", raising=False)
    app = FastAPI()
    app.include_router(create_h5_router(state=object(), uploads_dir=tmp_path))
    with TestClient(app) as client:
        for method, path in (
            ("GET", "/h5/bind"), ("POST", "/api/h5/bind"),
            ("GET", "/api/h5/bind/status"), ("GET", "/api/h5/departments"),
        ):
            response = client.request(method, path)
            assert response.status_code == 404
            assert response.json()["code"] == "LEGACY_BIND_DISABLED"


@pytest.mark.parametrize("ready", [True, False])
def test_wecom_probe_does_not_start_a_second_bridge(ctx, monkeypatch, ready):
    from app.channels import wecom_aibot

    store, _, notifier, *_ = ctx

    class Bridge:
        def __init__(self):
            self.bot_id = "aib_test"

        def is_ready(self):
            return ready

    live = Bridge()

    def reject_second_bridge(*_args, **_kwargs):
        pytest.fail("正在使用的企微机器人不应创建另一条长连接")

    monkeypatch.setattr(Bridge, "__init__", reject_second_bridge)
    monkeypatch.setattr(wecom_aibot, "AibotBridge", Bridge)
    app = FastAPI()
    app.state.config = _config(store.data_dir)
    register_admin_guard(app, store)
    app.include_router(create_admin_router(store, notifier=notifier, notifiers={
        "zdxlz": notifier, "wecom": SimpleNamespace(bridge=live),
    }))
    session = store.create_admin_session(store.get_admin_by_username("admin")["id"])
    with TestClient(app) as client:
        client.cookies.set("sid", session["sid"])
        response = client.post("/api/admin/channel-config/test", headers={"X-CSRF-Token": session["csrf"]}, json={
            "channel": "wecom_aibot", "payload": {"bot_id": "aib_test", "bot_secret": "fake-test-secret"},
        })
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is ready
