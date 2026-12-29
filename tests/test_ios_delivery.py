"""Exercise the Windows download path against generated device packages."""
from hashlib import sha256
import json
import plistlib
from urllib.error import URLError
from zipfile import ZipFile

import pytest

from test_ios_ipa import package
from tools import artifact_cleanup as cleanup
from tools import ios_delivery as delivery


def test_personal_signer_changes_only_local_background_identifiers(tmp_path):
    ipa = package(tmp_path, UIBackgroundModes=["processing"],
                  BGTaskSchedulerPermittedIdentifiers=["org.frameshrink.mobile.export"])
    ipa = ipa.rename(tmp_path / delivery._name("0.2.7"))
    before = ipa.read_bytes()
    ipa.with_suffix(".ipa.sha256").write_text(f"{sha256(before).hexdigest()}  {ipa.name}\n", encoding="ascii")
    bundle = "org.frameshrink.mobile.TEST012345"
    local = delivery.prepare_background_export(ipa, tmp_path, bundle)
    with ZipFile(local) as fresh, ZipFile(ipa) as original:
        key = "Payload/FrameShrink.app/Info.plist"
        info = plistlib.loads(fresh.read(key))
        assert info["BGTaskSchedulerPermittedIdentifiers"] == [bundle + ".export", bundle + ".*"]
        assert info["CFBundleIdentifier"] == "org.frameshrink.mobile"
        assert all(fresh.read(f) == original.read(f) for f in fresh.namelist() if f != key)
    assert ipa.read_bytes() == before
    with pytest.raises(FileExistsError):
        delivery.prepare_background_export(ipa, tmp_path, bundle)
    with pytest.raises(ValueError, match="应用标识"):
        delivery.prepare_background_export(ipa, tmp_path, "someone.else")
    ipa.with_suffix(".ipa.sha256").write_text("wrong hash")
    with pytest.raises(ValueError, match="指纹"):
        delivery.prepare_background_export(ipa, tmp_path, bundle)


@pytest.fixture(autouse=True)
def isolate_ui_preferences(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "ROOT", tmp_path.resolve())


@pytest.fixture
def publish(tmp_path, monkeypatch):
    def upload(version="0.2.7", *, inside=None, checksum=None):
        ipa = package(tmp_path, CFBundleShortVersionString=inside or version).read_bytes()
        name = delivery._name(version)
        if checksum is None:
            checksum = f"{sha256(ipa).hexdigest()}  {name}\n".encode()
        files = {name: ipa, name + ".sha256": checksum}
        assets = [{"name": key, "size": len(value), "state": "uploaded",
                   "browser_download_url": f"{delivery.DOWNLOAD}/v{version}/{key}",
                   "digest": "sha256:" + sha256(value).hexdigest()} for key, value in files.items()]
        release = dict(draft=False, prerelease=False, tag_name="v" + version, assets=assets)

        def fetch(url, limit):
            result = json.dumps([release]).encode() if url == delivery.API else files[url.split("/")[-1]]
            assert len(result) <= limit
            return result

        monkeypatch.setattr(delivery, "_fetch", fetch)
        return release
    return upload


def test_numeric_preview_ignores_partial_draft_and_invalid(publish):
    newest = dict(publish("0.2.10"), prerelease=True)
    releases = [publish("0.2.9"), newest, dict(publish("0.3.1"), draft=True),
                dict(publish("0.3.2"), tag_name="v3.0.0-rc"), publish("0.4.0")]
    releases[-1]["assets"][1]["state"] = "starting"
    assert delivery._select(releases, previews=True)[0] == "0.2.10"
    assert delivery._select(releases)[0] == "0.2.9"


def test_retention_no_downgrade_or_unnecessary_download(publish, monkeypatch):
    for version in ("0.2.7", "0.2.8", "0.2.9"):
        publish(version)
        newest = delivery.get_package()
    assert sorted(p.parent.parent.name for p in newest.parents[2].glob("*/iOS/*.ipa")) == ["0.2.8", "0.2.9"]
    monkeypatch.setattr(delivery, "_download", lambda *_: pytest.fail("redundant download"))
    assert delivery.get_package() == newest
    publish("0.2.7")
    with pytest.raises(ValueError, match="预发布"):
        delivery.get_package()
    assert delivery.get_package(previews=True) == newest
    assert delivery.get_package(local_only=True) == newest


def test_offline_fallback_requires_intact_receipt(publish, monkeypatch):
    publish()
    local = delivery.get_package()

    def offline(*_):
        raise URLError("offline")

    monkeypatch.setattr(delivery, "_fetch", offline)
    with pytest.raises(FileNotFoundError, match="local-only"):
        delivery.get_package()
    assert delivery.get_package(previews=True) == local
    local.write_bytes(b"changed")
    with pytest.raises(URLError):
        delivery.get_package()
    with pytest.raises(FileNotFoundError):
        delivery.get_package(local_only=True)
    publish()
    with pytest.raises(ValueError, match="modified package"):
        delivery.get_package()
    assert local.read_bytes() == b"changed"


@pytest.mark.parametrize("cause", ["wrong_version", "digest", "url", "sidecar", "size"])
def test_failed_validation_preserves_previous_package(publish, cause):
    publish()
    previous = delivery.get_package()
    record = cleanup._receipt(delivery.FAMILY).read_bytes()
    newer = publish("0.2.8", inside="0.2.9" if cause == "wrong_version" else None,
                    checksum=b"wrong" if cause == "sidecar" else None)
    asset = newer["assets"][0]
    if cause == "digest":
        asset["digest"] = "sha256:" + "0" * 64
    if cause == "url":
        asset["browser_download_url"] = "https://example.com/replaced.ipa"
    if cause == "size":
        asset["size"] += 1
    with pytest.raises(ValueError):
        delivery.get_package()
    assert cleanup._receipt(delivery.FAMILY).read_bytes() == record
    assert delivery.get_package(local_only=True) == previous
    assert not (cleanup.ROOT / "dist/0.2.8").exists()
    assert not list((cleanup.ROOT / "test-output/.runs").glob("*.lease"))


def test_same_version_remote_change_requires_review(publish):
    release = publish()
    local = delivery.get_package()
    release["assets"][0]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="同一版本"):
        delivery.get_package()
    assert delivery.get_package(local_only=True) == local
