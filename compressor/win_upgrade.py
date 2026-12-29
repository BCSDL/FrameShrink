"""Windows handoff after an explicit user request. No scheduled tasks or resident updater."""
import base64
import os
from pathlib import Path
import re
import subprocess
import sys

# A clean process outside the installation can wait for Qt and bundled DLLs to exit.
# Inputs are data in the child environment, never PowerShell code. FileShare.Read
# keeps the checked installer locked against replacement until Setup has exited.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$app = $env:FS_TARGET
$folder = [IO.Path]::GetDirectoryName($app)
$setup = $env:FS_INSTALLER
$marker = Join-Path $folder '.frameshrink-installed'
$backup = $null
$started = $false
$ok = $false
$reason = ''
$inputFile = $null
function Get-FrameShrinkFiles([string]$Root) {
    foreach ($item in [IO.Directory]::EnumerateFileSystemEntries($Root)) {
        $attributes = [IO.File]::GetAttributes($item)
        if ($attributes -band [IO.FileAttributes]::ReparsePoint) { throw '安装目录包含链接，请手动升级。' }
        if ($attributes -band [IO.FileAttributes]::Directory) {
            Get-FrameShrinkFiles $item
        } else {
            $item
        }
    }
}
try {
    $process = Get-Process -Id ([int]$env:FS_PARENT) -ErrorAction SilentlyContinue
    if ($process -and !$process.WaitForExit(120000)) { throw '应用仍在运行，未执行安装。' }
    if (![IO.File]::Exists($marker) -or [IO.File]::ReadAllText($marker).Trim() -ne $env:FS_FROM) {
        throw '安装版本已改变，请重新检查更新。'
    }
    $inputFile = [IO.File]::Open($setup,'Open','Read','Read')
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $digest = [BitConverter]::ToString($sha.ComputeHash($inputFile)).Replace('-','') }
    finally { $sha.Dispose() }
    if ($digest -ne $env:FS_HASH) { throw '安装包内容已改变，校验失败。' }
    $mutex = $null
    if ([Threading.Mutex]::TryOpenExisting('Local\FrameShrink.Installed', [ref]$mutex)) {
        $mutex.Dispose()
        throw '其他帧度窗口仍在运行，请先完成任务并退出。'
    }
    $backup = Join-Path ([IO.Path]::GetTempPath()) ('FrameShrink-recovery-' + [guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($backup)
    $files = @($app,$marker)
    foreach ($name in @('_internal','notices','LICENSE','THIRD_PARTY.md','unins000.exe','unins000.dat','unins000.msg')) {
        $path = Join-Path $folder $name
        if (!(Test-Path -LiteralPath $path)) { continue }
        $attr = [IO.File]::GetAttributes($path)
        if ($attr -band [IO.FileAttributes]::ReparsePoint) { throw '程序文件包含链接，请手动升级。' }
        if ($attr -band [IO.FileAttributes]::Directory) {
            $files += @(Get-FrameShrinkFiles $path)
        } else {
            $files += $path
        }
    }
    foreach ($path in $files) {
        $copy = Join-Path $backup $path.Substring($folder.Length+1)
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($copy))
        [IO.File]::Copy($path,$copy)
    }
    $arguments = '/VERYSILENT /SP- /NORESTART /SUPPRESSMSGBOXES /DIR="' + $folder + '"'
    if ($env:FS_ISOLATED -eq '1') { $arguments += ' /FRAMECHECK=1 /NOICONS' }
    if ([Threading.Mutex]::TryOpenExisting('Local\FrameShrink.Installed', [ref]$mutex)) {
        $mutex.Dispose()
        throw '程序已重新启动，停止升级。'
    }
    $started = $true
    $install = Start-Process -FilePath $setup -ArgumentList $arguments -WorkingDirectory $folder -Wait -PassThru -WindowStyle Hidden
    if ($install.ExitCode -ne 0 -or [IO.File]::ReadAllText($marker).Trim() -ne $env:FS_TO) {
        throw ('安装未通过，退出码 ' + $install.ExitCode)
    }
    $ok = $true
} catch {
    $reason = $_.Exception.Message
    if ($started -and ![Threading.Mutex]::TryOpenExisting('Local\FrameShrink.Installed', [ref]$mutex)) {
        try {
            foreach ($path in $files) {
                $copy = Join-Path $backup $path.Substring($folder.Length+1)
                [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
                [IO.File]::Copy($copy,$path,$true)
            }
            $reason += ' 已还原旧版程序文件。'
        } catch {
            $reason += ' 请保留恢复目录并重新安装旧版。' + $backup
            $backup = $null
        }
    }
} finally {
    if ($inputFile) { $inputFile.Dispose() }
    if ($backup -and [IO.Path]::GetDirectoryName($backup) -eq [IO.Path]::GetTempPath().TrimEnd('\') -and
        [IO.Path]::GetFileName($backup) -match '^FrameShrink-recovery-[a-f0-9]{32}$') {
        Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
    }
}
if ($env:FS_ISOLATED -eq '1') {
    if (!$ok) { [Console]::Error.WriteLine($reason); exit 1 }
    exit 0
}
if (!$ok) {
    Add-Type -AssemblyName System.Windows.Forms
    [void][Windows.Forms.MessageBox]::Show($reason,'帧度 · 升级未完成')
} else {
    Start-Process -FilePath $app -WorkingDirectory $folder -WindowStyle Normal
}
"""


def handoff(path, update, current, *, exe=None, parent_pid=None, isolated=False):
    app = Path(exe or sys.executable).resolve(strict=True)
    path = Path(path).absolute()
    if (app.name != "FrameShrink.exe" or not app.with_name(".frameshrink-installed").is_file()
            or path.name != f"FrameShrink-{update.version}-Windows-Setup.exe"
            or not re.fullmatch(r"\d+\.\d+\.\d+", update.version)
            or not re.fullmatch(r"[a-f0-9]{64}", update.digest)
            or path.is_symlink() or path.stat().st_size != update.size):
        raise ValueError("安装类型或更新文件已变化，无法继续。")
    env = dict(os.environ, FS_TARGET=str(app), FS_PARENT=str(parent_pid or os.getpid()),
               FS_FROM=current, FS_TO=update.version, FS_HASH=update.digest, FS_INSTALLER=str(path),
               FS_ISOLATED=str(int(isolated)), PYINSTALLER_RESET_ENVIRONMENT="1")
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env["PSMODULEPATH"] = str(ps.parent / "Modules")
    return subprocess.Popen([str(ps), "-NoProfile", "-NonInteractive", "-EncodedCommand",
                             base64.b64encode(_SCRIPT.encode("utf-16le")).decode("ascii")],
                            cwd=ps.parent, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE if isolated else subprocess.DEVNULL)
