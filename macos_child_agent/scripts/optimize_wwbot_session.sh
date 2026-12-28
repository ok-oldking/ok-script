#!/usr/bin/env bash
# Reversible memory & CPU slimming for a dedicated macOS Child Session user (e.g. wwbot).
#
# Scoped strictly to `gui/<wwbot_uid>`: never modifies the host user's session or system files.
#
# Usage:
#   sudo bash optimize_wwbot_session.sh --apply [--user wwbot] [--install-autostart]
#   sudo bash optimize_wwbot_session.sh --restore [--user wwbot] [--remove-autostart]
#   sudo bash optimize_wwbot_session.sh --status [--user wwbot]

set -euo pipefail

ACTION="status"
TARGET_USER="wwbot"
INSTALL_AUTOSTART=0
REMOVE_AUTOSTART=0
AGENT_BIN="/Users/Shared/OK-WW-Official/OK-WW 独立会话代理.app/Contents/MacOS/OKWWChildAgent"
AUTOSTART_LABEL="org.okww.macos.childagent"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) ACTION="apply"; shift ;;
    --restore) ACTION="restore"; shift ;;
    --status) ACTION="status"; shift ;;
    --user) TARGET_USER="$2"; shift 2 ;;
    --install-autostart) INSTALL_AUTOSTART=1; shift ;;
    --remove-autostart) REMOVE_AUTOSTART=1; shift ;;
    --agent-bin) AGENT_BIN="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

TARGET_UID="$(id -u "$TARGET_USER")"
DOMAIN="gui/${TARGET_UID}"
AUTOSTART_PLIST="/Users/${TARGET_USER}/Library/LaunchAgents/${AUTOSTART_LABEL}.plist"

# Duplicate third-party global LaunchAgents & non-essential macOS user agents not needed
# inside a headless game-isolation user account. All changes are 100% reversible via --restore.
DISABLE_LABELS=(
  # Third-party global agents (already running in primary user session)
  "com.adobe.ccxprocess"
  "com.logi.cp-dev-mgr"
  "com.logi.optionsplus"
  "com.logi.optionsplus.logivoice"
  "com.logitech.LogiRightSight.Agent"
  "com.netease.uuremote.agent"
  "com.google.keystone.agent"
  "com.google.keystone.xpcservice"
  # Non-essential macOS background services for a game-only worker account
  "com.apple.chronod"
  "com.apple.SafariBookmarksSyncAgent"
  "com.apple.Safari.SafeBrowsing.Service"
  "com.apple.Spotlight"
  "com.apple.corespotlightd"
  "com.apple.photoanalysisd"
  "com.apple.mediaanalysisd"
  "com.apple.bird"
  "com.apple.cloudd"
  "com.apple.imagent"
  "com.apple.identityservicesd"
  "com.apple.AirPlayUIAgent"
  "com.apple.UniversalControl"
)

LEFTOVER_GUI_APPS=(
  "Activity Monitor"
  "System Settings"
  "Terminal"
  "Notes"
)

print_summary() {
  local tag="$1"
  ps -axo pid,user,%cpu,rss,command | awk -v u="$TARGET_USER" -v t="$tag" '
    $2 == u {
      n++; rss += $4; cpu += $3;
      if ($0 ~ /Client-Mac-Shipping/) { grss += $4; gcpu += $3; }
    }
    END {
      printf "=== [%s] %s: %d procs | Total RSS=%.1f MB (excl. game: %.1f MB) | Total CPU=%.1f%% (excl. game: %.1f%%) ===\n",
             t, u, n, rss/1024, (rss-grss)/1024, cpu, cpu-gcpu
    }'
}

if [[ "$ACTION" == "status" ]]; then
  print_summary "STATUS"
  [[ -f "$AUTOSTART_PLIST" ]] && echo "Autostart plist: installed ($AUTOSTART_PLIST)" || echo "Autostart plist: not installed"
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo to manage ${DOMAIN}." >&2
  exit 1
fi

print_summary "BEFORE"

if [[ "$ACTION" == "apply" ]]; then
  echo "Quitting leftover desktop GUI apps in ${TARGET_USER}..."
  for app in "${LEFTOVER_GUI_APPS[@]}"; do
    launchctl asuser "$TARGET_UID" sudo -u "$TARGET_USER" osascript -e "if application \"${app}\" is running then tell application \"${app}\" to quit" >/dev/null 2>&1 || true
  done

  echo "Disabling & unloading non-essential LaunchAgents in ${DOMAIN}..."
  for label in "${DISABLE_LABELS[@]}"; do
    launchctl disable "${DOMAIN}/${label}" >/dev/null 2>&1 || true
    launchctl bootout "${DOMAIN}/${label}" >/dev/null 2>&1 || true
  done

  # Also terminate already-spawned widget extensions & duplicate third-party helpers for TARGET_USER only.
  for proc_name in WeatherWidget StocksWidget WorldClockWidget CalendarWidgetExtension \
                   SafariBookmarksSyncAgent "Creative Cloud Content Manager.node" AdobeIPCBroker \
                   logioptionsplus_agent LogiRightSight UURemoteService; do
    pkill -u "$TARGET_UID" -f "$proc_name" >/dev/null 2>&1 || true
  done

  if [[ "$INSTALL_AUTOSTART" -eq 1 ]]; then
    echo "Installing login LaunchAgent for native Swift OKWWChildAgent..."
    mkdir -p "/Users/${TARGET_USER}/Library/LaunchAgents"
    cat > "$AUTOSTART_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${AUTOSTART_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${AGENT_BIN}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <false/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProcessType</key>
  <string>Interactive</string>
</dict>
</plist>
PLIST
    chown "${TARGET_USER}:staff" "/Users/${TARGET_USER}/Library/LaunchAgents" "$AUTOSTART_PLIST"
    chmod 644 "$AUTOSTART_PLIST"
    echo "Installed $AUTOSTART_PLIST (auto-starts 320 KB / 15 MB Swift agent on ${TARGET_USER} login)."
  fi

  sleep 2
  print_summary "AFTER"
  echo "Done. Everything can be undone at any time with: sudo bash $0 --restore --user ${TARGET_USER}"
fi

if [[ "$ACTION" == "restore" ]]; then
  echo "Re-enabling all LaunchAgents in ${DOMAIN}..."
  for label in "${DISABLE_LABELS[@]}"; do
    launchctl enable "${DOMAIN}/${label}" >/dev/null 2>&1 || true
  done
  if [[ "$REMOVE_AUTOSTART" -eq 1 && -f "$AUTOSTART_PLIST" ]]; then
    launchctl bootout "${DOMAIN}/${AUTOSTART_LABEL}" >/dev/null 2>&1 || true
    rm -f "$AUTOSTART_PLIST"
    echo "Removed autostart plist: $AUTOSTART_PLIST"
  fi
  echo "Restored LaunchAgent states for ${DOMAIN}. Re-login ${TARGET_USER} if you want services restarted immediately."
fi
