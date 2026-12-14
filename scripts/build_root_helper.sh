#!/usr/bin/env bash
# Build the standalone Bloxxy Root Helper Android app.
#
# The helper is pure Java/Android framework code (no native libraries), so the
# resulting APK works on any ABI, including Redfinger x86_64 and ARM instances.
# It performs all root operations with `su -c` from the app process.

set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
OUTPUT="$ROOT_DIR/dist/bloxxy-root-helper.apk"
KEYSTORE=""
KEEP_WORK=0

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

note() {
  printf '[root-helper] %s\n' "$*" >&2
}

usage() {
  cat <<'EOF'
Usage:
  bash scripts/build_root_helper.sh [--output PATH] [--keystore PATH] [--keep-work]

Environment:
  ANDROID_HOME / ANDROID_SDK_ROOT   Android SDK root containing platforms/ and build-tools/
  ANDROID_JAR                       Explicit android.jar path (optional)
  BLOXXY_KEYSTORE_PASSWORD          Keystore password
  BLOXXY_KEY_PASSWORD               Key password (defaults to keystore password)
  BLOXXY_KEY_ALIAS                  Key alias (auto-detected for a single private key)
  BLOXXY_EMIT_DEV_KEYSTORE          Set 0 to avoid copying an auto-generated dev keystore
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output)
      [[ $# -ge 2 ]] || die "--output requires a path"
      OUTPUT="$2"
      shift 2
      ;;
    --keystore)
      [[ $# -ge 2 ]] || die "--keystore requires a path"
      KEYSTORE="$2"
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
      die "Unknown option: $1"
      ;;
  esac
done

OUTPUT_PARENT="$(dirname -- "$OUTPUT")"
mkdir -p -- "$OUTPUT_PARENT"
OUTPUT_PARENT="$(cd -- "$OUTPUT_PARENT" && pwd -P)"
OUTPUT="$OUTPUT_PARENT/$(basename -- "$OUTPUT")"

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bloxxy-root-helper.XXXXXX")"
on_exit() {
  local rc=$?
  if (( rc != 0 )); then
    note "Build failed (exit $rc); work directory retained at: $WORK_DIR"
  fi
}
trap on_exit EXIT

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
JAVA_BIN="${JAVA_BIN:-$(command -v java || true)}"
JAVAC_BIN="${JAVAC_BIN:-$(command -v javac || true)}"
JAR_BIN="${JAR_BIN:-$(command -v jar || true)}"
KEYTOOL_BIN="${KEYTOOL_BIN:-$(command -v keytool || true)}"

[[ -n "$PYTHON_BIN" ]] || die "python3 is required"
[[ -n "$JAVA_BIN" ]] || die "java is required"
[[ -n "$JAVAC_BIN" ]] || die "javac is required"
[[ -n "$JAR_BIN" ]] || die "jar is required"

SDK_ROOT="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/usr/local/lib/android/sdk}}"
export ANDROID_HOME="$SDK_ROOT"
export ANDROID_SDK_ROOT="$SDK_ROOT"

if [[ -z "${ANDROID_JAR:-}" ]]; then
  ANDROID_JAR="$(find "$SDK_ROOT/platforms" -maxdepth 2 -type f -name android.jar 2>/dev/null | sort -V | tail -n 1 || true)"
fi
[[ -n "$ANDROID_JAR" && -f "$ANDROID_JAR" ]] || die "android.jar not found. Install an Android platform SDK package."

find_tool() {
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
  local candidate
  candidate="$(find "$SDK_ROOT/build-tools" -maxdepth 2 -type f -name "$tool_name" 2>/dev/null | sort -V | tail -n 1 || true)"
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    printf '%s\n' "$candidate"
    return 0
  fi
  return 1
}

D8="$(find_tool d8 D8 || true)"
AAPT2="$(find_tool aapt2 AAPT2 || true)"
ZIPALIGN="$(find_tool zipalign ZIPALIGN || true)"
APKSIGNER="$(find_tool apksigner APKSIGNER || true)"

[[ -n "$D8" ]] || die "d8 not found in PATH or Android Build-Tools"
[[ -n "$AAPT2" ]] || die "aapt2 not found in PATH or Android Build-Tools"
[[ -n "$ZIPALIGN" ]] || die "zipalign not found in PATH or Android Build-Tools"
[[ -n "$APKSIGNER" ]] || die "apksigner not found in PATH or Android Build-Tools"

ZIPALIGN_HELP="$("$ZIPALIGN" -h 2>&1 || true)"
[[ "$ZIPALIGN_HELP" == *"-P"* ]] || die "zipalign lacks -P support; install Build-Tools >= 35.0.0"

KS_PASS="${BLOXXY_KEYSTORE_PASSWORD:-${KEYSTORE_PASSWORD:-${KEYSTORE_PASS:-}}}"
KEY_PASS_VALUE="${BLOXXY_KEY_PASSWORD:-${KEY_PASSWORD:-${KEY_PASS:-}}}"
KEY_ALIAS_VALUE="${BLOXXY_KEY_ALIAS:-${KEY_ALIAS:-${KEYSTORE_ALIAS:-}}}"
EMIT_DEV_KEYSTORE="${BLOXXY_EMIT_DEV_KEYSTORE:-1}"
GENERATED_KEYSTORE=0

if [[ -n "$KEYSTORE" ]]; then
  [[ -f "$KEYSTORE" ]] || die "--keystore file does not exist: $KEYSTORE"
  [[ -n "$KS_PASS" ]] || die "BLOXXY_KEYSTORE_PASSWORD is required with --keystore"
  if [[ -z "$KEY_PASS_VALUE" ]]; then
    KEY_PASS_VALUE="$KS_PASS"
  fi
  if [[ -z "$KEY_ALIAS_VALUE" && -n "$KEYTOOL_BIN" ]]; then
    KEY_ALIAS_VALUE="$("$KEYTOOL_BIN" -list -keystore "$KEYSTORE" -storepass "$KS_PASS" 2>/dev/null | "$PYTHON_BIN" -c 'import re, sys
matches = []
for line in sys.stdin:
    match = re.match(r"^(.+?),\s+.*PrivateKeyEntry", line.strip())
    if match:
        matches.append(match.group(1).strip())
print(matches[0] if len(matches) == 1 else "")
' || true)"
  fi
  [[ -n "$KEY_ALIAS_VALUE" ]] || die "Key alias is required with --keystore; set BLOXXY_KEY_ALIAS"
else
  [[ -n "$KEYTOOL_BIN" ]] || die "keytool is required to generate a development keystore"
  [[ -n "$KS_PASS" ]] || KS_PASS="android"
  KEY_PASS_VALUE="$KS_PASS"
  [[ -n "$KEY_ALIAS_VALUE" ]] || KEY_ALIAS_VALUE="bloxxyroot"
  GENERATED_KEYSTORE=1
fi

mkdir -p \
  "$WORK_DIR/classes" \
  "$WORK_DIR/dex" \
  "$WORK_DIR/assets"

cp -- "$ROOT_DIR/payload_example.js" "$WORK_DIR/assets/payload_example.js"

note "Compiling MainActivity.java..."
"$JAVAC_BIN" \
  -Xlint:-options \
  -source 8 \
  -target 8 \
  -bootclasspath "$ANDROID_JAR" \
  -d "$WORK_DIR/classes" \
  "$ROOT_DIR/root-helper/src/com/bloxxy/roothelper/MainActivity.java"

note "Dexing classes with d8..."
"$JAR_BIN" cf "$WORK_DIR/classes.jar" -C "$WORK_DIR/classes" .
"$D8" \
  --lib "$ANDROID_JAR" \
  --min-api 26 \
  --output "$WORK_DIR/dex" \
  "$WORK_DIR/classes.jar"
[[ -s "$WORK_DIR/dex/classes.dex" ]] || die "d8 did not produce classes.dex"

note "Linking manifest, resources, and assets with aapt2..."
"$AAPT2" compile \
  --dir "$ROOT_DIR/root-helper/res" \
  -o "$WORK_DIR/res.zip"
"$AAPT2" link \
  -o "$WORK_DIR/base.apk" \
  -I "$ANDROID_JAR" \
  --manifest "$ROOT_DIR/root-helper/AndroidManifest.xml" \
  -A "$WORK_DIR/assets" \
  "$WORK_DIR/res.zip"

"$PYTHON_BIN" -c 'import sys, zipfile
archive = zipfile.ZipFile(sys.argv[1], "a", compression=zipfile.ZIP_DEFLATED)
archive.write(sys.argv[2], "classes.dex")
archive.close()
' "$WORK_DIR/base.apk" "$WORK_DIR/dex/classes.dex"

note "Aligning APK..."
"$ZIPALIGN" -P 16 -f 4 "$WORK_DIR/base.apk" "$WORK_DIR/aligned.apk"
"$ZIPALIGN" -c -P 16 4 "$WORK_DIR/aligned.apk"

if (( GENERATED_KEYSTORE )); then
  KS_PATH="$WORK_DIR/dev.keystore"
  note "No --keystore supplied; generating a development keystore"
  if ! "$KEYTOOL_BIN" -genkeypair \
    -keystore "$KS_PATH" \
    -storetype PKCS12 \
    -storepass "$KS_PASS" \
    -keypass "$KEY_PASS_VALUE" \
    -alias "$KEY_ALIAS_VALUE" \
    -keyalg RSA \
    -keysize 3072 \
    -validity 10000 \
    -dname "CN=Bloxxy Root Helper, OU=Instrumentation, O=Local Build, L=Unknown, ST=Unknown, C=US" \
    -noprompt >/dev/null 2>"$WORK_DIR/keytool.log"; then
    cat -- "$WORK_DIR/keytool.log" >&2
    die "keytool failed to generate development keystore"
  fi
else
  KS_PATH="$KEYSTORE"
fi

SIGNED_APK="$WORK_DIR/bloxxy-root-helper-signed.apk"
export BLOXXY_KS_PASS="$KS_PASS"
export BLOXXY_KEY_PASS="$KEY_PASS_VALUE"

note "Signing APK with v2 and v3 signatures..."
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
  "$WORK_DIR/aligned.apk" >"$WORK_DIR/apksigner.log" 2>&1; then
  cat -- "$WORK_DIR/apksigner.log" >&2
  unset BLOXXY_KS_PASS BLOXXY_KEY_PASS
  die "apksigner failed"
fi
unset BLOXXY_KS_PASS BLOXXY_KEY_PASS

if ! VERIFY_OUT="$("$APKSIGNER" verify --verbose --print-certs "$SIGNED_APK" 2>&1)"; then
  printf '%s\n' "$VERIFY_OUT" >&2
  die "apksigner verification failed"
fi
printf '%s\n' "$VERIFY_OUT" >&2
grep -q 'Verified using v2 scheme.*: true' <<<"$VERIFY_OUT" || die "v2 signature missing"
grep -q 'Verified using v3 scheme.*: true' <<<"$VERIFY_OUT" || die "v3 signature missing"
"$ZIPALIGN" -c -P 16 4 "$SIGNED_APK" >/dev/null

FINAL_SHA256="$("$PYTHON_BIN" -c 'import hashlib, sys
digest = hashlib.sha256()
with open(sys.argv[1], "rb") as handle:
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
' "$SIGNED_APK")"

TMP_APK="${OUTPUT}.tmp.$$"
TMP_SHA="${OUTPUT}.sha256.tmp.$$"
cp -- "$SIGNED_APK" "$TMP_APK"
printf '%s  %s\n' "$FINAL_SHA256" "$(basename -- "$OUTPUT")" >"$TMP_SHA"
mv -f -- "$TMP_APK" "$OUTPUT"
mv -f -- "$TMP_SHA" "${OUTPUT}.sha256"

if (( GENERATED_KEYSTORE && EMIT_DEV_KEYSTORE )); then
  DEV_KEY_DEST="${OUTPUT%.apk}.dev.keystore"
  cp -- "$KS_PATH" "$DEV_KEY_DEST"
  chmod 600 -- "$DEV_KEY_DEST"
  note "Development keystore copied to $DEV_KEY_DEST"
fi

note "Signed APK: $OUTPUT"
note "SHA-256: $FINAL_SHA256"

if (( !KEEP_WORK )); then
  case "$WORK_DIR" in
    "${TMPDIR:-/tmp}"/bloxxy-root-helper.*|/tmp/bloxxy-root-helper.*)
      rm -rf -- "$WORK_DIR"
      ;;
  esac
fi

