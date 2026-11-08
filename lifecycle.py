# -*- coding: utf-8 -*-
"""lifecycle.py —— 主程序生命周期状态机（升级任务书 P0-5）

为什么有这个文件
----------------
2026-10-26 之前的历史事故："用户主动停止后看门狗继续判断不可用、
把程序又拉起来"。根因是散落在各处的布尔标记（stop 文件、clean_exit
标记、看门狗心跳）没有统一语义 —— 谁先谁后、谁能覆盖谁，全靠默契。

本模块把全部运行状态收进**一个显式状态机**：

    starting → running ⇄ paused
                 ⇅          ⇅
           user_active   wx_unavailable
                 ⇅          ⇅
              locked    draining
                 └────┬─────┘
                stopping → stopped
    任意状态 → error（可恢复回 running 或落到 stopping）

铁律（任务书 P0-5）
--------------------
  1. user_stop 事件一旦写入，watchdog 绝不允许再重启
     （is_user_stop() 是看门狗判断的唯一依据）。
  2. 崩溃 / 卡死 / 端口无响应 / 依赖失败 是四种不同 reason，
     分别记录，不允许混成一个"挂了"。
  3. 状态迁移只走 allow 表；非法迁移抛 LifecycleError，
     静默乱跳等于没有状态机。
  4. 线程安全：所有后台线程都从这里读写状态。
  5. 持久化：状态 + 最近事件落 runtime/lifecycle.json（无 runtime/ 时退回 data/），
     看门狗（独立进程）读这份文件来决定是否重启。

本模块只做状态与事件，不碰微信、不碰网络，可以脱离项目单测。
"""

import os
import json
import time
import threading

# ---- 状态集合（任务书 P0-5 原文枚举） ----
STARTING = 'starting'
RUNNING = 'running'
PAUSED = 'paused'
USER_ACTIVE = 'user_active'
LOCKED = 'locked'
WX_UNAVAILABLE = 'wx_unavailable'
DRAINING = 'draining'
STOPPING = 'stopping'
STOPPED = 'stopped'
ERROR = 'error'
STATES = (STARTING, RUNNING, PAUSED, USER_ACTIVE, LOCKED,
          WX_UNAVAILABLE, DRAINING, STOPPING, STOPPED, ERROR)

# ---- 事件（触发迁移的动因；reason 也从这里取值） ----
EV_START_OK = 'start_ok'                # 初始化成功 → running
EV_PAUSE = 'pause'                      # 面板/热键暂停
EV_RESUME = 'resume'
EV_USER_BUSY = 'user_busy'              # 检测到用户在操作（idle_threshold 内有输入）
EV_USER_IDLE = 'user_idle'              # 用户离开了
EV_LOCK = 'lock'                        # Windows 锁屏
EV_UNLOCK = 'unlock'
EV_WX_DOWN = 'wx_down'                  # 微信隐藏/找不到窗口/读库失败
EV_WX_BACK = 'wx_back'
EV_DRAIN = 'drain'                      # 停止前把队列发完
EV_USER_STOP = 'user_stop'              # ★ 用户主动停止：面板/热键/stop.bat/Ctrl+C
EV_CRASH = 'crash'                      # 原生崩溃 / 未捕获异常
EV_HANG = 'hang'                        # 心跳超时 / 主循环卡死
EV_PORT_DEAD = 'port_dead'              # 面板端口无响应
EV_DEP_FAIL = 'dep_fail'                # 依赖缺失/损坏
EV_RECOVER = 'recover'                  # 从 error 恢复
EV_STOP_DONE = 'stop_done'

# 允许的迁移表：state -> {event: next_state}
_ALLOW = {
    STARTING: {EV_START_OK: RUNNING, EV_USER_STOP: STOPPING,
               EV_CRASH: ERROR, EV_DEP_FAIL: ERROR},
    RUNNING: {EV_PAUSE: PAUSED, EV_USER_BUSY: USER_ACTIVE,
              EV_LOCK: LOCKED, EV_WX_DOWN: WX_UNAVAILABLE,
              EV_DRAIN: DRAINING, EV_USER_STOP: STOPPING,
              EV_CRASH: ERROR, EV_HANG: ERROR, EV_PORT_DEAD: ERROR},
    PAUSED: {EV_RESUME: RUNNING, EV_USER_STOP: STOPPING,
             EV_LOCK: LOCKED, EV_CRASH: ERROR},
    USER_ACTIVE: {EV_USER_IDLE: RUNNING, EV_PAUSE: PAUSED,
                  EV_USER_STOP: STOPPING, EV_LOCK: LOCKED},
    LOCKED: {EV_UNLOCK: RUNNING, EV_USER_STOP: STOPPING, EV_CRASH: ERROR},
    WX_UNAVAILABLE: {EV_WX_BACK: RUNNING, EV_USER_STOP: STOPPING,
                     EV_CRASH: ERROR, EV_HANG: ERROR},
    DRAINING: {EV_STOP_DONE: STOPPING, EV_RESUME: RUNNING,
               EV_USER_STOP: STOPPING, EV_CRASH: ERROR},
    STOPPING: {EV_STOP_DONE: STOPPED},
    STOPPED: {EV_START_OK: RUNNING},                      # 重新启动
    ERROR: {EV_RECOVER: RUNNING, EV_START_OK: RUNNING,    # ★ 新进程冷启动也算恢复
            EV_USER_STOP: STOPPING, EV_STOP_DONE: STOPPED},
}

# 崩溃类 reason（看门狗据此决定"可恢复重启"），与 user_stop 严格区分
CRASH_REASONS = (EV_CRASH, EV_HANG, EV_PORT_DEAD, EV_DEP_FAIL)


class LifecycleError(Exception):
    """非法状态迁移。静默乱跳等于没有状态机 —— 宁可炸出来。"""


class Lifecycle:
    """线程安全的生命周期状态机（带持久化）。"""

    def __init__(self, state_file=None, on_change=None, max_events=200,
                 pid=None):
        self._lock = threading.RLock()
        self._state = STARTING
        self._reason = ''
        self._since = time.time()
        self._pid = pid              # 记录"这份状态属于哪个进程"（看门狗比对用）
        # ★ user_stop 粘性标志（2026-10-29 修复）：以前靠
        #   `_reason == EV_USER_STOP` 判断，但 fire 时 reason 传的是
        #   **人话原因**（"面板停止"之类），永远不等于事件名 ——
        #   等于粘性从未生效。改成显式标志：fire(EV_USER_STOP) 置位，
        #   只有 EV_START_OK（新一轮启动）才清零。
        self._user_stop = False
        self._events = []                      # [(ts, event, from, to, reason)]
        self._max_events = max_events
        self._on_change = on_change            # 变更回调（面板/日志用）
        self._file = state_file
        self._load()

    # ------------------------------------------------------- 查询

    @property
    def state(self):
        with self._lock:
            return self._state

    @property
    def reason(self):
        with self._lock:
            return self._reason

    @property
    def since(self):
        with self._lock:
            return self._since

    def is_user_stop(self):
        """★ 看门狗唯一可信的"用户主动停止"判据（粘性，见 __init__ 注释）。"""
        with self._lock:
            return self._user_stop

    def is_crash(self):
        with self._lock:
            return self._reason in CRASH_REASONS

    def is_busy_state(self):
        with self._lock:
            return self._state in (USER_ACTIVE, LOCKED)

    def snapshot(self):
        """给面板/看门狗的完整快照。"""
        with self._lock:
            return {
                'state': self._state,
                'reason': self._reason,
                'since': self._since,
                'since_str': time.strftime('%H:%M:%S', time.localtime(self._since)),
                'pid': self._pid,
                'user_stop': self._user_stop,
                'crash': self._reason in CRASH_REASONS,
                'events': list(self._events[-10:]),
            }

    # ------------------------------------------------------- 迁移

    def fire(self, event, reason=''):
        """发一个事件；按迁移表转到新状态。非法迁移抛 LifecycleError。"""
        with self._lock:
            cur = self._state
            table = _ALLOW.get(cur, {})
            if event not in table:
                raise LifecycleError(
                    '非法迁移：状态 %r 不接受事件 %r（reason=%r）' % (cur, event, reason))
            new = table[event]
            old_reason = self._reason
            self._events.append((round(time.time(), 3), event, cur, new, reason))
            if len(self._events) > self._max_events:
                self._events = self._events[-self._max_events:]
            self._state = new
            self._reason = reason or event
            # ★ user_stop 粘性标志：置位后除"新一轮启动"外不许被清除
            if event == EV_USER_STOP:
                self._user_stop = True
            elif event == EV_START_OK:
                self._user_stop = False
            self._since = time.time()
            cb, snap = self._on_change, self.snapshot()
        if cb:
            try:
                cb(snap)
            except Exception:
                pass
        self._save()
        return new

    def can_fire(self, event):
        with self._lock:
            return event in _ALLOW.get(self._state, {})

    # ------------------------------------------------------- 持久化

    def _load(self):
        """重启后读回状态：已停止/用户停止过的事实不能因为重启被抹掉。"""
        if not self._file or not os.path.exists(self._file):
            return
        try:
            with open(self._file, encoding='utf-8') as f:
                d = json.load(f)
            st = d.get('state')
            if st in STATES:
                self._state = st
            self._reason = str(d.get('reason') or '')
            self._since = float(d.get('since') or time.time())
            if d.get('pid') is not None and self._pid is None:
                self._pid = d.get('pid')   # 恢复"这份状态属于哪个进程"
            self._user_stop = bool(d.get('user_stop'))   # 粘性事实恢复
            self._events = list(d.get('events') or [])[-self._max_events:]
        except Exception:
            pass

    def _save(self):
        if not self._file:
            return
        try:
            os.makedirs(os.path.dirname(self._file) or '.', exist_ok=True)
            tmp = self._file + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.snapshot(), f, ensure_ascii=False, indent=1)
            os.replace(tmp, self._file)
        except Exception:
            pass

    # ------------------------------------------------------- 看门狗辅助

    def watchdog_may_restart(self, cur_pid=None):
        """看门狗决策入口：只有【非用户停止】的死亡才允许拉起。

        返回 (bool, 人话理由)。规则：
          * cur_pid 与记录的 pid 不一致 → 陈旧记录，放行（按无记录处理）
          * reason == user_stop（且 pid 匹配）→ 永不重启（任务书铁律 1）
          * state in (STOPPING,STOPPED,starting) → 不重启（流程在走/刚起步）
          * state == ERROR 且 reason 属崩溃类 → 重启（走看门狗自己的退避表）
          * state == running 但心跳超时 → 由看门狗的 hang 检测另行 fire(EV_HANG)
        """
        with self._lock:
            # ★ pid 比对（与 clean_exit 的 pid 判据同一思想）：
            #   lifecycle.json 里记的是"哪个进程写下的这份状态"。
            #   看门狗现在盯着的是另一个 pid → 这是上一次运行留下的陈旧记录，
            #   不能拿它否决本轮重启（否则真崩了反而拉不起来）。
            if cur_pid is not None and self._pid is not None \
                    and str(cur_pid) != str(self._pid):
                return True, ('lifecycle 记录属于 pid=%s，当前关注 pid=%s'
                              ' → 陈旧记录，放行'
                              % (self._pid, cur_pid))
            if self._user_stop:
                return False, '用户主动停止（user_stop），看门狗不得重启'
            if self._state in (STOPPING, STOPPED):
                return False, '程序正在正常停止流程（%s）' % self._state
            if self._state == ERROR and self._reason in CRASH_REASONS:
                return True, '异常退出（%s），按退避策略恢复' % self._reason
            return False, '状态 %s / reason %s —— 不满足重启条件' % (self._state, self._reason)
