#!/usr/bin/env bash
# End-to-end smoke test using only the CLI and a throw-away AISB_HOME.
#
#   scripts/smoke.sh [--keep]
#
# Exercises: doctor, linux sandbox + exec, tar.gz package lifecycle
# (install -> launch -> upgrade -> rollback -> uninstall), Android lite APK
# analysis, memory put/search/context, snapshot create/restore, and Wine
# console launch when Wine is installed.
set -euo pipefail

KEEP=0
[ "${1:-}" = "--keep" ] && KEEP=1

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"

export AISB_HOME="${AISB_HOME:-$(mktemp -d "${TMPDIR:-/tmp}/aisb-smoke-XXXXXX")}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/aisb-smoke-work-XXXXXX")"
cleanup() {
  if [ "$KEEP" = "1" ]; then
    echo "kept: AISB_HOME=$AISB_HOME WORK=$WORK"
  else
    rm -rf "$AISB_HOME" "$WORK"
  fi
}
trap cleanup EXIT

aisb() { python3 -m aisb.cli --compact "$@"; }

# Assert helpers read the JSON envelope from stdin.
py_assert() { local code="$1"; shift; python3 -c "$code" "$@"; }

say() { printf '\n== %s\n' "$*"; }

# ---- fixtures -------------------------------------------------------------
python3 - "$WORK" <<'PY'
import pathlib, sys
from tests.fixtures import make_tgz, build_apk_with_label_ref
w = pathlib.Path(sys.argv[1])
(w / "demo-1.0.tar.gz").write_bytes(make_tgz("1.0"))
(w / "demo-2.0.tar.gz").write_bytes(make_tgz("2.0"))
(w / "labelref.apk").write_bytes(build_apk_with_label_ref("Smoke App"))
PY

say "1. doctor"
aisb doctor | py_assert '
import json, sys
d = json.load(sys.stdin)
assert d["ok"], d
rt = d["data"]["runtimes"]
assert set(rt) >= {"linux", "windows", "android"}, rt.keys()
print("backends:", {k: [b["name"] for b in v["backends"] if b["available"]] for k, v in rt.items()})
'

say "2. linux sandbox + exec"
SID=$(aisb sb create --runtime linux --name smoke | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d; print(d["data"]["id"])')
echo "SID=$SID"
aisb exec "$SID" -c 'echo smoke-exec-ok; echo file-content > marker.txt; cat marker.txt' | py_assert '
import json, sys
d = json.load(sys.stdin)
assert d["ok"] and d["data"]["exit_code"] == 0, d
out = d["data"]["stdout"]
assert "smoke-exec-ok" in out and "file-content" in out, out
print("exec ok, isolation:", d["data"]["isolation"])
'

say "3. package lifecycle (tar.gz)"
aisb pkg install "$SID" "$WORK/demo-1.0.tar.gz" --name demo --version 1.0 | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"], d
assert d["data"]["action"] == "install" and d["data"]["runnable"], d["data"]
print("installed", d["data"]["package"]["name"], d["data"]["package"]["version"])
'
aisb pkg launch "$SID" demo -- hello | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"], d
assert d["data"]["exit_code"] == 0 and "v1.0" in d["data"]["stdout"], d
print("v1 launched:", d["data"]["stdout"].strip())
'
aisb pkg upgrade "$SID" demo "$WORK/demo-2.0.tar.gz" --version 2.0 | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"], d
assert d["data"]["action"] == "upgrade" and d["data"]["package"]["prev_version"] == "1.0", d["data"]
print("upgraded to", d["data"]["package"]["version"])
'
aisb pkg launch "$SID" demo | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"] and "v2.0" in d["data"]["stdout"], d
print("v2 launched")
'
aisb pkg rollback "$SID" demo | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"], d
print("rolled back to", d["data"]["to_version"])
'
aisb pkg launch "$SID" demo | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"] and "v1.0" in d["data"]["stdout"], d
print("v1 launched again")
'
aisb pkg uninstall "$SID" demo | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d'
aisb pkg list "$SID" | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"] and d["data"]["count"] == 0, d'

say "4. snapshot create / restore"
aisb exec "$SID" -c 'echo before-snapshot > snap-marker.txt' >/dev/null
SNAP=$(aisb snapshot create "$SID" --label smoke | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d; print(d["data"]["id"])')
aisb exec "$SID" -c 'rm -f snap-marker.txt' >/dev/null
aisb snapshot restore "$SNAP" | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d'
aisb exec "$SID" -c 'cat snap-marker.txt' | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"] and "before-snapshot" in d["data"]["stdout"], d
print("restored snapshot ok")
'

say "5. android lite (APK analysis, no execution)"
AID=$(aisb sb create --runtime android --backend lite --name smoke-android | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d; print(d["data"]["id"])')
aisb pkg install "$AID" "$WORK/labelref.apk" --name com.example.labelref | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"], d
pkg = d["data"]["package"]
assert d["data"]["runnable"] is False and d["data"].get("hint"), d["data"]
assert pkg["meta"]["label"] == "Smoke App", pkg["meta"]
assert pkg["version"] == "3.0.0" and pkg["meta"]["launch_activity"] == "com.example.labelref/.MainActivity", pkg
print("analyzed APK:", pkg["name"], pkg["version"], pkg["meta"]["label"], "runnable=", pkg["runnable"])
'
set +e
aisb pkg launch "$AID" com.example.labelref > "$WORK/launch-fail.json"
RC=$?
set -e
[ "$RC" -ne 0 ] || { echo "expected pkg.launch on lite to fail"; exit 1; }
py_assert 'import json,sys; d=json.load(open(sys.argv[1])); assert not d["ok"] and d["error"]["code"] == "E_RUNTIME_UNAVAILABLE", d; assert "docs/ANDROID.md" in d["error"]["hint"], d' "$WORK/launch-fail.json"
echo "lite backend refuses launch with actionable hint"

say "6. memory put / search / context"
aisb mem put '冒烟测试：用户偏好简体中文回答，代码注释用英文。' --tags preference --ns smoke >/dev/null
aisb mem put '冒烟测试：部署流程是先 snapshot 再 upgrade。' --tags procedure --ns smoke >/dev/null
aisb mem search '简体中文' --ns smoke | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"] and d["data"]["count"] >= 1, d
top = d["data"]["items"][0]
assert "简体中文" in top["content"], top
print("search hit:", top["id"], top["matched_by"], "score=", top["score"])
'
aisb mem context 'snapshot 升级' --ns smoke --budget 400 | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"], d
assert "Memory context" in d["data"]["text"] and 1 <= d["data"]["used"], d["data"]
assert d["data"]["tokens_estimate"] <= 400, d["data"]
print("context pack ok:", d["data"]["tokens_estimate"], "tokens,", d["data"]["used"], "items")
'

say "7. windows (wine console exe, if Wine is installed)"
if command -v wine >/dev/null 2>&1 && [ -f examples/hello-windows.exe ]; then
  WID=$(aisb sb create --runtime windows --name smoke-win | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d; print(d["data"]["id"])')
  aisb pkg install "$WID" examples/hello-windows.exe | py_assert 'import json,sys; d=json.load(sys.stdin); assert d["ok"], d; print("installed", d["data"]["package"]["name"], "runnable=", d["data"]["runnable"])'
  aisb pkg launch "$WID" hello-windows -- smoke-arg | py_assert '
import json, sys
d = json.load(sys.stdin); assert d["ok"] and d["data"]["exit_code"] == 0, d
assert "windows" in d["data"]["stdout"].lower() and "smoke-arg" in d["data"]["stdout"], d
print("wine console output:", d["data"]["stdout"].strip().splitlines()[0])
'
else
  echo "skipped: wine not found"
fi

say "ALL SMOKE CHECKS PASSED"
