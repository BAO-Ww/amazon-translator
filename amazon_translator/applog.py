"""
应用日志：统一写 config_dir()/app.log，替代散落各处的 except-pass 静默吞异常。

- 超过 2MB 自动轮转（app.log -> app.log.1，只留一代，个人工具够用）
- urllib3 / requests 调到 WARNING，别刷 CONNECT 日志
- setup_logger() 幂等：多次调用（测试 / 重复构建 App）不会叠加 handler
"""
from __future__ import annotations
import logging
import os

_MAX_BYTES = 2 * 1024 * 1024


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("amazon_translator")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)

    try:
        from .config import config_dir
        path = config_dir() / "app.log"
        # 简单轮转：超限先挪走旧档（只留一代）
        try:
            if os.path.exists(path) and os.path.getsize(path) > _MAX_BYTES:
                old = str(path) + ".1"
                if os.path.exists(old):
                    os.remove(old)
                os.replace(str(path), old)
        except Exception:
            pass
        fh = logging.FileHandler(str(path), encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(fh)
    except Exception:
        pass  # 日志目录都写不进去时（极罕见），别让应用起不来

    # 第三方库降级，防止刷屏
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    return logger
