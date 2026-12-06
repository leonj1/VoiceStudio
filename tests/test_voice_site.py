"""Voice-sample website: .m4a checks, and generate uses the clone path.

Application modules are imported inside each test. A module-level import goes
stale when another test replaces the module in ``sys.modules``.
"""
import asyncio
import importlib
import math
import os
import struct
import subprocess
from pathlib import Path

import pytest


@pytest.fixture()
def site():
    return importlib.import_module("services.voice_site")


def m4a_bytes(brand: bytes = b"M4A ") -> bytes:
    payload = brand + b"\x00\x00\x00\x00" + brand
    return (8 + len(payload)).to_bytes(4, "big") + b"ftyp" + payload


def pcm_wav(seconds: float = 0.2, rate: int = 16000) -> bytes:
    count = int(seconds * rate)
    frames = bytearray()
    for i in range(count):
        sample = int(3000 * math.sin(2 * math.pi * 220 * i / rate))
        frames += struct.pack("<h", sample)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    data = bytes(frames)
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(data))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )


def test_accepts_m4a_content_types(site):
    payload = m4a_bytes()
    for content_type in ("audio/mp4", "audio/x-m4a", "audio/m4a", "audio/mp4; codecs=mp4a.40.2"):
        assert site.validate_m4a_upload("take.M4A", content_type, payload) is None
    assert site.validate_m4a_upload("take.m4a", "", payload) is None
    assert site.validate_m4a_upload("take.m4a", "application/octet-stream", payload) is None


def test_rejects_other_formats_with_a_clear_reason(site):
    payload = m4a_bytes()
    wav = site.validate_m4a_upload("take.wav", "audio/wav", payload)
    assert wav is not None and ".wav" in wav and ".m4a" in wav
    missing = site.validate_m4a_upload("take", "audio/mp4", payload)
    assert missing is not None and "no extension" in missing
    typed = site.validate_m4a_upload("take.m4a", "audio/wav", payload)
    assert typed is not None and "audio/wav" in typed and "audio/mp4" in typed
    fake = site.validate_m4a_upload("take.m4a", "audio/mp4", b"RIFF" + b"\x00" * 32)
    assert fake is not None and "not M4A audio" in fake
    huge = m4a_bytes() + b"\x00" * (site.MAX_SAMPLE_BYTES + 1)
    assert "32 MB" in (site.validate_m4a_upload("take.m4a", "audio/mp4", huge) or "")


def test_declared_body_over_the_cap_is_too_large(site):
    assert site.upload_body_too_large(None) is False
    assert site.upload_body_too_large("12") is False
    assert site.upload_body_too_large(str(site.MAX_SAMPLE_BYTES + site.MULTIPART_OVERHEAD)) is False
    assert site.upload_body_too_large(str(site.MAX_SAMPLE_BYTES + site.MULTIPART_OVERHEAD + 1)) is True


def test_convert_reports_missing_ffmpeg(site, monkeypatch, tmp_path):
    monkeypatch.setattr("services.ffmpeg_utils.find_ffmpeg", lambda: None)

    with pytest.raises(site.VoiceSiteError) as caught:
        asyncio.run(site.convert_m4a_to_wav(m4a_bytes(), str(tmp_path / "out.wav")))

    assert caught.value.status == 503
    assert "ffmpeg" in caught.value.detail


def test_convert_rejects_an_oversized_wav(site, monkeypatch, tmp_path):
    monkeypatch.setattr(site, "MAX_WAV_BYTES", 80)
    monkeypatch.setattr("services.ffmpeg_utils.find_ffmpeg", lambda: "ffmpeg")

    async def _write(_cmd, timeout=120.0):
        Path(_cmd[-1]).write_bytes(pcm_wav())
        return 0, b"", b""

    monkeypatch.setattr("services.ffmpeg_utils.run_ffmpeg", _write)
    with pytest.raises(site.VoiceSiteError) as caught:
        asyncio.run(site.convert_m4a_to_wav(m4a_bytes(), str(tmp_path / "out.wav")))
    assert caught.value.status == 413
    assert "60 seconds" in caught.value.detail
    assert not (tmp_path / "out.wav").exists()


def test_convert_real_m4a_to_wav(site, tmp_path):
    from services.ffmpeg_utils import find_ffmpeg

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    source = tmp_path / "in.wav"
    encoded = tmp_path / "in.m4a"
    source.write_bytes(pcm_wav())
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source), "-c:a", "aac", str(encoded)],
        capture_output=True,
    )
    if proc.returncode != 0 or not encoded.is_file():
        pytest.skip("ffmpeg cannot encode aac: " + proc.stderr.decode("utf-8", "replace")[-200:])
    dest = tmp_path / "out.wav"
    asyncio.run(site.convert_m4a_to_wav(encoded.read_bytes(), str(dest)))
    assert dest.is_file() and dest.stat().st_size > 44
    assert dest.read_bytes().startswith(b"RIFF")


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from main import app

    return TestClient(app, client=("127.0.0.1", 50000))


def test_voice_page_is_the_sample_form(client):
    res = client.get("/voice")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    body = res.text
    assert "Generate speech" in body
    assert "audio/x-m4a" in body
    assert 'accept=".m4a,audio/mp4,audio/x-m4a,audio/m4a"' in body
    assert "sessionStorage" not in body
    assert 'id="api-key"' in body
    assert 'id="share-pin"' in body
    speak_end = body.index("</section>", body.index('id="speak-panel"'))
    assert body.index('id="cancel"') > speak_end
    assert body.index('id="progress"') > speak_end
    assert client.get("/voice/").status_code == 200


def test_upload_rejects_non_m4a(client):
    res = client.post(
        "/voice/samples",
        files={"file": ("notes.wav", b"RIFF" + b"\x00" * 40, "audio/wav")},
    )
    assert res.status_code == 400
    assert ".wav" in res.json()["detail"]
    assert ".m4a" in res.json()["detail"]


def test_upload_rejects_m4a_name_with_the_wrong_type(client):
    res = client.post(
        "/voice/samples",
        files={"file": ("clip.m4a", m4a_bytes(), "audio/mpeg")},
    )
    assert res.status_code == 400
    assert "audio/mpeg" in res.json()["detail"]


def test_upload_rejects_a_declared_oversize_body(client, site):
    res = client.post(
        "/voice/samples",
        content=b"x",
        headers={
            "content-type": "multipart/form-data; boundary=bound",
            "content-length": str(site.MAX_SAMPLE_BYTES + site.MULTIPART_OVERHEAD + 1),
        },
    )
    assert res.status_code == 413
    assert "32 MB" in res.json()["detail"]


def test_upload_and_generate_uses_the_sample(client, monkeypatch):
    import torch

    async def _store(_data, dest):
        Path(dest).write_bytes(pcm_wav())

    monkeypatch.setattr("api.routers.voice_site.convert_m4a_to_wav", _store)
    monkeypatch.setattr(
        "services.asr_backend.transcribe_reference",
        lambda *_args, **_kwargs: None,
    )

    tts = importlib.import_module("services.tts_backend")

    class _FakeEngine(tts.TTSBackend):
        id = "voice-site-fake"
        display_name = "Voice site fake"
        gpu_compat = ("cpu",)
        calls: list = []

        @property
        def sample_rate(self) -> int:
            return 24000

        @property
        def supported_languages(self) -> list:
            return ["multi"]

        @classmethod
        def is_available(cls):
            return True, "ready"

        def generate(self, text, **kw) -> torch.Tensor:
            ref = kw.get("ref_audio")
            ref_bytes = Path(ref).read_bytes() if isinstance(ref, str) and os.path.isfile(ref) else b""
            type(self).calls.append((text, ref_bytes))
            rate = self.sample_rate
            step = torch.linspace(0, 1, rate)
            return (0.2 * torch.sin(2 * math.pi * 440 * step)).unsqueeze(0)

    monkeypatch.setitem(tts._REGISTRY, "voice-site-fake", _FakeEngine)
    monkeypatch.setenv("OMNIVOICE_TTS_BACKEND", "voice-site-fake")

    uploaded = client.post(
        "/voice/samples",
        files={"file": ("speaker.m4a", m4a_bytes(), "audio/x-m4a")},
    )
    assert uploaded.status_code == 200, uploaded.text
    sample_id = uploaded.json()["id"]
    assert uploaded.json()["filename"] == "speaker.m4a"

    missing = client.post("/voice/generate", json={"sample_id": "a" * 32, "text": "Hello"})
    assert missing.status_code == 404

    empty = client.post("/voice/generate", json={"sample_id": sample_id, "text": "   "})
    assert empty.status_code == 400
    assert "words" in empty.json()["detail"]

    res = client.post(
        "/voice/generate",
        json={"sample_id": sample_id, "text": "Hello from the sample"},
    )
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("audio/wav")
    assert res.content[:4] == b"RIFF"
    assert len(res.content) > 44
    assert _FakeEngine.calls
    spoken, ref_bytes = _FakeEngine.calls[0]
    assert spoken == "Hello from the sample"
    assert ref_bytes == pcm_wav()
