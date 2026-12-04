"""组单中心节点。

规则模式在创建组单时公布并固化：
  per_loop     按闭环办理：每个环满足条件即可独立过户
  whole_group  按整组办理：全部环全部封存齐备才同步过户，否则整组等待
过户前逐件向柜台核验实物；柜台失答 -> 待核（PENDING），原 request_id
续办；已退还 -> 该环阻断；批准推送至柜台后由新领人凭批准完成交出。
"""
import json

from . import COUNTER_IDS
from .db import DB, utcnow
from .transport import ApiError, call, LinkDown

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
  group_id   TEXT PRIMARY KEY,
  mode       TEXT NOT NULL CHECK (mode IN ('per_loop','whole_group')),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rings (
  ring_id    TEXT NOT NULL,
  group_id   TEXT NOT NULL,
  seq        INTEGER NOT NULL,
  PRIMARY KEY (group_id, ring_id)
);
CREATE TABLE IF NOT EXISTS entries (
  group_id   TEXT NOT NULL,
  ring_id    TEXT NOT NULL,
  item_id    TEXT PRIMARY KEY,
  giver      TEXT NOT NULL,
  receiver   TEXT NOT NULL,
  counter_id TEXT NOT NULL,
  replaced   INTEGER NOT NULL DEFAULT 0,
  replaced_by TEXT
);
CREATE TABLE IF NOT EXISTS transfers (
  request_id TEXT PRIMARY KEY,
  group_id   TEXT NOT NULL,
  ring_id    TEXT,
  scope      TEXT NOT NULL,
  state      TEXT NOT NULL CHECK (state IN ('PENDING','DONE','BLOCKED')),
  detail     TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY,
  group_id    TEXT NOT NULL,
  ring_id     TEXT NOT NULL,
  item_id     TEXT NOT NULL,
  giver       TEXT NOT NULL,
  new_owner   TEXT NOT NULL,
  counter_id  TEXT NOT NULL,
  state       TEXT NOT NULL CHECK (state IN ('ACTIVE','VOID','HANDED_OVER')),
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS counter_events (
  event_id   TEXT PRIMARY KEY,
  counter_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  payload    TEXT NOT NULL,
  received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
  request_id TEXT PRIMARY KEY,
  method     TEXT NOT NULL,
  path       TEXT NOT NULL,
  status     INTEGER NOT NULL,
  response   TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


class CenterNode:
    def __init__(self, db_path, links, counter_ports):
        self.node_id = "center"
        self.links = links
        self.db = DB(db_path, SCHEMA)
        self.counter_ports = dict(counter_ports)  # c1 -> port
        self.port = None

    # ---------- 通用 ----------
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
                "(request_id,method,path,status,response,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (request_id, method, path, status,
                 json.dumps(response, ensure_ascii=False), utcnow()))

    def _counter_call(self, counter_id, path, method="GET", body=None):
        port = self.counter_ports.get(counter_id)
        if not port:
            raise ApiError(400, "UNKNOWN_COUNTER", f"未知柜台 {counter_id}")

        class _Ref:
            node_id = counter_id
        return call(self.links, "center", _Ref(), port, path, method, body)

    # ---------- 建组 ----------
    def create_group(self, body):
        rid = body.get("request_id")
        hit = self._idem_get(rid)
        if hit:
            return hit
        group_id = body.get("group_id")
        mode = body.get("mode")
        rings = body.get("rings")
        if not group_id or mode not in ("per_loop", "whole_group"):
            raise ApiError(400, "BAD_REQUEST",
                           "需要 group_id 与 mode(per_loop|whole_group)")
        if not isinstance(rings, list) or not rings:
            raise ApiError(400, "BAD_REQUEST", "rings 必须是非空数组")

        seen_persons, seen_items = set(), set()
        norm = []
        for ri, ring in enumerate(rings):
            if not isinstance(ring, list) or len(ring) < 2:
                raise ApiError(400, "BAD_RING", "每环至少两笔")
            for edge in ring:
                for k in ("item_id", "giver", "receiver", "counter_id"):
                    if not edge.get(k):
                        raise ApiError(400, "BAD_RING", f"笔记录缺少 {k}")
                if edge["counter_id"] not in COUNTER_IDS:
                    raise ApiError(400, "BAD_RING",
                                   f"未知柜台 {edge['counter_id']}")
                if edge["giver"] in seen_persons:
                    raise ApiError(409, "RINGS_NOT_DISJOINT",
                                   f"{edge['giver']} 在多环/多笔中交出")
                if edge["item_id"] in seen_items:
                    raise ApiError(409, "RINGS_NOT_DISJOINT",
                                   f"物品 {edge['item_id']} 重复")
                seen_persons.add(edge["giver"])
                seen_items.add(edge["item_id"])
            # 校验闭环：接收人集合 == 交出人集合（同一组人员不相交，环内自洽）
            givers = {e["giver"] for e in ring}
            receivers = {e["receiver"] for e in ring}
            if givers != receivers:
                raise ApiError(400, "RING_NOT_CLOSED",
                               f"第 {ri} 环不是交换环（交出人与接收人集合不一致）")
            norm.append((f"r{ri+1}", ring))

        def tx(conn):
            if conn.execute("SELECT 1 FROM groups WHERE group_id=?",
                            (group_id,)).fetchone():
                raise ApiError(409, "GROUP_EXISTS", f"组单 {group_id} 已存在")
            now = utcnow()
            conn.execute("INSERT INTO groups(group_id,mode,created_at) VALUES(?,?,?)",
                         (group_id, mode, now))
            for ring_id, ring in norm:
                conn.execute(
                    "INSERT INTO rings(ring_id,group_id,seq) VALUES(?,?,?)",
                    (ring_id, group_id, int(ring_id[1:])))
                for edge in ring:
                    conn.execute(
                        "INSERT INTO entries(group_id,ring_id,item_id,giver,"
                        "receiver,counter_id) VALUES(?,?,?,?,?,?)",
                        (group_id, ring_id, edge["item_id"], edge["giver"],
                         edge["receiver"], edge["counter_id"]))
            resp = {"group_id": group_id, "mode": mode,
                    "rings": [{"ring_id": rid2, "size": len(ring)}
                              for rid2, ring in norm],
                    "created_at": now}
            self._idem_put(conn, rid, "POST", "/groups", 200, resp)
            return resp

        return 200, self.db.write(tx)

    # ---------- 改组 ----------
    def restructure(self, body):
        rid = body.get("request_id")
        hit = self._idem_get(rid)
        if hit:
            return hit
        group_id = body.get("group_id")
        old_item = body.get("old_item_id")
        new_edge = body.get("new_edge")
        if not group_id or not old_item or not new_edge:
            raise ApiError(400, "BAD_REQUEST",
                           "需要 group_id, old_item_id, new_edge")
        for k in ("item_id", "giver", "receiver", "counter_id"):
            if not new_edge.get(k):
                raise ApiError(400, "BAD_REQUEST", f"new_edge 缺少 {k}")
        if new_edge["counter_id"] not in COUNTER_IDS:
            raise ApiError(400, "BAD_REQUEST", f"未知柜台 {new_edge['counter_id']}")

        def tx(conn):
            entry = conn.execute(
                "SELECT * FROM entries WHERE group_id=? AND item_id=?",
                (group_id, old_item)).fetchone()
            if not entry:
                raise ApiError(404, "ENTRY_NOT_FOUND",
                               f"组单中无物品 {old_item}")
            if entry["replaced"]:
                raise ApiError(409, "ALREADY_REPLACED",
                               f"{old_item} 已被替换")
            # 已成交（存在非 VOID 的批准）不能换
            deal = conn.execute(
                "SELECT 1 FROM approvals WHERE group_id=? AND item_id=? "
                "AND state != 'VOID'", (group_id, old_item)).fetchone()
            if deal:
                raise ApiError(409, "ITEM_TRANSFERRED",
                               "已过户的物品不能改组替换")
            if conn.execute(
                    "SELECT 1 FROM entries WHERE item_id=?",
                    (new_edge["item_id"],)).fetchone():
                raise ApiError(409, "ITEM_EXISTS",
                               f"新物品 {new_edge['item_id']} 已在组单中")
            # 原件是否已实际退还：查柜台实物账本
            try:
                _, cust = self._counter_call(
                    entry["counter_id"], f"/custody/{old_item}")
            except LinkDown:
                raise ApiError(503, "COUNTER_UNREACHABLE",
                               f"柜台 {entry['counter_id']} 失答，待核后原号续办")
            if cust.get("state") == "RETURNED":
                raise ApiError(409, "ORIGINAL_RETURNED",
                               "原件已实际退还，不能随换名恢复资格")
            if cust.get("state") != "SEALED":
                raise ApiError(409, "ORIGINAL_NOT_AVAILABLE",
                               f"原件状态 {cust.get('state')}，不可改组")
            now = utcnow()
            conn.execute(
                "UPDATE entries SET replaced=1, replaced_by=? "
                "WHERE group_id=? AND item_id=?",
                (new_edge["item_id"], group_id, old_item))
            conn.execute(
                "INSERT INTO entries(group_id,ring_id,item_id,giver,"
                "receiver,counter_id) VALUES(?,?,?,?,?,?)",
                (group_id, entry["ring_id"], new_edge["item_id"],
                 new_edge["giver"], new_edge["receiver"],
                 new_edge["counter_id"]))
            resp = {"group_id": group_id, "ring_id": entry["ring_id"],
                    "replaced_item": old_item,
                    "new_entry": new_edge, "updated_at": now}
            self._idem_put(conn, rid, "POST", "/groups/restructure", 200, resp)
            return resp

        return 200, self.db.write(tx)

    # ---------- 过户 ----------
    def _target_rings(self, conn, group_id, ring_id, scope):
        rows = conn.execute(
            "SELECT ring_id FROM rings WHERE group_id=? ORDER BY seq",
            (group_id,)).fetchall()
        all_rings = [r["ring_id"] for r in rows]
        if scope == "ring":
            if ring_id not in all_rings:
                raise ApiError(404, "RING_NOT_FOUND",
                               f"组单 {group_id} 无环 {ring_id}")
            return [ring_id]
        return all_rings

    def _active_entries(self, conn, group_id, ring_ids):
        return [dict(r) for r in conn.execute(
            "SELECT * FROM entries WHERE group_id=? AND replaced=0 "
            "AND ring_id IN (%s) ORDER BY ring_id, item_id"
            % ",".join("?" * len(ring_ids)),
            (group_id, *ring_ids)).fetchall()]

    def _check_custody(self, entries):
        """逐件向柜台核验。返回 (states, unreachable)。

        柜台明确回答 404 表示该件从未在本柜封存，归入 NOT_SEALED；
        只有链路失答才是 unreachable（待核），二者语义不同。
        """
        states, unreachable = {}, []
        for e in entries:
            try:
                st, cust = self._counter_call(
                    e["counter_id"], f"/custody/{e['item_id']}")
                if st == 404:
                    states[e["item_id"]] = {"state": "NOT_SEALED"}
                else:
                    states[e["item_id"]] = cust
            except LinkDown:
                unreachable.append({"item_id": e["item_id"],
                                    "counter_id": e["counter_id"]})
        return states, unreachable

    def _save_transfer(self, conn, request_id, group_id, ring_id, scope,
                       state, detail):
        now = utcnow()
        conn.execute(
            "INSERT INTO transfers(request_id,group_id,ring_id,scope,state,"
            "detail,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(request_id) DO UPDATE SET state=excluded.state,"
            "detail=excluded.detail,updated_at=excluded.updated_at",
            (request_id, group_id, ring_id, scope, state,
             json.dumps(detail, ensure_ascii=False), now, now))

    def transfer(self, body):
        request_id = body.get("request_id")
        group_id = body.get("group_id")
        ring_id = body.get("ring_id")
        scope = body.get("scope", "group")
        if not request_id or not group_id:
            raise ApiError(400, "BAD_REQUEST", "需要 request_id 与 group_id")
        if scope not in ("ring", "group"):
            raise ApiError(400, "BAD_REQUEST", "scope 为 ring 或 group")

        def tx(conn):
            grp = conn.execute("SELECT * FROM groups WHERE group_id=?",
                               (group_id,)).fetchone()
            if not grp:
                raise ApiError(404, "GROUP_NOT_FOUND", f"无组单 {group_id}")
            mode = grp["mode"]
            if scope == "ring" and mode != "per_loop":
                raise ApiError(409, "MODE_CONFLICT",
                               "该组公布为按整组办理，不能按单环签约")
            if scope == "group" and mode == "per_loop":
                raise ApiError(409, "MODE_CONFLICT",
                               "该组公布为按闭环办理，请按环签约")
            ring_ids = self._target_rings(conn, group_id, ring_id, scope)
            entries = self._active_entries(conn, group_id, ring_ids)

            # 已成交的环：原号重放返回同一结果（幂等）
            done_items = {r["item_id"] for r in conn.execute(
                "SELECT item_id, state FROM approvals WHERE group_id=? "
                "AND ring_id IN (%s)"
                % ",".join("?" * len(ring_ids)),
                (group_id, *ring_ids)).fetchall()
                if r["state"] != "VOID"}
            if done_items and done_items == {e["item_id"] for e in entries}:
                approval_ids = [r["approval_id"] for r in conn.execute(
                    "SELECT approval_id FROM approvals WHERE group_id=? "
                    "AND ring_id IN (%s) AND state!='VOID' ORDER BY item_id"
                    % ",".join("?" * len(ring_ids)),
                    (group_id, *ring_ids)).fetchall()]
                detail = {"scope": scope, "rings": ring_ids,
                          "result": "DONE", "idempotent": True,
                          "approvals": approval_ids}
                self._save_transfer(conn, request_id, group_id, ring_id,
                                    scope, "DONE", detail)
                return 200, detail

            states, unreachable = self._check_custody(entries)
            returned = [e["item_id"] for e in entries
                        if states.get(e["item_id"], {}).get("state")
                        == "RETURNED"]
            handed = [e["item_id"] for e in entries
                      if states.get(e["item_id"], {}).get("state")
                      == "HANDED_OVER"]
            not_sealed = [e["item_id"] for e in entries
                          if e["item_id"] in states
                          and states[e["item_id"]].get("state")
                          == "NOT_SEALED"]

            if returned or handed:
                reason = ("存在已退还原件，该环不得正式过户" if returned
                          else "存在已交出物品")
                detail = {"scope": scope, "rings": ring_ids,
                          "result": "BLOCKED", "reason": reason,
                          "returned_items": returned, "handed_items": handed}
                self._save_transfer(conn, request_id, group_id, ring_id,
                                    scope, "BLOCKED", detail)
                return 422, detail
            if not_sealed:
                detail = {"scope": scope, "rings": ring_ids,
                          "result": "BLOCKED",
                          "reason": "存在未封存物品，环未形成正式过户前不能取件",
                          "not_sealed_items": not_sealed}
                self._save_transfer(conn, request_id, group_id, ring_id,
                                    scope, "BLOCKED", detail)
                return 422, detail
            if unreachable:
                # 证据不齐：待核，原号续办
                detail = {"scope": scope, "rings": ring_ids,
                          "result": "PENDING",
                          "reason": "柜台失答，不能假定断联即未办",
                          "unreachable": unreachable}
                self._save_transfer(conn, request_id, group_id, ring_id,
                                    scope, "PENDING", detail)
                return 202, detail

            # 全部 SEALED：签过户并把批准推送到各柜台
            approvals, push_failed = [], []
            now = utcnow()
            for e in entries:
                approval_id = f"AP-{group_id}-{e['item_id']}"
                approvals.append(approval_id)
                exists = conn.execute(
                    "SELECT 1 FROM approvals WHERE approval_id=?",
                    (approval_id,)).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO approvals(approval_id,group_id,ring_id,"
                        "item_id,giver,new_owner,counter_id,state,created_at)"
                        " VALUES(?,?,?,?,?,?,?, 'ACTIVE',?)",
                        (approval_id, group_id, e["ring_id"], e["item_id"],
                         e["giver"], e["receiver"], e["counter_id"], now))
                payload = {"approval_id": approval_id, "group_id": group_id,
                           "ring_id": e["ring_id"], "item_id": e["item_id"],
                           "giver": e["giver"], "new_owner": e["receiver"]}
                try:
                    st, resp = self._counter_call(
                        e["counter_id"], "/approvals", "POST", payload)
                    if st >= 400:
                        push_failed.append({"item_id": e["item_id"],
                                            "error": resp})
                except LinkDown:
                    push_failed.append({"item_id": e["item_id"],
                                        "error": {"error": {"code": "LINK_DOWN"}}})

            if push_failed:
                # 批准推送不齐：待核，已落中心的批准保留，链路恢复后原号续推
                detail = {"scope": scope, "rings": ring_ids,
                          "result": "PENDING",
                          "reason": "过户批准未全部送达柜台",
                          "push_failed": push_failed,
                          "approvals": approvals}
                self._save_transfer(conn, request_id, group_id, ring_id,
                                    scope, "PENDING", detail)
                return 202, detail

            detail = {"scope": scope, "rings": ring_ids, "result": "DONE",
                      "approvals": approvals}
            self._save_transfer(conn, request_id, group_id, ring_id,
                                scope, "DONE", detail)
            return 200, detail

        return self.db.write(tx)

    # ---------- 柜台事件镜像 ----------
    def counter_event(self, body):
        event_id = body.get("event_id")
        counter_id = body.get("counter_id")
        event_type = body.get("event_type")
        payload = body.get("payload") or {}
        if not event_id or not counter_id:
            raise ApiError(400, "BAD_REQUEST", "需要 event_id 与 counter_id")

        def tx(conn):
            if conn.execute(
                    "SELECT 1 FROM counter_events WHERE event_id=?",
                    (event_id,)).fetchone():
                return 200, {"event_id": event_id, "idempotent": True}
            conn.execute(
                "INSERT INTO counter_events(event_id,counter_id,event_type,"
                "payload,received_at) VALUES(?,?,?,?,?)",
                (event_id, counter_id, event_type,
                 json.dumps(payload, ensure_ascii=False), utcnow()))
            item = payload.get("item_id")
            if event_type == "RETURNED" and item:
                # 实物已退：中心侧同件批准一律作废，排除以后仍可退的可能
                conn.execute(
                    "UPDATE approvals SET state='VOID' WHERE item_id=? "
                    "AND state='ACTIVE'", (item,))
            if event_type == "HANDED_OVER" and item:
                conn.execute(
                    "UPDATE approvals SET state='HANDED_OVER' WHERE item_id=?",
                    (item,))
            return 200, {"event_id": event_id, "received": True}

        return self.db.write(tx)

    # ---------- 代理（用于演示请求根本无法到达柜台的情形） ----------
    def proxy_to_counter(self, body):
        counter_id = body.get("counter_id")
        path = body.get("path")
        req_body = body.get("body") or {}
        if not counter_id or not path:
            raise ApiError(400, "BAD_REQUEST", "需要 counter_id 与 path")
        try:
            st, resp = self._counter_call(counter_id, path, "POST", req_body)
        except LinkDown:
            raise ApiError(503, "COUNTER_UNREACHABLE",
                           f"中心到 {counter_id} 断联，请求未送达柜台（未落地）")
        return st, resp

    # ---------- 查询 ----------
    def get_group(self, group_id):
        grp = self.db.one("SELECT * FROM groups WHERE group_id=?",
                          (group_id,))
        if not grp:
            raise ApiError(404, "GROUP_NOT_FOUND", f"无组单 {group_id}")
        rings = self.db.query(
            "SELECT * FROM rings WHERE group_id=? ORDER BY seq", (group_id,))
        out = dict(grp)
        out["rings"] = []
        for r in rings:
            entries = self.db.query(
                "SELECT * FROM entries WHERE group_id=? AND ring_id=? "
                "ORDER BY replaced, item_id",
                (group_id, r["ring_id"]))
            out["rings"].append({"ring_id": r["ring_id"], "entries": entries})
        out["approvals"] = self.db.query(
            "SELECT * FROM approvals WHERE group_id=? ORDER BY item_id",
            (group_id,))
        out["transfers"] = self.db.query(
            "SELECT request_id,ring_id,scope,state,detail,updated_at "
            "FROM transfers WHERE group_id=? ORDER BY created_at",
            (group_id,))
        return 200, out

    def overview(self, group_id):
        st, grp = self.get_group(group_id)
        items = []
        for ring in grp["rings"]:
            for e in ring["entries"]:
                if e["replaced"]:
                    continue
                item = {"item_id": e["item_id"], "ring_id": e["ring_id"],
                        "giver": e["giver"], "receiver": e["receiver"],
                        "counter_id": e["counter_id"]}
                try:
                    st_c, cust = self._counter_call(
                        e["counter_id"], f"/custody/{e['item_id']}")
                    if st_c == 404:
                        # 改组新件尚未封存：如实显示，不能凭空给状态
                        item["physical_state"] = "NOT_SEALED"
                        item["receipt_no"] = None
                        item["holder"] = "未交柜"
                    else:
                        item["physical_state"] = cust.get("state")
                        item["receipt_no"] = cust.get("receipt_no")
                        item["holder"] = (
                            cust.get("new_owner")
                            if cust.get("state") == "HANDED_OVER"
                            else (cust.get("owner")
                                  if cust.get("state") == "RETURNED"
                                  else e["counter_id"]))
                except LinkDown:
                    # 柜台失答时退回中心已掌握的镜像事实
                    ev = self.db.one(
                        "SELECT event_type,payload FROM counter_events "
                        "WHERE json_extract(payload,'$.item_id')=? "
                        "AND event_type IN ('RETURNED','HANDED_OVER') "
                        "ORDER BY received_at DESC LIMIT 1",
                        (e["item_id"],))
                    item["physical_state"] = "UNKNOWN_COUNTER_OFFLINE"
                    item["holder"] = e["counter_id"]
                    if ev:
                        item["last_known_event"] = ev["event_type"]
                ap = self.db.one(
                    "SELECT * FROM approvals WHERE item_id=? AND state!='VOID'",
                    (e["item_id"],))
                item["deal_state"] = ap["state"] if ap else "NOT_DEALT"
                items.append(item)
        dealt = [i["item_id"] for i in items
                 if i["deal_state"] in ("ACTIVE", "HANDED_OVER")]
        return 200, {
            "group_id": group_id, "mode": grp["mode"],
            "deal_scope": {"dealt_items": dealt,
                           "dealt_rings": sorted({i["ring_id"] for i in items
                                                  if i["item_id"] in dealt})},
            "items": items,
            "original_receipts": self.db.query(
                "SELECT item_id, giver, counter_id FROM entries "
                "WHERE group_id=? ORDER BY item_id", (group_id,))}

    def handle(self, method, path, body):
        if method == "GET" and path == "/health":
            return 200, {"node": "center", "role": "center",
                         "counters": list(self.counter_ports)}
        if method == "POST" and path == "/groups":
            return self.create_group(body)
        if method == "POST" and path == "/groups/restructure":
            return self.restructure(body)
        if method == "POST" and path == "/transfers":
            return self.transfer(body)
        if method == "POST" and path == "/internal/counter-events":
            return self.counter_event(body)
        if method == "POST" and path == "/proxy/counter":
            return self.proxy_to_counter(body)
        if method == "GET" and path.startswith("/groups/"):
            gid = path.split("/")[2]
            if path.endswith("/overview"):
                return self.overview(gid)
            return self.get_group(gid)
        raise ApiError(404, "NOT_FOUND", f"中心无此路由: {method} {path}")
