# UPGRADE_PLAN.md —— 微信AI助手 v4 升级实现记录

> 任务书：`升级优化任务书_20261029.md`（同目录）
> 执行原则：先读后改、不大面积重写、每步备份、小步提交、不碰真实数据。

## 一、进度总览

| 阶段 | 状态 | 说明 |
|---|---|---|
| 源码备份 | ✅ 完成 | `backups/src_20261029/`（36 文件 / 740KB，改动前原件） |
| P0-1 目录分层 | ✅ 基础完成 | `runtime/` `diagnostics/` `fixtures/` `backups/` 已建；迁移脚本就绪（**未动 data/**，删除须你确认） |
| P0-2 配置校验与密钥 | ✅ 完成 | `config_check.py` + 启动硬闸 + 热重载拒绝坏配置 + `install.bat` 分离 |
| P0-3 游标/幂等 | ✅ 完成 | `msg_cursor.py`（持久指纹去重）+ 已接入 engine 回复流（跨重启去重 + 状态机） |
| P0-4 SQLite 队列 | ✅ 完成 | `send_queue.py`（幂等/退避/死信/面板操作）+ engine `_pending_*` 换后端（含 JSON 一次性迁移）+ 硬失败入队保留重试 + webui `/api/queue` 端点 |
| P0-5 生命周期状态机 | ✅ 完成 | `lifecycle.py` + 已接入 main.py（启动/finally 全停止路径）+ watchdog `decide()` 顶部 user_stop 检查（pid 匹配 + 只采信 user_stop/收尾态） |
| P1 读取/Provider/面板 | ✅ Provider 完成 | `providers.py`（可注入 `_post`，超时/429/5xx/401/空回复/拒答/JSON 错误统一归类，11 项离线测试）；replier `_call_ai` 已换用；队列面板端点已加 |
| P2 测试体系 | ✅ 完成 | `test_p0_units.py` 17/17 + `test_phase2.py` 37/37（队列语义/迁移/游标/生命周期×看门狗/providers） |
| P3 高风险开关默认关 | ✅ 确认 | dry_run=true、抢前台=false、proactive_reply/chat=false（示例配置逐项核对） |

## 二、第一阶段改动明细（2026-10-29）

### 新增文件
| 文件 | 作用 |
|---|---|
| `config_check.py` | 配置硬校验：端口/超时/频率/队列上限/模式/策略组合；密钥只报**来源+掩码**；独立命令行可跑（退出码 2=有硬错误） |
| `config.schema.json` | config.json 结构定义（编辑器提示 + 外部工具用；运行时以 config_check.py 为准） |
| `config.example.json` | 新部署起点配置：全高风险项默认关、dry_run 默认 true、附中文说明 |
| `wechat_whitelist.example.txt` | 白名单示例模板 |
| `install.bat` | 一次性依赖安装（走 requirements.txt）；装完自校验 import |
| `export_diagnostics.py` | 脱敏诊断包导出（密钥打码/联系人打码/正文剔除，默认不含 db 与截图） |
| `migrate_to_runtime.py` | data→runtime/diagnostics 分层迁移：**先整目录备份、只复制不删除**，`--switch` 才改 db 路径，`--dry-run` 看计划 |
| `lifecycle.py` | 生命周期状态机（10 态 + 迁移表 + user_stop 粘性 + 持久化 + 看门狗决策接口） |
| `fixtures/make_fixtures.py` | 合成 SQLite 消息库 + 演练配置（全虚构数据） |
| `fixtures/test_p0_units.py` | 单元测试 17 项（状态机 + 校验器 + 密钥不泄露），当前 **17/17 通过** |
| `.gitignore` | 真实数据/密钥/截图/日志一律不进 Git |
| `UPGRADE_PLAN.md` / `CHANGELOG.md` | 本文件与变更日志 |

### 修改文件（均为小步、向后兼容）
| 文件 | 改动 |
|---|---|
| `main.py` | ① `load_config()` 挂接校验（警告打印、错误收集到 `cfg['_config_check']`）；② `main()` 启动遇硬错误**退出码 2 拒绝静默启动**（`--skip-config-check` 可救急）；③ 面板热重载遇硬错误**拒绝生效、保留旧配置**并记入 events |
| `start.bat` | 删除"缺依赖就自动 pip install"逻辑，改为提示运行 `install.bat`（启动不再联网） |

### 密钥策略（保持既有，补强）
- 真实密钥只放用户环境变量 `WXAI_API_KEY`（secret.py 既有设计，本次实测生效：`env:WXAI_API_KEY（掩码 sk-a****8a08）`）。
- config.json 明文密钥仍兼容，但启动时打警告并建议迁移。
- 所有输出路径（日志/面板/诊断包）只出现掩码；单测断言"原文不进任何输出"。

### 三种运行模式（使用口径）
| 模式 | 开法 | 行为 |
|---|---|---|
| **安全模式** | `dry_run=true`（默认） | 只发现消息、生成回复、落库、上面板，绝不真发 |
| **演练模式** | `dry_run=false` + 白名单 1 人 + `proactive_*` 全关 | 真发，但只回白名单、无主动行为 |
| **真实模式** | 演练验收通过后逐项打开 | 全功能；急停键 `Ctrl+Alt+Shift+Q` 任何时刻可停 |

## 三、第二~五阶段实施记录（2026-10-29，"做完为止"批次）

### 新增文件
| 文件 | 作用 |
|---|---|
| `send_queue.py` | SQLite 持久化待发队列：幂等键（INSERT OR IGNORE）、指数退避 `[5,30,120,600,1800]`（config.queue.backoff_seconds 可调）、死信队列、pause/resume/cancel/retry_now/clear_dead、requeue_remainder（补发中断写回剩余分片，不计失败）、expire（过期转死信可观察） |
| `msg_cursor.py` | 消息游标：fingerprint=sha256(contact\|direction\|60s时间窗\|content)；claim() 原子占坑；7 态状态机（discovered→generated→queued→sending→sent/failed/dead_letter）；status_of()；跨重启持久 |
| `providers.py` | 模型调用统一层：`_post()` 可注入（离线可测）；错误归类 `[timeout]/[network]/[rate_limit](含 Retry-After 等待)/[server]/[auth](不重试)/[bad_request](不重试)/[empty]/[refusal](不重试)/[parse]`；stat_calls/last_latency 面板可读 |
| `fixtures/test_phase2.py` | 集成测试 37 项（当前 37/37） |

### 修改文件
| 文件 | 改动 |
|---|---|
| `engine.py` | ① `__init__` 建 SendQueue + MsgCursor（失败退回旧行为，不致命）；② `_pending_load` 变一次性 JSON→SQLite 迁移（老文件改名 `.migrated` 保留）；③ `_pending_push/_pending_flush` 换 SendQueue 后端（idle 检查/max_age 过期→死信/中断写回剩余分片语义保持）；④ 回复流接游标：claim 占坑→sent 状态跨重启去重、queued/sent/failed 标记；⑤ **硬失败分支改为入队退避重试**（不再 pop `_seen` 重新生成，SQLite 不可用才回退旧行为） |
| `main.py` | ① Lifecycle 实例（data/lifecycle.json + pid）；② status() 挂 lifecycle 快照；③ finally 统一 fire user_stop+stop_done（面板/stop.bat/热键/Ctrl+C 全覆盖）；④ ctx 挂 queue/queue_get（面板队列端点数据源） |
| `watchdog.py` | `decide()` 顶部加 lifecycle.json 检查：**只采信** user_stop / stopping-stopped 两态（崩溃现场的 running 态忽略，回退旧判据——否则真崩溃永远拉不起来）；pid 匹配才生效 |
| `replier.py` | `_call_ai` 换用 providers.ChatProvider（按 地址/密钥/模型/超时 缓存，热重载自动重建）；补 stat_errors 计数 |
| `webui.py` | GET `/api/queue`（stats+任务列表，不下发明文）；POST `/api/queue`（action=pause/resume/cancel/retry/clear_dead） |
| `send_queue.py` | 补 requeue_remainder / expire 两个方法 |
| `msg_cursor.py` | 补 status_of()；set_status 非法状态改显式 ValueError |

### 测试中发现并修复的真 bug
1. **lifecycle 粘性失效**：`is_user_stop()` 原来比较 `_reason == 'user_stop'`，但 fire 时 reason 传的是人话原因（"面板停止"），永远不等 → 粘性从未生效。改为显式 `_user_stop` 标志（fire(EV_USER_STOP) 置位，仅 EV_START_OK 清零，_load 恢复）。
2. **Lifecycle.__init__ 不接受 pid**：main.py 传参 TypeError（被 try/except 吞掉会导致生命周期静默不可用）→ 签名加 pid 参数并入快照/持久化。
3. **providers 超时误判**："timed out"（带空格）没被识别为 [timeout] → 归一化后匹配。
4. msg_cursor.set_status 用 assert（-O 下会失效）→ 显式 ValueError。

### 遗留说明
- `engine._pending_flush` 每轮仍只在 idle 达标时补发（"绝不打扰"语义不变）；队列任务带退避，用户在电脑前时永不发送。
- 真实消息路径本次**未实测**（任务书铁律：不发真实消息）。上线步骤：先 dry_run 跑一轮看面板 `/api/queue`，再按 §二的三模式口径切换。
- P1 的"读取管线统一 IncomingMessage / p50 p95 耗时"为可选增强，未纳入本轮。

## 四、回滚

- 源码回滚：`backups/src_20261029/` 整目录覆盖回去即可（改动前后文件清单见 CHANGELOG）。
- 数据零改动：本轮未移动、未删除 data/ 任何文件；`migrate_to_runtime.py` 未执行 `--switch`。
- 配置回滚：config.json 本次**未被修改**（只新增了校验读取）。
