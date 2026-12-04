#!/bin/bash

set -u

PACKAGE_NAME="com.android.cts.verifier"
MAIN_ACTIVITY="com.android.cts.verifier/.CtsVerifierActivity"

CTS_DOWNLOAD_PAGE="https://source.android.com/docs/compatibility/cts/downloads"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CACHE_DIR="$SCRIPT_DIR/android-cts_verifier"
# One line per Android version: <version>|<CTS Verifier zip URL>
LINK_FILE="$SCRIPT_DIR/cts_verifier_links.conf"

usage() {
    echo "Usage: $0 <adb_device_serial> [CtsVerifier.apk]"
    echo "       $0 --list-links"
    echo "       $0 --set-link <android_version> [cts_verifier_zip_url]"
    echo
    echo "  If the APK is omitted, the CTS Verifier zip link saved for the device's"
    echo "  Android version is used. If no link is saved, you are asked to enter one"
    echo "  and it is saved to $(basename "$LINK_FILE")."
    echo "  Android version keys: 8.0 8.1 9.0 10 11 12 12.1 13 14 15 16 16.1 17 ..."
    echo "  Links: $CTS_DOWNLOAD_PAGE"
    echo
    echo "Example: $0 192.168.201.119:5555"
    echo "Example: $0 GZ2503088N180087 ./CtsVerifier.apk"
    echo "Example: $0 --set-link 10 https://dl.google.com/dl/android/cts/android-cts-verifier-10_r16-linux_x86-arm.zip"
    exit 1
}

log() {
    echo "[INFO] $*"
}

warn() {
    echo "[WARN] $*"
}

err() {
    echo "[ERROR] $*" >&2
}

get_link() {
    [ -f "$LINK_FILE" ] || return 0
    awk -F'|' -v k="$1" '$1==k {print $2}' "$LINK_FILE" | tail -n 1
}

save_link() {
    local version="$1"
    local url="$2"
    local tmp="$LINK_FILE.tmp"

    {
        [ -f "$LINK_FILE" ] && awk -F'|' -v k="$version" '$1!=k' "$LINK_FILE"
        echo "$version|$url"
    } | sort -t'|' -k1,1V > "$tmp" && mv "$tmp" "$LINK_FILE"
}

is_valid_link() {
    [[ "$1" =~ ^https?://[^[:space:]|]+\.zip$ ]]
}

# Ask the user for a link until a valid one (or empty = cancel) is entered
prompt_link() {
    local version="$1"
    local current="${2:-}"
    local url

    if [ ! -t 0 ]; then
        err "no terminal to enter a link. Run: $0 --set-link $version <url>"
        return 1
    fi

    echo "CTS Verifier zip link for Android $version (${CTS_DOWNLOAD_PAGE})" >&2
    [ -n "$current" ] && echo "  current: $current" >&2
    while true; do
        read -r -p "Enter link (empty to cancel): " url
        url="$(echo "$url" | tr -d '[:space:]')"
        if [ -z "$url" ]; then
            return 1
        fi
        if is_valid_link "$url"; then
            echo "$url"
            return 0
        fi
        echo "  invalid link: must be http(s)://...zip" >&2
    done
}

list_links() {
    if [ ! -s "$LINK_FILE" ]; then
        echo "No links saved yet ($LINK_FILE)"
        return 0
    fi
    awk -F'|' '{printf "  %-6s %s\n", $1, $2}' "$LINK_FILE"
}

set_link() {
    local version="$1"
    local url="${2:-}"
    local current

    current="$(get_link "$version")"
    if [ -z "$url" ]; then
        url="$(prompt_link "$version" "$current")" || { echo "Cancelled"; return 1; }
    elif ! is_valid_link "$url"; then
        err "invalid link: $url (must be http(s)://...zip)"
        return 1
    fi

    save_link "$version" "$url"
    if [ -n "$current" ]; then
        log "Android $version link updated: $current -> $url"
    else
        log "Android $version link saved: $url"
    fi
}

case "${1:-}" in
    --list-links)
        [ $# -eq 1 ] || usage
        list_links
        exit 0
        ;;
    --set-link)
        [ $# -ge 2 ] && [ $# -le 3 ] || usage
        set_link "$2" "${3:-}"
        exit $?
        ;;
    -h|--help|"")
        usage
        ;;
esac

if [ $# -gt 2 ]; then
    usage
fi

DEVICE="$1"
APK_PATH="${2:-}"
ADB=(adb -s "$DEVICE")

run_adb() {
    "${ADB[@]}" "$@"
    return $?
}

device_exists() {
    adb devices | awk 'NR>1 && $2 ~ /device|offline|unauthorized/ {print $1}' | grep -Fxq "$DEVICE"
}

device_ready() {
    adb devices | awk 'NR>1 && $2=="device" {print $1}' | grep -Fxq "$DEVICE"
}

connect_network_device() {
    # Serial like 192.168.201.119:5555 -> try adb connect
    if [[ "$DEVICE" == *:* ]]; then
        log "adb connect $DEVICE"
        adb connect "$DEVICE" >/dev/null 2>&1
        sleep 1
    fi
}

getprop() {
    run_adb shell getprop "$1" 2>/dev/null | tr -d '\r'
}

get_sdk_version() {
    getprop ro.build.version.sdk
}

# Map the device's SDK level to the CTS Verifier version name used on the
# downloads page (e.g. 32 -> 12.1, 36 + QPR -> 16.1).
get_cts_version_key() {
    local sdk="$1"
    local sdk_full minor
    case "$sdk" in
        26) echo "8.0" ;;
        27) echo "8.1" ;;
        28) echo "9.0" ;;
        29) echo "10" ;;
        30) echo "11" ;;
        31) echo "12" ;;
        32) echo "12.1" ;;
        33) echo "13" ;;
        34) echo "14" ;;
        35) echo "15" ;;
        36)
            # Android 16 QPR2+ reports ro.build.version.sdk_full like 36.1
            sdk_full="$(getprop ro.build.version.sdk_full)"
            minor="${sdk_full#*.}"
            if [[ "$sdk_full" == *.* ]] && [[ "$minor" =~ ^[0-9]+$ ]] && [ "$minor" -ge 1 ]; then
                echo "16.1"
            else
                echo "16"
            fi
            ;;
        *)
            # Android 17+ : version name equals the release number
            getprop ro.build.version.release | cut -d. -f1
            ;;
    esac
}

get_cts_abi() {
    local abi
    abi="$(getprop ro.product.cpu.abi)"
    case "$abi" in
        x86*) echo "x86" ;;
        *) echo "arm" ;;
    esac
}

download_cts_verifier() {
    local version abi url zip_name zip_path extract_dir apk

    version="$(get_cts_version_key "$SDK_VERSION")"
    abi="$(get_cts_abi)"
    if [ -z "$version" ]; then
        err "failed to determine CTS Verifier version for SDK $SDK_VERSION"
        return 1
    fi

    url="$(get_link "$version")"
    if [ -n "$url" ]; then
        log "Use saved link for Android $version: $url"
    else
        warn "no saved CTS Verifier link for Android $version (device ABI: $abi)"
        url="$(prompt_link "$version")" || { err "no link entered"; return 1; }
        save_link "$version" "$url"
        log "Saved link for Android $version to $(basename "$LINK_FILE")"
    fi

    zip_name="$(basename "$url")"
    zip_path="$CACHE_DIR/$zip_name"
    extract_dir="$CACHE_DIR/${zip_name%.zip}"
    mkdir -p "$CACHE_DIR"

    if [ -f "$zip_path" ]; then
        log "Use cached zip: $zip_path"
    else
        log "Download $zip_name"
        if ! curl -fL --progress-bar -o "$zip_path.part" "$url"; then
            rm -f "$zip_path.part"
            err "download failed: $url"
            return 1
        fi
        mv "$zip_path.part" "$zip_path"
    fi

    apk="$(find "$extract_dir" -name CtsVerifier.apk 2>/dev/null | head -n 1)"
    if [ -z "$apk" ]; then
        log "Extract $zip_name"
        rm -rf "$extract_dir"
        if ! unzip -q "$zip_path" -d "$extract_dir"; then
            err "unzip failed: $zip_path (delete it and retry)"
            return 1
        fi
        apk="$(find "$extract_dir" -name CtsVerifier.apk | head -n 1)"
    fi

    if [ -z "$apk" ]; then
        err "CtsVerifier.apk not found in $zip_name"
        return 1
    fi

    CTS_VERIFIER_VERSION="$version"
    APK_PATH="$apk"
    return 0
}

is_package_installed() {
    run_adb shell pm path "$PACKAGE_NAME" 2>/dev/null | grep -q "^package:"
}

apply_step() {
    local desc="$1"
    shift

    log "$desc"
    if run_adb "$@"; then
        echo "  -> OK"
        return 0
    else
        warn "failed: $desc"
        return 1
    fi
}

install_apk() {
    log "Install CTS Verifier APK: $APK_PATH"
    if run_adb install -r -g "$APK_PATH"; then
        echo "  -> OK"
        return 0
    else
        err "APK install failed"
        return 1
    fi
}

launch_cts_verifier() {
    log "Launch CTS Verifier"
    if run_adb shell am start -n "$MAIN_ACTIVITY"; then
        echo "  -> OK"
    else
        warn "failed to launch CTS Verifier with explicit activity"
        log "Try monkey launch fallback"
        if run_adb shell monkey -p "$PACKAGE_NAME" -c android.intent.category.LAUNCHER 1; then
            echo "  -> OK"
        else
            warn "failed to launch CTS Verifier"
        fi
    fi
}

print_summary() {
    echo
    echo "======================================="
    echo " Device            : $DEVICE"
    echo " Android Release   : $(getprop ro.build.version.release)"
    echo " SDK Version       : $SDK_VERSION"
    echo " CTS-V Version     : ${CTS_VERIFIER_VERSION:-(local APK)}"
    echo " Package           : $PACKAGE_NAME"
    echo " APK Path          : $APK_PATH"
    echo "======================================="
}

main() {
    if ! command -v adb >/dev/null 2>&1; then
        err "adb not found"
        exit 1
    fi

    if [ -n "$APK_PATH" ] && [ ! -f "$APK_PATH" ]; then
        err "APK file not found: $APK_PATH"
        exit 1
    fi

    if ! device_exists; then
        connect_network_device
    fi

    if ! device_exists; then
        err "device not found in adb devices: $DEVICE"
        exit 1
    fi

    if ! device_ready; then
        err "device is not in 'device' state. Check authorization/offline status: $DEVICE"
        adb devices
        exit 1
    fi

    if ! run_adb get-state >/dev/null 2>&1; then
        err "adb connection failed: $DEVICE"
        exit 1
    fi

    SDK_VERSION="$(get_sdk_version)"

    if ! [[ "$SDK_VERSION" =~ ^[0-9]+$ ]]; then
        err "failed to read ro.build.version.sdk"
        exit 1
    fi

    if [ -z "$APK_PATH" ]; then
        for cmd in curl unzip; do
            if ! command -v "$cmd" >/dev/null 2>&1; then
                err "$cmd not found"
                exit 1
            fi
        done
        download_cts_verifier || exit 1
    fi

    print_summary

    echo
    install_apk || exit 1

    echo
    if is_package_installed; then
        log "CTS Verifier is installed"
    else
        err "CTS Verifier package not detected after install"
        exit 1
    fi

    echo
    log "Apply CTS Verifier required settings"

    apply_step "Enable hidden API access" \
        shell settings put global hidden_api_policy 1

    if [ "$SDK_VERSION" -ge 29 ]; then
        apply_step "Grant READ_DEVICE_IDENTIFIERS appop (Android 10+)" \
            shell appops set "$PACKAGE_NAME" android:read_device_identifiers allow
    fi

    if [ "$SDK_VERSION" -ge 30 ]; then
        apply_step "Grant MANAGE_EXTERNAL_STORAGE appop (Android 11+)" \
            shell appops set "$PACKAGE_NAME" MANAGE_EXTERNAL_STORAGE 0
    fi

    if [ "$SDK_VERSION" -ge 33 ]; then
        apply_step "Enable ALLOW_TEST_API_ACCESS compat flag (Android 13+)" \
            shell am compat enable ALLOW_TEST_API_ACCESS "$PACKAGE_NAME"
    fi

    if [ "$SDK_VERSION" -ge 34 ]; then
        apply_step "Grant TURN_SCREEN_ON appop (Android 14+)" \
            shell appops set "$PACKAGE_NAME" TURN_SCREEN_ON 0
    fi

    echo
    log "Apply recommended settings"

    apply_step "Keep screen on while plugged in" \
        shell settings put global stay_on_while_plugged_in 3

    apply_step "Disable screen timeout" \
        shell settings put system screen_off_timeout 2147483647

    apply_step "Wake up screen" \
        shell input keyevent KEYCODE_WAKEUP

    apply_step "Unlock screen with MENU keyevent" \
        shell input keyevent KEYCODE_MENU

    echo
    log "Current device date/time"
    run_adb shell date

    echo
    launch_cts_verifier

    echo
    log "CTS Verifier environment setup completed"
}

main
