"""Run watched files through the same planner, controls and verified exporters as manual jobs."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import threading

from PySide6.QtCore import QThread, Signal

from . import engine
from .activity import ActivityMonitor, evaluate_activity, priority_process
from .shared_watch import shared_lease, _sha
from .control import TaskControl
from .media import probe
from .planner import Settings, build_plan
from .splitter import destination_folder
from .watchfolder import WatchFolder, watch_database_path

MIN_BUDGET = 10
POLL_SECONDS = 3


def output_for(rule, default_folder):
    mode = rule.get("output_mode", "subfolder")
    if mode == "subfolder":
        return Path(rule["source"]).expanduser() / "FrameShrink"
    return Path(default_folder if mode == "default" else rule["custom_output"]).expanduser()


def output_candidate(source, folder, template, suffix):
    name = template.strip().replace("{name}", Path(source).stem)
    if not name or any(c in name for c in '\\/:*?"<>|') or name in (".", "..") or name.endswith((".", " ")):
        raise ValueError("文件名不能包含路径或特殊字符。")
    return folder / (name + suffix)


def completed_output(item, cancel=None):
    """Recover the narrow interval after successful publication and before queue acknowledgement."""
    output = item.destination
    if not output:
        return None
    split_dir = destination_folder(output)
    for product, report in ((output, output.with_name(output.name + ".report.json")),
                            (split_dir, split_dir / "split.report.json")):
        if not report.is_file():
            continue
        data = json.loads(report.read_text(encoding="utf-8"))
        if data.get("watch_item") != item.key or Path(data["source"]) != item.path or Path(data["output"]) != product:
            continue
        if product == output and product.is_file() and product.stat().st_size == data["bytes"]:
            if data.get("sha256") and _sha(product, cancel) != data["sha256"]:
                raise RuntimeError("交付记录与文件摘要不一致，已保留原文件，请核对后重试。")
            return product
        if product == split_dir and data.get("parts") and all(
            Path(p["path"]).parent == product and Path(p["path"]).is_file()
            and Path(p["path"]).stat().st_size == p["bytes"] for p in data["parts"]
        ):
            return product
    return None


class WatchControl(TaskControl):
    def __init__(self, percent, scanner, item):
        super().__init__(percent)
        self.scanner, self.item = scanner, item
        self.watch_item = item.key

    def check_source(self):
        if not self.scanner.is_ready(self.item):
            raise RuntimeError("源视频在等待或处理期间发生变化，将重新等待录制结束。")


class Devices:
    """Apply the saved adapter selection and lease mixed-queue devices per file."""
    def __init__(self):
        self.lock = threading.Condition()
        self.in_use = set()

    @contextmanager
    def acquire(self, plan, selection, control):
        mode = plan.settings.acceleration
        if getattr(plan, "passthrough", False) or plan.settings.mode not in ("size", "quality") or mode not in ("gpu", "mixed"):
            yield None
            return
        available = [d for d in engine.capabilities().get("devices", []) if d.get("usable")]
        if mode == "gpu":
            choices = [d for d in available if [d["kind"], d["index"], d["name"]] == selection]
        else:
            ids = plan.settings.selected_devices
            choices = [d for d in available if (f"{d['kind']}:{d['index']}" in ids if ids else d["kind"] != "cpu")]
        choices = [d for d in choices if (engine.SOFTWARE.get(plan.video_codec) if d["kind"] == "cpu"
                                           else f"{plan.video_codec}_{d['kind']}") in d.get("encoders", [])]
        if not choices:
            raise ValueError("预设中的设备当前不可用或无法编码该素材，请更改预设后重试。")
        with self.lock:
            while True:
                if control.is_set():
                    raise engine.Cancelled("监视已停止")
                chosen = next((d for d in choices if (d["kind"], d["index"]) not in self.in_use), None)
                if chosen:
                    key = chosen["kind"], chosen["index"]
                    self.in_use.add(key)
                    break
                self.lock.wait(.2)
        try:
            yield chosen
        finally:
            with self.lock:
                self.in_use.discard(key)
                self.lock.notify_all()


@dataclass
class Running:
    item: object
    control: WatchControl
    budget: int
    uses_gpu: bool
    progress: str = "正在分析"
    future: object = None
    has_device: bool = False


class WatchRunner(QThread):
    changed = Signal(str, object, int)
    message = Signal(str)

    def __init__(self, rule, default_folder, parent=None, *, interval=POLL_SECONDS, settle_seconds=30, database=None):
        super().__init__(parent)
        self.rule = dict(rule)
        self.default_folder = default_folder
        self.interval = interval
        self.settle_seconds = settle_seconds
        self.database = database or watch_database_path().with_name("watch-" + rule["generation"] + ".sqlite3")
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.manual = threading.Event()
        self.paused = threading.Event()
        if rule.get("paused"):
            self.paused.set()
        self.retry = threading.Event()
        self.devices = Devices()
        self.lock = threading.Lock()
        self.active = {}
        self.remote_jobs = set()
        self.recent = deque(maxlen=12)

    def stop(self):
        self.stopping.set()
        with self.lock:
            for job in self.active.values():
                job.control.set()
        self.wake.set()

    def set_flag(self, flag, enabled):
        if flag.is_set() == enabled:
            return
        if enabled:
            flag.set()
        else:
            flag.clear()
        with self.lock:
            if enabled:
                for job in self.active.values():
                    job.control.pause(True)
        self.wake.set()

    def update_rule(self, rule):
        with self.lock:
            self.rule = dict(rule)
        self.wake.set()

    def run(self):
        monitor = ActivityMonitor()
        scanner = None
        try:
            with ThreadPoolExecutor(max_workers=16, thread_name_prefix="watch-export") as pool:
                try:
                    while not self.stopping.is_set():
                        self.wake.clear()
                        try:
                            with self.lock:
                                rule = self.rule.copy()
                            folder = output_for(rule, self.default_folder)
                            if scanner is None or scanner.output != folder.resolve():
                                scanner = WatchFolder(self.database, Path(rule["source"]), folder, settle_seconds=self.settle_seconds)
                            self._tick(rule, scanner, monitor, pool)
                        except Exception as exc:
                            with self.lock:
                                for job in self.active.values():
                                    job.control.pause(True)
                            self.changed.emit("监视暂缓 · " + str(exc), list(self.recent), 0)
                        self.wake.wait(self.interval)
                finally:
                    self.stop()
        finally:
            monitor.close()

    def _tick(self, rule, scanner, monitor, pool):
        if self.retry.is_set():
            scanner.retry_failed()
            self.retry.clear()
        with self.lock:
            done = [key for key, job in self.active.items() if job.future.done()]
            for key in done:
                job = self.active.pop(key)
                try:
                    summary = job.future.result()
                    if summary == "peer_busy":
                        self.remote_jobs.add(key)
                        continue
                    self.remote_jobs.discard(key)
                except Exception as exc:
                    summary = "失败 · " + str(exc)
                if summary:
                    line = f"{job.item.path.name} · {summary}"
                    self.recent.appendleft(line)
                    self.message.emit(line)
        items = scanner.poll()
        settings = Settings(**rule["preset"])
        use_gpu = (settings.mode in ("size", "quality") and settings.acceleration != "cpu"
                   or settings.mode == "orient" and settings.orientation_method == "pixels" and settings.acceleration != "cpu")
        busy_policy = rule.get("busy_policy", "wait")
        sample = monitor.sample(encoding=bool(self.active) or self.manual.is_set())

        priority = priority_process(rule.get("priority_apps", "")) if busy_policy != "always" else None

        def policy(use_gpu):
            return evaluate_activity(sample, priority_app=priority, policy=busy_policy, threshold=rule.get("busy_percent", 70),
                idle_minutes=rule.get("idle_minutes", 5) if busy_policy == "idle" else 0,
                start_minute=rule.get("start_minute") if rule.get("window_enabled") else None,
                end_minute=rule.get("end_minute") if rule.get("window_enabled") else None, use_gpu=use_gpu)

        decision = policy(use_gpu)
        with self.lock:
            hold = self.stopping.is_set() or self.paused.is_set() or self.manual.is_set()
            low_slot_taken = False
            # The oldest file may still be waiting for an encoder held by a
            # later one. Let a device holder run first when only one may run.
            for job in sorted(self.active.values(), key=lambda task: not task.has_device):
                now = policy(job.uses_gpu)
                low_slot_wait = now.action == "minimum" and low_slot_taken
                if now.action == "minimum":
                    low_slot_taken = True
                job.control.set_percent(MIN_BUDGET if now.action == "minimum" else job.budget)
                job.control.pause(hold or now.action == "wait" or low_slot_wait)
            waiting = [item for item in items if item.key not in self.active]
            self.remote_jobs.intersection_update(item.key for item in items)
            waiting.sort(key=lambda item: item.key in self.remote_jobs)
            capacity = 1 if settings.acceleration == "parallel" or settings.mode.startswith("split_") else settings.workers
            # Under contention admit only one new job, even for a mixed-device preset.
            if decision.action == "minimum":
                capacity = 1
            if not hold and decision.action != "wait":
                for item in waiting[:max(0, min(16, capacity) - len(self.active))]:
                    percent = MIN_BUDGET if decision.action == "minimum" else settings.resource_percent
                    job = Running(item, WatchControl(percent, scanner, item), settings.resource_percent, use_gpu)
                    self.active[item.key] = job
                    job.future = pool.submit(self._process, scanner, job, rule)
            waiting = [item for item in waiting if item.key not in self.active]
            rows = [f"{job.item.path.name} · {'已暂停 · ' if job.control.paused else ''}{job.progress}"
                    for job in self.active.values()]
        rows.extend(f"{i.path.name} · 待处理" for i in waiting)
        failed = scanner.failed_items()
        rows.extend(f"{p.name} · 失败 · {reason}" for p, reason in failed)
        rows.extend(line for line in self.recent if line not in rows)
        if self.paused.is_set():
            status = "自动队列已暂停"
        elif self.manual.is_set():
            status = "等待手动队列完成"
        else:
            budget = MIN_BUDGET if decision.action == "minimum" else settings.resource_percent
            status = decision.reason + ("" if decision.action == "wait" else f" · 运行预算 {budget}%")
        self.changed.emit(f"{status} · 处理中 {len(self.active)} · 待处理 {len(waiting)}", rows, len(failed))

    def _process(self, scanner, job, rule):
        item, control = job.item, job.control
        def progress(value, message):
            job.progress = (f"{value:.0%} · " if value else "") + message
        with scanner.lease(item) as acquired:
            if not acquired:
                return None
            try:
                with shared_lease(item.path, scanner.output, rule.get("shared_queue"), rule, control) as (claimed, receipt):
                    if not claimed:
                        return "peer_busy"
                    peer = receipt.completed() if receipt else None
                    if peer:
                        control.check_source()
                        scanner.acknowledge(item)
                        return "其他电脑已完成 → " + str(peer)
                    # A shared worker must never re-sign a stale product after its
                    # receipt fails verification, including same-size replacements.
                    existing = None if receipt else completed_output(item, control)
                    if existing is not None:
                        scanner.acknowledge(item)
                        return "已恢复交付记录 → " + str(existing)
                    control.wait_if_paused()
                    info = probe(str(item.path), exact=True, progress=lambda m: progress(0, m), cancel=control)
                    control.check_source()
                    plan = build_plan(info, Settings(**rule["preset"]))
                    if plan.errors:
                        raise ValueError("；".join(plan.errors))
                    if plan.passthrough and plan.settings.below_limit == "skip_watch":
                        control.check_source()
                        scanner.acknowledge(item)
                        return "原片已达标 · 已跳过 → " + str(item.path)
                    candidate = output_candidate(item.path, scanner.output, rule["output_name"], plan.output_suffix)
                    destination = scanner.reserve_output(item, candidate)
                    with self.devices.acquire(plan, rule.get("selected_device"), control) as device:
                        job.has_device = device is not None
                        result = engine.run_job(plan, str(destination), progress, control, device)
                    if receipt:
                        control.check_source()
                        receipt.publish(result["path"])
                        control.check_source()
                    scanner.acknowledge(item)
                    return "已校验 → " + result["path"]
            except Exception as exc:
                if self.stopping.is_set() or control.is_set():
                    return None
                if not scanner.is_ready(item):
                    return "文件有变化，等待重新扫描"
                scanner.fail(item, str(exc))
                return "失败 · " + str(exc)
