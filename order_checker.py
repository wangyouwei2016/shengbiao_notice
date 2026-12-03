from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
import config

logger = logging.getLogger(__name__)

# 已推送订单号集合的最大保留数量，避免无限增长。
# 按 FIFO 插入顺序淘汰最旧单号，保留最近 500 条足以覆盖去重需求。
MAX_SEEN_ORDERS = 500


def _atomic_write_json(target_path: Path, payload: dict) -> None:
    """原子写入 JSON 文件，防止进程中断导致状态文件损坏。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = target_path.with_name(f"{target_path.name}.tmp.{os.getpid()}")
    try:
        tmp_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_file.replace(target_path)
    finally:
        if tmp_file.exists():
            try:
                tmp_file.unlink()
            except OSError:
                pass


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
                    # 校验格式合法性
                    cleaned = val.strip()
                    datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S")
                    return cleaned
        except Exception as e:
            logger.warning(f"读取 last_check 失败: {e}")
        return None

    def update_last_check_time(self, custom_time: str | None = None):
        """原子写入更新检查基线时间（优先使用列表扫描开始时间，避免漏掉抓取窗口期新单）"""
        now = custom_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write_json(config.LAST_CHECK_FILE, {"last_check_time": now})
        logger.info(f"✅ 检查时间已更新: {now}")

    # ──────────────────────────────────────────────
    #  已推送订单号集合（FIFO 有序去重，防止基线漂移或同秒订单漏判）
    # ──────────────────────────────────────────────

    @property
    def _seen_file(self) -> Path:
        return config.SEEN_ORDERS_FILE

    def _load_seen_order_list(self) -> list[str]:
        """按历史记录顺序读取已推送单号列表（保序去重）。"""
        try:
            if self._seen_file.exists():
                content = self._seen_file.read_text(encoding="utf-8").strip()
                if not content:
                    return []
                data = json.loads(content)
                orders = data.get("order_nos", [])
                if isinstance(orders, list):
                    cleaned = [
                        str(no).strip() for no in orders if str(no).strip()
                    ]
                    return list(dict.fromkeys(cleaned))
        except Exception as e:
            logger.warning(f"读取 seen_orders 失败: {e}")
        return []

    def get_seen_order_nos(self) -> set[str]:
        """读取已推送过的订单号集合（用于 O(1) 查重）。"""
        return set(self._load_seen_order_list())

    def add_seen_order_nos(self, order_nos: list[str]):
        """将新推送的订单号追加到已推送列表尾部，原子写入并按 FIFO 淘汰最旧数据。"""
        incoming = [str(no).strip() for no in order_nos if str(no).strip()]
        if not incoming:
            return

        existing = self._load_seen_order_list()
        incoming_set = set(incoming)
        # 若单号已存在，移动到队尾以刷新近期活跃顺序；新单号按顺序追加在队尾
        merged = [no for no in existing if no not in incoming_set]
        merged.extend(dict.fromkeys(incoming))

        if len(merged) > MAX_SEEN_ORDERS:
            dropped = len(merged) - MAX_SEEN_ORDERS
            logger.info(
                f"已推送订单号集合超过 {MAX_SEEN_ORDERS}，淘汰最早的 {dropped} 条历史记录"
            )
            merged = merged[-MAX_SEEN_ORDERS:]

        _atomic_write_json(self._seen_file, {"order_nos": merged})
        logger.info(
            f"✅ 已推送订单号集合已更新，当前共 {len(merged)} 条"
        )

    # ──────────────────────────────────────────────
    #  异常告警冷却状态（防止平台维护时每 15 分钟告警刷屏）
    # ──────────────────────────────────────────────

    @property
    def _alert_file(self) -> Path:
        return config.ALERT_STATE_FILE

    def _load_alert_state(self) -> dict:
        try:
            if self._alert_file.exists():
                content = self._alert_file.read_text(encoding="utf-8").strip()
                if content:
                    data = json.loads(content)
                    if isinstance(data, dict):
                        return data
        except Exception as e:
            logger.warning(f"读取 alert_state 失败: {e}")
        return {}

    def prepare_error_alert(self, error_msg: str) -> tuple[bool, int]:
        """
        记录连续失败次数并判断是否需要发送微信告警。
        Returns:
            (should_send, consecutive_failures)
        """
        state = self._load_alert_state()
        failures = int(state.get("consecutive_failures", 0)) + 1
        last_sent_str = state.get("last_alert_sent_at")
        now = datetime.now()
        cooldown = config.ERROR_ALERT_COOLDOWN_MINUTES

        should_send = True
        if cooldown > 0 and last_sent_str:
            try:
                last_sent = datetime.strptime(last_sent_str, "%Y-%m-%d %H:%M:%S")
                if now - last_sent < timedelta(minutes=cooldown):
                    should_send = False
            except ValueError:
                pass

        state["consecutive_failures"] = failures
        state["last_error"] = error_msg
        state["last_error_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write_json(self._alert_file, state)
        return should_send, failures

    def mark_error_alert_sent(self) -> None:
        """在告警实际推送成功后记录发送时间，避免推送失败却进入冷却期。"""
        state = self._load_alert_state()
        state["last_alert_sent_at"] = datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        _atomic_write_json(self._alert_file, state)

    def clear_error_state(self) -> None:
        """检查任务恢复正常后重置连续失败计数。"""
        if not self._alert_file.exists():
            return
        state = self._load_alert_state()
        if state.get("consecutive_failures", 0) > 0:
            logger.info(
                f"🟢 检查任务已从连续 {state.get('consecutive_failures')} 次异常中恢复，重置告警冷却状态"
            )
            _atomic_write_json(
                self._alert_file,
                {
                    "consecutive_failures": 0,
                    "recovered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            )
