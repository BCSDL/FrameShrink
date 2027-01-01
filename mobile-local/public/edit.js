import { ensure, probe, inspect, compareTags, videoKeys, audioKeys } from "./job.js";
import { scaleDefaultDuration } from "./mkv.js";
import { movieTracks, patchDisplay, pixelFilter, transform } from "./movie.js";

const MiB = 1024 ** 2;
const identity = [1, 0, 0, 1];
const utf8 = new TextEncoder();
const qr = /^\s*(\d+(?:\.\d*)?|\.\d+)(?:\s*\/\s*(\d+(?:\.\d*)?|\.\d+))?\s*$/;
export function positive(value, label) {
  const parts = String(value).match(qr);
  const result = parts ? Number(parts[1]) / Number(parts[2] || 1) : 0;
  ensure(Number.isFinite(result) && result > 0, "请输入有效的" + label + "，例如 0.5、2 或 3/2。");
  return result;
}
const known = (x) => x != null && !["unknown", "unspecified", "N/A"].includes(x);
const n = (x) => (Number.isFinite(Number(x)) ? Number(x) : 0);
function clock(s) {
  const [a, b] = s.time_base.split("/").map(Number);
  return a / b;
}
function esc(s) {
  return String(s).replace(/[\\;#=\n]/g, (c) => "\\" + c);
}
function sorted(ps) {
  return ps.slice().sort((a, b) => n(a.pts_time) - n(b.pts_time));
}
async function packets(ff, path, stream, subtitleData = false) {
  const opts = [
    "-select_streams",
    String(stream.index),
    "-show_packets",
    "-show_data_hash",
    "sha256",
    "-show_entries",
    "packet=pts_time,duration_time,size,data_hash" + (subtitleData ? ",data" : "") +
      ":packet_side_data=side_data_type,skip_samples,discard_padding",
  ];
  if (subtitleData) opts.push("-show_data");
  const p = (await probe(ff, path, opts)).packets || [];
  ensure(p.length && p.length <= 150000, "轨道为空或超出手机可验证的包数。");
  return p;
}
function simpleSubtitle(stream, ps) {
  ensure(
    ["mov_text", "subrip"].includes(stream.codec_name),
    "该字幕格式包含独立时间或图形信息，请使用桌面版。",
  );
  if (stream.codec_name !== "mov_text") return;
  for (const p of ps) {
    const bytes = (p.data || "").split("\n").flatMap((row) => {
      const groups = row.match(/^[\da-f]+:\s+((?:[\da-f]{2,4} ?){1,8})/i);
      return groups
        ? groups[1]
            .replaceAll(" ", "")
            .match(/../g)
            .map((x) => parseInt(x, 16))
        : [];
    });
    const end = 2 + bytes[0] * 256 + bytes[1];
    ensure(end <= bytes.length, "无法确认 MP4 字幕样本长度。");
    for (let at = end; at < bytes.length; ) {
      const size = bytes[at] * 2 ** 24 + bytes[at + 1] * 65536 + bytes[at + 2] * 256 + bytes[at + 3];
      const kind = String.fromCharCode(...bytes.slice(at + 4, at + 8));
      ensure(
        size >= 8 &&
          at + size <= bytes.length &&
          ["styl", "hlit", "hclr", "href", "tbox", "blnk", "frcd"].includes(kind),
        "此 MP4 字幕含独立时间或动画指令，请使用桌面版。",
      );
      at += size;
    }
  }
}
function audioFilters(s, ps, origin, speed, changePitch) {
  const sr = Number(s.sample_rate);
  const start = n(s.start_time),
    last = ps[ps.length - 1];
  const duration = n(s.duration) || n(last.pts_time) + n(last.duration_time) - start;
  ensure(duration > 0 && sr > 0, "无法确定音轨的采样数。");
  const filters = ["asetpts=PTS-STARTPTS", "aresample=async=1:first_pts=0"];
  let tempo = speed;
  if (changePitch) {
    const shifted = Math.round(sr * speed);
    ensure(shifted >= 1 && shifted <= 2147483647, "倍速超出音频采样率可表示的范围。");
    filters.push("asetrate=" + shifted, "aresample=" + sr);
    tempo = (speed * sr) / shifted;
  }
  const count = Math.ceil(Math.abs(Math.log2(tempo)));
  if (count) filters.push(...Array(count).fill("atempo=" + Math.min(2, Math.max(0.5, tempo ** (1 / count)))));
  const samples = Math.round((duration * sr) / speed);
  filters.push(
    "apad=whole_len=" + samples,
    "atrim=end_sample=" + samples,
    "asetpts=PTS+(" + (start - origin) / speed + ")/TB",
  );
  return filters.join(",");
}
export function chapterMeta(chapters, origin, speed) {
  const lines = [";FFMETADATA1"];
  for (const ch of chapters) {
    const first = Math.round(((Number(ch.start_time) - origin) * 1e6) / speed),
      last = Math.round(((Number(ch.end_time) - origin) * 1e6) / speed);
    ensure(Number.isSafeInteger(first) && last > first && first >= 0, "章节超出可表示的时间范围。");
    lines.push("[CHAPTER]", "TIMEBASE=1/1000000", "START=" + first, "END=" + last);
    for (const [k, v] of Object.entries(ch.tags || {})) lines.push(esc(k) + "=" + esc(v));
  }
  return utf8.encode(lines.join("\n") + "\n");
}
export function chaptersMatch(before, after, origin, speed) {
  ensure(before.length === after.length, "章节数量改变。");
  before.forEach((ch, i) => {
    const out = after[i];
    for (const field of ["start_time", "end_time"])
      ensure(
        Math.abs(Number(out[field]) - (Number(ch[field]) - origin) / speed) <= 0.0021,
        "章节时间校验失败。",
      );
    compareTags(ch.tags, out.tags);
  });
}
function subtitleEvents(s, rows) {
  // The MOV muxer may emit adjoining empty clear samples when rounding a cue boundary.
  // Only the exact empty mov_text payload is a gap. Every displayed cue retains its hash and end time.
  return s.codec_name === "mov_text"
    ? rows.filter(
        (p) =>
          !(
            Number(p.size) === 2 &&
            p.data_hash?.toLowerCase() ===
              "sha256:96a296d224f285c67bee93c30f8a309157f0daa35dc5b87e410b78630a09cfc7"
          ),
      )
    : rows;
}
function verifyProperties(a, b, keys) {
  ensure(
    keys.every((k) => (a[k] ?? "unknown") === (b[k] ?? "unknown")),
    "轨道规格发生变化（" + keys.filter((k) => (a[k] ?? "unknown") !== (b[k] ?? "unknown")).join(", ") + "）。",
  );
  ensure(
    Object.keys(a.disposition || {}).every((k) => a.disposition[k] === b.disposition?.[k]),
    "轨道标记发生变化。",
  );
  compareTags(a.tags, b.tags);
}
function verifyCopiedAudio(a, b, ps, qs) {
  verifyProperties(a, b, [
    ...audioKeys, "codec_type", "profile", "bits_per_sample", "bits_per_raw_sample",
    "codec_tag_string", "extradata_size", "extradata_hash",
  ]);
  ensure(!n(a.extradata_size) || a.extradata_hash, "无法核验音轨的编码配置。");
  ensure(
    ps.length === qs.length && ps.every((p, i) => {
      const q = qs[i];
      return p.data_hash && p.data_hash === q.data_hash && p.size === q.size &&
        JSON.stringify(p.side_data_list || []) === JSON.stringify(q.side_data_list || []) &&
        Math.abs(Number(p.pts_time) - Number(q.pts_time)) <= 0.000001 &&
        (p.duration_time === q.duration_time ||
          Math.abs(Number(p.duration_time) - Number(q.duration_time)) <= 0.000001);
    }),
    "复制音轨的包内容、播放时间或首尾裁剪信息发生变化。",
  );
}
function verifyClock(ps, qs, origin, speed, tol, hashes, checkLengths) {
  ensure(ps.length === qs.length, "数据包数量改变。");
  if (hashes)
    ensure(
      ps.every((p, i) => p.data_hash && p.data_hash === qs[i].data_hash),
      "复制轨道的数据包内容或顺序发生变化。",
    );
  const a = sorted(ps),
    b = sorted(qs);
  for (let i = 0; i < a.length; i++) {
    ensure(
      Math.abs(Number(b[i].pts_time) - (Number(a[i].pts_time) - origin) / speed) <= tol,
      "输出播放时刻与源时间轴不符。",
    );
    if (i && Number(a[i].pts_time) > Number(a[i - 1].pts_time))
      ensure(Number(b[i].pts_time) > Number(b[i - 1].pts_time), "当前封装无法区分变速后的相邻原帧。");

    if (checkLengths && a[i].duration_time != null)
      ensure(
        Math.abs(Number(b[i].duration_time) - Number(a[i].duration_time) / speed) <= tol,
        "保留轨道的显示时长发生变化。",
      );
  }
}
async function pixelDigest(ff, path, filters) {
  const code = await ff.exec([
    "-v",
    "error",
    "-noautorotate",
    "-i",
    path,
    "-map",
    "0:v:0",
    "-vf",
    filters,
    "-vsync",
    "0",
    "-threads",
    "1",
    "-c:v",
    "rawvideo",
    "-f",
    "hash",
    "-hash",
    "sha256",
    "pixels.txt",
  ]);
  ensure(code === 0, "无法校验解码后的像素。");
  const data = await ff.readFile("pixels.txt", "utf8");
  await ff.deleteFile("pixels.txt");
  ensure(/^SHA256=[0-9a-f]{64}/i.test(data), "无法读取像素哈希。");
  return data;
}
export async function editClip(ff, file, opt, status) {
  const mode = opt.mode,
    orient = mode === "orient",
    quality = mode === "quality",
    combined = mode === "combined";
  const budgeted = combined || mode === "size";
  const speed = orient || quality || mode === "size" ? 1 : positive(opt.speed, "倍速");
  const capFps = (mode === "speed" || combined) && opt.fps ? positive(opt.fps, "帧率上限") : null;
  const cap = budgeted ? Math.floor(Number(opt.limitMiB) * MiB) : 0;
  if (budgeted)
    ensure(Number.isSafeInteger(cap) && cap > 0 && cap <= 96 * MiB, "请输入有效的体积上限（最多 96 MiB）。");
  ensure(file.size > 0, "源文件为空。");
  if (mode === "size" && file.size < cap) return { blob: file, original: true };
  const ext = file.name.split(".").pop().toLowerCase(),
    mov = ["mp4", "mov", "m4v"].includes(ext);
  ensure(
    (mov || ext === "mkv") && file.size <= 96 * MiB,
    "手机本机编辑支持 96 MiB 以内的 MP4、MOV、M4V 或 MKV。",
  );
  const movie = mov ? await movieTracks(file) : null;
  const original = movie?.picture.linear || identity;
  const target = orient ? transform(original, opt.angle, opt.mirror) : original;
  if (orient && opt.method === "metadata") {
    ensure(movie, "仅改显示标记需要 MP4、MOV 或 M4V。");
    const blob = patchDisplay(file, movie.picture, target),
      result = await movieTracks(blob);
    ensure(result.picture.linear.join() === target.join() && blob.size === file.size, "显示矩阵校验失败。");
    return { blob, original: false };
  }
  if (!budgeted && !quality && !orient && speed === 1 && !capFps) return { blob: file, original: true };
  if (orient && target.join() === identity.join()) {
    if (original.join() === identity.join()) return { blob: file, original: true };
    if (movie) return { blob: patchDisplay(file, movie.picture, identity), original: false };
  }
  let input = file;
  if (orient && movie && original.join() !== identity.join())
    input = patchDisplay(file, movie.picture, identity);
  const name = "input." + ext,
    output = "result." + ext;
  await ff.createDir("input");
  const mounted = await ff.mount("WORKERFS", { blobs: [{ name, data: input }] }, "input");
  const src = mounted ? "input/" + name : name;
  if (!mounted) await ff.writeFile(src, new Uint8Array(await input.arrayBuffer()));
  status("分析各轨道、章节和时间轴");
  const hdrTransfer = (value) => ["smpte2084", "arib-std-b67"].includes(value);
  const hdrSideData = (side) =>
    /mastering display|content light|dovi|dolby|hdr dynamic|hdr10/i.test(side.side_data_type);
  const trace = [];
  const capture = ({ message }) => trace.push(message);
  ff.on("log", capture);
  let sampled;
  try {
    sampled = await ff.exec([
      "-hide_banner",
      "-loglevel",
      "info",
      "-i",
      src,
      "-map",
      "0:v:0",
      "-an",
      "-frames:v",
      "2",
      "-vf",
      "showinfo",
      "-threads",
      "1",
      "-f",
      "null",
      "-",
    ]);
  } finally {
    ff.off("log", capture);
  }
  ensure(
    sampled === 0 &&
      trace.some((line) => line.includes("showinfo") && /\bn:\s*\d+/.test(line)) &&
      !trace.some((line) =>
        /mastering display|content light|dovi|dolby vision|hdr dynamic|hdr10|smpte2084|arib-std-b67/i.test(
          line,
        ),
      ),
    "素材含 HDR 或无法核验首批画面。手机的 MP4 方向标记编辑可完整保留原媒体数据，其他 HDR 编辑请使用桌面版。",
  );
  const info = await inspect(ff, src);
  const formats = info.format.format_name.split(",");
  ensure(mov ? formats.includes("mov") : formats.includes("matroska"), "扩展名与文件封装不符。");
  const chapters = info.chapters || [];
  const streams = info.streams.filter(
    (s) =>
      !(
        s.codec_type === "data" &&
        s.codec_tag_string === "text" &&
        movie?.chapterIds.has(Number(s.id)) &&
        chapters.length
      ),
  );
  const videos = streams.filter((s) => s.codec_type === "video"),
    audios = streams.filter((s) => s.codec_type === "audio");
  ensure(
    videos.length === 1 &&
      streams.length <= 12 &&
      streams.every((s) => ["video", "audio", "subtitle"].includes(s.codec_type)),
    "此编辑模式支持一条视频轨，连同音轨和字幕最多十二条轨道。附加数据轨请使用桌面版。",
  );
  const v = videos[0],
    duration = n(info.format.duration);
  ensure(
    duration > 0 && duration <= 600 && duration / speed <= 3600,
    "手机本地支持 10 分钟内的输入；变速后最长 60 分钟。",
  );
  ensure(!v.disposition?.attached_pic, "不支持将封面作为视频轨处理。");
  if (speed !== 1)
    ensure(
      audios.length <= 4 && audios.every((s) => s.codec_name === "aac"),
      "音频变速支持最多四条 AAC。仅压缩视频可保留多轨原声。",
    );
  ensure(
    !hdrTransfer(v.color_transfer) && !(v.side_data_list || []).some(hdrSideData),
    "此素材包含 HDR，手机时间轴引擎无法核验其全部元数据。",
  );
  const byStream = new Map();
  for (const s of streams) {
    const subtitle = s.codec_type === "subtitle" && speed !== 1;
    const rows = await packets(ff, src, s, subtitle);
    if (subtitle) simpleSubtitle(s, rows);
    byStream.set(s.index, rows);
  }
  const videoTimes = sorted(byStream.get(v.index)),
    nominal = positive(
      v.avg_frame_rate && v.avg_frame_rate !== "0/0" ? v.avg_frame_rate : v.r_frame_rate,
      "源帧率",
    );
  const limited =
    capFps &&
    (nominal * speed > capFps + 0.000001 ||
      videoTimes.some(
        (p, i) =>
          i &&
          Number(p.pts_time) - Number(videoTimes[i - 1].pts_time) <
            speed / capFps - Math.min(clock(v), (0.2 * speed) / capFps) - 0.000001,
      ));
  const encode = orient || quality || budgeted || limited;
  const convert = mode === "size" && v.codec_name === "hevc";
  if (encode) {
    ensure(
      (v.codec_name === "h264" || convert) &&
        v.pix_fmt === "yuv420p" &&
        v.width * v.height <= 1920 * 1080 &&
        !["smpte2084", "arib-std-b67"].includes(v.color_transfer) &&
        (!known(v.field_order) || v.field_order === "progressive") &&
        (v.side_data_list || []).every((side) => side.side_data_type === "Display Matrix"),
      "画面重编支持 1080p 以内的逐行 H.264 8 位 SDR。指定大小时可另选将 8 位 SDR 的 HEVC 转为 H.264。",
    );
    if (convert)
      ensure(
        opt.convertToH264 === true,
        "离线引擎暂不能按原视频编码压缩此文件。若接受改为 H.264，请在「高级视频设置」中勾选兼容转换。",
      );
  }
  const origin = speed === 1 ? 0 : Math.max(0, n(info.format.start_time));
  const splitAudio = speed !== 1 && audios.length > 0;
  const opts = ["-itsoffset", String(-origin), "-noautorotate", "-i", src];
  const args = ["-v", "error", "-copyts", ...opts];
  if (splitAudio) args.push(...opts);
  if (chapters.length && speed !== 1) {
    await ff.writeFile("chapters.ffmeta", chapterMeta(chapters, origin, speed));
    args.push("-f", "ffmetadata", "-i", "chapters.ffmeta", "-map_chapters", splitAudio ? "2" : "1");
  } else args.push("-map_chapters", "0");
  for (const s of streams) args.push("-map", (splitAudio && s.codec_type === "audio" ? "1:" : "0:") + s.index);
  args.push("-map_metadata", "0", "-c", "copy", "-copytb", "1", "-avoid_negative_ts", "disabled");
  const vf = orient ? pixelFilter(target) : "null",
    factor = String(speed);
  for (const [i, s] of streams.entries()) {
    args.push(
      "-map_metadata:s:" + i,
      "0:s:" + s.index,
      "-disposition:" + i,
      Object.entries(s.disposition || {})
        .filter(([, on]) => on)
        .map(([key]) => key)
        .join("+") || "0",
    );
    if (s === v && encode) {
      let filter = vf;
      if (speed !== 1 || limited) filter += ",settb=1/1000000,setpts=round(PTS/" + factor + ")";
      if (limited) {
        const tolerance = Math.min(0.49, ((clock(v) / speed) * capFps) / 2 + 0.0000011 * capFps);
        const slot = "floor((t-start_t)*" + capFps + "+" + tolerance + ")";
        const previous = "floor((prev_selected_t-start_t)*" + capFps + "+" + tolerance + ")";
        filter +=
          ",select='isnan(prev_selected_t)+gt(" +
          slot +
          "," +
          previous +
          ")',setpts='STARTPTS+round(floor((T-STARTT)*" +
          capFps +
          "+" +
          tolerance +
          ")/(" +
          capFps +
          "*TB))'";
      }
      args.push(
        "-c:" + i,
        "libx264",
        "-preset:" + i,
        "veryslow",
        "-threads:" + i,
        "1",
        "-pix_fmt:" + i,
        "yuv420p",
        "-filter:" + i,
        filter,
        "-vsync",
        "0",
        "-r:" + i,
        String(limited ? capFps : nominal * speed),
        "-enc_time_base:" + i,
        mov ? "1:1000000" : "1:1000",
      );
      if (!budgeted) args.push("-qp:" + i, "0");
      for (const [key, flag] of Object.entries({
        color_range: "color_range",
        color_space: "colorspace",
        color_transfer: "color_trc",
        color_primaries: "color_primaries",
        chroma_location: "chroma_sample_location",
      }))
        if (known(v[key])) args.push("-" + flag + ":" + i, String(v[key]));
    } else if (speed !== 1 && s.codec_type === "audio") {
      const rows = byStream.get(s.index);
      const bitrate = n(s.bit_rate) || Math.round((rows.reduce((sum, p) => sum + n(p.size), 0) * 8) / duration);
      args.push(
        "-c:" + i,
        "aac",
        "-filter:" + i,
        audioFilters(s, rows, origin, speed, opt.pitch),
        "-ar:" + i,
        String(s.sample_rate),
      );
      if (bitrate > 0) args.push("-b:" + i, String(bitrate));
    } else if (speed !== 1) {
      const d = s === v ? "if(gt(DURATION\\,0)\\,DURATION\\,1/(" + nominal + "*TB))" : "DURATION";
      args.push(
        "-bsf:" + i,
        "setts=pts=round(PTS/" +
          factor +
          "):dts=round(DTS/" +
          factor +
          "):duration=round(" +
          d +
          "/" +
          factor +
          ")",
      );
    }
  }
  if (mov) args.push("-movie_timescale", "1000000", "-movflags", "+use_metadata_tags");
  const audioBytes =
    audios.reduce((sum, s) => sum + byStream.get(s.index).reduce((a, p) => a + n(p.size), 0), 0) / speed;
  let bitrate = Math.floor((((cap - audioBytes) * 0.98 - 2048) * 8) / (duration / speed));
  let out, size;
  for (let attempt = 1; attempt <= (budgeted ? 3 : 1); attempt++) {
    status(
      budgeted
        ? (combined ? "正在变速并压缩" : convert ? "正在转为 H.264" : "正在压缩") + " · 第 " + attempt + " 轮"
        : orient
          ? "正在无损变换画面"
          : quality
            ? "正在无损编码"
            : "正在变速并对齐音轨",
    );
    if (budgeted) ensure(bitrate >= 8000, "保留音轨后留给视频的空间不足。");
    ensure(
      (await ff.exec([...args, ...(budgeted ? ["-b:v:0", String(bitrate)] : []), output])) === 0,
      "媒体编辑失败或可用内存不足。",
    );
    if (!mov && !encode && speed !== 1) {
      const bytes = await ff.readFile(output);
      scaleDefaultDuration(bytes, speed);
      await ff.writeFile(output, bytes);
    }
    out = await inspect(ff, output);
    size = n(out.format.size);
    ensure(size > 0 && size <= 128 * MiB, "成品超过手机本地可保存的 128 MiB，请使用桌面版。");
    if (!budgeted || size < cap) break;
    await ff.deleteFile(output);
    bitrate = Math.floor(
      bitrate * Math.min(0.85, ((cap - audioBytes) / Math.max(1, size - audioBytes)) * 0.95),
    );
  }
  ensure(!budgeted || size < cap, "三轮后仍超过目标大小。");
  status("核对成品的轨道、画面时间及章节");
  const bytes = await ff.readFile(output);
  ensure(bytes.length === size, "成品字节数校验失败。");
  const blob = new Blob([bytes], { type: file.type || (mov ? "video/mp4" : "video/x-matroska") });
  const resultMovie = mov ? await movieTracks(blob) : null;
  const actual = out.streams.filter(
    (s) =>
      !(
        s.codec_type === "data" &&
        s.codec_tag_string === "text" &&
        resultMovie?.chapterIds.has(Number(s.id)) &&
        chapters.length
      ),
  );
  ensure(actual.length === streams.length, "成品的轨道数量改变。");
  chaptersMatch(chapters, out.chapters || [], origin, speed);
  compareTags(info.format.tags, out.format.tags);
  for (const [i, s] of streams.entries()) {
    const b = actual[i],
      ps = byStream.get(s.index),
      qs = await packets(ff, output, b);
    const tolerance = clock(b) + 0.000002;
    if (s === v) {
      const swapped = orient && target[0] === 0;
      const expected = { ...s, width: swapped ? s.height : s.width, height: swapped ? s.width : s.height };
      if (convert) expected.codec_name = "h264";
      if (swapped && s.sample_aspect_ratio)
        expected.sample_aspect_ratio = s.sample_aspect_ratio.split(":").reverse().join(":");
      verifyProperties(expected, b, videoKeys);
      if (!encode) {
        const metadata = (stream) =>
          (stream.side_data_list || [])
            .filter((item) => item.side_data_type !== "Display Matrix")
            .map((item) => JSON.stringify(Object.entries(item).sort(([a], [b]) => a.localeCompare(b))))
            .sort();
        ensure(JSON.stringify(metadata(v)) === JSON.stringify(metadata(b)), "复制后的视频附加元数据发生变化。");
        ensure(v.extradata_hash === b.extradata_hash, "复制的视频编码配置改变。");
        if (!mov) {
          const actualRate = positive(
            b.avg_frame_rate && b.avg_frame_rate !== "0/0" ? b.avg_frame_rate : b.r_frame_rate,
            "成品帧率",
          );
          ensure(
            Math.abs(1 / actualRate - 1 / (nominal * speed)) <= 0.000001,
            "MKV 的默认帧时长未匹配变速时间轴。",
          );
        }
      }
      if (limited) {
        const times = sorted(qs).map((p) => Number(p.pts_time));
        const epsilon = Math.min(0.49, ((clock(v) / speed) * capFps) / 2 + 0.0000011 * capFps);
        const start = (Number(videoTimes[0].pts_time) - origin) / speed;
        const slots = [
          ...new Set(
            videoTimes.map((p) =>
              Math.floor(((Number(p.pts_time) - origin) / speed - start) * capFps + epsilon),
            ),
          ),
        ];
        ensure(
          slots.length === times.length &&
            times.every((t, j) => Math.abs(t - start - slots[j] / capFps) <= tolerance + 0.000002),
          "限帧后的画面数量或时间轴不符。",
        );
      } else verifyClock(ps, qs, origin, speed, tolerance, !encode, false);
      if (s.duration && b.duration && !limited)
        ensure(
          Math.abs(n(b.duration) - n(s.duration) / speed) <= Math.max(tolerance, 0.0021),
          "末帧的轨道结束时刻与预期不符。",
        );
    } else if (s.codec_type === "audio" && speed !== 1) {
      verifyProperties(s, b, audioKeys);
      const first = n(s.start_time),
        end = n(s.duration) + first;
      const margin = Math.max(0.03, 2048 / n(s.sample_rate));
      ensure(Math.abs(n(b.start_time) - (first - origin) / speed) <= margin, "变速音轨的起始时间不符。");
      const srcEnd = s.duration ? end : n(ps.at(-1).pts_time) + n(ps.at(-1).duration_time);
      const dstEnd = b.duration
        ? n(b.start_time) + n(b.duration)
        : n(qs.at(-1).pts_time) + n(qs.at(-1).duration_time);
      ensure(Math.abs(dstEnd - (srcEnd - origin) / speed) <= margin, "变速音轨的结束时间不符。");
    } else {
      if (s.codec_type === "audio") verifyCopiedAudio(s, b, ps, qs);
      else {
        verifyProperties(s, b, ["codec_name"]);
        verifyClock(subtitleEvents(s, ps), subtitleEvents(s, qs), origin, speed, tolerance, true, true);
      }
    }
  }
  if (mov) {
    const expected = orient ? identity : original;
    ensure(resultMovie.picture.linear.join() === expected.join(), "输出的方向标记发生意外变化。");
  }
  if ((orient || quality) && !limited)
    ensure(
      (await pixelDigest(ff, src, vf)) === (await pixelDigest(ff, output, "null")),
      "逐帧解码像素校验失败。",
    );
  ensure(
    (await ff.exec([
      "-v",
      "error",
      "-xerror",
      "-i",
      output,
      "-map",
      "0:v",
      "-map",
      "0:a?",
      "-f",
      "null",
      "-",
    ])) === 0,
    "成品未通过完整解码。",
  );
  if (quality && size >= file.size) return { blob: file, original: true };
  return { blob, original: false, converted: convert };
}
