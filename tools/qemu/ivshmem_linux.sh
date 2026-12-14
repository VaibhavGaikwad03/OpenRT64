#!/bin/sh
# SPDX-License-Identifier: MIT
# Run on the disposable Alpine QEMU host. The input directory is mounted read-only.
set -eu

input=${1:?lab input directory required}
runs=${2:?number of guest boots required}
work=$(mktemp -d)

gcc -std=c17 -O2 -Wall -Wextra -Werror -I"$input/include" \
    "$input/ivshmem_peer.c" "$input/channel.c" "$input/command.c" "$input/ring.c" "$input/wire.c" -o "$work/peer"
qemu-system-x86_64 --version

guest_pid=
peer_pid=
stop_guest() {
    if [ -n "$guest_pid" ]; then
        kill "$guest_pid" 2>/dev/null || :
        wait "$guest_pid" || :
        guest_pid=
    fi
}

cleanup() {
    stop_guest
    if [ -n "$peer_pid" ]; then
        kill "$peer_pid" 2>/dev/null || :
        wait "$peer_pid" || :
    fi
}
trap cleanup EXIT

start_guest() {
    qemu-system-x86_64 -no-user-config -machine q35,acpi=off -accel tcg,thread=single \
        -cpu qemu64,+x2apic,mmx,mmxext,sse,sse2 -m 32 -smp 1 \
        -display none -serial stdio -monitor none -nic none -no-reboot \
        -device "loader,file=$input/zephyr-main.elf" -kernel "$input/zephyr-locore.elf" \
        "$@" >"$serial" 2>&1 &
    guest_pid=$!
}

wait_for_log() {
    for attempt in $(seq 1 300); do
        if grep -Fq "$1" "$2"; then
            return 0
        fi
        kill -0 "$3" 2>/dev/null || break
        sleep 0.1
    done
    cat "$2"
    return 1
}

start_ivshmem_guest() {
    start_guest -object "memory-backend-file,id=shared,mem-path=$backing,size=4096,share=on" \
        -device ivshmem-plain,memdev=shared
    wait_for_log 'OPENRT64 IVSHMEM READY bytes=4096' "$serial" "$guest_pid"
}

serial=$work/no-device.log
start_guest
wait_for_log 'OPENRT64 IVSHMEM UNAVAILABLE' "$serial" "$guest_pid"
stop_guest
cat "$serial"

for boot in $(seq 1 "$runs"); do
    serial=$work/guest-$boot.log
    backing=$work/channel-$boot.bin
    truncate -s 4096 "$backing"
    "$work/peer" "$backing" init
    if ! start_ivshmem_guest ||
       ! timeout 45 "$work/peer" "$backing" original ||
       ! timeout 45 "$work/peer" "$backing" replacement; then
        cat "$serial"
        exit 1
    fi
    peer_log=$work/restart-$boot.log
    timeout 90 "$work/peer" "$backing" server-restart >"$peer_log" 2>&1 &
    peer_pid=$!
    wait_for_log 'OPENRT64 IVSHMEM BACKPRESSURE PASS' "$peer_log" "$peer_pid"
    stop_guest
    cat "$serial"
    serial=$work/reboot-$boot.log
    start_ivshmem_guest
    if ! wait "$peer_pid"; then
        cat "$peer_log" "$serial"
        exit 1
    fi
    peer_pid=
    cat "$peer_log"
    timeout 45 "$work/peer" "$backing" telemetry
    stop_guest
    cat "$serial"
    printf '%s\n' "OPENRT64 IVSHMEM BOOT PASS $boot"
done
