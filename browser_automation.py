from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

logger = logging.getLogger(__name__)


class FetchOrdersError(Exception):
    """抓取订单失败（配置/登录/导航/自动化异常），调用方不应推进检查基线。"""


@dataclass
class FetchResult:
    """单次抓取结果及基线推进元数据。"""

    orders: list[dict] = field(default_factory=list)
    scan_time: str = ""
    has_partial_failure: bool = False
    baseline_seen_nos: list[str] = field(default_factory=list)


def select_candidate_orders(
    parsed_rows: list[dict],
    since: str | None,
    seen_order_nos: set[str] | None = None,
    lookback_minutes: int = 15,
) -> tuple[list[dict], list[str], int, int]:
    """
    从已提取的列表行数据中筛选待抓取详情的新订单（纯函数，便于测试与验证）。

    Args:
        parsed_rows: 列表行字典列表，每项含 order_no, hospital, amount, send_time, send_dt
        since: 上次检查时间 "YYYY-MM-DD HH:MM:SS"，首次运行为 None
        seen_order_nos: 已推送过的订单号集合
        lookback_minutes: 时间基线回溯缓冲分钟数（防时钟偏差与平台入库延迟漏单）

    Returns:
        (target_items, baseline_seen_nos, skipped_old_count, skipped_seen_count)
    """
    seen = seen_order_nos or set()
    since_dt: datetime | None = None
    cutoff_dt: datetime | None = None

    if since:
        try:
            since_dt = datetime.strptime(since, "%Y-%m-%d %H:%M:%S")
            cutoff_dt = since_dt - timedelta(minutes=max(0, lookback_minutes))
        except Exception as e:
            logger.warning(f"解析 since 时间失败({since!r})，回退为首次运行模式: {e}")

    # 1. 同批次订单号去重（兼顾防止 Element UI 固定列克隆表产生重复行）
    unique_rows: list[dict] = []
    batch_seen: set[str] = set()
    for item in parsed_rows:
        order_no = item["order_no"]
        if order_no in batch_seen:
            continue
        batch_seen.add(order_no)
        unique_rows.append(item)

    # 2. 首次运行（无历史基线）：按发送时间倒序取真正最新的 1 条推送，其余记入基线去重集合
    if since_dt is None:
        if not unique_rows:
            return [], [], 0, 0
        sorted_rows = sorted(
            unique_rows, key=lambda r: r["send_dt"], reverse=True
        )
        newest = sorted_rows[0]
        rest_nos = [
            r["order_no"] for r in sorted_rows[1:] if r["order_no"] not in seen
        ]
        if newest["order_no"] in seen:
            return [], rest_nos, 0, 1
        logger.info(
            f"首次运行无历史检查记录，按发送时间选定最新 1 条订单 [{newest['order_no']}] "
            f"({newest['send_time']})，其余 {len(rest_nos)} 条存量订单直接纳入去重基线"
        )
        return [newest], rest_nos, 0, 0

    # 3. 常规增量运行：结合 seen_order_nos 与回溯缓冲窗口全量扫描（不因旧订单提前 break）
    targets: list[dict] = []
    skipped_old = 0
    skipped_seen = 0

    for item in unique_rows:
        order_no = item["order_no"]
        send_dt: datetime = item["send_dt"]
        send_time_str = item["send_time"]

        if order_no in seen:
            logger.debug(f"条目 [{order_no}] 已推送过，跳过")
            skipped_seen += 1
            continue

        if cutoff_dt and send_dt < cutoff_dt:
            logger.debug(
                f"条目 [{order_no}] 时间 {send_time_str} 早于缓冲基线 {cutoff_dt}，跳过"
            )
            skipped_old += 1
            continue

        if send_dt < since_dt:
            logger.info(
                f"🛡️ 缓冲窗口捕获延迟/时钟偏差订单: [{order_no}] "
                f"(发送时间: {send_time_str}, 上次基线: {since})"
            )
        else:
            logger.info(
                f"🆕 发现新订单: {order_no} | {item['hospital']} | "
                f"金额: ¥{item['amount']} | 发送时间: {send_time_str}"
            )
        targets.append(item)

    # 按发送时间升序排列，使推送卡片顺序符合业务先后顺序
    targets.sort(key=lambda r: r["send_dt"])
    return targets, [], skipped_old, skipped_seen


class BrowserAutomation:
    def __init__(self):
        self._solver = None

    @property
    def solver(self):
        """延迟加载验证码识别模型，避免未触发登录时占用额外内存。"""
        if self._solver is None:
            from captcha_solver import CaptchaSolver

            self._solver = CaptchaSolver()
        return self._solver

    def login_and_fetch_orders(
        self, since: str | None = None, seen_order_nos: set[str] | None = None
    ) -> list[dict]:
        """向后兼容入口：仅返回新订单列表。"""
        return self.fetch_orders_with_meta(
            since=since, seen_order_nos=seen_order_nos
        ).orders

    def fetch_orders_with_meta(
        self, since: str | None = None, seen_order_nos: set[str] | None = None
    ) -> FetchResult:
        """
        登录并获取新订单及扫描基线元数据。

        Args:
            since: 上次检查时间 "YYYY-MM-DD HH:MM:SS"。
                   如果为 None，则按发送时间选取最新的 1 条订单推送，其余存量单号记入去重基线。
            seen_order_nos: 已推送过的订单号集合，用于精确去重。
        Returns:
            FetchResult 对象（含订单列表、扫描时间、是否存在部分详情失败、首次基线单号）。
        """
        cred_errors = config.validate_credentials()
        if cred_errors:
            raise FetchOrdersError("；".join(cred_errors))

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=config.HEADLESS,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )

            try:
                last_err = "未知错误"
                for attempt in range(1, config.FETCH_MAX_ATTEMPTS + 1):
                    logger.info(
                        f"🔁 开始抓取尝试 {attempt}/{config.FETCH_MAX_ATTEMPTS}"
                    )
                    # 每次重试使用全新隔离的 BrowserContext，避免残留异常 Cookie/弹窗污染下次尝试
                    context = browser.new_context(
                        viewport={"width": 1440, "height": 900},
                        ignore_https_errors=True,
                        user_agent=(
                            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                    )
                    page = context.new_page()

                    try:
                        # Step 1: 登录
                        if not self._login(page):
                            last_err = "登录失败"
                            raise FetchOrdersError(last_err)

                        # Step 2: 关闭首页弹窗并导航到「发货退货管理 -> 按订单发货」
                        if not self._navigate_to_order_list(page):
                            last_err = "导航到订单列表失败"
                            raise FetchOrdersError(last_err)

                        # Step 3: 扫描新订单并抓取详情
                        return self._fetch_new_orders(page, since, seen_order_nos)

                    except FetchOrdersError as e:
                        last_err = str(e)
                        logger.warning(
                            f"⚠️ 第 {attempt}/{config.FETCH_MAX_ATTEMPTS} 次抓取失败: {e}"
                        )
                        if attempt < config.FETCH_MAX_ATTEMPTS:
                            backoff = 10 * attempt
                            logger.info(
                                f"⏳ 等待 {backoff}s 后重试，避免触发服务端限流..."
                            )
                            time.sleep(backoff)
                    except Exception as e:
                        last_err = f"自动化异常: {e}"
                        logger.error(last_err, exc_info=True)
                        self._safe_screenshot(page, "error_screenshot.png")
                        if attempt < config.FETCH_MAX_ATTEMPTS:
                            backoff = 10 * attempt
                            logger.info(f"⏳ 等待 {backoff}s 后重试...")
                            time.sleep(backoff)
                    finally:
                        try:
                            context.close()
                        except Exception:
                            pass

                logger.error("❌ 多次抓取尝试均失败，放弃本次检查")
                raise FetchOrdersError(last_err)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

    @staticmethod
    def _safe_screenshot(page: Page, filename: str) -> None:
        """安全保存调试截图，忽略截图自身异常。"""
        try:
            config.LOG_DIR.mkdir(parents=True, exist_ok=True)
            path = config.LOG_DIR / filename
            page.screenshot(path=str(path))
            logger.info(f"已保存排查截图到 logs/{filename}")
        except Exception:
            pass

    # ──────────────────────────────────────────────
    #  登录
    # ──────────────────────────────────────────────

    def _open_login_page(self, page: Page) -> bool:
        """打开登录页并等待账号输入框出现。失败返回 False，供上层重试。"""
        logger.info(f"正在访问登录页面: {config.LOGIN_URL}")
        goto_err = None
        for goto_attempt in range(3):
            try:
                page.goto(
                    config.LOGIN_URL,
                    timeout=60000,
                    wait_until="networkidle",
                )
                break
            except Exception as e:
                goto_err = e
                wait = 5 * (goto_attempt + 1)
                logger.warning(
                    f"登录页 goto 失败({goto_attempt+1}/3): {e}，{wait}s 后重试"
                )
                time.sleep(wait)
        else:
            logger.warning(f"登录页 goto 多次失败: {goto_err}")
            return False

        try:
            page.locator('input[placeholder="请输入账号"]').wait_for(
                state="visible", timeout=30000
            )
            return True
        except Exception as e:
            logger.warning(f"登录页账号输入框未出现: {e}")
            self._safe_screenshot(page, "login_page_load_fail.png")
            return False

    def _read_captcha(self, page: Page) -> tuple[object, str]:
        """定位并识别验证码图片，返回 (验证码元素, 识别文本)。"""
        captcha_img = page.locator("img.img-box").first
        if not captcha_img.is_visible():
            captcha_img = page.locator('img[src*="data:image"]').first
        if not captcha_img.is_visible():
            return None, ""
        captcha_bytes = captcha_img.screenshot()
        return captcha_img, self.solver.solve(captcha_bytes)

    def _is_logged_in(self, page: Page) -> bool:
        for selector in ["text=退出", "text=药品交易结算", "text=提醒列表"]:
            try:
                if page.locator(selector).first.is_visible():
                    return True
            except Exception:
                pass
        return False

    def _login(self, page: Page) -> bool:
        """登录流程：账号密码 + OCR 验证码，失败自动重试。"""
        max_retries = config.CAPTCHA_MAX_RETRIES

        for attempt in range(max_retries):
            logger.info(f"🔑 正在尝试登录 (第 {attempt + 1}/{max_retries} 次)...")

            if not self._open_login_page(page):
                backoff = 5 * (attempt + 1)
                logger.info(f"⏳ 等待 {backoff}s 后重试...")
                time.sleep(backoff)
                continue

            user_input = page.locator('input[placeholder="请输入账号"]')
            pwd_input = page.locator('input[placeholder="请输入密码"]')
            code_input = page.locator('input[placeholder="请输入验证码"]')
            user_input.fill("")
            user_input.fill(config.USERNAME)
            pwd_input.fill("")
            pwd_input.fill(config.PASSWORD)

            captcha_img, captcha_text = self._read_captcha(page)
            if captcha_img is None:
                logger.warning("无法找到验证码图片元素，重试...")
                time.sleep(3)
                continue

            logger.info(f"验证码 OCR 结果: {captcha_text}")
            if len(captcha_text) != 4:
                logger.warning(
                    f"验证码识别结果长度异常({len(captcha_text)})，刷新重试"
                )
                try:
                    captcha_img.click()
                except Exception:
                    pass
                time.sleep(3)
                continue

            code_input.fill("")
            code_input.fill(captcha_text)

            login_btn = page.locator(
                'button.el-button--primary:has-text("登录")'
            ).first
            login_btn.click()

            for _ in range(20):
                time.sleep(0.5)
                if self._is_logged_in(page):
                    logger.info("✅ 登录成功！")
                    return True

            msg_el = page.locator(".el-message__content").first
            if msg_el.is_visible():
                try:
                    logger.warning(f"系统提示: {msg_el.inner_text()}")
                except Exception:
                    pass

            logger.warning("登录未成功，准备重新加载页面重试...")
            backoff = 3 * (attempt + 1)
            time.sleep(backoff)

        logger.error("❌ 登录多次失败，达到最大重试次数")
        self._safe_screenshot(page, "login_failed.png")
        return False

    # ──────────────────────────────────────────────
    #  导航与表格状态等待
    # ──────────────────────────────────────────────

    def _close_popups(self, page: Page) -> None:
        """关闭可见弹窗（限定在弹窗容器内点击，避免误触页面业务区域的确定/取消按钮）。"""
        for _ in range(3):
            closed_any = False
            dialogs = page.locator(
                ".el-dialog__wrapper:visible, .el-message-box__wrapper:visible, [role='dialog']:visible"
            )
            try:
                count = dialogs.count()
            except Exception:
                count = 0

            if count > 0:
                dialog = dialogs.first
                for selector in [
                    'button:has-text("关闭")',
                    'button:has-text("取 消")',
                    'button:has-text("确 定")',
                    ".el-dialog__headerbtn",
                    ".el-message-box__headerbtn",
                ]:
                    btn = dialog.locator(selector).first
                    try:
                        if btn.is_visible():
                            btn.click()
                            time.sleep(0.8)
                            closed_any = True
                            break
                    except Exception:
                        pass
            else:
                # 兜底非标准弹窗上的独立「关闭」按钮（不全局匹配「确 定」以防误点）
                fallback_close = page.locator('button:has-text("关闭"):visible').first
                try:
                    if fallback_close.is_visible():
                        fallback_close.click()
                        time.sleep(0.8)
                        closed_any = True
                except Exception:
                    pass

            if not closed_any:
                break

    def _wait_for_loading_mask(self, page: Page, timeout: int = 10000) -> None:
        """等待 Element UI 加载遮罩消失（若存在）。"""
        try:
            mask = page.locator(".el-loading-mask:visible").first
            if mask.is_visible():
                mask.wait_for(state="hidden", timeout=timeout)
        except Exception:
            pass

    def _wait_for_order_table(self, page: Page, timeout: int = 15000) -> None:
        """
        等待订单列表加载完毕：兼容「有数据行」与「暂无数据（0 条记录）」两种合法状态。
        修复原代码直接 wait_for('tbody tr') 导致真 0 条记录时必超时误告警的隐藏 Bug。
        """
        self._wait_for_loading_mask(page, timeout=10000)
        page.locator(
            ".el-table:visible .el-table__body tbody tr, "
            ".el-table:visible .el-table__empty-block, "
            ".el-table__body tbody tr:visible, "
            ".el-table__empty-block:visible"
        ).first.wait_for(state="visible", timeout=timeout)
        self._wait_for_loading_mask(page, timeout=5000)

    def _get_table_rows(self, page: Page) -> list[Locator]:
        """获取当前可见订单列表表格中的所有数据行。"""
        visible_table = page.locator(".el-table:visible").first
        try:
            if visible_table.is_visible():
                # 优先取主表格 body-wrapper，避免把 Element UI fixed 固定列克隆行重复读入
                main_rows = visible_table.locator(
                    ".el-table__body-wrapper .el-table__body tbody tr"
                ).all()
                if main_rows:
                    return main_rows
                return visible_table.locator(".el-table__body tbody tr").all()
        except Exception:
            pass
        return page.locator(".el-table__body tbody tr").all()

    def _navigate_to_order_list(self, page: Page) -> bool:
        """导航: 关闭弹窗 -> 药品交易结算 -> 发货退货管理 -> 按订单发货"""
        logger.info("正在导航到订单发货页面...")

        def _click_menu(text: str, wait_after: float = 1.5) -> bool:
            for attempt in range(2):
                try:
                    menu = page.locator(f"text={text}").first
                    menu.wait_for(state="visible", timeout=10000)
                    menu.click()
                    if wait_after > 0:
                        time.sleep(wait_after)
                    return True
                except Exception as e:
                    logger.warning(
                        f"点击菜单[{text}]失败(尝试 {attempt+1}/2): {e}"
                    )
                    if attempt == 0:
                        self._close_popups(page)
                        time.sleep(1)
            logger.error(f"点击菜单[{text}]两次均失败")
            return False

        self._close_popups(page)

        if not _click_menu("药品交易结算"):
            return False

        if not _click_menu("发货退货管理", wait_after=1):
            return False

        if not _click_menu("按订单发货", wait_after=0.5):
            return False

        # 等待表格组件挂载（兼容 0 条记录时 .el-table__body 高度可能为 0 的情况，同时检查表头或空块）
        try:
            page.locator(
                ".el-table__header-wrapper:visible, .el-table__body:visible, .el-table__empty-block:visible"
            ).first.wait_for(state="visible", timeout=20000)
            self._wait_for_loading_mask(page, timeout=10000)
            logger.info("✅ 已到达发货管理（按订单发货）列表页面")
            return True
        except Exception:
            logger.error("未能加载订单列表表格组件")
            self._safe_screenshot(page, "order_list_nav_fail.png")
            return False

    # ──────────────────────────────────────────────
    #  订单抓取
    # ──────────────────────────────────────────────

    def _find_row_by_order_no(self, page: Page, order_no: str) -> Locator | None:
        """按订单编号精确查找列表行，免疫列表刷新或新单插队导致的行索引错位。"""
        for row in self._get_table_rows(page):
            try:
                tds = row.locator("td").all()
                if len(tds) >= 2 and tds[1].inner_text().strip() == order_no:
                    return row
            except Exception:
                continue
        return None

    def _return_to_order_list(self, page: Page) -> bool:
        """从详情页返回列表页并确认列表重新加载完成。"""
        back_btn = page.locator('button:has-text("返回")').first
        try:
            if back_btn.is_visible():
                back_btn.click()
                self._wait_for_order_table(page, timeout=15000)
                return True
        except Exception as e:
            logger.warning(f"点击返回按钮后等待列表超时: {e}")

        logger.warning("尝试重新通过菜单进入订单列表页...")
        if self._navigate_to_order_list(page):
            try:
                self._wait_for_order_table(page, timeout=15000)
                return True
            except Exception:
                pass
        return False

    def _fetch_new_orders(
        self, page: Page, since: str | None, seen_order_nos: set[str] | None = None
    ) -> FetchResult:
        """
        扫描列表并逐单进入详情页抓取完整信息。
        """
        # 在读取列表前记录扫描起始时间作为下次基线，防止详情抓取耗时窗口内的新单被跳过
        scan_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        try:
            self._wait_for_order_table(page, timeout=15000)
        except Exception:
            logger.error("订单列表表格未加载出来（15s 超时），视为抓取失败")
            self._safe_screenshot(page, "order_list_load_fail.png")
            raise FetchOrdersError("订单列表表格未加载出来")

        rows = self._get_table_rows(page)
        total_rows = len(rows)

        # 排除平台偶发的渲染延迟空列表：首次为 0 条时等待 2.5s 后二次确认
        if total_rows == 0:
            logger.info("首次读取到 0 条记录，等待 2.5s 后复核以排除渲染延迟...")
            time.sleep(2.5)
            self._wait_for_loading_mask(page, timeout=5000)
            rows = self._get_table_rows(page)
            total_rows = len(rows)
            if total_rows == 0:
                logger.info("复核确认当前列表为 0 条记录（无待发货订单）")
                return FetchResult(orders=[], scan_time=scan_time)
            logger.info(f"复核成功，列表共有 {total_rows} 条记录")
        else:
            logger.info(f"当前列表页共有 {total_rows} 条记录")

        parsed_rows: list[dict] = []
        malformed_rows = 0

        for idx, row in enumerate(rows):
            tds = row.locator("td").all()
            if len(tds) < 7:
                malformed_rows += 1
                continue

            order_no = tds[1].inner_text().strip()
            hospital = tds[2].inner_text().strip()
            amount = tds[3].inner_text().strip()
            send_time_str = tds[5].inner_text().strip()

            if not order_no or not send_time_str:
                malformed_rows += 1
                logger.error(
                    f"行 {idx} 字段为空: order_no={order_no!r} send_time={send_time_str!r} "
                    f"td数={len(tds)}，疑似表结构变化或行未渲染完整"
                )
                continue

            try:
                send_dt = datetime.strptime(send_time_str, "%Y-%m-%d %H:%M:%S")
            except Exception:
                malformed_rows += 1
                logger.warning(
                    f"行 {idx} 订单 [{order_no}] 无法解析时间: {send_time_str!r}"
                )
                continue

            parsed_rows.append(
                {
                    "order_no": order_no,
                    "hospital": hospital,
                    "amount": amount,
                    "send_time": send_time_str,
                    "send_dt": send_dt,
                }
            )

        # 若列表明明有数据行，但全部解析失败，说明表结构变更或渲染异常，抛错告警且不推进基线
        if total_rows > 0 and not parsed_rows:
            self._safe_screenshot(page, "order_list_parse_fail.png")
            raise FetchOrdersError(
                f"列表共 {total_rows} 行但均无法解析出有效订单号与发送时间，请检查页面表结构是否变更"
            )

        targets, baseline_seen_nos, skipped_old, skipped_seen = (
            select_candidate_orders(
                parsed_rows=parsed_rows,
                since=since,
                seen_order_nos=seen_order_nos,
                lookback_minutes=config.LOOKBACK_BUFFER_MINUTES,
            )
        )

        logger.info(
            f"扫描完成: 共 {total_rows} 行（有效 {len(parsed_rows)} 行），"
            f"待抓取新订单 {len(targets)} 条，已推送跳过 {skipped_seen} 条，"
            f"早于缓冲基线跳过 {skipped_old} 条"
        )

        if not targets:
            return FetchResult(
                orders=[],
                scan_time=scan_time,
                has_partial_failure=False,
                baseline_seen_nos=baseline_seen_nos,
            )

        orders: list[dict] = []
        failed_order_nos: list[str] = []

        # 按订单编号逐个点击进入详情页抓取完整信息
        for item in targets:
            target_no = item["order_no"]
            try:
                target_row = self._find_row_by_order_no(page, target_no)
                if target_row is None:
                    # 等待一次列表稳定后再查
                    time.sleep(1.5)
                    target_row = self._find_row_by_order_no(page, target_no)
                if target_row is None:
                    raise RuntimeError(
                        f"在当前列表中未定位到订单 [{target_no}] 所在行"
                    )

                cell = target_row.locator("td").nth(1)
                btn = cell.locator("button").first
                if btn.count() > 0:
                    btn.click()
                else:
                    cell.click()

                # 显式等待详情视图核心标签挂载，替代原先盲目的 sleep(2.5)
                page.locator('label:has-text("订单编号：")').first.wait_for(
                    state="visible", timeout=12000
                )
                self._wait_for_loading_mask(page, timeout=8000)
                # 等待药品明细子表行加载（最多 4s，容忍极少数无明细情况）
                try:
                    page.locator("table").nth(1).locator("tr td").first.wait_for(
                        state="visible", timeout=4000
                    )
                except Exception:
                    time.sleep(0.8)

                order_data = self._parse_order_detail(page, fallback=item)
                if not order_data:
                    raise RuntimeError(f"订单 [{target_no}] 详情视图数据解析为空")

                orders.append(order_data)

                if not self._return_to_order_list(page):
                    logger.warning(
                        f"处理完订单 [{target_no}] 后返回列表异常，可能影响后续订单抓取"
                    )
            except Exception as e:
                failed_order_nos.append(target_no)
                logger.error(f"抓取订单 [{target_no}] 详情失败: {e}")
                self._safe_screenshot(page, f"detail_fail_{target_no}.png")
                self._return_to_order_list(page)

        # 如果识别到了新订单，但一条详情都没抓出来，直接抛 FetchOrdersError 触发外层整体重试
        if targets and not orders:
            raise FetchOrdersError(
                f"发现 {len(targets)} 条新订单 ({', '.join(failed_order_nos)}) 但详情抓取全部失败"
            )

        return FetchResult(
            orders=orders,
            scan_time=scan_time,
            has_partial_failure=bool(failed_order_nos),
            baseline_seen_nos=baseline_seen_nos,
        )

    # ──────────────────────────────────────────────
    #  详情页解析
    # ──────────────────────────────────────────────

    def _parse_order_detail(
        self, page: Page, fallback: dict | None = None
    ) -> dict | None:
        """
        从订单详情视图提取基础字段及药品明细，必要时使用列表页摘要字段兜底。
        """
        fallback = fallback or {}
        try:

            def get_field(label: str) -> str:
                el = page.locator(f'label:has-text("{label}")').first
                if el.is_visible():
                    parent = el.locator("..")
                    content_el = parent.locator(
                        ".el-form-item__content, div"
                    ).last
                    return content_el.inner_text().strip()
                return ""

            detail_no = get_field("订单编号：")
            expected_no = str(fallback.get("order_no", "")).strip()
            if detail_no and expected_no and detail_no != expected_no:
                logger.error(
                    f"详情页订单号 [{detail_no}] 与预期订单号 [{expected_no}] 不一致，放弃本次错位解析"
                )
                return None

            order = {
                "order_no": detail_no or expected_no,
                "amount": get_field("订单金额：") or str(fallback.get("amount", "")),
                "hospital": get_field("医疗机构：") or str(fallback.get("hospital", "")),
                "send_time": get_field("发送时间：") or str(fallback.get("send_time", "")),
                "delivery_address": get_field("收货地址："),
                "contact": get_field("联系人："),
                "contact_phone": get_field("联系人电话："),
                "delivery_company": get_field("配送企业："),
            }

            if not order["order_no"]:
                logger.error("详情页与列表兜底均未能获取订单编号")
                return None

            # 抓取药品明细表格
            drugs = []
            tables = page.locator("table").all()
            if len(tables) >= 2:
                detail_table = tables[1]
                rows = detail_table.locator("tr").all()
                for r in rows:
                    tds = [
                        td.inner_text().strip()
                        for td in r.locator("td").all()
                    ]
                    if len(tds) >= 8:
                        drugs.append(
                            {
                                "drug_name": tds[2],
                                "spec": tds[3],
                                "package": tds[4],
                                "manufacturer": tds[5],
                                "price": tds[6],
                                "quantity": tds[7],
                            }
                        )

            # 若详情页专有字段与药品明细全部为空，说明详情接口数据尚未渲染，拒绝推送残缺空卡片
            if (
                not drugs
                and not order["delivery_address"]
                and not order["contact"]
                and not order["delivery_company"]
            ):
                logger.error(
                    f"订单 [{order['order_no']}] 详情字段与药品明细全为空，疑似详情接口未返回数据"
                )
                return None

            order["drugs"] = drugs
            logger.info(
                f"✅ 成功抓取订单: {order['order_no']} | 机构: {order['hospital']} | 包含 {len(drugs)} 种药品"
            )
            return order

        except Exception as e:
            logger.error(f"解析详情视图失败: {e}", exc_info=True)
            return None
