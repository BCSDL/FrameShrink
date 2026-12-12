import {FFmpeg} from "./vendor/index.js";
import {processClip} from "./job.js";

const el = id => document.getElementById(id);
let current = null, saved = null, savedName = "", url = "";
function status(message) { el("status").textContent = message; el("progress").removeAttribute("value"); }
function clearResult() {
  if (url) URL.revokeObjectURL(url);
  url = ""; saved = null;
  el("save").hidden = true; el("save").removeAttribute("href");
}
function busy(value) {
  for (const id of ["source","cap","start"]) el(id).disabled = value;
  el("cancel").hidden = !value;
  el("progress").hidden = !value;
}
el("cancel").onclick = () => {
  current?.terminate(); current = null; busy(false); status("已取消");
};
function reset() { clearResult(); status(el("source").files[0]?.name || "请选择视频"); }
el("source").onchange = reset; el("cap").oninput = reset;
el("form").onsubmit = async event => {
  event.preventDefault();
  if (current) return;
  const file = el("source").files[0];
  if (!file) return;
  clearResult(); busy(true); status("加载本地处理引擎");
  const ff = new FFmpeg();
  current = ff;
  try {
    const limit = Number(el("cap").value);
    if (file.size >= Math.floor(limit * 1024 ** 2)) {
      const coreURL = new URL("./vendor/ffmpeg-core.js", location.href).href;
      await ff.load({coreURL});
      ff.on("progress", ({progress}) => {
        if (current === ff && Number.isFinite(progress) && progress >= 0) el("progress").value = Math.min(1, progress);
      });
    }
    const result = await processClip(ff, file, limit, status);
    if (current !== ff) return;
    saved = result.blob;
    savedName = result.original ? file.name : file.name.replace(/(\.[^.]+)$/, "_compressed$1");
    url = URL.createObjectURL(saved);
    const save = el("save"); save.href = url; save.download = savedName; save.hidden = false;
    status((result.original ? "原片已低于上限" : "已通过校验") + " · " + saved.size.toLocaleString() + " 字节");
  } catch (error) {
    if (current === ff) status("未生成成品 · " + (error.message || error));
  } finally {
    ff.terminate();
    if (current === ff) {current = null; busy(false);}
  }
};
// A packaged host can request the system document picker and pull chunks after the user picks a destination.
el("save").onclick = event => {
  if (window.FrameShrinkFiles && saved) {
    event.preventDefault();
    window.FrameShrinkFiles.chooseOutput(savedName, saved.type || "application/octet-stream", saved.size);
  }
};
window.frameShrinkExportChunk = async (offset, count) => {
  if (!saved || offset < 0 || count < 1 || count > 65536) throw new Error("无效的保存请求");
  const bytes = new Uint8Array(await saved.slice(offset, offset + count).arrayBuffer());
  let data = "";
  for (let i = 0; i < bytes.length; i += 8192) data += String.fromCharCode(...bytes.subarray(i, i+8192));
  return btoa(data);
};
window.frameShrinkExportStatus = message => { el("status").textContent = message; };
if ("serviceWorker" in navigator && !window.FrameShrinkFiles && window.isSecureContext) {
  navigator.serviceWorker.register("./sw.js").then(() => navigator.serviceWorker.ready).then(() => {
    el("offline").textContent = "可离线使用";
  }).catch(() => { el("offline").textContent = "离线缓存不可用"; });
}
