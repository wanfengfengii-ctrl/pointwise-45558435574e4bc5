"""柜台节点：独立记录实物封存、退还原主、交给新领人。

实物状态机：
  SEALED   已封存，原据有效；可退还、可被中心批准过户
  RETURNED 已按有效原据退还原主，终态；旧据标记 consumed
  HANDED_OVER 已按有效过户批准交给新领人，终态；旧据标记 consumed
柜台在断联期间仍可凭手中有效凭据办理退还（本地落账），恢复后向中心补送事件。
"""
import json

from .db import DB, utcnow
from .transport import ApiError, call, LinkDown


SCHEMA = """
CREATE TABLE IF NOT EXISTS custody (
  item_id      TEXT PRIMARY KEY,
  group_id     TEXT NOT NULL,
  owner        TEXT NOT NULL,
  state        TEXT NOT NULL CHECK (state IN ('SEALED','RETURNED','HANDED_OVER')),
  receipt_no   TEXT,
  sealed_at    TEXT,
  returned_at  TEXT,
  handed_at    TEXT,
  new_owner    TEXT
);
CREATE TABLE IF NOT EXISTS receipts (
  receipt_no   TEXT PRIMARY KEY,
  item_id      TEXT NOT NULL,
  owner        TEXT NOT NULL,
  group_id     TEXT NOT NULL,
  state        TEXT NOT NULL CHECK (state IN ('VALID','CONSUMED')),
  created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
  approval_id  TEXT PRIMARY KEY,
  group_id     TEXT NOT NULL,
  ring_id      TEXT NOT NULL,
  item_id      TEXT NOT NULL,
  giver        TEXT NOT NULL,
  new_owner    TEXT NOT NULL,
  state        TEXT NOT NULL CHECK (state IN ('ACTIVE','VOID')),
  created_at   TEXT NOT NULL,
  voided_at    TEXT
);
CREATE TABLE IF NOT EXISTS events (
  seq          INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id     TEXT UNIQUE NOT NULL,
  event_type   TEXT NOT NULL,
  payload      TEXT NOT NULL,
  synced       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS idempotency (
  request_id   TEXT PRIMARY KEY,
  method       TEXT NOT NULL,
  path         TEXT NOT NULL,
  status       INTEGER NOT NULL,
  response     TEXT NOT NULL,
  created_at   TEXT NOT NULL
);
"""


class CounterNode:
    def __init__(self, node_id, db_path, links):
        self.node_id = node_id
        self.links = links
        self.db = DB(db_path, SCHEMA)
        self.port = None
        self.center_port = None
        self._seq = 0

    # ---------- 工具 ----------
    def _next_event_id(self):
        import time
        self._seq += 1
        return f"ev-{self.node_id}-{int(time.time()*1000)}-{self._seq}"

    def _record_event(self, conn, event_type, payload):
        cur = conn.execute(
            "INSERT INTO events(event_id,event_type,payload,synced) VALUES(?,?,?,0)",
            (self._next_event_id(), event_type,
             json.dumps(payload, ensure_ascii=False)))
        return cur.lastrowid

    def _idem_get(self, request_id):
        if not request_id:
            return None
        row = self.db.one("SELECT * FROM idempotency WHERE request_id=?",
                          (request_id,))
        if row:
            return row["status"], json.loads(row["response"])
        return None

    def _idem_put(self, conn, request_id, method, path, status, response):
        if request_id:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency"
                "(request_id,method,path,status,response,created_at) VALUES(?,?,?,?,?,?)",
                (request_id, method, path, status,
                 json.dumps(response, ensure_ascii=False), utcnow()))

    def _flush(self):
        """尽力把未同步事件补送给中心；断联则留在本地等下次。"""
        rows = self.db.query(
            "SELECT * FROM events WHERE synced=0 ORDER BY seq")
        if not rows:
            return 0
        sent = 0
        for row in rows:
            try:
                call(self.links, self.node_id, _CenterRef(), self.center_port,
                     "/internal/counter-events", "POST",
                     {"counter_id": self.node_id, "event_id": row["event_id"],
                      "event_type": row["event_type"],
                      "payload": json.loads(row["payload"])})
                self.db.write(lambda c: c.execute(
                    "UPDATE events SET synced=1 WHERE seq=?", (row["seq"],)))
                sent += 1
            except LinkDown:
                break
        return sent

    # ---------- 业务 ----------
    def seal(self, body):
        rid = body.get("request_id")
        hit = self._idem_get(rid)
        if hit:
            return hit

        def tx(conn):
            item = body.get("item_id")
            group_id = body.get("group_id")
            owner = body.get("owner")
            for name in ("item_id", "group_id", "owner"):
                if not body.get(name):
                    raise ApiError(400, "BAD_REQUEST", f"缺少 {name}")
            existing = conn.execute(
                "SELECT * FROM custody WHERE item_id=?", (item,)).fetchone()
            if existing:
                raise ApiError(409, "ITEM_ALREADY_SEALED",
                               f"物品 {item} 已在 {self.node_id} 封存",
                               {"state": existing["state"]})
            receipt_no = f"RC-{self.node_id}-{item}"
            now = utcnow()
            conn.execute(
                "INSERT INTO custody(item_id,group_id,owner,state,receipt_no,sealed_at)"
                " VALUES(?,?,?,?,?,?)",
                (item, group_id, owner, "SEALED", receipt_no, now))
            conn.execute(
                "INSERT INTO receipts(receipt_no,item_id,owner,group_id,state,created_at)"
                " VALUES(?,?,?,?, 'VALID',?)",
                (receipt_no, item, owner, group_id, now))
            resp = {"item_id": item, "state": "SEALED",
                    "counter_id": self.node_id, "receipt_no": receipt_no,
                    "sealed_at": now}
            self._record_event(conn, "SEALED",
                               {"item_id": item, "group_id": group_id,
                                "owner": owner, "receipt_no": receipt_no})
            self._idem_put(conn, rid, "POST", "/custody/seal", 200, resp)
            return resp

        return 200, self.db.write(tx)

    def return_item(self, body):
        rid = body.get("request_id")
        hit = self._idem_get(rid)
        if hit:
            return hit

        def tx(conn):
            item = body.get("item_id")
            receipt_no = body.get("receipt_no")
            if not item or not receipt_no:
                raise ApiError(400, "BAD_REQUEST", "需要 item_id 与 receipt_no")
            custody = conn.execute(
                "SELECT * FROM custody WHERE item_id=?", (item,)).fetchone()
            if not custody:
                raise ApiError(404, "ITEM_NOT_FOUND", f"本柜无物品 {item}")
            receipt = conn.execute(
                "SELECT * FROM receipts WHERE receipt_no=?", (receipt_no,)).fetchone()
            if not receipt or receipt["item_id"] != item:
                raise ApiError(403, "RECEIPT_MISMATCH", "凭据与物品不符")
            if receipt["state"] != "VALID":
                raise ApiError(409, "RECEIPT_USED",
                               "原据已因过户成交或退还而失效，原主不能再取")
            if custody["state"] == "HANDED_OVER":
                raise ApiError(409, "ITEM_NOT_RETURNABLE",
                               "物品已交给新领人，正式接管后同件不能再退")
            if custody["state"] == "RETURNED":
                raise ApiError(409, "ALREADY_RETURNED", "物品已退还")
            now = utcnow()
            conn.execute(
                "UPDATE custody SET state='RETURNED', returned_at=? WHERE item_id=?",
                (now, item))
            conn.execute(
                "UPDATE receipts SET state='CONSUMED' WHERE receipt_no=?",
                (receipt_no,))
            # 退件落地使任何既有批准失效：正式接管须排除仍可退的可能
            conn.execute(
                "UPDATE approvals SET state='VOID', voided_at=? "
                "WHERE item_id=? AND state='ACTIVE'", (now, item))
            payload = {"item_id": item, "group_id": custody["group_id"],
                       "owner": custody["owner"], "receipt_no": receipt_no,
                       "counter_id": self.node_id, "returned_at": now}
            self._record_event(conn, "RETURNED", payload)
            resp = dict(payload, state="RETURNED")
            self._idem_put(conn, rid, "POST", "/custody/return", 200, resp)
            return resp

        result = self.db.write(tx)
        # 事件补送失败不影响本地事实（断联照常退）
        self._flush()
        return 200, result

    def push_approval(self, body):
        approval_id = body.get("approval_id")
        item = body.get("item_id")
        if not approval_id or not item:
            raise ApiError(400, "BAD_REQUEST", "需要 approval_id 与 item_id")

        def tx(conn):
            existing = conn.execute(
                "SELECT * FROM approvals WHERE approval_id=?",
                (approval_id,)).fetchone()
            if existing:
                return 200, {"approval_id": approval_id, "item_id": item,
                             "state": existing["state"], "idempotent": True}
            custody = conn.execute(
                "SELECT * FROM custody WHERE item_id=?", (item,)).fetchone()
            if not custody:
                raise ApiError(404, "ITEM_NOT_FOUND", f"本柜无物品 {item}")
            if custody["state"] != "SEALED":
                # 已退/已交：不能再接受批准
                raise ApiError(409, "ITEM_NOT_SEALED",
                               f"物品状态为 {custody['state']}，无法批准过户",
                               {"state": custody["state"]})
            now = utcnow()
            conn.execute(
                "INSERT INTO approvals(approval_id,group_id,ring_id,item_id,"
                "giver,new_owner,state,created_at) VALUES(?,?,?,?,?,?,'ACTIVE',?)",
                (approval_id, body["group_id"], body["ring_id"], item,
                 body["giver"], body["new_owner"], now))
            return 200, {"approval_id": approval_id, "item_id": item,
                         "state": "ACTIVE"}

        return self.db.write(tx)

    def handover(self, body):
        rid = body.get("request_id")
        hit = self._idem_get(rid)
        if hit:
            return hit

        def tx(conn):
            item = body.get("item_id")
            approval_id = body.get("approval_id")
            holder = body.get("new_owner")
            if not item or not approval_id:
                raise ApiError(400, "BAD_REQUEST", "需要 item_id 与 approval_id")
            custody = conn.execute(
                "SELECT * FROM custody WHERE item_id=?", (item,)).fetchone()
            if not custody:
                raise ApiError(404, "ITEM_NOT_FOUND", f"本柜无物品 {item}")
            approval = conn.execute(
                "SELECT * FROM approvals WHERE approval_id=?",
                (approval_id,)).fetchone()
            if not approval or approval["item_id"] != item:
                raise ApiError(403, "APPROVAL_NOT_FOUND", "本柜无此过户批准")
            if approval["state"] != "ACTIVE":
                raise ApiError(409, "APPROVAL_VOID",
                               "批准已失效（实物已退或已交）")
            if custody["state"] != "SEALED":
                raise ApiError(409, "ITEM_NOT_HANDOVERABLE",
                               f"物品状态为 {custody['state']}")
            if holder and holder != approval["new_owner"]:
                raise ApiError(403, "HOLDER_MISMATCH",
                               "领用人与批准的新领人不一致",
                               {"expected": approval["new_owner"]})
            now = utcnow()
            conn.execute(
                "UPDATE custody SET state='HANDED_OVER', handed_at=?,"
                "new_owner=? WHERE item_id=?",
                (now, approval["new_owner"], item))
            conn.execute(
                "UPDATE receipts SET state='CONSUMED' WHERE receipt_no=?",
                (custody["receipt_no"],))
            conn.execute(
                "UPDATE approvals SET state='VOID', voided_at=? WHERE approval_id=?",
                (now, approval_id))
            payload = {"item_id": item, "group_id": custody["group_id"],
                       "giver": custody["owner"],
                       "new_owner": approval["new_owner"],
                       "counter_id": self.node_id, "handed_at": now,
                       "approval_id": approval_id}
            self._record_event(conn, "HANDED_OVER", payload)
            resp = dict(payload, state="HANDED_OVER")
            self._idem_put(conn, rid, "POST", "/custody/handover", 200, resp)
            return resp

        result = self.db.write(tx)
        self._flush()
        return 200, result

    def custody_state(self, item):
        row = self.db.one("SELECT * FROM custody WHERE item_id=?", (item,))
        if not row:
            raise ApiError(404, "ITEM_NOT_FOUND", f"本柜无物品 {item}")
        return 200, row

    def receipt_lookup(self, receipt_no):
        row = self.db.one("SELECT * FROM receipts WHERE receipt_no=?",
                          (receipt_no,))
        if not row:
            raise ApiError(404, "RECEIPT_NOT_FOUND", "无此凭据")
        return 200, row

    def pending_events(self):
        return 200, {"counter_id": self.node_id,
                     "events": self.db.query(
                         "SELECT event_id,event_type,payload,synced FROM events"
                         " ORDER BY seq")}

    def handle(self, method, path, body):
        if method == "GET" and path == "/health":
            return 200, {"node": self.node_id, "role": "counter"}
        if method == "POST" and path == "/custody/seal":
            return self.seal(body)
        if method == "POST" and path == "/custody/return":
            return self.return_item(body)
        if method == "POST" and path == "/custody/handover":
            return self.handover(body)
        if method == "POST" and path == "/approvals":
            return self.push_approval(body)
        if method == "POST" and path == "/sync/flush":
            return 200, {"flushed": self._flush()}
        if method == "GET" and path.startswith("/custody/"):
            return self.custody_state(path.rsplit("/", 1)[1])
        if method == "GET" and path.startswith("/receipts/"):
            return self.receipt_lookup(path.rsplit("/", 1)[1])
        if method == "GET" and path == "/events":
            return self.pending_events()
        raise ApiError(404, "NOT_FOUND", f"柜台无此路由: {method} {path}")


class _CenterRef:
    """call() 只读取 node_id 的轻量引用。"""
    node_id = "center"
