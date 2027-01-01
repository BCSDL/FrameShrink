"""Test the same streaming MP4 matrix parser used by HarmonyOS on the host."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess

import pytest


@pytest.fixture(autouse=True)
def isolate_ui_preferences():
    # No Qt, native HarmonyOS runtime or device needed for the parser.
    pass


@pytest.fixture(scope="module")
def matrix(tmp_path_factory):
    compiler = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")
    if not compiler:
        pytest.skip("C++17 compiler required")
    work = tmp_path_factory.mktemp("harmony-display")
    header = Path(__file__).resolve().parents[1] / "mobile-local/harmony/entry/src/main/cpp/display.h"
    shutil.copyfile(header, work / "display.h")
    (work / "main.cpp").write_text(r"""
#include "display.h"
#include <fstream>
#include <iostream>
int main(int argc, char **argv) {
    if (argc < 3 || argc > 4) return 2;
    std::ifstream src(argv[1], std::ios::binary | std::ios::ate);
    try {
        int64_t gap = argc == 4 ? std::stoll(argv[3]) : 0;
        auto patch = display::make([&](int64_t pos, uint8_t *data, size_t size) {
            if (pos >= 16 && pos < 16 + gap) throw std::runtime_error("read mdat");
            src.seekg(pos < 16 ? pos : pos - gap);
            if (!src.read(reinterpret_cast<char *>(data), size)) throw std::runtime_error("EOF");
        }, int64_t(src.tellg()) + gap, std::stoi(argv[2]));
        std::cout << patch.offset << ' ' << patch.tracks;
        for (auto value : patch.data) std::cout << ' ' << int(value);
        return 0;
    } catch (const std::exception &) { return 1; }
}
""", encoding="ascii")
    exe = work / ("display.exe" if os.name == "nt" else "display")
    flags = ["-save-temps=obj"] if os.name == "nt" else []
    subprocess.run([compiler, *flags, "-std=c++17", "-Wall", "-Wextra", "-Werror", "main.cpp", "-o", exe.name],
                   cwd=work, check=True, env=dict(os.environ, TEMP=str(work), TMP=str(work), TMPDIR=str(work)))

    def run(path, op, reject=False, gap=0):
        result = subprocess.run([exe, path.name, str(op), str(gap)], cwd=path.parent,
                                capture_output=True, timeout=10)
        if reject:
            assert result.returncode == 1 and not result.stdout
            return
        result.check_returncode()
        offset, tracks, *values = map(int, result.stdout.split())
        return offset, tracks, bytes(values)

    return run


def atom(kind, data):
    return struct.pack(">I4s", len(data) + 8, kind) + data


def synthetic(tx=0, version=0, tracks=1, perspective=0):
    matrix = struct.pack(">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
    movie = atom(b"mvhd", bytes(36) + matrix)
    tk = (bytes([version]) + bytes(39 + 12 * bool(version)) +
          struct.pack(">9iII", 0, 65536, perspective, -65536, 0, 0, tx, 0, 1 << 30, 640 << 16, 360 << 16))
    track = atom(b"trak", atom(b"tkhd", tk) + atom(b"mdia", atom(b"hdlr", bytes(8) + b"vide")))
    return atom(b"moov", movie + track * tracks)


def test_chain_anchored_matrix_and_validate_box_boundaries(tmp_path, matrix):
    path = tmp_path / "test.mp4"
    for version in (0, 1):
        path.write_bytes(synthetic(360 << 16, version))
        offset, n, patch = matrix(path, 1)
        assert offset == 144 + 12 * version
        assert n == 1
        assert struct.unpack(">9i", patch) == (-65536, 0, 0, 0, -65536, 0, 640 << 16, 360 << 16, 1 << 30)
    for bad in (b"", synthetic()[:-1], synthetic(tracks=2), synthetic(perspective=1),
                synthetic(1), synthetic(version=2), synthetic() * 2, synthetic() + atom(b"moof", b""),
                struct.pack(">I4sQ", 1, b"mdat", (1 << 64) - 1) + synthetic()):
        path.write_bytes(bad)
        matrix(path, 1, reject=True)
    path.write_bytes(synthetic())
    matrix(path, 0, reject=True)
    matrix(path, 6, reject=True)


def test_trailing_moov_beyond_4gib(tmp_path, matrix):
    # Model a large mdat by mapping only its two boundaries, no large file on disk.
    path = tmp_path / "virtual.mp4"
    gap = (1 << 32) + 137
    path.write_bytes(struct.pack(">I4sQ", 1, b"mdat", gap + 16) + synthetic())
    offset, n, patch = matrix(path, 3, gap=gap)
    assert (offset, n) == (gap + 16 + 144, 1)
    assert struct.unpack(">9i", patch) == (65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)


@pytest.mark.integration
def test_hdr_six_tracks_unchanged_for_all_directions(tmp_path, matrix):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")
    if b"libx265" not in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"]):
        pytest.skip("Requires a 10-bit capable libx265 build")
    src = tmp_path / "input.mp4"
    args = ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=30:d=1"]
    for track in range(6):
        args += ["-f", "lavfi", "-i", f"sine=frequency={300+100*track}:sample_rate=48000:duration=1"]
    for track in range(7):
        args += ["-map", str(track)]
    subprocess.run([*args, "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-preset", "ultrafast",
                    "-color_trc", "smpte2084", "-color_primaries", "bt2020", "-colorspace", "bt2020nc",
                    "-x265-params", "pools=1:log-level=error:colorprim=9:transfer=16:colormatrix=9:"
                    "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):"
                    "max-cll=1000,400", "-c:a", "aac", src], check=True)

    def data(path):
        info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_data_hash", "sha256",
            "-show_packets", "-show_streams", "-of", "json", path]))
        video, *sounds = info["streams"]
        assert video["pix_fmt"] == "yuv420p10le" and video["color_transfer"] == "smpte2084"
        assert len(sounds) == 6
        return [(p["stream_index"], p["pts"], p["dts"], p["data_hash"]) for p in info["packets"]]

    reference = data(src)
    for op, expected in enumerate([(0, 1, -1, 0), (-1, 0, 0, -1), (0, -1, 1, 0),
                                   (-1, 0, 0, 1), (1, 0, 0, -1)], 1):
        offset, n, patch = matrix(src, op)
        assert n == 7 and len(patch) == 36
        a, b, _, c, d, *_ = struct.unpack(">9i", patch)
        assert (a, b, c, d) == tuple(i * 65536 for i in expected)
        dest = tmp_path / f"out-{op}.mp4"
        original = src.read_bytes()
        dest.write_bytes(original[:offset] + patch + original[offset+36:])
        assert data(dest) == reference
