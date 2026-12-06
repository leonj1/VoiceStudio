"""Phone-friendly page that clones a voice from an uploaded .m4a sample.

``GET /voice`` is the page. ``POST /voice/samples`` checks the upload and
decodes it to WAV. ``POST /voice/generate`` sends that WAV through the
existing ``/generate`` voice-cloning path — the same engines, reference
audio, and watermarking the desktop app uses.

The page is served by the backend so a phone can open the API it already
reaches without building the desktop UI.
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import unicodedata
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.datastructures import UploadFile as StarletteUploadFile

from core.config import DATA_DIR
from core.path_security import contained_join
from services.voice_site import (
    MAX_SAMPLE_BYTES,
    MAX_TEXT_CHARS,
    VoiceSiteError,
    convert_m4a_to_wav,
    display_name,
    upload_body_too_large,
    validate_m4a_upload,
)

router = APIRouter(tags=["Voice site"])

_PAGE = Path(__file__).resolve().parents[2] / "assets" / "voice_site" / "index.html"
_SAMPLE_ID = re.compile(r"^[a-f0-9]{32}$")


def samples_dir() -> str:
    path = os.path.join(DATA_DIR, "voice_site")
    os.makedirs(path, exist_ok=True)
    return path


def sample_wav_path(sample_id: str) -> str:
    if not _SAMPLE_ID.fullmatch(sample_id or ""):
        raise VoiceSiteError("Voice sample not found.", 404)
    path = contained_join(samples_dir(), f"{sample_id}.wav")
    if path is None:
        raise VoiceSiteError("Voice sample not found.", 404)
    return path


def _http(exc: VoiceSiteError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.detail)


class SampleOut(BaseModel):
    id: str
    filename: str


class GenerateIn(BaseModel):
    sample_id: str
    text: str


def _page() -> HTMLResponse:
    if not _PAGE.is_file():
        raise HTTPException(status_code=500, detail="Voice sample page is missing.")
    return HTMLResponse(
        _PAGE.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/voice", include_in_schema=False)
@router.get("/voice/", include_in_schema=False)
def voice_page() -> HTMLResponse:
    return _page()


_TOO_LARGE = "This voice sample is larger than 32 MB. Upload a shorter .m4a clip."


@router.post("/voice/samples", response_model=SampleOut)
async def upload_sample(request: Request) -> SampleOut:
    """Store an .m4a voice sample as WAV for a later generate call.

    A declared Content-Length above the cap is refused before the multipart
    parser runs. The parser's own part limit stops a chunked body at the
    same cap, so the rest of a larger upload is not stored.
    """
    if upload_body_too_large(request.headers.get("content-length")):
        raise HTTPException(status_code=413, detail=_TOO_LARGE)
    try:
        form = await request.form(
            max_files=1,
            max_fields=1,
            max_part_size=MAX_SAMPLE_BYTES + 1,
        )
    except HTTPException as exc:
        if exc.status_code == 400 and "maximum size" in str(exc.detail).lower():
            raise HTTPException(status_code=413, detail=_TOO_LARGE) from exc
        raise
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(status_code=400, detail="Upload an .m4a voice sample.")
        data = await file.read(MAX_SAMPLE_BYTES + 1)
        error = validate_m4a_upload(file.filename, file.content_type, data)
        if error:
            status = 413 if "32 MB" in error else 400
            raise HTTPException(status_code=status, detail=error)
        sample_id = uuid.uuid4().hex
        try:
            dest = sample_wav_path(sample_id)
            await convert_m4a_to_wav(data, dest)
        except VoiceSiteError as exc:
            raise _http(exc) from exc
        return SampleOut(id=sample_id, filename=display_name(file.filename))
    finally:
        await form.close()


@router.post("/voice/generate")
async def generate_from_sample(body: GenerateIn):
    """Synthesize ``body.text`` in the uploaded voice via ``POST /generate``."""
    text = unicodedata.normalize("NFC", body.text).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Type the words to speak.")
    if len(text) > MAX_TEXT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Text is limited to {MAX_TEXT_CHARS} characters.",
        )
    try:
        path = sample_wav_path(body.sample_id)
    except VoiceSiteError as exc:
        raise _http(exc) from exc
    if not os.path.isfile(path):
        raise HTTPException(
            status_code=404,
            detail="That voice sample is no longer available. Upload the .m4a again.",
        )
    wav = await asyncio.to_thread(Path(path).read_bytes)
    upload = StarletteUploadFile(
        file=io.BytesIO(wav),
        filename="reference.wav",
        headers=Headers({"content-type": "audio/wav"}),
    )
    from api.routers.generation import generate_speech

    return await generate_speech(
        text=text,
        language=None,
        ref_audio=upload,
        ref_text=None,
        instruct=None,
        design_recipe=None,
        duration=None,
        num_step=None,
        guidance_scale=2.0,
        speed=1.0,
        t_shift=None,
        denoise=True,
        postprocess_output=None,
        layer_penalty_factor=None,
        position_temperature=None,
        class_temperature=None,
        profile_id=None,
        seed=None,
        effect_preset="broadcast",
        wav_bits="16",
        engine=None,
        max_chunk_chars=800,
        crossfade_ms=50,
        pronounce=True,
        stream=False,
    )
