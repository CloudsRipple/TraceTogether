#!/usr/bin/env bash
set -euo pipefail

# 一键安装 macOS launchd 后台定时同步任务（每 60 秒自动上报一次）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST_PATH="$HOME/Library/LaunchAgents/com.tracetogether.collector.plist"
CONFIG_PATH="$HOME/.tracetogether/config.json"

if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "请先创建配置文件: $CONFIG_PATH"
  echo "参考模板: $SCRIPT_DIR/config.example.json"
  exit 1
fi

PYTHON_BIN="$(command -v python3)"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.tracetogether"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.tracetogether.collector</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>${SCRIPT_DIR}/agent.py</string>
    <string>--config</string>
    <string>${CONFIG_PATH}</string>
    <string>--interval</string>
    <string>60</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${HOME}/.tracetogether/collector.log</string>
  <key>StandardErrorPath</key>
  <string>${HOME}/.tracetogether/collector.err.log</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load "$PLIST_PATH"
echo "已启动后台同步服务: $PLIST_PATH"
echo "日志查看: tail -f ~/.tracetogether/collector.log"
