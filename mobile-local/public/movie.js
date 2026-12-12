const UNIT = 65536;
const ROTATIONS = { 0: [1, 0, 0, 1], 90: [0, 1, -1, 0], 180: [-1, 0, 0, -1], 270: [0, -1, 1, 0] };
const MIRRORS = { none: [1, 0, 0, 1], horizontal: [-1, 0, 0, 1], vertical: [1, 0, 0, -1] };
const FILTERS = {
  "1,0,0,1": "null",
  "0,1,-1,0": "transpose=clock",
  "-1,0,0,-1": "hflip,vflip",
  "0,-1,1,0": "transpose=cclock",
  "-1,0,0,1": "hflip",
  "1,0,0,-1": "vflip",
  "0,1,1,0": "transpose=clock,hflip",
  "0,-1,-1,0": "transpose=cclock,hflip",
};
const fail = () => {
  throw new Error("无法安全解析此 MP4/MOV 的轨道或显示矩阵。");
};
function multiply([a, b, c, d], [e, f, g, h]) {
  return [a * e + b * g, a * f + b * h, c * e + d * g, c * f + d * h];
}
export function transform(original, rotation, mirror) {
  if (!Object.hasOwn(ROTATIONS, rotation) || !Object.hasOwn(MIRRORS, mirror)) fail();
  return multiply(multiply(original, ROTATIONS[rotation]), MIRRORS[mirror]);
}
export function pixelFilter(matrix) {
  return FILTERS[matrix.join(",")];
}
function translation([a, b, c, d], w, h) {
  return [-Math.min(0, a * w) - Math.min(0, c * h), -Math.min(0, b * w) - Math.min(0, d * h)];
}
function box(view, offset, limit) {
  if (offset + 8 > view.byteLength) fail();
  let size = view.getUint32(offset),
    header = 8;
  const type = String.fromCharCode(...new Uint8Array(view.buffer, view.byteOffset + offset + 4, 4));
  if (size === 1) {
    if (offset + 16 > view.byteLength) fail();
    size = Number(view.getBigUint64(offset + 8));
    header = 16;
  } else if (size === 0) size = limit - offset;
  if (!Number.isSafeInteger(size) || size < header || size > limit - offset) fail();
  return { type, body: offset + header, end: offset + size };
}
export function* boxes(view, start, end) {
  for (let offset = start; offset < end; ) {
    const b = box(view, offset, end);
    yield b;
    offset = b.end;
  }
}
function child(view, parent, type) {
  for (const b of boxes(view, parent.body, parent.end)) if (b.type === type) return b;
}
function matrixAt(view, offset, end) {
  if (offset + 36 > end) fail();
  const v = Array.from({ length: 9 }, (_, i) => view.getInt32(offset + i * 4));
  const linear = [v[0], v[1], v[3], v[4]].map((n) => n / UNIT);
  if (!pixelFilter(linear) || v[2] || v[5] || v[8] !== 2 ** 30) fail();
  return { linear, tx: v[6], ty: v[7] };
}
export async function movieTracks(file) {
  let moov;
  // Skip mdat by its declared length. Read only the metadata, including when moov follows the media.
  for (let offset = 0; offset < file.size; ) {
    const head = new DataView(await file.slice(offset, offset + 16).arrayBuffer());
    const b = box(head, 0, file.size - offset);
    if (b.type === "moov") {
      if (moov) fail();
      moov = { body: offset + b.body, end: offset + b.end };
    }
    offset += b.end;
  }
  if (!moov) fail();
  const v = new DataView(await file.slice(moov.body, moov.end).arrayBuffer());
  const top = { body: 0, end: v.byteLength };
  const movie = child(v, top, "mvhd");
  if (!movie) fail();
  const ver = v.getUint8(movie.body);
  if (ver > 1) fail();
  const movieMatrix = matrixAt(v, movie.body + (ver ? 48 : 36), movie.end);
  if (movieMatrix.linear.join(",") !== "1,0,0,1" || movieMatrix.tx || movieMatrix.ty) fail();
  const pictures = [],
    chapterIds = new Set();
  for (const trak of boxes(v, 0, v.byteLength)) {
    if (trak.type !== "trak") continue;
    const refs = child(v, trak, "tref");
    if (refs)
      for (const r of boxes(v, refs.body, refs.end))
        if (r.type === "chap") {
          if ((r.end - r.body) % 4) fail();
          for (let i = r.body; i < r.end; i += 4) chapterIds.add(v.getUint32(i));
        }
    const mdia = child(v, trak, "mdia"),
      handler = mdia && child(v, mdia, "hdlr");
    if (!handler || handler.body + 12 > handler.end) fail();
    if (v.getUint32(handler.body + 8) !== 0x76696465) continue;
    const hdr = child(v, trak, "tkhd");
    if (!hdr) fail();
    const version = v.getUint8(hdr.body);
    if (version > 1) fail();
    const pos = hdr.body + (version ? 52 : 40);
    if (pos + 44 > hdr.end) fail();
    const { linear, tx, ty } = matrixAt(v, pos, hdr.end);
    const w = v.getUint32(pos + 36),
      h = v.getUint32(pos + 40);
    const [x, y] = translation(linear, w, h);
    if ((tx || ty) && (x !== tx || y !== ty)) fail();
    pictures.push({ linear, w, h, anchored: !!(tx || ty), offset: moov.body + pos });
  }
  if (pictures.length !== 1) throw new Error("手机方向编辑需要恰好一个视频轨。");
  return { picture: pictures[0], chapterIds };
}
export function patchDisplay(file, picture, matrix) {
  const field = new DataView(new ArrayBuffer(36));
  const [a, b, c, d] = matrix,
    [x, y] = picture.anchored ? translation(matrix, picture.w, picture.h) : [0, 0];
  if (x > 2147483647 || y > 2147483647) fail();
  [a * UNIT, b * UNIT, 0, c * UNIT, d * UNIT, 0, x, y, 2 ** 30].forEach((n, i) => field.setInt32(i * 4, n));
  return new Blob([file.slice(0, picture.offset), field, file.slice(picture.offset + 36)], {
    type: file.type || "video/mp4",
  });
}
