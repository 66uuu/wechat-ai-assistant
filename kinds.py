# -*- coding: utf-8 -*-
"""
kinds.py —— 微信消息类型识别（轻量模块，不依赖 OCR / numpy / win32）

为什么单独拆一个文件：这套识别逻辑有两个使用者，而它们的依赖重量差得很远。
    - wechat.py  ：本来就要 import cv2 / onnxruntime（OCR 栈），重无所谓
    - replier.py ：只想把"对方发的是图片"这句话写进 prompt
如果 replier 为了一个类型标签去 import wechat，就会把整个 OCR 引擎
在 import 阶段拉起来（实测多花 1~2 秒，还平白占内存）。
所以把纯字符串逻辑放这里，两边都 import 它。

识别原理：微信把非文字消息渲染成 [图片] / [文件] / [动画表情] 这样的
**占位文字**，会话列表预览和消息区里都会出现。所以类型识别基本就是
"读占位符"，比像素分析可靠得多。实测（深色/浅色模式都一样）：

    会话列表预览  雪云: [视频号] 观澜广西的...        → video
                  三区融合社会实践基地: [链接]...      → link
                  [动画表情]                          → sticker
                  [图片]                              → image
                  [@所有人] [34条] 索隆我...           → notice

注意：群聊里预览是「发言人: 内容」，标记不一定在开头，所以用 search 找位置。
"""

import re

# --------------------------------------------------------------- 类型表
#
# 顺序有讲究：同一条文字里可能命中多条规则（例如
# "[文件] 复习资料.docx" 既像 file 又像别的），取**位置最靠前**的那条。
KIND_PATTERNS = [
    (r'\[图片\]', 'image'),
    (r'\[(视频号|视频|小视频)\]', 'video'),
    (r'\[(动画表情|表情包|表情)\]', 'sticker'),
    (r'\[语音\]', 'voice'),
    (r'\[文件\]', 'file'),
    (r'\[(链接|分享)\]', 'link'),
    (r'\[(小程序|音乐|游戏|公众号文章)\]', 'miniapp'),
    (r'\[(聊天记录|合并转发)\]', 'chatrecord'),
    (r'\[红包\]', 'redpacket'),
    (r'\[转账\]', 'transfer'),
    (r'\[(位置|地图|实时位置)\]', 'location'),
    (r'\[名片\]', 'card'),
    (r'\[(@所有人|群公告|群接龙)\]', 'notice'),
    (r'\[(系统消息|未知消息类型|该消息类型暂不能展示)\]', 'system'),
    # 纯语音时长，如 3" 或 12''
    # ★ 末尾允许跟一个装饰圆点（2026-09-29 实测）：
    #   语音条上的小圆点/播放标记常被 OCR 一起读出来，
    #   于是本来该判 voice 的时长变成 '2" ●'，落进 text 规则里。
    #   后果：AI 对着 "2\" ●" 这四个字符一本正经地回话
    #   （实测日志：'<PRIVATE_INFO> 发来（文字）：2" ●'）。
    (r'^\s*\d+\s*[\'"”]{1,2}\s*[●•·○◦°]?\s*$', 'voice'),
    # ★ 语音条上的「转文字」按钮被 OCR 当成了消息正文。
    #   实测 2026-09-29：对方发语音，OCR 读出 "● 转文字"，被判成 text，
    #   于是 AI 对着"● 转文字"这四个字一本正经地回话，而且那次还发失败了。
    #   这是**界面控件**，不是对方说的话 —— 必须判成语音，
    #   让 kind 策略走"简短通用回应"，绝不能喂给大模型。
    (r'^\s*[●•·\-–—=~、,，.。]?\s*转\s*文\s*字\s*$', 'voice'),
    # ★ 时长 + 「转文字」连在一起（语音条两行都被 OCR 并成一行，2026-09-29）。
    (r'^\s*\d+\s*[\'"”]{1,2}\s*[●•·○◦°]?\s*转\s*文\s*字\s*$', 'voice'),
    # 裸链接
    (r'https?://\S+', 'link'),
]

KIND_LABELS = {
    'text': '文字', 'image': '图片', 'video': '视频', 'sticker': '表情',
    'voice': '语音', 'file': '文件', 'link': '链接', 'miniapp': '小程序',
    'chatrecord': '聊天记录', 'redpacket': '红包', 'transfer': '转账',
    'location': '位置', 'card': '名片', 'notice': '群公告', 'system': '系统',
    'unknown': '非文字',
}

# 文件卡片会被 OCR 拆成两行，靠这两个正则把它合起来
FILE_EXT_RE = re.compile(
    r'\.(docx?|xlsx?|pptx?|pdf|zip|rar|7z|txt|csv|md|mp4|mp3|wav|m4a|jpg|jpeg|'
    r'png|gif|bmp|webp|apk|exe|msi|psd|ai|sketch|dwg|step|stl)$', re.I)
FILE_SIZE_RE = re.compile(r'^\s*\d+(\.\d+)?\s*[KMG]B?\s*$', re.I)

# 能贴到消息气泡上的类型（用于界面显示 / 统计）
ALL_KINDS = ('text', 'image', 'video', 'sticker', 'voice', 'file', 'link',
             'miniapp', 'chatrecord', 'redpacket', 'transfer', 'location',
             'card', 'notice', 'system', 'unknown')


def classify_kind(text):
    """从一段文字里判断消息类型。返回 kind，'text' 表示就是普通文字。"""
    t = (text or '').strip()
    if not t:
        return 'text'
    best = None
    for pat, kind in KIND_PATTERNS:
        m = re.search(pat, t)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), kind)
    return best[1] if best else 'text'


def find_filename(text):
    """从一行文字里揪出文件名（含扩展名）。没有就返回 None。

    ★ 为什么不能整行当文件名：OCR 会把文件卡片上的图标一起读进来。
      实测出现 "复习资料.docx W" —— 末尾那个 W 是 Word 图标被误读的。
      所以要按扩展名定位，只取那一段。
    """
    for tok in re.findall(r'\S+', text or ''):
        tok = tok.strip('[](){}<>|,，。;；')
        if FILE_EXT_RE.search(tok):
            return tok
    return None


def is_file_size(text):
    """这行是不是文件大小（431.8K / 1.2M）？"""
    return bool(FILE_SIZE_RE.match(text or ''))


def kind_label(kind):
    """类型的中文名，给日志和 prompt 用。"""
    return KIND_LABELS.get(kind, kind or '未知')
