"""本机集群：一个组单中心 + 三个柜台，各自独立 DB 与 HTTP 端口。"""
import os

from . import COUNTER_IDS
from .transport import LinkStatus, make_server, http_json
from .center import CenterNode
from .counter import CounterNode


class Cluster:
    def __init__(self, data_dir, port_base=8810):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.links = LinkStatus()
        self.port_base = port_base
        self.counters = {}
        self.httpd = []
        for cid in COUNTER_IDS:
            self.counters[cid] = CounterNode(
                cid, os.path.join(self.data_dir, f"{cid}.db"), self.links)
        self.center = CenterNode(
            os.path.join(self.data_dir, "center.db"), self.links,
            counter_ports={})

    def start(self):
        # 柜台端口
        for i, cid in enumerate(COUNTER_IDS):
            node = self.counters[cid]
            httpd = make_server(node, self.port_base + 1 + i)
            node.port = httpd.server_address[1]
            self.httpd.append(httpd)
        # 中心端口
        httpd = make_server(self.center, self.port_base)
        self.center.port = httpd.server_address[1]
        self.httpd.append(httpd)
        self.center.counter_ports = {
            cid: n.port for cid, n in self.counters.items()}
        for n in self.counters.values():
            n.center_port = self.center.port
        return self

    def stop(self):
        for h in self.httpd:
            h.shutdown()
        for h in self.httpd:
            h.server_close()
        self.httpd = []

    # ---------- 断联模拟（center <-> counter 双向） ----------
    def disconnect(self, counter_id):
        self.links.set_down("center", counter_id)
        self.links.set_down(counter_id, "center")

    def reconnect(self, counter_id):
        self.links.set_up("center", counter_id)
        self.links.set_up(counter_id, "center")

    def link_state(self):
        down = self.links.snapshot()
        return {"down_links": down,
                "up_counters": [c for c in COUNTER_IDS
                                if ("center", c) not in down]}

    # ---------- 客户端快捷方法 ----------
    def center_api(self, path, method="GET", body=None):
        return http_json(
            f"http://127.0.0.1:{self.center.port}{path}", method, body)

    def counter_api(self, counter_id, path, method="GET", body=None):
        return http_json(
            f"http://127.0.0.1:{self.counters[counter_id].port}{path}",
            method, body)

    def control(self, path, method="GET", body=None):
        return http_json(
            f"http://127.0.0.1:{self.center.port}{path}", method, body)
