import {FFmpeg} from "./vendor/index.js";
import {editClip} from "./edit.js";

const el = id => document.getElementById(id);
// Remember edit controls only. A file or conversion grant never survives a reload.
const preferenceKey = "frameshrink.editor.v1";
const fields = ["mode","cap","speed","fps","angle","mirror","method","partMiB","partSec"];
try {
  const values = JSON.parse(localStorage.getItem(preferenceKey) || "{}");
  for (const id of fields) {
    const field = el(id), value = values[id];
    if (typeof value !== "string" || value.length > 64) continue;
    if (field.options && !Array.from(field.options).some(o => o.value === value)) continue;
    const before = field.value;
    field.value = value;
    if (!field.validity.valid) field.value = before;
  }
} catch {}
el("form").addEventListener("change", () => {
  try {
    localStorage.setItem(preferenceKey, JSON.stringify(Object.fromEntries(fields.map(k => [k, el(k).value]))));
  } catch {}
});
const requestedCap = Number(new URLSearchParams(location.hash.slice(1)).get("cap"));
if (requestedCap >= .001 && requestedCap <= 96) el("cap").value = String(requestedCap);
// A WebCodecs preference is advisory. The WASM engine never claims it used a
// hardware codec just because the host browser accepted a configuration.
async function codecSupport(api, config) {
  if (!api?.isConfigSupported) return "未知";
  try { return (await api.isConfigSupported(config)).supported ? "支持" : "不支持"; }
  catch { return "未知"; }
}
const codecPanel = el("codecSupport").closest("details");
codecPanel.addEventListener("toggle", async () => {
  if (!codecPanel.open || codecPanel.dataset.checked) return;
  codecPanel.dataset.checked = "1";
  const lines = ["浏览器接口 · 解码 / 编码（与离线 FFmpeg 的能力独立，不保证使用硬件）"];
  for (const [name,codec] of [["H.264","avc1.640028"],["HEVC 10 位","hvc1.2.4.L120.B0"],["AV1","av01.0.08M.08"]]) {
    const cfg = {codec,hardwareAcceleration:"prefer-hardware"};
    const dec = await codecSupport(globalThis.VideoDecoder,{...cfg,codedWidth:1920,codedHeight:1080});
    const enc = await codecSupport(globalThis.VideoEncoder,{...cfg,width:1920,height:1080,bitrate:6000000,framerate:30});
    lines.push(name+"  "+dec+" / "+enc);
  }
  for (const [name,codec] of [["AAC","mp4a.40.2"],["Opus","opus"],["FLAC","flac"],["MP3","mp3"]]) {
    const cfg = {codec,sampleRate:48000,numberOfChannels:2};
    const dec = await codecSupport(globalThis.AudioDecoder,cfg);
    const enc = await codecSupport(globalThis.AudioEncoder,{...cfg,bitrate:128000});
    lines.push(name+"  "+dec+" / "+enc);
  }
  el("codecSupport").style.whiteSpace="pre-line";
  el("codecSupport").textContent=lines.join("\n");
});
let current = null, saved = null, savedName = "", url = "";
function status(message) { el("status").textContent = message; el("progress").removeAttribute("value"); }
function clearResult() {
  if (url) URL.revokeObjectURL(url);
  url = ""; saved = null;
  el("save").hidden = true; el("save").removeAttribute("href");
}
function busy(value) {
  for (const control of el("form").elements) {
    if (control.id !== "cancel") control.disabled = value || !!control.closest("[hidden]");
  }
  el("cancel").hidden = !value;
  el("progress").hidden = !value;
}
el("cancel").onclick = () => {
  current?.terminate(); current = null; busy(false); status("已取消");
};
let clips = [];
function reset() {
  clearResult();
  status(clips.length > 1 ? "已选择 " + clips.length + " 段视频 · " +
    (clips.reduce((n, f) => n + f.size, 0) / 1048576).toFixed(2) + " MiB" : clips[0]?.name || "请选择视频");
}
function showOptions() {
  const mode=el("mode").value;
  el("operation").textContent = clips.length > 1 ? "先合并，再执行所选操作" : "处理方式";
  el("mergeNote").hidden = mode !== "merge" && clips.length < 2;
  for (const [id, visible] of Object.entries({sizeOpts:["size","combined"].includes(mode),codecOpts:mode==="size",speedOpts:["speed","combined"].includes(mode),
       orientOpts:mode==="orient",splitOpts:mode==="split",qualityNote:mode==="quality"})) el(id).hidden=!visible;
  busy(false);
}
el("form").addEventListener("input", reset);
el("mode").onchange = () => { el("convertToH264").checked = false; showOptions(); reset(); };
function renderClips() {
  el("selection").hidden = !clips.length;
  el("queue").replaceChildren();
  el("convertToH264").checked = false;
  clips.forEach((file, index) => {
    const item = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = file.name;
    item.append(name);
    for (const [label, step] of [["上移", -1], ["下移", 1], ["移除", 0]]) {
      const to = index + step;
      if (to < 0 || to >= clips.length) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.setAttribute("aria-label", label + "第 " + (index + 1) + " 段");
      button.onclick = () => {
        clips.splice(index, 1);
        if (step) clips.splice(to, 0, file);
        renderClips();
      };
      item.append(button);
    }
    el("queue").append(item);
  });
  showOptions(); reset();
}
for (const id of ["source", "append"]) el(id).onchange = () => {
  const files = Array.from(el(id).files);
  el(id).value = "";
  if (!files.length) return;
  clips = id === "source" ? files : clips.concat(files);
  if (clips.length > 1) el("mode").value = "merge";
  renderClips();
};
showOptions();
el("form").onsubmit = async event => {
  event.preventDefault();
  if (current) return;
  let file = clips[0];
  if (!file) return status("请选择视频");
  if (el("mode").value === "merge" && clips.length < 2) return status("仅合并需要至少两段视频，请追加视频。");
  clearResult(); busy(true); status("加载本地处理引擎");
  let ff = new FFmpeg();
  current = ff;
  try {
    const limit = Number(el("cap").value), mode=el("mode").value;
    const settings={mode,limitMiB:limit,convertToH264:mode==="size" && el("convertToH264").checked,
                    speed:el("speed").value,fps:el("fps").value.trim(),pitch:el("pitch").checked,
                    angle:Number(el("angle").value),mirror:el("mirror").value,method:el("method").value};
    const report = message => { if (current===ff) status(message); };
    const coreURL = new URL("./vendor/ffmpeg-core.js", location.href).href;
    if (clips.length > 1) {
      const {mergeClips} = await import("./merge.js");
      if (current !== ff) return;
      await ff.load({coreURL});
      file = await mergeClips(ff, clips, report);
      if (current !== ff) return;
      // Reclaim the entire merge filesystem. The wasm ffprobe retains
      // -show_frames and other flags, so the next edit needs a fresh worker.
      ff.terminate();
      current = ff = new FFmpeg();
    }
    const needsEngine = mode==="size" ? file.size >= Math.floor(limit * 1024 ** 2) : !(mode==="orient" && settings.method==="metadata");
    if (needsEngine && mode !== "merge") {
      await ff.load({coreURL});
      ff.on("progress", ({progress}) => {
        if (current === ff && Number.isFinite(progress) && progress >= 0) el("progress").value = Math.min(1, progress);
      });
    }
    let result;
    if (mode==="merge") result = {blob: file, name: file.name};
    else if (mode==="split") {
      const {splitClip}=await import("./split.js");
      const maxBytes=el("partMiB").value ? Math.floor(Number(el("partMiB").value)*1048576) : null;
      const maxSeconds=el("partSec").value ? Number(el("partSec").value) : null;
      result=await splitClip(ff,file,{maxBytes,maxSeconds},report);
    } else result=await editClip(ff,file,settings,report);
    if (current !== ff) return;
    saved = result.blob;
    const suffix={size:"compressed",quality:"lossless",orient:"oriented",speed:"retimed",combined:"retimed_compressed"};
    savedName = result.name || (result.original ? file.name : file.name.replace(/(\.[^.]+)$/, "_"+suffix[mode]+"$1"));
    url = URL.createObjectURL(saved);
    const save = el("save"); save.href = url; save.download = savedName; save.hidden = false;
    status((clips.length > 1 ? clips.length + " 段已合并 · " : "") +
           (result.original ? "已保留原码流" : result.converted ? "已转为 H.264 并通过校验" : "已通过校验") +
           " · " + saved.size.toLocaleString() + " 字节");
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
  navigator.serviceWorker.register("./sw.js").then(async registration => {
    const label = () => {
      el("offline").textContent = registration.waiting
        ? "新版已就绪，请在任务完成并保存成品后关闭所有帧度页面，再重新打开"
        : "可离线使用";
    };
    const observe = () => registration.installing?.addEventListener("statechange", label);
    registration.addEventListener("updatefound", observe);
    observe();
    await navigator.serviceWorker.ready;
    label();
  }).catch(() => { el("offline").textContent = "离线缓存不可用"; });
}
