"""Host regression for the native split engine shared by Android and iOS.

Run python -B -m tools.verify_native_split --cc C:/msys64/ucrt64/bin/gcc.exe
Use --sample /path/to/obs.mkv to repeat the 512 MiB / 54 s combined check.
Requires FFmpeg 8.1 development libraries and ffmpeg/ffprobe on PATH.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from tools.artifact_cleanup import ROOT, scratch
from tools.verify_mobile_parts import audit


DRIVER = r"""
#include <stdlib.h>
#include <stdio.h>
#include "FSSplit.h"

static int cancel_at(void *p, int progress) {
    return progress >= *(int *)p;
}

int main(int argc, char **argv) {
    if (argc != 6 && argc != 7) return 2;
    char err[1024] = {0};
    int stop = atoi(argv[5]);
    int n = argc == 7
        ? fs_split_resume(argv[1], argv[2], argv[6], atoll(argv[3]), atoll(argv[4]),
                          cancel_at, &stop, err, sizeof(err))
        : fs_split(argv[1], argv[2], atoll(argv[3]), atoll(argv[4]), cancel_at, &stop, err, sizeof(err));
    if (n < 1) { fprintf(stderr, "%s\n", err); return 1; }
    printf("%d\n", n);
    return 0;
}
"""


def compile_driver(work, compiler):
    cc = shutil.which(compiler)
    if not cc:
        raise RuntimeError("Specify the C compiler with --cc")
    cc = Path(cc).resolve()
    source = ROOT / "mobile-local/ios/Sources"
    binary = work / ("split.exe" if os.name == "nt" else "split")
    (work / "driver.c").write_text(DRIVER, encoding="ascii")
    env = dict(os.environ, PATH=str(cc.parent) + os.pathsep + os.environ["PATH"],
               TMPDIR=str(work), TEMP=str(work), TMP=str(work))
    subprocess.run([cc, "-std=c11", "-O2", "-DFSR_NATIVE_ENGINE", "-I", source,
                    "driver.c", source / "FSSplit.c", "-lavformat", "-lavcodec", "-lavutil",
                    "-o", binary], cwd=work, env=env, check=True, timeout=120)
    return binary, env


def make_sample(work):
    sample = work / "fixture.mkv"
    args = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i",
            "testsrc2=size=320x180:rate=30:duration=8", "-f", "lavfi", "-i",
            "anullsrc=r=48000:cl=7.1:d=8", "-map", "0:v", *(["-map", "1:a"] * 6),
            "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
            "-color_range", "tv", "-colorspace", "bt2020nc", "-color_trc", "smpte2084",
            "-color_primaries", "bt2020", "-vf", "format=yuv420p10le,setparams=range=tv:"
            "color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc", "-x265-params",
            "keyint=30:bframes=3:b-adapt=0:open-gop=0:log-level=error:pools=4:"
            "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)"
            "L(10000000,1):max-cll=1000,400", "-c:a", "pcm_f32le"]
    for i in range(6):
        args.extend([f"-metadata:s:a:{i}", f"title=Track{i+1}"])
    subprocess.run([*args, sample], cwd=work, timeout=120, check=True)
    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cc", default="cc")
    parser.add_argument("--sample", type=Path)
    parser.add_argument("--mib", type=int, default=512)
    parser.add_argument("--seconds", type=float, default=54)
    args = parser.parse_args()
    with scratch("mobile-native-split") as work:
        binary, env = compile_driver(work, args.cc)
        if args.sample:
            if args.sample.suffix.lower() != ".mkv" or not args.sample.is_file():
                parser.error("Expected a six-track HDR10 MKV")
            sample = work / "input.mkv"
            # The Windows test executable only receives relative ASCII paths.
            try:
                os.link(args.sample.resolve(), sample)
            except OSError:
                shutil.copyfile(args.sample, sample)
        else:
            sample = make_sample(work)

        def check(label, cap, micros, *, stop=101, existing=False, reject=False, checkpoint=None):
            out = work / label
            out.mkdir()
            before = {"part-00002.mkv": b"previous"} if existing else {}
            for name, data in before.items():
                (out / name).write_bytes(data)
            started = time.monotonic()
            proc = subprocess.run([binary, sample.name, label, str(cap), str(micros), str(stop),
                                   *([checkpoint.name] if checkpoint else [])],
                                  capture_output=True, cwd=work, env=env, timeout=1200)
            elapsed = round(time.monotonic() - started, 3)
            if reject:
                if proc.returncode != 1 or {p.name for p in out.iterdir()} != set(before):
                    raise RuntimeError(f"Unexpected success, crash, or partial outputs on {label}")
                if any((out / p).read_bytes() != data for p, data in before.items()):
                    raise RuntimeError("Changed an existing file")
                print(label, "rejected cleanly", flush=True)
                return
            if proc.returncode:
                raise RuntimeError(proc.stderr.decode("utf8", errors="replace")[-500:])
            result = audit(sample, out, cap, micros)
            if len(result["parts"]) < 2 or len(result["parts"]) != int(proc.stdout):
                raise RuntimeError("Unexpected number of outputs")
            print(json.dumps(dict(test=label, seconds=elapsed, **result)), flush=True)

        if args.sample:
            check("device-fixture", args.mib * 1048576, round(args.seconds * 1e6))
        else:
            check("size", 30_000_000, 0)
            check("duration", 0, 3_100_000)
            check("both", 30_000_000, 2_150_000)
            check("too-small", 0, 400_000, reject=True)
            check("cancel", 30_000_000, 0, stop=45, reject=True)
            check("collision", 30_000_000, 0, existing=True, reject=True)
            state = work / "checkpoint"
            state.mkdir()
            check("interrupted", 0, 2_100_000, checkpoint=state, stop=55, reject=True)
            before = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in state.glob("*.ready")}
            if not before or list(state.glob("*.work")):
                raise RuntimeError("No cleanly closed range survived cancellation")
            check("resumed", 0, 2_100_000, checkpoint=state)
            for path, stamp in before.items():
                if stamp != (path.stat().st_ino, path.stat().st_mtime_ns):
                    raise RuntimeError("Resumed job rewrote a finished range")
            check("limit", 0, 2_000_000, checkpoint=state)
            if not list(state.glob("*.divide")):
                raise RuntimeError("Fixture did not trigger a refinement")
            stamps = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in state.glob("*.ready")}
            check("repeat", 0, 2_000_000, checkpoint=state)
            if stamps != {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in state.glob("*.ready")}:
                raise RuntimeError("Repeating a refined job must reuse all valid files")


if __name__ == "__main__":
    main()
