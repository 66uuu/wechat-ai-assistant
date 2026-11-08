# -*- coding: utf-8 -*-
"""
winenv.py —— Windows 窗口环境层（所有 win32 操作的前置模块）

★ 本模块必须在任何其他 win32 调用之前被 import ★

最重要的一件事：声明 DPI 感知。
本机是 144 DPI（150% 缩放）。如果不声明：
  - GetWindowRect 返回缩放后的逻辑坐标（1551x970 的真实窗口会报成 1034x647）
  - PrintWindow 按物理像素渲染，塞进按逻辑坐标创建的位图里
  - 结果：截图底部被裁掉约 320px —— 而微信的输入框恰好就在被裁掉的那一段
所以必须在任何窗口 API 调用之前执行 SetProcessDpiAwareness(2)。
"""

import ctypes
import ctypes.wintypes as wintypes
import os
import time

# ---------------------------------------------------------------- DPI 感知

DPI_MODE = 'unknown'


def set_dpi_awareness():
    """声明进程 DPI 感知。必须在 import win32gui 之前调用（或至少在任何
    GetWindowRect / PrintWindow 之前）。幂等，重复调用无害。"""
    global DPI_MODE
    if DPI_MODE != 'unknown':
        return DPI_MODE
    # Windows 8.1+ ：2 = PROCESS_PER_MONITOR_DPI_AWARE
    try:
        hr = ctypes.windll.shcore.SetProcessDpiAwareness(2)
        if hr == 0:
            DPI_MODE = 'per-monitor'
            return DPI_MODE
    except Exception:
        pass
    # 退回 Vista+ 的系统级 DPI 感知
    try:
        if ctypes.windll.user32.SetProcessDPIAware():
            DPI_MODE = 'system'
            return DPI_MODE
    except Exception:
        pass
    DPI_MODE = 'none'
    return DPI_MODE


# 本模块被 import 的瞬间就声明，抢在所有 win32 调用之前
set_dpi_awareness()

import win32gui          # noqa: E402
import win32process      # noqa: E402   ← 上次的 NameError 就是漏了这个
import win32con          # noqa: E402
import win32api          # noqa: E402   ← 光标保存/复位用（InputWatch）

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ---------------------------------------------------------------- 进程工具

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_exe_cache = {}


def pid_to_exe(pid):
    """用 QueryFullProcessImageNameW 取进程完整路径，不依赖 psutil。"""
    if pid in _exe_cache:
        return _exe_cache[pid]
    name = ''
    h = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h:
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                name = buf.value
        finally:
            kernel32.CloseHandle(h)
    _exe_cache[pid] = name
    return name


def window_pid(hwnd):
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return pid
    except Exception:
        return 0


# ---------------------------------------------------------------- 窗口枚举

WECHAT_EXE_KEYS = ('weixin.exe', 'wechat.exe', 'wechatapp.exe')


def is_wechat_process(hwnd):
    pid = window_pid(hwnd)
    if not pid:
        return False
    exe = pid_to_exe(pid).lower()
    base = os.path.basename(exe)
    return any(k in base for k in WECHAT_EXE_KEYS)


def enum_top_windows(visible_only=True, wechat_only=False, collect_errors=False):
    """枚举顶层窗口。

    collect_errors=True 时返回 (结果, 错误列表) —— 调试期务必打开，
    绝不要写 except Exception: pass，否则诊断信息会被静默吞掉
    （上次 enum_windows 报 0 个窗口就是这么来的）。
    """
    out = []
    errs = []

    def cb(hwnd, _):
        try:
            if visible_only and not win32gui.IsWindowVisible(hwnd):
                return True
            if wechat_only and not is_wechat_process(hwnd):
                return True
            out.append(hwnd)
        except Exception as e:
            if collect_errors:
                errs.append('hwnd=%s %r' % (hwnd, e))
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception as e:
        errs.append('EnumWindows: %r' % (e,))

    if collect_errors:
        return out, errs
    return out


def window_info(hwnd):
    try:
        title = win32gui.GetWindowText(hwnd)
    except Exception:
        title = ''
    try:
        cls = win32gui.GetClassName(hwnd)
    except Exception:
        cls = ''
    try:
        rect = win32gui.GetWindowRect(hwnd)
    except Exception:
        rect = (0, 0, 0, 0)
    # ★ "还原后的尺寸" —— 最小化时 GetWindowRect 给的是 237x39 这种没意义的值
    #   （窗口被缩到任务栏了），拿它做尺寸判断必然失败。
    #   GetWindowPlacement 的 rcNormalPosition 给的是**还原后**的位置和大小，
    #   最小化状态也一样有效。实测真主窗口：当前 rect 237x39，还原后 1551x1227。
    norm_w = norm_h = 0
    try:
        _flags, _show, _pmin, _pmax, rc = win32gui.GetWindowPlacement(hwnd)
        norm_w = max(0, rc[2] - rc[0])
        norm_h = max(0, rc[3] - rc[1])
    except Exception:
        pass
    try:
        iconic = bool(win32gui.IsIconic(hwnd))
    except Exception:
        iconic = False
    try:
        visible = bool(win32gui.IsWindowVisible(hwnd))
    except Exception:
        visible = False
    return {
        'hwnd': hwnd,
        'title': title,
        'cls': cls,
        'pid': window_pid(hwnd),
        'rect': rect,
        'w': rect[2] - rect[0],
        'h': rect[3] - rect[1],
        'norm_w': norm_w,
        'norm_h': norm_h,
        'iconic': iconic,
        'visible': visible,
        'exe': os.path.basename(pid_to_exe(window_pid(hwnd))),
    }


# 微信主窗口的正常尺寸远大于这些值；用来把主窗口和弹窗/托盘窗口区分开
MIN_MAIN_W = 700
MIN_MAIN_H = 500


def find_wechat_windows():
    """返回所有属于微信进程的顶层窗口信息（含最小化的）。"""
    hwnds, errs = enum_top_windows(visible_only=False, wechat_only=True,
                                   collect_errors=True)
    infos = [window_info(h) for h in hwnds]
    if errs:
        # 不静默：打印出来，方便定位
        for e in errs:
            print('[winenv] 枚举告警: %s' % e)
    return infos


def find_wechat_main():
    """定位微信主窗口。返回 info dict 或 None。

    ★ 这里踩过一个很贵的大坑，修复思路全写在下面。

    判定依据（不依赖窗口标题，因为 4.x 的标题是用户昵称）：
      1. 属于微信进程
      2. 类名以 Qt 开头且含 QWindowIcon（4.x 主窗口特征）
      3. 尺寸用「**还原后**的尺寸」（norm_w / norm_h），不是当前 rect

    ★★ 为什么必须用还原后的尺寸：
      微信最小化到任务栏时，GetWindowRect 返回的是被缩掉的尺寸
      （实测真主窗口最小化后是 **237x39**）。于是"尺寸 >= 700x500"
      这条对真主窗口**永远不成立** —— 它掉不进 normal / big 任何一个分支，
      最后落进"按标题长度挑"的兜底。而那个残留小窗口的标题是
      `'Weixin'`（6 字），比真主窗口的 `'微信'`（2 字）**更长**，
      所以**每次都被选中**。

      后果非常隐蔽：ensure() 去还原一个 262x296 的空窗口，
      截图 262x296、读不到任何消息、日志里还写着"窗口尺寸 262x296 区域已重算"
      —— 从外面看就是"程序完全不工作"，但没有任何报错。

    实测候选集（2026-09-24 23:25）：

        hwnd=327810  'Weixin'  262x296   最小化=False  还原后 262x296    ← 残留窗口
        hwnd=67938   '微信'     237x39   最小化=True   还原后 1551x1227  ← 真主窗口

      旧逻辑：normal 空、big 空 → 按标题长度 → 选中 327810  ✗
      新逻辑：按还原后面积 → 选中 67938  ✓

    ★ 为什么不能简单地"优先选最小化的那个"：
      微信正常开着（没最小化）时它就是非最小化的，那个分支会立刻失效。
      按**还原后面积**排序对两种状态都成立，这才是稳的判据。
    """
    cands = find_wechat_windows()
    if not cands:
        return None

    def _is_main_class(c):
        cls = c['cls'] or ''
        if not (cls.startswith('Qt') and 'QWindowIcon' in cls):
            return False
        # 同族的辅助窗口要排除。实测有个
        #   'Qt51514WxTrayIconMessageWindowClass' 1920x1117 的托盘图标消息窗口，
        # 它比真主窗口还大，不排除就会赢（它的类名里恰好没有 QWindowIcon，
        # 所以现在被上面那条挡住了；这里再加一道，防止微信改版后类名变化）。
        low = cls.lower()
        for bad in ('tray', 'messagewindow', 'tooltip', 'toolbar'):
            if bad in low:
                return False
        return True

    pool = [c for c in cands if _is_main_class(c)] or cands

    def _restored(c):
        """还原后的 (w, h)。拿不到就退回当前 rect。"""
        w = c.get('norm_w') or c['w']
        h = c.get('norm_h') or c['h']
        return w, h

    def _rank(c):
        w, h = _restored(c)
        # 先按"够不够大"分组，再按面积排。
        # 两级排序保证：小窗口永远不会因为标题更长而赢过大窗口。
        big = 1 if (w >= MIN_MAIN_W and h >= MIN_MAIN_H) else 0
        return (big, w * h)

    return max(pool, key=_rank)


# ---------------------------------------------------------------- 窗口操作

SW_SHOWNOACTIVATE = 4
SW_MINIMIZE = 6
SW_RESTORE = 9


def is_iconic(hwnd):
    try:
        return bool(win32gui.IsIconic(hwnd))
    except Exception:
        return False


def is_visible(hwnd):
    """窗口是否可见。

    ★ 这个判断很关键：微信 4.x 点关闭是**收进托盘**，此时主窗口
      IsWindowVisible=False。窗口句柄还在、尺寸还在，但 PrintWindow
      只能截到全黑（实测 black_ratio=1.0、color_kinds=1）。
      不先判断可见性的话，会白跑 3 次重试还拿不到图，日志里全是
      "截图失败"却看不出原因。
    """
    try:
        return bool(win32gui.IsWindowVisible(hwnd))
    except Exception:
        return False


def restore_no_activate(hwnd):
    """还原窗口但不激活（不抢焦点）。返回 True 表示调用成功。

    注意：SW_SHOWNOACTIVATE 只能保证"我们不去激活它"，如果窗口本来就
    被别的窗口盖住，它不会跳到最前面 —— 这正是我们要的效果。
    """
    try:
        win32gui.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        return True
    except Exception:
        return False


def minimize(hwnd):
    try:
        win32gui.ShowWindow(hwnd, SW_MINIMIZE)
        return True
    except Exception:
        return False


def hide(hwnd):
    """把窗口隐藏起来（效果等价于微信"收进托盘"：屏幕上不再占地方）。

    和 minimize 的区别：最小化会留在任务栏上；隐藏则完全不占任务栏，
    更接近"微信点关闭收进托盘"的原始状态。托盘图标由微信自己维护，
    不受影响，点它仍能唤回来。
    """
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
        return True
    except Exception:
        return False


def get_foreground():
    try:
        return win32gui.GetForegroundWindow()
    except Exception:
        return 0


def foreground_title():
    fg = get_foreground()
    if not fg:
        return ''
    try:
        return win32gui.GetWindowText(fg)
    except Exception:
        return ''


def foreground_class():
    """前台窗口的类名。"""
    fg = get_foreground()
    if not fg:
        return ''
    try:
        return win32gui.GetClassName(fg) or ''
    except Exception:
        return ''


# 锁屏 / 登录界面的特征（实测本机锁屏时：类名 Windows.UI.Core.CoreWindow，
# 标题「Windows 默认锁屏界面」）
#
# ★ 判据优先级（2026-09-29 复查加固）：
#   1) 类名 —— 这是**硬信号**。锁屏一定用 Windows.UI.Core.CoreWindow，
#      而普通应用几乎不可能用这个类名，所以先判它，命中即锁屏。
#   2) 标题关键词 —— 只作**辅助**，且只能用"不太可能出现在普通窗口标题里"
#      的长词。曾经把 '锁定' 放进这个列表，这是个隐患：任何标题含「锁定」
#      二字的普通窗口（比如某个工具/输入法面板）都会被误判成锁屏，
#      从而让引擎整轮跳过、消息永远发不出去。这种**中文短子串**必须剔除。
#      保留的词都满足：要么是英文专有名词（logonui / lock screen），
#      要么是完整短语（windows 默认锁屏、windows 默认）。
_LOCK_CLASSES = ('windows.ui.core.corewindow',)
_LOCK_TITLE_KEYS = ('logonui', 'sign in', 'lock screen',
                    'windows 默认锁屏', 'windows 默认锁')


def desktop_locked():
    """电脑是不是锁屏 / 停在登录界面？

    ★ 为什么要单独判这个：锁屏时 SetForegroundWindow 一律被系统拒绝
      （实测失败原因是"切换前台失败（被系统拒绝）"）。脚本如果不知道，
      就会每轮都失败一次、把日志刷满，看着像程序坏了 ——
      而实际上这是**正常状态**，而且此时任何程序都发不出消息。
      判出来之后：引擎明确说"锁屏了，等解锁自动继续"，测试报 SKIP 而不是假失败。

    判据只用类名和标题，不把"拿不到前台窗口"算作锁屏 ——
    GetForegroundWindow 在窗口切换的瞬间会短暂返回 0，那会误报。

    ★ 标题匹配有**误报风险**（见上面 _LOCK_TITLE_KEYS 的注释），
      所以策略是：类名命中 → 直接判锁屏；类名不命中时，
      标题命中**也**要再确认一次类名确实是锁屏那类，避免普通窗口误伤。
    """
    try:
        cls = foreground_class().lower()
        if cls in _LOCK_CLASSES:
            return True
        # 类名不是锁屏类 → 标题再像也不判锁屏（宁可漏判也不误判，
        # 因为误判的代价是"永远不回消息"，漏判的代价只是"某轮失败一次"）
        return False
    except Exception:
        return False


def get_rect(hwnd):
    """返回物理像素下的窗口矩形（已 DPI 感知）。"""
    try:
        return win32gui.GetWindowRect(hwnd)
    except Exception:
        return (0, 0, 0, 0)


def is_alive(hwnd):
    try:
        return bool(win32gui.IsWindow(hwnd))
    except Exception:
        return False


def wait_window_ready(hwnd, timeout=3.0):
    """等待窗口从最小化恢复（rect 变成真实值）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not is_iconic(hwnd):
            r = get_rect(hwnd)
            if r[2] - r[0] >= MIN_MAIN_W:
                return True
        time.sleep(0.05)
    return not is_iconic(hwnd)


# ------------------------------------------------- 用户活动检测（核心安全阀）

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.UINT),
                ('dwTime', wintypes.DWORD)]


def seconds_since_user_input():
    """距离用户最后一次动键盘/鼠标过去了多少秒。

    这是本方案最重要的安全阀：如果用户正在用电脑（比如刚动了鼠标），
    我们就绝不抢焦点 —— 直接跳过这次发送，等用户停下来再说。
    返回 -1 表示查询失败。
    """
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(lii)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return -1.0
        now = kernel32.GetTickCount()
        # GetTickCount 是 32 位、约 49.7 天回绕，用无符号减法天然正确
        delta = (now - lii.dwTime) & 0xFFFFFFFF
        return delta / 1000.0
    except Exception:
        return -1.0


def user_is_active(idle_threshold=2.0):
    """用户是否"正在操作电脑"。"""
    s = seconds_since_user_input()
    if s < 0:
        return False
    return s < idle_threshold


class UserActivity(object):
    """区分"真实用户输入"和"我们自己模拟的输入"。

    踩过的坑：我们用 pyautogui 点一下鼠标，Windows 的 GetLastInputInfo
    同样把它记成"用户输入"，于是紧接着的下一次操作会被自己的安全阀挡下
    （日志里表现为"用户正在操作电脑（0.0s 前刚有输入）"，其实那是我们自己）。

    做法：每次自己动手之前，先记下当时的"真实空闲时长"；
    之后判断时，如果期间没有别的输入介入，就把这段自己造成的活动扣掉。
    """

    def __init__(self):
        self._own_ts = 0.0
        self._base_idle = 0.0

    def mark_own_input(self):
        """在自己执行模拟输入之前调用。"""
        self._base_idle = seconds_since_user_input()
        self._own_ts = time.time()

    def idle(self):
        """用户真实空闲秒数（已扣除我们自己的模拟输入）。"""
        raw = seconds_since_user_input()
        if raw < 0:
            return raw
        if not self._own_ts:
            return raw
        since_own = time.time() - self._own_ts
        # raw 与 since_own 接近 → 说明这段活动就是我们自己造成的，没有真实用户介入
        if raw >= since_own - 0.25:
            return self._base_idle + since_own
        return raw

    def reset(self):
        self._own_ts = 0.0
        self._base_idle = 0.0


# ------------------------------------------- 光标保护（"鼠标不动"的硬保障）

def get_cursor_pos():
    """当前光标屏幕坐标 (x, y)；失败返回 None。"""
    try:
        return win32api.GetCursorPos()
    except Exception:
        return None


def set_cursor_pos(pos):
    """把光标挪回去。"""
    if not pos:
        return False
    try:
        win32api.SetCursorPos((int(pos[0]), int(pos[1])))
        return True
    except Exception:
        return False


class InputWatch(object):
    """操作期间的"用户一回来就撒手"实时监控。

    ★ 这是 2026-10-26 重构的核心。用户的原话是：
        「程序运行的时候，千万不能夺取电脑的控制权，甚至于鼠标都用不了，
          这个问题绝对不会出现」

    光在动手**之前**检查一次空闲时长是不够的 —— 用户完全可能在我们
    按 Ctrl+V 的那 0.2 秒里正好摸了一下鼠标。所以整个操作期间必须
    **持续**盯着 GetLastInputInfo：一旦发现真实用户输入，立刻让上层中止。

    判据（关键，别写成"idle < 阈值就中止"）：
        操作开始时记下 base_idle（当时已空闲多少秒）。
        如果用户一直没动，那么 t 秒之后 idle 应该约等于 base_idle + t。
        实测 idle 明显小于这个"预期值"，就说明期间有人动了输入设备 —— 那就是用户。

    为什么不能简单比阈值：我们自己用 pyautogui 打的字同样会刷新
    GetLastInputInfo，直接比阈值会把自己的输入当成用户输入，误伤。

    用法：
        w = InputWatch(wc.activity)
        if not w.check('粘贴前'):
            return SendResult(False, w.reason)
        ... 做一步 ...
        if not w.check('粘贴后'):
            return SendResult(False, w.reason)
    """

    def __init__(self, activity=None, tolerance=0.40):
        self.activity = activity
        self.tolerance = tolerance
        self.t0 = time.time()
        self.base_idle = None
        self.aborted = False
        self.reason = ''
        self._snap()

    def _snap(self):
        try:
            self.base_idle = (self.activity.idle() if self.activity
                              else seconds_since_user_input())
        except Exception:
            self.base_idle = -1.0

    def reset(self):
        """重新取基线（我们自己完成一次模拟输入之后调用）。"""
        self.t0 = time.time()
        self._snap()

    def check(self, what=''):
        """True = 可以继续；False = 用户回来了，必须立刻中止。"""
        if self.aborted:
            return False
        try:
            idle = (self.activity.idle() if self.activity
                    else seconds_since_user_input())
        except Exception:
            return True
        if idle is None or idle < 0 or self.base_idle is None or self.base_idle < 0:
            return True          # 查不到就放行：宁可多发一条，也不要卡死
        expected = self.base_idle + (time.time() - self.t0)
        if idle < expected - self.tolerance:
            self.aborted = True
            self.reason = ('用户操作中途回来了（%s：实际空闲 %.2fs，'
                           '若无介入应为 %.2fs），已立刻停手'
                           % (what or '操作中', idle, expected))
            return False
        return True


# ------------------------------------------------------- 前台切换（受控）

def set_foreground(hwnd):
    """把窗口切到前台。

    Windows 会阻止后台进程随意抢前台，标准绕法是把本线程的输入队列
    临时挂到当前前台窗口的线程上（AttachThreadInput），切换完立刻摘掉。
    比原脚本"循环 8 次按 alt 键硬抢"干净得多，也快得多。
    """
    if not is_alive(hwnd):
        return False
    fg = get_foreground()
    if fg == hwnd:
        return True

    tid_fg = 0
    tid_me = 0
    attached = False
    try:
        tid_me = kernel32.GetCurrentThreadId()
        if fg:
            tid_fg = user32.GetWindowThreadProcessId(fg, None)
        if tid_fg and tid_fg != tid_me:
            attached = bool(user32.AttachThreadInput(tid_me, tid_fg, True))

        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    finally:
        if attached:
            try:
                user32.AttachThreadInput(tid_me, tid_fg, False)
            except Exception:
                pass

    # 等一小会儿确认真的切过去了（最多 1 秒）
    t0 = time.time()
    while time.time() - t0 < 1.0:
        if get_foreground() == hwnd:
            return True
        time.sleep(0.02)
    return get_foreground() == hwnd


def focus_is_on(hwnd):
    return get_foreground() == hwnd


if __name__ == '__main__':
    print('DPI 感知模式:', DPI_MODE)
    print('屏幕（物理）: %d x %d' % (user32.GetSystemMetrics(0),
                                     user32.GetSystemMetrics(1)))
    print()
    infos = find_wechat_windows()
    print('微信窗口数:', len(infos))
    for i in infos:
        print('  hwnd=%-8d cls=%-24s iconic=%-5s %dx%d pid=%d title=%r' % (
            i['hwnd'], i['cls'], i['iconic'], i['w'], i['h'], i['pid'], i['title']))
    print()
    m = find_wechat_main()
    if m:
        print('主窗口: hwnd=%d 尺寸=%dx%d 最小化=%s 标题=%r' % (
            m['hwnd'], m['w'], m['h'], m['iconic'], m['title']))
    else:
        print('未找到微信主窗口')
