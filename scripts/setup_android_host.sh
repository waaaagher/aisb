#!/bin/bash
# setup_android_host.sh — root-free Android host provisioning for aisb.
#
# Fills in everything the `android` runtime needs on a Linux host that has
# NO /dev/kvm, NO binder, NO Docker and NO root: it installs Android
# platform-tools (adb), the Android Emulator + an x86_64 system image (Google
# APIs image, which ships libndk_translation for arm64 native libs), and
# creates an AVD on a filesystem that supports POSIX file locks (the emulator
# fails with `Failed to get "write" lock` on FUSE/network filesystems).
#
# Usage:  scripts/setup_android_host.sh [--avd-name NAME] [--avd-dir DIR]
# Env:    ANDROID_SDK_ROOT (default ~/android-sdk), ANDROID_AVD_HOME (default /tmp/aisb-avd),
#         AISB_HOME (default ~/.aisb), AISB_ANDROID_API (default 30 google_apis x86_64)
set -euo pipefail

AVD_NAME="aisb30"
AVD_DIR="${ANDROID_AVD_HOME:-/tmp/aisb-avd}"
SDK="${ANDROID_SDK_ROOT:-$HOME/android-sdk}"
AISB_HOME="${AISB_HOME:-$HOME/.aisb}"
IMAGE="system-images;android-30;google_apis;x86_64"
RAM_MB="${AISB_AVD_RAM:-1536}"
CORES="${AISB_AVD_CORES:-2}"

while [ $# -gt 0 ]; do
  case "$1" in
    --avd-name) AVD_NAME="$2"; shift 2;;
    --avd-dir) AVD_DIR="$2"; shift 2;;
    -h|--help) sed -n '2,20p' "$0"; exit 0;;
    *) echo "unknown argument: $1" >&2; exit 2;;
  esac
done

say() { echo "[setup_android_host] $*"; }
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy 2>/dev/null || true

# ---------------------------------------------------------------------------
# 1) Java 17 (only needed for sdkmanager/avdmanager when the SDK is incomplete)
# ---------------------------------------------------------------------------
find_java() {
  if [ -n "${AISB_JAVA_HOME:-}" ] && [ -x "$AISB_JAVA_HOME/bin/java" ]; then echo "$AISB_JAVA_HOME/bin/java"; return 0; fi
  for cand in "$HOME/opt/jre17/bin/java" "$HOME/.local/opt/jre17/bin/java"; do
    [ -x "$cand" ] && { echo "$cand"; return 0; }
  done
  if command -v java >/dev/null 2>&1; then
    v=$(java -version 2>&1 | head -1)
    case "$v" in *'"17'*|*'"21'*|*'"11.0.'*) echo "$(command -v java)";; esac
  fi
  return 1
}

ensure_java() {
  if find_java >/dev/null; then return 0; fi
  say "installing Temurin JRE 17 (root-free) into $HOME/opt/jre17"
  mkdir -p "$HOME/opt/jre17"
  local url="https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.13%2B11/OpenJDK17U-jre_x64_linux_hotspot_17.0.13_11.tar.gz"
  curl -fsSL --retry 3 "$url" | tar xz -C "$HOME/opt/jre17" --strip-components=1
}

# ---------------------------------------------------------------------------
# 2) Android SDK: cmdline-tools + emulator + system image
# ---------------------------------------------------------------------------
ensure_sdk() {
  mkdir -p "$SDK"
  if [ ! -x "$SDK/cmdline-tools/latest/bin/sdkmanager" ]; then
    say "downloading Android command-line tools"
    local zip="$SDK/.cmdline-tools.zip"
    curl -fsSL --retry 3 -o "$zip" "https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip"
    mkdir -p "$SDK/cmdline-tools"
    (cd "$SDK/cmdline-tools" && rm -rf cmdline-tools latest && unzip -q "$zip" && mv cmdline-tools latest)
    rm -f "$zip"
  fi
  ensure_java
  local java_home
  java_home=$(dirname "$(dirname "$(find_java)")")
  export JAVA_HOME="$java_home" PATH="$java_home/bin:$SDK/cmdline-tools/latest/bin:$PATH"
  export ANDROID_SDK_ROOT="$SDK" ANDROID_HOME="$SDK"
  if [ ! -x "$SDK/emulator/emulator" ]; then
    say "installing emulator"
    yes | sdkmanager --sdk_root="$SDK" "emulator" >/dev/null
  fi
  if [ ! -x "$SDK/platform-tools/adb" ]; then
    say "installing platform-tools"
    yes | sdkmanager --sdk_root="$SDK" "platform-tools" >/dev/null
  fi
  if [ ! -f "$SDK/system-images/android-30/google_apis/x86_64/build.prop" ]; then
    say "installing $IMAGE (Google APIs image: ships libndk_translation for arm64 .so)"
    yes | sdkmanager --sdk_root="$SDK" "$IMAGE" >/dev/null
  fi
}

# ---------------------------------------------------------------------------
# 3) AVD on a lock-capable filesystem
# ---------------------------------------------------------------------------
supports_fcntl_locks() {
  python3 - "$1" <<'PY'
import fcntl, os, sys, tempfile
d = sys.argv[1]
os.makedirs(d, exist_ok=True)
p = os.path.join(d, ".aisb_lock_test")
open(p, "w").write("x")
try:
    f = open(p, "r+"); fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB); print("ok")
except OSError:
    print("no")
finally:
    try: os.remove(p)
    except OSError: pass
PY
}

ensure_avd() {
  if [ "$(supports_fcntl_locks "$AVD_DIR")" != "ok" ]; then
    say "WARNING: $AVD_DIR does not support POSIX file locks; the emulator needs them (use /tmp or an ext4 path)."
  fi
  export ANDROID_SDK_ROOT="$SDK" ANDROID_HOME="$SDK" ANDROID_AVD_HOME="$AVD_DIR"
  if [ ! -f "$AVD_DIR/$AVD_NAME.avd/config.ini" ]; then
    say "creating AVD $AVD_NAME in $AVD_DIR"
    mkdir -p "$AVD_DIR"
    local java_home; java_home=$(dirname "$(dirname "$(find_java)")")
    echo no | JAVA_HOME="$java_home" "$SDK/cmdline-tools/latest/bin/avdmanager" create avd -n "$AVD_NAME" -k "$IMAGE" --force >/dev/null
  fi
  python3 - "$AVD_DIR/$AVD_NAME.avd/config.ini" "$RAM_MB" "$CORES" <<'PY'
import re, sys
p, ram, cores = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(p).read()
def setv(k, v):
    global s
    pat = rf"^{re.escape(k)}\s*=.*$"
    s = re.sub(pat, f"{k} = {v}", s, flags=re.M) if re.search(pat, s, re.M) else s + f"\n{k} = {v}\n"
for k, v in {"hw.ramSize": ram, "hw.cpu.ncore": cores, "hw.lcd.width": "540", "hw.lcd.height": "960", "hw.lcd.density": "240",
             "disk.dataPartition.size": "1G", "hw.keyboard": "yes", "hw.gpu.enabled": "yes", "hw.gpu.mode": "swiftshader_indirect",
             "hw.camera.back": "none", "hw.camera.front": "none", "hw.audioInput": "no", "hw.audioOutput": "no", "hw.gps": "no",
             "hw.sensors.orientation": "no", "hw.sensors.proximity": "no", "hw.sensors.light": "no", "hw.accelerometer": "no",
             "hw.gyroscope": "no", "hw.sdCard": "no", "hw.dPad": "no", "hw.trackBall": "no", "hw.mainKeys": "no"}.items():
    setv(k, v)
open(p, "w").write(s)
PY
}

# ---------------------------------------------------------------------------
# 4) Persist aisb config
# ---------------------------------------------------------------------------
write_config() {
  mkdir -p "$AISB_HOME"
  python3 - "$AISB_HOME/config.json" "$SDK" "$AVD_DIR" "$AVD_NAME" <<'PY'
import json, os, sys
path, sdk, avd_dir, avd = sys.argv[1:5]
cfg = {}
if os.path.exists(path):
    try: cfg = json.load(open(path))
    except Exception: cfg = {}
a = cfg.setdefault("android", {})
a.update({
    "adb": os.path.join(sdk, "platform-tools", "adb"),
    "emulator": os.path.join(sdk, "emulator", "emulator"),
    "emulator_sdk_root": sdk,
    "emulator_avd": avd,
    "emulator_avd_home": avd_dir,
    "emulator_memory_mb": 1536,
    "emulator_cores": 2,
    "emulator_gpu": "swiftshader_indirect",
    "accel": "tcg" if not os.path.exists("/dev/kvm") else "auto",
    "boot_timeout": 600,
})
os.makedirs(os.path.dirname(path), exist_ok=True)
json.dump(cfg, open(path, "w"), ensure_ascii=False, indent=2)
print("[setup_android_host] wrote", path)
PY
}

main() {
  ensure_sdk
  ensure_avd
  write_config
  if command -v aisb >/dev/null 2>&1; then
    say "doctor:"
    aisb doctor 2>/dev/null | python3 -c '
import json,sys
d=json.load(sys.stdin)["data"]["runtimes"]["android"]["backends"]
for b in d: print("  %-10s available=%-5s %s" % (b["name"], b["available"], b["detail"]))
'
  fi
  say "done. Next: aisb sb create --runtime android   (auto-selects the emulator backend and boots it on demand)"
}

main "$@"
