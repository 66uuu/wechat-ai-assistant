# -*- coding: utf-8 -*-
"""
watchdog.py —— 独立看门狗：主程序没了 / 卡住了就自动拉起来，并把死因记下来。

═══════════════════════════════════════════════════════════════════════
为什么需要它（2026-09-29 用户报障）
═══════════════════════════════════════════════════════════════════════

需求说明：
    "网页总是忽然回复完两条消息之后，就说这个程序因为某些原因退出去了……
     每次都要退出去重新打开才能用，很神经病。"

他真正受不了的不是"程序偶尔出问题"，而是 **"还要我自己退出去重新进来"**。
所以这个脚本干的事就一件：**程序没了/卡了，自动把它拉回来，用户不用管。**

═══════════════════════════════════════════════════════════════════════
★ 为什么必须是**独立进程**
═══════════════════════════════════════════════════════════════════════

主程序被 TerminateProcess 强杀时**什么都不执行** —— 不跑 finally、
不触发 SetConsoleCtrlHandler、不写数据库。所以：

    只有另一个进程，才能在它死后记录下"它是什么时候、以什么状态没的"。

顺带说：本程序的单实例锁是 Windows 命名 Mutex，**进程一死内核立刻释放**，
所以"被强杀"之后新实例马上就能起来 —— 数据库里就留下
"有 start 事件、没有对应 stop 事件"的痕迹。09-22 / 09-24 / 09-29
三天里这种痕迹共 30 次。这个脚本就是来兜住这类情况的。

═══════════════════════════════════════════════════════════════════════
工作循环
═══════════════════════════════════════════════════════════════════════

每 interval 秒（默认 2s）：
  1. 探 http://127.0.0.1:<port>/api/status（★ 绕过代理，3s 超时）
  2. 成功 → 记下 last_alive，失败计数清零
  3. 失败 → 失败计数 +1；到阈值（默认 6 次 ≈ 12s）判定"不可用"
  4. **先取证**（这是本脚本最重要的产出）：
       · 主程序进程还在不在（在 = 卡死；不在 = 死了）
       · data/exit.log 最后一条（主程序自己写的死因）
       · data/crash.log 有没有新内容（原生崩溃）
       · status.json 的最后心跳、uptime
     全部写进 data/watchdog.log
  5. 进程还在但没响应 → 判定卡死 → 强杀
  6. 重启主程序
  7. **如果是"干净退出"（用户主动停止）→ 不重启，看门狗自己退出**

═══════════════════════════════════════════════════════════════════════
★ 三条安全阀（防止"看门狗"变成新的麻烦）
═══════════════════════════════════════════════════════════════════════

  ① **干净退出识别**：主程序主动停止时会写 data/clean_exit。
     看门狗看到它就不重启 —— 绝不跟用户对着干。
     （用户关黑窗口也算干净退出，见 safety.install_console_handler）

  ② **退避阶梯**：连续重启的等待时间 30s → 60s → 120s → 300s，
     不会变成"1 秒重启一次"的疯狗。

  ③ **每小时上限**：默认 1 小时最多重启 5 次。超了就**停下来写日志**
     并退出 —— 那说明主程序起不来了（缺依赖、配置错），
     再重启也没用，只会掩盖真正的问题。

运行方式：由 main.py 自动拉起（ensure_watchdog），也可手动
    python watchdog.py
停止方式：主程序正常停止时它会自己退出；
          要强停就删 data/watchdog_off 不存在时……直接结束它的进程即可，
          或者把 config.json 里 watchdog.enabled 改成 false。
"""

import ctypes
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from safety import (SingleInstance, kernel32, clean_exit_mtime,   # noqa: E402
                    read_clean_exit, clear_clean_exit,
                    clean_exit_path, exit_log_path, crash_log_path,
                    spawn_detached)

DATA = os.path.join(HERE, 'data')
STATUS_FILE = os.path.join(DATA, 'status.json')
WD_LOG = os.path.join(DATA, 'watchdog.log')
WD_STATE = os.path.join(DATA, 'watchdog.json')
CFG_FILE = os.path.join(HERE, 'config.json')

# ★ 注意：exit.log / crash.log / clean_exit 的路径**不在这里定义**，
#   一律通过 safety 的 getter 问（见 safety.exit_log_path 的注释）——
#   两边各写一份常量的话，改了一处忘了另一处，取证会静默失效。

PORT_HINT = 8765
PORT_SCAN = 12
# ★ 兜底扫描时的单端口超时。本机防火墙对未监听端口**静默丢包**，
#   所以超时值直接决定"扫一遍要多久"：12 × 0.35s ≈ 4 秒（可接受）。
#   正常路径（status.json 里有端口）根本不会用到它。
FAST_TIMEOUT = 0.35

# ★★★ 必须绕过代理 ★★★
# 本机环境变量里有 http_proxy / https_proxy（agent 沙箱设的），
# urllib 默认会读它们，于是"探本地面板"的请求被发给那个代理 →
# 代理不认识 127.0.0.1:8765 → 探测失败 → 看门狗误判"程序死了"。
# （这个坑在 _open_panel.py 里已经踩过一次，这里同样要绕。）
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULTS = {
    'enabled': True,
    'interval': 2.0,             # 探测间隔（秒）
    'fail_threshold': 6,         # 连续失败几次算"不可用"
    # ★ 单次探测超时。别设大：本机防火墙对未监听端口**静默丢包**，
    #   超时值就等于"探一个死端口要多久"。健康的面板响应是 15~20ms，
    #   1.2 秒已经是它的 60 倍，足够宽裕。
    #   （实测教训：原来设 3.0 秒 + 无脑扫 12 个端口，
    #     单轮要 36 秒，6 轮下来"12 秒判定"变成 2.5 分钟。）
    'probe_timeout': 1.2,
    'max_restarts_per_hour': 5,  # 每小时重启上限（超过就停手）
    # ★ 首次只等 5 秒：第一次失败多半是偶发的，让用户尽快恢复。
    #   真正防重启风暴靠后面的阶梯 + 每小时上限。
    'restart_backoff': [5, 30, 60, 120, 300],   # 连续重启的等待阶梯（秒）
    'kill_stuck': True,          # 进程还在但没响应时，是否强杀
}


def _load_cfg():
    cfg = dict(DEFAULTS)
    try:
        with open(CFG_FILE, encoding='utf-8') as f:
            raw = json.load(f)
        w = raw.get('watchdog') or {}
        for k in DEFAULTS:
            if k in w and w[k] is not None:
                cfg[k] = w[k]
    except Exception:
        pass
    return cfg


class Watchdog:
    def __init__(self, cfg):
        self.cfg = cfg
        self.port = PORT_HINT
        self.consec_fail = 0
        self.last_alive = 0.0        # 上次探测成功的时刻
        self.last_uptime = None
        # ★ 看门狗**亲眼看到**的主程序 pid（2026-09-29 加）。
        #   为什么不能只靠 status.json：那是磁盘文件，可能被外部删掉/写坏。
        #   判定"clean_exit 标记是不是本次运行留下的"要用它兜底
        #   （见 decide() 里关于"用 pid 而不是时间"的那段说明）。
        self.last_known_pid = None
        self.first_fail_at = 0.0     # ★ 本轮"第一次探测失败"的时刻
        self.round_cost = 0.0        # ★ 上一轮探测实际花了多久（自我诊断用）
        self.streak = 0              # 连续重启次数（用于退避）
        self.restarts = []           # 重启时刻列表（用于每小时上限）
        self.total_restarts = 0
        self.last_reason = ''

    # ---------------------------------------------------------------- 日志
    def log(self, msg):
        line = '%s | pid=%s | %s' % (time.strftime('%Y-%m-%d %H:%M:%S'),
                                     os.getpid(), msg)
        try:
            print(line, flush=True)
        except Exception:
            pass
        try:
            os.makedirs(DATA, exist_ok=True)
            if os.path.exists(WD_LOG) and os.path.getsize(WD_LOG) > 512 * 1024:
                bak = WD_LOG + '.1'
                try:
                    if os.path.exists(bak):
                        os.remove(bak)
                    os.replace(WD_LOG, bak)
                except Exception:
                    pass
            with open(WD_LOG, 'a', encoding='utf-8', errors='replace') as f:
                f.write(line + '\n')
        except Exception:
            pass

    def write_state(self, state='running'):
        """给面板和 main.py 看的心跳文件。"""
        try:
            os.makedirs(DATA, exist_ok=True)
            data = {
                'pid': os.getpid(),
                'state': state,
                'port': self.port,
                'last_alive': self.last_alive,
                'last_uptime_s': self.last_uptime,
                'consec_fail': self.consec_fail,
                'total_restarts': self.total_restarts,
                'last_reason': self.last_reason,
                '_updated': time.time(),
                '_updated_str': time.strftime('%Y-%m-%d %H:%M:%S'),
            }
            tmp = WD_STATE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, WD_STATE)
        except Exception:
            pass

    # ---------------------------------------------------------------- 探测
    def probe(self, port, timeout=None):
        url = 'http://127.0.0.1:%d/api/status' % int(port)
        try:
            to = float(timeout if timeout is not None
                       else self.cfg['probe_timeout'])
            with _NO_PROXY.open(url, timeout=to) as r:
                if r.status != 200:
                    return None
                return json.loads(r.read().decode('utf-8'))
        except Exception:
            return None

    def find_port(self):
        """找面板端口。返回 (port, status) 或 (None, None)。

        ★★ 为什么不能无脑扫一段端口（2026-09-29 实测踩到）★★

        本机防火墙对**未监听端口是静默丢包**（不回 RST），所以每一次
        connect 都要硬等满超时。原来的实现是"status.json 探不通就扫
        8765~8776"，于是：
            12 个端口 × probe_timeout(3s) = **单次 find_port 要 36 秒**
        而"判定不可用"要连续 6 次 → **检测一次要 2.5 分钟**，
        跟配置上写的"12 秒"完全不是一回事。
        （实测日志：16:30:06 启动 → 16:32:43 才判定。）

        现在的顺序：
          1) 上次成功过的端口 —— 直接探它（程序换端口是极罕见事件）
          2) status.json 里的真实端口 —— 毫秒级
             ★ 如果这个端口探不通、而且里面记的 pid 已经不在，
               那就**直接认定程序没了**，不再扫描（省掉几十秒）
          3) 真的需要兜底时才扫，而且用**很短的超时**
        """
        # 1) 上次成功的端口
        if self.port and self.port != PORT_HINT:
            st = self.probe(self.port)
            if st is not None:
                return self.port, st

        # 2) status.json 里的真实端口
        sj = {}
        try:
            with open(STATUS_FILE, encoding='utf-8') as f:
                sj = json.load(f) or {}
        except Exception:
            sj = {}
        p = sj.get('web_port')
        if p:
            st = self.probe(int(p))
            if st is not None:
                return int(p), st
            pid = sj.get('pid')
            if pid and not self.pid_alive(pid):
                # 端口不通 + 进程已不在 = 程序确实没了。
                # 不要再扫（那要几十秒），直接返回"找不到"，
                # 让判定循环按配置的节奏快速推进。
                return None, None

        # 3) 兜底扫描：短超时
        for p2 in range(PORT_HINT, PORT_HINT + PORT_SCAN):
            st = self.probe(p2, timeout=FAST_TIMEOUT)
            if st is not None:
                return p2, st
        return None, None

    @staticmethod
    def pid_alive(pid):
        """进程还活着吗（Windows，不依赖 psutil）。"""
        try:
            pid = int(pid)
            if pid <= 0:
                return False
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = kernel32.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == 259      # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(h)
        except Exception:
            return False

    # ---------------------------------------------------------------- 取证
    def take_evidence(self, why):
        """★ 这是看门狗最值钱的产出：把"它是什么时候、怎么没的"记下来。"""
        ev = []
        ev.append('===== 判定不可用：%s =====' % why)
        # ★ 把探测参数和"上一轮实际耗时"也记下来。
        #   为什么：判定慢的时候，光看"连续 6 次失败"是查不出原因的 ——
        #   真正的原因是"每轮花了 36 秒"（端口被静默丢包，白等满超时）。
        #   有了这一行，下次再慢一眼就能看出来。
        ev.append('  探测参数：间隔 %.1fs / 单次超时 %.1fs / 阈值 %d 次'
                  '（上一轮实际耗时 %.1fs）'
                  % (self.cfg['interval'], self.cfg['probe_timeout'],
                     self.cfg['fail_threshold'], self.round_cost))

        # 1) 进程还在吗 —— 在 = 卡死，不在 = 死了。两种结论完全不同
        try:
            with open(STATUS_FILE, encoding='utf-8') as f:
                sj = json.load(f)
        except Exception:
            sj = {}
        pid = sj.get('pid')
        alive = self.pid_alive(pid) if pid else False
        ev.append('  主程序 pid=%s  进程存活=%s  → %s'
                  % (pid, alive, '★卡死（进程在但界面没响应）' if alive
                     else '★已消失（进程没了）'))
        if alive:
            # ★ 进程还在时，把它到底是什么程序也记下来（2026-09-29 加）。
            #   取证里没有这一条的话，万一真杀错了，事后完全看不出原因。
            _img = self.proc_image_path(pid)
            ev.append('  该 pid 的可执行文件：%s  → %s'
                      % (_img or '（查不到）',
                         {True: '是 python，判定卡死可信',
                          False: '★不是 python！多半是 pid 被复用，不杀',
                          None: '查不到类型，按 python 处理'}[
                              self.is_python_process(pid)]))
        ev.append('  status.json 最后心跳：%s  uptime=%ss  state=%s'
                  % (sj.get('_updated_str'), sj.get('uptime_s'),
                     sj.get('state')))
        if self.last_alive:
            ev.append('  看门狗最后一次探测成功：%s（%.1f 秒前）'
                      % (time.strftime('%Y-%m-%d %H:%M:%S',
                                       time.localtime(self.last_alive)),
                         time.time() - self.last_alive))

        # 2) 主程序自己写的死因（黑匣子）
        try:
            with open(exit_log_path(), encoding='utf-8', errors='replace') as f:
                tail = f.readlines()[-3:]
            ev.append('  exit.log 最后 %d 行：' % len(tail))
            for ln in tail:
                ev.append('      ' + ln.rstrip()[:300])
        except Exception:
            ev.append('  exit.log：不存在（说明没走自己的退出流程 '
                      '→ 被强杀 / 崩溃 / 被 job object 收走）')

        # 3) 原生崩溃
        try:
            sz = os.path.getsize(crash_log_path())
            mt = time.strftime('%Y-%m-%d %H:%M:%S',
                               time.localtime(os.path.getmtime(crash_log_path())))
            if sz > 0:
                ev.append('  ★ crash.log 有 %d 字节（原生崩溃！最后写入 %s）'
                          % (sz, mt))
                try:
                    with open(crash_log_path(), encoding='utf-8', errors='replace') as f:
                        for ln in f.readlines()[-12:]:
                            ev.append('      ' + ln.rstrip()[:300])
                except Exception:
                    pass
            else:
                ev.append('  crash.log 为空 → 不是原生崩溃')
        except Exception:
            ev.append('  crash.log：不存在')

        # 4) 干净退出标记（正常路径不会走到这里，但留个证据）
        cm, ce_pid, _ce_text = read_clean_exit()
        ev.append('  clean_exit 标记：%s'
                  % (('%s（pid=%s）'
                      % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(cm)),
                         ce_pid))
                     if cm else '无'))

        for ln in ev:
            self.log(ln)

    # ---------------------------------------------------------------- 动作
    def proc_image_path(self, pid):
        """取某个进程的可执行文件完整路径（拿不到就返回 None）。

        ★ 为什么需要（2026-09-29 自查发现的隐患 —— 还没真的发生，但必须堵）：

          `kill_pid()` 是**无条件**的 `TerminateProcess`：只要 OpenProcess
          成功就杀。而"判定卡死"依据的是 status.json 里记的那个 pid 还活着。
          status.json 是**磁盘上的历史数据**，主程序崩溃后它不会被清掉。
          于是存在这条链路：

              主程序崩溃 → status.json 里还写着 pid=1234
              → Windows 把 pid 1234 复用给了别的进程（浏览器 / 编辑器 / …）
              → 看门狗探测失败 + 看到"1234 还活着"
              → 判定卡死 → kill_pid(1234) → **杀错了人**

          pid 复用的窗口很短，但看门狗是 7×24 常驻的，迟早会撞上。
          杀错用户的浏览器/编辑器，比"程序没被自动拉回来"严重得多。
        """
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                     False, int(pid))
            if not h:
                return None
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(1024)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf,
                                                       ctypes.byref(size)):
                    return buf.value or None
                return None
            finally:
                kernel32.CloseHandle(h)
        except Exception:
            return None

    def is_python_process(self, pid):
        """这个 pid 现在还是不是一个 python 解释器？

        返回 True / False / None（查不到 → None，表示"不知道"）。

        ★ 故意**只判断"是不是 python"，不要求路径和看门狗自己的完全一致**：
          start.bat 里可能写死了另一个 python 路径。如果要求路径完全一致，
          真正的卡死进程反而会"不敢杀" —— 那就变成"卡死了永远恢复不了"，
          比误杀更糟。这里的目标只是排除掉"明显不相干的程序"。
        """
        p = self.proc_image_path(pid)
        if not p:
            return None
        return os.path.basename(p).lower() in ('python.exe', 'pythonw.exe')

    def kill_pid(self, pid):
        try:
            PROCESS_TERMINATE = 0x0001
            h = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
            if not h:
                return False
            try:
                ok = kernel32.TerminateProcess(h, 1)
                return bool(ok)
            finally:
                kernel32.CloseHandle(h)
        except Exception:
            return False

    def spawn_main(self):
        """拉起主程序。

        ★ 两个关键点：
          1) 清掉 **回环地址的代理环境变量**。本机环境里有
             http_proxy=http://127.0.0.1:62127（某个本地工具设的）。
             主程序调 DeepSeek 用的是 requests，它默认读这两个变量 ——
             一旦那个本地代理不在了，所有请求立刻失败，
             表现为 `send_failed | 未知原因`。
             长驻后台进程继承"别人工具的本地代理"几乎总是错的，
             所以只对 **回环地址** 的代理做剔除（公司/公网代理不动）。
          2) CREATE_NEW_CONSOLE：让重启后的程序有自己的黑窗口，
             用户能看见日志，也能像平时一样关掉它来停止。
        """
        env = dict(os.environ)
        for k in ('http_proxy', 'https_proxy', 'all_proxy',
                  'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
            v = (env.get(k) or '').strip().lower()
            if v.startswith('http://127.') or v.startswith('http://localhost') \
                    or v.startswith('https://127.') or v.startswith('https://localhost'):
                env.pop(k, None)

        exe = sys.executable
        # 不用 pythonw.exe：它没有控制台，日志会彻底消失
        if os.path.basename(exe).lower() == 'pythonw.exe':
            cand = os.path.join(os.path.dirname(exe), 'python.exe')
            if os.path.exists(cand):
                exe = cand

        # ★ 用 safety.spawn_detached（带 CREATE_BREAKAWAY_FROM_JOB）。
        #   主程序是它的"看护对象"，必须真的独立：只用 DETACHED_PROCESS 的话，
        #   如果本看门狗自己也在某个 job object 里，那个 job 被回收时
        #   会把新起的主程序一起带走 —— 那自动重启就白做了。
        #
        # ★ new_console=False（2026-09-29 改）：**别再给用户弹黑窗口**。
        #   实测撞到过：用户双击图标 → 弹出黑窗口 → 他点掉右上角的 × →
        #   而那个窗口是程序的宿主，关掉它 = 杀掉程序（Windows 行为）。
        #   看门狗本意是"把程序救回来"，如果顺手又塞给用户一个可以
        #   "一键杀掉程序"的窗口，那这个功能就是自相矛盾的。
        #   输出写到 data/console.log（和 _open_panel.py 用同一个文件，
        #   这样不管是谁拉起来的，日志都在同一处，排查时不用找）。
        ok = spawn_detached(
            [exe, os.path.join(HERE, 'main.py'), '--no-browser'],
            cwd=HERE, env=env, new_console=False,
            stdout_path=os.path.join(DATA, 'console.log'))
        if not ok:
            self.log('  ★ 重启失败：CreateProcess 被系统拒绝')
        return ok

    def backoff_for(self, n):
        """第 n 次连续重启之前要等多少秒。

        ★ 这里以前是：
              ladder = cfg['restart_backoff'] or DEFAULTS['restart_backoff']
              if not ladder:
                  return 30.0          # ← 永远到不了
          两个毛病：
          1) 上面那句 `or` 已经保证 ladder 非空，所以 `if not ladder` 是**死代码**，
             任何测试都覆盖不到它 —— 但看起来像"有兜底"，会让人误以为安全。
          2) 那个硬编码的 30.0 和 DEFAULTS 的首档（后来改成了 5 秒）**是两份数**，
             一旦 DEFAULTS 变了这里不会跟着变，就会出现"配置说 5 秒、实际等 30 秒"
             这种对不上的情况 —— 同一个坑（常量写两份）本文件已经踩过一次。
        现在：唯一的来源就是 DEFAULTS，逐级兜底，永不硬编码重复。
        """
        ladder = [float(x) for x in
                  (self.cfg.get('restart_backoff')
                   or DEFAULTS['restart_backoff'] or [5.0])]
        return ladder[min(max(0, n - 1), len(ladder) - 1)]

    def restarts_last_hour(self):
        cut = time.time() - 3600
        self.restarts = [t for t in self.restarts if t >= cut]
        return len(self.restarts)

    # ---------------------------------------------------------------- 判定
    def status_pid(self):
        """从 status.json 读主程序 pid（读不到返回 None）。"""
        try:
            with open(STATUS_FILE, encoding='utf-8') as f:
                return (json.load(f) or {}).get('pid')
        except Exception:
            return None

    def decide(self, why):
        """判定"不可用"之后该干什么。返回 (action, detail)。

        action 取值：
            'stop-user'         用户主动停止 → 别重启，自己也退出
            'kill-then-restart' 卡死（进程还在但没响应）→ 先杀再重启
            'wait'              配置为不杀卡死进程，只等它自己恢复
            'give-up'           重启太频繁 → 停手（别让重启掩盖真问题）
            'restart'           正常重启

        ★ 抽成独立方法是为了**可测**：run() 里那一大坨分支在测试里根本跑不起来，
          而这里每一条规则都对应一个真实会咬人的场景。
        """
        # ⓪ 生命周期状态机（2026-10-29，P0-1）：user_stop 是**粘性**的，
        #    只要 data/lifecycle.json 说"最后停下的方式是用户主动停"，
        #    就绝不重启 —— 这条检查放在 clean_exit 之前：
        #    clean_exit 标记文件可能被清理、竞态，而 lifecycle.json 由
        #    主程序 finally 里显式写入并持久化，是更权威的判据。
        #    ★ 只采信两种情形：user_stop、stopping/stopped（正在收尾）。
        #      进程崩溃时 finally 跑不到，lifecycle.json 会停在 running 态
        #      —— 那是陈旧快照，必须忽略并回退旧判据（clean_exit + pid），
        #      否则真崩溃反而永远拉不起来。
        try:
            import lifecycle as _lcmod
            _lc_file = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                'data', 'lifecycle.json')
            if os.path.exists(_lc_file):
                _snap = _lcmod.Lifecycle(_lc_file).snapshot()
                _cur = str(self.status_pid() or self.last_known_pid or '')
                _own = (_snap.get('pid') is not None
                        and _cur == str(_snap.get('pid')))
                if _own and _snap.get('user_stop'):
                    return 'stop-user', (
                        'lifecycle.json：pid=%s 的运行由用户主动停止'
                        '（state=%s，reason=%s）→ 不重启'
                        % (_snap.get('pid'), _snap.get('state'),
                           _snap.get('reason')))
                if _own and _snap.get('state') in ('stopping', 'stopped'):
                    return 'stop-user', (
                        'lifecycle.json：pid=%s 正在收尾（state=%s）→ 不重启'
                        % (_snap.get('pid'), _snap.get('state')))
                # pid 不匹配（陈旧记录）或 state=running（崩溃现场）→ 忽略
        except Exception:
            pass  # lifecycle 不可用 → 回退旧判据（clean_exit + pid 比对）

        # ① 用户主动停止 → 绝不把程序拉回来
        #    （用户点了"停止"，程序又自己起来，比现在更烦人）
        #
        # ★★ 判据必须用 **pid**，不能用时间 —— 这里是本模块最严重的一个 bug，
        #    2026-09-29 实测抓到，务必别再改回去：
        #
        #    原来写的是 `if cm and cm > self.last_alive`（标记比"最后一次探测
        #    成功"新，就认定是用户停的）。听起来对，实测**会失效**：
        #        16:49:45.9  用户点「立即停止」，主程序开始退出
        #        16:49:46.0  看门狗这一轮探测**成功了** → last_alive = 46.0
        #        16:49:46.1  主程序才写完 clean_exit 标记
        #    两个时间只差 0.1 秒，而且发生在**不同进程**里 —— 谁先谁后是竞态。
        #    实测结果：clean_exit 标记明明在，看门狗照样"已拉起主程序
        #    （累计重启 3 次）"，把用户刚停掉的程序又拉回来。
        #
        #    pid 是确定的：标记里记的是"哪个进程退出的"，拿它和"看门狗刚才
        #    看着的那个进程"（status.json 里的 pid）比 —— 一致就是本次的，
        #    不一致就是上一次运行留下的陈旧标记。
        #
        #    pid 比对**缺一边**时（status.json 丢了 / 标记是旧格式没有 pid），
        #    退回时间比较 —— 这是降级，不是首选。宁可偶尔把陈旧标记当成
        #    "用户停的"，也不要经常把"用户停的"当成崩溃又拉起来：
        #    前者用户会发现程序没起来、再点一次就好；后者是程序跟用户对着干。
        cm, ce_pid, ce_text = read_clean_exit()
        cur_pid = self.status_pid() or self.last_known_pid
        if cm:
            if ce_pid is not None and cur_pid is not None:
                if str(ce_pid) == str(cur_pid):
                    return 'stop-user', (
                        'clean_exit 标记指向 pid=%s（%s），正是刚才在跑的那个'
                        '进程 → 用户主动停止。原话：%s'
                        % (ce_pid,
                           time.strftime('%Y-%m-%d %H:%M:%S',
                                         time.localtime(cm)),
                           (ce_text or '').strip().replace('\n', ' ')[:140]))
                # 标记在，但不属于刚才那个进程 → 是上一次运行留下的，忽略它。
                # 不忽略的话，程序真崩了也不会被拉起来（看门狗静默失效）。
                self.log('发现 clean_exit 标记，但它属于 pid=%s，而现在（或刚才）'
                         '跑的是 pid=%s → 判定为**陈旧标记**，忽略，按意外退出处理'
                         % (ce_pid, cur_pid))
            elif cm > self.last_alive:
                return 'stop-user', (
                    'clean_exit 标记时间 %s 晚于最后一次探测成功'
                    '（无法比对 pid：标记 pid=%s，当前 pid=%s）'
                    % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(cm)),
                       ce_pid, cur_pid))
            else:
                self.log('clean_exit 标记既对不上 pid（标记 pid=%s / 当前 pid=%s）'
                         '时间也早于最后一次探测成功 → 当作陈旧标记忽略'
                         % (ce_pid, cur_pid))

        # ② 进程还在但没响应 = **卡死**。这跟"进程没了"是两回事，必须分开：
        #    卡死的进程仍然占着单实例锁和端口，所以新起的实例会被挡回去，
        #    用户看到的就是"程序退出，删掉 status.json 再试"——
        #    这就是他抱怨"没有办法正常运行了"的来源。
        #    不先杀掉它，重启多少次都没用。
        pid = cur_pid
        if pid and self.pid_alive(pid):
            # ★ 杀之前必须确认"这个 pid 现在还是不是 python 进程"
            #   （2026-09-29 自查加的）。见 proc_image_path 的说明：
            #   不是 python → 几乎可以肯定是 pid 被系统复用给了别的程序，
            #   这时候**绝不能杀**，按"程序已经没了"处理（落到下面 restart）。
            is_py = self.is_python_process(pid)
            if is_py is False:
                self.log('★ pid=%s 还活着，但它的可执行文件是 %s —— 不是 python '
                         '进程，判定为 **pid 被系统复用**，绝不当卡死杀掉，'
                         '改按"程序已消失"重启'
                         % (pid, self.proc_image_path(pid)))
            elif self.cfg.get('kill_stuck', True):
                return 'kill-then-restart', (
                    '进程 %s 还在但界面无响应 → 判定卡死，先强制结束再重启%s'
                    % (pid, '' if is_py else '（查不到进程类型，按 python 处理）'))
            else:
                return 'wait', ('进程 %s 还在但无响应，配置为不杀，'
                                '只等它自己恢复' % pid)

        # ③ 每小时上限 —— 防止"看门狗"自己变成新的麻烦
        n_hour = self.restarts_last_hour()
        cap = max(1, int(self.cfg['max_restarts_per_hour']))
        if n_hour >= cap:
            return 'give-up', ('一小时内已重启 %d 次（上限 %d），停止重启。'
                               % (n_hour, cap))

        return 'restart', why

    # ---------------------------------------------------------------- 主循环
    def run(self):
        iv = max(0.5, float(self.cfg['interval']))
        thr = max(2, int(self.cfg['fail_threshold']))
        cap = max(1, int(self.cfg['max_restarts_per_hour']))

        self.log('看门狗启动（间隔 %.1fs，连续失败 %d 次判定不可用，'
                 '每小时最多重启 %d 次）' % (iv, thr, cap))

        while True:
            try:
                t_round = time.time()
                port, st = self.find_port()
                self.round_cost = time.time() - t_round
                if st is not None:
                    self.port = port
                    self.consec_fail = 0
                    self.first_fail_at = 0.0
                    self.last_alive = time.time()
                    try:
                        self.last_uptime = st.get('uptime_s')
                    except Exception:
                        pass
                    # ★ 记住"亲眼看到的 pid"（探测成功时看到的那个），
                    #   万一 status.json 后面丢了也能拿它比对 clean_exit 标记。
                    try:
                        if st.get('pid'):
                            self.last_known_pid = st.get('pid')
                    except Exception:
                        pass
                    if self.streak:
                        self.log('主程序已恢复（连续重启 %d 次后稳定）'
                                 % self.streak)
                    self.streak = 0
                    self.last_reason = ''
                    self.write_state('running')
                    time.sleep(iv)
                    continue

                # ---- 探测失败 ----
                if not self.first_fail_at:
                    self.first_fail_at = time.time()
                self.consec_fail += 1
                self.write_state('probing')
                if self.consec_fail < thr:
                    # 还没到阈值。这里**不要**再加"启动宽限期"之类的逻辑：
                    # fail_threshold 本身就是容忍度，而主程序是在面板就绪
                    # 之后才拉起看门狗的，不存在"把正在启动的程序判成挂了"。
                    #
                    # ★ 但要把**每轮实际花了多久**记下来（自我诊断）：
                    #   这一轮的成本直接决定"12 秒判定"到底是多少秒。
                    #   实测踩过：单轮 36 秒 → 6 轮 = 2.5 分钟，
                    #   而日志却写着"约 12 秒"，把人往错方向带。
                    if self.round_cost > iv + 1.0:
                        self.log('（提示）本轮探测耗时 %.1fs —— 比预期长，'
                                 '多半是有端口在被静默丢包，白等满了超时'
                                 % self.round_cost)
                    time.sleep(iv)
                    continue

                # ---- 判定不可用 ----
                # ★ 用**真实经过的时间**，不要用 consec_fail × interval 去估 ——
                #   估出来的数会跟实际差一个数量级，日志就没法信了。
                real_elapsed = time.time() - (self.first_fail_at or
                                              time.time())
                why = ('连续 %d 次探测失败（实际经过 %.0f 秒无响应）'
                       % (self.consec_fail, real_elapsed))
                self.take_evidence(why)

                action, detail = self.decide(why)

                if action == 'stop-user':
                    self.log('检测到「干净退出」标记（%s）—— 是用户主动停止的，'
                             '看门狗不重启，自己退出。' % detail)
                    self.write_state('stopped-by-user')
                    return 0

                if action == 'give-up':
                    self.log('★ ' + detail)
                    self.log('   这说明主程序根本起不来（缺依赖 / 配置错 / '
                             '端口被占），继续重启只会掩盖真正的问题。')
                    self.log('   请手动双击 start.bat，看黑窗口里的报错。')
                    self.last_reason = '已达每小时重启上限，看门狗停手'
                    self.write_state('give-up')
                    return 2

                if action == 'wait':
                    self.log(detail)
                    self.consec_fail = 0
                    time.sleep(iv)
                    continue

                if action == 'kill-then-restart':
                    self.log(detail)
                    self.kill_pid(self.status_pid())
                    time.sleep(1.5)

                # 落到这里：action == 'restart'（或杀完卡死进程后继续）
                # ---- 退避 ----
                self.streak += 1
                wait = self.backoff_for(self.streak)
                self.log('准备重启（第 %d 次），先等 %.0f 秒（退避阶梯）'
                         % (self.streak, wait))
                # 等的时候也别死睡：分片检查用户是不是刚好自己启动了
                end = time.time() + wait
                while time.time() < end:
                    time.sleep(1.0)
                    p2, st2 = self.find_port()
                    if st2 is not None:
                        self.log('等待期间主程序自己起来了，取消本次重启')
                        self.consec_fail = 0
                        self.last_alive = time.time()
                        break
                else:
                    if self.spawn_main():
                        self.restarts.append(time.time())
                        self.total_restarts += 1
                        self.last_reason = why
                        self.log('已拉起主程序（累计重启 %d 次）'
                                 % self.total_restarts)
                    self.consec_fail = 0
                    # 给新实例一点启动时间
                    time.sleep(8.0)
                    continue
                self.consec_fail = 0

            except Exception as e:
                try:
                    self.log('看门狗自身异常（忽略并继续）：%r' % (e,))
                except Exception:
                    pass
                time.sleep(iv)


def main():
    cfg = _load_cfg()
    if not cfg.get('enabled', True):
        print('看门狗已在 config.json 里关闭（watchdog.enabled=false），退出。')
        return 0

    # ★ 单实例：不能有两个看门狗，否则会互相抢着重启、打成一团
    inst = SingleInstance('Global\\WechatAIWatchdog_v4')
    if not inst.acquire():
        print('已经有一个看门狗在跑了，本次退出。')
        return 0

    # ★ 启动时清掉上一次留下的"干净退出"标记（2026-09-29）。
    #
    #   为什么敢清：能执行到这一行，就说明**有人主动把看门狗启动了** ——
    #   要么是 main.py 拉起来的（那时 main.py 已经自己清过一遍），
    #   要么是用户（或开机自启）直接起的，那显然是想让程序跑起来。
    #
    #   不清会怎样：用户上一次点过「停止」，标记留在磁盘上；这次看门狗
    #   一起来就看到标记 → 判定"用户主动停止" → 立刻自杀。
    #   从用户视角看就是"看门狗启动了一下就没了，程序也没起来"，
    #   等于看门狗坏了 —— 实测在收尾启动那一步就撞上了。
    #
    #   安全性：**用户主动停止时，没有任何东西会去重启看门狗**
    #   （stop.bat / 面板停止都只停止，不启动看门狗），
    #   所以这里清标记不会造成"用户停了又被偷偷拉起来"。
    try:
        _cm, _ce_pid, _ = read_clean_exit()
        if _cm:
            clear_clean_exit()
            print('[看门狗] 清掉上一次遗留的 clean_exit 标记（pid=%s）'
                  '—— 本次是有人主动启动的，视为希望程序运行' % _ce_pid)
    except Exception:
        pass

    try:
        return Watchdog(cfg).run()
    finally:
        inst.release()


if __name__ == '__main__':
    sys.exit(main())
