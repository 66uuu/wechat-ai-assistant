# -*- coding: utf-8 -*-
"""
wxsticker.py —— 发"表情包"（图片表情 / 收藏表情）

两条路，按可靠性排序：

  ① folder（默认，最稳）
     把表情包图片放进 stickers/ 目录，程序随机挑一张，
     用**剪贴板图片 + Ctrl+V** 发出去。
     这条路和发文字走的是同一套机制，成功率最高，也不需要校准。
     在微信里显示为图片气泡（不是"表情"气泡，但视觉上就是表情包）。

  ② panel（进阶，需要校准）
     点输入框的表情按钮 → 弹出表情面板 → 点某个收藏表情。
     这才是真正发"收藏表情包"的唯一途径（收藏表情没有文本码）。
     但面板是自绘控件，没有可用的控件树，只能按坐标点，
     所以**必须先跑 _calibrate_sticker.py 校准**，否则 enabled=false 时直接跳过。

失败永远只是"少发一个表情"，不会影响文字正常发出。
"""

import os
import random
import time

HERE = os.path.dirname(os.path.abspath(__file__))

IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp')


# ---------------------------------------------------------------- 配置

def _cfg(cfg):
    return (cfg or {}).get('sticker') or {}


def enabled(cfg):
    return bool(_cfg(cfg).get('enabled', False))


def _probability(cfg):
    try:
        p = float(_cfg(cfg).get('probability', 0.85))
    except Exception:
        p = 0.85
    return max(0.0, min(1.0, p))


def _sources(cfg):
    s = _cfg(cfg).get('sources')
    if isinstance(s, list) and s:
        return [str(x) for x in s]
    return ['folder', 'panel']


def folder_path(cfg):
    rel = _cfg(cfg).get('folder') or 'stickers'
    return rel if os.path.isabs(rel) else os.path.join(HERE, rel)


# ---------------------------------------------------------------- 图片表情

def list_images(cfg):
    """列出 stickers/ 里的表情包图片。"""
    d = folder_path(cfg)
    out = []
    try:
        for name in sorted(os.listdir(d)):
            if name.lower().endswith(IMAGE_EXTS):
                p = os.path.join(d, name)
                if os.path.isfile(p) and os.path.getsize(p) > 0:
                    out.append(p)
    except Exception:
        pass
    return out


def pick_image(cfg):
    imgs = list_images(cfg)
    return random.choice(imgs) if imgs else None


def set_clipboard_image(path):
    """把图片放到剪贴板（CF_DIB）。成功返回 True。

    注意：GIF 只会发第一帧（剪贴板里没有动画概念）。
    想要动图，只能走"发送文件"，但那样在微信里显示的是文件不是表情。
    """
    try:
        import io

        import win32clipboard
        from PIL import Image

        im = Image.open(path)
        if im.mode != 'RGB':
            im = im.convert('RGB')
        buf = io.BytesIO()
        im.save(buf, 'BMP')
        data = buf.getvalue()[14:]      # 去掉 14 字节 BMP 文件头，剩下 DIB

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_DIB, data)
        finally:
            win32clipboard.CloseClipboard()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 收藏表情面板

def panel_ready(cfg):
    p = _cfg(cfg).get('panel') or {}
    if not p.get('enabled'):
        return False
    btn = p.get('btn')
    grid = p.get('grid')
    return (isinstance(btn, (list, tuple)) and len(btn) == 2
            and isinstance(grid, dict) and grid.get('x0') is not None)


def send_panel(wc, cfg, log=lambda m: None):
    """点表情按钮 → 点一个随机收藏表情 → 关闭面板。

    ★ 需要先跑 _calibrate_sticker.py 校准坐标。
    ★ 坐标是**窗口客户区像素**，不是屏幕坐标（click_at 内部会加窗口原点）。
    """
    if not panel_ready(cfg):
        return False, '面板未校准（先跑 _calibrate_sticker.py）'
    p = _cfg(cfg).get('panel') or {}
    btn = p.get('btn') or [0, 0]
    grid = p.get('grid') or {}
    close = p.get('close')

    try:
        cols = max(1, int(grid.get('cols') or 8))
        rows = max(1, int(grid.get('rows') or 3))
        x0 = int(grid.get('x0') or 0)
        y0 = int(grid.get('y0') or 0)
        cw = int(grid.get('cell_w') or 40)
        ch = int(grid.get('cell_h') or 40)

        # 1) 打开表情面板
        if not wc.click_at(int(btn[0]), int(btn[1])):
            return False, '点表情按钮失败'
        time.sleep(0.35)

        # 2) 点一个随机格子（避开第一行第一个，那里常常是"最近使用"）
        col = random.randrange(0, cols)
        row = random.randrange(0, rows)
        cx = x0 + col * cw + cw // 2
        cy = y0 + row * ch + ch // 2
        if not wc.click_at(cx, cy):
            return False, '点表情格子失败'
        time.sleep(0.30)

        # 3) 收起面板（有配置就点关闭，没有就按 Esc）
        if isinstance(close, (list, tuple)) and len(close) == 2:
            wc.click_at(int(close[0]), int(close[1]))
        else:
            try:
                import pyautogui
                pyautogui.press('esc')
            except Exception:
                pass
        time.sleep(0.15)
        return True, '已发送收藏表情（%d,%d）' % (col, row)
    except Exception as e:
        return False, '面板发送异常: %r' % (e,)


# ---------------------------------------------------------------- 主入口

def maybe_send(wc, cfg, log=lambda m: None, allow_focus_steal=False,
               idle_threshold=2.0, force=False):
    """在文字发完之后调用：按配置决定要不要补一个表情包。

    force=True 时跳过概率判断（engine 已经替它掷过骰子了，
    避免"文字加内置表情"和"发图片表情"两条路同时命中，一次发两套表情）。

    返回 dict 或 None：
        {'ok': bool, 'source': 'folder'/'panel', 'detail': str, 'path': ...}
    """
    try:
        if not enabled(cfg):
            return None
        if not force and random.random() > _probability(cfg):
            return None

        for src in _sources(cfg):
            if src == 'folder':
                path = pick_image(cfg)
                if not path:
                    continue
                ok, detail = wc.send_image(
                    path, allow_focus_steal=allow_focus_steal,
                    idle_threshold=idle_threshold, restore_focus=True,
                    dry_run=False)
                if ok:
                    return {'ok': True, 'source': 'folder',
                            'detail': detail, 'path': path}
                log('  图片表情发送失败：%s' % detail)

            elif src == 'panel':
                if not panel_ready(cfg):
                    continue
                ok, detail = send_panel(wc, cfg, log=log)
                if ok:
                    return {'ok': True, 'source': 'panel', 'detail': detail}
                log('  收藏表情发送失败：%s' % detail)

        return None
    except Exception as e:
        log('  表情发送异常（已忽略）：%r' % (e,))
        return None


if __name__ == '__main__':
    cfg = {'sticker': {'enabled': True, 'folder': 'stickers'}}
    print('表情目录:', folder_path(cfg))
    print('目录里的图片:', list_images(cfg))
    print('面板是否就绪:', panel_ready(cfg))
