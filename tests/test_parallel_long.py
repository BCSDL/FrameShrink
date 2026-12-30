import json
import subprocess
from pathlib import Path

import pytest

from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan


@pytest.mark.integration
def test_long_vfr_parallel_reuses_index_and_finishes_with_fast_validation(tmp_path, parallel_devices):
    devices = parallel_devices("h264")
    source = tmp_path / 'long-vfr.mkv'
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    args = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-y', '-f', 'lavfi', '-i',
            'testsrc2=size=256x144:rate=12:duration=630', '-f', 'lavfi', '-i',
            'sine=frequency=440:sample_rate=48000:duration=630', '-vf', "select='not(mod(n,2))+not(mod(n,5))'",
            '-fps_mode', 'vfr', '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '24', '-keyint_min', '24',
            '-sc_threshold', '0', '-c:a', 'aac', '-b:a', '32k', str(source)]
    generated = subprocess.run(args, capture_output=True, creationflags=flags)
    assert generated.returncode == 0, generated.stderr
    info = probe(source)
    messages = []
    out = tmp_path / 'long-parallel.mkv'
    result = run_job(build_plan(info, Settings(mode='quality', quality=20, acceleration='parallel', workers=2,
                     preset='fast', selected_devices=devices, parallel_chunk_seconds=60)), str(out), lambda p, m: messages.append(m))
    report = json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
    attempt = report['attempts'][0]['command']
    assert len(attempt['segments']) >= 10
    assert attempt['index_reused'] and set(attempt['assignments'].values()) == set(devices)
    assert report['validation_mode'] == 'fast' and not report['checks']['full_decode']
    assert report['packets_verified'] == info.packet_counts[info.video['index']]
    assert report['checks']['copied_audio_packets'] and report['checks']['timestamps']
    assert report['publication'] == 'hardlink'
    assert not any('扫描完整帧' in m for m in messages)
    # Independently decode the entire small fixture, including every join.
    decoded = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-err_detect', 'explode',
                              '-i', str(out), '-map', '0:v', '-map', '0:a', '-f', 'null', '-'],
                             capture_output=True, creationflags=flags)
    assert decoded.returncode == 0, decoded.stderr


@pytest.mark.integration
def test_parallel_nonzero_source_origin_keeps_every_frame(tmp_path, parallel_devices):
    devices = parallel_devices("h264")
    source = tmp_path / 'offset.mkv'
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    generated = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
        'testsrc2=size=160x96:rate=24:duration=4', '-vf', 'setpts=PTS+100/TB', '-c:v', 'libx264',
        '-g', '12', '-keyint_min', '12', '-sc_threshold', '0', str(source)], capture_output=True, creationflags=flags)
    assert generated.returncode == 0, generated.stderr
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode='quality', quality=20, acceleration='parallel', workers=2,
                          selected_devices=devices, preset='fast', parallel_chunk_seconds=1, validation_mode='full')), str(tmp_path / 'offset-out.mkv'))
    assert result['frames_verified'] == 96 and result['checks']['timestamps']
    report = json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
    assert set(report['attempts'][0]['command']['assignments'].values()) == set(devices)


@pytest.mark.integration
def test_hevc_open_gop_b_frames_and_hdr_survive_many_joins(tmp_path, parallel_devices):
    devices = parallel_devices("hevc")
    source = tmp_path / 'open-gop-hdr.mkv'
    params = ('log-level=error:keyint=24:min-keyint=24:scenecut=0:open-gop=1:bframes=4:'
              'colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:'
              'master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400')
    generated = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
        'testsrc2=size=256x144:rate=24:duration=8', '-c:v', 'libx265', '-preset', 'ultrafast',
        '-pix_fmt', 'yuv420p10le', '-x265-params', params, '-color_range', 'tv', '-colorspace', 'bt2020nc',
        '-color_primaries', 'bt2020', '-color_trc', 'smpte2084', str(source)], capture_output=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert generated.returncode == 0, generated.stderr
    result = run_job(build_plan(probe(source), Settings(mode='quality', quality=20, acceleration='parallel', workers=2,
                          selected_devices=devices, preset='fast', parallel_chunk_seconds=1, validation_mode='full')), str(tmp_path / 'hdr-out.mkv'))
    report = json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
    assert result['frames_verified'] == 192 and result['checks']['timestamps'] and result['checks']['properties']
    assert len(report['attempts'][0]['command']['segments']) >= 6
    assert set(report['attempts'][0]['command']['assignments'].values()) == set(devices)


@pytest.mark.integration
def test_mkv_size_nvenc_qsv_prefix_decodes_every_picture(tmp_path, require_encoder):
    nv, intel = require_encoder("hevc_nvenc"), require_encoder("hevc_qsv")
    source = tmp_path / "hybrid.mkv"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    params = ("log-level=error:keyint=48:min-keyint=48:scenecut=0:open-gop=1:bframes=4:"
              "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
              "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400")
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=24:duration=12", "-f", "lavfi", "-i",
                    "sine=sample_rate=48000:duration=12", "-c:a", "pcm_f32le", "-c:v", "libx265",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params", params,
                    "-color_range", "tv", "-colorspace", "bt2020nc", "-color_primaries", "bt2020",
                    "-color_trc", "smpte2084", source], check=True, creationflags=flags)
    ids = [f"qsv:{intel['index']}", f"nvenc:{nv['index']}"]
    settings = Settings(acceleration="parallel", workers=2, selected_devices=ids, preset="best",
                        below_limit="encode", target_bytes=6 * 1024**2, parallel_chunk_seconds=2,
                        validation_mode="fast")
    out = tmp_path / "hybrid-out.mkv"
    result = run_job(build_plan(probe(source), settings), str(out))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf8"))
    cmd = report["attempts"][0]["command"]
    assert cmd["nvenc_prefix"] and report["packets_verified"] == 288
    order = [cmd["assignments"][str(i)] for i in range(len(cmd["commands"]))]
    assert set(order) == set(ids) and order == sorted(order)
    for device, args in zip(order, cmd["commands"]):
        assert ("-bf:0" in args) == device.startswith("qsv:")
    assert report["decode_samples"][-1]["encoder_join_seconds"] > 0
    assert result["size"] < settings.target_bytes
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-err_detect", "explode", "-i", out,
                              "-map", "0:v:0", "-fps_mode", "passthrough", "-progress", "pipe:1",
                              "-f", "null", "-"], check=True, capture_output=True, creationflags=flags)
    assert b"frame=288" in decoded.stdout.splitlines()
