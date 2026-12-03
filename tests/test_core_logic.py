from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

# 若当前测试环境未安装 requests，提供最小桩模块以便离线测试 notifier 逻辑
if "requests" not in sys.modules:
    try:
        import requests  # noqa: F401
    except ImportError:
        fake_requests = types.ModuleType("requests")

        class _FakeReqErr(Exception):
            pass

        fake_requests.RequestException = _FakeReqErr
        fake_requests.post = lambda *a, **kw: None
        sys.modules["requests"] = fake_requests

import config
import order_checker
from browser_automation import FetchResult, select_candidate_orders
from notifier import MAX_ORDERS_PER_MESSAGE, WeChatNotifier


def _make_row(order_no: str, send_time: str, amount: str = "100.00") -> dict:
    return {
        "order_no": order_no,
        "hospital": "测试医院",
        "amount": amount,
        "send_time": send_time,
        "send_dt": datetime.strptime(send_time, "%Y-%m-%d %H:%M:%S"),
    }


class OrderCheckerTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        base = Path(self.tmp_dir.name)
        self.patches = [
            mock.patch.object(config, "DATA_DIR", base / "data"),
            mock.patch.object(
                config, "LAST_CHECK_FILE", base / "data" / "last_check.json"
            ),
            mock.patch.object(
                config, "SEEN_ORDERS_FILE", base / "data" / "seen_orders.json"
            ),
            mock.patch.object(
                config, "ALERT_STATE_FILE", base / "data" / "alert_state.json"
            ),
            mock.patch.object(
                config, "LOCK_FILE", base / "data" / "order_checker.lock"
            ),
            mock.patch.object(config, "LOG_DIR", base / "logs"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp_dir.cleanup()

    def test_seen_orders_fifo_eviction_preserves_newest(self):
        """验证超过 MAX_SEEN_ORDERS 时按 FIFO 淘汰最早记录，绝不误删刚推送的新订单。"""
        checker = order_checker.OrderChecker()
        old_orders = [
            f"ORD-{i:04d}" for i in range(order_checker.MAX_SEEN_ORDERS)
        ]
        checker.add_seen_order_nos(old_orders)

        brand_new = ["NEW-ALPHA", "NEW-BETA"]
        checker.add_seen_order_nos(brand_new)

        seen_set = checker.get_seen_order_nos()
        self.assertEqual(len(seen_set), order_checker.MAX_SEEN_ORDERS)
        # 最新追加的两条必须 100% 保留，最早的两条被淘汰
        self.assertIn("NEW-ALPHA", seen_set)
        self.assertIn("NEW-BETA", seen_set)
        self.assertNotIn("ORD-0000", seen_set)
        self.assertNotIn("ORD-0001", seen_set)
        self.assertIn("ORD-0002", seen_set)

        # 验证落盘文件保持尾部最新顺序而非字典序
        saved = json.loads(config.SEEN_ORDERS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(saved["order_nos"][-2:], brand_new)

    def test_alert_cooldown_and_recovery(self):
        """验证异常告警冷却抑制及恢复后的状态清零。"""
        checker = order_checker.OrderChecker()
        with mock.patch.object(config, "ERROR_ALERT_COOLDOWN_MINUTES", 60):
            # 第 1 次失败：允许告警
            should_send, count = checker.prepare_error_alert("timeout 1")
            self.assertTrue(should_send)
            self.assertEqual(count, 1)
            checker.mark_error_alert_sent()

            # 冷却期内第 2 次失败：抑制重复告警，但累加计数
            should_send2, count2 = checker.prepare_error_alert("timeout 2")
            self.assertFalse(should_send2)
            self.assertEqual(count2, 2)

            # 模拟冷却期已过（61 分钟前发送过）
            expired = (datetime.now() - timedelta(minutes=61)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            state = json.loads(
                config.ALERT_STATE_FILE.read_text(encoding="utf-8")
            )
            state["last_alert_sent_at"] = expired
            config.ALERT_STATE_FILE.write_text(
                json.dumps(state), encoding="utf-8"
            )

            should_send3, count3 = checker.prepare_error_alert("timeout 3")
            self.assertTrue(should_send3)
            self.assertEqual(count3, 3)
            checker.mark_error_alert_sent()

            # 任务恢复正常后清零，再次故障立即告警且计数归 1
            checker.clear_error_state()
            should_send4, count4 = checker.prepare_error_alert("new failure")
            self.assertTrue(should_send4)
            self.assertEqual(count4, 1)


class CandidateSelectionTests(unittest.TestCase):
    def test_unordered_list_and_lookback_buffer_prevent_missed_orders(self):
        """验证非严格倒序列表与回溯缓冲窗口：旧订单在首行、延迟入库订单在缓冲期内均不漏单。"""
        rows = [
            _make_row("OLD-1", "2026-12-03 08:30:00"),  # 首行是旧单
            _make_row("SEEN-1", "2026-12-03 09:55:00"),  # 缓冲期内但已推送过
            _make_row("DELAY-1", "2026-12-03 09:58:30"),  # 缓冲期内延迟入库的新单（早于 since 但未推送）
            _make_row("FRESH-1", "2026-12-03 10:05:00"),  # 晚于 since 的新单
            _make_row("FRESH-1", "2026-12-03 10:05:00"),  # 模拟固定列重复行
        ]
        targets, baseline_nos, skipped_old, skipped_seen = (
            select_candidate_orders(
                parsed_rows=rows,
                since="2026-12-03 10:00:00",
                seen_order_nos={"SEEN-1"},
                lookback_minutes=15,
            )
        )
        self.assertEqual([t["order_no"] for t in targets], ["DELAY-1", "FRESH-1"])
        self.assertEqual(baseline_nos, [])
        self.assertEqual(skipped_old, 1)
        self.assertEqual(skipped_seen, 1)

    def test_first_run_picks_truly_newest_even_when_unordered(self):
        """验证首次运行无基线时，即使首行是旧订单，也能按时间选出真正最新的 1 条并将其余纳入去重。"""
        rows = [
            _make_row("YESTERDAY-1", "2026-12-02 16:00:00"),
            _make_row("TODAY-NEWEST", "2026-12-03 14:20:00"),
            _make_row("TODAY-MORNING", "2026-12-03 09:10:00"),
        ]
        targets, baseline_nos, _, _ = select_candidate_orders(
            parsed_rows=rows,
            since=None,
            seen_order_nos=set(),
            lookback_minutes=15,
        )
        self.assertEqual([t["order_no"] for t in targets], ["TODAY-NEWEST"])
        self.assertEqual(set(baseline_nos), {"YESTERDAY-1", "TODAY-MORNING"})


class NotifierAndMainFlowTests(unittest.TestCase):
    def test_html_escape_and_partial_batch_tracking(self):
        """验证 HTML 特殊字符转义、金额符号去重与多批次部分成功追踪。"""
        with mock.patch.object(config, "PUSHPLUS_TOKEN", "real_test_token"):
            notifier = WeChatNotifier()

            # 1. 错误消息含 DOM 标签必须被转义
            captured = {}

            def fake_send(title, content):
                captured["content"] = content
                return True

            with mock.patch.object(notifier, "_send", side_effect=fake_send):
                notifier.send_error(
                    'Timeout waiting for <input placeholder="请输入账号">'
                )
            self.assertIn("&lt;input", captured["content"])
            self.assertNotIn("<input", captured["content"])

            # 2. 12 条订单分 2 批，模拟第 1 批成功、第 2 批失败
            orders = [
                {
                    "order_no": f"NO-{i}",
                    "amount": "¥99.50",
                    "hospital": "A<B>医院",
                    "drugs": [],
                }
                for i in range(MAX_ORDERS_PER_MESSAGE + 2)
            ]
            call_results = [True, False]
            html_batches: list[str] = []

            def fake_batch_send(title, content):
                html_batches.append(content)
                return call_results.pop(0)

            with (
                mock.patch.object(
                    notifier, "_send", side_effect=fake_batch_send
                ),
                mock.patch("notifier.time.sleep"),
            ):
                all_ok, pushed_nos = notifier.send_orders_in_batches(orders)

            self.assertFalse(all_ok)
            self.assertEqual(len(pushed_nos), MAX_ORDERS_PER_MESSAGE)
            self.assertEqual(pushed_nos[0], "NO-0")
            self.assertNotIn("¥¥", html_batches[0])
            self.assertIn("A&lt;B&gt;医院", html_batches[0])

    def test_check_orders_partial_detail_failure_holds_baseline(self):
        """验证详情抓取部分失败时：已抓取成功的订单正常推送并记入 seen_orders，但不推进 last_check_time。"""
        import main

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with (
                mock.patch.object(config, "DATA_DIR", base / "data"),
                mock.patch.object(
                    config,
                    "LAST_CHECK_FILE",
                    base / "data" / "last_check.json",
                ),
                mock.patch.object(
                    config,
                    "SEEN_ORDERS_FILE",
                    base / "data" / "seen_orders.json",
                ),
                mock.patch.object(
                    config,
                    "ALERT_STATE_FILE",
                    base / "data" / "alert_state.json",
                ),
                mock.patch.object(
                    config, "LOCK_FILE", base / "data" / "order_checker.lock"
                ),
            ):
                checker = order_checker.OrderChecker()
                checker.update_last_check_time("2026-12-03 10:00:00")

                partial_result = FetchResult(
                    orders=[{"order_no": "OK-1", "amount": "50.00"}],
                    scan_time="2026-12-03 10:15:02",
                    has_partial_failure=True,
                )
                with (
                    mock.patch.object(
                        main.BrowserAutomation,
                        "fetch_orders_with_meta",
                        return_value=partial_result,
                    ),
                    mock.patch.object(
                        main.WeChatNotifier,
                        "send_orders_in_batches",
                        return_value=(True, ["OK-1"]),
                    ),
                ):
                    main.check_orders(force=True)

                # OK-1 已记入去重集合，但检查时间基线保持原值 10:00:00 以便下轮重试失败单
                self.assertIn("OK-1", checker.get_seen_order_nos())
                self.assertEqual(
                    checker.get_last_check_time(), "2026-12-03 10:00:00"
                )

                # 下一轮完全成功后，基线准确推进为 scan_time
                clean_result = FetchResult(
                    orders=[{"order_no": "OK-2", "amount": "80.00"}],
                    scan_time="2026-12-03 10:30:01",
                    has_partial_failure=False,
                )
                with (
                    mock.patch.object(
                        main.BrowserAutomation,
                        "fetch_orders_with_meta",
                        return_value=clean_result,
                    ),
                    mock.patch.object(
                        main.WeChatNotifier,
                        "send_orders_in_batches",
                        return_value=(True, ["OK-2"]),
                    ),
                ):
                    main.check_orders(force=True)

                self.assertEqual(
                    checker.get_last_check_time(), "2026-12-03 10:30:01"
                )
                self.assertEqual(
                    checker.get_seen_order_nos(), {"OK-1", "OK-2"}
                )

    def test_work_hours_boundary(self):
        import main

        with (
            mock.patch.object(config, "WORK_HOUR_START", 8),
            mock.patch.object(config, "WORK_HOUR_END", 18),
        ):
            self.assertFalse(
                main.is_within_work_hours(datetime(2026, 12, 3, 7, 59))
            )
            self.assertTrue(
                main.is_within_work_hours(datetime(2026, 12, 3, 8, 0))
            )
            self.assertTrue(
                main.is_within_work_hours(datetime(2026, 12, 3, 18, 0, 45))
            )
            self.assertFalse(
                main.is_within_work_hours(datetime(2026, 12, 3, 18, 1))
            )
            self.assertFalse(
                main.is_within_work_hours(datetime(2026, 12, 3, 18, 15))
            )


if __name__ == "__main__":
    unittest.main()
