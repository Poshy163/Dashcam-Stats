"""Compact, allowlisted observations from the optional 0.3.40+ rotating journals.

The shell checks precede transfer. Independently validate the compact wire format here.
Use the existing (source, time, kind) key, so reading both copies after rotation or
re-reading an earlier parked visit never increments a count. For journal observations
duration_ms stores elapsed time since that observation's own ignition anchor.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any

CHECK_PATTERN = re.compile(
    r"check_(early|plan|late|stalled|silent)_(ready|requested|handshake|progress|lease|stalled|"
    r"recent|activity|peer_busy|peer|projection|foreground|bluetooth|backup|ignition|"
    r"decoder|identity|gate|phone|clock|unknown)"
)
_FLAGS = frozenset(
    [
        "saved_missing",
        "saved_invalid",
        "saved_conflict",
        "saved_present",
        "enrolled",
        "iap",
        "iap_active",
        "closed",
        "no_lease",
        "lease",
        "progress",
        "decoder",
        "projection",
        "recent",
        "ambiguous",
        "renewed",
        "expired",
        "watchdog",
        "long_wait",
        "no_iap",
        "timeout",
        "clock",
        "no_video",
        "no_progress",
        "no_anchor",
        "disabled",
        "foreground",
        "unknown",
        "no_identity",
        "backup",
        "phone",
        "activity",
        "off",
        "idle",
        "busy",
        "minute_wait",
        "discovery",
        "discovery_unknown",
        "link_changing",
        "defer_cycle",
        "rfcomm",
        "handoff_wait",
    ]
)
_OFFSET = re.compile(r"(iap|lease|closed|due)_s=(0|[1-9][0-9]{0,2})")
_PROJECTION = re.compile(
    r"projection ([0-9]{13}) ([0-9]{1,13}) (-1|[0-9]{1,10}) (SERVICE_START|ACC|FLAG|CHECKPOINT) "
    r"(0|1|unknown) (0|1|unknown) (-|[0-9]{1,13}) (-|35|75|110|150|210) "
    r"(-|(?:35|75|110|150|210)(?:,(?:35|75|110|150|210)){0,4})"
)
_WATCH = re.compile(
    r"watch ([0-9]{13}) ([0-9]{13}) ([0-9]{1,6}) ([a-z]+) ([a-z_]+) ([a-z0-9_,=-]{1,192})"
)


def _signals(evidence: str) -> list[str] | None:
    if evidence == "-":
        return []
    tokens = evidence.split(",")
    if len(tokens) > 24 or len({s.split("=")[0] for s in tokens}) != len(tokens):
        return None
    for token in tokens:
        if token not in _FLAGS:
            offset = _OFFSET.fullmatch(token)
            if not offset or int(offset[2]) > 240:
                return None
    return tokens


def journal_rows(lines: list[str], parked: datetime) -> list[dict[str, Any]]:
    rows: dict[tuple[int, str], int] = {}
    # An app restart, unknown ACC, clock step or reboot invalidates the current chain.
    # Only the first actual ON sample can start one. Skip an unanchored rotated tail.
    anchor: tuple[int, int, int] | None = None
    previous = -1
    for line in lines:
        if match := _WATCH.fullmatch(line):
            wall, wake, age = map(int, match.group(1, 2, 3))
            stage, reason, evidence = match.group(4, 5, 6)
            if age > 240_000 or abs(wall - wake - age) > 2_000:
                continue
            if (stage, reason) == ("watch", "on") and age <= 5_000:
                rows[wall, "watch_on"] = age
            elif CHECK_PATTERN.fullmatch(f"check_{stage}_{reason}"):
                signals = _signals(evidence)
                if signals is None:
                    continue
                rows[wall, f"probe_{stage}_{reason}"] = age
                for signal in signals:
                    rows[wall, f"signal_{signal}"] = age
        elif line.startswith("projection "):
            sample = _PROJECTION.fullmatch(line)
            if (
                sample is None
                or sample[4] == "SERVICE_START"
                or sample[5] != "1"
                or sample[7] == "-"
            ):
                anchor = None
                continue
            wall, elapsed, boot, age = map(int, sample.group(1, 2, 3, 7))
            if boot < 0 or age > elapsed or age > 220_000:
                anchor = None
                continue
            if sample[4] == "ACC" and age <= 7_500:
                anchor = boot, elapsed - age, wall - age
                previous = -1
            if (
                anchor is None
                or boot != anchor[0]
                or elapsed < previous
                or elapsed - age != anchor[1]
                or abs(wall - age - anchor[2]) > 2_000
            ):
                anchor = None
                continue
            previous = elapsed
            checkpoint, missed = sample.group(8, 9)
            if checkpoint != "-" and not 0 <= age - int(checkpoint) * 1_000 <= 7_500:
                continue
            kind = f"projection_{sample[6]}"
            if checkpoint != "-":
                kind += f"_{checkpoint}"
            rows[wall, kind] = age
            if missed != "-":
                for slot in missed.split(","):
                    if age > int(slot) * 1_000 + 7_500:
                        rows[wall, f"missed_{slot}"] = age

    lower = parked - timedelta(days=7)
    upper = parked + timedelta(seconds=1)
    observations = []
    for (wall, kind), age in rows.items():
        when = datetime.fromtimestamp(wall // 1000, UTC) + timedelta(milliseconds=wall % 1000)
        if lower <= when <= upper:
            observations.append({"kind": kind, "occurred_at": when, "duration_ms": age})
    return observations
