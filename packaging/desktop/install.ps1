param(
    [string]$InstallRoot = (Join-Path $env:LOCALAPPDATA 'FrameShrink'),
    [string]$ShortcutDirectory = [Environment]::GetFolderPath('Programs')
)
$ErrorActionPreference = 'Stop'
$taskWheel = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'frameshrink-*-py3-none-any.whl')
if ($taskWheel.Count -ne 1) { throw 'Extract the complete setup archive and try again.' }
foreach ($tool in @('ffmpeg.exe', 'ffprobe.exe')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw 'Install FFmpeg 6.1 or newer with ffprobe. Example: winget install --id Gyan.FFmpeg -e. Reopen the installer afterwards.'
    }
}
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
& $taskPy -m pip install --disable-pip-version-check --only-binary=:all: "$($taskWheel[0].FullName)[lan]"
if ($LASTEXITCODE) { throw 'Installing dependencies failed. Check the displayed pip error and network connection.' }
$null = New-Item -ItemType Directory -Force -Path $ShortcutDirectory
$shortcutPath = Join-Path $ShortcutDirectory 'FrameShrink.lnk'
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $taskEnv 'Scripts\frameshrink.exe'
$shortcut.WorkingDirectory = $appDir
$shortcut.Save()
Write-Host "Installed. Open FrameShrink in the Start menu."
Write-Host "Optional LAN console: $taskEnv\Scripts\frameshrink-lan.exe --help"
