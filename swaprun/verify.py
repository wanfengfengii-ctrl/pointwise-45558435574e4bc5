"""verify：实跑组单与柜台业务的回归测试。

使用临时数据目录与临时端口，覆盖原题全部业务规则；任一失败以非零退出。
"""
import os
import shutil
import tempfile
import unittest

from .cluster import Cluster

PORT_BASE = 8910


def two_rings(prefix):
    return [
        [
            {"item_id": f"{prefix}A", "giver": "A", "receiver": "B",
             "counter_id": "c1"},
            {"item_id": f"{prefix}B", "giver": "B", "receiver": "C",
             "counter_id": "c1"},
            {"item_id": f"{prefix}C", "giver": "C", "receiver": "A",
             "counter_id": "c2"},
        ],
        [
            {"item_id": f"{prefix}D", "giver": "D", "receiver": "E",
             "counter_id": "c3"},
            {"item_id": f"{prefix}E", "giver": "E", "receiver": "D",
             "counter_id": "c3"},
        ],
    ]


class SwapRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="swaprun-verify-")
        cls.cluster = Cluster(cls.tmp, PORT_BASE).start()

    @classmethod
    def tearDownClass(cls):
        cls.cluster.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.c = self.cluster
        self.gid = f"T{self._testMethodName}"
        # 每个测试独立物品前缀，避免跨组实物 ID 冲突
        self.px = self._testMethodName.split("_")[1]
        # 共享集群：每个测试开始前恢复全部链路，避免断联状态泄漏
        for cid in ("c1", "c2", "c3"):
            self.c.reconnect(cid)

    def _create(self, gid=None, mode="per_loop", rings=None):
        gid = gid or self.gid
        rings = rings or two_rings(self.px)
        st, body = self.c.center_api("/groups", "POST", {
            "request_id": f"{gid}-create", "group_id": gid,
            "mode": mode, "rings": rings})
        self.assertEqual(st, 200, body)
        return rings

    def _seal(self, gid, rings):
        for ring in rings:
            for e in ring:
                st, body = self.c.counter_api(
                    e["counter_id"], "/custody/seal", "POST",
                    {"request_id": f"seal-{gid}-{e['item_id']}",
                     "group_id": gid, "item_id": e["item_id"],
                     "owner": e["giver"]})
                self.assertEqual(st, 200, body)

    # 1. 建组校验：环必须互不相交且闭合
    def test_01_group_validation(self):
        bad = [[{"item_id": f"{self.px}1", "giver": "A", "receiver": "B",
                 "counter_id": "c1"},
                {"item_id": f"{self.px}2", "giver": "A", "receiver": "C",
                 "counter_id": "c1"}]]
        st, body = self.c.center_api("/groups", "POST", {
            "request_id": "bad-disjoint", "group_id": f"{self.gid}a",
            "mode": "per_loop", "rings": bad})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "RINGS_NOT_DISJOINT")

        open_ring = [[
            {"item_id": f"{self.px}3", "giver": "A", "receiver": "B",
             "counter_id": "c1"},
            {"item_id": f"{self.px}4", "giver": "B", "receiver": "A",
             "counter_id": "c1"},
            {"item_id": f"{self.px}5", "giver": "C", "receiver": "A",
             "counter_id": "c1"}]]
        st, body = self.c.center_api("/groups", "POST", {
            "request_id": "bad-closed", "group_id": f"{self.gid}b",
            "mode": "per_loop", "rings": open_ring})
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "RING_NOT_CLOSED")

    # 2. 未封存不得过户
    def test_02_transfer_requires_sealed(self):
        self._create()
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 422)
        self.assertEqual(body["result"], "BLOCKED")
        self.assertIn("未封存", body["reason"])

    # 3. 断联退件本地落账，中心待核，恢复后续办阻断
    def test_03_offline_return_blocks_ring(self):
        rings = self._create()
        self._seal(self.gid, rings)
        c_item = f"{self.px}C"
        self.c.disconnect("c2")
        st, body = self.c.counter_api("c2", "/custody/return", "POST", {
            "request_id": f"{self.gid}-ret", "item_id": c_item,
            "receipt_no": f"RC-c2-{c_item}"})
        self.assertEqual(st, 200, body)
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx1", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 202)
        self.assertEqual(body["result"], "PENDING")
        self.c.reconnect("c2")
        st, _ = self.c.counter_api("c2", "/sync/flush", "POST", {})
        self.assertEqual(st, 200)
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx1", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 422)
        self.assertEqual(body["result"], "BLOCKED")
        self.assertIn(c_item, body["returned_items"])

    # 4. 闭环独立：r2 可先成；批准不等于实物交出
    def test_04_per_loop_independence(self):
        rings = self._create()
        self._seal(self.gid, rings)
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx2", "group_id": self.gid,
            "ring_id": "r2", "scope": "ring"})
        self.assertEqual(st, 200, body)
        self.assertEqual(sorted(body["approvals"]),
                         sorted([f"AP-{self.gid}-{self.px}D",
                                 f"AP-{self.gid}-{self.px}E"]))
        st, body = self.c.counter_api("c3", f"/custody/{self.px}D")
        self.assertEqual(st, 200)
        self.assertEqual(body["state"], "SEALED")  # 批准 != 实物交出

    # 5. 整组模式：同步等待 + 模式沿用
    def test_05_whole_group_waits_together(self):
        rings = two_rings(self.px)
        self._create(mode="whole_group", rings=rings)
        self._seal(self.gid, rings)
        self.c.disconnect("c2")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "scope": "group"})
        self.assertEqual(st, 202)
        self.assertEqual({u["item_id"] for u in body["unreachable"]},
                         {f"{self.px}C"})
        self.c.reconnect("c2")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-ring", "group_id": self.gid,
            "ring_id": "r2", "scope": "ring"})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "MODE_CONFLICT")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "scope": "group"})
        self.assertEqual(st, 200)
        self.assertEqual(len(body["approvals"]), 5)

    # 6. 待核原号续办（批准推送受阻场景）
    def test_06_pending_resume_same_request_id(self):
        rings = self._create()
        self._seal(self.gid, rings)
        self.c.disconnect("c3")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "ring_id": "r2", "scope": "ring"})
        self.assertEqual(st, 202)
        self.assertEqual(body["result"], "PENDING")
        row = self.c.center.db.one(
            "SELECT state FROM transfers WHERE request_id=?",
            (f"{self.gid}-tx",))
        self.assertEqual(row["state"], "PENDING")
        self.c.reconnect("c3")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "ring_id": "r2", "scope": "ring"})
        self.assertEqual(st, 200)
        self.assertEqual(body["result"], "DONE")

    # 7. 过户幂等：重放返回同一结果
    def test_07_transfer_idempotent_replay(self):
        rings = self._create()
        self._seal(self.gid, rings)
        req = {"request_id": f"{self.gid}-tx", "group_id": self.gid,
               "ring_id": "r2", "scope": "ring"}
        st, first = self.c.center_api("/transfers", "POST", req)
        self.assertEqual(st, 200)
        st, second = self.c.center_api("/transfers", "POST", req)
        self.assertEqual(st, 200)
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["approvals"], second["approvals"])

    # 8. 交出后旧据不能先取；已办原执可查
    def test_08_receipt_invalid_after_handover(self):
        rings = self._create()
        self._seal(self.gid, rings)
        d_item = f"{self.px}D"
        st, _ = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "ring_id": "r2", "scope": "ring"})
        self.assertEqual(st, 200)
        st, _ = self.c.counter_api("c3", "/custody/handover", "POST", {
            "request_id": f"{self.gid}-ho-D", "item_id": d_item,
            "approval_id": f"AP-{self.gid}-{d_item}", "new_owner": "E"})
        self.assertEqual(st, 200)
        st, body = self.c.counter_api("c3", "/custody/return", "POST", {
            "request_id": f"{self.gid}-stale", "item_id": d_item,
            "receipt_no": f"RC-c3-{d_item}"})
        self.assertEqual(st, 409)
        self.assertIn(body["error"]["code"],
                      ("RECEIPT_USED", "ITEM_NOT_RETURNABLE"))
        st, body = self.c.counter_api(
            "c3", f"/receipts/RC-c3-{d_item}")
        self.assertEqual(st, 200)
        self.assertEqual(body["state"], "CONSUMED")  # 已办原执可查

    # 9. 退还未落地 -> 过户胜出 -> 旧退件重放拒绝
    def test_09_lost_return_then_transfer_wins(self):
        rings = [[
            {"item_id": f"{self.px}1", "giver": "X", "receiver": "Y",
             "counter_id": "c1"},
            {"item_id": f"{self.px}2", "giver": "Y", "receiver": "X",
             "counter_id": "c1"}]]
        self._create(rings=rings)
        self._seal(self.gid, rings)
        s1 = f"{self.px}1"
        self.c.disconnect("c1")
        st, body = self.c.center_api("/proxy/counter", "POST", {
            "counter_id": "c1", "path": "/custody/return",
            "body": {"request_id": f"{self.gid}-lost",
                     "item_id": s1, "receipt_no": f"RC-c1-{s1}"}})
        self.assertEqual(st, 503)
        st, body = self.c.counter_api("c1", f"/custody/{s1}")
        self.assertEqual(st, 200)
        self.assertEqual(body["state"], "SEALED")
        self.c.reconnect("c1")
        st, _ = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 200)
        st, _ = self.c.counter_api("c1", "/custody/handover", "POST", {
            "request_id": f"{self.gid}-ho1", "item_id": s1,
            "approval_id": f"AP-{self.gid}-{s1}", "new_owner": "Y"})
        self.assertEqual(st, 200)
        st, body = self.c.counter_api("c1", "/custody/return", "POST", {
            "request_id": f"{self.gid}-lost", "item_id": s1,
            "receipt_no": f"RC-c1-{s1}"})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "RECEIPT_USED")

    # 10. 改组：仅未过户且仍留存可换；已退不可恢复；已成交不可换
    def test_10_restructure_rules(self):
        rings = self._create()
        self._seal(self.gid, rings)
        a_item, c_item, d_item = (f"{self.px}A", f"{self.px}C", f"{self.px}D")
        st, body = self.c.center_api("/groups/restructure", "POST", {
            "request_id": f"{self.gid}-rs-A",
            "group_id": self.gid, "old_item_id": a_item,
            "new_edge": {"item_id": f"{self.px}A2", "giver": "A",
                         "receiver": "B", "counter_id": "c1"}})
        self.assertEqual(st, 200, body)
        st, _ = self.c.counter_api("c1", "/custody/seal", "POST", {
            "request_id": f"seal-{self.gid}-{self.px}A2",
            "group_id": self.gid, "item_id": f"{self.px}A2", "owner": "A"})
        self.assertEqual(st, 200)
        # 已退原件不能随换名恢复
        st, _ = self.c.counter_api("c2", "/custody/return", "POST", {
            "request_id": f"{self.gid}-ret-c", "item_id": c_item,
            "receipt_no": f"RC-c2-{c_item}"})
        self.assertEqual(st, 200)
        st, body = self.c.center_api("/groups/restructure", "POST", {
            "request_id": f"{self.gid}-rs-c",
            "group_id": self.gid, "old_item_id": c_item,
            "new_edge": {"item_id": f"{self.px}C2", "giver": "C",
                         "receiver": "A", "counter_id": "c2"}})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "ORIGINAL_RETURNED")
        # 已过户的不能换
        st, _ = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx2", "group_id": self.gid,
            "ring_id": "r2", "scope": "ring"})
        self.assertEqual(st, 200)
        st, body = self.c.center_api("/groups/restructure", "POST", {
            "request_id": f"{self.gid}-rs-d",
            "group_id": self.gid, "old_item_id": d_item,
            "new_edge": {"item_id": f"{self.px}D2", "giver": "D",
                         "receiver": "E", "counter_id": "c3"}})
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "ITEM_TRANSFERRED")

    # 11. 封存幂等 + 凭据不符拒绝
    def test_11_seal_and_receipt_checks(self):
        z1 = f"{self.px}Z1"
        st, _ = self.c.counter_api("c1", "/custody/seal", "POST", {
            "request_id": f"{self.gid}-seal", "group_id": self.gid,
            "item_id": z1, "owner": "Z"})
        self.assertEqual(st, 200)
        st, again = self.c.counter_api("c1", "/custody/seal", "POST", {
            "request_id": f"{self.gid}-seal", "group_id": self.gid,
            "item_id": z1, "owner": "Z"})
        self.assertEqual(st, 200)
        self.assertEqual(again["receipt_no"], f"RC-c1-{z1}")
        st, body = self.c.counter_api("c1", "/custody/return", "POST", {
            "request_id": f"{self.gid}-bad-rc", "item_id": z1,
            "receipt_no": "RC-c1-WRONG"})
        self.assertEqual(st, 403)
        self.assertEqual(body["error"]["code"], "RECEIPT_MISMATCH")

    # 12. 持久化：重开数据后状态与幂等仍有效
    def test_12_persistence_across_reopen(self):
        data_dir = os.path.join(self.tmp, "reopen")
        port = PORT_BASE + 50
        c1 = Cluster(data_dir, port).start()
        try:
            rings = two_rings(self.px)
            st, _ = c1.center_api("/groups", "POST", {
                "request_id": "reopen-create", "group_id": "H1",
                "mode": "per_loop", "rings": rings})
            self.assertEqual(st, 200)
            for ring in rings:
                for e in ring:
                    st, body = c1.counter_api(
                        e["counter_id"], "/custody/seal", "POST",
                        {"request_id": f"seal-H1-{e['item_id']}",
                         "group_id": "H1", "item_id": e["item_id"],
                         "owner": e["giver"]})
                    self.assertEqual(st, 200, body)
            st, _ = c1.center_api("/transfers", "POST", {
                "request_id": "reopen-tx", "group_id": "H1",
                "ring_id": "r2", "scope": "ring"})
            self.assertEqual(st, 200)
        finally:
            c1.stop()
        c2 = Cluster(data_dir, port).start()
        try:
            st, ov = c2.center_api("/groups/H1/overview")
            self.assertEqual(st, 200)
            dealt = set(ov["deal_scope"]["dealt_items"])
            self.assertEqual(dealt, {f"{self.px}D", f"{self.px}E"})
            st, body = c2.center_api("/transfers", "POST", {
                "request_id": "reopen-tx", "group_id": "H1",
                "ring_id": "r2", "scope": "ring"})
            self.assertEqual(st, 200)
            self.assertTrue(body["idempotent"])
            st, body = c2.counter_api(
                "c3", f"/custody/{self.px}D")
            self.assertEqual(st, 200)
            self.assertEqual(body["receipt_no"], f"RC-c3-{self.px}D")
        finally:
            c2.stop()

    # 13. 推送阶段断联：PENDING -> 原号续推不重复 -> 重放幂等
    def test_13_pending_push_resume_no_duplicates(self):
        rings = [[
            {"item_id": f"{self.px}1", "giver": "M", "receiver": "N",
             "counter_id": "c3"},
            {"item_id": f"{self.px}2", "giver": "N", "receiver": "M",
             "counter_id": "c3"}]]
        self._create(rings=rings)
        self._seal(self.gid, rings)
        self.c.disconnect("c3")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tp", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 202)
        self.assertEqual(body["result"], "PENDING")
        local = self.c.counters["c3"].db.query(
            "SELECT approval_id FROM approvals WHERE group_id=?",
            (self.gid,))
        self.assertEqual(local, [])
        self.c.reconnect("c3")
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tp", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 200)
        self.assertEqual(body["result"], "DONE")
        local = self.c.counters["c3"].db.query(
            "SELECT approval_id FROM approvals WHERE group_id=?",
            (self.gid,))
        self.assertEqual(len(local), 2)  # 续推不重复
        st, body = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tp", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 200)
        self.assertTrue(body["idempotent"])

    # 14. 断联中柜台凭已同步的有效批准交给新领人，恢复后镜像成交态
    def test_14_offline_handover_with_synced_approval(self):
        rings = [[
            {"item_id": f"{self.px}1", "giver": "M", "receiver": "N",
             "counter_id": "c1"},
            {"item_id": f"{self.px}2", "giver": "N", "receiver": "M",
             "counter_id": "c1"}]]
        self._create(rings=rings)
        self._seal(self.gid, rings)
        w1 = f"{self.px}1"
        st, _ = self.c.center_api("/transfers", "POST", {
            "request_id": f"{self.gid}-tx", "group_id": self.gid,
            "ring_id": "r1", "scope": "ring"})
        self.assertEqual(st, 200)
        self.c.disconnect("c1")
        st, body = self.c.counter_api("c1", "/custody/handover", "POST", {
            "request_id": f"{self.gid}-ho", "item_id": w1,
            "approval_id": f"AP-{self.gid}-{w1}", "new_owner": "N"})
        self.assertEqual(st, 200)
        self.assertEqual(body["state"], "HANDED_OVER")
        self.c.reconnect("c1")
        st, _ = self.c.counter_api("c1", "/sync/flush", "POST", {})
        self.assertEqual(st, 200)
        st, ov = self.c.center_api(f"/groups/{self.gid}/overview")
        row = next(i for i in ov["items"] if i["item_id"] == w1)
        self.assertEqual(row["deal_state"], "HANDED_OVER")
        self.assertEqual(row["holder"], "N")

    # 15. 汇总在柜台失答时回退中心镜像事实
    def test_15_overview_offline_fallback(self):
        rings = self._create()
        self._seal(self.gid, rings)
        c_item = f"{self.px}C"
        st, _ = self.c.counter_api("c2", "/custody/return", "POST", {
            "request_id": f"{self.gid}-ret", "item_id": c_item,
            "receipt_no": f"RC-c2-{c_item}"})
        self.assertEqual(st, 200)
        st, _ = self.c.counter_api("c2", "/sync/flush", "POST", {})
        self.assertEqual(st, 200)
        self.c.disconnect("c2")
        st, ov = self.c.center_api(f"/groups/{self.gid}/overview")
        self.assertEqual(st, 200)
        vc = next(i for i in ov["items"] if i["item_id"] == c_item)
        self.assertEqual(vc["physical_state"], "UNKNOWN_COUNTER_OFFLINE")
        self.assertEqual(vc["last_known_event"], "RETURNED")


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SwapRunTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1
