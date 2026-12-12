"""Measure the exact source analysis without encoding or writing a media file."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from compressor import __version__
from compressor.media import probe


def measure(source, repeat):
    times = []
    first_signature = None
    details = {}
    for _ in range(repeat):
        start = perf_counter()
        info = probe(source)
        times.append(round(perf_counter() - start, 3))
        timestamps = info.packet_index.get("timestamps")
        keys = info.packet_index.get("keyframes", [])
        details = {
            "source_bytes": info.size,
            "duration_seconds": info.duration,
            "packets_per_stream": info.packet_counts,
            "bytes_per_stream": info.packet_sizes,
            "keyframes": len(keys),
            "keyframes_sha256": hashlib.sha256(repr(keys).encode("ascii")).hexdigest(),
            "timeline_sha256": hashlib.sha256(timestamps).hexdigest() if timestamps is not None else None,
        }
        if first_signature is not None and details != first_signature:
            raise RuntimeError("重复分析的媒体索引不一致，请检查源文件是否改变。")
        first_signature = details
    return {"version": __version__, **details, "analysis_seconds": times, "median_seconds": median(times)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1, metavar="1..10")
    options = parser.parse_args()
    print(json.dumps(measure(options.video.resolve(strict=True), options.repeat), indent=2))
