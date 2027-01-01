import ctypes as c
from types import SimpleNamespace

from compressor import activity, hardware, nvidia


class Driver:
    stopped = 0

    def nvmlInit_v2(self):
        return 0

    def nvmlShutdown(self):
        self.stopped += 1

    def nvmlDeviceGetCount_v2(self, count):
        count._obj.value = 2
        return 0

    def nvmlDeviceGetHandleByIndex_v2(self, index, handle):
        handle._obj.value = 1 << 37
        return index

    def nvmlDeviceGetName(self, handle, name, length):
        name.value = b"RTX"
        return 0

    def nvmlDeviceGetMemoryInfo_v2(self, handle, info):
        assert info._obj.version == 0x02000028
        info._obj.used = 1024**3
        info._obj.total = 12 * 1024**3
        return 0

    def nvmlDeviceGetPowerUsage(self, handle, value):
        assert handle.value == 1 << 37
        value._obj.value = 12500
        return 0

    def nvmlDeviceGetEncoderUtilization(self, handle, value, period):
        value._obj.value = 88
        return 0

    def nvmlDeviceGetUtilizationRates(self, handle, value):
        value._obj.gpu = 12
        return 0


def test_sensor_sampling_no_cli_when_nvml_available(monkeypatch):
    lib = Driver()
    monkeypatch.setattr(nvidia, "_driver", lambda *_: lib)
    monkeypatch.setattr(hardware, "_nvidia_rows", lambda *_: 1 / 0)
    monkeypatch.setattr(activity.sys, "platform", "win32")
    data = hardware.telemetry()
    assert len(data["gpus"]) == 1 and data["gpu_source"] == "NVML"
    gpu = data["gpus"][0]
    assert gpu["decoder_percent"] is None and gpu["encoder_percent"] == 88
    assert gpu["power_w"] == 12.5 and gpu["memory_used_mib"] == 1024
    assert gpu["memory_total_mib"] == 12288 and gpu["gpu_percent"] == 12
    assert activity._aggregate_gpu() == 88
    assert lib.stopped == 2


def test_sensor_optional_driver_failure_reverts_to_cli(monkeypatch):
    def no_driver(*_):
        raise OSError()
    monkeypatch.setattr(nvidia, "_driver", no_driver)
    monkeypatch.setattr(hardware, "_nvidia_rows",
                        lambda *_: [["1", "GPU", "N/A", "101", "-1", "999", "89", "NaN"]])
    assert nvidia.sdk_details() == ""
    src, (gpu,) = hardware.gpu_telemetry()
    assert src == "nvidia-smi" and gpu["decoder_percent"] == 89
    assert all(gpu[key] is None for key in ("power_w", "memory_used_mib", "encoder_percent", "gpu_percent"))
    monkeypatch.setattr(hardware, "_nvidia_rows", lambda *_: [])
    assert hardware.gpu_telemetry() == (None, [])


def test_sdk_driver_version_and_decode_capability(monkeypatch):
    def version(out):
        out._obj.value = (13 << 4) | 1
        return 0

    def probe(out):
        caps = out._obj
        assert c.sizeof(caps) == 88
        caps.supported = (caps.codec == 8 and caps.chroma == 1 and caps.depth_minus_8 == 2)
        return 0

    driver = SimpleNamespace(NvEncodeAPIGetMaxSupportedVersion=version, cuvidGetDecoderCaps=probe)
    monkeypatch.setattr(nvidia, "_driver", lambda *_: driver)
    assert nvidia.nvenc_version() == "13.1"
    assert nvidia._decoder_labels(driver) == "HEVC 10 位"


def test_nvdec_never_leaves_the_context_attached(monkeypatch):
    events = []
    def count(out):
        out._obj.value = 1
        return 0

    driver = SimpleNamespace(
        cuCtxPopCurrent_v2=lambda *_: events.append("pop"),
        cuDevicePrimaryCtxRelease_v2=lambda *_: events.append("release"),
        cuCtxPushCurrent_v2=lambda *_: events.append("push"),
        cuDevicePrimaryCtxRetain=lambda *_: events.append("retain"),
        cuInit=lambda *_: 0, cuDeviceGetCount=count, cuDeviceGet=lambda *_: 0,
    )
    monkeypatch.setattr(nvidia, "_driver", lambda *_: driver)
    assert nvidia._nvdec() == []
    assert events == ["retain", "push", "pop", "release"]


def test_hardware_monitor_is_nonmodal_and_shuts_down(monkeypatch):
    from PySide6.QtWidgets import QApplication, QWidget
    from compressor import hardware_monitor as ui
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    monkeypatch.setattr(nvidia, "_driver", lambda *_: Driver())
    monkeypatch.setattr(ui, "sdk_details", lambda: "NVDEC")
    monkeypatch.setattr(ui, "isolated_report", lambda: "NVENC · HEVC 10 位")
    try:
        ui.open_monitor(parent)
        window = parent.findChild(ui.HardwareMonitor)
        assert window.isVisible() and not window.isModal()
        window.job.result(timeout=3)
        window._tick()
        assert window.table.item(0, 2).text() == "88.0%"
        assert window.table.item(0, 3).text() == "—"
        assert "NVML" in window.status.text()
        assert window.encoder_info.isHidden()
        window.probe.click()
        assert not window.probe.isEnabled()
        window.probe_job.result(timeout=3)
        window._tick()
        assert window.probe.isEnabled() and "HEVC 10 位" in window.encoder_info.toPlainText()
        window.close()
        assert window.pool is None and not window.timer.isActive()
        ui.open_monitor(parent)
        assert parent.findChild(ui.HardwareMonitor) is window
        window.job.result(timeout=3)
        window.close()
    finally:
        parent.deleteLater()
        app.processEvents()
