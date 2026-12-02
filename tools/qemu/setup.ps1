# SPDX-License-Identifier: MIT
[CmdletBinding()]
param(
    [string]$SevenZip = (Join-Path $env:ProgramFiles '7-Zip/7z.exe')
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$lab = Join-Path $root 'build/lab'
if ($env:OPENRT64_LAB_DIR) {
    $lab = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:OPENRT64_LAB_DIR)
}
if ($lab.Contains(' ')) {
    throw 'Set OPENRT64_LAB_DIR to a lab directory without spaces for the pinned Zephyr build.'
}
$downloads = Join-Path $lab 'downloads'
$zephyr = Join-Path $lab 'zephyr'
$sdk = Join-Path $lab 'zephyr-sdk-1.0.1'
$qemu = Join-Path $sdk 'hosttools/qemu'
$python = Join-Path $lab 'python/python.exe'
$venvPython = Join-Path $lab 'venv/Scripts/python.exe'
$west = Join-Path $lab 'venv/Scripts/west.exe'
$zephyrRevision = '1f6485eca25431b5ff27ce9a754218c9e559bbbb'
$sdkRelease = 'https://github.com/zephyrproject-rtos/sdk-ng/releases/download/v1.0.1'

function Get-VerifiedArchive {
    param([string]$Name, [string]$Uri, [string]$Hash)

    $path = Join-Path $downloads $Name
    if ((Test-Path -LiteralPath $path) -and
        ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $Hash)) {
        return $path
    }
    $partial = "$path.part"
    & curl.exe --fail --silent --show-error --location --retry 2 --output $partial $Uri
    if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $Hash) {
        throw "Download or checksum verification failed for $Name."
    }
    Move-Item -LiteralPath $partial -Destination $path -Force
    return $path
}

function Expand-SevenZip {
    param([string]$Archive, [string]$Destination)

    & $SevenZip x -y "-o$Destination" $Archive -bso0
    if ($LASTEXITCODE -ne 0) { throw "Could not extract $Archive." }
}

New-Item -ItemType Directory -Force -Path $downloads | Out-Null

if (-not (Test-Path -LiteralPath (Join-Path $zephyr '.git'))) {
    & git -c core.longpaths=true clone --quiet --depth 1 --branch v4.4.1 https://github.com/zephyrproject-rtos/zephyr.git $zephyr
    if ($LASTEXITCODE -ne 0) { throw 'Could not check out Zephyr.' }
}
$revision = & git -C $zephyr rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $revision -ne $zephyrRevision) {
    throw "Expected Zephyr $zephyrRevision in $zephyr."
}

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $archive = Get-VerifiedArchive 'python-3.12.12.tar.gz' `
        'https://github.com/astral-sh/python-build-standalone/releases/download/20251014/cpython-3.12.12%2B20251014-x86_64-pc-windows-msvc-install_only.tar.gz' `
        '2d670beb3b930d30e3a13cc909923a001dbdfcb5537692d5da40b6b41643ce1c'
    & tar.exe -xf $archive -C $lab
    if ($LASTEXITCODE -ne 0) { throw 'Could not extract Python.' }
}
$venvConfig = Get-Content -LiteralPath (Join-Path $lab 'venv/pyvenv.cfg') -ErrorAction SilentlyContinue
$repairVenv = (Test-Path -LiteralPath $venvPython -PathType Leaf) -and
    ($venvConfig -notcontains "home = $(Split-Path -Parent $python)")
if ($repairVenv -or -not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    & $python -m venv (Join-Path $lab 'venv')
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the lab Python environment.' }
}
$pipOptions = @()
if ($repairVenv) { $pipOptions += '--force-reinstall' }
& $venvPython -m pip --disable-pip-version-check --no-cache-dir install --quiet @pipOptions -r (Join-Path $PSScriptRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Could not install the pinned lab build tools.' }
& $venvPython -m pip check
if ($LASTEXITCODE -ne 0) { throw 'The lab Python dependencies are inconsistent.' }

$emulator = Join-Path $qemu 'qemu-system-x86_64.exe'
if (-not (Test-Path -LiteralPath $emulator -PathType Leaf)) {
    $file = 'zephyr-sdk-1.0.1_windows-x86_64_minimal.7z'
    $archive = Get-VerifiedArchive $file "$sdkRelease/$file" '17a557e7c6cea5e5c589508fe45a3f26aca4fa2c6153fe3e7b03aeb4b93fea4b'
    Expand-SevenZip $archive $lab
}
$gnuToolchains = Join-Path $sdk 'gnu'
$compiler = Join-Path $gnuToolchains 'x86_64-zephyr-elf/bin/x86_64-zephyr-elf-gcc.exe'
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
    $file = 'toolchain_gnu_windows-x86_64_x86_64-zephyr-elf.7z'
    $archive = Get-VerifiedArchive $file "$sdkRelease/$file" 'fc1267f928f1bae6a7fdc5733b89ac09dc20fdb05fadcd165913907c94866873'
    Expand-SevenZip $archive $gnuToolchains
}

Push-Location $lab
try {
    if (-not (Test-Path -LiteralPath '.west/config' -PathType Leaf)) {
        & $west init -l zephyr
        if ($LASTEXITCODE -ne 0) { throw 'Could not initialize the local west workspace.' }
    }
} finally {
    Pop-Location
}

$compilerVersion = & $compiler --version
if ($LASTEXITCODE -ne 0 -or $compilerVersion[0] -notmatch 'Zephyr SDK 1\.0\.1') { throw 'Unexpected Zephyr cross-compiler version.' }
$qemuVersion = & $emulator --version
if ($LASTEXITCODE -ne 0 -or $qemuVersion[0] -notmatch '^QEMU emulator version 10\.0\.2\b') { throw 'Unexpected QEMU version.' }
Write-Output $compilerVersion[0]
Write-Output $qemuVersion[0]
Write-Output "Lab ready in $lab"
