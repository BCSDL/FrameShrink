#!/bin/sh
set -eu
# All media are synthetic and are generated outside the checked-in fixtures.
ffmpeg -y -v error -f lavfi -i testsrc2=size=640x360:rate=60 -f lavfi -i sine=sample_rate=48000 -t 5 -c:v libx264 -pix_fmt yuv420p -crf 12 -profile:v main -bf 2 -colorspace bt709 -c:a aac -ar 48000 -ac 2 -movflags +faststart Fixtures/strict.mp4
ffmpeg -y -v error -f lavfi -i testsrc2=size=640x360:rate=24 -f lavfi -i sine=r=48000 -t 6 -c:v libx264 -preset ultrafast -crf 8 -pix_fmt yuv420p -c:a aac Fixtures/source.mp4
ffmpeg -y -v error -f lavfi -i testsrc2=size=160x96:rate=120 -f lavfi -i sine=frequency=440:sample_rate=48000 -t 2 -c:v libx264 -bf 3 -pix_fmt yuv420p -c:a aac Fixtures/highrate.mp4
srt=$(mktemp)
meta=$(mktemp)
trap 'rm -f "$srt" "$meta"' EXIT
cat >"$srt" <<'SRT'
1
00:00:00,250 --> 00:00:00,750
First caption

2
00:00:01,000 --> 00:00:01,500
Second caption
SRT
cat >"$meta" <<'META'
;FFMETADATA1
[CHAPTER]
TIMEBASE=1/1000
START=0
END=1000
title=First
[CHAPTER]
TIMEBASE=1/1000
START=1000
END=2000
title=Second
META
ffmpeg -y -v error -i Fixtures/highrate.mp4 -f srt -i "$srt" -f ffmetadata -i "$meta" -map 0:v -map 0:a -map 1:s -map_chapters -1 -c copy -c:s mov_text Fixtures/captions.mp4
ffmpeg -y -v error -i Fixtures/highrate.mp4 -f ffmetadata -i "$meta" -map 0:v -map 0:a -map_chapters 1 -c copy Fixtures/chapters.mp4
ffmpeg -y -v error -i Fixtures/strict.mp4 -map 0:v -map 0:a -map 0:a -map 0:a -map 0:a -map 0:a -map 0:a \
  -c:v copy -c:a pcm_f32le -ar 48000 -ac 2 -disposition:a:0 default Fixtures/six.mkv
ffmpeg -y -v error -f lavfi -i testsrc2=size=320x180:rate=30 -t 6 -an -c:v libx264 -g 30 -sc_threshold 0 -bf 0 -pix_fmt yuv420p Fixtures/segments.mp4
