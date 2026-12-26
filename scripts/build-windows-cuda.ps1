# Needs the CUDA Toolkit, VS Build Tools (C++), CMake and LLVM. Run from the repo root.
$env:CARGO_TARGET_DIR = "C:\t"
cargo build --release -p water-flow --features cuda
if ($LASTEXITCODE -ne 0) { exit 1 }
Write-Output "Built C:\t\release\water-flow.exe"
