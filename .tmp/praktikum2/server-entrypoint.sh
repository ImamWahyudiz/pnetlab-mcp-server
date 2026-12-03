#!/bin/sh
set -eu

mkdir -p /run/sshd /root/.ssh
ssh-keygen -A >/dev/null 2>&1 || true
/usr/sbin/sshd
socat TCP-LISTEN:80,reuseaddr,fork SYSTEM:/usr/local/bin/praktikum2-http &
iperf3 -s &

exec sleep infinity
