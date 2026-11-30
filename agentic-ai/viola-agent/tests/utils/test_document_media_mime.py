"""Audio MIME detection for WhatsApp / Twilio voice notes."""

from __future__ import annotations

from pathlib import Path

from viola.utils.document import detect_media_mime, is_audio_media
from viola.utils.helpers import detect_audio_mime


def test_oggs_magic_bytes_are_audio_ogg() -> None:
    assert detect_audio_mime(b"OggS\x00\x02\x00\x00") == "audio/ogg"


def test_bin_file_with_oggs_header_is_audio(tmp_path: Path) -> None:
    path = tmp_path / "twilio-media.bin"
    path.write_bytes(b"OggS" + b"\x00" * 24)
    assert detect_media_mime(path) == "audio/ogg"
    assert is_audio_media(path) is True


def test_opus_suffix_is_audio_even_without_magic(tmp_path: Path) -> None:
    path = tmp_path / "voice.opus"
    path.write_bytes(b"not-a-real-header")
    assert is_audio_media(path) is True


def test_pdf_is_not_audio(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4")
    assert is_audio_media(path) is False
