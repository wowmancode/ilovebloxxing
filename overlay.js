/*
 * overlay.js
 *
 * In-process console and payload runner for the instrumented Roblox client.
 * The script is loaded at process startup in Gadget script mode, waits for the
 * Android Application context, asks for overlay permission when needed, and
 * renders a small floating button plus an expandable control panel.
 *
 * Runtime constraints:
 *   - Frida Gadget 16+/17+ with the Java bridge enabled and the qjs runtime.
 *   - Android 8+ uses TYPE_APPLICATION_OVERLAY; a TYPE_PHONE fallback remains
 *     for older APIs so the same script still parses and runs on API < 26.
 *   - All View/WindowManager mutations are posted to the main looper.
 *   - The collapsed floating button keeps FLAG_NOT_FOCUSABLE. Expanding the
 *     panel clears that flag so the multiline EditText can take IME input;
 *     collapsing restores FLAG_NOT_FOCUSABLE.
 *   - User payloads are evaluated with `new Function(source)` inside try/catch.
 *     Errors are written to logcat under BLOXXY_OVERLAY and shown in the panel.
 *
 * Logcat tag: BLOXXY_OVERLAY (fixed and deliberately free of vendor markers).
 */
(function () {
  "use strict";

  var LOG_TAG = "BLOXXY_OVERLAY";
  var PACKAGE_NAME = "com.roblox.client";

  // build_apk.sh replaces the FIRST occurrence of this quoted placeholder with
  // the JSON-escaped contents of payload_example.js. The second occurrence is
  // the standalone-build sentinel, so it remains intact and the condition below
  // is false for a pipeline-built APK.
  var DEFAULT_PAYLOAD = "__BLOXXY_DEFAULT_PAYLOAD_UNSET__";
  if (DEFAULT_PAYLOAD === "__BLOXXY_DEFAULT_PAYLOAD_UNSET__") {
    DEFAULT_PAYLOAD = [
      "(function () {",
      "  'use strict';",
      "  var tag = 'BLOXXY_PAYLOAD';",
      "  var Log = Java.use('android.util.Log');",
      "  var logInfo = Log.i.overload('java.lang.String', 'java.lang.String');",
      "  if (globalThis.__bloxxyDefaultPayloadInstalled === true) {",
      "    logInfo(tag, 'Default payload re-run; benign hook already installed');",
      "    return;",
      "  }",
      "  var TextUtils = Java.use('android.text.TextUtils');",
      "  var originalIsEmpty = TextUtils.isEmpty.overload('java.lang.CharSequence');",
      "  TextUtils.isEmpty.overload('java.lang.CharSequence').implementation = function (value) {",
      "    return originalIsEmpty.call(this, value);",
      "  };",
      "  globalThis.__bloxxyDefaultPayloadInstalled = true;",
      "  logInfo(tag, 'Default payload executed; benign TextUtils.isEmpty hook installed');",
      "})();"
    ].join("\n");
  }

  // Build-time switches. The pipeline replaces the quoted sentinel in each
  // assignment with "true" or "false"; an unbuilt overlay.js runs with both
  // switches disabled.
  var DIAGNOSTIC_MODE = "__BLOXXY_DIAGNOSTIC_MODE__";
  var FORCE_IN_APP = "__BLOXXY_FORCE_IN_APP__";
  var DIAGNOSTIC_ENABLED = DIAGNOSTIC_MODE === "true";
  var FORCE_IN_APP_ENABLED = FORCE_IN_APP === "true";

  // Mutable process-local state. Keeping it in one object makes the lifecycle
  // explicit and lets callbacks registered via Java.registerClass close over it.
  var state = {
    context: null,
    wm: null,
    root: null,
    params: null,
    collapsed: null,
    panel: null,
    field: null,
    status: null,
    ui: null,
    overlayAttached: false,
    flowStarted: false,
    permissionPrompted: false,
    attachMode: null,
    inAppActivity: null,
    fallbackStarted: false,
    lastExecuted: null,
    statusText: "Ready. Default payload is prefilled.",
    statusIsError: false,
    clickHandlers: {},
    touchHandlers: {},
    clickDispatcher: null,
    touchDispatcher: null,
    registeredClasses: [],
    nextViewId: 0x10000001,
    nextPostId: 0,
    classSuffix: String(Date.now()) + "x" + String(Math.floor(Math.random() * 1000000))
  };

  // ---------------------------------------------------------------------------
  // Logging and error formatting
  // ---------------------------------------------------------------------------

  function logcat(level, message) {
    var text = String(message);
    try {
      var Log = Java.use("android.util.Log");
      if (level === "error") {
        try {
          Log.e.overload("java.lang.String", "java.lang.String")(LOG_TAG, text);
        } catch (_) {
          Log.e(LOG_TAG, text);
        }
      } else if (level === "warn") {
        try {
          Log.w.overload("java.lang.String", "java.lang.String")(LOG_TAG, text);
        } catch (_) {
          Log.w(LOG_TAG, text);
        }
      } else if (level === "debug") {
        try {
          Log.d.overload("java.lang.String", "java.lang.String")(LOG_TAG, text);
        } catch (_) {
          Log.d(LOG_TAG, text);
        }
      } else {
        try {
          Log.i.overload("java.lang.String", "java.lang.String")(LOG_TAG, text);
        } catch (_) {
          Log.i(LOG_TAG, text);
        }
      }
    } catch (_) {
      try {
        console.log("[" + LOG_TAG + "] " + text);
      } catch (__) {
        // Nothing else is available before the JS runtime is fully attached.
      }
    }
  }

  function getSystemServiceSafe(context, serviceName) {
    try {
      var service = context.getSystemService(String(serviceName));
      if (service !== null && service !== undefined) {
        return service;
      }
    } catch (_) {
      // Fall through to an explicit overload call.
    }
    var overload = context.getSystemService.overload("java.lang.String");
    return overload.call(context, String(serviceName));
  }

  function formatError(err) {
    if (err === null || err === undefined) {
      return "Unknown error";
    }
    var message = "";
    try {
      message = String(err);
    } catch (_) {
      message = "[unprintable error]";
    }
    try {
      if (err.stack) {
        message += "\n" + String(err.stack);
      }
    } catch (__) {
      // Some Java exception wrappers do not expose a JS stack.
    }
    return message;
  }

  function setStatus(message, isError) {
    state.statusText = String(message);
    state.statusIsError = isError === true;
    if (state.status === null) {
      return;
    }
    var text = state.statusText;
    if (text.length > 1600) {
      text = text.slice(0, 1600) + " ... (full error in logcat " + LOG_TAG + ")";
    }
    var colorHex = state.statusIsError ? "#FFFF8A8A" : "#FFA9E6B0";
    scheduleOnMain(function () {
      try {
        if (state.status === null) {
          return;
        }
        var Color = Java.use("android.graphics.Color");
        state.status.setText(text);
        state.status.setTextColor(Color.parseColor(colorHex));
      } catch (err) {
        logcat("warn", "Could not update overlay status: " + formatError(err));
      }
    });
  }

  function reportError(contextLabel, err) {
    var full = formatError(err);
    logcat("error", String(contextLabel) + ": " + full);
    var compact = full.replace(/\s+/g, " ");
    setStatus("ERROR [" + String(contextLabel) + "]: " + compact, true);
  }

  // ---------------------------------------------------------------------------
  // Threading helpers (main-looper posting)
  // ---------------------------------------------------------------------------

  function scheduleOnMain(fn) {
    try {
      if (typeof Java.scheduleOnMainThread === "function") {
        Java.scheduleOnMainThread(function () {
          try {
            fn();
          } catch (err) {
            logcat("error", "Main-thread callback failed: " + formatError(err));
          }
        });
        return;
      }
    } catch (_) {
      // Fall through to the explicit Handler implementation below.
    }

    try {
      var Handler = Java.use("android.os.Handler");
      var Looper = Java.use("android.os.Looper");
      var Runnable = Java.use("java.lang.Runnable");
      var name = "com.roblox.client.BloxxyMain" + state.classSuffix + "_" + String(++state.nextPostId);
      var Impl = Java.registerClass({
        name: name,
        implements: [Runnable],
        methods: {
          run: function () {
            try {
              fn();
            } catch (err) {
              logcat("error", "Main-looper runnable failed: " + formatError(err));
            }
          }
        }
      });
      state.registeredClasses.push(Impl);
      Handler.$new(Looper.getMainLooper()).post(Impl.$new());
    } catch (err) {
      // Last-resort direct execution so startup errors are still visible.
      reportError("main-looper post", err);
      try {
        fn();
      } catch (inner) {
        reportError("direct callback", inner);
      }
    }
  }

  function scheduleLater(fn, delayMs) {
    // Frida's QJS runtime provides timers. Each timer callback re-enters
    // Java.perform so the Frida worker thread is attached to the Android VM.
    if (typeof setTimeout === "function") {
      setTimeout(function () {
        try {
          Java.perform(function () {
            try {
              fn();
            } catch (err) {
              logcat("error", "Delayed callback failed: " + formatError(err));
            }
          });
        } catch (err) {
          logcat("error", "Timer re-attach failed: " + formatError(err));
        }
      }, delayMs);
      return;
    }

    // Runtime without timers: post a one-shot Runnable to the main looper.
    try {
      var Handler = Java.use("android.os.Handler");
      var Looper = Java.use("android.os.Looper");
      state.nextPostId += 1;
      var name = "com.roblox.client.BloxxyDelay" + state.classSuffix + "_" + String(state.nextPostId);
      var Impl = Java.registerClass({
        name: name,
        implements: [Runnable],
        methods: {
          run: function () {
            try {
              fn();
            } catch (err) {
              logcat("error", "Delayed runnable failed: " + formatError(err));
            }
          }
        }
      });
      state.registeredClasses.push(Impl);
      Handler.$new(Looper.getMainLooper()).postDelayed(Impl.$new(), delayMs);
    } catch (err) {
      logcat("error", "Could not schedule delayed callback: " + formatError(err));
    }
  }

  // ---------------------------------------------------------------------------
  // Overlay permission handling
  // ---------------------------------------------------------------------------

  function hasOverlayPermission(context) {
    try {
      var AndroidSettings = Java.use("android.provider.Settings");
      var canDrawOverlays = AndroidSettings.canDrawOverlays;
      try {
        return canDrawOverlays.overload("android.content.Context")(context) === true;
      } catch (_) {
        return canDrawOverlays.call(AndroidSettings, context) === true;
      }
    } catch (err) {
      logcat("warn", "Settings.canDrawOverlays failed; trying AppOps: " + formatError(err));
      try {
        var Process = Java.use("android.os.Process");
        var appOps = getSystemServiceSafe(context, "appops");
        var opName = "android:system_alert_window";
        var uid = Process.myUid();
        var packageName = String(context.getPackageName());
        var mode;
        try {
          mode = appOps.unsafeCheckOpNoThrow
            .overload("java.lang.String", "int", "java.lang.String")
            (opName, uid, packageName);
        } catch (_) {
          mode = appOps.checkOpNoThrow
            .overload("java.lang.String", "int", "java.lang.String")
            (opName, uid, packageName);
        }
        return mode === 0;
      } catch (inner) {
        logcat("error", "Overlay permission check failed: " + formatError(inner));
        return false;
      }
    }
  }

  function permissionSettingsHint() {
    return (
      "Settings > Apps > Special access > Display over other apps > Roblox, or run: " +
      "adb shell am start -a android.settings.action.MANAGE_OVERLAY_PERMISSION " +
      "-d package:" + PACKAGE_NAME
    );
  }

  function showToast(context, message) {
    if (context === null || context === undefined) {
      return;
    }
    var text = String(message);
    scheduleOnMain(function () {
      try {
        var Toast = Java.use("android.widget.Toast");
        try {
          Toast.makeText
            .overload("android.content.Context", "java.lang.CharSequence", "int")
            (context, text, Toast.LENGTH_LONG.value)
            .show();
        } catch (_) {
          Toast.makeText(context, text, Toast.LENGTH_LONG.value).show();
        }
      } catch (err) {
        logcat("warn", "Toast failed: " + formatError(err));
      }
    });
  }

  function diagToast(context, message) {
    logcat("info", "[diag] " + String(message));
    if (DIAGNOSTIC_ENABLED) {
      showToast(context, "Bloxxy: " + String(message));
    }
  }

  function promptForOverlayPermission(context) {
    showToast(
      context,
      "Allow Roblox in Settings > Apps > Special access > Display over other apps, then return."
    );
    scheduleOnMain(function () {
      try {
        var Intent = Java.use("android.content.Intent");
        var Uri = Java.use("android.net.Uri");
        var AndroidSettings = Java.use("android.provider.Settings");
        var action = "android.settings.action.MANAGE_OVERLAY_PERMISSION";
        try {
          action = String(AndroidSettings.ACTION_MANAGE_OVERLAY_PERMISSION.value);
        } catch (_) {
          // The literal above is the same framework constant on all supported APIs.
        }
        var uri = Uri.parse("package:" + PACKAGE_NAME);
        var intent;
        try {
          intent = Intent.$new(action, uri);
        } catch (_) {
          intent = Intent.$new(action);
          intent.setData(uri);
        }
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK.value);
        try {
          context.startActivity(intent);
        } catch (startError) {
          var activity = findRobloxActivity();
          if (activity === null) {
            throw startError;
          }
          activity.startActivity(intent);
        }
        logcat("info", "Requested overlay permission through ACTION_MANAGE_OVERLAY_PERMISSION");
      } catch (err) {
        logcat("warn", "Could not open overlay permission settings automatically: " + formatError(err));
      }
      // Always log the manual and adb fallback. On newer releases the intent
      // may be accepted yet produce no visible screen.
      logcat("warn", "Overlay permission fallback: " + permissionSettingsHint());
    });
  }

  function ensureDispatchers() {
    if (state.clickDispatcher === null) {
      state.clickDispatcher = createClickDispatcher();
    }
    if (state.touchDispatcher === null) {
      state.touchDispatcher = createTouchDispatcher();
    }
  }

  function initializeUiRuntime(context, attempt) {
    try {
      ensureDispatchers();
      beginOverlayFlow(context);
    } catch (err) {
      logcat("error", "UI runtime initialization failed: " + formatError(err));
      if (attempt === 0) {
        diagToast(context, "callback init failed, retrying");
      }
      if (attempt < 20) {
        scheduleLater(function () {
          initializeUiRuntime(context, attempt + 1);
        }, 500);
      } else {
        showToast(context, "Bloxxy init failed: " + formatError(err));
      }
    }
  }

  function beginOverlayFlow(context) {
    if (state.flowStarted || state.overlayAttached || state.fallbackStarted) {
      return;
    }
    state.flowStarted = true;

    var granted = hasOverlayPermission(context);
    logcat("info", "Overlay permission check: granted=" + String(granted));
    diagToast(context, granted ? "permission granted" : "permission not granted");

    if (FORCE_IN_APP_ENABLED) {
      logcat("info", "Forced in-app overlay mode is enabled");
      startInAppFallback(context, "forced in-app mode");
      return;
    }

    if (granted) {
      ensureWindowOverlay(context);
      monitorWindowOverlayVisibility(context, 0);
      return;
    }

    if (!state.permissionPrompted) {
      state.permissionPrompted = true;
      // Give the process a short window to become foreground before launching
      // Settings; Android 10+ restricts background activity starts.
      scheduleLater(function () {
        if (state.overlayAttached) {
          return;
        }
        if (hasOverlayPermission(context)) {
          ensureWindowOverlay(context);
          return;
        }
        promptForOverlayPermission(context);
      }, 750);
    }

    scheduleLater(function () {
      watchOverlayPermission(context, 0);
    }, 1000);

    // If overlay permission stays unavailable, attach the same console inside
    // the Roblox Activity window so cloud-phone or overlay-blocked environments
    // still get a usable button.
    scheduleLater(function () {
      if (!state.overlayAttached && !hasOverlayPermission(context)) {
        startInAppFallback(context, "overlay permission unavailable");
      }
    }, 4500);
  }

  function ensureWindowOverlay(context) {
    if (state.overlayAttached || state.attachMode === "window") {
      return;
    }
    scheduleOnMain(function () {
      if (state.overlayAttached || state.attachMode === "window") {
        return;
      }
      try {
        if (!hasOverlayPermission(context)) {
          logcat("warn", "Overlay permission is not granted yet");
          return;
        }
        attachWindowOverlay(context);
      } catch (err) {
        logcat("error", "Could not attach floating overlay: " + formatError(err));
        diagToast(context, "floating overlay failed: " + formatError(err));
        startInAppFallback(context, "floating overlay failed");
      }
    });
  }

  function watchOverlayPermission(context, attempt) {
    if (state.overlayAttached || state.attachMode === "window") {
      return;
    }
    if (hasOverlayPermission(context)) {
      ensureWindowOverlay(context);
      return;
    }
    scheduleLater(function () {
      watchOverlayPermission(context, attempt + 1);
    }, 1000);
  }

  function findRobloxActivity() {
    var found = null;
    try {
      Java.choose("android.app.Activity", {
        onMatch: function (activity) {
          if (found !== null) {
            return;
          }
          try {
            if (String(activity.getPackageName()) !== PACKAGE_NAME) {
              return;
            }
            if (activity.isFinishing()) {
              return;
            }
            found = activity;
          } catch (_) {
            // Ignore instances whose state cannot be queried.
          }
        },
        onComplete: function () {}
      });
    } catch (err) {
      logcat("debug", "Java.choose(Activity) failed: " + formatError(err));
    }
    return found;
  }

  function activityHidesOverlays(activity) {
    try {
      var attrs = activity.getWindow().getAttributes();
      var privateFlags = attrs.privateFlags.value;
      var flagValue = 0;
      try {
        var WindowParams = Java.use("android.view.WindowManager$LayoutParams");
        flagValue = WindowParams.PRIVATE_FLAG_HIDE_NON_SYSTEM_OVERLAY_WINDOWS.value;
      } catch (_) {
        flagValue = 0;
      }
      return flagValue !== 0 && (privateFlags & flagValue) !== 0;
    } catch (_) {
      return false;
    }
  }

  function detachWindowOverlay(context) {
    if (state.attachMode !== "window") {
      return;
    }
    try {
      if (state.wm !== null && state.root !== null) {
        state.wm.removeView(state.root);
      }
    } catch (err) {
      logcat("debug", "Floating overlay detach failed: " + formatError(err));
    }

    state.overlayAttached = false;
    state.attachMode = null;
    state.wm = null;
    state.params = null;
    state.root = null;
    state.ui = null;
    state.collapsed = null;
    state.panel = null;
    state.field = null;
    state.status = null;
    state.clickHandlers = {};
    state.touchHandlers = {};
  }

  function startInAppFallback(context, reason) {
    if (state.attachMode === "window") {
      detachWindowOverlay(context);
    }
    if (state.overlayAttached || state.fallbackStarted) {
      return;
    }
    state.fallbackStarted = true;
    state.fallbackReason = String(reason);
    logcat("warn", "Starting in-app overlay fallback: " + String(reason));
    diagToast(context, "in-app fallback: " + String(reason));
    scheduleInAppAttach(context, 0);
  }

  function scheduleInAppAttach(context, attempt) {
    if (state.overlayAttached) {
      return;
    }

    var activity = findRobloxActivity();
    if (activity !== null) {
      scheduleOnMain(function () {
        if (state.overlayAttached) {
          return;
        }
        try {
          if (activity.isFinishing()) {
            scheduleLater(function () {
              scheduleInAppAttach(context, attempt + 1);
            }, 300);
            return;
          }
          attachInAppOverlay(context, activity);
        } catch (err) {
          logcat("error", "In-app overlay attach failed: " + formatError(err));
          if (attempt === 0) {
            diagToast(context, "in-app attach failed: " + formatError(err));
          }
          if (attempt < 120) {
            scheduleLater(function () {
              scheduleInAppAttach(context, attempt + 1);
            }, 500);
          }
        }
      });
      return;
    }

    if (attempt < 120) {
      scheduleLater(function () {
        scheduleInAppAttach(context, attempt + 1);
      }, 500);
    } else {
      logcat("error", "No Roblox Activity found for in-app overlay fallback");
      diagToast(context, "no Roblox Activity found");
    }
  }

  function monitorWindowOverlayVisibility(context, attempt) {
    if (state.attachMode !== "window" || !state.overlayAttached) {
      return;
    }
    var activity = findRobloxActivity();
    if (activity !== null) {
      if (activityHidesOverlays(activity)) {
        logcat("warn", "Roblox Activity hides overlay windows; switching to in-app UI");
        startInAppFallback(context, "activity hides overlay windows");
      }
      return;
    }
    if (attempt < 40) {
      scheduleLater(function () {
        monitorWindowOverlayVisibility(context, attempt + 1);
      }, 500);
    }
  }

  function watchInAppAttachment(context, activity) {
    if (state.attachMode !== "in_app" || !state.overlayAttached) {
      return;
    }
    var reattach = false;
    try {
      if (state.root === null || state.root.getParent() === null) {
        reattach = true;
      }
      if (activity.isFinishing()) {
        reattach = true;
      }
      try {
        if (activity.isDestroyed()) {
          reattach = true;
        }
      } catch (_) {
        // Activity.isDestroyed() is unavailable on very old APIs.
      }
    } catch (_) {
      reattach = true;
    }

    if (reattach) {
      logcat("info", "In-app overlay container changed; reattaching");
      state.overlayAttached = false;
      state.attachMode = null;
      state.inAppActivity = null;
      state.root = null;
      state.ui = null;
      state.collapsed = null;
      state.panel = null;
      state.field = null;
      state.status = null;
      state.clickHandlers = {};
      state.touchHandlers = {};
      state.fallbackStarted = false;
      startInAppFallback(context, "activity changed");
      return;
    }

    scheduleLater(function () {
      watchInAppAttachment(context, activity);
    }, 1000);
  }

  function onApplicationContextReady(context) {
    state.context = context;
    logcat("info", "Application context acquired");
    diagToast(context, "script loaded");
    initializeUiRuntime(context, 0);
  }

  function pollForApplicationContext(attemptNumber) {
    if (state.context !== null) {
      return;
    }
    var app = null;
    try {
      var ActivityThread = Java.use("android.app.ActivityThread");
      app = ActivityThread.currentApplication();
    } catch (err) {
      if (attemptNumber === 0) {
        logcat("debug", "ActivityThread.currentApplication() not ready yet: " + formatError(err));
      }
      app = null;
    }

    if (app !== null && app !== undefined) {
      state.context = app;
      onApplicationContextReady(app);
      return;
    }

    // 600 * 200 ms = 120 seconds. Application.<clinit> runs just before
    // ActivityThread assigns the Application instance, so this usually resolves
    // within one or two polls.
    if (attemptNumber >= 600) {
      logcat("error", "Application context was unavailable after 120 seconds");
      return;
    }
    scheduleLater(function () {
      pollForApplicationContext(attemptNumber + 1);
    }, 200);
  }

  // ---------------------------------------------------------------------------
  // Views, layouts, and window creation
  // ---------------------------------------------------------------------------

  function nextViewId() {
    state.nextViewId += 1;
    return state.nextViewId;
  }

  function dp(context, value) {
    var metrics = context.getResources().getDisplayMetrics();
    return Math.round(value * metrics.density.value);
  }

  function roundedBackground(fillHex, strokeHex, radiusPx, strokePx) {
    var GradientDrawable = Java.use("android.graphics.drawable.GradientDrawable");
    var Color = Java.use("android.graphics.Color");
    var drawable = GradientDrawable.$new();
    drawable.setShape(GradientDrawable.RECTANGLE.value);
    drawable.setColor(Color.parseColor(fillHex));
    drawable.setCornerRadius(radiusPx);
    if (strokeHex) {
      drawable.setStroke(strokePx, Color.parseColor(strokeHex));
    }
    return drawable;
  }

  function linearLayoutParams(width, height, weight, marginPx) {
    var Params = Java.use("android.widget.LinearLayout$LayoutParams");
    var params;
    if (typeof weight === "number") {
      params = Params.$new(width, height, weight);
    } else {
      params = Params.$new(width, height);
    }
    if (typeof marginPx === "number" && marginPx > 0) {
      params.setMargins(marginPx, marginPx, marginPx, marginPx);
    }
    return params;
  }

  function makeTextView(context, text, textSizeSp, colorHex) {
    var TextView = Java.use("android.widget.TextView");
    var Color = Java.use("android.graphics.Color");
    var view = TextView.$new(context);
    view.setText(String(text));
    view.setTextSize(textSizeSp);
    view.setTextColor(Color.parseColor(colorHex));
    return view;
  }

  function makeButton(context, label, fillHex, strokeHex, handler) {
    var Button = Java.use("android.widget.Button");
    var Color = Java.use("android.graphics.Color");
    var button = Button.$new(context);
    var viewId = nextViewId();

    button.setId(viewId);
    button.setText(String(label));
    button.setAllCaps(false);
    button.setTextSize(13);
    button.setTextColor(Color.parseColor("#FFFFFFFF"));
    button.setBackground(
      roundedBackground(
        fillHex,
        strokeHex,
        dp(context, 8),
        Math.max(1, dp(context, 1))
      )
    );
    button.setPadding(
      dp(context, 10),
      dp(context, 8),
      dp(context, 10),
      dp(context, 8)
    );
    button.setOnClickListener(state.clickDispatcher);
    state.clickHandlers[viewId] = handler;
    return button;
  }

  function createClickDispatcher() {
    var OnClickListener = Java.use("android.view.View$OnClickListener");
    var Impl = Java.registerClass({
      name: "com.roblox.client.BloxxyClick" + state.classSuffix,
      implements: [OnClickListener],
      methods: {
        onClick: function (view) {
          try {
            var viewId = view.getId();
            var handler = state.clickHandlers[viewId];
            if (typeof handler === "function") {
              handler(view);
            } else {
              logcat("warn", "No click handler registered for view id " + String(viewId));
            }
          } catch (err) {
            reportError("overlay click", err);
          }
        }
      }
    });
    state.registeredClasses.push(Impl);
    return Impl.$new();
  }

  function createTouchDispatcher() {
    var OnTouchListener = Java.use("android.view.View$OnTouchListener");
    var Impl = Java.registerClass({
      name: "com.roblox.client.BloxxyTouch" + state.classSuffix,
      implements: [OnTouchListener],
      methods: {
        onTouch: function (view, event) {
          try {
            var viewId = view.getId();
            var handler = state.touchHandlers[viewId];
            if (typeof handler === "function") {
              return handler(view, event) === true;
            }
            return false;
          } catch (err) {
            reportError("overlay touch", err);
            return false;
          }
        }
      }
    });
    state.registeredClasses.push(Impl);
    return Impl.$new();
  }

  function getOverlayPosition() {
    if (state.attachMode === "window" && state.params !== null) {
      return { x: state.params.x.value, y: state.params.y.value };
    }
    if (state.root !== null) {
      return { x: state.root.getX(), y: state.root.getY() };
    }
    return { x: 0, y: 0 };
  }

  function applyOverlayPosition(x, y) {
    if (state.attachMode === "window" && state.wm !== null && state.params !== null) {
      state.params.x.value = Math.round(x);
      state.params.y.value = Math.round(y);
      state.wm.updateViewLayout(state.root, state.params);
    } else if (state.root !== null) {
      state.root.setX(x);
      state.root.setY(y);
    }
  }

  function attachDrag(view, onTap) {
    var MotionEvent = Java.use("android.view.MotionEvent");
    var viewId = view.getId();
    if (viewId === -1 || viewId === undefined) {
      viewId = nextViewId();
      view.setId(viewId);
    }
    view.setClickable(true);

    var downRawX = 0;
    var downRawY = 0;
    var startX = 0;
    var startY = 0;
    var moved = false;
    var thresholdPx = Math.max(6, dp(state.context, 6));

    state.touchHandlers[viewId] = function (touchedView, event) {
      var action = event.getAction();
      if (action === MotionEvent.ACTION_DOWN.value) {
        downRawX = event.getRawX();
        downRawY = event.getRawY();
        var current = getOverlayPosition();
        startX = current.x;
        startY = current.y;
        moved = false;
        return true;
      }

      if (action === MotionEvent.ACTION_MOVE.value) {
        var dx = event.getRawX() - downRawX;
        var dy = event.getRawY() - downRawY;
        if (Math.abs(dx) > thresholdPx || Math.abs(dy) > thresholdPx) {
          moved = true;
        }
        if (moved && state.root !== null) {
          var metrics = state.context.getResources().getDisplayMetrics();
          var rootWidth = state.root.getWidth();
          var rootHeight = state.root.getHeight();
          if (rootWidth <= 0) {
            rootWidth = touchedView.getWidth();
          }
          if (rootHeight <= 0) {
            rootHeight = touchedView.getHeight();
          }
          var maxX = Math.max(0, metrics.widthPixels.value - rootWidth);
          var maxY = Math.max(0, metrics.heightPixels.value - rootHeight);
          applyOverlayPosition(
            Math.max(0, Math.min(maxX, Math.round(startX + dx))),
            Math.max(0, Math.min(maxY, Math.round(startY + dy)))
          );
        }
        return true;
      }

      if (action === MotionEvent.ACTION_UP.value) {
        if (!moved && typeof onTap === "function") {
          scheduleOnMain(function () {
            onTap();
          });
        }
        return true;
      }

      if (action === MotionEvent.ACTION_CANCEL.value) {
        moved = false;
        return false;
      }

      return false;
    };

    view.setOnTouchListener(state.touchDispatcher);
  }

  function setExpanded(context, expanded) {
    if (!state.overlayAttached || state.ui === null) {
      return;
    }

    var View = Java.use("android.view.View");

    if (expanded) {
      state.ui.collapsed.setVisibility(View.GONE.value);
      state.ui.panel.setVisibility(View.VISIBLE.value);
      if (state.attachMode === "window" && state.params !== null && state.wm !== null) {
        var LayoutParams = Java.use("android.view.WindowManager$LayoutParams");
        state.params.flags.value =
          state.params.flags.value & ~LayoutParams.FLAG_NOT_FOCUSABLE.value;
        state.params.flags.value =
          state.params.flags.value | LayoutParams.FLAG_NOT_TOUCH_MODAL.value;
        state.wm.updateViewLayout(state.root, state.params);
      }

      scheduleOnMain(function () {
        try {
          state.ui.field.requestFocus();
          var imm = getSystemServiceSafe(context, "input_method");
          if (imm !== null && imm !== undefined) {
            imm.showSoftInput(state.ui.field, 0);
          }
        } catch (err) {
          logcat("debug", "Soft keyboard request failed: " + formatError(err));
        }
      });
    } else {
      try {
        var imm = getSystemServiceSafe(context, "input_method");
        if (imm !== null && imm !== undefined) {
          imm.hideSoftInputFromWindow(state.ui.field.getWindowToken(), 0);
        }
      } catch (err) {
        logcat("debug", "Soft keyboard hide failed: " + formatError(err));
      }

      state.ui.panel.setVisibility(View.GONE.value);
      state.ui.collapsed.setVisibility(View.VISIBLE.value);
      if (state.attachMode === "window" && state.params !== null && state.wm !== null) {
        var LayoutParams = Java.use("android.view.WindowManager$LayoutParams");
        state.params.flags.value =
          state.params.flags.value | LayoutParams.FLAG_NOT_FOCUSABLE.value;
        state.wm.updateViewLayout(state.root, state.params);
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Payload file I/O and execution
  // ---------------------------------------------------------------------------

  function readTextFile(path) {
    var File = Java.use("java.io.File");
    var FileInputStream = Java.use("java.io.FileInputStream");
    var InputStreamReader = Java.use("java.io.InputStreamReader");
    var BufferedReader = Java.use("java.io.BufferedReader");

    var file = File.$new(String(path));
    if (!file.exists()) {
      throw new Error("File does not exist: " + path);
    }
    if (file.isDirectory()) {
      throw new Error("Path is a directory: " + path);
    }
    if (!file.canRead()) {
      throw new Error("File is not readable by the app process UID: " + path);
    }
    if (file.length() > 2 * 1024 * 1024) {
      throw new Error("File exceeds the 2 MiB overlay limit: " + path);
    }

    var stream = FileInputStream.$new(file);
    var reader = null;
    try {
      // InputStreamReader(InputStream, String) avoids Charset wrapper ambiguity.
      reader = BufferedReader.$new(InputStreamReader.$new(stream, "UTF-8"));
      var output = "";
      var line = reader.readLine();
      while (line !== null) {
        output += String(line) + "\n";
        line = reader.readLine();
      }
      return output;
    } finally {
      if (reader !== null) {
        try {
          reader.close();
        } catch (_) {
          // Best effort close.
        }
      }
      try {
        stream.close();
      } catch (_) {
        // Best effort close.
      }
    }
  }

  function executeSource(source, label, filePath) {
    if (typeof source !== "string" || source.trim().length === 0) {
      reportError(label || "Eval", new Error("No JavaScript source supplied"));
      return;
    }

    var sourceLabel = String(label || "payload");
    try {
      logcat("info", "Evaluating " + sourceLabel + " (" + String(source.length) + " chars)");
      setStatus("Running " + sourceLabel + "...", false);

      // Required execution mechanism: compile the submitted text with the
      // Function constructor. It executes in global scope and can access Java,
      // Module, Memory, Process, console, and BloxxyOverlay.
      var fn = new Function(source);
      var result = fn.call(globalThis);

      state.lastExecuted = {
        source: source,
        label: sourceLabel,
        filePath: filePath || null
      };

      if (result && typeof result.then === "function") {
        result.then(
          function () {
            setStatus("OK: " + sourceLabel + " completed", false);
            logcat("info", sourceLabel + " completed (async)");
          },
          function (err) {
            reportError(sourceLabel + " async", err);
          }
        );
      } else {
        setStatus("OK: " + sourceLabel + " executed", false);
        logcat("info", sourceLabel + " executed successfully");
      }
    } catch (err) {
      reportError(sourceLabel, err);
    }
  }

  function getFieldText() {
    if (state.field === null) {
      return "";
    }
    try {
      var editable = state.field.getText();
      if (editable === null || editable === undefined) {
        return "";
      }
      return String(editable.toString());
    } catch (err) {
      logcat("warn", "Could not read the multiline field: " + formatError(err));
      return "";
    }
  }

  function resolveUserPath(rawPath) {
    var path = String(rawPath).trim();
    if (
      path === "$FILES" ||
      path.indexOf("$FILES/") === 0 ||
      path.indexOf("files/") === 0
    ) {
      if (state.context === null) {
        throw new Error("Application context is not available yet");
      }
      var filesDir = String(state.context.getFilesDir().getAbsolutePath());
      if (path === "$FILES") {
        return filesDir;
      }
      if (path.indexOf("$FILES/") === 0) {
        return filesDir + "/" + path.slice("$FILES/".length);
      }
      return filesDir + "/" + path.slice("files/".length);
    }
    return path;
  }

  function handleRunFile() {
    if (state.field === null) {
      return;
    }
    var enteredPath = getFieldText().trim();
    if (enteredPath.length === 0 || enteredPath.indexOf("\n") !== -1) {
      reportError("Run File", new Error("Enter one absolute file path in the text field"));
      return;
    }
    try {
      var path = resolveUserPath(enteredPath);
      var source = readTextFile(path);
      state.field.setText(source);
      executeSource(source, "file " + path, path);
    } catch (err) {
      reportError("Run File", err);
    }
  }

  function handleEvalText() {
    if (state.field === null) {
      return;
    }
    executeSource(getFieldText(), "field text", null);
  }

  function handleGrantPermission() {
    if (state.context === null) {
      reportError("Grant Permission", new Error("Application context is not available yet"));
      return;
    }
    if (hasOverlayPermission(state.context)) {
      setStatus("Overlay permission already granted", false);
      return;
    }
    promptForOverlayPermission(state.context);
    setStatus("Requesting Display over other apps permission...", false);
  }

  function handleReload() {
    if (state.lastExecuted !== null && state.lastExecuted.filePath) {
      try {
        var source = readTextFile(state.lastExecuted.filePath);
        if (state.field !== null) {
          state.field.setText(source);
        }
        executeSource(source, "reload " + state.lastExecuted.filePath, state.lastExecuted.filePath);
        return;
      } catch (err) {
        reportError("Reload", err);
        return;
      }
    }

    if (state.lastExecuted !== null) {
      if (state.field !== null) {
        state.field.setText(state.lastExecuted.source);
      }
      executeSource(
        state.lastExecuted.source,
        "reload " + state.lastExecuted.label,
        state.lastExecuted.filePath
      );
      return;
    }

    executeSource(DEFAULT_PAYLOAD, "default payload", null);
  }

  function createOverlayInterface(uiContext) {
    var context = uiContext;
    var LinearLayout = Java.use("android.widget.LinearLayout");
    var EditText = Java.use("android.widget.EditText");
    var View = Java.use("android.view.View");
    var ViewGroupLayoutParams = Java.use("android.view.ViewGroup$LayoutParams");
    var Gravity = Java.use("android.view.Gravity");
    var Color = Java.use("android.graphics.Color");

    var density = context.getResources().getDisplayMetrics().density.value;
    var panelWidth = Math.round(320 * density);
    var matchParent = ViewGroupLayoutParams.MATCH_PARENT.value;
    var wrapContent = ViewGroupLayoutParams.WRAP_CONTENT.value;
    state.clickHandlers = {};
    state.touchHandlers = {};

    // Expandable container. It is invisible until the floating BLOX button is
    // tapped; collapsing restores the compact button and NOT_FOCUSABLE flag.
    var root = LinearLayout.$new(context);
    root.setOrientation(LinearLayout.VERTICAL.value);
    root.setPadding(dp(context, 8), dp(context, 8), dp(context, 8), dp(context, 8));
    root.setBackground(
      roundedBackground("#E6101622", "#FF3A7BD5", dp(context, 14), Math.max(1, dp(context, 1)))
    );

    var collapsed = makeTextView(context, "BLOX", 14, "#FFFFFFFF");
    collapsed.setId(nextViewId());
    collapsed.setGravity(Gravity.CENTER.value);
    collapsed.setBackground(
      roundedBackground("#FF1769E0", "#FF69B4FF", dp(context, 14), Math.max(1, dp(context, 1)))
    );
    collapsed.setPadding(dp(context, 18), dp(context, 10), dp(context, 18), dp(context, 10));

    var panel = LinearLayout.$new(context);
    panel.setOrientation(LinearLayout.VERTICAL.value);
    panel.setVisibility(View.GONE.value);
    panel.setLayoutParams(linearLayoutParams(panelWidth, wrapContent, undefined, 0));

    var header = LinearLayout.$new(context);
    header.setOrientation(LinearLayout.HORIZONTAL.value);
    header.setGravity(Gravity.CENTER_VERTICAL.value);
    header.setPadding(dp(context, 8), dp(context, 2), dp(context, 2), dp(context, 6));
    header.setLayoutParams(linearLayoutParams(matchParent, wrapContent, undefined, 0));

    var title = makeTextView(context, "Bloxxy Console  (drag)", 13, "#FFB8D6FF");
    title.setLayoutParams(linearLayoutParams(0, wrapContent, 1.0, 0));
    header.addView(title);

    var minimize = makeButton(context, "-", "#FF24324A", "#FF4B6288", function () {
      setExpanded(context, false);
    });
    minimize.setLayoutParams(
      linearLayoutParams(wrapContent, wrapContent, undefined, dp(context, 2))
    );
    header.addView(minimize);
    panel.addView(header);

    var field = EditText.$new(context);
    field.setText(DEFAULT_PAYLOAD);
    field.setHint("JavaScript code or absolute file path");
    field.setHintTextColor(Color.parseColor("#FF7A8CA8"));
    field.setTextColor(Color.parseColor("#FFF2F7FF"));
    field.setTextSize(12);
    field.setSingleLine(false);
    field.setMinLines(6);
    field.setMaxLines(10);
    field.setGravity(Gravity.TOP.value | Gravity.START.value);
    field.setHorizontallyScrolling(false);
    field.setPadding(dp(context, 10), dp(context, 8), dp(context, 10), dp(context, 8));
    field.setBackground(
      roundedBackground("#FF0B111B", "#FF2D405C", dp(context, 8), Math.max(1, dp(context, 1)))
    );
    field.setLayoutParams(
      linearLayoutParams(matchParent, wrapContent, undefined, dp(context, 4))
    );
    panel.addView(field);

    var status = makeTextView(context, state.statusText, 12, "#FFA9E6B0");
    status.setPadding(dp(context, 4), dp(context, 4), dp(context, 4), dp(context, 4));
    status.setMaxLines(8);
    status.setLayoutParams(
      linearLayoutParams(matchParent, wrapContent, undefined, dp(context, 2))
    );
    panel.addView(status);

    function addButtonRow(buttons) {
      var row = LinearLayout.$new(context);
      row.setOrientation(LinearLayout.HORIZONTAL.value);
      row.setLayoutParams(linearLayoutParams(matchParent, wrapContent, undefined, 0));
      for (var i = 0; i < buttons.length; i += 1) {
        buttons[i].setLayoutParams(
          linearLayoutParams(0, wrapContent, 1.0, dp(context, 3))
        );
        row.addView(buttons[i]);
      }
      panel.addView(row);
    }

    var runFileButton = makeButton(context, "Run File", "#FF1B4F8A", "#FF4A8FDE", function () {
      handleRunFile();
    });
    var evalTextButton = makeButton(context, "Eval Text", "#FF0F6B4F", "#FF3FC58E", function () {
      handleEvalText();
    });
    addButtonRow([runFileButton, evalTextButton]);

    var grantButton = makeButton(
      context,
      "Grant Permission",
      "#FF62451A",
      "#FFE2A64F",
      function () {
        handleGrantPermission();
      }
    );
    var reloadButton = makeButton(context, "Reload", "#FF33415B", "#FF7387A8", function () {
      handleReload();
    });
    addButtonRow([grantButton, reloadButton]);

    root.addView(collapsed);
    root.addView(panel);

    // Dragging is handled on the collapsed button and on the header title so
    // taps on the other buttons never get swallowed by the drag detector.
    attachDrag(collapsed, function () {
      setExpanded(context, true);
    });
    attachDrag(title, null);

    state.root = root;
    state.collapsed = collapsed;
    state.panel = panel;
    state.field = field;
    state.status = status;
    state.ui = {
      root: root,
      collapsed: collapsed,
      panel: panel,
      header: header,
      field: field,
      status: status
    };
    return state.ui;
  }

  function attachWindowOverlay(context) {
    var ViewGroupLayoutParams = Java.use("android.view.ViewGroup$LayoutParams");
    var Gravity = Java.use("android.view.Gravity");
    var BuildVersion = Java.use("android.os.Build$VERSION");
    var PixelFormat = Java.use("android.graphics.PixelFormat");
    var LayoutParams = Java.use("android.view.WindowManager$LayoutParams");
    var wrapContent = ViewGroupLayoutParams.WRAP_CONTENT.value;

    var wm = getSystemServiceSafe(context, "window");
    if (wm === null || wm === undefined) {
      throw new Error("WindowManager service is unavailable");
    }

    var ui = createOverlayInterface(context);
    var sdkInt = BuildVersion.SDK_INT.value;
    var overlayType;
    if (sdkInt >= 26) {
      overlayType = LayoutParams.TYPE_APPLICATION_OVERLAY.value;
    } else {
      overlayType = LayoutParams.TYPE_PHONE.value;
    }

    var initialFlags =
      LayoutParams.FLAG_NOT_FOCUSABLE.value |
      LayoutParams.FLAG_NOT_TOUCH_MODAL.value |
      LayoutParams.FLAG_LAYOUT_IN_SCREEN.value;
    var params = LayoutParams.$new(
      wrapContent,
      wrapContent,
      overlayType,
      initialFlags,
      PixelFormat.TRANSLUCENT.value
    );
    params.gravity.value = Gravity.TOP.value | Gravity.START.value;
    params.x.value = dp(context, 16);
    params.y.value = dp(context, 120);

    wm.addView(ui.root, params);
    state.wm = wm;
    state.params = params;
    state.attachMode = "window";
    state.inAppActivity = null;
    state.overlayAttached = true;
    logcat(
      "info",
      "Floating overlay attached (type=" +
        String(overlayType) +
        ", sdk=" +
        String(sdkInt) +
        ")"
    );
    diagToast(context, "floating button attached");
    setStatus(state.statusText, state.statusIsError);
  }

  function attachInAppOverlay(context, activity) {
    if (state.overlayAttached) {
      return;
    }
    var FrameLayoutParams = Java.use("android.widget.FrameLayout$LayoutParams");
    var ViewGroupLayoutParams = Java.use("android.view.ViewGroup$LayoutParams");
    var Gravity = Java.use("android.view.Gravity");

    var ui = createOverlayInterface(activity);
    var layoutParams = FrameLayoutParams.$new(
      ViewGroupLayoutParams.WRAP_CONTENT.value,
      ViewGroupLayoutParams.WRAP_CONTENT.value,
      Gravity.TOP.value | Gravity.START.value
    );

    state.wm = null;
    state.params = null;
    state.attachMode = "in_app";
    state.inAppActivity = activity;
    try {
      activity.addContentView(ui.root, layoutParams);
    } catch (addError) {
      // Some OEM/cloud-phone Activity wrappers reject addContentView; attach
      // the same view to android.R.id.content directly as a fallback.
      var RId = Java.use("android.R$id");
      var content = activity.findViewById(RId.content.value);
      if (content === null || content === undefined) {
        throw addError;
      }
      var ViewGroup = Java.use("android.view.ViewGroup");
      Java.cast(content, ViewGroup).addView(ui.root, layoutParams);
    }
    ui.root.setX(dp(activity, 16));
    ui.root.setY(dp(activity, 120));
    state.overlayAttached = true;
    logcat(
      "info",
      "In-app overlay button attached to " + String(activity.getClass().getName())
    );
    diagToast(context, "in-app button attached");
    setStatus(state.statusText, state.statusIsError);
    scheduleLater(function () {
      watchInAppAttachment(context, activity);
    }, 1000);
  }

  // ---------------------------------------------------------------------------
  // Public helper surface for user payloads
  // ---------------------------------------------------------------------------

  function installPublicHelpers() {
    try {
      globalThis.BloxxyOverlay = {
        tag: LOG_TAG,
        packageName: PACKAGE_NAME,
        defaultPayload: DEFAULT_PAYLOAD,
        eval: function (source, label) {
          executeSource(String(source), label || "BloxxyOverlay.eval", null);
        },
        reload: handleReload,
        setStatus: setStatus,
        log: function (message) {
          logcat("info", String(message));
        }
      };
    } catch (err) {
      logcat("debug", "Could not expose BloxxyOverlay helper: " + formatError(err));
    }
  }

  // ---------------------------------------------------------------------------
  // Bootstrap
  // ---------------------------------------------------------------------------

  function start() {
    if (typeof Java === "undefined") {
      try {
        console.log("[" + LOG_TAG + "] Java bridge is unavailable");
      } catch (_) {
        // No logging transport is available.
      }
      return;
    }

    Java.perform(function () {
      try {
        installPublicHelpers();
        logcat("info", "Bootstrap started; waiting for Application context");
        pollForApplicationContext(0);
      } catch (err) {
        logcat("error", "Bootstrap failed: " + formatError(err));
      }
    });
  }

  start();
})();

