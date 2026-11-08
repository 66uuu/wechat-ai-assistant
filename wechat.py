# -*- coding: utf-8 -*-
"""
wechat.py —— 微信窗口业务层

对外只暴露一个类 WeChat：
    wc = WeChat()
    wc.ensure()                 # 找到并（必要时）还原窗口
    wc.shot()                   # 后台截图，不抢焦点
    wc.chat_title()             # 当前会话对象的名字
    wc.read_messages()          # 当前会话的消息（含来/去判定）
    wc.sessions()               # 左侧会话列表
    wc.input_text()             # 输入框里现在有什么字
    wc.send_text('你好')         # 发送（唯一会短暂碰前台的操作）

设计原则（针对用户最痛恨的"抢控制权"）：
  1. 读消息全程用 PrintWindow 后台截图 + OCR，实测不抢焦点，用户完全无感
  2. 只有"真的要发出去"这一下才碰前台，而且：
     - 必须先过 safety 闸门（配置允许 + 用户不在用电脑 + 未超频次上限）
     - 用 AttachThreadInput 干净切换，不是原脚本那种"循环 8 次按 alt 硬抢"
     - 发完立刻把前台还给原来那个窗口
     - 整个过程有硬超时
"""

import ctypes
import ctypes.wintypes as wintypes
import re
import time

import winenv
import capture
import ocr
import layout as layout_mod

# 消息类型识别（纯字符串逻辑）在 kinds.py 里，这里转出来，保持
# wechat.classify_kind / wechat.kind_label 这些旧名字还能用。
from kinds import (            # noqa: E402
    KIND_PATTERNS, KIND_LABELS, ALL_KINDS,
    classify_kind, find_filename, is_file_size, kind_label,
)

try:
    import numpy as np          # 红点检测用（比逐像素 getdata 快，还能算包围盒）
except Exception:               # pragma: no cover
    np = None

user32 = ctypes.windll.user32

# 系统提示类文本（居中的灰字），不算"对方说的话"
SYSTEM_PATTERNS = (
    '撤回了一条消息', '以上是打招呼的内容', '对方正在输入', '你已添加了',
    '现在可以开始聊天了', '消息已发出', '该消息类型暂不能展示',
    '以下是新消息', '对方开启了朋友验证', '拍了拍', '邀请你加入了群聊',
    '撤回了一条群消息', '你邀请', '加入了群聊', '退出了群聊',
    '开启了朋友验证', '红包', '转账',
)

TIME_LIKE_CHARS = set('0123456789:/-年月日星期上午下午 ')


# --------------------------------------------------------------- 消息类型
#
# 见文件顶部的 kinds import。识别原理：微信把非文字消息渲染成
# [图片] / [文件] / [动画表情] 这样的**占位文字**，会话列表预览和
# 消息区里都会出现。所以类型识别基本就是"读占位符"，比像素分析可靠。


def plausible_text_box(b):
    """判断一个 OCR 框像不像"真的文字"。

    ★ 为什么需要这道过滤：空聊天面板正中间有微信的 logo（两个对话气泡），
      OCR 会把它误读成 'CO'，而且**置信度高达 0.751** —— 光靠置信度拦不住。
      但那个框是 187x164：两个字符占了 164 像素高，显然不是文字。
      真实聊天气泡里的字高约 24~34 像素（本机 DPI 144，150% 缩放）。

      所以判据是"框高要和字数匹配"：框矮的一律放行；框高的必须字够多。
      实测这条能把 logo 误读挡掉，同时不误伤正常的多行长消息
      （三行折行的消息框高约 90、字数 40+，照样通过）。
    """
    h = b.y1 - b.y0
    n = len(b.text.strip())
    if h <= 60:
        return True
    return n >= max(6, h / 20.0)



def _is_time_like(t):
    t = t.strip()
    if not t or len(t) > 14:
        return False
    return all(c in TIME_LIKE_CHARS for c in t)


def _is_system_text(t):
    t = t.strip()
    if not t:
        return True
    if _is_time_like(t):
        return True
    for p in SYSTEM_PATTERNS:
        if p in t:
            return True
    return False


class Message(object):
    """一条从屏幕上读出来的消息。"""

    __slots__ = ('text', 'side', 'x0', 'y0', 'x1', 'y1', 'sender', 'score',
                 'kind', 'synthetic', 'ts')

    def __init__(self, text, side, x0, y0, x1, y1, sender=None, score=1.0,
                 kind=None, synthetic=False, ts=0.0):
        self.text = text
        self.side = side          # 'incoming' / 'outgoing' / 'system'
        self.x0, self.y0 = x0, y0
        self.x1, self.y1 = x1, y1
        self.sender = sender      # 群聊里的发言人（可能为 None）
        self.score = score
        # 消息类型：text / image / file / sticker / voice / link / ...
        # 不传就按文字自动判一次
        self.kind = kind or classify_kind(text)
        # True 表示这条不是 OCR 读出来的文字，而是我们从画面上"看出"的
        # （比如对方只发了一张图，OCR 什么字都读不到）
        self.synthetic = synthetic
        # ★ 这条消息的发送时间（epoch 秒），0 表示"不知道"。
        #   OCR 读出来的消息拿不到精确时间（只有居中的时间戳小字），
        #   所以默认 0；数据库通道能直接给出真实时间（2026-10-25）。
        self.ts = ts

    @property
    def incoming(self):
        return self.side == 'incoming'

    @property
    def is_text(self):
        return self.kind == 'text'

    def __repr__(self):
        return 'Message(%s/%s, %r)' % (self.side, self.kind, self.text)


class SendResult(object):
    def __init__(self, ok, reason='', elapsed=0.0, stole_focus=False,
                 restored=True):
        self.ok = ok
        self.reason = reason
        self.elapsed = elapsed
        self.stole_focus = stole_focus
        self.restored = restored

    def __bool__(self):
        return self.ok

    def __repr__(self):
        return 'SendResult(ok=%s, %.2fs, steal=%s, restore=%s, %s)' % (
            self.ok, self.elapsed, self.stole_focus, self.restored, self.reason)


class FocusSteal(object):
    """受控的"短暂抢前台"上下文管理器。

    这是全项目唯一允许碰前台的入口。★ 2026-10-26 重构：从「尽量少抢」
    改成「绝不打搅」—— 用户的诉求原话是「程序运行的时候，千万不能夺取
    电脑的控制权，甚至于鼠标都用不了，这个问题绝对不会出现」。

        with FocusSteal(self, allow, idle_threshold, log) as g:
            if not g.ok:
                return g.reason          # 闸门没过，什么都没做
            ... 做需要前台的事 ...（每步之间用 g.check() 自查）
            # 退出时自动：光标复位 + 前台还给原窗口

    五道闸：
      1. allow_focus_steal 必须为 True
      2. 用户必须已停手 idle_threshold 秒（★ 默认从 2 秒提到 90 秒，
         因为实测"停手 1 秒"在正常打字节奏里太常见了，等于一直在抢）
      3. 进入前记下光标位置；退出时无论成败都 SetCursorPos 复位
      4. 退出时把前台还给原来的窗口
      5. 操作期间用 InputWatch 持续监控，用户一动 g.check() 立刻返回 False
    """

    def __init__(self, wc, allow=True, idle_threshold=90.0, restore=True,
                 log=None, restore_cursor=True):
        self.wc = wc
        self.allow = allow
        self.idle_threshold = idle_threshold
        self.restore = restore
        self.restore_cursor = restore_cursor
        self.log = log or (lambda m: None)
        self.ok = False
        self.reason = ''
        self.stole = False
        self.restored = True
        self.prev_fg = 0
        self.prev_cursor = None
        self.cursor_restored = True
        self.watch = None
        self._t0 = 0.0

    def __enter__(self):
        self._t0 = time.time()
        if not self.allow:
            self.reason = ('配置里已禁止抢焦点'
                           '（safety.allow_foreground_steal=false）')
            return self
        # ★ 先记光标，再做任何可能移动光标的动作
        self.prev_cursor = winenv.get_cursor_pos()
        if not self.wc.ensure():
            self.reason = '找不到微信窗口'
            return self
        # ★ 核心安全阀：用 activity.idle() 而不是裸的 GetLastInputInfo，
        #   否则我们自己刚才点的那一下会被算成"用户正在操作"，误伤下一次操作。
        idle = self.wc.activity.idle()
        if idle >= 0 and idle < self.idle_threshold:
            self.reason = ('用户正在使用电脑（已停手 %.0fs，需要 %.0fs 才动手），'
                           '本次不发，转入待发队列'
                           % (idle, self.idle_threshold))
            return self
        self.prev_fg = winenv.get_foreground()
        # ★ 只有 idle 闸通过之后，才允许把最小化的窗口还原出来。
        #   顺序很重要：先记 prev_fg（还原会改变前台），再还原，再切前台。
        #   这样"用户在电脑前 → 窗口永远不会跳出来"就有了硬保证。
        try:
            self.wc.revive_for_action()
        except Exception as e:
            self.log('还原微信窗口失败（继续尝试切前台）：%r' % (e,))
        if not winenv.set_foreground(self.wc.hwnd):
            self.reason = '切换前台失败（被系统拒绝）'
            return self
        self.stole = True
        self.wc.stat_steals += 1
        self.ok = True
        # 建立实时监控基线（此时窗口已在前台）
        self.watch = winenv.InputWatch(self.wc.activity)
        time.sleep(0.10)
        return self

    def check(self, what=''):
        """操作中途自查：用户回来了没有。"""
        if not self.ok:
            return False
        if self.watch is None:
            return True
        return self.watch.check(what)

    def mark_own(self):
        """我们自己完成一次模拟输入后调用，刷新监控基线（避免自伤）。"""
        self.wc.activity.mark_own_input()
        if self.watch is not None:
            self.watch.reset()

    @property
    def elapsed(self):
        return time.time() - self._t0 if self._t0 else 0.0

    def _restore_cursor(self):
        if not (self.restore_cursor and self.prev_cursor):
            return
        try:
            now = winenv.get_cursor_pos()
            if now and now == self.prev_cursor:
                return              # 没动过，不用复位
            if winenv.set_cursor_pos(self.prev_cursor):
                self.cursor_restored = True
            else:
                self.cursor_restored = False
                self.log('警告：光标未能复位到 %s' % (self.prev_cursor,))
        except Exception as e:
            self.cursor_restored = False
            self.log('光标复位异常：%r' % (e,))

    def __exit__(self, exc_type, exc, tb):
        # ★ 先复位光标，再还前台 —— 顺序不能反：
        #   还前台时系统也可能挪光标，放最后才能盖住。
        if self.stole:
            self._restore_cursor()
        if self.stole and self.restore:
            target = self.prev_fg
            if target and target != self.wc.hwnd and winenv.is_alive(target):
                if not winenv.set_foreground(target):
                    self.restored = False
                    self.log('警告：前台未能还原到原窗口 hwnd=%d' % target)
            else:
                self.restored = True
            # 还完前台再补一次光标复位（防御系统在切窗时挪动光标）
            self._restore_cursor()
        return False      # 不吞异常


class WeChat(object):
    def __init__(self, cfg=None, log=None):
        self.cfg = cfg or {}
        self.log = log or (lambda m: None)
        self.hwnd = 0
        self.lay = None
        self._last_size = None
        self._last_sig = None       # 消息区指纹（旧基线）
        self._last_fsig = None      # 整窗指纹（含会话列表，见 poll_changed 说明）
        self._last_nudge_ts = 0.0   # 上次"强制重绘探针"的时间（节流用）
        self.activity = winenv.UserActivity()   # 区分真实输入 vs 自己的模拟输入
        ecfg = (cfg or {}).get('engine') or {}
        # 微信被收进托盘时，要不要主动把它弹出来？
        # 默认 False —— 用户最恨"脚本自己弹窗口"。只有显式开启才动。
        self.revive_hidden = bool(ecfg.get('revive_hidden_window', False))
        # 统计
        self.stat_shots = 0
        self.stat_ocr = 0
        self.stat_sends = 0
        self.stat_steals = 0

    # ------------------------------------------------------------ 定位

    def ensure(self):
        """找到微信主窗口句柄。★ 2026-10-26 重构：只找，绝不动它。

        为什么不再在这里还原窗口（这是本次最重要的一处改动）：
            原实现用 ShowWindow(SW_SHOWNOACTIVATE) 还原最小化窗口，以为
            "NOACTIVATE" 就不会打扰用户。实测打脸 —— 窗口最小化时
            Windows 的还原必然涉及 z-order 变化，实测结果：
              · GetForegroundWindow 从 WorkBuddy 变成微信
              · 光标从 (1044,532) 被吸到 (1385,803)
            也就是说"只想截个图"这一步，就已经把用户的电脑抢走了。
            这正是用户抱怨的「鼠标都用不了」的**真正根因**。

        现在的分工：
            ensure()      → 只定位句柄，零副作用
            shot()        → 后台 PrintWindow；最小化时截不到就认输，不还原
            FocusSteal    → 只有 idle 闸通过（用户确实不在）才允许还原+切前台
        """
        if self.hwnd and winenv.is_alive(self.hwnd):
            return True
        m = winenv.find_wechat_main()
        if not m:
            self.hwnd = 0
            return False
        self.hwnd = m['hwnd']
        self._last_size = None
        return True

    def revive_for_action(self):
        """把最小化的微信还原出来（**只允许在 FocusSteal 闸内调用**）。

        独立成一个方法，是为了让"动窗口"这件事只有一个入口，
        以后 review 的时候一眼能看出谁在碰窗口。
        """
        if not self.hwnd:
            return False
        if winenv.is_iconic(self.hwnd):
            winenv.restore_no_activate(self.hwnd)
            winenv.wait_window_ready(self.hwnd)
            return True
        if not winenv.is_visible(self.hwnd) and self.revive_hidden:
            winenv.restore_no_activate(self.hwnd)
            winenv.wait_window_ready(self.hwnd)
            return True
        return False

    def alive(self):
        return bool(self.hwnd) and winenv.is_alive(self.hwnd)

    # ------------------------------------------------------------ 截图

    def shot(self, force_restore=False):
        """后台截图。返回 (image, meta)。**绝不还原窗口、绝不抢焦点**。

        ★ 2026-10-26：force_restore 默认从 True 改成 False。
          原来"截图前先还原窗口"会顺带把微信顶到前台并把光标吸过去，
          等于每截一次图就打扰用户一次（读消息是每 0.5~1.5 秒一次）。
          现在最小化就截不到 —— 截不到就当作"本轮没有可读内容"，直接跳过，
          等用户回来自己打开微信（微信本来就会弹通知）。
        """
        if not self.ensure():
            return None, {'ok': False, 'err': '找不到微信窗口'}
        if winenv.is_iconic(self.hwnd):
            return None, {'ok': False, 'err': '微信窗口已最小化（不主动还原，避免打扰）',
                          'iconic': True}
        img, meta = capture.capture_verified(self.hwnd,
                                             restore_first=force_restore)
        self.stat_shots += 1
        if img is not None:
            if self._last_size != img.size:
                lay = layout_mod.from_config(self.cfg, img.size[0],
                                             img.size[1])
                # ★ 实测输入框顶边，修正"消息区 / 输入框"的分界线。
                #   为什么必须实测：输入框高度是**固定像素**，不是固定比例，
                #   窗口一变高，按比例算的分界线就切进最后一条消息里
                #   （详见 layout.py 模块注释里的实测数据）。
                #   实测失败就用配置默认值 —— 宁可回到旧行为，
                #   也不要因为一次测量失败把分界线放到离谱的位置。
                try:
                    top = layout_mod.detect_input_top(img, lay)
                except Exception as e:
                    top = None
                    self.log('输入框顶边实测异常（用默认值）：%r' % (e,))
                if top:
                    if lay.set_input_h_px(img.size[1] - top):
                        self.log('输入框顶边实测 y=%d → 分界线 y=%d'
                                 '（默认值算出来是 y=%d）'
                                 % (top, lay.msg_y1_px,
                                    img.size[1] - int(lay.r.get('input_h', 200))))
                    else:
                        self.log('输入框顶边实测 y=%d 超出合理范围，忽略' % top)
                else:
                    self.log('输入框顶边实测失败，用默认值 y=%d' % lay.msg_y1_px)
                self.lay = lay
                self._last_size = img.size
                self.log('窗口尺寸 %dx%d，区域已重算' % img.size)
        return img, meta

    def layout(self, img):
        if self.lay is None or self.lay.w != img.width or self.lay.h != img.height:
            self.lay = layout_mod.from_config(self.cfg, img.width, img.height)
        return self.lay

    # ------------------------------------------------------------ 读取

    def _ocr_region(self, img, region, min_score=0.45):
        self.stat_ocr += 1
        boxes = ocr.ocr_boxes(img.crop(region), offset=(region[0], region[1]))
        return [b for b in boxes
                if b.score >= min_score and plausible_text_box(b)]

    def chat_title(self, img=None):
        """当前会话对象的名字。群聊会带上 (人数)。"""
        if img is None:
            img, _ = self.shot()
            if img is None:
                return ''
        lay = self.layout(img)
        boxes = self._ocr_region(img, lay.chat_title)
        if not boxes:
            return ''
        # 标题在左上角，取最靠左上的那几块拼起来
        boxes = ocr.sort_reading_order(boxes)
        # 过滤掉右上角的窗口按钮（×、—、□ 之类）
        cand = [b for b in boxes
                if b.x0 < lay.w * 0.80 and len(b.text.strip()) >= 1]
        # ★ 剔掉标题栏右侧的时间戳块（'14:18'）。
        #   不剔的话 contact 会变成 '<PRIVATE_INFO> (张三李四) 14:18' ——
        #   和会话列表里读出来的名字对不上（那边还带全角括号和截断），
        #   去重 key 也会随时间漂移（2026-09-29 修）。
        import re as _re
        cand = [b for b in cand
                if not _re.match(r'^\d{1,2}:\d{2}$', b.text.strip())]
        if not cand:
            return ''
        cand = sorted(cand, key=lambda b: (b.y0, b.x0))[:3]
        return ocr.text_of(sorted(cand, key=lambda b: b.x0))

    def is_group(self, title=None):
        t = title if title is not None else self.chat_title()
        # 群聊标题形如 "XXX群(500)" / "XXX(12)"
        import re
        return bool(re.search(r'\(\d+\)\s*$', t.strip()))

    def read_messages(self, img=None, min_score=0.45, detect_visual=True):
        """读当前会话的消息列表，返回按从上到下排序的 Message 列表。

        方向判定：消息气泡一定贴着某一侧。
          - 贴左（left_gap 小）→ 对方发的 incoming
          - 贴右（right_gap 小）→ 自己发的 outgoing
          - 左右差不多居中 → 系统提示（撤回/时间戳）

        ★ 三件容易踩的事，都在这里处理了：

        1) **文件卡片会被 OCR 拆成两行**。实测：
              复习资料.docx W        ← 文件名（末尾 W 是 Word 图标被误读）
              431.8K                 ← 文件大小
           不合并的话，引擎会拿 "431.8K" 当消息内容去回复。所以这里把
           "含文件名的行 + 紧跟的尺寸行"合并成一条 `[文件] 复习资料.docx`。

        2) **图片消息根本没有文字**。对方只发一张图时 OCR 读不到任何东西，
           这条消息就"不存在"了 —— 引擎会以为最后一条还是旧消息，于是
           完全不回复（实测过的真实故障）。所以补一路 `detect_visual`：
           在消息区找"有视觉内容但没有文字"的块，当作一条消息补进去。

        3) **类型要标出来**。微信把非文字消息渲染成 [图片]/[文件]/[动画表情]
           这类占位文字，用 classify_kind 认出来，存库和面板都能用。
        """
        if img is None:
            img, _ = self.shot()
            if img is None:
                return []
        lay = self.layout(img)
        region = lay.message_list
        boxes = self._ocr_region(img, region, min_score)

        pl, pr = region[0], region[2]
        width = float(pr - pl)

        lines = []
        if boxes:
            raw_lines = ocr.group_lines(boxes, tol=12)
            for ln in raw_lines:
                text = ' '.join(b.text for b in ln).strip()
                if not text:
                    continue
                lines.append({
                    'text': text,
                    'x0': min(b.x0 for b in ln),
                    'x1': max(b.x1 for b in ln),
                    'y0': min(b.y0 for b in ln),
                    'y1': max(b.y1 for b in ln),
                })
            lines.sort(key=lambda d: d['y0'])
            lines = self._merge_file_cards(lines)

        msgs = []
        for d in lines:
            text = d['text']
            x0, x1 = d['x0'], d['x1']
            y0, y1 = d['y0'], d['y1']
            lg = x0 - pl
            rg = pr - x1
            diff = abs(lg - rg)

            # 方向判定。实测本机数据：
            #   系统提示（撤回/时间戳）严格居中，|lg-rg| 只有 28~30px
            #   真实消息气泡一定贴某一侧，|lg-rg| 最小也有 85px
            # 一开始阈值取 0.10*width(=108)，结果一条长消息（|lg-rg|=85）
            # 被误判成系统消息。收紧到 0.05*width(=54)，两边余量都够。
            if diff < 0.05 * width:
                side = 'system'
            else:
                side = 'incoming' if lg < rg else 'outgoing'
            # 再兜一层：文本本身就是系统话术的，直接判系统
            if _is_system_text(text):
                side = 'system'
            msgs.append(Message(text, side, x0, y0, x1, y1))

        # ---- 补上"没有文字但有内容"的消息（图片/表情/卡片）----
        if detect_visual:
            msgs.extend(self._visual_messages(img, lines, pl, pr))
            msgs.sort(key=lambda m: m.y0)
        return msgs

    def _merge_file_cards(self, lines):
        """把"文件名行 + 紧跟的尺寸行"合并成一条 [文件] xxx。

        实测原始 OCR：
            装配式混凝土建筑施工_期末     ← 卡片标题
            复习资料.docx W              ← 文件名（W 是图标误读）
            431.8K                       ← 大小
        合并后：[文件] 复习资料.docx
        """
        out = []
        i = 0
        n = len(lines)
        while i < n:
            cur = dict(lines[i])
            fname = find_filename(cur['text'])
            if fname:
                size = ''
                j = i + 1
                # 往下看一两行，找紧跟的尺寸
                if j < n and is_file_size(lines[j]['text']):
                    size = lines[j]['text'].strip()
                    j += 1
                merged = '[文件] %s' % fname
                if size:
                    merged += ' (%s)' % size
                cur['text'] = merged
                # 合并后的包围盒要把尺寸行也框进去，否则位置判定会偏
                if size:
                    cur['y1'] = max(cur['y1'], lines[j - 1]['y1'])
                    cur['x0'] = min(cur['x0'], lines[j - 1]['x0'])
                    cur['x1'] = max(cur['x1'], lines[j - 1]['x1'])
                out.append(cur)
                i = j
                continue
            # 孤零零的尺寸行（找不到文件名）→ 丢掉，别让它变成"消息内容"
            if is_file_size(cur['text']):
                i += 1
                continue
            out.append(cur)
            i += 1
        return out

    # ---- 无文字内容块（图片 / 表情 / 卡片）----

    def message_background(self, img, region):
        """估计消息区的背景色 —— 取**众数**，不是均值也不是边缘中位数。

        ★ 为什么必须用众数：微信有深色模式。浅色模式背景是浅灰（#EDEDED 附近），
          深色模式是近黑（#1E1E1E 附近）。用"边缘几列的中位数"估背景会踩坑 ——
          实测深色模式下聊天面板左右边缘有渐变/边框，估出来的背景色是 (57,57,57)，
          跟真正的背景 (30,30,31) 差了 27，于是整块面板都被算成"有内容"。
          众数不受边框和内容影响，两种主题都稳。
        """
        x0, y0, x1, y1 = region
        arr = np.asarray(img.crop((x0, y0, x1, y1)).convert('RGB'))
        # 量化到 8 的倍数再统计，避免抗锯齿把同一片背景拆成很多种颜色
        q = (arr // 8).reshape(-1, 3)
        keys = (q[:, 0].astype(np.int32) << 16) | \
               (q[:, 1].astype(np.int32) << 8) | q[:, 2].astype(np.int32)
        vals, counts = np.unique(keys, return_counts=True)
        k = int(vals[int(np.argmax(counts))])
        # 返回普通 tuple 而不是 np.array：numpy 2.x 的 repr 是 np.int64(28)，
        # 打进日志和面板里很难看，而且 tuple 照样能参与 numpy 广播。
        return ((k >> 16) & 0xFF) * 8 + 4, ((k >> 8) & 0xFF) * 8 + 4, (k & 0xFF) * 8 + 4

    def visual_blocks(self, img, region=None, min_h=28, min_w=40,
                      solid=0.9, tol=22, min_block=80):
        """找消息区里"成块的实心内容"（图片 / 表情 / 卡片都算）。

        返回 [{'y0','y1','x0','x1','fill'}]，按 y 排序。

        ★ 算法：滑动窗口 + 积分图。判据就一句话 ——
          "**有没有一个 min_h x min_w 的窗口，里面 90% 的像素都不是背景色？**"
          有 → 那里就是一块实心内容。

        为什么不用"逐行覆盖率剖面"（第一版就是这么写的，后来换掉了）：
          剖面法按行统计覆盖率，再把"覆盖到的列"从最左到最右连成一个框，
          最后要求整框实心度 >= 0.35。毛病出在**框会被旁边的文字撑大**：
          拿真实的会话列表一试（头像 + 名字 + 预览三样挨在一起），
          框从头像一直延伸到名字末尾，实心度被文字稀释到 0.35 以下，
          9 个头像只检出 3 个，而且检出框的右边界还跑进了文字区。
          新算法不受"旁边有什么"影响：窗口必须自己就是实心的。

        为什么这样能区分"实心内容"和"文字"：
          文字的笔画细、字距行距都是背景色，任何 28x40 的窗口里
          墨迹占比也就 25%~35%，永远到不了 90%。
          而图片、表情、头像的内部到处都是 90%+ 的窗口。

        min_block 这道闸是专门防**群聊头像**的：微信在群聊里会给每条消息
        旁边画一个约 36~48px 的头像，它在像素上也是一块实心内容。
        如果不管，头像会被当成"一条没有文字的消息"，引擎就会回一句
        "收到" —— 对着头像说话，很蠢。所以要求块至少有一条边 >= 80px
        （微信里的图片缩略图至少 100px，语音条 200x40，都过得了）。
        宁可漏掉一个特别小的图，也不要对着头像说话。
        """
        if region is None:
            region = self.layout(img).message_list
        x0, y0, x1, y1 = region
        arr = np.asarray(
            img.crop((x0, y0, x1, y1)).convert('RGB')).astype(np.int16)
        bg = self.message_background(img, region)
        mask = np.abs(arr - bg).max(axis=2) > tol
        H, W = mask.shape
        if H < min_h or W < min_w:
            return []

        # 积分图：一次算完所有 min_h x min_w 窗口里"非背景像素"的个数
        ii = mask.astype(np.int32).cumsum(axis=0).cumsum(axis=1)
        ii = np.pad(ii, ((1, 0), (1, 0)))
        s = (ii[min_h:, min_w:] - ii[:-min_h, min_w:]
             - ii[min_h:, :-min_w] + ii[:-min_h, :-min_w])
        need = int(np.ceil(solid * min_h * min_w))
        okmap = s >= need          # shape = (H-min_h+1, W-min_w+1)

        rowany = okmap.any(axis=1)
        blocks = []
        start = None
        blank = 0
        for i, v in enumerate(rowany):
            if v:
                if start is None:
                    start = i
                blank = 0
            else:
                if start is not None:
                    blank += 1
                    if blank >= 3:
                        b = self._box_from_solid(mask, okmap, (start, i - blank),
                                                 x0, y0, min_h, min_w, min_block)
                        if b:
                            blocks.append(b)
                        start = None
                        blank = 0
        if start is not None:
            b = self._box_from_solid(mask, okmap, (start, len(rowany) - 1),
                                     x0, y0, min_h, min_w, min_block)
            if b:
                blocks.append(b)
        return blocks

    @staticmethod
    def _box_from_solid(mask, okmap, seg, x0, y0, min_h, min_w, min_block):
        """把"实心窗口段"换算成像素包围盒。"""
        a, b = seg
        cols = np.nonzero(okmap[a:b + 1, :].any(axis=0))[0]
        if len(cols) == 0:
            return None
        cx0, cx1 = int(cols.min()), int(cols.max())
        # 窗口坐标 -> 像素坐标：右下角要往外展开 min_h-1 / min_w-1
        px0, px1 = x0 + cx0, x0 + cx1 + min_w - 1
        py0, py1 = y0 + a, y0 + b + min_h - 1
        w = px1 - px0 + 1
        h = py1 - py0 + 1
        if max(w, h) < min_block:
            # 太小 → 多半是群聊消息旁边的头像，不是内容块（见 visual_blocks）
            return None
        fill = float(mask[a:b + min_h, cx0:cx1 + min_w].mean())
        return {'y0': py0, 'y1': py1, 'x0': px0, 'x1': px1,
                'fill': round(fill, 3)}

    def _visual_messages(self, img, text_lines, pl, pr):
        """把"没有对应文字"的内容块，补成合成的 Message。

        只补**文字覆盖不到**的块。带文字的块已经由 OCR 那一路处理过了。
        """
        out = []
        try:
            blocks = self.visual_blocks(img)
        except Exception as e:
            self.log('视觉块检测失败（忽略）: %r' % (e,))
            return out

        width = float(pr - pl)
        for b in blocks:
            # 这块里有没有文字行？
            covered = False
            for d in text_lines:
                mid = (d['y0'] + d['y1']) / 2.0
                if b['y0'] - 4 <= mid <= b['y1'] + 4:
                    covered = True
                    break
            if covered:
                continue
            # 没文字 → 是一条非文字消息
            h = b['y1'] - b['y0'] + 1
            w = b['x1'] - b['x0'] + 1
            kind, label = self._guess_visual_kind(w, h, b['fill'])
            lg = b['x0'] - pl
            rg = pr - b['x1']
            side = 'incoming' if lg < rg else 'outgoing'
            if abs(lg - rg) < 0.05 * width:
                side = 'system'
            out.append(Message('[%s]' % label, side, b['x0'], b['y0'],
                               b['x1'], b['y1'], kind=kind, synthetic=True))
        return out

    @staticmethod
    def _guess_visual_kind(w, h, fill):
        """从块的形状猜是图片还是表情。

        ★ 说实话这一步是**猜**的：OCR 读不到字，光看形状区分不了
          "照片缩略图"和"贴图表情"。判据只能粗略（下面括号里是实测尺寸）：
            - 又矮又宽（高 < 50 且宽 > 80）  → 语音条
            - 最短边 < 80                    → 太小，什么都不敢说
            - 长边 <= 170 且接近正方形       → 表情（微信贴纸约 120~150px）
            - 否则够大                       → 图片
          所以调用方要按"不确定"来对待它，见 engine 里的 kind 策略：
          默认对这类消息只做**简短回应**，绝不去猜内容。
        """
        if h < 50 and w > 80:
            return 'voice', '语音'
        # 太小的块：可能是小图标、也可能是表情的一角，认不出来就别说
        if min(w, h) < 80:
            return 'unknown', '非文字消息'
        if max(w, h) <= 170 and abs(w - h) <= 45:
            return 'sticker', '表情'
        if w >= 90 and h >= 90:
            return 'image', '图片'
        return 'unknown', '非文字消息'


    def sessions(self, img=None, min_score=0.45):
        """读左侧会话列表。返回 [{'name','preview','time','cy','y0','y1'}]

        一个会话条目占两行（上行=名字+时间，下行=消息预览），行距约 30px，
        而相邻条目之间的空隙约 38px。所以先把 OCR 结果按"垂直空隙"聚成条目：
        空隙小（<12px）→ 同一条目；空隙大 → 下一条目。
        """
        if img is None:
            img, _ = self.shot()
            if img is None:
                return []
        lay = self.layout(img)
        boxes = self._ocr_region(img, lay.session_items, min_score)
        if not boxes:
            return []
        x_right = lay.session_list[2]

        lines = ocr.group_lines(boxes, tol=8)
        lines.sort(key=lambda ln: min(b.y0 for b in ln))

        # 按垂直空隙合并成条目
        items = []
        for ln in lines:
            y0 = min(b.y0 for b in ln)
            y1 = max(b.y1 for b in ln)
            if items and (y0 - items[-1]['y1']) <= 12:
                items[-1]['lines'].append(ln)
                items[-1]['y1'] = max(items[-1]['y1'], y1)
            else:
                items.append({'lines': [ln], 'y0': y0, 'y1': y1})

        rows = []
        for it in items:
            first = it['lines'][0]
            name_b = None
            time_b = None
            for b in sorted(first, key=lambda b: b.x0):
                if b.x0 > x_right * 0.76 or _is_time_like(b.text):
                    time_b = b
                elif name_b is None:
                    name_b = b
            if name_b is None:
                continue
            preview = ' '.join(
                b.text for ln in it['lines'][1:] for b in
                sorted(ln, key=lambda b: b.x0))
            rows.append({
                'name': name_b.text,
                'preview': preview.strip(),
                'time': time_b.text if time_b else '',
                # 预览里带的类型标记（[图片]/[动画表情]/[链接]/[@所有人]...）
                # auto 模式下据此提前知道"对方最后发的是什么"，不用切过去再猜
                'preview_kind': classify_kind(preview),
                'y0': it['y0'], 'y1': it['y1'],
                'cy': (it['y0'] + it['y1']) // 2,
            })
        return rows

    def input_text(self, img=None, min_score=0.45):
        """输入框里现在的文字（用来确认我们粘进去的字真的进去了）。

        ★ 只看"文字区"（lay.input_text_zone），不含底部那排图标。
        原来排除图标用的是**比例**（cy > 顶边 + 0.72*高度），分界线一改
        这个阈值就跟着漂，实测放行了图标行，把表情/文件夹/剪刀/麦克风
        读成了 '日 ～φ' 这种垃圾 —— 而"输入框里有什么"是判断
        "我们粘的字到底进去没有"的唯一依据，读错就等于判断错。
        现在改成按**像素**排除底部 icon_h 那一带（图标行是固定像素高度）。
        """
        if img is None:
            img, _ = self.shot()
            if img is None:
                return ''
        lay = self.layout(img)
        zone = lay.input_text_zone
        boxes = self._ocr_region(img, zone, min_score)
        keep = []
        for b in boxes:
            if b.text.strip() in ('发送',):
                continue
            if len(b.text.strip()) <= 1 and b.w < 40:
                continue
            keep.append(b)
        return ocr.text_of(ocr.sort_reading_order(keep))

    # ------------------------------------------------------- 未读红点

    def unread_rows(self, img, rows=None, min_px=30):
        """在会话列表里找带未读红点的条目。

        ★ 这个函数被两次误报教育过，两次教训都写在下面：

        第一次：「<PRIVATE_INFO>」头像是穿红衣服的人。一开始对整个头像框统计红色像素，
          数到 24 个，误判成未读 → 改成只看**头像右上角**那一小块。

        第二次：「微信游戏」头像是四色风车（含一片红花瓣）。收紧到"右上角"
          之后仍误报 47 个红像素 —— 因为代码把头像的 x 范围假设成
          list_x0+8 起、宽 70（=98..168），而**实测头像其实在 x=119..172**。
          假设位置偏左了 21px，所谓"右上角"实际盖在了头像中部，
          正好罩住那片红花瓣。

        第三次：搜索区左边缘偶尔蹭到头像里的零散红像素（实测某行原图里
          就有 3 个）。直接取"所有红像素的包围盒"时，这 3 个散点把包围盒
          从 12x12 撑到 26x22，填充率被稀释到 0.20，一个真实的 12x12 角标
          （112 像素）反而被"不够紧凑"这条规则误杀。
          → 改成先按 8 邻域**分块**，只看最大那一块，散点自然被忽略。

        所以现在头像几何完全按实测来，并集中放在 layout.avatar_box /
        layout.badge_box 里（比例制，换分辨率也不会错）：
            头像 = 54x54，左边界距会话列表左边 29px，顶边 = 条目 y0 + 1
            角标 = 头像右上角，12x12 的圆点，x 167..178、y 头像顶-6..+5

        实测结果（本机 9 个会话）：
            微信游戏  误报 47 → 0
            粤海代理课程主理人 / 公众号 / 腾讯新闻  真角标 128 / 121 / 122 全部命中

        注意：红点检测精度高，但召回依赖微信真的画了角标。所以引擎里还会
        叠加一路"会话预览文字变化"信号一起判断，见 engine.diff_sessions。
        """
        if img is None:
            return []
        lay = self.layout(img)
        if rows is None:
            rows = self.sessions(img)
        if not rows:
            return []

        out = []
        for r in rows:
            box = lay.badge_box(r['y0'])
            blobs = self.red_blobs(img, box)
            if not blobs:
                continue
            # ★ 只看**最大的一块**，忽略散点。
            #   实测踩过：搜索区左边缘偶尔蹭到头像里的红（那一行原图里
            #   本来就有 3 个红像素）。如果直接拿"所有红像素的包围盒"，
            #   这 3 个散点会把包围盒从 12x12 撑到 26x22，填充率被稀释到
            #   0.20，一个真实角标（112 像素）就被"不够紧凑"误杀了。
            area, bb = blobs[0]
            if area < min_px:
                continue
            bw = bb[2] - bb[0] + 1
            bh = bb[3] - bb[1] + 1
            # 角标是个紧凑的小方块/圆点（实测 12x12；计数角标会宽一些）。
            if bw < 7 or bh < 7:
                continue
            if area < 0.45 * bw * bh:
                continue
            d = dict(r)
            d['red_px'] = area
            d['badge_box'] = bb
            out.append(d)
        return out

    # ---- 红色像素：取点 + 分块 ----

    def red_points(self, img, region):
        """返回区域里所有"微信红"像素的**绝对坐标**列表。

        微信未读角标是 #FA5151 = (250,81,81)。判定条件
        r>190 / g<125 / b<125 / r-g>70 能稳定命中它，
        同时排除掉大部分普通照片里的红。
        """
        x0, y0, x1, y1 = [int(v) for v in region]
        x0 = max(0, x0)
        y0 = max(0, y0)
        x1 = min(img.width, x1)
        y1 = min(img.height, y1)
        if x1 - x0 < 4 or y1 - y0 < 4:
            return []
        crop = img.crop((x0, y0, x1, y1)).convert('RGB')

        if np is not None:
            arr = np.asarray(crop).astype(np.int16)
            r_, g_, b_ = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
            m = (r_ > 190) & (g_ < 125) & (b_ < 125) & ((r_ - g_) > 70)
            ys, xs = np.nonzero(m)
            return [(x0 + int(a), y0 + int(b)) for a, b in zip(xs, ys)]

        px = crop.load()
        out = []
        for yy in range(crop.height):
            for xx in range(crop.width):
                r_, g_, b_ = px[xx, yy]
                if r_ > 190 and g_ < 125 and b_ < 125 and (r_ - g_) > 70:
                    out.append((x0 + xx, y0 + yy))
        return out

    def red_blobs(self, img, region):
        """把区域里的红像素按 8 邻域聚成块。

        返回 [(面积, (x0,y0,x1,y1)), ...]，按面积从大到小。
        """
        pts = self.red_points(img, region)
        if not pts:
            return []
        pool = set(pts)
        blobs = []
        while pool:
            seed = pool.pop()
            stack = [seed]
            minx = maxx = seed[0]
            miny = maxy = seed[1]
            n = 0
            while stack:
                x, y = stack.pop()
                n += 1
                if x < minx:
                    minx = x
                elif x > maxx:
                    maxx = x
                if y < miny:
                    miny = y
                elif y > maxy:
                    maxy = y
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        if dx == 0 and dy == 0:
                            continue
                        p = (x + dx, y + dy)
                        if p in pool:
                            pool.discard(p)
                            stack.append(p)
            blobs.append((n, (minx, miny, maxx, maxy)))
        blobs.sort(key=lambda b: -b[0])
        return blobs

    def red_blob(self, img, region):
        """最大红块的 (面积, 包围盒)；没有就返回 (0, None)。"""
        blobs = self.red_blobs(img, region)
        if not blobs:
            return 0, None
        return blobs[0]

    def red_pixel_count(self, img, region):
        """最大红块的面积。"""
        return self.red_blob(img, region)[0]

    # ------------------------------------------------------- 变化检测

    def message_signature(self, img):
        """消息区指纹，用来判断"有没有新消息"而不用跑 OCR。"""
        lay = self.layout(img)
        return capture.region_signature(img, lay.message_list, grid=32)

    def _full_signature(self, img):
        """整窗指纹。比消息区宽 —— 会话列表的未读红点/预览文字变化也算。

        ★ 为什么要多这一路（2026-09-29 实测）：
            只盯消息区时，"别的会话来了消息"这件事**完全看不见** ——
            新消息只改左侧列表，消息区没动。auto 模式就永远发现不了。

        ⚠️ 注意：整窗签名的**平均差**比消息区还差（背景更大、稀释更狠），
           所以必须配合 signature_max_diff 用（它只看最剧烈的一格，
           不受区域大小影响）。这两者是配套的，别拆开用。
        """
        return capture.region_signature(
            img, (0, 0, img.width, img.height), grid=32)

    def poll_changed(self, img, tol=None):
        """返回 (是否变化, 新签名)。第一次调用总返回 True。

        ★★ 判据说明（2026-09-29 重大修正）★★

        原实现用"平均绝对差 > 3.0"判变化，会**漏掉短消息**：
            一条"你好"/"在吗"这种两三个字的气泡，在消息区（1078x883）
            降采样到 32x32 后，平均下来只有 1.2 左右 —— 低于阈值 3.0，
            于是被判定为"没变化"，引擎跳过 OCR，**永远不回**。
            实测就是这样空转了 374 轮、一条都没回。

        现在改用 capture.signature_max_diff（**最大局部差**）：
            静止画面恒为 0，而 30x20px 的极小变化就有 190 —— 分离度极好。

        同时比【消息区】+【整窗】两路，任一变化就算变化（取并集，宁多勿漏）。

        默认 tol 从 capture.signature_changed 取（40），可由 config 覆盖。
        """
        if tol is None:
            tol = float(self.cfg.get('engine', {}).get('sig_tol', 40) or 40)
        sig = self.message_signature(img)
        fsig = self._full_signature(img)

        if self._last_sig is None or self._last_fsig is None:
            self._last_sig = sig
            self._last_fsig = fsig
            return True, sig

        changed = (capture.signature_changed(self._last_sig, sig, tol)
                   or capture.signature_changed(self._last_fsig, fsig, tol))
        self._last_sig = sig
        self._last_fsig = fsig
        return changed, sig

    def refresh_signature(self):
        """清掉指纹基线。下次 poll_changed 一定返回 True。

        用途：发送完消息后调用 —— 我们自己刚改动了画面，
        旧基线已经没意义了，必须重新建立，否则下一轮会
        误判成"没变化"从而漏掉对方随后的回复。
        """
        self._last_sig = None
        self._last_fsig = None

    # ------------------------------------------------------- 真实鼠标点击

    def click_at(self, x, y, restore_cursor=True):
        """在窗口客户区坐标 (x,y) 做一次真实点击。

        为什么必须用真实鼠标而不是 PostMessage？—— 实测过两轮：
          - PostMessage(WM_LBUTTONDOWN/UP) 投递给微信 4.x：输入框区域像素
            差异 **0**，会话不切换；再投 WM_CHAR 也是 **0**。
          - UIA：微信是 Qt5.15.14 自绘，控件树只有 1 个节点（Pane），
            连输入框都看不到；MSAA 的 IAccessible 子节点全是空壳。
        也就是说微信 4.x 根本不给后台输入通道，只能用真实光标。

        ★ 2026-10-26：加了光标复位。点完立刻把鼠标挪回原处，
          鼠标"离开原位"的时间窗口 < 60ms，用户几乎不可感知。
          这不是理论 —— 是这条路上唯一能做的补偿，必须做到。
        """
        l, t, _, _ = winenv.get_rect(self.hwnd)
        self.activity.mark_own_input()
        prev = winenv.get_cursor_pos() if restore_cursor else None
        try:
            import pyautogui
            pyautogui.FAILSAFE = True      # 保命机制：鼠标甩到屏幕角就中断
            pyautogui.PAUSE = 0.02
            pyautogui.click(int(l + x), int(t + y))
            return True
        except Exception as e:
            self.log('真实点击失败: %r' % (e,))
            return False
        finally:
            # 无论成败都把光标放回去
            if prev:
                winenv.set_cursor_pos(prev)
                self.activity.mark_own_input()

    # ------------------------------------------------------------ 发送

    def send_text(self, text, allow_focus_steal=False, idle_threshold=90.0,
                  restore_focus=True, dry_run=True, use_mouse_click=False,
                  max_seconds=4.0):
        """把 text 发到当前会话。

        默认 use_mouse_click=False：切前台后直接 Ctrl+V。
        微信主窗口被激活时输入框通常自动获得焦点，所以多数情况下
        连鼠标都不用动，只走键盘 —— 对用户干扰最小。

        ★★ 发完必须回头验证（2026-09-29 复查新增）★★

        原来这里是"按下回车就 return 成功"。这是典型的**假成功**：
            pyautogui.press('enter') 不报错，只代表"按键发出去了"，
            不代表消息真的进了微信、真的发出去了。

        实际会漏掉的失败（都返回 True，但消息根本没发）：
          - 抢到前台了，但**焦点在搜索框**上（用户刚搜过人）：
            Ctrl+V 粘进搜索框、回车变成"搜索"，消息没了
          - 输入框里有**残留内容**：新消息被追加在后面然后一起发出去
          - 发送瞬间用户抢回前台：Ctrl+V 落到了别的窗口
            —— 这个最危险，消息会粘到别人的聊天框里

        验证方法：回车之后重新截图，OCR 读**输入框区域**。
            - 输入框变空（或只剩占位提示）→ 说明内容确实发出去了 → 成功
            - 输入框里还有我们的文字 → 说明没发出去 → 返回失败并记日志

        为什么用"输入框是否变空"而不是"消息区是否多了一条"：
            消息区新增气泡需要等微信渲染，而且我们自己的气泡和正常的
            位置判定容易混；而"输入框清空"是微信发送成功的**直接后果**，
            信号更干净、更快（0.25s 就能出结果）。
        """
        if not text:
            return SendResult(False, '内容为空')
        if dry_run:
            return SendResult(False, '演练模式（dry_run）：只记录不发送')

        with FocusSteal(self, allow=allow_focus_steal,
                        idle_threshold=idle_threshold,
                        restore=restore_focus, log=self.log) as g:
            if not g.ok:
                return SendResult(False, g.reason)

            try:
                import pyperclip
            except Exception as e:
                return SendResult(False, '缺少 pyperclip: %r' % (e,),
                                  stole_focus=True)

            try:
                pyperclip.copy(text)
                time.sleep(0.06)

                if g.elapsed > max_seconds:
                    return SendResult(False, '超时，放弃发送',
                                      elapsed=g.elapsed, stole_focus=True)

                # ★ 每步之前自查：用户是不是回来了
                if not g.check('粘贴前'):
                    return SendResult(False, g.watch.reason,
                                      elapsed=g.elapsed, stole_focus=True)

                if use_mouse_click and self.lay is not None:
                    px, py = self.lay.input_click_point
                    self.click_at(px, py)
                    g.mark_own()
                    time.sleep(0.08)

                import pyautogui
                pyautogui.FAILSAFE = True
                pyautogui.PAUSE = 0.02
                g.mark_own()
                pyautogui.hotkey('ctrl', 'v')
                time.sleep(0.12)

                # ★ 粘贴完再自查一次。此刻文字已经在输入框里了，
                #   如果用户回来了，**必须把输入框清空再走** ——
                #   否则残留内容会被下一次发送一起带出去（发错消息）。
                if not g.check('回车前'):
                    self._clear_input_box(pyautogui)
                    return SendResult(False, g.watch.reason,
                                      elapsed=g.elapsed, stole_focus=True)

                g.mark_own()
                pyautogui.press('enter')
                time.sleep(0.12)

                # ★ 回头验证：输入框应该已经空了
                ok, why = self._verify_sent(text)
                if not ok:
                    return SendResult(False, '发送后验证未通过：%s' % why,
                                      elapsed=g.elapsed, stole_focus=True)

                self.stat_sends += 1
                return SendResult(True, '已发送', elapsed=g.elapsed,
                                  stole_focus=True)
            except Exception as e:
                return SendResult(False, '模拟按键失败: %r' % (e,),
                                  elapsed=g.elapsed, stole_focus=True)

    def _clear_input_box(self, pyautogui):
        """清空输入框里残留的草稿（中止发送时用）。

        只走键盘，不碰鼠标。失败也不抛 —— 清不掉比崩溃好，
        上层日志里能看到"可能残留"的警告。
        """
        try:
            self.activity.mark_own_input()
            pyautogui.hotkey('ctrl', 'a')
            time.sleep(0.08)
            self.activity.mark_own_input()
            pyautogui.press('delete')
            time.sleep(0.10)
            self.log('已清空输入框残留草稿')
        except Exception as e:
            self.log('警告：输入框可能残留草稿，清空失败 %r' % (e,))

    # ------------------------------------------------------------ 发送图片
    #
    # 表情包走这条路：图片放剪贴板 → Ctrl+V → 回车。
    # 和发文字是同一套机制，不依赖表情面板，成功率最高。
    # 微信里显示为图片气泡（视觉上就是表情包，但不是"表情"气泡）。
    def send_image(self, path, allow_focus_steal=False, idle_threshold=90.0,
                   restore_focus=True, dry_run=True, max_seconds=8.0):
        """把本地图片作为一条图片消息发到当前会话。"""
        import os as _os

        if not path:
            return SendResult(False, '图片路径为空')
        if dry_run:
            return SendResult(False, '演练模式（dry_run）：只记录不发送')
        if not _os.path.exists(path):
            return SendResult(False, '图片不存在: %s' % path)

        with FocusSteal(self, allow=allow_focus_steal,
                        idle_threshold=idle_threshold,
                        restore=restore_focus, log=self.log) as g:
            if not g.ok:
                return SendResult(False, g.reason)

            try:
                import wxsticker
            except Exception as e:
                return SendResult(False, '缺少 wxsticker: %r' % (e,),
                                  stole_focus=True)

            # 先记一张"发送前"的整窗指纹，发完用来判断到底有没有变化
            img0, _ = self.shot()
            sig0 = self._full_signature(img0) if img0 is not None else None

            if not wxsticker.set_clipboard_image(path):
                return SendResult(False, '设置剪贴板图片失败',
                                  stole_focus=True)
            time.sleep(0.12)

            if g.elapsed > max_seconds:
                return SendResult(False, '超时，放弃发送',
                                  elapsed=g.elapsed, stole_focus=True)

            try:
                import pyautogui
                pyautogui.FAILSAFE = True
                pyautogui.PAUSE = 0.02
                if not g.check('粘贴图片前'):
                    return SendResult(False, g.watch.reason,
                                      elapsed=g.elapsed, stole_focus=True)
                g.mark_own()
                pyautogui.hotkey('ctrl', 'v')
                time.sleep(0.40)          # 图片预览渲染比文字慢，多等一点
                if not g.check('回车发图前'):
                    self._clear_input_box(pyautogui)
                    return SendResult(False, g.watch.reason,
                                      elapsed=g.elapsed, stole_focus=True)
                g.mark_own()
                pyautogui.press('enter')
                time.sleep(0.40)
            except Exception as e:
                return SendResult(False, '模拟按键失败: %r' % (e,),
                                  elapsed=g.elapsed, stole_focus=True)

            # ★ 验证：图片没有"输入框变空"这种干净信号，改用整窗指纹。
            #   画面一点没变 → 基本可以断定没发出去（多半是焦点不在输入框）。
            img1, _ = self.shot()
            sig1 = self._full_signature(img1) if img1 is not None else None
            if sig0 is not None and sig1 is not None and sig0 == sig1:
                return SendResult(False, '发送后画面无变化，可能没发出去',
                                  elapsed=g.elapsed, stole_focus=True)

            self.stat_sends += 1
            return SendResult(True, '图片已发送', elapsed=g.elapsed,
                              stole_focus=True)

    #: 输入框空着时会显示的占位提示。实测本机微信 4.1.15 为
    #: "按住鼠标 语音输入文字"（OCR conf 0.99）。它不是真实内容，
    #: 判定"输入框是否已清空"时必须先把它排除掉。
    _INPUT_PLACEHOLDERS = (
        '按住鼠标 语音输入文字',
        '按住鼠标语音输入文字',
        '按住说话',
        '语音输入文字',
    )

    def _verify_sent(self, sent_text, tries=3):
        """发完之后确认输入框里已经没有我们刚放的文字了。

        返回 (ok, reason)。
          ok=True  → 输入框是空的（或只剩占位提示），判定发送成功
          ok=False → 输入框里还残留着内容，判定发送失败

        ★ 为什么要重试：微信把消息"送上去"到输入框清空之间有几十毫秒的
          UI 延迟。只查一次容易把成功的判成失败。实测 0.25s 后第一次查
          基本就空了；给 3 次、每次间隔 0.25s，总共不到 0.8s。

        ★ 为什么读"输入框的上半部分"（input_text_zone）而不是整个输入框：
          输入框底部有表情/文件/麦克风图标和"发送"按钮，它们会被 OCR
          读成 "日"、"～φ" 这种垃圾字符。input_text_zone 已经把图标行
          排除掉了（layout 里定义的），用它才不会误判。

        ★ 为什么要过滤占位提示（2026-09-29 复查新增）：
          输入框空着时微信会显示灰色提示"按住鼠标 语音输入文字"。
          OCR **能读到它**（实测 conf=0.99），如果不排除，
          空输入框会被当成"有内容"，验证逻辑就会走偏。
        """
        probe = (sent_text or '').strip()
        # 取前 8 个字做特征 —— OCR 对小字号长文本末尾容易翻车，
        # 但开头几个字足够认出"是不是我们刚粘的那句"。
        head = probe[:8]
        last_reason = '读不到输入框'
        for i in range(max(1, tries)):
            time.sleep(0.25)
            img, meta = self.shot()
            if img is None:
                last_reason = '验证时截图失败'
                continue
            try:
                lay = self.layout(img)
                boxes = self._ocr_region(img, lay.input_text_zone)
                txt = (ocr.text_of(boxes) if boxes else '').strip()
            except Exception as e:
                last_reason = '验证时读输入框异常: %r' % (e,)
                continue

            # ---- 先剔除占位提示 ----
            clean = txt
            for ph in self._INPUT_PLACEHOLDERS:
                clean = clean.replace(ph, '')
            clean = clean.strip()

            if not clean:
                return True, '输入框已清空'

            # 输入框里还有字。判断是不是"我们刚粘的那句"：
            #   - 整体高度重合（去掉空白后相等）
            #   - 或者我们的开头几个字出现在里面（OCR 抖动的容忍）
            norm_in = re.sub(r'\s+', '', clean)
            norm_sent = re.sub(r'\s+', '', probe)
            if norm_in == norm_sent:
                last_reason = '输入框里仍是我们刚粘的内容'
                continue
            if head and re.sub(r'\s+', '', head) in norm_in:
                last_reason = '输入框里仍有本次内容的关键片段'
                continue
            # 输入框有别的字（可能是之前残留的草稿）——不算我们的发送失败，
            # 但要记一下，因为这种情况下发出去的可能是"残留+新消息"。
            return True, '输入框已清空（但检测到其它残留文字：%r）' % clean[:20]

        return False, last_reason

    # -------------------------------------------------------- 切换会话

    def open_session(self, name, allow_focus_steal=True, idle_threshold=90.0,
                     restore_focus=True, img=None):
        """切换到指定会话（按名字匹配左侧列表）。

        返回 SendResult（复用同一个结果类型，ok=True 表示切成功了）。
        匹配策略：精确名 > 前缀匹配 > 包含匹配。
        """
        if img is None:
            img, _ = self.shot()
            if img is None:
                return SendResult(False, '截图失败')
        rows = self.sessions(img)
        if not rows:
            return SendResult(False, '读不到会话列表')

        want = (name or '').strip()
        hit = None
        for r in rows:
            if r['name'].strip() == want:
                hit = r
                break
        if hit is None:
            for r in rows:
                if r['name'].strip().startswith(want) and want:
                    hit = r
                    break
        if hit is None:
            for r in rows:
                if want and want in r['name']:
                    hit = r
                    break
        if hit is None:
            return SendResult(False, '会话列表里没找到 %r' % want)

        lay = self.layout(img)
        px, py = lay.session_click_point(hit['cy'])
        with FocusSteal(self, allow=allow_focus_steal,
                        idle_threshold=idle_threshold,
                        restore=restore_focus, log=self.log) as g:
            if not g.ok:
                return SendResult(False, g.reason)
            if not g.check('点击会话前'):
                return SendResult(False, g.watch.reason, stole_focus=True)
            if not self.click_at(px, py):
                return SendResult(False, '点击会话失败', stole_focus=True)
            g.mark_own()
            time.sleep(0.45)
        # ★ 点击完必须**回头验证**标题真的变了（原来这里是无条件 return True）
        return self._verify_switched(hit['name'], want)

    def search_point(self):
        """搜索框的点击点（客户区坐标）。搜索框在会话列表顶部。"""
        lay = self.lay
        if lay is None:
            return (250, 72)
        x0, _, x1, _ = lay.session_list
        return (x0 + int((x1 - x0) * 0.42), int(lay.h * 0.075))

    def open_session_by_search(self, name, allow_focus_steal=True,
                               idle_threshold=90.0, restore_focus=True):
        """用顶部搜索框打开会话。

        用途：白名单里的联系人如果不在左侧可见列表里（列表会随消息滚动），
        就只能靠搜索。流程：点搜索框 → 粘贴名字 → 回车。
        中文没法用模拟键盘直接打，所以走剪贴板 + Ctrl+V。
        """
        if not name:
            return SendResult(False, '名字为空')
        with FocusSteal(self, allow=allow_focus_steal,
                        idle_threshold=idle_threshold,
                        restore=restore_focus, log=self.log) as g:
            if not g.ok:
                return SendResult(False, g.reason)
            try:
                import pyperclip
                import pyautogui
                pyautogui.FAILSAFE = True
                pyautogui.PAUSE = 0.02
            except Exception as e:
                return SendResult(False, '缺少依赖: %r' % (e,), stole_focus=True)

            sx, sy = self.search_point()
            if not g.check('点击搜索框前'):
                return SendResult(False, g.watch.reason, stole_focus=True)
            self.click_at(sx, sy)
            g.mark_own()
            time.sleep(0.35)

            # ★★ 先清空搜索框里可能残留的旧关键词（2026-09-29 修）★★
            #
            #   实测故障：点名用搜索框打开「<PRIVATE_INFO>」之后，再切回原来的会话
            #   「<PRIVATE_INFO> (张三李四)」时切换失败，日志是
            #     "操作后标题仍是 '<PRIVATE_INFO>'（没切过去）"
            #   —— 用户的界面就被留在了别人那里，正是他最讨厌的失控感。
            #
            #   根因：微信**不会**在按下回车打开会话后清空搜索框，
            #   下一次 click 只是把光标放进去，旧词还在。于是 Ctrl+V 变成
            #   「<PRIVATE_INFO><PRIVATE_INFO> (张三李四)」→ 搜不到 → 回车无效 → 标题不变。
            #   （对比证据：15:11 那次搜索前框里是空的，就成功了；
            #     15:32 这次框里残留 '<PRIVATE_INFO>'，7 秒就失败退出。）
            #
            #   修法：点完搜索框先全选 + 删除，再粘贴。Ctrl+A 对
            #   "残留旧词"和"微信自动全选"两种情况都成立。
            if not g.check('清空搜索框前'):
                return SendResult(False, g.watch.reason, stole_focus=True)
            g.mark_own()
            pyautogui.hotkey('ctrl', 'a')
            time.sleep(0.12)
            g.mark_own()
            pyautogui.press('delete')
            time.sleep(0.25)

            if not g.check('搜索粘贴前'):
                return SendResult(False, g.watch.reason, stole_focus=True)
            g.mark_own()
            pyperclip.copy(name)
            pyautogui.hotkey('ctrl', 'v')
            time.sleep(0.7)

            if not g.check('搜索回车前'):
                return SendResult(False, g.watch.reason, stole_focus=True)
            g.mark_own()
            pyautogui.press('enter')
            time.sleep(0.7)
        # ★ 同上：搜索完也必须验证，否则就是"报告搜到了、其实没搜到"
        return self._verify_switched(name, name)

    def _verify_switched(self, shown_name, want):
        """切会话之后**回头验证**标题真的变了。

        ★ 为什么必须验证（2026-09-24 实测挖出来的真 bug）：
            `click_at` 返回 True 只代表"鼠标点下去了"，
            `pyautogui.hotkey` 不报错也只代表"按键发出去了" ——
            都不代表"微信真的换了会话"。

            实测证据：`open_session_by_search('<PRIVATE_INFO>')` 返回
            `SendResult(ok=True, '已搜索并打开 <PRIVATE_INFO>')`，
            但紧接着截图，会话标题**还是原来那个**（`文泳和 ...`）。
            即：**函数在撒谎**。

            这种"假成功"比直接失败危险得多 —— 引擎会以为人已经在
            目标会话里，接着就把回复**发给错误的人**。

        ★ 判定不了就当失败：宁可这一轮跳过，也绝不冒险发错人。
        """
        try:
            time.sleep(0.35)
            img2, _ = self.shot()
            got = self.chat_title(img2) if img2 is not None else ''
        except Exception as e:
            return SendResult(False, '切会话后无法验证：%r' % (e,),
                              stole_focus=True)
        if not got:
            return SendResult(False, '切会话后读不到标题，无法确认是否切过去了',
                              stole_focus=True)
        for probe in (want, shown_name):
            if probe and (probe in got or got in probe):
                return SendResult(True, '已切到 %r' % got)
        return SendResult(False, '操作后标题仍是 %r（没切过去）' % got,
                          stole_focus=True)

    # ------------------------------------------------------------ 杂项

    def stats(self):
        return {
            'hwnd': self.hwnd,
            'shots': self.stat_shots,
            'ocr_calls': self.stat_ocr,
            'sends': self.stat_sends,
            'focus_steals': self.stat_steals,
            'window_size': self._last_size,
        }

    def restore_minimized(self):
        """把微信重新最小化（脚本退出时用，恢复用户原本的状态）。"""
        if self.hwnd and winenv.is_alive(self.hwnd):
            winenv.minimize(self.hwnd)


if __name__ == '__main__':
    def _log(m):
        print('[wechat]', m)

    wc = WeChat(log=_log)
    if not wc.ensure():
        print('没找到微信主窗口')
        raise SystemExit(1)
    print('hwnd =', wc.hwnd)

    t0 = time.time()
    img, meta = wc.shot()
    print('截图 %.2fs  %s' % (time.time() - t0, img.size if img else meta))
    if img is None:
        raise SystemExit(1)

    lay = wc.layout(img)
    print('区域:', lay.as_dict()['input_click_point'])
    print()

    t0 = time.time()
    print('当前会话标题: %r   (%.2fs)' % (wc.chat_title(img), time.time() - t0))
    print('是群聊:', wc.is_group())

    t0 = time.time()
    msgs = wc.read_messages(img)
    print('消息 %d 条 (%.2fs)' % (len(msgs), time.time() - t0))
    for m in msgs[-12:]:
        print('   [%-8s] %s' % (m.side, m.text[:60]))
    print()

    t0 = time.time()
    ss = wc.sessions(img)
    print('会话 %d 个 (%.2fs)' % (len(ss), time.time() - t0))
    for s in ss:
        print('   %-14s %-8s %s' % (s['name'], s['time'], s['preview'][:28]))
    print()
    print('输入框: %r' % wc.input_text(img))
    print('距用户上次输入: %.1fs' % winenv.seconds_since_user_input())
    print('统计:', wc.stats())
