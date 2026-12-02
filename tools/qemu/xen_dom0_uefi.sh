#!/bin/sh
# SPDX-License-Identifier: MIT
# Called only by the Xen smoke runner in its disposable control domain.
set -eu

guest=openrt64-uefi-probe
serial=/tmp/openrt64-uefi.serial
state=$(mktemp -d /tmp/openrt64-tpm.XXXXXX)
cat >/tmp/openrt64-uefi.cfg <<'GUEST'
name = "openrt64-uefi-probe"
type = "hvm"
pool = "OpenRT64"
cpus = "2"
vcpus = 1
memory = 256
bios = "ovmf"
bios_path_override = "/mnt/lab/ovmf.bin"
disk = [ "format=qcow2,vdev=hda,access=ro,target=/mnt/lab/uefi.qcow2" ]
boot = "c"
vif = []
vnc = 0
sdl = 0
nographic = 1
serial = "file:/tmp/openrt64-uefi.serial"
GUEST

acpi=OPENRT64_TPM2_ACPI_ABSENT
result=OPENRT64_TPM2_UNAVAILABLE
tpm_pid=
cleanup() {
    xl destroy "$guest" >/dev/null 2>&1 || :
    if [ -n "$tpm_pid" ]; then
        kill "$tpm_pid" 2>/dev/null || :
        wait "$tpm_pid" 2>/dev/null || :
    fi
}
trap cleanup EXIT
if [ -d /mnt/lab/packages ]; then
    apk add --no-network --no-progress /mnt/lab/packages/*.apk
    swtpm socket --tpm2 --tpmstate "dir=$state" --ctrl "type=unixio,path=$state/swtpm.sock" &
    tpm_pid=$!
    for second in 1 2 3 4 5; do
        [ -S "$state/swtpm.sock" ] && break
        kill -0 "$tpm_pid"
        sleep 1
    done
    [ -S "$state/swtpm.sock" ]
    cat >>/tmp/openrt64-uefi.cfg <<TPM
device_model_args_hvm = [ "-chardev", "socket,id=labtpm,path=$state/swtpm.sock",
    "-tpmdev", "emulator,id=labtpm,chardev=labtpm", "-device", "tpm-crb,tpmdev=labtpm" ]
TPM
    acpi=OPENRT64_TPM2_ACPI_PRESENT
    result=OPENRT64_TPM2_COMMAND_PASS
fi

xl create -p /tmp/openrt64-uefi.cfg
if [ -n "$tpm_pid" ]; then
    domid=$(xl domid "$guest")
    # Xen 4.21 hvmloader probes for CRB and publishes the TPM2 table on value 2.
    xenstore-write "/local/domain/$domid/platform/tpm_version" 2
fi
xl unpause "$guest"
for second in $(seq 1 30); do
    if grep -qs '^OPENRT64_TPM2_\(COMMAND_\|UNAVAILABLE\)' "$serial"; then break; fi
    sleep 1
done
tr -d '\r' <"$serial" >/tmp/openrt64-uefi.txt
cat /tmp/openrt64-uefi.txt
for marker in OPENRT64_UEFI_PASS "$acpi" "$result"; do
    grep -qx "$marker" /tmp/openrt64-uefi.txt
done
xl destroy "$guest"
printf '%s\n' OPENRT64_XEN_UEFI_PASS
