#!/bin/bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SHELL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SHELL_DIR/../.." && pwd)"
VENV_PY="$REPO_ROOT/.venv/bin/python"

[ "$(uname -s)" = "Darwin" ] || { echo "error: macOS only" >&2; exit 1; }
command -v uv >/dev/null 2>&1 || { echo "error: uv is required" >&2; exit 1; }
if [ ! -x "$VENV_PY" ]; then
  echo "==> Creating virtual environment at $REPO_ROOT/.venv"
  uv venv --python 3.12 "$REPO_ROOT/.venv"
fi
APP_VERSION="$(python3 -c "import sys; sys.path.insert(0, '$SHELL_DIR'); from freefall_shell.version import __version__; print(__version__)" 2>/dev/null || echo "0.3.0")"
echo "==> Packaging Freefall.app v${APP_VERSION}"

# Resolve standalone CPython 3.12 runtime directory from .venv/bin/python symlink
REAL_PY="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$VENV_PY")"
RUNTIME_SRC="$(cd "$(dirname "$REAL_PY")/.." && pwd)"
[ -d "$RUNTIME_SRC/bin" ] && [ -d "$RUNTIME_SRC/lib" ] || {
  echo "error: expected standalone Python runtime at $RUNTIME_SRC" >&2
  exit 1
}

WORK="${FREEFALL_DMG_WORK:-$REPO_ROOT/build/shell-dmg}"
STAGING="$WORK/staging"
APP_DIR="$STAGING/Freefall.app"
DIST="${FREEFALL_DMG_DIST:-$REPO_ROOT/dist}"
DMG_PATH="$DIST/Freefall-macOS.dmg"

echo "==> Preparing staging directory at $STAGING"
rm -rf "$WORK"
mkdir -p "$STAGING" "$DIST" "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources/app"

echo "==> Copying standalone Python runtime from $RUNTIME_SRC"
ditto "$RUNTIME_SRC" "$APP_DIR/Contents/Resources/runtime"
# Remove any old editable/site packages in the base runtime if present, keep stdlib clean
BUNDLED_PY="$APP_DIR/Contents/Resources/runtime/bin/python3"
[ -x "$BUNDLED_PY" ] || BUNDLED_PY="$APP_DIR/Contents/Resources/runtime/bin/python"

echo "==> Installing freefall + PySide6-Essentials + macOS backends into bundled runtime"
rm -f "$APP_DIR/Contents/Resources/runtime/lib/python"*"/EXTERNALLY-MANAGED"
uv pip install --break-system-packages --python "$BUNDLED_PY" \
  "$REPO_ROOT" \
  "PySide6-Essentials>=6.8.0" \
  "sounddevice>=0.5.0" \
  "Pillow>=11.0.0" \
  "mss>=10.0.0" \
  "pyobjc-framework-Cocoa>=10.0" \
  "pyobjc-framework-Quartz>=10.0" \
  "pyobjc-framework-ApplicationServices>=10.0"

echo "==> Copying freefall_shell package"
rsync -a \
  --exclude "__pycache__" \
  --exclude "*.pyc" \
  --exclude "settings.json" \
  --exclude "freefall.toml" \
  "$SHELL_DIR/freefall_shell" \
  "$APP_DIR/Contents/Resources/app/"

echo "==> Copying icon & metadata"
ICON_SRC=""
for candidate in \
  "$REPO_ROOT/app/build/Freefall.app/Contents/Resources/AppIcon.icns" \
  "/Applications/Freefall.app/Contents/Resources/AppIcon.icns"; do
  if [ -f "$candidate" ]; then
    ICON_SRC="$candidate"
    break
  fi
done
if [ -n "$ICON_SRC" ]; then
  cp "$ICON_SRC" "$APP_DIR/Contents/Resources/AppIcon.icns"
fi

printf 'APPL????' > "$APP_DIR/Contents/PkgInfo"

cat > "$APP_DIR/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleDevelopmentRegion</key>
	<string>en</string>
	<key>CFBundleDisplayName</key>
	<string>Freefall</string>
	<key>CFBundleExecutable</key>
	<string>Freefall</string>
	<key>CFBundleIconFile</key>
	<string>AppIcon</string>
	<key>CFBundleIdentifier</key>
	<string>ai.freefall.app</string>
	<key>CFBundleInfoDictionaryVersion</key>
	<string>6.0</string>
	<key>CFBundleName</key>
	<string>Freefall</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>${APP_VERSION}</string>
	<key>CFBundleVersion</key>
	<string>1</string>
	<key>LSApplicationCategoryType</key>
	<string>public.app-category.productivity</string>
	<key>LSMinimumSystemVersion</key>
	<string>14.0</string>
	<key>LSUIElement</key>
	<true/>
	<key>NSHighResolutionCapable</key>
	<true/>
	<key>NSPrincipalClass</key>
	<string>NSApplication</string>
	<key>NSScreenCaptureUsageDescription</key>
	<string>Freefall looks at your screen so it can see what you ask about and check its own work.</string>
	<key>NSMicrophoneUsageDescription</key>
	<string>Freefall listens while you hold the talk key so you can ask for things with your voice.</string>
	<key>NSAppleEventsUsageDescription</key>
	<string>Freefall uses Apple Events to control apps on your Mac when you ask it to.</string>
	<key>NSAccessibilityUsageDescription</key>
	<string>Freefall uses Accessibility to press buttons and type in apps for you, and to stop the moment you touch the mouse or keyboard.</string>
	<key>NSHumanReadableCopyright</key>
	<string>MIT License</string>
</dict>
</plist>
PLIST

LAUNCHER_SRC="$WORK/launcher.c"
cat > "$LAUNCHER_SRC" <<'CSRC'
#include <Python.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int is_py_flag(const char *arg) {
    return strcmp(arg, "-B") == 0 || strcmp(arg, "-m") == 0 || strcmp(arg, "-c") == 0 ||
           strcmp(arg, "-u") == 0 || strcmp(arg, "-s") == 0 || strcmp(arg, "-E") == 0 ||
           strcmp(arg, "-I") == 0;
}

int main(int argc, char **argv) {
    char raw_exe[PATH_MAX];
    uint32_t size = sizeof(raw_exe);
    if (_NSGetExecutablePath(raw_exe, &size) != 0) {
        fprintf(stderr, "freefall: executable path too long\n");
        return 1;
    }
    char exe_path[PATH_MAX];
    if (!realpath(raw_exe, exe_path)) {
        strncpy(exe_path, raw_exe, sizeof(exe_path) - 1);
        exe_path[sizeof(exe_path) - 1] = '\0';
    }

    char contents_dir[PATH_MAX];
    strncpy(contents_dir, exe_path, sizeof(contents_dir) - 1);
    contents_dir[sizeof(contents_dir) - 1] = '\0';
    char *macos_slash = strrchr(contents_dir, '/');
    if (macos_slash) *macos_slash = '\0'; /* .../Contents/MacOS */
    char *contents_slash = strrchr(contents_dir, '/');
    if (contents_slash) *contents_slash = '\0'; /* .../Contents */

    char bundle_dir[PATH_MAX];
    strncpy(bundle_dir, contents_dir, sizeof(bundle_dir) - 1);
    bundle_dir[sizeof(bundle_dir) - 1] = '\0';
    char *bundle_slash = strrchr(bundle_dir, '/');
    if (bundle_slash) *bundle_slash = '\0'; /* .../Freefall.app */

    char runtime_dir[PATH_MAX];
    char app_dir[PATH_MAX];
    snprintf(runtime_dir, sizeof(runtime_dir), "%s/Resources/runtime", contents_dir);
    snprintf(app_dir, sizeof(app_dir), "%s/Resources/app", contents_dir);

    setenv("PYTHONHOME", runtime_dir, 1);

    const char *old_pp = getenv("PYTHONPATH");
    if (old_pp && old_pp[0]) {
        char new_pp[PATH_MAX * 2];
        snprintf(new_pp, sizeof(new_pp), "%s:%s", app_dir, old_pp);
        setenv("PYTHONPATH", new_pp, 1);
    } else {
        setenv("PYTHONPATH", app_dir, 1);
    }

    const char *home = getenv("HOME");
    char data_dir[PATH_MAX];
    if (home && home[0]) {
        snprintf(data_dir, sizeof(data_dir), "%s/Library/Application Support/FreefallShell", home);
    } else {
        snprintf(data_dir, sizeof(data_dir), "/tmp/FreefallShell");
    }
    setenv("FREEFALL_SHELL_DATA_DIR", data_dir, 1);
    setenv("FREEFALL_APP_BUNDLE", bundle_dir, 1);

    const char *old_path = getenv("PATH");
    char new_path[PATH_MAX * 4];
    if (old_path && old_path[0]) {
        snprintf(new_path, sizeof(new_path), "%s/bin:%s", runtime_dir, old_path);
    } else {
        snprintf(new_path, sizeof(new_path), "%s/bin:/usr/bin:/bin", runtime_dir);
    }
    setenv("PATH", new_path, 1);

    if (argc > 1 && is_py_flag(argv[1])) {
        char **py_argv = calloc((size_t)argc + 1, sizeof(char *));
        if (!py_argv) return 1;
        py_argv[0] = exe_path;
        for (int i = 1; i < argc; i++) py_argv[i] = argv[i];
        py_argv[argc] = NULL;
        int rc = Py_BytesMain(argc, py_argv);
        free(py_argv);
        return rc;
    }

    chdir(app_dir);
    char **gui_argv = calloc((size_t)argc + 4, sizeof(char *));
    if (!gui_argv) return 1;
    int n = 0;
    gui_argv[n++] = exe_path;
    gui_argv[n++] = "-B";
    gui_argv[n++] = "-m";
    gui_argv[n++] = "freefall_shell.app";
    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn_", 5) == 0) continue;
        gui_argv[n++] = argv[i];
    }
    gui_argv[n] = NULL;
    int rc = Py_BytesMain(n, gui_argv);
    free(gui_argv);
    return rc;
}
CSRC

echo "==> Compiling native ARM64 Mach-O launcher"
RUNTIME_DIR_IN_APP="$APP_DIR/Contents/Resources/runtime"
install_name_tool -id "@rpath/libpython3.12.dylib" "$RUNTIME_DIR_IN_APP/lib/libpython3.12.dylib"
clang -O2 -arch arm64 \
  -I"$RUNTIME_DIR_IN_APP/include/python3.12" \
  -L"$RUNTIME_DIR_IN_APP/lib" \
  -lpython3.12 \
  -Wl,-rpath,@executable_path/../Resources/runtime/lib \
  "$LAUNCHER_SRC" \
  -o "$APP_DIR/Contents/MacOS/Freefall"
chmod +x "$APP_DIR/Contents/MacOS/Freefall"
otool -L "$APP_DIR/Contents/MacOS/Freefall"

echo "==> Signing Freefall.app"
SIGN_ID="${FREEFALL_SIGN_ID:-}"
LOCAL_SIGN="${FREEFALL_LOCAL_SIGN:-1}"
SIGN_KC=""

keychains() {
  security list-keychains -d user | sed 's/^[[:space:]]*//;s/^"//;s/"$//'
}
set_keychains() {
  set --
  while IFS= read -r kc; do
    [ -n "$kc" ] && set -- "$@" "$kc"
  done
  if [ "$#" -gt 0 ]; then
    security list-keychains -d user -s "$@"
  fi
}

if [ -z "$SIGN_ID" ] && [ "$LOCAL_SIGN" = 1 ] && [ -x "$REPO_ROOT/app/scripts/local-identity.sh" ]; then
  OLD_KCS="$(keychains)"
  trap 'printf "%s\n" "$OLD_KCS" | set_keychains' EXIT
  SIGN_ID="$("$REPO_ROOT/app/scripts/local-identity.sh")"
  SIGN_KC="$HOME/Library/Keychains/freefall-signing.keychain-db"
  printf '%s\n%s\n' "$OLD_KCS" "$SIGN_KC" | set_keychains
  codesign --keychain "$SIGN_KC" --force --deep --timestamp=none --sign "$SIGN_ID" "$APP_DIR"
else
  SIGN_ID="${SIGN_ID:--}"
  codesign --force --deep --sign "$SIGN_ID" "$APP_DIR"
fi
codesign --verify --deep --strict "$APP_DIR" || true

echo "==> Creating DMG at $DMG_PATH"
ln -sfn /Applications "$STAGING/Applications"
rm -f "$DMG_PATH"
hdiutil create -volname "Freefall" -srcfolder "$STAGING" -ov -format UDZO "$DMG_PATH"

(
  cd "$DIST"
  shasum -a 256 "Freefall-macOS.dmg" > SHA256SUMS
)

echo "==> Done:"
ls -lh "$DMG_PATH"
cat "$DIST/SHA256SUMS"
