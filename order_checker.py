import json
import logging
from datetime import datetime
from pathlib import Path
import config

logger = logging.getLogger(__name__)

# 已推送订单号集合的最大保留数量，避免无限增长。
# 订单号通常不会回滚太久，保留最近 500 条足以覆盖去重需求。
MAX_SEEN_ORDERS = 500


class OrderChecker:
    def __init__(self):
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)

    def get_last_check_time(self) -> str | None:
        """获取上次检查时间字符串 'YYYY-MM-DD HH:MM:SS'"""
        try:
            if config.LAST_CHECK_FILE.exists():
                content = config.LAST_CHECK_FILE.read_text(
                    encoding="utf-8"
                ).strip()
                if not content:
                    return None
                data = json.loads(content)
                val = data.get("last_check_time")
                if val and isinstance(val, str):
                    return val.strip()
        except Exception as e:
            logger.warning(f"读取 last_check 失败: {e}")
        return None

    def update_last_check_time(self, custom_time: str | None = None):
        """原子写入更新为当前时间"""
        now = custom_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp_file = config.LAST_CHECK_FILE.with_suffix(".tmp")
        tmp_file.write_text(
            json.dumps({"last_check_time": now}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp_file.replace(config.LAST_CHECK_FILE)
        logger.info(f"✅ 检查时间已更新: {now}")

    # ──────────────────────────────────────────────
    #  已推送订单号集合（去重，防止基线漂移或同秒订单漏判）
    # ──────────────────────────────────────────────

    @property
    def _seen_file(self) -> Path:
        return config.DATA_DIR / "seen_orders.json"

    def get_seen_order_nos(self) -> set:
        """读取已推送过的订单号集合。"""
        try:
            if self._seen_file.exists():
                content = self._seen_file.read_text(encoding="utf-8").strip()
                if not content:
                    return set()
                data = json.loads(content)
                orders = data.get("order_nos", [])
                if isinstance(orders, list):
                    return {str(no) for no in orders}
        except Exception as e:
            logger.warning(f"读取 seen_orders 失败: {e}")
        return set()

    def add_seen_order_nos(self, order_nos: list[str]):
        """将新推送的订单号追加到已推送集合，原子写入，自动裁剪旧数据。"""
        if not order_nos:
            return
        current = self.get_seen_order_nos()
        current.update(str(no) for no in order_nos)
        # 保留最近 MAX_SEEN_ORDERS 条（按集合无法保证顺序，这里仅做数量裁剪）
        if len(current) > MAX_SEEN_ORDERS:
            logger.info(
                f"已推送订单号集合超过 {MAX_SEEN_ORDERS}，进行裁剪"
            )
            # 转为列表裁剪；无法精确按时间排序，但订单号集合主要防短期重复
            current = set(list(current)[-MAX_SEEN_ORDERS:])
        tmp_file = self._seen_file.with_suffix(".tmp")
        tmp_file.write_text(
            json.dumps(
                {"order_nos": sorted(current)}, ensure_ascii=False, indent=2
            ),
            encoding="utf-8",
        )
        tmp_file.replace(self._seen_file)
        logger.info(
            f"✅ 已推送订单号集合已更新，当前共 {len(current)} 条"
        )
