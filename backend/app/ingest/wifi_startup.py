"""Verify the opt-in ignition watcher on a positively parked Q30.

A PID is never a kill target. A running old guard is left on its original APK until
an explicit parked upgrade. The app UID cannot supply this shell-UID service.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime
from typing import Any

from app.core.logging import get_logger
from app.ingest import adb, radio_inventory
from app.ingest.status import get_status

log = get_logger(__name__)
ROOT = "/data/local/tmp/dashcam_wifi_startup"
CLASS = "com.dashcamstats.obdlogger.WifiStartupGuard"
ARM_INTERVAL_S = 60.0
_last: dict[str, float] = {}
_tasks: set[asyncio.Task[bool]] = set()
_snapshot: dict[str, Any] | None = None
_observed_at = 0.0


def watcher_status() -> dict[str, Any]:
    """Return only checked, anonymous facts. Do not persist a boot ID or remote PID."""
    if _snapshot is None:
        return {
            "state": "unavailable",
            "version_code": None,
            "watcher_version_code": None,
            "age_seconds": None,
            "checked_at": None,
        }
    value = _snapshot.copy()
    elapsed = time.monotonic() - _observed_at
    status = get_status()
    if value["state"] in {"verified", "degraded", "pending", "mismatch"} and (
        elapsed > 2 * ARM_INTERVAL_S
        or not status.unit_online
        or status.ignition_state != "off"
        or status.online_for() < elapsed
    ):
        value["state"] = "stale"
    return value


def arm_command() -> str:
    # A single bounded control request. No addresses, paths supplied by the API,
    # or process output are evaluated as shell syntax. Only return the verdict,
    # package version codes and age. Compare digests and boot IDs on the unit.
    return r"""root=@ROOT@
class=@CLASS@
pkg=com.dashcamstats.obdlogger
umask 077
version=-
report() {
    printf '%s %s %s %s\n' "$1" "$version" "${2:--}" "${3:--}"
    exit 0
}
opted_in() {
    [ -d "$root" ] && [ ! -L "$root" ] && [ -f "$root/enabled" ] && [ ! -L "$root/enabled" ]
}
parked() {
    [ "$(settings get global acc_status 2>/dev/null)" = 0 ]
}
running() {
    [ -f "$root/watch.pid" ] && [ ! -L "$root/watch.pid" ] || return 1
    pid=$(head -c 16 "$root/watch.pid" 2>/dev/null)
    case "$pid" in ''|0*|*[!0-9]*) return 1 ;; esac
    [ -r "/proc/$pid/cmdline" ] || return 1
    tr '\000' '\n' < "/proc/$pid/cmdline" |
        awk -v cls="$class" '$0==cls { command=NR } command && NR==command+1 && $0=="watch" { found=1 }
            END { exit !found }'
}
old_lease() {
    # Only 0.3.41+ can reconcile an old boot under watch.lock AND lease.lock.
    # No shell cleanup or radio writes. A current/uncertain lease always wins.
    [ "$version" != - ] && [ "$version" -ge 54 ] || return 1
    [ -f "$root/lease" ] && [ ! -L "$root/lease" ] || return 1
    awk -v boot="$boot" '
        function uuid(s,parts) {
            return length(s)==36 && s!="00000000-0000-0000-0000-000000000000" &&
                s !~ /[^0-9a-f-]/ && split(s,parts,"-")==5 && length(parts[1])==8 &&
                length(parts[2])==4 && length(parts[3])==4 && length(parts[4])==4 &&
                length(parts[5])==12
        }
        NR==1 && NF==3 && $0==$1 " " $2 " " $3 && uuid(boot) && uuid($1) && uuid($3) &&
            $2 ~ /^[1-9][0-9]*$/ && length($2)<=16 && $3!=boot {old=1}
        END {exit !(NR==1 && old)}
    ' "$root/lease" 2>/dev/null
}
base_path() {
    pm path "$pkg" 2>/dev/null | sed -n 's/^package://p' | head -1
}
digest() {
    sha256sum "$1" 2>/dev/null | awk 'length($1)==64 && $1 ~ /^[a-f0-9]+$/ {print $1}'
}
opted_in || report disabled
parked || report blocked
boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
case "$boot" in
    *[!0-9a-f-]*|00000000-0000-0000-0000-000000000000) boot=- ;;
    ????????-????-????-????-????????????) ;;
    *) boot=- ;;
esac
apk=$(base_path)
case "$apk" in /data/app/*/base.apk) ;; *) report unavailable ;; esac
code=$(pm list packages --show-versioncode "$pkg" 2>/dev/null |
    awk -v pkg="$pkg" '$1=="package:" pkg && $2 ~ /^versionCode:[1-9][0-9]*$/ {print substr($2,13)}')
case "$code" in ''|0*|*[!0-9]*) ;; *) [ "${#code}" -le 9 ] && version=$code ;; esac
installed=$(digest "$apk")
[ -n "$installed" ] || report unavailable
[ ! -L "$root/guard.apk" ] && [ ! -L "$root/watch.pid" ] || report blocked
if ! running; then
    if [ -e "$root/lease" ] || [ -L "$root/lease" ]; then
        old_lease || report pending
    fi
    opted_in && parked || report blocked
    tmp=$(mktemp "$root/.guard.XXXXXX") || report unavailable
    trap 'rm -f "$tmp"' EXIT
    cp "$apk" "$tmp" && chmod 600 "$tmp" && [ "$(digest "$tmp")" = "$installed" ] || report unavailable
    [ "$(base_path)" = "$apk" ] && opted_in && parked || report blocked
    if ! running; then
        if [ -e "$root/lease" ] || [ -L "$root/lease" ]; then
            old_lease || report pending
        fi
        opted_in && parked || report blocked
        mv "$tmp" "$root/guard.apk" || report unavailable
        setsid env CLASSPATH="$root/guard.apk" app_process /system/bin "$class" watch </dev/null >/dev/null 2>&1 &
        i=0
        while [ "$i" -lt 12 ]; do
            sleep .25
            if running && { [ "$version" = - ] || [ "$version" -lt 54 ] ||
                    { [ -f "$root/watch.heartbeat" ] && [ ! -L "$root/watch.heartbeat" ] &&
                       head -c 256 "$root/watch.heartbeat" | grep -Fq "v1 $pid $boot "; }; }; then
                break
            fi
            i=$((i+1))
        done
    fi
fi
running || report unverified
expected=$pid
[ ! -L "$root/guard.apk" ] && [ -f "$root/guard.apk" ] || report unverified
copy=$(digest "$root/guard.apk")
[ -n "$copy" ] || report unverified
[ "$(base_path)" = "$apk" ] && opted_in && parked || report blocked
running && [ "$pid" = "$expected" ] || report unverified
if [ ! -f "$root/watch.heartbeat" ] || [ -L "$root/watch.heartbeat" ]; then
    [ "$copy" = "$installed" ] || report mismatch
    # Older builds have no independent liveness record.
    report unverified
fi
heartbeat=$(head -c 256 "$root/watch.heartbeat" 2>/dev/null)
uptime=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)
printf '%s\n' "$heartbeat" | awk -v installed="$installed" -v copied="$copy" -v version="$version" \
    -v pid="$expected" -v boot="$boot" -v now="$uptime" '
    NR==1 && NF==7 && $0==$1 " " $2 " " $3 " " $4 " " $5 " " $6 " " $7 &&
        $1=="v1" && $2 ~ /^[1-9][0-9]*$/ && $2==pid && length(boot)==36 && $3==boot &&
        $4 ~ /^[1-9][0-9]*$/ && length($4)<=9 && $5 ~ /^[0-9]+$/ && length($5)<=16 &&
        $6 ~ /^[a-f0-9]+$/ && length($6)==64 && $7 ~ /^(ok|pending|degraded)$/ &&
        now ~ /^[0-9]+\.[0-9]+$/ {
            age=now*1000-$5
            if (age < -10) next
            state=$7=="ok" ? "verified" : $7
            if (age>45000) state="stale"
            if (version=="-") state="unverified"
            if ($6!=installed || copied!=installed || (version!="-" && $4!=version)) state="mismatch"
            code=$4; seconds=int(age/1000)
        }
    END {
        if (NR!=1 || !state) print "unverified",version,"-","-"
        else print state,version,code,seconds
    }'
""".replace("@ROOT@", ROOT).replace("@CLASS@", CLASS)


def _record(raw: str) -> bool:
    global _snapshot, _observed_at
    match = re.fullmatch(
        r"(verified|stale|mismatch|unverified|disabled|unavailable|pending|blocked|degraded)"
        r" (-|[1-9][0-9]{0,8}) (-|[1-9][0-9]{0,8}) (-|0|[1-9][0-9]{0,9})",
        raw.strip(),
    )
    if match:
        state = match[1]
        version, watcher, age = [None if x == "-" else int(x) for x in match.groups()[1:]]
        if state in {"verified", "degraded"}:
            if version is None or watcher is None or version < 54 or age is None:
                state = "unverified"
            elif version != watcher:
                state = "mismatch"
            elif age > 45:
                state = "stale"
    else:
        state, version, watcher, age = "unavailable", None, None, None
    _observed_at = time.monotonic()
    _snapshot = {
        "state": state,
        "version_code": version,
        "watcher_version_code": watcher,
        "age_seconds": age,
        "checked_at": datetime.now(UTC).isoformat(),
    }
    return state == "verified"


async def arm(address: str) -> bool:
    started = time.monotonic()
    if get_status().ignition_state != "off":
        return False
    try:
        result = await adb.shell(address, arm_command(), timeout=10.0)
    except (adb.AdbError, OSError, TimeoutError):
        log.warning("could not check the on-unit startup Wi-Fi guard")
        return _record("")
    status = get_status()
    if (
        status.ignition_state != "off"
        or not status.unit_online
        or status.online_for() < time.monotonic() - started
    ):
        return _record("blocked - - -")
    verified = _record(result)
    if not result.strip().startswith("blocked "):
        radio_inventory.on_unit_present(address)
    return verified


def on_unit_present(address: str) -> None:
    if get_status().ignition_state != "off":
        return
    now = time.monotonic()
    if now - _last.get(address, -ARM_INTERVAL_S) < ARM_INTERVAL_S:
        return
    _last[address] = now
    task = asyncio.create_task(arm(address), name="ingest-wifi-startup")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def shutdown() -> None:
    global _snapshot
    for task in list(_tasks):
        task.cancel()
    if _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
    _tasks.clear()
    _last.clear()
    _snapshot = None
    await radio_inventory.shutdown()
