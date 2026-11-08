# -*- coding: utf-8 -*-
"""
capture.py —— 后台窗口截图（PrintWindow）

核心：PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT)
  PW_RENDERFULLCONTENT = 0x00000002，Vista+ 起支持，能让窗口把内容渲染到
  我们给的 DC 里 —— 即使窗口被遮挡、不在前台、甚至最小化后刚还原。
  实测微信 4.1.15.12（Qt51514QWindowIcon）可以截到完整聊天内容。

实测结论（重要）：
  - 必须先用 winenv.set_dpi_awareness()，否则位图按逻辑坐标创建，
    真实内容被裁掉底部约 320px（输入框就在那里）
  - PrintWindow 全程不改变前台窗口，用户完全无感
"""

import ctypes
import os
import time

import winenv                      # 副作用：声明 DPI 感知，必须在 win32gui 之前
import win32gui
import win32ui
from PIL import Image

PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002

user32 = ctypes.windll.user32


def _bitmap_to_image(bmp):
    info = bmp.GetInfo()
    bits = bmp.GetBitmapBits(True)
    return Image.frombuffer('RGB',
                            (info['bmWidth'], info['bmHeight']),
                            bits, 'raw', 'BGRX', 0, 1)


def capture_window(hwnd, flags=PW_RENDERFULLCONTENT):
    """截取窗口内容，返回 (PIL.Image, meta_dict)。

    返回 None 表示彻底失败。meta 里带 ok / flags / size / fallback 信息。
    """
    if not winenv.is_alive(hwnd):
        return None, {'ok': False, 'err': '窗口不存在'}

    # ★ 先判可见性。微信 4.x 点关闭是收进托盘，主窗口 IsWindowVisible=False，
    #   此时窗口句柄和尺寸都正常，但 PrintWindow 只能给出全黑图
    #   （实测 black_ratio=1.0、color_kinds=1）。早点返回，
    #   免得白跑重试、还让日志里只看到莫名其妙的"截图失败"。
    if not winenv.is_visible(hwnd):
        return None, {'ok': False, 'hidden': True,
                      'err': '微信窗口已隐藏（收进托盘或最小化到托盘）'}

    left, top, right, bottom = winenv.get_rect(hwnd)
    w, h = right - left, bottom - top
    if w <= 1 or h <= 1:
        return None, {'ok': False, 'err': '窗口尺寸异常 %dx%d（可能仍是最小化）' % (w, h)}

    hwnd_dc = None
    mfc_dc = None
    save_dc = None
    bmp = None
    try:
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)

        ok = user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), flags)
        img = _bitmap_to_image(bmp)
        meta = {'ok': bool(ok), 'flags': flags, 'size': (w, h),
                'rect': (left, top, right, bottom), 'fallback': False}

        if not ok:
            # PrintWindow 返回 0：用屏幕 BitBlt 兜底（要求窗口可见且在最前）
            img2, m2 = _bitblt_screen(hwnd, w, h)
            if img2 is not None:
                m2['fallback'] = True
                return img2, m2
        return img, meta
    except Exception as e:
        return None, {'ok': False, 'err': repr(e)}
    finally:
        try:
            if bmp is not None:
                win32gui.DeleteObject(bmp.GetHandle())
        except Exception:
            pass
        try:
            if save_dc is not None:
                save_dc.DeleteDC()
        except Exception:
            pass
        try:
            if mfc_dc is not None:
                mfc_dc.DeleteDC()
        except Exception:
            pass
        try:
            if hwnd_dc is not None:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:
            pass


def _bitblt_screen(hwnd, w, h):
    """从屏幕 DC 拷贝窗口区域。只在窗口可见且未被遮挡时才有意义。"""
    left, top, _, _ = winenv.get_rect(hwnd)
    screen_dc = None
    mfc_dc = None
    save_dc = None
    bmp = None
    try:
        screen_dc = win32gui.GetWindowDC(0)
        mfc_dc = win32ui.CreateDCFromHandle(screen_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        save_dc.BitBlt((0, 0), (w, h), mfc_dc, (left, top), win32con_SRCCOPY)
        img = _bitmap_to_image(bmp)
        return img, {'ok': True, 'flags': 'bitblt', 'size': (w, h)}
    except Exception as e:
        return None, {'ok': False, 'err': repr(e)}
    finally:
        try:
            if bmp is not None:
                win32gui.DeleteObject(bmp.GetHandle())
        except Exception:
            pass
        for dc in (save_dc, mfc_dc):
            try:
                if dc is not None:
                    dc.DeleteDC()
            except Exception:
                pass
        try:
            if screen_dc is not None:
                win32gui.ReleaseDC(0, screen_dc)
        except Exception:
            pass


win32con_SRCCOPY = 0x00CC0020


def black_ratio(img, thresh=12, sample=4):
    """纯黑像素占比。用来判定 PrintWindow 是否截到了空内容。"""
    small = img.convert('RGB')
    if sample > 1:
        small = small.resize((max(1, small.width // sample),
                              max(1, small.height // sample)))
    px = list(small.getdata())
    if not px:
        return 1.0
    n = 0
    for r, g, b in px:
        if r < thresh and g < thresh and b < thresh:
            n += 1
    return n / float(len(px))


def color_kinds(img, sample=4):
    """粗略颜色种类数，用来判断画面是否"有内容"。"""
    small = img.convert('RGB')
    if sample > 1:
        small = small.resize((max(1, small.width // sample),
                              max(1, small.height // sample)))
    return len(set(small.getdata()))


def capture_verified(hwnd, tries=3, restore_first=True):
    """截一张"确认有内容"的图。

    微信在最小化状态下 PrintWindow 会失败或给出空图，所以：
      1. 若窗口最小化 → SW_SHOWNOACTIVATE 还原（不抢焦点）
      2. 等窗口尺寸变成真实值
      3. PrintWindow，校验黑屏/颜色数，必要时重试
    返回 (image, meta)。meta['restored'] 表示我们动过窗口状态。

    ★ 注意区分两种"看不见"：
      - 最小化（IsIconic=True）：只是被缩到任务栏，还原它不算抢控制权，
        用户本来就点过最小化，脚本还原后窗口也不会抢焦点。所以照常还原。
      - 收进托盘（IsWindowVisible=False）：是用户主动把微信"关"了。
        这时**不要**去把它弹出来 —— 那正是用户最讨厌的"脚本自己弹窗口"。
        直接如实返回，让上层提示用户自己打开。
    """
    restored = False
    if restore_first and winenv.is_iconic(hwnd):
        winenv.restore_no_activate(hwnd)
        restored = True
        winenv.wait_window_ready(hwnd, timeout=2.0)

    # 收进托盘：不重试、不弹窗，直接如实上报
    if not winenv.is_visible(hwnd):
        return None, {'ok': False, 'hidden': True, 'restored': restored,
                      'err': '微信窗口已隐藏（收进托盘）—— 点开微信后会自动继续'}

    last_meta = {}
    for i in range(max(1, tries)):
        img, meta = capture_window(hwnd)
        meta['restored'] = restored
        meta['try'] = i + 1
        if img is not None:
            br = black_ratio(img)
            ck = color_kinds(img)
            meta['black_ratio'] = round(br, 4)
            meta['color_kinds'] = ck
            if br < 0.9 and ck > 20:
                meta['ok'] = True
                return img, meta
            last_meta = meta
        else:
            last_meta = meta
            if meta.get('hidden'):
                # 中途被收进托盘了，不用再试
                meta['restored'] = restored
                return None, meta
        time.sleep(0.25)

    if last_meta:
        last_meta['ok'] = False
    return None, last_meta or {'ok': False, 'err': '未知失败'}


def nudge_redraw(hwnd, settle=0.45):
    """轻推一下窗口，迫使 Qt 重做一次完整的 layout + repaint。

    ⚠️ 定位说明（2026-09-29 更正）：
        最初以为是"PrintWindow 返回冻结的旧帧"才需要这个函数。
        后来用"在图上画方块"的受控实验才查清，**真正的根因是差异算法**
        （平均差被背景稀释，见 signature_diff 的文档），改用
        signature_max_diff 后问题已解决。
        所以本函数**不是主修复**，只是留作一个可选的"保险"：
        万一某天遇到真的因为 Qt 不重绘而拿到陈旧画布的情况，还能兜一下。

    实测到的窗口对"轻推"的反应（同一基线）：
        宽度 +1px 快抖     → 多半无效
        宽度 +4/+12px 慢抖 → 多半无效
        高度 +1px          → 有时有效（不稳定，5 次里约 1 次）
        ShowWindow 最小化→还原 → 有效，但会轻微改变窗口尺寸，副作用大

    结论：**不要依赖它**。真正可靠的是 signature_max_diff 的灵敏度
    + engine 里的"最长间隔兜底"（max_stale_ocr_s）。

    副作用：不改窗口位置；高度 ±1px 又还原；不抢前台；耗时约 0.45s。
    返回 True 表示推过了。
    """
    try:
        l, t, r, b = winenv.get_rect(hwnd)
        w, h = r - l, b - t
        if w <= 4 or h <= 4:
            return False
        u = ctypes.windll.user32
        # 动高度（实测比动宽度略有效）。+1 再还原，最终尺寸一致。
        u.MoveWindow(hwnd, l, t, w, h + 1, True)
        time.sleep(max(0.08, settle * 0.45))
        u.MoveWindow(hwnd, l, t, w, h, True)
        time.sleep(max(0.08, settle * 0.55))
        return True
    except Exception:
        return False


# ------------------------------------------------------- 变化检测（省 OCR）

def region_signature(img, region, grid=32):
    """把区域降采样成 grid×grid 的灰度字节串。

    用途：轮询时先算这个签名做比对（微秒级），只有签名变了才去跑 OCR（1 秒级）。
    实测截图 0.017s + 签名比对 <0.001s，所以"没新消息"时的轮询几乎零开销。
    """
    crop = img.crop(region).convert('L')
    crop = crop.resize((grid, grid))
    return crop.tobytes()


def signature_diff(sig_a, sig_b):
    """两个签名的**平均**绝对差（0-255）。保留给老调用方，新代码别再用它判变化。

    ★ 为什么不推荐用它做"有没有新消息"的判据（2026-09-29 实测）：
        平均差会被**大面积背景稀释**。一条"你好"/"在吗"这样的短消息，
        在消息区里只占很小一块，降采样到 32×32 后平均下来只有 1.2 左右，
        而阈值是 3.0 —— **信号完全淹没在阈值以下**。
        实测数据（消息区 1078×883，grid=32）：

            一条短消息气泡 (200x60px)  → 平均差 3.008  （勉强过线）
            一条很短的消息 (120x40px)  → 平均差 1.287  ← 低于阈值，漏检！
            极小变化       (60x30px)   → 平均差 0.525  ← 完全测不到

        更反直觉的是：**提高 grid 分辨率也没用**（32→128 只从 3.008 降到 2.913），
        因为"先降采样再求平均"这个流程本身就把小信号平均掉了。

        正解见 signature_max_diff / signature_changed_cells ——
        用"最剧烈的那一格"而不是"所有格子的平均"。
    """
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 999.0
    n = len(sig_a)
    s = 0
    for i in range(n):
        d = sig_a[i] - sig_b[i]
        s += d if d >= 0 else -d
    return s / float(n)


def signature_max_diff(sig_a, sig_b):
    """两个签名里**变化最剧烈的那一格**的差值（0-255）。

    ★★ 这才是判断"有没有新消息"该用的指标（2026-09-29 修复核心）★★

    为什么：屏幕上任何一处**局部**变化（一条新气泡、一个红点、
    预览文字改写），都会在对应格子上造成**很大**的灰度跳变（实测 190~225），
    而静止画面的该指标是 **0.0** —— 分离度极佳，阈值可以设得很安全。

    实测对照（同一张图，在消息区画一个白色方块模拟新消息）：
                          平均差    最大局部差
        静止画面           0.000      0.0      ← 噪声为零
        极小变化(30x20px)  0.454    190.0      ← 旧算法测不到，新算法一目了然
        很短消息(120x40px) 1.287    225.0
        短消息(200x60px)   3.008    225.0

    阈值建议 ≥ 40（实测静止画面恒为 0，留足余量）。
    """
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 999.0
    m = 0
    for i in range(len(sig_a)):
        d = sig_a[i] - sig_b[i]
        if d < 0:
            d = -d
        if d > m:
            m = d
    return float(m)


def signature_changed_cells(sig_a, sig_b, per_cell=40):
    """有多少个格子的灰度差超过了 per_cell。

    辅助指标，用来把"真的有小变化"和"镜头噪声/抗锯齿抖动"区分开：
    真实的变化（气泡、红点、文字）会同时打亮若干个相邻格子，
    而随机噪声通常只碰到零散一两个格子。

    实测：静止画面 = 0 格；30x20px 的极小变化 = 4 格；
    120x40px 的短消息 = 22 格；200x60px 的短消息 = 60 格。
    """
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 9999
    n = 0
    for i in range(len(sig_a)):
        d = sig_a[i] - sig_b[i]
        if d < 0:
            d = -d
        if d > per_cell:
            n += 1
    return n


def signature_changed(sig_a, sig_b, tol=40.0):
    """判断画面是否发生了**局部**变化。返回 True/False。

    ★ 已从"平均差 > tol"改为"最大局部差 > tol"（2026-09-29）。
      旧实现（平均差 + tol=3.0）会**漏掉短消息**，导致自动回复程序
      "明明有新消息却永远不回"。详见 signature_max_diff 的文档。

    新阈值 tol 的默认值 40 的依据（实测）：
        静止画面   最大局部差 = 0        （零噪声，余量充足）
        极小变化   最大局部差 = 190      （是阈值的 4.75 倍）
      40 这个位置既远离噪声，又远低于真实信号，两边都有很大余量。
    """
    return signature_max_diff(sig_a, sig_b) > float(tol)


if __name__ == '__main__':
    m = winenv.find_wechat_main()
    if not m:
        print('没找到微信主窗口')
        raise SystemExit(1)
    print('主窗口 hwnd=%d 最小化=%s' % (m['hwnd'], m['iconic']))
    fg_before = winenv.foreground_title()
    print('截图前的前台窗口: %r' % fg_before)

    t0 = time.time()
    img, meta = capture_verified(m['hwnd'])
    dt = time.time() - t0

    print('耗时 %.2fs' % dt)
    print('结果:', meta)
    if img is not None:
        p = save_debug(img, '_cap2_printwindow.png')
        print('尺寸:', img.size)
        print('已保存:', p)
    print('截图后的前台窗口: %r' % winenv.foreground_title())
    print('前台是否被抢走:', winenv.foreground_title() != fg_before)
