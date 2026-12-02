#!/bin/sh
# SPDX-License-Identifier: MIT
# Runs only inside the disposable Alpine Xen control domain with no physical disks.
set -ex
apk add --no-network --no-progress xen xen-qemu seabios-bin
if ! grep -q ' /proc/xen ' /proc/mounts; then
    mount -t xenfs xenfs /proc/xen
fi
rc-service xenstored start
rc-service xenconsoled start
xl info
xl cpupool-cpu-remove Pool-0 2-3
cat >/tmp/openrt64-pool.cfg <<'POOL'
name = "OpenRT64"
sched = "credit2"
cpus = "2-3"
POOL
xl cpupool-create /tmp/openrt64-pool.cfg
xl cpupool-list -c
xl cpupool-list -c | awk '
    $1=="Pool-0" && $2=="0,1" {base=1}
    $1=="OpenRT64" && $2=="2,3" {rt=1}
    END {exit !(base && rt)}'
cp /mnt/lab/probe.img /tmp/hvm-probe.img
cat >/tmp/openrt64-hvm.cfg <<'GUEST'
name = "openrt64-hvm-probe"
type = "hvm"
pool = "OpenRT64"
cpus = "2"
vcpus = 1
memory = 64
disk = [ "/tmp/hvm-probe.img,raw,hda,rw" ]
boot = "c"
vif = []
vnc = 0
sdl = 0
nographic = 1
serial = "file:/tmp/openrt64-hvm.serial"
GUEST
xl create /tmp/openrt64-hvm.cfg
for second in 1 2 3 4 5 6 7 8 9 10; do
    if grep -qs '^VMX=0' /tmp/openrt64-hvm.serial; then break; fi
    sleep 1
done
cat /tmp/openrt64-hvm.serial
grep -q '^VMX=0' /tmp/openrt64-hvm.serial
xl list
xl vcpu-list openrt64-hvm-probe
xl list openrt64-hvm-probe | awk 'NR==2 && $4==1 && $5 ~ /^[r-][b-]----$/ {ok=1} END {exit !ok}'
xl vcpu-list openrt64-hvm-probe | awk 'NR==2 && $3==0 && $7==2 {ok=1} END {exit !ok}'
xl destroy openrt64-hvm-probe
if [ -r /mnt/lab/zephyr.iso ]; then
    cp /mnt/lab/zephyr.iso /tmp/openrt64-zephyr.iso
    cat >/tmp/openrt64-zephyr.cfg <<'ZEPHYR'
name = "openrt64-zephyr"
type = "hvm"
pool = "OpenRT64"
cpus = "2"
vcpus = 1
memory = 64
disk = [ "format=raw,vdev=hdc,access=ro,devtype=cdrom,target=/tmp/openrt64-zephyr.iso" ]
boot = "d"
vif = []
vnc = 0
sdl = 0
nographic = 1
serial = "file:/tmp/openrt64-zephyr.serial"
ZEPHYR
    xl create /tmp/openrt64-zephyr.cfg
    for second in 1 2 3 4 5 6 7 8 9 10; do
        if grep -qs '^OPENRT64 RESULT' /tmp/openrt64-zephyr.serial; then break; fi
        sleep 1
    done
    cat /tmp/openrt64-zephyr.serial
    xl destroy openrt64-zephyr
    if grep -q '^OPENRT64 RESULT PASS' /tmp/openrt64-zephyr.serial; then
        echo OPENRT64_XEN_ZEPHYR_PASS
    elif grep -q '^OPENRT64 RESULT FAIL' /tmp/openrt64-zephyr.serial; then
        echo OPENRT64_XEN_ZEPHYR_FAIL
    else
        echo OPENRT64_XEN_ZEPHYR_NO_RESULT
    fi
fi
if [ -r /mnt/lab/uefi.sh ]; then
    sh /mnt/lab/uefi.sh
fi
echo OPENRT64_XEN_HVM_PASS
poweroff
