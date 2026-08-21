#!/usr/bin/env bash
#
# Rebuilds the RayFuel Android artifacts.
#
# Usage:
#   bash /app/scripts/build-apk.sh              # builds debug + release APK + release AAB
#   bash /app/scripts/build-apk.sh debug        # debug APK only
#   bash /app/scripts/build-apk.sh release      # release APK + AAB only
#
# Preconditions (see /app/scripts/README-mobile.md):
#   * JDK 21    at /usr/lib/jvm/temurin-21-jdk-arm64
#   * Android SDK at /root/android-sdk
#   * qemu-user-static + aapt2 shim at /root/android-shims/aapt2
#   * Release signing: /app/frontend/android/keystore.properties present
#     (auto-generated once at /app/dist/keystore/rayfuel-release.jks)
#
set -euo pipefail

export JAVA_HOME=/usr/lib/jvm/temurin-21-jdk-arm64
export ANDROID_HOME=/root/android-sdk
export ANDROID_SDK_ROOT=/root/android-sdk
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"

MODE="${1:-all}"

cd /app/frontend
echo "==> Building React web bundle"
DISABLE_ESLINT_PLUGIN=true CI=false yarn build

echo "==> Syncing web assets into the Android project"
npx cap sync android

cd android

case "$MODE" in
  debug)
    TASKS=(assembleDebug)
    ;;
  release)
    TASKS=(assembleRelease bundleRelease)
    ;;
  all)
    TASKS=(assembleDebug assembleRelease bundleRelease)
    ;;
  *)
    echo "Unknown mode: $MODE (expected debug|release|all)"
    exit 1
    ;;
esac

echo "==> Gradle: ${TASKS[*]}"
./gradlew "${TASKS[@]}" --no-daemon \
  -Pandroid.aapt2FromMavenOverride=/root/android-shims/aapt2

mkdir -p /app/dist

[ -f app/build/outputs/apk/debug/app-debug.apk ] && \
  cp app/build/outputs/apk/debug/app-debug.apk /app/dist/RayFuel-debug.apk
[ -f app/build/outputs/apk/release/app-release.apk ] && \
  cp app/build/outputs/apk/release/app-release.apk /app/dist/RayFuel-release.apk
[ -f app/build/outputs/bundle/release/app-release.aab ] && \
  cp app/build/outputs/bundle/release/app-release.aab /app/dist/RayFuel-release.aab

echo ""
echo "Artifacts:"
ls -lh /app/dist/*.apk /app/dist/*.aab 2>/dev/null || true

echo ""
echo "Downloadable at:"
echo "  \${REACT_APP_BACKEND_URL}/api/mobile/apk                # signed release APK"
echo "  \${REACT_APP_BACKEND_URL}/api/mobile/apk?channel=debug  # debug APK"
echo "  \${REACT_APP_BACKEND_URL}/api/mobile/aab                # release AAB (Play Store upload)"
