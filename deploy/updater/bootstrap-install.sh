#!/usr/bin/env bash
set -euo pipefail

# Initial bootstrap installer for Jarvis Core (Ubuntu 22.04, Python 3.10, x86_64, systemd).
# Uses existing GitHub CLI (gh) authentication for private repository Beykus-Y/Jarvis-Core.
#
# Usage:
#   gh release download v0.2.2 --repo Beykus-Y/Jarvis-Core --pattern bootstrap-install.sh --dir /tmp --clobber
#   sudo bash /tmp/bootstrap-install.sh v0.2.2

REPO="Beykus-Y/Jarvis-Core"
TAG="${1:-}"
if [ -z "$TAG" ]; then
  echo "Usage: sudo bash $0 <RELEASE_TAG>" >&2
  exit 2
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Run this script as root (sudo)." >&2
  exit 1
fi

command -v gh >/dev/null 2>&1 || {
  echo "ERROR: GitHub CLI (gh) is required for private repository access." >&2
  echo "Install it on Ubuntu 22.04 and authenticate: gh auth login --hostname github.com --scopes repo" >&2
  exit 1
}
command -v zstd >/dev/null 2>&1 || { echo "ERROR: zstd is required (sudo apt-get install -y zstd)" >&2; exit 1; }
test -x /usr/bin/python3.10 || { echo "ERROR: /usr/bin/python3.10 is required" >&2; exit 1; }

# Detect existing gh authentication (root first, then SUDO_USER so no re-login is needed).
GH_RUNNER=()
if gh auth status >/dev/null 2>&1 && gh repo view "$REPO" --json name >/dev/null 2>&1; then
  GH_RUNNER=(gh)
elif [ -n "${SUDO_USER:-}" ] && sudo -u "$SUDO_USER" gh auth status >/dev/null 2>&1 \
  && sudo -u "$SUDO_USER" gh repo view "$REPO" --json name >/dev/null 2>&1; then
  GH_RUNNER=(sudo -u "$SUDO_USER" gh)
else
  echo "ERROR: GitHub CLI (gh) is not authenticated or cannot access private repository ${REPO}." >&2
  echo "Please authenticate once as your user (or root) and re-run:" >&2
  echo "  gh auth login --hostname github.com --scopes repo" >&2
  exit 1
fi

WORK="$(mktemp -d /tmp/jarvis-bootstrap.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
if [ -n "${SUDO_USER:-}" ] && [ "${GH_RUNNER[0]}" = "sudo" ]; then
  chown "$SUDO_USER" "$WORK"
fi
chmod 0700 "$WORK"

echo "[1/4] Downloading release ${TAG} artifacts from ${REPO} via gh..."
"${GH_RUNNER[@]}" release download "$TAG" \
  --repo "$REPO" \
  --pattern "SHA256SUMS" \
  --pattern "bootstrap_install.py" \
  --pattern "jarvis-core-offline-*.tar.zst" \
  --pattern "jarvis-core-updater-runtime-*.tar.zst" \
  --dir "$WORK"

APP_BUNDLE="$(awk '/jarvis-core-offline-[a-f0-9]{40}\.tar\.zst$/ {print $2}' "${WORK}/SHA256SUMS" | tr -d '*')"
UPDATER_BUNDLE="$(awk '/jarvis-core-updater-runtime-[a-f0-9]{40}\.tar\.zst$/ {print $2}' "${WORK}/SHA256SUMS" | tr -d '*')"
if [ -z "$APP_BUNDLE" ] || [ -z "$UPDATER_BUNDLE" ]; then
  echo "ERROR: SHA256SUMS does not list both app and updater bundles" >&2
  exit 1
fi

COMMIT="$(echo "$APP_BUNDLE" | sed -E 's/^jarvis-core-offline-([a-f0-9]{40})\.tar\.zst$/\1/')"
APP_SHA="$(awk -v f="$APP_BUNDLE" '$2 == f || $2 == "*"f {print $1}' "${WORK}/SHA256SUMS")"
UPDATER_SHA="$(awk -v f="$UPDATER_BUNDLE" '$2 == f || $2 == "*"f {print $1}' "${WORK}/SHA256SUMS")"

echo "[2/4] Verifying SHA-256 checksums..."
(cd "$WORK" && sha256sum -c --ignore-missing SHA256SUMS)

echo "[3/4] Provisioning existing gh auth for jarvis-core and root updater (never logged)..."
ROOT_SECRET_DIR="${WORK}/root-secrets"
install -d -o root -g root -m 0700 "$ROOT_SECRET_DIR"
GH_TOKEN_TMP="${ROOT_SECRET_DIR}/gh-token"
umask 0377
"${GH_RUNNER[@]}" auth token > "$GH_TOKEN_TMP"
umask 0022
if [ ! -s "$GH_TOKEN_TMP" ]; then
  echo "ERROR: Could not read active GitHub token from gh auth token." >&2
  echo "Ensure gh is authenticated with 'gh auth login --hostname github.com --scopes repo'." >&2
  exit 1
fi

echo "[4/4] Running bootstrap installer for commit ${COMMIT}..."
/usr/bin/python3.10 "${WORK}/bootstrap_install.py" \
  --app-bundle "${WORK}/${APP_BUNDLE}" \
  --updater-bundle "${WORK}/${UPDATER_BUNDLE}" \
  --commit "${COMMIT}" \
  --app-sha256 "${APP_SHA}" \
  --updater-sha256 "${UPDATER_SHA}" \
  --github-token-file "${GH_TOKEN_TMP}"
