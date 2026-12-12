from pathlib import Path

from compressor.journal import JobJournal, log_directory


def test_logs_have_a_fixed_writable_location_independent_of_output(tmp_path):
    journals = [JobJournal(tmp_path / folder / "same-name.mkv") for folder in ("first", "second")]
    for journal in journals:
        journal.write("成功", "测试中文日志")
        journal.close()
        assert journal.path.parent == log_directory()
        assert "测试中文日志" in journal.path.read_text(encoding="utf-8")
    assert journals[0].path != journals[1].path
    assert not (tmp_path / "first").exists()
    assert not (tmp_path / "second").exists()


def test_missing_localappdata_uses_user_home(tmp_path, monkeypatch):
    monkeypatch.setattr("compressor.journal.sys.platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert log_directory() == tmp_path / "AppData" / "Local" / "FrameShrink" / "logs"


def test_macos_and_linux_state_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("compressor.journal.sys.platform", "darwin")
    assert log_directory() == tmp_path / "Library" / "Logs" / "FrameShrink"
    monkeypatch.setattr("compressor.journal.sys.platform", "linux")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert log_directory() == tmp_path / "state" / "FrameShrink" / "logs"
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    assert log_directory() == tmp_path / ".local" / "state" / "FrameShrink" / "logs"
