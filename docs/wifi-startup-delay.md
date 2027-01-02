# Ignition-on Wi-Fi joining delay

Companion 0.3.2 includes a shell entry point that pauses Wi-Fi station auto-joining for
30 seconds on an observed ignition off-to-on transition. It disconnects any station
association that won the wake-up race, without changing Wi-Fi power, Bluetooth,
the CarPlay hotspot, saved networks, credentials or hotspot channel settings.

Normal joining resumes after 30 seconds, or earlier when ignition becomes off or
unreadable. Remaining ignition-on does not retrigger the hold. Attaching a controller
mid-drive does not create a synthetic ignition edge. This is an experiment to reduce
home-network competition during CarPlay startup, not a guarantee of 5 GHz or smooth
CarPlay. A connection may briefly form before the 250 ms ignition poll catches wake-up.

## Device lifecycle and recovery

The helper runs as the existing ADB shell UID. The normal Android application does not
have the required Wi-Fi privilege. The tested firmware exposes the three-argument
`IWifiManager.allowAutojoinGlobal` API and a separate station `disconnect` method.
Ignition is read through the same external Settings provider used by Android's shell
`settings get`, without repeatedly spawning a command.

The controller takes no wake lock and is intended to remain suspended through normal
head-unit sleep. Full reboot or firmware termination can remove it. After that, the
server re-arms an opted-in unit once it is reachable and positively ignition-off; it
cannot prevent the first association after a cold boot. Real ignition/sleep/wake and
CarPlay performance still require a subsequent drive to validate.

Before blocking joining, the controller verifies that autojoin was enabled and starts
an independent recovery process. That process must acknowledge a bounded lease before
the block is applied. A monotonic deadline includes time asleep. The recovery process
restores joining even if the main controller is killed. Leases include the boot identity;
stale pre-reboot leases cannot override a subsequent user setting. File locks serialize lease
restoration and prevent duplicate watchers. An already-disabled autojoin setting is
left alone. Only a lease created by this helper authorizes a restoration.

## Explicit installation and opt-in

The private on-unit directory is `/data/local/tmp/dashcam_wifi_startup`, mode 0700.
Its `enabled` marker opts in this particular unit. The server never creates that marker
on a discovered unit. Install the signed companion APK first, then while parked:

```sh
mkdir -p /data/local/tmp/dashcam_wifi_startup
chmod 700 /data/local/tmp/dashcam_wifi_startup
touch /data/local/tmp/dashcam_wifi_startup/enabled
```

The server's `wifi_startup.arm` copies the installed companion APK privately and starts
`com.dashcamstats.obdlogger.WifiStartupGuard watch` with `app_process` in a detached
session. An existing watcher or outstanding recovery lease is left untouched.
The installed APK must contain this class. Helper updates take effect when re-armed
after the old watcher exits; ordinary server presence checks do not restart it.

To disable, remove only the opt-in marker. The watcher exits and restores an owned
hold; the recovery process also notices marker removal:

```sh
rm -f /data/local/tmp/dashcam_wifi_startup/enabled
```

Do not remove `guard.apk` or lease state while recovery is outstanding. Verify
`autojoin=true` and `hold=false` before removing remaining helper files.

## Evidence

### Wireless CarPlay reconnect on the Q30

Companion 0.3.30 adds an optional phone-specific retry to the existing ignition
watcher. On the 21 November return trip, ZLink's Bluetooth socket to the paired
iPhone closed before the phone received its hotspot address. ZLink was still
waiting five minutes later. On the outward trip the iPhone already had an
address when the socket closed, and video started within a second.

On an observed ignition start, the watcher checks once after 35 seconds. It uses
the existing ZLink and hotspot records to match the order of events and allows
at least 20 seconds after the phone receives its address for CarPlay to start.
Recovery requires the stock ZLink main screen, a disconnected CarPlay status,
and an idle decoder. The Bluetooth helper checks the same bonded smartphone,
hands-free call state and media playback before asking Android to disconnect
and reconnect that phone's profiles. A backup or ignition-off cancels eligibility.
The existing Bluetooth pairing is preserved. The single event
`zlink_phone_reconnect_requested` records that Android accepted the reconnect
request. A new ZLink video session confirms that projection actually recovered.

To enable on this Q30, install the signed update while parked and enable the
retry in the opted-in watcher's private directory:

```sh
touch /data/local/tmp/dashcam_wifi_startup/zlink_reconnect_enabled
```

The running watcher uses its original private APK until it exits. During a
parked update, verify ignition is off and there is no outstanding autojoin
lease, temporarily remove the ordinary `enabled` marker, wait for the watcher
to exit, then restore that marker so the server can re-arm it. Verify that
`guard.apk` matches the installed companion and that `watch.pid` belongs to
the new watcher. Removing only `zlink_reconnect_enabled` disables the phone
retry independently of the Wi-Fi joining delay.

Companion 0.3.32 also handles a saved iPhone that joins the CarPlay hotspot but
never starts the Bluetooth iAP handshake. The watcher checks the existing DHCP
record during startup and waits at least 90 seconds from the phone's lease before
acting. ZLink must still be on its connection screen with no handshake or video.
The early and late checks share one attempt per observed ignition. A call, audio
playback, a different phone or a backup keeps the late check from acting.

Enroll the two addresses of the known phone once while parked, after a successful
wireless CarPlay drive and after re-arming the updated watcher:

```sh
python tools/enroll_carplay_phone.py --serial <connected-dashcam-serial>
```

Enrollment matches the saved hotspot peer, ZLink's Bluetooth handoff and the
completed video decoder from that drive. It stores the pair in the private guard
directory and prints only the result. Use `--check-only` to test the evidence.
Repeat enrollment after replacing the paired phone or changing its Wi-Fi identity.
An unverified phone gets no late retry.

### Recovery after repeated Bluetooth socket failures

Companion 0.3.38 checks at 92, 150 and 210 seconds after a witnessed
ignition-on edge. On both 1 January drives ZLink announced the enrolled iPhone's
Apple accessory service, then exhausted its RFCOMM retries. The 35-second check
needed a socket close before the phone joined Wi-Fi. The 70-second planner had
already seen the service announcement and could no longer assume a missing
handshake. The new checks address this separate failure.

Each probe requires the current ZLink process and power-on record, an unambiguous
enrolled phone, a stable hotspot lease for at least 20 seconds, and four numbered
retries on one thread followed by a final Bluetooth connect exception. Overlapping
retry sequences must finish. A fresh attempt clears the previous failure.
If a new service announcement interrupts a retry sequence, the watcher skips
this recovery for the rest of that ignition cycle.
The last failure must be 15–90 seconds old and follow the phone's latest lease.
Socket closure, image data, an active or completed decoder, a changed main screen
or projection status can veto recovery. The phone helper verifies the evidence
again after binding Android's Bluetooth profiles, including idle audio, no call and
the same link state. An already disconnected phone needs only a connection request.

All paths share one claim per ignition. An accepted action prevents further
attempts. An unsafe or incomplete probe can defer to the next scheduled check.
The watcher drops ownership after 235 seconds, on ignition loss or on an
observation gap longer than five seconds. It never toggles the whole Bluetooth
adapter for CarPlay. The existing enrollment and opt-in markers remain valid.

Use the fixed `zlink_check_{early,plan,late,stalled}_*` events in the watcher's
`events.log` to distinguish a rejected probe from an accepted request. For
example, `zlink_check_stalled_recent` means the retry burst just ended,
`zlink_check_stalled_peer_busy` covers busy or uncertain phone profiles and
`zlink_check_stalled_requested` records an accepted request. The original
`zlink_phone_waiting_connect_requested` and `zlink_phone_waiting_cycle_requested`
tags are retained for the parked collector. Verify recovery against subsequent
decoder or image observations. The January tests replay recorded timings with
synthetic peer identifiers and simulated Bluetooth actions.

The Wireless CarPlay panel on an OBD drive shows available timings for hotspot
readiness, the enrolled phone's lease and first handshake attempt, any helper request, and
ZLink video. The server reads existing Android histories during a parked visit.
The collector sends milestone times, check outcomes and decoder durations without
phone addresses. When the watcher reports a planned deadline, the panel shows it
separately from an actual phone request. Earlier watchers can report a plan without
a deadline. A missing observation leaves that milestone unknown.

Android records codec metrics when a decoder closes. After an early parked read,
the server allows one further read at 45 seconds after ignition-off, subject to
the usual parked and transfer checks. Repeated observations share the existing
source, time and event key. A decoder released during that short shutdown interval
can confirm video for the drive. A session that crossed a later ignition or an
unverified interval stays unassigned. Decoder start is estimated from the completed
session and does not measure when the first frame appeared on the display.

### Wi-Fi guard diagnostics

`events.log` and one rotation each retain about 32 KiB of fixed-vocabulary events.
`WifiStartupGuard` also emits to logcat and is in the server's default tag allow-list.
No network names, keys, MAC addresses, network IDs or raw exception messages are logged.

```sh
CLASSPATH=/data/local/tmp/dashcam_wifi_startup/guard.apk \
  app_process /system/bin com.dashcamstats.obdlogger.WifiStartupGuard status
```

This reports autojoin, opt-in, outstanding hold and the current ignition reading.
`test-parked` exercises the same 30-second hold and recovery without changing ignition;
it refuses unless ignition is positively off. It must not run alongside the watcher.

Local validation: 129 Android unit tests, release lint and APK assembly passed;
180 focused server ingest, radio and diagnostic tests passed. The live parked tests
verified automatic restoration at the 30-second deadline, including after killing the
controller eight seconds into the hold. During that test the station interface was down
and the hotspot remained up; recording stayed enabled. Actual next-drive ignition
detection, survival through firmware sleep and CarPlay performance remain unverified.
