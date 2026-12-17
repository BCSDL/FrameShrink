"""Offline tests for private FFmpeg provisioning and reuse."""
import hashlib
import io
from pathlib import Path
import sys
import tarfile
import zipfile

import pytest

from compressor import ffmpeg_setup as setup


@pytest.fixture(autouse=True)
def no_network(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(setup.urllib.request, "urlopen", lambda *_a, **_k: pytest.fail("unexpected download"))


@pytest.mark.parametrize("version,probe,codec,ok", [
    ("7.1", "7.1", "61.19.100", True),
    ("N-123", "N-123", "60. 31.102", True),
    ("6.0", "6.0", "60.  3.100", False),
    ("7.1", "8.1", "61.19.100", False),
])
def test_existing_tool_pair(monkeypatch, version, probe, codec, ok):
    def version_info(args, **kwargs):
        tool = Path(args[0]).stem
        return f"{tool} version {version if tool == 'ffmpeg' else probe}\nlibavcodec   {codec}\n"

    monkeypatch.setattr(setup.shutil, "which", lambda exe: exe)
    monkeypatch.setattr(setup.subprocess, "check_output", version_info)
    assert setup._usable() is ok
    if ok:
        assert setup.install() is None


@pytest.mark.parametrize("suffix", [".zip", ".tar.xz"])
def test_offline_install_detect_corruption_and_repair(tmp_path, monkeypatch, suffix):
    src = tmp_path / ("bundle" + suffix)
    names = setup._names()
    data = {name: name.encode() for name in names}
    pair = hashlib.sha256(b"".join(hashlib.sha256(data[n]).digest() for n in names)).hexdigest()
    data["../foreign"] = b"not an executable"
    if suffix == ".zip":
        with zipfile.ZipFile(src, "w") as archive:
            for name, content in data.items():
                archive.writestr("bundle/bin/" + name, content)
    else:
        with tarfile.open(src, "w:xz") as archive:
            for name, content in data.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    monkeypatch.setattr(setup, "_package", lambda: ("https://example.org/" + src.name, digest, pair))
    monkeypatch.setattr(setup, "_usable", lambda root=None: root is not None)
    folder = setup.install(offline=src)
    assert folder == setup.private_bin() == setup.install()
    assert {p.name for p in folder.iterdir()} == set(names)
    tool = folder / names[0]
    tool.write_bytes(b"damaged")
    assert setup.private_bin() is None
    bad = tmp_path / "bad"
    bad.write_bytes(b"bad")
    with pytest.raises(ValueError, match="SHA-256"):
        setup.install(offline=bad)
    assert tool.read_bytes() == b"damaged"
    assert setup.install(offline=src) == folder
    assert tool.read_bytes() == data[names[0]]
    tool.unlink()
    assert setup.private_bin() is None
    extra = folder / "other"
    extra.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="其他文件"):
        setup.install(offline=src)
    assert extra.read_bytes() == b"preserve"
    assert list(folder.parent.iterdir()) == [folder]
