#!/usr/bin/env bash
set -euo pipefail

# 一键安装 Linux systemd --user 后台定时同步服务
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_PATH="$UNIT_DIR/tracetogether-collector.service"
CONFIG_PATH="$HOME/.tracetogether/config.json"

if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "请先创建配置文件: $CONFIG_PATH"
  echo "参考模板: $SCRIPT_DIR/config.example.json"
  exit 1
fi

PYTHON_BIN="$(command -v python3)"
mkdir -p "$UNIT_DIR" "$HOME/.tracetogether"

cat > "$UNIT_PATH" <<EOF
[Unit]
Description=TraceTogether CC Switch & Antigravity Usage Collector
After=network-online.target

[Service]
Type=simple
ExecStart=${PYTHON_BIN} ${SCRIPT_DIR}/agent.py --config ${CONFIG_PATH} --interval 60
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now tracetogether-collector.service
echo "已启动 systemd 用户服务，查看状态: systemctl --user status tracetogether-collector"
