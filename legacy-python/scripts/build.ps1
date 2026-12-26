<#
.SYNOPSIS
  Build the Water Flow Windows executable with PyInstaller.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\build.ps1

.NOTES
  * Run from any directory; the script cd's to the repo root.
  * Uses the `py` launcher (Python 3.11 x64 recommended) or `python`.
  * Installs requirements.txt + PyInstaller into the active environment.
  * llama-cpp-python MUST be the CUDA build for GPU inference:
      $env:CMAKE_ARGS = "-DGGML_CUDA=on"
      pip install llama-cpp-python==0.2.90
    (needs the CUDA toolkit + Visual Studio Build Tools; see README.)
  * Output: dist\WaterFlow\WaterFlow.exe  (models are NOT bundled)
#>
[CmdletBinding()]
param(
    [switch]$Clean,
    [switch]$SkipDeps
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$Python = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $Python = "py"
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $Python = "python"
} else {
    throw "Python 3.11+ not found on PATH. Install it from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH')."
}

Write-Host "==> Using Python launcher: $Python" -ForegroundColor Cyan
& $Python --version

if (-not $SkipDeps) {
    Write-Host "==> Installing runtime dependencies + PyInstaller..." -ForegroundColor Cyan
    & $Python -m pip install --upgrade pip
    & $Python -m pip install -r requirements.txt PyInstaller
    if ($LASTEXITCODE -ne 0) { throw "pip install failed (see output above)." }
}

if ($Clean) {
    Write-Host "==> Cleaning previous build output..." -ForegroundColor Cyan
    Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue
}

Write-Host "==> Running PyInstaller (waterflow.spec)..." -ForegroundColor Cyan
& $Python -m PyInstaller --noconfirm waterflow.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (see output above)." }

$Exe = Join-Path $RepoRoot "dist\WaterFlow\WaterFlow.exe"
if (Test-Path $Exe) {
    Write-Host ""
    Write-Host "Build complete: $Exe" -ForegroundColor Green
    Write-Host "Next steps:" -ForegroundColor Cyan
    Write-Host "  1. Copy your .gguf models into the models folder shown in the app (Models page > Open models folder), or drag them onto the desktop orb."
    Write-Host "  2. Double-click WaterFlow.exe - first run opens the 3-step setup."
    Write-Host "  3. If replies are CPU-slow, your llama-cpp-python wheel is not the CUDA build - see README 'GPU setup'."
} else {
    throw "Build finished but $Exe was not produced."
}
