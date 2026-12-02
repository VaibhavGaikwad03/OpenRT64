[CmdletBinding()]
param()

$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$binary = Join-Path $root 'build/openrt64-hwprobe.exe'
if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) {
    throw 'Build the detector first with tools/hwprobe/build.ps1.'
}

& $binary
if ($LASTEXITCODE -ne 0) {
    throw "Native hardware detector failed (exit $LASTEXITCODE)."
}

Write-Output ''
Write-Output 'Windows platform and security'
try {
    $os = Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop
    if ($os.Caption -and $os.BuildNumber) {
        Write-Output "  OS: $($os.Caption) (build $($os.BuildNumber))"
    } else {
        Write-Output '  OS: unknown'
    }
} catch {
    Write-Output '  OS: unknown (CIM query failed)'
}

try {
    $system = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
    if ($system.Model) {
        Write-Output "  Computer model: $($system.Model)"
    } else {
        Write-Output '  Computer model: unknown'
    }
    if ($null -ne $system.TotalPhysicalMemory) {
        Write-Output "  Physical memory reported by Windows: $([math]::Round($system.TotalPhysicalMemory / 1GB, 2)) GiB"
    } else {
        Write-Output '  Physical memory reported by Windows: unknown'
    }
    if ($system.HypervisorPresent -is [bool]) {
        Write-Output "  Hypervisor present (Win32_ComputerSystem): $($system.HypervisorPresent)"
    } else {
        Write-Output '  Hypervisor present (Win32_ComputerSystem): unknown'
    }
} catch {
    Write-Output '  Computer model, memory and Windows hypervisor indicator: unknown (CIM query failed)'
}

try {
    $secureBoot = Confirm-SecureBootUEFI -ErrorAction Stop
    if ($secureBoot -is [bool]) {
        if ($secureBoot) { Write-Output '  Secure Boot: enabled' }
        else { Write-Output '  Secure Boot: disabled' }
    } else {
        Write-Output '  Secure Boot: unknown'
    }
} catch {
    Write-Output '  Secure Boot: unknown (firmware query unavailable or access denied)'
}

try {
    $deviceGuard = Get-CimInstance -Namespace root/Microsoft/Windows/DeviceGuard -ClassName Win32_DeviceGuard -ErrorAction Stop
    $vbs = switch ([string]$deviceGuard.VirtualizationBasedSecurityStatus) {
        0 { 'disabled' }
        1 { 'enabled but inactive' }
        2 { 'running' }
        default { 'unknown' }
    }
    Write-Output "  VBS: $vbs"
    if ($null -ne $deviceGuard.SecurityServicesRunning) {
        Write-Output "  Device Guard running security-service codes: $($deviceGuard.SecurityServicesRunning -join ', ')"
    } else {
        Write-Output '  Device Guard running security-service codes: unknown'
    }
    if ($deviceGuard.AvailableSecurityProperties -contains 3) {
        Write-Output '  DMA protection capability (Device Guard): reported'
    } else {
        Write-Output '  DMA protection capability (Device Guard): unknown (capability not reported)'
    }
} catch {
    Write-Output '  VBS: unknown (Device Guard query unavailable or access denied)'
    Write-Output '  DMA protection capability (Device Guard): unknown'
}

Write-Output ''
Write-Output 'Physical Ethernet interfaces (Windows NetAdapter)'
try {
    $adapters = @(Get-NetAdapter -Physical -IncludeHidden -ErrorAction Stop)
    $ethernet = @($adapters | Where-Object {
        # IF_TYPE_ETHERNET_CSMACD = 6. NdisPhysicalMedium802_3 = 14.
        # NdisPhysicalMediumUnspecified = 0, so an Ethernet ifType alone is weaker evidence.
        $_.HardwareInterface -eq $true -and $_.InterfaceType -eq 6 -and
            ($_.NdisPhysicalMedium -eq 14 -or $_.NdisPhysicalMedium -eq 0)
    })
    if ($ethernet.Count -eq 0) {
        Write-Output '  No physical Ethernet interfaces reported by Windows.'
    }
    foreach ($adapter in $ethernet) {
        $hardware = 'unknown'
        if ($adapter.PnPDeviceID) {
            # Keep the hardware ID without a per-device instance suffix or USB serial.
            $id = $adapter.PnPDeviceID -split '\\', 3
            if ($id.Count -ge 2) { $hardware = $id[0] + '\' + $id[1] }
        }
        $description = $adapter.InterfaceDescription
        if (-not $description) { $description = 'unknown description' }
        $media = if ($adapter.NdisPhysicalMedium -eq 14) { '802.3' } else { 'unknown physical medium' }
        $status = if ($adapter.Status) { $adapter.Status } else { 'unknown link status' }
        Write-Output "  $description [$hardware, $media, $status]"
    }
} catch {
    Write-Output '  unknown (NetAdapter query unavailable or access denied)'
}
