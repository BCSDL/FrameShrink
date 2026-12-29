param(
    [string]$InstallRoot = (Join-Path $env:LOCALAPPDATA 'FrameShrink'),
    [string]$ShortcutDirectory = [Environment]::GetFolderPath('Programs'),
    [string]$FFmpegArchive,
    [switch]$PrivateFFmpeg
)
$ErrorActionPreference = 'Stop'
$taskWheel = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'frameshrink-*-py3-none-any.whl')
if ($taskWheel.Count -ne 1) { throw 'Extract the complete setup archive and try again.' }
$python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $python) { throw 'Install Python 3.10 or newer and enable its PATH option.' }
& $python.Source -c 'import sys; sys.exit(sys.version_info < (3, 10))'
if ($LASTEXITCODE) { throw 'Python 3.10 or newer is required.' }
$version = $taskWheel[0].Name.Split('-')[1]
$appDir = Join-Path $InstallRoot "app-$version"
$taskEnv = Join-Path $appDir 'venv'
& $python.Source -m venv $taskEnv
if ($LASTEXITCODE) { throw 'Could not create the private Python environment.' }
$taskPy = Join-Path $taskEnv 'Scripts\python.exe'
# A previous build of the same version may lack the media installer.
& $taskPy -I -m pip install --disable-pip-version-check --no-deps --force-reinstall $taskWheel[0].FullName
if ($LASTEXITCODE) { throw 'Could not install FrameShrink in the private environment.' }
& $taskPy -m pip install --disable-pip-version-check --only-binary=:all: "$($taskWheel[0].FullName)[lan]"
if ($LASTEXITCODE) { throw 'Installing dependencies failed. Check the displayed pip error and network connection.' }
$options = @()
if ($PrivateFFmpeg) { $options += '--private' }
if ($FFmpegArchive) { $options += @('--archive', $FFmpegArchive) }
& $taskPy -I -X utf8 -m compressor.ffmpeg_setup @options
if ($LASTEXITCODE) { throw 'FFmpeg setup failed. Check your network or install FFmpeg 6.1+ and ffprobe, then try again.' }
# Only optional, source-built packages include this private sidecar. Its DLLs
# must never be inserted into PATH or the application's Python/Qt directory.
$scannerDir = Join-Path $PSScriptRoot 'frameshrink-scan'
if (Test-Path -LiteralPath (Join-Path $scannerDir 'frameshrink-scan.exe') -PathType Leaf) {
    $targetScanner = Join-Path $taskEnv 'frameshrink-scan'
    $null = New-Item -ItemType Directory -Force -Path $targetScanner
    foreach ($file in @('frameshrink-scan.exe', 'avformat-62.dll', 'avcodec-62.dll', 'avutil-60.dll',
        'libwinpthread-1.dll', 'LICENSE', 'NOTICE.txt', 'mingw-notices.txt', 'COPYING.LGPLv2.1', 'ffmpeg-8.1.3.tar.xz', 'packet_scan.cpp', 'build_native_scan.py')) {
        Copy-Item -LiteralPath (Join-Path $scannerDir $file) -Destination $targetScanner -Force
    }
}
$null = New-Item -ItemType Directory -Force -Path $ShortcutDirectory
$shortcutPath = Join-Path $ShortcutDirectory 'FrameShrink.lnk'
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $taskEnv 'Scripts\frameshrink.exe'
$shortcut.WorkingDirectory = $appDir
$shortcut.Save()
Write-Host "Installed. Open FrameShrink in the Start menu."
Write-Host "Optional LAN console: $taskEnv\Scripts\frameshrink-lan.exe --help"
