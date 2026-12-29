"""The installer helper only hands off a verified package. No Apple device is needed."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tools import sidelight_windows as helper
from tools.artifact_cleanup import ROOT, scratch


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    folder = tmp_path / "中文 与 & 符号"
    folder.mkdir()
    app, ipa = folder / "Sidelight.exe", folder / "帧度 1.2.3.ipa"
    app.touch()
    ipa.write_bytes(b"fixture")
    get = Mock(return_value=ipa)
    monkeypatch.setitem(sys.modules, "tools.ios_delivery", SimpleNamespace(get_package=get))
    monkeypatch.setattr(helper, "installation_folders", lambda: [tmp_path, folder])
    popen = Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)
    return app, ipa, get, popen


def test_check_does_not_start_programs(prepared, capsys):
    app, ipa, get, popen = prepared
    assert helper.main(["--local-only", "--check"]) == 0
    get.assert_called_once_with(local_only=True, previews=False)
    popen.assert_not_called()
    output = capsys.readouterr().out
    assert str(ipa) in output and str(app) in output and "未签名" in output


def test_default_wakes_gui_and_selects_ipa_only(prepared, monkeypatch, capsys):
    app, ipa, get, popen = prepared
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", str(app.parent))
    assert helper.main([]) == 0
    get.assert_called_once_with(local_only=False, previews=False)
    explorer = app.parent / "explorer.exe"
    assert popen.call_args_list == [
        call([str(app)], cwd=app.parent),
        call(f'"{explorer}" /select,"{ipa}"', executable=str(explorer), cwd=app.parent),
    ]
    output = capsys.readouterr().out
    assert "保持 Auto Refresh（自动续签）关闭" in output and "拖入" in output


def test_invalid_package_and_missing_app_stop_handoff(prepared, monkeypatch, capsys):
    app, ipa, get, popen = prepared
    get.side_effect = ValueError("hash mismatch")
    assert helper.main([]) == 1
    assert "hash mismatch" in capsys.readouterr().err
    get.side_effect = None
    ipa.write_bytes(b"")
    assert helper.main([]) == 1
    ipa.write_bytes(b"fixture")
    monkeypatch.setattr(helper, "installation_folders", lambda: [])
    assert helper.main([]) == 1
    assert "未找到 Sidelight" in capsys.readouterr().err
    assert helper.main(["--check", "--sidelight", str(ipa)]) == 1
    assert helper.main(["--check", "--sidelight", str(app)]) == 0
    popen.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher")
@pytest.mark.parametrize("shell", ["cmd", "powershell"])
def test_batch_check_in_unicode_directory(shell):
    script = ROOT / "用Sidelight安装帧度.bat"
    data = script.read_bytes()
    assert data.isascii() and b"\n" not in data.replace(b"\r\n", b"")
    with scratch("sidelight-launcher") as work:
        folder = work / "中文 项目 & 测试!"
        tools = folder / "tools"
        tools.mkdir(parents=True)
        shutil.copy2(script, folder)
        shutil.copy2(helper.__file__, tools)
        (tools / "__init__.py").touch()
        (tools / "ios_delivery.py").write_text(
            "from pathlib import Path\n"
            "def get_package(*, local_only, previews):\n"
            "    assert local_only and not previews\n"
            "    return Path(__file__).with_suffix('.ipa')\n",
            encoding="utf-8",
        )
        (tools / "ios_delivery.ipa").write_bytes(b"mock")
        (folder / "Sidelight.exe").touch()
        env = dict(os.environ, TEST_LAUNCHER=str(folder / script.name), TEST_GUI=str(folder / "Sidelight.exe"))
        if shell == "cmd":
            args = ["cmd.exe", "/d", "/v:off", "/c", "call", env["TEST_LAUNCHER"],
                    "--check", "--local-only", "--sidelight", env["TEST_GUI"]]
        else:
            args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n"
                    "& $env:TEST_LAUNCHER --check --local-only --sidelight $env:TEST_GUI\n"
                    "exit $LASTEXITCODE"]
        for expected_code in (0, 1):
            result = subprocess.run(args, cwd=work, env=env, timeout=40, capture_output=True,
                                    stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            assert result.returncode == expected_code, (result.stdout, result.stderr)
            if expected_code == 0:
                assert "检查通过" in result.stdout.decode("utf-8-sig"), result.stdout
                (tools / "ios_delivery.ipa").write_bytes(b"")
