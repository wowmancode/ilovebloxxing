# How to Execute Code

The overlay and every payload run inside the `com.roblox.client` process. There is no companion app and no external loader once the repackaged APK is installed.

## Overlay controls

After the overlay permission is granted, a compact floating `BLOX` button appears above the game.

- Tap `BLOX` to open the console panel.
- Drag the `BLOX` button or the panel title to reposition the window.
- The collapsed button uses `FLAG_NOT_FOCUSABLE`. Expanding the panel clears that flag so the multiline `EditText` can receive keyboard input; tapping the minimize button restores `FLAG_NOT_FOCUSABLE`.
- The multiline field holds either JavaScript source or one file path. On first open it is prefilled with `payload_example.js`, embedded at build time.
- `Eval Text` executes the field contents with `new Function(source)` inside a `try`/`catch`.
- `Run File` treats the field as one path, reads it as UTF-8 through Android's Java I/O classes, puts the source back in the field, and executes it.
- `Grant Permission` opens `Settings.ACTION_MANAGE_OVERLAY_PERMISSION` for `package:com.roblox.client`. If the intent fails or no-ops, the overlay logs the manual Settings path and the adb deep-link fallback under `BLOXXY_OVERLAY`.
- `Reload` re-reads the last executed file, or re-evaluates the last source. If nothing has been run yet, it executes the embedded default payload.

If `SYSTEM_ALERT_WINDOW` permission is unavailable, `WindowManager.addView` fails, or Roblox sets `PRIVATE_FLAG_HIDE_NON_SYSTEM_OVERLAY_WINDOWS`, the script attaches the same console inside the Roblox Activity using `Activity.addContentView`. Build with `--in-app-overlay` (workflow input `in_app_overlay: true`) to force this mode and `--diagnostic` (`diagnostic: true`) to show visible stage Toasts without ADB.

File paths entered into `Run File` support three forms:

- Absolute paths such as `/data/local/tmp/payload.js` and `/data/user/0/com.roblox.client/files/payload.js`.
- `files/<name>` or `$FILES/<name>`, resolved at runtime to the app's `Context.getFilesDir()` path. Use this form for multi-user devices.
- `$FILES`, which resolves to the app-private files directory itself.

Payload output uses two fixed logcat tags:

- `BLOXXY_OVERLAY`: overlay lifecycle, permission flow, file I/O, evaluation status, and errors.
- `BLOXXY_PAYLOAD`: messages emitted by the shipped default payload.

Errors are written to logcat and displayed in the panel's status line. Long errors are shortened in the panel and written in full to logcat.

## Runtime input paths, in order of reliability

### 1. Overlay text field

This path has no filesystem dependency, no storage permission, and no SELinux file-label dependency.

1. Tap the floating `BLOX` button.
2. Replace or edit the contents of the multiline field with JavaScript.
3. Tap `Eval Text`.
4. Watch the status line inside the panel and, from a host shell, run:

```bash
adb logcat -c
adb logcat -v threadtime BLOXXY_OVERLAY:V BLOXXY_PAYLOAD:V '*:S'
```

For a compact one-shot payload that only needs a few lines, this is the most reliable path. The field is multiline, so larger scripts can be pasted. QuickJS does not provide Node.js modules such as `require`, `fs`, or `path`; use Frida's `Java`, `Module`, `Memory`, `Process`, and global helpers.

### 2. `adb push` to `/data/local/tmp`

`/data/local/tmp` is accessible from `adb shell` without root. A pushed file can be made world-readable without requesting any Android storage permission.

```bash
adb push payload_example.js /data/local/tmp/payload.js
adb shell chmod 644 /data/local/tmp/payload.js
adb shell ls -lZ /data/local/tmp/payload.js
```

In the overlay:

1. Clear the multiline field.
2. Enter `/data/local/tmp/payload.js`.
3. Tap `Run File`.

The app process must have both DAC permission (`0644` or equivalent) and SELinux permission to read `shell_data_file`. On some Android 17 builds, `untrusted_app` may be denied despite `0644`; the denial appears in logcat as `avc: denied` with `tcontext=u:object_r:shell_data_file`. If that happens, use the overlay text field, the app-private `run-as` route below, or listen mode.

### 3. App-private files directory via `run-as`

`run-as` requires a debuggable build. Build with `--debuggable` locally or set `debuggable: true` in the GitHub Actions workflow. A normal release Roblox APK is not debuggable, so `run-as` is expected to fail unless the flag was used.

Create the app-private `files` directory and stream the payload into it without giving the app process direct access to `/data/local/tmp`:

```bash
adb shell run-as com.roblox.client mkdir -p files
adb shell run-as com.roblox.client sh -c 'cat > files/payload.js' < payload_example.js
adb shell run-as com.roblox.client ls -l files/payload.js
```

If the payload is already on the device:

```bash
adb push payload_example.js /data/local/tmp/payload.js
adb shell 'cat /data/local/tmp/payload.js | run-as com.roblox.client sh -c "mkdir -p files && cat > files/payload.js"'
```

In the overlay:

1. Clear the multiline field.
2. Enter `files/payload.js` or `$FILES/payload.js`.
3. Tap `Run File`.

`files/payload.js` is resolved against `Context.getFilesDir()`, so it works across users and does not hardcode `/data/user/0`. An absolute path such as `/data/user/0/com.roblox.client/files/payload.js` also works when the process runs as user 0.

### 4. Rebuild-time default: edit `payload_example.js`

The build script JSON-encodes `payload_example.js` and injects it into the first sentinel in `overlay.js` before packaging the overlay as `lib/<abi>/lib<gadget>.overlay.so`. This changes the payload that is prefilled in the text field on startup.

1. Edit `payload_example.js`.
2. Rebuild locally:

```bash
bash ./build_apk.sh \
  --input input/roblox.apkm \
  --gadget-arm64 tools/frida-gadget-android-arm64.so \
  --gadget-arm tools/frida-gadget-android-arm.so \
  --apktool tools/apktool.jar \
  --apkeditor tools/APKEditor.jar \
  --keystore signing/release.keystore \
  --rename-gadget
```

Or run the `Build Instrumented Roblox APK` GitHub Actions workflow.

3. Reinstall the new APK. The next time the overlay opens, the text field contains the updated default payload.

The text field is still editable after startup, so a rebuild is only necessary when changing the out-of-box default.

## Native and Java payload examples

Java-layer hooks use the Frida Java bridge. The shipped `payload_example.js` hooks `android.text.TextUtils.isEmpty(CharSequence)` as a benign pass-through and writes `BLOXXY_PAYLOAD` to logcat.

Native work must resolve modules at runtime. Do not hardcode Roblox offsets:

```javascript
// USER-SUPPLIED NATIVE OFFSET PLACEHOLDER
// Resolve the module base on the target client version and ABI, then add an
// offset that you maintain outside this repository.
var moduleBase = Module.findBaseAddress("libroblox.so");
if (moduleBase === null) {
  throw new Error("libroblox.so is not loaded in this process");
}

// Example only: replace 0x0 with a user-supplied offset for the exact version.
// var target = moduleBase.add(0x0);
// Memory.protect(target, Process.pageSize, "rwx");
// Memory.patchCode(target, 4, function (code) {
//   code.writeU8(0x00);
// });
```

The overlay executes source in the script's global scope, so globals such as `Java`, `Module`, `Memory`, `Process`, `console`, and `BloxxyOverlay` are available:

```javascript
BloxxyOverlay.setStatus("Updating status from a payload", false);
BloxxyOverlay.log("Payload helper is available");
```

Overlay button callbacks execute on the Android main thread. A payload that blocks synchronously will stall the overlay and the game UI until it returns. Keep hook installations short; use hooks or listen mode for long-running work.

## Listen mode and the local-socket route

The primary APK uses Gadget script mode and loads the bundled overlay automatically at startup. A second, no-rebuild fallback is shipped as `frida-gadget-listen.config`.

Build the listen variant by running the workflow with `listen_mode: true`, or locally with `--listen`:

```bash
bash ./build_apk.sh \
  --input input/roblox.apkm \
  --gadget-arm64 tools/frida-gadget-android-arm64.so \
  --gadget-arm tools/frida-gadget-android-arm.so \
  --apktool tools/apktool.jar \
  --apkeditor tools/APKEditor.jar \
  --keystore signing/release.keystore \
  --listen \
  --output dist/roblox-bloxxy-listen.apk
```

The listen config binds loopback only:

- Address: `127.0.0.1`
- Port: `27183` (not the default `27042`)
- `on_port_conflict`: `fail`
- `on_load`: `resume`
- Runtime: `qjs`
- Java bridge: enabled

With the listen-mode APK installed and the app running:

```bash
adb forward tcp:27183 tcp:27183
frida -H 127.0.0.1:27183 -n Gadget -l payload_example.js
```

If your Frida CLI build uses the legacy positional Gadget target instead of `-n`, use:

```bash
frida -H 127.0.0.1:27183 -l payload_example.js Gadget
```

In listen mode, arbitrary payloads can be attached over the forwarded local port without repackaging the APK. If port `27183` is already in use, Gadget fails the interaction because `on_port_conflict` is `fail`; free the port or change the port and rebuild.

## Payload acceptance checklist

- `BLOXXY_OVERLAY` appears in logcat when the script attaches the floating button.
- `Eval Text` with the untouched default field emits `BLOXXY_PAYLOAD` with `Default payload executed; benign TextUtils.isEmpty hook installed`.
- `Run File` shows the full file path and byte length in logcat before execution.
- Any thrown error appears both in the panel status line and in logcat with a stack trace.
- For file input, confirm the file is readable by the app UID:

```bash
adb shell run-as com.roblox.client ls -l files/payload.js
adb shell ls -lZ /data/local/tmp/payload.js
```

