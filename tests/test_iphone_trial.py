import asyncio
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tools import iphone_trial as trial


@pytest.fixture(autouse=True)
def isolate_ui_preferences():
    pass


def sample():
    return [
        dict(event="verified", sha256=trial.SHA, bytes=trial.SIZE, cap=trial.LIMIT, phase="prepare"),
        dict(event="encoded", phase="videotoolbox", hardware=True, frames=600, bytes=987, elapsed=1.2),
        dict(event="completed", phase="foreground", bytes=trial.LIMIT - 1, elapsed=16,
             background=False, protectedUnavailable=False),
        dict(event="progress", phase="lock", progress=0.1, seconds=1, background=True, protectedUnavailable=False),
        dict(event="progress", phase="lock", progress=0.3, seconds=3, background=True, protectedUnavailable=True),
        dict(event="progress", phase="lock", progress=0.7, seconds=7, background=True, protectedUnavailable=True),
        dict(event="failed", phase="lock", elapsed=30, error="expired", background=True, protectedUnavailable=True)
    ]


def test_do_not_confuse_background_and_lock_or_independent_encoder():
    events = sample()
    events[-2]["protectedUnavailable"] = False
    report = trial.summary(events)
    assert report["independent_vt"]["hardware"]
    assert "hardware" not in report["foreground"]
    assert report["lock"]["evidence"]["background"]["progress_increased"]
    assert not report["lock"]["evidence"]["protectedUnavailable"]["progress_increased"]
    assert report["lock"]["error"] == "expired" and "bytes" not in report["lock"]
    assert trial.summary(sample())["lock"]["evidence"]["protectedUnavailable"]["progress_increased"]


def test_locked_file_is_final_even_when_ios_suspends_before_summary():
    assert trial._complete({"phase": "lock", "event": "completed"})
    assert trial._complete({"phase": "done", "event": "finished"})
    assert not trial._complete({"phase": "foreground", "event": "completed"})
    assert not trial._complete({"phase": "lock", "event": "progress"})
    assert not trial._complete({"phase": "lock", "event": "failed"})


@pytest.mark.parametrize("index,key,value", [(0, "sha256", "invalid"), (0, "cap", 2), (2, "bytes", 0),
                                             (2, "bytes", trial.LIMIT), (2, "elapsed", 0)])
def test_bad_measurement_is_not_success(index, key, value):
    rows = sample()
    rows[index][key] = value
    with pytest.raises(ValueError):
        trial.summary(rows)


def test_keep_unrecognized_phone_files():
    files = SimpleNamespace(listdir=AsyncMock(return_value=["input.mp4", "foreground.mp4", "events.jsonl", "other"]),
                            rm_single=AsyncMock())
    with pytest.raises(ValueError):
        asyncio.run(trial.reclaim(files, trial.summary(sample()), b"events"))
    files.rm_single.assert_not_called()


def test_reclaim_can_accept_one_late_finished_record():
    rows = sample()
    rows[-1].update(event="completed", bytes=50, background=True, protectedUnavailable=True)
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    extra = b'{"event":"finished","phase":"done"}\n'
    sizes = {"input.mp4": trial.SIZE, "foreground.mp4": trial.LIMIT - 1, "lock.mp4": 50,
             "events.jsonl": len(data + extra)}
    files = SimpleNamespace(listdir=AsyncMock(side_effect=[list(sizes), []]),
                            get_file_contents=AsyncMock(return_value=data + extra), rm_single=AsyncMock(),
                            stat=AsyncMock(side_effect=lambda p: {"st_ifmt": "S_IFREG", "st_size": sizes[p.split("/")[-1]]}))
    asyncio.run(trial.reclaim(files, trial.summary(rows), data))
    assert files.rm_single.await_count == 5


@pytest.mark.parametrize("build", [208, 209])
def test_cleanup_stays_in_owned_folder(build):
    sizes = {"input.mp4": trial.SIZE, "foreground.mp4": trial.LIMIT - 1, "events.jsonl": 6}
    files = SimpleNamespace(listdir=AsyncMock(side_effect=[list(sizes), []]),
                            get_file_contents=AsyncMock(return_value=b"events"), rm_single=AsyncMock(),
                            stat=AsyncMock(side_effect=lambda p: {"st_ifmt": "S_IFREG", "st_size": sizes[p.split("/")[-1]]}))
    asyncio.run(trial.reclaim(files, trial.summary(sample(), build=build), b"events"))
    root = f"/Library/Caches/FrameShrink-Trial-{build}"
    assert {call.args[0] for call in files.rm_single.await_args_list} == {
        root, *(root + "/" + name for name in sizes)
    }


def test_build_and_hardware_attribution():
    assert trial.ROOT == trial.root_for(209)
    assert trial.summary(sample())["build"] == 214
    assert trial.root_for(214) == trial.root_for(213) == trial.root_for(212) == trial.root_for(209)
    assert trial.root_for(211) == trial.root_for(209)
    assert trial.root_for(210) == trial.root_for(209)
    assert trial.summary(sample(), build=208)["version"] == "0.2.8"
    with pytest.raises(ValueError):
        trial.root_for(max(trial.VERSIONS) + 1)
    rows = sample()
    rows[2].update(encoder="H.264", hardware=False, attempts=2, codedFrames=10800)
    rows[-1].update(event="completed", bytes=trial.LIMIT - 1024, hardware=True, attempts=1,
                    backgroundMode="controlled", codedFrames=10800)
    report = trial.summary(rows, build=209)
    assert report["version"] == "0.2.9"
    assert report["independent_vt"]["fps"] == 500
    assert report["foreground"]["export_hardware_use"] == "software"
    assert not report["foreground"]["first_attempt"]
    assert report["lock"]["export_hardware_use"] == "hardware"
    assert report["lock"]["first_attempt"]
    assert report["lock"]["completed_with_protected_data_unavailable"]
    assert report["lock"]["remaining_bytes"] == 1024
    assert report["lock"]["evidence"]["protectedUnavailable"]["observed_seconds"] == 4


def test_wifi_is_explicit_and_usb_never_pairs(monkeypatch):
    usbmux = SimpleNamespace(list_devices=AsyncMock(return_value=[SimpleNamespace(connection_type="USB", serial="one")]))
    lockdown = SimpleNamespace(create_using_mobdev2=AsyncMock(), create_using_usbmux=AsyncMock())
    monkeypatch.setitem(sys.modules, "pymobiledevice3", SimpleNamespace(usbmux=usbmux))
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown", lockdown)
    asyncio.run(trial._device(False))
    lockdown.create_using_usbmux.assert_awaited_once_with(serial="one", connection_type="USB", autopair=False)
    lockdown.create_using_mobdev2.assert_not_called()
    asyncio.run(trial._device(True))
    lockdown.create_using_mobdev2.assert_awaited_once_with(timeout=5)
    usbmux.list_devices.assert_awaited_once()


def test_interrupted_push_resumes_only_after_matching_the_prefix(tmp_path, monkeypatch):
    clip = tmp_path / "源样片.mp4"
    clip.write_bytes(b"abcdef")
    monkeypatch.setattr(trial, "SIZE", 6)
    monkeypatch.setattr(trial, "SHA", hashlib.sha256(b"abcdef").hexdigest())
    args = SimpleNamespace(sample=clip, resume=False)
    root = trial.root_for(209)
    files = SimpleNamespace(exists=AsyncMock(return_value=False), makedirs=AsyncMock(),
                            push=AsyncMock(side_effect=ConnectionResetError), rename=AsyncMock(),
                            listdir=AsyncMock(return_value=["input.part"]), fopen=AsyncMock(return_value=9),
                            fread=AsyncMock(return_value=b"bad"), fwrite=AsyncMock(), fclose=AsyncMock())
    with pytest.raises(ConnectionResetError):
        asyncio.run(trial._prepare(files, tmp_path, args, root))
    files.push.assert_awaited_once_with(str(clip), root + "/input.part", progress_bar=False)
    files.rename.assert_not_called()
    args.resume = True
    files.exists.return_value = True
    files.stat = AsyncMock(side_effect=[{"st_ifmt": "S_IFREG", "st_size": n} for n in (3, 3, 6)])
    with pytest.raises(ValueError, match="不一致"):
        asyncio.run(trial._prepare(files, tmp_path, args, root))
    files.fwrite.assert_not_called()
    files.fclose.assert_awaited_once_with(9)
    files.fread.return_value = b"abc"
    assert asyncio.run(trial._prepare(files, tmp_path, args, root)) == clip
    files.fwrite.assert_awaited_once_with(9, b"def")
    files.rename.assert_awaited_once_with(root + "/input.part", root + "/input.mp4")
    files.push.assert_awaited_once()


def test_resume_waits_for_existing_trial_without_reupload(tmp_path):
    files = SimpleNamespace(exists=AsyncMock(return_value=True), listdir=AsyncMock(return_value=["input.mp4", "events.jsonl"]))
    args = SimpleNamespace(sample=None, resume=True)
    assert asyncio.run(trial._prepare(files, tmp_path, args, trial.ROOT)) is None
    files.listdir.return_value = ["input.part", "unknown"]
    with pytest.raises(ValueError):
        asyncio.run(trial._prepare(files, tmp_path, args, trial.ROOT))


def test_lock_samples_must_not_span_resume_or_another_attempt():
    rows = sample()
    rows[-2]["attempt"] = 2
    assert not trial.summary(rows)["lock"]["evidence"]["protectedUnavailable"]["progress_increased"]
    rows = sample()
    rows.insert(-2, dict(rows[-3], seconds=5, background=False, protectedUnavailable=False))
    assert not trial.summary(rows)["lock"]["evidence"]["protectedUnavailable"]["progress_increased"]


def test_obs_needs_active_encoded_progress_during_uninterrupted_lock():
    from tools.iphone_obs_trial import evidence
    rows = sample()
    plan = {key: rows[0][key] for key in ("cap", "sha256", "bytes")}
    rows[-3]["frames"], rows[-2]["frames"] = 500, 950
    rows[-1].update(event="completed", bytes=plan["cap"] - 1)
    assert evidence(rows, plan)["locked_to_finish"]
    for key in ("background", "protectedUnavailable"):
        assert not evidence([*rows[:-1], dict(rows[-1], **{key: False})], plan)["locked_to_finish"]
    assert not evidence([*rows[:-2], dict(rows[-2], attempt=2), rows[-1]], plan)["locked_to_finish"]
    assert not evidence([*rows[:-2], dict(rows[-2], frames=500, progress=1.0), rows[-1]], plan)["locked_to_finish"]
    with pytest.raises(ValueError):
        evidence(rows, dict(plan, sha256="other"))
    with pytest.raises(ValueError):
        evidence([*rows[:-1], dict(rows[-1], bytes=plan["cap"])], plan)


def test_obs_upload_is_resumable_and_never_restarts_a_running_export(tmp_path):
    from tools.iphone_obs_trial import ROOT, stage
    clip = tmp_path / "input.mkv"
    clip.write_bytes(b"abcdef")
    plan = dict(cap=5, bytes=6, sha256=hashlib.sha256(clip.read_bytes()).hexdigest())
    files = SimpleNamespace(
        exists=AsyncMock(return_value=True), listdir=AsyncMock(return_value=["input.part"]),
        stat=AsyncMock(side_effect=[{"st_ifmt": "S_IFREG", "st_size": n} for n in (3, 3, 6)]),
        fopen=AsyncMock(return_value=8), fread=AsyncMock(return_value=b"xyz"),
        fwrite=AsyncMock(), fclose=AsyncMock(), rename=AsyncMock(), set_file_contents=AsyncMock(),
        get_file_contents=AsyncMock(return_value=json.dumps(plan).encode()))
    with pytest.raises(ValueError):
        asyncio.run(stage(files, clip, plan, True))
    files.fwrite.assert_not_called()
    files.set_file_contents.assert_not_called()
    files.fread.return_value = b"abc"
    assert asyncio.run(stage(files, clip, plan, True)) == plan
    files.fwrite.assert_awaited_once_with(8, b"def")
    assert [call.args[1] for call in files.rename.await_args_list] == [ROOT + "/input.mkv", ROOT + "/plan.json"]
    files.listdir.return_value = ["input.mkv", "plan.json", "events.jsonl"]
    assert asyncio.run(stage(files, None, None, True)) == plan
    assert files.rename.await_count == 2


def test_obs_reclaim_rejects_changed_inputs_and_stray_files():
    from tools.iphone_obs_trial import ROOT, reclaim
    plan = {"cap": 7, "sha256": "a" * 64, "bytes": 10}
    sizes = {"input.mkv": 10, "lock.mkv": 6, "plan.json": 97, "events.jsonl": 4}
    files = SimpleNamespace(
        listdir=AsyncMock(side_effect=lambda _: list(sizes)),
        get_file_contents=AsyncMock(side_effect=lambda p: json.dumps(plan).encode() if p.endswith("plan.json") else b"test"),
        stat=AsyncMock(side_effect=lambda p: {"st_ifmt": "S_IFREG", "st_size": sizes[p.split("/")[-1]]}),
        rm_single=AsyncMock(side_effect=lambda p: sizes.pop(p.split("/")[-1], None)))
    sizes["private"] = 6
    with pytest.raises(ValueError):
        asyncio.run(reclaim(files, plan, b"test", 6))
    sizes.pop("private")
    with pytest.raises(ValueError):
        asyncio.run(reclaim(files, dict(plan, bytes=7), b"test", 6))
    files.rm_single.assert_not_called()
    asyncio.run(reclaim(files, plan, b"test", 6))
    assert files.rm_single.await_args.args == (ROOT,)
    assert not sizes


def test_packet_digests_track_size_pts_duration_priming_and_payload_independently():
    row = ("pts=-1024|duration=1024|size=256|data_hash=SHA256:" + "f" * 64 +
           "|side_datum/skip_samples:skip_samples=1024|side_datum/skip_samples:discard_padding=0\n")
    baseline = trial._packet_hashes(iter([row]), Fraction(1, 48000))
    doubled = row.replace("pts=-1024", "pts=-2048").replace("duration=1024", "duration=2048")
    assert baseline == trial._packet_hashes([doubled], Fraction(1, 96000))
    for field, original, changed in [("size", "size=256", "size=257"), ("payload", "ffff", "eeee"),
                                     ("pts", "pts=-1024", "pts=0"), ("duration", "duration=1024", "duration=1"),
                                     ("skip_samples", "skip_samples=1024", "skip_samples=0"),
                                     ("discard_padding", "discard_padding=0", "discard_padding=5")]:
        alternate = trial._packet_hashes([row.replace(original, changed)], Fraction(1, 48000))
        assert alternate[field] != baseline[field]
        if field != "payload":
            assert alternate["payload"] == baseline["payload"]
    with pytest.raises(ValueError):
        trial._packet_hashes([row.replace("SHA256:", "SHA1:")], Fraction(1, 48000))
    with pytest.raises(ValueError):
        trial._packet_hashes([], Fraction(1, 48000))


def transcode(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", *args], check=True, timeout=30)


def test_hdr_static_uses_exact_rationals_and_rejects_invalid_or_conflicting_records():
    entry = {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400}
    info = {"streams": [{"side_data_list": [entry]}],
            "frames": [{"side_data_list": [dict(entry, max_average="800/2")]}]}
    assert trial._hdr10_static(info) == {"content_light": {"max_content": "1000", "max_average": "400"}}
    for bad in ("1/0", None, "NaN", -2, "800001/2000"):
        info["frames"][0]["side_data_list"][0]["max_average"] = bad
        with pytest.raises(ValueError, match="HDR"):
            trial._hdr10_static(info)
    with pytest.raises(ValueError, match="HDR"):
        trial._hdr10_static({"frames": []})


def test_hevc_hdr10_metadata_survives_or_fails_audit():
    if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    if b"libx265" not in subprocess.check_output(["ffmpeg", "-v", "error", "-encoders"], timeout=10):
        pytest.skip("libx265 required")
    with trial.scratch("iphone-hdr10-tests") as work:
        def encode(name, options):
            file = work / (name + ".mp4")
            transcode("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
                      "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                      "-t", "0.5", "-c:v", "libx265", "-preset", "ultrafast",
                      "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=limited",
                      "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "-color_range", "tv",
                      "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                      "-x265-params", "pools=1:log-level=error:" + options, "-c:a", "aac", "-ac", "2", file)
            return file

        mastering = "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)"
        source = encode("原片", mastering + ":max-cll=1000,400")
        remux = work / "复制.mp4"
        transcode("-i", source, "-c", "copy", "-tag:v", "hvc1", remux)
        report = trial.audit_pair(source, remux)
        assert report["strict_match"] and report["checks"]["video"]["hdr10_complete"]
        video = report["source"]["video"]
        assert video["decoded_frames"] == 12
        assert video["hdr10_static"]["mastering_display"]["min_luminance"] == "1/200"
        assert video["hdr10_static"]["content_light"] == {"max_content": "1000", "max_average": "400"}
        for name, options in (("亮度变化", mastering + ":max-cll=1000,401"), ("缺少母版信息", "max-cll=1000,400")):
            output = encode(name, options)
            changed = trial._media(output)
            compared = trial._compare_media(report["source"], changed)
            assert not compared["strict_match"] and not compared["checks"]["video"]["hdr10_static"]
            assert changed["video"]["color_transfer"] == "smpte2084"
        assert not trial._compare_media(changed, changed)["checks"]["video"]["hdr10_complete"]


@pytest.fixture
def media():
    if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    with trial.scratch("iphone-packet-tests") as work:
        source = work / "原 片.mp4"
        transcode("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=60",
                  "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                  "-t", "0.5", "-c:v", "libx264", "-profile:v", "main", "-color_range", "tv",
                  "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                  "-c:a", "aac", "-ac", "2", source)
        yield work, source


def test_real_remux_and_changed_audio_and_rotation(media):
    work, source = media
    output = work / "复制.mp4"
    transcode("-i", source, "-c", "copy", output)
    audit = trial.audit_pair(source, output)
    assert audit["strict_match"] and audit["verified_full_av_decode"]
    assert audit["output"]["video"]["decoded_frames"] == 30
    assert audit["checks"]["video"]["presentation_sha256"]
    clock = work / "时间轴.mp4"
    transcode("-itsscale", "2", "-i", source, "-c", "copy", clock)
    assert not trial.audit_pair(source, clock)["checks"]["video"]["presentation_sha256"]
    assert audit["source"]["audio_packets"]["count"] > 20
    changed = work / "修改.mp4"
    transcode("-display_rotation", "90", "-i", source, "-c:v", "copy", "-c:a", "aac",
              "-ar", "44100", "-ac", "1", changed)
    audit = trial.audit_pair(source, changed)
    assert not audit["strict_match"]
    checks = audit["checks"]
    assert checks["video"]["profile"] and checks["video"]["color_space"]
    assert not checks["video"]["rotation"] and not checks["video"]["displaymatrix"]
    assert not checks["audio"]["channels"] and not checks["audio"]["sample_rate"]
    assert not checks["audio_packets"]["payload"] and not checks["audio_packets"]["duration"]


def test_build_209_collects_real_media_without_device(media, monkeypatch):
    work, source = media
    payload = source.read_bytes()
    rows = sample()
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(trial, "SHA", digest)
    monkeypatch.setattr(trial, "SIZE", len(payload))
    rows[0].update(bytes=len(payload), sha256=digest)
    rows[2].update(bytes=len(payload), codedFrames=30, attempts=1, elapsed=0.25, hardware=True)
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)

    async def pull(remote, destination, progress_bar):
        assert remote.startswith(trial.root_for(209) + "/")
        Path(destination).write_bytes(payload)

    report = asyncio.run(trial.collect(SimpleNamespace(pull=pull), work, data, build=209))
    assert report["foreground"]["strict_match"]
    assert report["foreground"]["checks"]["video"]["coded_frames"]
    assert report["foreground"]["fps"] == 120 and report["foreground"]["realtime"] == 2
    assert report["foreground"]["input_bytes"] == len(payload)
    assert "output" not in report["lock"]
    assert json.loads(json.dumps(report))["build"] == 209
