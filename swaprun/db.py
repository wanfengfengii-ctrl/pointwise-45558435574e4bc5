"""SQLite 持久化基础。

每个节点一个 DB 对象，写事务由节点级锁串行化，WAL + synchronous=FULL
保证柜台本地落账与重开演示的持久性。
"""
import os
import sqlite3
import threading
import time


def utcnow():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def open_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class DB:
    def __init__(self, path, schema):
        self.path = path
        self.conn = open_db(path)
        self.lock = threading.RLock()
        self.conn.executescript(schema)

    def query(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        with self.lock:
            row = self.conn.execute(sql, args).fetchone()
            return dict(row) if row else None

    def write(self, fn):
        with self.lock:
            return fn(self.conn)
