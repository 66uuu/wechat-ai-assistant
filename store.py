# -*- coding: utf-8 -*-
"""
store.py —— 上下文持久化（SQLite）

解决老脚本的另一个问题：对话历史只存在内存里，程序一重启就忘光了。
现在存进 SQLite，重启后 AI 仍能接住之前聊过什么。

同时记录所有进出的消息，供 Web 面板展示和统计。

表结构
------
messages  消息流水（收/发、类型、内容、用了哪个引擎）
events    运行事件（启动/停止/错误等）
counters  计数器（今日回复数等，用于限流）
"""

import os
import json
import time
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL    NOT NULL,
    ts_str    TEXT,
    contact   TEXT    NOT NULL,
    direction TEXT    NOT NULL,      -- in / out
    kind      TEXT,                  -- text / image / file / voice / system
    content   TEXT,
    engine    TEXT,                  -- ai / rule / manual / dry
    meta      TEXT
);
CREATE INDEX IF NOT EXISTS idx_msg_contact_ts ON messages(contact, ts);
CREATE INDEX IF NOT EXISTS idx_msg_ts         ON messages(ts);

CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL,
    ts_str TEXT,
    event  TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS counters (
    key   TEXT PRIMARY KEY,
    value INTEGER
);
"""


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ------------------------------------------------------------ 写入

    def add_message(self, contact, direction, content,
                    kind='text', engine='', meta=None):
        now = time.time()
        with self._lock:
            cur = self.conn.execute(
                'INSERT INTO messages (ts, ts_str, contact, direction, kind, content, engine, meta)'
                ' VALUES (?,?,?,?,?,?,?,?)',
                (now, time.strftime('%Y-%m-%d %H:%M:%S'), contact, direction,
                 kind, content, engine, json.dumps(meta or {}, ensure_ascii=False))
            )
            self.conn.commit()
            return cur.lastrowid

    def add_event(self, event, detail=''):
        now = time.time()
        with self._lock:
            self.conn.execute(
                'INSERT INTO events (ts, ts_str, event, detail) VALUES (?,?,?,?)',
                (now, time.strftime('%Y-%m-%d %H:%M:%S'), event, str(detail))
            )
            self.conn.commit()

    # ------------------------------------------------------------ 读取

    def history(self, contact, limit=12):
        """取某联系人的最近 N 条，返回 [{'direction','content','kind','ts_str'}]（时间正序）"""
        with self._lock:
            rows = self.conn.execute(
                'SELECT direction, content, kind, ts_str FROM messages'
                ' WHERE contact = ? ORDER BY id DESC LIMIT ?',
                (contact, limit)
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def recent_messages(self, limit=60):
        with self._lock:
            rows = self.conn.execute(
                'SELECT id, ts_str, contact, direction, kind, content, engine'
                ' FROM messages ORDER BY id DESC LIMIT ?',
                (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_events(self, limit=60):
        with self._lock:
            rows = self.conn.execute(
                'SELECT ts_str, event, detail FROM events ORDER BY id DESC LIMIT ?',
                (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def contacts(self):
        """所有聊过的联系人及最后一条时间"""
        with self._lock:
            rows = self.conn.execute(
                'SELECT contact, MAX(ts) AS last_ts, COUNT(*) AS n'
                ' FROM messages GROUP BY contact ORDER BY last_ts DESC'
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['last_str'] = time.strftime('%m-%d %H:%M', time.localtime(d['last_ts'] or 0))
            out.append(d)
        return out

    # ------------------------------------------------------------ 统计

    def count_out_since(self, seconds):
        since = time.time() - seconds
        with self._lock:
            r = self.conn.execute(
                'SELECT COUNT(*) AS n FROM messages'
                ' WHERE direction = ? AND ts >= ?', ('out', since)
            ).fetchone()
        return r['n'] if r else 0

    #: 算作"一次回复"的事件名。
    #: ★ 为什么要按事件数、而不是按消息条数来限流（2026-09-29 修）：
    #   开了多消息模式后，**一次回复要发 2~3 条消息**。原来的
    #   max_replies_per_hour=20 数的是消息条数，等于每小时只允许回
    #   6~7 次 —— 一次活跃聊天十几分钟就打满，之后 AI 整点前一句话都
    #   不说。用户看到的现象就是"它又不回我了"，而且面板上只会显示
    #   "已达每小时上限"，非常像程序坏了。
    #   现在按"回复次数"计数，20 次/小时 ≈ 50 条消息/小时，既保住了
    #   防失控的初衷，又不会把正常聊天掐断。
    REPLY_EVENTS = ('replied', 'replied_partial', 'proactive_chat')

    def count_replies_since(self, seconds):
        """最近 seconds 秒内**回复了多少次**（不是发了多少条消息）。"""
        since = time.time() - seconds
        q = ('SELECT COUNT(*) AS n FROM events'
             ' WHERE ts >= ? AND event IN (%s)'
             % ','.join('?' * len(self.REPLY_EVENTS)))
        with self._lock:
            r = self.conn.execute(q, (since,) + self.REPLY_EVENTS).fetchone()
        return r['n'] if r else 0

    def count_out_for(self, contact, seconds):
        since = time.time() - seconds
        with self._lock:
            r = self.conn.execute(
                'SELECT COUNT(*) AS n FROM messages'
                ' WHERE direction = ? AND contact = ? AND ts >= ?',
                ('out', contact, since)
            ).fetchone()
        return r['n'] if r else 0

    def stats(self):
        day_ago = time.time() - 86400
        hour_ago = time.time() - 3600
        with self._lock:
            total = self.conn.execute('SELECT COUNT(*) n FROM messages').fetchone()['n']
            in_day = self.conn.execute(
                'SELECT COUNT(*) n FROM messages WHERE direction=? AND ts>=?',
                ('in', day_ago)).fetchone()['n']
            out_day = self.conn.execute(
                'SELECT COUNT(*) n FROM messages WHERE direction=? AND ts>=?',
                ('out', day_ago)).fetchone()['n']
            out_hour = self.conn.execute(
                'SELECT COUNT(*) n FROM messages WHERE direction=? AND ts>=?',
                ('out', hour_ago)).fetchone()['n']
            people = self.conn.execute(
                'SELECT COUNT(DISTINCT contact) n FROM messages').fetchone()['n']
        return {
            'total_messages': total,
            'contacts': people,
            'in_24h': in_day,
            'out_24h': out_day,
            'out_1h': out_hour,
        }

    # ------------------------------------------------------------ 维护

    def cleanup(self, keep_days=90):
        if not keep_days or keep_days <= 0:
            return 0
        cutoff = time.time() - keep_days * 86400
        with self._lock:
            cur = self.conn.execute('DELETE FROM messages WHERE ts < ?', (cutoff,))
            self.conn.execute('DELETE FROM events WHERE ts < ?', (cutoff,))
            self.conn.commit()
            return cur.rowcount

    def close(self):
        try:
            with self._lock:
                self.conn.close()
        except Exception:
            pass
