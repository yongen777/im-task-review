"""扫描版 PDF 与图片 OCR/视觉转 Markdown 预处理管道（通用 OpenAI 视觉兼容）。"""
from __future__ import annotations

import base64
import io
import logging
import math
import random
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from threading import Event

import httpx
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from .pipeline import SafeHttpTransport, _auth_headers

logger = logging.getLogger(__name__)


def _chat_completions_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    return base if base.endswith("/chat/completions") else f"{base}/chat/completions"


def _parse_retry_after(value: str | None) -> float | None:
    """解析 Retry-After 响应头（支持有限非负秒数或未来 HTTP-date）；非法/负数/过期返回 None 回落指数退避。"""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return min(30.0, seconds)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    if seconds == 0:
        return 0.1
    return min(30.0, seconds)


def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """指数退避 + 随机 Jitter；上游提供合法 Retry-After 时优先尊重，最终结果严格钳位 <= 30s。"""
    hint = _parse_retry_after(retry_after)
    if hint is not None:
        return min(30.0, hint + random.uniform(0.0, 0.3))
    base = min(16.0, 1.0 * (2 ** max(0, int(attempt))))
    return min(30.0, base + random.uniform(0.0, 0.5))


def _wait_retry_delay(delay: float, stop_event: Event | None) -> None:
    if stop_event is not None:
        if stop_event.wait(delay):
            raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")
        return
    time.sleep(delay)

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
OCR_MODES = ("ocr", "vl")
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_EDGE = 2048
MAX_SAG_FILENAME_BYTES = 222
PDF_TEXT_MIN_TOTAL_CHARS = 50
PDF_TEXT_MIN_AVG_CHARS = 20
PAGE_OCR_TIMEOUT_SECONDS = 45.0
PAGE_OCR_MAX_RETRIES = 2
BLANK_PAGE_MARKER = "[[BLANK_PAGE]]"
_ALLOWED_PIL_FORMATS = {"PNG", "JPEG", "WEBP"}

_OCR_PROMPT = (
    "请完整、准确地识别图中所有文字、编号、日期和表格，并直接输出结构化 Markdown："
    "标题使用 #/## 层级，表格使用标准 Markdown 表格语法。"
    "严禁编造、猜测或遗漏图中任何数字与条款；不要添加多余说明。"
    f"如果页面为空白或没有任何有效文字，仅输出 {BLANK_PAGE_MARKER}。"
)
_VL_PROMPT = (
    "请将这张文档/政策图片完整转写为结构化 Markdown："
    "保留全部标题层级、正文条款与标准 Markdown 表格；"
    "若包含流程图、架构图或示意图，请将节点、箭头流向和分支条件清晰转写为有序步骤或列表。"
    "严禁编造图中不存在的信息；不要添加多余寒暄。"
    f"如果页面为空白或没有任何有效内容，仅输出 {BLANK_PAGE_MARKER}。"
)

_OUTER_FENCE_RE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)
_PDFINFO_PAGES_RE = re.compile(r"^Pages:\s*(\d+)\s*$", re.MULTILINE)


class OcrProcessingError(RuntimeError):
    """OCR 预处理阶段可展示给管理员的明确中文错误。"""


@dataclass(frozen=True)
class PdfInspection:
    page_count: int
    text_chars: int
    is_scanned: bool
    engine: str


def is_image_filename(filename: str) -> bool:
    return PurePosixPath(filename).suffix.lower() in IMAGE_EXTENSIONS


def is_pdf_filename(filename: str) -> bool:
    return PurePosixPath(filename).suffix.lower() == ".pdf"


def target_markdown_filename(orig_filename: str) -> str:
    """将原文件名转为 <原名>.md，并保证 UTF-8 字节长度满足 SAG 222 字节限制。"""
    cleaned = orig_filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem = PurePosixPath(cleaned).stem.strip() or "document"
    suffix = ".md"
    max_stem_bytes = MAX_SAG_FILENAME_BYTES - len(suffix.encode("utf-8"))
    encoded = stem.encode("utf-8")
    if len(encoded) > max_stem_bytes:
        stem = encoded[:max_stem_bytes].decode("utf-8", errors="ignore").rstrip() or "document"
    return f"{stem}{suffix}"


def clean_ocr_markdown(raw: str) -> str:
    """剥离模型外层 ```markdown 围栏并识别空白页哨兵。"""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    # 最多剥离两层偶发嵌套围栏（仅当整段被围栏包裹时）
    for _ in range(2):
        match = _OUTER_FENCE_RE.match(text)
        if not match:
            break
        text = match.group(1).strip()
    compact = re.sub(r"[\s`*#>-]+", "", text)
    if not compact or compact == BLANK_PAGE_MARKER:
        return ""
    return text


def normalize_image_to_jpeg(raw_bytes: bytes, *, max_edge: int = MAX_IMAGE_EDGE) -> bytes:
    """校验真实图片格式、防解压炸弹（局部校验，不改全局状态）、自动旋正、缩放并转为标准 RGB JPEG。"""
    if not raw_bytes:
        raise OcrProcessingError("图片文件为空，请重新上传")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in _ALLOWED_PIL_FORMATS:
                raise OcrProcessingError("图片格式不受支持或文件已损坏，仅支持 PNG、JPG、JPEG、WEBP")
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise OcrProcessingError("图片分辨率超出处理上限，请压缩后再上传")
            normalized = ImageOps.exif_transpose(img)
            if normalized.mode in ("RGBA", "LA") or (normalized.mode == "P" and "transparency" in normalized.info):
                rgba = normalized.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = normalized.convert("RGB")
            if max(rgb.size) > max_edge:
                rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=88, optimize=True)
            return buf.getvalue()
    except Image.DecompressionBombError:
        raise OcrProcessingError("图片像素过大触发安全保护，请压缩后再上传") from None
    except (UnidentifiedImageError, OSError):
        raise OcrProcessingError("无法读取图片内容，请确认文件未损坏") from None


def pdf_tools_available() -> bool:
    if shutil.which("pdfinfo") and shutil.which("pdftotext") and shutil.which("pdftoppm"):
        return True
    try:
        import fitz  # noqa: F401
        return True
    except ImportError:
        return False


def inspect_pdf(pdf_path: Path) -> PdfInspection | None:
    """快速检测 PDF 页数与可提取文字量，判断是否为扫描版 PDF。工具不可用时返回 None。"""
    if shutil.which("pdfinfo") and shutil.which("pdftotext"):
        try:
            info_res = subprocess.run(
                ["pdfinfo", str(pdf_path)],
                capture_output=True, text=True, timeout=15, check=False, errors="replace",
            )
            if info_res.returncode != 0:
                raise OcrProcessingError("无法读取 PDF 结构信息，请确认文件未加密且未损坏")
            match = _PDFINFO_PAGES_RE.search(info_res.stdout or "")
            if not match:
                raise OcrProcessingError("无法识别 PDF 页数，请确认文件未损坏")
            page_count = int(match.group(1))
            if page_count <= 0:
                raise OcrProcessingError("PDF 不包含有效页面")
            txt_res = subprocess.run(
                ["pdftotext", str(pdf_path), "-"],
                capture_output=True, text=True, timeout=25, check=False, errors="replace",
            )
            text = txt_res.stdout if txt_res.returncode == 0 else ""
            text_chars = len("".join(text.split()))
            is_scanned = not (
                text_chars >= PDF_TEXT_MIN_TOTAL_CHARS
                and (text_chars / page_count) >= PDF_TEXT_MIN_AVG_CHARS
            )
            return PdfInspection(page_count=page_count, text_chars=text_chars, is_scanned=is_scanned, engine="poppler")
        except subprocess.TimeoutExpired:
            raise OcrProcessingError("检测 PDF 内容超时，请检查文件是否过大或损坏") from None
    try:
        import fitz
    except ImportError:
        return None
    try:
        with fitz.open(str(pdf_path)) as doc:
            page_count = len(doc)
            if page_count <= 0:
                raise OcrProcessingError("PDF 不包含有效页面")
            text_chars = sum(len("".join((page.get_text("text") or "").split())) for page in doc)
            is_scanned = not (
                text_chars >= PDF_TEXT_MIN_TOTAL_CHARS
                and (text_chars / page_count) >= PDF_TEXT_MIN_AVG_CHARS
            )
            return PdfInspection(page_count=page_count, text_chars=text_chars, is_scanned=is_scanned, engine="pymupdf")
    except OcrProcessingError:
        raise
    except Exception:
        raise OcrProcessingError("无法读取 PDF 内容，请确认文件未加密且未损坏") from None


def render_pdf_page_to_jpeg(pdf_path: Path, page_num: int, work_dir: Path, *, dpi: int = 150) -> bytes:
    """渲染指定 PDF 单页（1-based）并在渲染前限制最长边像素预算，结束后立即清理临时渲染图。"""
    if shutil.which("pdftoppm"):
        prefix = work_dir / f"p{page_num}"
        try:
            proc = subprocess.run(
                ["pdftoppm", "-png", "-scale-to", str(MAX_IMAGE_EDGE),
                 "-f", str(page_num), "-l", str(page_num), str(pdf_path), str(prefix)],
                capture_output=True, text=True, timeout=30, check=False, errors="replace",
            )
            if proc.returncode != 0:
                raise OcrProcessingError(f"PDF 第 {page_num} 页转图失败，请确认文件未损坏")
            rendered = sorted(work_dir.glob(f"p{page_num}-*.png"))
            if not rendered:
                raise OcrProcessingError(f"PDF 第 {page_num} 页未生成图像")
            raw = rendered[0].read_bytes()
            return normalize_image_to_jpeg(raw)
        except subprocess.TimeoutExpired:
            raise OcrProcessingError(f"PDF 第 {page_num} 页转图超时") from None
        finally:
            for item in work_dir.glob(f"p{page_num}-*.png"):
                try:
                    item.unlink()
                except OSError:
                    pass
    try:
        import fitz
    except ImportError:
        raise OcrProcessingError("服务器未安装 PDF 转图工具（poppler-utils 或 PyMuPDF），无法执行扫描件 OCR") from None
    try:
        with fitz.open(str(pdf_path)) as doc:
            page = doc.load_page(page_num - 1)
            rect = page.rect
            max_pt = max(float(rect.width), float(rect.height), 1.0)
            scale = min(float(dpi) / 72.0, float(MAX_IMAGE_EDGE) / max_pt)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            raw = pix.tobytes("png")
        return normalize_image_to_jpeg(raw)
    except OcrProcessingError:
        raise
    except Exception:
        raise OcrProcessingError(f"PDF 第 {page_num} 页转图失败") from None


def assemble_markdown(orig_filename: str, page_texts: list[tuple[int, str]], *, is_pdf: bool) -> str:
    """将单图或多页 OCR 结果拼装为适合 SAG heading_strict 切分的结构化 Markdown。"""
    cleaned_pages = [
        (page_no, cleaned)
        for page_no, text in sorted(page_texts)
        if (cleaned := clean_ocr_markdown(text))
    ]
    if not cleaned_pages:
        raise OcrProcessingError("未从文件中识别到有效文字内容，请确认图片清晰度或原件是否为纯空白页")
    stem = PurePosixPath(orig_filename.replace("\\", "/").rsplit("/", 1)[-1]).stem.strip() or "文档"
    if not is_pdf or len(cleaned_pages) == 1:
        body = cleaned_pages[0][1]
        if not body.lstrip().startswith("#"):
            return f"# {stem}\n\n{body}\n"
        return f"{body}\n"
    blocks = [f"# {stem}"]
    for page_no, body in cleaned_pages:
        blocks.append(f"<!-- page: {page_no} -->\n\n{body}")
    return "\n\n".join(blocks) + "\n"


def make_probe_jpeg() -> bytes:
    """生成用于连通性测试的极小合成 JPEG 图片（< 3KB）。"""
    img = Image.new("RGB", (180, 64), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([4, 4, 175, 59], outline=(40, 40, 40), width=2)
    draw.text((24, 24), "IMTASK OCR OK", fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class VisionOcrClient:
    """通用 OpenAI 兼容视觉/OCR 模型客户端（SSRF 防护 + 瞬时重试）。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        *,
        timeout: float = PAGE_OCR_TIMEOUT_SECONDS,
        max_retries: int = PAGE_OCR_MAX_RETRIES,
        http: httpx.Client | None = None,
        stop_event: Event | None = None,
    ) -> None:
        self._url = _chat_completions_url(base_url)
        self._model = model.strip()
        self._api_key = api_key.strip()
        self._max_retries = max(0, int(max_retries))
        self._stop_event = stop_event
        self._http = http if http is not None else httpx.Client(
            transport=SafeHttpTransport(trust_env=False),
            timeout=httpx.Timeout(float(timeout), connect=5.0),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            trust_env=False,
            follow_redirects=False,
        )
        self._owns_http = http is None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "VisionOcrClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def recognize_jpeg(self, jpeg_bytes: bytes, *, mode: str = "ocr") -> str:
        prompt = _VL_PROMPT if mode == "vl" else _OCR_PROMPT
        data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": self._model,
            "temperature": 0.0 if mode != "vl" else 0.1,
            "max_tokens": 4096,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": prompt},
                ],
            }],
        }
        headers = _auth_headers(self._api_key)
        last_error: str = "OCR 模型服务暂不可用，请稍后重试"
        for attempt in range(self._max_retries + 1):
            if self._stop_event is not None and self._stop_event.is_set():
                raise OcrProcessingError("服务重启导致 OCR 转换中断，请点击「重试解析」继续处理")
            try:
                response = self._http.post(self._url, headers=headers, json=payload)
                if response.status_code in {429, 500, 502, 503, 504}:
                    last_error = (
                        "OCR 模型触发频率限制，请稍后重试"
                        if response.status_code == 429
                        else f"OCR 模型服务暂时异常（HTTP {response.status_code}）"
                    )
                    if attempt < self._max_retries:
                        _wait_retry_delay(_retry_delay(attempt, response.headers.get("Retry-After")), self._stop_event)
                        continue
                    raise OcrProcessingError(last_error)
                if response.status_code in {401, 403}:
                    raise OcrProcessingError("OCR 模型鉴权失败，请检查机器人配置中的 API Key 与接口地址")
                if response.status_code == 404:
                    raise OcrProcessingError("OCR 接口地址或模型名称不存在，请检查机器人配置")
                if response.status_code >= 400:
                    raise OcrProcessingError(f"OCR 模型拒绝了识别请求（HTTP {response.status_code}）")
                data = response.json()
                choices = data.get("choices") or []
                if not choices:
                    raise OcrProcessingError("OCR 模型未返回识别内容")
                choice = choices[0]
                finish_reason = str(choice.get("finish_reason") or "").strip().lower()
                if finish_reason == "length":
                    raise OcrProcessingError("OCR 单页识别内容过长被截断，请拆分页面或压缩后再重试")
                if finish_reason in {"content_filter", "refusal"}:
                    raise OcrProcessingError("OCR 模型拒绝识别该页面内容，请检查原件后重试")
                message = choice.get("message") or {}
                if message.get("refusal"):
                    raise OcrProcessingError("OCR 模型拒绝识别该页面内容，请检查原件后重试")
                raw_content = message.get("content")
                if isinstance(raw_content, list):
                    text = "".join(
                        part.get("text", "") for part in raw_content
                        if isinstance(part, dict) and part.get("type") == "text"
                    )
                elif isinstance(raw_content, str):
                    text = raw_content
                else:
                    text = ""
                if not text.strip():
                    raise OcrProcessingError("OCR 模型返回空内容，请点击重试")
                return clean_ocr_markdown(text)
            except OcrProcessingError:
                raise
            except httpx.TimeoutException:
                last_error = "OCR 模型识别超时，请点击重试"
                if attempt < self._max_retries:
                    _wait_retry_delay(_retry_delay(attempt), self._stop_event)
                    continue
                raise OcrProcessingError(last_error) from None
            except httpx.HTTPError:
                last_error = "连接 OCR 模型服务失败，请检查网络与接口地址"
                if attempt < self._max_retries:
                    _wait_retry_delay(_retry_delay(attempt), self._stop_event)
                    continue
                raise OcrProcessingError(last_error) from None
            except (ValueError, KeyError, TypeError):
                raise OcrProcessingError("OCR 模型返回格式异常，请确认接口兼容 OpenAI 视觉格式") from None
        raise OcrProcessingError(last_error)

    def ping(self) -> bool:
        try:
            text = self.recognize_jpeg(make_probe_jpeg(), mode="ocr")
            return bool(text)
        except Exception:
            return False
