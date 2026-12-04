"""本机 HTTP 传输与断联模拟。

LinkStatus 是全局链路注册表：center -> 柜台的链路被置为 down 时，
该方向的调用立即失败（不产生任何网络请求），等价于分区。柜台本地
操作不经过该链路，因此断联期间仍可按既有凭据独立落账。
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


class ApiError(Exception):
    def __init__(self, status, code, message, extra=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    def body(self):
        d = {"error": {"code": self.code, "message": self.message}}
        d["error"].update(self.extra)
        return d


class LinkDown(Exception):
    pass


class LinkStatus:
    def __init__(self):
        self._lock = threading.RLock()
        # 被置 down 的有向链路集合，元素 (src_node, dst_node)
        self._down = set()

    def set_down(self, src, dst):
        with self._lock:
            self._down.add((src, dst))

    def set_up(self, src, dst):
        with self._lock:
            self._down.discard((src, dst))

    def is_up(self, src, dst):
        with self._lock:
            return (src, dst) not in self._down

    def snapshot(self):
        with self._lock:
            return sorted(self._down)


def http_json(url, method="GET", body=None, timeout=5):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"error": {"code": "BAD_GATEWAY", "message": raw}}
        return e.code, payload
    except (URLError, TimeoutError, OSError) as e:
        raise LinkDown(str(e))


class Handler(BaseHTTPRequestHandler):
    node = None  # 由 make_server 注入

    def log_message(self, *args):
        pass

    def _send(self, status, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        try:
            payload = None
            if method == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                else:
                    payload = {}
            status, out = self.node.handle(method, self.path, payload or {})
            self._send(status, out)
        except ApiError as e:
            self._send(e.status, e.body())
        except Exception as e:  # 兜底，避免连接悬挂
            self._send(500, {"error": {"code": "INTERNAL", "message": str(e)}})


def make_server(node, port):
    handler = type("BoundHandler", (Handler,), {"node": node})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    t = threading.Thread(target=httpd.serve_forever, name=f"http-{node.node_id}",
                         daemon=True)
    t.start()
    return httpd


def call(links, src, dst_node, port, path, method="GET", body=None):
    """节点间调用；链路 down 或连接失败统一抛 LinkDown。"""
    if not links.is_up(src, dst_node.node_id):
        raise LinkDown(f"link {src}->{dst_node.node_id} is down")
    return http_json(f"http://127.0.0.1:{port}{path}", method, body)
