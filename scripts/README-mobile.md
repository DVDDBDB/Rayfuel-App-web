# RayFuel — Mobile (Android + iOS) build notes

The web app is wrapped as a native mobile app via [Capacitor](https://capacitorjs.com/).
Same React code, same design, same theme — Capacitor just gives it a WebView shell
and an APK/IPA. All data still comes from the existing FastAPI backend at
`REACT_APP_BACKEND_URL`.

## Where things live

| What                                    | Path                                        |
| ---                                     | ---                                         |
| Capacitor config                        | `/app/frontend/capacitor.config.json`       |
| Android Studio project                  | `/app/frontend/android/`                    |
| iOS Xcode project                       | `/app/frontend/ios/`                        |
| Built debug APK                         | `/app/dist/RayFuel-debug.apk`               |
| Rebuild script                          | `/app/scripts/build-apk.sh`                 |
| Public download endpoint (backend)      | `GET /api/mobile/apk`                       |
| Metadata endpoint                       | `GET /api/mobile/apk-info`                  |
| Web UI panel (Settings → Profile tab)   | `/app/frontend/src/components/MobileAppPanel.jsx` |

## Rebuild the APK (from scratch React build)

```bash
bash /app/scripts/build-apk.sh
```

That writes a fresh `RayFuel-debug.apk` to `/app/dist/` and it is instantly
downloadable via `${REACT_APP_BACKEND_URL}/api/mobile/apk`.

## Installing the APK

Open the download URL on any Android phone. When Android asks, allow
"Install from unknown sources" for the browser, then open the downloaded file.

## Toolchain (already installed in this pod)

* JDK 21 (Temurin) — `/usr/lib/jvm/temurin-21-jdk-arm64`
* Android SDK — `/root/android-sdk`  (cmdline-tools, platform-tools, platforms;android-34, build-tools;34.0.0)
* qemu-user-static — the pod is ARM64 but Google only publishes x86_64
  build-tools binaries. `qemu-x86_64-static` executes them transparently.
* aapt2 shim — `/root/android-shims/aapt2` wraps the SDK's aapt2 in qemu.
  Passed to Gradle via `-Pandroid.aapt2FromMavenOverride`.

If a fresh pod loses these (Android SDK / qemu / shims), re-run these once:

```bash
# JDK 21
apt-get update && apt-get install -y wget apt-transport-https gnupg qemu-user-static imagemagick
mkdir -p /etc/apt/keyrings
wget -qO- https://packages.adoptium.net/artifactory/api/gpg/key/public \
  > /etc/apt/keyrings/adoptium.asc
echo "deb [signed-by=/etc/apt/keyrings/adoptium.asc] https://packages.adoptium.net/artifactory/deb $(awk -F= '/^VERSION_CODENAME/{print$2}' /etc/os-release) main" \
  > /etc/apt/sources.list.d/adoptium.list
apt-get update && apt-get install -y temurin-21-jdk

# Android SDK
mkdir -p /root/android-sdk/cmdline-tools
cd /tmp && wget -q https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip
unzip -q commandlinetools-linux-11076708_latest.zip -d /root/android-sdk/cmdline-tools
mv /root/android-sdk/cmdline-tools/cmdline-tools /root/android-sdk/cmdline-tools/latest
export ANDROID_HOME=/root/android-sdk
yes | $ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager --licenses
$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager \
  "platform-tools" "platforms;android-34" "build-tools;34.0.0"

# aapt2 shim
mkdir -p /root/android-shims
mv /root/android-sdk/build-tools/34.0.0/aapt2 /root/android-sdk/build-tools/34.0.0/aapt2.x86_64
cat > /root/android-shims/aapt2 <<'EOF'
#!/bin/sh
exec /usr/bin/qemu-x86_64-static /root/android-sdk/build-tools/34.0.0/aapt2.x86_64 "$@"
EOF
chmod +x /root/android-shims/aapt2
# (repeat for aapt, aidl, zipalign — see /app/scripts/build-apk.sh header)
```

## iOS

The Xcode project is scaffolded at `/app/frontend/ios/`. Building an `.ipa`
requires macOS + Xcode + an Apple Developer account, so the actual archive step
must happen on a Mac. You can `git pull` this repo on a Mac and run:

```bash
cd frontend
yarn && DISABLE_ESLINT_PLUGIN=true CI=false yarn build
npx cap sync ios
npx cap open ios     # opens Xcode
```

Then Product → Archive in Xcode.

## Signed release APK (Play Store)

The current APK is a **debug build** (signed with Android's default debug
keystore — sideload-only, cannot be uploaded to the Play Store). To ship a
release APK / AAB:

1. Generate a keystore (`keytool -genkey -v -keystore rayfuel.keystore -alias rayfuel -keyalg RSA -keysize 2048 -validity 10000`)
2. Add `signingConfigs { release { … } }` to `android/app/build.gradle`
3. Run `./gradlew assembleRelease` (or `bundleRelease` for AAB)

Ping when you're ready to publish and I'll wire the release signing.
