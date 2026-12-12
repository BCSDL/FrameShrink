import { ensure } from "./job.js";

// Only edit the track header of our private FFmpeg-produced MKV. Media and seek offsets stay fixed.
function vint(bytes, pos, id) {
  const first = bytes[pos];
  ensure(first, "Matroska 元素头无效。");
  let width = 1,
    mask = 128;
  while (!(first & mask)) {
    width++;
    mask >>= 1;
  }
  ensure(width <= (id ? 4 : 8) && pos + width <= bytes.length, "Matroska 元素头不完整。");
  let value = BigInt(id ? first : first - mask);
  for (let i = 1; i < width; i++) value = (value << 8n) + BigInt(bytes[pos + i]);
  return { value, width };
}
function* elements(bytes, start, end) {
  for (let pos = start; pos < end; ) {
    const id = vint(bytes, pos, true),
      size = vint(bytes, pos + id.width, false);
    const body = pos + id.width + size.width,
      unknown = (1n << BigInt(7 * size.width)) - 1n;
    const stop = size.value === unknown ? end : body + Number(size.value);
    ensure(Number.isSafeInteger(stop) && stop <= end, "Matroska 元素范围无效。");
    yield { id: Number(id.value), pos, body, stop, width: size.width };
    pos = stop;
  }
}
function uint(bytes, a, b) {
  let v = 0n;
  for (let i = a; i < b; i++) v = (v << 8n) + BigInt(bytes[i]);
  return v;
}
function write(bytes, pos, n, value) {
  for (let i = n - 1; i >= 0; i--) {
    bytes[pos + i] = Number(value & 255n);
    value >>= 8n;
  }
}
function writeSize(bytes, pos, n, value) {
  const marker = 1n << BigInt(n * 7);
  ensure(n >= 1 && BigInt(value) < marker - 1n, "Matroska 轨道头不足以保存该倍速。");
  write(bytes, pos, n, marker + BigInt(value));
}
function repairCrc(bytes, parent) {
  const crc = [...elements(bytes, parent.body, parent.stop)].find((t) => t.id === 0xbf);
  if (!crc) return;
  ensure(crc.stop - crc.body === 4, "Matroska 轨道校验字段无效。");
  let value = 0xffffffff;
  for (let i = parent.body; i < parent.stop; i++) {
    if (i === crc.pos) {
      i = crc.stop - 1;
      continue;
    }
    value ^= bytes[i];
    for (let j = 0; j < 8; j++) value = (value >>> 1) ^ (value & 1 ? 0xedb88320 : 0);
  }
  new DataView(bytes.buffer, bytes.byteOffset).setUint32(crc.body, (value ^ 0xffffffff) >>> 0, true);
}
export function scaleDefaultDuration(bytes, speed) {
  const segment = [...elements(bytes, 0, bytes.length)].find((x) => x.id === 0x18538067);
  ensure(segment, "缺少 Matroska 分段头。");
  for (const tracks of elements(bytes, segment.body, segment.stop)) {
    if (tracks.id !== 0x1654ae6b) continue;
    for (const entry of elements(bytes, tracks.body, tracks.stop)) {
      if (entry.id !== 0xae) continue;
      const fields = [...elements(bytes, entry.body, entry.stop)],
        type = fields.find((t) => t.id === 0x83);
      if (!type || uint(bytes, type.body, type.stop) !== 1n) continue;
      const dur = fields.find((t) => t.id === 0x23e383);
      if (!dur) return;
      const ns = Math.round(Number(uint(bytes, dur.body, dur.stop)) / speed);
      ensure(Number.isSafeInteger(ns) && ns > 0, "MKV 的默认帧时长超出可表示范围。");
      const value = BigInt(ns),
        width = Math.max(dur.stop - dur.body, Math.ceil(value.toString(2).length / 8));
      const grow = width - (dur.stop - dur.body),
        newLengthWidth = entry.width - grow;
      ensure(newLengthWidth >= 1, "MKV 的轨道头空间不足。");
      if (grow) bytes.copyWithin(entry.body - grow, entry.body, dur.body);
      writeSize(bytes, entry.pos + 1, newLengthWidth, entry.stop - entry.body + grow);
      writeSize(bytes, dur.pos + 3 - grow, dur.width, width);
      write(bytes, dur.body - grow, width, value);
      repairCrc(bytes, { ...entry, body: entry.body - grow });
      repairCrc(bytes, tracks);
      return;
    }
    throw new Error("缺少可识别的视频轨道。");
  }
  throw new Error("缺少 Matroska 轨道头。");
}
