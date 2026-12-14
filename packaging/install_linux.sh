#!/usr/bin/env bash
# Install the prebuilt Linux LightSync bundle for the current user (no root needed).
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/LightSync"
BIN_DIR="$HOME/.local/bin"
ICON_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/256x256/apps"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

mkdir -p "$APP_DIR" "$BIN_DIR" "$ICON_DIR" "$DESKTOP_DIR"
rm -rf "$APP_DIR/_internal"
cp -a "$SRC/." "$APP_DIR/"
ln -sf "$APP_DIR/light-sync" "$BIN_DIR/light-sync"
ln -sf "$APP_DIR/light-sync-cli" "$BIN_DIR/light-sync-cli"

if [ -f "$APP_DIR/lightsync.png" ]; then
    cp -f "$APP_DIR/lightsync.png" "$ICON_DIR/light-sync.png"
fi

cat > "$DESKTOP_DIR/light-sync.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LightSync
Comment=Screen-to-light sync for ESPHome and Philips Hue lights
Exec=$APP_DIR/light-sync
Icon=light-sync
Terminal=false
Categories=Utility;AudioVideo;
EOF

echo "Installed LightSync to $APP_DIR"
echo "Run 'light-sync' (from $BIN_DIR) or launch LightSync from your application menu."
