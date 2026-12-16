"""``channels.documentLocalPath`` and ``channels.pdfPageImages``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from viola.agent.context import ContextBuilder
from viola.agent.loop import AgentLoop
from viola.bus.events import InboundMessage
from viola.config.schema import ChannelsConfig
from viola.session.manager import SessionManager
from viola.utils.document import extract_documents, pdf_to_images


def _pdf(path: Path, pages: int = 1, size: tuple[int, int] = (595, 842)) -> Path:
    import pypdfium2 as pdfium

    with pdfium.PdfDocument.new() as doc:
        for _ in range(pages):
            doc.new_page(*size)
        doc.save(path)
    return path


def _loop(**channels) -> AgentLoop:
    loop = AgentLoop.__new__(AgentLoop)
    loop.transcription_api_key = ""
    loop.channels_config = ChannelsConfig.model_validate(
        {"transcriptionProvider": "openrouter", **channels}
    )
    return loop


async def test_defaults_leave_documents_unchanged(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path / "dn.pdf", pages=2)
    content, images = await _loop()._prepare_inbound_media("hi", [str(pdf)])
    assert content == "hi\n\n[File: dn.pdf]\n--- Page 1 ---\n\n\n--- Page 2 ---\n"
    assert images == []
    assert list(tmp_path.iterdir()) == [pdf]


async def test_both_settings_on(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path / "dn.PDF", pages=5)
    photo = tmp_path / "photo.png"
    Image.new("RGB", (4, 4)).save(photo)
    loop = _loop(documentLocalPath=True, pdfPageImages=3)
    content, images = await loop._prepare_inbound_media("hi", [str(pdf), str(photo)])
    assert f"[File: dn.PDF]\nLocal path: {pdf}\n--- Page 1 ---" in content
    assert [Path(p).name for p in images] == [
        "photo.png", "dn_page1.jpg", "dn_page2.jpg", "dn_page3.jpg",
    ]
    blocks = ContextBuilder(tmp_path / "ws")._build_user_content(content, images)
    assert [b["type"] for b in blocks] == ["image_url"] * 4 + ["text"]


async def test_broken_pdf_still_delivers_the_message(tmp_path: Path) -> None:
    pdf = tmp_path / "broken.pdf"
    pdf.write_bytes(b"%PDF-1.4 not really")
    loop = _loop(documentLocalPath=True, pdfPageImages=3)
    content, images = await loop._prepare_inbound_media("please check", [str(pdf)])
    assert content.startswith("please check")
    assert f"Local path: {pdf}" in content
    assert images == []


async def test_concurrent_rendering(tmp_path: Path) -> None:
    pdfs = [_pdf(tmp_path / f"{i}.pdf", pages=2) for i in range(8)]
    loop = _loop(pdfPageImages=2)
    results = await asyncio.gather(*(loop._prepare_inbound_media("x", [str(p)]) for p in pdfs))
    assert all(len(images) == 2 for _, images in results)


def test_page_size_is_150_dpi_and_bounded(tmp_path: Path) -> None:
    [a4] = pdf_to_images(_pdf(tmp_path / "a4.pdf"), 1)
    assert Image.open(a4).size == (1240, 1755)
    [huge] = pdf_to_images(_pdf(tmp_path / "huge.pdf", size=(14400, 14400)), 1)
    assert max(Image.open(huge).size) <= 2601


def test_oversized_and_missing_files_are_not_rendered(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path / "dn.pdf")
    assert pdf_to_images(pdf, 1, max_file_size=10) == []
    assert pdf_to_images(tmp_path / "gone.pdf", 1) == []


def test_path_is_still_in_history_on_the_next_turn(tmp_path: Path) -> None:
    doc = tmp_path / "dn.txt"
    doc.write_text("delivery note")
    content, _ = extract_documents("check this", [str(doc)], include_local_path=True)

    loop = AgentLoop.__new__(AgentLoop)
    sessions = SessionManager(tmp_path / "ws")
    loop.runtime_for_session_key = lambda _key: SimpleNamespace(sessions=sessions)
    session = sessions.get_or_create("wa:+85212345678")
    msg = InboundMessage(channel="api", sender_id="u", chat_id="c", content=content)
    assert loop._persist_user_message_early(msg, session)

    reloaded = SessionManager(tmp_path / "ws").get_or_create("wa:+85212345678")
    history = reloaded.get_history()
    assert f"Local path: {doc}" in history[0]["content"]


@pytest.mark.parametrize("pages", [-1, 11])
def test_page_limit_is_validated(pages: int) -> None:
    with pytest.raises(ValidationError):
        _loop(pdfPageImages=pages)


def test_form_fields_are_drawn(tmp_path: Path) -> None:
    """Signatures are often form fields, which PDFium leaves out unless asked."""
    pymupdf = pytest.importorskip("pymupdf")
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "signature"
    widget.field_value = "SIGNED"
    widget.rect = pymupdf.Rect(50, 50, 300, 100)
    doc = pymupdf.open()
    doc.new_page().add_widget(widget)
    doc.save(tmp_path / "form.pdf")
    doc.close()

    [image] = pdf_to_images(tmp_path / "form.pdf", 1)
    darkest, _ = Image.open(image).convert("L").getextrema()
    assert darkest < 128
