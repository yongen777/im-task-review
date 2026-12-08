from __future__ import annotations

import io
import json
import os
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Config, KnowledgeBotConfig, format_dt
from app.kb.management import KnowledgeManagement
from app.kb.ocr import (
    OcrProcessingError,
    PdfInspection,
    VisionOcrClient,
    assemble_markdown,
    clean_ocr_markdown,
    normalize_image_to_jpeg,
    target_markdown_filename,
)
from app.kb.ocr_store import (
    OcrJob,
    OcrJobStore,
    cleanup_expired_ocr_jobs,
    ocr_job_dir,
    ocr_tmp_root,
)
from app.kb.pipeline import CachedAnswer
from app.kb.sag import SagClient
from app.kb.storage import KnowledgeBotStore
from app.main import create_apps
from app.state import StateStore

ADMIN = "/api/admin/channel-config/kb"
LOGIN = "SAG 固定联调账号"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _png_bytes(size=(320, 200), mode="RGBA", color=(255, 255, 255, 255)) -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    assert predicate()


@pytest.fixture
def config(tmp_path):
    return Config(
        public_port=9020,
        admin_port=9013,
        public_base_url="http://localhost:9020",
        data_dir=tmp_path,
        app_id="101",
        app_secret="main-secret",
        verify_token="main-token",
        encrypt_key="m" * 32,
        kb=KnowledgeBotConfig(
            enabled=True,
            api_url="http://sag.test:8000",
            sag_user=LOGIN,
            app_id="202",
            app_secret="kb-secret",
            verify_token="kb-token",
            encrypt_key="k" * 32,
            api_base="http://channel.test",
            llm_base_url="https://llm.example.test/compatible-mode/v1",
            llm_model="qwen-plus",
            llm_api_key="sk-llm-secret",
        ),
    )


@pytest.fixture
def store(tmp_path):
    state = StateStore(data_dir=tmp_path)
    yield state
    state.close()


def _managed_sag(config: Config, store: StateStore, monkeypatch, respond):
    @contextmanager
    def _ctx():
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api/v1")
            if (request.method, path) == ("POST", "/auth/login"):
                return httpx.Response(200, json={"access_token": "tok"})
            return respond(request)

        transport = httpx.MockTransport(handler)
        real_init = SagClient.__init__

        def init_with_mock(self, api_url, user, *, http=None):
            real_init(self, api_url, user, http=http or httpx.Client(transport=transport))

        monkeypatch.setattr(SagClient, "__init__", init_with_mock)
        captured: list[KnowledgeManagement] = []
        real_lifespan = KnowledgeManagement.lifespan

        @asynccontextmanager
        async def capture_async(self, app):
            captured.append(self)
            try:
                yield
            finally:
                with self._operations_lock:
                    self._ocr_closing = True
                self._ocr_executor.shutdown(wait=True)

        monkeypatch.setattr(KnowledgeManagement, "lifespan", capture_async)
        password = "Test-Password-2026"
        super_session = store.create_admin_session(store.upsert_admin_user("admin", password))
        _, admin, _, channel = create_apps(config, store)
        try:
            with TestClient(admin) as client:
                client.cookies.set("sid", super_session["sid"])
                headers = {"X-CSRF-Token": super_session["csrf"]}
                yield client, headers, captured[0]
        finally:
            monkeypatch.setattr(KnowledgeManagement, "lifespan", real_lifespan)
            channel.close()

    return _ctx()


def test_ocr_markdown_cleaning_filename_and_image_normalization():
    # 外层围栏剥离与空白页哨兵
    assert clean_ocr_markdown("```markdown\n# 标题\n\n正文\n```") == "# 标题\n\n正文"
    assert clean_ocr_markdown("```md\n```\n# 嵌套\n```\n```") == "# 嵌套"
    assert clean_ocr_markdown("[[BLANK_PAGE]]") == ""
    assert clean_ocr_markdown("  ```\n[[BLANK_PAGE]]\n```  ") == ""
    # 正文内嵌代码块不受影响
    mixed = "# 规则\n\n```text\n示例\n```\n\n补充"
    assert clean_ocr_markdown(mixed) == mixed

    # 选项 1：<原名>.md 与 222 UTF-8 字节上限
    assert target_markdown_filename("2026差旅政策.pdf") == "2026差旅政策.md"
    assert target_markdown_filename("审批流程图.PNG") == "审批流程图.md"
    long_name = "政企知识库红头文件" * 30 + ".pdf"
    converted = target_markdown_filename(long_name)
    assert converted.endswith(".md")
    assert len(converted.encode("utf-8")) <= 222

    # RGBA PNG + 超大分辨率自动缩放到 <= 2048 并转 JPEG
    big_png = _png_bytes(size=(3000, 1500), mode="RGBA", color=(240, 245, 250, 128))
    jpeg = normalize_image_to_jpeg(big_png)
    with Image.open(io.BytesIO(jpeg)) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert max(out.size) == 2048

    # 损坏图片被拒
    with pytest.raises(OcrProcessingError):
        normalize_image_to_jpeg(b"not-a-real-image")

    # 多页拼装自动跳过空白页
    merged = assemble_markdown("扫描件.pdf", [(1, "# 第一章\n内容"), (2, ""), (3, "## 第二章\n细则")], is_pdf=True)
    assert "# 扫描件" in merged
    assert "<!-- page: 1 -->" in merged
    assert "<!-- page: 2 -->" not in merged
    assert "<!-- page: 3 -->" in merged


def test_ocr_settings_env_only_reuse_isolation_and_probe(config, store, monkeypatch):
    from dataclasses import replace

    probed_models: list[tuple[str, str, str]] = []

    def fake_ocr_init(self, base_url, model, api_key="", *, timeout=45.0, max_retries=2, http=None):
        self._test_info = (base_url, model, api_key)

    def fake_ocr_ping(self) -> bool:
        probed_models.append(self._test_info)
        return True

    monkeypatch.setattr(VisionOcrClient, "__init__", fake_ocr_init)
    monkeypatch.setattr(VisionOcrClient, "ping", fake_ocr_ping)
    monkeypatch.setattr("app.kb.settings.ChatLlmClient.ping", lambda _self: True)
    monkeypatch.setattr("app.kb.settings.ZdxlzChannel.get_access_token", lambda _self: "tok")
    monkeypatch.setattr("app.kb.settings.SagClient.sources", lambda _self: [])

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources"):
            return httpx.Response(200, json=[])
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    # 1. .env 只配置 ocr_model + ocr_vl_model，留空 ocr_base_url/ocr_api_key -> 自动复用 llm 端点和密钥
    cfg_reuse = replace(config, kb=replace(config.kb, ocr_model="qwen3.5-ocr", ocr_vl_model="qwen3-vl-plus"))
    with _managed_sag(cfg_reuse, store, monkeypatch, respond) as (client, headers, manager):
        saved = manager.settings.read()
        assert saved.has_ocr and saved.has_ocr_vl
        assert saved.effective_ocr_base_url == "https://llm.example.test/compatible-mode/v1"
        assert saved.effective_ocr_api_key == "sk-llm-secret"

        # 后台 overview 去工程化：仅展示 5 个基础字段，不暴露模型表单，同时透出 ocr_enabled
        overview = client.get(ADMIN).json()
        assert [f["key"] for f in overview["config"]["fields"]] == [
            "app_id", "app_secret", "verify_token", "encrypt_key", "sag_user",
        ]
        assert overview["upload"]["ocr_enabled"] is True
        assert overview["upload"]["ocr_vl_enabled"] is True

        # 测试连接仍完整探测全部 .env 模型
        probe = client.post(ADMIN + "/test", headers=headers, json={"payload": {}})
        assert probe.status_code == 200, probe.text
        assert probe.json()["checks"] == {"zdxlz": True, "sag": True, "llm": True, "ocr": True}
        assert [m for _, m, _ in probed_models] == ["qwen3.5-ocr", "qwen3-vl-plus"]
        assert all(k == "sk-llm-secret" for _, _, k in probed_models)

    # 2. 独立配置 ocr_base_url 时，绝不把 llm_api_key 泄漏给独立 OCR 地址
    cfg_isolated = replace(config.kb, ocr_base_url="https://ocr.internal.test/v1", ocr_model="qwen3.5-ocr", ocr_api_key="")
    assert cfg_isolated.effective_ocr_base_url == "https://ocr.internal.test/v1"
    assert cfg_isolated.effective_ocr_api_key == ""


def test_image_upload_async_ocr_auto_vl_routing_fallback_and_cache_invalidation(config, store, monkeypatch):
    from dataclasses import replace

    sag_docs: dict[str, dict] = {}
    uploaded_payloads: list[tuple[str, str]] = []
    ocr_calls: list[tuple[str, str]] = []

    def fake_recognize(self, jpeg_bytes: bytes, *, mode: str = "ocr") -> str:
        ocr_calls.append((self._model, mode))
        assert len(jpeg_bytes) > 50
        return "```markdown\n1. 提交采购单\n2. 金额大于5万由财务复核\n```"

    monkeypatch.setattr(VisionOcrClient, "recognize_jpeg", fake_recognize)

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            return httpx.Response(200, json=list(sag_docs.values()))
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            raw = request.content.decode("utf-8", errors="ignore")
            fname = "审批流程图.md" if 'filename="审批流程图.md"' in raw else "回退截图.md"
            uploaded_payloads.append((fname, raw))
            doc_id = f"sag-doc-{len(uploaded_payloads)}"
            doc = {
                "id": doc_id, "source_id": "s1", "filename": fname,
                "status": "pending", "chunk_count": 0, "event_count": 0,
                "updated_at": "2026-12-08T09:30:00Z",
            }
            sag_docs[doc_id] = doc
            return httpx.Response(201, json=doc)
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    # 1. 未配 OCR 时上传图片给出明确中文提示
    with _managed_sag(config, store, monkeypatch, respond) as (client, headers, _manager):
        unconfigured = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("审批流程图.png", _png_bytes(), "image/png"))],
        )
        assert unconfigured.status_code == 201
        assert "未启用图片 OCR" in unconfigured.json()["results"][0]["error"]

    # 2. 双模型已配时：无感上传图片（无需传 ocr_mode）自动优先走 qwen3-vl-plus
    cfg_both = replace(config, kb=replace(config.kb, ocr_model="qwen3.5-ocr", ocr_vl_model="qwen3-vl-plus"))
    with _managed_sag(cfg_both, store, monkeypatch, respond) as (client, headers, manager):
        resp = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("审批流程图.png", _png_bytes(), "image/png"))],
        )
        assert resp.status_code == 201, resp.text
        item = resp.json()["results"][0]["document"]
        assert item["id"].startswith("ocr_")
        assert item["status"] == "ocr_pending"
        assert item["ocr"]["target_filename"] == "审批流程图.md"

        _wait_for(lambda: "sag-doc-1" in sag_docs)
        _wait_for(lambda: not manager.ocr_store.list_jobs(manager.engine_key(manager.config()), "s1"))
        assert ocr_calls == [("qwen3-vl-plus", "vl")]
        assert "# 审批流程图" in uploaded_payloads[0][1]
        assert "```markdown" not in uploaded_payloads[0][1]
        job_id = item["id"].removeprefix("ocr_")
        assert not ocr_job_dir(store.data_dir, job_id).exists()

        # 衔接缓存失效：不刷前端页面，SAG 就绪后 reconcile 自动递增 kb_revision
        bot = manager.bot
        assert bot is not None
        rev_before = bot.kb_revision()
        bot._cache.put("采购审批", ["s1"], CachedAnswer(marked_answer="旧答案"), expected_revision=rev_before)
        sag_docs["sag-doc-1"].update(status="ready", chunk_count=4, updated_at="2026-12-08T09:31:00Z")
        manager.reconcile()
        assert bot.kb_revision() > rev_before
        assert bot._cache.get("采购审批", ["s1"]) is None

    # 3. 未配 ocr_vl_model 时：上传图片自动回退 ocr_model（qwen3.5-ocr）
    cfg_ocr_only = replace(config, kb=replace(config.kb, ocr_model="qwen3.5-ocr", ocr_vl_model=""))
    with _managed_sag(cfg_ocr_only, store, monkeypatch, respond) as (client, headers, manager):
        resp2 = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("回退截图.png", _png_bytes(), "image/png"))],
        )
        assert resp2.status_code == 201, resp2.text
        _wait_for(lambda: "sag-doc-2" in sag_docs)
        _wait_for(lambda: not manager.ocr_store.list_jobs(manager.engine_key(manager.config()), "s1"))
        assert ocr_calls[-1] == ("qwen3.5-ocr", "ocr")


def test_pdf_auto_routing_text_direct_vs_scanned_multipage_retry_and_resume(config, store, monkeypatch):
    sag_docs: dict[str, dict] = {}
    sag_uploads: list[str] = []
    ocr_page_calls: list[int] = []
    fail_page2_once = {"flag": True}

    def fake_inspect(pdf_path: Path) -> PdfInspection:
        raw = pdf_path.read_bytes()
        if b"TEXT-PDF" in raw:
            return PdfInspection(page_count=2, text_chars=1200, is_scanned=False, engine="mock")
        if b"HUGE-SCAN" in raw:
            return PdfInspection(page_count=120, text_chars=0, is_scanned=True, engine="mock")
        return PdfInspection(page_count=2, text_chars=0, is_scanned=True, engine="mock")

    def fake_render(pdf_path: Path, page_num: int, work_dir: Path, *, dpi: int = 150) -> bytes:
        # 把页码编码在图片宽高里方便 fake_recognize 识别
        return normalize_image_to_jpeg(_png_bytes(size=(100 + page_num * 10, 100)))

    def fake_recognize(self, jpeg_bytes: bytes, *, mode: str = "ocr") -> str:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            page_no = (img.width - 100) // 10
        ocr_page_calls.append(page_no)
        if page_no == 2 and fail_page2_once["flag"]:
            fail_page2_once["flag"] = False
            raise OcrProcessingError("OCR 模型识别超时，请点击重试")
        return f"## 第{page_no}页条款\n金额上限 {page_no * 100} 元"

    monkeypatch.setattr("app.kb.management.inspect_pdf", fake_inspect)
    monkeypatch.setattr("app.kb.management.render_pdf_page_to_jpeg", fake_render)
    monkeypatch.setattr(VisionOcrClient, "recognize_jpeg", fake_recognize)

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            return httpx.Response(200, json=list(sag_docs.values()))
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            raw = request.content.decode("utf-8", errors="ignore")
            fname = "text.pdf" if 'filename="text.pdf"' in raw else "scan.md"
            sag_uploads.append(fname)
            doc_id = f"sag-{len(sag_uploads)}"
            doc = {"id": doc_id, "source_id": "s1", "filename": fname, "status": "ready", "chunk_count": 3}
            sag_docs[doc_id] = doc
            return httpx.Response(201, json=doc)
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    from dataclasses import replace
    cfg_ocr = replace(config, kb=replace(config.kb, ocr_model="qwen3.5-ocr", ocr_vl_model="qwen3-vl-plus"))
    with _managed_sag(cfg_ocr, store, monkeypatch, respond) as (client, headers, manager):
        # 1. 文字版 PDF 直接推 SAG，0 次 OCR
        r_text = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("text.pdf", b"%PDF-1.4 TEXT-PDF", "application/pdf"))],
        )
        assert r_text.status_code == 201
        assert r_text.json()["results"][0]["document"]["id"] == "sag-1"
        assert sag_uploads == ["text.pdf"]
        assert ocr_page_calls == []

        # 2. 超过页数上限的扫描 PDF 立即拒绝
        r_huge = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("huge.pdf", b"%PDF-1.4 HUGE-SCAN", "application/pdf"))],
        )
        assert r_huge.status_code == 201
        assert "超过单次 OCR 上限" in r_huge.json()["results"][0]["error"]

        # 3. 2 页扫描 PDF：第 2 页失败 -> 列表显示 failed 与明确中文报错 -> 重试解析断点续跑（第 1 页不重复调用）
        r_scan = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("scan.pdf", b"%PDF-1.4 SCAN-2P", "application/pdf"))],
        )
        assert r_scan.status_code == 201
        virtual_id = r_scan.json()["results"][0]["document"]["id"]
        job_id = virtual_id.removeprefix("ocr_")
        engine = manager.engine_key(manager.config())

        _wait_for(lambda: (manager.ocr_store.get(engine, "s1", job_id) or OcrJob(
            job_id, engine, "s1", "admin", "", "", "ocr",
        )).status == "failed")
        failed_job = manager.ocr_store.get(engine, "s1", job_id)
        assert failed_job is not None
        assert "第 2/2 页识别失败" in (failed_job.error or "")
        # 渲染子目录 pages/ 已清理，但原件保留供重试
        assert not (ocr_job_dir(store.data_dir, job_id) / "pages").exists()
        assert (ocr_job_dir(store.data_dir, job_id) / "source.pdf").is_file()

        # 点「重试解析」断点续跑
        calls_before_retry = list(ocr_page_calls)
        retry = client.post(ADMIN + f"/sources/s1/documents/{virtual_id}/reprocess", headers=headers)
        assert retry.status_code == 202, retry.text
        _wait_for(lambda: "scan.md" in sag_uploads)
        _wait_for(lambda: manager.ocr_store.get(engine, "s1", job_id) is None)
        # 如果第 1 页在首次已成功缓存，重试不应重复请求第 1 页
        if 1 in calls_before_retry:
            assert ocr_page_calls.count(1) == 1
        assert not ocr_job_dir(store.data_dir, job_id).exists()


def test_ocr_replace_atomic_handoff_delete_and_retention_cleanup(config, store, monkeypatch):
    sag_docs: dict[str, dict] = {
        "old-1": {
            "id": "old-1", "source_id": "s1", "filename": "旧政策.pdf",
            "status": "ready", "chunk_count": 5, "event_count": 1,
        },
    }
    deleted_docs: list[str] = []
    should_fail = {"flag": False}

    def fake_recognize(self, jpeg_bytes: bytes, *, mode: str = "ocr") -> str:
        if should_fail["flag"]:
            raise OcrProcessingError("测试故意失败")
        return "# 新政策\n替换后内容"

    monkeypatch.setattr(VisionOcrClient, "recognize_jpeg", fake_recognize)

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            return httpx.Response(200, json=list(sag_docs.values()))
        if request.method == "GET" and path.startswith("/sources/s1/documents/"):
            doc_id = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=sag_docs[doc_id])
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            doc = {
                "id": "new-md-1", "source_id": "s1", "filename": "新政策.md",
                "status": "pending", "chunk_count": 0, "event_count": 0,
            }
            sag_docs["new-md-1"] = doc
            return httpx.Response(201, json=doc)
        if (request.method, path) == ("DELETE", "/sources/s1/documents/old-1"):
            deleted_docs.append("old-1")
            sag_docs.pop("old-1", None)
            return httpx.Response(202, json={"id": "del-1", "status": "succeeded"})
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    from dataclasses import replace
    cfg_ocr = replace(config, kb=replace(config.kb, ocr_model="qwen3.5-ocr"))
    with _managed_sag(cfg_ocr, store, monkeypatch, respond) as (client, headers, manager):
        # 1. 替换更新传图片 -> OCR 完成后自动衔接原子替换，新文档就绪后才删旧文档
        rep = client.post(
            ADMIN + "/sources/s1/documents/old-1/replace",
            headers=headers,
            files={"file": ("新政策.png", _png_bytes(), "image/png")},
        )
        assert rep.status_code == 202, rep.text
        _wait_for(lambda: "new-md-1" in sag_docs)
        _wait_for(lambda: not manager.ocr_store.list_jobs(manager.engine_key(manager.config()), "s1"))
        # 新文档还是 pending 时旧文档绝对保留
        assert deleted_docs == []
        sag_docs["new-md-1"].update(status="ready", chunk_count=6)
        manager.reconcile()
        assert deleted_docs == ["old-1"]

        # 2. 失败的 OCR 任务可删除并清理临时文件
        should_fail["flag"] = True
        fail_up = client.post(
            ADMIN + "/sources/s1/documents",
            headers=headers,
            files=[("files", ("坏图.png", _png_bytes(), "image/png"))],
        )
        vid = fail_up.json()["results"][0]["document"]["id"]
        jid = vid.removeprefix("ocr_")
        engine = manager.engine_key(manager.config())
        _wait_for(lambda: (manager.ocr_store.get(engine, "s1", jid) or OcrJob(
            jid, engine, "s1", "admin", "", "", "ocr",
        )).status == "failed")
        del_resp = client.delete(ADMIN + f"/sources/s1/documents/{vid}", headers=headers)
        assert del_resp.status_code == 202
        assert manager.ocr_store.get(engine, "s1", jid) is None
        assert not ocr_job_dir(store.data_dir, jid).exists()

        # 3. 启动中断恢复 + 03:00 过期 OCR 任务与孤儿目录清理
        old_time = format_dt(store.now() - timedelta(days=10))
        ocr_store = OcrJobStore(KnowledgeBotStore(store))
        ocr_store.create(OcrJob(
            job_id="interrupted1", engine_key=engine, source_id="s1", actor="admin",
            orig_filename="a.png", target_filename="a.md", ocr_mode="ocr",
            status="ocr_processing", created_at=old_time, updated_at=old_time,
        ))
        assert ocr_store.fail_interrupted_jobs(engine) == 1
        assert ocr_store.get(engine, "s1", "interrupted1").status == "failed"

        ocr_store.create(OcrJob(
            job_id="expiredjob01", engine_key=engine, source_id="s1", actor="admin",
            orig_filename="old.png", target_filename="old.md", ocr_mode="ocr",
            status="failed", error="旧失败", created_at=old_time, updated_at=old_time,
        ))
        exp_dir = ocr_job_dir(store.data_dir, "expiredjob01")
        exp_dir.mkdir(parents=True, exist_ok=True)
        orphan_dir = ocr_tmp_root(store.data_dir) / "orphan999"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        old_ts = (datetime.now(SHANGHAI) - timedelta(days=10)).timestamp()
        os.utime(orphan_dir, (old_ts, old_ts))

        removed = cleanup_expired_ocr_jobs(store, retain_days=7)
        assert removed >= 2
        assert ocr_store.get(engine, "s1", "expiredjob01") is None
        assert not exp_dir.exists()
        assert not orphan_dir.exists()


def test_ocr_client_rejects_truncated_refused_and_empty_responses():
    jpeg = normalize_image_to_jpeg(_png_bytes())

    def make_client(choice: dict) -> VisionOcrClient:
        transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"choices": [choice]}))
        return VisionOcrClient(
            "https://ocr.test/v1", "qwen3.5-ocr", "sk-test", max_retries=0, http=httpx.Client(transport=transport),
        )

    with make_client({"finish_reason": "length", "message": {"content": "截断正文"}}) as c:
        with pytest.raises(OcrProcessingError, match="截断"):
            c.recognize_jpeg(jpeg)

    with make_client({"finish_reason": "content_filter", "message": {"content": ""}}) as c:
        with pytest.raises(OcrProcessingError, match="拒绝"):
            c.recognize_jpeg(jpeg)

    with make_client({"finish_reason": "stop", "message": {"content": "   "}}) as c:
        with pytest.raises(OcrProcessingError, match="空内容"):
            c.recognize_jpeg(jpeg)

    with make_client({"finish_reason": "stop", "message": {"content": "[[BLANK_PAGE]]"}}) as c:
        assert c.recognize_jpeg(jpeg) == ""


def test_ocr_retry_conflict_guard_uploaded_idempotency_and_engine_mismatch(config, store, monkeypatch):
    sag_uploads = 0
    sag_docs = {
        "old-1": {"id": "old-1", "source_id": "s1", "filename": "旧版.pdf", "status": "ready", "chunk_count": 3},
    }

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal sag_uploads
        path = request.url.path.removeprefix("/api/v1")
        if (request.method, path) == ("POST", "/sources/s1/documents"):
            sag_uploads += 1
            return httpx.Response(201, json={"id": "sag-idempotent", "source_id": "s1", "filename": "x.md", "status": "pending"})
        if (request.method, path) == ("GET", "/sources/s1/documents"):
            return httpx.Response(200, json=list(sag_docs.values()))
        pytest.fail(f"unexpected SAG request: {request.method} {path}")

    from dataclasses import replace
    cfg_ocr = replace(config, kb=replace(config.kb, ocr_model="qwen3.5-ocr"))
    with _managed_sag(cfg_ocr, store, monkeypatch, respond) as (client, headers, manager):
        engine = manager.engine_key(manager.config())
        ocr_store = manager.ocr_store

        # 1. P1-1：旧文档已有活跃替换 B 时，禁止重试失败的旧 OCR 替换 A
        from app.kb.management_store import Operation
        manager.store.save(Operation(engine, "s1", "old-1", "admin", "b.md", "sag-b"), "kb.document.replace")
        ocr_store.create(OcrJob(
            job_id="oldreplace1", engine_key=engine, source_id="s1", actor="admin",
            orig_filename="a.png", target_filename="a.md", ocr_mode="ocr",
            replace_document_id="old-1", status="failed", error="旧失败",
        ))
        old_dir = ocr_job_dir(store.data_dir, "oldreplace1")
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "source.jpg").write_bytes(normalize_image_to_jpeg(_png_bytes()))
        blocked = client.post(ADMIN + "/sources/s1/documents/ocr_oldreplace1/reprocess", headers=headers)
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "KB_REPLACEMENT_PENDING"

        # 2. P1-2：SAG 已上传成功（uploaded_document_id 非空），续跑不再重复调 upload_document
        ocr_store.create(OcrJob(
            job_id="alreadyup01", engine_key=engine, source_id="s1", actor="admin",
            orig_filename="u.png", target_filename="u.md", ocr_mode="ocr",
            uploaded_document_id="sag-already-1", status="failed", error="上次登记中断",
        ))
        resumed = client.post(ADMIN + "/sources/s1/documents/ocr_alreadyup01/reprocess", headers=headers)
        assert resumed.status_code == 202
        _wait_for(lambda: ocr_store.get(engine, "s1", "alreadyup01") is None)
        assert sag_uploads == 0

        # 3. P1-3：任务绑定旧 engine_key 与当前 SAG 端点不一致时拒绝错传
        other_engine = "0" * 64
        ocr_store.create(OcrJob(
            job_id="mismatch001", engine_key=other_engine, source_id="s1", actor="admin",
            orig_filename="m.png", target_filename="m.md", ocr_mode="ocr",
            uploaded_document_id="sag-old", status="ocr_pending",
        ))
        manager._run_ocr_job("mismatch001", other_engine, "s1")
        mismatch_job = ocr_store.get(other_engine, "s1", "mismatch001")
        assert mismatch_job is not None and mismatch_job.status == "failed"
        assert "SAG 接口地址已变更" in (mismatch_job.error or "")

        # 4. P1-7 & P2-4：claim_retry 后清理不会误删，且入队失败回滚回 failed 不卡死 ocr_pending
        old_time = format_dt(store.now() - timedelta(days=10))
        ocr_store.create(OcrJob(
            job_id="racejob0001", engine_key=engine, source_id="s1", actor="admin",
            orig_filename="r.png", target_filename="r.md", ocr_mode="ocr",
            status="failed", error="原始报错", created_at=old_time, updated_at=old_time,
        ))
        r_dir = ocr_job_dir(store.data_dir, "racejob0001")
        r_dir.mkdir(parents=True, exist_ok=True)
        (r_dir / "source.jpg").write_bytes(normalize_image_to_jpeg(_png_bytes()))
        # 模拟停机导致入队失败 -> 必须回滚为 failed 保留原报错
        with manager._operations_lock:
            manager._ocr_closing = True
        try:
            closing_resp = client.post(ADMIN + "/sources/s1/documents/ocr_racejob0001/reprocess", headers=headers)
            assert closing_resp.status_code == 503
            restored = ocr_store.get(engine, "s1", "racejob0001")
            assert restored is not None and restored.status == "failed" and restored.error == "原始报错"
        finally:
            with manager._operations_lock:
                manager._ocr_closing = False
        # 原子抢占成功后，凌晨清理绝不能删除该任务与原件
        claimed = ocr_store.claim_retry(engine, "s1", "racejob0001")
        assert claimed is not None and claimed.status == "ocr_pending"
        cleanup_expired_ocr_jobs(store, retain_days=7)
        assert ocr_store.get(engine, "s1", "racejob0001") is not None
        assert (r_dir / "source.jpg").is_file()

