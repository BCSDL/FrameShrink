import json
import copy
from pathlib import Path
import subprocess
import threading

import pytest

from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan
from compressor.splitter import destination_folder


def ffmpeg(args):
    result = subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-y', *args],
                            capture_output=True, text=True, encoding='utf-8', errors='replace',
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.fixture(scope='module')
def source(tmp_path_factory):
    root = tmp_path_factory.mktemp('split-media')
    path = root / 'source.mkv'
    ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=24:duration=8',
            '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=8',
            '-c:v', 'libx264', '-g', '24', '-keyint_min', '24', '-sc_threshold', '0',
            '-bf', '2', '-c:a', 'aac', str(path)])
    return probe(path)


def decoded_hashes(path):
    text = ffmpeg(['-i', str(path), '-map', '0:v:0', '-an', '-fps_mode', 'passthrough', '-f', 'framemd5', '-'])
    return [line.split(',')[-1].strip() for line in text.splitlines() if line and not line.startswith('#')]


@pytest.mark.parametrize('mode', ['split_size', 'split_time', 'split_both'])
def test_real_stream_copy_limits_and_complete_pixels(source, tmp_path, mode):
    cap = int(source.size * .4)
    settings = Settings(mode=mode, target_bytes=cap, split_seconds=2.5)
    plan = build_plan(source, settings)
    assert not plan.errors
    result = run_job(plan, str(tmp_path / 'split.mkv'))
    report = json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
    assert report['checks']['packet_payloads_and_timestamps']
    assert report['checks']['full_decode'] is False
    assert result['packets_verified'] == source.packet_counts[0]
    assert len(result['parts']) >= 3
    hashes = []
    for part in result['parts']:
        if mode != 'split_time':
            assert Path(part['path']).stat().st_size < cap
        if mode != 'split_size':
            assert part['duration_seconds'] <= 2.5
        hashes += decoded_hashes(part['path'])
    assert hashes == decoded_hashes(source.path)
    assert not list(tmp_path.glob('.frameshrink-split-*'))
    log = Path(result['log_path']).read_text(encoding='utf-8')
    assert '[命令]' in log and '"copy"' in log
    assert '[成功]' in log and report['log_path'] == result['log_path']


@pytest.mark.parametrize('cap', [0, -1, 10**12])
def test_invalid_size_cannot_start(source, cap):
    assert build_plan(source, Settings(mode='split_size', target_bytes=cap)).errors
    assert build_plan(source, Settings(mode='split_size', target_bytes=source.size)).errors


def test_copy_ignores_compression_audio_and_format_overrides(source):
    plan = build_plan(source, Settings(mode='split_time', audio_policy='emergency', width=32,
                                     video_codec='av1', output_container='mp4'))
    assert plan.video_codec == 'h264' and plan.output_suffix == '.mkv'
    assert all(a['codec'] == 'copy' for a in plan.audio_actions)


def test_unachievable_limit_never_publishes_or_reencodes(source, tmp_path):
    output = tmp_path / 'impossible.mkv'
    with pytest.raises(ValueError, match='关键帧区间'):
        run_job(build_plan(source, Settings(mode='split_size', target_bytes=1000)), str(output))
    assert not destination_folder(output).exists()
    assert not list(tmp_path.glob('.frameshrink-split-*'))


def test_cancellation_and_existing_folder_are_safe(source, tmp_path):
    output = tmp_path / 'cancel.mkv'
    cancel = threading.Event()
    def progress(value, message):
        if value > .01:
            cancel.set()
    with pytest.raises(RuntimeError):
        run_job(build_plan(source, Settings(mode='split_time', split_seconds=2.5)), str(output), progress, cancel)
    assert not destination_folder(output).exists()
    assert not list(tmp_path.glob('.frameshrink-split-*'))
    folder = destination_folder(output)
    folder.mkdir()
    owned = folder / 'user.txt'
    owned.write_text('keep me')
    with pytest.raises(FileExistsError):
        run_job(build_plan(source, Settings(mode='split_time', split_seconds=2.5)), str(output))
    assert owned.read_text() == 'keep me'


def test_chapters_two_audio_subtitles_and_attachment(source, tmp_path):
    root = tmp_path / 'inputs'
    root.mkdir()
    subtitle = root / 'captions.srt'
    subtitle.write_text('1\n00:00:00,200 --> 00:00:00,800\nfirst\n\n2\n00:00:02,200 --> 00:00:02,800\nsecond\n\n3\n00:00:04,200 --> 00:00:04,800\nthird\n\n4\n00:00:06,200 --> 00:00:06,800\nlast\n', encoding='utf-8')
    metadata = root / 'chapters.txt'
    metadata.write_text(';FFMETADATA1\ntitle=Split fixture\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=3000\ntitle=First\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=3000\nEND=8000\ntitle=Second\n', encoding='utf-8')
    attachment = root / 'attachment.bin'
    attachment.write_bytes(b'Preserved attachment bytes')
    rich = root / 'rich.mkv'
    ffmpeg(['-i', source.path, '-i', str(subtitle), '-f', 'ffmetadata', '-i', str(metadata),
            '-map', '0:v', '-map', '0:a', '-map', '0:a', '-map', '1:0', '-c', 'copy',
            '-map_metadata', '2', '-map_chapters', '2', '-attach', str(attachment),
            '-metadata:s:t:0', 'mimetype=application/octet-stream', str(rich)])
    info = probe(rich)
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'rich-split.mkv'))
    for record in result['parts']:
        actual = probe(record['path'], exact=False)
        assert len(actual.audios) == 2
        assert len(actual.streams) == len(info.streams)
        assert actual.raw['chapters']
        assert all(0 <= float(c['start_time']) < float(c['end_time']) <= 2.5 for c in actual.raw['chapters'])


def test_mp4_packet_identity_and_independent_decode(tmp_path):
    path = tmp_path / 'source.mp4'
    ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=24:duration=6',
            '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=6',
            '-c:v', 'libx264', '-g', '24', '-keyint_min', '24', '-sc_threshold', '0',
            '-bf', '2', '-c:a', 'aac', str(path)])
    info = probe(path)
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'mp4-split.mp4'))
    assert sum(len(decoded_hashes(p['path'])) for p in result['parts']) == 144


def test_time_limit_covering_whole_source_keeps_one_part(source, tmp_path):
    result = run_job(build_plan(source, Settings(mode='split_time', split_seconds=20)), str(tmp_path / 'whole.mkv'))
    assert len(result['parts']) == 1
    assert decoded_hashes(result['parts'][0]['path']) == decoded_hashes(source.path)


def test_oversized_chunk_refines_without_reencoding(source, tmp_path, monkeypatch):
    monkeypatch.setattr('compressor.splitter.initial_cuts', lambda plan: [4.])
    result = run_job(build_plan(source, Settings(mode='split_size', target_bytes=int(source.size * .3))), str(tmp_path / 'refine.mkv'))
    assert len(result['parts']) >= 4
    assert all(p['bytes'] < source.size * .3 for p in result['parts'])
    assert '细分超限段' in Path(result['log_path']).read_text(encoding='utf-8')


def test_source_modified_after_analysis_rejected(source, tmp_path):
    path = tmp_path / 'modified.mkv'
    path.write_bytes(Path(source.path).read_bytes())
    info = probe(path)
    with path.open('ab') as fp:
        fp.write(b'changed')
    with pytest.raises(RuntimeError, match='分析后发生改变'):
        run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'out.mkv'))


def test_hdr10_preserved_in_all_copied_parts(tmp_path):
    source = tmp_path / 'hdr.mkv'
    params = 'pools=1:frame-threads=1:keyint=24:min-keyint=24:scenecut=0:open-gop=0:repeat-headers=1:hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400'
    ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=24:duration=4',
            '-c:v', 'libx265', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p10le',
            '-x265-params', params, '-color_range', 'pc', '-colorspace', 'bt2020nc',
            '-color_primaries', 'bt2020', '-color_trc', 'smpte2084', str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'hdr-out.mkv'))
    assert len(result['parts']) >= 2
    from compressor.engine import _hdr_params
    for part in result['parts']:
        actual = probe(part['path'], exact=False)
        assert actual.video['pix_fmt'] == 'yuv420p10le'
        assert set(_hdr_params(actual)) == set(_hdr_params(info))


def test_combined_size_can_arrive_before_time(source, tmp_path):
    cap = int(source.size * .2)
    result = run_job(build_plan(source, Settings(mode='split_both', target_bytes=cap, split_seconds=6)), str(tmp_path / 'size-first.mkv'))
    assert len(result['parts']) >= 6
    assert all(p['bytes'] < cap and p['duration_seconds'] < 6 for p in result['parts'])


def test_decode_start_rejects_missing_leading_frames(source, monkeypatch):
    from compressor.splitter import _verify_decode_start
    def lines(command, *args):
        assert '-show_packets' in command and '-show_frames' in command
        return iter(['packet|pts_time=0', 'packet|pts_time=0.041', 'frame|best_effort_timestamp_time=0.041',
                     'packet|pts_time=0.083', 'frame|best_effort_timestamp_time=0.083'])
    monkeypatch.setattr('compressor.engine._lines', lines)
    with pytest.raises(RuntimeError, match='独立解码'):
        _verify_decode_start(source, None, 100)


def test_mp4_rebuilds_only_explicit_chapter_metadata_tracks(source, tmp_path):
    from compressor.isobmff import chapter_stream_indices
    metadata = tmp_path / 'chapters.ffmetadata'
    metadata.write_text(';FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=3000\ntitle=First\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=3000\nEND=8000\ntitle=Second\n')
    path = tmp_path / 'chapters.mp4'
    ffmpeg(['-i', source.path, '-f', 'ffmetadata', '-i', str(metadata), '-map', '0',
            '-map_metadata', '1', '-map_chapters', '1', '-c', 'copy', str(path)])
    info = probe(path)
    assert chapter_stream_indices(info) == {2}
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'chapter-out.mp4'))
    report = json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
    assert report['regenerated_chapter_track_indices'] == [2]
    pixels = []
    for part in result['parts']:
        actual = probe(part['path'], exact=False)
        assert actual.raw['chapters'] and len(actual.streams) == 3
        assert all(float(c['end_time']) <= 2.5 for c in actual.raw['chapters'])
        pixels += decoded_hashes(part['path'])
    assert pixels == decoded_hashes(source.path)


def test_nonzero_origin_preserves_complete_packet_timeline(source, tmp_path):
    path = tmp_path / 'offset.mkv'
    ffmpeg(['-itsoffset', '100', '-i', source.path, '-map', '0', '-c', 'copy', '-copyts',
            '-avoid_negative_ts', 'disabled', str(path)])
    info = probe(path)
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'offset-out.mkv'))
    assert result['packets_verified'] == source.packet_counts[0]
    assert all(p['duration_seconds'] <= 2.5 for p in result['parts'])


def test_two_aligned_video_tracks_are_both_preserved(source, tmp_path):
    path = tmp_path / 'two-videos.mkv'
    ffmpeg(['-i', source.path, '-map', '0:v', '-map', '0:v', '-map', '0:a', '-c', 'copy', str(path)])
    info = probe(path)
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=2.5)), str(tmp_path / 'two-out.mkv'))
    assert all(len(p['decode_start_frames']) == 2 for p in result['parts'])


def test_crossing_subtitle_uses_a_safe_keyframe_instead(source, tmp_path):
    subtitle = tmp_path / 'crossing.srt'
    subtitle.write_text('1\n00:00:00,500 --> 00:00:02,400\nDo not cut inside this subtitle\n', encoding='utf-8')
    path = tmp_path / 'crossing.mkv'
    ffmpeg(['-i', source.path, '-i', str(subtitle), '-map', '0', '-map', '1:0', '-c', 'copy', str(path)])
    info = probe(path)
    assert info.packet_index['subtitle_spans']
    result = run_job(build_plan(info, Settings(mode='split_time', split_seconds=3.5)), str(tmp_path / 'cross-out.mkv'))
    assert result['parts'][1]['source_start_seconds'] >= 2.4
    assert all(p['duration_seconds'] <= 3.5 for p in result['parts'])


def test_subtitle_end_and_next_cue_start_is_a_legal_cut(source):
    from compressor.splitter import _keys
    info = copy.deepcopy(source)
    info.packet_index['subtitle_spans'] = [(0., 2.), (2., 4.)]
    keys = _keys(info)
    assert 2. in keys and 4. in keys and 1. not in keys and 3. not in keys


def test_publication_failure_rolls_back_owned_parts_only(source, tmp_path, monkeypatch):
    from compressor import engine
    publish = engine.publish_verified
    calls = []
    def interrupted(part, destination, cancel):
        if calls:
            (destination.parent / 'foreign.txt').write_text('another application wrote this')
            raise OSError('simulated publication failure')
        method = publish(part, destination, cancel)
        calls.append(destination)
        return method
    monkeypatch.setattr(engine, 'publish_verified', interrupted)
    output = tmp_path / 'rollback.mkv'
    with pytest.raises(OSError, match='publication failure'):
        run_job(build_plan(source, Settings(mode='split_time', split_seconds=2.5)), str(output))
    assert not calls[0].exists()
    assert list(destination_folder(output).iterdir()) == [destination_folder(output) / 'foreign.txt']
    assert not list(tmp_path.glob('.frameshrink-split-*'))
