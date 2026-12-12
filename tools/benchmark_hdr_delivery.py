"""Time one real HEVC/PQ encode at a time. Each run gets a new MKV, JSON and log.

Use a continuous MKV clip with one HEVC Main 10 stream and at most one AAC
track. Run cases in alternating order on an otherwise idle GPU. For 'raw',
pass the delivery report of a FrameShrink run on the very same clip.
"""
import argparse
import datetime
from fractions import Fraction
import json
from pathlib import Path
import re
import subprocess
import sys
import time


def probe_header(source):
    command = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(source)]
    return json.loads(subprocess.check_output(command))


def handbrake_command(exe, source, output, header):
    streams = header["streams"]
    video = streams[0]
    width, height = str(video["width"]), str(video["height"])
    ranges = {"pc": "full", "tv": "limited"}
    command = [str(exe), "--min-duration", "0", "--previews", "1:0", "-f", "av_mkv",
               "-e", "nvenc_h265_10bit", "--enable-hw-decoding", "nvdec",
               "--encoder-preset", "slowest", "-q", "20", "--vfr", "--crop-mode", "none",
               "-w", width, "-l", height, "-X", width, "-Y", height,
               "--color-range", ranges[video["color_range"]], "--no-comb-detect", "--no-decomb",
               "--no-deinterlace", "--no-detelecine", "-x",
               "tune=hq:rc=vbr:multipass=fullres:rc-lookahead=32:spatial-aq=1:temporal-aq=1"]
    audio = ["-a", "1", "-E", "copy:aac"] if len(streams) == 2 else ["-a", "none"]
    return command + audio + ["-i", str(source), "-o", str(output)]


def frameshrink_run(source, output, log_path):
    from compressor.engine import run_job
    from compressor.media import probe
    from compressor.planner import Settings, build_plan

    metrics = []
    start = time.perf_counter()
    info = probe(source)
    source_seconds = time.perf_counter() - start
    settings = Settings(mode="quality", quality=20, encoder="hevc_nvenc", decode_mode="auto",
                        nvenc_split="auto", preset="best", validation_mode="fast")
    plan = build_plan(info, settings)
    with log_path.open("x", encoding="utf-8") as logfile:
        def log(progress, message):
            if progress in (0, 1) or message != getattr(log, "last", None):
                logfile.write(f"{time.perf_counter()-start:.3f} {progress:.5f} {message}\n")
                logfile.flush()
                log.last = message

        result = run_job(plan, str(output), progress=log, telemetry=metrics.append)
    wall = time.perf_counter() - start
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    if report["decode_pipeline"] != "cuda":
        raise ValueError(f"FrameShrink did not use NVDEC: {report['decode_pipeline']}")
    finished = next(m for m in metrics if m.get("finished") and m["phase"].startswith("最高画质"))
    return dict(wall_s=wall, encode_s=finished["elapsed_seconds"], frames=finished["frame"],
                encode_fps=finished["frame"] / finished["elapsed_seconds"], source_scan_s=source_seconds,
                report=result["report_path"], cmd=report["attempts"][0]["command"], checks=result["checks"],
                measured_stages=report.get("timings"))


def raw_command(report_path, source, output, case, frame_rate):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    settings = report["settings"]
    if (report["encoder"] != "hevc_nvenc" or report["decode_pipeline"] != "cuda"
            or settings["mode"] != "quality" or settings["quality"] != 20
            or settings["preset"] != "best" or settings["nvenc_split"] != "auto"
            or len(report["attempts"]) != 1):
        raise ValueError("Raw replay requires the single-pass NVDEC/P7/CQ20 delivery under comparison")
    command = list(report["attempts"][0]["command"])
    if Path(command[command.index("-i") + 1]).resolve() != source or "-hwaccel" not in command:
        raise ValueError("Select a hardware delivery report from the same source")
    if case == "raw-without-chroma-bsf":
        index = next(i for i, v in enumerate(command) if v.startswith("-bsf:") and
                     command[i + 1].startswith("hevc_metadata=chroma_sample_loc_type="))
        del command[index:index+2]
    elif case == "raw-handbrake-controls":
        # libhb/encavcodec.c sets these after selecting the NVENC preset.
        # At exactly 60 fps its GOP is 605 frames, as observed in the output.
        gop = int((Fraction(frame_rate) + Fraction(1, 2)) * 10)
        command[-1:-1] = ["-g:0", str(gop), "-init_qpI:0", "18", "-init_qpP:0", "20", "-init_qpB:0", "22"]
    command[-1] = str(output)
    return command


def external_run(command, case, log_path):
    start = time.perf_counter()
    with log_path.open("xb") as logfile:
        subprocess.run(command, stdout=logfile, stderr=subprocess.STDOUT, check=True)
    wall = time.perf_counter() - start
    text = log_path.read_text(encoding="utf-8", errors="replace")
    if case == "handbrake":
        if "decoder: nvdec hwaccel" not in text or "average encoding speed for job is" not in text:
            raise ValueError(f"HandBrake NVDEC or completion could not be verified in {log_path}")
        fps = float(re.search(r"average encoding speed for job is ([0-9.]+) fps", text).group(1))
        return dict(wall_s=wall, encode_fps=fps, cmd=command)
    frames = int(re.findall(r"^frame=(\d+)$", text, re.M)[-1])
    return dict(wall_s=wall, frames=frames, encode_fps=frames / wall, cmd=command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("case", choices=["frameshrink", "handbrake", "raw", "raw-without-chroma-bsf",
                                         "raw-handbrake-controls"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--cli", type=Path, help="official HandBrakeCLI executable")
    parser.add_argument("--report", type=Path, help="FrameShrink delivery report for raw replay")
    parser.add_argument("--engine-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    sys.path.insert(0, str(args.engine_root.resolve()))
    source, output = args.source.resolve(), args.output.resolve()
    log, record = output.with_suffix(".log"), output.with_suffix(".json")
    if output.suffix.lower() != ".mkv" or any(p.exists() for p in (output, log, record)):
        parser.error("Use a new .mkv filename and benchmark identifier")
    if (args.case == "handbrake" and not args.cli) or (args.case.startswith("raw") and not args.report):
        parser.error("HandBrake needs --cli and raw replay needs --report")
    output.parent.mkdir(parents=True, exist_ok=True)
    header = probe_header(source)
    codecs = [s["codec_name"] for s in header["streams"]]
    video = header["streams"][0]
    if (source.suffix.lower() != ".mkv" or codecs not in (["hevc"], ["hevc", "aac"])
            or video["pix_fmt"] != "yuv420p10le" or video["color_transfer"] != "smpte2084"):
        parser.error("Expected a HEVC 10-bit PQ MKV, optionally with one AAC track")
    if video.get("color_range") not in ("pc", "tv") or video.get("sample_aspect_ratio", "1:1") != "1:1":
        parser.error("Use a clip with known range and square pixels for this matched comparison")
    started = datetime.datetime.now().astimezone().isoformat()
    if args.case == "frameshrink":
        result = frameshrink_run(source, output, log)
    else:
        if args.case == "handbrake":
            command = handbrake_command(args.cli.resolve(), source, output, header)
        else:
            command = raw_command(args.report, source, output, args.case, video["r_frame_rate"])
        result = external_run(command, args.case, log)
    result.update(app=args.case, started=started, output=str(output), bytes=output.stat().st_size)
    record.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{args.case}: {result['encode_fps']:.2f} fps, {result['wall_s']:.2f} seconds; {record}")


if __name__ == "__main__":
    main()
