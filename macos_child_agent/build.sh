#!/usr/bin/env bash
# Build the lightweight native Swift macOS Child Session agent (~2 MB, zero Python).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${OK_AGENT_OUT_DIR:-$SCRIPT_DIR/build}"
APP_NAME="${OK_AGENT_APP_NAME:-OKChildAgent.app}"
BUNDLE_ID="${OK_AGENT_BUNDLE_ID:-org.okscript.macos.childagent}"
SIGN_ID="${OK_CODESIGN_IDENTITY:--}"
APP_PATH="$OUT_DIR/$APP_NAME"

mkdir -p "$APP_PATH/Contents/MacOS" "$APP_PATH/Contents/Resources"

echo "Compiling native Swift OKChildAgent (arm64, -O)..."
swiftc -O -parse-as-library -swift-version 5 -target arm64-apple-macosx15.0 \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework CoreMedia \
  -framework ScreenCaptureKit \
  -framework Accelerate \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  "$SCRIPT_DIR/Protocol.swift" \
  "$SCRIPT_DIR/CaptureEngine.swift" \
  "$SCRIPT_DIR/InputEngine.swift" \
  "$SCRIPT_DIR/main.swift" \
  -o "$APP_PATH/Contents/MacOS/OKChildAgent"

cat > "$APP_PATH/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key><string>en</string>
  <key>CFBundleDisplayName</key><string>OKChildAgent</string>
  <key>CFBundleExecutable</key><string>OKChildAgent</string>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleName</key><string>OKChildAgent</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.4.0</string>
  <key>CFBundleVersion</key><string>41</string>
  <key>LSMinimumSystemVersion</key><string>15.0</string>
  <key>LSUIElement</key><true/>
  <key>LSMultipleInstancesProhibited</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSScreenCaptureDescription</key><string>Capture the configured application window in this session.</string>
</dict>
</plist>
PLIST

codesign --force --deep --sign "$SIGN_ID" --identifier "$BUNDLE_ID" "$APP_PATH"
codesign --verify --deep --strict "$APP_PATH"
du -sh "$APP_PATH"
echo "Built native Swift agent at: $APP_PATH"
