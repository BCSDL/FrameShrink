param([switch]$NativeScan)
$ErrorActionPreference = 'Stop'
$taskRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $taskRoot
$ffmpegPath = (Get-Command ffmpeg.exe -ErrorAction Stop).Source
$ffprobePath = (Get-Command ffprobe.exe -ErrorAction Stop).Source
$taskVersion = (python -c "from compressor import __version__; print(__version__)").Trim()
if ($taskVersion -notmatch '^\d+\.\d+\.\d+$') { throw 'Invalid application version.' }
$taskDist = Join-Path $taskRoot "dist\$taskVersion"
$bundleIcu = Join-Path $taskDist 'FrameShrink\_internal\icuuc.dll'
if (Test-Path -LiteralPath $bundleIcu) {
    (Get-Item -LiteralPath $bundleIcu).IsReadOnly = $false
}
python -m PyInstaller --noconfirm --windowed --onedir --name FrameShrink --distpath "$taskDist" --add-binary "$ffmpegPath;bin" --add-binary "$ffprobePath;bin" --add-data "README.md;." --add-data "THIRD_PARTY.md;." --add-data "LICENSE;." --collect-data compressor main.py
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }
if ($NativeScan) {
    # Stage after PyInstaller so the private DLLs cannot affect Qt or ffmpeg.
    $scannerPath = Join-Path $taskDist 'FrameShrink\_internal\frameshrink-scan'
    python -B -X utf8 -m tools.build_native_scan --portable --output $scannerPath
    if ($LASTEXITCODE -ne 0) { throw 'Optional scanner build failed.' }
}
# Qt 6.11 uses Windows' unversioned ICU exports. A third-party ICU 78 on PATH
# can be incorrectly collected by PyInstaller (exports have _78 suffixes).
# Use the native Windows forwarder matching the build host; never that DLL.
$nativeIcu = Join-Path $env:SystemRoot 'System32\icuuc.dll'
if (Test-Path -LiteralPath $nativeIcu) {
    Copy-Item -LiteralPath $nativeIcu -Destination $bundleIcu -Force
    (Get-Item -LiteralPath $bundleIcu).IsReadOnly = $false
}
python -m PyInstaller --noconfirm --onefile --console --name FrameShrink-LAN --distpath "$taskDist" --collect-data mobile tools/lan_entry.py
if ($LASTEXITCODE -ne 0) { throw 'LAN console build failed.' }
Write-Host "Application: $taskDist\FrameShrink\FrameShrink.exe"
