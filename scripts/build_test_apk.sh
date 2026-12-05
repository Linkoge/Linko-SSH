#!/usr/bin/env bash
# Repeatable test build: release ARM64-only APK, delivered atomically as
# <out>/linko-ssh-<version>-arm64.apk plus <out>/latest.txt. Prints the APK path,
# byte size and signing certificate SHA-256. Never publishes, pushes or deploys.
#
#   scripts/build_test_apk.sh [output-dir]      (default: /home/coding/linko-apk)
#
# Version = 2.11.<100 + first-parent commit count>, versionCode = the same number
# (see scripts/linko_build.py). Signing: android/key.properties if present, else the
# machine's default debug key. Flutter/Java/Android paths are set explicitly
# (override with FLUTTER_BIN, JAVA_HOME, ANDROID_HOME).
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -I scripts/linko_build.py build --repo "$PWD" --out "${1:-${LINKO_APK_DIR:-/home/coding/linko-apk}}"
