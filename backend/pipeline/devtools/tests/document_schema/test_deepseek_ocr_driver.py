import json
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from devtools.tests.pdf_fixtures import write_pdf
from retainpdf_pipeline.foundation.shared.job_dirs import ensure_job_dirs, resolve_job_dirs
from retainpdf_pipeline.ocr.ocr_provider import deepseek_ocr_driver as driver
from retainpdf_pipeline.ocr.ocr_provider.drivers import run_registered_ocr_provider


def test_list_wrapper_and_footer_logo_are_not_empty_paragraphs():
    blocks = driver._blocks(
        "<｜ref｜>list<｜/ref｜><｜box｜>[[80,120,900,600]]<｜/box｜>\n"
        "<｜ref｜>text<｜/ref｜><｜box｜>[[90,130,890,200]]<｜/box｜> Item\n"
        "<｜ref｜>footer<｜/ref｜><｜box｜>[[80,920,160,970]]<｜/box｜>", 1)
    assert [(b["type"], b["text"]) for b in blocks] == [("text", "Item"), ("image", "")]
    with pytest.raises(RuntimeError, match="文本块为空"):
        driver._blocks("<｜ref｜>text<｜/ref｜><｜box｜>[[1,1,90,90]]<｜/box｜>", 1)


def response_page():
    return {"index": 0, "finish_reason": "stop", "text": (
        "<｜ref｜>title<｜/ref｜><｜box｜>[[100,50,500,100]]<｜/box｜> OCR test\n"
        "<｜ref｜>text<｜/ref｜><｜box｜>[[100,120,700,200]]<｜/box｜> Read a book.\n"
        "<｜ref｜>image<｜/ref｜><｜box｜>[[100,300,500,400]]<｜/box｜>"
    )}


def test_deepseek_ocr_normalizes_real_page_geometry(tmp_path, monkeypatch):
    dirs = resolve_job_dirs(tmp_path / "deepseek-test")
    ensure_job_dirs(dirs)
    source = dirs.source_dir / "sample.pdf"
    write_pdf(source, width=400, height=600, text="OCR test", at=(40, 60))
    args = SimpleNamespace(**asdict(dirs), job_root=dirs.root, file_path=str(source), ocr_credential="test-only")
    response = Mock(status_code=200)
    response.json.return_value = {"page_count": 1, "pages": [response_page()]}
    post = Mock(side_effect=[Mock(status_code=429), response])
    monkeypatch.setattr(driver.requests, "post", post)
    monkeypatch.setattr(driver.time, "sleep", lambda _: None)
    result = run_registered_ocr_provider("deepseek_ocr", args, paddle_driver=None)
    assert post.call_count == 2
    assert post.call_args.args == ("https://api.deepseek.com/v1/tools/ocr",)
    assert post.call_args.kwargs["data"]["purpose"] == "rich_layout_recognition"
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer test-only"
    assert not post.call_args.kwargs["allow_redirects"]
    page = json.loads(result.normalized_json_path.read_text("utf8"))["pages"][0]
    heading, paragraph, figure = page["blocks"]
    assert heading["bbox"] == pytest.approx([40, 30, 200, 60])
    assert paragraph["text"] == "Read a book."
    assert paragraph["policy"]["translate"]
    assert figure["type"] == "image"
    assert not figure["policy"]["translate"]


@pytest.mark.parametrize("change", [
    {"index": 1}, {"finish_reason": "length"}, {"text": "no coordinates"},
    {"text": "<｜ref｜>text<｜/ref｜><｜box｜>[[0,0,1200,10]]<｜/box｜> invalid"},
])
def test_reject_partial_or_invalid_page(change):
    with pytest.raises(RuntimeError):
        driver._flat_payload({"pages": [{**response_page(), **change}], "page_count": 1}, 1)


@pytest.mark.parametrize("status", [200, 401, 402, 413])
def test_failures_do_not_echo_response_or_key(tmp_path, monkeypatch, status):
    pdf = tmp_path / "file.pdf"
    pdf.write_bytes(b"sample")
    response = Mock(status_code=status)
    response.json.return_value = {"error": {"message": "private"}}
    post = Mock(return_value=response)
    monkeypatch.setattr(driver.requests, "post", post)
    with pytest.raises(RuntimeError) as error:
        driver._recognize(pdf, "private")
    assert "private" not in str(error.value)
    assert post.call_count == 1


def test_page_range_only_sends_selected_pages(tmp_path, monkeypatch):
    dirs = resolve_job_dirs(tmp_path / "deepseek-range")
    ensure_job_dirs(dirs)
    source = dirs.source_dir / "book.pdf"
    with driver.fitz.open() as pdf:
        pdf.new_page().insert_text((30, 50), "private")
        pdf.new_page().insert_text((30, 50), "selected")
        pdf.save(source)

    def recognize(path, key):
        with driver.fitz.open(path) as pdf:
            assert pdf.page_count == 1
            assert pdf[0].get_text().strip() == "selected"
        return {"page_count": 1, "pages": [response_page()]}

    monkeypatch.setattr(driver, "_recognize", recognize)
    args = SimpleNamespace(**asdict(dirs), job_root=dirs.root, file_path=str(source),
                           page_ranges="2", ocr_credential="test-only")
    result = driver.run_deepseek_ocr_to_job_dir(args)
    assert result.source_pdf_path != source
