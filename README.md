# Bloxxy Roblox Instrumentation APK

> **Ban warning:** Repackaging or instrumenting Roblox changes the APK signature, manifest, native libraries, and process memory; Roblox anti-cheat or integrity systems may detect it and may suspend or terminate accounts. Use only accounts you are prepared to lose and only devices and applications you are authorized to test.

This repository contains a complete, non-root Android 17+ repackaging pipeline for `com.roblox.client`. It merges the split APK bundle, embeds Frida Gadget in `lib/<abi>/`, injects `System.loadLibrary("<gadget>")` into the Application entry point through SMALI, adds an in-process floating overlay, aligns at 16 KiB, signs with APK Signature Scheme v2 and v3, and verifies every critical property before publishing an APK.

All build work can run on GitHub-hosted runners. The target `.apkm` is downloaded only inside the runner, never committed or uploaded as an input artifact.

## Repository layout

```text
.
├── .github/
│   └── workflows/
│       ├── build-apk.yml
│       ├── build-root-helper.yml
│       └── static-checks.yml
├── .gitignore
├── HOW_TO_EXECUTE_CODE.md
├── README.md
├── TROUBLESHOOTING_ANDROID17.md
├── build_apk.sh
├── frida-gadget-listen.config
├── frida-gadget.config
├── overlay.js
├── payload_example.js
├── root-helper/
│   ├── AndroidManifest.xml
│   ├── res/
│   │   └── values/
│   │       └── strings.xml
│   └── src/
│       └── com/
│           └── bloxxy/
│               └── roothelper/
│                   └── MainActivity.java
└── scripts/
    ├── build_root_helper.sh
    ├── get_release_asset.py
    ├── inspect_input.py
    ├── prepare_decoded.py
    └── verify_apk.py
```

## Build on GitHub Actions

The workflow `.github/workflows/build-apk.yml` performs the complete build on `ubuntu-latest`:

1. Installs JDK 17, Python 3.12, and Android SDK Build-Tools 35.0.0.
2. Downloads Apktool, APKEditor, and Frida Gadget (`latest-major:17` by default) from their GitHub releases on the runner.
3. Downloads the target `.apkm` inside `$RUNNER_TEMP`:

   `https://github.com/wowmancode/ilovebloxxing/releases/download/bloxxy/com.roblox.client_2.749.1427-24086_3arch_4ad3c134cec29bbbf7c4178b3cdb71f6_apkmirror.com.apkm`

4. Runs `build_apk.sh` with APKEditor, Apktool, `zipalign -P 16`, `apksigner`, and independent verification.
5. Publishes the signed APK, its `.sha256` file, and its `.verify.json` report to a GitHub Release (`bloxxy-build` by default for manual runs, or the pushed tag name), or uploads them as an Actions artifact when `release_tag` is cleared.

### Trigger from the web UI

1. Open the repository's **Actions** tab.
2. Select **Build Instrumented Roblox APK**.
3. Click **Run workflow**.
4. Keep the default `apkm_url` or override it.
5. Select the build options:

| Input | Default | Effect |
| --- | --- | --- |
| `apkm_url` | target release URL | Downloaded only inside the runner |
| `frida_version` | `latest-major:17` | Resolves the newest 17.x release with Gadgets for the required ABIs; exact versions are also accepted |
| `apktool_version` | `latest` | Apktool release to download; accepts `latest` or an exact version |
| `apkeditor_version` | `latest` | APKEditor release to download; accepts `latest` or an exact version |
| `build_tools_version` | `35.0.0` | Must be >= 35.0.0 for `zipalign -P` |
| `debuggable` | `false` | Sets `android:debuggable="true"` and enables `run-as` |
| `no_armv7` | `false` | If false, `armeabi-v7a` is required and verified |
| `rename_gadget` | `false` | Emits `libbloxxcore.so` instead of `libfrida-gadget.so` |
| `listen_mode` | `false` | Uses `frida-gadget-listen.config` (loopback port 27183) instead of script mode |
| `diagnostic` | `false` | Shows visible startup-stage Toasts in the overlay for no-ADB troubleshooting |
| `in_app_overlay` | `false` | Attaches the console inside the Roblox Activity window instead of using `TYPE_APPLICATION_OVERLAY` |
| `absolute_overlay` | `false` | Writes the overlay to the primary user's app-private files directory before Gadget loads |
| `build_label` | empty | Optional filename label, for example `redfinger` |
| `release_tag` | `bloxxy-build` | Creates or updates this Release with the signed APK, checksum, and verification report; clear it to use an Actions artifact instead |

### Trigger from the command line

```bash
gh workflow run build-apk.yml \
  --repo wowmancode/ilovebloxxing \
  -f frida_version=latest-major:17 \
  -f rename_gadget=true \
  -f debuggable=false
```

Build the script-mode variant with the bundled overlay:

```bash
gh workflow run build-apk.yml \
  --repo wowmancode/ilovebloxxing \
  -f listen_mode=false
```

Build the listen-mode variant:

```bash
gh workflow run build-apk.yml \
  --repo wowmancode/ilovebloxxing \
  -f listen_mode=true
```

Pushing a tag matching `v*` also runs the build and publishes the APK, checksum, and verification report to that GitHub Release.

### Persistent signing secrets

Without repository secrets, `build_apk.sh` explicitly generates an ephemeral development keystore inside the runner and logs that fact. Each workflow run therefore produces a differently signed APK, so updating an installed repackaged APK requires uninstalling it first.

To keep a stable signing identity across workflow runs, configure these repository secrets:

| Secret | Purpose |
| --- | --- |
| `ANDROID_KEYSTORE_BASE64` | Base64-encoded keystore file |
| `ANDROID_KEYSTORE_PASSWORD` | Keystore password |
| `ANDROID_KEY_ALIAS` | Private-key alias |
| `ANDROID_KEY_PASSWORD` | Key password |

If `ANDROID_KEYSTORE_BASE64` is set, the workflow decodes it to `$RUNNER_TEMP/release.keystore` with mode `600`, passes it with `--keystore`, and does not upload it. Missing credentials for a supplied keystore hard-fail the build.

## Bloxxy Root Helper

For rooted cloud-phone instances such as Redfinger, `.github/workflows/build-root-helper.yml` builds a standalone `com.bloxxy.roothelper` APK:

- Release: `bloxxy-root-helper`
- APK: `bloxxy-root-helper.apk`

The helper is pure Java/Android framework code with no native libraries, so it runs on ARM and x86 cloud-phone images, including Android 12. On launch it probes `su`; when Redfinger prompts for root access, grant it.

Controls:

- `Check Root` runs `su -c id` and reports whether UID 0 was obtained.
- `Grant Roblox Overlay Permission` runs the root `appops` command for `SYSTEM_ALERT_WINDOW`.
- `Launch Bloxxy Roblox` and `Force Stop Bloxxy Roblox` control `com.roblox.client`.
- `Write Payload to Roblox` copies the payload editor contents to:
  - `/data/local/tmp/bloxxy_payload.js` (world-readable)
  - every `/data/user/*/com.roblox.client/files/payload.js` (owned by the Roblox app UID where possible)
- `Run Root Command` executes arbitrary shell text through `su -c` and prints stdout/stderr in the app.

The helper does not contain Roblox code and does not execute JavaScript inside Roblox by itself. After writing a payload, launch Bloxxy Roblox, open its `BLOX` overlay, enter `files/payload.js`, and tap `Run File`.

To run the workflow manually:

```bash
gh workflow run build-root-helper.yml \
  --repo wowmancode/ilovebloxxing \
  -f release_tag=bloxxy-root-helper
```

## Local prerequisites

Install:

- Bash 4 or newer.
- JDK 17 and `keytool`.
- Python 3.10 or newer.
- Android SDK Build-Tools 35.0.0 or newer, containing `zipalign`, `apksigner`, and `aapt2`.
- The latest stable Apktool (2.11.x or newer) as a JAR or CLI.
- The latest stable APKEditor JAR for split-bundle merging.
- Frida Gadget 16.5 or newer; 17.x is preferred.
  - `frida-gadget-<version>-android-arm64.so` (or `.so.xz`)
  - `frida-gadget-<version>-android-arm.so` (or `.so.xz`) when building `armeabi-v7a`
  - `frida-gadget-<version>-android-x86_64.so` (or `.so.xz`) when the target contains `lib/x86_64`
  - `frida-gadget-<version>-android-x86.so` (or `.so.xz`) when the target contains `lib/x86`
- The target Roblox `.apkm` bundle or an already merged standalone APK.

No target APK or tool binary is stored in this repository. `build_apk.sh` never downloads anything.

## Local build

Set up signing credentials:

```bash
export KEYSTORE_PASSWORD='your-keystore-password'
export KEY_PASSWORD='your-key-password'
export KEY_ALIAS='your-key-alias'
```

Build with both ABIs, Gadget renaming, and a persistent keystore:

```bash
bash ./build_apk.sh \
  --input /path/to/com.roblox.client_2.749.1427-24086_3arch_4ad3c134cec29bbbf7c4178b3cdb71f6_apkmirror.com.apkm \
  --gadget-arm64 /path/to/frida-gadget-17.2.17-android-arm64.so.xz \
  --gadget-arm /path/to/frida-gadget-17.2.17-android-arm.so.xz \
  --gadget-x86_64 /path/to/frida-gadget-17.2.17-android-x86_64.so.xz \
  --gadget-x86 /path/to/frida-gadget-17.2.17-android-x86.so.xz \
  --apktool /path/to/apktool_2.11.1.jar \
  --apkeditor /path/to/APKEditor.jar \
  --keystore /path/to/release.keystore \
  --rename-gadget \
  --output dist/roblox-bloxxy.apk
```

Build an arm64-only APK:

```bash
bash ./build_apk.sh \
  --input /path/to/roblox.apkm \
  --gadget-arm64 /path/to/frida-gadget-17.2.17-android-arm64.so.xz \
  --apktool /path/to/apktool_2.11.1.jar \
  --apkeditor /path/to/APKEditor.jar \
  --no-armv7 \
  --output dist/roblox-bloxxy-arm64.apk
```

Build a debuggable APK for `run-as` file staging:

```bash
bash ./build_apk.sh \
  --input /path/to/roblox.apkm \
  --gadget-arm64 /path/to/frida-gadget-17.2.17-android-arm64.so.xz \
  --gadget-arm /path/to/frida-gadget-17.2.17-android-arm.so.xz \
  --apktool /path/to/apktool_2.11.1.jar \
  --apkeditor /path/to/APKEditor.jar \
  --debuggable \
  --output dist/roblox-bloxxy-debuggable.apk
```

If `--keystore` is omitted, the script generates a development keystore under the work directory, logs the generation, and copies it next to the final APK as `<output>.dev.keystore` with mode `600`. Set `BLOXXY_EMIT_DEV_KEYSTORE=0` to suppress that copy.

### Required feature flags

| Flag | Behavior |
| --- | --- |
| `--keystore PATH` | Uses an existing keystore. A missing file or missing credentials is a hard failure. |
| `--debuggable` | Sets `android:debuggable="true"` in the decoded manifest. |
| `--no-armv7` | Explicitly opts out of requiring and verifying `armeabi-v7a`. |
| `--rename-gadget` | Uses `libbloxxcore.so` (or `RENAMED_GADGET_NAME`) and updates SMALI, config, overlay path, and verification. |
| `--in-app-overlay` | Attaches the console to the Roblox Activity via `addContentView` instead of an overlay window. |
| `--diagnostic` | Enables visible stage Toasts for no-ADB diagnosis. |
| `--absolute-overlay` | Writes the overlay to `/data/user/0/com.roblox.client/files/bloxxy_overlay.js` before Gadget loads and points script mode at that absolute path. |

Additional options include `--input`, `--output`, `--work-dir`, `--keep-work`, `--gadget-name`, `--gadget-arm64`, `--gadget-arm`, `--gadget-x86_64`, `--gadget-x86`, `--apktool`, `--apkeditor`, `--config`, `--listen`, `--overlay`, and `--payload`.

### Build outputs

After every check passes, the script atomically publishes:

- `dist/roblox-bloxxy.apk` (or the path given by `--output`)
- `dist/roblox-bloxxy.apk.sha256`
- `dist/roblox-bloxxy.apk.verify.json`

No final APK is written if any stage fails.

## Install on a non-rooted Android 17+ device

```bash
adb devices
adb install -r dist/roblox-bloxxy.apk
```

If Google Play Roblox is already installed, its signing certificate differs from the rebuilt APK. Android rejects an in-place update:

```bash
adb uninstall com.roblox.client
adb install dist/roblox-bloxxy.apk
```

Uninstalling removes the existing app data for `com.roblox.client`.

Launch Roblox. On first run, the overlay script checks `Settings.canDrawOverlays()` and attempts to open `Settings.ACTION_MANAGE_OVERLAY_PERMISSION` for `package:com.roblox.client`. If the intent is blocked or no-ops, grant the permission manually:

`Settings > Apps > Special access > Display over other apps > Roblox > Allow permission`

Or grant the app-op over adb without root:

```bash
adb shell appops set com.roblox.client SYSTEM_ALERT_WINDOW allow
```

Verify the overlay and default payload:

```bash
adb logcat -c
adb logcat -v threadtime BLOXXY_OVERLAY:V BLOXXY_PAYLOAD:V '*:S'
```

Tap the floating `BLOX` button. The multiline field is prefilled with `payload_example.js`. Tap `Eval Text` to execute it. The log should contain:

```text
BLOXXY_PAYLOAD: Default payload executed; benign TextUtils.isEmpty hook installed
```

Full payload-delivery instructions are in [HOW_TO_EXECUTE_CODE.md](HOW_TO_EXECUTE_CODE.md).

## Pipeline implementation

`build_apk.sh` follows the fixed method:

1. **Inspect and stage input**
   - `scripts/inspect_input.py` recognizes a standalone APK, split directory, or `.apkm` bundle.
   - Nested `.apk` members are extracted using flat basenames only, preventing archive path traversal.
   - A split config APK without `classes*.dex` is accepted as a split member; a lone split APK passed as the main input is rejected.
2. **Merge splits with APKEditor**
   - All base and `split_*.apk` files are merged into one standalone APK before decode.
   - If APKEditor is absent or all merge forms fail, the build hard-fails and prints the APKEditor logs and manual command.
3. **Decode with apktool**
   - All `smali`, `smali_classes2`, and later dex directories are preserved. `--only-main-classes` is never used.
4. **Patch the decoded tree**
   - `scripts/prepare_decoded.py` validates `package="com.roblox.client"`.
   - A still-split manifest (`android:split`, `isSplitRequired="true"`, or split type requirements without a merge) is rejected.
   - `INTERNET` and `SYSTEM_ALERT_WINDOW` permissions are added if absent.
   - `android:extractNativeLibs="true"` is forced. With `--debuggable`, `android:debuggable="true"` is also set.
   - The Application class is resolved from `android:name` and searched in every `smali*` directory.
   - `System.loadLibrary("<gadget>")` is injected at the start of Application `<clinit>()V`. If `<clinit>` is absent, one is created. If the manifest uses the framework default Application, a small `com.roblox.client.BloxxyApplication` subclass is synthesized and referenced in the manifest.
   - `apktool.yml` gets `so` in `doNotCompress`; later `strip-signatures` also forces every `lib/**/*.so` entry to be stored uncompressed.
   - `payload_example.js` is JSON-encoded into the first sentinel in `overlay.js`.
   - The Gadget config is normalized to Frida 17's schema: `runtime` is the enum string `"qjs"`, script mode uses `lib<gadget>.overlay.so` plus `on_change: "reload"`, and unsupported legacy `java`/`log` keys are removed.
   - With `--absolute-overlay`, `BloxxyBootstrap.prepareOverlay()` is generated in SMALI and called before `System.loadLibrary`; it writes the rendered overlay to the primary user's app-private files directory.
5. **Inject native assets**
   - `libfrida-gadget.so` (or `libbloxxcore.so` with `--rename-gadget`), `lib<gadget>.config.so`, and `lib<gadget>.overlay.so` are copied into every required ABI directory.
   - Missing `lib/arm64-v8a` is a hard failure. Missing `lib/armeabi-v7a` is a hard failure unless `--no-armv7` is passed.
   - If the merged APK contains `lib/x86_64` or `lib/x86`, matching Gadgets are injected and verified there as well. Unsupported ABI directories hard-fail the build.
6. **Rebuild**
   - `apktool b` rebuilds the standalone APK with `--use-aapt2` when supported.
7. **Strip, align, and sign**
   - Old `META-INF` signature entries are removed.
   - All `.so` entries are stored uncompressed.
   - `zipalign -P 16 -f 4` aligns the APK, followed by `zipalign -c -P 16 4`.
   - `apksigner` signs with APK Signature Scheme v2 and v3 explicitly enabled and v4 disabled. Depending on the `apksigner` version and manifest `minSdkVersion`, a v1 JAR signature may be omitted.
8. **Verify**
   - `scripts/verify_apk.py` independently parses the final APK:
     - ZIP integrity and required ABI entries.
     - Gadget ELF class, machine, and `PT_LOAD` alignment (`0x4000` minimum for 64-bit `arm64-v8a`/`x86_64`, `0x1000` minimum for 32-bit `armeabi-v7a`/`x86`).
     - Config JSON mode, loopback/port rules, Frida 17 `runtime: "qjs"`, and absence of unsupported legacy keys.
     - Overlay controls and embedded payload content.
     - DEX structure and the exact target class's `<clinit>`: `const-string "<gadget>"` immediately followed by `System.loadLibrary(String)`.
     - Stored `.so` local-header data offsets at 16 KiB boundaries plus `zipalign -c -P 16 4`.
     - Compiled binary manifest fields through `aapt2 dump xmltree`: package, permissions, `extractNativeLibs=true`, and optional `debuggable=true`.
     - `apksigner verify --verbose --print-certs`: both v2 and v3 must report `true`.

## Gadget modes and configuration

### Primary script mode

`frida-gadget.config`:

```json
{
  "interaction": {
    "type": "script",
    "path": "libfrida-gadget.overlay.so",
    "on_change": "reload"
  },
  "runtime": "qjs"
}
```

In Frida 17.31.1, Gadget's `Config` class serializes `runtime` as a `ScriptRuntime` enum string (`"qjs"`) and defines no `java` or `log` objects. The Android Java bridge is provided automatically by the Gadget runtime when the script uses `Java.perform`. Older guides that use `"runtime": {"type": "qjs"}` or `"java": {"enabled": true}` can cause config rejection; the pipeline strips those legacy keys during rendering.

Gadget loads the bundled overlay at startup. The overlay waits for the Android Application context, checks overlay permission, attaches the floating button, and offers:

- `Run File`: reads a UTF-8 file through the app process and executes it.
- `Eval Text`: executes the multiline field with `new Function(source)` in try/catch.
- `Grant Permission`: fires `Settings.ACTION_MANAGE_OVERLAY_PERMISSION`.
- `Reload`: re-reads the last file or re-evaluates the last source.

The overlay logs under the fixed tag `BLOXXY_OVERLAY`. The default payload logs under `BLOXXY_PAYLOAD`.

If `SYSTEM_ALERT_WINDOW` permission is unavailable, `WindowManager.addView` fails, or the Roblox Activity sets `PRIVATE_FLAG_HIDE_NON_SYSTEM_OVERLAY_WINDOWS`, the script automatically falls back to adding the same console inside the Roblox Activity with `Activity.addContentView`. `--in-app-overlay` forces that mode from startup, which is useful on cloud phones where floating overlay windows are hidden or cannot be granted.

### Listen mode and local-socket fallback

`frida-gadget-listen.config`:

```json
{
  "interaction": {
    "type": "listen",
    "address": "127.0.0.1",
    "port": 27183,
    "on_port_conflict": "fail",
    "on_load": "resume"
  },
  "runtime": "qjs"
}
```

This variant does not bind the default Frida port `27042`, binds loopback only, and resumes app startup immediately. Once installed, arbitrary payloads can be attached without rebuilding:

```bash
adb forward tcp:27183 tcp:27183
frida -H 127.0.0.1:27183 -n Gadget -l payload_example.js
```

Switching an existing APK from script mode to listen mode requires a rebuild because the configuration is packaged into `lib/<abi>/` and cannot be changed at runtime by an untrusted app.

## Android 17 notes

### 16 KiB page size

- The workflow defaults to the newest Frida 17.x Android Gadget and fails if the selected version is older than 16.5.
- `verify_apk.py` parses ELF program headers and requires `PT_LOAD` alignment `0x4000` or larger for 64-bit `arm64-v8a` and `x86_64`.
- `armeabi-v7a` and `x86` are checked against a 4 KiB minimum because Android's 16 KiB page-size devices are 64-bit; the 32-bit gadgets are still verified for valid class, machine, and page alignment.
- `zipalign -P 16` aligns every stored `.so` at a 16 KiB boundary, and both the Python offset check and `zipalign -c -P 16 4` must pass.
- Use Android SDK Build-Tools 35.0.0 or newer; older `zipalign` binaries do not accept `-P`.

### Scoped storage

- The manifest does not request broad external-storage permissions.
- Payloads can be entered directly in the overlay text field.
- `/data/local/tmp` files can be made world-readable with `chmod 644` without storage permissions.
- App-private files are available through `files/<name>` or `$FILES/<name>` in the `Run File` field.
- Editing `payload_example.js` and rebuilding updates the embedded default without needing any device file access.

### Per-app SELinux sandbox

- Roblox runs as an untrusted app with its own UID and SELinux domain.
- The app cannot write to its installed `lib/<abi>/` directory after installation; Gadget, its config, and the overlay are packaged as `lib*.so` files so `extractNativeLibs="true"` extracts them during install.
- Reading `/data/local/tmp` depends on the device policy for `untrusted_app` reading `shell_data_file`; `0644` is not sufficient if SELinux denies it. The overlay text field, `run-as`-staged app-private files, and listen mode do not rely on that label.

### Overlay permission and window type

- The overlay uses `Settings.canDrawOverlays(context)` and `Settings.ACTION_MANAGE_OVERLAY_PERMISSION`.
- On API 26+, it creates `TYPE_APPLICATION_OVERLAY`; a `TYPE_PHONE` fallback exists for older APIs.
- The collapsed floating button keeps `FLAG_NOT_FOCUSABLE`. Opening the panel clears that flag so the multiline `EditText` can receive keyboard input; collapsing restores it.
- All View and WindowManager mutations are posted to the main looper through `Java.scheduleOnMainThread` or a `Handler` on `Looper.getMainLooper()`.

### Native library extraction

App Bundle builds often set `android:extractNativeLibs="false"`. In that mode native libraries may be mapped directly from the APK, and the config and overlay files are not guaranteed to exist as separate files beside the library. This pipeline forces `android:extractNativeLibs="true"` and verifies the compiled manifest.

### Frida versions and Gadget behavior

- Frida 16.5+ introduced 16 KiB-compatible Android builds; 17.x is preferred and is the workflow default.
- Frida 17 Java bridge APIs used by the overlay include `Java.perform`, `Java.use`, `Java.registerClass`, `Java.scheduleOnMainThread`, and overload wrappers.
- Frida 17.31.1 supports `interaction.type = "script"`, `on_change: "reload"`, and `runtime: "qjs"`. Its Gadget `Config` has no `java` or `log` keys; the Android Java bridge is available from the runtime.
- On Android, Gadget derives the config filename from the loaded library basename (`lib<name>.config.so` in this pipeline). If a specific 17.x build ignores a renamed config, use `--gadget-name frida-gadget` or the listen-mode variant.
- Frida 17.31.1 resolves relative script paths against the Gadget directory (`Path.get_dirname(gadget_path)`), so the bundled overlay beside `lib<name>.config.so` is found without relying on process CWD. `--absolute-overlay` remains available as a fallback for primary-user app-private storage.

## Android 17 unknowns: if Android 17 blocks X, do Y

- **If Android 17 blocks or no-ops `ACTION_MANAGE_OVERLAY_PERMISSION`:** open `Settings > Apps > Special access > Display over other apps > Roblox`, or run `adb shell appops set com.roblox.client SYSTEM_ALERT_WINDOW allow`. The overlay script polls `Settings.canDrawOverlays` every second and attaches once permission is granted.
- **If Android 17 blocks the app from launching Settings from the background:** keep Roblox foregrounded, wait for the delayed permission prompt, or use the manual Settings path or adb app-op grant above.
- **If Android 17 blocks reading `/data/local/tmp` through SELinux:** use the overlay text field, stream the payload through `run-as` into `files/payload.js` on a `--debuggable` build, or use the listen-mode APK.
- **If Android 17 rejects the overlay window type or flags:** the script still uses `TYPE_APPLICATION_OVERLAY` and `FLAG_NOT_FOCUSABLE` as its base contract; inspect `WindowManager`, `SecurityException`, and `BadTokenException` in logcat. A collapsed non-focusable window has the narrowest permission requirements.
- **If Roblox or a cloud-phone image hides overlay windows:** the script detects `PRIVATE_FLAG_HIDE_NON_SYSTEM_OVERLAY_WINDOWS` and falls back to an in-Activity console via `addContentView`. Build with `-f in_app_overlay=true` to force in-app mode from startup, and `-f diagnostic=true` to show stage Toasts without ADB.
- **If Android 17 blocks sideloading through Advanced Protection:** on an unmanaged device you control, temporarily disable Advanced Protection in `Settings > Security & privacy > Advanced protection`, allow the installer source, install the APK, then re-enable the setting. Managed-device policy cannot be overridden locally.
- **If Android 17 states a Play Store or signature conflict:** the repackaged APK cannot update or be updated by the Play Store version because the signing certificate differs. Uninstall the store version before installing the rebuilt APK, or keep them on separate devices/users.
- **If Android 17 rejects native libraries for 16 KiB alignment:** use Frida >= 16.5 (17.x preferred), Build-Tools >= 35.0.0, confirm `readelf -lW` shows `Align 0x4000` on 64-bit gadgets, and rebuild without post-signing recompression.
- **If Android 17 changes how split bundles are installed:** keep the `.apkm` as input so APKEditor merges all config splits into one standalone APK; an unmerged base APK is rejected by the decode stage.
- **If Android 17 ignores a renamed Gadget config:** rebuild with `--gadget-name frida-gadget`, or use the listen-mode APK. The script can be loaded over the forwarded socket without repackaging.
- **If Android 17 requires stricter signature verification:** the pipeline always emits and verifies v2 and v3. Re-sign with the same keystore and Build-Tools >= 35.0.0 if a custom signer removed either block.

## Frida 16+ API notes

- Overlay UI uses `WindowManager.LayoutParams`, `TYPE_APPLICATION_OVERLAY`, `FLAG_NOT_FOCUSABLE`, `Gravity`, `GradientDrawable`, and `EditText` through the Java bridge.
- View callbacks use `Java.registerClass` implementing `View$OnClickListener` and `View$OnTouchListener`.
- Payload execution uses the required `new Function(source)` mechanism inside try/catch; errors are written to logcat and displayed in the panel.
- Native instrumentation uses `Module.findBaseAddress` and `Memory.*`; no Roblox offsets are bundled or hardcoded. `payload_example.js` contains a clearly marked user-offset placeholder.
- QuickJS has no Node.js `require`, `fs`, or `path`. File reads from `Run File` use Java `File`, `FileInputStream`, `InputStreamReader`, and `BufferedReader`.

## Detectability mitigations

The build and runtime provide several optional reductions in obvious indicators:

- **Rename the Gadget library:** `--rename-gadget` changes the SMALI `loadLibrary` argument, the ELF filenames, config filename, and overlay path from `frida-gadget` to `bloxxcore` (or `RENAMED_GADGET_NAME`).
- **Remove debug symbols:** before embedding, run `llvm-strip --strip-debug` on copies of the Gadget binaries. Keep the original files for verification.
- **Scrub obvious ASCII strings:** a same-length binary substitution can replace literal `frida` markers before packaging, for example replacing `frida-gadget` with `core-runtime` in both gadget copies. Same-length scrubbing can break a Gadget build that relies on internal identity strings, so verify loading and config lookup on the chosen version.
- **Avoid the default listener:** script mode opens no network listener. Listen mode binds only `127.0.0.1:27183`, uses `on_port_conflict: "fail"`, and never binds `0.0.0.0` or port `27042`.
- **Keep the overlay compact and unbranded:** the collapsed view is a small `BLOX` button with `FLAG_NOT_FOCUSABLE`; the console panel is hidden until tapped and uses no vendor text. Edit `overlay.js` to change `BLOX` or the panel title.
- **Avoid `--debuggable` for normal builds:** use debuggable builds only when `run-as` file staging is required.
- **Use persistent signing material for updates:** reusing one keystore avoids unnecessary uninstall/reinstall churn and keeps the signing identity consistent across builds.

## Known limitations and detection surface

- Roblox's engine is native and changes across releases. The pipeline never hardcodes Application class names, DEX locations, or native offsets; it resolves the Application class from the manifest at build time and refuses to continue when the class is missing.
- Roblox can change its resource format, split layout, or Application entry point in a future release. Re-run the workflow against the new `.apkm`; APKEditor, Apktool, decode validation, and DEX verification will hard-fail if the assumptions no longer hold.
- Repackaging changes the APK signing certificate, manifest attributes, native library list, and loaded process image. These are detectable properties regardless of library renaming.
- Frida Gadget causes additional mapped code and threads inside the Roblox process. The Java bridge and native hooks are visible to in-process integrity checks.
- `SYSTEM_ALERT_WINDOW` overlays are enumerable by the system and by the same process; `FLAG_NOT_FOCUSABLE` reduces input interference but does not hide the window from inspection.
- The pipeline injects `arm64-v8a`, `armeabi-v7a` unless disabled, and `x86_64`/`x86` whenever those ABI directories are present in the merged APK. Unsupported ABI directories cause a hard failure instead of an uninstrumented build.
- A non-root app cannot modify its installed native libraries or bypass its SELinux domain. File reads are limited to paths permitted to the app UID and domain.
- The listen-mode choice is packaged into the APK, so switching from script mode to listen mode requires one rebuild; after that, scripts can be loaded over the forwarded loopback socket without rebuilding.
- Overlay `Eval Text` runs on the Android main thread. Synchronous long-running payloads block the overlay and game UI.
- QuickJS payloads cannot use Node.js modules. Use the Frida Java and native APIs available in the Gadget process.
- In script mode, relative overlay paths rely on the Gadget build resolving the path relative to its config file. `--absolute-overlay` removes that dependency on the primary user by writing the overlay to `/data/user/0/com.roblox.client/files/bloxxy_overlay.js` before Gadget loads; secondary-user profiles still need listen mode or a custom install wrapper.

## More documentation

- [HOW_TO_EXECUTE_CODE.md](HOW_TO_EXECUTE_CODE.md): runtime input paths, overlay controls, native offset placeholder, and listen-mode socket usage.
- [TROUBLESHOOTING_ANDROID17.md](TROUBLESHOOTING_ANDROID17.md): per-symptom fallbacks and exact logcat, `dumpsys`, `appops`, `zipalign`, `readelf`, and `apksigner` commands.

