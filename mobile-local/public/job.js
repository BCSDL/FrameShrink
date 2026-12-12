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

const inspect = (ff, filename) => probe(ff, filename, ["-show_streams", "-show_format", "-show_chapters", "-show_data_hash", "sha256"]);
function compareTags(before, after) {
  const dest = Object.fromEntries(Object.entries(after || {}).map(([k,v]) => [k.toLowerCase(),v]));
  for (const [k, value] of Object.entries(before || {})) {
    if (!neutralTags.has(k.toLowerCase())) ensure(dest[k.toLowerCase()] === value, "输出标签发生变化：" + k);
  }
}


export {ensure, probe, inspect, compareTags, videoKeys, audioKeys};
