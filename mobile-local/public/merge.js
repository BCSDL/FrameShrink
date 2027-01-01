import {ensure, inspect, probe} from "./job.js";
import {movieTracks} from "./movie.js";
import {chapterMeta, chaptersMatch} from "./edit.js";

// Compare every property except per-recording measurements. The output muxer
// writes its own application version and compatibility list.
const measured = new Set(["start_pts", "start_time", "duration_ts", "duration", "bit_rate",
  "max_bit_rate", "nb_frames", "nb_read_frames", "nb_read_packets"]);
const stats = /^(creation_time|date|com\.apple\.quicktime\.creationdate|(duration|bps|number_of_(frames|bytes)|_statistics_(writing_date_utc|tags|writing_app))(-[a-z]{3})?)$/i;
function fields(raw, container, remux) {
  const out = {...raw};
  for (const key of measured) delete out[key];
  if (container) {
    delete out.filename; delete out.size; delete out.probe_score;
  }
  const tags = Object.entries(raw.tags || {}).filter(([key]) =>
    !stats.test(key) && !(remux && container && /^(encoder|compatible_brands|minor_version)$/i.test(key)));
  if (tags.length) out.tags = Object.fromEntries(tags);
  else delete out.tags;
  return out;
}
function same(a, b, label) {
  if (a === b) return;
  ensure(a && b && typeof a === "object" && typeof b === "object" &&
    Array.isArray(a) === Array.isArray(b), label + " 不一致，无法无损合并。");
  for (const key of new Set([...Object.keys(a), ...Object.keys(b)]))
    same(a[key], b[key], label + " / " + key);
}
function spec({format, streams}, remux = false) {
  return {封装: fields(format, true, remux), 轨道: streams.map(s => fields(s, false, remux))};
}

// The pinned WebAssembly ffprobe retains -show_frames across invocations.
// Complete all header checks first, then use one identical scan per file.
const scanOptions = ["-err_detect", "explode", "-show_streams", "-show_format", "-show_chapters",
  "-show_packets", "-show_frames", "-show_data_hash", "sha256", "-show_entries",
  "packet=stream_index,pts_time,duration_time,flags,data_hash:" +
  "packet_side_data=side_data_type,skip_samples,discard_padding:" +
  "frame=stream_index,pts_time,width,height,pix_fmt,color_range,color_space,color_primaries," +
  "color_transfer,chroma_location,sample_aspect_ratio,interlaced_frame,top_field_first," +
  "sample_fmt,sample_rate,channels,channel_layout,crop_top,crop_bottom,crop_left,crop_right:frame_side_data"];
const tick = .0021;
const digest = /^SHA256:[a-f0-9]{64}$/i;

async function scan(ff, path, tracks, offset, timeline, output, movie, label) {
  let error = "";
  const listen = ({type, message}) => {
    if (type === "stderr" && message.trim() && message !== "Aborted()") error ||= message;
  };
  ff.on("log", listen);
  let info;
  try { info = await probe(ff, path, scanOptions); }
  finally { ff.off("log", listen); }
  const rows = info.packets_and_frames;
  ensure(!error && rows?.length, label + " 逐帧解码失败。" + error.slice(0, 180));
  const origin = Number(info.format.start_time ?? 0), duration = Number(info.format.duration);
  const frameSpecs = tracks.map(() => ({side: Object.create(null)}));
  const counts = tracks.map(() => 0);
  for (const row of rows) {
    if (row.type === "subtitle") continue;
    const i = row.stream_index, s = tracks[i], reference = timeline[i];
    ensure(i >= 0 && i < tracks.length, label + " 包含未知轨道。");
    if (!s) continue;  // chapter reference, rebuilt from the original timeline
    const pts = Number(row.pts_time) - origin, stamp = pts + offset;
    const video = s.codec_type === "video";
    if (row.type === "packet") {
      ensure(Number.isFinite(pts) && digest.test(row.data_hash) && !row.flags.includes("C"),
        label + " 含损坏或缺少时间戳的数据包。");
      ensure(!video || counts[i] || row.flags.includes("K"), label + " 视频没有从关键帧开始。");
      ensure(!row.side_data_list?.some(d => /new extradata|param(eter)? change/i.test(d.side_data_type)),
        label + " 在片内更换了编码参数。");
      const span = Number(row.duration_time || 0);
      if (output) {
        const old = reference.packets[reference.p++];
        ensure(old && row.data_hash === old.hash, "成品轨道 " + i + " 数据包内容或顺序改变。");
        ensure(Math.abs(stamp - old.stamp) <= tick + (old.priming ? old.span : 0) &&
          (Math.abs(span - old.span) <= tick || ((old.priming || old.tail) && span <= old.span + tick)),
          "成品轨道 " + i + " 数据包时间改变。");
      } else {
        const aac = movie && s.codec_name === "aac" && span <= .1;
        // A retained AAC preroll may overlap the previous tail. No packet
        // can be omitted, even if the muxer shortens these boundary samples.
        reference.packets.push({hash: row.data_hash, stamp, span,
          priming: aac && !counts[i] && pts < 0 && pts >= -span-tick && row.flags.includes("D"),
          tail: aac && pts + span >= duration - tick});
      }
      counts[i]++;
    } else if (row.type === "frame") {
      const {pts_time, side_data_list, ...base} = row;
      const item = frameSpecs[i];
      item.base ??= base;
      same(item.base, base, label + " 片内帧规格");
      for (const side of side_data_list || []) {
        const key = side.side_data_type;
        const value = /hdr10\+|2094|vivid|dovi|dolby vision|dynamic hdr/i.test(key)
          ? [side.profile, side.application_version, side.application_identifier] : side;
        item.side[key] ??= value;
        same(item.side[key], value, label + " 片内 " + key);
      }
      if (video) {
        ensure(Number.isFinite(stamp), label + " 视频帧缺少时间戳。");
        if (output) ensure(Math.abs(reference.frames[reference.f++] - stamp) <= tick, "成品画面时间轴改变。");
        else reference.frames.push(stamp);
      }
    }
  }
  tracks.forEach((s, i) => {
    if (!s) return;
    if (s.codec_type !== "subtitle")
      ensure(counts[i] && frameSpecs[i].base, label + " 轨道 " + i + " 缺少可验证的帧。");
    const t = timeline[i];
    if (output) ensure(t.p === t.packets.length && t.f === t.frames.length, "成品缺少数据包或画面。");
  });
  return {frameSpecs, info: {format: info.format, streams: info.streams, chapters: info.chapters}};
}

export async function mergeClips(ff, files, report) {
  ensure(files.length >= 2, "仅合并需要至少两段视频。");
  ensure(files.every(file => file.size > 0) &&
    files.reduce((n, f) => n + f.size, 0) <= 96 * 1048576, "请选择非空文件，合计不超过 96 MiB。");
  const suffix = file => file.name.match(/\.(mp4|mov|m4v|mkv|webm)$/i)?.[1].toLowerCase();
  const ext = suffix(files[0]), mov = ["mov", "mp4", "m4v"].includes(ext);
  ensure(ext && files.every(file => suffix(file) === ext), "扩展名须相同，支持 MP4、MOV、M4V、MKV 和 WebM。");
  const entries = files.map((data, i) => ({data, name: "segment" + i + "." + ext}));
  await ff.createDir("clips");
  const mounted = await ff.mount("WORKERFS", {blobs: entries}, "clips");
  const paths = entries.map(({name}) => "clips/" + name);
  const chapters = [], manifest = ["ffconcat version 1.0"], offsets = [];
  let first, tracks, total = 0;
  for (const [i, path] of paths.entries()) {
    const label = "第 " + (i+1) + " 段";
    report("对照规格 · " + label + " / " + files.length);
    if (!mounted) await ff.writeFile(path, new Uint8Array(await files[i].arrayBuffer()));
    const info = await inspect(ff, path);
    const {format, streams} = info;
    ensure(format.format_name.split(",").includes(mov ? "mov" : "matroska") &&
      !Number(format.nb_programs) && streams.length === format.nb_streams,
      label + " 封装或轨道信息不完整。");
    ensure(streams.length <= 12 && streams.some(s => s.codec_type === "video") &&
      streams.every((s, n) => s.index === n && s.codec_name && !s.disposition?.attached_pic &&
        (!s.extradata_size || digest.test(s.extradata_hash))),
      label + " 轨道无法验证，或超过 12 条轨道。");
    const movie = mov ? await movieTracks(files[i]) : null;
    const media = streams.map(s => s.codec_type === "data" && s.codec_tag_string === "text" &&
      movie?.chapterIds.has(Number(s.id)) && info.chapters?.length ? null : s);
    ensure(media.every(s => !s || ["video", "audio", "subtitle"].includes(s.codec_type)),
      label + " 含无法核验的附件或附加数据轨。");
    if (!i) { first = info; tracks = media; }
    else {
      same(spec(first), spec(info), label + " 规格");
      same(tracks.map(Boolean), media.map(Boolean), label + " 章节引用轨道");
    }
    const duration = Number(format.duration), origin = Number(format.start_time ?? 0);
    ensure(duration > 0 && total + duration <= 600 && Number.isFinite(origin), "合并时长须可核实且不超过 10 分钟。");
    for (const ch of info.chapters || [])
      chapters.push({...ch, start_time: total + Number(ch.start_time) - origin,
        end_time: total + Number(ch.end_time) - origin});
    offsets.push(total);
    total += duration;
    manifest.push("file " + path, "duration " + duration.toFixed(9));
  }

  const timeline = tracks.map(() => ({packets: [], frames: [], p: 0, f: 0}));
  let firstFrames;
  for (const [i, path] of paths.entries()) {
    const label = "第 " + (i+1) + " 段";
    report("逐帧核验 · " + label + " / " + files.length);
    const {frameSpecs, info} = await scan(ff, path, tracks, offsets[i], timeline, false, mov, label);
    // Decoding may refine the stream description (e.g. H.264 reference
    // frames). Compare decoded inputs to each other and to the decoded output.
    if (!i) first = info;
    else same(spec(first), spec(info), label + " 解码规格");
    firstFrames ??= frameSpecs;
    same(firstFrames, frameSpecs, label + " 帧规格");
  }
  report("按列表顺序合并原码流");
  const output = "merged." + ext;
  await ff.writeFile("list.txt", new TextEncoder().encode(manifest.join("\n") + "\n"));
  const cmd = ["-v", "error", "-copyts", "-noautorotate", "-f", "concat", "-auto_convert", "0",
    "-protocol_whitelist", "file", "-i", "list.txt", "-noautorotate", "-i", paths[0]];
  if (chapters.length) {
    await ff.writeFile("chapters.txt", chapterMeta(chapters, 0, 1));
    cmd.push("-f", "ffmetadata", "-i", "chapters.txt");
  }
  cmd.push("-map_metadata", "1", "-map_chapters", chapters.length ? "2" : "-1",
    "-c", "copy", "-copytb", "1", "-avoid_negative_ts", "disabled");
  tracks.filter(Boolean).forEach((s, n) => {
    const flags = Object.keys(s.disposition).filter(k => s.disposition[k]).join("+");
    cmd.push("-map", "0:" + s.index, "-map_metadata:s:" + n, "1:s:" + s.index, "-disposition:" + n, flags || "0");
    if (mov && s.codec_tag_string && !s.codec_tag_string.includes("["))
      cmd.push("-tag:" + n, s.codec_tag_string);
  });
  if (mov) {
    cmd.push("-movflags", "+use_metadata_tags");
    if (first.format.tags?.major_brand) cmd.push("-brand", first.format.tags.major_brand);
    if (ext === "m4v") cmd.push("-f", "mp4");
  }
  ensure(await ff.exec([...cmd, output]) === 0, "当前封装无法无损拼接。");
  report("核验成品轨道、数据包顺序及时间戳");
  const result = await scan(ff, output, tracks, 0, timeline, true, mov, "成品");
  same(spec(first, true), spec(result.info, true), "成品规格");
  same(firstFrames, result.frameSpecs, "成品帧规格");
  chaptersMatch(chapters, result.info.chapters || [], 0, 1);
  // Matroska's source duration may stop before the end of the last AAC
  // packet. The new duration must agree with the source or the actual tail.
  const actual = Number(result.info.format.duration);
  let end = 0;
  for (const track of timeline)
    for (const p of track.packets) end = Math.max(end, p.stamp + p.span);
  ensure(Math.abs(actual - total) <= tick || (!mov && Math.abs(actual - end) <= tick),
    "成品总时长校验失败。");
  const bytes = await ff.readFile(output);
  const type = {mp4: "video/mp4", mov: "video/quicktime", m4v: "video/x-m4v", mkv: "video/x-matroska", webm: "video/webm"};
  return new File([bytes], files[0].name.replace(/\.[^.]+$/, "_merged." + ext), {type: type[ext]});
}
