#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SHELL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SHELL_DIR/../.." && pwd)"
PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
APP_DIR="/Applications/Freefall.app"

if [ ! -x "$PYTHON_BIN" ]; then
  echo "error: Python brain not found at $PYTHON_BIN" >&2
  exit 1
fi

ICON_SRC=""
if [ -f "$APP_DIR/Contents/Resources/AppIcon.icns" ]; then
  ICON_SRC="$APP_DIR/Contents/Resources/AppIcon.icns"
elif [ -f "$REPO_ROOT/app/build/Freefall.app/Contents/Resources/AppIcon.icns" ]; then
  ICON_SRC="$REPO_ROOT/app/build/Freefall.app/Contents/Resources/AppIcon.icns"
fi

TMP_ICON=""
if [ -n "$ICON_SRC" ]; then
  TMP_ICON="$(mktemp -t freefall_icon).icns"
  cp "$ICON_SRC" "$TMP_ICON"
fi

rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

if [ -n "$TMP_ICON" ] && [ -f "$TMP_ICON" ]; then
  mv "$TMP_ICON" "$APP_DIR/Contents/Resources/AppIcon.icns"
fi

printf 'APPL????' > "$APP_DIR/Contents/PkgInfo"

cat > "$APP_DIR/Contents/Info.plist" <<'PLIST'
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
	<string>0.2.0</string>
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

cat > "$APP_DIR/Contents/MacOS/Freefall" <<LAUNCHER
#!/bin/sh
set -e
SHELL_DIR="$SHELL_DIR"
PYTHON_BIN="$PYTHON_BIN"
export PYTHONPATH="\$SHELL_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
cd "\$SHELL_DIR"
exec "\$PYTHON_BIN" -B -m freefall_shell.app "\$@"
LAUNCHER

chmod +x "$APP_DIR/Contents/MacOS/Freefall"
codesign --force --deep --sign - "$APP_DIR"
touch "$APP_DIR"

echo "Installed $APP_DIR -> $SHELL_DIR (freefall_shell.app)"
