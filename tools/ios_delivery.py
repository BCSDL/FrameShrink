"""Retrieve a verified, unsigned FrameShrink device IPA. No Apple credentials are used."""
from __future__ import annotations

from copy import copy
import hashlib
import json
from pathlib import Path
import plistlib
import re
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from tools import artifact_cleanup as cleanup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mobile-local/ios"))
from verify_ipa import MAX_BYTES, verify_ipa


API = "https://api.github.com/repos/BCSDL/FrameShrink/releases?per_page=30"
DOWNLOAD = "https://github.com/BCSDL/FrameShrink/releases/download"
FAMILY = "ios-unsigned"


def _version(value):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("无效的帧度版本")
    return tuple(map(int, value.split(".")))


def _name(version):
    return f"FrameShrink-{version}-iOS-unsigned.ipa"


def _fetch(url, limit):
    request = Request(url, headers={"User-Agent": "FrameShrink-iOS-Delivery", "Cache-Control": "no-cache"})
    with urlopen(request, timeout=30) as response:
        if not response.geturl().startswith("https://"):
            raise ValueError("下载连接不安全")
        data = response.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("下载内容为空或超出大小限制")
    return data


def _select(releases, *, previews=False):
    # FrameShrink publishes numbered previews. /releases/latest excludes these.
    candidates = []
    for release in releases:
        tag = release["tag_name"]
        if release["draft"] or (not previews and release.get("prerelease") is not False):
            continue
        if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
            continue
        version = tag[1:]
        name = _name(version)
        assets = {item["name"]: item for item in release["assets"] if item["state"] == "uploaded"}
        if name in assets and name + ".sha256" in assets:
            candidates.append((version, assets))
    if not candidates:
        raise FileNotFoundError("GitHub 暂无带完整校验文件的 iOS 版本")
    return max(candidates, key=lambda pair: _version(pair[0]))


def _download(version, asset, limit):
    url = f"{DOWNLOAD}/v{version}/{asset['name']}"
    if asset["browser_download_url"] != url or not 0 < asset["size"] <= limit:
        raise ValueError("发布文件地址或大小异常")
    data = _fetch(url, asset["size"])
    if len(data) != asset["size"] or "sha256:" + hashlib.sha256(data).hexdigest() != asset["digest"]:
        raise ValueError("文件与 GitHub 的 SHA-256 不匹配")
    return data


def _inspect(ipa, version):
    info = verify_ipa(ipa, version)
    digest = info["sha256"]
    check = ipa.with_suffix(".ipa.sha256")
    if check.stat().st_size > 512 or check.read_text(encoding="ascii").splitlines() != [f"{digest}  {ipa.name}"]:
        raise ValueError("IPA 校验文件中的指纹或文件名不符")
    return digest


def prepare_background_export(ipa: Path, folder: Path, signed_bundle: str) -> Path:
    """Prepare a disposable local copy when the signer changes the bundle ID.

    The public package, receipt and executable stay untouched. Sidelight still
    signs the original bundle, but the scheduler sees its post-signing name.
    """
    if not re.fullmatch(r"org\.frameshrink\.mobile\.[A-Za-z0-9]{10}", signed_bundle):
        raise ValueError("请输入已安装帧度的完整应用标识，不要输入 Apple 账户或密码。")
    version = verify_ipa(ipa)["version"]
    _inspect(ipa, version)
    result = folder / f"FrameShrink-{version}-trial.ipa"
    key = "Payload/FrameShrink.app/Info.plist"
    with ZipFile(ipa) as original:
        info = plistlib.loads(original.read(key))
        if ("processing" not in info.get("UIBackgroundModes", []) or
                info.get("BGTaskSchedulerPermittedIdentifiers") != ["org.frameshrink.mobile.export"]):
            raise ValueError("此安装包未启用帧度后台导出。")
        info["BGTaskSchedulerPermittedIdentifiers"] = [signed_bundle + ".export", signed_bundle + ".*"]
        with ZipFile(result, "x") as output:
            for entry in original.infolist():
                payload = (plistlib.dumps(info, fmt=plistlib.FMT_BINARY)
                           if entry.filename == key else original.read(entry))
                output.writestr(copy(entry), payload)
        with ZipFile(result) as check:
            if (check.namelist() != original.namelist() or plistlib.loads(check.read(key)) != info or
                    any(check.read(f) != original.read(f) for f in original.namelist() if f != key)):
                raise ValueError("本机临时安装包校验失败")
    verify_ipa(result, version)
    return result


def _local():
    with cleanup.publish_lock():
        history = cleanup._read(cleanup._receipt(FAMILY))
        for version in sorted(history, key=_version, reverse=True):
            path = cleanup.ROOT / "dist" / version / "iOS" / _name(version)
            entries = history[version]
            prefix = f"{version}/iOS/{path.name}"
            if set(entries) != {prefix, prefix + ".sha256"} or not cleanup._intact(version, entries):
                continue
            try:
                return version, path, _inspect(path, version)
            except (ValueError, OSError):
                continue
    return None


def get_package(*, local_only: bool = False, previews: bool = False) -> Path:
    local = _local()
    if local_only:
        if not local:
            raise FileNotFoundError("没有校验通过的本地帧度 IPA。请先联网运行一次。")
        return local[1]
    try:
        version, assets = _select(json.loads(_fetch(API, 4 * 1024 * 1024)), previews=previews)
    except (URLError, TimeoutError, FileNotFoundError) as exc:
        if not local:
            raise
        if not previews:
            raise FileNotFoundError("无法核实正式版。确认本地版本后可指定 --local-only 离线使用。") from exc
        print(f"暂时无法获取发布信息，使用已验证的本地 {local[0]}。", file=sys.stderr)
        return local[1]
    name = _name(version)
    if local:
        if _version(local[0]) > _version(version):
            if not previews:
                raise ValueError(f"本地 {local[0]} 高于在线正式版 {version}，为防误用预发布版，已停止。"
                                 "请核对版本后选择 --local-only 或 --previews。")
            return local[1]
        if local[0] == version:
            if assets[name]["digest"] != "sha256:" + local[2]:
                raise ValueError("同一版本的远程 IPA 与本机记录不一致，已保留本机文件，请核实来源。")
            return local[1]
    with cleanup.scratch("ios-download") as work:
        ipa = work / name
        checksum = work / (name + ".sha256")
        checksum.write_bytes(_download(version, assets[checksum.name], 512))
        ipa.write_bytes(_download(version, assets[name], MAX_BYTES))
        _inspect(ipa, version)
        result, _ = cleanup.publish_files([ipa, checksum], cleanup.ROOT / "dist" / version / "iOS",
                                          family=FAMILY, version=version)
        return result
