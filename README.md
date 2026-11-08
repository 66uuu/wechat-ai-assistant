# 微信 AI 助手（脱敏开源版）

> 一个**本地运行**的微信桌面端自动回复助手：读取聊天消息、调用大模型生成回复、
> 经安全门与发送队列后回写。所有数据留在自己电脑上，不上传任何聊天内容。

⚠️ **本仓库是「程序 + 工作流」快照，已做隐私清洗**：源码、文档中的密钥、
邮箱、手机号、姓名、联系人名单、本机绝对路径、Windows 用户名等均已替换为占位符。
仓库内**不含**任何真实配置、聊天记录、数据库、截图、日志或个人数据。

## 快速开始

1. `pip install -r requirements.txt`
2. 复制 `config.example.json` → `config.json`，按需填写；
   **API 密钥请放环境变量** `WXAI_API_KEY`（次选 `DEEPSEEK_API_KEY` / `OPENAI_API_KEY`），不要写进配置文件。
3. 复制 `wechat_whitelist.example.txt` → `wechat_whitelist.txt`，填入允许自动回复的联系人。
4. 复制 `wechat_style.example.txt` → `wechat_style.txt`，写自己的语气风格。
5. 先保持 `dry_run: true` 演练（只生成回复、绝不真发），验收通过后再改 `false`。
6. 运行 `panel.bat`（总控面板）或 `start.bat` / `stop.bat`。

## 安全设计

- 全局急停热键（默认 `ctrl+alt+shift+q`）；默认不抢前台、不主动发起聊天、不回复陌生人。
- `privacy.forbidden_words` 可配置隐私关键词，命中即拦截；`never_admit_identity` 防止 AI 自报身份。
- 频控：每小时/每天回复上限、最小间隔、静默时段、去重窗口。
- 密钥不落盘：由环境变量读取，面板只显示掩码。

## 工作流与文档

`使用说明.md` 是完整的使用与排障手册；`CHANGELOG.md`、`UPGRADE_PLAN.md`
记录版本演进与升级计划。核心模块：`wechat.py`（桌面自动化与读消息）、
`wxdb.py`（本地数据库读取）、`engine.py`（主循环）、`replier.py`（回复生成）、
`safety.py`（安全门）、`send_queue.py`（发送队列）、`watchdog.py`（看门狗）、
`webui.py` / `panel.bat`（控制面板）、`secret.py`（密钥读取）。

> 开发过程中的「实测记录 / 调试日志 / 升级任务书」类文档，因含真实会话与调试数据，
> **未纳入本公开仓库**；这里只保留程序、配置模板与使用文档。

## 占位符说明

源码/文档中可能出现的占位符：`<REDACTED_API_KEY>`、`<REDACTED_TOKEN>`、
`<REDACTED_SECRET>`、`<REDACTED_EMAIL>`、`<REDACTED_PHONE>`、`<PRIVATE_INFO>`、
`<CONTACT>`、`<AUTHOR_NAME>`、`<PROJECT_ROOT>`、`<USER_DATA_DIR>`、
`<WIN_USER>`、`<USER_HOME>` 等。它们仅表示「此处原为私有信息」，
按自己环境替换即可，**不要把这些字面量当配置值使用**。

## 免责声明

本项目通过桌面自动化方式操作微信客户端，**仅用于你自己账号内的效率辅助**。
使用前请确认符合微信软件许可与当地法律法规；自动化操作可能导致账号风险，作者不承担由此产生的后果。
请勿用于群发、骚扰、绕过反作弊或任何未授权场景。

## 许可

未附带 LICENSE，默认「保留所有权利」。如需开源使用请自行补充许可证。
