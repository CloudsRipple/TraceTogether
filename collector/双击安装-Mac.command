#!/bin/bash
set -e
cd "$(dirname "$0")"

PY_BIN=""
for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >/dev/null 2>&1; then
      PY_BIN="$cand"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "=========================================================="
  echo "[TraceTogether] 未检测到可用的 Python 3.9+ 环境。"
  echo "请先在终端执行 xcode-select --install 或前往 https://www.python.org 下载安装 Python 3。"
  echo "=========================================================="
  read -r -p "按回车键退出..."
  exit 1
fi

exec "$PY_BIN" setup_gui.py
