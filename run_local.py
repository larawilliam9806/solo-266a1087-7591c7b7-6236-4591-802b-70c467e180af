"""本地测试入口（机器上没有 Flask 时使用）。

生产容器请直接用 docker compose，或在装好 requirements.txt 后运行:
    python -m waitress --host=0.0.0.0 --port=8000 app.main:app

本入口把 app/_flask_shim.py 伪装成 flask 模块后再启动 main.py，
业务代码 app/main.py 不感知垫片的存在。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app._flask_shim as shim  # noqa: E402

sys.modules["flask"] = shim

os.environ.setdefault("LOG_ROOT", str(ROOT / "samples"))
os.environ.setdefault("DATA_DIR", str(ROOT / "data"))

from app import main  # noqa: E402

if __name__ == "__main__":
    main.app.run(host="127.0.0.1",
                 port=int(os.environ.get("PORT", "8000")))
