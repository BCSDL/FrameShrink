// The segment muxer only copies packets. Measure the actual muxed segments and
// compare their packets against the source before making a downloadable archive.
import {boxes} from "./movie.js";
const MiB = 1024 ** 2;
const decoder = new TextDecoder();
function requireValue(ok, message) { if (!ok) throw new Error(message); }

const crcTable = Uint32Array.from({length:256}, (_, n) => {
  for (let i=0; i<8; i++) n = n & 1 ? (n >>> 1) ^ 0xedb88320 : n >>> 1;
  return n >>> 0;
});

function zipParts(parts, ext) {
  const files = [], directory = [];
  let position = 0, directorySize = 0;
  for (const [i, bytes] of parts.entries()) {
    const name = new TextEncoder().encode("part-" + String(i+1).padStart(4, "0") + "." + ext);
    let crc = 0xffffffff;
    for (const b of bytes) crc = crcTable[(crc ^ b) & 255] ^ (crc >>> 8);
    crc ^= 0xffffffff;
    const file = new Uint8Array(30+name.length), entry = new Uint8Array(46+name.length);
    const f = new DataView(file.buffer), e = new DataView(entry.buffer);
    f.setUint32(0,0x04034b50,true); f.setUint16(4,20,true); f.setUint16(12,33,true);
    f.setUint32(14,crc,true); f.setUint32(18,bytes.length,true); f.setUint32(22,bytes.length,true);
    f.setUint16(26,name.length,true); file.set(name,30);
    e.setUint32(0,0x02014b50,true); e.setUint16(4,20,true); e.setUint16(6,20,true); e.setUint16(14,33,true);
    e.setUint32(16,crc,true); e.setUint32(20,bytes.length,true); e.setUint32(24,bytes.length,true);
    e.setUint16(28,name.length,true); e.setUint32(42,position,true); entry.set(name,46);
    files.push(file,bytes); directory.push(entry); directorySize += entry.length;
    position += file.length+bytes.length;
  }
  const end = new Uint8Array(22), view = new DataView(end.buffer);
  view.setUint32(0,0x06054b50,true); view.setUint16(8,parts.length,true); view.setUint16(10,parts.length,true);
  view.setUint32(12,directorySize,true); view.setUint32(16,position,true);
  return new Blob([...files,...directory,end], {type:"application/zip"});
}

async function inspect(ff, file, fields) {
  const code = await ff.ffprobe(["-v","error","-show_error",...fields,"-of","json","-o","split-probe.json",file]);
  requireValue(code === 0 || code === -1,"无法读取拆分素材。");
  const info = JSON.parse(decoder.decode(await ff.readFile("split-probe.json")));
  await ff.deleteFile("split-probe.json");
  requireValue(!info.error,"无法读取拆分素材。");
  return info;
}
const properties = ["-show_format","-show_streams","-show_chapters","-show_data_hash","sha256"];
const packetFields = ["-show_packets","-show_data_hash","sha256","-show_entries",
  "packet=stream_index,pts_time,duration_time,flags,size,data_hash"];
const durationOf = p => Number(p.duration_time) || 0;

function chooseCuts(keys, span, bytes, maxBytes, maxSeconds) {
  const count = Math.max(1, maxBytes ? Math.ceil(bytes / maxBytes) : 1, maxSeconds ? Math.ceil(span / maxSeconds) : 1);
  requireValue(count <= 512, "分段太多，请提高单段上限。");
  const step = Math.min(maxSeconds || Infinity, maxBytes ? span * maxBytes / bytes * .98 : Infinity);
  const cuts = new Set();
  let start = keys[0];
  for (let i=1; i<keys.length; i++) {
    if (keys[i]-start > step && keys[i-1] > start) {
      start = keys[i-1]; cuts.add(start);
    }
  }
  if (span + keys[0] - start > step && keys.at(-1) > start) cuts.add(keys.at(-1));
  if (!cuts.size && (maxBytes && bytes >= maxBytes || maxSeconds && span > maxSeconds) && keys.length > 1)
    cuts.add(keys[Math.floor(keys.length/2)]);
  return cuts;
}

function compareTracks(source, out) {
  requireValue(out.streams.length === source.streams.length, "拆分后轨道数发生变化。");
  const keys = ["codec_type","codec_name","profile","width","height","pix_fmt","sample_aspect_ratio","field_order",
    "color_range","color_space","color_transfer","color_primaries","chroma_location","sample_rate","channels",
    "channel_layout","bits_per_raw_sample","extradata_hash"];
  for (const [i,a] of source.streams.entries()) {
    const b = out.streams[i];
    requireValue(keys.every(k => a[k] === b[k]) && JSON.stringify(a.side_data_list) === JSON.stringify(b.side_data_list) &&
      Object.keys(a.disposition || {}).every(k => a.disposition[k] === b.disposition?.[k]),
      "分段不能完整保留原轨道规格、色彩或附加数据。");
    for (const [k,v] of Object.entries(a.tags || {})) {
      if (!/^(duration|bps|number_of_|encoder|_statistics)/i.test(k))
        requireValue(b.tags?.[k] === v,"分段的轨道标签发生变化。");
    }
  }
}

function child(view, parent, type) {
  return [...boxes(view,parent.body,parent.end)].find(b=>b.type===type);
}

// Older MOV demuxers report the last AAC packet shortened by the leading
// empty edit a second time. Require both the sample table and the edit that
// controls actual playback to agree with the original before accepting it.
function checkAudioEnd(bytes, stream, last, expected) {
  const v = new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength);
  const moov = child(v,{body:0,end:bytes.length},"moov");
  if (!moov) return false;
  const mvhd=child(v,moov,"mvhd");
  if (!mvhd || v.getUint8(mvhd.body)!==0) return false;
  const movieHz=v.getUint32(mvhd.body+12);
  for (const track of boxes(v,moov.body,moov.end)) {
    if (track.type!=="trak") continue;
    const tkhd=child(v,track,"tkhd");
    if (!tkhd || v.getUint8(tkhd.body)!==0 || v.getUint32(tkhd.body+12)!==Number(stream.id)) continue;
    const edits=child(v,track,"edts"), mdia=child(v,track,"mdia");
    if (!edits || !mdia) return false;
    const elst=child(v,edits,"elst"), mdhd=child(v,mdia,"mdhd"), minf=child(v,mdia,"minf");
    if (!elst || !mdhd || !minf || v.getUint8(elst.body)!==0 || v.getUint8(mdhd.body)!==0) return false;
    const stbl=child(v,minf,"stbl"), stts=stbl && child(v,stbl,"stts");
    if (!stts || stts.end-stts.body<16 || elst.end-elst.body!==32 || v.getUint32(elst.body+4)!==2) return false;
    if (v.getInt32(elst.body+12)!==-1 || v.getInt32(elst.body+24)!==0 ||
        v.getUint32(elst.body+16)!==65536 || v.getUint32(elst.body+28)!==65536) return false;
    const mediaHz=v.getUint32(mdhd.body+12);
    const tableEntries=v.getUint32(stts.body+4);
    if (!mediaHz || !movieHz || !tableEntries || stts.body+8+8*tableEntries!==stts.end) return false;
    const stored=v.getUint32(stts.end-4)/mediaHz;
    const end=(v.getUint32(elst.body+8)+v.getUint32(elst.body+20))/movieHz;
    const tol=1/movieHz+1/mediaHz+.000002;
    return Math.abs(stored-expected)<=tol && Math.abs(end-(Number(last.pts_time)+expected))<=tol;
  }
  return false;
}

export async function splitClip(ff, file, {maxBytes,maxSeconds}, status) {
  requireValue(file.size > 0 && file.size <= 96*MiB, "本机拆分支持最多 96 MiB 的源文件。");
  if (maxBytes != null && maxBytes !== 0)
    requireValue(Number.isSafeInteger(maxBytes) && maxBytes > 0 && maxBytes < file.size,"每段体积必须大于零且小于原文件。");
  if (maxSeconds != null && maxSeconds !== 0)
    requireValue(Number.isFinite(maxSeconds) && maxSeconds > 0,"每段时长必须是正数。");
  requireValue(maxBytes > 0 || maxSeconds > 0,"请填写单段体积、时长或两者。");
  const ext = file.name.split(".").pop().toLowerCase();
  requireValue(["mp4","mkv","mov","m4v"].includes(ext),"本机拆分支持 MP4、MOV、M4V 和 MKV。");
  const input = "split-source."+ext;
  await ff.writeFile(input,new Uint8Array(await file.arrayBuffer()));
  status("分析原始关键帧与各轨道的数据包");
  const source = await inspect(ff,input,properties);
  const videos = source.streams.filter(s=>s.codec_type==="video");
  requireValue(videos.length === 1 && !videos[0].disposition?.attached_pic &&
    source.streams.every(s=>["video","audio","subtitle"].includes(s.codec_type)) && !source.chapters?.length,
    "此拆分入口支持一个视频轨、音轨及不跨切点的字幕。带章节、附件或数据轨的拆分请使用桌面版。");
  const duration = Number(source.format.duration);
  requireValue(duration > 0 && duration <= 600,"本机拆分支持十分钟以内的素材。");
  const {packets} = await inspect(ff,input,packetFields);
  requireValue(packets?.length && packets.length <= 160000 && packets.every(p=>p.data_hash && Number.isFinite(Number(p.pts_time))),
    "源文件轨道包数或时间轴超出本机拆分范围。");
  const video = videos[0], byTrack = source.streams.map(s=>packets.filter(p=>p.stream_index===s.index));
  const subs = packets.filter(p=>source.streams.find(s=>s.index===p.stream_index)?.codec_type==="subtitle");
  requireValue(subs.every(p=>durationOf(p)>0),"字幕缺少可以核对的结束时间。");
  const videoPackets = byTrack[source.streams.indexOf(video)];
  const first = Math.min(...videoPackets.slice(0,256).map(p=>Number(p.pts_time)));
  const keys = videoPackets.filter(p=>p.flags?.includes("K")).map(p=>Number(p.pts_time)).sort((a,b)=>a-b)
    .filter(t=>t===first || !subs.some(p=>Number(p.pts_time)<t && Number(p.pts_time)+durationOf(p)>t));
  requireValue(keys.length && keys[0]===first,"源片开头没有可独立播放的关键帧。");
  const cuts = chooseCuts(keys,duration,file.size,maxBytes,maxSeconds);
  if (!cuts.size) {
    requireValue((!maxBytes || file.size<maxBytes) && (!maxSeconds || duration<=maxSeconds),"关键帧间隔超过上限，无法原样拆分。");
    return {blob:zipParts([new Uint8Array(await file.arrayBuffer())],ext),name:file.name.replace(/\.[^.]+$/,"_parts.zip"), original:false};
  }
  for (;;) {
    const ordered = [...cuts].sort((a,b)=>a-b);
    requireValue(ordered.length<512,"分段太多，请提高单段上限。");
    status("复制原始码流 · "+(ordered.length+1)+" 段");
    const args=["-v","error","-copyts","-noautorotate","-i",input,"-map","0","-map_metadata","0","-c","copy",
      "-avoid_negative_ts","disabled","-f","segment","-segment_format",ext==="mkv"?"matroska":ext==="mov"?"mov":"mp4",
      "-segment_times",ordered.join(","),"-reset_timestamps","1"];
    if (ext !== "mkv") args.push("-segment_format_options","use_editlist=1:write_btrt=0:movie_timescale=1000000:avoid_negative_ts=disabled");
    requireValue(await ff.exec([...args,"part-%04d."+ext])===0,"源封装无法按这些关键帧无损切分。");
    const parts = (await ff.listDir("/")).filter(e=>/^part-\d{4}\./.test(e.name)).map(e=>e.name).sort();
    requireValue(parts.length === ordered.length+1,"实际切点与规划不符，未交付分段。");
    let retry = false;
    const positions = source.streams.map(()=>0), files=[];
    for (const [index,path] of parts.entries()) {
      status("校验分段 "+(index+1)+"/"+parts.length);
      const out = await inspect(ff,path,properties);
      const start = index ? ordered[index-1] : first, stop = index<ordered.length ? ordered[index] : Infinity;
      const size = Number(out.format.size), seconds = Number(out.format.duration);
      requireValue(size>0 && seconds>0,"无法测量分段大小或时长。");
      if ((maxBytes && size>=maxBytes) || (maxSeconds && seconds>maxSeconds+1e-9)) {
        const inside = keys.filter(t=>t>start && t<stop && !cuts.has(t));
        requireValue(inside.length,"单个可独立播放的关键帧区间超过上限，请增大单段大小或时长。");
        cuts.add(inside[Math.floor(inside.length/2)]); retry=true; break;
      }
      compareTracks(source,out);
      const actual = (await inspect(ff,path,packetFields)).packets;
      const bytes = await ff.readFile(path);
      let shift;
      for (const [track,s] of out.streams.entries()) {
        const rows = actual.filter(p=>p.stream_index===s.index);
        if (s.codec_type==="video") requireValue(rows[0]?.flags?.includes("K"),"分段缺少起始关键帧。");
        for (const [j,b] of rows.entries()) {
          const a = byTrack[track][positions[track]++];
          requireValue(a?.data_hash && a.data_hash===b.data_hash, "分段包内容或顺序发生变化。");
          const delta = Number(a.pts_time)-Number(b.pts_time);
          if (shift===undefined) shift=delta;
          const durationMatches = Math.abs(durationOf(a)-durationOf(b))<=.0021 ||
            (ext!=="mkv" && s.codec_type==="audio" && j===rows.length-1 && checkAudioEnd(bytes,s,b,durationOf(a)));
          requireValue(Math.abs(delta-shift)<=.0021 && durationMatches,
            "分段时间轴、音画同步或字幕时长发生变化。");
        }
      }
      // Open GOP streams can start with packets the decoder silently drops.
      const decoded = await inspect(ff,path,["-select_streams","v:0","-count_frames","-show_entries","stream=nb_read_frames"]);
      requireValue(Number(decoded.streams?.[0]?.nb_read_frames) === actual.filter(p=>p.stream_index===out.streams[source.streams.indexOf(video)].index).length,
        "分段不能独立解码出全部视频帧。");
      files.push(bytes);
    }
    for (const path of parts) await ff.deleteFile(path);
    if (retry) continue;
    requireValue(positions.every((n,i)=>n===byTrack[i].length),"分段拼接后的包数与源片不同。");
    return {blob:zipParts(files,ext),name:file.name.replace(/\.[^.]+$/,"_parts.zip"),original:false};
  }
}
