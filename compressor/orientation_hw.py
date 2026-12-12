"""Select lossless NVENC only after the actual rotated video passes a preflight."""
import os

from . import engine


def encoding_command(info, command, slot, settings, cancel, progress, encoder):
    stream = info.video
    codec = stream.get("codec_name")
    if (settings.acceleration == "cpu" or settings.encoder in {"cpu", "software", "libx264", "libx265"}
            or codec not in {"h264", "hevc"} or stream.get("pix_fmt") != "yuv420p"
            or stream.get("color_transfer") in {"smpte2084", "arib-std-b67"} or engine._hdr_params(info)):
        return command, encoder
    nvenc = codec + "_nvenc"
    available = [d for d in engine.capabilities()["devices"]
                 if d.get("usable") and d.get("kind") == "nvenc" and nvenc in d.get("encoders", [])]
    if not available:
        return command, encoder
    chosen = next((d for d in available if d["index"] == settings.gpu_index), available[0])
    # Replace only the software encoder's private options. Preserve the same
    # filters, time base, metadata, packet mapping and other streams' settings.
    codec_flag = f"-c:{slot}"
    start = command.index(codec_flag)
    converted = list(command)
    overrides = {f"-preset:{slot}", f"-crf:{slot}", f"-qp:{slot}", f"-x265-params:{slot}"}
    while converted[start + 2] in overrides:
        del converted[start + 2:start + 4]
    converted[start:start + 2] = _nvenc_options(slot, nvenc, chosen["index"])

    mapping_end = command.index("-i") + 2
    # Test the same source, orientation filter and resulting dimensions. Some
    # small frames and codec/GPU pairs fail despite passing generic discovery.
    test = [*command[:mapping_end], "-map", f"0:{stream['index']}", "-frames:v", "3"]
    for flag in (f"-filter:{slot}", f"-vf:{slot}", "-vf"):
        if flag in command:
            test += ["-vf", command[command.index(flag) + 1]]
            break
    test += [*_nvenc_options("v", nvenc, chosen["index"]), "-f", "null", os.devnull]
    engine.log_command(progress, "方向变换 · 无损硬编预检", test)
    try:
        for _ in engine._lines(test, cancel, settings.resource_percent):
            pass
    except engine.Cancelled:
        raise
    except RuntimeError as exc:
        progress(0, f"此素材的 {nvenc} 无损预检失败，使用 {encoder}。{str(exc)[-200:]}")
        return command, encoder
    return converted, nvenc


def _nvenc_options(slot, encoder, gpu):
    return [f"-c:{slot}", encoder, f"-gpu:{slot}", str(gpu), f"-preset:{slot}", "p5",
            f"-tune:{slot}", "lossless", f"-rc:{slot}", "constqp", f"-qp:{slot}", "0"]
