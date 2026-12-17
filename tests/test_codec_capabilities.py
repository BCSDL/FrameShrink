import asyncio
from types import SimpleNamespace

import pytest

from compressor import engine
from compressor.hardware import _codec_metadata, compatible_pixel
from compressor.pipeline import codec_summary, select_pipeline
from compressor.planner import Settings, build_plan
from test_planner import media


def test_cpu_is_single_override_even_with_a_stale_gpu(monkeypatch):
    monkeypatch.setattr(engine, "capabilities", lambda: pytest.fail("CPU must not wait for hardware"))
    monkeypatch.setattr(engine, "_pixel_for", lambda name, source: source)
    monkeypatch.setattr(engine, "_tool", lambda name: name)
    stale = {"kind": "nvenc", "index": 1, "decode_pipeline": "cuda", "encoders": ["h264_nvenc"]}
    plan = build_plan(media(), Settings(acceleration="cpu", encoder="nvenc", target_bytes=10_000_000))
    encoder, pixel, device = engine.choose_encoder(plan, stale)
    selected = select_pipeline(plan, encoder, device)
    assert encoder == "libx264" and selected["decode_pipeline"] == "cpu"
    command = engine.build_command(plan, "out.mkv", encoder, pixel, selected, plan.video_bitrate)
    assert command[command.index("-hwaccel") + 1] == "none"
    assert "-gpu" not in command and "-hwaccel_device" not in command


def test_codec_choices_use_metadata_and_do_not_require_audio_copy_support(monkeypatch):
    device = {"kind": "nvenc", "index": 0, "usable": True, "encoders": ["h264_nvenc"]}
    inventory = {"devices": [device], "encoders": ["libx264", "h264_nvenc"]}

    def fake_run(args, timeout):
        text = {"-decoders": " VFS..D h264 AVC\n A....D pcm_f32le PCM\n",
                "-hwaccels": "Hardware acceleration methods:\ncuda\n",
                "-h": "    Supported pixel formats: nv12 p010le cuda\n"}
        return SimpleNamespace(returncode=0, stdout=text[args[2]])

    monkeypatch.setattr("compressor.hardware._run", fake_run)
    _codec_metadata("ffmpeg", inventory)
    assert inventory["decoders"] == ["h264", "pcm_f32le"]
    assert compatible_pixel("yuv420p10le", inventory["pixel_formats"]["h264_nvenc"]) == "p010le"
    info = media(audio_sizes=(100000,) * 6, audio_codec="pcm_f32le")
    plan = build_plan(info, Settings(target_bytes=10_000_000, audio_policy="copy"))
    lines = "\n".join(codec_summary(plan, inventory))
    assert "cuda" in lines and "h264_nvenc" in lines and "pcm_f32le × 6" in lines
    assert "无需音频编解码" in lines and "未检出" not in lines
    info.video["pix_fmt"] = "yuv444p"
    lines = "\n".join(codec_summary(plan, inventory))
    assert "该格式不支持硬件加速" in lines and "自动回退 CPU 软解软编" in lines
    assert "硬件候选" not in lines


def test_invalid_inventory_does_not_block_copy_jobs():
    plan = build_plan(media(), Settings(mode="split_time", split_seconds=12))
    lines = "\n".join(codec_summary(plan, {"devices": []}))
    assert "无需视频编解码" in lines and "无需音频编解码" in lines
    assert "不支持" not in lines


def test_forced_cpu_does_not_advertise_preflight_or_claim_hardware_audio():
    info = media(audio_sizes=(6_000_000, 6_000_000), audio_codec="pcm_f32le")
    plan = build_plan(info, Settings(acceleration="cpu", audio_policy="auto", target_bytes=5_000_000))
    inventory = {"devices": [{"kind": "nvenc", "index": 0, "usable": True, "encoders": ["h264_nvenc"]}],
                 "encoders": ["h264_nvenc", "libx264", plan.audio_actions[0]["codec"]],
                 "decoders": ["h264", "pcm_f32le"]}
    lines = "\n".join(codec_summary(plan, inventory))
    assert "本次已禁用" in lines and "启动时实测" not in lines
    assert "强制 CPU 软解软编" in lines and "该格式不支持硬件加速（当前音频转码路径）" in lines
    assert "CPU 解码 pcm_f32le" in lines and "单轨应急将移除" in lines


def test_remote_preview_uses_only_host_shared_file_and_one_cpu_choice(tmp_path, monkeypatch):
    pytest.importorskip("aiohttp")
    from aiohttp import CookieJar, web
    from aiohttp.test_utils import TestClient, TestServer
    from mobile import server

    source = tmp_path / "clip.mkv"
    source.touch()
    settings = {"mode": "size", "source": "0", "acceleration": "cpu", "audio_policy": "copy", "bytes": 10_000_000}
    result = server._settings(settings)
    assert result.acceleration == result.decode_mode == result.encoder == "cpu"
    assert result.audio_policy == "copy"
    for invalid in ({"acceleration": "cuda"}, {"acceleration": []}, {"audio_policy": False}):
        with pytest.raises(web.HTTPBadRequest):
            server._settings({**settings, **invalid})
    calls = []

    def probe(path, exact):
        calls.append((path, exact))
        return media()

    monkeypatch.setattr(server, "probe", probe)
    monkeypatch.setattr(server, "capabilities", lambda: {"devices": [], "decoders": ["h264"], "encoders": ["libx264"]})

    async def check():
        app = server.app_for([source], tmp_path / "out", "123")
        headers = {"X-FrameShrink": "1"}
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
            assert (await client.post("/api/preview", headers=headers, json=settings)).status == 401
            assert (await client.post("/api/pair", headers=headers, json={"code": "123"})).status == 200
            assert (await client.post("/api/preview", headers=headers, json={**settings, "source": str(source)})).status == 400
            for _ in range(2):
                response = await client.post("/api/preview", headers=headers, json=settings)
                assert response.status == 200
                text = "\n".join((await response.json())["lines"])
                assert "强制 CPU 软解软编" in text and "libx264" in text
                assert str(tmp_path) not in text

    asyncio.run(check())
    assert calls == [(source, False)]
