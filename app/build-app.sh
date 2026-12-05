#!/bin/bash
# 构建 CodexAutoPilot.app（原生 WKWebView 壳）
# 用法：app/build-app.sh [输出目录]        默认 ~/Desktop
#      app/build-app.sh --no-icon          跳过图标（图标渲染失败时兜底）
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
NAME=CodexAutoPilot
BUNDLE_ID=dev.local.codexautopilot.ui
VERSION=$(python3 - "$ROOT" <<'PY'
import json, re, sys, pathlib
p = pathlib.Path(sys.argv[1]) / "cap" / "config.py"
m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', p.read_text())
print(m.group(1) if m else "0.1.0")
PY
)
ARCH=$(uname -m)
OUT_DIR="${1:-$HOME/Desktop}"
[ "${1:-}" = "--no-icon" ] && OUT_DIR="$HOME/Desktop"
WITH_ICON=1
[ "${1:-}" = "--no-icon" ] && WITH_ICON=0

BUILD="$ROOT/app/build"
APP="$OUT_DIR/$NAME.app"
rm -rf "$BUILD"; mkdir -p "$BUILD"

echo "==> 编译窗口壳 (Swift $(swiftc --version | head -1 | awk '{print $4}'))"
swiftc -O -swift-version 5 \
  -target "${ARCH}-apple-macos13.0" \
  -framework Cocoa -framework WebKit \
  -o "$BUILD/$NAME" "$ROOT/app/CodexAutoPilotWindow.swift"

ICON_LINE=""
if [ "$WITH_ICON" = "1" ]; then
  echo "==> 生成图标"
  if swiftc -O -swift-version 5 -target "${ARCH}-apple-macos13.0" \
       -framework AppKit -o "$BUILD/mkicon" "$ROOT/app/make-icon.swift" 2>"$BUILD/icon.err" \
     && "$BUILD/mkicon" "$BUILD/AppIcon.iconset" >/dev/null \
     && iconutil -c icns "$BUILD/AppIcon.iconset" -o "$BUILD/AppIcon.icns" 2>>"$BUILD/icon.err"; then
    ICON_LINE="<key>CFBundleIconFile</key><string>AppIcon</string>"
  else
    echo "    图标生成失败，跳过（详见 $BUILD/icon.err）"
  fi
fi

echo "==> 组装 $APP"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BUILD/$NAME" "$APP/Contents/MacOS/$NAME"
[ -f "$BUILD/AppIcon.icns" ] && cp "$BUILD/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key><string>zh_CN</string>
  <key>CFBundleExecutable</key><string>$NAME</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleName</key><string>$NAME</string>
  <key>CFBundleDisplayName</key><string>Codex 额度续跑管家</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  $ICON_LINE
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.developer-tools</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSRequiresAquaSystemAppearance</key><false/>
</dict>
</plist>
PLIST
printf 'APPL????' > "$APP/Contents/PkgInfo"

echo "==> 本地签名 (ad-hoc)"
codesign --force --deep --sign - --timestamp=none "$APP" 2>&1 | sed 's/^/    /'



echo
echo "完成：$APP"
echo "  双击打开，或：open \"$APP\""
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP/Contents/Info.plist" 2>/dev/null | sed 's/^/  版本 /'
du -sh "$APP" | awk '{print "  体积 "$1}'
