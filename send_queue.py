# -*- coding: utf-8 -*-
"""send_queue.py —— SQLite 持久化待发队列（升级任务书 P0-4）

升级前的问题
------------
老实现是 `data/pending_out.json`：一读一写整个 JSON 文件，
崩溃时可能截断丢队列；没有重试计数、没有退避、没有死信，
"电脑忙只入队"做到了，但"发送失败保留重试次数"没做到。

现在（任务书 P0-4 要求逐条落实）
--------------------------------
  * SQLite 持久化：每任务含联系人、分片列表、创建/计划时间、
    重试次数、最后错误、策略快照、**幂等键**。
  * 幂等键唯一：同一键永远只入队一次（INSERT OR IGNORE）。
  * 指数退避：默认 5s / 30s / 2min / 10min / 30min（config.queue 可调）。
  * 超过上限进**死信队列**，不静默丢弃、更不伪造成功。
  * 面板可查看/暂停/重试/取消单条（webui 走本模块 API）。

线程模型
--------
与 store.py 相同：单连接 + threading.Lock，check_same_thread=False。
engine 主线程与 webui 线程并发访问安全。
"""

import os
import json
import time
import sqlite3
import threading

DEFAULT_BACKOFF = [5, 30, 120, 600, 1800]   # 任务书：5s,30s,2min,10min,30min

SCHEMA = """
CREATE TABLE IF NOT EXISTS send_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    idem_key      TEXT    NOT NULL UNIQUE,   -- 幂等键：同一消息只入队一次
    contact       TEXT    NOT NULL,
    parts         TEXT    NOT NULL,          -- JSON list[分片文本]
    created_at    REAL    NOT NULL,
    scheduled_at  REAL    NOT NULL,          -- 计划发送时间（退避推进）
    retries       INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    policy        TEXT,                      -- 策略快照 JSON（入队时的引擎状态）
    status        TEXT    NOT NULL DEFAULT 'queued',
                  -- queued / sending / sent / dead_letter / canceled / paused
    finished_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_sq_status_sched ON send_queue(status, scheduled_at);
"""


class SendQueue:
    def __init__(self, path, backoff=None, dead_letter_after=None,
                 max_queue_size=2000):
        self.path = path
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()
        self.backoff = list(backoff or DEFAULT_BACKOFF)
        self.dead_after = dead_letter_after if dead_letter_after is not None \
            else len(self.backoff)
        self.max_size = int(max_queue_size or 2000)

    # ------------------------------------------------------------ 入队

    def enqueue(self, idem_key, contact, parts, policy=None, delay=0.0):
        """幂等入队。返回 (row_id, is_new)。

        is_new=False 表示这个幂等键已经在队列里（无论什么状态），
        调用方必须把这次当"没入队"处理 —— 这就是"同一消息只生成
        一次、只发送一次"的落点。
        """
        parts = [str(p) for p in (parts or []) if str(p or '').strip()]
        if not contact or not parts:
            return None, False
        now = time.time()
        with self._lock:
            n = self.conn.execute(
                'SELECT COUNT(*) n FROM send_queue'
                ' WHERE status IN ("queued","sending","paused")').fetchone()['n']
            if n >= self.max_size:
                return None, False            # 队列满：拒绝并让调用方感知
            cur = self.conn.execute(
                'INSERT OR IGNORE INTO send_queue'
                ' (idem_key, contact, parts, created_at, scheduled_at, policy, status)'
                ' VALUES (?,?,?,?,?,?, "queued")',
                (idem_key, contact, json.dumps(parts, ensure_ascii=False),
                 now, now + max(0.0, float(delay)),
                 json.dumps(policy or {}, ensure_ascii=False)))
            self.conn.commit()
            if cur.rowcount == 0:
                row = self.conn.execute(
                    'SELECT id FROM send_queue WHERE idem_key=?',
                    (idem_key,)).fetchone()
                return (row['id'] if row else None), False
            return cur.lastrowid, True

    # ------------------------------------------------------------ 取用

    def due(self, limit=10):
        """到期可发任务（status=queued 且到计划时间）。"""
        now = time.time()
        with self._lock:
            rows = self.conn.execute(
                'SELECT * FROM send_queue WHERE status="queued" AND scheduled_at<=?'
                ' ORDER BY scheduled_at LIMIT ?', (now, limit)).fetchall()
        return [dict(r) for r in rows]

    def get(self, task_id):
        with self._lock:
            r = self.conn.execute('SELECT * FROM send_queue WHERE id=?',
                                  (task_id,)).fetchone()
        return dict(r) if r else None

    def parts_of(self, task):
        try:
            return json.loads(task.get('parts') or '[]')
        except Exception:
            return []

    # ------------------------------------------------------------ 状态推进

    def mark_sending(self, task_id):
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="sending" WHERE id=?'
                ' AND status="queued"', (task_id,))
            self.conn.commit()

    def mark_sent(self, task_id):
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="sent", finished_at=?, last_error=NULL'
                ' WHERE id=?', (time.time(), task_id))
            self.conn.commit()

    def mark_failed(self, task_id, error, dead_after=None):
        """失败：按退避推进 scheduled_at；超过上限进死信。返回新状态。"""
        da = dead_after if dead_after is not None else self.dead_after
        now = time.time()
        with self._lock:
            row = self.conn.execute(
                'SELECT retries FROM send_queue WHERE id=?', (task_id,)).fetchone()
            if not row:
                return 'missing'
            retries = int(row['retries']) + 1
            if retries >= da:
                self.conn.execute(
                    'UPDATE send_queue SET status="dead_letter", retries=?,'
                    ' last_error=?, finished_at=? WHERE id=?',
                    (retries, str(error)[:300], now, task_id))
                new = 'dead_letter'
            else:
                step = self.backoff[min(retries - 1, len(self.backoff) - 1)]
                self.conn.execute(
                    'UPDATE send_queue SET status="queued", retries=?,'
                    ' last_error=?, scheduled_at=? WHERE id=?',
                    (retries, str(error)[:300], now + float(step), task_id))
                new = 'queued@+%ss' % step
            self.conn.commit()
        return new

    # ------------------------------------------------------------ 面板操作

    def requeue_remainder(self, task_id, parts, delay=60.0):
        """补发中断（用户回来了）→ 把剩余分片写回任务，等下一个空闲窗。

        不计失败次数（这不是发送故障，是主动让路），只推迟到期时间。
        """
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET parts=?, status="queued",'
                ' scheduled_at=? WHERE id=?'
                ' AND status IN ("sending","queued","paused")',
                (json.dumps([str(p) for p in parts if str(p or '').strip()],
                            ensure_ascii=False),
                 time.time() + max(0.0, float(delay)), task_id))
            self.conn.commit()

    def expire(self, task_id, reason='expired'):
        """超过 max_age 的回复发出去反而莫名其妙 → 转死信（可观察，不静默丢）。"""
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="dead_letter", last_error=?,'
                ' finished_at=? WHERE id=? AND status="queued"',
                (str(reason)[:300], time.time(), task_id))
            self.conn.commit()

    def pause(self, task_id):
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="paused" WHERE id=?'
                ' AND status="queued"', (task_id,))
            self.conn.commit()

    def resume(self, task_id):
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="queued" WHERE id=?'
                ' AND status="paused"', (task_id,))
            self.conn.commit()

    def cancel(self, task_id):
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="canceled", finished_at=? WHERE id=?'
                ' AND status IN ("queued","paused","sending")',
                (time.time(), task_id))
            self.conn.commit()

    def retry_now(self, task_id):
        """死信/失败任务手动重试：清零计数、立即到期。"""
        with self._lock:
            self.conn.execute(
                'UPDATE send_queue SET status="queued", retries=0, last_error=NULL,'
                ' scheduled_at=? WHERE id=? AND status IN ("dead_letter","queued")',
                (time.time(), task_id))
            self.conn.commit()

    def clear_dead(self):
        """清空死信（面板二次确认后调用）。返回删除条数。"""
        with self._lock:
            cur = self.conn.execute(
                'DELETE FROM send_queue WHERE status="dead_letter"')
            self.conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------ 查询

    def list_tasks(self, limit=50, status=None):
        q = ('SELECT id, idem_key, contact, parts, created_at, scheduled_at,'
             ' retries, last_error, status FROM send_queue')
        args = []
        if status:
            q += ' WHERE status=?'
            args.append(status)
        q += ' ORDER BY id DESC LIMIT ?'
        args.append(limit)
        with self._lock:
            rows = self.conn.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d['n_parts'] = len(json.loads(d.pop('parts') or '[]'))
            except Exception:
                d['n_parts'] = 0
            out.append(d)
        return out

    def stats(self):
        with self._lock:
            rows = self.conn.execute(
                'SELECT status, COUNT(*) n FROM send_queue GROUP BY status'
            ).fetchall()
        st = {r['status']: r['n'] for r in rows}
        st['queued_wait'] = st.get('queued', 0)
        return st

    def count_active(self):
        with self._lock:
            r = self.conn.execute(
                'SELECT COUNT(*) n FROM send_queue'
                ' WHERE status IN ("queued","sending","paused")').fetchone()
        return r['n']

    def close(self):
        try:
            with self._lock:
                self.conn.close()
        except Exception:
            pass
