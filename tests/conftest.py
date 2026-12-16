from contextlib import ExitStack
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.artifact_cleanup import scratch


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # Pytest empties --basetemp before use. Give it a private child, even if
    # multiple runs were given the same parent containing other test evidence.
    stack = ExitStack()
    config.add_cleanup(stack.close)
    base = Path(config.option.basetemp) if config.option.basetemp else None
    run = stack.enter_context(scratch("pytest", base=base))
    config.option.basetemp = str(run / "tmp")


@pytest.fixture(scope="session")
def available_devices():
    from compressor.engine import capabilities
    return [d for d in capabilities()["devices"] if d["usable"]]


@pytest.fixture
def require_encoder(available_devices):
    def require(name):
        for device in available_devices:
            if name in device["encoders"]:
                return device
        pytest.skip(f"No usable {name} encoder on this host")
    return require


@pytest.fixture
def parallel_devices(available_devices):
    def select(codec, *, gpu_only=False):
        from compressor.engine import SOFTWARE
        gpus = [d for d in available_devices if d["kind"] != "cpu"
                and f"{codec}_{d['kind']}" in d["encoders"]]
        cpus = [d for d in available_devices if d["kind"] == "cpu" and SOFTWARE[codec] in d["encoders"]]
        pair = (gpus if gpu_only else gpus + cpus)[:2]
        if len(pair) != 2:
            what = "GPUs" if gpu_only else "execution devices"
            pytest.skip(f"Two usable {codec} {what} required")
        return [f"{d['kind']}:{d['index']}" for d in pair]
    return select


@pytest.fixture(autouse=True)
def isolate_ui_preferences(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    monkeypatch.setattr("compressor.ui.QSettings", lambda: QSettings(str(tmp_path / "preferences.ini"), QSettings.Format.IniFormat))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    if sys.platform == "darwin":
        monkeypatch.setenv("HOME", str(tmp_path))
