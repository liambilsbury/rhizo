#!/bin/bash
# Android SDK build-tools, android.jar and aapt2 lookup
# shellcheck disable=SC2034

ANDROID_SDK_BUILD_TOOLS_VERSION=34.0.0
ANDROID_SDK_PLATFORM=android-34

# print RHIZO_ANDROID_SDK or the android-sdk input cache path
android_sdk_root() {
  echo "${RHIZO_ANDROID_SDK:-${RHIZO_INPUT_CACHE:-$HOME/.cache/rhizo/inputs}/android-sdk}"
}

# set D8, ZIPALIGN, APKSIGNER, ANDROID_JAR and AAPT2
android_sdk_resolve() {
  local sdk bt tool
  sdk="$(android_sdk_root)"
  bt="$sdk/build-tools/$ANDROID_SDK_BUILD_TOOLS_VERSION"
  for tool in d8 zipalign apksigner; do
    [[ -x "$bt/$tool" ]] || { echo "no $tool in $bt" >&2; return 1; }
  done
  D8="$bt/d8"; ZIPALIGN="$bt/zipalign"; APKSIGNER="$bt/apksigner"
  ANDROID_JAR="$sdk/platforms/$ANDROID_SDK_PLATFORM/android.jar"
  [[ -f "$ANDROID_JAR" ]] || { echo "no $ANDROID_JAR" >&2; return 1; }
  [[ -n "${SHARE:-}" ]] || { echo "SHARE is unset" >&2; return 1; }
  AAPT2="$SHARE/aapt2"
  [[ -x "$AAPT2" ]] || { echo "no $AAPT2" >&2; return 1; }
  return 0
}

# create $SHARE/rhizo-testapp-debug.keystore with keytool
android_debug_keystore() {
  [[ -n "${SHARE:-}" ]] || { echo "SHARE is unset" >&2; return 1; }
  KS="$SHARE/rhizo-testapp-debug.keystore"
  [[ -f "$KS" ]] && return 0
  keytool -genkeypair -v -keystore "$KS" -storepass android -keypass android \
    -alias rhizonettest -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=Rhizo NetTest, OU=Rhizo, O=Rhizo, L=NA, S=NA, C=US" >/dev/null
}
