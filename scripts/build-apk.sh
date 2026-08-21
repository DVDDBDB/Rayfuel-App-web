#!/usr/bin/env bash
#
# Rebuilds the RayFuel Android APK from the current web build.
#
# Usage:  bash /app/scripts/build-apk.sh
#
# Preconditions (already satisfied in the current pod, may need reinstall after
# long inactivity — see /app/scripts/README-mobile.md):
#   * JDK 21    at /usr/lib/jvm/temurin-21-jdk-arm64
#   * Android SDK at /root/android-sdk (platform-tools, platforms;android-34, build-tools;34.0.0)
#   * qemu-user-static installed (x86_64 SDK binaries run via qemu on this ARM64 pod)
#   * /root/android-shims/aapt2 wraps the SDK's aapt2 through qemu-x86_64-static
#
set -euo pipefail

export JAVA_HOME=/usr/lib/jvm/temurin-21-jdk-arm64
export ANDROID_HOME=/root/android-sdk
export ANDROID_SDK_ROOT=/root/android-sdk
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"

cd /app/frontend

echo "==> Building React web bundle"
DISABLE_ESLINT_PLUGIN=true CI=false yarn build

echo "==> Syncing web assets into the Android project"
npx cap sync android

echo "==> Assembling debug APK"
cd android
./gradlew assembleDebug --no-daemon -Pandroid.aapt2FromMavenOverride=/root/android-shims/aapt2

mkdir -p /app/dist
cp app/build/outputs/apk/debug/app-debug.apk /app/dist/RayFuel-debug.apk

echo ""
echo "APK ready:"
ls -lh /app/dist/RayFuel-debug.apk
echo ""
echo "Downloadable at:  \${REACT_APP_BACKEND_URL}/api/mobile/apk"
