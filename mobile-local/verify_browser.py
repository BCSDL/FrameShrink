"""Exercise the offline UI, strict cap, cancellation and output using real browser engines."""
import argparse
from array import array
import json
import zipfile
from fractions import Fraction
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
from threading import Thread

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.artifact_cleanup import scratch

class Static(SimpleHTTPRequestHandler):
    def do_GET(self):
        if not self.server.online:
            self.send_error(503)
            return
        super().do_GET()

    def log_message(self, *args):
        pass

def ff(*args):
    return subprocess.check_output(["ffmpeg", "-v", "error", *map(str, args)])

def audio_hash(path):
    return ff("-i", path, "-map", "0:a", "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-")

def verify(browser, http, source, target, fixtures):
    http.online = True
    context = browser.new_context(viewport={"width": 390, "height": 844}, accept_downloads=True, locale="zh-CN")
    page = context.new_page()
    page.goto(f"http://127.0.0.1:{http.server_port}/")
    page.wait_for_function("document.querySelector('#offline').textContent === '可离线使用'")
    page.fill("#cap", "0.34")
    page.locator("#cap").blur()
    page.reload()
    page.wait_for_function("!!navigator.serviceWorker.controller")
    assert page.input_value("#cap") == "0.34"
    assert page.locator("#source").input_value() == ""
    # Refuse every origin request; this also exercises WebKit ports where the
    # automation-layer offline switch interrupts navigation before SW dispatch.
    http.online = False
    page.reload()
    assert page.title() == "帧度 · 本地视频处理"
    assert page.locator("#codecMode").input_value() == "cpu"
    page.locator("#codecMode").evaluate("e => e.closest('details').open = true")
    page.wait_for_function("document.querySelector('#codecSupport').textContent.includes('AAC')")
    assert "HEVC" in page.locator("#codecSupport").inner_text()
    page.locator("#codecMode").evaluate("e => e.closest('details').open = false")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.set_input_files("#source", source)
    page.fill("#cap", "0.22")
    page.click("#start")
    page.click("#cancel")
    page.wait_for_function("document.querySelector('#status').textContent === '已取消'")
    page.click("#start")
    page.wait_for_function("!document.querySelector('#start').disabled", timeout=120000)
    message = page.locator("#status").inner_text()
    assert page.locator("#save").is_visible(), message
    with page.expect_download() as download:
        page.click("#save")
    download.value.save_as(target)
    assert target.stat().st_size < int(.22 * 1048576)
    assert audio_hash(source) == audio_hash(target)
    ff("-xerror", "-i", target, "-map", "0", "-f", "null", "-")
    page.fill("#cap", "8")
    page.click("#start")
    with page.expect_download() as original:
        page.click("#save")
    original.value.save_as(target)
    assert target.read_bytes() == source.read_bytes()
    page.fill("#cap", ".001")
    page.click("#start")
    page.wait_for_function("!document.querySelector('#start').disabled", timeout=90000)
    assert page.locator("#save").is_hidden()
    assert "未生成成品" in page.locator("#status").inner_text()
    verify_edits(page, target, fixtures)
    verify_cpu_codecs(page, target, fixtures[-1])
    verify_split(page, target)
    verify_merge(page, target)
    context.close()
    return message

def media(path, *args):
    return json.loads(subprocess.check_output(["ffprobe", "-v", "error", *args, "-of", "json", path]))


def make_edits(directory):
    plain = directory / "highrate.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=128x96:r=120:d=2", "-f", "lavfi", "-i", "sine=f=440:r=48000:d=2",
       "-c:v", "libx264", "-bf", "2", "-crf", "18", "-c:a", "aac", "-b:a", "96k", plain)
    subtitles = directory / "sub.srt"
    subtitles.write_text("1\n00:00:00,200 --> 00:00:00,700\nFirst\n\n2\n00:00:01,000 --> 00:00:01,500\nSecond\n")
    chapters = directory / "chapters.txt"
    chapters.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=A\n"
                        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=2000\ntitle=B\n")
    files = []
    for ext, sub in [("mp4", "mov_text"), ("mkv", "srt")]:
        file = directory / ("chapters." + ext)
        ff("-i", plain, "-i", subtitles, "-i", chapters, "-map", "0:v", "-map", "0:a", "-map", "1:s",
           "-map_chapters", "2", "-c", "copy", "-c:s", sub, file)
        files.append(file)
    hdr=directory/"hdr.mp4"
    params=("log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
            "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400")
    ff("-f","lavfi","-i","testsrc2=s=128x96:r=24:d=0.5","-c:v","libx265","-preset","ultrafast",
       "-pix_fmt","yuv420p10le","-x265-params",params,hdr)
    return [*files,hdr]


def video_packets(path):
    return media(path, "-select_streams", "v:0", "-show_packets", "-show_entries",
                 "packet=pts_time,data_hash", "-show_data_hash", "sha256")["packets"]


def frequency(path):
    data = array("h", ff("-ss", "0.2", "-i", path, "-map", "0:a", "-t", "0.5", "-ac", "1", "-ar", "48000",
                         "-f", "s16le", "-"))
    rising = [i for i in range(1, len(data)) if data[i - 1] < 0 <= data[i]]
    assert len(rising) > 2
    return (len(rising) - 1) * 48000 / (rising[-1] - rising[0])


def run_edit(page, mode, file, dest, **values):
    page.select_option("#mode", mode)
    page.set_input_files("#source", file)
    if mode in {"speed","combined"}:
        page.locator("#speedOpts details").evaluate("(el) => el.open = true")
        page.fill("#speed", values["speed"])
        page.fill("#fps", values.get("fps", ""))
        page.locator("#pitch").set_checked(values.get("pitch", False))
    if mode == "combined":
        page.fill("#cap", "0.06")
    if mode == "orient":
        page.select_option("#angle", "90")
        page.select_option("#mirror", "horizontal")
        page.select_option("#method", values["method"])
    page.click("#start")
    page.wait_for_function("!document.querySelector('#start').disabled", timeout=240000)
    assert page.locator("#save").is_visible(), (mode, file.name, values, page.locator("#status").inner_text())
    with page.expect_download() as download:
        page.click("#save")
    download.value.save_as(dest)


def verify_edits(page, target, fixtures):
    source, mkv, hdr = fixtures
    src_packets = video_packets(source)
    for path, speed in [(source, 2), (source, .5), (mkv, 2)]:
        output = target.with_suffix(path.suffix)
        run_edit(page, "speed", path, output, speed=str(speed))
        old = video_packets(path)
        new = video_packets(output)
        assert len(old) == len(new) == 240
        for a, b in zip(old, new):
            assert a["data_hash"] == b["data_hash"] and abs(float(a["pts_time"])/speed-float(b["pts_time"])) < .0011
        info = media(output, "-show_streams", "-show_chapters")
        assert float(Fraction(info["streams"][0]["avg_frame_rate"])) == 120*speed
        assert abs(frequency(output) - 440) < 5
        assert [c["tags"]["title"] for c in info["chapters"]] == ["A", "B"]
        assert abs(float(info["chapters"][1]["start_time"])-1/speed) < .002
        before = media(path, "-select_streams", "s", "-show_packets")["packets"]
        after = media(output, "-select_streams", "s", "-show_packets")["packets"]
        a_cues, b_cues = ([q for q in seq if int(q["size"]) > 2] for seq in (before, after))
        assert len(a_cues) == len(b_cues) == 2
        for a, b in zip(a_cues, b_cues):
            assert abs(float(a["duration_time"])/speed-float(b["duration_time"])) < .002
            assert abs(float(a["pts_time"])/speed-float(b["pts_time"])) < .002

    run_edit(page, "speed", source, target, speed="3/2", fps="90", pitch=True)
    v = media(target, "-select_streams", "v", "-count_frames", "-show_streams")["streams"][0]
    assert int(v["nb_read_frames"]) == 120 and abs(frequency(target)-660)<5
    run_edit(page, "combined", source, target, speed="2")
    assert target.stat().st_size < int(.06*1048576) and len(video_packets(target)) == len(src_packets)
    assert abs(frequency(target)-440) < 5
    run_edit(page, "quality", source, target)
    pix = ("-map","0:v","-fps_mode","passthrough","-threads","1","-f","hash","-hash","sha256","-")
    assert ff("-i", source, *pix) == ff("-i", target, *pix)
    expected=ff("-noautorotate", "-i", source,"-vf","transpose=clock,hflip", *pix)
    for method in ("pixels", "metadata"):
        run_edit(page,"orient",source,target,method=method)
        v=media(target,"-show_streams")["streams"][0]
        assert (v["width"],v["height"]) == ((96,128) if method=="pixels" else (128,96))
        assert ff("-i", target, *pix) == expected and audio_hash(target) == audio_hash(source)
        if method=="metadata":
            assert target.stat().st_size == source.stat().st_size
            assert 1 <= sum(a!=b for a,b in zip(source.read_bytes(),target.read_bytes())) <= 36

    run_edit(page, "orient", hdr, target, method="metadata")
    assert hdr.stat().st_size == target.stat().st_size
    assert 1 <= sum(a != b for a,b in zip(hdr.read_bytes(),target.read_bytes())) <= 36
    def hdr_info(path):
        frames=media(path,"-read_intervals","%+#8","-select_streams","v:0","-show_frames")["frames"]
        return {m["side_data_type"]:m for m in frames[0].get("side_data_list",[])
                if m["side_data_type"] in {"Content light level metadata","Mastering display metadata"}}
    before=hdr_info(hdr)
    assert len(before)==2 and before==hdr_info(target)
    page.select_option("#mode","speed")
    page.fill("#speed","2")
    page.fill("#fps","")
    page.click("#start")
    page.wait_for_function("!document.querySelector('#start').disabled",timeout=120000)
    assert page.locator("#save").is_hidden() and "HDR" in page.locator("#status").inner_text()


def audio_signature(path):
    data = media(path, "-select_streams", "a", "-show_data_hash", "sha256", "-show_entries",
                 "stream=codec_name,sample_rate,channels,channel_layout,sample_fmt,bits_per_sample,"
                 "bits_per_raw_sample,extradata_hash:stream_disposition:stream_tags=language,title:"
                 "packet=stream_index,pts_time,duration_time,size,data_hash:packet_side_data")
    # Interleaving between tracks may change. Each track's ordered packets must match.
    return data["streams"], sorted(data["packets"], key=lambda p: p["stream_index"])


def verify_cpu_codecs(page, target, hdr):
    def submit():
        page.click("#start")
        page.wait_for_function("!document.querySelector('#start').disabled", timeout=120000)
        return page.locator("#status").inner_text()

    page.select_option("#mode", "size")
    page.locator("#codecOpts").evaluate("e => e.open = true")
    conversion = page.locator("#convertToH264")
    assert not conversion.is_checked()
    for encoder, codecs in [
        ("libx265", ["pcm_f32le"] * 6),
        ("libx264", ["pcm_f32le", "flac", "ac3", "libmp3lame", "aac", "eac3"]),
    ]:
        source = target.with_name(encoder + "-audio.mkv")
        cmd = ["-y", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=24:d=1"]
        for i in range(len(codecs)):
            cmd += ["-f", "lavfi", "-i", f"sine=f={400 + i * 100}:r=48000:d=1"]
        cmd += ["-map", "0:v"]
        for i, codec in enumerate(codecs):
            cmd += ["-map", f"{i+1}:a", f"-c:a:{i}", codec, f"-metadata:s:a:{i}", f"title=Track{i + 1}"]
        if encoder == "libx265":
            cmd += ["-x265-params", "pools=2:log-level=error"]
        ff(*cmd, "-c:v", encoder, "-preset", "ultrafast", "-crf", "10", "-pix_fmt", "yuv420p", "-ac", "2",
           "-disposition:a:0", "default", "-color_range", "tv", "-colorspace", "bt709",
           "-color_primaries", "bt709", "-color_trc", "bt709", source)
        cap = source.stat().st_size - 19000
        page.set_input_files("#source", source)
        assert not conversion.is_checked()
        page.fill("#cap", str(cap / 1048576))
        if encoder == "libx265":
            assert "高级视频设置" in submit() and page.locator("#save").is_hidden()
            conversion.set_checked(True)
        message = submit()
        assert page.locator("#save").is_visible(), message
        assert ("已转为 H.264" in message) == (encoder == "libx265")
        with page.expect_download() as download:
            page.click("#save")
        output = target.with_suffix(".mkv")
        download.value.save_as(output)
        assert 0 < output.stat().st_size < cap < source.stat().st_size
        original_audio = audio_signature(source)
        assert len(original_audio[0]) == 6 and original_audio[1] and original_audio == audio_signature(output)
        assert media(output, "-select_streams", "v", "-show_streams")["streams"][0]["codec_name"] == "h264"
        assert sorted(p["pts_time"] for p in video_packets(source)) == sorted(p["pts_time"] for p in video_packets(output))
        ff("-xerror", "-i", output, "-map", "0", "-f", "null", "-")
    page.fill("#cap", "0.001")
    assert "保留音轨" in submit() and page.locator("#save").is_hidden()
    page.select_option("#mode", "speed")
    assert conversion.is_hidden()
    page.fill("#speed", "2")
    assert "音频变速" in submit() and page.locator("#save").is_hidden()
    page.select_option("#mode", "size")
    ten_bit = target.with_name("ten-bit.mkv")
    ff("-y", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=24:d=0.5", "-c:v", "libx265",
       "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params", "pools=2:log-level=error", ten_bit)
    page.set_input_files("#source", ten_bit)
    conversion.set_checked(True)
    assert "8 位 SDR" in submit() and page.locator("#save").is_hidden()
    page.set_input_files("#source", hdr)
    conversion.set_checked(True)
    assert "HDR" in submit() and page.locator("#save").is_hidden()


def verify_split(page, target):
    source = target.with_name("split-input.mp4")
    ff("-y", "-f","lavfi","-i","testsrc2=s=160x96:r=30:d=3", "-f","lavfi","-i","sine=r=48000:d=3",
       "-c:v","libx264","-preset","ultrafast","-crf","14","-g","15","-keyint_min","15","-sc_threshold","0",
       "-bf","0","-c:a","aac","-b:a","96k",source)
    source_packets=video_packets(source)
    page.select_option("#mode","split")
    page.set_input_files("#source",source)
    limit=source.stat().st_size//2
    for size, seconds in [(limit,None),(None,1.4),(limit,1.4),(64,0.01)]:
        page.fill("#partMiB",str(size/1048576) if size else "")
        page.fill("#partSec",str(seconds) if seconds else "")
        # The final failure exercises the muxer's limits, not HTML min validation.
        if size==64:
            page.fill("#partMiB","0.002")
        page.click("#start")
        page.wait_for_function("!document.querySelector('#start').disabled", timeout=120000)
        if size==64:
            assert page.locator("#save").is_hidden() and "未生成成品" in page.locator("#status").inner_text()
            continue
        assert page.locator("#save").is_visible(), page.locator("#status").inner_text()
        with page.expect_download() as dl:
            page.click("#save")
        archive=target.with_suffix(".zip")
        dl.value.save_as(archive)
        hashes=[]
        with zipfile.ZipFile(archive) as z:
            assert z.testzip() is None and len(z.namelist())>=2
            for entry in z.infolist():
                if size: assert entry.file_size<size
                target.write_bytes(z.read(entry))
                if seconds:
                    duration=float(media(target,"-show_format")["format"]["duration"])
                    assert duration<=seconds
                ff("-xerror","-i",target,"-map","0:v","-map","0:a","-f","null","-")
                hashes.extend(row["data_hash"] for row in video_packets(target))
        assert hashes==[row["data_hash"] for row in source_packets]


def verify_merge(page, target):
    """Exercise the offline worker and all post-merge modes, including a new worker after validation."""
    def run(mode, dest=None, reject=False):
        page.select_option("#mode", mode)
        if mode in {"size", "combined"}:
            page.fill("#cap", "0.12")
        if mode in {"speed", "combined"}:
            page.fill("#speed", "2")
            page.fill("#fps", "")
            page.locator("#pitch").set_checked(False)
        if mode == "orient":
            page.select_option("#angle", "90")
            page.select_option("#mirror", "horizontal")
            page.select_option("#method", "metadata")
        if mode == "split":
            page.fill("#partMiB", "")
            page.fill("#partSec", "1.6")
        page.click("#start")
        page.wait_for_function("!document.querySelector('#start').disabled", timeout=180000)
        status = page.locator("#status").inner_text()
        if reject:
            assert page.locator("#save").is_hidden() and "未生成成品" in status, status
            return
        assert page.locator("#save").is_visible(), (mode, status)
        with page.expect_download() as dl:
            page.click("#save")
        dl.value.save_as(dest or target)

    def payloads(path):
        return [p["data_hash"] for p in video_packets(path)]

    first, second, third = [target.with_name(f"merge-{n}.mp4") for n in range(3)]
    for index, file in enumerate((first, second, third)):
        seconds = 1 + index / 2
        ff("-y", "-f", "lavfi", "-i", f"testsrc2=s=160x96:r=30:d={seconds}",
           "-f", "lavfi", "-i", f"sine=f={400 + 100*index}:r=48000:d={seconds}",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-g", "15",
           "-keyint_min", "15", "-sc_threshold", "0", "-bf", "0", "-c:a", "aac", "-b:a", "96k", file)
    page.set_input_files("#source", [first, second])
    page.set_input_files("#append", third)
    page.locator("#queue li").last.get_by_text("上移", exact=True).click()
    assert page.locator("#queue li").count() == 3
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    order = [first, third, second]
    hashes = [value for file in order for value in payloads(file)]
    run("merge")
    assert payloads(target) == hashes
    assert target.stat().st_size > int(.12 * 1048576)
    pixel = ("-map", "0:v", "-fps_mode", "passthrough", "-threads", "1", "-f", "hash", "-hash", "sha256", "-")
    expected = ff("-i", target, *pixel)
    for mode in ("speed", "combined", "size", "quality", "orient"):
        run(mode)
        out = media(target, "-show_streams", "-show_format")
        assert abs(float(out["format"]["duration"]) - (2.25 if mode in {"speed", "combined"} else 4.5)) < .05
        if mode in {"size", "combined"}:
            assert target.stat().st_size < int(.12 * 1048576)
        if mode in {"orient", "speed"}:
            assert payloads(target) == hashes
        if mode == "quality":
            assert expected == ff("-i", target, *pixel)
    archive = target.with_suffix(".zip")
    run("split", archive)
    with zipfile.ZipFile(archive) as parts:
        actual = []
        assert len(parts.namelist()) >= 3
        for part in parts.namelist():
            target.write_bytes(parts.read(part))
            actual.extend(payloads(target))
        assert actual == hashes
    page.set_input_files("#source", [first, second, target.with_name("hdr.mp4")])
    run("merge", reject=True)
    # Only track six differs. A comparator that checks only the first soundtrack would accept it.
    multi = target.with_name("libx265-audio.mkv")
    changed = target.with_name("track6.mkv")
    ff("-y", "-i", multi, "-map", "0", "-c", "copy", "-c:a:5", "pcm_s16le", changed)
    page.set_input_files("#source", [multi, changed])
    run("merge", reject=True)
    page.set_input_files("#source", [multi, multi])
    merged = target.with_suffix(".mkv")
    run("merge", merged)
    assert payloads(merged) == payloads(multi) * 2
    before, after = audio_signature(multi), audio_signature(merged)
    assert len(before[0]) == 6 and before[0] == after[0]
    for index in range(1, 7):
        def track(rows):
            return [p["data_hash"] for p in rows if p["stream_index"] == index]
        assert track(before[1]) * 2 == track(after[1])
    hdr = target.with_name("hdr.mp4")
    page.set_input_files("#source", [hdr, hdr])
    run("merge")
    assert payloads(target) == payloads(hdr) * 2
    assert media(target, "-show_streams")["streams"][0]["color_transfer"] == "smpte2084"
    chaptered = target.with_name("chapters.mkv")
    page.set_input_files("#source", [chaptered, chaptered])
    run("merge", merged)
    assert payloads(merged) == payloads(chaptered) * 2
    assert [ch["tags"]["title"] for ch in media(merged, "-show_chapters")["chapters"]] == ["A", "B", "A", "B"]
    assert len(media(merged, "-select_streams", "s", "-show_packets")["packets"]) == 4


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browsers", nargs="+", choices=["chromium", "webkit"], default=["chromium","webkit"])
    args = parser.parse_args()
    directory = ROOT / "dist/mobile-local"
    if not (directory / "sw.js").exists():
        parser.error("Build mobile-local with npm ci and npm run build first")
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Static, directory=directory)) as http, scratch("browser") as tmp:
        Thread(target=http.serve_forever, daemon=True).start()
        source = Path(tmp) / "input.mp4"
        ff("-f","lavfi","-i","testsrc2=size=320x180:rate=24","-f","lavfi","-i","sine=r=48000","-t","6",
           "-c:v","libx264","-preset","ultrafast","-crf","15","-pix_fmt","yuv420p","-c:a","aac","-b:a","96k",source)
        fixtures = make_edits(Path(tmp))
        try:
            with sync_playwright() as pw:
                for engine in args.browsers:
                    browser = getattr(pw, engine).launch()
                    try:
                        message = verify(browser, http, source, Path(tmp) / "saved.mp4", fixtures)
                        print(f"{engine} offline export: {message}; copy, cancellation, size, speed, orientation, "
                              "lossless, HEVC conversion, multi-audio, split and merge combinations passed.", flush=True)
                    finally:
                        browser.close()
        finally:
            http.shutdown()

if __name__ == "__main__":
    main()
