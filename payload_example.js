/*
 * Default harmless payload.
 *
 * The build script embeds this file into the overlay's multiline editor, so
 * tapping "Eval Text" immediately after opening the panel executes this code.
 *
 * This payload:
 *   1. Writes a marker to logcat under BLOXXY_PAYLOAD.
 *   2. Installs a pass-through hook on android.text.TextUtils.isEmpty, a benign
 *      pure-Java method used throughout Android.
 *
 * It performs no game interaction and intentionally contains no Roblox logic.
 * Re-running it is idempotent because installation is guarded by a global.
 */
(function () {
  "use strict";

  var PAYLOAD_TAG = "BLOXXY_PAYLOAD";

  // Use android.util.Log directly so output appears under a predictable tag
  // even when the in-process console is not attached to a host terminal.
  var Log = Java.use("android.util.Log");
  var logInfo = Log.i.overload("java.lang.String", "java.lang.String");

  // Avoid stacking a second hook if the user taps "Eval Text" repeatedly.
  if (globalThis.__bloxxyDefaultPayloadInstalled === true) {
    logInfo(PAYLOAD_TAG, "Default payload re-run; benign hook already installed");
    return;
  }

  // Resolve an overload explicitly; TextUtils.isEmpty(CharSequence) has been
  // stable since Android API 1 and does not mutate application state.
  var TextUtils = Java.use("android.text.TextUtils");
  var originalIsEmpty = TextUtils.isEmpty.overload("java.lang.CharSequence");

  // The captured method wrapper invokes the original implementation, while the
  // freshly resolved overload's .implementation property receives the hook.
  TextUtils.isEmpty.overload("java.lang.CharSequence").implementation = function (value) {
    return originalIsEmpty.call(this, value);
  };

  globalThis.__bloxxyDefaultPayloadInstalled = true;
  logInfo(PAYLOAD_TAG, "Default payload executed; benign TextUtils.isEmpty hook installed");
})();

/*
 * NATIVE USER-OFFSET PLACEHOLDER (intentionally contains no offsets)
 *
 * Roblox is primarily a native engine. Java hooks cover the Java-layer UI and
 * platform APIs; native work must resolve modules dynamically and keep offsets
 * outside this repository. Example shape for a user-supplied payload:
 *
 *   var robloxModule = Module.findBaseAddress("libroblox.so"); // verify actual module name
 *   if (robloxModule !== null) {
 *     // var target = robloxModule.add(0xUSER_SUPPLIED_OFFSET);
 *     // Memory.protect(target, Process.pageSize, "rwx");
 *     // Patch only the exact bytes needed for the target client version.
 *   }
 *
 * Do not hardcode client offsets here: they change with every Roblox release
 * and with each ABI.
 */

