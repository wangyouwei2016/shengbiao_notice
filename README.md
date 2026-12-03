# 辽宁医保药品交易 - 订单自动监控推送

每15分钟自动检查辽宁医保公共服务平台的新发货订单，通过 PushPlus 推送到微信。

## 功能

- 🔐 自动登录（含 OCR 验证码识别与独立会话重试）
- 📦 自动导航到「药品交易结算 → 发货退货管理 → 按订单发货」
- 🛡️ 双重防漏单保障：`seen_orders.json` FIFO 订单号精确去重 + 时间基线回溯缓冲窗口，彻底消除乱序列表、时钟偏差与延迟入库漏单
- 📱 通过 PushPlus 分批推送完整订单信息到微信（基础字段 + 药品明细，自动 HTML 安全转义）
- ⏰ 支持自定义工作时段与检查间隔（默认 08:00-18:00 每 15 分钟）及单实例防重入文件锁
- 📝 完善的日志轮转记录、异常截图留存与连续告警冷却防刷屏

## 快速开始

### 1. 部署

```bash
# 一键部署
chmod +x deploy.sh
bash deploy.sh
```

### 2. 配置

编辑 `.env` 文件：

```env
YBJ_USERNAME=你的账号
YBJ_PASSWORD=你的密码
PUSHPLUS_TOKEN=你的PushPlus Token
```

### 3. 测试运行

```bash
source venv/bin/activate

# 1. 发送一条测试微信通知（验证 PushPlus）
python main.py --test-notify
# 或者直接使用快捷管理脚本：
./service.sh test

# 2. 单次运行订单检查（抓取医保平台并检测）
python main.py --once
# 或者：
./service.sh once
```

### 4. 服务管理（支持两种模式）

#### 方式 A：使用 systemd 服务（推荐系统主机环境）

```bash
# 复制服务文件并启用开机自启
sudo cp systemd/order-checker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now order-checker

# 查看状态与日志
sudo systemctl status order-checker
sudo journalctl -u order-checker -f
```

#### 方式 B：使用内置守护脚本 service.sh（容器或通用环境）

```bash
./service.sh start    # 启动后台监控守护进程
./service.sh status   # 查看服务运行状态及近期日志
./service.sh stop     # 停止后台服务
./service.sh restart  # 重启后台服务
./service.sh test        # 调试发送一条系统测试微信通知
./service.sh test-order  # 调试发送一条模拟订单卡片到微信
./service.sh once        # 手动立即触发一次订单抓取（忽略工作时间限制）
```

## 项目结构

```
shengbiao_notice/
├── .env                  # 配置文件（凭据、Token）
├── .env.example          # 配置模板
├── config.py             # 配置加载与校验
├── main.py               # 程序入口 + 定时调度 + 进程排他锁
├── browser_automation.py # Playwright 浏览器自动化抓取
├── captcha_solver.py     # 验证码 OCR
├── order_checker.py      # 订单增量基线、FIFO 去重与告警冷却状态
├── notifier.py           # PushPlus 微信推送（分批与重试）
├── service.sh            # Linux / 容器后台服务管理脚本
├── deploy.sh             # 一键初始化部署脚本
├── requirements.txt      # Python 依赖
├── systemd/              # systemd 服务模板
├── tests/                # 核心业务逻辑单元测试
├── data/                 # 运行状态数据（自动创建）
└── logs/                 # 轮转日志与异常排查截图（自动创建）
```

## 配置说明

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `YBJ_USERNAME` | 医保平台账号 | - |
| `YBJ_PASSWORD` | 医保平台密码 | - |
| `YBJ_LOGIN_URL` | 医保平台登录地址 | `https://ggfw.ybj.ln.gov.cn/tps-web/` |
| `PUSHPLUS_TOKEN` | PushPlus 用户 Token | - |
| `PUSHPLUS_TO` | PushPlus 好友/群组编码（可选） | - |
| `CHECK_INTERVAL` | 检查间隔（分钟） | `15` |
| `WORK_HOUR_START` | 工作开始时间（小时） | `8` |
| `WORK_HOUR_END` | 工作结束时间（小时，含整点收尾） | `18` |
| `CAPTCHA_MAX_RETRIES` | 单次尝试内验证码最大重试次数 | `5` |
| `FETCH_MAX_ATTEMPTS` | 单次检查整体登录+抓取最大尝试次数 | `3` |
| `LOOKBACK_BUFFER_MINUTES` | 时间基线回溯缓冲分钟数（防延迟漏单） | `15` |
| `ERROR_ALERT_COOLDOWN_MINUTES` | 连续异常微信告警冷却时间（分钟） | `60` |
| `HEADLESS` | 是否使用无头浏览器模式 | `true` |

## 故障排查

- **登录页加载失败**: 查看 `logs/login_page_load_fail.png` 截图
- **登录认证失败**: 查看 `logs/login_failed.png` 截图
- **列表加载异常**: 查看 `logs/order_list_nav_fail.png` / `logs/order_list_load_fail.png` 截图
- **详情或未预期异常**: 查看 `logs/detail_fail_<订单号>.png` / `logs/error_screenshot.png` 截图
- **日志文件**: `logs/app.log`（后台启动异常标准错误位于 `logs/daemon_stderr.log`）
