# -*- coding: utf-8 -*-
"""
ocr.py —— RapidOCR 封装

本机已装：rapidocr (2.x) + onnxruntime + opencv + numpy，模型是 PP-OCRv6，
中文识别效果实测很好（群名、时间戳、消息正文都能读出来，个别字会错）。

要点：
  - 引擎初始化约 1s，全局只建一次
  - 单帧全窗口（1551x970）约 2.7s，太慢；必须先裁到感兴趣区域再识别
    只裁右侧消息区（约 950x620）可降到 1s 上下
  - rapidocr 会往 stdout 打一堆 INFO 日志，这里统一压掉
"""

import logging
import os
import sys
import time

# 压掉 rapidocr / onnxruntime 的日志噪音（必须在 import 前设置）
logging.disable(logging.INFO)
os.environ.setdefault('ORT_LOGGING_LEVEL', '3')

_engine = None
_engine_err = None

# 调优后的参数（本机 CPU 实测，见下表）：
#   默认(use_cls=True, side=736)  ~1.30s
#   关 cls                        ~1.05s   ← 采用
#   关 cls + side512 + cand300    ~1.05s   （再往下调收益极小）
# 关掉 cls 是安全的：cls 只负责判断文本是否旋转 180°，聊天消息永远是水平的。
TUNED_PARAMS = {
    'Global.use_cls': False,
    'Det.limit_side_len': 512,
    'Det.max_candidates': 300,
}


def get_engine(params=None):
    """懒加载单例。返回 (engine, err)。"""
    global _engine, _engine_err
    if _engine is not None:
        return _engine, None
    if _engine_err is not None:
        return None, _engine_err
    try:
        from rapidocr import RapidOCR
        _engine = RapidOCR(params=(params or TUNED_PARAMS))
    except Exception as e:
        _engine_err = repr(e)
        return None, _engine_err
    return _engine, None


def _warmup_image():
    """造一张有文字的图给预热用。

    ★ 为什么不用纯白空图（一开始就是这么写的）：
      1. 检测器找不到文字，会打一条 "The text detection result is empty" 警告
      2. 更麻烦的是：空图只走到**检测**就结束了，**识别**模型根本没被加载。
         于是第一次真实 OCR 仍然要付识别模型的加载代价，预热只做了一半。
    所以这里真的画一行字上去，把检测 + 识别两条路都跑通。

    文字只用 ASCII：arial 渲染不了中文，会画成一堆豆腐块，反而干扰检测。
    """
    try:
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    img = Image.new('RGB', (300, 70), (255, 255, 255))
    d = ImageDraw.Draw(img)
    font = None
    for path in ('C:/Windows/Fonts/arial.ttf',
                 'C:/Windows/Fonts/segoeui.ttf',
                 '/System/Library/Fonts/Helvetica.ttc'):
        try:
            font = ImageFont.truetype(path, 30)
            break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            return None
    d.text((14, 18), 'Warmup 12345', fill=(20, 20, 20), font=font)
    return np.asarray(img)


def warmup():
    """预热，避免第一帧慢得离谱。返回耗时秒数。"""
    eng, err = get_engine()
    if eng is None:
        return -1
    arr = _warmup_image()
    if arr is None:
        return -1
    # 预热期间临时压掉 RapidOCR 的 WARNING（空结果之类），别吓到用户
    prev = logging.root.manager.disable
    logging.disable(logging.ERROR)
    try:
        t0 = time.time()
        eng(arr)
        return time.time() - t0
    except Exception:
        return -1
    finally:
        logging.disable(prev)


class Box(object):
    """一条 OCR 结果。"""
    __slots__ = ('text', 'score', 'x0', 'y0', 'x1', 'y1')

    def __init__(self, text, score, x0, y0, x1, y1):
        self.text = text
        self.score = score
        self.x0 = x0
        self.y0 = y0
        self.x1 = x1
        self.y1 = y1

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2.0

    @property
    def w(self):
        return self.x1 - self.x0

    @property
    def h(self):
        return self.y1 - self.y0

    def __repr__(self):
        return 'Box(%r, %.2f, %d,%d-%d,%d)' % (
            self.text, self.score, self.x0, self.y0, self.x1, self.y1)


def ocr_boxes(img, offset=(0, 0)):
    """对 PIL.Image 做 OCR，返回 Box 列表（坐标已加 offset，可映射回原图）。

    offset = (ox, oy) —— 若 img 是从大图裁出来的，传裁剪起点，
    这样返回的坐标就是大图坐标系，方便和窗口尺寸对齐。
    """
    eng, err = get_engine()
    if eng is None:
        raise RuntimeError('OCR 引擎不可用: %s' % err)

    res = eng(img)
    boxes = []
    if res is None:
        return boxes
    txts = getattr(res, 'txts', None)
    if not txts:
        return boxes
    bxs = getattr(res, 'boxes', None)
    scs = getattr(res, 'scores', None) or [1.0] * len(txts)

    ox, oy = offset
    for i, txt in enumerate(txts):
        try:
            poly = bxs[i]
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
            boxes.append(Box(txt, float(scs[i]),
                             int(min(xs)) + ox, int(min(ys)) + oy,
                             int(max(xs)) + ox, int(max(ys)) + oy))
        except Exception:
            continue
    return boxes


def sort_reading_order(boxes, line_tol=8):
    """按阅读顺序（从上到下、同一行从左到右）排序。"""
    return sorted(boxes, key=lambda b: (round(b.cy / float(line_tol)), b.x0))


def group_lines(boxes, tol=10):
    """把 Box 按 y 聚成行，返回 [[Box,...], ...]，行内按 x 排序。"""
    lines = []
    for b in sorted(boxes, key=lambda b: b.cy):
        placed = False
        for ln in lines:
            if abs(ln[0].cy - b.cy) <= tol:
                ln.append(b)
                placed = True
                break
        if not placed:
            lines.append([b])
    for ln in lines:
        ln.sort(key=lambda b: b.x0)
    return lines


def boxes_in(boxes, region):
    """挑出中心点落在 region=(x0,y0,x1,y1) 内的 Box。"""
    rx0, ry0, rx1, ry1 = region
    return [b for b in boxes
            if rx0 <= b.cx <= rx1 and ry0 <= b.cy <= ry1]


def text_of(boxes, sep=' '):
    return sep.join(b.text for b in boxes)


if __name__ == '__main__':
    import winenv
    import capture

    print('OCR 引擎预热...')
    t = warmup()
    print('预热耗时 %.2fs' % t)

    m = winenv.find_wechat_main()
    if not m:
        print('没找到微信')
        raise SystemExit(1)

    img, meta = capture.capture_verified(m['hwnd'])
    if img is None:
        print('截图失败:', meta)
        raise SystemExit(1)
    print('窗口图:', img.size)

    # 全图识别
    t0 = time.time()
    allb = ocr_boxes(img)
    print('全图识别 %d 条，耗时 %.2fs' % (len(allb), time.time() - t0))

    # 只识别右侧消息区（按比例粗裁）
    W, H = img.size
    region = (int(W * 0.39), int(H * 0.10), W, int(H * 0.81))
    crop = img.crop(region)
    t0 = time.time()
    sub = ocr_boxes(crop, offset=(region[0], region[1]))
    print('裁区识别 %d 条，耗时 %.2fs（裁剪 %s）' % (
        len(sub), time.time() - t0, crop.size))

    print()
    print('--- 右侧区域识别结果（阅读顺序） ---')
    for b in sort_reading_order(sub):
        print('y=%4d x=%4d-%4d %.2f  %s' % (b.y0, b.x0, b.x1, b.score, b.text))
