from __future__ import annotations

import logging
import os
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    # 轻量兜底：若当前环境未安装 python-dotenv，仍可解析同目录 .env
    _env_path = Path(__file__).resolve().parent / ".env"
    if _env_path.exists():
        for _line in _env_path.read_text(encoding="utf-8").splitlines():
            _s = _line.strip()
            if not _s or _s.startswith("#") or "=" not in _s:
                continue
            _k, _v = _s.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))

_logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, min_val: int | None = None) -> int:
    """安全解析整型环境变量，空值或非法值自动回退默认值。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        if min_val is not None and val < min_val:
            _logger.warning(
                f"环境变量 {name}={val} 小于最小值 {min_val}，回退为默认值 {default}"
            )
            return default
        return val
    except ValueError:
        _logger.warning(f"环境变量 {name}={raw!r} 非有效整数，回退为默认值 {default}")
        return default


BASE_DIR = Path(__file__).resolve().parent

# 网站
LOGIN_URL = os.getenv("YBJ_LOGIN_URL", "https://ggfw.ybj.ln.gov.cn/tps-web/").strip()
USERNAME = (os.getenv("YBJ_USERNAME") or "").strip()
PASSWORD = (os.getenv("YBJ_PASSWORD") or "").strip()

# PushPlus
PUSHPLUS_TOKEN = (os.getenv("PUSHPLUS_TOKEN") or "").strip()
PUSHPLUS_TO = (os.getenv("PUSHPLUS_TO") or "").strip()
PUSHPLUS_URL = "https://www.pushplus.plus/send"

# 调度与防漏单缓冲
CHECK_INTERVAL = _env_int("CHECK_INTERVAL", 15, min_val=1)
WORK_HOUR_START = _env_int("WORK_HOUR_START", 8, min_val=0)
WORK_HOUR_END = _env_int("WORK_HOUR_END", 18, min_val=0)
CAPTCHA_MAX_RETRIES = _env_int("CAPTCHA_MAX_RETRIES", 5, min_val=1)
# 单次检查内整体登录+抓取的尝试次数（每次尝试会创建全新浏览器上下文）
FETCH_MAX_ATTEMPTS = _env_int("FETCH_MAX_ATTEMPTS", 3, min_val=1)
# 时间基线回溯缓冲（分钟）：配合 seen_orders.json 去重，消除时钟偏差与延迟入库漏单
LOOKBACK_BUFFER_MINUTES = _env_int("LOOKBACK_BUFFER_MINUTES", 15, min_val=0)
# 连续异常告警冷却时间（分钟）：防止平台维护期间高频重复轰炸耗尽推送额度
ERROR_ALERT_COOLDOWN_MINUTES = _env_int("ERROR_ALERT_COOLDOWN_MINUTES", 60, min_val=0)

# 浏览器
HEADLESS = os.getenv("HEADLESS", "true").strip().lower() in ("true", "1", "yes")

# 路径
DATA_DIR = BASE_DIR / "data"
LAST_CHECK_FILE = DATA_DIR / "last_check.json"
SEEN_ORDERS_FILE = DATA_DIR / "seen_orders.json"
ALERT_STATE_FILE = DATA_DIR / "alert_state.json"
LOCK_FILE = DATA_DIR / "order_checker.lock"
LOG_DIR = BASE_DIR / "logs"


def validate_credentials() -> list[str]:
    """校验必填登录凭据，返回缺失或未修改占位符的错误列表。"""
    errors: list[str] = []
    if not USERNAME or USERNAME == "your_username":
        errors.append("未正确配置 YBJ_USERNAME（请在 .env 中填写医保平台账号）")
    if not PASSWORD or PASSWORD == "your_password":
        errors.append("未正确配置 YBJ_PASSWORD（请在 .env 中填写医保平台密码）")
    return errors
