# 飞书 ↔ Antigravity CLI (`agy`) 双向桥接使用说明

本桥接方案**无需 `GEMINI_API_KEY`**，直接复用本地已登录的 Antigravity Google OAuth 账号额度，通过飞书开放平台 **WebSocket 长连接** 实现手机/电脑端飞书与本地 Antigravity 的双向对话（无需公网 IP 或内网穿透）。

---

## 一、已安装组件与目录

- **Antigravity CLI (`agy`)**：`D:\tools\agy\bin\agy.exe`（已写入用户 `PATH`，重开终端可直接输入 `agy`）
- **桥接服务目录**：`D:\tools\agy-feishu-bridge\`
  - `bridge.py`：双向桥接主程序（复用 `lark-oapi` + `agy -p --output-format json`）
  - `.env.example`：环境变量模板（只需填飞书 `App ID` 和 `App Secret`）
  - `start.ps1`：Windows 一键启动脚本
  - `sessions.json`：运行后自动生成，按飞书 `chat_id` 持久化多轮会话上下文与工作目录

---

## 二、飞书开放平台配置（首次一次性配置）

1. 打开 [飞书开放平台](https://open.feishu.cn/app) → **创建企业自建应用**。
2. 在 **凭证与基础信息** 页面复制：
   - `App ID`（形如 `cli_xxxxxxxxxxxx`）
   - `App Secret`
3. 在 **应用能力 → 机器人** 中开启机器人能力。
4. 在 **权限管理** 中开通以下权限（搜索权限名勾选即可）：
   - `im:message`（获取与发送单聊、群组消息）
   - `im:message:send_as_bot`（以应用的身份发消息）
   - `im:message.p2p_msg:readonly`（读取用户发给机器人的单聊消息）
   - `im:message.group_at_msg:readonly`（接收群聊中 @机器人 消息事件）
5. 在 **事件与回调 → 事件配置** 中：
   - **订阅方式**选择 **「使用长连接接收事件」**（WebSocket，注意：需先在本地启动 `start.ps1` 保持长连接在线，飞书后台才能保存成功）。
   - 添加事件：**接收消息 v2.0（`im.message.receive_v1`）**。
6. 在 **版本管理与发布** 中创建版本并发布（企业自建应用可设为仅自己可见，发布后即可在飞书里搜索机器人名称发起私聊）。

---

## 三、本地配置与启动

### 1. 创建 `.env` 文件

```powershell
Copy-Item "D:\tools\agy-feishu-bridge\.env.example" "D:\tools\agy-feishu-bridge\.env"
notepad "D:\tools\agy-feishu-bridge\.env"
```

只需填写前两项必填字段（**不需要 `GEMINI_API_KEY`**）：

```env
LARK_APP_ID=cli_xxxxxxxxxxxxxx
LARK_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
DEFAULT_WORK_DIR=D:\workspace\my-project
```

> 安全建议：首次在飞书发消息后，日志会打印你的 `chat_id` 和 `open_id`，建议填进 `.env` 的 `ALLOWED_OPEN_IDS` 白名单中，防止他人调用你的本地机器。

### 2. 启动前自检

```powershell
python "D:\tools\agy-feishu-bridge\bridge.py" --check
```

确认输出 `agy_auth: Signed in as ... (exit=0)` 以及 `LARK_APP_ID set: True`、`LARK_APP_SECRET set: True`。

### 3. 启动双向桥接

#### 方式一：后台常驻 + 开机自启（推荐）
通过 Windows 任务计划程序（`AgyFeishuBridge`）以 `pythonw.exe` 无黑框运行，断线/异常自动重启，日志自动写入 `bridge.log`：

```powershell
# 注册开机自启并立即后台启动
powershell -ExecutionPolicy Bypass -File "D:\tools\agy-feishu-bridge\install-autostart.ps1"

# 查看后台状态与最近 20 行日志
powershell -ExecutionPolicy Bypass -File "D:\tools\agy-feishu-bridge\status.ps1"

# 停止后台进程并取消开机自启
powershell -ExecutionPolicy Bypass -File "D:\tools\agy-feishu-bridge\uninstall-autostart.ps1"
```

#### 方式二：前台手动调试启动
```powershell
# 默认使用 .env 中的 DEFAULT_WORK_DIR
powershell -ExecutionPolicy Bypass -File "D:\tools\agy-feishu-bridge\start.ps1"

# 或临时指定工作目录
powershell -ExecutionPolicy Bypass -File "D:\tools\agy-feishu-bridge\start.ps1" -WorkDir "D:\workspace\my-project"
```

看到 `启动飞书长连接桥接` 及 `lark` 连接成功日志后，即可在飞书里给机器人发消息测试！

---

## 四、飞书内可用命令

在飞书私聊（或群聊 `@机器人`）中直接发送：

| 命令 | 说明 |
|------|------|
| 任意自然语言 | 直接发给本地 `agy` 执行，自动保持多轮对话上下文，并以 Markdown 卡片回复 |
| `/new` | 清空当前飞书会话的 Antigravity 上下文，开启新对话 |
| `/pwd` | 查看当前工作目录、会话 ID、模型与执行模式 |
| `/cd <目录路径>` | 切换当前飞书会话的工作目录（并自动开启新对话） |
| `/model [模型名]` | 查看或切换模型（`/model default` 恢复默认） |
| `/status` | 检查 `agy` 登录状态、路径与当前 `chat_id` |
| `/help` | 查看命令帮助 |

---

## 五、常见问题排查

1. **飞书开放平台保存「长连接」提示未建立连接**
   - 先在本地运行 `start.ps1`，等终端打印 WebSocket 已连接后再回飞书后台点保存。
2. **提示 `agy` 未登录或认证过期**
   - 在终端执行 `agy login` 重新完成 Google 账号 OAuth 授权即可。
3. **群聊里发消息机器人没反应**
   - 默认 `GROUP_REQUIRE_MENTION=true`，群聊中需要 `@机器人` 才会触发；私聊直接发消息即可。
4. **主动从本地 IDE 推送消息/文件到飞书**
   - 已同步安装的 `feishu-bot-cli-antigravity` 的 `send` 命令同样无需 `GEMINI_API_KEY`，可直接配合使用：
     ```powershell
     feishu-bot-cli-antigravity send --chat-id <oc_xxxxxxxxxxxx> -m "构建完成"
     ```
