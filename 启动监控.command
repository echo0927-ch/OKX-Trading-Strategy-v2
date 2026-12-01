#!/bin/zsh
# 双击本文件即可打开「OKX 监控助手」图形界面
# 若 macOS 提示无法打开，右键 → 打开 → 确认一次即可
cd "$(dirname "$0")"
exec .venv/bin/python -m src.gui
