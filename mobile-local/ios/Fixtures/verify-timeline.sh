#!/bin/sh
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
swiftc Sources/MovieTimeline.swift Fixtures/CheckTimeline.swift -o "$work/clock"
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
