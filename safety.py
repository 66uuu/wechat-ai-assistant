# -*- coding: utf-8 -*-
"""
safety.py —— 安全内核

专门解决老脚本最被诟病的两个问题：
  1. 抢走电脑控制权（鼠标键盘被夺、窗口被强行弹回前台）
  2. 不知道怎么关（只能靠双击 bat 或手写指令文件，没人猜得到）

本模块提供四件东西：
  1. SingleInstance  单实例锁（防止重复启动、多个实例互相抢）
  2. HotkeyGuard     全局紧急停止热键（默认 Ctrl+Alt+Q），任何时候按下立即停
  3. Status          状态文件，Web 面板和外部脚本据此查询/控制
  4. 抢焦点禁令       focus_steal_allowed() 默认 False，从代码层面禁止抢焦点

全部只用 pywin32 + 标准库，不需要安装任何额外依赖。
"""

import os
import re
import sys
import json
import time
import ctypes
import threading
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

MOD_MAP = {
    'ctrl': MOD_CONTROL, 'control': MOD_CONTROL,
    'alt': MOD_ALT,
    'shift': MOD_SHIFT,
    'win': MOD_WIN, 'super': MOD_WIN,
}

# 紧急停止热键候选：配置里的优先，失败就按顺序往下试。
# 实测 Ctrl+Alt+Q 在本机被其他程序占用，所以必须有备选。
HOTKEY_CANDIDATES = [
    'ctrl+alt+q',
    'ctrl+alt+shift+q',
    'ctrl+alt+f12',
    'ctrl+shift+f12',
    'ctrl+alt+z',
    'ctrl+alt+shift+z',
]


# ---------------------------------------------------------------- 全局事件

class Events:
    """全局停止/暂停信号，任何模块都可以监听"""
    stop = threading.Event()      # 置位 = 立刻退出
    pause = threading.Event()     # 置位 = 暂停回复（但不退出）
    reload = threading.Event()    # 置位 = 重新加载配置


EV = Events()


# ---------------------------------------------------------------- 退出黑匣子
#
# ★ 为什么需要（2026-09-29 用户报障）：
#   需求说明："网页总是忽然回复完两条消息之后，就说这个程序因为某些原因
#   退出去了……每次都要退出去重新打开才能用，很神经病。"
#
#   排查时发现最大的障碍不是 bug 本身，而是**没有证据**：
#   本程序一共有 5 条退出路径 ——
#       ① 面板上的「立即停止」按钮（POST /api/stop）
#       ② 双击 stop.bat（写 data/stop_request 文件）
#       ③ 全局热键 Ctrl+Alt+Shift+Q
#       ④ 在黑窗口里按了 Ctrl+C
#       ⑤ **直接把黑窗口关掉**（start.bat 自己都写着别关）
#   但它们**全都只 print 到控制台**。黑窗口一关，或者用户重启一次，
#   上次为什么退出就彻底查不出来了 —— 只能看到 DB 里一句
#   `stop | 正常退出`，等于什么都没说。
#
#   所以：装一个"黑匣子"。任何一条路径触发时，先把
#   **时间 / pid / 原因 / 触发者调用栈** 落到 data/exit.log，
#   再继续原来的流程。下次再犯，直接看这个文件就知道是谁干的。

_EXIT_LOG = None
_EXIT_LOG_LOCK = threading.Lock()
_FIRST_EXIT = None          # 一个进程只记第一条（后面的都是连锁反应）
CONSOLE_HANDLER_REF = None  # 必须持引用，否则回调会被 GC 掉


def set_exit_log(path):
    """指定黑匣子文件路径（main.py 启动时调用）。"""
    global _EXIT_LOG
    _EXIT_LOG = path
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    except Exception:
        pass


def exit_log_path():
    """黑匣子文件路径（看门狗取证时要用，所以必须能问出来）。

    ★ 为什么要有这个 getter：路径以前是 main.py 和 watchdog.py **各写一份**
      常量。两份一旦不一致（改了一处忘了另一处），看门狗就会去读一个
      不存在的文件，于是"死因取证"静默失效 —— 而且**不会报错**，
      只会一直说"没有证据"。这类"配置分散"的坑最难发现。
      现在统一从 safety 问，只有一处定义。
    """
    return _EXIT_LOG or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'data', 'exit.log')


# 崩溃日志路径（faulthandler 的输出），同样集中在这里定义。
_CRASH_LOG = None


def set_crash_log(path):
    global _CRASH_LOG
    _CRASH_LOG = path


def crash_log_path():
    return _CRASH_LOG or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'data', 'crash.log')


def _exit_log_write(line):
    if not _EXIT_LOG:
        return
    try:
        with _EXIT_LOG_LOCK:
            # 超过 512KB 就轮转一次，只留一代，别让它无限长
            if os.path.exists(_EXIT_LOG) and os.path.getsize(_EXIT_LOG) > 512 * 1024:
                try:
                    bak = _EXIT_LOG + '.1'
                    if os.path.exists(bak):
                        os.remove(bak)
                    os.replace(_EXIT_LOG, bak)
                except Exception:
                    pass
            with open(_EXIT_LOG, 'a', encoding='utf-8', errors='replace') as f:
                f.write(line + '\n')
    except Exception:
        pass


def note_exit(reason, extra='', detail=True):
    """记录"这次为什么退出"。同一进程只认第一条。

    detail=True 时把调用栈也写进去 —— 这样即使原因是
    "某个我们自己都没想到的地方置位了 EV.stop"，
    也能一眼看出是谁干的。
    """
    global _FIRST_EXIT
    if _FIRST_EXIT is not None:
        # 已经有更早的原因了，只追加一行"后续"，不覆盖
        _exit_log_write('    %s  (后续) %s %s'
                        % (time.strftime('%H:%M:%S'), reason, extra))
        return
    _FIRST_EXIT = reason
    stack = ''
    if detail:
        try:
            import traceback
            frames = traceback.extract_stack()[:-1]
            # 只留最后 6 层，且剥掉本项目目录前缀，读起来才不啰嗦
            here = os.path.dirname(os.path.abspath(__file__))
            tail = []
            for fr in frames[-6:]:
                fn = fr.filename
                if fn.startswith(here):
                    fn = os.path.basename(fn)
                tail.append('%s:%d %s' % (fn, fr.lineno, fr.name))
            stack = ' <- ' + ' <- '.join(reversed(tail))
        except Exception:
            stack = ''
    _exit_log_write('%s | pid=%s | ★ 退出原因：%s%s%s'
                    % (time.strftime('%Y-%m-%d %H:%M:%S'), os.getpid(),
                       reason, (' | ' + extra) if extra else '', stack))


def first_exit_reason():
    """本进程记录到的第一个退出原因（没退出过就返回 ''）。"""
    return _FIRST_EXIT or ''


def last_exit_reason(path):
    """读黑匣子，返回**上一次运行**的退出原因（给面板显示用）。

    只取最后一个 `★ 退出原因：` 块的第一行，避免把整个文件塞进面板。
    """
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except Exception:
        return ''
    # 从后往前找最后一条"退出原因"，但**跳过当前进程自己写的**
    me = 'pid=%s' % os.getpid()
    for ln in reversed(lines):
        if '★ 退出原因：' not in ln:
            continue
        if me in ln:
            continue                     # 是本进程的，不算"上次"
        return ln.strip()
    return ''


# ---- 控制台事件：区分 Ctrl+C / 关窗口 / 注销 / 关机 ----
#
# ★ 这一条是本次排查里**最值钱**的一块。
#   用户在"用一会儿程序就没了"的现场，最可能发生、又最难留下痕迹的，
#   就是**顺手把那个黑窗口关掉**（start.bat 里那句
#   "You may minimize this window, but do NOT close it" 就是这个意思）。
#   关窗口时 Windows 只给进程几秒钟，不装处理器的话
#   退出原因根本来不及落盘。
#
#   注意：返回 False = 交回系统默认处理（Ctrl+C 仍然正常抛
#   KeyboardInterrupt，关窗口仍然正常终止）—— 我们只加记录，不改行为。

_CTRL_NAMES = {
    0: 'Ctrl+C（在黑窗口里按了中断）',
    1: 'Ctrl+Break',
    2: '★ 黑窗口被关闭（点掉了右上角的 ×，或任务管理器结束任务）',
    5: '用户注销',
    6: '系统关机',
}


def install_console_handler():
    """装控制台事件处理器，把"黑窗口被关"这类原因记进黑匣子。"""
    global CONSOLE_HANDLER_REF
    try:
        HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _on_event(ctrl_type):
            name = _CTRL_NAMES.get(ctrl_type, '未知控制台事件 %d' % ctrl_type)
            note_exit(name, detail=True)
            # ★ 这里必须**同步**把"干净退出"标记落盘（2026-09-29）。
            #   关窗口时 Windows 只给几秒钟，而且返回 False 之后本进程
            #   立刻被终止 —— 来不及走 main.py 的 finally。
            #   不写这个标记的话，看门狗会把"用户主动关窗口"误判成
            #   "意外死亡"，转头又把程序拉起来，跟用户对着干。
            write_clean_exit(name)
            try:
                print('[退出] %s —— 已记录到 data/exit.log' % name, flush=True)
            except Exception:
                pass
            return False        # 交回系统默认处理，不改变原有行为

        CONSOLE_HANDLER_REF = HANDLER(_on_event)
        ok = kernel32.SetConsoleCtrlHandler(CONSOLE_HANDLER_REF, True)
        return bool(ok)
    except Exception:
        return False


# ---- 「干净退出」标记：区分"用户主动停止"和"被外部强杀" ----
#
# ★ 为什么需要（2026-09-29，配合 watchdog.py）：
#
#   看门狗要自动重启"意外死亡"的程序，但**绝不能**把"用户主动停止"
#   也拉起来 —— 那就成了跟用户对着干，比现在更烦人。
#
#   怎么区分？看退出时有没有留下这个标记：
#     · 走完了自己的退出流程（面板停止 / stop.bat / 热键 / Ctrl+C / 关窗口）
#       → 写标记 → 看门狗看到就**不重启**，自己也退出
#     · 被 TerminateProcess 强杀 / 原生崩溃 / 被 job object 收走
#       → 没有标记 → 看门狗判定"意外死亡" → 取证 + 重启
#
#   ★ 实测证据（为什么必须区分）：本程序的单实例锁是 Windows 命名 Mutex
#     （见 SingleInstance），**进程一死内核立刻释放**。所以"被强杀"之后
#     新实例能马上起来，DB 里就留下"有 start 没 stop"的痕迹 ——
#     09-22 / 09-24 / 09-29 三天共 30 次。
#     （其中相当一部分是我自己的测试脚本 proc.kill() 造成的，
#       但机制对用户的场景完全一样。）

_CLEAN_EXIT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'data', 'clean_exit')
_CLEAN_EXIT_LOCK = threading.Lock()


def set_clean_exit_marker(path):
    """指定"干净退出"标记文件路径（main.py 启动时调用）。"""
    global _CLEAN_EXIT
    _CLEAN_EXIT = path


def clean_exit_path():
    """标记文件路径（看门狗要读，所以必须能问出来 —— 见 exit_log_path 的说明）。"""
    return _CLEAN_EXIT


def write_clean_exit(why='正常退出'):
    """写"我是自己退出的"标记。看门狗看到它就不会重启。"""
    if not _CLEAN_EXIT:
        return False
    try:
        with _CLEAN_EXIT_LOCK:
            os.makedirs(os.path.dirname(_CLEAN_EXIT) or '.', exist_ok=True)
            tmp = _CLEAN_EXIT + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write('%s | pid=%s | %s\n'
                        % (time.strftime('%Y-%m-%d %H:%M:%S'),
                           os.getpid(), why))
            os.replace(tmp, _CLEAN_EXIT)
        return True
    except Exception:
        return False


def clear_clean_exit():
    """主程序**启动时**清掉上一次留下的标记。

    ★ 不清的话，看门狗会把上一次的"干净退出"误读成本次的 ——
      于是程序真崩了它也不重启。
    """
    if not _CLEAN_EXIT:
        return
    try:
        if os.path.exists(_CLEAN_EXIT):
            os.remove(_CLEAN_EXIT)
    except Exception:
        pass


def clean_exit_mtime(path=None):
    """标记文件的修改时间（没有就返回 0.0）。"""
    p = path or _CLEAN_EXIT
    if not p:
        return 0.0
    try:
        return os.path.getmtime(p)
    except Exception:
        return 0.0


def read_clean_exit(path=None):
    """读"干净退出"标记 → `(mtime, pid, text)`；没有就返回 `(0.0, None, '')`。

    ★ 为什么要把 pid 单独解析出来（2026-09-29 实测踩到的**真事故**）：

      看门狗原来判断"这是不是用户主动停的"，用的是**时间比较**：

          cm = clean_exit_mtime()
          if cm and cm > self.last_alive:      # 标记比"最后一次探测成功"新
              return 'stop-user'

      看起来很合理，实测**不成立**。真实时序是这样的（日志逐秒还原）：

          16:49:45.9  用户点「立即停止」，主程序开始走退出流程
          16:49:46.0  看门狗这一轮探测**成功了**（面板还在响应）
                      → self.last_alive 被更新到 46.0
          16:49:46.1  主程序才写完 clean_exit 标记

      于是 `cm(46.1) > last_alive(46.0)` 只差 0.1 秒 —— 一旦哪次探测稍晚一点，
      就变成 `cm < last_alive`，判定直接失效。实测结果就是：
      **clean_exit 标记明明在，看门狗照样"已拉起主程序（累计重启 3 次）"**
      —— 用户点了停止，程序又被偷偷拉回来，比不做看门狗还烦人。

      根本问题：**时间戳是跨进程的竞态，不是可靠的判据。**
      它默认"写标记"必然晚于"最后一次探测成功"，但这两个事件发生在
      两个进程里，谁先谁后由调度决定。
      而 pid 是确定的：标记里记的是"哪个进程退出的"，拿它和
      "看门狗刚才看着的那个进程"比，一致就是本次，不一致就是陈旧标记。
    """
    p = path or _CLEAN_EXIT
    if not p or not os.path.exists(p):
        return 0.0, None, ''
    try:
        mt = os.path.getmtime(p)
    except Exception:
        mt = 0.0
    try:
        with open(p, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except Exception:
        return mt, None, ''
    m = re.search(r'pid=(\d+)', text)
    pid = None
    if m:
        try:
            pid = int(m.group(1))
        except Exception:
            pid = None
    return mt, pid, text



# ---------------------------------------------------------------- 彻底脱离启动

def spawn_detached(argv, cwd=None, env=None, new_console=True,
                   stdout_path=None):
    """把一个子进程**彻底脱离**父进程启动。成功返回 True。

    ★ 为什么需要这个函数（2026-09-29 实测踩到，很值得记）：
      看门狗最初只用 `DETACHED_PROCESS` 启动。然后我做实测：
      用 `taskkill /F` 强杀主程序 —— **看门狗跟着一起没了**。

      根因：`DETACHED_PROCESS` 只是"不继承控制台"，
      **它并不脱离 job object**。
      如果主程序是被某个带 job object 的环境启动的
      （agent 沙箱、某些终端、任务计划程序、CI），
      父进程一死整个 job 被回收，看门狗作为同一 job 的成员会被一起带走 ——
      那这个看门狗就完全白装了，而且**平时看不出来**，
      只有真出事的时候才发现它也不在了。

      必须加 `CREATE_BREAKAWAY_FROM_JOB` 才算真正独立。

    ★ 但 breakaway 不是永远允许的：如果那个 job 没有
      `JOB_OBJECT_LIMIT_BREAKAWAY_OK`，CreateProcess 会返回
      ERROR_ACCESS_DENIED。所以这里**先带 breakaway 试，失败就退回**，
      不能因为拿不到 breakaway 就干脆不启动了。

    new_console=True 时给子进程一个新控制台窗口（用户能看到日志，
    也能像平时一样关掉窗口来停止）—— 比"悄悄在后台跑"更可解释。

    ★ 但 2026-09-29 实测发现"给用户一个控制台窗口"是个坏主意：
      用户双击桌面图标 → 弹出黑窗口 → 他点掉了右上角的 × →
      而那个窗口是**程序的宿主**，关掉它 = 杀掉程序（Windows 的行为）。
      程序当场退出，看门狗看到"干净退出"标记还以为用户是主动停的，
      于是也不重启 —— 用户视角就是"我就关了个黑窗口，程序怎么又没了"。
      所以日常启动改成 new_console=False，并且用 stdout_path 把输出
      写到文件里：**没有窗口 ≠ 看不到日志**。
    """
    import subprocess

    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_NEW_CONSOLE = 0x00000010
    CREATE_BREAKAWAY_FROM_JOB = 0x01000000

    base = CREATE_NEW_PROCESS_GROUP
    base |= CREATE_NEW_CONSOLE if new_console else DETACHED_PROCESS

    kw = dict(cwd=cwd, env=env)
    fh = None
    if not new_console:
        # 输出重定向到文件（追加），失败就退回 DEVNULL —— 绝不能因为
        # "日志文件打不开"就导致子进程拿不到有效的 stdout 句柄而报错。
        if stdout_path:
            try:
                os.makedirs(os.path.dirname(stdout_path) or '.', exist_ok=True)
                # ★ 简单轮转（2026-09-29）：这是"追加"写的日志，
                #   而程序会被看门狗反复重启，一年下来能堆很大。
                #   超过 2MB 就把旧的挪成 .1（只留一份历史，够排查用了）。
                try:
                    if (os.path.exists(stdout_path)
                            and os.path.getsize(stdout_path) > 2 * 1024 * 1024):
                        bak = stdout_path + '.1'
                        if os.path.exists(bak):
                            os.remove(bak)
                        os.replace(stdout_path, bak)
                except Exception:
                    pass          # 轮转失败不能影响启动
                fh = open(stdout_path, 'ab', buffering=0)
                kw.update(stdin=subprocess.DEVNULL, stdout=fh, stderr=fh)
            except Exception:
                fh = None
        if fh is None:
            kw.update(stdin=subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL)

    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            subprocess.Popen(list(argv), creationflags=flags, **kw)
            return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------- 热键解析

def parse_hotkey(s):
    """'ctrl+alt+q' -> (modifiers, vk)。解析失败返回 (None, None)"""
    mods = 0
    vk = None
    for part in (s or '').lower().split('+'):
        part = part.strip()
        if not part:
            continue
        if part in MOD_MAP:
            mods |= MOD_MAP[part]
        elif len(part) == 1:
            vk = ord(part.upper())
        elif part.startswith('f') and part[1:].isdigit():
            n = int(part[1:])
            if 1 <= n <= 24:
                vk = 0x70 + n - 1          # F1 = 0x70
        elif len(part) == 2 and part[0] == 'f' and part[1].isdigit():
            vk = 0x70 + int(part[1]) - 1
    if mods == 0 or vk is None:
        return None, None
    return mods, vk


def hotkey_text(s):
    """把配置里的热键字符串美化成可读形式"""
    m, v = parse_hotkey(s)
    if not v:
        return s
    names = []
    if m & MOD_CONTROL:
        names.append('Ctrl')
    if m & MOD_ALT:
        names.append('Alt')
    if m & MOD_SHIFT:
        names.append('Shift')
    if m & MOD_WIN:
        names.append('Win')
    key = chr(v) if 0x30 <= v <= 0x5A else ('F%d' % (v - 0x70 + 1))
    names.append(key)
    return '+'.join(names)


# ---------------------------------------------------------------- 全局热键

class HotkeyGuard(threading.Thread):
    """
    全局紧急停止热键。

    用 Win32 RegisterHotKey 实现，注册到独立线程的消息循环上。
    好处：不需要安装 keyboard 库，且在任何程序处于前台时都能响应。
    """

    def __init__(self, on_press, spec='ctrl+alt+q', hotkey_id=0xA1B2):
        super().__init__(daemon=True)
        self.on_press = on_press
        self.spec = spec
        self.hotkey_id = hotkey_id
        self.mods, self.vk = parse_hotkey(spec)
        self.registered = False
        self.error = None
        self._tid = None
        self._done = threading.Event()

    def run(self):
        if not self.vk:
            self.error = '热键格式无法解析：%s' % self.spec
            self._done.set()
            return
        self._tid = kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, self.hotkey_id, self.mods, self.vk):
            self.error = '热键注册失败（可能已被其他程序占用）：%s' % self.spec
            self._done.set()
            return
        self.registered = True
        self._done.set()

        msg = wintypes.MSG()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r == 0 or r == -1:
                break
            if msg.message == WM_HOTKEY and msg.wParam == self.hotkey_id:
                try:
                    self.on_press()
                except Exception:
                    pass
        user32.UnregisterHotKey(None, self.hotkey_id)
        self.registered = False

    def wait_ready(self, timeout=2.0):
        """等注册结果，返回是否成功"""
        self._done.wait(timeout)
        return self.registered

    def stop(self):
        try:
            if self._tid:
                user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        except Exception:
            pass


# ---------------------------------------------------------------- 单实例锁

class SingleInstance:
    """
    用 Windows 命名 Mutex 保证只有一个实例在跑。

    老脚本虽然有文件锁，但异常退出后锁文件会残留，导致"以为在跑其实没跑"
    或"想起新的起不来"。Mutex 由内核管理，进程一死就自动释放。
    """

    def __init__(self, name='Global\\WechatAIAssistant_v4'):
        self.name = name
        self.handle = None
        self.acquired = False

    def acquire(self):
        try:
            self.handle = kernel32.CreateMutexW(None, False, self.name)
            err = kernel32.GetLastError()
            # ERROR_ALREADY_EXISTS = 183
            self.acquired = (err != 183)
        except Exception:
            self.acquired = False
        return self.acquired

    def release(self):
        try:
            if self.handle:
                kernel32.CloseHandle(self.handle)
        except Exception:
            pass
        self.handle = None
        self.acquired = False


# ---------------------------------------------------------------- 状态文件

class Status:
    """
    状态文件。Web 面板读它来显示实时状态，stop.bat 写它来请求停止。
    这样即使进程卡住，也能从外部发停止指令。
    """

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)

    def write(self, **kw):
        with self._lock:
            data = {}
            try:
                if os.path.exists(self.path):
                    with open(self.path, encoding='utf-8') as f:
                        data = json.load(f)
            except Exception:
                data = {}
            # ★ 丢掉"不属于状态文件结构"的私有键（2026-09-29 修）。
            #
            #   上面那段是**合并**写：旧文件里已有的键会原样保留。这本来是好
            #   事（面板、stop.bat、主程序可能各写一部分），但代价是
            #   **任何一个曾经被写进去的键，就永远留在文件里**。
            #
            #   实测踩到：status.json 里同时有 state=running 和一条陈旧的
            #       _note = "程序当前未运行（审计测试后清理）"
            #   —— 自相矛盾。排查"程序到底死没死"时被它带偏过一次。
            #   这种一次性提示语不属于状态文件，直接丢掉，让文件能自愈。
            for k in [k for k in data
                      if k.startswith('_') and k not in ('_updated',
                                                         '_updated_str')]:
                data.pop(k, None)
            data.update(kw)
            data['_updated'] = time.time()
            data['_updated_str'] = time.strftime('%Y-%m-%d %H:%M:%S')
            tmp = self.path + '.tmp'
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
            except Exception:
                pass

    def read(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

    def clear(self):
        try:
            if os.path.exists(self.path):
                os.remove(self.path)
        except Exception:
            pass


# ---------------------------------------------------------------- 抢焦点禁令

_FOREGROUND_ALLOWED = False


def set_foreground_allowed(v):
    """
    是否允许脚本把窗口强行拉到前台。
    v4 默认 False —— 这是根治"窗口自动弹回去"的关键开关。
    """
    global _FOREGROUND_ALLOWED
    _FOREGROUND_ALLOWED = bool(v)


def focus_steal_allowed():
    return _FOREGROUND_ALLOWED


def refuse_focus_steal(what='操作'):
    """
    需要抢焦点时调用。返回 True 表示可以继续，False 表示被安全策略拦下。
    """
    if _FOREGROUND_ALLOWED:
        return True
    sys.stderr.write(
        '[安全] 已拦截一次抢焦点操作（%s）。\n'
        '       如需允许，请在 config.json 里把 safety.allow_foreground_steal 改成 true。\n' % what
    )
    return False


# ---------------------------------------------------------------- 组合

class SafetyKernel:
    """把上面几件事打包起来，主程序一次初始化"""

    def __init__(self, cfg, base_dir):
        self.cfg = cfg
        self.base_dir = base_dir
        scfg = cfg.get('safety', {}) or {}
        self.hotkey_spec = scfg.get('hotkey', 'ctrl+alt+q')
        set_foreground_allowed(bool(scfg.get('allow_foreground_steal', False)))

        self.instance = SingleInstance()
        self.status = Status(os.path.join(base_dir, 'data', 'status.json'))
        self.hotkey = None
        self._log = []

    def start(self):
        """返回 (ok, messages)"""
        msgs = []

        if not self.instance.acquire():
            msgs.append('已经有另一个实例在运行了（本次退出）')
            # ★ 这条也要进黑匣子：用户"双击快捷方式没反应/程序说退出"，
            #   十有八九是又起了一个实例、被单实例锁挡回来。
            note_exit('单实例锁被占用 —— 已经有一个在跑了，本次启动放弃')
            return False, msgs
        msgs.append('单实例锁：已获取')

        # 热键：配置里的优先，被占用就自动换备选
        want = self.hotkey_spec
        specs = [want] + [s for s in HOTKEY_CANDIDATES if s != want]
        self.hotkey = None
        for spec in specs:
            hk = HotkeyGuard(self.emergency_stop, spec)
            hk.start()
            if hk.wait_ready():
                self.hotkey = hk
                self.hotkey_spec = spec
                msgs.append('紧急停止热键：%s（任何时候按下立即停止）' % hotkey_text(spec))
                if spec != want:
                    msgs.append('  ↑ 配置里的 %s 被其他程序占用了，已自动换用这个'
                                % hotkey_text(want))
                    msgs.append('    想固定用别的键，改 config.json 的 safety.hotkey')
                break
            hk.stop()

        if self.hotkey is None:
            msgs.append('紧急停止热键全部注册失败（候选都被占用）')
            msgs.append('  不影响使用：可用 Web 面板的停止按钮，或双击 stop.bat')

        if focus_steal_allowed():
            msgs.append('前台借用：允许 —— 但只在"真要把消息发出去"那一瞬，'
                        '约 0.5 秒，发完立刻还给原来的窗口')
            msgs.append('  ↑ 另有安全阀：你正在操作电脑时（2 秒内有键鼠输入）'
                        '绝不借用，直接跳过、等下一轮')
        else:
            msgs.append('前台借用：禁止 —— 永远不会碰你的前台窗口，'
                        '代价是也发不出消息（只能识别和生成）')

        self.status.write(state='starting', pid=os.getpid(),
                          hotkey=hotkey_text(self.hotkey_spec),
                          hotkey_ok=bool(self.hotkey and self.hotkey.registered),
                          focus_steal=focus_steal_allowed())
        return True, msgs

    def emergency_stop(self, reason='hotkey'):
        """紧急停止：置位全局停止信号，所有循环都会退出"""
        # ★ 把内部代号翻译成人话再记 —— 用户看到的是黑匣子和面板，
        #   'web-panel' 这种字符串对他没有任何意义。
        _human = {
            'hotkey': '按下了全局紧急停止热键 %s'
                      % hotkey_text(self.hotkey_spec),
            'web-panel': '点了控制面板上的「■ 立即停止」按钮',
        }.get(reason, reason)
        self.log('紧急停止被触发（%s）' % reason)
        note_exit('紧急停止被触发：%s' % _human)
        EV.stop.set()

    def request_pause(self, on=True):
        if on:
            EV.pause.set()
            self.status.write(paused=True)
        else:
            EV.pause.clear()
            self.status.write(paused=False)

    def log(self, msg):
        line = '%s  %s' % (time.strftime('%H:%M:%S'), msg)
        self._log.append(line)
        self._log = self._log[-200:]
        try:
            print('[安全] ' + msg, flush=True)
        except Exception:
            pass

    def logs(self):
        return list(self._log)

    def shutdown(self):
        try:
            if self.hotkey:
                self.hotkey.stop()
        except Exception:
            pass
        self.status.write(state='stopped')
        try:
            self.instance.release()
        except Exception:
            pass
