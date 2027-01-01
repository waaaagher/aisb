#!/usr/bin/env bash
# Build the two Win64 test/demo executables from C sources.
# Required on a fresh checkout: they are build artifacts, not committed to git.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CC="${X86_64_W64_MINGW32_GCC:-x86_64-w64-mingw32-gcc}"
if ! command -v "$CC" >/dev/null 2>&1; then
  echo "error: $CC not found; install mingw-w64 (e.g. 'sudo apt install mingw-w64')" >&2
  exit 1
fi
"$CC" -O2 -o "$ROOT/examples/hello-windows.exe" "$ROOT/examples/hello-windows.c"
"$CC" -O2 -mwindows -o "$ROOT/examples/hello-windows-gui.exe" "$ROOT/examples/hello-windows-gui.c"
echo "built examples/hello-windows.exe and examples/hello-windows-gui.exe"
