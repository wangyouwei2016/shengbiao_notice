import logging
import time
from datetime import datetime
from playwright.sync_api import sync_playwright, Page
from captcha_solver import CaptchaSolver
import config

logger = logging.getLogger(__name__)


class FetchOrdersError(Exception):
    """抓取订单失败（登录/导航/自动化异常），调用方不应推进检查基线。"""


class BrowserAutomation:
    def __init__(self):
        self.solver = CaptchaSolver()

    def login_and_fetch_orders(
        self, since: str | None = None, seen_order_nos: set | None = None
    ) -> list[dict]:
        """
        登录并获取新订单的完整信息。

        Args:
            since: 上次检查时间 "YYYY-MM-DD HH:MM:SS"。
                   如果为 None，则只获取当天的前 10 条订单作为基线。
            seen_order_nos: 已推送过的订单号集合，用于去重。
        Returns:
            新订单列表，每个订单包含完整的 10 个字段 + 药品明细。
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=config.HEADLESS,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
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
                last_err = "未知错误"
                for attempt in range(1, config.FETCH_MAX_ATTEMPTS + 1):
                    logger.info(
                        f"🔁 开始抓取尝试 {attempt}/{config.FETCH_MAX_ATTEMPTS}"
                    )
                    try:
                        # Step 1: 登录
                        if not self._login(page):
                            last_err = "登录失败"
                            raise FetchOrdersError(last_err)

                        # Step 2: 关闭首页弹窗并导航到「发货退货管理 -> 按订单发货」
                        if not self._navigate_to_order_list(page):
                            last_err = "导航到订单列表失败"
                            raise FetchOrdersError(last_err)

                        # Step 3: 扫描新订单
                        return self._fetch_new_orders(page, since, seen_order_nos)
                    except FetchOrdersError as e:
                        last_err = str(e)
                        logger.warning(
                            f"⚠️ 第 {attempt}/{config.FETCH_MAX_ATTEMPTS} 次抓取失败: {e}"
                        )
                        if attempt < config.FETCH_MAX_ATTEMPTS:
                            # 指数退避：避免高频重试触发服务端限流(ERR_CONNECTION_RESET)
                            backoff = 10 * attempt
                            logger.info(f"⏳ 等待 {backoff}s 后重试，避免触发服务端限流...")
                            time.sleep(backoff)

                logger.error("❌ 多次抓取尝试均失败，放弃本次检查")
                raise FetchOrdersError(last_err)

            except FetchOrdersError:
                raise
            except Exception as e:
                logger.error(f"自动化异常: {e}", exc_info=True)
                try:
                    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
                    page.screenshot(
                        path=str(config.LOG_DIR / "error_screenshot.png")
                    )
                    logger.info("已保存错误截图到 logs/error_screenshot.png")
                except Exception:
                    pass
                raise FetchOrdersError(f"自动化异常: {e}") from e
            finally:
                browser.close()

    # ──────────────────────────────────────────────
    #  登录
    # ──────────────────────────────────────────────

    def _open_login_page(self, page: Page) -> bool:
        """打开登录页并等待账号输入框出现。失败返回 False，供上层重试。

        修复要点：
        - wait_until 使用 networkidle，确保 SPA 的异步渲染完成后再查找输入框
          （domcontentloaded 时 Vue/Element UI 可能尚未挂载输入框，导致 15s 超时）。
        - goto 本身做 2 次重试，并对 net::ERR_CONNECTION_RESET 等网络错误
          增加退避，避免服务端限流雪崩。
        """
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
                # ERR_CONNECTION_RESET / ERR_TIMED_OUT 等通常是服务端限流，
                # 退避后重试，避免短时间内连续冲击服务端。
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
            # 保存截图辅助排查（页面可能被限流重定向到提示页）
            try:
                config.LOG_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(config.LOG_DIR / "login_page_load_fail.png"))
            except Exception:
                pass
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
        """登录流程：账号密码 + OCR 验证码，失败自动重试。

        重试策略：
        - 每次重试都重新打开登录页（避免页面元素失效 / 服务端会话过期）。
        - 验证码错误或识别结果异常（非 4 位）时刷新验证码再试。
        """
        max_retries = config.CAPTCHA_MAX_RETRIES

        for attempt in range(max_retries):
            logger.info(f"🔑 正在尝试登录 (第 {attempt + 1}/{max_retries} 次)...")

            # 每次都重新打开登录页，确保页面元素与验证码状态有效
            if not self._open_login_page(page):
                # 登录页加载失败通常是服务端限流/网络抖动，指数退避
                backoff = 5 * (attempt + 1)
                logger.info(f"⏳ 等待 {backoff}s 后重试...")
                time.sleep(backoff)
                continue

            # 填写用户名与密码
            user_input = page.locator('input[placeholder="请输入账号"]')
            pwd_input = page.locator('input[placeholder="请输入密码"]')
            code_input = page.locator('input[placeholder="请输入验证码"]')
            user_input.fill("")
            user_input.fill(config.USERNAME)
            pwd_input.fill("")
            pwd_input.fill(config.PASSWORD)

            # 识别验证码
            captcha_img, captcha_text = self._read_captcha(page)
            if captcha_img is None:
                logger.warning("无法找到验证码图片元素，重试...")
                time.sleep(3)
                continue

            logger.info(f"验证码 OCR 结果: {captcha_text}")
            # 站点验证码固定 4 位，长度异常直接刷新重试，避免浪费一次登录
            if len(captcha_text) != 4:
                logger.warning(f"验证码识别结果长度异常({len(captcha_text)})，刷新重试")
                try:
                    captcha_img.click()
                except Exception:
                    pass
                time.sleep(3)
                continue

            code_input.fill("")
            code_input.fill(captcha_text)

            # 点击登录
            login_btn = page.locator(
                'button.el-button--primary:has-text("登录")'
            ).first
            login_btn.click()

            # 等待跳转（异步），最多 10 秒，轮询登录成功标志
            for _ in range(20):
                time.sleep(0.5)
                if self._is_logged_in(page):
                    logger.info("✅ 登录成功！")
                    return True

            # 输出错误弹窗内容便于排查
            msg_el = page.locator(".el-message__content").first
            if msg_el.is_visible():
                try:
                    logger.warning(f"系统提示: {msg_el.inner_text()}")
                except Exception:
                    pass

            logger.warning("登录未成功，准备重新加载页面重试...")
            # 指数退避，避免短时间高频登录触发服务端限流
            backoff = 3 * (attempt + 1)
            time.sleep(backoff)

        logger.error("❌ 登录多次失败，达到最大重试次数")
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            page.screenshot(path=str(config.LOG_DIR / "login_failed.png"))
        except Exception:
            pass
        return False

    # ──────────────────────────────────────────────
    #  导航
    # ──────────────────────────────────────────────

    def _navigate_to_order_list(self, page: Page) -> bool:
        """导航: 关闭弹窗 -> 药品交易结算 -> 发货退货管理 -> 按订单发货

        对每个菜单点击做容错：wait_for 超时后重新关闭弹窗再试一次，
        避免偶发渲染慢导致整个抓取流程失败并触发误报告警。
        """
        logger.info("正在导航到订单发货页面...")

        def _close_popups():
            """关闭首页提醒弹窗（如"提醒列表"、"关闭"等）"""
            for close_text in ["关闭", "取 消", "确 定"]:
                btn = page.locator(f'button:has-text("{close_text}")').first
                if btn.is_visible():
                    try:
                        btn.click()
                        time.sleep(1)
                    except Exception:
                        pass

        def _click_menu(text: str, wait_after: float = 1.5) -> bool:
            """点击某个菜单项，wait_for 超时后重新关弹窗重试一次。"""
            for attempt in range(2):
                try:
                    menu = page.locator(f"text={text}").first
                    menu.wait_for(state="visible", timeout=10000)
                    menu.click()
                    time.sleep(wait_after)
                    return True
                except Exception as e:
                    logger.warning(
                        f"点击菜单[{text}]失败(尝试 {attempt+1}/2): {e}"
                    )
                    if attempt == 0:
                        # 重新关闭弹窗，可能弹窗遮挡了菜单
                        _close_popups()
                        time.sleep(1)
            logger.error(f"点击菜单[{text}]两次均失败")
            return False

        # 1. 关闭首页提醒弹窗
        _close_popups()

        # 2. 点击「药品交易结算」
        if not _click_menu("药品交易结算"):
            return False

        # 3. 点击「发货退货管理」
        if not _click_menu("发货退货管理", wait_after=1):
            return False

        # 4. 点击「按订单发货」
        if not _click_menu("按订单发货", wait_after=0):
            return False

        # 显式等待订单列表表格加载完成（修复：原仅 sleep 3s 后即检查，
        # 网络稍慢会导致表格未渲染而误判为"未能加载订单列表表格"）
        try:
            page.locator(".el-table__body").first.wait_for(
                state="visible", timeout=20000
            )
            logger.info("✅ 已到达发货管理（按订单发货）列表页面")
            return True
        except Exception:
            logger.error("未能加载订单列表表格")
            return False

    # ──────────────────────────────────────────────
    #  订单抓取
    # ──────────────────────────────────────────────

    def _fetch_new_orders(
        self, page: Page, since: str | None, seen_order_nos: set | None = None
    ) -> list[dict]:
        """
        从列表页扫描订单。遍历全部行，不因遇到旧订单而提前终止，
        避免列表非严格倒序时漏掉排在旧订单之后的新订单。
        对每个新订单，点击其订单编号进入详情页抓取完整信息。

        Args:
            since: 上次检查时间 "YYYY-MM-DD HH:MM:SS"。
            seen_order_nos: 已推送过的订单号集合，用于去重，避免同秒订单
                            或基线漂移导致重复/漏推送。
        """
        orders = []
        seen_order_nos = seen_order_nos or set()

        # 确认表格加载完成。注意：必须区分"表格未加载（异常）"和"表格已加载
        # 但无数据（真空）"。前者应抛错让上层保留基线，后者才返回空列表。
        try:
            page.locator(".el-table__body tbody tr").first.wait_for(
                state="visible", timeout=10000
            )
        except Exception:
            logger.error("订单列表表格未加载出来（10s 超时），视为抓取失败")
            try:
                config.LOG_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(
                    path=str(config.LOG_DIR / "order_list_load_fail.png")
                )
            except Exception:
                pass
            raise FetchOrdersError("订单列表表格未加载出来")

        rows = page.locator(".el-table__body tbody tr").all()
        total_rows = len(rows)

        # 网站列表存在间歇性返回 0 条的情况（实际有数据但渲染丢失）。
        # 当首次读到 0 条时，等待后重查一次，避免误判为"无新订单"导致漏单。
        if total_rows == 0:
            logger.warning(
                "首次读取到 0 条记录，等待 2s 后重查以排除渲染延迟..."
            )
            time.sleep(2)
            rows = page.locator(".el-table__body tbody tr").all()
            total_rows = len(rows)
            if total_rows == 0:
                logger.info("重查后仍为 0 条记录，视为当前无订单")
            else:
                logger.info(f"重查成功，列表共有 {total_rows} 条记录")

        logger.info(f"当前列表页共有 {total_rows} 条记录")

        # 0 条记录是合法状态（当前确实可能无订单），不抛错，正常返回空列表。
        # 已通过上方 2s 重查排除了渲染延迟的情况。

        # 重新定位 rows（防止 wait_for 后 DOM 尚未稳定导致 .all() 返回空）
        rows = page.locator(".el-table__body tbody tr").all()
        total_rows = len(rows)

        since_dt = None
        if since:
            try:
                since_dt = datetime.strptime(since, "%Y-%m-%d %H:%M:%S")
                logger.info(f"基准比对时间: {since_dt}")
            except Exception as e:
                logger.warning(f"解析 since 时间失败: {e}")

        # 记录待进入详情的行索引
        new_indices = []

        skipped_old = 0  # 因时间过旧被跳过的行数（用于判断是否推进基线）

        for idx, row in enumerate(rows):
            tds = row.locator("td").all()
            if len(tds) < 7:
                continue

            order_no = tds[1].inner_text().strip()
            hospital = tds[2].inner_text().strip()
            amount = tds[3].inner_text().strip()
            send_time_str = tds[5].inner_text().strip()

            # 订单号或时间为空：可能是表结构变化或渲染异常，
            # 记录 ERROR 并跳过该行，避免静默漏单。
            if not order_no or not send_time_str:
                logger.error(
                    f"行 {idx} 字段为空: order_no='{order_no}' send_time='{send_time_str}' "
                    f"td数={len(tds)}，疑似表结构变化，请检查列索引"
                )
                continue

            try:
                send_dt = datetime.strptime(
                    send_time_str, "%Y-%m-%d %H:%M:%S"
                )
            except Exception:
                logger.warning(f"无法解析时间: {send_time_str}")
                continue

            # 已推送过的订单（订单号去重），跳过但继续扫描
            if order_no in seen_order_nos:
                logger.info(f"条目 [{order_no}] 已推送过，跳过")
                continue

            # 订单时间早于基线：跳过但继续扫描后续行。
            # 注意：不 break，因为列表顺序不保证严格倒序，break 会导致
            # 排在旧订单后面的新订单被永久漏掉。
            if since_dt and send_dt < since_dt:
                logger.info(
                    f"条目 [{order_no}] 时间 {send_time_str} < 上次检查时间 {since}，跳过。"
                )
                skipped_old += 1
                continue

            logger.info(
                f"🆕 发现新订单: {order_no} | {hospital} | 金额: ¥{amount} | 发送时间: {send_time_str}"
            )
            new_indices.append(idx)

            # 如果是首次运行（since 为 None），避免一次性推送所有历史订单
            if since_dt is None:
                logger.info("首次运行无历史检查记录，将仅处理最新的 1 条订单")
                break

        logger.info(
            f"扫描完成: 共 {total_rows} 行，新订单 {len(new_indices)} 条，"
            f"因时间过旧跳过 {skipped_old} 条"
        )

        # 逐个点击进入详情页抓取完整信息
        for row_idx in new_indices:
            try:
                # 重新定位行（防止页面刷新后元素失效）
                curr_rows = page.locator(".el-table__body tbody tr").all()
                if row_idx >= len(curr_rows):
                    break
                target_row = curr_rows[row_idx]

                # 点击订单编号按钮进入详情
                order_btn = (
                    target_row.locator("td").nth(1).locator("button").first
                )
                order_btn.click()
                time.sleep(2.5)

                # 解析详情
                order_data = self._parse_order_detail(page)
                if order_data:
                    orders.append(order_data)

                # 点击返回按钮返回列表
                back_btn = page.locator('button:has-text("返回")').first
                if back_btn.is_visible():
                    back_btn.click()
                    time.sleep(2)
                else:
                    logger.warning("未找到返回按钮，尝试重新进入菜单")
                    self._navigate_to_order_list(page)

            except Exception as e:
                logger.error(f"处理订单索引 {row_idx} 详情失败: {e}")
                # 尝试点击返回或者刷新
                try:
                    page.locator('button:has-text("返回")').first.click()
                    time.sleep(2)
                except Exception:
                    pass

        return orders

    # ──────────────────────────────────────────────
    #  详情页解析
    # ──────────────────────────────────────────────

    def _parse_order_detail(self, page: Page) -> dict | None:
        """
        从订单详情视图提取 10 个字段及药品明细。
        """
        try:

            def get_field(label: str) -> str:
                """通过 label 标签提取对应的字段内容"""
                el = page.locator(f'label:has-text("{label}")').first
                if el.is_visible():
                    parent = el.locator("..")
                    content_el = parent.locator(
                        ".el-form-item__content, div"
                    ).last
                    return content_el.inner_text().strip()
                return ""

            order = {
                "order_no": get_field("订单编号："),
                "amount": get_field("订单金额："),
                "hospital": get_field("医疗机构："),
                "send_time": get_field("发送时间："),
                "delivery_address": get_field("收货地址："),
                "contact": get_field("联系人："),
                "contact_phone": get_field("联系人电话："),
                "delivery_company": get_field("配送企业："),
            }

            # 抓取药品明细表格
            drugs = []
            tables = page.locator("table").all()
            # Table 1 是明细数据表格
            if len(tables) >= 2:
                detail_table = tables[1]
                rows = detail_table.locator("tr").all()
                for r in rows:
                    tds = [
                        td.inner_text().strip()
                        for td in r.locator("td").all()
                    ]
                    # 列定义：
                    # 2: 通用名/商品名
                    # 3: 规格
                    # 4: 包装
                    # 5: 生产企业
                    # 6: 采购价(元)
                    # 7: 采购数量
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

            order["drugs"] = drugs
            logger.info(
                f"✅ 成功抓取订单: {order['order_no']} | 机构: {order['hospital']} | 包含 {len(drugs)} 种药品"
            )
            return order

        except Exception as e:
            logger.error(f"解析详情视图失败: {e}", exc_info=True)
            return None
