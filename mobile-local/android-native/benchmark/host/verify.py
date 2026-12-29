"""Exercise the Android app's pure Java recovery code, with real host FFmpeg."""
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT))
from tools.artifact_cleanup import scratch


def verify():
    src = HERE.parents[1] / "src/main/java/org/frameshrink/systemcodec"
    sources = ["AudioPolicy", "Mp4Edit", "HdrGuard", "SegmentEncoder", "PendingExport", "CheckpointStore"]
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
        run("java", "-cp", work, "org.frameshrink.systemcodec.RecoveryTest")


if __name__ == "__main__":
    verify()
