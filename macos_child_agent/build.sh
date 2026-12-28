#!/usr/bin/env bash
# Build the lightweight native Swift macOS Child Session agent (~2 MB, zero Python).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${OKWW_AGENT_OUT_DIR:-$SCRIPT_DIR/build}"
APP_NAME="${OKWW_AGENT_APP_NAME:-OK-WW 独立会话代理.app}"
BUNDLE_ID="${OKWW_AGENT_BUNDLE_ID:-org.okww.macos.childagent}"
SIGN_ID="${OKWW_CODESIGN_IDENTITY:--}"
APP_PATH="$OUT_DIR/$APP_NAME"

mkdir -p "$APP_PATH/Contents/MacOS" "$APP_PATH/Contents/Resources"

echo "Compiling native Swift OKWWChildAgent (arm64, -O)..."
swiftc -O -swift-version 5 -target arm64-apple-macosx15.0 \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework CoreMedia \
  -framework ScreenCaptureKit \
  -framework Accelerate \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  "$SCRIPT_DIR/Protocol.swift" \
  "$SCRIPT_DIR/SharedFrameRing.swift" \
  "$SCRIPT_DIR/CaptureEngine.swift" \
  "$SCRIPT_DIR/InputEngine.swift" \
  "$SCRIPT_DIR/main.swift" \
  -o "$APP_PATH/Contents/MacOS/OKWWChildAgent"

cat > "$APP_PATH/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key><string>zh_CN</string>
  <key>CFBundleDisplayName</key><string>OK-WW 独立会话代理</string>
  <key>CFBundleExecutable</key><string>OKWWChildAgent</string>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleName</key><string>OKWWChildAgent</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.4.0</string>
  <key>CFBundleVersion</key><string>41</string>
  <key>LSMinimumSystemVersion</key><string>15.0</string>
  <key>LSUIElement</key><true/>
  <key>LSMultipleInstancesProhibited</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSScreenCaptureDescription</key><string>捕获副桌面中的《鸣潮》窗口并传回主桌面官方 OK-WW。</string>
  <key>NSAppleEventsUsageDescription</key><string>在副桌面中协助激活与启动《鸣潮》。</string>
</dict>
</plist>
PLIST

chmod -R a+rX "$APP_PATH"
codesign --force --deep --sign "$SIGN_ID" --identifier "$BUNDLE_ID" "$APP_PATH"
codesign --verify --deep --strict "$APP_PATH"
du -sh "$APP_PATH"
echo "Built native Swift agent at: $APP_PATH"
