#!/usr/bin/env python3
"""链路仿真器根入口：把 /workspace 加入 sys.path 后调用 link_sim.cli。

在 /workspace 目录下直接运行：
    python3 run_sim.py compare
    python3 run_sim.py verify
    python3 run_sim.py run -s quality_waves -t class --trace
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from link_sim.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
