"""DeepSeek's synchronous PDF OCR endpoint. Keep the original PDF for rendering."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import fitz
import requests

from retainpdf_base.events import emit_stage_progress
from retainpdf_base.io import save_json_atomic
from retainpdf_base.upstream import tag_upstream
from retainpdf_pipeline.foundation.shared.job_dirs import job_dirs_from_explicit_args
from retainpdf_pipeline.ocr.document_schema import DOCUMENT_SCHEMA_REPORT_FILE_NAME
from retainpdf_pipeline.ocr.document_schema import adapt_path_to_document_v1_with_report
from retainpdf_pipeline.ocr.document_schema.finalize import finalize_normalized_document
from retainpdf_pipeline.ocr.document_schema.providers import PROVIDER_GENERIC_FLAT_OCR
from retainpdf_pipeline.ocr.ocr_provider.glm_ocr_driver import prepare_source_pdf
from retainpdf_pipeline.ocr.ocr_provider.types import OcrProviderResult

_ENDPOINT = "https://api.deepseek.com/v1/tools/ocr"
_REGION = re.compile(
    r"<[｜|]ref[｜|]>(.*?)<[｜|]/ref[｜|]>\s*"
    r"<[｜|](?:box|det)[｜|]>(.*?)<[｜|]/(?:box|det)[｜|]>", re.S
)
_LABELS = {
    "title": "heading", "标题": "heading", "heading": "heading", "section_title": "heading",
    "text": "body", "正文": "body", "paragraph": "body", "header": "header",
    "footer": "footer", "page_number": "page_number", "footnote": "footnote",
    "image": "image", "figure": "image", "图片": "image", "图像": "image",
    "table": "table", "表格": "table", "formula": "formula", "equation": "formula",
    "公式": "formula", "display_formula": "formula",
}


def _recognize(source: Path, key: str) -> dict:
    for attempt in range(3):
        try:
            with source.open("rb") as pdf:
                response = requests.post(
                    _ENDPOINT, headers={"Authorization": f"Bearer {key}"},
                    files={"file": ("document.pdf", pdf, "application/pdf")},
                    data={"purpose": "rich_layout_recognition"},
                    timeout=(15, 200), allow_redirects=False,
                )
        except requests.RequestException:
            raise RuntimeError("DeepSeek OCR 网络错误或超时，请检查任务后重试") from None
        # Only retry explicit rejections. A lost response may already have been billed.
        status = response.status_code
        if status in (429, 503) and attempt < 2:
            time.sleep(2 ** attempt)
            continue
        if status != 200:
            hint = {401: "API Key 无效", 402: "余额不足", 413: "文件过大",
                    429: "并发请求过多", 503: "服务繁忙"}.get(status, "识别请求失败")
            error = RuntimeError(f"DeepSeek OCR HTTP {status}：{hint}")
            raise tag_upstream(error, provider="deepseek_ocr", http_status=status, code=str(status))
        try:
            result = response.json()
        except ValueError:
            raise RuntimeError("DeepSeek OCR 返回了无效 JSON") from None
        if not isinstance(result, dict) or "error" in result:
            raise RuntimeError("DeepSeek OCR 识别失败，请检查 PDF 是否加密或尝试拆分文件")
        return result
    raise RuntimeError("DeepSeek OCR 服务繁忙")


def _blocks(text: str, page: int) -> list[dict]:
    regions = list(_REGION.finditer(text))
    if not text.strip():
        return []
    if not regions or text[:regions[0].start()].strip():
        raise RuntimeError(f"DeepSeek OCR 第 {page} 页缺少完整的版面坐标")
    blocks = []
    for i, region in enumerate(regions):
        label, raw = region.groups()
        end = regions[i + 1].start() if i + 1 < len(regions) else len(text)
        content = text[region.end():end].strip()
        role = _LABELS.get(label.strip().lower(), "body")
        kind = role if role in ("image", "table", "formula") else "text"
        try:
            boxes = json.loads(raw)
            if not isinstance(boxes, list) or not boxes:
                raise ValueError
            for box in boxes:
                if not isinstance(box, list) or len(box) != 4 or not all(type(v) in (int, float) for v in box):
                    raise ValueError
                x, y, right, bottom = box
                if not (0 <= x < right <= 1000 and 0 <= y < bottom <= 1000):
                    raise ValueError
        except ValueError:
            raise RuntimeError(f"DeepSeek OCR 第 {page} 页坐标无效") from None
        if kind == "text" and not content:
            # List containers precede their items. Running headers/footers can be logos.
            if label.strip().lower() == "list":
                continue
            if role in ("header", "footer"):
                kind = role = "image"
            else:
                raise RuntimeError(f"DeepSeek OCR 第 {page} 页文本块为空")
        # Several rectangles can refer to the same text. Emit its content once.
        xs, ys, rights, bottoms = zip(*boxes)
        blocks.append({"type": kind, "sub_type": role, "text": content,
                       "bbox": [min(xs), min(ys), max(rights), max(bottoms)]})
    return blocks


def _flat_payload(result: dict, count: int) -> dict:
    pages = result.get("pages")
    if not isinstance(pages, list) or len(pages) != count or result.get("page_count") != count:
        raise RuntimeError("DeepSeek OCR 返回页数与 PDF 不符")
    output = []
    for index, page in enumerate(pages):
        if not isinstance(page, dict) or page.get("index") != index:
            raise RuntimeError("DeepSeek OCR 页码缺失或顺序异常")
        if page.get("finish_reason") != "stop" or not isinstance(page.get("text"), str):
            raise RuntimeError(f"DeepSeek OCR 第 {index + 1} 页识别不完整，请拆分后重试")
        output.append({"page": index + 1, "width": 1000, "height": 1000,
                       "blocks": _blocks(page["text"], index + 1)})
    return {"provider": PROVIDER_GENERIC_FLAT_OCR, "pages": output}


def run_deepseek_ocr_to_job_dir(args: SimpleNamespace) -> OcrProviderResult:
    dirs = job_dirs_from_explicit_args(args)
    source = prepare_source_pdf(args, dirs.source_dir)
    key = str(args.ocr_credential or "").strip()
    if not key:
        raise RuntimeError("请配置 DeepSeek OCR API Key")
    if source.stat().st_size > 100 * 1024 * 1024:
        raise RuntimeError("DeepSeek OCR 文件不能超过 100 MiB")
    with fitz.open(source) as pdf:
        if not pdf.is_pdf or pdf.needs_pass or not 1 <= pdf.page_count <= 1000:
            raise RuntimeError("DeepSeek OCR 需要未加密的 PDF，最多 1000 页")
        count = pdf.page_count
    result_path = dirs.ocr_dir / "result.json"
    normalized = dirs.ocr_dir / "normalized" / "document.v1.json"
    report_path = normalized.parent / DOCUMENT_SCHEMA_REPORT_FILE_NAME
    normalized.parent.mkdir(parents=True, exist_ok=True)
    emit_stage_progress(stage="ocr_processing", substage="deepseek_ocr",
                        message="DeepSeek OCR 正在识别文档", provider="deepseek_ocr")
    result = _recognize(source, key)
    raw_path = dirs.ocr_dir / "deepseek_ocr.json"
    save_json_atomic(raw_path, result)
    save_json_atomic(result_path, _flat_payload(result, count))
    document, report = adapt_path_to_document_v1_with_report(
        source_json_path=result_path, document_id=dirs.root.name,
        provider=PROVIDER_GENERIC_FLAT_OCR, provider_version="deepseek_ocr",
    )
    document, report = finalize_normalized_document(document, report, source)
    save_json_atomic(normalized, document)
    save_json_atomic(report_path, report)
    return OcrProviderResult(job_dirs=dirs, source_pdf_path=source, provider_result_json_path=result_path,
                             normalized_json_path=normalized, normalized_report_json_path=report_path,
                             raw_main_payload_path=raw_path)
