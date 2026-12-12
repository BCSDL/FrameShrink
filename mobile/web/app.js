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
    byId("sizeField").hidden = !size;
    byId("size").disabled = !size;
    byId("size").required = size;
    byId("timeField").hidden = !time;
    byId("duration").disabled = !time;
    byId("duration").required = time;
    byId("capLabel").textContent = splitting ? "每段大小上限（MiB）" : "成品大小上限（MiB）";
    byId("description").textContent = splitting ? "复制原轨道，在可独立播放的位置切分。两项同时设置时，先达到的上限生效。" :
        mode === "quality" ? "电脑使用最高画质设置，原样保留音轨。" : "电脑自动分配码率，校验通过后保存低于上限的成品。";
    byId("start").textContent = splitting ? "开始拆分" : "开始压缩";
}

function showState(data) {
    pairView(false);
    const source = byId("source");
    if (source.length !== data.sources.length || data.sources.some((s, i) =>
            source.options[i].value !== s.id || source.options[i].text !== s.name)) {
        source.replaceChildren(...data.sources.map(s => new Option(s.name, s.id)));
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
byId("pair").onsubmit = event => {
    event.preventDefault();
    act(async () => {
        await api("/api/pair", {code: byId("code").value});
        byId("code").value = "";
    });
};
byId("setup").onsubmit = event => {
    event.preventDefault();
    const request = {source: byId("source").value, mode: byId("mode").value};
    if (!byId("size").disabled) request.bytes = Math.floor(Number(byId("size").value) * 1024 ** 2);
    if (!byId("duration").disabled) request.seconds = Number(byId("duration").value);
    byId("start").disabled = true;
    act(() => api("/api/jobs", request));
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
