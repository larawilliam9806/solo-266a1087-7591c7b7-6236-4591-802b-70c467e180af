"""仅用于【本地无 Flask 环境】时运行 app/main.py 的最小 Flask 兼容垫片。

生产容器使用真实 Flask（见 requirements.txt / Dockerfile），本文件不参与容器运行。
实现了 main.py 实际用到的接口：Flask、路由装饰器、request、jsonify、
render_template（变量/for/if/tojson）、abort、send_file、Response。
"""
import json as _json
import mimetypes
import re
import threading
import urllib.parse
from pathlib import Path
from wsgiref.util import FileWrapper

STATIC_DIR = Path(__file__).resolve().parent / "static"

_TOKEN = re.compile(r"(\{\{.*?\}\}|\{%.*?%\})", re.S)
_SAFE_BUILTINS = {
    "len": len, "str": str, "int": int, "float": float,
    "min": min, "max": max, "sorted": sorted, "enumerate": enumerate,
    "zip": zip, "range": range, "True": True, "False": False, "None": None,
}


class _AttrDict(dict):
    """支持属性访问的 dict，模拟 Jinja2 中 d.name 等价 d['name'] 的行为。"""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _wrap(value):
    if isinstance(value, dict) and not isinstance(value, _AttrDict):
        wrapped = _AttrDict(value)
        for k, v in list(wrapped.items()):
            wrapped[k] = _wrap(v)
        return wrapped
    if isinstance(value, list):
        return [_wrap(v) for v in value]
    return value


class _Request:
    def __init__(self, environ):
        self.environ = environ
        self.method = environ.get("REQUEST_METHOD", "GET")
        self.args = {
            k: v[0]
            for k, v in urllib.parse.parse_qs(
                environ.get("QUERY_STRING", "")
            ).items()
        }
        self._json = None
        self._body_loaded = False

    def get_json(self, silent=False):
        if not self._body_loaded:
            try:
                length = int(self.environ.get("CONTENT_LENGTH") or 0)
                raw = self.environ["wsgi.input"].read(length) if length else b""
                self._json = _json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                if silent:
                    self._json = None
                else:
                    raise
            self._body_loaded = True
        return self._json


class _RequestProxy:
    """模拟 flask.request：属性访问转发到当前线程的请求对象。"""

    def __getattr__(self, name):
        return getattr(_state.current, name)


_state = threading.local()
_state.current = _Request({})
request = _RequestProxy()


class Response:
    def __init__(self, body="", status=200, headers=None, mimetype="text/html"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.body = body
        self.status_code = status
        self.headers = {"Content-Type": f"{mimetype}; charset=utf-8"}
        if headers:
            self.headers.update(headers)


def jsonify(payload):
    return Response(_json.dumps(payload, ensure_ascii=False),
                    mimetype="application/json")


class _Abort(Exception):
    def __init__(self, code, description=""):
        super().__init__(description)
        self.code = code
        self.description = description


def abort(code, description=""):
    raise _Abort(code, description)


def _eval(expr, ctx):
    return eval(expr, {"__builtins__": _SAFE_BUILTINS}, dict(ctx))


def _render_pieces(pieces, ctx):
    """递归渲染 {% for %}/{% if %} 块与 {{ }} 表达式。"""
    out = []
    i = 0
    while i < len(pieces):
        piece = pieces[i]
        if not piece:
            i += 1
            continue
        if piece.startswith("{{"):
            expr = piece[2:-2].strip()
            if "|tojson" in expr:
                val = _eval(expr.replace("|tojson", ""), ctx)
                out.append(_json.dumps(val, ensure_ascii=False))
            else:
                val = _eval(expr, ctx)
                out.append("" if val is None else str(val))
        elif piece.startswith("{%"):
            stmt = piece[2:-2].strip()
            if stmt.startswith("for "):
                m = re.match(r"for\s+(.+?)\s+in\s+(.+?)\s*$", stmt)
                var, iter_expr = m.group(1), m.group(2)
                depth, j = 1, i + 1
                while j < len(pieces):
                    if pieces[j].startswith("{%"):
                        s = pieces[j][2:-2].strip()
                        if s.startswith("for "):
                            depth += 1
                        elif s == "endfor":
                            depth -= 1
                            if depth == 0:
                                break
                    j += 1
                inner = pieces[i + 1:j]
                for item in _eval(iter_expr, ctx):
                    sub_ctx = dict(ctx)
                    if "," in var:
                        sub_ctx.update(dict(zip(
                            [v.strip() for v in var.split(",")], item)))
                    else:
                        sub_ctx[var.strip()] = item
                    out.extend(_render_pieces(inner, sub_ctx))
                i = j
            elif stmt.startswith("if "):
                cond = stmt[3:]
                depth, j, else_idx = 1, i + 1, None
                while j < len(pieces):
                    if pieces[j].startswith("{%"):
                        s = pieces[j][2:-2].strip()
                        if s.startswith("if "):
                            depth += 1
                        elif s == "else" and depth == 1:
                            else_idx = j
                        elif s == "endif":
                            depth -= 1
                            if depth == 0:
                                break
                    j += 1
                truthy = _eval(cond, ctx)
                block = pieces[i + 1:(else_idx or j)] if truthy else (
                    pieces[else_idx + 1:j] if else_idx else [])
                out.extend(_render_pieces(block, dict(ctx)))
                i = j
        else:
            out.append(piece)
        i += 1
    return out


def render_template(name, **ctx):
    path = Path(__file__).resolve().parent / "templates" / name
    source = path.read_text(encoding="utf-8")
    return "".join(_render_pieces(_TOKEN.split(source), _wrap(ctx)))


def send_file(path, mimetype="application/octet-stream", conditional=False):
    p = Path(path)
    data = p.read_bytes() if p.exists() else b""
    return Response(data, mimetype=mimetype)


class Flask:
    def __init__(self, name):
        self.name = name
        self.routes = []
    def _route(self, rule, methods):
        regex = re.compile("^" + re.sub(r"<(?:\w+:)?(\w+)>",
                                        r"(?P<\1>[^/]+)", rule) + "$")

        def deco(func):
            for method in methods:
                self.routes.append((method, regex, func))
            return func
        return deco

    def get(self, rule):
        return self._route(rule, ["GET"])

    def post(self, rule):
        return self._route(rule, ["POST"])

    def run(self, host="0.0.0.0", port=8000):
        from socketserver import ThreadingMixIn
        from wsgiref.simple_server import WSGIServer, WSGIRequestHandler

        class _Server(ThreadingMixIn, WSGIServer):
            daemon_threads = True

        httpd = _Server((host, port), WSGIRequestHandler)
        httpd.set_app(self.wsgi_app)
        print(f"[flask-shim] 本地测试服务 http://{host}:{port}", flush=True)
        httpd.serve_forever()

    def wsgi_app(self, environ, start_response):
        _state.current = _Request(environ)
        path = environ.get("PATH_INFO", "/")
        method = environ.get("REQUEST_METHOD", "GET")
        try:
            if method == "GET" and path.startswith("/static/"):
                return self._serve_static(path[len("/static/"):],
                                          start_response)
            for m, regex, func in self.routes:
                if m != method:
                    continue
                match = regex.match(path)
                if match:
                    resp = func(**match.groupdict())
                    if isinstance(resp, str):
                        resp = Response(resp, mimetype="text/html")
                    return self._respond(resp, start_response)
            return self._respond(
                Response("not found", 404, mimetype="text/plain"),
                start_response)
        except _Abort as exc:
            return self._respond(
                Response(_json.dumps({"description": exc.description},
                                     ensure_ascii=False),
                         exc.code, mimetype="application/json"),
                start_response)
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            return self._respond(
                Response(repr(exc), 500, mimetype="text/plain"),
                start_response)

    @staticmethod
    def _serve_static(rel, start_response):
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR not in target.parents and target != STATIC_DIR:
            return Flask._respond(
                Response("forbidden", 403, mimetype="text/plain"),
                start_response)
        if not target.is_file():
            return Flask._respond(
                Response("not found", 404, mimetype="text/plain"),
                start_response)
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        return Flask._respond(
            Response(target.read_bytes(), 200, mimetype=ctype),
            start_response)

    @staticmethod
    def _respond(resp, start_response):
        status_text = {
            200: "200 OK", 201: "201 Created", 400: "400 Bad Request",
            404: "404 Not Found", 500: "500 Internal Server Error",
        }.get(resp.status_code, str(resp.status_code))
        start_response(status_text, list(resp.headers.items()))
        if isinstance(resp.body, (bytes, bytearray)):
            return [resp.body]
        return FileWrapper(resp.body)
