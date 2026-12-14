package com.bloxxy.roothelper;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Bundle;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/**
 * Root-assisted helper for the Bloxxy Roblox instrumentation workflow.
 *
 * The app intentionally uses only framework APIs so it can be built with the
 * Android SDK command-line tools and has no ABI-specific native libraries.
 */
public final class MainActivity extends Activity {
    private static final String TARGET_PACKAGE = "com.roblox.client";
    private static final String PAYLOAD_ASSET = "payload_example.js";
    private static final int COLOR_ACCENT = Color.rgb(23, 105, 224);
    private static final int COLOR_BG = Color.rgb(238, 242, 247);
    private static final int COLOR_TEXT = Color.rgb(24, 34, 50);
    private static final int COLOR_MUTED = Color.rgb(76, 91, 112);

    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private final List<Button> actionButtons = new ArrayList<Button>();

    private ScrollView scrollView;
    private TextView rootStatusView;
    private EditText payloadInput;
    private EditText commandInput;
    private TextView outputView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(buildUi());
        checkRoot();
    }

    @Override
    protected void onDestroy() {
        executor.shutdownNow();
        super.onDestroy();
    }

    private View buildUi() {
        scrollView = new ScrollView(this);
        scrollView.setFillViewport(true);
        scrollView.setBackgroundColor(COLOR_BG);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(16), dp(16), dp(16), dp(24));
        root.setBackgroundColor(COLOR_BG);

        TextView title = new TextView(this);
        title.setText("Bloxxy Root Helper");
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 24);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        title.setTextColor(COLOR_TEXT);
        root.addView(title);

        TextView subtitle = new TextView(this);
        subtitle.setText(
            "Root controls for com.roblox.client (Bloxxy Roblox). "
                + "No ADB is required on this device."
        );
        subtitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        subtitle.setTextColor(COLOR_MUTED);
        subtitle.setPadding(0, dp(4), 0, dp(12));
        root.addView(subtitle);

        rootStatusView = new TextView(this);
        rootStatusView.setText("Root: checking...");
        rootStatusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        rootStatusView.setTypeface(Typeface.DEFAULT_BOLD);
        rootStatusView.setTextColor(Color.rgb(120, 90, 20));
        rootStatusView.setBackgroundColor(Color.rgb(255, 244, 204));
        rootStatusView.setPadding(dp(12), dp(10), dp(12), dp(10));
        root.addView(rootStatusView, matchWrap(dp(4)));

        addActionButton(root, "Check Root", new Runnable() {
            @Override
            public void run() {
                checkRoot();
            }
        });
        addActionButton(root, "Grant Roblox Overlay Permission", new Runnable() {
            @Override
            public void run() {
                grantOverlayPermission();
            }
        });
        addActionButton(root, "Launch Bloxxy Roblox", new Runnable() {
            @Override
            public void run() {
                launchRoblox();
            }
        });
        addActionButton(root, "Force Stop Bloxxy Roblox", new Runnable() {
            @Override
            public void run() {
                forceStopRoblox();
            }
        });

        addSectionHeader(root, "Payload JavaScript");
        addHint(
            root,
            "Written as payload.js into every Roblox app data directory and as "
                + "/data/local/tmp/bloxxy_payload.js. In the Bloxxy Roblox overlay, "
                + "enter files/payload.js and tap Run File."
        );
        payloadInput = new EditText(this);
        payloadInput.setTypeface(Typeface.MONOSPACE);
        payloadInput.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        payloadInput.setTextColor(COLOR_TEXT);
        payloadInput.setGravity(Gravity.TOP | Gravity.START);
        payloadInput.setSingleLine(false);
        payloadInput.setMinLines(8);
        payloadInput.setMaxLines(18);
        payloadInput.setHorizontallyScrolling(false);
        payloadInput.setInputType(
            InputType.TYPE_CLASS_TEXT
                | InputType.TYPE_TEXT_FLAG_MULTI_LINE
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        );
        payloadInput.setBackgroundColor(Color.WHITE);
        payloadInput.setPadding(dp(10), dp(8), dp(10), dp(8));
        payloadInput.setText(new String(readAssetBytes(PAYLOAD_ASSET), StandardCharsets.UTF_8));
        root.addView(payloadInput, matchWrap(dp(4)));

        addActionButton(root, "Write Payload to Roblox", new Runnable() {
            @Override
            public void run() {
                writePayloadToRoblox();
            }
        });

        addSectionHeader(root, "Custom Root Command");
        addHint(root, "Executes through su -c and prints stdout/stderr below.");
        commandInput = new EditText(this);
        commandInput.setTypeface(Typeface.MONOSPACE);
        commandInput.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        commandInput.setTextColor(COLOR_TEXT);
        commandInput.setGravity(Gravity.TOP | Gravity.START);
        commandInput.setSingleLine(false);
        commandInput.setMinLines(2);
        commandInput.setMaxLines(6);
        commandInput.setHorizontallyScrolling(false);
        commandInput.setInputType(
            InputType.TYPE_CLASS_TEXT
                | InputType.TYPE_TEXT_FLAG_MULTI_LINE
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        );
        commandInput.setBackgroundColor(Color.WHITE);
        commandInput.setPadding(dp(10), dp(8), dp(10), dp(8));
        commandInput.setText("id");
        commandInput.setHint("Command passed to su -c");
        root.addView(commandInput, matchWrap(dp(4)));

        addActionButton(root, "Run Root Command", new Runnable() {
            @Override
            public void run() {
                runCustomRootCommand();
            }
        });

        addSectionHeader(root, "Output");
        outputView = new TextView(this);
        outputView.setTypeface(Typeface.MONOSPACE);
        outputView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        outputView.setTextColor(COLOR_TEXT);
        outputView.setTextIsSelectable(true);
        outputView.setBackgroundColor(Color.WHITE);
        outputView.setPadding(dp(10), dp(10), dp(10), dp(10));
        outputView.setText("Ready.\n");
        root.addView(outputView, matchWrap(dp(4)));

        scrollView.addView(
            root,
            new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        );
        return scrollView;
    }

    private void addActionButton(LinearLayout parent, String label, final Runnable action) {
        Button button = new Button(this);
        button.setAllCaps(false);
        button.setText(label);
        button.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        button.setTextColor(Color.WHITE);
        button.setBackgroundColor(COLOR_ACCENT);
        button.setPadding(dp(12), dp(10), dp(12), dp(10));
        button.setLayoutParams(matchWrap(dp(8)));
        button.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View view) {
                action.run();
            }
        });
        parent.addView(button);
        actionButtons.add(button);
    }

    private void addSectionHeader(LinearLayout parent, String text) {
        TextView header = new TextView(this);
        header.setText(text);
        header.setTextSize(TypedValue.COMPLEX_UNIT_SP, 18);
        header.setTypeface(Typeface.DEFAULT_BOLD);
        header.setTextColor(COLOR_TEXT);
        header.setPadding(0, dp(18), 0, dp(4));
        parent.addView(header);
    }

    private void addHint(LinearLayout parent, String text) {
        TextView hint = new TextView(this);
        hint.setText(text);
        hint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        hint.setTextColor(COLOR_MUTED);
        hint.setPadding(0, 0, 0, dp(6));
        parent.addView(hint);
    }

    private LinearLayout.LayoutParams matchWrap(int topMargin) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT
        );
        params.topMargin = topMargin;
        return params;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void setButtonsEnabled(final boolean enabled) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                for (Button button : actionButtons) {
                    button.setEnabled(enabled);
                }
            }
        });
    }

    private void checkRoot() {
        rootStatusView.setText("Root: checking...");
        rootStatusView.setTextColor(Color.rgb(120, 90, 20));
        rootStatusView.setBackgroundColor(Color.rgb(255, 244, 204));
        executeRootCommand("Check root", "id", "id", null, true);
    }

    private void grantOverlayPermission() {
        String script =
            "appops set " + TARGET_PACKAGE + " SYSTEM_ALERT_WINDOW allow 2>&1"
                + " || cmd appops set " + TARGET_PACKAGE
                + " SYSTEM_ALERT_WINDOW allow 2>&1";
        executeRootCommand(
            "Grant Roblox overlay permission",
            script,
            script,
            null,
            false
        );
    }

    private void launchRoblox() {
        String script =
            "monkey -p " + TARGET_PACKAGE
                + " -c android.intent.category.LAUNCHER 1 2>&1"
                + " || am start -a android.intent.action.MAIN"
                + " -c android.intent.category.LAUNCHER"
                + " -p " + TARGET_PACKAGE + " 2>&1";
        executeRootCommand("Launch Bloxxy Roblox", script, script, null, false);
    }

    private void forceStopRoblox() {
        String script = "am force-stop " + TARGET_PACKAGE;
        executeRootCommand("Force stop Bloxxy Roblox", script, script, null, false);
    }

    private void runCustomRootCommand() {
        String command = commandInput.getText().toString().trim();
        if (command.length() == 0) {
            appendText("\n===== Custom root command =====\nNo command entered.\n");
            return;
        }
        String shown = command.length() > 500 ? command.substring(0, 500) + " ..." : command;
        executeRootCommand("Custom root command", shown, command, null, false);
    }

    private void writePayloadToRoblox() {
        String source = payloadInput.getText().toString();
        if (source.trim().length() == 0) {
            appendText("\n===== Write payload =====\nPayload is empty.\n");
            return;
        }
        byte[] payload = source.getBytes(StandardCharsets.UTF_8);
        File cacheFile = new File(getCacheDir(), "bloxxy_payload.js");
        try {
            FileOutputStream stream = new FileOutputStream(cacheFile);
            try {
                stream.write(payload);
                stream.flush();
            } finally {
                stream.close();
            }
        } catch (IOException error) {
            appendText(
                "\n===== Write payload =====\nCould not write cache file: "
                    + error
                    + "\n"
            );
            return;
        }
        String quotedCache = shellQuote(cacheFile.getAbsolutePath());
        String script = ""
            + "set -e\n"
            + "mkdir -p /data/local/tmp\n"
            + "cp " + quotedCache + " /data/local/tmp/bloxxy_payload.js\n"
            + "chmod 644 /data/local/tmp/bloxxy_payload.js\n"
            + "found=0\n"
            + "for d in /data/user/*/com.roblox.client; do\n"
            + "  [ -d \"$d\" ] || continue\n"
            + "  mkdir -p \"$d/files\"\n"
            + "  cp /data/local/tmp/bloxxy_payload.js \"$d/files/payload.js\"\n"
            + "  owner=\"$(stat -c '%u:%g' \"$d\" 2>/dev/null)\"\n"
            + "  if [ -n \"$owner\" ] && chown \"$owner\" \"$d/files/payload.js\" 2>/dev/null; then\n"
            + "    chmod 600 \"$d/files/payload.js\"\n"
            + "  else\n"
            + "    chmod 644 \"$d/files/payload.js\"\n"
            + "  fi\n"
            + "  restorecon -R \"$d/files\" 2>/dev/null || true\n"
            + "  echo \"Staged app payload: $d/files/payload.js\"\n"
            + "  found=1\n"
            + "done\n"
            + "if [ \"$found\" = \"0\" ]; then\n"
            + "  echo \"Roblox app data directory not found; staged /data/local/tmp/bloxxy_payload.js only\"\n"
            + "fi\n";
        executeRootCommand(
            "Write payload to Roblox",
            "(payload from editor, " + payload.length + " bytes)",
            script,
            null,
            false
        );
    }

    private static String shellQuote(String value) {
        return "'" + value.replace("'", "'\\''") + "'";
    }

    private void executeRootCommand(
        final String label,
        final String displayCommand,
        final String script,
        final byte[] stdin,
        final boolean rootCheck
    ) {
        setButtonsEnabled(false);
        executor.execute(new Runnable() {
            @Override
            public void run() {
                final ShellResult result = runAsRoot(script, stdin);
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        appendResult(label, displayCommand, result);
                        if (rootCheck) {
                            updateRootStatus(result);
                        }
                        setButtonsEnabled(true);
                    }
                });
            }
        });
    }

    private void updateRootStatus(ShellResult result) {
        boolean granted = result.started
            && result.exitCode == 0
            && result.output.contains("uid=0");
        if (granted) {
            rootStatusView.setText("Root: GRANTED");
            rootStatusView.setTextColor(Color.rgb(18, 100, 54));
            rootStatusView.setBackgroundColor(Color.rgb(214, 248, 226));
        } else if (!result.started) {
            rootStatusView.setText("Root: su binary unavailable");
            rootStatusView.setTextColor(Color.rgb(150, 30, 30));
            rootStatusView.setBackgroundColor(Color.rgb(255, 226, 226));
        } else {
            rootStatusView.setText("Root: not granted or su failed");
            rootStatusView.setTextColor(Color.rgb(150, 30, 30));
            rootStatusView.setBackgroundColor(Color.rgb(255, 226, 226));
        }
    }

    private void appendResult(String label, String displayCommand, ShellResult result) {
        StringBuilder builder = new StringBuilder();
        builder.append("\n===== ").append(label).append(" =====\n");
        if (displayCommand != null && displayCommand.length() > 0) {
            builder.append("$ ").append(displayCommand).append("\n");
        }
        if (!result.started) {
            builder.append("Could not start su: ").append(result.error).append("\n");
        } else {
            builder.append("exit=").append(result.exitCode).append("\n");
            if (result.error != null && result.error.length() > 0) {
                builder.append(result.error).append("\n");
            }
            String text = result.output == null ? "" : result.output.trim();
            if (text.length() == 0) {
                builder.append("(no output)\n");
            } else {
                builder.append(text).append("\n");
            }
        }
        appendText(builder.toString());
    }

    private void appendText(String text) {
        String existing = outputView.getText().toString();
        String combined = existing + text;
        if (combined.length() > 40000) {
            combined = combined.substring(combined.length() - 40000);
        }
        outputView.setText(combined);
        scrollView.post(new Runnable() {
            @Override
            public void run() {
                scrollView.fullScroll(View.FOCUS_DOWN);
            }
        });
    }

    private static final class ShellResult {
        final boolean started;
        final int exitCode;
        final String output;
        final String error;

        ShellResult(boolean started, int exitCode, String output, String error) {
            this.started = started;
            this.exitCode = exitCode;
            this.output = output;
            this.error = error;
        }
    }

    private ShellResult runAsRoot(String script, byte[] stdin) {
        ShellResult first = runProcess(new String[] {"su", "-c", script}, stdin);
        if (!first.started || !looksLikeUnsupportedSuOption(first.output)) {
            return first;
        }
        return runProcess(new String[] {"su", "0", "sh", "-c", script}, stdin);
    }

    private static boolean looksLikeUnsupportedSuOption(String output) {
        if (output == null) {
            return false;
        }
        String lower = output.toLowerCase();
        return lower.contains("unknown option")
            || lower.contains("invalid option")
            || lower.contains("usage:")
            || lower.contains("su: -c");
    }

    private ShellResult runProcess(String[] command, byte[] stdin) {
        Process process = null;
        try {
            ProcessBuilder builder = new ProcessBuilder(command);
            builder.redirectErrorStream(true);
            process = builder.start();
            if (stdin != null) {
                try {
                    OutputStream stream = process.getOutputStream();
                    stream.write(stdin);
                    stream.flush();
                } catch (IOException ignored) {
                    // su may exit before consuming stdin when root is denied.
                }
            }
            try {
                process.getOutputStream().close();
            } catch (IOException ignored) {
                // Process already exited.
            }
            byte[] outputBytes = readAllBytes(process.getInputStream());
            boolean finished = process.waitFor(30, TimeUnit.SECONDS);
            if (!finished) {
                process.destroyForcibly();
                return new ShellResult(
                    true,
                    -1,
                    new String(outputBytes, StandardCharsets.UTF_8),
                    "Command timed out after 30 seconds"
                );
            }
            return new ShellResult(
                true,
                process.exitValue(),
                new String(outputBytes, StandardCharsets.UTF_8),
                null
            );
        } catch (Exception error) {
            if (process != null) {
                process.destroy();
            }
            return new ShellResult(false, -1, "", error.toString());
        }
    }

    private byte[] readAssetBytes(String name) {
        InputStream stream = null;
        try {
            stream = getAssets().open(name);
            return readAllBytes(stream);
        } catch (IOException error) {
            String message = error.getMessage();
            if (message == null) {
                message = error.toString();
            }
            String fallback =
                "console.log('Could not read bundled asset: "
                    + message.replace("'", "")
                    + "');\n";
            return fallback.getBytes(StandardCharsets.UTF_8);
        } finally {
            if (stream != null) {
                try {
                    stream.close();
                } catch (IOException ignored) {
                    // Best effort close.
                }
            }
        }
    }

    private static byte[] readAllBytes(InputStream stream) throws IOException {
        ByteArrayOutputStream output = new ByteArrayOutputStream();
        byte[] buffer = new byte[4096];
        int count;
        while ((count = stream.read(buffer)) != -1) {
            output.write(buffer, 0, count);
        }
        return output.toByteArray();
    }
}

