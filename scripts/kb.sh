#!/usr/bin/env sh
# dify-kb-service 运维脚本的 POSIX 入口（Linux / macOS / WSL / Git Bash）。
#
# 真正的实现全在 scripts/kb.py（纯标准库，跨平台），这里只负责"找到能用的 Python 3"
# 并把参数原样转发，从而保证三个操作系统共享同一份逻辑。
#
#   ./scripts/kb.sh check
#   ./scripts/kb.sh deploy
#
# 若已在虚拟环境里，优先使用当前解释器。

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

find_python() {
    if [ -n "${KB_PYTHON:-}" ] && command -v "$KB_PYTHON" >/dev/null 2>&1; then
        echo "$KB_PYTHON"
        return 0
    fi
    # 已激活的虚拟环境 / conda 环境
    if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
        echo "$VIRTUAL_ENV/bin/python"
        return 0
    fi
    if [ -n "${CONDA_PREFIX:-}" ] && [ -x "$CONDA_PREFIX/bin/python" ]; then
        echo "$CONDA_PREFIX/bin/python"
        return 0
    fi
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1; then
            # 需要 3.9+；低版本直接跳过，避免 `from __future__ import annotations` 之类报错
            if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
                echo "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

PY=$(find_python) || {
    echo "[FAIL] 未找到 Python 3.9+ 解释器。" >&2
    echo "       Linux:   sudo apt-get install -y python3   (或 yum install python3)" >&2
    echo "       macOS:   brew install python@3.12" >&2
    echo "       Windows: winget install Python.Python.3.12，或改用 scripts\\kb.ps1" >&2
    exit 127
}

export PYTHONUTF8=1
exec "$PY" "$SCRIPT_DIR/kb.py" "$@"
