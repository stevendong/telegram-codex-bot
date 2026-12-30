# Telegram Codex Bot

通过 Telegram 私聊管理这台服务器上的多个独立 Codex Agent（Codex thread）和多套 Codex 登录账号。Agent 与项目目录无关；Telegram 侧只保存名称、账号和 thread ID，后台统一从 `/data` 启动。

## 功能

- 创建、切换、分叉和停止多个 Codex Agent
- 同时连接多套 Codex 登录与本机 Antigravity CLI（`agy acp`），并通过 `/agents` 无缝切换
- 自动以登录邮箱的前 10 个字符命名每套账号的主 Agent（Antigravity 默认名为 `antigravity`）
- 按 Agent 查看并切换账号实际可用的 Codex / Antigravity 模型和 reasoning effort
- 按 Agent 开关 Fast 模式，并在 `/status` 查看当前设置
- 查看、选择并使用账号可用的 reset 重置卡（二次确认）
- 每个 Agent 保留独立上下文
- Agent 回答使用 Telegram Rich Markdown 渲染标题、列表、代码、表格和公式
- 任务状态卡持续显示运行时长、当前阶段、事件数和计划完成度
- 状态卡提供可点击的中断按钮，同时支持 `/stop [名称]`
- 发现并导入服务器已有 Codex threads
- 不同 Agent 可以并行运行
- Telegram 用户 ID 白名单
- 等同 `codex --yolo`：`danger-full-access` 沙盒模式和 `approvalPolicy=never`
- systemd 不额外限制主机文件系统、网络或 `sudo`，可操作整台服务器
- 未预期的提权、文件修改审批和 MCP 征询默认拒绝
- 原子化状态持久化和 systemd 常驻
- Telegram 入口只使用 Python 标准库。企业微信入口使用可选依赖。

## Telegram 命令

服务启动时会自动为所有私聊注册 Telegram 原生快捷命令菜单，并将聊天菜单按钮设为命令列表。已接入的主 Agent 各有快捷切换入口，`/agents` 用于查看和切换 Agent，`/models` 用于切换模型和推理强度，`/help` 用于打开完整帮助。

```text
/agents
/local    # 本机 Codex
/agy      # 本机 Antigravity
/sg       # 新加坡 Codex
/sg_agy   # 新加坡 Antigravity（sg-agy）
/models
/fast [on|off]  # 查看按钮面板，或直接开启/关闭 Fast 模式
/status  # 当前 Agent、Context 用量、Codex 登录和额度/重置时间
/monitor  # 在 Telegram 内打开额度监控
/threads [账号]
/clear   # 清除当前上下文并立即启动新会话
/stop [名称]
/newagent <名称> [账号]
/forkagent <新名称>
/accounts
/reset   # 选择当前账号的 reset 重置卡
/renameagent <旧名称> <新名称>
/deleteagent <名称>
/importagent <名称> <thread_id> [账号]
/purgeagent <名称> confirm
/help
```

`/monitor`、`/agents` 和 `/status` 均提供「打开额度监控」按钮，访问 [多服务器额度监控](https://monitor.myaichatbox.com/)。监控站已绑定的 Telegram 用户点击按钮可自动登录。普通链接仍走网页登录。

菜单外仍支持手动发送 `/agent <名称>`、`/model <模型ID|default>`、`/effort <档位|default>` 和 `/start`。`/model`、`/effort` 不带参数时仍打开模型与推理强度面板；`/start` 仍显示帮助。

`/deleteagent` 只删除 Telegram 别名，不删除 Codex 历史；`/purgeagent` 才会永久删除 thread。

`/threads [账号]` 会列出最近的历史会话并提供点击切换按钮。已绑定的会话会直接切换到对应 Agent；未绑定会话默认连接当前 Agent，查看其他账号时则连接该账号的主 Agent。切换不会删除原会话；如果原 thread 正被命令行或其他 Codex 进程写入，Bot 会自动分叉其已保存上下文并切换到新 thread，避免并发写入冲突。

`/agents` 会在每个 Agent 下显示其账号的短期和长期剩余 Usage 及对应重置时间，并提供可直接点击的切换按钮；多个 Agent 属于同一账号时只查询一次额度。`/models` 会实时读取当前 Agent 所属账号可用的模型及 reasoning effort，并提供模型和 Effort 切换按钮；`/model <模型ID>` 与 `/effort <档位>` 也可用于文字切换。选择会按 Agent 持久化，并从下一次任务起生效；`default` 可分别恢复账号默认模型或所选模型的默认 Effort。切换模型时，不受新模型支持的 Effort 会自动恢复默认值。

`/fast` 打开当前 Agent 的 Fast 开关面板，也可发送 `/fast on` 或 `/fast off` 直接切换。设置按 Agent 独立保存，默认关闭，从下一次任务起生效；运行中请先完成或停止任务再切换。`/status` 显示当前 Fast 设置。开启前会检查账号模型目录中的 Fast 支持；切换到不支持 Fast 的模型时自动关闭。分叉会继承开关，清除上下文和切换历史会话会保留开关；关闭时明确使用普通速度，不继承历史会话的速度档位。

`/reset` 会读取当前 Agent 所属账号的可用重置卡。先选择卡片，再点击“确认使用”才会调用 Codex；卡片 ID 不会显示在 Telegram 中，选择按钮 10 分钟后失效。

`/status`、`/agents` 和 `/reset` 的额度读取遇到认证失效时，会通过 Codex App Server 刷新当前账号凭据并重试一次；正常查询不强制刷新。若凭据刷新被认证接口拒绝或重试仍返回 401，状态会明确提示该账号需要重新登录，不将本地保存的套餐资料当作有效登录的证明。网络或服务端错误不会触发凭据刷新，使用重置卡的写入请求也不会自动重试。

`/status` 的 `Context` 显示当前会话最近一次统计的 token 用量、模型上下文窗口上限和剩余比例（按原始窗口计算）。用量取最近一次模型请求的输入与输出总和，不使用整段会话的累计 token；工具执行期间可能尚未包含新产生的内容。机器人重启或导入历史会话后，会从 Codex 会话记录恢复统计；尚无统计或读取失败时显示“暂无用量数据”，未知窗口上限时不估算比例。

`/clear` 会解除当前 Agent 与现有 thread 的绑定，立即创建全新的 thread，并保留 Agent 名称、账号和模型。旧 thread 不会被删除，仍可通过 `/threads` 查看和重新导入；若新 thread 创建失败，原上下文保持不变。

Agent 的最终回答优先通过 Telegram `sendRichMessage` 直接渲染 Rich Markdown，单条最多使用 30,000 字符并按 Markdown 块安全拆分；发送失败时自动降级为 HTML，再失败则发送纯文本，确保回答不会因格式错误而丢失。

启动后会为每套登录自动准备一个可切换的主 Agent，其名称固定为对应登录邮箱的前 10 个字符。升级时会保留原 Agent 的 thread、模型和当前选中状态并自动改名；首次向尚未启动的 Agent 发消息时才创建 thread。

## 部署

### 1. 创建 Bot 并取得用户 ID

在 Telegram 的 `@BotFather` 创建 Bot，然后先给 Bot 发一条消息。在服务器执行：

```bash
read -rsp "Bot Token: " TELEGRAM_TOKEN
echo
curl -sS "https://api.telegram.org/bot${TELEGRAM_TOKEN}/getUpdates"
unset TELEGRAM_TOKEN
```

返回 JSON 中的 `message.from.id` 是 Telegram 数字用户 ID。

### 2. 安装 systemd 配置

```bash
cd /data/telegram-codex-bot
sudo ./scripts/install-systemd.sh
sudoedit /etc/telegram-codex-bot.env
```

至少填写：

```ini
TELEGRAM_BOT_TOKEN=BotFather生成的Token
TELEGRAM_ALLOWED_USER_IDS=你的数字用户ID
CODEX_ACCOUNTS=default=/home/ubuntu/.codex,account4=/home/ubuntu/.codex-account-4,agentopt=/home/ubuntu/.codex-agent-opt
CODEX_DEFAULT_ACCOUNT=default
CODEX_SANDBOX=danger-full-access
CODEX_ALLOW_DANGER_FULL_ACCESS=true
```

不要把真实 Token 写入仓库或发送到聊天中。

### 3. 启动

```bash
sudo systemctl enable --now telegram-codex-bot
sudo systemctl status telegram-codex-bot
sudo journalctl -u telegram-codex-bot -f
```

systemd 服务以 `ubuntu` 用户运行，分别复用 `CODEX_ACCOUNTS` 中配置的现有登录。服务允许 Codex 像交互式 `codex --yolo` 一样访问主机，并可使用该用户已有的免密 `sudo` 权限。不要把同一个正在终端中执行任务的 thread 再导入机器人并同时操作。

## 企业微信自建应用

企微应用私聊可提交文本任务、继续多轮对话、创建或切换 Agent、查看状态、清除上下文和停止任务。`/help` 返回文字帮助和操作卡，`/agents` 返回 Agent 列表和可点击的选择卡。执行中可在任务卡上查看进度或中止该次任务，任务结束时卡片会更新状态。Codex 答复通过保密文本发送，长回复优先沿段落或换行拆分。企微对话按企业、应用和成员 UserID 保存，使用现有 Codex 账号，Telegram 与企微各自维护所选 Agent 和会话上下文。

1. 在企微管理后台创建自建应用，将可见范围限定到需要控制服务器的成员。记录企业 ID、应用 AgentId、应用 Secret 和成员 UserID。把服务器实际公网出口 IP 添加到应用的「企业可信 IP」。
2. 安装 `wecom` 可选依赖，使 systemd 使用装有这些依赖的 Python 环境。如果使用独立虚拟环境，在项目目录运行 `python3 -m venv .venv`，再运行 `.venv/bin/python -m pip install '.[wecom]'`。随后将 systemd 的 `ExecStart` 设为 `/data/telegram-codex-bot/.venv/bin/python -m telegram_codex_bot`。
3. 在 `/etc/telegram-codex-bot.env` 按示例配置 `WECOM_*`。在企微「接收消息」页面生成 Token 和 EncodingAESKey，并将两者填入服务端。确认成员 UserID 白名单后，设置 `WECOM_ENABLED=true` 并重启服务。企微白名单中的成员拥有与现有机器人相同的主机操作权限。环境文件保持 `0600`。
4. 将公开 HTTPS 的 `/wecom/callback` 反代至 `WECOM_BIND_HOST:WECOM_BIND_PORT`。本机反代可使用默认的 `127.0.0.1:8766`。若反代运行在 Docker 内，将 `WECOM_BIND_HOST` 设为反代所在 Docker 网桥的宿主机地址。只转发这个路径上的 GET 和 POST。
5. 把 `https://<回调域名>/wecom/callback` 填入企微「接收消息」并保存。通过 URL 校验后，从白名单成员账号给应用发送 `/help`，再发送一条普通文本，检查异步回复及后续消息上下文。

如需先保存回调地址，可只填写企业 ID、回调 Token 和 EncodingAESKey，设置 `WECOM_VERIFY_ONLY=true`、`WECOM_ENABLED=false` 并重启服务。该模式只接受 URL 验证请求。后续设置 `WECOM_ENABLED=true` 并填齐应用和白名单配置，即可接收消息。

回调使用企微签名和加密校验，收到消息后立即确认，答复通过应用消息接口异步发送。按 MsgId 去重可覆盖企微重试。长回复按 UTF-8 字节数分段。回调验签与主动回复分别见 [企微回调配置](https://developer.work.weixin.qq.com/document/path/90930) 和 [发送应用消息](https://developer.work.weixin.qq.com/document/path/90236)。

## 手动运行

```bash
export TELEGRAM_BOT_TOKEN='...'
export TELEGRAM_ALLOWED_USER_IDS='123456789'
export CODEX_BOT_STATE_FILE=/tmp/telegram-codex-state.json
cd /data/telegram-codex-bot
python3 -m telegram_codex_bot
```

## 验证

```bash
cd /data/telegram-codex-bot
python3 -m unittest discover -s tests -v
python3 -m compileall -q telegram_codex_bot tests
```

无需 Telegram Token 的 App Server 握手检查：

```bash
python3 scripts/check-app-server.py
```

## 安全说明

- 本部署明确使用 `danger-full-access + never`，Codex 可以读写主机上的任意可访问文件、联网和执行命令；若 `ubuntu` 有免密 `sudo`，也可取得 root 权限。
- Telegram Bot Token 或白名单账号一旦泄露，等同于服务器控制权泄露；必须只允许可信的私聊用户，并为 Telegram 账号启用两步验证。
- App Server 仅通过子进程 stdio 使用，没有监听公网端口。
- 仅私聊和白名单用户可以操作。
- Bot Token 的环境文件权限应保持 `0600`。
- `/purgeagent` 会永久删除 Codex thread，必须带 `confirm`。
- `/reset` 会消耗 reset 重置卡，必须通过按钮二次确认。

## 独立邮件日报服务

`mail_digest` 通过独立 `mail-digest.service` / `mail-digest.timer` 读取收件箱、调用 Codex 分类并推送私人 Telegram 报告，默认北京时间每日 07:00 开始处理，完成后发送通知。它使用只读邮箱访问和禁用工具的 Codex 分析，与交互 Bot 分别运行。

每日先检查当前未读邮件，仅对未读且尚未分类的邮件启动 Agent；已读邮件跳过，已分类的历史邮件不重复分析。检查覆盖所有未读邮件，因此较早的邮件之后被重新标为未读也不会遗漏。没有新增待分析邮件且没有尚待发送的分类结果时，只发送简短通知及缓存中的重要未读提醒，不发送空报告附件；通知仍保留送达确认、防重发和每日去重。

[方案、运行状态和运维说明（Notion）](https://app.notion.com/p/3f92dbec685c81b1a8a4c4e8dcde81d4)

## 增长与异常分析日报

`growth_digest` 独立定时统计 PDF2EPUB 前一完整自然日，由程序计算指标与异常规则、Codex 解读，通过现有私人 Telegram 发送简报和完整 TXT 附件，并更新专用 Notion 报告页。默认北京时间每天 07:00 开始；独立状态、资源限制及送达确认，不需要重启交互 Bot 或主站。

[方案、指标口径、日报和运维说明（Notion）](https://app.notion.com/p/3ff2dbec685c818f8c9fc740011cebcf)

## 新加坡 Agent（可选）

设置 `CODEX_SG_SSH=ubuntu@sg-host` 和 `CODEX_SG_BIN=/absolute/path/to/codex`。运行 Bot 的系统用户需预先验证 SSH 主机指纹并配置免交互登录。远端需已登录 Codex，且存在与本机 `CODEX_CWD` 同名的目录。首次请求通过 SSH 启动远端 app-server，使用远端默认账号。断线后下一次请求重新连接，执行中的任务不会自动重发。

用 `/agent sg` 切换，`/threads sg` 选择历史会话。远端 Context 只显示本次连接收到的用量统计。现有 Telegram 和企业微信授权用户均可使用该主机，执行权限沿用 Bot 的沙盒配置。

如需同时使用新加坡 Antigravity，另设 `ANTIGRAVITY_SG_BIN=/home/ubuntu/.local/bin/agy`。通过 `/agent sg-agy` 切换，`/threads sg-agy` 查看远端历史。模型、会话和额度均通过同一 SSH 目标读取，使用远端 agy 的登录状态。

白名单私聊的快捷菜单和 Agent 按钮支持通过 `TELEGRAM_AGENT_LABEL_LOCAL`、`TELEGRAM_AGENT_LABEL_AGY`、`TELEGRAM_AGENT_LABEL_SG`、`TELEGRAM_AGENT_LABEL_SG_AGY` 设置显示名（例如 `新加坡-codex-demo`）。更换登录账号时同步更新对应显示名并重启。公共菜单只显示区域和类型。命令、回调和历史会话仍使用原标识。
