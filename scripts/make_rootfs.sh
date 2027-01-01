#!/usr/bin/env bash
# Build a minimal root filesystem for the aisb linux/rootfs backend.
#
#   scripts/make_rootfs.sh [--alpine VERSION] [DEST]
#
# Default: busybox-static (no network needed, ~2 MB, enough for sh + coreutils).
# --alpine: Alpine minirootfs (needs curl/wget + network; gives apk + full userland).
#
# After building, create a sandbox with:
#   aisb sb create --runtime linux --backend rootfs --rootfs DEST
# Package installs in that sandbox are placed inside DEST (it is the chroot root).
set -euo pipefail

MODE="busybox"
ALPINE_VERSION=""
DEST=""

usage() {
  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --alpine)
      MODE="alpine"
      # Optional version only when the next argument looks like 3.20.3 — not a path.
      if [ $# -ge 2 ] && [[ "$2" =~ ^[0-9]+\.[0-9]+ ]] && [ ! -e "$2" ]; then ALPINE_VERSION="$2"; shift; fi
      ;;
    --alpine=*) MODE="alpine"; ALPINE_VERSION="${1#*=}" ;;
    -h|--help) usage 0 ;;
    -*) echo "unknown option: $1" >&2; usage 2 ;;
    *) DEST="$1" ;;
  esac
  shift
done

[ -n "$DEST" ] || DEST="./aisb-rootfs"
DEST="$(mkdir -p "$DEST" && cd "$DEST" && pwd)"

if [ -d "$DEST/bin" ] && [ -e "$DEST/bin/sh" ]; then
  echo "error: $DEST already looks like a rootfs (has bin/sh); remove it or choose another DEST" >&2
  exit 1
fi

if [ "$MODE" = "busybox" ]; then
  BUSYBOX="$(command -v busybox || true)"
  if [ -z "$BUSYBOX" ] && [ -x /bin/busybox ]; then BUSYBOX=/bin/busybox; fi
  if [ -z "$BUSYBOX" ]; then
    echo "error: busybox not found. Install it (apt-get install -y busybox-static) or use --alpine." >&2
    exit 1
  fi
  echo "==> busybox mode: $BUSYBOX -> $DEST"
  mkdir -p "$DEST"/{bin,sbin,usr/bin,usr/sbin,etc,tmp,proc,dev,root,workspace,var/tmp,home}
  chmod 1777 "$DEST/tmp" "$DEST/var/tmp"
  cp -f "$BUSYBOX" "$DEST/bin/busybox"
  chmod 755 "$DEST/bin/busybox"
  # --install -s creates applet symlinks; do it from the host so no root is needed.
  "$BUSYBOX" --list | while IFS= read -r applet; do
    [ -n "$applet" ] || continue
    [ "$applet" = "busybox" ] && continue
    # Absolute links resolve inside the chroot to /bin/busybox.
    ln -sf /bin/busybox "$DEST/bin/$applet"
  done
  cat >"$DEST/etc/passwd" <<'EOF'
root:x:0:0:root:/root:/bin/sh
nobody:x:65534:65534:nobody:/nonexistent:/bin/sh
EOF
  cat >"$DEST/etc/group" <<'EOF'
root:x:0:
nogroup:x:65534:
EOF
  echo "aisb-rootfs" >"$DEST/etc/hostname"
  printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' >"$DEST/etc/resolv.conf" || true
else
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64|aarch64) ;;
    *) echo "error: unsupported host arch for Alpine minirootfs: $ARCH" >&2; exit 1 ;;
  esac
  TARBALL=""
  if [ -z "$ALPINE_VERSION" ]; then
    TARBALL="$(
      curl -fsSL "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/$ARCH/" \
        | grep -oE "alpine-minirootfs-[0-9]+\.[0-9]+\.[0-9]+-${ARCH}\.tar\.gz" | sort -V | tail -n1
    )" || true
    ALPINE_VERSION="${TARBALL#alpine-minirootfs-}"
    ALPINE_VERSION="${ALPINE_VERSION%-${ARCH}.tar.gz}"
  fi
  if [ -z "$ALPINE_VERSION" ]; then
    echo "error: could not determine the latest Alpine version; pass --alpine 3.20.3 (or similar)" >&2
    exit 1
  fi
  MAJOR_MINOR="${ALPINE_VERSION%.*}"
  [ -n "$TARBALL" ] || TARBALL="alpine-minirootfs-${ALPINE_VERSION}-${ARCH}.tar.gz"
  URL="https://dl-cdn.alpinelinux.org/alpine/v${MAJOR_MINOR}/releases/${ARCH}/${TARBALL}"
  echo "==> alpine mode: downloading $URL"
  mkdir -p "$DEST"
  if command -v curl >/dev/null 2>&1; then
    curl -fSL "$URL" | tar -xz -C "$DEST"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- "$URL" | tar -xz -C "$DEST"
  else
    echo "error: curl or wget is required for --alpine" >&2
    exit 1
  fi
  mkdir -p "$DEST/workspace" "$DEST/root"
  printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' >"$DEST/etc/resolv.conf" || true
fi

if [ ! -e "$DEST/bin/sh" ]; then
  echo "error: $DEST/bin/sh was not created" >&2
  exit 1
fi

echo "==> rootfs ready: $DEST"
echo "    test with: sudo chroot '$DEST' /bin/sh -c 'echo rootfs-ok'"
echo "    use with:  aisb sb create --runtime linux --backend rootfs --rootfs '$DEST'"
if [ "$(id -u)" = "0" ]; then
  echo "==> smoke check:"
  chroot "$DEST" /bin/sh -c 'echo rootfs-ok; ls /bin | head -n 3' || {
    echo "warning: chroot smoke check failed (dynamic loader missing?)" >&2
  }
fi
