"""Prepare a verified FrameShrink IPA for manual signing in Sidelight on Windows."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def installation_folders():
    # Look in installed locations only. Never pick up an EXE beside a download.
    for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if base := os.environ.get(name):
            yield Path(base) / "Sidelight"
            if name == "LOCALAPPDATA":
                yield Path(base) / "Programs" / "Sidelight"
    if sys.platform == "win32":
        import winreg

        key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Sidelight"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
                try:
                    with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as entry:
                        folder, kind = winreg.QueryValueEx(entry, "InstallLocation")
                    if kind == winreg.REG_SZ and Path(folder).is_absolute():
                        yield Path(folder)
                except OSError:
                    continue


def find_sidelight(explicit: Path | None) -> Path:
    if explicit is not None:
        app = explicit.resolve(strict=True)
        if app.name.lower() != "sidelight.exe" or not app.is_file():
            raise ValueError("请指定 Sidelight.exe 主程序。")
        return app
    for folder in installation_folders():
        app = folder / "Sidelight.exe"
        if app.is_absolute() and app.is_file():
            return app
    raise FileNotFoundError(
        "未找到 Sidelight。便携版请用 --sidelight 指定 Sidelight.exe 的完整路径。\n"
        "官方发布页 https://github.com/second-light/Sidelight/releases"
    )


def open_windows(app: Path, ipa: Path):
    if sys.platform != "win32":
        raise OSError("请在 Windows 上运行安装助手。")
    explorer = Path(os.environ["SystemRoot"]) / "explorer.exe"
    # Sidelight accepts drops in its window. Passing a package on its command
    # line does not import it. Starting a second copy wakes the tray instance.
    subprocess.Popen([str(app)], cwd=app.parent)
    subprocess.Popen(f'"{explorer}" /select,"{ipa}"', executable=str(explorer), cwd=explorer.parent)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="帧度 · iPhone / iPad 安装助手")
    parser.add_argument("--check", action="store_true", help="获取并校验 IPA，检查 Sidelight 路径，不启动界面")
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument("--previews", action="store_true", help="同时检查预发布版，默认仅正式版")
    channel.add_argument("--local-only", action="store_true", help="只使用已保存的本地包，不查询 GitHub")
    parser.add_argument("--sidelight", type=Path, metavar="EXE", help="指定 Sidelight.exe，例如便携版")
    parser.add_argument("--signed-bundle", help="已安装帧度的应用标识，供本地签名后匹配后台导出任务")
    args = parser.parse_args(argv)
    try:
        from tools.ios_delivery import get_package

        print("正在校验本地 IPA…" if args.local_only else "正在检查 GitHub 发布版本并校验 IPA…", flush=True)
        ipa = get_package(local_only=args.local_only, previews=args.previews).resolve(strict=True)
        if ipa.suffix.lower() != ".ipa" or not ipa.is_file() or not ipa.stat().st_size:
            raise ValueError("未找到可用的 IPA 文件。")
        print(f"已校验未签名的帧度安装包\n  {ipa}")
        app = find_sidelight(args.sidelight)
        print(f"已找到 Sidelight\n  {app}")
        if not args.check:
            print("覆盖升级前先保存成品、结束任务并暂停自动队列。0.2.16 起请在手机「版本更新」中暂停新任务。"
                  "请沿用原账户和应用标识，切勿先卸载。此图形助手无法检查手机任务。", flush=True)
        if args.signed_bundle:
            from tools.artifact_cleanup import scratch
            from tools.ios_delivery import prepare_background_export

            with scratch("ios-local-signing") as work:
                copy = prepare_background_export(ipa, work, args.signed_bundle)
                if args.check:
                    print("已校验后台任务标识与安装包，未启动程序。")
                    return 0
                print("请拖入已选中的临时 IPA，保持 Auto Refresh 关闭。安装结束前请勿关闭此窗口。", flush=True)
                open_windows(app, copy)
                input("安装完成或取消后按回车，清理本机临时副本。")
            return 0
        if args.check:
            print("检查通过。未启动程序，未签名或安装。")
            return 0
        print(
            "\n1. 首次请用 USB 连接并解锁设备，确认信任这台电脑。Sidelight 可能自动启用无线同步。\n"
            "2. 把资源管理器中选中的 IPA 拖入 Sidelight，选择目标设备，在本机完成 Apple 账户登录。\n"
            "3. 只安装时保持 Auto Refresh（自动续签）关闭，核对设备后点击 Install。若提示撤销已有证书，请先取消。\n"
            "4. 如需自动续签，请在安装前开启该选项。续签需电脑开机、Sidelight 运行且能连接设备，首次启用可能开启登录自启动。\n"
            "   更新时请沿用同一账户和应用标识，重要输出先另存。续签不会自动下载新版帧度。",
            flush=True,
        )
        open_windows(app, ipa)
        return 0
    except Exception as error:
        print(f"准备失败，请检查上面的路径或错误信息。\n{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
