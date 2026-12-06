"""Browser voice-sample site: accept an .m4a clip and decode it for cloning.

The page at ``GET /voice`` uploads here, then ``POST /voice/generate`` feeds
the decoded WAV into the same ``POST /generate`` path the desktop app uses.
Nothing in this module calls a speech API.
"""
from __future__ import annotations

import os
import tempfile
from typing import Optional

# MPEG-4 audio brands. iPhone voice memos use ``M4A ``; some exporters use
# a generic MP4 brand and still carry only audio, which ffmpeg checks next.
_M4A_BRANDS = frozenset({
    b"M4A ", b"M4B ", b"M4P ", b"mp41", b"mp42", b"isom", b"iso2",
})

#: Content types a browser may send for a real .m4a file. An empty type or
#: ``application/octet-stream`` is included because mobile Safari often omits
#: a specific audio type; the ``ftyp`` brand still has to match.
M4A_CONTENT_TYPES = frozenset({
    "audio/mp4",
    "audio/x-m4a",
    "audio/m4a",
    "video/mp4",
    "",
    "application/octet-stream",
    "binary/octet-stream",
})

MAX_SAMPLE_BYTES = 32 * 1024 * 1024
MAX_TEXT_CHARS = 2000


class VoiceSiteError(Exception):
    """A voice-sample failure the page can show as-is."""

    def __init__(self, detail: str, status: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status = status


def content_type_base(value: Optional[str]) -> str:
    """Media type without parameters, lower-cased."""
    return (value or "").split(";", 1)[0].strip().lower()


def display_name(filename: Optional[str]) -> str:
    """A single path segment safe to echo back to the page."""
    name = os.path.basename((filename or "").replace("\\", "/")).strip()
    name = "".join(ch for ch in name if ch.isprintable())
    return name or "sample.m4a"


def _looks_like_m4a(data: bytes) -> bool:
    """True when ``data`` starts with an MPEG-4 ``ftyp`` box of an audio brand."""
    if len(data) < 12 or data[4:8] != b"ftyp":
        return False
    if data[8:12] in _M4A_BRANDS:
        return True
    # Compatible brands follow the 4-byte minor version.
    compatible = data[16:48]
    return any(brand in compatible for brand in _M4A_BRANDS)


def validate_m4a_upload(
    filename: Optional[str],
    content_type: Optional[str],
    data: bytes,
) -> Optional[str]:
    """An error message when ``data`` is not an .m4a voice sample, else None."""
    ext = os.path.splitext(display_name(filename))[1].lower()
    if ext != ".m4a":
        if not ext:
            return "Upload an .m4a voice sample. This file has no extension."
        return f"Upload an .m4a voice sample. This file is {ext}."
    base = content_type_base(content_type)
    if base not in M4A_CONTENT_TYPES:
        shown = base or "missing"
        return (
            f"This file's type is {shown}, not an M4A upload. "
            "Use a .m4a file (audio/mp4 or audio/x-m4a)."
        )
    if len(data) > MAX_SAMPLE_BYTES:
        return "This voice sample is larger than 32 MB. Upload a shorter .m4a clip."
    if len(data) < 12 or not _looks_like_m4a(data):
        return (
            "This file is named .m4a but is not M4A audio. "
            "Export the sample as .m4a and try again."
        )
    return None


def _ffmpeg_tail(err: bytes) -> str:
    text = (err or b"").decode("utf-8", "replace")
    text = " ".join(text.split())
    if len(text) > 240:
        text = text[-240:]
    return text


async def convert_m4a_to_wav(data: bytes, dest_wav: str) -> None:
    """Decode an .m4a payload to a mono PCM WAV at ``dest_wav``.

    The TTS engines read WAV (and decode other containers themselves). Doing
    it here means a bad or non-audio .m4a fails at upload, before a model
    loads, and generation receives the format the reference loader expects.
    """
    from services.ffmpeg_utils import find_ffmpeg, run_ffmpeg

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise VoiceSiteError(
            "ffmpeg is required to read .m4a voice samples. Install ffmpeg, "
            "or set FFMPEG_PATH to a working binary, then try again.",
            status=503,
        )

    os.makedirs(os.path.dirname(dest_wav) or ".", exist_ok=True)
    fd, src = tempfile.mkstemp(suffix=".m4a")
    # Keep a .wav suffix: ffmpeg refuses to mux when it cannot guess the
    # format from the name (a bare ".part" suffix does that).
    part = dest_wav + ".partial.wav"
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", src,
            "-map", "0:a:0", "-ac", "1", "-c:a", "pcm_s16le",
            "-f", "wav",
            part,
        ]
        try:
            rc, _out, err = await run_ffmpeg(cmd, timeout=120.0)
        except TimeoutError as exc:
            raise VoiceSiteError(
                "Reading this .m4a file took too long. Try a shorter clip.",
            ) from exc
        except OSError as exc:
            raise VoiceSiteError(
                "ffmpeg could not be started. Install ffmpeg or set FFMPEG_PATH.",
                status=503,
            ) from exc
        if rc != 0 or not os.path.isfile(part) or os.path.getsize(part) < 44:
            tail = _ffmpeg_tail(err)
            detail = (
                "Couldn't read this .m4a file. It may be damaged, or it may "
                "not contain an audio track."
            )
            if tail:
                detail = f"{detail} {tail}"
            raise VoiceSiteError(detail)
        os.replace(part, dest_wav)
    finally:
        try:
            os.unlink(src)
        except OSError:
            pass
        if os.path.isfile(part):
            try:
                os.unlink(part)
            except OSError:
                pass
