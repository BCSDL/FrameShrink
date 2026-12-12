"""Compare every decoded video frame with the source using FFmpeg SSIM."""
import argparse
import json
from pathlib import Path
import re
import subprocess


def video_info(path):
    result = subprocess.check_output([
        "ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,pix_fmt,nb_read_packets", "-of", "json", str(path)
    ])
    stream, = json.loads(result)["streams"]
    return stream


def compare(source, reference, output):
    if video_info(output) != reference:
        raise ValueError(f"Video frame count, dimensions or pixel format differ for {output.name}")
    # This experiment uses CFR AVC with one packet per frame. Use frame
    # numbers so differing container time bases cannot shift the comparison.
    graph = ("[0:v:0]settb=1/1000,setpts=N[a];[1:v:0]settb=1/1000,setpts=N[b];"
             "[a][b]ssim=shortest=1[result]")
    result = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-v", "info",
                             "-threads", "3", "-i", str(source), "-threads", "3", "-i", str(output),
                             "-filter_complex_threads", "3", "-filter_complex", graph, "-map", "[result]",
                             "-fps_mode", "passthrough", "-progress", "pipe:1", "-f", "null", "-"],
                            check=True, capture_output=True, text=True, encoding="utf8", errors="replace")
    frames = int(re.findall(r"^frame=(\d+)$", result.stdout, re.MULTILINE)[-1])
    if frames != int(reference["nb_read_packets"]):
        raise ValueError(f"Only {frames} frames were compared for {output.name}")
    match = re.search(r"SSIM Y:[^\n]+ All:([0-9.]+)", result.stderr)
    if not match:
        raise ValueError("FFmpeg did not report a complete SSIM result")
    return {"file": output.name, "frames": frames, "bytes": output.stat().st_size, "ssim": float(match[1])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("outputs", nargs="+", type=Path)
    args = parser.parse_args()
    reference = video_info(args.source)
    print(json.dumps([compare(args.source, reference, path) for path in args.outputs], indent=2))
