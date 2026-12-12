"""Read explicit QuickTime chapter track references without loading mdat/moov."""
import struct


def chapter_stream_indices(info):
    if info.suffix not in ('.mp4', '.mov', '.m4v') or not info.raw.get('chapters'):
        return set()
    ids = set()
    with open(info.path, 'rb') as fp:
        def boxes(start, end):
            position = start
            while position + 8 <= end:
                fp.seek(position)
                size, kind = struct.unpack('>I4s', fp.read(8))
                header = 8
                if size == 1:
                    size = struct.unpack('>Q', fp.read(8))[0]
                    header = 16
                elif size == 0:
                    size = end - position
                if size < header or position + size > end:
                    raise RuntimeError('MP4/MOV 元数据边界无效，不能可靠保留章节。')
                yield kind, position + header, position + size
                position += size
        def visit(start, end, path):
            for kind, body, stop in boxes(start, end):
                if kind != path[0]:
                    continue
                if len(path) > 1:
                    visit(body, stop, path[1:])
                else:
                    if (stop - body) % 4 or stop - body > 4096:
                        raise RuntimeError('MP4/MOV 章节轨道引用无效。')
                    fp.seek(body)
                    data = fp.read(stop - body)
                    ids.update(v[0] for v in struct.iter_unpack('>I', data))
        visit(0, info.size, (b'moov', b'trak', b'tref', b'chap'))
    result = set()
    for stream in info.streams:
        try:
            track_id = int(str(stream.get('id', '')), 0)
        except ValueError:
            continue
        if track_id in ids:
            if stream.get('codec_type') != 'data' or stream.get('codec_tag_string') != 'text':
                raise RuntimeError('发现未支持的章节引用轨道，不能原样拆分。')
            result.add(stream['index'])
    return result
