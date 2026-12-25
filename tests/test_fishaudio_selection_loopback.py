"""Exercise the actual HTTP + msgpack client with synthetic WAV and no real service."""
from pathlib import Path
import io
import wave

import pytest

ormsgpack = pytest.importorskip("ormsgpack")
pytest.importorskip("httpx")
from aiohttp import web
import test_fishaudio_backend as backend_tests
from astrbot_plugin_voice_hub.core.fishaudio_client import FishAudioClient


def silence_wav():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\0" * 320)
    return stream.getvalue()


@pytest.mark.asyncio
async def test_actual_loopback_selects_remote_local_and_configured_character(tmp_path, monkeypatch):
    seen = []
    wav = silence_wav()

    async def tts(request):
        seen.append(("tts", ormsgpack.unpackb(await request.read())))
        return web.Response(body=wav, content_type="audio/wav")

    async def lookup(request):
        seen.append(("model", dict(request.query)))
        return web.json_response({"items": [{"title": "虚构角色", "_id": "c" * 32}]})

    app = web.Application()
    app.router.add_post("/v1/tts", tts)
    app.router.add_get("/model", lookup)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        # Recognize only the private test server as a fake official API.
        monkeypatch.setattr(FishAudioClient, "_is_official_api",
                            staticmethod(lambda base: base == f"http://127.0.0.1:{port}/v1"))
        harness = backend_tests.FishAudioBackendTests()
        _, plugin = harness._make_plugin(
            {"tts_backend": "fishaudio", "fishaudio_api_key": "fictional",
             "fishaudio_api_base": f"http://127.0.0.1:{port}/v1",
             "fishaudio_reference_id": "a" * 32, "fishaudio_character": "虚构角色"},
            tmp_path,
        )
        await plugin.synthesize_text("合成请求测试。", voice_name="b" * 32, split=False)
        assert seen[-1][0] == "tts" and seen[-1][1]["reference_id"] == "b" * 32
        await plugin._synthesize_preview_audio(text="角色试听测试。", voice_selector="虚构角色")
        assert seen[-2][0] == "model" and seen[-1][1]["reference_id"] == "c" * 32
        sample_file = tmp_path / "sample.wav"
        sample_file.write_bytes(wav)
        # A local profile whose human name looks like a remote ID is still local.
        voice = plugin.voice_store.add_voice("d" * 32, sample_file, "虚构数据", "test", True)
        prior = len(seen)
        await plugin._synthesize_preview_audio(text="本地样本测试。", voice_selector=voice.id)
        assert len(seen) == prior + 1
        assert seen[-1][1]["references"] == [{"audio": wav, "text": "虚构数据"}]
        assert "reference_id" not in seen[-1][1]
        await plugin.synthesize_text("默认配置测试。", split=False)
        assert seen[-1][1]["reference_id"] == "a" * 32
        _, default_plugin = harness._make_plugin(
            {"tts_backend": "fishaudio", "fishaudio_api_key": "fictional",
             "fishaudio_api_base": f"http://127.0.0.1:{port}/v1"},
            tmp_path / "default",
        )
        await default_plugin._synthesize_preview_audio(
            text="接口默认试听。", voice_selector=""
        )
        assert "reference_id" not in seen[-1][1] and "references" not in seen[-1][1]
    finally:
        await runner.cleanup()
