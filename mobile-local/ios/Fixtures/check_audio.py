"""Verify the Swift remuxer on individual audio formats and six OBS-style tracks."""
from pathlib import Path
import json
import subprocess
import sys


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args], check=True)


def tracks(path):
    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "a", "-show_streams", "-show_packets",
        "-show_data_hash", "sha256", "-of", "json", path]))
    result = []
    for stream in probe["streams"]:
        fields = ("codec_name", "codec_tag_string", "profile", "sample_fmt", "sample_rate",
                  "channels", "channel_layout", "bits_per_sample", "bits_per_raw_sample",
                  "extradata_hash", "time_base", "start_pts", "duration_ts", "tags", "disposition")
        packets = [(p["pts"], p.get("duration"), p["data_hash"], p.get("side_data_list"))
                   for p in probe["packets"] if p["stream_index"] == stream["index"]]
        assert packets
        result.append(([stream.get(f) for f in fields], packets))
    return result


def check(work, encoder, ext, channels, count=1):
    src, out = work / f"audio-in.{ext}", work / f"audio-out.{ext}"
    inputs, maps = [], []
    for index in range(count):
        inputs += ["-f", "lavfi", "-i", f"sine=frequency={300+100*index}:sample_rate=48000:duration=2"]
        maps += ["-map", f"{index+1}:a"]
    ffmpeg("-y", "-i", work / "encoded.mp4", *inputs, "-map", "0:v", *maps, "-map_chapters", "-1",
           "-c:v", "copy", "-c:a", encoder, "-ac", str(channels), "-strict", "-2", src)
    out.unlink(missing_ok=True)
    subprocess.run([work / "replace", src, work / "encoded.mp4", out], check=True)
    a, b = tracks(src), tracks(out)
    assert len(a) == count and a == b, (encoder, ext, channels, count)
    ffmpeg("-i", out, "-map", "0:a", "-f", "null", "-")
    print(f"Audio preserved: {encoder}, {ext}, {channels} channels, {count} tracks", flush=True)


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    for codec in ("aac", "alac", "ac3", "eac3", "flac", "libmp3lame", "libopus"):
        check(folder, codec, "mp4", 6 if codec in ("ac3", "eac3") else 2)
    for codec in ("pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"):
        check(folder, codec, "mov", 2)
    check(folder, "pcm_f32le", "mov", 2, 6)
