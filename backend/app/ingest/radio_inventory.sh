# Read only while parked. No raw dumps, addresses, device names, fingerprints or SSIDs
# leave the receiver. A missing trailer invalidates the entire sample.
parked() {
    [ ! -e /data/local/tmp/.dashcam_analyser_radios ] &&
    [ ! -e /data/local/tmp/dashcam_wifi_startup/lease ] &&
    [ "$(timeout 1 settings get global acc_status 2>/dev/null)" = 0 ]
}
parked || exit 0
echo inventory_v1
{
    getprop ro.build.version.release
    getprop ro.build.version.sdk
    getprop ro.build.version.security_patch
    getprop ro.vendor.build.security_patch
    uname -r
    getprop ro.build.display.id
    getprop vendor.wlan.driver.version
    getprop vendor.wlan.firmware.version
    getprop ro.vendor.wcn.gpschip
} 2>/dev/null | awk '
NR==1 && /^[0-9][0-9]?([.][0-9])?$/ {print "android", $0}
NR==2 && /^[0-9][0-9]?$/ {print "sdk", $0}
(NR==3 || NR==4) && length==10 && /^[0-9]+-[0-9]+-[0-9]+$/ {print (NR==3?"patch":"vendor_patch"), $0}
NR==5 && match($0,/^[0-9]+[.][0-9]+[.][0-9]+(rc[0-9]*)?/) {print "kernel", substr($0,1,RLENGTH)}
NR==6 && /^QC_Q30_[A-Za-z0-9_]+_user_[0-9]+$/ {sub(/^.*_user_/,""); if(length==10)print "build", $0}
NR==7 && /^[0-9]+[.][0-9]+[.][0-9]+(rc[0-9]*)?$/ && length<=24 {print "driver", $0}
NR==8 && /^[0-9]+$/ && length<=12 {print "firmware", $0}
NR==9 && /^marlin3(lite)?-Integ$/ {print "chip", $0}'

# Only the controller local_version_information section, never remote versions.
{ dumpsys -t 2 bluetooth_manager 2>/dev/null && echo __bt_done; } | awk '
/^DUMP TIMEOUT/ {failed=1}
/^__bt_done$/ {done=1}
/^[ \t]*state: (ON|OFF)$/ && !state {state=$2}
/^ *Bluetooth crashed [0-9]+ times?$/ {crashes=$3}
/^[ \t]*hci_controller_dumpsys_data:? *[{]$/ {controller=1;next}
controller && /^[ \t]*local_version_information:? *[{]$/ {inside=1;next}
/^[ \t]*[}]/ {if(inside)inside=0;else controller=0}
inside && NF==2 {
    if ($1=="hci_version:" && $2~/^"V_[0-9]_[0-9]",?$/) hci=substr($2,4,1) "." substr($2,6,1)
    if ($1=="lmp_version:" && $2~/^"V_[0-9]_[0-9]",?$/) lmp=substr($2,4,1) "." substr($2,6,1)
    sub(/,$/,"",$2)
    if ($2~/^[0-9]+$/ && length($2)<=5) {
        if ($1=="hci_revision:") rev=$2
        if ($1=="manufacturer_name:") maker=$2
        if ($1=="lmp_subversion:") subver=$2
    }
}
END {
    if (!done || failed) exit
    if (state) print "bluetooth",state
    if (length(crashes)) print "bt_crashes",crashes
    if (hci) print "hci",hci
    if (lmp) print "lmp",lmp
    if (length(rev)) print "revision",rev
    if (length(maker)) print "manufacturer",maker
    if (length(subver)) print "subversion",subver
}'
{ dumpsys -t 2 wifi 2>/dev/null && echo __wifi_done; } | awk '
/^DUMP TIMEOUT/ {failed=1}
/^__wifi_done$/ {done=1}
/^[ \t]*mDriverCountryCode: [A-Z][A-Z]$/ {if (country && country!=$2) conflict=1;country=$2}
/^[ \t]*mSoftApCountryCode: [A-Z][A-Z]$/ {if (apcode && apcode!=$2) apconflict=1;apcode=$2}
/^[ \t]*mWifiLogProto[.]num(Hal|Hostapd|Supplicant|Wificond)Crashes=[0-9]+$/ {
    split($0,a,"=")
    if (a[1]~/numHalCrashes$/) hal=a[2]
    if (a[1]~/numHostapdCrashes$/) ap=a[2]
    if (a[1]~/numSupplicantCrashes$/) supp=a[2]
    if (a[1]~/numWificondCrashes$/) cond=a[2]
}
END {
    if (!done || failed) exit
    if (country && !conflict) print "country",country
    if (apcode && !apconflict) print "ap_country",apcode
    if (length(hal)) print "hal_crashes",hal
    if (length(ap)) print "ap_crashes",ap
    if (length(supp)) print "supplicant_crashes",supp
    if (length(cond)) print "wificond_crashes",cond
}'
parked || exit 0
echo complete
