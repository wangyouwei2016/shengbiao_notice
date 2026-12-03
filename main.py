from __future__ import annotations

import contextlib
import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 环境兼容兜底
    fcntl = None  # type: ignore[assignment]

from browser_automation import BrowserAutomation, FetchOrdersError
from notifier import WeChatNotifier
from order_checker import OrderChecker
import config

# ──── 日志配置 ────
# service.sh 的 nohup 模式会设置 NO_STDOUT_LOG=1 并将 stdout 重定向到 /dev/null，
# 从而既避免日志重复写入，又保护 RotatingFileHandler 的文件轮转不被外部 >> 破坏；
# 而在命令行交互 (--once / --test-notify) 或 systemd (journalctl) 下则保留控制台输出。
config.LOG_DIR.mkdir(parents=True, exist_ok=True)
_handlers: list[logging.Handler] = [
    RotatingFileHandler(
        config.LOG_DIR / "app.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
]
if os.getenv("NO_STDOUT_LOG") != "1":
    _handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=_handlers,
)
logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _single_instance_lock():
    """
    进程级排他锁：防止后台守护任务与手动 `--once` 并发运行，
    避免同一医保账号双会话互踢或重复推送同一笔订单。
    """
    if fcntl is None:
        yield True
        return

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_fd = open(config.LOCK_FILE, "a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
            lock_fd.seek(0)
            lock_fd.truncate()
            lock_fd.write(f"{os.getpid()}\n")
            lock_fd.flush()
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_fd.close()


def is_within_work_hours(dt: datetime) -> bool:
    """
    检查当前时间是否在工作时间窗口内（例如 8:00 至 18:00，含 18:00 整点）。
    """
    start_hour = config.WORK_HOUR_START
    end_hour = config.WORK_HOUR_END
    return (start_hour <= dt.hour < end_hour) or (
        dt.hour == end_hour and dt.minute == 0
    )


def build_schedule_trigger():
    """
    根据 config.CHECK_INTERVAL 与工作时段构建调度触发器：
    - 当 CHECK_INTERVAL 可整除 60（如 5/10/15/20/30 分钟）时，使用精准对齐刻度的 CronTrigger，
      且结束小时仅在 :00 整点执行收尾检查（不再于 18:15/18:30/18:45 空跑打日志）。
    - 其他间隔使用 IntervalTrigger，由 check_orders 内部校验工作时间窗口。
    """
    from apscheduler.triggers.combining import OrTrigger
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    interval = config.CHECK_INTERVAL
    start_h = max(0, min(23, config.WORK_HOUR_START))
    end_h = max(start_h, min(23, config.WORK_HOUR_END))

    if 0 < interval < 60 and 60 % interval == 0:
        if start_h < end_h:
            return OrTrigger(
                [
                    CronTrigger(
                        hour=f"{start_h}-{end_h - 1}",
                        minute=f"*/{interval}",
                    ),
                    CronTrigger(hour=str(end_h), minute="0"),
                ]
            )
        return CronTrigger(hour=str(start_h), minute="0")

    if interval == 60:
        return CronTrigger(hour=f"{start_h}-{end_h}", minute="0")

    return IntervalTrigger(minutes=interval)


def _handle_check_failure(
    checker: OrderChecker, notifier: WeChatNotifier, err_msg: str
) -> None:
    """统一处理抓取/运行异常：按冷却策略推送微信告警，防止平台维护期间告警刷屏。"""
    try:
        should_send, failures = checker.prepare_error_alert(err_msg)
        if not should_send:
            logger.warning(
                f"🔕 连续第 {failures} 次异常，处于 {config.ERROR_ALERT_COOLDOWN_MINUTES} 分钟告警冷却期内，跳过微信重复告警"
            )
            return
        if notifier.send_error(err_msg, consecutive_failures=failures):
            checker.mark_error_alert_sent()
    except Exception as notify_err:
        logger.warning(f"发送异常告警时出错: {notify_err}")


def check_orders(force: bool = False):
    """主任务：检查新订单并推送到微信"""
    now = datetime.now()

    if not force and not is_within_work_hours(now):
        logger.info(
            f"当前时间 {now.strftime('%H:%M')}，非工作时间（{config.WORK_HOUR_START}:00 - {config.WORK_HOUR_END}:00），跳过本次检查。"
        )
        return

    with _single_instance_lock() as acquired:
        if not acquired:
            logger.warning(
                "⏳ 检测到已有订单检查进程正在运行中，跳过本次并发执行以避免登录会话冲突。"
            )
            return

        logger.info("=" * 60)
        logger.info(
            f"🔍 开始执行订单检查任务 ({now.strftime('%Y-%m-%d %H:%M:%S')})..."
        )

        checker = OrderChecker()
        notifier = WeChatNotifier()
        automation = BrowserAutomation()

        try:
            # 1. 获取上次检查时间 & 已推送订单号集合（去重）
            last_check = checker.get_last_check_time()
            seen_order_nos = checker.get_seen_order_nos()
            logger.info(
                f"上次检查基线: {last_check or '无（首次运行）'} | "
                f"回溯缓冲: {config.LOOKBACK_BUFFER_MINUTES} 分钟 | "
                f"已推送去重集合: {len(seen_order_nos)} 条"
            )

            # 2. 登录并抓取新订单（带扫描起始时间与部分失败标记）
            result = automation.fetch_orders_with_meta(
                since=last_check, seen_order_nos=seen_order_nos
            )
            new_orders = result.orders
            logger.info(f"本次成功获取新订单详情数量: {len(new_orders)}")

            # 首次运行时，先把其余存量历史单号写入 seen_orders，防止乱序列表后续误推历史单
            if result.baseline_seen_nos:
                checker.add_seen_order_nos(result.baseline_seen_nos)

            # 3. 分批推送通知，并优先将已成功推送的单号落盘去重
            all_push_ok = True
            if new_orders:
                all_push_ok, pushed_nos = notifier.send_orders_in_batches(
                    new_orders
                )
                if pushed_nos:
                    checker.add_seen_order_nos(pushed_nos)

                if all_push_ok:
                    logger.info(f"📱 成功推送 {len(new_orders)} 条订单至微信")
                else:
                    logger.warning(
                        f"⚠️ 微信推送未全部成功（已推送 {len(pushed_nos)}/{len(new_orders)} 条），请检查 PushPlus 配置或网络"
                    )
            else:
                logger.info("暂无新增订单")

            # 4. 更新检查时间基线：
            #    - 仅当推送全部成功 且 详情抓取无部分失败时，将基线推进到本次【扫描起始时间】
            #    - 若存在详情部分抓取失败或批次推送失败，已成功的单号已在 seen_orders 去重，
            #      此时保留原时间基线等待下一轮自动补抓/重推失败条目
            if all_push_ok and not result.has_partial_failure:
                checker.update_last_check_time(custom_time=result.scan_time)
                checker.clear_error_state()
            elif result.has_partial_failure:
                warn_msg = "检测到新订单中有部分条目详情抓取失败，成功条目已推送，保留检查基线将在下一轮自动补抓"
                logger.warning(f"⚠️ {warn_msg}")
                _handle_check_failure(checker, notifier, warn_msg)
            else:
                logger.warning(
                    "⚠️ 微信推送未完全成功，已保留原时间基线等待下次重试"
                )

        except FetchOrdersError as e:
            logger.error(f"💥 本次抓取失败，保留原检查基线: {e}", exc_info=True)
            _handle_check_failure(checker, notifier, str(e))
        except Exception as e:
            logger.error(f"💥 检查任务未预期异常: {e}", exc_info=True)
            _handle_check_failure(checker, notifier, str(e))


def get_upcoming_fire_times(trigger, count: int = 3) -> list[str]:
    """安全计算接下来 count 个计划触发时间（传入带本地时区的 datetime）。"""
    upcoming: list[str] = []
    now_aware = datetime.now().astimezone()
    prev = None
    curr = now_aware
    for _ in range(count):
        nxt = trigger.get_next_fire_time(prev, curr)
        if nxt is None:
            break
        upcoming.append(nxt.strftime("%Y-%m-%d %H:%M:%S"))
        prev = nxt
        curr = nxt
    return upcoming


def main():
    if "--test-notify" in sys.argv:
        logger.info("📌 发送测试通知模式")
        notifier = WeChatNotifier()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title = "🚀 辽宁医保订单监控 - 服务测试通知"
        content = (
            f'<div style="font-family:sans-serif;padding:15px;border:1px solid #1a73e8;border-radius:8px;">'
            f'<h3 style="color:#1a73e8;margin-top:0;">🎉 监控服务测试通知</h3>'
            f"<p><b>发送时间：</b>{now_str}</p>"
            f"<p><b>系统状态：</b>后台监控服务及浏览器自动化已成功部署就绪</p>"
            f"<p><b>通知渠道：</b>PushPlus 微信推送通道正常</p>"
            f'<hr style="border:none;border-top:1px dashed #ccc;"/>'
            f'<p style="color:#666;font-size:12px;">系统工作时间：每日 {config.WORK_HOUR_START:02d}:00 - {config.WORK_HOUR_END:02d}:00（每 {config.CHECK_INTERVAL} 分钟检测新订单）。</p>'
            f"</div>"
        )
        ok = notifier._send(title, content)
        if ok:
            logger.info("✅ 测试通知发送成功！请查看微信推送。")
        else:
            logger.error("❌ 测试通知发送失败，请检查 PushPlus 配置。")
            sys.exit(1)
        return

    if "--test-order" in sys.argv:
        logger.info("📌 发送模拟订单测试卡片模式")
        notifier = WeChatNotifier()
        mock_orders = [
            {
                "order_no": f"TEST-{datetime.now().strftime('%Y%m%d%H%M')}",
                "amount": "1280.00",
                "hospital": "测试医疗机构（医保定点医院）",
                "send_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "delivery_address": "辽宁省沈阳市测试路100号药库",
                "contact": "李主任",
                "contact_phone": "13800138000",
                "delivery_company": "辽宁省医药配送物流中心",
                "drugs": [
                    {
                        "drug_name": "阿莫西林胶囊",
                        "spec": "0.25g*24粒/盒",
                        "package": "盒",
                        "manufacturer": "某某制药股份有限公司",
                        "price": "12.80",
                        "quantity": "50",
                    },
                    {
                        "drug_name": "布洛芬缓释胶囊",
                        "spec": "0.3g*20粒/盒",
                        "package": "盒",
                        "manufacturer": "某某药业有限公司",
                        "price": "16.00",
                        "quantity": "40",
                    },
                ],
            }
        ]
        ok = notifier.send_orders(mock_orders)
        if ok:
            logger.info("✅ 模拟订单测试卡片发送成功！请查看微信推送。")
        else:
            logger.error("❌ 模拟订单测试卡片发送失败，请检查 PushPlus 配置。")
            sys.exit(1)
        return

    if "--once" in sys.argv:
        logger.info("📌 单次运行测试模式（跳过工作时间限制）")
        check_orders(force=True)
        return

    from apscheduler.schedulers.blocking import BlockingScheduler

    logger.info("🚀 辽宁医保药品交易订单定时提醒服务启动")
    logger.info(
        f"   运行时间: 每日 {config.WORK_HOUR_START:02d}:00 - {config.WORK_HOUR_END:02d}:00"
    )
    logger.info(f"   检查间隔: 每 {config.CHECK_INTERVAL} 分钟")
    logger.info(f"   回溯缓冲: {config.LOOKBACK_BUFFER_MINUTES} 分钟")
    logger.info(f"   无头模式: {config.HEADLESS}")

    cred_errors = config.validate_credentials()
    if cred_errors:
        for err in cred_errors:
            logger.error(f"❌ 配置校验失败: {err}")
        sys.exit(1)

    trigger = build_schedule_trigger()

    # 1. 服务启动时立即执行一次检查（如果在工作时间内，且距离下一计划点超过 60s 避免紧邻连跑）
    now_aware = datetime.now().astimezone()
    next_fire = trigger.get_next_fire_time(None, now_aware)
    seconds_to_next = (
        (next_fire - now_aware).total_seconds() if next_fire else 9999
    )

    if is_within_work_hours(now_aware):
        if seconds_to_next < 60:
            logger.info(
                f"⚡ 距离下一个定时节点仅剩 {int(seconds_to_next)}s，直接等待定时触发以避免重复登录..."
            )
        else:
            logger.info("⚡ 服务启动，立即执行首次检查...")
            check_orders()
    else:
        logger.info(
            f"⚡ 当前非工作时间（{now_aware.strftime('%H:%M')}），将在下一个工作节点开始执行。"
        )

    # 2. 启动定时调度器
    scheduler = BlockingScheduler()
    scheduler.add_job(
        check_orders,
        trigger=trigger,
        id="order_check",
        max_instances=1,        # 防止前次未结束导致重叠运行
        coalesce=True,          # 多次延迟积压合并为一次执行
        misfire_grace_time=300,  # 允许 5 分钟内的延迟补偿
    )

    next_runs = get_upcoming_fire_times(trigger, count=3)
    logger.info(f"📅 接下来计划触发的时间节点: {next_runs}")

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("👋 定时提醒服务已停止")


if __name__ == "__main__":
    main()
