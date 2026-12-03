#!/bin/sh
# SPDX-License-Identifier: MIT
# Run on the disposable Alpine QEMU host. The input directory is mounted read-only.
set -eu

input=${1:?lab input directory required}
runs=${2:?number of guest boots required}
work=$(mktemp -d)

gcc -std=c17 -O2 -Wall -Wextra -Werror -I"$input/include" \
    "$input/ivshmem_peer.c" "$input/channel.c" "$input/ring.c" "$input/wire.c" -o "$work/peer"
qemu-system-x86_64 --version

guest_pid=
stop_guest() {
    if [ -n "$guest_pid" ]; then
        kill "$guest_pid" 2>/dev/null || :
        wait "$guest_pid" || :
        guest_pid=
    fi
}
trap 'stop_guest' EXIT

start_guest() {
    qemu-system-x86_64 -no-user-config -machine q35,acpi=off -accel tcg,thread=single \
        -cpu qemu64,+x2apic,mmx,mmxext,sse,sse2 -m 32 -smp 1 \
        -display none -serial stdio -monitor none -nic none -no-reboot \
        -device "loader,file=$input/zephyr-main.elf" -kernel "$input/zephyr-locore.elf" \
        "$@" >"$serial" 2>&1 &
    guest_pid=$!
}

wait_for_guest() {
    for attempt in $(seq 1 300); do
        if grep -Fq "$1" "$serial"; then
            return 0
        fi
        kill -0 "$guest_pid" 2>/dev/null || break
        sleep 0.1
    done
    cat "$serial"
    return 1
}

serial=$work/no-device.log
start_guest
wait_for_guest 'OPENRT64 IVSHMEM UNAVAILABLE'
stop_guest
cat "$serial"

for boot in $(seq 1 "$runs"); do
    serial=$work/guest-$boot.log
    backing=$work/channel-$boot.bin
    truncate -s 4096 "$backing"
    "$work/peer" "$backing" init
    start_guest -object "memory-backend-file,id=shared,mem-path=$backing,size=4096,share=on" \
        -device ivshmem-plain,memdev=shared
    if ! wait_for_guest 'OPENRT64 IVSHMEM READY bytes=4096' ||
       ! timeout 45 "$work/peer" "$backing" original ||
       ! timeout 45 "$work/peer" "$backing" replacement; then
        cat "$serial"
        exit 1
    fi
    stop_guest
    cat "$serial"
    printf '%s\n' "OPENRT64 IVSHMEM BOOT PASS $boot"
done
