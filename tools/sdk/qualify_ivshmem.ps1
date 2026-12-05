# SPDX-License-Identifier: MIT
$ErrorActionPreference = 'Stop'
$peer = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'ivshmem-peer.exe')).FullName

function Invoke-Peer {
    param([string[]]$Command, [string[]]$Expected)

    # Keep the restart marker visible while the peer still holds its device mapping.
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    $output = & $peer --device @Command 2>&1 | ForEach-Object {
        $line = [string]$_
        Write-Host $line
        $line
    }
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        throw "IVSHMEM command '$($Command -join ' ')' exited with code $code."
    }
    foreach ($pattern in $Expected) {
        if (-not ($output -cmatch $pattern)) {
            throw "IVSHMEM command '$($Command -join ' ')' did not report $pattern."
        }
    }
}

$fullQueues = '^OPENRT64 IVSHMEM BACKPRESSURE PASS requests=8 replies=8 pending=1$'
Invoke-Peer -Command 'probe' -Expected '^OPENRT64 WINDOWS IVSHMEM MAP peer=\d+ bytes=\d+ protection=0x4 cache=cached$'
Invoke-Peer -Command 'original' -Expected $fullQueues
Invoke-Peer -Command 'replacement' -Expected '^OPENRT64 IVSHMEM RESTART PASS epoch=2 ordered=256 '
Write-Host 'Restart Zephyr within 60 seconds of the next BACKPRESSURE PASS line. Keep the backing file in place.'
Invoke-Peer -Command 'server-restart' -Expected @(
    $fullQueues
    '^OPENRT64 IVSHMEM SERVER RESTART PASS epoch=4 ordered=256 '
)
Invoke-Peer -Command 'telemetry' -Expected @(
    '^OPENRT64 IVSHMEM TELEMETRY PASS '
    '^OPENRT64 IVSHMEM TELEMETRY BACKPRESSURE PASS .* ordered=17$'
    '^OPENRT64 IVSHMEM TELEMETRY COMMANDS PASS$'
)
Invoke-Peer -Command @('set-period', '250') -Expected '^telemetry_period_ms=250$'
Invoke-Peer -Command 'get-period' -Expected '^telemetry_period_ms=250$'
Invoke-Peer -Command 'get-count' -Expected '^telemetry_count=\d+$'
Invoke-Peer -Command @('set-period', '100') -Expected '^telemetry_period_ms=100$'
Invoke-Peer -Command 'get-period' -Expected '^telemetry_period_ms=100$'
Write-Output 'OPENRT64 WINDOWS IVSHMEM QUALIFICATION PASS'
