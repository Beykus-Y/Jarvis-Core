#!/usr/bin/env bash
set -euo pipefail

# Initial bootstrap installer for Jarvis Core (Ubuntu 22.04, Python 3.10, x86_64, systemd).
# Usage:
#   sudo bash bootstrap-install.sh <RELEASE_TAG>
# Example:
#   sudo bash bootstrap-install.sh v0.2.1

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

command -v curl >/dev/null 2>&1 || { echo "ERROR: curl is required" >&2; exit 1; }
command -v zstd >/dev/null 2>&1 || { echo "ERROR: zstd is required (sudo apt-get install -y zstd)" >&2; exit 1; }
test -x /usr/bin/python3.10 || { echo "ERROR: /usr/bin/python3.10 is required" >&2; exit 1; }

WORK="$(mktemp -d /tmp/jarvis-bootstrap.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

BASE_URL="https://github.com/${REPO}/releases/download/${TAG}"

echo "[1/4] Downloading SHA256SUMS and bootstrap_install.py for ${TAG}..."
curl -fsSL "${BASE_URL}/SHA256SUMS" -o "${WORK}/SHA256SUMS"
curl -fsSL "${BASE_URL}/bootstrap_install.py" -o "${WORK}/bootstrap_install.py"

APP_BUNDLE="$(awk '/jarvis-core-offline-[a-f0-9]{40}\.tar\.zst$/ {print $2}' "${WORK}/SHA256SUMS" | tr -d '*')"
UPDATER_BUNDLE="$(awk '/jarvis-core-updater-runtime-[a-f0-9]{40}\.tar\.zst$/ {print $2}' "${WORK}/SHA256SUMS" | tr -d '*')"
if [ -z "$APP_BUNDLE" ] || [ -z "$UPDATER_BUNDLE" ]; then
  echo "ERROR: SHA256SUMS does not list both app and updater bundles" >&2
  exit 1
fi

COMMIT="$(echo "$APP_BUNDLE" | sed -E 's/^jarvis-core-offline-([a-f0-9]{40})\.tar\.zst$/\1/')"
APP_SHA="$(awk -v f="$APP_BUNDLE" '$2 == f || $2 == "*"f {print $1}' "${WORK}/SHA256SUMS")"
UPDATER_SHA="$(awk -v f="$UPDATER_BUNDLE" '$2 == f || $2 == "*"f {print $1}' "${WORK}/SHA256SUMS")"

echo "[2/4] Downloading ${APP_BUNDLE} and ${UPDATER_BUNDLE}..."
curl -fsSL "${BASE_URL}/${APP_BUNDLE}" -o "${WORK}/${APP_BUNDLE}"
curl -fsSL "${BASE_URL}/${UPDATER_BUNDLE}" -o "${WORK}/${UPDATER_BUNDLE}"

echo "[3/4] Verifying SHA-256 checksums..."
(cd "$WORK" && sha256sum -c --ignore-missing SHA256SUMS)

echo "[4/4] Running bootstrap installer for commit ${COMMIT}..."
/usr/bin/python3.10 "${WORK}/bootstrap_install.py" \
  --app-bundle "${WORK}/${APP_BUNDLE}" \
  --updater-bundle "${WORK}/${UPDATER_BUNDLE}" \
  --commit "${COMMIT}" \
  --app-sha256 "${APP_SHA}" \
  --updater-sha256 "${UPDATER_SHA}"
