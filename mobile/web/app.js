"use strict";
const byId = id => document.getElementById(id);
let current = null;
let polling = false;
let revision = 0;

function pairView(pairing) {
    byId("pair").hidden = !pairing;
    byId("setup").hidden = pairing;
    if (pairing) byId("job").hidden = true;
}

async function api(path, body) {
    const options = body === undefined ? {} : {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-FrameShrink": "1"},
        body: JSON.stringify(body),
    };
    const response = await fetch(path, options);
    if (response.status === 401) pairView(true);
    if (!response.ok) throw new Error((await response.text()) || response.statusText);
    return response.json();
}

function modeFields() {
    const mode = byId("mode").value;
    const splitting = mode.startsWith("split_");
    const size = ["size", "split_size", "split_both"].includes(mode);
    const time = ["split_time", "split_both"].includes(mode);
    const compress = mode === "size" || mode === "quality";
    const speed = mode === "speed" || (compress && byId("enableSpeed").checked);
    const orient = mode === "orient";
    byId("deviceField").hidden = !(compress || (orient && byId("orientationMethod").value === "pixels"));
    byId("audioField").hidden = mode !== "size";
    byId("orientationFields").hidden = !orient;
    byId("speedToggle").hidden = !compress;
    byId("speedFields").hidden = !speed;
    byId("factor").required = speed;
    byId("factor").disabled = !speed;
    byId("sizeField").hidden = !size;
    byId("size").disabled = !size;
    byId("size").required = size;
    byId("timeField").hidden = !time;
    byId("duration").disabled = !time;
    byId("duration").required = time;
    byId("capLabel").textContent = splitting ? "每段大小上限（MiB）" : "成品大小上限（MiB）";
    const descriptions = {
        size: "电脑自动分配码率，校验通过后保存低于上限的成品。",
        quality: "电脑使用最高画质设置。",
        speed: "按源文件当前播放速度计算，默认保留全部原帧并保持音高。",
        orient: byId("orientationMethod").value === "pixels"
            ? "以原片当前显示方向为起点。先旋转，再镜像，按新的像素尺寸导出。无损编码可能增加文件体积。"
            : "复制 MP4、MOV 或 M4V 的原码流，按所选方向写入显示标记。播放方向取决于平台或播放器是否读取标记。",
    };
    byId("description").textContent = descriptions[mode] || "按关键帧拆分，复制原轨道。";
    let action = splitting ? "开始拆分" : "开始压缩";
    if (speed) action = compress ? "压缩并变速" : "开始变速";
    if (orient) action = "导出旋转与镜像";
    byId("start").textContent = action;
}

function showState(data) {
    pairView(false);
    const source = byId("source");
    if (source.length !== data.sources.length || data.sources.some((s, i) =>
            source.options[i].value !== s.id || source.options[i].text !== s.name)) {
        source.replaceChildren(...data.sources.map(s => new Option(s.name, s.id)));
        requestPreview();
    }
    const job = data.job;
    const running = job && job.state === "running";
    byId("job").hidden = !job;
    byId("start").disabled = !!running;
    if (job) {
        byId("name").textContent = job.source;
        byId("status").textContent = (running && job.paused ? "已暂停 · " : "") + job.message;
        byId("metrics").textContent = job.metrics;
        byId("controls").hidden = !running;
        byId("pause").textContent = job.paused ? "继续处理" : "暂停";
        document.querySelector("progress").value = job.progress;
        if (!current || current.id !== job.id || current.files.length !== job.files.length) {
            const links = job.files.map(file => {
                const a = document.createElement("a");
                a.href = file.url;
                a.download = file.name;
                a.textContent = file.name;
                return a;
            });
            byId("downloads").replaceChildren(...links);
        }
    }
    current = job;
}

async function refresh() {
    const start = revision;
    try {
        const data = await api("/api/state");
        if (start === revision) showState(data);
    } catch (error) {
        if (start === revision && byId("pair").hidden) byId("notice").textContent = error.message;
    }
}

async function act(fn) {
    revision++;
    byId("notice").textContent = "";
    try { await fn(); await refresh(); }
    catch (error) { byId("notice").textContent = error.message; await refresh(); }
}

byId("mode").onchange = modeFields;
byId("enableSpeed").onchange = modeFields;
byId("orientationMethod").onchange = modeFields;
byId("pair").onsubmit = event => {
    event.preventDefault();
    act(async () => {
        await api("/api/pair", {code: byId("code").value});
        byId("code").value = "";
    });
};
function jobRequest() {
    const request = {source: byId("source").value, mode: byId("mode").value};
    if (!byId("deviceField").hidden) request.acceleration = byId("acceleration").value;
    if (!byId("audioField").hidden) request.audio_policy = byId("audioPolicy").value;
    if (request.mode === "orient") {
        request.orientation_rotation = Number(byId("rotation").value);
        request.orientation_mirror = byId("mirror").value;
        request.orientation_method = byId("orientationMethod").value;
    }
    if (!byId("size").disabled) request.bytes = Math.floor(Number(byId("size").value) * 1024 ** 2);
    if (!byId("duration").disabled) request.seconds = Number(byId("duration").value);
    if (!byId("factor").disabled) {
        request.speed_factor = byId("factor").value.trim();
        request.speed_max_fps = byId("maxFps").value.trim();
        request.speed_change_pitch = byId("changePitch").checked;
    }
    return request;
}
let previewRevision = 0, previewTimer;
function requestPreview() {
    const token = ++previewRevision;
    clearTimeout(previewTimer);
    const label = byId("codecInfo");
    label.textContent = "正在检查电脑的编解码能力…";
    previewTimer = setTimeout(async () => {
        try {
            const data = await api("/api/preview", jobRequest());
            if (token === previewRevision) label.textContent = data.lines.join("\n");
        } catch (error) {
            if (token === previewRevision) label.textContent = error.message;
        }
    }, 300);
}
byId("setup").addEventListener("change", requestPreview);
byId("setup").onsubmit = event => {
    event.preventDefault();
    byId("start").disabled = true;
    act(() => api("/api/jobs", jobRequest()));
};
byId("pause").onclick = () => act(() => api("/api/control", {id: current.id, action: current.paused ? "resume" : "pause"}));
byId("cancel").onclick = () => {
    if (confirm("取消当前任务？")) act(() => api("/api/control", {id: current.id, action: "cancel"}));
};
modeFields();
refresh();
setInterval(async () => {
    if (polling || document.hidden || !byId("pair").hidden) return;
    polling = true;
    try { await refresh(); } finally { polling = false; }
}, 1200);
