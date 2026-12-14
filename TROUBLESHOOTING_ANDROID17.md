# Troubleshooting on Android 17+

This guide covers the instrumentation pipeline, overlay flow, Gadget loading, script access, signing, 16 KiB page alignment, and Android 17 device policies.

## Capture the right logs first

Clear logcat, reproduce the failure, and capture the full stream:

```bash
adb logcat -c
adb logcat -v threadtime > logcat.txt
```

Run one command at a time while reproducing the problem, then interrupt the capture with Ctrl-C.

The exact filters that matter:

```bash
# Overlay and payload tags only
adb logcat -v threadtime BLOXXY_OVERLAY:V BLOXXY_PAYLOAD:V '*:S'

# Loader, Gadget, overlay, SELinux, and fatal exceptions
adb logcat -v threadtime | grep -E 'BLOXXY_OVERLAY|BLOXXY_PAYLOAD|[Ff]rida|Gadget|UnsatisfiedLinkError|dlopen|linker|avc: denied|AndroidRuntime|FATAL EXCEPTION|WindowManager|BadTokenException|SecurityException|SYSTEM_ALERT_WINDOW'

# Native crash buffer
adb logcat -b crash -v threadtime
```

On Windows PowerShell, write the log to a file and filter it:

```powershell
adb logcat -v threadtime > logcat.txt
Select-String -Path logcat.txt -Pattern 'BLOXXY_OVERLAY|BLOXXY_PAYLOAD|Frida|Gadget|UnsatisfiedLinkError|dlopen|avc: denied|AndroidRuntime|FATAL EXCEPTION|WindowManager|BadTokenException|SecurityException'
```

Package and device state:

```bash
adb shell getprop ro.build.version.sdk
adb shell getprop ro.product.cpu.abilist
adb shell dumpsys package com.roblox.client | grep -E 'versionName|primaryCpuAbi|secondaryCpuAbi|nativeLibraryDir|debuggable|SYSTEM_ALERT_WINDOW'
adb shell cmd appops get com.roblox.client SYSTEM_ALERT_WINDOW
```

## Overlay permission denied or overlay never appears

Symptoms:

- No floating `BLOX` button after granting permission.
- `SecurityException`, `BadTokenException`, or `permission denied for window type 2038`.
- `Settings.canDrawOverlays()` remains false.

Checks:

```bash
adb shell cmd appops get com.roblox.client SYSTEM_ALERT_WINDOW
adb shell dumpsys package com.roblox.client | grep -i SYSTEM_ALERT_WINDOW
adb logcat -v threadtime BLOXXY_OVERLAY:V '*:S'
```

Fallbacks:

1. Open the explicit Settings page:

```bash
adb shell am start -a android.settings.action.MANAGE_OVERLAY_PERMISSION -d package:com.roblox.client
```

2. Navigate manually:

`Settings > Apps > Special access > Display over other apps > Roblox > Allow permission`

3. Grant the app-op directly over adb (no root):

```bash
adb shell appops set com.roblox.client SYSTEM_ALERT_WINDOW allow
```

4. Force-stop and relaunch Roblox so the overlay script reruns its permission poll:

```bash
adb shell am force-stop com.roblox.client
adb shell monkey -p com.roblox.client -c android.intent.category.LAUNCHER 1
```

If the automatic `ACTION_MANAGE_OVERLAY_PERMISSION` intent no-ops, the overlay script still polls every second. Grant the permission manually, return to Roblox without killing the process, and the overlay attaches when the poll observes the change.

## Cloud phone / Redfinger: no ADB and no visible button

Some cloud-phone images hide `TYPE_APPLICATION_OVERLAY` windows or do not grant `SYSTEM_ALERT_WINDOW` reliably. The pipeline supports a no-ADB, no-overlay-window variant that attaches the console directly inside the Roblox Activity with `Activity.addContentView`.

Dispatch a diagnostic build:

```bash
gh workflow run build-apk.yml \
  --repo wowmancode/ilovebloxxing \
  -f apkm_url='https://github.com/wowmancode/ilovebloxxing/releases/download/bloxxy/com.roblox.client_2.749.1427-24086_3arch_4ad3c134cec29bbbf7c4178b3cdb71f6_apkmirror.com.apkm' \
  -f frida_version=latest-major:17 \
  -f in_app_overlay=true \
  -f diagnostic=true \
  -f absolute_overlay=true \
  -f build_label=redfinger \
  -f release_tag=bloxxy-redfinger
```

Install the resulting APK after uninstalling the previous repackaged build. With `diagnostic=true`, visible Toasts report the stages:

- `Bloxxy: script loaded`
- `Bloxxy: permission granted` or `Bloxxy: permission not granted`
- `Bloxxy: in-app fallback: forced in-app mode`
- `Bloxxy: in-app button attached`

If the first Toast appears, Gadget and the overlay script are running; if the final Toast appears, the `BLOX` button is attached inside the game window and does not depend on `Display over other apps`.

If no `Bloxxy:` Toast appears at all, the script did not load. Check that the installed APK was built with all target ABIs injected (`arm64-v8a`, `armeabi-v7a`, and `x86_64`/`x86` when present), and use `absolute_overlay=true` so the script path does not depend on Gadget's relative-path resolution.

## `ACTION_MANAGE_OVERLAY_PERMISSION` opens nothing

Android 17 may tighten background activity starts or change how special-access screens are routed.

Checks:

```bash
adb shell am start -W -a android.settings.action.MANAGE_OVERLAY_PERMISSION -d package:com.roblox.client
```

Fallbacks:

1. Use the manual Settings path:

`Settings > Apps > Special access > Display over other apps > Roblox`

2. Use the adb app-op route:

```bash
adb shell appops set com.roblox.client SYSTEM_ALERT_WINDOW allow
```

3. Launch Roblox once so it is foregrounded, then open Settings manually and return. The overlay's polling loop checks `Settings.canDrawOverlays` every second until it succeeds.

## Gadget not loaded or app exits at launch

Symptoms:

- `UnsatisfiedLinkError: dlopen failed: library "lib<name>.so" not found`.
- Roblox closes immediately after launch.
- `BLOXXY_OVERLAY` never appears in logcat.

Checks:

```bash
adb logcat -v threadtime | grep -E 'UnsatisfiedLinkError|dlopen|linker|FATAL EXCEPTION|AndroidRuntime|BLOXXY_OVERLAY|frida|Gadget'
adb shell dumpsys package com.roblox.client | grep -E 'primaryCpuAbi|secondaryCpuAbi|nativeLibraryDir'
adb shell getprop ro.product.cpu.abilist
unzip -l dist/roblox-bloxxy.apk | grep -E 'lib/(arm64-v8a|armeabi-v7a)/lib'
cat dist/roblox-bloxxy.apk.verify.json
```

Check the verification report:

```bash
python3 -m json.tool dist/roblox-bloxxy.apk.verify.json | grep -A12 '"dex"'
```

The report must show:

- `load_library_verified: true` for the actual Application class.
- `gadget.present: true` for the ABI reported by `primaryCpuAbi`.
- `checks.manifest.extractNativeLibs: true`.

Fallbacks:

1. If `primaryCpuAbi` is `x86` or `x86_64`, verify that the target `.apkm` included that ABI split and that the build log lists it in `Injected libfrida-gadget.so ... into:`. The current pipeline injects x86 and x86_64 Gadgets automatically when those directories are present.

2. If the app has `primaryCpuAbi=arm64-v8a` but the APK is missing `lib/arm64-v8a`, the input split set was incomplete. Re-run from the original `.apkm` with APKEditor enabled; do not pass a lone `base.apk`.

3. If `UnsatisfiedLinkError` names your renamed library (for example `libbloxxcore.so`), verify that the Application `<clinit>` uses the same basename:

```bash
unzip -l dist/roblox-bloxxy.apk | grep 'lib/arm64-v8a/lib'
```

4. If Gadget loads but no overlay appears, inspect the Gadget config and script path:

```bash
unzip -p dist/roblox-bloxxy.apk lib/arm64-v8a/libfrida-gadget.config.so
unzip -l dist/roblox-bloxxy.apk | grep '\.overlay\.so'
```

The config `interaction.path` must match the overlay filename in the same `lib/<abi>/` directory. With `--rename-gadget`, all three basenames change together (`libbloxxcore.so`, `libbloxxcore.config.so`, `libbloxxcore.overlay.so`).

5. If `extractNativeLibs` is false or missing, the config and overlay are not guaranteed to exist on disk. Rebuild with the unmodified `build_apk.sh`; it sets `android:extractNativeLibs="true"` and verification hard-fails if the built manifest does not contain it.

6. If the Application class in the manifest is the framework default, `prepare_decoded.py` synthesizes `com.roblox.client.BloxxyApplication` and updates the manifest. If a different class was named in the manifest but did not exist in any `smali*` directory, the build fails rather than injecting into an arbitrary class.

## Script unreadable or overlay script does not start

Symptoms:

- Gadget starts but no `BLOXXY_OVERLAY` messages appear.
- Logcat contains `No such file`, `EACCES`, `Failed to load script`, or Gadget script errors.
- `Run File` reports `File does not exist`, `File is not readable by the app process UID`, or `Path is a directory`.

Checks:

```bash
adb logcat -v threadtime | grep -E 'BLOXXY_OVERLAY|[Ff]rida|Gadget|script|No such file|EACCES|Permission denied|avc: denied'
unzip -p dist/roblox-bloxxy.apk lib/arm64-v8a/libfrida-gadget.config.so
unzip -l dist/roblox-bloxxy.apk | grep -E 'libfrida-gadget|overlay'
```

Fallbacks:

1. Confirm the config is in script mode:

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

   The Frida 17.31.1 Gadget `Config` class defines `runtime` as a `ScriptRuntime` enum serialized as the string `"qjs"` and has no `java` or `log` keys. An older config containing `"runtime": {"type": "qjs"}` or `"java": {"enabled": true}` can fail deserialization, causing Gadget to fall back to its default listen mode and never execute the overlay script.

2. Frida 17.31.1 resolves relative script paths against the Gadget directory. If a custom build or path fails, rebuild with `absolute_overlay=true`, use a readable absolute path, or use listen mode.

3. Use the overlay text field or the listen-mode local socket instead of file input.

4. For `Run File`, use `files/<name>` or `$FILES/<name>` to resolve through `Context.getFilesDir()` instead of guessing `/data/user/0`:

```bash
adb shell run-as com.roblox.client sh -c 'cat > files/payload.js' < payload_example.js
```

This command requires `--debuggable` / workflow input `debuggable: true`.

## App-private file access with `run-as` fails

Symptoms:

- `run-as: package 'com.roblox.client' is not debuggable`.
- `run-as: unknown package`.

Checks:

```bash
adb shell dumpsys package com.roblox.client | grep -i debuggable
```

Fallbacks:

1. Rebuild with `--debuggable` (workflow input `debuggable: true`) and reinstall.

2. If a non-debuggable build must stay in place, use the overlay text field, `/data/local/tmp` with mode `0644`, or listen mode.

3. A debuggable build changes the manifest and can itself alter client behavior; keep a separate non-debuggable build for testing.

## SELinux denial while reading a script

Symptoms:

- Logcat contains a line resembling:

```text
avc: denied { read } for name="payload.js" scontext=u:r:untrusted_app tcontext=u:object_r:shell_data_file
```

Checks:

```bash
adb logcat -d -v threadtime | grep 'avc: denied'
adb shell ls -lZ /data/local/tmp/payload.js
adb shell ls -lZ /storage/emulated/0/Android/data/com.roblox.client/files/
```

Fallbacks:

1. Use the overlay text field; it does not read an external file.

2. Use the app-private files directory with a debuggable build:

```bash
adb shell run-as com.roblox.client sh -c 'mkdir -p files && cat > files/payload.js' < payload_example.js
```

3. Pipe through `adb shell` so `shell` reads `/data/local/tmp` and `run-as` writes its own app data:

```bash
adb push payload_example.js /data/local/tmp/payload.js
adb shell 'cat /data/local/tmp/payload.js | run-as com.roblox.client sh -c "mkdir -p files && cat > files/payload.js"'
```

In the overlay, enter `files/payload.js` and tap `Run File`.

4. Use listen mode and load scripts over the forwarded local socket:

```bash
adb forward tcp:27183 tcp:27183
frida -H 127.0.0.1:27183 -n Gadget -l payload_example.js
```

5. Do not place scripts under `/sdcard` or other shared storage paths unless the app-specific external directory is used; scoped storage does not grant arbitrary filesystem access.

## Signature rejected or install failed

Symptoms:

- `INSTALL_PARSE_FAILED_NO_CERTIFICATES`.
- `INSTALL_FAILED_UPDATE_INCOMPATIBLE`.
- `INSTALL_FAILED_INVALID_APK`.
- Android reports the app was not installed.

Checks:

```bash
apksigner verify --verbose --print-certs dist/roblox-bloxxy.apk
cat dist/roblox-bloxxy.apk.verify.json
```

Expected signature report:

```text
Verified using v2 scheme (APK Signature Scheme v2): true
Verified using v3 scheme (APK Signature Scheme v3): true
```

Fallbacks:

1. If the existing Roblox installation came from Google Play or another signer, Android rejects an in-place update because the package name matches while the signing certificate differs:

```bash
adb uninstall com.roblox.client
adb install dist/roblox-bloxxy.apk
```

Uninstalling removes the existing app data for `com.roblox.client`.

2. For subsequent updates of the repackaged APK, sign every build with the same keystore. The workflow reads `ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, and `ANDROID_KEY_PASSWORD` when configured. Without those secrets, each workflow run generates a fresh development keystore and produces a different signature.

3. Verify that signing occurred after `zipalign -P 16` and after old `META-INF` signature entries were stripped. The build script enforces this order and hard-fails if either scheme is missing.

4. Use Android SDK Build-Tools 35.0.0 or newer. Older `apksigner` builds may not enable v3 as expected or may lack current verification behavior.

5. Check the installed APK directly:

```bash
adb shell pm path com.roblox.client
APK_PATH="$(adb shell pm path com.roblox.client | sed 's/^package://')"
adb pull "$APK_PATH" installed-check.apk
apksigner verify --verbose --print-certs installed-check.apk
```

## Missing split or APKEditor merge failure

Symptoms:

- `INSTALL_FAILED_MISSING_SPLIT`.
- APKEditor reports that a split is missing or the manifest still declares `android:split`.
- `build_apk.sh` says `APKEditor could not merge the split set`.

Checks:

```bash
unzip -l input/roblox.apkm | grep '\.apk'
```

Fallbacks:

1. Pass the full `.apkm`, not an individual `split_config.*.apk` or `base.apk`.

2. Install APKEditor and pass it explicitly:

```bash
java -jar APKEditor.jar m -i /path/to/splits-directory -o merged.apk
bash ./build_apk.sh \
  --input merged.apk \
  --gadget-arm64 /path/to/frida-gadget-android-arm64.so \
  --gadget-arm /path/to/frida-gadget-android-arm.so \
  --apktool /path/to/apktool.jar \
  --apkeditor /path/to/APKEditor.jar \
  --output dist/roblox-bloxxy.apk
```

3. `build_apk.sh` tries APKEditor directory merge and explicit `-s` forms. If all fail, it prints every APKEditor log and exits without publishing an APK.

4. If the input has no `armeabi-v7a` split and you intentionally want arm64 only, pass `--no-armv7` (workflow input `no_armv7: true`).

## 16 KiB alignment failure

Symptoms:

- Build verification reports `max PT_LOAD p_align=0x1000; requires at least 0x4000`.
- `zipalign -c -P 16 4` returns nonzero.
- Python verification reports a stored `.so` at a non-16 KiB data offset.

Checks:

```bash
zipalign -c -P 16 -v 4 dist/roblox-bloxxy.apk
unzip -p dist/roblox-bloxxy.apk lib/arm64-v8a/libfrida-gadget.so > gadget-check.so
readelf -lW gadget-check.so | grep LOAD
```

For `arm64-v8a`, at least one `LOAD` line must show `Align 0x4000`.

Fallbacks:

1. Use Frida Gadget 16.5 or newer; 17.x is preferred. Verify the workflow input `frida_version` is not pinned to an older release.

2. Use Android SDK Build-Tools 35.0.0 or newer so `zipalign` supports `-P`.

3. Confirm the build script stored `.so` entries uncompressed. `strip-signatures` rewrites every `lib/**/*.so` entry as stored, then `zipalign -P 16` aligns each one.

4. `armeabi-v7a` is checked against a 4 KiB minimum because Android's 16 KiB page-size devices are 64-bit. The arm64 gadget enforces the full `0x4000` alignment requirement.

5. Do not post-process and recompress the APK after signing; any rewrite can invalidate alignment or signatures.

## Advanced Protection or sideload policy blocks installation

Symptoms:

- The installer says the app cannot be installed from this source.
- Android 17 blocks installation while Advanced Protection is active.
- `adb install` returns a policy or unknown-sources error.

Checks:

```bash
adb install -r dist/roblox-bloxxy.apk
adb shell settings get global install_non_market_apps
```

Fallbacks:

1. On a device you own, open the system security screen (the label varies by OEM):

`Settings > Security & privacy > Advanced protection`

Temporarily disable the restriction for the installation, install through `adb` or a file manager, then re-enable it.

2. Allow installation from the source you are using:

`Settings > Apps > Special access > Install unknown apps`

Enable the file manager or the adb installer host app as allowed.

3. If the device is managed by an organization and policy blocks sideloading, there is no supported local override. Use an unmanaged test device.

4. Confirm the download was not altered:

```bash
sha256sum -c dist/roblox-bloxxy.apk.sha256
```

## Play Store update conflicts

Symptoms:

- Play Store repeatedly tries to update Roblox and fails.
- Tapping an update installs the store version or reports a conflict.
- The instrumented APK disappears or stops matching after an update.

Checks:

```bash
adb shell dumpsys package com.roblox.client | grep -E 'versionName|versionCode|signatures|installerPackageName'
```

Fallbacks:

1. Disable automatic updates for Roblox in the Play Store:

`Play Store > profile > Manage apps & device > Manage updates > Roblox > turn off auto-update`

2. Keep the Play Store version and the instrumented build on separate test devices or separate Android users.

3. Because package ID and signing key differ, the store version cannot update the instrumented APK and the instrumented APK cannot update the store version. To switch back to the store version:

```bash
adb uninstall com.roblox.client
```

Then install Roblox from Play Store.

4. When Roblox releases a new client version, re-run the workflow against the new `.apkm`. `build_apk.sh` injects the entry-point call into the new Application class and verifies the new DEX before publishing.

## Listen mode cannot connect

Symptoms:

- `frida -H 127.0.0.1:27183` fails to connect.
- Gadget logs a bind failure on port `27183`.

Checks:

```bash
adb shell getprop ro.product.cpu.abilist
adb logcat -v threadtime | grep -E '27183|listen|port|Gadget|[Ff]rida'
adb forward --list
```

Fallbacks:

1. Confirm a port forward exists:

```bash
adb forward tcp:27183 tcp:27183
```

2. Confirm the installed APK is the listen variant, not script mode:

```bash
unzip -p dist/roblox-bloxxy-listen.apk lib/arm64-v8a/libfrida-gadget.config.so
```

The config must have `"type": "listen"` and `"port": 27183`.

3. Because the shipped config sets `"on_port_conflict": "fail"`, a busy port prevents Gadget from listening. Find and free the host-side forward:

```bash
adb forward --remove tcp:27183
adb forward tcp:27183 tcp:27183
```

4. Try the alternate Frida CLI target form:

```bash
frida -H 127.0.0.1:27183 -l payload_example.js Gadget
```

## Android 17 unknown-behavior quick matrix

| If Android 17 blocks or changes | Do this |
| --- | --- |
| Overlay permission screen does not open from the app | Open `Settings > Apps > Special access > Display over other apps > Roblox`, or run `adb shell appops set com.roblox.client SYSTEM_ALERT_WINDOW allow`. |
| Background activity start to Settings is throttled | Wait until Roblox is foregrounded, use the overlay's `Grant Permission` button, or run `adb shell am start -a android.settings.action.MANAGE_OVERLAY_PERMISSION -d package:com.roblox.client`. |
| App cannot read `/data/local/tmp` even with `0644` | Use the overlay text field, stream through `run-as` into `files/payload.js` on a debuggable build, or attach via listen mode. |
| New overlay window flags are required | Keep `TYPE_APPLICATION_OVERLAY`, collapse with `FLAG_NOT_FOCUSABLE`, and check logcat for `WindowManager` or `SecurityException`. The collapsed button and expanded panel already toggle focusability dynamically. |
| Cloud phone or Roblox hides overlay windows | Use the automatic in-Activity fallback or rebuild with `in_app_overlay=true`; add `diagnostic=true` for visible no-ADB stage Toasts. |
| `primaryCpuAbi` is x86_64 or x86 | Rebuild with the updated workflow so Frida Gadget is injected into the x86_64/x86 library directory present in the merged APK. |
| Sideload is blocked by Advanced Protection | On an unmanaged device you own, temporarily disable Advanced Protection, install, then re-enable it. |
| Play Store auto-update replaces or conflicts with the APK | Disable auto-update for Roblox and use the same signing keystore for every repackaged build. |
| Play Store signature verification conflicts with the rebuild | Uninstall the Play Store copy before installing the instrumented APK; keep the store version on a different device or user. |
| 16 KiB page-size checks reject a Gadget binary | Use Frida >= 16.5 (17.x preferred), Build-Tools >= 35.0.0, and confirm `readelf -lW` shows `Align 0x4000` for arm64. |
| A Gadget build ignores the renamed config or relative script path | Rebuild with the default `--gadget-name frida-gadget`, or use the listen-mode APK and load scripts over the forwarded socket. |
| Stricter signature-scheme requirements reject v1-only output | The pipeline always emits v2 and v3 and `verify_apk.py` hard-fails unless both report `true`. |

