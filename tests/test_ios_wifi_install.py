"""Sidelight command and device checks with synthetic identities and no network."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest

from test_ios_ipa import binary, package
from tools import ios_wifi_install as wifi


TEAM = "TEST012345"
BUNDLE = "org.frameshrink.mobile." + TEAM
BEFORE = wifi.Target("mock-device", BUNDLE, "0.2.9", "209")
AFTER = wifi.Target(BEFORE.udid, BUNDLE, "0.2.10", "210")


@pytest.fixture(autouse=True)
def isolate_ui_preferences(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cli = tmp_path / "Programs/Sidelight-CLI/sidelight-cli.exe"
    cli.parent.mkdir(parents=True)
    cli.write_bytes(b"mock")
    monkeypatch.setattr(wifi, "CLI_SHA256", hashlib.sha256(cli.read_bytes()).hexdigest())
    monkeypatch.setattr(wifi.subprocess, "run", Mock(side_effect=AssertionError("unexpected subprocess")))


def sign_fixture(path, *, props=None, override=None, profile_present=True):
    profile = {"Entitlements": {"application-identifier": TEAM + "." + BUNDLE},
               "ProvisionedDevices": [BEFORE.udid], "ExpirationDate": datetime(2099, 1, 1)}
    profile.update(override or {})
    info = {"CFBundleVersion": AFTER.build, "CFBundleShortVersionString": AFTER.version,
            "CFBundleIdentifier": BUNDLE, "CFBundleExecutable": "FrameShrink", "UIBackgroundModes": ["processing"],
            "BGTaskSchedulerPermittedIdentifiers": [BUNDLE + ".export", BUNDLE + ".*"]}
    info.update(props or {})
    with ZipFile(path, "w") as z:
        z.writestr(wifi.APP + "Info.plist", plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        z.writestr(wifi.APP + "FrameShrink", b"executable")
        if profile_present:
            z.writestr(wifi.APP + "embedded.mobileprovision", b"cms" + plistlib.dumps(profile) + b"end")


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    ipa = package(tmp_path, CFBundleShortVersionString=AFTER.version, CFBundleVersion=AFTER.build,
                  UIBackgroundModes=["processing"], BGTaskSchedulerPermittedIdentifiers=["org.frameshrink.mobile.export"])
    ipa = ipa.rename(tmp_path / wifi.ios_delivery._name(AFTER.version))
    ipa.with_suffix(".ipa.sha256").write_text(f"{hashlib.sha256(ipa.read_bytes()).hexdigest()}  {ipa.name}\n")
    get = Mock(return_value=ipa)
    read = AsyncMock(side_effect=[BEFORE, BEFORE, AFTER])
    monkeypatch.setattr(wifi.ios_delivery, "get_package", get)
    monkeypatch.setattr(wifi, "_read", read)
    return get, read


def test_signed_upgrade_targets_one_device_and_reclaims_both_copies(inputs, monkeypatch, capsys):
    get, read = inputs
    calls = []

    def run(cmd, cwd, env, stdin, stderr, stdout, timeout):
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == str(cwd)
        assert stdin == stdout == stderr == subprocess.DEVNULL
        calls.append((cmd, cwd))
        if cmd[1] == "sign":
            assert cmd[2] == "-p" and cmd[4:6] == ["--apple-id", "-o"]
            with ZipFile(cmd[3]) as z:
                info = plistlib.loads(z.read(wifi.APP + "Info.plist"))
                assert info["BGTaskSchedulerPermittedIdentifiers"][0] == BUNDLE + ".export"
            sign_fixture(cmd[6])
        else:
            assert cmd[1:] == ["device", "--udid", BEFORE.udid, "--install", str(cwd / "signed.ipa")]
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(wifi.subprocess, "run", run)
    assert wifi.main(["--host", "192.168.1.4", "--local-only", "--confirm-legacy-idle"]) == 0
    get.assert_called_once_with(local_only=True, previews=False)
    assert [arg.args for arg in read.await_args_list] == [("192.168.1.4",), ("192.168.1.4", BEFORE.udid),
                                                         ("192.168.1.4", BEFORE.udid)]
    assert len(calls) == 2 and all(not folder.exists() for _, folder in calls)
    output = capsys.readouterr()
    assert "0.2.10" in output.out and not output.err and TEAM not in output.out and BEFORE.udid not in output.out


def test_check_only_and_untrusted_cli(inputs):
    _, read = inputs
    assert wifi.main(["--check"]) == 0
    wifi._cli().write_bytes(b"unexpected")
    assert wifi.main([]) == 1
    assert read.await_count == 1
    wifi.subprocess.run.assert_not_called()


@pytest.mark.parametrize("change", [
    {"props": {"CFBundleIdentifier": "different"}},
    {"props": {"CFBundleVersion": "211"}},
    {"props": {"BGTaskSchedulerPermittedIdentifiers": []}},
    {"override": {"ProvisionedDevices": ["other"]}},
    {"override": {"Entitlements": {"application-identifier": "wrong"}}},
    {"override": {"ExpirationDate": datetime(2000, 1, 1)}},
    {"profile_present": False},
])
def test_reject_mismatched_signing(inputs, monkeypatch, change):
    def run(cmd, **kwargs):
        sign_fixture(cmd[-1], **change)
        return SimpleNamespace(returncode=0)
    command = Mock(side_effect=run)
    monkeypatch.setattr(wifi.subprocess, "run", command)
    assert wifi.main(["--confirm-legacy-idle"]) == 1
    assert command.call_count == 1
    assert not Path(command.call_args[0][0][-1]).exists()


def test_no_downgrade_or_accidental_reinstall():
    info = {"version": "0.2.10", "build": "210"}
    assert wifi._upgrade(BEFORE, info, False) == AFTER
    assert wifi._upgrade(AFTER, info, True) == AFTER
    with pytest.raises(wifi.Stop):
        wifi._upgrade(AFTER, info, False)
    for old in (dict(info, version="0.2.9"), dict(info, build="209")):
        with pytest.raises(wifi.Stop):
            wifi._upgrade(AFTER, old, True)


def test_no_credentials_or_device_in_error(inputs, monkeypatch, capsys):
    hidden = BEFORE.udid + TEAM + "fake@example.org"
    run = Mock(side_effect=RuntimeError(hidden))
    monkeypatch.setattr(wifi.subprocess, "run", run)
    assert wifi.main(["--confirm-legacy-idle"]) == 1
    output = capsys.readouterr()
    assert all(v not in output.out + output.err for v in (BEFORE.udid, TEAM, "fake@example.org"))
    assert not run.call_args.kwargs["cwd"].exists()


def test_device_tempfiles_are_reclaimed_even_if_discovery_fails(monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    original = tempfile.tempdir
    temp = os.environ.get("TEMP")
    with pytest.raises(ConnectionError):
        with wifi._workspace() as path:
            assert str(path) == tempfile.gettempdir() == os.environ["TEMP"] == os.environ["TMPDIR"]
            with tempfile.NamedTemporaryFile(delete=False) as transient:
                assert Path(transient.name).parent == path
            raise ConnectionError()
    assert not path.exists() and tempfile.tempdir == original
    assert os.environ.get("TEMP") == temp and "TMPDIR" not in os.environ


def test_wifi_identity_and_multiple_device_guard(monkeypatch):
    @asynccontextmanager
    async def device(udid):
        yield SimpleNamespace(paired=True, udid=udid)

    async def browse(**kwargs):
        for name in [BEFORE.udid, "other"]:
            yield "address", device(name)

    apps = {BUNDLE: {"CFBundleExecutable": "FrameShrink", "CFBundleShortVersionString": BEFORE.version,
                     "CFBundleVersion": BEFORE.build}}

    @asynccontextmanager
    async def proxy(ld):
        yield SimpleNamespace(get_apps=AsyncMock(return_value=apps))

    connect = AsyncMock(side_effect=lambda **_: device(BEFORE.udid))
    monkeypatch.setitem(sys.modules, "pymobiledevice3.lockdown",
                        SimpleNamespace(create_using_mobdev2=connect, get_mobdev2_lockdowns=browse))
    monkeypatch.setitem(sys.modules, "pymobiledevice3.services.installation_proxy",
                        SimpleNamespace(InstallationProxyService=proxy))
    with pytest.raises(wifi.Stop, match="多台"):
        asyncio.run(wifi._read(None))
    connect.assert_not_called()
    assert asyncio.run(wifi._read("192.168.1.2")) == BEFORE
    with pytest.raises(wifi.Stop, match="身份"):
        asyncio.run(wifi._read("192.168.1.2", "other"))
    apps[BUNDLE + "x"] = apps[BUNDLE]
    with pytest.raises(wifi.Stop, match="一份"):
        asyncio.run(wifi._read("192.168.1.2"))


def test_legacy_requires_explicit_idle_confirmation(inputs, capsys):
    get, _ = inputs
    assert wifi.main(["--previews"]) == 1
    get.assert_called_once_with(local_only=False, previews=True)
    assert "--confirm-legacy-idle" in capsys.readouterr().err
    wifi.subprocess.run.assert_not_called()


CURRENT = wifi.Target(BEFORE.udid, BUNDLE, "0.2.16", "216")
NEXT = wifi.Target(BEFORE.udid, BUNDLE, "0.2.17", "217")
PERMIT = dict(version=CURRENT.version, build=CURRENT.build, issued=1000,
              token="F32F3098-072B-4793-B612-3BDD4B436FBA")


def test_pause_marker_validates_installed_version_and_leaves_installation_margin():
    data = json.dumps(PERMIT).encode()
    assert wifi._validate_permit(data, CURRENT, now=1600) == PERMIT["token"]
    for change in ({"version": "0.2.15"}, {"build": "215"}, {"token": "bad"}, {"issued": 999},
                   {"issued": 1601}, {"issued": True}, {"issued": "1500"}):
        with pytest.raises(ValueError):
            wifi._validate_permit(json.dumps(dict(PERMIT, **change)).encode(), CURRENT, now=1600)
    with pytest.raises(ValueError):
        wifi._validate_permit(data + b" " * 512, CURRENT, now=1600)


@pytest.mark.parametrize("permits,runs", [
    ([FileNotFoundError()], []),
    (["first", ConnectionError()], ["sign"]),
    (["first", "replaced"], ["sign"]),
    (["first", "first"], ["sign", "device"]),
])
def test_pause_rechecked_before_install_and_legacy_flag_no_longer_works(tmp_path, monkeypatch, permits, runs):
    ipa = package(tmp_path, exe=binary() + b"x265-params libx265 libx264",
                  CFBundleShortVersionString=NEXT.version, CFBundleVersion=NEXT.build,
                  UIBackgroundModes=["processing"], BGTaskSchedulerPermittedIdentifiers=["org.frameshrink.mobile.export"])
    with ZipFile(ipa, "a") as z:
        for item in ("FFmpeg-GPLv2.txt", "x265-COPYING.txt", "ENGINE-NOTICE.txt", "x264-COPYING.txt"):
            z.writestr(wifi.APP + item, b"notice")
    ipa = ipa.rename(tmp_path / wifi.ios_delivery._name(NEXT.version))
    ipa.with_suffix(".ipa.sha256").write_text(f"{hashlib.sha256(ipa.read_bytes()).hexdigest()}  {ipa.name}\n")
    monkeypatch.setattr(wifi.ios_delivery, "get_package", Mock(return_value=ipa))
    monkeypatch.setattr(wifi, "_read", AsyncMock(side_effect=[CURRENT, CURRENT, NEXT]))
    monkeypatch.setattr(wifi, "_permit", AsyncMock(side_effect=permits))
    actions = []

    def action(folder, name, *args):
        actions.append(name)
        if name == "sign":
            sign_fixture(args[-1], props={"CFBundleVersion": NEXT.build, "CFBundleShortVersionString": NEXT.version})

    monkeypatch.setattr(wifi, "_run", action)
    assert wifi.main(["--confirm-legacy-idle"]) == (0 if "device" in runs else 1)
    assert actions == runs


@pytest.mark.parametrize("slow", [wifi.ReadTimeout(), BEFORE])
def test_install_confirmation_retries_only_the_read(inputs, monkeypatch, slow):
    _, read = inputs
    read.side_effect = [BEFORE, BEFORE, slow, AFTER]
    monkeypatch.setattr(wifi.asyncio, "sleep", AsyncMock())
    commands = []

    def run(folder, action, *args):
        commands.append(action)
        if action == "sign":
            sign_fixture(args[-1])

    monkeypatch.setattr(wifi, "_run", run)
    assert wifi.main(["--confirm-legacy-idle"]) == 0
    assert commands == ["sign", "device"]
    assert read.await_count == 4 and all(args.args[-1] == BEFORE.udid for args in read.await_args_list[1:])


def test_install_confirmation_stops_on_identity_mismatch(inputs):
    _, read = inputs
    read.side_effect = [wifi.Target("other", BUNDLE, AFTER.version, AFTER.build)]
    with pytest.raises(wifi.Stop, match="标识或版本不符"):
        asyncio.run(wifi._verify_installed(None, BEFORE, AFTER))
    assert read.await_count == 1
