#!/bin/sh
# SPDX-License-Identifier: MIT
# Run in a disposable Linux environment with QEMU, OVMF and swtpm installed.
set -eu

disk=${1:?probe qcow2 image required}
code=${2:?x64 OVMF code required}
vars=${3:?matching OVMF variables template required}
out=${4:?output directory required}
mkdir -p "$out"
run_dir=$(mktemp -d "$out/tpm-control.XXXXXX")
cp "$vars" "$run_dir/vars.fd"
mkdir "$run_dir/tpm"
swtpm socket --tpm2 --tpmstate "dir=$run_dir/tpm" \
    --ctrl "type=unixio,path=$run_dir/swtpm.sock" >"$run_dir/swtpm.log" 2>&1 &
tpm_pid=$!
trap 'kill "$tpm_pid" 2>/dev/null || :; wait "$tpm_pid" 2>/dev/null || :' EXIT
for second in 1 2 3 4 5; do
    [ -S "$run_dir/swtpm.sock" ] && break
    kill -0 "$tpm_pid"
    sleep 1
done
[ -S "$run_dir/swtpm.sock" ]

result=0
timeout 60 qemu-system-x86_64 -no-user-config -machine q35 -accel tcg -m 256 \
    -display none -serial stdio -monitor none -nic none -no-reboot \
    -device isa-debug-exit,iobase=0xf4,iosize=4 \
    -drive "if=pflash,format=raw,readonly=on,file=$code" \
    -drive "if=pflash,format=raw,file=$run_dir/vars.fd" \
    -drive "if=ide,format=qcow2,snapshot=on,file=$disk" \
    -chardev "socket,id=labtpm,path=$run_dir/swtpm.sock" \
    -tpmdev emulator,id=labtpm,chardev=labtpm -device tpm-crb,tpmdev=labtpm \
    >"$run_dir/serial.log" 2>&1 || result=$?
cat "$run_dir/serial.log"
[ "$result" -eq 65 ]
for marker in OPENRT64_UEFI_PASS OPENRT64_TPM2_ACPI_PRESENT OPENRT64_TPM2_COMMAND_PASS; do
    tr -d '\r' <"$run_dir/serial.log" | grep -qx "$marker"
done
printf '%s\n' OPENRT64_TPM_CONTROL_PASS
