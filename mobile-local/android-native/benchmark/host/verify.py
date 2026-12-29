"""Exercise the Android app's pure Java recovery code, with real host FFmpeg."""
from pathlib import Path
import json
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT))
from tools.artifact_cleanup import scratch


def verify():
    src = HERE.parents[1] / "src/main/java/org/frameshrink/systemcodec"
    sources = ["AudioPolicy", "AudioTempo", "Mp4Edit", "HdrGuard", "SegmentEncoder", "PendingExport", "CheckpointStore"]
    with scratch("android-recovery") as work:
        def run(*args):
            subprocess.run([str(x) for x in args], cwd=work, check=True)

        run("javac", "-encoding", "UTF-8", "--release", "8", "-d", work,
            *(src / f"{name}.java" for name in sources), HERE / "RecoveryTest.java")
        for codec, fmt in [("h264", "yuv420p"), ("hevc", "yuv420p10le")]:
            hevc = codec == "hevc"
            run("ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=7:d=125",
                "-vf", "setpts=PTS+floor(N/70)*0.11/TB", "-fps_mode", "passthrough", "-pix_fmt", fmt,
                "-c:v", "libx265" if hevc else "libx264", "-preset", "ultrafast",
                *(["-x265-params", "pools=2:log-level=error"] if hevc else []),
                "-g", 24, "-bf", 2, "-video_track_timescale", 90000, f"{codec}.mp4")
        run("ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=128x72:r=120:d=4",
            "-f", "lavfi", "-i", "sine=f=432:r=48000:d=4", "-itsoffset", "0.25", "-f", "lavfi",
            "-i", "sine=f=640:r=44100:d=3.75", "-map", "0:v", "-map", "1:a", "-map", "2:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "tempo.mp4")
        run("java", "-cp", work, "org.frameshrink.systemcodec.RecoveryTest")
        for factor in (0.5, 2):
            dest = work / f"retimed{factor}.mp4"
            data = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", dest])
            video, first, delayed = json.loads(data)["streams"]
            assert int(video["nb_frames"]) == 480
            assert abs(float(video["duration"]) - 4 / factor) < .005
            assert [a["sample_rate"] for a in (first, delayed)] == ["48000", "44100"]
            assert abs(float(delayed["start_time"]) - .25 / factor) < .06
            run("ffmpeg", "-v", "error", "-xerror", "-i", dest, "-map", "0", "-f", "null", "-")
            print(f"{factor}x 120 fps 2x AAC delayed audio and full decode passed")


if __name__ == "__main__":
    verify()
