# CHANGELOG.md

## 2026-10-29 · 第二~五阶段（做完为止批次）

### 新增
- `send_queue.py`：SQLite 待发队列（幂等键 / 指数退避 [5,30,120,600,1800] / 死信 / 面板操作 / 补发中断写回剩余分片 / 过期转死信）。
- `msg_cursor.py`：持久消息游标（sha256 指纹 = 联系人|方向|60s时间窗|内容；claim 原子占坑；7 态状态机）。
- `providers.py`：模型调用统一层（`_post` 可注入离线测试；timeout/network/rate_limit+Retry-After/server/auth/bad_request/empty/refusal/parse 九类错误统一归类）。
- `fixtures/test_phase2.py`：集成测试 37 项（**37/37 通过**）。
- 面板端点：GET `/api/queue`、POST `/api/queue`（pause/resume/cancel/retry/clear_dead）；`/api/status` 新增 lifecycle 快照。

### 修改
- `engine.py`：`_pending_*` JSON 队列 → SendQueue 后端（老 `pending_out.json` 一次性迁移，改名 `.migrated` 保留）；回复流接 msg_cursor（跨重启去重 + 全程状态标记）；**发送硬失败改为入队退避重试**（内容一次定型，不再解除去重重新生成；SQLite 不可用回退旧行为）。
- `main.py`：Lifecycle 接入（启动 fire start_ok；finally 全停止路径 fire user_stop+stop_done）；ctx 挂队列数据源。
- `watchdog.py`：`decide()` 顶部读 lifecycle.json —— user_stop（pid 匹配）永不重启；崩溃现场的 running 态忽略并回退旧判据（避免真崩溃拉不起来）。
- `replier.py`：`_call_ai` 换用 providers（按配置缓存，热重载自动重建）。

### 已修缺陷（测试抓到）
- **lifecycle 粘性从未生效**：is_user_stop 比较 reason 字符串，而 reason 传的是人话原因 → 改显式 `_user_stop` 标志（置位/清零/持久化恢复），单测锁定。
- `Lifecycle.__init__` 不接受 pid（main 传参 TypeError 被吞）→ 加 pid 参数并入快照。
- providers 超时判词漏 "timed out"；msg_cursor.set_status 用 assert（-O 失效）→ 显式 ValueError。

### 验证
- `python fixtures/test_p0_units.py` → 17/17
- `python fixtures/test_phase2.py` → 37/37
- 全部模块 py_compile 通过；真实数据零改动、未发真实消息、config.json 未修改。

### 上线三步（未做，留给验收）
1. `python main.py --no-browser`（dry_run=true）跑一轮，面板看 `/api/queue` 与 lifecycle 状态；
2. 换白名单 1 人演练（dry_run=false、proactive 全关）；
3. 验收通过再逐项开真实功能。

## 2026-10-29 · 第一阶段（安全基线）

### 新增
- `config_check.py`：启动配置硬校验（错误退出码 2；密钥仅显示来源+掩码）。
- `config.schema.json`、`config.example.json`、`wechat_whitelist.example.txt`。
- `install.bat`：一次性依赖安装；`start.bat` 不再自动联网装包。
- `export_diagnostics.py`：脱敏诊断包（实测：包内无密钥原文、联系人打码）。
- `migrate_to_runtime.py`：data→runtime 分层迁移（先备份、只复制、不删；`--dry-run`/`--switch`）。
- `lifecycle.py`：10 态生命周期状态机；user_stop 粘性（stop_done 不覆盖）；持久化 `runtime/lifecycle.json`；`watchdog_may_restart()` 决策接口。
- `fixtures/`：合成消息库 + 演练配置 + 单测 `test_p0_units.py`（17/17 通过）。
- `.gitignore`、`UPGRADE_PLAN.md`、本文件。
- 目录：`runtime/`、`diagnostics/`、`fixtures/`、`backups/`。

### 修改
- `main.py`：load_config 挂接校验；启动硬错误拒绝静默启动（`--skip-config-check` 救急）；热重载坏配置拒绝生效并记事件。
- `start.bat`：移除自动 pip install，缺依赖改为提示运行 install.bat。

### 备份
- 改动前源码：`backups/src_20261029/`（36 文件）。

### 数据
- 未改动任何真实数据库/截图/日志；config.json 未修改。

### 已修缺陷（自测发现）
- lifecycle 初版 `stop_done` 会抹掉 user_stop 事实 → 改为粘性，单测锁定。
- lifecycle 初版 ERROR 态不接受新进程冷启动 → 补 `EV_START_OK` 迁移。
- config_check 相对路径误用 CWD → 改为相对项目根。
