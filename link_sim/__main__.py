"""支持 ``python3 -m link_sim ...`` 调用。"""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
