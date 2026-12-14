#!/usr/bin/env bash
# =============================================================================
# build_apk.sh -- Repackage com.roblox.client with an embedded Gadget
# =============================================================================
#
# Pipeline (fixed):
#   1. inspect/stage input (.apkm bundle, split directory, or standalone APK)
#   2. merge base + split APKs with APKEditor (hard-fail if that fails)
#   3. apktool decode (all smali* dex directories preserved)
#   4. patch AndroidManifest.xml, Application <clinit>, inspect configs
#   5. copy Gadget + config + rendered overlay into lib/<abi>/
#   6. apktool rebuild
#   7. strip old META-INF signatures, zipalign -P 16, apksigner v2/v3
#   8. verify ELF 16 KiB PT_LOAD alignment, ZIP alignment, DEX injection,
#      manifest attributes, required ABIs, and both signatures
#
# The script never downloads the target Roblox APK or Gadget binaries. In CI,
# .github/workflows/build-apk.yml downloads them on the GitHub-hosted runner and
# passes their paths here.
#
# Required external commands:
#   bash, python3, java, apktool (CLI or JAR), APKEditor.jar for split inputs,
#   Android SDK Build-Tools >= 35 (zipalign with -P, apksigner, aapt2), keytool
#   (when generating a development keystore).
#
# =============================================================================

set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
DEFAULT_OUTPUT="$ROOT_DIR/dist/roblox-bloxxy.apk"

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

note() {
  printf '[bloxxy] %s\n' "$*" >&2
}

usage() {
  cat <<'EOF'
Usage:
  bash build_apk.sh --input <bundle.apkm|merged.apk> [options]

Required input:
  --input PATH             Original .apkm bundle, split directory, or standalone
                           merged APK. May be omitted only when input/ contains
                           exactly one .apkm or .apk file.

Required Gadget binaries (unless prepared in tools/):
  --gadget-arm64 PATH      Frida >= 16.5 (17.x preferred) Android arm64 Gadget.
                           .so, .so.xz, and .so.gz are accepted. Fallback paths:
                           tools/frida-gadget-arm64.so and tools/frida-arm64.so.
  --gadget-arm PATH        Android arm (armeabi-v7a) Gadget when armv7 is built.
                           Fallback paths: tools/frida-gadget-arm.so and
                           tools/frida-arm.so.
  --gadget-x86_64 PATH     Android x86_64 Gadget. Required when the input APK
                           contains lib/x86_64. Fallback: tools/frida-gadget-x86_64.so.
  --gadget-x86 PATH        Android x86 Gadget. Required when the input APK
                           contains lib/x86. Fallback: tools/frida-gadget-x86.so.

Requested feature flags:
  --keystore PATH          Existing keystore. Passwords come from environment:
                           KEYSTORE_PASSWORD (or BLOXXY_KEYSTORE_PASSWORD),
                           KEY_PASSWORD (or BLOXXY_KEY_PASSWORD), and KEY_ALIAS
                           (or BLOXXY_KEY_ALIAS). If omitted, a development
                           keystore is generated explicitly and logged.
  --debuggable             Set android:debuggable="true" (enables run-as).
  --no-armv7               Intentionally emit an arm64-v8a-only APK.
  --rename-gadget          Rename libfrida-gadget.so to libbloxxcore.so (or the
                           value of RENAMED_GADGET_NAME), and update SMALI,
                           config, overlay path, and verification accordingly.
  --in-app-overlay         Force the console button inside the Roblox Activity
                           window instead of using TYPE_APPLICATION_OVERLAY.
  --diagnostic             Enable startup diagnostic Toasts in the overlay.
  --absolute-overlay       Write the rendered overlay to the primary user's
                           app-private files directory before Gadget loads and
                           point the script-mode config at that absolute path.

Additional options:
  --output PATH            Final signed APK (default: dist/roblox-bloxxy.apk).
  --work-dir PATH          Reuse a specific intermediate directory.
  --keep-work              Do not remove an auto-created temporary work dir.
  --gadget-name NAME       Explicit library basename (default: frida-gadget).
  --apktool PATH           apktool jar or executable (also APKTOOL_JAR env).
  --apkeditor PATH         APKEditor jar (also APKEDITOR_JAR env).
  --config PATH            Gadget config template (default: frida-gadget.config).
  --listen                 Use frida-gadget-listen.config unless --config is set.
  --overlay PATH           Overlay template (default: overlay.js).
  --payload PATH           Default payload (default: payload_example.js).
  -h, --help               Show this help.

Signing behavior:
  If --keystore is supplied, the file must exist; missing keystores and missing
  credentials are hard failures. If --keystore is omitted, a fresh development
  keystore is generated under the work directory, copied next to the final APK
  by default (chmod 600), and prominently reported. Set
  BLOXXY_EMIT_DEV_KEYSTORE=0 to suppress that copy in CI.
EOF
}

# -----------------------------------------------------------------------------
# Argument parsing
# -----------------------------------------------------------------------------

INPUT=""
OUTPUT="$DEFAULT_OUTPUT"
WORK_DIR=""
AUTO_WORK=0
KEEP_WORK=0
KEYSTORE=""
DEBUGGABLE=0
NO_ARMV7=0
RENAME_GADGET=0
GADGET_NAME="${GADGET_NAME:-frida-gadget}"
GADGET_ARM64="${GADGET_ARM64:-}"
GADGET_ARM="${GADGET_ARM:-}"
GADGET_X86_64="${GADGET_X86_64:-}"
GADGET_X86="${GADGET_X86:-}"
APKEDITOR_JAR="${APKEDITOR_JAR:-}"
APKTOOL_JAR="${APKTOOL_JAR:-}"
CONFIG_FILE="$ROOT_DIR/frida-gadget.config"
CONFIG_EXPLICIT=0
OVERLAY_FILE="$ROOT_DIR/overlay.js"
PAYLOAD_FILE="$ROOT_DIR/payload_example.js"
LISTEN_MODE=0
IN_APP_OVERLAY=0
DIAGNOSTIC_MODE=0
ABSOLUTE_OVERLAY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --input)
      [[ $# -ge 2 ]] || die "--input requires a path"
      INPUT="$2"
      shift 2
      ;;
    --output)
      [[ $# -ge 2 ]] || die "--output requires a path"
      OUTPUT="$2"
      shift 2
      ;;
    --work-dir)
      [[ $# -ge 2 ]] || die "--work-dir requires a path"
      WORK_DIR="$2"
      shift 2
      ;;
    --keystore)
      [[ $# -ge 2 ]] || die "--keystore requires a path"
      KEYSTORE="$2"
      shift 2
      ;;
    --debuggable)
      DEBUGGABLE=1
      shift
      ;;
    --no-armv7)
      NO_ARMV7=1
      shift
      ;;
    --rename-gadget)
      RENAME_GADGET=1
      shift
      ;;
    --gadget-name)
      [[ $# -ge 2 ]] || die "--gadget-name requires a value"
      GADGET_NAME="$2"
      shift 2
      ;;
    --gadget-arm64)
      [[ $# -ge 2 ]] || die "--gadget-arm64 requires a path"
      GADGET_ARM64="$2"
      shift 2
      ;;
    --gadget-arm)
      [[ $# -ge 2 ]] || die "--gadget-arm requires a path"
      GADGET_ARM="$2"
      shift 2
      ;;
    --gadget-x86_64)
      [[ $# -ge 2 ]] || die "--gadget-x86_64 requires a path"
      GADGET_X86_64="$2"
      shift 2
      ;;
    --gadget-x86)
      [[ $# -ge 2 ]] || die "--gadget-x86 requires a path"
      GADGET_X86="$2"
      shift 2
      ;;
    --apkeditor)
      [[ $# -ge 2 ]] || die "--apkeditor requires a path"
      APKEDITOR_JAR="$2"
      shift 2
      ;;
    --apktool)
      [[ $# -ge 2 ]] || die "--apktool requires a path"
      APKTOOL_JAR="$2"
      shift 2
      ;;
    --config)
      [[ $# -ge 2 ]] || die "--config requires a path"
      CONFIG_FILE="$2"
      CONFIG_EXPLICIT=1
      shift 2
      ;;
    --listen)
      LISTEN_MODE=1
      shift
      ;;
    --in-app-overlay)
      IN_APP_OVERLAY=1
      shift
      ;;
    --diagnostic)
      DIAGNOSTIC_MODE=1
      shift
      ;;
    --absolute-overlay)
      ABSOLUTE_OVERLAY=1
      shift
      ;;
    --overlay)
      [[ $# -ge 2 ]] || die "--overlay requires a path"
      OVERLAY_FILE="$2"
      shift 2
      ;;
    --payload)
      [[ $# -ge 2 ]] || die "--payload requires a path"
      PAYLOAD_FILE="$2"
      shift 2
      ;;
    --keep-work)
      KEEP_WORK=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (run with --help)"
      ;;
  esac
done

# --rename-gadget selects a neutral default name unless an explicit name or
# RENAMED_GADGET_NAME was supplied.
if (( RENAME_GADGET )) && [[ "$GADGET_NAME" == "frida-gadget" ]]; then
  GADGET_NAME="${RENAMED_GADGET_NAME:-bloxxcore}"
fi

if [[ -z "$GADGET_NAME" || ! "$GADGET_NAME" =~ ^[A-Za-z][A-Za-z0-9_.-]*$ ]]; then
  die "Invalid --gadget-name '$GADGET_NAME'. Use letters, digits, '.', '_', or '-' and start with a letter."
fi

if (( LISTEN_MODE )) && (( !CONFIG_EXPLICIT )); then
  CONFIG_FILE="$ROOT_DIR/frida-gadget-listen.config"
fi

[[ -f "$CONFIG_FILE" ]] || die "Gadget config template not found: $CONFIG_FILE"
[[ -f "$OVERLAY_FILE" ]] || die "Overlay script not found: $OVERLAY_FILE"
[[ -f "$PAYLOAD_FILE" ]] || die "Default payload not found: $PAYLOAD_FILE"

# Input discovery: never download implicitly.
if [[ -z "$INPUT" ]]; then
  shopt -s nullglob
  input_candidates=("$ROOT_DIR"/input/*.apkm "$ROOT_DIR"/input/*.apk)
  shopt -u nullglob
  if (( ${#input_candidates[@]} != 1 )); then
    die "No --input supplied and input/ does not contain exactly one .apkm/.apk. The GitHub Actions workflow downloads the remote APK inside the runner; locally pass --input explicitly."
  fi
  INPUT="${input_candidates[0]}"
fi
[[ -f "$INPUT" || -d "$INPUT" ]] || die "Input does not exist: $INPUT"

# Resolve output path and create only its parent directory. The final APK is
# installed atomically at the end, after every verification passes.
OUTPUT_PARENT="$(dirname -- "$OUTPUT")"
mkdir -p -- "$OUTPUT_PARENT"
OUTPUT_PARENT="$(cd -- "$OUTPUT_PARENT" && pwd -P)"
OUTPUT="$OUTPUT_PARENT/$(basename -- "$OUTPUT")"
if [[ -f "$INPUT" ]]; then
  INPUT_PARENT="$(cd -- "$(dirname -- "$INPUT")" && pwd -P)"
  INPUT_ABS="$INPUT_PARENT/$(basename -- "$INPUT")"
  if [[ "$INPUT_ABS" == "$OUTPUT" ]]; then
    die "Output path must not overwrite the input APK: $OUTPUT"
  fi
fi

if [[ -z "$WORK_DIR" ]]; then
  WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bloxxy-build.XXXXXX")"
  AUTO_WORK=1
else
  mkdir -p -- "$WORK_DIR"
  WORK_DIR="$(cd -- "$WORK_DIR" && pwd -P)"
fi

on_exit() {
  local rc=$?
  if (( rc != 0 )) && [[ -n "${WORK_DIR:-}" ]]; then
    note "Build failed (exit $rc); intermediate files retained at: $WORK_DIR"
  fi
}
trap on_exit EXIT

# -----------------------------------------------------------------------------
# Tool discovery
# -----------------------------------------------------------------------------

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
JAVA_BIN="${JAVA_BIN:-$(command -v java || true)}"
KEYTOOL_BIN="${KEYTOOL_BIN:-$(command -v keytool || true)}"

[[ -n "$PYTHON_BIN" ]] || die "python3 is required"
[[ -n "$JAVA_BIN" ]] || die "java is required"

if [[ -n "$APKTOOL_JAR" ]]; then
  [[ -f "$APKTOOL_JAR" ]] || die "apktool JAR not found: $APKTOOL_JAR"
  if [[ "$APKTOOL_JAR" == *.jar ]]; then
    APKTOOL_CMD=("$JAVA_BIN" -jar "$APKTOOL_JAR")
  elif [[ -x "$APKTOOL_JAR" ]]; then
    APKTOOL_CMD=("$APKTOOL_JAR")
  else
    die "--apktool must be a .jar file or an executable: $APKTOOL_JAR"
  fi
elif [[ -n "${APKTOOL_JAR_PATH:-}" ]]; then
  [[ -f "$APKTOOL_JAR_PATH" ]] || die "apktool JAR not found: $APKTOOL_JAR_PATH"
  if [[ "$APKTOOL_JAR_PATH" == *.jar ]]; then
    APKTOOL_CMD=("$JAVA_BIN" -jar "$APKTOOL_JAR_PATH")
  elif [[ -x "$APKTOOL_JAR_PATH" ]]; then
    APKTOOL_CMD=("$APKTOOL_JAR_PATH")
  else
    die "APKTOOL_JAR_PATH must be a .jar file or an executable: $APKTOOL_JAR_PATH"
  fi
elif command -v apktool >/dev/null 2>&1; then
  APKTOOL_CMD=("$(command -v apktool)")
else
  die "apktool not found. Pass --apktool /path/to/apktool.jar or install apktool."
fi

APKTOOL_HELP="$("${APKTOOL_CMD[@]}" --help 2>&1 || true)"
APKTOOL_BUILD_EXTRA=()
if [[ "$APKTOOL_HELP" == *"--use-aapt2"* ]]; then
  # --use-aapt2 is an apktool build option; decode parses resources internally.
  APKTOOL_BUILD_EXTRA=(--use-aapt2)
fi

find_build_tool() {
  local tool_name="$1"
  local env_var="$2"
  local explicit="${!env_var:-}"
  if [[ -n "$explicit" ]]; then
    [[ -x "$explicit" ]] || die "$env_var is not executable: $explicit"
    printf '%s\n' "$explicit"
    return 0
  fi
  if command -v "$tool_name" >/dev/null 2>&1; then
    command -v "$tool_name"
    return 0
  fi
  local sdk_root="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
  if [[ -n "$sdk_root" && -d "$sdk_root/build-tools" ]]; then
    local candidate
    candidate="$(find "$sdk_root/build-tools" -maxdepth 2 -type f -name "$tool_name" 2>/dev/null | sort -V | tail -n 1 || true)"
    if [[ -n "$candidate" && -x "$candidate" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  fi
  return 1
}

ZIPALIGN="$(find_build_tool zipalign ZIPALIGN || true)"
[[ -n "$ZIPALIGN" ]] || die "zipalign not found. Install Android SDK Build-Tools >= 35.0.0 or set ZIPALIGN."
ZIPALIGN_HELP="$("$ZIPALIGN" -h 2>&1 || true)"
if [[ "$ZIPALIGN_HELP" != *"-P"* ]]; then
  die "zipalign at $ZIPALIGN does not support -P. Install Android SDK Build-Tools >= 35.0.0."
fi

APKSIGNER="$(find_build_tool apksigner APKSIGNER || true)"
if [[ -z "$APKSIGNER" ]]; then
  sibling_apksigner="$(dirname -- "$ZIPALIGN")/apksigner"
  if [[ -x "$sibling_apksigner" ]]; then
    APKSIGNER="$sibling_apksigner"
  fi
fi
[[ -n "$APKSIGNER" ]] || die "apksigner not found. Install Android SDK Build-Tools >= 35.0.0 or set APKSIGNER."

AAPT2="$(find_build_tool aapt2 AAPT2 || true)"
if [[ -z "$AAPT2" ]]; then
  sibling_aapt2="$(dirname -- "$ZIPALIGN")/aapt2"
  if [[ -x "$sibling_aapt2" ]]; then
    AAPT2="$sibling_aapt2"
  fi
fi
[[ -n "$AAPT2" ]] || die "aapt2 not found (needed for binary manifest verification). Set AAPT2 or install Build-Tools."

KS_PASS="${BLOXXY_KEYSTORE_PASSWORD:-${KEYSTORE_PASSWORD:-${KEYSTORE_PASS:-}}}"
KEY_PASS_VALUE="${BLOXXY_KEY_PASSWORD:-${KEY_PASSWORD:-${KEY_PASS:-}}}"
KEY_ALIAS_VALUE="${BLOXXY_KEY_ALIAS:-${KEY_ALIAS:-${KEYSTORE_ALIAS:-}}}"
EMIT_DEV_KEYSTORE="${BLOXXY_EMIT_DEV_KEYSTORE:-1}"
GENERATED_KEYSTORE=0

if [[ -n "$KEYSTORE" ]]; then
  [[ -f "$KEYSTORE" ]] || die "--keystore file does not exist: $KEYSTORE"
  [[ -n "$KS_PASS" ]] || die "KEYSTORE_PASSWORD (or BLOXXY_KEYSTORE_PASSWORD) is required when --keystore is used"
else
  [[ -n "$KEYTOOL_BIN" ]] || die "keytool is required to generate a development keystore when --keystore is omitted"
fi

find_apkeditor() {
  if [[ -n "$APKEDITOR_JAR" ]]; then
    [[ -f "$APKEDITOR_JAR" ]] || die "APKEditor jar not found: $APKEDITOR_JAR"
    return 0
  fi
  if [[ -f "$ROOT_DIR/tools/APKEditor.jar" ]]; then
    APKEDITOR_JAR="$ROOT_DIR/tools/APKEditor.jar"
    return 0
  fi
  return 1
}

# -----------------------------------------------------------------------------
# 1. Stage input and 2. merge splits with APKEditor
# -----------------------------------------------------------------------------

INSPECT_JSON="$WORK_DIR/input-inspect.json"
note "Inspecting and staging input..."
"$PYTHON_BIN" "$ROOT_DIR/scripts/inspect_input.py" \
  --input "$INPUT" \
  --work-dir "$WORK_DIR/input" \
  --output-json "$INSPECT_JSON" \
  || die "Input inspection/staging failed"

INPUT_MODE="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["mode"])' "$INSPECT_JSON")"

MERGED_APK=""
DID_MERGE=0

if [[ "$INPUT_MODE" == "single" ]]; then
  MERGED_APK="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["single_apk"])' "$INSPECT_JSON")"
  note "Input is a standalone APK; no split merge required"
elif [[ "$INPUT_MODE" == "split" ]]; then
  find_apkeditor || die "APKEditor.jar is required to merge base + split APKs. Download APKEditor from https://github.com/REAndroid/APKEditor/releases and pass --apkeditor /path/to/APKEditor.jar (or set APKEDITOR_JAR)."
  SPLITS_DIR="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["splits_dir"])' "$INSPECT_JSON")"
  BASE_APK="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["base_apk"])' "$INSPECT_JSON")"

  mapfile -t SPLIT_FILES < <("$PYTHON_BIN" -c 'import json,sys; [print(item) for item in json.load(open(sys.argv[1]))["splits"]]' "$INSPECT_JSON")
  (( ${#SPLIT_FILES[@]} > 0 )) || die "Split input reported zero split APK files"

  note "Merging base + ${#SPLIT_FILES[@]} split APK(s) with APKEditor..."
  MERGE_OK=0
  for attempt in 1 2 3; do
    ATTEMPT_OUT="$WORK_DIR/merged-attempt-${attempt}.apk"
    ATTEMPT_LOG="$WORK_DIR/apkeditor-attempt-${attempt}.log"
    case "$attempt" in
      1)
        MERGE_CMD=("$JAVA_BIN" -jar "$APKEDITOR_JAR" m -i "$SPLITS_DIR" -o "$ATTEMPT_OUT")
        ;;
      2)
        MERGE_CMD=("$JAVA_BIN" -jar "$APKEDITOR_JAR" m -i "$BASE_APK" -s "$SPLITS_DIR" -o "$ATTEMPT_OUT")
        ;;
      3)
        MERGE_CMD=("$JAVA_BIN" -jar "$APKEDITOR_JAR" m -i "$BASE_APK" -s "${SPLIT_FILES[@]}" -o "$ATTEMPT_OUT")
        ;;
    esac
    if "${MERGE_CMD[@]}" >"$ATTEMPT_LOG" 2>&1 && [[ -s "$ATTEMPT_OUT" ]]; then
      if "$PYTHON_BIN" -c 'import sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); assert "AndroidManifest.xml" in z.namelist()' "$ATTEMPT_OUT" 2>/dev/null; then
        MERGED_APK="$ATTEMPT_OUT"
        MERGE_OK=1
        note "APKEditor merge succeeded (strategy $attempt)"
        break
      fi
    fi
  done

  if (( !MERGE_OK )); then
    for log_file in "$WORK_DIR"/apkeditor-attempt-*.log; do
      [[ -f "$log_file" ]] || continue
      printf '\n--- %s ---\n' "$(basename -- "$log_file")" >&2
      cat -- "$log_file" >&2
    done
    die "APKEditor could not merge the split set. Hard-failing rather than emitting an unmerged APK. Manual command: java -jar '$APKEDITOR_JAR' m -i '$SPLITS_DIR' -o merged.apk"
  fi
  DID_MERGE=1
else
  die "Unexpected input mode from inspect_input.py: $INPUT_MODE"
fi

[[ -s "$MERGED_APK" ]] || die "Merged/single APK is missing or empty: $MERGED_APK"

# -----------------------------------------------------------------------------
# 3. apktool decode
# -----------------------------------------------------------------------------

DECODED_DIR="$WORK_DIR/decoded"
if [[ -e "$DECODED_DIR" ]]; then
  die "Decoded directory already exists: $DECODED_DIR. Use a fresh --work-dir (or omit --work-dir) so a stale decode cannot leak into this build."
fi
DECODE_CMD=("${APKTOOL_CMD[@]}" d -f)
DECODE_CMD+=(-o "$DECODED_DIR" "$MERGED_APK")

note "Decoding merged APK with apktool..."
if ! "${DECODE_CMD[@]}" >"$WORK_DIR/apktool-decode.log" 2>&1; then
  cat -- "$WORK_DIR/apktool-decode.log" >&2
  die "apktool decode failed"
fi
[[ -f "$DECODED_DIR/AndroidManifest.xml" ]] || die "apktool decode produced no AndroidManifest.xml"

# -----------------------------------------------------------------------------
# 4. Patch manifest, Application <clinit>, config, and overlay payload
# -----------------------------------------------------------------------------

PREPARE_REPORT="$WORK_DIR/prepare-report.json"
RENDERED_OVERLAY="$WORK_DIR/overlay.rendered.js"
RENDERED_CONFIG="$WORK_DIR/gadget.config.rendered.json"

PREPARE_CMD=(
  "$PYTHON_BIN" "$ROOT_DIR/scripts/prepare_decoded.py"
  --decoded-dir "$DECODED_DIR"
  --gadget-name "$GADGET_NAME"
  --config "$CONFIG_FILE"
  --overlay "$OVERLAY_FILE"
  --payload "$PAYLOAD_FILE"
  --overlay-out "$RENDERED_OVERLAY"
  --config-out "$RENDERED_CONFIG"
  --report "$PREPARE_REPORT"
)
if (( DID_MERGE )); then
  PREPARE_CMD+=(--merged-splits)
fi
if (( DEBUGGABLE )); then
  PREPARE_CMD+=(--debuggable)
fi
if (( IN_APP_OVERLAY )); then
  PREPARE_CMD+=(--in-app-overlay)
fi
if (( DIAGNOSTIC_MODE )); then
  PREPARE_CMD+=(--diagnostic)
fi
if (( ABSOLUTE_OVERLAY )); then
  PREPARE_CMD+=(--absolute-overlay)
fi

note "Patching manifest, Application entry point, Gadget config, and overlay..."
"${PREPARE_CMD[@]}" || die "Decoded APK preparation failed"

APPLICATION_CLASS="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["application_class"])' "$PREPARE_REPORT")"
CONFIG_MODE="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["config_interaction_type"])' "$PREPARE_REPORT")"
DEX_DIR="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["dex_dir"])' "$PREPARE_REPORT")"

if [[ "$CONFIG_MODE" != "script" && "$CONFIG_MODE" != "listen" ]]; then
  die "Unsupported Gadget interaction mode: $CONFIG_MODE"
fi

note "Application class: $APPLICATION_CLASS (dex dir: $DEX_DIR); Gadget mode: $CONFIG_MODE"

# -----------------------------------------------------------------------------
# 5. Resolve Gadget sources and required ABI directories
# -----------------------------------------------------------------------------

# Establish the arm ABI set required by the task before resolving any files.
REQUIRED_ABIS=(arm64-v8a)
if (( !NO_ARMV7 )); then
  REQUIRED_ABIS+=(armeabi-v7a)
fi

for abi in "${REQUIRED_ABIS[@]}"; do
  if [[ ! -d "$DECODED_DIR/lib/$abi" ]]; then
    if [[ "$abi" == "armeabi-v7a" ]]; then
      die "Merged APK has no lib/armeabi-v7a directory. The input may omit that ABI split; rebuild with --no-armv7 to intentionally emit an arm64-only APK."
    else
      die "Merged APK has no lib/arm64-v8a directory. Verify that the .apkm contains split_config.arm64_v8a.apk and that APKEditor merged every split."
    fi
  fi
done

# The target "3arch" bundle can also contain x86_64 and/or x86. If those
# directories exist, Gadget must be injected there too; otherwise an x86 cloud
# phone would load Roblox's original x86 libraries and never start our script.
OPTIONAL_ABIS=()
if [[ -d "$DECODED_DIR/lib/x86_64" ]]; then
  OPTIONAL_ABIS+=(x86_64)
fi
if [[ -d "$DECODED_DIR/lib/x86" ]]; then
  OPTIONAL_ABIS+=(x86)
fi
if [[ -d "$DECODED_DIR/lib" ]]; then
  for abi_dir in "$DECODED_DIR"/lib/*; do
    [[ -d "$abi_dir" ]] || continue
    abi_name="$(basename -- "$abi_dir")"
    case "$abi_name" in
      arm64-v8a|armeabi-v7a|x86_64|x86)
        ;;
      *)
        die "Unsupported ABI directory lib/$abi_name in the merged APK. Refusing to produce an APK with an uninstrumented ABI."
        ;;
    esac
  done
fi
if (( ${#OPTIONAL_ABIS[@]} > 0 )); then
  for abi in "${OPTIONAL_ABIS[@]}"; do
    REQUIRED_ABIS+=("$abi")
  done
fi

has_optional_abi() {
  local needle="$1"
  local candidate
  if (( ${#OPTIONAL_ABIS[@]} == 0 )); then
    return 1
  fi
  for candidate in "${OPTIONAL_ABIS[@]}"; do
    if [[ "$candidate" == "$needle" ]]; then
      return 0
    fi
  done
  return 1
}

prepare_gadget() {
  local source_path="$1"
  local destination_path="$2"
  case "$source_path" in
    *.xz)
      "$PYTHON_BIN" -c 'import lzma, shutil, sys; src=lzma.open(sys.argv[1], "rb"); dst=open(sys.argv[2], "wb"); shutil.copyfileobj(src, dst, 1024*1024); dst.close(); src.close()' "$source_path" "$destination_path"
      ;;
    *.gz)
      "$PYTHON_BIN" -c 'import gzip, shutil, sys; src=gzip.open(sys.argv[1], "rb"); dst=open(sys.argv[2], "wb"); shutil.copyfileobj(src, dst, 1024*1024); dst.close(); src.close()' "$source_path" "$destination_path"
      ;;
    *)
      cp -- "$source_path" "$destination_path"
      ;;
  esac
  [[ -s "$destination_path" ]] || die "Prepared Gadget is empty: $destination_path"
}

if [[ -z "$GADGET_ARM64" ]]; then
  for candidate in "$ROOT_DIR/tools/frida-gadget-arm64.so" "$ROOT_DIR/tools/frida-arm64.so"; do
    if [[ -f "$candidate" ]]; then
      GADGET_ARM64="$candidate"
      break
    fi
  done
fi
if [[ -z "$GADGET_ARM64" ]]; then
  die "No arm64 Gadget supplied. Pass --gadget-arm64 /path/to/frida-gadget-<version>-android-arm64.so(.xz), or let the GitHub Actions workflow fetch Frida 17.x."
fi
[[ -f "$GADGET_ARM64" ]] || die "arm64 Gadget file not found: $GADGET_ARM64"

if (( !NO_ARMV7 )); then
  if [[ -z "$GADGET_ARM" ]]; then
    for candidate in "$ROOT_DIR/tools/frida-gadget-arm.so" "$ROOT_DIR/tools/frida-arm.so"; do
      if [[ -f "$candidate" ]]; then
        GADGET_ARM="$candidate"
        break
      fi
    done
  fi
  if [[ -z "$GADGET_ARM" ]]; then
    die "No armeabi-v7a Gadget supplied. Pass --gadget-arm, or pass --no-armv7 to intentionally emit an arm64-only APK."
  fi
  [[ -f "$GADGET_ARM" ]] || die "arm32 Gadget file not found: $GADGET_ARM"
fi

if has_optional_abi "x86_64"; then
  if [[ -z "$GADGET_X86_64" ]]; then
    for candidate in "$ROOT_DIR/tools/frida-gadget-x86_64.so" "$ROOT_DIR/tools/frida-x86_64.so"; do
      if [[ -f "$candidate" ]]; then
        GADGET_X86_64="$candidate"
        break
      fi
    done
  fi
  if [[ -z "$GADGET_X86_64" ]]; then
    die "Merged APK contains lib/x86_64 but no x86_64 Gadget was supplied. Pass --gadget-x86_64 /path/to/frida-gadget-<version>-android-x86_64.so(.xz); the GitHub Actions workflow downloads it automatically."
  fi
  [[ -f "$GADGET_X86_64" ]] || die "x86_64 Gadget file not found: $GADGET_X86_64"
fi

if has_optional_abi "x86"; then
  if [[ -z "$GADGET_X86" ]]; then
    for candidate in "$ROOT_DIR/tools/frida-gadget-x86.so" "$ROOT_DIR/tools/frida-x86.so"; do
      if [[ -f "$candidate" ]]; then
        GADGET_X86="$candidate"
        break
      fi
    done
  fi
  if [[ -z "$GADGET_X86" ]]; then
    die "Merged APK contains lib/x86 but no x86 Gadget was supplied. Pass --gadget-x86 /path/to/frida-gadget-<version>-android-x86.so(.xz); the GitHub Actions workflow downloads it automatically."
  fi
  [[ -f "$GADGET_X86" ]] || die "x86 Gadget file not found: $GADGET_X86"
fi

GADGET_ARM64_SO="$WORK_DIR/gadget-arm64.so"
prepare_gadget "$GADGET_ARM64" "$GADGET_ARM64_SO"

GADGET_ARM_SO=""
if (( !NO_ARMV7 )); then
  GADGET_ARM_SO="$WORK_DIR/gadget-arm.so"
  prepare_gadget "$GADGET_ARM" "$GADGET_ARM_SO"
fi

GADGET_X86_64_SO=""
if has_optional_abi "x86_64"; then
  GADGET_X86_64_SO="$WORK_DIR/gadget-x86_64.so"
  prepare_gadget "$GADGET_X86_64" "$GADGET_X86_64_SO"
fi

GADGET_X86_SO=""
if has_optional_abi "x86"; then
  GADGET_X86_SO="$WORK_DIR/gadget-x86.so"
  prepare_gadget "$GADGET_X86" "$GADGET_X86_SO"
fi

# -----------------------------------------------------------------------------
# 6. Inject Gadget, config, and overlay into every required ABI
# -----------------------------------------------------------------------------

GADGET_LIB="lib${GADGET_NAME}.so"
CONFIG_LIB="lib${GADGET_NAME}.config.so"
OVERLAY_LIB="lib${GADGET_NAME}.overlay.so"

for abi in "${REQUIRED_ABIS[@]}"; do
  abi_dir="$DECODED_DIR/lib/$abi"
  for output_name in "$GADGET_LIB" "$CONFIG_LIB" "$OVERLAY_LIB"; do
    if [[ -e "$abi_dir/$output_name" ]]; then
      die "Refusing to overwrite existing decoded file $abi_dir/$output_name. Use a clean Roblox APK or choose another --gadget-name."
    fi
  done

  case "$abi" in
    arm64-v8a)
      gadget_source="$GADGET_ARM64_SO"
      ;;
    armeabi-v7a)
      gadget_source="$GADGET_ARM_SO"
      ;;
    x86_64)
      gadget_source="$GADGET_X86_64_SO"
      ;;
    x86)
      gadget_source="$GADGET_X86_SO"
      ;;
    *)
      die "Internal error: unhandled ABI $abi"
      ;;
  esac

  cp -- "$gadget_source" "$abi_dir/$GADGET_LIB"
  cp -- "$RENDERED_CONFIG" "$abi_dir/$CONFIG_LIB"
  cp -- "$RENDERED_OVERLAY" "$abi_dir/$OVERLAY_LIB"
done

note "Injected $GADGET_LIB, $CONFIG_LIB, and $OVERLAY_LIB into: ${REQUIRED_ABIS[*]}"

# -----------------------------------------------------------------------------
# 7. apktool rebuild
# -----------------------------------------------------------------------------

UNSIGNED_APK="$WORK_DIR/unsigned.apk"
BUILD_CMD=("${APKTOOL_CMD[@]}" b)
if (( ${#APKTOOL_BUILD_EXTRA[@]} > 0 )); then
  BUILD_CMD+=("${APKTOOL_BUILD_EXTRA[@]}")
fi
BUILD_CMD+=("$DECODED_DIR" -o "$UNSIGNED_APK")

note "Rebuilding APK with apktool..."
if ! "${BUILD_CMD[@]}" >"$WORK_DIR/apktool-build.log" 2>&1; then
  cat -- "$WORK_DIR/apktool-build.log" >&2
  die "apktool build failed"
fi
[[ -s "$UNSIGNED_APK" ]] || die "apktool produced no APK"

# Remove any original v1 signature entries before aligning and signing. The
# rebuilt APK is then signed fresh with v2 and v3 (v4 disabled).
CLEAN_APK="$WORK_DIR/unsigned-clean.apk"
"$PYTHON_BIN" "$ROOT_DIR/scripts/verify_apk.py" strip-signatures "$UNSIGNED_APK" "$CLEAN_APK" \
  || die "Failed to strip old signature entries from rebuilt APK"
[[ -s "$CLEAN_APK" ]] || die "Signature-stripped APK is empty"

# -----------------------------------------------------------------------------
# 8. zipalign (-P 16) and sign (v2 + v3)
# -----------------------------------------------------------------------------

ALIGNED_APK="$WORK_DIR/aligned.apk"
note "Aligning APK with zipalign -P 16..."
if ! "$ZIPALIGN" -P 16 -f 4 "$CLEAN_APK" "$ALIGNED_APK" >"$WORK_DIR/zipalign.log" 2>&1; then
  cat -- "$WORK_DIR/zipalign.log" >&2
  die "zipalign -P 16 failed"
fi
if ! "$ZIPALIGN" -c -P 16 4 "$ALIGNED_APK" >"$WORK_DIR/zipalign-check.log" 2>&1; then
  cat -- "$WORK_DIR/zipalign-check.log" >&2
  die "zipalign verification failed immediately after alignment"
fi

if [[ -n "$KEYSTORE" ]]; then
  KS_PATH="$KEYSTORE"
  if [[ -z "$KEY_PASS_VALUE" ]]; then
    KEY_PASS_VALUE="$KS_PASS"
  fi
  if [[ -z "$KEY_ALIAS_VALUE" && -n "$KEYTOOL_BIN" ]]; then
    detected_alias="$("$KEYTOOL_BIN" -list -keystore "$KS_PATH" -storepass "$KS_PASS" 2>/dev/null | "$PYTHON_BIN" -c 'import re, sys
matches = []
for line in sys.stdin:
    match = re.match(r"^(.+?),\s+.*PrivateKeyEntry", line.strip())
    if match:
        matches.append(match.group(1).strip())
print(matches[0] if len(matches) == 1 else "")
' || true)"
    if [[ -n "$detected_alias" ]]; then
      KEY_ALIAS_VALUE="$detected_alias"
    fi
  fi
  [[ -n "$KEY_ALIAS_VALUE" ]] || die "Key alias is required with --keystore; set KEY_ALIAS (or BLOXXY_KEY_ALIAS)"
else
  KS_PATH="$WORK_DIR/dev.keystore"
  [[ -n "$KS_PASS" ]] || KS_PASS="android"
  KEY_PASS_VALUE="$KS_PASS"
  [[ -n "$KEY_ALIAS_VALUE" ]] || KEY_ALIAS_VALUE="bloxxy"
  GENERATED_KEYSTORE=1

  note "No --keystore supplied; explicitly generating a development keystore at $KS_PATH"
  note "Use the same keystore on future builds if you need to install updates without uninstalling."
  if ! "$KEYTOOL_BIN" -genkeypair \
    -keystore "$KS_PATH" \
    -storetype PKCS12 \
    -storepass "$KS_PASS" \
    -keypass "$KEY_PASS_VALUE" \
    -alias "$KEY_ALIAS_VALUE" \
    -keyalg RSA \
    -keysize 3072 \
    -validity 10000 \
    -dname "CN=Bloxxy Dev, OU=Instrumentation, O=Local Build, L=Unknown, ST=Unknown, C=US" \
    -noprompt >/dev/null 2>"$WORK_DIR/keytool.log"; then
    cat -- "$WORK_DIR/keytool.log" >&2
    die "keytool failed to generate the development keystore"
  fi
fi

SIGNED_APK="$WORK_DIR/signed.apk"
export BLOXXY_KS_PASS="$KS_PASS"
export BLOXXY_KEY_PASS="$KEY_PASS_VALUE"

note "Signing APK with apksigner (v2 + v3 enabled, v4 disabled)..."
if ! "$APKSIGNER" sign \
  --ks "$KS_PATH" \
  --ks-key-alias "$KEY_ALIAS_VALUE" \
  --ks-pass env:BLOXXY_KS_PASS \
  --key-pass env:BLOXXY_KEY_PASS \
  --v1-signing-enabled true \
  --v2-signing-enabled true \
  --v3-signing-enabled true \
  --v4-signing-enabled false \
  --out "$SIGNED_APK" \
  "$ALIGNED_APK" >"$WORK_DIR/apksigner-sign.log" 2>&1; then
  cat -- "$WORK_DIR/apksigner-sign.log" >&2
  unset BLOXXY_KS_PASS BLOXXY_KEY_PASS
  die "apksigner signing failed"
fi
unset BLOXXY_KS_PASS BLOXXY_KEY_PASS
[[ -s "$SIGNED_APK" ]] || die "apksigner produced no signed APK"

# -----------------------------------------------------------------------------
# 9. Independent final verification
# -----------------------------------------------------------------------------

VERIFY_REPORT="$WORK_DIR/verify-report.json"
VERIFY_CMD=(
  "$PYTHON_BIN" "$ROOT_DIR/scripts/verify_apk.py" verify
  --apk "$SIGNED_APK"
  --gadget-name "$GADGET_NAME"
  --application-class "$APPLICATION_CLASS"
  --config-mode "$CONFIG_MODE"
  --payload "$PAYLOAD_FILE"
  --report "$VERIFY_REPORT"
  --apksigner "$APKSIGNER"
  --zipalign "$ZIPALIGN"
  --aapt2 "$AAPT2"
)
for abi in "${REQUIRED_ABIS[@]}"; do
  VERIFY_CMD+=(--abi "$abi")
done
if (( DEBUGGABLE )); then
  VERIFY_CMD+=(--debuggable)
fi
if (( ABSOLUTE_OVERLAY )) && [[ "$CONFIG_MODE" == "script" ]]; then
  VERIFY_CMD+=(--absolute-overlay)
fi

note "Running independent final verification..."
"${VERIFY_CMD[@]}" || die "Final APK verification failed; no output APK was published"
[[ -s "$VERIFY_REPORT" ]] || die "Verification did not produce a report"

# -----------------------------------------------------------------------------
# 10. Publish only after all checks pass
# -----------------------------------------------------------------------------

FINAL_SHA256="$("$PYTHON_BIN" -c 'import hashlib, sys
digest = hashlib.sha256()
with open(sys.argv[1], "rb") as handle:
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
' "$SIGNED_APK")"
TMP_APK="${OUTPUT}.tmp.$$"
TMP_SHA="${OUTPUT}.sha256.tmp.$$"
TMP_REPORT="${OUTPUT}.verify.json.tmp.$$"

cp -- "$SIGNED_APK" "$TMP_APK"
printf '%s  %s\n' "$FINAL_SHA256" "$(basename -- "$OUTPUT")" >"$TMP_SHA"
cp -- "$VERIFY_REPORT" "$TMP_REPORT"
mv -f -- "$TMP_APK" "$OUTPUT"
mv -f -- "$TMP_SHA" "${OUTPUT}.sha256"
mv -f -- "$TMP_REPORT" "${OUTPUT}.verify.json"

if (( GENERATED_KEYSTORE && EMIT_DEV_KEYSTORE )); then
  DEV_KEY_DEST="${OUTPUT%.apk}.dev.keystore"
  cp -- "$KS_PATH" "$DEV_KEY_DEST"
  chmod 600 -- "$DEV_KEY_DEST"
  note "Development keystore copied to: $DEV_KEY_DEST (mode 600). Keep it private and reuse it for updates."
fi

note "Signed APK ready: $OUTPUT"
note "SHA-256: $FINAL_SHA256"
note "ABIs: ${REQUIRED_ABIS[*]}"
note "Application class: $APPLICATION_CLASS ($DEX_DIR); Gadget mode: $CONFIG_MODE"
note "Verification report: ${OUTPUT}.verify.json"

# Clean up only a temporary directory this script created with mktemp.
if (( AUTO_WORK && !KEEP_WORK )); then
  case "$WORK_DIR" in
    "${TMPDIR:-/tmp}"/bloxxy-build.*|/tmp/bloxxy-build.*)
      rm -rf -- "$WORK_DIR"
      ;;
  esac
fi

