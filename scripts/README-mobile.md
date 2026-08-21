# RayFuel — Mobile (Android + iOS) build notes

The web app is wrapped as a native mobile app via [Capacitor](https://capacitorjs.com/).
Same React code, same design, same theme, same features. All data still comes
from the existing FastAPI backend at `REACT_APP_BACKEND_URL`.

## Artifacts (built by `/app/scripts/build-apk.sh`)

| File                              | Purpose                                                                 |
| ---                               | ---                                                                     |
| `/app/dist/RayFuel-release.apk`   | Signed release APK — Play-Store-quality, direct-install                 |
| `/app/dist/RayFuel-release.aab`   | Signed Android App Bundle — upload to Google Play Console               |
| `/app/dist/RayFuel-debug.apk`     | Debug APK (larger, has dev symbols) — quick sideload for testing        |

## Where things live

| What                                 | Path                                             |
| ---                                  | ---                                              |
| Capacitor config                     | `/app/frontend/capacitor.config.json`            |
| Android Studio project               | `/app/frontend/android/`                         |
| iOS Xcode project                    | `/app/frontend/ios/`                             |
| Release keystore (**back up!**)      | `/app/dist/keystore/rayfuel-release.jks`         |
| Keystore credentials (**back up!**)  | `/app/dist/keystore/CREDENTIALS.txt`             |
| Signing config used by Gradle        | `/app/frontend/android/keystore.properties` *(git-ignored)* |
| Rebuild script                       | `/app/scripts/build-apk.sh`                      |
| Public download endpoints (backend)  | `GET /api/mobile/apk-info`, `GET /api/mobile/apk[?channel=release\|debug]`, `GET /api/mobile/aab` |
| Web UI panel (Settings → Profile)    | `/app/frontend/src/components/MobileAppPanel.jsx` |

## Rebuild

```bash
bash /app/scripts/build-apk.sh              # debug + release APK + release AAB
bash /app/scripts/build-apk.sh debug        # debug only
bash /app/scripts/build-apk.sh release      # signed release APK + AAB only
```

## Publishing to Google Play (first time)

1. Create the app in the Google Play Console.
2. Under **Setup → App integrity → App signing**, choose "Let Google manage
   my signing key" (recommended) and upload your `RayFuel-release.aab`.
   * The **upload certificate** SHA-256 will be
     `E0:49:59:A3:2A:E7:C5:BD:F6:96:01:C1:17:E1:BC:3F:FB:6D:09:A6:D8:40:5F:A3:7F:F0:4C:77:64:30:5B:21`
   * DN: `CN=RayFuel, OU=Mobile Apps, O=Raybotix Digital, L=Ahmedabad, ST=Gujarat, C=IN`
   * Valid until `2054-01-06`
3. Complete the release checklist (privacy policy URL, content rating, target
   audience, screenshots).
4. Push subsequent updates by bumping `versionCode` / `versionName` in
   `/app/frontend/android/app/build.gradle`, rebuilding, and uploading the
   new AAB.

## Keystore backup (DO THIS NOW)

The keystore + credentials in `/app/dist/keystore/` are the ONLY thing that
lets you publish updates to the same Play Store listing. Copy them to a
password manager / encrypted vault / offline drive **right now**.

* Keystore: `/app/dist/keystore/rayfuel-release.jks`
* Credentials: `/app/dist/keystore/CREDENTIALS.txt`

`/app/frontend/android/keystore.properties` and `/app/dist/keystore/` are
both listed in `.gitignore`, so they will not be pushed to any Git remote.

## Installing an APK directly on a phone

Open `${REACT_APP_BACKEND_URL}/api/mobile/apk` in your Android Chrome. When
Android prompts, allow "Install unknown apps" for Chrome, then open the file.

## Toolchain (already installed in this pod)

* JDK 21 (Temurin) — `/usr/lib/jvm/temurin-21-jdk-arm64`
* Android SDK — `/root/android-sdk`  (cmdline-tools, platform-tools,
  platforms;android-34, build-tools;34.0.0)
* qemu-user-static — the pod is ARM64 but Google only publishes x86_64
  build-tools binaries; `qemu-x86_64-static` executes them transparently.
* aapt2 shim — `/root/android-shims/aapt2` wraps the SDK's aapt2 in qemu.
  Passed to Gradle via `-Pandroid.aapt2FromMavenOverride`.

If a fresh pod ever loses these (Android SDK / qemu / shims), re-run the
setup commands from the previous version of this doc — the release keystore
itself lives in `/app/dist/` and survives.

## iOS

The Xcode project is scaffolded at `/app/frontend/ios/`. Building an `.ipa`
requires macOS + Xcode + an Apple Developer account, so the actual archive
step must happen on a Mac.

```bash
cd frontend
yarn && DISABLE_ESLINT_PLUGIN=true CI=false yarn build
npx cap sync ios
npx cap open ios     # opens Xcode
```

Then Product → Archive in Xcode.
