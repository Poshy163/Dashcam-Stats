# Read Android's existing histories only when parked. No phone or logger controls.
[ "$(settings get global acc_status 2>/dev/null)" = 0 ] || exit 0
printf 'clock %s %s\n' "$(date +%s)" "$(getprop persist.sys.timezone)"
wifi=$(getprop persist.zlink.carplay.mac | tr 'a-f' 'A-F')
valid_peer() {
    printf '%s\n' "$1" | awk -F: '
    NF==6 && length($0)==17 && $0!="00:00:00:00:00:00" && $0!="FF:FF:FF:FF:FF:FF" {
        for(i=1;i<=6;i++) if($i !~ /^[0-9A-F][0-9A-F]$/) exit 1
        ok=1
    } END {if(!ok || NR!=1)exit 1}'
}
root=/data/local/tmp/dashcam_wifi_startup
# Read the previous file first so a boot or wake spanning rotation keeps its anchor.
# Never transport a whole log line. Reconstruct only numeric and closed-vocabulary fields.
read_journal() {
    for file in "$@"; do
        [ -f "$file" ] && [ ! -L "$file" ] || continue
        tail -c 32768 "$file" 2>/dev/null
        printf '\n'
    done
}
if [ ! -L "$root" ]; then
    read_journal "$root/zlink.previous.log" "$root/zlink.log" |
    awk '
        NF==6 && length($0)<=384 && length($1)==13 && $1~/^[0-9]+$/ &&
          $2~/^wake_ms=[0-9]+$/ && length($2)==21 && $3~/^age_ms=[0-9]+$/ && length($3)<=13 &&
          $4~/^stage=(watch|early|plan|late|stalled|silent)$/ &&
          $5~/^reason=(on|ready|requested|handshake|progress|lease|stalled|recent|activity|peer_busy|peer|projection|foreground|bluetooth|backup|ignition|decoder|identity|gate|phone|clock|unknown)$/ &&
          $6~/^evidence=/ && length($6)<=201 {
            list=substr($6,10)
            if (list!="-") {
                n=split(list,tokens,","); valid=n>0 && n<=24
                for(i=1;i<=n;i++) {
                    token=tokens[i]
                    if (token~/^(iap|lease|closed|due)_s=(0|[1-9][0-9]?[0-9]?)$/) {
                        split(token,offset,"=")
                        if (offset[2]+0<=240) continue
                    }
                    if (token!~/^(saved_missing|saved_invalid|saved_conflict|saved_present|enrolled|iap|iap_active|closed|no_lease|lease|progress|decoder|projection|recent|ambiguous|renewed|expired|watchdog|long_wait|no_iap|timeout|clock|no_video|no_progress|no_anchor|disabled|foreground|unknown|no_identity|backup|phone|activity|off|idle|busy|minute_wait|discovery|discovery_unknown|link_changing|defer_cycle|rfcomm|handoff_wait)$/) valid=0
                }
                if (!valid) next
            }
            print "watch", $1, substr($2,9), substr($3,8), substr($4,7), substr($5,8), list
        }
    ' | tail -n 192
fi
app=/sdcard/Android/data/com.dashcamstats.obdlogger/files/obd
if [ ! -L "$app" ]; then
    read_journal "$app/carplay-projection.previous.log" "$app/carplay-projection.log" |
    awk '
        NF==9 && length($0)<=240 && length($1)==21 && $1~/^wall_ms=[0-9]+$/ &&
          $2~/^elapsed_ms=[0-9]+$/ && length($2)<=24 &&
          $3~/^boot=(-1|[0-9]+)$/ && length($3)<=15 &&
          $4~/^event=(SERVICE_START|ACC|FLAG|CHECKPOINT)$/ &&
          $5~/^acc=(1|0|unknown)$/ && $6~/^projection_flag=(1|0|unknown)$/ &&
          $7~/^age_ms=(-|[0-9]+)$/ && length($7)<=20 &&
          $8~/^checkpoint_s=(-|35|75|110|150|210)$/ &&
          $9~/^missed_s=(-|(35|75|110|150|210)(,(35|75|110|150|210))*)$/ && length($9)<=29 {
            print "projection", substr($1,9), substr($2,12), substr($3,6), substr($4,7),
                  substr($5,5), substr($6,17), substr($7,8), substr($8,14), substr($9,10)
        }
    ' | tail -n 256
fi
classic=
if [ ! -L "$root" ] && [ -f "$root/carplay_peer" ] && [ ! -L "$root/carplay_peer" ] &&
    awk 'END { exit !(NR==1 && NF==2 && $0==$1 " " $2) }' "$root/carplay_peer" &&
    IFS=' ' read -r enrolled enrolled_classic extra < "$root/carplay_peer" &&
    [ -z "$extra" ] && [ "$wifi" = "$enrolled" ] && valid_peer "$wifi" && valid_peer "$enrolled_classic"; then
    classic=$enrolled_classic
    { dumpsys -t 3 network_stack 2>/dev/null && echo __read_ok__; } |
    awk -v mac="$wifi" 'index($0,"[wlan2.DHCP.Repository] DHCPREQUEST assignedLease ") &&
        index($0,"created/renewed lease ") {
            stamp=substr($1,1,23)
            sub(/^.*created\/renewed lease /,"")
            if(index(toupper($0),"HWADDR: " mac ",") && stamp ~ /^[0-9:T.-]+$/)
                print "lease", stamp
        }
        /DUMP TIMEOUT/ {partial=1}
        /^__read_ok__$/ && !partial {print "network_complete"}' | tail -n 257
else
    # An unverified binding provides no per-phone network evidence. Leave
    # the collector eligible for its second parked read.
    echo identity_unavailable
fi
{ dumpsys -t 3 media.metrics 2>/dev/null && echo __read_ok__; } |
    awk '/^[[:space:]]*[0-9]+: \{codec, \([^)]*\), \(com\.zjinnova\.zlink, / {
        n=split($0,f,", "); encoder=""; mime=""; lifetime=""; samples=0
        for(i=4;i<=n;i++) {
            field=f[i]; sub(/^\(/,"",field); sub(/[)}]+$/,"",field)
            split(field,a,"=")
            if(a[1]=="android.media.mediacodec.encoder") encoder=a[2]
            if(a[1]=="android.media.mediacodec.mime") mime=a[2]
            if(a[1]=="android.media.mediacodec.lifetimeMs") lifetime=a[2]
            if(a[1]=="android.media.mediacodec.latency.n" && a[2]~/^[0-9]+$/) samples=a[2]+0
        }
        stamp=f[2]; gsub(/[()]/,"",stamp); gsub(/ /,"T",stamp)
        if(encoder=="0" && mime~/^video\// && lifetime~/^[0-9]+$/ && stamp~/^[0-9T:.-]+$/)
            print (samples>0 ? "video_output" : "decoder"), stamp, lifetime
    }
    /DUMP TIMEOUT/ {partial=1}
    /^Metrics gathering: enabled/ {enabled=1}
    /^TransactionLog:/ {footer=1}
    /^__read_ok__$/ && !partial && enabled && footer {print "metrics_complete"}' | tail -n 257
pid=$(pidof com.zjinnova.zlink 2>/dev/null)
case "$pid" in ''|*[!0-9]*) pid=0;; esac
{ timeout 3 logcat -d -b main -v epoch -s 'zj:E' 'WifiStartupGuard:E' 2>/dev/null && echo __read_ok__; } |
    awk -v pid="$pid" -v classic="$classic" '$1~/^[0-9]+\.[0-9]+$/ && $4=="E" && $6==":" {
        if($5=="zj" && classic!="" && $2==pid) {
            if(index($7,"[zjBtService]device:")==1) {
                saved=(toupper($7)=="[ZJBTSERVICE]DEVICE:" classic &&
                    $8=="uuid:00000000-deca-fade-deca-deafdecacafe")
                closed=0; socket_seen=0; announced=$1+0
                if(saved) print "iap", $1
                else if ($8=="uuid:00000000-deca-fade-deca-deafdecacafe") print "other_iap", $1
            } else if(index($0,"SystemEventsBroadcastReceiver ACTION_POWER_")) {
                saved=0
            } else if(saved && $1+0>=announced && $1+0-announced<=65.001) {
                # This catches a first socket event between scheduled watcher probes.
                # Never infer a failed drive or initiate recovery from the interval.
                eof=index($0,"bt socket closed, read return: -1")
                err=index($0,"java.io.IOException: read failed, socket might closed or timeout, read ret: -1")
                if(!socket_seen && (eof || err)) {
                    socket_seen=1
                    ms=int((($1+0)-announced)*1000+0.5)
                    if(ms>=55000 && ms<=65000) print (eof?"minute_eof":"minute_error"), $1, ms
                }
                if($1+0-announced<=15) {
                    if(eof) closed=1
                    else if(closed && index($0,"updateStates:CP")) {
                        print "phone_handoff", $1; saved=0
                    }
                }
            }
        }
        if($5=="WifiStartupGuard") {
            if($7=="hold_sample" && $8=="ap_up=true") print "hotspot", $1
            if(NF!=7) next
            if($7=="zlink_phone_reconnect_requested") print "early_retry", $1
            if($7=="zlink_phone_waiting_connect_requested") print "waiting_connect", $1
            if($7=="zlink_phone_waiting_cycle_requested") print "waiting_cycle", $1
        }
    }
    /^__read_ok__$/ {print "log_complete"}' | tail -n 257
# Logcat rotates quickly. Keep the guard's own bounded, rotated event trail as well.
# Only pass known action tags, check outcomes and timestamps through ADB.
if [ ! -L "$root" ]; then
    for file in "$root/events.previous.log" "$root/events.log"; do
        [ -f "$file" ] && [ ! -L "$file" ] || continue
        tail -c 65536 "$file" 2>/dev/null
    done | awk 'length($1)==13 && $1~/^[0-9]+$/ {
        stamp=substr($1,1,10) "." substr($1,11)
        if (NF==3 && $2=="zlink_late_due" && length($3)==10 && $3~/^[0-9]+$/)
            print "late_due", stamp, $3
        if (NF!=2) next
        if ($2=="zlink_phone_reconnect_requested") print "early_retry", stamp
        if ($2=="zlink_phone_waiting_connect_requested") print "waiting_connect", stamp
        if ($2=="zlink_phone_waiting_cycle_requested") print "waiting_cycle", stamp
        if ($2~/^zlink_check_(early|plan|late|stalled)_(ready|requested|handshake|progress|lease|stalled|recent|activity|peer_busy|peer|projection|foreground|bluetooth|backup|ignition|decoder|identity|gate|phone|clock|unknown)$/)
            print substr($2,7), stamp
    }' | tail -n 128
fi
[ "$(settings get global acc_status 2>/dev/null)" = 0 ] || exit 0
echo done
