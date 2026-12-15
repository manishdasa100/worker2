#!/usr/bin/env bash
# Start slot N's executor container, or replace it with one running another image. Run it on
# the VM as a user who can run docker (README "Deploying"). Stop the consumer first, so that
# it drains the slot's job: a job the old container was running is delivered again.
#
#   deploy/run-executor.sh 1 <region>.ocir.io/<namespace>/codinglemons-executor:<commit>
#
# Slot N's executor container is executor-slotN, its jails run as host uid 6100N, and its
# socket is in /run/codinglemons/slotN (deploy/tmpfiles.conf). Its settings are in
# /etc/codinglemons/executor-slotN.env, which every deploy reads again and none changes.
# One KEY=value a line, comments on lines of their own:
#   SLOT_CPU                the hardware thread it is pinned to (VM runbook, section 5)
#   SPEED_BASELINE_MS       its timing self-test's speed baseline (section 6)
#   and any of TIMING_SPREAD_PERCENT, SPEED_BASELINE_PERCENT, DEDICATED_CORE_RATIO that the
#   VM's numbers set (section 6)
# An executor without SPEED_BASELINE_MS turns its drift check off without an error, so this
# refuses to start one, unless NO_SPEED_BASELINE=1: only to measure the baseline first.
set -euo pipefail
usage="usage: run-executor.sh <slot> <image>"
slot=${1:?$usage} image=${2:?$usage}
settings=/etc/codinglemons/executor-slot$slot.env
socket_dir=/run/codinglemons/slot$slot

cpu=$(sed -n 's/^SLOT_CPU=//p' "$settings")
[ -n "$cpu" ] || { echo "$settings sets no SLOT_CPU" >&2; exit 1; }
grep -q '^SPEED_BASELINE_MS=[1-9]' "$settings" || [ "${NO_SPEED_BASELINE:-}" = 1 ] || {
    echo "$settings sets no SPEED_BASELINE_MS (VM runbook, section 6)" >&2; exit 1; }
# Docker would make a missing one itself, root's and open to every user.
[ -d "$socket_dir" ] || { echo "$socket_dir is missing: install deploy/tmpfiles.conf" >&2; exit 1; }

docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
docker rm -f "executor-slot$slot" >/dev/null 2>&1 || true
# --memory: a backstop for the VM's Redis, with one slot. Past it Docker kills the whole
# executor container, not one jail, so it sits above the most a legitimate job takes: 1154 MiB
# for a CALIBRATE jail at its 1024 MB limit (dev box, 2026-12-09). The Seam A harness reads it
# from here, and tests/test_executor.py checks that such a jail fits under it.
# --log-driver=local: rotated, 100 MB at most, still read with docker logs.
docker run -d --name "executor-slot$slot" --restart=unless-stopped --runtime=runsc-executor \
    --network=none --cap-add=SYS_ADMIN --cpuset-cpus="$cpu" --memory=2g --memory-swap=2g \
    --log-driver=local --env-file "$settings" -e JAIL_UID=$((61000 + slot)) \
    -v "$socket_dir:/run/executor" "$image"
# Each image is about 2.2 GB: remove this repository's others, unless a container still uses one.
docker images --format '{{.Repository}}:{{.Tag}}' "${image%:*}" | grep -vxF "$image" | xargs -r docker rmi 2>/dev/null || true
