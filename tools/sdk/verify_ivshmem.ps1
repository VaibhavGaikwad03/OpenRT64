# SPDX-License-Identifier: MIT
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$DriverDirectory,

    [string]$SignTool = 'signtool.exe'
)

$ErrorActionPreference = 'Stop'
$signToolPath = (Get-Command -Name $SignTool -CommandType Application).Source
$catalog = (Get-Item -LiteralPath (Join-Path $DriverDirectory 'ivshmem.cat')).FullName
$inf = (Get-Item -LiteralPath (Join-Path $DriverDirectory 'ivshmem.inf')).FullName
$driver = (Get-Item -LiteralPath (Join-Path $DriverDirectory 'ivshmem.sys')).FullName

# Ignore comments when checking the package's declared catalog and PCI match.
$infEntries = Get-Content -LiteralPath $inf | ForEach-Object { ($_ -split ';', 2)[0] }
if (-not ($infEntries -match '^\s*CatalogFile(?:\.NTamd64)?\s*=\s*"?ivshmem\.cat"?\s*$')) {
    throw 'The INF does not declare the expected ivshmem.cat catalog.'
}
if (-not ($infEntries -match '^\s*[^=]+=[^,]+,\s*PCI\\VEN_1AF4&DEV_1110(?:[&,\s]|$)')) {
    throw 'The INF does not declare the IVSHMEM PCI device 1AF4:1110.'
}

# Read the DOS header and the PE machine field without loading the driver.
$reader = [System.IO.BinaryReader]::new([System.IO.File]::OpenRead($driver))
try {
    if ($reader.BaseStream.Length -lt 64 -or $reader.ReadUInt16() -ne 0x5A4D) {
        throw 'ivshmem.sys has an invalid DOS header.'
    }
    $reader.BaseStream.Position = 60
    $pe = $reader.ReadUInt32()
    if ($pe -lt 64 -or $pe -gt $reader.BaseStream.Length - 6) {
        throw 'ivshmem.sys has an invalid PE header offset.'
    }
    $reader.BaseStream.Position = $pe
    if ($reader.ReadUInt32() -ne 0x4550 -or $reader.ReadUInt16() -ne 0x8664) {
        throw 'ivshmem.sys is not an AMD64 PE image.'
    }
} finally {
    $reader.Dispose()
}

& $signToolPath verify /kp /v $catalog
if ($LASTEXITCODE -ne 0) {
    throw 'Catalog signature failed Windows kernel-policy verification.'
}
foreach ($member in @($inf, $driver)) {
    & $signToolPath verify /kp /v /c $catalog $member
    if ($LASTEXITCODE -ne 0) {
        throw "Catalog membership verification failed for $(Split-Path -Leaf $member)."
    }
}

$infEntries | Select-String '^\s*DriverVer\s*=' | ForEach-Object { $_.Line.Trim() }
$signature = Get-AuthenticodeSignature -LiteralPath $catalog
Write-Output "Catalog publisher: $($signature.SignerCertificate.Subject)"
Get-FileHash -LiteralPath @($catalog, $inf, $driver) -Algorithm SHA256 |
    ForEach-Object { "$(Split-Path -Leaf $_.Path) SHA256=$($_.Hash)" }
Write-Output 'IVSHMEM package PASS (AMD64, PCI 1AF4:1110, kernel signing policy and catalog membership).'
