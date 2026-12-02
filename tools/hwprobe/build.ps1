[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$build = Join-Path $root 'build'
$binary = Join-Path $build 'openrt64-hwprobe.exe'
$source = Join-Path $PSScriptRoot 'hwprobe.cpp'
$compiler = Get-Command g++ -CommandType Application
$target = & $compiler.Source -dumpmachine
if ($LASTEXITCODE -ne 0 -or $target -ne 'x86_64-w64-mingw32') {
    throw 'Use the x86-64 MinGW-w64 GCC toolchain (for example, MSYS2 UCRT64).'
}

New-Item -ItemType Directory -Force -Path $build | Out-Null
& $compiler.Source -std=c++17 -O2 -Wall -Wextra -Wpedantic -Werror -static $source -o $binary -lsetupapi
if ($LASTEXITCODE -ne 0) {
    throw "Hardware detector compilation failed (exit $LASTEXITCODE)."
}
Write-Output $binary
