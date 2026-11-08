# -*- coding: utf-8 -*-
"""wxdb.py —— 微信 4.x 本地消息库「只读」通道

为什么有这个文件
----------------
原来的读消息链路是「PrintWindow 后台截图 → OCR」：每次约 1 秒，会读错字、
漏行、把多行并成一行；更麻烦的是**只能看到屏幕上渲染出来的那几条** ——
会话列表只渲染一屏（10~11 行），于是为了发现"看不到的人"加了三路补丁
（主动巡检 / 白名单点名 / 滚动找会话）。

微信 4.x 把消息存在本地 `xwechat_files/<账号>/db_storage/message/message_N.db`
（SQLCipher 加密）。本模块用 wechatauto-replica 解密**只读**这些库。实测：

  · 读一条会话 6 条消息：0.008~0.015 秒（OCR 约 1 秒）
  · content 是库里的原始文本，不存在 OCR 错字
  · sender_username 直接标明是谁发的，不用靠气泡在左在右去猜方向
  · 会话是全量的，不受"一屏 10 行"限制

★ 只读边界（很重要）
    本文件不调用任何发送 / 改备注 / 下载原图接口。
    发送仍由 wechat.py 原有链路完成（切前台约 0.49 秒）。
    所以这里**不需要控件树** —— 体检里"控件树拿不到"不影响本模块。

★ 失败即退
    任何异常都不向上抛：返回 []，由 engine 回退到 OCR，主链路行为不变。
"""

import re
import time

try:
    from wechat import Message
except Exception:          # 单独跑本文件做测试时可能没有上下文
    Message = None


# ---------------------------------------------------------------- 名称归一化
#
# ★ 为什么要有这个（2026-10-26 实测定位的真 bug）
#   会话标题是 OCR 读出来的，库里的名字是原文，两者**永远不相等**：
#       标题栏（OCR）：'<PRIVATE_INFO> (张三李四)'      ← 半角括号 + 空格
#       库里 remark  ：'<PRIVATE_INFO>（张三李四）'      ← 全角括号
#       库里 nick_name：'<PRIVATE_INFO>'
#   旧代码拿这个字符串直接喂 username_by_nickname() —— 它只按 **remark**
#   精确匹配，半角括号必然查不到；再退到 search_contact() 也是精确匹配，
#   0 条命中。于是每一轮都「数据库读不到 → 回退 OCR」，
#   数据库通道等于完全没生效（config 里 read_source 明明写着 db）。
#
#   更糟的是微信最小化时 OCR 根本截不到图（shot() 直接返回 None），
#   所以这个 bug 的真实后果是：**微信一收进任务栏，助手就彻底停摆**。
#   而数据库通道本来是唯一能在最小化状态下工作的读法。

_TRUNC = re.compile(r'[.．。…⋯]{2,}\s*$')
_TS_TAIL = re.compile(r'[\s\u3000]*\d{1,2}:\d{2}\s*$')
_DAY_TAIL = re.compile(r'[\s\u3000]*(昨天|前天|星期[一二三四五六日天])[\s\u3000]*$')


def norm_name(s):
    """把 OCR 名 / 库内名归一成同一个 key。

    处理四类抖动：
      1. 尾部时间戳   '张三 14:22' / '张三 昨天'
      2. 全角括号     '（' '）' → '(' ')'
      3. 所有空白     （含全角空格）
      4. OCR 截断省略 '<PRIVATE_INFO>(张三李...' → '<PRIVATE_INFO>(张三李'
    """
    s = (s or '').strip()
    s = _TS_TAIL.sub('', s)
    s = _DAY_TAIL.sub('', s)
    s = s.replace('（', '(').replace('）', ')')
    s = s.replace('［', '[').replace('］', ']')
    s = s.replace('：', ':')
    s = re.sub(r'[\s\u3000]+', '', s)
    s = _TRUNC.sub('', s)
    return s.lower()


def _truncated(s):
    """名字是不是被 OCR 截断了（尾部省略号）。截断名只能做前缀匹配。"""
    return bool(_TRUNC.search((s or '').strip()))

# 微信库里 type 字段是中文，映射到 engine / replier 使用的 kind 名
TYPE_MAP = {
    '文本': 'text',
    '图片': 'image',
    '动画表情': 'sticker',
    '语音': 'voice',
    '视频': 'video',
    '文件': 'file',
    '链接': 'link',
    '分享链接': 'link',
    '小程序': 'miniapp',
    '聊天记录': 'chatrecord',
    '位置': 'location',
    '名片': 'card',
    '系统': 'system',
    '红包': 'redpacket',
    '转账': 'transfer',
}

# 非文字消息在 prompt 里只放占位符（XML 原文对"怎么回"没有任何用，
# 塞进去还会把 context 撑爆；同时这也是 replier 防编造的前提）
KIND_PLACEHOLDER = {
    'image': '[图片]',
    'sticker': '[动画表情]',
    'voice': '[语音]',
    'video': '[视频]',
    'file': '[文件]',
    'link': '[链接]',
    'miniapp': '[小程序]',
    'chatrecord': '[聊天记录]',
    'location': '[位置]',
    'card': '[名片]',
    'redpacket': '[红包]',
    'transfer': '[转账]',
}


def kind_of(wx_type):
    """把微信库里的中文类型名换成 engine 的 kind。"""
    t = (wx_type or '').strip()
    if not t:
        return 'unknown'
    if t in TYPE_MAP:
        return TYPE_MAP[t]
    for k, v in TYPE_MAP.items():
        if k in t:
            return v
    return 'unknown'


class DbReader:
    """只读数据库阅读器。引擎侧只调 read_messages()。"""

    def __init__(self, log=None):
        self.log = log or (lambda m: None)
        self.db = None
        self.self_wxid = ''
        self.last_err = ''
        self.reads = 0
        self._names = {}            # 原始名 → username（含失败缓存）
        self._names_ts = {}         # 原始名 → 缓存时间（失败项会过期重试）
        self._idx = None            # 归一化名 → username（懒加载）
        self._idx_ts = 0.0
        self._dup = set()           # 有重名的归一化 key（一律不猜）
        self._chat_names = {}       # username → 显示名（list_message_chats）

    def ensure(self):
        if self.db is not None:
            return True
        try:
            from wechatauto import WeChatDB
        except Exception as e:
            self.last_err = '缺少 wechatauto-replica: %r' % (e,)
            return False
        try:
            t0 = time.time()
            self.db = WeChatDB()
            info = {}
            try:
                info = self.db.get_self_info() or {}
            except Exception:
                pass
            self.self_wxid = str(info.get('wxid')
                                 or getattr(self.db, 'wxid', '') or '')
            self.log('数据库通道就绪（本机 %s，初始化 %.2f 秒）'
                     % (self.self_wxid or '?', time.time() - t0))
            return True
        except Exception as e:
            self.last_err = repr(e)
            self.db = None
            self.log('数据库通道初始化失败，将回退 OCR：%r' % (e,))
            return False

    # ---------------------------------------------------------- 名字索引
    #
    # 为什么不用 username_by_nickname() 直接查：
    #   它只按 **remark** 精确匹配（实测：'<PRIVATE_INFO>（张三李四）' 能中，
    #   '<PRIVATE_INFO>' 返回 None —— 虽然库里 nick_name 就是'<PRIVATE_INFO>'）。
    #   而 OCR 读到的字符串带半角括号、空格、截断省略号，精确匹配必然失败。
    #
    # 正确做法：一次性拿全量映射自己建反查表。实测成本：
    #   nickname_map()        6496 条 / 0.02 秒
    #   list_message_chats()   133 条 / 0.19 秒
    # 建表总共约 0.2 秒，之后每次查名字是 dict 命中（微秒级）。

    def _build_index(self, force=False):
        if self._idx is not None and not force:
            if time.time() - self._idx_ts < 600:      # 10 分钟内复用
                return self._idx
        idx = {}
        dup = {}

        def put(key, u):
            """★ 撞车检测（2026-10-26 实测发现）。

            本机真的存在两个显示名完全相同的联系人（都叫 '👀'）。
            如果索引取"第一个"，程序就会把本该发给 A 的消息**发给 B** ——
            这比读不到消息严重得多。所以一旦发现同一个 key 指向不同
            username，就把这个 key 标成歧义、整条剔除，
            交给后面按备注精确匹配的退路；再查不到就返回空、
            由 engine 回退 OCR（宁可慢，也不能发错人）。
            """
            if not key or not u:
                return
            old = idx.get(key)
            if old is None:
                idx[key] = u
            elif old != u:
                dup[key] = True

        # ① 全量 username → 显示名（含备注名、群名）
        try:
            for u, disp in (self.db.nickname_map() or {}).items():
                put(norm_name(disp), u)
                if disp and u:
                    self._chat_names.setdefault(u, disp)
        except Exception as e:
            self.log('nickname_map 失败（%r），名字索引将不完整' % (e,))
        # ② 有消息往来的会话（list_message_chats 的 name 更贴近列表显示）
        try:
            for c in (self.db.list_message_chats() or []):
                u = c.get('username') or ''
                n = (c.get('name') or '').strip()
                if not u or not n:
                    continue
                self._chat_names[u] = n
                put(norm_name(n), u)
        except Exception as e:
            self.log('list_message_chats 失败（%r），名字索引将不完整' % (e,))

        for k in dup:
            idx.pop(k, None)
        self._dup = set(dup)
        self._idx = idx
        self._idx_ts = time.time()
        if idx:
            self.log('名字索引就绪（%d 条，%d 条重名已剔除不猜）'
                     % (len(idx), len(dup)))
        return idx

    def _lookup_index(self, contact):
        """归一化查表；查不到再试前缀（OCR 截断）。返回 username 或 ''。"""
        idx = self._build_index()
        if not idx:
            return ''
        k = norm_name(contact)
        if not k:
            return ''
        if k in idx:
            return idx[k]
        # 变体 1：括号互换（OCR 有时把全角读成半角、有时反过来）
        alt = k.replace('(', '（').replace(')', '）')
        if alt in idx:
            return idx[alt]
        # 变体 2：OCR 截断 —— 只用前缀匹配，且要求够长（≥4 字）避免误配
        if _truncated(contact) and len(k) >= 4:
            hits = [u for kk, u in idx.items() if kk.startswith(k)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                self.last_err = '名字前缀命中 %d 个（%s），不猜' % (
                    len(hits), contact)
        return ''

    def username(self, contact):
        """中文显示名 → wxid / 群 id。取不到返回空串。"""
        c = (contact or '').strip()
        if not c:
            return ''
        if not self.ensure():
            return ''
        # 成功结果永久缓存；失败结果 120 秒后重试（对方可能刚改备注）
        if c in self._names:
            if self._names[c]:
                return self._names[c]
            if time.time() - self._names_ts.get(c, 0.0) < 120:
                return ''

        u = self._lookup_index(c)

        # ★ 重名保护（2026-10-26）：本机真有两个显示名都是 '👀' 的联系人。
        #   索引已把这种 key 剔掉，这里再拦一道 —— 后面的 search_contact
        #   是精确匹配，但它只会返回其中一个，等于替我们"猜"了。
        #   读错人的聊天记录会导致回复文不对题，宁可回退 OCR 慢一点。
        if not u:
            self._build_index()
            if norm_name(c) in self._dup:
                self._names[c] = ''
                self._names_ts[c] = time.time()
                self.last_err = ('%r 在通讯录里有重名，无法确定是哪一个，'
                                 '不猜' % c)
                return ''

        # 退路 1：库自带接口（只按 remark 精确匹配，能中就说明名字很干净）
        if not u:
            try:
                u = self.db.username_by_nickname(c) or ''
            except Exception:
                u = ''
        # 退路 2：search_contact —— ★ 返回的键是 nick_name，不是 nickname！
        #   （旧代码写成 h.get('nickname')，恒为 None，等于这段从来没生效）
        if not u:
            try:
                hits = self.db.search_contact(c) or []
                for key in ('remark', 'nick_name', 'nickname', 'name'):
                    for h in hits:
                        if (h.get(key) or '').strip() == c and h.get('username'):
                            u = h['username']
                            break
                    if u:
                        break
                if not u and len(hits) == 1 and hits[0].get('username'):
                    u = hits[0]['username']
            except Exception:
                u = ''

        self._names[c] = u
        self._names_ts[c] = time.time()
        return u

    # ---------------------------------------------------------- 会话列表
    def sessions(self):
        """全量会话列表（不依赖窗口，最小化也能读）。

        返回 [{name, username, unread, summary, last_time, last_sender}]，
        按最近活跃倒序。读一次约 0.02 秒。

        ★ 这是"甩掉 OCR"的关键：微信 4.x 会话列表只渲染一屏 10~11 行，
          所以 OCR 那一路才需要「红点 / 变化 / 今天时间 / 主动巡检 / 点名」
          五路补丁去猜"还有谁没看到"。库里是全量 100+ 条，且 unread 是
          精确数字，一次就全拿到了。
        """
        if not self.ensure():
            return []
        try:
            rows = self.db.get_sessions() or []
        except Exception as e:
            self.last_err = repr(e)
            return []
        try:
            self._build_index()
        except Exception:
            pass
        out = []
        for r in rows:
            u = r.get('username') or ''
            if not u:
                continue
            name = (self._chat_names.get(u) or u)
            out.append({
                'name': name,
                'username': u,
                'unread': int(r.get('unread') or 0),
                'summary': (r.get('summary') or '').strip(),
                'last_time': _epoch(r.get('last_time')),
                'last_sender': r.get('last_sender') or '',
            })
        out.sort(key=lambda x: x['last_time'], reverse=True)
        return out

    def read_messages(self, contact, limit=40, username=None):
        """读某会话最近 limit 条，返回 [wechat.Message]，顺序旧 → 新。

        username：已经知道 wxid 时直接传（sessions() 那条路就是），
        可以完全绕开名字解析 —— 同名联系人也就不会串。
        """
        if not self.ensure():
            return []
        u = username or self.username(contact)
        if not u:
            self.last_err = '库里找不到联系人：%s' % contact
            return []
        try:
            rows = self.db.get_messages(u, limit=limit) or []
        except Exception as e:
            self.last_err = repr(e)
            return []
        self.reads += 1
        self.last_err = ''

        out = []
        for r in rows:
            raw = r.get('content') or ''
            kind = kind_of(r.get('type'))
            sender = str(r.get('sender_username') or '')
            side = ('outgoing'
                    if (self.self_wxid and sender == self.self_wxid)
                    else 'incoming')

            if kind == 'text':
                text = raw
                # 群聊正文自带 "wxid_xxx:\n" 前缀，剥掉（否则会读成
                # "<REDACTED_WXID>...: <PRIVATE_INFO>"，身份和内容混在一起）
                prefix = sender + ':'
                if sender and text.startswith(prefix):
                    text = text[len(prefix):].lstrip()
            else:
                text = KIND_PLACEHOLDER.get(kind, '[%s]' % kind)

            if Message is not None:
                m = Message(text, side, 0, 0, 0, 0, sender=sender or None,
                            kind=kind, synthetic=(kind != 'text'),
                            ts=_epoch(r.get('create_time')))
            else:
                m = _FallbackMessage(text, side, kind, sender,
                                     _epoch(r.get('create_time')))
            out.append(m)
        return out


def _epoch(v):
    """create_time → epoch 秒。库里有时候给的是毫秒，顺手兼容一下。"""
    try:
        f = float(v or 0)
    except Exception:
        return 0.0
    if f > 1e11:               # 毫秒（sort_seq 那种量级）
        f /= 1000.0
    return f if f > 0 else 0.0


class _FallbackMessage(object):
    """wechat.Message 不可用时的最小替身（只用于单独测试本模块）。"""

    __slots__ = ('text', 'side', 'kind', 'sender', 'score', 'synthetic',
                 'x0', 'y0', 'x1', 'y1', 'ts')

    def __init__(self, text, side, kind, sender, ts=0.0):
        self.text, self.side, self.kind = text, side, kind
        self.sender = sender
        self.score = 1.0
        self.synthetic = kind != 'text'
        self.ts = ts
        self.x0 = self.y0 = self.x1 = self.y1 = 0

    @property
    def incoming(self):
        return self.side == 'incoming'

    @property
    def is_text(self):
        return self.kind == 'text'

    def __repr__(self):
        return 'DbMessage(%s/%s, %r)' % (self.side, self.kind, self.text)
