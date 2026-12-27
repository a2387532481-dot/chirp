"""PyInstaller 独立可执行文件入口（使用绝对导入，兼容冻结运行态）。"""

from __future__ import annotations

from chirp.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
