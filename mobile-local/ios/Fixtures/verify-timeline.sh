#!/bin/sh
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
swiftc Sources/MovieTimeline.swift Sources/AVCColour.swift Fixtures/CheckTimeline.swift -o "$work/clock"
ffmpeg -v error -i Fixtures/chapters.mp4 -map 0:a:0 -map_chapters -1 -af atempo=0.5 -c:a aac "$work/audio.m4a"
"$work/clock" Fixtures/chapters.mp4 "$work/slow.mp4" 0.5 2 "$work/audio.m4a"
python3 - "$work/slow.mp4" <<'PY'
import json, subprocess, sys
def probe(path, *flags):
    return json.loads(subprocess.check_output(["ffprobe","-v","error",*flags,"-of","json",path]))
def packets(path):
    return probe(path,"-select_streams","v","-show_packets","-show_data_hash","sha256")["packets"]
before, after = packets("Fixtures/chapters.mp4"), packets(sys.argv[1])
assert len(before) == len(after) == 240
for a,b in zip(before,after):
    assert a["data_hash"] == b["data_hash"] and abs(float(a["pts_time"])*2 - float(b["pts_time"])) < .000003
chapters = probe(sys.argv[1],"-show_chapters")["chapters"]
assert [(c["tags"]["title"],float(c["start_time"]),float(c["end_time"])) for c in chapters] == [("First",0,2),("Second",2,4)]
print("240 retimed B-frame packets, timestamps, two chapter titles and ranges verified with ffprobe")
PY

# Recreate the hardware writer's zero-based, no-B-frame output and its
# unsolicited BT.709 defaults on an input with unspecified transfer/primaries.
swiftc Sources/MovieTimeline.swift Sources/AVCColour.swift Fixtures/CheckReplace.swift -o "$work/replace"
ffmpeg -v error -i Fixtures/captions.mp4 -i Fixtures/chapters.mp4 \
    -map 0:v:0 -map 0:a:0 -map 1:a:0 -map 0:s:0 -map_chapters 1 \
    -metadata title=Repack -metadata:s:a:1 language=fra -c copy \
    -c:v libx264 -bf 3 -colorspace bt709 -color_range tv -color_primaries unknown -color_trc unknown \
    -movflags +faststart "$work/source.mp4"
ffmpeg -v error -i "$work/source.mp4" -map 0:v:0 -map_chapters -1 -c:v libx264 -bf 0 \
    -vf setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=limited \
    -color_range tv -colorspace bt709 -color_primaries bt709 -color_trc bt709 "$work/encoded.mp4"
"$work/replace" "$work/source.mp4" "$work/encoded.mp4" "$work/result.mp4"
ffmpeg -v error -xerror -i "$work/result.mp4" -map 0:v -map 0:a -f null -
python3 - "$work" <<'PY'
from pathlib import Path
import json, subprocess, sys
def inspect(name):
    path = Path(sys.argv[1]) / (name + ".mp4")
    return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_chapters",
        "-show_streams", "-show_packets", "-show_data_hash", "sha256", "-show_format", "-of", "json", path]))
def packets(info, index):
    return [(p["pts_time"], p.get("duration_time"), p["data_hash"]) for p in info["packets"] if p["stream_index"] == index]
source, encoded, result = map(inspect, ("source", "encoded", "result"))
assert source["chapters"] == result["chapters"] and len(result["chapters"]) == 2
assert result["format"]["tags"]["title"] == "Repack"
assert len(source["streams"]) == len(result["streams"]) >= 4
for i in range(1, len(source["streams"])):
    a, b = source["streams"][i], result["streams"][i]
    for field in ("codec_name", "time_base", "tags", "extradata_hash", "duration_ts"):
        assert a.get(field) == b.get(field), (i,field)
    assert packets(source,i) == packets(result,i), i
original, fresh, final = (m["streams"][0] for m in (source, encoded, result))
assert original["has_b_frames"] > 0 and final["has_b_frames"] == 0
assert fresh["color_primaries"] == fresh["color_transfer"] == "bt709"
for key in ("color_primaries", "color_transfer", "color_space", "color_range", "sample_aspect_ratio"):
    assert original.get(key) == final.get(key), (key,original.get(key),final.get(key))
assert len(packets(result,0)) == 240 and packets(result,0) == packets(encoded,0)
assert sorted(p[0] for p in packets(source,0)) == sorted(p[0] for p in packets(result,0))
print("Verified video replacement, VUI, presentation timing, both AAC tracks, subtitle, chapters and tags")
PY

# Exercise the same Swift sample-table code as the device. This tests
# preservation of compressed samples, not a player's decoder availability.
python3 Fixtures/check_audio.py "$work"
