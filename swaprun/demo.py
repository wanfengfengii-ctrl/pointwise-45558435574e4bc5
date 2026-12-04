"""实跑演示：组单 + 三个柜台的完整业务剧情。

phase1 使用全新数据目录；phase2 由独立进程重开同一目录，验证持久化。
剧情覆盖：
  G1 按闭环办理：A→B→C→A 与 D→E→D；乙柜退 C 件中心失答 -> 前三人不得过户，
  后两人可先成；恢复后原号续办；改组；旧退件重放拒绝、过户重放同结果。
  G2 按整组办理：同步等待规则。
  G3 退还未落地（请求未达柜台）：过户胜出后旧退件重放拒绝、过户重放同结果。
"""
import json
import os
import sys

from .cluster import Cluster

DEMO_DIR = os.path.join(os.getcwd(), "data", "demo")


def _show(title, resp):
    st, body = resp
    print(f"  -> [{st}] {title}: {json.dumps(body, ensure_ascii=False)}")
    return st, body


def _must(st, expected, label):
    if st != expected:
        raise AssertionError(f"{label} 期望 {expected} 实得 {st}")


def seal_all(cluster, group_id, entries):
    for e in entries:
        st, _ = cluster.counter_api(e["counter_id"], "/custody/seal", "POST", {
            "request_id": f"seal-{group_id}-{e['item_id']}",
            "group_id": group_id, "item_id": e["item_id"], "owner": e["giver"]})
        _must(st, 200, f"封存 {e['item_id']}")


def build_demo_group():
    return [
        [  # 环 r1：A→B→C→A，C 的原件由乙柜 c2 保管
            {"item_id": "IA", "giver": "A", "receiver": "B", "counter_id": "c1"},
            {"item_id": "IB", "giver": "B", "receiver": "C", "counter_id": "c1"},
            {"item_id": "IC", "giver": "C", "receiver": "A", "counter_id": "c2"},
        ],
        [  # 环 r2：D→E→D
            {"item_id": "ID", "giver": "D", "receiver": "E", "counter_id": "c3"},
            {"item_id": "IE", "giver": "E", "receiver": "D", "counter_id": "c3"},
        ],
    ]


def scenario_1(cluster):
    print("\n=== 剧情一 G1：按闭环办理（per_loop），乙柜退 C 且中心失答 ===")
    rings = build_demo_group()
    st, _ = cluster.center_api("/groups", "POST", {
        "request_id": "g1-create", "group_id": "G1",
        "mode": "per_loop", "rings": rings})
    _must(st, 200, "建组 G1")
    entries = [e for ring in rings for e in ring]
    seal_all(cluster, "G1", entries)
    print("  五件物品已分别封存于 c1/c2/c3，原据已出具")

    # 1) 中心 <-> 乙柜断联；乙柜凭有效原据把 C 的原件退还 C（本地落账）
    cluster.disconnect("c2")
    print(f"  链路状态：{json.dumps(cluster.link_state(), ensure_ascii=False)}")
    st, ret = _show("断联中乙柜凭原据 RC-c2-IC 退 C 件",
                    cluster.counter_api("c2", "/custody/return", "POST", {
                        "request_id": "ret-IC-offline",
                        "item_id": "IC", "receipt_no": "RC-c2-IC"}))
    _must(st, 200, "断联退还")

    # 2) 中心失答：签前三人（环 r1）过户 -> 待核，不能假定断联即未办
    st, body = _show("中心签 r1 过户（乙柜失答）",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-r1", "group_id": "G1",
                         "ring_id": "r1", "scope": "ring"}))
    _must(st, 202, "r1 待核")
    assert body["result"] == "PENDING"

    # 3) 按闭环办理：后两人 r2 不涉及乙柜，可先成
    st, body = _show("中心签 r2 过户（闭环独立）",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-r2", "group_id": "G1",
                         "ring_id": "r2", "scope": "ring"}))
    _must(st, 200, "r2 成交")
    # 新领人凭批准到柜台完成交出
    for item, new_owner in (("ID", "E"), ("IE", "D")):
        st, _ = _show(f"新领人 {new_owner} 取 {item}",
                      cluster.counter_api("c3", "/custody/handover", "POST", {
                          "request_id": f"ho-{item}",
                          "item_id": item,
                          "approval_id": f"AP-G1-{item}",
                          "new_owner": new_owner}))
        _must(st, 200, f"交出 {item}")

    # 4) 恢复链路；柜台补送退件事件；原号 tx-r1 续办 -> 阻断
    cluster.reconnect("c2")
    st, _ = _show("乙柜补送断联期间事件",
                  cluster.counter_api("c2", "/sync/flush", "POST", {}))
    _must(st, 200, "补送")
    st, body = _show("原号 tx-r1 续办（实物已退，阻断）",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-r1", "group_id": "G1",
                         "ring_id": "r1", "scope": "ring"}))
    _must(st, 422, "r1 阻断")
    assert "IC" in body["returned_items"]

    # 5) 改组：r1 中尚未过户且仍留存的 IA 可替换；已退的 IC 不得恢复
    st, _ = _show("改组替换仍留存的 IA -> IA2",
                  cluster.center_api("/groups/restructure", "POST", {
                      "request_id": "g1-replace-IA",
                      "group_id": "G1", "old_item_id": "IA",
                      "new_edge": {"item_id": "IA2", "giver": "A",
                                   "receiver": "B", "counter_id": "c1"}}))
    _must(st, 200, "改组 IA")
    st, _ = _show("新件 IA2 封存到 c1（原据 RC-c1-IA2）",
                  cluster.counter_api("c1", "/custody/seal", "POST", {
                      "request_id": "seal-G1-IA2", "group_id": "G1",
                      "item_id": "IA2", "owner": "A"}))
    _must(st, 200, "封存 IA2")
    st, body = _show("尝试让已退原件 IC 换名恢复（应拒绝）",
                     cluster.center_api("/groups/restructure", "POST", {
                         "request_id": "g1-replace-IC",
                         "group_id": "G1", "old_item_id": "IC",
                         "new_edge": {"item_id": "IC2", "giver": "C",
                                      "receiver": "A", "counter_id": "c2"}}))
    _must(st, 409, "IC 改组拒绝")

    # 6) 旧凭据失效校验：ID 已交出，原主 D 持旧据不能先取
    st, body = _show("ID 原主持旧据要求退还（应拒绝）",
                     cluster.counter_api("c3", "/custody/return", "POST", {
                         "request_id": "ret-ID-stale",
                         "item_id": "ID", "receipt_no": "RC-c3-ID"}))
    _must(st, 409, "旧据拒绝")

    # 7) 已办原执可查
    st, _ = _show("查询已办原据 RC-c3-ID",
                  cluster.counter_api("c3", "/receipts/RC-c3-ID"))
    _must(st, 200, "原据可查")


def scenario_2(cluster):
    print("\n=== 剧情二 G2：按整组办理（whole_group），同步等待 ===")
    rings = build_demo_group()
    st, _ = cluster.center_api("/groups", "POST", {
        "request_id": "g2-create", "group_id": "G2",
        "mode": "whole_group",
        "rings": [[dict(e, item_id=e["item_id"].replace("I", "J"))
                   for e in ring] for ring in rings]})
    _must(st, 200, "建组 G2")
    entries = [e for ring in rings for e in ring]
    seal_all(cluster, "G2", [
        dict(e, item_id=e["item_id"].replace("I", "J")) for e in entries])

    cluster.disconnect("c2")
    st, body = _show("整组过户但乙柜失答（整组等待，不部分成交）",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-g2", "group_id": "G2",
                         "scope": "group"}))
    _must(st, 202, "G2 待核")
    assert {u["item_id"] for u in body["unreachable"]} == {"JC"}
    # 规则公布后沿用：整组模式拒绝按单环办理
    cluster.reconnect("c2")
    st, body = _show("整组模式下尝试按单环签（应拒绝）",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-g2-ring", "group_id": "G2",
                         "ring_id": "r2", "scope": "ring"}))
    _must(st, 409, "模式冲突拒绝")
    # 原号续办：链路恢复后整组一次成交
    st, body = _show("原号 tx-g2 续办（整组同步成交）",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-g2", "group_id": "G2",
                         "scope": "group"}))
    _must(st, 200, "G2 成交")
    assert len(body["approvals"]) == 5


def scenario_3(cluster):
    print("\n=== 剧情三 G3：退还未落地，过户胜出后的重放语义 ===")
    rings = [[
        {"item_id": "K1", "giver": "X", "receiver": "Y", "counter_id": "c1"},
        {"item_id": "K2", "giver": "Y", "receiver": "X", "counter_id": "c1"},
    ]]
    st, _ = cluster.center_api("/groups", "POST", {
        "request_id": "g3-create", "group_id": "G3",
        "mode": "per_loop", "rings": rings})
    _must(st, 200, "建组 G3")
    seal_all(cluster, "G3", rings[0])

    # 断联期间经中心代理的退件请求根本到不了柜台 -> 未落地
    cluster.disconnect("c1")
    st, body = _show("断联中经中心退 K1（请求未达柜台，未落地）",
                     cluster.center_api("/proxy/counter", "POST", {
                         "counter_id": "c1", "path": "/custody/return",
                         "body": {"request_id": "ret-K1-lost",
                                  "item_id": "K1",
                                  "receipt_no": "RC-c1-K1"}}))
    _must(st, 503, "退件未送达")
    # 柜台账本证明 K1 仍处于封存
    st, body = _show("柜台侧 K1 实物状态（仍 SEALED）",
                     cluster.counter_api("c1", "/custody/K1"))
    _must(st, 200, "查询 K1")
    assert body["state"] == "SEALED"

    cluster.reconnect("c1")
    st, body = _show("恢复后过户实际胜出",
                     cluster.center_api("/transfers", "POST", {
                         "request_id": "tx-g3", "group_id": "G3",
                         "ring_id": "r1", "scope": "ring"}))
    _must(st, 200, "G3 过户")
    for item, new_owner in (("K1", "Y"), ("K2", "X")):
        st, _ = cluster.counter_api("c1", "/custody/handover", "POST", {
            "request_id": f"ho-g3-{item}", "item_id": item,
            "approval_id": f"AP-G3-{item}", "new_owner": new_owner})
        _must(st, 200, f"交出 {item}")

    # 重放旧退件：正式接管后同件不能再退 -> 拒绝
    st, body = _show("重放旧退件 ret-K1-lost（应拒绝）",
                     cluster.counter_api("c1", "/custody/return", "POST", {
                         "request_id": "ret-K1-lost",
                         "item_id": "K1", "receipt_no": "RC-c1-K1"}))
    _must(st, 409, "旧退件拒绝")
    # 重放原过户：返回同一结果（幂等）
    st, body1 = _show("重放原过户 tx-g3（同一结果）",
                      cluster.center_api("/transfers", "POST", {
                          "request_id": "tx-g3", "group_id": "G3",
                          "ring_id": "r1", "scope": "ring"}))
    _must(st, 200, "过户幂等")
    assert body1.get("idempotent") is True


def final_report(cluster):
    print("\n=== 持久数据汇总：各实物最后保管方 / 成交范围 / 原据 ===")
    for gid in ("G1", "G2", "G3"):
        st, ov = cluster.center_api(f"/groups/{gid}/overview")
        _must(st, 200, f"汇总 {gid}")
        print(f"\n[{gid}] 公布规则 mode={ov['mode']}")
        print(f"  成交范围: {json.dumps(ov['deal_scope'], ensure_ascii=False)}")
        for it in ov["items"]:
            print(f"  实物 {it['item_id']}: 状态={it['physical_state']} "
                  f"最后保管/持有人={it['holder']} 成交={it['deal_state']} "
                  f"原据={it['receipt_no']} 柜={it['counter_id']}")


def run_phase1(data_dir, port_base):
    if os.path.exists(data_dir):
        # 全新演示：清理旧数据
        for name in os.listdir(data_dir):
            os.remove(os.path.join(data_dir, name))
    cluster = Cluster(data_dir, port_base).start()
    try:
        print(f"# 阶段一：全新数据 {data_dir}，端口基址 {port_base}")
        scenario_1(cluster)
        scenario_2(cluster)
        scenario_3(cluster)
        final_report(cluster)
    finally:
        cluster.stop()
    print("\n阶段一结束，节点已停止；数据已落盘。")


def run_phase2(data_dir, port_base):
    cluster = Cluster(data_dir, port_base).start()
    try:
        print(f"# 阶段二：新进程重开持久数据 {data_dir}")
        st, h = cluster.center_api("/health")
        _must(st, 200, "中心健康检查")
        print(f"  中心健康: {json.dumps(h, ensure_ascii=False)}")
        final_report(cluster)
        # 重开放幂等再验证：旧过户号仍返回同一结果
        st, body = cluster.center_api("/transfers", "POST", {
            "request_id": "tx-g3", "group_id": "G3",
            "ring_id": "r1", "scope": "ring"})
        _must(st, 200, "重开后过户幂等")
        assert body.get("idempotent") is True
        print("\n  重开后重放 tx-g3 仍返回同一成交结果（幂等表持久有效）")
    finally:
        cluster.stop()
    print("\n演示全部完成。")


def main(argv):
    phase = argv[0] if argv else "phase1"
    data_dir = argv[1] if len(argv) > 1 else DEMO_DIR
    port_base = int(argv[2]) if len(argv) > 2 else 8820
    if phase == "phase1":
        run_phase1(data_dir, port_base)
    elif phase == "phase2":
        run_phase2(data_dir, port_base)
    else:
        raise SystemExit(f"未知阶段 {phase}")
    return 0
