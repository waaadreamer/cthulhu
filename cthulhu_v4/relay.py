"""受控 WebSocket 应用层中继：将开发机上的中心能力按白名单暴露给公网网页，与中心核心完全解耦。

设计边界：
- 公网侧（RelayServer）无业务库、不接触公司内网节点与模型，只提供静态页面与受鉴权的 /api/* 入口；
- 开发机侧（RelayClient）作为独立进程主动通过 WSS 连接公网侧，并在本机强制执行接口白名单、
  只读开关、响应体积上限与写操作审计，校验通过后才用本机 web-token 调用 http://127.0.0.1:<port>；
- 三套凭证完全独立：公网 web-token、WSS relay-token、开发机本机 web-token 互不相通；
- 不提供通用端口转发，也不暴露 /install.sh、远程命令执行、Canvas 脚本注入、部署或节点邀请接口。
"""
import asyncio
import gzip
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from .canvas import BOARD_CSP
from .monitor import Traffic
from .store import Store
from .transport import DEFLATE_CLIENT, DEFLATE_SERVER, cert_fingerprint
from .util import MAX_FRAME
from .web import CANVAS_CSP, CSP, MIME, STATIC, TEXT_MIME

RELAY_PROTOCOL = 1
MAX_REQUEST_BODY = 1024 * 1024
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # GET /api/file 单个 4MB 文件 base64 约 5.4MB，留出余量且远低于 MAX_FRAME
REQUEST_TIMEOUT = 30
LOCAL_TIMEOUT = 25
MAX_SERVER_INFLIGHT = 32
MAX_CLIENT_INFLIGHT = 16
PING_INTERVAL = 20
PING_TIMEOUT = 20

# 仅允许转发的请求头与响应头：绝不把浏览器 Authorization/Cookie/Origin 透传进开发机。
SAFE_REQ_HEADERS = ('If-None-Match',)
SAFE_RES_HEADERS = ('ETag', 'X-Canvas-Now', 'Cache-Control', 'Vary')

# Canvas ID 仅含安全字符：放行只读 GET 与 pause/resume/close 控制；
# 仍禁止新建/编辑（POST /api/canvas、POST /api/canvas/<id>）与 tick，因为它们可注入或触发节点脚本执行。
CANVAS_GET_RE = re.compile(r'^/api/canvas/[A-Za-z0-9_-]{1,128}(?:/data)?$')
CANVAS_CONTROL_POST_RE = re.compile(r'^/api/canvas/[A-Za-z0-9_-]{1,128}/(?:pause|resume|close)$')

# 默认放行除远程命令执行（/api/executions*）外的全部只读接口。
DEFAULT_GET_PATHS = frozenset({
    '/api/state',
    '/api/events',
    '/api/history',
    '/api/monitor',
    '/api/feishu/acl',
    '/api/file',
    '/api/deploy',
    '/api/canvas',
})

# 默认放行除远程命令执行与 Canvas 脚本写入外的全部业务写接口（含 invite、node 配置、agent 模型选型、deploy）。
DEFAULT_POST_PATHS = frozenset({
    '/api/chat',
    '/api/task',
    '/api/task/close',
    '/api/task/reopen',
    '/api/task/archive',
    '/api/answer',
    '/api/question/delegate',
    '/api/control',
    '/api/master',
    '/api/memory',
    '/api/settings',
    '/api/agent',
    '/api/node',
    '/api/node/models',
    '/api/node/update',
    '/api/invite',
    '/api/deploy',
    '/api/demo/escalate',
})


def _safe_api_path(path):
    """校验 API 路径形态，拦截百分号编码、空段或路径穿越等歧义写法。"""
    if not isinstance(path, str) or not path.startswith('/api/'):
        return False
    if any(ch in path for ch in ('?', '#', '\0', '\\', '%')):
        return False
    parts = path.split('/')
    if any(p in ('', '.', '..') for p in parts[1:]):
        return False
    return True


def _validate_loopback_center(center_url):
    """开发机侧只允许转发到本机回环的中心 HTTP，防止中继被误配成内网通用代理（SSRF）。"""
    parsed = urlsplit(center_url)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('RelayClient 必须连接本机回环 HTTP 中心，如 http://127.0.0.1:8767')
    return center_url.rstrip('/')


def _load_or_create_token(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    token = path.read_text().strip()
    if not token:
        raise ValueError(f'凭证文件为空：{path}')
    return token


def _read_token_file(path):
    token = Path(path).read_text().strip()
    if not token:
        raise ValueError(f'凭证文件为空：{path}')
    return token


class RelayPolicy:
    """开发机侧受控策略：决定哪些接口放行、是否只读、响应体大小上限以及可选的内容过滤钩子。

    为什么策略集中在开发机侧而不是只放公网侧：即使公网服务器被改配或误放行，
    开发机侧仍作为最后一道硬边界，只执行明确允许的接口并留存审计记录。
    """

    def __init__(self, *, get_paths=DEFAULT_GET_PATHS, post_paths=DEFAULT_POST_PATHS,
                 allow_canvas_get=True, allow_canvas_control=True, read_only=False,
                 max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES, response_filter=None):
        self.get_paths = frozenset(get_paths)
        self.post_paths = frozenset(post_paths)
        self.allow_canvas_get = allow_canvas_get
        self.allow_canvas_control = allow_canvas_control
        self.read_only = bool(read_only)
        self.max_response_bytes = int(max_response_bytes)
        if self.max_response_bytes <= 0:
            raise ValueError('max_response_bytes 必须大于零')
        self.response_filter = response_filter

    def check(self, method, path):
        """返回 (allowed, reason)。reason 在拒绝时直接返回给客户端。"""
        if not _safe_api_path(path):
            return False, f'非法接口路径：{path}'
        if method == 'GET':
            if path in self.get_paths:
                return True, None
            if self.allow_canvas_get and CANVAS_GET_RE.fullmatch(path):
                return True, None
            return False, f'受控中继未放行该只读接口：GET {path}'
        if method == 'POST':
            if self.read_only:
                return False, f'受控中继当前为只读模式，已拒绝：POST {path}'
            if path in self.post_paths:
                return True, None
            if self.allow_canvas_control and CANVAS_CONTROL_POST_RE.fullmatch(path):
                return True, None
            return False, f'受控中继未放行该接口：POST {path}'
        return False, f'不支持的请求方法：{method}'


class _Upstream:
    """公网侧持有的一条已握手开发机 WSS 连接及其在途请求表。"""

    def __init__(self, ws, name):
        self.ws, self.name = ws, name
        self.pending = {}   # id → Future
        self.closed = False

    def fail_all(self, reason):
        self.closed = True
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError(reason))
        self.pending.clear()


class RelayServer:
    """公网侧入口：本地托管静态前端，将通过鉴权的 /api/* 请求经 WSS 转发给已连接的开发机。"""

    def __init__(self, state_dir, *, port=8768, host='127.0.0.1', ws_host='127.0.0.1', ws_port=8771,
                 public_url=None, allowed_origins=(), web_token_file=None, relay_token_file=None,
                 tls_cert=None, tls_key=None, timeout=REQUEST_TIMEOUT, log=print):
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.web_token_path = Path(web_token_file).resolve() if web_token_file else self.state_dir / 'web-token'
        self.relay_token_path = Path(relay_token_file).resolve() if relay_token_file else self.state_dir / 'relay-token'
        self.web_token = _load_or_create_token(self.web_token_path)
        self.relay_token = _load_or_create_token(self.relay_token_path)
        if secrets.compare_digest(self.web_token, self.relay_token):
            raise ValueError('公网网页凭证与中继隧道凭证必须相互独立，不能共用同一个 token')
        self.host, self.port = host, port
        self.ws_host, self.ws_port = ws_host, ws_port
        self.public_url = public_url.rstrip('/') if public_url else None
        self.extra_origins = tuple(allowed_origins or ())
        self.tls_cert, self.tls_key = tls_cert, tls_key
        self.timeout = timeout
        self.log = log
        self.loop = None
        self.ws_server = None
        self.ws_actual_port = None
        self.http_server = None
        self.http_thread = None
        self.url = None
        self.allowed_origins = set()
        self.upstream = None
        self.next_id = 0
        self.inflight_gate = None
        # 公网中继自身按出站流量计费，因此 /api/monitor 直接采样本机网卡并落在独立小库 monitor.db，
        # 不转发去读开发机流量，也与中心业务库完全解耦。
        self.monitor_store = Store(self.state_dir / 'monitor.db')
        self.traffic = Traffic(self.monitor_store)
        self.monitor_task = None

    def _build_http(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                self.handle_request()

            def handle_request(self):
                url = urlsplit(self.path)
                # 静态资源先于 Origin 检查（原因同 web.py：浏览器加载 ES module 带 Origin），
                # 但明确屏蔽 /install.sh，避免公网中继暴露节点安装入口。
                if self.command == 'GET' and not url.path.startswith('/api/'):
                    if url.path == '/install.sh':
                        return self.respond(404, {'error': '受控中继不提供节点安装脚本'})
                    return self.static(url.path)
                origin = self.headers.get('Origin')
                if origin and origin not in relay.allowed_origins:
                    return self.respond(403, {'error': f'跨站请求被拒绝：{origin} 不在允许的来源里（--allowed-origin）'})
                token = self.headers.get('Authorization', '').removeprefix('Bearer ')
                if not secrets.compare_digest(token, relay.web_token):
                    return self.respond(401, {'error': '请填写访问凭证'})
                if not _safe_api_path(url.path):
                    return self.respond(403, {'error': f'非法接口路径：{url.path}'})
                if self.command == 'GET' and url.path == '/api/monitor':
                    # 监控面板展示公网中继本机流量，不经过开发机；开发机离线时也能查看计费流量。
                    future = asyncio.run_coroutine_threadsafe(relay.monitor_panels(), relay.loop)
                    try:
                        return self.respond(200, future.result(timeout=10))
                    except Exception as e:
                        return self.respond(500, {'error': f'读取本机监控失败：{e}'})
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if length < 0 or length > MAX_REQUEST_BODY:
                        raise ValueError('请求体过大')
                    body = json.loads(self.rfile.read(length)) if length else None
                except Exception as e:
                    return self.respond(400, {'error': str(e)})
                headers = {k: self.headers.get(k) for k in SAFE_REQ_HEADERS if self.headers.get(k) is not None}
                future = asyncio.run_coroutine_threadsafe(
                    relay.forward(self.command, url.path, url.query, headers, body), relay.loop)
                try:
                    reply = future.result(timeout=relay.timeout + 2)
                except asyncio.TimeoutError:
                    return self.respond(504, {'error': '开发机中继响应超时'})
                except ConnectionError as e:
                    return self.respond(503, {'error': str(e)})
                except Exception as e:
                    return self.respond(502, {'error': f'中继转发失败：{e}'})
                status = int(reply.get('status', 502))
                extra = {k: str(v) for k, v in (reply.get('headers') or {}).items() if k in SAFE_RES_HEADERS}
                if status == 304:
                    return self.respond(304, b'', extra_headers=extra)
                if 'json' in reply:
                    return self.respond(status, reply['json'], extra_headers=extra)
                text = reply.get('text', '')
                return self.respond(status, text.encode('utf-8'),
                                    content_type=reply.get('content_type') or 'text/plain; charset=utf-8',
                                    extra_headers=extra)

            def static(self, path):
                target = (STATIC / (path.lstrip('/') or 'index.html')).resolve()
                if not target.is_relative_to(STATIC) or not target.is_file():
                    target = STATIC / 'index.html'
                mime = MIME.get(target.suffix, 'application/octet-stream')
                self.respond(200, target.read_bytes(), mime + '; charset=utf-8' if mime.startswith(TEXT_MIME) else mime,
                             csp=BOARD_CSP if target.name == 'board-frame.html' else CANVAS_CSP if target.name == 'canvas.html' else CSP)

            def respond(self, status, value, content_type='application/json; charset=utf-8', csp=CSP, extra_headers=None):
                raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode('utf-8')
                gz = (status != 304 and len(raw) > 1024 and 'gzip' in self.headers.get('Accept-Encoding', '')
                      and content_type.startswith(('application/json', 'text/')))
                if gz:
                    raw = gzip.compress(raw, 6)
                extra = dict(extra_headers or {})
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                if gz:
                    self.send_header('Content-Encoding', 'gzip')
                self.send_header('Vary', extra.pop('Vary', 'Accept-Encoding'))
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Cache-Control', extra.pop('Cache-Control', 'no-store'))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', csp)
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                if status != 304 and raw:
                    try:
                        self.wfile.write(raw)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

        self.http_server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self.http_server.server_address[1]
        self.url = f'http://{self.host}:{self.port}'
        self.allowed_origins = {f'http://127.0.0.1:{self.port}', f'http://localhost:{self.port}'}
        if self.public_url:
            u = urlsplit(self.public_url)
            self.allowed_origins.add(f'{u.scheme}://{u.netloc}')
        self.allowed_origins.update(o.rstrip('/') for o in self.extra_origins)

    async def _handle_ws(self, ws):
        up = None
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if hello.get('protocol') != RELAY_PROTOCOL:
                await ws.send(json.dumps({'error': f'中继协议版本不一致：服务端 {RELAY_PROTOCOL}'}))
                return
            if not secrets.compare_digest(str(hello.get('token', '')), self.relay_token):
                await ws.send(json.dumps({'error': '中继凭证无效'}))
                return
            name = str(hello.get('client') or 'dev-center')[:64]
            up = _Upstream(ws, name)
            old = self.upstream
            # 单开发机中继：NAT 半开断线后开发机会比服务端 ping 超时更早重连。
            # 验权通过的新连接直接顶替旧连接并快速失败旧在途请求，避免重连被僵尸连接挡住几十秒。
            self.upstream = up
            if old is not None:
                old.fail_all('开发机中继已重新连接，旧连接失效')
                await old.ws.close(code=1012, reason='replaced by newer connection')
            await ws.send(json.dumps({'ok': True, 'protocol': RELAY_PROTOCOL}))
            self.log(f'受控中继客户端已连接：{name}', flush=True)
            async for raw in ws:
                msg = json.loads(raw)
                fut = up.pending.pop(msg.get('id'), None)
                if fut and not fut.done():
                    fut.set_result(msg)
        except (ConnectionClosed, asyncio.TimeoutError, json.JSONDecodeError):
            pass
        finally:
            if up is not None:
                if self.upstream is up:
                    self.upstream = None
                    self.log(f'受控中继客户端已断开：{up.name}', flush=True)
                up.fail_all('开发机中继连接中断')

    async def forward(self, method, path, query, headers, body):
        up = self.upstream
        if up is None or up.closed:
            raise ConnectionError('开发机中继未连接')
        async with self.inflight_gate:
            up = self.upstream
            if up is None or up.closed:
                raise ConnectionError('开发机中继未连接')
            self.next_id += 1
            rid = self.next_id
            fut = asyncio.get_running_loop().create_future()
            up.pending[rid] = fut
            frame = {'id': rid, 'method': method, 'path': path, 'query': query, 'headers': headers, 'body': body}
            try:
                async with asyncio.timeout(self.timeout):
                    await up.ws.send(json.dumps(frame, ensure_ascii=False))
                    return await fut
            except asyncio.TimeoutError as e:
                raise asyncio.TimeoutError('开发机中继响应超时') from e
            except (OSError, ConnectionClosed) as e:
                up.fail_all('开发机中继连接中断')
                raise ConnectionError('开发机中继连接中断') from e
            finally:
                up.pending.pop(rid, None)

    def ws_url(self):
        scheme = 'wss' if self.tls_cert else 'ws'
        return f'{scheme}://{self.ws_host}:{self.ws_actual_port}'

    async def monitor_panels(self):
        return {'traffic': self.traffic.summary()}

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.inflight_gate = asyncio.Semaphore(MAX_SERVER_INFLIGHT)
        self.monitor_task = asyncio.create_task(self.traffic.run())
        tls = None
        if self.tls_cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(self.tls_cert, self.tls_key)
        self.ws_server = await serve(
            self._handle_ws, self.ws_host, self.ws_port, ssl=tls, max_size=MAX_FRAME,
            origins=None, compression=None, extensions=[DEFLATE_SERVER()],
            ping_interval=PING_INTERVAL, ping_timeout=PING_TIMEOUT)
        self.ws_actual_port = self.ws_server.sockets[0].getsockname()[1]
        self._build_http()
        self.http_thread = threading.Thread(target=self.http_server.serve_forever, daemon=True)
        self.http_thread.start()

    async def stop(self):
        if self.monitor_task is not None:
            self.monitor_task.cancel()
            await asyncio.gather(self.monitor_task, return_exceptions=True)
            self.monitor_task = None
        if self.upstream is not None:
            up, self.upstream = self.upstream, None
            up.fail_all('公网中继服务正在停止')
            await up.ws.close()
        if self.ws_server is not None:
            self.ws_server.close()
            await self.ws_server.wait_closed()
        if self.http_server is not None:
            await asyncio.to_thread(self.http_server.shutdown)
            await asyncio.to_thread(self.http_server.server_close)
        if self.monitor_store is not None:
            self.monitor_store.close()
            self.monitor_store = None


class RelayClient:
    """开发机侧受控客户端：主动连接公网 RelayServer，按策略过滤后调用本机中心 HTTP。"""

    def __init__(self, relay_url, relay_token, center_url, center_token, *,
                 policy=None, pin=None, name=None, audit_log=None, local_timeout=LOCAL_TIMEOUT,
                 reconnect_base=1.0, reconnect_max=15.0, log=print):
        self.relay_url = relay_url
        self.relay_token = relay_token
        self.center_url = _validate_loopback_center(center_url)
        self.center_token = center_token
        self.policy = policy or RelayPolicy()
        self.pin = pin
        self.name = name or socket.gethostname()
        self.audit_log = Path(audit_log).resolve() if audit_log else None
        self.local_timeout = local_timeout
        self.reconnect_base = reconnect_base
        self.reconnect_max = reconnect_max
        self.log = log
        # 绕过环境中的 HTTP_PROXY/ALL_PROXY：本机回环调用绝不能被外发到代理。
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.connected_event = asyncio.Event()
        self._stop = asyncio.Event()
        self._ws = None
        self._audit_lock = threading.Lock()

    def _ssl_context(self):
        if not self.relay_url.startswith('wss:'):
            return None
        if not self.pin:
            return ssl.create_default_context()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _check_pin(self, ws):
        if not self.pin:
            return
        obj = ws.transport.get_extra_info('ssl_object')
        der = obj and obj.getpeercert(binary_form=True)
        if not der or cert_fingerprint(der) != self.pin.lower():
            raise PermissionError('公网中继证书指纹不匹配，拒绝发送凭证')

    def _audit(self, method, path, allowed, status, elapsed_ms, reason=None):
        """记录所有写操作与被拒绝请求，不记录任何 token 或正文敏感内容。"""
        if not self.audit_log:
            return
        if allowed and method == 'GET':
            return
        record = {'ts': round(time.time(), 3), 'client': self.name, 'method': method, 'path': path,
                  'allowed': allowed, 'status': status, 'ms': round(elapsed_ms, 1)}
        if reason:
            record['reason'] = reason
        self.audit_log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(record, ensure_ascii=False) + '\n'
        with self._audit_lock:
            with self.audit_log.open('a', encoding='utf-8') as f:
                f.write(line)

    def _call_local(self, method, path, query, headers, body):
        url = self.center_url + path + ('?' + query if query else '')
        req_headers = {'Authorization': 'Bearer ' + self.center_token}
        for k in SAFE_REQ_HEADERS:
            if k in headers and headers[k] is not None:
                req_headers[k] = str(headers[k])
        data = None
        if method == 'POST':
            req_headers['Content-Type'] = 'application/json'
            data = json.dumps({} if body is None else body, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        try:
            response = self.opener.open(req, timeout=self.local_timeout)
        except urllib.error.HTTPError as err:
            response = err
        with response:
            status = response.status
            res_headers = {k: response.headers.get(k) for k in SAFE_RES_HEADERS if response.headers.get(k) is not None}
            content_type = response.headers.get('Content-Type') or 'application/json; charset=utf-8'
            if status == 304:
                return {'status': 304, 'headers': res_headers}
            raw = response.read(self.policy.max_response_bytes + 1)
        if len(raw) > self.policy.max_response_bytes:
            return {'status': 502, 'headers': {}, 'json': {'error': f'中心响应超过受控中继上限（{self.policy.max_response_bytes} 字节）'}}
        if status == 401:
            # 不能把开发机本地 token 失效原样透成 401，否则公网浏览器会误以为自己的登录凭证失效。
            return {'status': 502, 'headers': {}, 'json': {'error': '开发机中继的本地中心凭证无效'}}
        if content_type.startswith('application/json'):
            parsed = json.loads(raw.decode('utf-8')) if raw else {}
            if self.policy.response_filter:
                parsed = self.policy.response_filter(method, path, status, parsed)
            return {'status': status, 'headers': res_headers, 'json': parsed}
        return {'status': status, 'headers': res_headers, 'content_type': content_type,
                'text': raw.decode('utf-8', errors='replace')}

    async def handle_frame(self, msg):
        started = time.monotonic()
        rid = msg.get('id')
        method = str(msg.get('method', '')).upper()
        path = str(msg.get('path', ''))
        query = str(msg.get('query', '') or '')
        headers = msg.get('headers') if isinstance(msg.get('headers'), dict) else {}
        body = msg.get('body')
        allowed, reason = self.policy.check(method, path)
        if not allowed:
            self._audit(method, path, False, 403, (time.monotonic() - started) * 1000, reason=reason)
            return {'id': rid, 'status': 403, 'headers': {}, 'json': {'error': reason}}
        try:
            reply = await asyncio.to_thread(self._call_local, method, path, query, headers, body)
        except Exception as e:
            reply = {'status': 502, 'headers': {}, 'json': {'error': f'无法连接本机中心：{e}'}}
        self._audit(method, path, True, reply.get('status', 502), (time.monotonic() - started) * 1000)
        reply['id'] = rid
        return reply

    async def _run_once(self):
        opts = {'ssl': self._ssl_context()} if self.relay_url.startswith('wss:') else {}
        ws = await connect(
            self.relay_url, max_size=MAX_FRAME, open_timeout=10, close_timeout=2,
            proxy=None, compression=None, extensions=[DEFLATE_CLIENT()],
            ping_interval=PING_INTERVAL, ping_timeout=PING_TIMEOUT, **opts)
        self._ws = ws
        inflight = set()
        gate = asyncio.Semaphore(MAX_CLIENT_INFLIGHT)
        try:
            self._check_pin(ws)
            await ws.send(json.dumps({'protocol': RELAY_PROTOCOL, 'token': self.relay_token, 'client': self.name}))
            reply = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if 'error' in reply:
                raise PermissionError(reply['error'])
            self.connected_event.set()
            self.log(f'受控中继已连接公网：{self.relay_url} → {self.center_url}'
                     + ('（只读）' if self.policy.read_only else ''), flush=True)

            async def dispatch(msg):
                async with gate:
                    res = await self.handle_frame(msg)
                    try:
                        await ws.send(json.dumps(res, ensure_ascii=False))
                    except ConnectionClosed:
                        pass

            async for raw in ws:
                msg = json.loads(raw)
                task = asyncio.create_task(dispatch(msg))
                inflight.add(task)
                task.add_done_callback(inflight.discard)
        finally:
            self.connected_event.clear()
            if self._ws is ws:
                self._ws = None
            for task in list(inflight):
                task.cancel()
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
            await ws.close()

    async def run(self):
        delay = self.reconnect_base
        last_error = None
        while not self._stop.is_set():
            try:
                await self._run_once()
                delay = self.reconnect_base
                last_error = None
            except PermissionError as e:
                # 凭证或证书指纹错误不会靠重连自愈，直接退出让运维/systemd 暴露明确失败。
                raise RuntimeError(f'受控中继鉴权失败：{e}') from e
            except (OSError, asyncio.TimeoutError, InvalidHandshake, InvalidURI, ConnectionClosed, json.JSONDecodeError) as e:
                text = str(e) or type(e).__name__
                if text != last_error:
                    self.log(f'受控中继连接中断，{delay:.0f} 秒后重连：{text}', flush=True)
                    last_error = text
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(delay * 2, self.reconnect_max)

    async def stop(self):
        self._stop.set()
        ws = self._ws
        if ws is not None:
            await ws.close()


async def run_relay_server(args):
    from .cli import lock_dir, until_signal
    os.umask(0o077)
    state = Path(args.state).resolve()
    lock = lock_dir(state, 'relay-server.lock')
    try:
        server = RelayServer(
            state, port=args.port, host=args.host, ws_host=args.ws_host, ws_port=args.ws_port,
            public_url=args.public_url, allowed_origins=args.allowed_origin,
            web_token_file=args.web_token_file, relay_token_file=args.relay_token_file,
            tls_cert=args.tls_cert, tls_key=args.tls_key)
    except ValueError as e:
        lock.close()
        raise SystemExit(str(e))
    await server.start()
    print(f'Cthulhu 受控中继服务端已启动\n'
          f'  网页入口：{server.public_url or server.url}\n'
          f'  网页凭证：{server.web_token_path}\n'
          f'  中继隧道：{server.ws_url()}\n'
          f'  隧道凭证：{server.relay_token_path}', flush=True)
    try:
        await until_signal()
    finally:
        await server.stop()
        lock.close()


async def run_relay_client(args):
    from .cli import until_signal
    os.umask(0o077)
    try:
        relay_token = _read_token_file(args.relay_token_file)
        center_token = _read_token_file(args.token_file)
        policy = RelayPolicy(read_only=args.read_only, max_response_bytes=args.max_response_bytes)
        client = RelayClient(
            args.relay, relay_token, args.center, center_token, policy=policy,
            pin=args.pin, name=args.name, audit_log=args.audit_log)
    except (OSError, ValueError) as e:
        raise SystemExit(str(e))
    runner = asyncio.create_task(client.run())
    stopper = asyncio.create_task(until_signal())
    try:
        done, _ = await asyncio.wait([runner, stopper], return_when=asyncio.FIRST_COMPLETED)
        if runner in done:
            runner.result()
    finally:
        await client.stop()
        runner.cancel()
        stopper.cancel()
        await asyncio.gather(runner, stopper, return_exceptions=True)
