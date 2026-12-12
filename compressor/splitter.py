"""Keyframe-aligned stream-copy splitting, with strict measured limits.

Only an exclusively created output folder is published, after every part passes
size, packet-payload/timeline, metadata, attachment and decode-start checks.
"""
import copy
from bisect import bisect_right
from contextlib import ExitStack
import csv
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import shutil
import struct
import tempfile
import time

from .media import finite_number, probe
from .isobmff import chapter_stream_indices

MODES = {"split_size", "split_time", "split_both"}
MAX_PARTS = 10_000


def destination_folder(output):
    path = Path(output)
    return path.with_name(path.stem + "_parts")


def build_split_plan(info, settings):
    from .planner import Plan, SOURCE_SUFFIXES
    cap = settings.target_bytes if settings.mode != 'split_time' else None
    plan = Plan(info, settings, info.video.get('codec_name', ''), 0,
                [{'index': s['index'], 'codec': 'copy', 'reason': '拆分原样保留全部音轨，不执行自动删轨或音频压缩。'} for s in info.audios],
                [s['index'] for s in info.streams], cap, 0, [], [], info.size, info.suffix)
    if not info.video or info.duration <= 0:
        plan.errors.append('未找到有效视频或时长。')
    if info.suffix not in SOURCE_SUFFIXES:
        plan.errors.append('拆分当前支持 MKV、MP4、MOV、M4V 和 WebM，并保持原封装。')
    if cap is not None and (not isinstance(cap, int) or not 0 < cap < info.size):
        plan.errors.append('每段大小上限必须大于零，并且严格小于原文件大小。')
    elif cap is not None and info.packet_index.get('max_video_gop_bytes', 0) >= cap:
        plan.errors.append(f'单个关键帧区间的视频数据已达 {info.packet_index["max_video_gop_bytes"]:,} 字节，超过上限，无法在不重编码的情况下拆分。')
    if settings.mode != 'split_size' and (not math.isfinite(settings.split_seconds) or settings.split_seconds <= 0):
        plan.errors.append('每段时长上限必须为有限正数。')
    if info.packet_index.get('error') and info.packet_index['error'] != '发现未支持的视频附加元数据':
        plan.errors.append('没有可靠的关键帧时间轴，请重新分析源视频。')
    plan.notes = ['仅复制原码流，不重新编码；保留全部音轨、字幕、附件及原封装，压缩高级设置不参与拆分。',
                  '切点选择可用关键帧；每段可能短于时长上限、或小于大小上限。组合模式取先到的限制。',
                  '段内时间戳按共同偏移归零；章节按所属区间裁切并保留标题，不能保持原整片时长和全局绝对时间戳。',
                  '逐段实测大小及时长；任一关键帧区间无法满足上限时停止，不丢帧、不偷偷重新编码。',
                  '校验全部轨道的包内容与时间轴、附件和视频规格，并抽检每段开头；不全片逐帧解码。',
                  '结果保存到独立的 _parts 文件夹，全部校验通过后才交付；取消不留半套成品。']
    return plan


def _first(info):
    value = info.packet_index.get('first_time')
    return float(value) if value is not None else finite_number(info.video.get('start_time'))


def _keys(info):
    first = _first(info)
    if info.packet_index.get('subtitle_index_error'):
        raise RuntimeError('字幕缺少可靠结束时间或字幕索引过大，无法保证原样拆分；未改写或丢弃字幕。')
    merged = []
    for start, end in sorted(info.packet_index.get('subtitle_spans', [])):
        if merged and start < merged[-1][1] - .0021:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    starts = [v[0] for v in merged]
    keys = []
    for _, stamp in info.packet_index.get('keyframes', []):
        index = bisect_right(starts, stamp - .0021) - 1
        if index >= 0 and merged[index][0] + .0021 < stamp < merged[index][1] - .0021:
            continue
        if stamp > first + .00001:
            keys.append(round(float(stamp) - first, 9))
    return sorted(set(keys))


def initial_cuts(plan):
    keys = _keys(plan.info)
    if not keys:
        if plan.target_bytes or plan.settings.split_seconds < plan.info.duration:
            raise RuntimeError('没有内部可用关键帧，或可用关键帧均被跨界字幕覆盖，不能在不改码流的情况下按上限拆分。')
        return []
    seconds = plan.settings.split_seconds if plan.settings.mode != 'split_size' else float('inf')
    if plan.target_bytes:
        seconds = min(seconds, plan.info.duration * plan.target_bytes / max(1, plan.info.size) * .90)
    # Leave room for B-frame/audio packet boundaries. Actual limits are checked.
    seconds = max(.001, seconds - min(.15, seconds * .05))
    cuts, start, previous = [], 0., 0.
    for key in keys:
        if key - start > seconds:
            cut = previous if previous > start else key
            cuts.append(cut)
            start = cut
        previous = key
    if plan.info.duration - start > seconds and previous > start:
        cuts.append(previous)
    # Keep Windows command lines bounded; oversize coarse chunks are refined.
    if len(cuts) > 512:
        step = math.ceil(len(cuts) / 512)
        cuts = cuts[step - 1::step]
    return cuts


def _segment(info, cuts, folder, cancel, progress, percent, telemetry, command_progress=None):
    from . import engine as e
    folder.mkdir()
    manifest = folder / 'segments.csv'
    segment_options = ['-segment_times', ','.join(f'{v:.9f}' for v in cuts)] if cuts else ['-segment_time', '1000000000']
    maps = ['-map', '0']
    for index in sorted(chapter_stream_indices(info)):
        maps += ['-map', f'-0:{index}']
    command = [e._tool('ffmpeg'), '-hide_banner', '-nostdin', '-y', '-v', 'warning',
               '-xerror', '-progress', 'pipe:1', '-nostats', '-copyts',
               '-itsoffset', f'{-_first(info):.9f}', '-noautorotate', '-i', info.path,
               *maps, '-c', 'copy', '-copytb', '1', '-map_metadata', '0', '-map_chapters', '-1',
               '-avoid_negative_ts', 'disabled', '-f', 'segment',
               '-reference_stream', f'v:{next(i for i, s in enumerate([s for s in info.streams if s.get("codec_type") == "video"]) if s["index"] == info.video["index"])}',
               *segment_options,
               '-segment_time_delta', '0.000002', '-reset_timestamps', '1',
               '-segment_format_options', 'avoid_negative_ts=disabled',
               '-segment_list', str(manifest), '-segment_list_type', 'csv',
               str(folder / ('part-%05d' + info.suffix))]
    e.log_command(command_progress or progress, '原码流拆分', command)
    e._run_encode(command, info.duration, progress, cancel, percent, None, '拆分 · 复制原码流',
                  (lambda d: telemetry(dict(d, unit='包'))) if telemetry else None,
                  frame_total=info.packet_counts.get(info.video['index']))
    rows = list(csv.reader(manifest.read_text(encoding='utf-8').splitlines()))
    if not rows or (cuts and len(rows) < 2):
        raise RuntimeError('关键帧不足，未能生成多个有效分段；请增大上限或使用可独立切分的视频。')
    return [{'path': folder / Path(row[0]).name, 'start': float(row[1]),
             'end': float(rows[i + 1][1]) if i + 1 < len(rows) else max(float(row[2]), info.duration)}
            for i, row in enumerate(rows)]


def _chapter_list(info, origin, end):
    result = []
    for chapter in info.raw.get('chapters', []):
        start, stop = max(origin, float(chapter['start_time'])), min(end, float(chapter['end_time']))
        if stop > start:
            value = copy.deepcopy(chapter)
            value['start_time'], value['end_time'] = str(max(0., start - origin)), str(stop - origin)
            result.append(value)
    return result


def _escape(value):
    return str(value).replace('\\', '\\\\').replace('=', '\\=').replace(';', '\\;').replace('#', '\\#').replace('\n', '\\\n').replace('\r', '')


def _chapters(part, original, origin, span, cancel, progress, percent):
    from . import engine as e
    expected = _chapter_list(original, origin, origin + span)
    if not expected:
        return expected
    metadata = part.with_suffix('.ffmetadata')
    text = [';FFMETADATA1']
    for ch in expected:
        text += ['[CHAPTER]', 'TIMEBASE=1/1000000', f'START={round(float(ch["start_time"]) * 1e6)}',
                 f'END={round(float(ch["end_time"]) * 1e6)}']
        text += [f'{_escape(k)}={_escape(v)}' for k, v in ch.get('tags', {}).items()]
    metadata.write_text('\n'.join(text) + '\n', encoding='utf-8')
    replacement = part.with_name(part.stem + '-chapters' + part.suffix)
    command = [e._tool('ffmpeg'), '-hide_banner', '-nostdin', '-y', '-v', 'warning', '-xerror',
               '-progress', 'pipe:1', '-nostats', '-copyts', '-noautorotate', '-i', str(part),
               '-f', 'ffmetadata', '-i', str(metadata), '-map', '0', '-c', 'copy', '-copytb', '1',
               '-map_metadata', '0', '-map_chapters', '1', '-avoid_negative_ts', 'disabled', str(replacement)]
    e.log_command(progress, '保留分段章节', command)
    e._run_encode(command, span, lambda p, m: None, cancel, percent, None, '拆分 · 章节')
    replacement.replace(part)
    return expected


def _packet_digest(info, origin, digests, counts, cancel, percent, progress, fraction, telemetry, timelines, writing, index_mapping):
    from . import engine as e
    from .progress import ProgressEstimator
    command = [e._tool('ffprobe'), '-v', 'error', '-show_packets', '-show_data_hash', 'sha256',
               '-show_entries', 'packet=stream_index,pts_time,duration_time,data_hash',
               '-of', 'compact=p=0:nk=0', info.path]
    estimator = ProgressEstimator(info.duration, clock=getattr(cancel, 'active_clock', None),
                                  frame_total=sum(info.packet_counts.values()))
    last, n = time.monotonic(), 0
    for line in e._lines(command, cancel, percent):
        fields = dict(v.split('=', 1) for v in line.split('|') if '=' in v)
        if 'stream_index' not in fields:
            continue
        i = int(fields['stream_index'])
        if i not in index_mapping:
            continue
        i = index_mapping[i]
        try:
            pts = float(fields['pts_time']) + origin
            duration = float(fields.get('duration_time', '0'))
            digest = fields['data_hash']
            if not math.isfinite(pts) or not math.isfinite(duration) or not digest.startswith('SHA256:') or len(digest) != 71:
                raise ValueError()
        except (KeyError, ValueError, ArithmeticError):
            raise RuntimeError(f'轨道 {i} 缺少有效数据包时间戳或内容哈希，不能证明原样拆分。')
        if writing:
            timelines[i].write(struct.pack('<dd', pts, duration))
        else:
            expected = timelines[i].read(16)
            if len(expected) != 16:
                raise RuntimeError('分段多出了原轨道没有的数据包。')
            old_pts, old_duration = struct.unpack('<dd', expected)
            if abs(pts - old_pts) > .0021 or abs(duration - old_duration) > .0021:
                raise RuntimeError(f'轨道 {i} 的数据包时间轴改变：{old_pts:.6f} → {pts:.6f}。')
        if i not in digests:
            digests[i] = hashlib.sha256()
        digests[i].update((digest + '\n').encode())
        counts[i] = counts.get(i, 0) + 1
        n += 1
        if time.monotonic() - last >= 1:
            last = time.monotonic()
            progress(fraction, f'拆分校验 · 全轨道包内容与时间轴：{n:,} 包 · {Path(info.path).name}')
            if telemetry:
                telemetry(dict(estimator.update({'frame': n}, '拆分校验 · 全轨道包内容与时间轴'), unit='包'))
    if telemetry:
        telemetry(dict(estimator.update({'frame': n, 'progress': 'end'}, '拆分校验 · 全轨道包内容与时间轴'), unit='包'))


def _properties(plan, actual, chapters):
    from . import engine as e
    expected = copy.copy(plan)
    expected.settings = copy.deepcopy(plan.settings)
    expected.info = copy.copy(plan.info)
    expected.info.raw = copy.deepcopy(plan.info.raw)
    expected.info.streams = copy.deepcopy(plan.info.streams)
    old_chapters = chapter_stream_indices(plan.info)
    new_chapters = chapter_stream_indices(actual)
    expected.info.streams = [s for s in expected.info.streams if s['index'] not in old_chapters]
    actual = copy.copy(actual)
    actual.streams = [s for s in actual.streams if s['index'] not in new_chapters]
    expected.info.duration = actual.duration
    expected.info.raw['chapters'] = chapters
    for stream in expected.info.streams:
        # Audio packet starts differ at boundaries. Full-packet comparison below
        # checks the original common timeline, including audio/subtitles.
        stream.pop('start_time', None)
    expected.settings.width = expected.settings.height = 0
    expected.settings.pixel_format = 'source'
    failures = e.verify_properties(expected, actual)
    if failures:
        raise RuntimeError('分段媒体规格未原样保留：' + '；'.join(failures))


def _verify_decode_start(info, cancel, percent):
    """A key flag alone is insufficient: open GOP leading frames can be lost."""
    from . import engine as e
    result = {}
    for stream in info.streams:
        if stream.get('codec_type') != 'video' or stream.get('disposition', {}).get('attached_pic'):
            continue
        command = [e._tool('ffprobe'), '-v', 'error', '-err_detect', 'explode',
                   '-select_streams', str(stream['index']), '-read_intervals', '%+#64',
                   '-show_packets', '-show_frames', '-show_entries',
                   'packet=pts_time:frame=best_effort_timestamp_time', '-of', 'compact=p=1:nk=0', info.path]
        packets, frames = [], []
        for line in e._lines(command, cancel, percent):
            kind, _, fields = line.partition('|')
            if kind not in ('packet', 'frame'):
                continue
            field = 'pts_time' if kind == 'packet' else 'best_effort_timestamp_time'
            timestamps = dict(v.split('=', 1) for v in fields.split('|') if '=' in v)
            value = finite_number(timestamps.get(field), float('nan'))
            if not math.isfinite(value):
                raise RuntimeError('段首缺少可校验的帧时间戳。')
            (packets if kind == 'packet' else frames).append(value)
        packets.sort()
        frames.sort()
        if not frames or len(packets) != len(frames) or any(abs(a - b) > .0021 for a, b in zip(packets, frames)):
            raise RuntimeError('分段开头无法完整独立解码，可能是开放 GOP／非独立关键帧；请放宽限制或使用可独立切分的源视频。未丢帧交付。')
        result[stream['index']] = len(frames)
    return result


def run_split(plan, output_path, progress, cancel, telemetry=None):
    from . import engine as e
    from .matroska import preserve_container_hdr
    output = Path(output_path).resolve()
    destination = destination_folder(output)
    if destination.exists():
        raise FileExistsError(f'拆分结果文件夹已存在：{destination}')
    original = plan.info
    before = Path(original.path).stat()
    fingerprint = original.raw.get('source_fingerprint')
    if fingerprint and (before.st_size, before.st_mtime_ns) != (fingerprint['size'], fingerprint['mtime_ns']):
        raise RuntimeError('原文件自分析后发生改变，请重新添加并分析。')
    percent = plan.settings.resource_percent
    cap = plan.target_bytes
    time_cap = plan.settings.split_seconds if plan.settings.mode != 'split_size' else None
    if shutil.disk_usage(output.parent).free < original.size * 1.1 + 16 * 1024**2:
        raise RuntimeError('输出磁盘空间不足：原码流拆分总大小接近原文件，还需分段封装及临时空间。')
    if not original.packet_index.get('keyframes'):
        progress(0, '拆分准备 · 建立关键帧索引，不解码整片。')
        original = probe(original.path, exact=True, cancel=cancel)
        plan = copy.deepcopy(plan)
        plan.info = original
    if cap and original.packet_index.get('max_video_gop_bytes', 0) >= cap:
        raise RuntimeError('单个关键帧区间已超过大小上限，不能原样拆分；请增大上限。')
    cuts = initial_cuts(plan)
    with tempfile.TemporaryDirectory(prefix='.frameshrink-split-', dir=output.parent) as temporary, ExitStack() as stack:
        work = Path(temporary)
        sequence = 0
        progress(.01, '拆分 · 按关键帧复制全部轨道。')
        pending = _segment(original, cuts, work / 'initial', cancel,
                           lambda p, m: progress(.02 + p * .48, m), percent, telemetry, progress)
        accepted = []
        while pending:
            e._check_cancel(cancel)
            part = pending.pop(0)
            span = part['end'] - part['start']
            origin = _first(original) + part['start']
            chapters = _chapters(part['path'], original, origin, span, cancel, progress, percent)
            preserve_container_hdr(original.path, part['path'])
            actual = probe(part['path'], exact=True, cancel=cancel)
            # Measure the packet span, including negative audio/preroll starts.
            begin = min([finite_number(s.get('start_time')) for s in actual.streams
                         if s.get('codec_type') != 'attachment'] or [0.])
            duration = max(actual.duration, actual.packet_index.get('packet_end', 0)) - min(0., begin)
            oversized = (cap is not None and actual.size >= cap) or (time_cap is not None and duration > time_cap + .000001)
            if oversized:
                keys = _keys(actual)
                if not keys:
                    raise RuntimeError(f'单个关键帧区间无法满足上限（实测 {actual.size:,} 字节／{duration:.3f} 秒）。请增大大小或时长；不会重编码或丢帧。')
                sequence += 1
                progress(.50, f'拆分 · 第 {sequence} 次细分超限段，仅复制该段。')
                children = _segment(actual, [keys[len(keys) // 2]], work / f'refine-{sequence}', cancel,
                                    lambda p, m: progress(.50, m), percent, telemetry, progress)
                for child in children:
                    child['start'] += part['start'] + _first(actual)
                    child['end'] += part['start'] + _first(actual)
                children[-1]['end'] = part['end']
                pending[0:0] = children
                part['path'].unlink()
            else:
                _properties(plan, actual, chapters)
                part.update(info=actual, bytes=actual.size, duration=duration)
                accepted.append(part)
            if len(accepted) + len(pending) > MAX_PARTS:
                raise RuntimeError('拆分超过 10,000 段，请增大每段上限。')
        accepted.sort(key=lambda p: p['start'])
        expected_hashes, expected_counts, actual_hashes, actual_counts = {}, {}, {}, {}
        chapter_indices = chapter_stream_indices(original)
        media_streams = [s for s in original.streams if s['index'] not in chapter_indices]
        timelines = {s['index']: stack.enter_context((work / f'timeline-{s["index"]}.bin').open('w+b')) for s in media_streams}
        progress(.75, '拆分校验 · 读取原始全部轨道包内容，不重新解码整片。')
        _packet_digest(original, -_first(original), expected_hashes, expected_counts, cancel, percent, progress, .75, telemetry, timelines, True,
                       {s['index']: s['index'] for s in media_streams})
        for fp in timelines.values():
            fp.seek(0)
        source_extra = e._attachment_hashes(original, cancel, percent)
        for number, part in enumerate(accepted, 1):
            actual = part['info']
            progress(.80 + .15 * number / len(accepted), f'拆分校验 · 第 {number}/{len(accepted)} 段')
            out_chapters = chapter_stream_indices(actual)
            out_streams = [s for s in actual.streams if s['index'] not in out_chapters]
            mapping = {out['index']: old['index'] for old, out in zip(media_streams, out_streams)}
            _packet_digest(actual, part['start'], actual_hashes, actual_counts, cancel, percent, progress, .85, telemetry, timelines, False, mapping)
            extra = e._attachment_hashes(actual, cancel, percent)
            for stream, dest_stream in zip(media_streams, out_streams):
                if stream.get('codec_type') == 'attachment' and source_extra.get(stream['index']) != extra.get(dest_stream['index']):
                    raise RuntimeError('分段附件内容改变，未交付。')
            part['decode_start_frames'] = _verify_decode_start(actual, cancel, percent)
        if expected_counts != actual_counts or {i: h.hexdigest() for i, h in expected_hashes.items()} != {i: h.hexdigest() for i, h in actual_hashes.items()}:
            raise RuntimeError('拆分前后全轨道包内容或时间轴不一致，未交付；没有通过重新编码掩盖差异。')
        after = Path(original.path).stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError('原文件在拆分过程中改变，未交付。')
        e._check_cancel(cancel)
        parts = [{'path': str(destination / f'{output.stem}_part{n:05d}{original.suffix}'),
                  'source_start_seconds': p['start'], 'bytes': p['bytes'], 'duration_seconds': p['duration'],
                  'decode_start_frames': p['decode_start_frames']}
                 for n, p in enumerate(accepted, 1)]
        report = {'version': 1, 'operation': 'split', 'source': original.path, 'output': str(destination),
                  'settings': asdict(plan.settings), 'parts': parts, 'log_path': getattr(progress, 'log_path', None),
                  'checks': {'size': True, 'duration': True, 'properties': True, 'packet_payloads_and_timestamps': True,
                             'attachments': True, 'decode_samples': True, 'full_decode': False},
                  'packet_counts': expected_counts, 'notes': plan.notes}
        report['regenerated_chapter_track_indices'] = sorted(chapter_indices)
        staged_report = work / 'split.report.json'
        if getattr(cancel, "watch_item", None):
            report["watch_item"] = cancel.watch_item
        staged_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        published, created = [], False
        try:
            destination.mkdir()
            created = True
            for part, record in zip(accepted, parts):
                e.publish_verified(part['path'], Path(record['path']), cancel)
                published.append(Path(record['path']))
            report_path = destination / 'split.report.json'
            e.publish_verified(staged_report, report_path, cancel)
            published.append(report_path)
        except BaseException:
            for path in reversed(published):
                path.unlink(missing_ok=True)
            if created:
                try:
                    destination.rmdir()
                except OSError:
                    pass  # Never remove files created by someone else.
            raise
        progress(1, f'拆分完成：{len(parts)} 段；全部原轨道包内容与时间轴校验通过。')
        return {'path': str(destination), 'size': sum(p['bytes'] for p in parts), 'target_bytes': cap,
                'report_path': str(report_path), 'warnings': [], 'checks': report['checks'],
                'validation_mode': 'split_copy', 'packets_verified': expected_counts.get(original.video['index'], 0),
                'frames_verified': None, 'parts': parts}
