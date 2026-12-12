const MiB = 1024 ** 2;
const supportedContainers = {mp4: "video/mp4", mkv: "video/x-matroska"};
const text = new TextDecoder();
const videoKeys = ["codec_name", "width", "height", "pix_fmt", "sample_aspect_ratio", "field_order", "color_range", "color_space", "color_transfer", "color_primaries", "chroma_location"];
const audioKeys = ["codec_name", "sample_rate", "channels", "channel_layout", "sample_fmt"];
const neutralTags = new Set(["encoder", "vendor_id", "duration", "handler_name", "major_brand", "minor_version", "compatible_brands", "bps", "number_of_bytes", "number_of_frames"]);

function ensure(condition, message) {
  if (!condition) throw new Error(message);
}

async function probe(ff, filename, options) {
  // This pinned wasm build can leave its return slot at -1 on normal ffprobe completion.
  // Each call consumes a fresh JSON document and checks its error section and required fields.
  const code = await ff.ffprobe(["-v", "error", "-show_error", ...options, "-of", "json", "-o", "probe.json", filename]);
  ensure(code === 0 || code === -1, "读取媒体信息失败。");
  const data = JSON.parse(text.decode(await ff.readFile("probe.json")));
  await ff.deleteFile("probe.json");
  ensure(!data.error && (Array.isArray(data.packets) || (data.format && Array.isArray(data.streams))), "无法解析媒体信息。");
  return data;
}

const inspect = (ff, filename) => probe(ff, filename, ["-show_streams", "-show_format", "-show_chapters"]);
function checkSource(info, ext) {
  const {streams, format, chapters} = info;
  ensure((ext === "mp4" ? format.format_name.split(",").includes("mp4") : format.format_name.split(",").includes("matroska")), "文件扩展名与封装不符。");
  ensure(streams.length >= 1 && streams.length <= 5 && !chapters?.length, "带章节或超过 5 条轨道的素材请使用桌面版。");
  const videos = streams.filter(s => s.codec_type === "video");
  ensure(videos.length === 1 && videos[0].codec_name === "h264" && videos[0].pix_fmt === "yuv420p", "手机本地模式支持一个 H.264、8 位 4:2:0 视频轨。");
  const v = videos[0];
  ensure(!v.disposition?.attached_pic && !(v.side_data_list?.length) && [undefined, "progressive", "unknown"].includes(v.field_order), "带旋转、附加视频数据或隔行素材请使用桌面版。");
  ensure(!["smpte2084", "arib-std-b67"].includes(v.color_transfer), "HDR 素材请使用桌面版以校验元数据。");
  ensure(v.width * v.height <= 1920 * 1080 && v.width > 0 && v.height > 0, "本地短片模式支持最多 1920 × 1080 像素（含竖屏）。");
  ensure(Number(format.duration) > 0 && Number(format.duration) <= 600, "本地压缩支持 10 分钟以内的短片。");
  ensure(streams.every(s => s === v || (s.codec_type === "audio" && s.codec_name === "aac")), "字幕、附件和非 AAC 音轨请使用桌面版。");
  return v;
}

function compareTags(before, after) {
  const dest = Object.fromEntries(Object.entries(after || {}).map(([k,v]) => [k.toLowerCase(),v]));
  for (const [k, value] of Object.entries(before || {})) {
    if (!neutralTags.has(k.toLowerCase())) ensure(dest[k.toLowerCase()] === value, "输出标签发生变化：" + k);
  }
}

async function packetTimes(ff, filename, index) {
  const data = await probe(ff, filename, ["-select_streams", String(index), "-show_packets", "-show_entries", "packet=pts_time,duration_time,size"]);
  return data.packets || [];
}

function verifyTimes(before, after, compareDuration) {
  ensure(before.length && before.length === after.length, "数据包数量校验失败。");
  const sorted = packets => packets.map(p => [Number(p.pts_time), Number(p.duration_time)]).sort((a,b) => a[0]-b[0]);
  const a = sorted(before), b = sorted(after);
  ensure(a.every(([t,d], i) => Math.abs(t-b[i][0]) <= 0.0021 && (!compareDuration || (!Number.isFinite(d) && !Number.isFinite(b[i][1])) || Math.abs(d-b[i][1]) <= 0.0021)), "输出时间轴校验失败。");
}

async function audioHash(ff, filename) {
  const code = await ff.exec(["-v", "error", "-i", filename, "-map", "0:a", "-c", "copy", "-f", "streamhash", "-hash", "sha256", "hash.txt"]);
  ensure(code === 0, "无法校验原音轨。");
  const hash = text.decode(await ff.readFile("hash.txt"));
  await ff.deleteFile("hash.txt");
  ensure(hash.includes("SHA256="), "读取音轨 SHA-256 失败。");
  return hash;
}

export async function processClip(ff, file, limitMiB, status) {
  const cap = Math.floor(limitMiB * MiB);
  ensure(file.size > 0 && Number.isSafeInteger(cap) && cap > 0 && cap <= 96 * MiB, "请输入有效的体积上限（最大 96 MiB）。");
  if (file.size < cap) return {blob: file, original: true};
  ensure(file.size <= 96 * MiB, "源文件超过手机本地模式的 96 MiB 限制。");
  const ext = file.name.split(".").pop().toLowerCase();
  ensure(Object.hasOwn(supportedContainers, ext), "手机本地模式支持 MP4 和 MKV。");
  const input = "source." + ext, output = "export." + ext;
  // Use WORKERFS when available, so the source is read from a Blob on demand.
  await ff.createDir("media");
  const mounted = await ff.mount("WORKERFS", {blobs: [{name: input, data: file}]}, "media");
  const source = mounted ? "media/" + input : input;
  if (!mounted) await ff.writeFile(source, new Uint8Array(await file.arrayBuffer()));
  status("读取视频参数和轨道时间轴");
  const info = await inspect(ff, source);
  const v = checkSource(info, ext);
  const times = [];
  let audioBytes = 0;
  for (const stream of info.streams) {
    const packets = await packetTimes(ff, source, stream.index);
    ensure(packets.length && packets.length < 150000, "轨道包数超出本地短片模式的范围。");
    times.push(packets);
    if (stream.codec_type === "audio") audioBytes += packets.reduce((sum, p) => sum + Number(p.size), 0);
  }
  const duration = Number(info.format.duration);
  const available = Math.floor(cap * 0.985) - 2048 - audioBytes;
  let rate = Math.floor(available * 8 / duration);
  const base = ["-v", "error", "-copyts", "-noautorotate", "-i", source, "-map", "0", "-map_metadata", "0", "-c", "copy", "-c:v:0", "libx264", "-pix_fmt", v.pix_fmt, "-preset", "veryslow", "-threads:v:0", "1", "-vsync", "0", "-avoid_negative_ts", "disabled"];
  for (const [key, flag] of Object.entries({color_range:"-color_range",color_space:"-colorspace",color_transfer:"-color_trc",color_primaries:"-color_primaries",chroma_location:"-chroma_sample_location"})) {
    if (v[key] && !["unknown", "unspecified"].includes(v[key])) base.push(flag, v[key]);
  }
  for (let attempt = 1; attempt <= 3; attempt++) {
    ensure(rate >= 8000, "保留原音轨后视频空间不足，请提高上限。");
    status("正在压缩 · 第 " + attempt + " 轮");
    ensure(await ff.exec([...base, "-b:v:0", String(rate), output]) === 0, "编码失败或设备内存不足。");
    const result = await inspect(ff, output);
    const size = Number(result.format.size);
    ensure(size > 0 && Number.isFinite(size), "无法测量输出体积。");
    if (size >= cap) {
      await ff.deleteFile(output);
      rate = Math.floor(rate * Math.min(0.9, available / Math.max(1,size-audioBytes) * 0.95));
      continue;
    }
    status("核对规格、音轨与时间轴");
    ensure(result.streams.length === info.streams.length, "轨道数量发生变化。");
    compareTags(info.format.tags, result.format.tags);
    for (let i = 0; i < info.streams.length; i++) {
      const a = info.streams[i], b = result.streams[i];
      const keys = a.codec_type === "video" ? videoKeys : audioKeys;
      ensure(keys.every(k => (a[k] ?? "unknown") === (b[k] ?? "unknown")), "输出轨道规格发生变化。");
      ensure(Object.keys(a.disposition || {}).every(k => a.disposition[k] === b.disposition?.[k]), "轨道标记发生变化。");
      compareTags(a.tags, b.tags);
      verifyTimes(times[i], await packetTimes(ff, output, b.index), true);
    }
    if (info.streams.some(s => s.codec_type === "audio")) ensure(await audioHash(ff, source) === await audioHash(ff, output), "音频数据校验失败。");
    ensure(await ff.exec(["-v", "error", "-xerror", "-i", output, "-map", "0:v", "-map", "0:a?", "-f", "null", "-"]) === 0, "成品解码校验失败。");
    const bytes = await ff.readFile(output);
    ensure(bytes.byteLength === size && size < cap, "成品超过上限。");
    return {blob:new Blob([bytes], {type:supportedContainers[ext]}), original:false};
  }
  throw new Error("三轮后仍超过上限，请提高上限或使用桌面版。");
}
