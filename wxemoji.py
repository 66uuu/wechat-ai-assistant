# -*- coding: utf-8 -*-
"""
wxemoji.py —— 微信内置表情（文本码）

为什么这条路最稳
----------------
微信的表情在**协议层就是文本码**，比如 `[旺柴]`、`[呲牙]`、`[强]`。
客户端负责把它渲染成表情图。所以只要把这段文本发出去，
对方看到的就是表情图，不需要点表情面板、不需要截图、不需要校准。

参考：pywechat 的 `Moments.post_moments(texts='...[旺柴]')` 就是靠这条路径，
      它是纯 UIAutomation 项目里唯一被 README 确认过的表情用法。

局限（必须说清楚）
------------------
这条路只能发**微信内置表情**，发不了你自己收藏的表情包（自定义表情）。
收藏表情没有文本码，只能点表情面板 —— 那条路见 wxsticker.py。

配置（config.json → sticker）
-----------------------------
    "sticker": {
        "enabled": true,
        "probability": 0.85,      # 每次回复带表情的概率
        "max_per_reply": 2,       # 一次最多几个内置表情
        "builtin": true,          # 是否启用内置表情（文本码）
        "position": "append"      # append=接在最后一条后面 / separate=单独发一条
    }

全部失败都只会"少一个表情"，绝不影响正常回复。
"""

import random
import re

# ---------------------------------------------------------------- 表情库
#
# 只收**确认存在**的微信内置表情码。分情绪组，按回复内容挑，
# 比纯随机自然一点（对方说难受，你回个 [呲牙] 就很怪）。

FRIENDLY = [
    '[微笑]', '[呲牙]', '[憨笑]', '[偷笑]', '[可爱]', '[鼓掌]', '[强]',
    '[握手]', '[抱拳]', '[OK]', '[胜利]', '[玫瑰]', '[爱心]', '[太阳]',
    '[咖啡]', '[啤酒]', '[耶]', '[666]', '[哇]', '[机智]', '[吃瓜]',
    '[旺柴]', '[捂脸]', '[奸笑]', '[社会社会]', '[让我看看]',
]

NEGATIVE = [
    '[叹气]', '[苦涩]', '[裂开]', '[汗]', '[擦汗]', '[无语]', '[委屈]',
    '[快哭了]', '[流泪]', '[凋谢]', '[皱眉]',
]

SURPRISE = [
    '[惊讶]', '[天啊]', '[Emm]', '[恐惧]', '[惊恐]', '[晕]', '[发呆]',
]

BYE = ['[再见]', '[挥手]']

# 关键词 → 情绪组。命中哪个用哪组，都没命中就用 FRIENDLY。
_NEG_WORDS = ('累', '难受', '烦', '难过', '哭', '崩溃', '不行了', '加班',
              '郁闷', '生气', '无语', '麻烦', '难搞', '寄了', '裂开')
_POS_WORDS = ('好', '行', '可以', '开心', '哈哈', '棒', '牛', '爽', '冲',
              '安排', '稳', '谢谢', '厉害')
_SUR_WORDS = ('真的', '居然', '竟然', '什么', '咋', '卧槽', '离谱', '啊？', '？')
_BYE_WORDS = ('晚安', '拜拜', '再见', '先忙', '回头聊', '走了', '睡了')


def _group_for(text):
    """根据回复文字挑一个情绪组。"""
    t = text or ''
    if any(w in t for w in _BYE_WORDS):
        return BYE
    if any(w in t for w in _NEG_WORDS):
        return NEGATIVE
    if any(w in t for w in _SUR_WORDS):
        return SURPRISE
    if any(w in t for w in _POS_WORDS):
        return FRIENDLY
    return FRIENDLY


def pick(text=''):
    """挑一个表情码。"""
    return random.choice(_group_for(text))


# ---------------------------------------------------------------- 配置

def _cfg(cfg):
    return (cfg or {}).get('sticker') or {}


def enabled(cfg):
    c = _cfg(cfg)
    if not c.get('enabled', False):
        return False
    return bool(c.get('builtin', True))


def _probability(cfg):
    try:
        p = float(_cfg(cfg).get('probability', 0.85))
    except Exception:
        p = 0.85
    return max(0.0, min(1.0, p))


def _max_per_reply(cfg):
    try:
        n = int(_cfg(cfg).get('max_per_reply', 2))
    except Exception:
        n = 2
    return max(1, min(n, 3))


# ---------------------------------------------------------------- 主入口

def decorate(parts, cfg, force=False):
    """给一批待发消息加上内置表情。返回新的 list。

    parts: split_reply() 拆出来的短消息列表
    force: True 时不看概率（测试用）

    规则：
      - 概率不过 → 原样返回
      - position=append   → 把表情码接在**最后一条**末尾（最常见，像真人随手补个表情）
      - position=separate → 单独追加一条"只有表情"的消息

    任何异常都返回原列表，绝不打断发送。
    """
    try:
        if not parts or not enabled(cfg):
            return parts
        if not force and random.random() > _probability(cfg):
            return parts

        c = _cfg(cfg)
        n = random.randint(1, _max_per_reply(cfg))
        # 按最后一条的内容挑情绪，避免"对方说难受我发呲牙"
        base = parts[-1] if parts else ''
        codes = []
        for _ in range(n):
            code = pick(base)
            if code not in codes:
                codes.append(code)
        if not codes:
            return parts

        position = str(c.get('position') or 'append').lower()
        out = list(parts)
        if position == 'separate':
            out.append(''.join(codes))
        else:
            # 接在末尾；中间补一个空格，免得和中文粘成一坨
            tail = out[-1].rstrip()
            if tail and not tail.endswith((' ', '\u3000')):
                tail += ' '
            out[-1] = tail + ''.join(codes)
        return out
    except Exception:
        return parts


def strip_codes(text):
    """把文本里的表情码去掉（统计字数时用）。"""
    try:
        return re.sub(r'\[[^\[\]]{1,6}\]', '', text or '')
    except Exception:
        return text or ''


if __name__ == '__main__':
    demo = ['行啊', '改天整一个', '你咋突然想起这个了']
    print('原样:', demo)
    print('加表情:', decorate(demo, {'sticker': {'enabled': True}}, force=True))
    for t in ['今天加班到十点，累死了', '哈哈哈哈太牛了', '晚安', '？真的假的']:
        print('%-16s -> %s' % (t, pick(t)))
