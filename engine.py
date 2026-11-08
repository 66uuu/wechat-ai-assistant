# -*- coding: utf-8 -*-
"""
engine.py —— 主循环（读消息 → 判断要不要回 → 生成 → 发送）

轮询策略（关键的性能与干扰控制）：
    每一轮先做两件极便宜的事：
      1. PrintWindow 截图          0.017s   不抢焦点
      2. 消息区指纹比对             <0.001s
    指纹没变 → 说明没有新消息 → 直接睡，完全不跑 OCR。
    只有指纹变了才跑 OCR（约 1 秒）。所以"没人发消息"的时候，
    整个程序的开销约等于零，也不会打扰用户。

两种工作模式：
    mode = 'current'  只盯着当前打开的那个会话（最安全，零切换）
    mode = 'auto'     还会扫左侧列表的未读红点，自动切到白名单里的会话
                      （切会话需要短暂碰前台，所以只在用户离开电脑时才做）
"""

import json
import hashlib
import os
import random
import re
import threading
import time

import safety
import secret as secret_mod
import winenv
from kinds import kind_label
from replier import check_safe_reply, split_reply

EV = safety.EV

HERE = os.path.dirname(os.path.abspath(__file__))

#: 安全阀挡下发送时，FocusSteal 给出的 reason 里一定带这几个词之一。
#: 用它来区分「主动让路」和「真失败」—— 两者处理方式完全不同：
#:   主动让路 → 存待发队列，等你离开再发（内容不变，不重新调 AI）
#:   真失败   → 解除去重锁定，下一轮重试
_IDLE_BLOCK_MARKS = ('待发队列', '用户正在使用电脑', '用户操作中途回来了')


def is_idle_blocked(reason):
    """这次发送失败是不是"用户在用电脑"这个安全阀挡下的。"""
    r = reason or ''
    return any(m in r for m in _IDLE_BLOCK_MARKS)


def load_whitelist(cfg):
    """读白名单文件，返回 set。文件不存在就返回空集合。"""
    rel = ((cfg.get('reply') or {}).get('whitelist_file')
           or 'wechat_whitelist.txt')
    path = rel if os.path.isabs(rel) else os.path.join(HERE, rel)
    names = set()
    try:
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                for ln in f:
                    ln = ln.strip()
                    if ln and not ln.startswith('#'):
                        names.add(ln)
    except Exception:
        pass
    return names


def _norm_name(s):
    """会话名归一化 —— 专治 OCR 抖动（2026-09-29 新增）。

    ★ 为什么必须有这个（这是一个真实的生产 bug）：
      OCR 从会话列表读出来的名字**带时间戳后缀、括号还可能是全角**：
          列表里：  '<PRIVATE_INFO>（张三李...14:22'
          标题栏：  '<PRIVATE_INFO> (张三李四) 14:18'
      这两个字符串**不相等**，于是：
        1) `_cycle_auto` 里 `n == cur` 的"排除当前会话"失效
           → 程序把**用户正打开着的会话**误判成"要切过去才能回的人"
        2) 切会话要抢前台，而用户正坐在电脑前（idle < 阈值）
           → 安全阀每次都拦下 → 一轮轮空转，**永远不回**
        3) `diff_sessions` 拿带时间戳的名字当 key
           → 时间一跳名字就变，每个会话每轮都被判成"有新动静"
      归一化后这三处全部恢复正常。
    """
    s = (s or '').strip()
    # 去掉尾部时间戳（'14:22' / '13:37' / '昨天 14:22' 之类）
    s = re.sub(r'[\s\u3000]*(\d{1,2}:\d{2})\s*$', '', s)
    s = re.sub(r'[\s\u3000]*(昨天|前天|星期[一二三四五六日天])[\s\u3000]*$', '', s)
    # 全角括号 → 半角
    s = s.replace('（', '(').replace('）', ')')
    # 去掉所有空白
    s = re.sub(r'[\s\u3000]+', '', s)
    return s


def _same_session(a, b):
    """两个会话名是不是同一个（容忍 OCR 抖动 / 截断 / 时间戳）。"""
    na, nb = _norm_name(a), _norm_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True

    # ★ 先按截断符取"词干"。
    #   列表把长名字截成 '<PRIVATE_INFO>(张三李...'，而标题栏给的是
    #   '<PRIVATE_INFO>(张三李四)' —— 直接比前缀会差在截断处那个字符上
    #   （'四)' vs '...'），所以要把 '...' 之后的部分砍掉再比。
    def _stem(s):
        for mark in ('...', '…'):
            i = s.find(mark)
            if i >= 0:
                return s[:i]
        return s

    sa, sb = _stem(na), _stem(nb)
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    short, long_ = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    # 至少 3 个字才允许前缀命中 —— 防单字名误伤（'志' 会命中 '<PRIVATE_INFO>'）
    return len(short) >= 3 and long_.startswith(short)


def diff_sessions(prev, cur):
    """比较两次会话列表快照，返回"有新动静"的会话名。

    这是未读红点之外的**第二路信号**，两者互补：
      - 红点检测：微信明确标了未读角标，精度高，但依赖角标绘制
      - 预览变化：某会话的预览文字或时间变了 / 冒出了新会话，说明刚有消息
    两路取并集，漏报的概率就很小了。多出来的候选只是多切一次会话，
    到了那边还会再校验"最后一条是不是对方发的"，所以不会误回。
    """
    if prev is None:
        return []
    # ★ 用**归一化后**的名字做 key（2026-09-29 修复）。
    #   原来直接用 r['name']，而列表读出来的名字带时间戳后缀
    #   （'<PRIVATE_INFO>（张三李...14:22'）—— 时间一跳名字就变，
    #   于是每个会话每一轮都被判成"新冒出来的"，candidates 永远非空。
    pm = {_norm_name(r['name']): r for r in prev}
    out = []
    for r in cur:
        n = r['name']
        p = pm.get(_norm_name(n))
        if p is None:
            out.append(n)                    # 新冒出来的会话（一般是刚置顶）
        elif (p.get('preview') != r.get('preview')
              or p.get('time') != r.get('time')):
            out.append(n)
    return out


class Engine(threading.Thread):
    def __init__(self, cfg, store, wc, replier, log=None):
        super().__init__(daemon=True, name='engine')
        self.cfg = cfg
        self.store = store
        self.wc = wc
        self.replier = replier
        self.log = log or (lambda m: print('[引擎]', m, flush=True))

        self.whitelist = load_whitelist(cfg)
        self.mode = ((cfg.get('engine') or {}).get('mode') or 'current')
        self._seen = {}            # 去重：(contact, text) -> ts
        self._last_reply = {}      # contact -> ts
        self._fail_streak = {}     # contact -> 连续失败次数（用于退避）
        self._fail_ts = {}         # contact -> 上次失败时间
        self._baseline_done = set()  # 已建立基线的会话
        self._sessions_snapshot = None   # 上一次的会话列表快照（用于 diff）
        # ★ 每个会话"上次看到的样子"：{归一化名: (预览, 时间, 检查时刻)}。
        #   用于第三路信号 —— 用户看过消息后红点消失、又没打开那个会话时，
        #   靠它发现"白名单的人今天发过消息，但我可能还没回"（2026-09-29 新增）。
        self._preview_seen = {}
        # ★ 主动巡检的节流表：{归一化名: 上次巡检时刻}。
        #   用户要求"不管已读未读，只要最后一条不是我发的就回"（2026-09-29）。
        self._proactive_seen = {}
        # ★ 主动聊天（用户要求"就算对面没发消息也可以主动聊"）的节流。
        self._last_proactive_chat = 0.0    # 上次主动发起的时间
        self._proactive_chat_turn = 0      # 轮换挑人的游标
        # ★ 白名单点名的节流表：{白名单里的干净名字: 上次点名时刻}。
        #   第五路信号 —— 见 _rollcall_due 上面那段说明（2026-09-29）。
        #   ★ 这个变量必须在这里初始化：_rollcall_due 会读它，
        #     漏了就是 AttributeError，而且异常会冒到每轮的 try/except，
        #     表现成"点名功能静默失效"。
        self._rollcall_seen = {}
        self._reply_lock = threading.Lock()
        # ★ 只读数据库通道（2026-10-25 新增，B 档）。
        #   None = 还没初始化；首次用到时才建（初始化约 1 秒）。
        #   失败/异常一律回退 OCR，主链路行为不变。
        self._dbr = None
        self._dbr_logged = False
        self._last_read_src = 'ocr'   # 面板上标注这条消息是怎么读到的

        # ★ 待发队列（2026-10-26 新增；2026-10-29 升级为 SQLite 后端）。
        #   用户的诉求是「程序运行时绝不能夺取电脑控制权，鼠标都用不了
        #   这个问题绝对不能出现」。技术上微信 4.x 没有任何后台输入通道
        #   （UIA/MSAA/PostMessage 三条路实测全部无效），所以"发消息"这一步
        #   注定要短暂借用前台。能做的保证是：**只在你离开电脑时才借**。
        #   于是有了这个队列 —— 你在电脑前时，回复不丢，只是排队；
        #   你一起身（idle >= 阈值），队列自动补发。
        #   升级点：JSON 文件 → SQLite（send_queue.py），带幂等键、
        #   指数退避、死信、面板操作；老 JSON 队列在首次启动时一次性迁移。
        self._pending_loaded = False
        self._sq = None              # SendQueue，首次用到时建（失败回退 None）
        self.stat_queued = 0          # 进过队列的条数（面板显示用）
        self.stat_flushed = 0         # 从队列补发成功的条数
        # ★ 消息游标（2026-10-29 新增，P0-3）：持久化的"这条消息处理到哪了"。
        #   重启后不会把 dedup 窗口内已回过的消息再回一遍。
        self._cursor = None           # MsgCursor，首次用到时建

        # 立即尝试建两个 SQLite 后端；失败不致命（日志说明，行为退回旧版）。
        try:
            from send_queue import SendQueue
            qcfg = self.cfg.get('queue') or {}
            backoff = qcfg.get('backoff_seconds')
            base = os.path.dirname(os.path.abspath(__file__))
            self._sq = SendQueue(
                os.path.join(base, 'data', 'send_queue.db'),
                backoff=[float(x) for x in backoff] if backoff else None,
                dead_letter_after=qcfg.get('dead_letter_after'),
                max_queue_size=int(qcfg.get('max_queue_size') or 2000))
        except Exception as _e:
            self.log('待发队列 SQLite 后端初始化失败（退回 JSON 队列）：%r' % (_e,))
            self._sq = None
        try:
            from msg_cursor import MsgCursor
            base = os.path.dirname(os.path.abspath(__file__))
            self._cursor = MsgCursor(
                os.path.join(base, 'data', 'msg_cursor.db'))
        except Exception as _e:
            self.log('消息游标初始化失败（退回内存去重）：%r' % (_e,))
            self._cursor = None
        self._pending_out = []        # 仅迁移期间使用；正常路径走 self._sq

        self.stat_cycles = 0
        self.stat_ocr_runs = 0
        self.stat_replies = 0
        self.stat_skipped = 0
        self.last_cycle_info = ''
        self.last_error = ''
        self._hidden_notified = False   # "微信收进托盘"只提示一次，不刷屏
        self.window_hidden = False      # 微信是否收进托盘了（给面板显示用）
        self._locked_notified = False   # "电脑锁屏"也只提示一次
        self.desktop_locked = False     # 电脑是否锁屏了（给面板显示用）
        # ★ 上次真正跑过 OCR（= 真实看过画面内容）的时间。
        #   配合 _max_stale_s() 做"最长间隔兜底"，防止指纹假象把引擎卡死。
        self._last_ocr_ts = time.time()

    def _max_stale_s(self):
        """多久没真正看过画面就强制扫一次（秒）。可在 config 的 engine 段覆盖。

        默认 60 秒。★ 这是一道**兜底**，不是主机制（2026-09-29 更正）：
            主机制是 poll_changed 用 signature_max_diff 做灵敏的变化检测
            （静止画面 0、极小变化 190，分离度极好），正常情况一有新消息
            就会被立刻发现，根本轮不到这条兜底。
            它存在的意义只是"万一哪天检测又失灵了，最坏也不会永远不回"。

        取值权衡：
          - 太小（如 10s）→ 没人发消息时也频繁跑 OCR（每次约 1s），费 CPU；
          - 太大（如 300s）→ 兜底就不兜底了，出问题要等 5 分钟。
        60 秒是个"平时几乎不触发、出事时也救得回来"的位置。
        """
        try:
            return float(self.ecfg.get('max_stale_ocr_s', 60) or 60)
        except Exception:
            return 60.0

    # ------------------------------------------------------------ 配置

    def reload_cfg(self):
        scfg = self.cfg.get('reply') or {}
        self.mode = ((self.cfg.get('engine') or {}).get('mode') or 'current')
        self.whitelist = load_whitelist(self.cfg)
        self.replier.cfg = self.cfg
        self.replier.reload()
        self.log('配置已重载（模式=%s，白名单 %d 人）'
                 % (self.mode, len(self.whitelist)))

    @property
    def rcfg(self):
        return self.cfg.get('reply') or {}

    @property
    def ecfg(self):
        return self.cfg.get('engine') or {}

    @property
    def dry_run(self):
        return bool(self.cfg.get('dry_run', True))

    def _allow_focus(self):
        return bool((self.cfg.get('safety') or {}).get('allow_foreground_steal',
                                                       False))

    def _idle_threshold(self):
        """用户必须停手多少秒，才允许我们动一下前台。

        ★ 2026-10-26：默认值从 2.0 提到 90.0。这是用户抱怨
          「鼠标都用不了」的直接原因 —— 2 秒阈值在正常打字/看网页的
          节奏里几乎永远满足，等于程序一直在抢前台。
          90 秒意味着：只有用户真的起身离开了，才会动手发消息；
          他在电脑前的时候，消息进待发队列，一条都不会发。
        """
        try:
            v = float(self.ecfg.get('idle_threshold', 90.0))
        except Exception:
            v = 90.0
        # 下限 10 秒：配置里写 0/1 也不会退化成"随时抢"
        return max(10.0, v)

    # ---- 待发队列（2026-10-26 新增）----
    #
    # 为什么需要它：微信 4.x 是 Qt5.15.14 自绘界面，实测三条后台通道全部无效 ——
    #   · UIA  ：控件树只有 1 个节点（Qt 没启 accessibility bridge）
    #   · MSAA ：IAccessible 子节点全是空壳，accName/accRole 全空
    #   · PostMessage：投递 WM_LBUTTONDOWN / WM_CHAR 后输入框像素差异 = 0
    # 所以"发消息"这一步注定要真实占用前台。唯一能做到"绝不打扰"的办法
    # 就是**挑时间**：你在用电脑时排队，你离开时补发。
    #
    # 这也顺带解决了老行为的一个隐患：原来 idle 闸没过就直接放弃，
    # 靠下一轮重试 —— 而下一轮要重新读消息、重新调 AI，可能生成不一样的
    # 内容，甚至因为去重窗口过期而彻底漏回。现在内容一次定好，排队等发送。

    def _pending_path(self):
        base = os.path.dirname(os.path.abspath(__file__))
        d = os.path.join(base, 'data')
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        return os.path.join(d, 'pending_out.json')

    # ---------------------------------------------------------- 队列：SQLite 后端
    # （2026-10-29 升级：data/pending_out.json → data/send_queue.db，
    #   幂等键 + 指数退避 + 死信 + 面板操作。老 JSON 文件首次启动一次性迁移，
    #   迁移完改名 .migrated 保留现场，不删任何历史数据。）

    def _pending_load(self):
        """一次性迁移：老 JSON 队列 → SQLite。幂等，可重复调用。"""
        if self._pending_loaded:
            return
        self._pending_loaded = True
        if self._sq is None:
            return
        try:
            p = self._pending_path()
            if not os.path.exists(p):
                return
            with open(p, 'r', encoding='utf-8') as f:
                data = json.load(f)
            n = 0
            if isinstance(data, list):
                for i, item in enumerate(data):
                    if not isinstance(item, dict):
                        continue
                    contact = item.get('contact') or ''
                    parts = item.get('parts') or []
                    if not contact or not parts:
                        continue
                    key = 'migrate:%d:%d' % (int(item.get('ts') or 0), i)
                    _, is_new = self._sq.enqueue(
                        key, contact, parts,
                        policy={'why': item.get('why') or 'migrated'})
                    n += 1 if is_new else 0
            os.replace(p, p + '.migrated')
            self.log('老待发队列已迁移到 SQLite：%d 条（原文件改名 .migrated 保留）'
                     % n)
        except Exception as e:
            self.log('迁移老待发队列失败（不影响运行）：%r' % (e,))

    def _pending_push(self, contact, parts, why='', idem_key=None):
        """把一条回复放进待发队列。

        idem_key：消息游标指纹（有就带上）—— 同一条消息只入队一次。
        SQLite 后端不可用时退回内存列表（保底：别把回复弄丢）。
        """
        parts = [str(x) for x in (parts or []) if str(x or '').strip()]
        if not contact or not parts:
            return False
        if self._sq is not None:
            self._pending_load()
            key = idem_key or ('q:%s:%s' % (
                contact, hashlib.sha1(
                    ('|'.join(parts)).encode('utf-8')).hexdigest()[:16]))
            _, is_new = self._sq.enqueue(
                key, contact, parts, policy={'why': why})
            if not is_new:
                self.log('  → 该回复已在队列中（幂等命中），不重复入队')
                return True
            self.stat_queued += len(parts)
            self.log('  → 已存入待发队列（%s，%d 条），等你离开电脑后补发'
                     % (contact, len(parts)))
            return True
        # 回退：内存列表（引擎退出即丢，但比抛异常强）
        self._pending_out.append({
            'contact': contact, 'parts': parts, 'ts': time.time(),
            'tries': 0, 'why': why})
        self.stat_queued += len(parts)
        self.log('  → [回退模式] 回复已暂存内存队列（%s，%d 条）'
                 % (contact, len(parts)))
        return True

    def _pending_flush(self):
        """空闲窗口补发（SQLite 后端）。每轮调一次；不满足条件就什么都不做。

        返回 True 表示真的发了东西。
        """
        if self._sq is None:
            return False
        self._pending_load()
        if self.dry_run:
            return False
        # 用户还在用电脑 → 一条都不发（这就是"绝对不打扰"）
        try:
            idle = self.wc.activity.idle()
        except Exception:
            idle = -1
        if idle < 0 or idle < self._idle_threshold():
            return False

        max_age = float(self.ecfg.get('pending_max_age', 1800) or 1800)
        now = time.time()
        did = False
        for task in self._sq.due(limit=5):
            contact = task.get('contact') or ''
            parts = self._sq.parts_of(task)
            if not contact or not parts:
                self._sq.cancel(task['id'])
                continue
            # 过期回复发出去反而莫名其妙 → 死信（可观察，不静默丢）
            if now - float(task.get('created_at') or 0) > max_age:
                self._sq.expire(task['id'], 'expired(%.0fmin)'
                                % ((now - task['created_at']) / 60.0))
                self.log('待发队列过期转死信：%s（%.0f 分钟前生成）'
                         % (contact, (now - task['created_at']) / 60.0))
                continue
            self._sq.mark_sending(task['id'])
            ok_any = False
            aborted_at = None
            last_err = ''
            for i, seg in enumerate(parts):
                if i > 0:
                    time.sleep(random.uniform(self._part_gap_min(),
                                              self._part_gap_max()))
                res = self.wc.send_text(
                    seg,
                    allow_focus_steal=self._allow_focus(),
                    idle_threshold=self._idle_threshold(),
                    restore_focus=True,
                    dry_run=False,
                    use_mouse_click=bool(
                        self.ecfg.get('use_mouse_click', False)))
                if res.ok:
                    ok_any = True
                    did = True
                    self.stat_flushed += 1
                    self.store.add_message(contact, 'out', seg, kind='text',
                                           engine='queued',
                                           meta={'flushed': True, 'part': i + 1,
                                                 'of': len(parts)})
                else:
                    aborted_at = i
                    last_err = res.reason
                    self.log('  补发中断：%s（%s）' % (contact, res.reason))
                    break
            remain = parts[aborted_at:] if aborted_at is not None else []
            if ok_any:
                self.store.add_event(
                    'replied_queued',
                    '%s | %s' % (contact,
                                 ' || '.join(parts[:aborted_at
                                                  if aborted_at is not None
                                                  else len(parts)])))
                self.log('  队列补发成功：%s（%d 条）'
                         % (contact, len(parts) if aborted_at is None
                            else aborted_at))
                self._last_reply[contact] = time.time()
                self._note_success(contact)
            if aborted_at is not None:
                if is_idle_blocked(last_err):
                    # 用户回来了 → 主动让路，剩余分片等下一个空闲窗（不计失败）
                    self._sq.requeue_remainder(task['id'], remain, delay=60.0)
                else:
                    # 真失败 → 走指数退避，超限进死信
                    self._sq.mark_failed(task['id'], last_err)
                    self.store.add_event('queue_retry_scheduled',
                                         '%s | %s' % (contact, last_err))
            else:
                self._sq.mark_sent(task['id'])

        if did:
            self.wc.refresh_signature()
        return did


    # ---- 分条发送相关（2026-09-29 新增）----

    def _max_parts(self):
        """一次最多发几条。夹在 1~10，默认 4。

        ★ 2026-10-26：上限从 5 提到 10。原来的 5 条硬顶来自早期
          "发太多像刷屏"的判断，但用户反馈"一次只能发四五条"不够用。
          真正的节奏控制应该交给 part_gap_*（条间随机间隔）和
          max_replies_per_hour（频次闸），不必再用条数硬卡。
        """
        try:
            n = int(self.rcfg.get('messages_max') or 4)
        except Exception:
            n = 4
        return max(1, min(n, 10))

    # ------------------------------------------------ 表情（2026-10-26 新增）

    def _decorate_emoji(self, parts):
        """给待发消息附加微信内置表情（文本码）。失败原样返回。"""
        try:
            import wxemoji
            out = wxemoji.decorate(parts, self.cfg)
            if out != parts:
                self.log('  已附加内置表情：…%r' % (out[-1][-14:],))
            return out
        except Exception as e:
            self.log('  内置表情处理失败（已忽略）：%r' % (e,))
            return parts

    def _emoji_plan(self):
        """决定本轮表情走哪条路，返回 'sticker' / 'builtin' / None。

        ★ 为什么必须先定计划再发（2026-10-26）：
          如果"文字里加内置表情"和"单独发一个图片表情"各自独立掷骰子，
          就会出现一次回复既带 [呲牙] 又带一张表情包 —— 用力过猛，一眼假。
          所以这里统一掷一次：优先图片表情（更接近真人发的表情包），
          没有可用表情包时退回内置表情。
        """
        try:
            import wxsticker
            if wxsticker.enabled(self.cfg):
                has_any = bool(wxsticker.list_images(self.cfg)) or \
                    wxsticker.panel_ready(self.cfg)
                if has_any:
                    if random.random() <= wxsticker._probability(self.cfg):
                        return 'sticker'
                    return None          # 掷到"这轮不带表情"
        except Exception as e:
            self.log('  表情计划判断失败（走内置表情）：%r' % (e,))
        try:
            import wxemoji
            if wxemoji.enabled(self.cfg):
                return 'builtin'
        except Exception:
            pass
        return None

    def _maybe_send_sticker(self, contact, force=False):
        """文字发完之后补一个表情包（图片表情 / 收藏表情）。

        ★ 任何失败都只记日志，绝不把本轮判成失败 ——
          否则会触发"重发"，对方会收到重复文字。
        """
        try:
            import wxsticker
        except Exception as e:
            self.log('  wxsticker 不可用（已忽略）：%r' % (e,))
            return None
        try:
            res = wxsticker.maybe_send(
                self.wc, self.cfg, log=self.log,
                allow_focus_steal=self._allow_focus(),
                idle_threshold=self._idle_threshold(),
                force=force)
        except Exception as e:
            self.log('  表情包发送异常（已忽略）：%r' % (e,))
            return None
        if res and res.get('ok'):
            self.store.add_message(
                contact, 'out', '[表情包]', kind='sticker',
                engine='sticker',
                meta={'source': res.get('source'),
                      'detail': res.get('detail'),
                      'path': res.get('path')})
            self.log('  ✓ 已补发表情（%s）：%s'
                     % (res.get('source'), res.get('detail')))
        return res

    def _part_gap_min(self):
        try:
            return max(0.0, float(self.rcfg.get('part_gap_min') or 0.45))
        except Exception:
            return 0.45

    def _part_gap_max(self):
        try:
            v = float(self.rcfg.get('part_gap_max') or 1.1)
        except Exception:
            v = 1.1
        return max(self._part_gap_min(), v)

    # ---- 主动巡检（2026-09-29 用户要求）----

    def _proactive_enabled(self):
        """是否主动巡检白名单会话。默认开。

        需求说明："只要对方发了最后一条消息，只要最后一条消息不是我
        发过去的，你都要主动发消息，不管是否已读、是否没读。"
        """
        return bool(self.rcfg.get('proactive_reply', True))

    def _proactive_interval(self):
        """主动巡检的间隔（秒）。默认 300 = 5 分钟，最小 30 秒。"""
        try:
            return max(30.0, float(self.rcfg.get('proactive_interval') or 300))
        except Exception:
            return 300.0

    # ---- 主动发起聊天（2026-09-29 用户要求）----

    def _proactive_chat_enabled(self):
        """是否允许"没人说话时主动找对方聊一句"。默认开。

        需求说明："就算对面没有发消息，或者最后一条消息是我发的，
        你也可以主动发消息、主动聊天，或者组话题聊天。"
        """
        return bool(self.rcfg.get('proactive_chat', True))

    def _proactive_chat_interval(self):
        """两次主动发起之间至少隔多久（秒）。默认 1800 = 30 分钟。"""
        try:
            return max(120.0,
                       float(self.rcfg.get('proactive_chat_interval') or 1800))
        except Exception:
            return 1800.0

    def _proactive_chat_hours(self):
        """允许主动发起的时段（小时集合）。默认 9~22 点，半夜别去吵人。"""
        raw = self.rcfg.get('proactive_chat_hours')
        if not isinstance(raw, list) or not raw:
            return set(range(9, 23))
        out = set()
        for x in raw:
            try:
                out.add(int(x) % 24)
            except Exception:
                continue
        return out or set(range(9, 23))

    # ---- 白名单点名（2026-09-29 新增，第五路信号）----
    #
    # 为什么需要它 —— 一个真实故障：
    #   用户的「<PRIVATE_INFO>」等 8 个会话是**置顶**的，排在会话列表最上方。
    #   而微信 4.x 的会话列表**只渲染可视区**（实测：一屏 10~11 行）。
    #   当程序用搜索框打开「<PRIVATE_INFO>」（非置顶、在列表下方）时，
    #   微信会把列表**滚下去**，置顶区整段滚出屏幕。
    #   之后 PrintWindow 截到的列表里**根本没有<PRIVATE_INFO>这一行**，
    #   于是前四路信号（红点 / 变化 / 今天 HH:MM / 主动巡检）
    #   全部失效 —— 因为它们**都要求"先在列表里看到他"**。
    #   用户看到的现象就是：两个人都发了消息，只回了一个。
    #
    #   实测证据（同一台机器，相隔几分钟）：
    #     打开<PRIVATE_INFO>时：列表 = <PRIVATE_INFO>15:18 / <PRIVATE_INFO>15:18 / … / 公众号13:37
    #                     → <PRIVATE_INFO> 不在其中
    #     打开<PRIVATE_INFO>时：    列表 = <PRIVATE_INFO>14:38 / <PRIVATE_INFO>09/21 / … / <PRIVATE_INFO> / <PRIVATE_INFO>15:18 …
    #                     → <PRIVATE_INFO> 在最上面（置顶区）
    #
    #   所以必须有一条**不依赖会话列表**的发现路径：
    #   直接拿白名单里的名字去搜索框点名，打开看一眼，
    #   最后一条是对方发的就回。

    def _rollcall_enabled(self):
        """是否启用白名单点名。默认开。"""
        return bool(self.rcfg.get('whitelist_rollcall', True))

    def _rollcall_interval(self):
        """同一个人两次点名之间至少隔多久（秒）。默认 600 = 10 分钟。"""
        try:
            return max(60.0,
                       float(self.rcfg.get('rollcall_interval') or 600))
        except Exception:
            return 600.0

    def _rollcall_max_age(self):
        """点名时，最后一条消息超过这么久就不补回了（防翻旧账）。

        默认 1800 = 30 分钟。0 或负数 = 不限制。
        为什么需要：点名会打开"很久没人说话"的会话，
        如果不看时间就回，重启一次就会把几小时前的「你好」再回一遍。
        """
        try:
            return float(self.rcfg.get('rollcall_max_age', 1800))
        except Exception:
            return 1800.0

    def _rollcall_due(self, rows):
        """算出这轮该点名谁。返回白名单里的**干净名字**列表。

        跳过条件：
          - 已经出现在会话列表里（前四路信号会管他，不用点名）
          - 刚点过名，还没到 interval
        """
        if not self._rollcall_enabled() or not self.whitelist:
            return []
        visible = [(r.get('name') or '') for r in (rows or [])]
        now = time.time()
        interval = self._rollcall_interval()
        due = []
        for name in sorted(self.whitelist):
            name = (name or '').strip()
            if not name:
                continue
            if any(name in v for v in visible):
                # 他在列表里 → 交给前四路信号，同时刷新"见过"的时间
                self._rollcall_seen[name] = now
                continue
            if now - self._rollcall_seen.get(name, 0.0) < interval:
                continue
            self._rollcall_seen[name] = now
            due.append(name)
        return due

    # ---- 时间戳解析（点名时用来判断"这条有多旧"）----

    _WEEKDAY_NUM = {'一': 1, '二': 2, '三': 3, '四': 4,
                    '五': 5, '六': 6, '日': 7, '天': 7}

    def _parse_time_label(self, text, now=None):
        """把聊天区的时间分隔符解析成"距今多少分钟"；解析不出来返回 None。

        微信在聊天区插入的居中小字时间戳，实测有这几种写法：
            14:38                      今天
            昨天 14:38 / 昨天 上午 9:05
            星期三 14:38
            9月28日 14:38 / 9月28日 上午 9:05
            2026年9月28日 14:38

        ★ 为什么必须"整行匹配"而不是"包含 HH:MM 就算"：
          否则对方发一句「会议14:38」也会被当成时间戳，
          一个**偏新的假时间戳**会让"太旧不补回"这道闸失效 ——
          方向正好反了（该拦的没拦住）。
        """
        t = (text or '').strip()
        if not t:
            return None
        # 去掉 OCR 常带上的项目符号/空白
        t = t.strip(' \u3000·•-–—=~、,，.。')
        t = re.sub(r'[\s\u3000]+', ' ', t)
        if len(t) > 24:
            return None                  # 时间戳不会这么长，多半是正文
        if not re.search(r'[:：]', t):
            return None

        m = re.search(r'(\d{1,2})[:：](\d{2})\s*$', t)
        if not m:
            return None
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        head = t[:m.start()].strip()

        # 上午/下午/凌晨/晚上 → 24 小时制
        ampm = ''
        m2 = re.search(r'(凌晨|早上|上午|中午|下午|傍晚|晚上)\s*$', head)
        if m2:
            ampm = m2.group(1)
            head = head[:m2.start()].strip()
        if ampm in ('下午', '傍晚', '晚上') and hh < 12:
            hh += 12
        elif ampm in ('凌晨', '早上', '上午') and hh == 12:
            hh = 0

        now = now or time.time()
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                0, 0, 0, 0, 0, -1))

        # 日期部分 → 相对今天的天数（今天=0，昨天=1，前天=2 …）
        if not head:
            offset_days = 0
        elif head == '昨天':
            offset_days = 1
        elif head == '前天':
            offset_days = 2
        else:
            m3 = re.fullmatch(r'星期([一二三四五六日天])', head)
            if m3:
                wd = self._WEEKDAY_NUM[m3.group(1)]
                offset_days = (lt.tm_wday + 1 - wd) % 7
            else:
                m4 = re.fullmatch(r'(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日',
                                  head)
                if not m4:
                    return None
                y = int(m4.group(1)) if m4.group(1) else lt.tm_year
                mo, d = int(m4.group(2)), int(m4.group(3))
                try:
                    that = time.mktime((y, mo, d, 0, 0, 0, 0, 0, -1))
                except Exception:
                    return None
                offset_days = round((midnight - that) / 86400.0)
                if offset_days < 0:
                    return None          # 未来日期 → 解析错了，宁可不判

        target = midnight - offset_days * 86400.0 + hh * 3600.0 + mm * 60.0
        age = (now - target) / 60.0
        if age < -5:                     # 轻微时钟抖动容忍，再早就当解析失败
            return None
        return max(0.0, age)

    def _msgs_age_min(self, msgs, max_after=3):
        """估算"聊天区最后一条消息距今多少分钟"；读不准就返回 None。

        ★ 只在时间戳**紧贴底部**时才采信（最多允许它后面还有 max_after 条）。

        为什么不能"取最后一个时间戳"就算：
          微信的规则是"两条消息间隔超过 5 分钟才插一个时间戳"，
          所以一个时间戳后面可能跟着**一整段连续聊天**（跨度能到几小时）。
          如果时间戳后面还挂着很多条消息，它的年龄只是"最后一条年龄的上界"
          —— 拿它当"最后一条有多旧"会把**刚发来的**消息误判成旧的，
          方向正好反了：该回的没回，而这正是用户报的故障形态。
          所以：底部附近找不到时间戳 = 读不准 = 返回 None，
          由调用方按"未过期"处理（宁可补一句，也别漏掉用户在等的那条）。
        """
        msgs = list(msgs or [])
        n = len(msgs)
        if not n:
            return None
        # ★ 有精确时间就直接用（2026-10-25）：数据库通道会带上每条消息的
        #   create_time，比"猜居中小字时间戳"准确得多，也不受
        #   "一个时间戳后面挂一长串消息"那个坑影响。
        ts = float(getattr(msgs[-1], 'ts', 0) or 0)
        if ts > 0:
            return max(0.0, (time.time() - ts) / 60.0)
        lo = max(0, n - 1 - int(max_after))
        for i in range(n - 1, lo - 1, -1):
            age = self._parse_time_label(getattr(msgs[i], 'text', '') or '')
            if age is not None:
                return age
        return None

    # ------------------------------------------------------------ 闸门

    def in_quiet_hours(self, t=None):
        hours = self.rcfg.get('quiet_hours') or []
        h = time.localtime(t or time.time()).tm_hour
        return h in hours

    def whitelisted(self, contact):
        """这个联系人要不要自动回复？

        ★★ 空值必须直接判 False（2026-09-29 复查修复）★★

        原实现有个真实的漏洞：
            c = (contact or '').strip()
            for w in self.whitelist:
                if w and (w in c or c in w): return True
        当 contact 是 None / '' / 纯空白时，c = ''，
        而 **空字符串是任何字符串的子串** —— `'' in '<PRIVATE_INFO>'` 恒为 True，
        于是 whitelisted('') 返回 True。

        后果：auto 模式下如果 `chat_title()` 读不到会话标题（OCR 失败、
        标题被遮挡、窗口刚切换还没渲染完），它返回的是 ''，
        这个空名字会被当成"白名单里的人"，进而在**一个名字都没认出来的
        会话上**去回复 —— 相当于回复给不知道是谁的人。

        这不是理论风险：`_cycle_auto` 第 388 行在"没有候选会话"时
        会直接 `handle_conversation(cur, ...)`，而 cur 就可能是 ''。

        修法：名字为空就不可能是白名单成员，直接 False。
        另外要求名字至少 1 个非空白字符（length >= 1 且 strip 后非空）。
        """
        if self.rcfg.get('reply_to_unknown'):
            return True
        if not self.whitelist:
            return False
        c = (contact or '').strip()
        # ★ 空名字永远不算白名单成员（否则 '' in '任何人' 恒真）
        if not c:
            return False
        if c in self.whitelist:
            return True
        for w in self.whitelist:
            if not w:
                continue
            if w in c:                      # 昵称被截断/加了后缀，前缀命中
                return True
            # ★ 反向包含（c in w）要加最小长度门槛。
            #   否则白名单里写 "<PRIVATE_INFO>" 时，OCR 只读到 "志" 就会命中 ——
            #   一个字的名字太容易误伤（"志" 可能来自任何含"志"的名字）。
            #   实测：会话列表会把长名字截断成 "<PRIVATE_INFO>(张..."，
            #   所以我们**确实需要**反向包含，但至少要求 2 个字才允许。
            if len(c) >= 2 and c in w:
                return True
        return False

    def _whitelist_hit(self, name):
        """在列表名里找出对应的白名单条目，返回白名单里那个**干净的名字**。

        ★ 为什么需要（2026-09-29）：
          会话列表读出来的名字带时间戳后缀和截断符
          （'<PRIVATE_INFO>(张三李... 14:22'），拿它去点列表 / 填搜索框都可能
          找不到人 —— 搜索框里输 '<PRIVATE_INFO>(张三李... 14:22' 是搜不到的。
          而白名单里写的是干净前缀（'<PRIVATE_INFO>'），用它一定搜得到。
        """
        n = (name or '').strip()
        if not n:
            return n
        best = ''
        for w in self.whitelist:
            w = (w or '').strip()
            if not w:
                continue
            if w in n and len(w) > len(best):
                best = w
        return best or n

    def rate_ok(self):
        """频次限制。返回 (ok, reason)。

        ★ 数的是"回复次数"，不是"消息条数"（2026-09-29 修）。

        原来的实现用 count_out_since() 数 messages 表里 direction='out'
        的行数。开了多消息模式之后，**一次回复要发 2~3 条消息** ——
        于是 max_replies_per_hour=20 实际只允许每小时回 6~7 次。
        实测踩过：一次活跃聊天十几分钟就把 20 条打满，之后引擎每一轮都
        只写一行"已达每小时上限（20 条）"，AI 整点前一句话都不说。
        用户看到的就是"它又不回我了"，而面板上完全看不出这是限流。

        现在改成数 events 表里的回复事件（replied / replied_partial /
        proactive_chat），一次回复算一次。防失控的初衷不变，但不会再把
        正常聊天掐断。
        """
        hour = int(self.rcfg.get('max_replies_per_hour') or 0)
        day = int(self.rcfg.get('max_replies_per_day') or 0)
        if hour > 0:
            n = self._count_replies(3600)
            if n >= hour:
                return False, '已达每小时回复上限（%d 次）' % hour
        if day > 0:
            n = self._count_replies(86400)
            if n >= day:
                return False, '已达每天回复上限（%d 次）' % day
        return True, ''

    def _count_replies(self, seconds):
        """数最近 seconds 秒内回复了几次。

        优先用 store.count_replies_since()；老的 store（没有这个方法）
        回落到按消息条数折算，保证换代码过程中不会直接崩。
        """
        fn = getattr(self.store, 'count_replies_since', None)
        if callable(fn):
            return fn(seconds)
        # 回落：按"每条回复平均 2 条消息"粗估，宁可宽松也不要误封
        return int(self.store.count_out_since(seconds) / 2)

    def _fail_backoff_ok(self, contact):
        """连续失败退避（2026-09-29 复查新增）。

        背景：为了让"偶发失败"能重试，我们在 AI 失败/发送失败时
        撤掉了去重锁定。但这带来一个新风险 —— 如果失败是**持续性**的
        （余额耗尽、网络断了、微信一直不在前台），就会每轮都重试，
        疯狂调用 API 烧钱、刷满日志。

        折中：同一联系人连续失败时，等一小段时间再试。
            fail_count 1 → 等 5s
            fail_count 2 → 等 15s
            fail_count 3+ → 等 60s
        一旦成功（或换了个联系人），计数清零。

        返回 (ok, reason)。
        """
        cnt = self._fail_streak.get(contact, 0)
        if cnt <= 0:
            return True, ''
        wait = {1: 5.0, 2: 15.0}.get(cnt, 60.0)
        last = self._fail_ts.get(contact, 0.0)
        dt = time.time() - last
        if dt < wait:
            return False, ('%s 连续失败 %d 次，退避中（还需 %.0fs）'
                           % (contact, cnt, wait - dt))
        return True, ''

    def _note_fail(self, contact):
        self._fail_streak[contact] = self._fail_streak.get(contact, 0) + 1
        self._fail_ts[contact] = time.time()

    def _note_success(self, contact):
        self._fail_streak.pop(contact, None)
        self._fail_ts.pop(contact, None)

    def gap_ok(self, contact):
        gap = float(self.rcfg.get('min_reply_gap') or 0)
        if gap <= 0:
            return True, ''
        last = self._last_reply.get(contact, 0)
        dt = time.time() - last
        if dt < gap:
            return False, '距上次回复该联系人仅 %.0fs（下限 %.0fs）' % (dt, gap)
        return True, ''

    def dedup_ok(self, contact, text):
        win = float(self.rcfg.get('dedup_window') or 0)
        if win <= 0:
            return True
        key = (contact, (text or '').strip())
        now = time.time()
        # 清理过期
        for k in [k for k, t in self._seen.items() if now - t > win]:
            self._seen.pop(k, None)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True

    # ------------------------------------------------------------ 主循环

    def run(self):
        self.log('引擎启动（模式=%s，%s）'
                 % (self.mode, '演练模式：只记录不发送' if self.dry_run else '真实发送'))
        if self.dry_run:
            self.log('当前是演练模式（dry_run=true）：能识别、能生成回复，'
                     '但不会真的发出去。确认没问题后把 config.json 的 dry_run 改成 false。')
        if not self.whitelist and not self.rcfg.get('reply_to_unknown'):
            self.log('白名单为空，且 reply_to_unknown=false —— 不会回复任何人。'
                     '请在 wechat_whitelist.txt 里填要自动回复的联系人名字。')

        idle_poll = float(self.rcfg.get('idle_poll_interval') or 1.5)
        active_poll = float(self.rcfg.get('poll_interval') or 0.5)
        err_backoff = 1.0

        while not EV.stop.is_set():
            if EV.pause.is_set():
                time.sleep(0.2)
                continue
            if EV.reload.is_set():
                EV.reload.clear()
                try:
                    self.reload_cfg()
                except Exception as e:
                    self.log('重载配置失败: %r' % (e,))

            try:
                did_work = self.cycle()
                err_backoff = 1.0
                time.sleep(active_poll if did_work else idle_poll)
            except Exception as e:
                self.last_error = repr(e)
                self.log('本轮异常: %r' % (e,))
                time.sleep(err_backoff)
                err_backoff = min(err_backoff * 2, 10.0)

        self.log('引擎已退出')

    # ------------------------------------------------------------ 一轮

    def cycle(self):
        """跑一轮。返回 True 表示这一轮做了实事（需要更快地进入下一轮）。"""
        self.stat_cycles += 1

        # ★ 锁屏检查放在最前面。锁屏时 SetForegroundWindow 会被系统拒绝，
        #   消息**发不出去**（这是 Windows 的硬限制，不是脚本的问题）。
        #   所以整轮跳过，别去生成一条注定发不出去的回复、把日志刷满。
        #   锁屏期间收到的消息，解锁后指纹变了会被正常捡起来回复。
        try:
            if winenv.desktop_locked():
                self.desktop_locked = True
                if not self._locked_notified:
                    self._locked_notified = True
                    self.log('电脑处于锁屏/登录界面 —— 暂停处理。'
                             '锁屏时任何程序都无法把窗口切到前台，消息发不出去；'
                             '解锁后会自动继续，锁屏期间收到的消息也会正常回复。')
                self.last_cycle_info = '电脑已锁屏，等待解锁'
                return False
        except Exception:
            pass
        self._locked_notified = False
        self.desktop_locked = False

        # ★ 待发队列补发（2026-10-26）：只有用户确实离开了才动手。
        #   放在读消息之前 —— 欠下的账优先还。
        #   注意：这里刻意放在截图之前，因为补发不依赖本次截图，
        #   而且万一微信最小化（截图会失败），队列照样能等他回来再发。
        try:
            if self._pending_flush():
                return True
        except Exception as e:
            self.log('待发队列补发异常：%r' % (e,))

        if not self.wc.ensure():
            self.last_cycle_info = '找不到微信窗口'
            return False

        img, meta = self.wc.shot()
        # ★ 最小化时走数据库（2026-10-26 新增）。
        #   以前这里只有一个选择：要么还原窗口（打扰你），要么整轮放弃
        #   （等于微信一收进任务栏，助手就完全停摆）。
        #   现在数据库通道能在**完全不碰窗口**的前提下读到全量会话，
        #   所以最小化不再是"读不到"，而是"换一条不打扰你的路去读"。
        #   只有真到要**发送**的时候才需要窗口，那时 FocusSteal 的
        #   idle 闸会自己判断能不能动。
        db_read = self._db_autodiscover()
        minimized_db = False
        if img is None and meta.get('iconic') and db_read:
            minimized_db = True
        elif img is None and meta.get('iconic'):
            # ★ 微信最小化了（2026-10-26 新增分支）。
            #   以前 shot() 会自己 SW_SHOWNOACTIVATE 还原 —— 实测那一步
            #   就会把窗口顶到前台、把光标吸过去，等于每读一次消息就
            #   打扰用户一次。现在只有**你确实不在电脑前**（idle 闸通过）
            #   才还原；你在用电脑时，它就一直最小化着，绝不跳出来。
            idle = -1.0
            try:
                idle = self.wc.activity.idle()
            except Exception:
                pass
            if idle >= 0 and idle >= self._idle_threshold():
                try:
                    self.wc.revive_for_action()
                    self.log('你已停手 %.0f 秒，把微信还原出来读一次消息'
                             % idle)
                    img, meta = self.wc.shot()
                except Exception as e:
                    self.log('还原微信失败（继续跳过）：%r' % (e,))
            if img is None:
                self.last_cycle_info = ('微信已最小化 —— 不主动还原，'
                                        '免得窗口跳出来打断你')
                return False
        if img is None and not minimized_db:
            if meta.get('hidden'):
                # 用户把微信收进托盘了。不是错误，是正常状态 ——
                # 我们不去弹窗口（那会打扰用户），安静地等他自己打开。
                self.window_hidden = True
                if not self._hidden_notified:
                    self._hidden_notified = True
                    self.log('微信窗口已隐藏（收进托盘）—— 暂停读取，'
                             '点开微信后会自动继续。'
                             '（不想手动点？把 config.json 的 '
                             'engine.revive_hidden_window 改成 true，'
                             '脚本就会自己把它还原出来）')
                self.last_cycle_info = '微信已收进托盘，等待打开'
                return False
            self._hidden_notified = False
            self.last_cycle_info = '截图失败: %s' % (meta.get('err') or meta)
            return False
        self._hidden_notified = False
        self.window_hidden = False

        # 便宜路径：指纹变了 → 有新消息 → 跑 OCR
        #
        # ★★ 这条路径曾经"永远说没变化"，导致一条消息都不回（2026-09-29）★★
        #    根因不是截图坏了，而是**差异算法太粗**：
        #    原来用"平均绝对差 > 3.0"，而一条"你好"这样的短消息在
        #    消息区降采样后平均差只有 1.2 —— 信号被大面积背景稀释掉了。
        #    改用 capture.signature_max_diff（最大局部差）后，
        #    静止画面为 0、极小变化为 190，分离度极好。
        #
        #    现在再加上这道**最长间隔兜底**：不管指纹说什么，
        #    只要超过 max_stale_s 秒没真正看过画面，就强制跑一轮 OCR。
        #    这样即使未来检测又失灵，最坏也只是"慢一点"，绝不会"永远不回"。
        #
        # ★ 数据库通道没有"指纹"这个概念（每次都直接读库，0.02 秒），
        #   所以最小化走数据库时整段跳过 —— 既没必要，img 也是 None。
        if img is not None:
            changed, _ = self.wc.poll_changed(img)
            stale = (time.time() - self._last_ocr_ts) > self._max_stale_s()
            if not changed and not stale:
                self.last_cycle_info = '无变化（跳过 OCR）'
                return False
            if not changed and stale:
                # 走兜底路径：指纹一直说没变、但已经太久没看过真实画面了。
                # ★ 必须**立刻**刷新时间戳，否则下一轮又发现"还是超过 60 秒"，
                #   于是每轮都触发、日志刷屏（实测踩过：连着打了十几条"已 60 秒"）。
                #   这里记的是"我刚刚强制扫过"，不代表"扫出了消息"——
                #   哪怕扫完发现真没消息，也算看过一次，下一轮重新计时。
                self.log('已 %d 秒没读到新画面，强制扫一次（兜底）'
                         % int(time.time() - self._last_ocr_ts))
                self._last_ocr_ts = time.time()
                self.wc.refresh_signature()

        # ★ 统一在这里刷新"上次真正看过画面"的时间。
        #   放在这里（而不是只在 handle_conversation 里）的原因是：
        #   进入这个分支就说明**这一轮真的要跑 OCR 了** —— 无论后面是
        #   "扫到消息并回复"、"扫到但不在白名单"、还是"当前会话是我方最后一条"，
        #   都算"看过画面了"。只要少了这一句，那些"看过但没回"的轮次
        #   不会重置计时器，兜底就会**每轮都触发**（实测刷屏十几次）。
        self._last_ocr_ts = time.time()

        if self.mode == 'auto':
            return self._cycle_auto(img)
        return self._cycle_current(img)

    # ---- 模式一：只盯当前会话 ----

    def _cycle_current(self, img):
        # 没有截图就读不到"当前打开的是哪个会话" —— 这是个纯 UI 概念，
        # 数据库里没有。所以最小化 + 只盯当前会话 时只能跳过。
        if img is None:
            self.last_cycle_info = ('微信不可见，无法判断当前会话 —— '
                                    '「只盯当前会话」模式需要窗口可见')
            return False
        contact = self.wc.chat_title(img)
        if not contact:
            self.last_cycle_info = '读不到会话标题'
            return False
        return self.handle_conversation(contact, img, switched=False)

    # ---- 模式二：扫未读，自动切会话 ----

    def _cycle_auto(self, img):
        cur = self.wc.chat_title(img) if img is not None else ''

        # ★ 数据库全量会话（2026-10-26 新增，优先级最高）。
        #   它比下面五路都准：库里的 last_sender / last_time / unread
        #   是精确值，而 OCR 要靠在像素里猜红点、猜时间格式、猜有没有
        #   滚出屏幕。而且它不需要截图 —— 微信最小化时照样能发现新消息。
        #   数据库不可用（返回 None）时，完整回退到原来那五路，行为不变。
        db_todo = self._db_candidates()
        if db_todo:
            self.log('数据库发现待回复会话（精确判断，不依赖截图）：%s'
                     % db_todo[:5])
            return self._process_todo(db_todo, cur, img, rollcall=False)
        if db_todo is not None:
            # 数据库说"没人要回"。但数据库可能比界面慢半拍（消息还没落盘），
            # 所以每 max_stale_ocr_s 秒仍然完整跑一次下面那五路做交叉验证 ——
            # 平时每轮省掉 8~10 秒的截图+OCR，兜底照旧。
            last = getattr(self, '_last_ocr_sweep', 0.0)
            if img is None or (time.time() - last) <= self._max_stale_s():
                if self._try_proactive_chat():
                    return True
                self.last_cycle_info = '数据库：没有需要回复的会话'
                return False
            self._last_ocr_sweep = time.time()

        if img is None:
            self.last_cycle_info = '没有截图，且数据库通道不可用，本轮跳过'
            return False

        rows = self.wc.sessions(img)
        if not rows:
            self.last_cycle_info = '读不到会话列表'
            return False

        # 两路信号取并集：
        #   1) 未读红点（只看头像右上角，误报已压到 0）
        #   2) 会话预览/时间变化 或 冒出新的会话
        badge = {r['name'] for r in self.wc.unread_rows(img, rows)}
        changed = set(diff_sessions(self._sessions_snapshot, rows))
        self._sessions_snapshot = [dict(r) for r in rows]

        candidates = []
        for r in rows:
            n = r['name'].strip()
            # ★ 用 _same_session 而不是 n == cur（2026-09-29 修复）。
            #   列表里的名字带时间戳后缀、括号还可能是全角，和标题栏
            #   读出来的字符串**不相等** —— 用 == 的话当前会话排除不掉，
            #   程序就会去"切"一个本来就开着的会话。而切会话要抢前台，
            #   用户正用电脑时被安全阀拦下 → 一轮轮空转，永远不回。
            if not n or '折叠' in n or _same_session(n, cur):
                continue
            if n in badge or n in changed:
                candidates.append(n)

        todo = [n for n in candidates if self.whitelisted(n)]

        # ★ 第三路信号（2026-09-29 新增）：白名单会话"今天有动静"。
        #
        #   为什么需要它 —— 这是一个真实故障：
        #     用户看过消息后，微信的红点就消失了。如果他又没打开那个会话，
        #     上面两路信号（未读红点 / 当前打开的会话）**同时失效**，
        #     程序就会一轮轮空转、永远不回。用户的原话：
        #       "对面都发消息了，怎么这么久还不回复"
        #
        #   判据：会话列表里的时间**只有今天才显示 HH:MM**，
        #        更早的显示 MM/DD。所以"时间形如 HH:MM + 在白名单里"
        #        = 这个人今天发过消息。
        #   防重复：同一会话的（预览, 时间）没变时，5 分钟内不重复查；
        #          万一误判，handle_conversation 里还有
        #          "最后一条是我方发的就不回"这道闸兜着，不会重复回复。
        if not todo:
            fresh = []
            for r in rows:
                n = (r.get('name') or '').strip()
                if not n or '折叠' in n or _same_session(n, cur):
                    continue
                if not self.whitelisted(n):
                    continue
                stamp = (r.get('time') or '').strip()
                if not stamp:
                    # ★ OCR 有时把名字行和时间并成一个块（实测：
                    #   name='<PRIVATE_INFO>(张三李... 14:22'），此时 r['time'] 是空的。
                    #   从名字尾部再捞一次时间戳。
                    m = re.search(r'(\d{1,2}:\d{2})\s*$', n)
                    if m:
                        stamp = m.group(1)
                if not re.match(r'^\d{1,2}:\d{2}$', stamp):
                    continue                      # 不是今天 —— 不翻旧账
                prev = (r.get('preview') or '').strip()
                if not prev:
                    continue
                key = _norm_name(n)
                old = self._preview_seen.get(key)
                if old and old[0] == prev and old[1] == stamp:
                    if time.time() - old[2] < 300:
                        continue                  # 刚查过且没变化，别重复切会话
                self._preview_seen[key] = (prev, stamp, time.time())
                fresh.append(n)
            if fresh:
                self.log('白名单里有今天的新消息（红点可能已被你看掉）：%s'
                         % fresh)
            todo = fresh

        # ★ 第四路（2026-09-29 用户要求）：主动巡检。
        #
        #   需求说明：
        #     "只要我开启了这个程序……只要对方发了最后一条消息，
        #      只要最后一条消息不是我发过去的，你都要主动发消息，
        #      不管是否已读，是否没读。"
        #
        #   前三路都要靠某个**信号**（红点 / 当前会话 / 今天的 HH:MM 时间戳）。
        #   这一路不要信号 —— 每隔一段时间**主动切过去看一眼**：
        #     最后一条是对方发的 → 回
        #     最后一条是我方发的 → 撤回，等下一轮
        #
        #   会不会打扰用户？不会。切会话要抢前台，而抢前台受
        #   idle_threshold 管着 —— 用户在敲键盘/动鼠标时这一路根本执行不了，
        #   只有用户离开电脑时才会真的巡检。
        if not todo and self._proactive_enabled():
            interval = self._proactive_interval()
            now = time.time()
            due = []
            for r in rows:
                n = (r.get('name') or '').strip()
                if not n or '折叠' in n or _same_session(n, cur):
                    continue
                if not self.whitelisted(n):
                    continue
                if not (r.get('preview') or '').strip():
                    continue
                key = _norm_name(n)
                if now - self._proactive_seen.get(key, 0.0) < interval:
                    continue
                self._proactive_seen[key] = now
                due.append(n)
            if due:
                self.log('主动巡检白名单会话（只要最后一条不是我发的就回）：%s'
                         % due)
            todo = due

        # ★ 第五路（2026-09-29 新增）：白名单点名。
        #
        #   前四路**全都要求"先在会话列表里看到他"**。而微信 4.x 的会话
        #   列表只渲染可视区（一屏 10~11 行），并且置顶会话排在最上方：
        #   当程序用搜索框打开一个**非置顶**会话时，微信会把列表滚下去，
        #   置顶区整段滚出屏幕 —— 之后截到的列表里根本没有那些置顶的人。
        #   用户看到的现象就是：白名单两个人都发了消息，只回了一个。
        #
        #   这一路**不依赖会话列表**：直接拿白名单里的名字去搜索框点名，
        #   打开看一眼，最后一条是对方发的就回。
        #
        #   两道节流：
        #     - 同一个人的两次点名至少隔 rollcall_interval（默认 10 分钟）
        #     - 已经在列表里看到的人不点名（交给前四路）
        #   一道防翻旧账：最后一条超过 rollcall_max_age（默认 30 分钟）
        #   就不补回（见 handle_conversation 的 max_age_min 参数）。
        rollcall = False
        if not todo and self._rollcall_enabled():
            due = self._rollcall_due(rows)
            if due:
                self.log('白名单点名（会话列表里看不到他们，直接搜名字打开检查）：%s'
                         % due)
                todo = due
                rollcall = True

        if not todo:
            if candidates:
                self.last_cycle_info = ('有动静的会话 %s，但都不在白名单'
                                        % candidates[:3])
            else:
                self.last_cycle_info = '无未读/无变化'
            # 顺手看一眼当前会话（用户自己打开的那个）。
            # ★ cur 可能是 ''（chat_title 读不到）—— 此时不要往下走：
            #   空名字进了 handle_conversation 会一路走到回复逻辑，
            #   在"不知道是谁"的会话上发言。见 whitelisted 的说明。
            if (cur or '').strip():
                if self.handle_conversation(cur, img, switched=False):
                    return True

            # ★★ 这一段是 2026-09-29 修的关键漏洞 ★★
            #
            #   原来这里是 `return self.handle_conversation(...)` ——
            #   直接返回，**永远走不到下面那段"主动起话题"**。
            #   而"没人发消息 / 最后一条是我方发的"这两种情况恰好都
            #   落在这个分支里。也就是说：用户明确要求的
            #     "就算对面没有发消息，或者最后一条消息是我发的，
            #      你也可以主动发消息、主动聊天"
            #   在真实运行中**一次都不会发生** —— 因为触发它的入口
            #   被这个提前 return 堵死了。
            #
            #   （单测 t_chat_fires 直接调 _maybe_proactive_chat，所以测不出来；
            #     必须走 _cycle_auto 的整条链路才能发现。见 _test_proactive
            #     的 L 组用例。）
            if self._try_proactive_chat():
                return True
            return False

        return self._process_todo(todo, cur, img, rollcall)

    def _can_touch_ui(self):
        """现在能不能动微信界面（切会话 / 点鼠标 / 发消息）。

        ★ 2026-10-26 新增。这个判断原来只藏在 FocusSteal 里，代价是
          每个动作都要走完一遍完整流程才失败 —— 冒烟实测**一轮白跑 19 秒**
          （白名单点名 2 个人，每人试列表 + 试搜索框，全被拦，最后还要
          切回原会话再被拦一次）。

          更要命的是"切过去切不回来"：idle 刚好在切换途中掉下去时，
          界面会停在别人的会话上 —— 那才是真正的打扰。

          提到前面统一判断后：你在用电脑时，整轮一个会话都不切，
          只保留"就地处理当前打开的会话"这条零侵入路径。
        """
        if not self._allow_focus():
            return False, '配置里禁止碰前台（safety.allow_foreground_steal=false）'
        try:
            idle = self.wc.activity.idle()
        except Exception:
            return True, ''
        th = self._idle_threshold()
        if idle >= 0 and idle < th:
            return False, ('你正在用电脑（已停手 %.0f 秒，需要 %.0f 秒才动手）'
                           % (idle, th))
        return True, ''

    def _try_proactive_chat(self):
        """调 _maybe_proactive_chat，但把任何意外关在笼子里。

        主动聊天是"锦上添花"，绝不能因为它的任何 bug 把整轮正常回复
        流程带崩 —— 2026-09-29 的 set 下标 bug 就是从这个位置冒出去的
        （异常一路冒到 run() 的每轮 try/except，只在日志里留一句
        "本轮异常"，功能静默失效）。
        """
        try:
            return self._maybe_proactive_chat()
        except Exception as e:
            self.log('主动聊天异常（不影响正常回复）：%r' % (e,))
            return False

    def _maybe_proactive_chat(self):
        """到点了就主动找白名单里的人聊一句。返回 True 表示真的发了。

        需求说明："就算对面没有发消息，或者最后一条消息是我发的，
        你也可以主动发消息、主动聊天，或者组话题聊天。"

        ★ 三重保护，避免变成骚扰：
            1. 只在允许的时段（默认 9:00~22:00，半夜不吵人）
            2. 距上次主动发起至少 interval 秒（默认 30 分钟）
            3. 切会话要抢前台 —— 你正在敲键盘/动鼠标时根本执行不了，
               所以只有你离开电脑时它才会主动开口
        """
        if not self._proactive_chat_enabled():
            return False
        # ★ 这里必须走 sorted()：self.whitelist 是 load_whitelist() 返回的
        #   **set**，set 不能下标取值。
        #   2026-09-29 实测踩过：原来写的是 self.whitelist[i % len(...)]，
        #   每次进这个函数都抛 TypeError('set' object is not subscriptable)，
        #   而这一行在 try 之外 → 异常直接冒到 _cycle_auto → 被 run() 的
        #   每轮 try/except 吞掉，只在日志里留一句"本轮异常"。
        #   结果就是：**主动聊天这个功能一次都没成功跑过**，而且从面板上
        #   完全看不出来（既没有 proactive_chat 事件，也没有任何报错提示）。
        #   排序还有个好处：轮换顺序稳定，不会因为 set 的哈希顺序而乱跳。
        names = sorted(self.whitelist)
        if not names:
            return False
        now = time.time()
        if now - self._last_proactive_chat < self._proactive_chat_interval():
            return False
        if time.localtime(now).tm_hour not in self._proactive_chat_hours():
            return False
        ok, _why = self.rate_ok()
        if not ok:
            return False

        name = names[self._proactive_chat_turn % len(names)]
        self._proactive_chat_turn += 1
        # <0 表示"本进程还没主动开口过"（初值 0.0 时算出来是天文数字）
        gap_min = ((now - self._last_proactive_chat) / 60.0
                   if self._last_proactive_chat else -1.0)
        # 先记时间，免得这轮失败后下一轮立刻又试
        prev_chat = self._last_proactive_chat
        self._last_proactive_chat = now
        if gap_min < 0:
            # 本进程第一次主动开口（_last_proactive_chat 的初值是 0.0，
            # 直接减会算出 29844431 分钟这种离谱数字，日志里很吓人）。
            self.log('想主动找 %r 聊一句（本进程第一次主动开口）' % name)
        else:
            self.log('想主动找 %r 聊一句（距上次主动 %.0f 分钟）'
                     % (name, gap_min))

        try:
            res = self._open_for_reply(name)
            if not res.ok:
                # ★ 如果是安全阀挡下的（你在用电脑），这不是失败：
                #   把计时回滚，等你离开后立刻补上这次主动开口。
                if is_idle_blocked(res.reason):
                    self._last_proactive_chat = prev_chat
                    self.log('  你正在用电脑 —— 这次主动聊天先攒着，'
                             '等你离开再说（不是失败，不计入间隔）')
                    return False
                self.log('  切到 %r 失败，这轮不主动了：%s' % (name, res.reason))
                return False
            img2, _ = self.wc.shot()
            if img2 is None:
                return False
            got = self.wc.chat_title(img2)
            if not got:
                return False
            hist = self.store.history(got, limit=int(
                self.rcfg.get('context_rounds') or 12))
            reply, meta = self.replier.generate(got, '', hist, kind='text',
                                                opener=True)
            if not reply:
                self.log('  开场白生成失败：%s' % meta.get('err'))
                return False
            parts = split_reply(reply, max_parts=self._max_parts())
            if not parts:
                return False
            bad = [s for s in parts if not check_safe_reply(s)[0]]
            if bad:
                self.log('  开场白被内容检查拦下：%r' % (bad,))
                return False

            emoji_plan = self._emoji_plan()
            if emoji_plan == 'builtin':
                parts = self._decorate_emoji(parts)

            if self.dry_run:
                for seg in parts:
                    self.store.add_message(got, 'out', seg, kind='text',
                                           engine='dry_run')
                self.store.add_event('proactive_chat', '%s | %s'
                                     % (got, ' || '.join(parts)))
                self.log('  ↑ 演练模式，没有真的发出去')
                return True

            sent = []
            for i, seg in enumerate(parts):
                if i > 0:
                    gap = random.uniform(self._part_gap_min(),
                                         self._part_gap_max())
                    end = time.time() + gap
                    while time.time() < end:
                        if EV.stop.is_set():
                            break
                        time.sleep(0.05)
                r = self.wc.send_text(
                    seg, allow_focus_steal=self._allow_focus(),
                    idle_threshold=self._idle_threshold(),
                    restore_focus=True, dry_run=False,
                    use_mouse_click=bool(
                        self.ecfg.get('use_mouse_click', False)))
                if not r.ok:
                    self.log('  第 %d/%d 条发失败：%s'
                             % (i + 1, len(parts), r.reason))
                    break
                sent.append(seg)
                self.store.add_message(got, 'out', seg, kind='text',
                                       engine='proactive',
                                       meta={'part': i + 1, 'of': len(parts)})
            if sent:
                self._last_reply[got] = time.time()
                if emoji_plan == 'sticker':
                    self._maybe_send_sticker(got, force=True)
                self.wc.refresh_signature()
                self.store.add_event('proactive_chat', '%s | %s'
                                     % (got, ' || '.join(sent)))
                self.log('  ✓ 主动发出 %d 条：%r' % (len(sent), sent))
                return True
            return False
        except Exception as e:
            self.log('  主动聊天出错：%r' % (e,))
            return False

    def _open_for_reply(self, name):
        """主动去回复某人时切到他的会话：先列表，失败再降级搜索框。

        ★ 为什么必须有搜索框这一级（2026-09-24 实测）：
            名字是从**当前那张截图**里读出来的，但 `open_session` 会
            **重新截一张图**再找。这中间列表可能被新消息挤动，
            于是"刚才还在的名字"就找不到了。

            原来这里直接放弃 —— 那个人这一轮彻底回不了，日志只有一行。
            而白名单里的「<PRIVATE_INFO>」实测**经常不在左侧可见区**，
            没有这一级兜底，他的消息就永远没人回。
        """
        res = self.wc.open_session(name, allow_focus_steal=self._allow_focus(),
                                   idle_threshold=self._idle_threshold())
        if res.ok:
            return res
        self.log('切到 %r 失败：%s，改用搜索框兜底' % (name, res.reason))
        res2 = self.wc.open_session_by_search(
            name, allow_focus_steal=self._allow_focus(),
            idle_threshold=self._idle_threshold())
        if not res2.ok:
            self.log('切到 %r 失败：%s' % (name, res2.reason))
        return res2

    def _restore_session(self, name):
        """把界面切回 name 那个会话。

        ★ 为什么要两级兜底：会话列表是**动态**的 —— 列表按最新消息重排，
          原来的会话可能被新消息挤出可见区（实测踩过：切回来时报
          "会话列表里没找到 '<PRIVATE_INFO>'"）。这时按名字在列表里点就失效了。
          所以：
            第一级：在可见列表里按名字点（快，不碰搜索框）
            第二级：用顶部搜索框搜（慢一点，但只要能搜到就一定成功）
          以前这里是 `except Exception: pass`，失败了什么都不说 ——
          用户的界面就悄悄留在别人的会话上，正是他最讨厌的那种"失控感"。
          现在失败会明确写日志。
        """
        try:
            res = self.wc.open_session(name,
                                       allow_focus_steal=self._allow_focus(),
                                       idle_threshold=self._idle_threshold())
            if res.ok:
                return True
            self.log('切回 %r 没成功（%s），改用搜索框' % (name, res.reason))
        except Exception as e:
            self.log('切回 %r 时异常：%r，改用搜索框' % (name, e))

        try:
            # ★ 搜索框那一级用**白名单里的干净名字**（2026-09-29 修）。
            #   标题栏读出来的是 '<PRIVATE_INFO> (张三李四)'，直接拿去搜也能搜到，
            #   但白名单里写的是 '<PRIVATE_INFO>' —— 用干净前缀搜命中率更高，
            #   而且 _verify_switched 的"包含"判定对前缀一定成立。
            clean = self._whitelist_hit(name) or name
            res2 = self.wc.open_session_by_search(
                clean, allow_focus_steal=self._allow_focus(),
                idle_threshold=self._idle_threshold())
            if res2.ok:
                self.log('已用搜索框切回 %r' % name)
                return True
            self.log('切回 %r 失败：%s（界面可能停在别的会话上，'
                     '你可以手动点回去）' % (name, res2.reason))
        except Exception as e:
            self.log('切回 %r 失败：%r' % (name, e))
        return False

    # -------------------------------------------------- 单个会话的处理

    def _db_reader(self):
        """拿一个可用的 DbReader；不可用返回 None（调用方自行回退 OCR）。"""
        try:
            if self._dbr is None:
                import wxdb
                self._dbr = wxdb.DbReader(log=self.log)
            if not self._dbr.ensure():
                return None
            return self._dbr
        except Exception as e:
            self.log('数据库通道不可用（%r）' % (e,))
            return None

    def _db_autodiscover(self):
        """能不能用数据库来"发现该回谁"（而不靠截图+OCR）。"""
        src = str((self.ecfg or {}).get('read_source') or '').strip().lower()
        if src != 'db':
            return False
        if self.ecfg.get('auto_discover_from_db') is False:
            return False
        return self._db_reader() is not None

    def _db_candidates(self):
        """用数据库全量会话算出「该回谁」。

        返回 list = 可用（可能为空）；None = 数据库不可用。

        为什么这一路能取代原来那五路补丁：
          OCR 只能看到一屏 10~11 行，所以才有「红点 / 列表变化 / 今天
          HH:MM / 主动巡检 / 白名单点名」五路去猜"还有谁没看到"。
          库里是全量 100+ 条会话，`last_sender` 直接标明最后一条是谁发的，
          `last_time` 是精确时间戳，`unread` 是精确数字 —— 一次全拿到，
          0.02 秒，不用猜，也不用碰窗口。
        """
        dbr = self._db_reader()
        if dbr is None:
            return None
        ss = dbr.sessions()
        if not ss:
            return None
        max_age = float(self.ecfg.get('db_max_age_min') or 720) * 60.0
        now = time.time()
        todo = []
        for s in ss:
            name = (s.get('name') or '').strip()
            if not name:
                continue
            if not self.whitelisted(name):
                continue
            # 最后一条是我方发的 → 不回（和 handle_conversation 那道闸一致，
            # 这里先筛掉可以省掉后面切会话的开销）
            ls = s.get('last_sender') or ''
            if ls and dbr.self_wxid and ls == dbr.self_wxid:
                continue
            ts = s.get('last_time') or 0
            if not ts:
                continue                      # 时间未知 → 不猜
            if now - ts > max_age:
                continue                      # 太旧，不翻旧账
            todo.append(name)

        # ★ 白名单兜底（2026-10-26）：get_sessions() 只给最近 100 个会话，
        #   白名单里的人如果很久没说话就不在这个列表里。
        #   原来靠「点名」—— 打开搜索框搜名字、把会话切出来看一眼，
        #   那一步**要抢前台**（用户在敲字时必然被安全阀拦下，等于查不到）。
        #   现在名字解析修好了，可以直接按名字读库里的最后几条消息，
        #   完全不碰窗口。这才是"绝不夺取控制权"该有的做法。
        seen = {(s.get('name') or '').strip() for s in ss}
        cache = getattr(self, '_wl_checked', None)
        if cache is None:
            cache = self._wl_checked = {}
        checked = 0
        for name in list(self.whitelist or []):
            if name in seen or name in todo:
                continue
            if checked >= 8:                  # 单轮最多查 8 个，别把一轮拖长
                break
            if now - cache.get(name, 0.0) < 30:   # 30 秒内查过就不重复查
                continue
            cache[name] = now
            checked += 1
            try:
                msgs = dbr.read_messages(name, limit=6)
            except Exception:
                continue
            if not msgs:
                continue
            last = msgs[-1]
            if getattr(last, 'side', '') != 'incoming':
                continue                      # 最后一条是我方 → 不回
            ts = getattr(last, 'ts', 0) or 0
            if ts and now - ts > max_age:
                continue
            todo.append(name)
        return todo

    def _process_todo(self, todo, cur, img, rollcall=False):
        """把 todo 里的会话逐个打开、判断、回复。返回本轮是否做了实事。"""
        limit = int(self.ecfg.get('max_sessions_per_cycle') or 2)

        # ★ 先问一句"现在能动界面吗"（2026-10-26）。
        #   不能动就一个会话都不切 —— 既不白跑十几秒，也避免
        #   "切过去之后 idle 掉下来、切不回来、界面停在别人会话上"。
        can_ui, why_not = self._can_touch_ui()
        if not can_ui and todo:
            self.log('本轮不切会话：%s —— 只就地处理当前打开的会话' % why_not)
            todo = []

        did = False
        for name in todo[:limit]:
            if EV.stop.is_set():
                break
            # ★ 用白名单里那个**干净的名字**去切会话 ——
            #   列表名带时间戳后缀和截断符（'<PRIVATE_INFO>(张三李... 14:22'），
            #   直接拿去搜索框是搜不到人的（2026-09-29）。
            res = self._open_for_reply(self._whitelist_hit(name))
            if not res.ok:
                continue
            img2, _ = self.wc.shot()
            if img2 is None:
                continue
            got = self.wc.chat_title(img2)
            if not got:
                continue
            # ★ 点名这一路要带"太旧不补回"的闸（2026-09-29）：
            #   点名会主动打开列表里看不到的会话（多半是置顶或很久没动的），
            #   不看时间就回的话，重启一次可能把几小时前的消息再回一遍。
            #   其余几路**不受影响**（max_age_min=None）。
            self.handle_conversation(
                got, img2, switched=True,
                max_age_min=(self._rollcall_max_age() if rollcall else None))
            did = True
            time.sleep(0.3)

        # 切完回到原来那个会话，别把用户的界面留在别处
        if did and cur and self.ecfg.get('restore_session_after_switch', True):
            self._restore_session(cur)

        # ★ 一个候选都没切成功时，兜底看一眼**当前打开的会话**
        #   （2026-09-29 新增）。最典型的场景：用户就坐在电脑前，
        #   安全阀不让抢前台 → 切会话全失败 → 原来这里直接 return False，
        #   结果就是"用户明明打开着那个人的会话、对方也发了消息，就是不回"。
        #   既然切不过去，那就地处理眼前这个会话 —— 不碰前台也能回。
        if not did and (cur or '').strip():
            if self.handle_conversation(cur, img, switched=False):
                return True

        # ★ 实在没事可做 → 看看要不要主动找兄弟聊一句
        #   （用户 2026-09-29 要求："就算对面没有发消息，或者最后一条消息
        #    是我发的，你也可以主动发消息、主动聊天，或者组话题聊天"）
        # ★ 主动聊天隔离在自己的 try 里：它是"锦上添花"，绝不能因为它的
        #   任何意外把整轮正常回复流程带崩。
        #   （2026-09-29 的 set 下标 bug 就是从这个位置冒出去的。）
        if not did and self._try_proactive_chat():
            return True
        return did

    def _read_messages(self, contact, img):
        """读消息：优先只读数据库，失败/读不到就回退 OCR。

        为什么要有这条路（2026-10-25，B 档）：
          OCR 一次约 1 秒，会读错字、把多行并成一行，而且只能看到屏幕上
          渲染出来的那几条。数据库直读实测 0.03 秒，文本是原文、
          sender_username 直接标明方向。发送链路完全不变，仍是原来的
          UI 自动化（本函数只负责"读"）。

        ★ 回退规则：数据库返空（例如这个会话名在库里对不上）就当作
          没读到，交给 OCR —— 所以即使数据库这条路完全不可用，
          程序行为也跟改动前一样。
        """
        src = str((self.ecfg or {}).get('read_source') or 'ocr').strip().lower()
        if src == 'db':
            try:
                if self._dbr is None:
                    import wxdb
                    self._dbr = wxdb.DbReader(log=self.log)
                msgs = self._dbr.read_messages(contact)
                if msgs:
                    if not self._dbr_logged:
                        self._dbr_logged = True
                        self.log('读消息走数据库通道（失败会自动回退 OCR）')
                    self._last_read_src = 'db'
                    return msgs
                if self._dbr.last_err:
                    self.log('数据库读不到 %r（%s），回退 OCR'
                             % (contact, self._dbr.last_err))
            except Exception as e:
                self.log('数据库通道异常（%r），回退 OCR' % (e,))
        self._last_read_src = 'ocr'
        return self.wc.read_messages(img)

    def handle_conversation(self, contact, img, switched=False,
                            max_age_min=None):
        # ★ 入口就拦住空名字（防御性，2026-09-29 复查新增）。
        #   正常路径上层的 chat_title 已经拦过一次，但这是一个
        #   "认不出是谁就绝不发言"的硬约束，值得在入口再写一遍 ——
        #   因为这个函数一旦往下走就会真的把消息发出去。
        contact = (contact or '').strip()
        if not contact:
            self.last_cycle_info = '会话名为空，跳过（无法确认对方是谁）'
            return False

        msgs = self._read_messages(contact, img)
        self.stat_ocr_runs += 1
        # 真实看过一次画面内容了 —— 刷新"最长间隔兜底"的计时器
        self._last_ocr_ts = time.time()
        if not msgs:
            self.last_cycle_info = '%s：读不到消息' % contact
            return False

        # 找最后一条"对方发的"
        last_in = None
        for m in reversed(msgs):
            if m.side == 'incoming':
                last_in = m
                break
        # 最后一条是不是我们发的？是的话就不回（避免自说自话）
        last_any = msgs[-1]
        if last_any.side == 'outgoing':
            self.last_cycle_info = '%s：最后一条是我方消息，不回' % contact
            return False
        if last_in is None:
            self.last_cycle_info = '%s：没有对方的消息' % contact
            return False

        text = last_in.text.strip()
        kind = last_in.kind or 'text'
        klab = kind_label(kind)
        self.last_cycle_info = '%s：最后一条来自对方（%s）%r' % (contact, klab,
                                                              text[:30])

        # ★ "太旧不补回"闸（2026-09-29 新增，**只对白名单点名那一路生效**）。
        #
        #   点名会主动打开"会话列表里看不到"的会话 —— 它们多半是置顶的，
        #   或者已经很久没人说话。如果不看时间就回，重启一次就可能把
        #   几小时前的「你好」再回一遍，非常像机器人。
        #
        #   判据来自聊天区里微信自己插入的居中小字时间戳
        #   （见 _msgs_age_min / _parse_time_label）。
        #   读不到时间戳 → 按"未过期"处理：宁可偶尔补一句，也不要
        #   把用户真正在等的那条消息漏掉（用户的原始诉求就是这个）。
        if max_age_min and max_age_min > 0:
            age = self._msgs_age_min(msgs)
            if age is not None and age > max_age_min:
                self.stat_skipped += 1
                self.last_cycle_info = (
                    '%s：最后一条约 %.0f 分钟前，超过点名上限 %.0f 分钟，不补回'
                    % (contact, age, max_age_min))
                self.log('跳过 %s：最后一条约 %.0f 分钟前（点名上限 %.0f 分钟），'
                         '不翻旧账' % (contact, age, max_age_min))
                return False
            if age is None:
                self.log('%s：点名时读不到时间戳，按"未过期"处理（'
                         '宁可补一句，也别漏掉你在等的那条）' % contact)
            else:
                self.log('%s：点名时最后一条约 %.0f 分钟前，在 %.0f 分钟窗口内'
                         % (contact, age, max_age_min))

        # 建立基线：启动后第一次看到某会话，只记不答
        if contact not in self._baseline_done:
            self._baseline_done.add(contact)
            if not self.ecfg.get('reply_to_pending_on_start'):
                self.store.add_message(contact, 'in', text, kind=kind,
                                       engine='baseline')
                self.log('%s：已建立基线（这条不回复，避免开机就翻旧账）: %r'
                         % (contact, text[:30]))
                return False

        # ---- 各道闸门 ----
        # ★ 每道闸门都要写 last_cycle_info。
        #   它是面板上"本轮结论"那一行。如果闸门只 log 不写它，
        #   面板就会停留在上一句"最后一条来自对方（…）"——
        #   用户看到的是"它明明看到了却不回"，分不清是坏了还是被规则拦了。
        #   （去重分支原本就写了，其余几道漏了，行为不一致。）
        if not self.whitelisted(contact):
            self.stat_skipped += 1
            self.last_cycle_info = '%s：不在白名单里，跳过' % contact
            self.log('跳过 %s：不在白名单里' % contact)
            return False
        if self.in_quiet_hours():
            self.stat_skipped += 1
            self.last_cycle_info = '%s：处于免打扰时段，跳过' % contact
            self.log('跳过 %s：处于免打扰时段' % contact)
            return False
        ok, why = self.gap_ok(contact)
        if not ok:
            self.stat_skipped += 1
            self.last_cycle_info = '%s：%s' % (contact, why)
            self.log('跳过 %s：%s' % (contact, why))
            return False
        ok, why = self.rate_ok()
        if not ok:
            self.stat_skipped += 1
            self.last_cycle_info = '%s：%s' % (contact, why)
            self.log('跳过 %s：%s' % (contact, why))
            return False
        if not self.dedup_ok(contact, text):
            self.last_cycle_info = '%s：重复消息，已去重' % contact
            return False

        # ★ 连续失败退避（放在去重之后，去重已经"认领"过这条消息）
        ok, why = self._fail_backoff_ok(contact)
        if not ok:
            # 退避中：把去重记录撤掉，让这条消息在退避结束后还能重试
            self._seen.pop((contact, (text or '').strip()), None)
            self.last_cycle_info = '%s：%s' % (contact, why)
            self.log('跳过 %s：%s' % (contact, why))
            return False

        # ---- 生成回复 ----
        # kind 一路带下去：replier 会按类型策略决定走 AI / 本地通用回应 / 不回。
        # 图片、表情、文件这类 OCR 读不到内容的消息，默认**不喂给大模型** ——
        # 否则它为了显得有用会编出"这图拍得真好"这种没发生过的评论。
        hist = self.store.history(contact, limit=int(
            self.rcfg.get('context_rounds') or 12))
        reply, meta = self.replier.generate(contact, text, hist, kind=kind)
        if not reply:
            if meta.get('source') == 'skip':
                # 按类型策略主动不回（红包/转账等）。不是错误。
                self.stat_skipped += 1
                self.store.add_message(contact, 'in', text, kind=kind,
                                       engine='skip')
                self.log('跳过 %s：%s' % (contact, meta.get('err')))
                self.last_cycle_info = '%s：%s 类消息按配置不回复' % (contact, klab)
                return False
            # ★ AI 调用失败（网络抖动、超时、余额不足）要解除去重锁定，
            #   否则这条消息在 dedup_window(90s) 内被判"已处理"，
            #   等网络恢复了也不会重试 —— 偶发失败变成永久漏回。
            #   同时记一次失败，让退避机制接管后续重试节奏。
            self._note_fail(contact)
            self._seen.pop((contact, (text or '').strip()), None)
            self.log('生成回复失败（%s）—— 已解除去重锁定，下轮会重试'
                     % meta.get('err'))
            return False

        # ★ 拆成多条短消息（2026-09-29 新增）。
        #   真人微信很少"一段话讲完"，而是连着发两三条短句；
        #   一次性发一整段，读起来一眼就是机器人。
        #   拆条逻辑见 replier.split_reply（换行 / ||| 都能识别）。
        parts = split_reply(reply, max_parts=self._max_parts())
        if not parts:
            parts = [reply.strip()] if (reply or '').strip() else []
        if not parts:
            # ★ AI 返回了空串（2026-09-29 新增）。
            #   以前这里会一路走到发送段，一条都没发出去，最后只记一句
            #   `send_failed | 未知原因` —— 面板上完全看不出发生了什么。
            #   现在按"生成失败"处理：解除去重、记一次失败让退避接管，
            #   并且把原因写进 last_cycle_info（面板"本轮结论"那一行）。
            self._note_fail(contact)
            self._seen.pop((contact, (text or '').strip()), None)
            self.last_cycle_info = '%s：AI 返回了空内容，本轮不发（下轮重试）' % contact
            self.log('生成回复为空串（AI 这次什么都没吐出来）—— 已解除去重锁定，下轮会重试')
            return False

        # 逐条过内容检查。
        #
        # ★ 被拦下时**不能整批不发**（2026-09-29 修）——
        #   实测踩过：AI 回了一句「你搁这发密码呢」（在调侃对方发来的推广链接），
        #   命中内容检查里的"密码" → 整批不发 → 用户看到的就是"它不回我"，
        #   而且完全查不出原因（日志里只有一行 reply_blocked）。
        #   现在的做法：先让 AI 换个说法重来一次（temperature 0.85，
        #   结果本来就不一样），还不行就用本地通用回应兜底 ——
        #   宁可回得平淡，也不要让对方觉得"已读不回"。
        bad = []
        for i, seg in enumerate(parts):
            ok, why = check_safe_reply(seg)
            if not ok:
                bad.append((i, seg, why))
        if bad:
            i0, seg0, why0 = bad[0]
            # ★ 隐私命中和普通风险分开记（2026-10-26）：
            #   隐私问题严重得多 —— 普通风险是"别乱承诺"，
            #   隐私是"别把真名漏出去"，必须让用户一眼能在日志里看到。
            is_priv = ('隐私' in (why0 or ''))
            self.log('%s回复有 %d/%d 条被内容检查拦下（%s）：%r —— %s'
                     % ('★ 隐私泄露！' if is_priv else '',
                        len(bad), len(parts), why0, seg0,
                        '让 AI 换个说法重来' if not is_priv
                        else '让 AI 重写（这条绝不能发出去）'))
            self.store.add_event('privacy_blocked' if is_priv
                                 else 'reply_blocked',
                                 '%s | %s | %s' % (contact, why0, seg0))
            retry_parts = []
            try:
                # ★ 隐私命中时给一条明确的改写指令（2026-10-26）。
                #   空手重写大概率还是漏 —— prompt 里"别说"是软约束，
                #   而"你上一版漏了真名"是具体反馈，模型更容易改对。
                hint = ''
                if is_priv:
                    hint = ('上一版里出现了你自己的真实姓名、住址、单位或家人信息。'
                            '这一类内容一个字都不能提。\n'
                            '这一次：不报名字、不说住哪、不说在哪上班、不提家里人；'
                            '对方问起来就岔开，或者反问回去。')
                reply2, meta2 = self.replier.generate(contact, text, hist,
                                                      kind=kind,
                                                      extra_hint=hint)
                retry_parts = split_reply(reply2, max_parts=self._max_parts())
            except Exception as e:
                self.log('  重来一次失败：%r' % (e,))
            if retry_parts and all(check_safe_reply(s)[0] for s in retry_parts):
                parts = retry_parts
                meta = meta2
                self.log('  ↑ 重来一次成功：%r' % (parts,))
            else:
                parts = [random.choice(['收到', '看到了', '我看看', '啥情况'])]
                self.log('  ↑ 重来还是不行，改用本地通用回应：%r' % (parts,))

        # ★ 表情计划（2026-10-26 新增）：本轮只走一条路 ——
        #   要么发一个图片表情包，要么在文字后面加内置表情，不会两样都来。
        #   放在安全检查**之后**：表情码没有语义风险，不该参与
        #   "含链接/含手机号"这类判断，也不该因为加了表情导致长度超限。
        emoji_plan = self._emoji_plan()
        if emoji_plan == 'builtin':
            parts = self._decorate_emoji(parts)

        # 记下对方这条（带上真实类型，面板和上下文都用得到）
        self.store.add_message(contact, 'in', text, kind=kind,
                               engine=self._last_read_src,
                               meta={'side': last_in.side,
                                     'synthetic': bool(last_in.synthetic)})
        self.log('%s 发来（%s）：%r  →  准备回 %d 条：%r（来源 %s）'
                 % (contact, klab, text[:40], len(parts), parts,
                    meta.get('source')))

        # ★ 消息游标（2026-10-29，P0-3）：给这条来消息占坑，记录处理状态。
        #   已回复过（sent）的同一条消息直接跳过 —— 跨重启的持久去重。
        _fp = None
        if self._cursor is not None:
            try:
                _fp, _is_new = self._cursor.claim(
                    contact, 'in', text,
                    source=str(meta.get('source') or self._last_read_src))
                if not _is_new and self._cursor.status_of(_fp) == 'sent':
                    self.log('  游标命中：该消息已回复过（跨重启去重），跳过')
                    return True
                self._cursor.set_status(_fp, 'generated')
            except Exception as _e:
                self.log('游标记录失败（不阻断回复）：%r' % (_e,))
                _fp = None

        # ---- 演练模式 ----
        if self.dry_run:
            for seg in parts:
                self.store.add_message(contact, 'out', seg, kind='text',
                                       engine='dry_run')
            self.store.add_event('dry_run_reply',
                                 '%s | %s' % (contact, ' || '.join(parts)))
            self.log('  ↑ 演练模式，没有真的发出去')
            self._last_reply[contact] = time.time()
            self._note_success(contact)
            return True

        # ---- 真发 ----
        dmin = float(self.rcfg.get('reply_delay_min') or 0)
        dmax = float(self.rcfg.get('reply_delay_max') or 0)
        if dmax > 0:
            d = random.uniform(dmin, max(dmin, dmax))
            end = time.time() + d
            while time.time() < end:
                if EV.stop.is_set():
                    return False
                time.sleep(0.05)

        # 逐条发送。条与条之间留一点随机间隔 ——
        # 连发太快会被微信合并、看起来像刷屏；慢一点才像真人在打字。
        sent = []
        fail_res = None
        last_res = None
        for i, seg in enumerate(parts):
            if i > 0:
                gap = random.uniform(self._part_gap_min(),
                                     self._part_gap_max())
                end = time.time() + gap
                while time.time() < end:
                    if EV.stop.is_set():
                        break
                    time.sleep(0.05)

            res = self.wc.send_text(
                seg,
                allow_focus_steal=self._allow_focus(),
                idle_threshold=self._idle_threshold(),
                restore_focus=True,
                dry_run=False,
                use_mouse_click=bool(
                    self.ecfg.get('use_mouse_click', False)))
            last_res = res
            if res.ok:
                sent.append(seg)
                self.store.add_message(contact, 'out', seg, kind='text',
                                       engine=meta.get('source') or 'ai',
                                       meta={'elapsed': res.elapsed,
                                             'part': i + 1,
                                             'of': len(parts)})
            else:
                fail_res = res
                break

        # ---- 结算 ----
        if sent:
            # ★ 只要**发出去了至少一条**就算这轮成功。
            #   否则 _last_reply 不更新、去重也解除，下一轮会把已经发过的
            #   第一条**再发一遍** —— 对方会看到重复的话。
            self.stat_replies += 1
            self._note_success(contact)
            if _fp is not None:
                try:
                    self._cursor.set_status(_fp, 'sent')
                except Exception:
                    pass
            # ★ _last_reply 只在**成功**后更新（2026-09-29 复查修复）。
            #   写在发送之前的话，失败也会把"上次回复时间"推到当前 ——
            #   配合 min_reply_gap(45s)，等于把小故障放大成"这条彻底不回"。
            self._last_reply[contact] = time.time()
            # ★ 表情包（2026-10-26 新增）：文字发完再补一个表情。
            #   失败只记日志，不影响本轮判定 —— 不能因为表情发不出去
            #   就把整轮当失败，否则会触发重发，对方收到重复文字。
            if emoji_plan == 'sticker':
                self._maybe_send_sticker(contact, force=True)

            # ★ 我们自己刚改了画面（消息区多了气泡），旧指纹基线已失效。
            #   必须清掉重建，否则下一轮会拿"发送前"的基线比"发送后"的画面，
            #   可能漏掉对方紧接着发来的新消息。
            #   （表情也可能改了画面，所以放在表情之后重建。）
            self.wc.refresh_signature()

            if fail_res is None:
                self.store.add_event('replied', '%s | %s'
                                     % (contact, ' || '.join(sent)))
                self.log('  已发送 %d 条（末条 %.2fs，抢前台=%s，前台已还原=%s）'
                         % (len(sent), last_res.elapsed if last_res else 0,
                            last_res.stole_focus if last_res else '-',
                            last_res.restored if last_res else '-'))
            else:
                # 部分成功：前几条发出去了，后面失败。
                # 不能按"整轮失败"处理（那会把发过的重发一遍），
                # 但要记一次失败让退避机制介入，避免连着硬撞。
                self._note_fail(contact)
                self.store.add_event(
                    'replied_partial',
                    '%s | 已发 %d/%d 条，之后失败：%s'
                    % (contact, len(sent), len(parts), fail_res.reason))
                self.log('  部分发送：%d/%d 条成功，第 %d 条失败（%s）'
                         % (len(sent), len(parts), len(sent) + 1,
                            fail_res.reason))
            return True

        # ---- 一条都没发出去 ----
        # ★ 先分辨是"主动让路"还是"真失败"（2026-10-26 新增）。
        #   如果是安全阀挡下的（用户正在用电脑），这**不是失败**：
        #   内容原样进待发队列，等他离开再发。
        #   绝不能走下面的 _note_fail + 解除去重 —— 那会让下一轮重新调 AI
        #   生成一份**不一样**的内容，甚至因去重窗口过期而彻底漏回。
        if fail_res is not None and is_idle_blocked(fail_res.reason):
            self._pending_push(contact, parts, fail_res.reason, idem_key=_fp)
            if _fp is not None:
                try:
                    self._cursor.set_status(_fp, 'queued')
                except Exception:
                    pass
            self.store.add_event('queued_by_idle',
                                 '%s | %s' % (contact, ' || '.join(parts)))
            self.last_cycle_info = ('%s：你正在用电脑，%d 条回复已排队，'
                                    '离开后自动补发' % (contact, len(parts)))
            self.log('  ↑ 安全阀主动让路（%s）—— 已排队，不重试、不重新生成'
                     % fail_res.reason)
            return True

        self.stat_skipped += 1
        self._note_fail(contact)
        # ★ 这里必须给出**能查的原因**。以前 fail_res 为 None 时统一写
        #   '未知原因'，结果 14:45:36 那条 `send_failed | 未知原因` 让人
        #   完全无从下手。现在把 parts/sent 的实际状态带出来。
        if fail_res is not None:
            reason = fail_res.reason
        elif not parts:
            reason = '没有可发送的内容（拆条后为空）'
        else:
            reason = '发送循环未执行（parts=%d）' % len(parts)

        # ★ 硬失败处理（2026-10-29 升级，任务书 P0-4）：
        #   旧行为是"解除去重 + 等下一轮重新调 AI 生成一份**可能不一样**的
        #   内容"，既浪费一次模型调用，又可能让对方收到口径不同的第二条。
        #   新行为：内容已定好 → 直接入队走指数退避重试，内容一次定型；
        #   超过退避上限进死信（面板可见），绝不静默丢。
        #   SQLite 后端不可用时回退旧行为（解除去重，下轮重试）。
        _enq_ok = False
        if self._sq is not None and parts:
            try:
                _enq_ok = self._pending_push(
                    contact, parts, 'send_failed:%s' % reason, idem_key=_fp)
                if _enq_ok and _fp is not None:
                    try:
                        self._cursor.set_status(_fp, 'queued')
                    except Exception:
                        pass
            except Exception as _e:
                self.log('失败入队异常（回退旧行为）：%r' % (_e,))
                _enq_ok = False
        if _enq_ok:
            self.store.add_event(
                'send_failed_queued',
                '%s | %s（已入队，指数退避重试）' % (contact, reason))
            self.log('  发送失败：%s（已入队退避重试，不重新生成）' % reason)
            return True

        # ---- 旧行为回退 ----
        # ★ 发送失败要把去重记录**撤掉**，允许下一轮重试，
        #   并记一次失败让退避机制接管重试节奏。
        #   否则 dedup_window(90s) 内这条消息被判为"已处理过"，
        #   再也不会尝试 —— 一次偶发的前台抢占失败就变成永久漏回。
        self._seen.pop((contact, (text or '').strip()), None)
        if _fp is not None:
            try:
                self._cursor.set_status(_fp, 'failed')
            except Exception:
                pass
        self.store.add_event('send_failed', '%s | %s' % (contact, reason))
        self.log('  发送失败：%s（已解除去重锁定，下轮会重试）' % reason)
        return False

    # ------------------------------------------------------------ 状态

    def stats(self):
        # ★ 失败退避状态（2026-09-29 新增）：面板上要能看出
        #   "某个人连续失败、正在等待重试"，否则用户只会看到"没回"
        #   却不知道为什么。
        now = time.time()
        backoff = []
        for c, n in sorted(self._fail_streak.items()):
            if n <= 0:
                continue
            ts = self._fail_ts.get(c, 0.0)
            # 阶梯：1 次 5s、2 次 15s、>=3 次 60s
            wait = 5.0 if n <= 1 else (15.0 if n == 2 else 60.0)
            left = max(0.0, ts + wait - now)
            backoff.append({'contact': c, 'fails': int(n),
                            'wait_s': round(wait, 1),
                            'left_s': round(left, 1)})
        return {
            'running': self.is_alive(),
            'mode': self.mode,
            'dry_run': self.dry_run,
            'cycles': self.stat_cycles,
            'ocr_runs': self.stat_ocr_runs,
            'replies': self.stat_replies,
            'skipped': self.stat_skipped,
            'whitelist': sorted(self.whitelist),
            'last_cycle': self.last_cycle_info,
            'last_error': self.last_error,
            'window_hidden': self.window_hidden,
            'desktop_locked': self.desktop_locked,
            'baselined': sorted(self._baseline_done),
            'backoff': backoff,
            'api_ready': bool(
                secret_mod.resolve(self.cfg.get('api') or {})[0]),
            # ★ 主动聊天状态（2026-09-29 新增）。用户明确要求"没人说话也
            #   要主动找他俩聊"，那就必须让他在面板上**看得见**这件事的
            #   开关、上次什么时候开口、下次还差多久 —— 否则这个功能
            #   在后台悄悄跑，用户只会以为它没实现。
            'proactive': {
                'reply_on': self._proactive_enabled(),
                'reply_interval_s': self._proactive_interval(),
                'chat_on': self._proactive_chat_enabled(),
                'chat_interval_s': self._proactive_chat_interval(),
                'chat_hours': sorted(self._proactive_chat_hours()),
                'last_chat_ago_s': (round(now - self._last_proactive_chat, 1)
                                    if self._last_proactive_chat else None),
                'chat_due_in_s': (round(max(
                    0.0,
                    self._proactive_chat_interval()
                    - (now - self._last_proactive_chat)), 1)
                    if self._last_proactive_chat else 0.0),
                'in_window': time.localtime(now).tm_hour
                in self._proactive_chat_hours(),
                # ★ 白名单点名状态（2026-09-29 新增，第五路信号）。
                #   它是"置顶会话滚出可视区"那个故障的唯一解药，
                #   必须在面板上看得见开关 / 间隔 / 上次点了谁。
                'rollcall_on': self._rollcall_enabled(),
                'rollcall_interval_s': self._rollcall_interval(),
                'rollcall_max_age_s': self._rollcall_max_age(),
                'rollcall_seen': {
                    k: round(now - v, 1)
                    for k, v in sorted(self._rollcall_seen.items())},
            },
        }
