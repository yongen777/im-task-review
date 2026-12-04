from html import escape

import pytest
from fastapi.testclient import TestClient

from app.api.h5 import load_h5_html
from app.channels.zdxlz_contacts import ZdxlzContacts
from app.config import Config
from app.main import create_apps
from scripts.dev_preview import make_app


@pytest.fixture(autouse=True)
def clear_branding_env(monkeypatch):
    for name in ("BRAND_NAME", "BRAND_SUBTITLE", "BOT_NAME", "BRAND_LOGO_URL", "EXPORT_WATERMARK"):
        monkeypatch.delenv(f"IMT_{name}", raising=False)


def test_public_branding_on_both_ports(tmp_path, monkeypatch):
    cfg = Config(9020, 9013, "http://localhost:9020", data_dir=tmp_path)
    public_app, admin_app, store, _ = create_apps(cfg)
    try:
        clients = [TestClient(app) for app in (public_app, admin_app)]
        path = "/api/public/branding"
        expected = {
            "ok": True,
            "brand_name": "IMTask",
            "brand_subtitle": "办公任务调度平台",
            "bot_name": "任务助手",
            "logo_url": "",
            "export_watermark": "IMTask 任务数据统计",
            "enabled_platforms": ["zdxlz"],
            "features": {"knowledge_bot": False},
        }
        for client in clients:
            response = client.get(path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == expected
            assert all(word not in response.text for word in ("德阳", "春促"))

        monkeypatch.setenv("IMT_BRAND_NAME", "示例品牌")
        monkeypatch.setenv("IMT_BRAND_SUBTITLE", "团队任务平台")
        monkeypatch.setenv("IMT_BOT_NAME", "示例机器人")
        monkeypatch.setenv("IMT_BRAND_LOGO_URL", "/assets/example.png")
        for client in clients:
            assert client.get(path).json() == expected | {
                "brand_name": "示例品牌",
                "brand_subtitle": "团队任务平台",
                "bot_name": "示例机器人",
                "logo_url": "/assets/example.png",
                "export_watermark": "示例品牌 任务数据统计",
            }
        monkeypatch.setenv("IMT_EXPORT_WATERMARK", "示例导出水印")
        monkeypatch.setenv("IMT_BRAND_LOGO_URL", "https://example.org/logo.png")
        for client in clients:
            assert client.get(path).json()["export_watermark"] == "示例导出水印"
            assert client.get(path).json()["logo_url"] == "https://example.org/logo.png"
        for unsafe in ("javascript:alert(1)", "//example.org/logo.png", "/\\example.org/logo.png", "https:///logo.png"):
            monkeypatch.setenv("IMT_BRAND_LOGO_URL", unsafe)
            assert all(client.get(path).json()["logo_url"] == "" for client in clients)

        public = clients[0]
        monkeypatch.setenv("IMT_ENABLE_LEGACY_H5_BIND", "0")
        assert public.get("/h5/bind").status_code == 404
        monkeypatch.setenv("IMT_ENABLE_LEGACY_H5_BIND", "1")
        for page in ("task", "portal", "portal-create", "notice-receipt", "bind"):
            response = public.get(f"/h5/{page}")
            assert response.status_code == 200
            assert "no-store" in response.headers["cache-control"]
            assert "<title>示例品牌</title>" in response.text
            if page != "bind":
                assert "示例机器人" in response.text

        preview = TestClient(make_app(store, admin_app.state.scheduler, None, "unused"),
                             base_url="http://127.0.0.1")
        assert preview.get(path).json()["brand_name"] == "示例品牌"
        response = preview.get("/h5/portal")
        assert response.status_code == 200
        assert "<title>示例品牌</title>" in response.text
        assert "checkPreviewUpdate" in response.text
    finally:
        store.close()


def test_config_from_env_reads_branding(tmp_path, monkeypatch):
    monkeypatch.setenv("IMT_PUBLIC_PORT", "9020")
    monkeypatch.setenv("IMT_ADMIN_PORT", "9013")
    monkeypatch.setenv("IMT_PUBLIC_BASE_URL", "http://localhost:9020")
    monkeypatch.setenv("IMT_BRAND_NAME", "示例品牌")
    monkeypatch.setenv("IMT_BRAND_SUBTITLE", "团队协作")
    monkeypatch.setenv("IMT_BOT_NAME", "协作助手")
    monkeypatch.setenv("IMT_BRAND_LOGO_URL", "javascript:alert(1)")
    monkeypatch.setenv("IMT_EXPORT_WATERMARK", "示例水印")
    cfg = Config.from_env(tmp_path / "missing.env")
    assert (cfg.brand_name, cfg.brand_subtitle, cfg.bot_name) == ("示例品牌", "团队协作", "协作助手")
    assert cfg.brand_logo_url == ""
    assert cfg.export_watermark == "示例水印"


@pytest.mark.parametrize("name", ["portal", "portal-create", "task", "notice-receipt", "bind", "image"])
def test_h5_renders_escaped_branding(name, monkeypatch):
    brand = "品牌 </title><script>alert(1)</script>"
    bot = '助手 "\'&</script><img src=x onerror=alert(1)>'
    monkeypatch.setenv("IMT_BRAND_NAME", brand)
    monkeypatch.setenv("IMT_BOT_NAME", bot)
    page = load_h5_html(f"{name}.html")
    assert f"<title>{escape(brand)}</title>" in page
    if name not in {"bind", "image"}:
        assert escape(bot) in page
    assert brand not in page and bot not in page
    assert "{{BRAND_NAME}}" not in page and "{{BOT_NAME}}" not in page


def test_zdxlz_department_preference_is_opt_in(monkeypatch):
    monkeypatch.delenv("IMT_ORG_PREFER_DEPT_KEYWORD", raising=False)
    first = {"name": "第一部门", "full_name": "示例公司|第一部门"}
    primary = {"name": "主部门", "is_primary": True}
    regional = {"name": "区域部门", "full_name": "中国电信德阳分公司|区域部门"}
    user = {"union_id": "demo", "user_departments": [first, regional, primary]}
    assert ZdxlzContacts._pick_user(user)["department"] == "主部门"
    assert ZdxlzContacts._pick_user(user | {"user_departments": [first, regional]})["department"] == "第一部门"
    monkeypatch.setenv("IMT_ORG_PREFER_DEPT_KEYWORD", "区域部门")
    assert ZdxlzContacts._pick_user(user)["department"] == "区域部门"
