# -*- coding: utf-8 -*-
"""msg_cursor.py —— 消息游标与幂等去重（升级任务书 P0-3）

升级前的问题
------------
去重靠内存 dict `(contact, text) -> ts` + `dedup_window` 秒：
  * 重启就忘 —— 重启后 dedup 窗口内的消息会被**再回一遍**；
  * 只看文本 —— 同一人 90 秒内发的两条相同"哈哈"会被误判为同一条；
  * 没有状态 —— 不知道一条消息是"发现了"还是"已回复"。

现在（任务书 P0-3 逐条落实）
----------------------------
持久化 `msg_cursor` 表：
  * 唯一键 fingerprint = sha256(contact | direction | 时间窗(分钟) | 内容)，
    —— 至少包含联系人、方向、时间窗口和消息指纹（任务书原文）；
  * 状态机：discovered → generated → queued → sending → sent / failed / dead_letter；
  * `claim()`：发现时原子占坑，同指纹只能被处理一次 ——
    数据库读取、OCR、主动巡检三路发现都先过这里，由 engine 决定是否处理。
"""

import os
import json
import time
import hashlib
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS msg_cursor (
    fingerprint TEXT    PRIMARY KEY,   -- sha256(contact|dir|timebucket|content)
    contact     TEXT    NOT NULL,
    direction   TEXT    NOT NULL,
    msg_time    REAL,
    content_ref TEXT,                  -- 前 80 字（排障用，明文可见性低）
    status      TEXT    NOT NULL DEFAULT 'discovered',
                -- discovered / generated / queued / sending /
                -- sent / failed / dead_letter
    source      TEXT,                  -- db / ocr / proactive
    ts          REAL    NOT NULL,
    updated_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_mc_contact_ts ON msg_cursor(contact, ts);
CREATE INDEX IF NOT EXISTS idx_mc_status     ON msg_cursor(status);
"""


def fingerprint(contact, direction, content, msg_time=None, bucket=60):
    """幂等指纹：联系人 + 方向 + 时间窗 + 内容。

    时间窗默认 60 秒：同一人一分钟内发的相同文本视为同一条
    （微信端"引用+同文"的极端情况仍可区分 direction/msg_time）。
    """
    mt = float(msg_time or time.time())
    tb = int(mt // bucket)
    raw = '%s|%s|%d|%s' % (contact, direction, tb, (content or '').strip())
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


class MsgCursor:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ------------------------------------------------------------ 占坑

    def claim(self, contact, direction, content, msg_time=None, source=''):
        """发现消息时占坑。返回 (fingerprint, is_new)。

        is_new=False → 这个指纹已被处理过（任何状态），调用方必须跳过。
        原子性靠 PRIMARY KEY + INSERT OR IGNORE。
        """
        fp = fingerprint(contact, direction, content, msg_time)
        now = time.time()
        with self._lock:
            cur = self.conn.execute(
                'INSERT OR IGNORE INTO msg_cursor'
                ' (fingerprint, contact, direction, msg_time, content_ref,'
                '  status, source, ts)'
                ' VALUES (?,?,?,?,?, "discovered", ?, ?)',
                (fp, contact, direction, float(msg_time or now),
                 (content or '')[:80], source or '', now))
            self.conn.commit()
            return fp, cur.rowcount == 1

    def known(self, fp):
        with self._lock:
            r = self.conn.execute(
                'SELECT 1 FROM msg_cursor WHERE fingerprint=?', (fp,)).fetchone()
        return r is not None

    def status_of(self, fp):
        with self._lock:
            r = self.conn.execute(
                'SELECT status FROM msg_cursor WHERE fingerprint=?',
                (fp,)).fetchone()
        return r['status'] if r else None

    # ------------------------------------------------------------ 状态推进

    def set_status(self, fp, status):
        if status not in ('discovered', 'generated', 'queued', 'sending',
                          'sent', 'failed', 'dead_letter'):
            raise ValueError('bad cursor status: %r' % (status,))
        with self._lock:
            self.conn.execute(
                'UPDATE msg_cursor SET status=?, updated_at=? WHERE fingerprint=?',
                (status, time.time(), fp))
            self.conn.commit()

    # ------------------------------------------------------------ 查询/维护

    def stats(self):
        with self._lock:
            rows = self.conn.execute(
                'SELECT status, COUNT(*) n FROM msg_cursor GROUP BY status'
            ).fetchall()
        return {r['status']: r['n'] for r in rows}

    def recent(self, limit=30):
        with self._lock:
            rows = self.conn.execute(
                'SELECT fingerprint, contact, direction, status, source, ts'
                ' FROM msg_cursor ORDER BY ts DESC LIMIT ?', (limit,)).fetchall()
        return [dict(r) for r in rows]

    def cleanup(self, keep_days=7):
        """游标只服务幂等，留一周足够覆盖 dedup/重启场景。"""
        cutoff = time.time() - keep_days * 86400
        with self._lock:
            cur = self.conn.execute('DELETE FROM msg_cursor WHERE ts < ?',
                                    (cutoff,))
            self.conn.commit()
            return cur.rowcount

    def close(self):
        try:
            with self._lock:
                self.conn.close()
        except Exception:
            pass
