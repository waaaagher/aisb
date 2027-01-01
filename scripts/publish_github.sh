#!/usr/bin/env bash
# Publish this repository to GitHub as a public MIT-licensed project.
#
#   scripts/publish_github.sh [--repo NAME] [--org ORG] [--private] [--dry-run] [--skip-tests]
#
# Requires the GitHub CLI (`gh`) logged in (`gh auth login`) for anything that
# touches GitHub. --dry-run only initialises git and creates the local commit,
# then prints the exact push commands — useful without any credentials.
set -euo pipefail

REPO_NAME="ai-native-app-sandbox"
ORG=""
PRIVATE=0
DRY_RUN=0
SKIP_TESTS=0
DESCRIPTION="给 AI 用的 Linux 云电脑多系统沙箱：运行 Android / Windows / Linux 应用，支持 APK/EXE/MSI/DEB 安装·升级·卸载与粘贴 base64 安装、GUI 截图点击、MCP/HTTP/CLI 全源码开放和 AI 记忆库（MIT）。"

usage() {
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO_NAME="${2:?--repo needs a value}"; shift ;;
    --repo=*) REPO_NAME="${1#*=}" ;;
    --org) ORG="${2:?--org needs a value}"; shift ;;
    --org=*) ORG="${1#*=}" ;;
    --private) PRIVATE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
  shift
done

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

for f in LICENSE README.md pyproject.toml aisb/__init__.py; do
  [ -f "$f" ] || { echo "error: $f is missing; run this from the aisb repository" >&2; exit 1; }
done

if ! grep -q "MIT License" LICENSE; then
  echo "error: LICENSE does not look like the MIT license" >&2
  exit 1
fi

echo "==> repository: $ROOT"

# ---- 1. tests (unless explicitly skipped) ---------------------------------
if [ "$SKIP_TESTS" = "1" ]; then
  echo "==> tests skipped (--skip-tests)"
else
  echo "==> running unit tests (python3 -m unittest discover -s tests -t .)"
  python3 -m unittest discover -s tests -t . 2>&1 | tail -n 6
fi

# ---- 2. git init + commit --------------------------------------------------
if ! command -v git >/dev/null 2>&1; then
  echo "error: git is not installed" >&2
  exit 1
fi

if [ ! -d .git ]; then
  git init -b main >/dev/null 2>&1 || { git init >/dev/null; git symbolic-ref HEAD refs/heads/main; }
  echo "==> initialised git repository (branch main)"
fi

if [ -z "$(git config user.email || true)" ]; then
  git config user.email "aisb@localhost"
  git config user.name "aisb contributors"
  echo "note: git user was not configured; using local placeholder 'aisb contributors <aisb@localhost>'."
  echo "      fix later with: git config user.name 'You' && git config user.email 'you@example.com' && git commit --amend --reset-author"
fi

git add -A
if git diff --cached --quiet; then
  echo "==> nothing new to commit"
else
  git commit -m "chore: publish aisb 0.1.0 (MIT)" >/dev/null
  echo "==> committed $(git rev-parse --short HEAD)"
fi

if [ "$DRY_RUN" = "1" ]; then
  cat <<EOF

==> dry run complete (nothing was sent to GitHub).
To publish manually:
  gh auth login
  gh repo create ${ORG:+$ORG/}${REPO_NAME:-aisb} --public --source=. --remote=origin --push --description "$DESCRIPTION"
or re-run this script without --dry-run.
EOF
  exit 0
fi

# ---- 3. GitHub -------------------------------------------------------------
if ! command -v gh >/dev/null 2>&1; then
  echo "error: GitHub CLI (gh) is not installed. Install it (https://cli.github.com) or push manually:" >&2
  echo "  git remote add origin git@github.com:<you>/${REPO_NAME:-aisb}.git && git push -u origin main" >&2
  exit 1
fi

if ! gh auth status >/dev/null 2>&1; then
  echo "error: gh is not logged in. Run 'gh auth login' and re-run this script." >&2
  exit 1
fi

if [ -z "$REPO_NAME" ]; then
  REPO_NAME="$(basename "$ROOT" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9._-')"
  [ -n "$REPO_NAME" ] || REPO_NAME="aisb"
fi
FULL="${ORG:+$ORG/}$REPO_NAME"

ORIGIN_URL="$(git remote get-url origin 2>/dev/null || true)"
if [ -n "$ORIGIN_URL" ]; then
  echo "==> pushing to existing origin $ORIGIN_URL"
  git push -u origin main
else
  echo "==> creating GitHub repository $FULL"
  if [ "$PRIVATE" = "1" ]; then VIS="--private"; else VIS="--public"; fi
  gh repo create "$FULL" "$VIS" --source=. --remote=origin --push --description "$DESCRIPTION"
fi

# Best-effort metadata (topics); ignore failures on older gh versions.
gh repo edit "$FULL" --add-topic ai-native,ai-agent,sandbox,android,windows,wine,linux,mcp,gui-automation,llm-tools,app-container,mit-license >/dev/null 2>&1 || true

echo
echo "==> published: https://github.com/$FULL"
echo "    clone:  git clone https://github.com/$FULL.git"
echo "    MIT license: LICENSE (already committed)"
