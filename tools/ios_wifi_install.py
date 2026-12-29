"""Upgrade one existing FrameShrink over paired Wi-Fi using Sidelight CLI 1.0.2.

Windows, Python 3.12 and pymobiledevice3 11.77.5. Requires an existing
Sidelight session. Does not pair, log in, revoke certificates or set up refresh.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time
from uuid import UUID
from zipfile import ZipFile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import artifact_cleanup, ios_delivery


CLI_SHA256 = "a692e4b0723cf9a546bc8002b5466b1e1c62950574e3d1d6b39c204a9a562fff"
APP = "Payload/FrameShrink.app/"


class Stop(Exception):
    """Only fixed, non-sensitive messages from this module may reach the console."""


@dataclass(frozen=True, repr=False)
class Target:
    udid: str
    bundle: str
    version: str
    build: str


@contextmanager
def _workspace():
    # Lockdown may use temporary TLS files. Include Python's cached tempdir
    # as well as Sidelight's inherited environment in the cleanup scope.
    with artifact_cleanup.scratch("ios-wifi-install") as folder:
        previous = {key: os.environ.get(key) for key in ("TEMP", "TMP", "TMPDIR")}
        original = tempfile.tempdir
        try:
            tempfile.tempdir = str(folder)
            os.environ.update({key: str(folder) for key in previous})
            yield folder
        finally:
            tempfile.tempdir = original
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _cli():
    path = Path(os.environ["LOCALAPPDATA"]) / "Programs/Sidelight-CLI/sidelight-cli.exe"
    if not path.is_absolute() or not path.is_file():
        raise Stop("未找到 Sidelight CLI，请先安装 Windows 版 1.0.2。")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != CLI_SHA256:
            raise Stop("Sidelight CLI 的 SHA-256 与已验证版本不符。")
    return path


async def _discover(host, expected):
    from pymobiledevice3.lockdown import create_using_mobdev2, get_mobdev2_lockdowns
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    if not host and not expected:
        # create_using_mobdev2 alone chooses the first response on a busy LAN.
        ids = set()
        async with aclosing(get_mobdev2_lockdowns(only_paired=True, timeout=5)) as devices:
            async for _, candidate in devices:
                async with candidate as client:
                    if client.paired and client.udid:
                        ids.add(client.udid)
        if len(ids) > 1:
            raise Stop("发现多台已配对设备，请用 --host 指定目标 iPhone 或 iPad 的局域网 IP。")
        if not ids:
            raise ConnectionError()
        expected, = ids
    async with await create_using_mobdev2(hostname=host, udid=expected, timeout=5) as ld:
        if not ld.paired or not ld.udid or (expected and ld.udid != expected):
            raise Stop("设备配对或身份核验失败。")
        async with InstallationProxyService(ld) as proxy:
            apps = await proxy.get_apps(application_type="User")
        matches = [(key, app) for key, app in apps.items() if key.startswith("org.frameshrink.mobile")
                   and app.get("CFBundleExecutable") == "FrameShrink"]
        if len(matches) != 1 or not re.fullmatch(r"org\.frameshrink\.mobile\.[A-Za-z0-9]{10}", matches[0][0]):
            raise Stop("需要一份使用原账户签名、已安装在目标设备上的帧度。")
        bundle, info = matches[0]
        return Target(ld.udid, bundle, info["CFBundleShortVersionString"], info["CFBundleVersion"])


class ReadTimeout(Stop):
    """The device may be reconnecting after installation."""


async def _read(host, expected=None):
    for attempt in range(3):
        try:
            return await asyncio.wait_for(_discover(host, expected), timeout=24)
        except Stop:
            raise
        except ImportError:
            raise Stop("需要 Python 3.12 和 pymobiledevice3 11.77.5。") from None
        except Exception:
            if attempt == 2:
                raise ReadTimeout("无线回读失败，请确认设备已配对、已解锁并在同一网络，可用 --host 指定地址。") from None
            await asyncio.sleep(2)


async def _verify_installed(host, before, after):
    # iOS can temporarily withdraw its Wi-Fi service after installation.
    # Retry the read only. Never repeat signing or installation.
    for attempt in range(2):
        try:
            actual = await _read(host, before.udid)
        except ReadTimeout:
            actual = None
        if actual == after:
            return
        if actual is not None and actual != before:
            raise Stop("安装后读到的帧度标识或版本不符。")
        if attempt == 0:
            await asyncio.sleep(5)
    raise Stop("安装请求已完成，暂时无法确认新版本。请解锁后运行 --check 核对，不要重复签名。")


def _upgrade(old, info, allow_same):
    def numbers(version, build):
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or not re.fullmatch(r"[0-9]+", build):
            raise Stop("无法核对帧度版本及构建号。")
        return tuple(map(int, version.split("."))), int(build)

    current, n = numbers(old.version, old.build)
    version, build = numbers(info["version"], info["build"])
    if version < current or build < n:
        raise Stop("本机安装包较旧，已阻止降级。")
    if version == current and not allow_same:
        raise Stop("设备已安装同版本帧度。如需重新签名覆盖，请明确指定 --allow-same-version。")
    return Target(old.udid, old.bundle, info["version"], info["build"])


def _validate_permit(data, target, *, now=None):
    # Leave five minutes for the bounded Sidelight install and device discovery.
    if not 0 < len(data) <= 512:
        raise ValueError()
    record = json.loads(data)
    if (not isinstance(record, dict) or record.get("version") != target.version or record.get("build") != target.build
            or type(record.get("issued")) is not int
            or not 0 <= (int(time.time()) if now is None else now) - record["issued"] <= 600
            or not isinstance(record.get("token"), str)
            or str(UUID(record["token"])) != record["token"].lower()):
        raise ValueError()
    return record["token"]


async def _permit(host, target):
    from pymobiledevice3.lockdown import create_using_mobdev2
    from pymobiledevice3.services.house_arrest import HouseArrestService

    async with await create_using_mobdev2(hostname=host, udid=target.udid, timeout=5) as ld:
        if not ld.paired or ld.udid != target.udid:
            raise Stop("设备配对或身份核验失败。")
        async with await HouseArrestService.create(ld, target.bundle) as files:
            marker = "/Library/Application Support/FrameShrinkUpgrade.json"
            attrs = await files.stat(marker)
            if attrs["st_ifmt"] != "S_IFREG" or not 0 < attrs["st_size"] <= 512:
                raise ValueError()
            return _validate_permit(await files.get_file_contents(marker), target)


def _ready(host, target, confirm_legacy_idle):
    # Only versions without the in-app handshake allow manual confirmation.
    if int(target.build) < 216 and ios_delivery._version(target.version) < (0, 2, 16):
        if not confirm_legacy_idle:
            raise Stop("旧版本无法报告空闲状态。请先保存成品、结束任务并暂停自动队列，"
                       "确认后添加 --confirm-legacy-idle。")
        return None

    async def read():
        return await asyncio.wait_for(_permit(host, target), timeout=20)

    try:
        return asyncio.run(read())
    except Stop:
        raise
    except Exception:
        raise Stop("未获得有效的升级许可。请在手机「版本更新」中暂停新任务，保持解锁并在 10 分钟内安装。") from None


def _check_signed(path, target):
    # Apple checks the CMS signature during installation. Check the embedded
    # profile's target and validity here before handing the IPA to the device.
    with ZipFile(path) as z:
        names = z.namelist()
        if (len(names) != len(set(names)) or any(
                not (name == "Payload/" or name.startswith(APP)) or ".." in name.split("/") or "\\" in name
                for name in names) or sum(i.file_size for i in z.infolist()) > ios_delivery.MAX_BYTES
                or z.testzip() is not None or not z.getinfo(APP + "FrameShrink").file_size):
            raise Stop("签名后安装包结构校验失败。")
        info = plistlib.loads(z.read(APP + "Info.plist"))
        if (info.get("CFBundleIdentifier") != target.bundle or info.get("CFBundleExecutable") != "FrameShrink"
                or info.get("CFBundleVersion") != target.build
                or info.get("CFBundleShortVersionString") != target.version
                or "processing" not in info.get("UIBackgroundModes", [])
                or info.get("BGTaskSchedulerPermittedIdentifiers") != [target.bundle + ".export", target.bundle + ".*"]):
            raise Stop("签名后应用标识、版本或后台导出配置不符。")
        raw = z.read(APP + "embedded.mobileprovision")
        start = raw.find(b"<plist")
        end = raw.find(b"</plist>", start)
        if start < 0 or end < 0:
            raise Stop("无法读取嵌入的签名描述文件。")
        profile = plistlib.loads(raw[start:end + len(b"</plist>")])
        team = target.bundle.rsplit(".", 1)[1]
        if (target.udid not in profile.get("ProvisionedDevices", [])
                or profile.get("Entitlements", {}).get("application-identifier") != team + "." + target.bundle
                or profile["ExpirationDate"].replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc)):
            raise Stop("签名描述文件与设备或应用不匹配，或已过期。")


def _run(folder, *args):
    # Do not persist signing logs, Apple IDs, pairing details or device IDs.
    result = subprocess.run([str(_cli()), *map(str, args)], cwd=folder, timeout=240,
                            env=dict(os.environ, TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder)),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise Stop("签名失败，请检查 Sidelight 已登录的原账户和证书。" if args[0] == "sign"
                   else "安装未确认，请解锁设备并核对帧度版本。")


def main(argv=None):
    parser = argparse.ArgumentParser(description="帧度 · 通过已配对 Wi-Fi 覆盖安装 iOS 版")
    parser.add_argument("--host", help="指定设备的局域网 IP，多台设备时必填")
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument("--previews", action="store_true", help="同时检查预发布版，默认仅正式版")
    channel.add_argument("--local-only", action="store_true", help="只使用已验证的本地安装包")
    parser.add_argument("--confirm-legacy-idle", action="store_true",
                        help="从 0.2.15 及更早版本升级时确认已结束处理并暂停自动队列")
    parser.add_argument("--allow-same-version", action="store_true", help="允许同版本重新签名覆盖")
    parser.add_argument("--check", action="store_true", help="检查 CLI、设备和安装包，不签名或安装")
    args = parser.parse_args(argv)
    old_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    stage = "检查本机环境和安装包"
    try:
        if args.host and not ipaddress.ip_address(args.host).is_private:
            raise Stop("请指定设备的局域网 IP。")
        _cli()
        ipa = ios_delivery.get_package(local_only=args.local_only, previews=args.previews)
        info = ios_delivery.verify_ipa(ipa)
        with _workspace() as work:
            stage = "读取手机中已安装的帧度"
            before = asyncio.run(_read(args.host))
            after = _upgrade(before, info, args.allow_same_version or args.check)
            stage = "匹配后台导出标识"
            prepared = ios_delivery.prepare_background_export(ipa, work, before.bundle)
            print(f"已核对设备和安装包。帧度 {before.version} → {after.version}（构建号 {after.build}）", flush=True)
            if args.check:
                return 0
            stage = "核对手机任务状态"
            permit = _ready(args.host, before, args.confirm_legacy_idle)
            signed = work / "signed.ipa"
            stage = "个人签名"
            _run(work, "sign", "-p", prepared, "--apple-id", "-o", signed)
            stage = "核对已签名的临时安装包"
            _check_signed(signed, after)
            if asyncio.run(_read(args.host, before.udid)) != before:
                raise Stop("设备或应用状态已改变，已取消安装。")
            if _ready(args.host, before, args.confirm_legacy_idle) != permit:
                raise Stop("升级许可已改变，已取消安装。")
            stage = "安装和回读"
            _run(work, "device", "--udid", before.udid, "--install", signed)
            asyncio.run(_verify_installed(args.host, before, after))
        print(f"无线安装完成，已回读帧度 {after.version}（构建号 {after.build}）。")
        return 0
    except Stop as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print(f"{stage}失败。为保护隐私，未显示账户或设备日志。", file=sys.stderr)
    finally:
        logging.disable(old_logging)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
