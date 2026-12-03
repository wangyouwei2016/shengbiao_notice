from __future__ import annotations

import html
import logging
import time
from datetime import datetime
import requests
import config

logger = logging.getLogger(__name__)

# 单次推送最大订单数，避免 HTML 超过 PushPlus 内容大小上限导致整包拒收
MAX_ORDERS_PER_MESSAGE = 10


def _esc(val: object, default: str = "-") -> str:
    """安全转义 HTML 文本，空值回退为 default。"""
    text = str(val).strip() if val is not None else ""
    if not text:
        return html.escape(default)
    return html.escape(text)


class WeChatNotifier:
    def __init__(self):
        self.token = config.PUSHPLUS_TOKEN
        self.to = config.PUSHPLUS_TO
        self.url = config.PUSHPLUS_URL

    def send_orders_in_batches(self, orders: list[dict]) -> tuple[bool, list[str]]:
        """
        分批推送新订单到微信，防止积压订单过多超过接口单次消息体积上限。

        Returns:
            (all_succeeded, pushed_order_nos): 是否全部批次成功，以及已成功推送的订单号列表。
        """
        if not orders:
            return True, []

        total = len(orders)
        batches = [
            orders[i : i + MAX_ORDERS_PER_MESSAGE]
            for i in range(0, total, MAX_ORDERS_PER_MESSAGE)
        ]
        pushed_nos: list[str] = []
        all_ok = True

        for batch_idx, batch in enumerate(batches, 1):
            if len(batches) == 1:
                title = f"📦 新增 {total} 条发货订单"
            else:
                title = f"📦 新增 {total} 条发货订单 ({batch_idx}/{len(batches)})"

            content = self._build_html(
                batch,
                total_count=total,
                start_index=(batch_idx - 1) * MAX_ORDERS_PER_MESSAGE + 1,
            )
            if self._send(title, content):
                pushed_nos.extend(
                    str(o.get("order_no", "")).strip()
                    for o in batch
                    if o.get("order_no")
                )
                # 多批次连续推送时短暂间隔，避免触发 PushPlus 频率限制
                if batch_idx < len(batches):
                    time.sleep(1.5)
            else:
                all_ok = False
                logger.error(
                    f"第 {batch_idx}/{len(batches)} 批订单推送失败，停止后续批次等待下次重试"
                )
                break

        return all_ok, pushed_nos

    def send_orders(self, orders: list[dict]) -> bool:
        """推送新订单到微信，返回是否全部成功（保持向后兼容）。"""
        all_ok, _ = self.send_orders_in_batches(orders)
        return all_ok

    def send_error(
        self, error_msg: str, consecutive_failures: int = 1
    ) -> bool:
        """推送错误告警（对异常堆栈/DOM 选择器做 HTML 转义防止标签吞字）。"""
        title = "⚠️ 辽宁医保订单监控异常"
        safe_msg = html.escape(str(error_msg or "未知错误")).replace("\n", "<br/>")
        fail_note = (
            f"<p><b>连续失败次数：</b>第 {consecutive_failures} 次"
            f"（异常未恢复前每 {config.ERROR_ALERT_COOLDOWN_MINUTES} 分钟提醒一次，防漏单基线已保留）</p>"
            if config.ERROR_ALERT_COOLDOWN_MINUTES > 0
            else ""
        )
        content = (
            '<div style="color:#c5221f;padding:12px;border:1px solid #f28b82;'
            'border-radius:6px;background:#fce8e6;font-family:sans-serif;">'
            f'<p><b>时间：</b>{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</p>'
            f"{fail_note}"
            f"<p><b>错误信息：</b>{safe_msg}</p>"
            "</div>"
        )
        return self._send(title, content)

    def _build_html(
        self,
        orders: list[dict],
        total_count: int | None = None,
        start_index: int = 1,
    ) -> str:
        """构建推送消息的 HTML 内容（所有外部字段均做 HTML 转义）。"""
        display_total = total_count if total_count is not None else len(orders)
        html_parts = [
            f'<p style="color:#666;">检测时间：'
            f'{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</p>'
            f'<p>共检测到 <b>{display_total}</b> 条新订单：</p><hr/>'
        ]

        for i, order in enumerate(orders, start_index):
            drugs_items: list[str] = []
            for drug in order.get("drugs", []):
                spec_pkg = " / ".join(
                    p
                    for p in [
                        _esc(drug.get("spec"), ""),
                        _esc(drug.get("package"), ""),
                    ]
                    if p
                )
                spec_str = f" ({spec_pkg})" if spec_pkg else ""
                drugs_items.append(
                    f'<li><b>{_esc(drug.get("drug_name"))}</b>{spec_str}<br/>'
                    f'生产企业: {_esc(drug.get("manufacturer"))}<br/>'
                    f'采购单价: ¥{_esc(drug.get("price"))} | '
                    f'数量: {_esc(drug.get("quantity"))}</li>'
                )
            drugs_html = "".join(drugs_items)

            # 清理金额前可能自带的 ¥ 符号避免显示 ¥¥
            raw_amount = str(order.get("amount", "") or "").strip().lstrip("¥￥")
            amount_str = _esc(raw_amount)

            html_parts.append(
                f"""
            <div style="border:1px solid #e0e0e0;border-radius:8px;
                        padding:12px;margin:12px 0;background:#fafafa;font-family:sans-serif;">
                <h3 style="color:#1a73e8;margin:0 0 10px 0;">📋 订单 {i}</h3>
                <table style="width:100%;border-collapse:collapse;font-size:14px;line-height:1.6;">
                    <tr>
                        <td style="padding:4px 8px;color:#888;width:90px;">订单编号</td>
                        <td style="padding:4px 8px;"><b>{_esc(order.get("order_no"))}</b></td>
                    </tr>
                    <tr>
                        <td style="padding:4px 8px;color:#888;">订单金额</td>
                        <td style="padding:4px 8px;color:#d93025;font-weight:bold;">¥{amount_str}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 8px;color:#888;">医疗机构</td>
                        <td style="padding:4px 8px;">{_esc(order.get("hospital"))}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 8px;color:#888;">发送时间</td>
                        <td style="padding:4px 8px;">{_esc(order.get("send_time"))}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 8px;color:#888;">收货地址</td>
                        <td style="padding:4px 8px;">{_esc(order.get("delivery_address"))}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 8px;color:#888;">联系方式</td>
                        <td style="padding:4px 8px;">
                            {_esc(order.get("contact"))} ({_esc(order.get("contact_phone"))})
                        </td>
                    </tr>
                    <tr>
                        <td style="padding:4px 8px;color:#888;">配送企业</td>
                        <td style="padding:4px 8px;">{_esc(order.get("delivery_company"))}</td>
                    </tr>
                </table>
                <div style="margin-top:10px;padding-top:8px;border-top:1px dashed #ccc;">
                    <p style="margin:0 0 4px 0;font-weight:bold;color:#333;">💊 药品明细：</p>
                    <ul style="margin:0;padding-left:20px;font-size:13px;color:#444;">
                        {drugs_html if drugs_html else "<li>无药品明细</li>"}
                    </ul>
                </div>
            </div>
            """
            )

        return "".join(html_parts)

    def _send(self, title: str, content: str) -> bool:
        """调用 PushPlus API，支持网络抖动与网关 5xx 自动重试。"""
        if not self.token or self.token == "your_pushplus_token":
            logger.warning("未正确配置 PUSHPLUS_TOKEN，跳过推送")
            return False

        payload = {
            "token": self.token,
            "title": title,
            "content": content,
            "template": "html",
        }
        if self.to and self.to != "your_pushplus_to":
            payload["to"] = self.to

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                resp = requests.post(self.url, json=payload, timeout=15)
                if resp.status_code >= 500:
                    raise requests.RequestException(
                        f"HTTP {resp.status_code}: {resp.text[:200]}"
                    )
                result = resp.json()
                if result.get("code") == 200:
                    logger.info(
                        f"✅ PushPlus 微信推送成功! 消息流水号: {result.get('data')}"
                    )
                    return True

                logger.error(
                    f"❌ PushPlus 微信推送失败! code: {result.get('code')}, msg: {result.get('msg')}"
                )
                return False
            except Exception as e:
                logger.warning(
                    f"PushPlus 请求异常(尝试 {attempt}/{max_attempts}): {e}"
                )
                if attempt < max_attempts:
                    time.sleep(2 * attempt)

        logger.error("❌ PushPlus 多次重试仍失败")
        return False
