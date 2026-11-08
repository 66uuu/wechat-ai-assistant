# -*- coding: utf-8 -*-
"""
layout.py —— 微信窗口的区域划分

实测本机微信 4.1.15.12 的窗口尺寸为 1551x970（物理像素，DPI=144）。
按 1551x970 量出来的比例：

    x:  0 ──90──────473────────────────── 1551
        │导航栏│  会话列表  │      聊天面板        │

    y:  0 ──111──────────────────────────── 776 ──── 970
        │  标题栏  │        消息列表         │  输入框   │

校准依据（OCR 实测）：
  - "搜索" 在 x=125-202，"+" 在 x=410-434  → 会话列表表头跨度约 90..460
  - 聊天标题 "<PRIVATE_INFO>" 在 x=479-532            → 聊天面板起点 ≈ 470
  - 输入框圆角矩形顶边约在 y=783           → 消息区下界 ≈ 0.80H

这些比例写在 config.json 的 layout 段里，用户可以微调；
窗口尺寸变化时会自动按比例换算（微信支持拖动分隔条，所以不能写死像素）。

★★ 但纵向分界线（消息区 / 输入框）是个例外：它必须按**像素**算，不能按比例。

    输入框的高度由里面的东西决定 —— 一排图标（表情/文件/剪刀/麦克风）、
    "发送"按钮、上下留白，这些全是**固定像素**，不随窗口高度变化。
    所以窗口一变高，`0.800 * H` 算出来的分界线就往上跑，切进最后一条消息里。

    实测（本机 DPI=144，窗口 1551x1227，深色模式）：
        最后一条气泡（我方绿色）   y 959..1011
        输入框圆角边框顶边         y 1030
        而 0.800 * 1227 = 982     ← 正好从气泡正中间切过去

    后果是**两个 bug 同时出现，看起来像两个不相关的问题**：

      1. `read_messages` 漏读最后一条消息 —— 它只拿到文字上半截（7px 字高），
         OCR 认不出来，于是那条消息"不存在"。如果最后一条恰好是对方发来的，
         引擎就永远不会回复（实测到的真实故障）。
      2. `input_text` 反而把那条气泡读成了"输入框里的内容" —— 因为它拿到了
         下半截（19px 字高），够 OCR 认出来了。于是"发送后输入框应该是空的"
         这个断言永远失败，看起来像"消息没发出去"。

    一个错位的分界线，两头都错，而且错的方向相反 —— 极难从现象倒推原因。

    现在改成 `msg_y1_px = H - input_h`（input_h 单位是像素，默认 200），
    并且启动时**实测一次**输入框顶边（见 detect_input_top），
    实测值优先、默认值兜底、再夹在合理范围内。
"""

DEFAULT_RATIOS = {
    'nav_x1': 0.058,        # 导航栏右边界
    'list_x1': 0.305,       # 会话列表右边界（= 聊天面板左边界）
    'title_y1': 0.115,      # 聊天标题栏下边界
    'msg_y1': 0.800,        # ★ 兼容保留：只在 input_h 无效时兜底，别再用它
    'input_h': 200,         # ★ 输入框高度（**像素**，不是比例）—— 见上面说明
    'icon_h': 90,           # ★ 输入框底部"图标行"的高度（像素）
                            #   表情/文件/剪刀/麦克风 + "发送"按钮都在这 90px 里。
                            #   读输入框文字时要按**像素**排除这一带 ——
                            #   原来用的是比例（0.72*高度），分界线一变就放行，
                            #   实测把图标读成了 '日 ～φ' 这种垃圾。
    'list_y0': 0.090,       # 会话列表内容起始（搜索框下方）
    'input_pad_x': 0.020,   # 输入框内部左右留白，用于取点击点
    'input_pad_y': 0.030,   # 输入框内部上下留白

    # ---- 会话条目里的头像 + 未读角标（下面这些是"相对会话列表宽度"的比例）----
    # 实测（1551x970，会话列表宽 383）：头像边长 54、左边界距列表左边 29。
    # 头像是个正方形，高度和宽度一样，正好铺满一个会话条目（条目高约 56）。
    'avatar_x0': 0.0757,    # 头像左边界
    'avatar_w': 0.1410,     # 头像边长
    # 未读角标贴在头像右上角，会向右、向上各溢出几个像素。
    # 搜索区以头像右上角为基准，四个方向各扩一点（都相对头像边长）。
    'badge_left': 0.35,     # 向左扩（容纳 "99+" 这种宽角标）
    'badge_up': 0.22,       # 向上扩
    'badge_out': 0.26,      # 向右扩
    'badge_down': 0.30,     # 向下扩
}


class Layout(object):
    """把窗口尺寸换算成各个区域的像素矩形。"""

    def __init__(self, w, h, ratios=None):
        self.w = int(w)
        self.h = int(h)
        self.r = dict(DEFAULT_RATIOS)
        if ratios:
            self.r.update({k: float(v) for k, v in ratios.items() if k in self.r})
        # 运行时实测到的输入框高度（像素）。None = 用 r['input_h']。
        self._input_h_measured = None

    def _x(self, ratio):
        return int(round(self.w * ratio))

    def _y(self, ratio):
        return int(round(self.h * ratio))

    # ---- 纵向分界线（★ 按像素，不按比例）----

    @property
    def input_h_px(self):
        """输入框高度（像素）。实测值 > 配置值 > 默认 200，并夹在 10%~35% 之间。

        为什么要夹：万一实测/配置给了个离谱的值（比如把整块窗口都算成输入框），
        消息区会缩成一条缝，那就不是"少读一条"而是"什么都读不到"了。
        夹在 35% 以内，最坏情况也只是消息区小一点，仍然能工作。
        """
        raw = self._input_h_measured
        if raw is None:
            raw = float(self.r.get('input_h', 200))
        lo = int(round(self.h * 0.10))
        hi = int(round(self.h * 0.35))
        return max(lo, min(int(round(raw)), hi))

    @property
    def msg_y1_px(self):
        """消息区下边界（像素 y）。★ 不用 r['msg_y1'] 那个比例，原因见模块注释。"""
        return self.h - self.input_h_px

    @property
    def icon_h_px(self):
        """输入框底部"图标行 + 发送按钮"那一带的高度（像素）。"""
        raw = float(self.r.get('icon_h', 90))
        return max(30, min(int(round(raw)), int(round(self.h * 0.20))))

    @property
    def input_text_zone(self):
        """输入框里**真正放文字**的那一段（不含底部图标行）。

        读"我粘进去的字进去了没"时只看这一块，图标不会被误读成文字。
        """
        x0, y0, x1, y1 = self.input_box
        return (x0, y0, x1, max(y0 + 1, y1 - self.icon_h_px))

    def set_input_h_px(self, px):
        """记下实测到的输入框高度。返回是否被采纳。"""
        try:
            px = int(round(px))
        except Exception:
            return False
        lo = int(round(self.h * 0.10))
        hi = int(round(self.h * 0.35))
        if not (lo <= px <= hi):
            return False
        self._input_h_measured = px
        return True

    # ---- 三个纵向分栏 ----
    @property
    def nav_bar(self):
        return (0, 0, self._x(self.r['nav_x1']), self.h)

    @property
    def session_list(self):
        """整个会话列表栏（含表头）。"""
        return (self._x(self.r['nav_x1']), 0, self._x(self.r['list_x1']), self.h)

    @property
    def session_items(self):
        """会话列表里真正有条目的区域（去掉搜索框表头）。"""
        return (self._x(self.r['nav_x1']), self._y(self.r['list_y0']),
                self._x(self.r['list_x1']), self.h)

    @property
    def chat_panel(self):
        return (self._x(self.r['list_x1']), 0, self.w, self.h)

    # ---- 聊天面板内部 ----
    @property
    def chat_title(self):
        """会话标题栏。这里读出来的是当前会话对象的名字。"""
        return (self._x(self.r['list_x1']), 0, self.w, self._y(self.r['title_y1']))

    @property
    def message_list(self):
        """消息区。轮询时只 OCR 这一块，速度最快。"""
        return (self._x(self.r['list_x1']), self._y(self.r['title_y1']),
                self.w, self.msg_y1_px)

    @property
    def input_box(self):
        """输入框区域。用来确认"我方要发的字是否已进入输入框"。"""
        return (self._x(self.r['list_x1']), self.msg_y1_px, self.w, self.h)

    @property
    def input_click_point(self):
        """输入框里一个安全的点击点（避开表情/文件等按钮）。"""
        x0, y0, x1, y1 = self.input_box
        pad_x = int(self.w * self.r['input_pad_x'])
        pad_y = int(self.h * self.r['input_pad_y'])
        return (x0 + pad_x + int((x1 - x0 - 2 * pad_x) * 0.35),
                y0 + pad_y + int((y1 - y0 - 2 * pad_y) * 0.30))

    def session_click_point(self, cy):
        """会话列表某一行（已知中心 y）的安全点击 x。"""
        x0, _, x1, _ = self.session_list
        return (x0 + int((x1 - x0) * 0.45), int(cy))

    # ---- 会话条目里的头像 / 未读角标 ----

    def avatar_box(self, row_y0):
        """某个会话条目的头像框（正方形）。

        row_y0 用 sessions() 返回的 y0（= 该条目第一行文字的上边缘）。
        为什么用 y0 而不是 cy：实测头像顶边正好是 y0+1，而 cy 在**最后一个
        会话被窗口下边缘裁掉时**会偏掉十几像素（腾讯新闻那次 cy 偏了 14），
        拿 cy 去定位角标就会漏检。
        """
        x0, _, x1, _ = self.session_list
        lw = float(x1 - x0)
        ax = x0 + int(round(lw * self.r['avatar_x0']))
        size = max(8, int(round(lw * self.r['avatar_w'])))
        ay = int(row_y0) + max(1, int(round(size * 0.02)))
        return (ax, ay, ax + size, ay + size)

    def badge_box(self, row_y0):
        """未读角标的搜索区：以头像右上角为基准，向右上溢出。

        实测角标（本机）：x 167..178、y 头像顶-6..头像顶+5，即 12x12 的圆点。
        计数角标（"99+"）会向左长得更宽，所以左边多留一些。
        """
        ax0, ay0, ax1, _ = self.avatar_box(row_y0)
        s = float(ax1 - ax0)
        return (ax1 - int(round(s * self.r['badge_left'])),
                ay0 - int(round(s * self.r['badge_up'])),
                ax1 + int(round(s * self.r['badge_out'])),
                ay0 + int(round(s * self.r['badge_down'])))

    def as_dict(self):
        return {
            'size': (self.w, self.h),
            'nav_bar': self.nav_bar,
            'session_list': self.session_list,
            'session_items': self.session_items,
            'chat_title': self.chat_title,
            'message_list': self.message_list,
            'input_box': self.input_box,
            'input_click_point': self.input_click_point,
            'msg_y1_px': self.msg_y1_px,
            'input_h_px': self.input_h_px,
            'ratios': dict(self.r),
        }

    def __repr__(self):
        return 'Layout(%dx%d)' % (self.w, self.h)


def detect_input_top(img, lay, x_pad=30):
    """实测输入框圆角矩形的**顶边** y 坐标。失败返回 None。

    原理：输入框是一条横贯聊天面板的圆角边框线。这条线的颜色
    和"消息区背景色"有稳定的、**不大**的差值：

        深色模式  背景 30,30,31   边框 45,45,46   → 差值 +15
        浅色模式  背景 245,245,245 边框 232,232,232 → 差值 -13

    为什么要求"差值不大"（< 45）：消息气泡是**大色块**，它也会形成
    "整行颜色一致"的行，但差值很大（绿色气泡比背景亮 180）。
    把差值限制在 6~45，就能把气泡排除掉，只留下细边框线。

    为什么取**最靠上**的那条而不是最亮的：窗口底部还有一条更亮的线
    （输入框下边框 / 窗口边缘，实测亮度 84），那是最亮的，
    但我们要的是上面那条。踩过一次这个坑。

    返回 None 时调用方应该用配置里的默认值 —— 宁可回到旧行为，
    也不要因为一次测量失败把分界线放到离谱的位置。
    """
    try:
        W, H = img.width, img.height
        x0 = lay._x(lay.r['list_x1'])
        y_from = lay._y(lay.r['title_y1'])
        px = img.load()

        # ---- 1. 估计消息区背景色 ----
        #   ★ 取样范围要**够大**：一开始只取"消息区顶部 120px"，
        #     结果那个位置正好是一张图片，众数取到了图片的颜色，
        #     后面按它算差值就全错了 → 实测返回 None（静默失效）。
        #     现在对**整个聊天面板**稀疏取样取众数 —— 背景色通常占面积最大。
        from collections import Counter
        cnt = Counter()
        for y in range(y_from, H, 5):
            for x in range(x0 + x_pad, W - x_pad, 7):
                cnt[px[x, y][:3]] += 1
        if not cnt:
            return None
        bg = cnt.most_common(1)[0][0]

        # ---- 2. 逐行找"大部分一致、且与背景差值适中"的横线 ----
        #   ★ 为什么按"占比"而不是"整行严格一致"：
        #     输入框的横向跨度**不是**整个聊天面板 —— 右边留了空白
        #     （实测输入框到 x≈1460，而面板到 1551）。
        #     一开始要求"整行每个采样点都和背景不同"，右边那几十个
        #     背景像素直接把候选行否掉了 → 实测恒返回 None。
        def _row_hit(y):
            """返回 (命中率, 命中样本的极差, 是否上面是背景)"""
            hits = []
            bg_above = 0
            tot = 0
            for x in range(x0 + x_pad, W - x_pad, 7):
                c = px[x, y][:3]
                d = max(abs(c[i] - bg[i]) for i in range(3))
                tot += 1
                if 6 <= d <= 45:
                    hits.append(d)
                ca = px[x, max(0, y - 5)][:3]
                if max(abs(ca[i] - bg[i]) for i in range(3)) <= 6:
                    bg_above += 1
            if tot == 0:
                return 0.0, 99, 0.0
            rate = len(hits) / float(tot)
            spread = (max(hits) - min(hits)) if len(hits) >= 2 else 0
            return rate, spread, bg_above / float(tot)

        y_lo = int(H * 0.55)
        y_hi = int(H * 0.98)
        found = []
        for y in range(y_lo, y_hi):
            rate, spread, above = _row_hit(y)
            if rate >= 0.75 and spread <= 8 and above >= 0.75:
                found.append(y)
        if not found:
            return None

        # ---- 3. 取最靠上的一条 ----
        #   窗口底部还有一条更亮的线（输入框下边框/窗口边缘，实测亮度 84），
        #   那是最亮的，但我们要的是上面那条。所以取最小 y，不是最亮的。
        return sorted(found)[0]
    except Exception:
        return None


def from_config(cfg, w, h):
    ratios = (cfg or {}).get('layout') if isinstance(cfg, dict) else None
    return Layout(w, h, ratios)
