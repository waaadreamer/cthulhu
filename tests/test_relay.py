"""受控 WebSocket 应用层中继测试：鉴权隔离、白名单、防绕过、增量/304 透传、离线与重连。"""
import asyncio
import base64
import gzip
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from cthulhu_v4.app import App
from cthulhu_v4.relay import RelayClient, RelayPolicy, RelayServer


class RelayPolicyTests(unittest.TestCase):
    def test_default_policy_allow_and_deny(self):
        policy = RelayPolicy()
        allowed = [
            ('GET', '/api/state'),
            ('GET', '/api/events'),
            ('GET', '/api/history'),
            ('GET', '/api/monitor'),
            ('GET', '/api/feishu/acl'),
            ('GET', '/api/file'),
            ('GET', '/api/deploy'),
            ('GET', '/api/canvas'),
            ('GET', '/api/canvas/canvas_1234abcd'),
            ('GET', '/api/canvas/canvas_1234abcd/data'),
            ('POST', '/api/chat'),
            ('POST', '/api/task'),
            ('POST', '/api/task/close'),
            ('POST', '/api/task/reopen'),
            ('POST', '/api/task/archive'),
            ('POST', '/api/answer'),
            ('POST', '/api/question/delegate'),
            ('POST', '/api/control'),
            ('POST', '/api/master'),
            ('POST', '/api/memory'),
            ('POST', '/api/settings'),
            ('POST', '/api/agent'),
            ('POST', '/api/node'),
            ('POST', '/api/node/models'),
            ('POST', '/api/node/update'),
            ('POST', '/api/invite'),
            ('POST', '/api/deploy'),
            ('POST', '/api/demo/escalate'),
            ('POST', '/api/canvas/canvas_1234abcd/pause'),
            ('POST', '/api/canvas/canvas_1234abcd/resume'),
            ('POST', '/api/canvas/canvas_1234abcd/close'),
        ]
        for method, path in allowed:
            ok, reason = policy.check(method, path)
            self.assertTrue(ok, f'应当放行 {method} {path}，却被拒绝：{reason}')

        denied = [
            ('GET', '/api/executions'),
            ('POST', '/api/executions'),
            ('POST', '/api/executions/cancel'),
            ('POST', '/api/canvas'),
            ('POST', '/api/canvas/canvas_1234abcd'),
            ('POST', '/api/canvas/tick'),
            ('POST', '/api/canvas/canvas_1234abcd/unknown'),
            ('GET', '/api/canvas/canvas_1234abcd/extra'),
            ('GET', '/api/canvas/../deploy'),
            ('GET', '/api/%64eploy'),
            ('GET', '/api//state'),
            ('DELETE', '/api/state'),
            ('GET', '/install.sh'),
        ]
        for method, path in denied:
            ok, _ = policy.check(method, path)
            self.assertFalse(ok, f'应当拒绝 {method} {path}')

    def test_read_only_policy_blocks_all_posts(self):
        policy = RelayPolicy(read_only=True)
        self.assertTrue(policy.check('GET', '/api/state')[0])
        self.assertTrue(policy.check('GET', '/api/file')[0])
        for path in ('/api/chat', '/api/agent', '/api/task'):
            ok, reason = policy.check('POST', path)
            self.assertFalse(ok)
            self.assertIn('只读', reason)

    def test_client_rejects_non_loopback_center(self):
        for bad in ('http://10.0.0.1:8767', 'https://127.0.0.1:8767', 'http://127.0.0.1:8767?x=1'):
            with self.assertRaises(ValueError):
                RelayClient('ws://127.0.0.1:1', 'rtok', bad, 'ctok')


class RelayEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.center_dir = base / 'center'
        self.relay_dir = base / 'relay'
        self.audit_path = base / 'audit.jsonl'
        self.sample_file = base / 'report.txt'
        self.sample_file.write_text('hello-from-dev-machine', encoding='utf-8')

        self.app = App(self.center_dir, port=0, ws_port=0)
        await self.app.start()
        self.app.node.discover_models = False
        self.app.deployer.check = lambda: {}
        self.app.deployer.available = {}
        # 等 local 节点首次同步上线，避免 /api/file 读 local 时因尚未注册 features 失败。
        for _ in range(50):
            n = self.app.center.store.find('node', 'local')
            if n and 'files' in (n.get('features') or []):
                break
            await asyncio.sleep(0.05)

        self.server = RelayServer(
            self.relay_dir, port=0, ws_port=0,
            public_url='https://relay.test:8001/v4',
            allowed_origins=['https://alias.test:8001/'],
            log=lambda *a, **k: None)
        await self.server.start()

        self.client = RelayClient(
            self.server.ws_url(), self.server.relay_token,
            self.app.web.url, self.app.web.token,
            name='dev-box', audit_log=self.audit_path,
            reconnect_base=0.05, reconnect_max=0.2,
            log=lambda *a, **k: None)
        self.client_task = asyncio.create_task(self.client.run())
        await asyncio.wait_for(self.client.connected_event.wait(), 5)

    async def asyncTearDown(self):
        await self._stop_client()
        await self.server.stop()
        await self.app.stop()
        self.tmp.cleanup()

    async def _stop_client(self):
        if self.client is not None:
            await self.client.stop()
            self.client_task.cancel()
            await asyncio.gather(self.client_task, return_exceptions=True)
            self.client = None

    async def req(self, path, *, body=None, token=None, origin=None, headers=None, method=None):
        def _send():
            hdrs = dict(headers or {})
            tok = self.server.web_token if token is None else token
            if tok:
                hdrs['Authorization'] = 'Bearer ' + tok
            if origin is not None:
                hdrs['Origin'] = origin
            data = None
            m = method or ('POST' if body is not None else 'GET')
            if body is not None:
                hdrs['Content-Type'] = 'application/json'
                data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            request = urllib.request.Request(self.server.url + path, data=data, method=m, headers=hdrs)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                resp = opener.open(request, timeout=10)
            except urllib.error.HTTPError as err:
                resp = err
            with resp:
                return resp.status, resp.headers, resp.read()
        return await asyncio.to_thread(_send)

    async def test_static_origin_and_three_token_isolation(self):
        status, _, raw = await self.req('/', token='', origin='https://evil.example')
        self.assertEqual(status, 200)
        self.assertIn(b'<html', raw)
        status, _, js = await self.req('/js/app.js', token='', origin='https://evil.example')
        self.assertEqual(status, 200)
        self.assertIn(b'import', js)
        # /install.sh 必须被公网中继屏蔽，且静态目录不能穿越。
        status, _, _ = await self.req('/install.sh', token='')
        self.assertEqual(status, 404)
        status, _, escaped = await self.req('/../requirements.txt', token='')
        self.assertEqual(status, 200)
        self.assertNotIn(b'websockets', escaped)

        # 来源校验与三套凭证隔离：开发机本地 web-token 和隧道 relay-token 都不能当作公网浏览器凭证使用。
        self.assertEqual((await self.req('/api/state', origin='https://evil.example'))[0], 403)
        self.assertEqual((await self.req('/api/state', token=''))[0], 401)
        self.assertEqual((await self.req('/api/state', token=self.app.web.token))[0], 401)
        self.assertEqual((await self.req('/api/state', token=self.server.relay_token))[0], 401)

        status, _, body = await self.req('/api/state', origin='https://alias.test:8001')
        self.assertEqual(status, 200)
        self.assertIn('agents', json.loads(body))

    async def test_allowed_state_chat_agent_file_and_canvas_304(self):
        # 1. /api/state 增量快照
        status, _, raw = await self.req('/api/state')
        self.assertEqual(status, 200)
        snap = json.loads(raw)
        status, _, same = await self.req('/api/state?etag=' + snap['etag'])
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(same)['unchanged'])

        # 2. POST /api/chat、POST /api/agent、POST /api/invite 与 POST /api/node
        status, _, _ = await self.req('/api/chat', body={'text': 'hello relay'})
        self.assertEqual(status, 200)
        status, _, updated = await self.req('/api/agent', body={'agent': 'master', 'backend': 'demo', 'model': 'demo-v2'})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(updated)['model'], 'demo-v2')
        self.app.galaxy_url = f'ws://127.0.0.1:{self.app.ws_actual_port}'
        status, _, inv = await self.req('/api/invite', body={'name': 'gpu1'})
        self.assertEqual(status, 200)
        self.assertIn('blob', json.loads(inv))
        status, _, node_cfg = await self.req('/api/node', body={'node': 'local', 'max_turns': 6})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(node_cfg)['max_turns'], 6)

        # 3. GET /api/file 正常读文件，且仍受 center 状态目录保护（不能读出 web-token）。
        ref = urllib.parse.quote(f'local::{self.sample_file}', safe='')
        status, _, body = await self.req('/api/file?ref=' + ref)
        self.assertEqual(status, 200)
        file_obj = json.loads(body)
        self.assertEqual(base64.b64decode(file_obj['content']).decode('utf-8'), 'hello-from-dev-machine')
        secret_ref = urllib.parse.quote(f'local::{self.center_dir / "web-token"}', safe='')
        status, _, body = await self.req('/api/file?ref=' + secret_ref)
        self.assertEqual(status, 400)
        self.assertIn('凭证', json.loads(body)['error'])

        # 4. GET /api/canvas* 保留 ETag / 304 / X-Canvas-Now / gzip
        board = self.app.center.canvases.create(dict(
            name='relay-board', node_id='local', cwd=self.tmp.name,
            script='printf ok', html_template='<h1>' + ('x' * 1500) + '</h1>', interval=60, timeout=2, task_ids=[]))
        status, hdrs, raw = await self.req('/api/canvas', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(status, 200)
        tag = hdrs['ETag']
        self.assertIn('private', hdrs['Cache-Control'])
        self.assertIn('Authorization', hdrs['Vary'])
        status, hdrs304, body304 = await self.req('/api/canvas', headers={'If-None-Match': tag})
        self.assertEqual((status, body304), (304, b''))
        self.assertEqual(hdrs304['ETag'], tag)
        self.assertGreater(float(hdrs304['X-Canvas-Now']), float(hdrs['X-Canvas-Now']))
        status, hdrs_detail, raw_detail = await self.req(
            '/api/canvas/' + board['id'] + '?view=config', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(status, 200)
        self.assertEqual(hdrs_detail['Content-Encoding'], 'gzip')
        self.assertEqual(json.loads(gzip.decompress(raw_detail))['id'], board['id'])

    async def test_blocked_high_risk_endpoints_and_audit_log(self):
        board = self.app.center.canvases.create(dict(
            name='existing', node_id='local', cwd=self.tmp.name,
            script='printf ok', html_template='<h1>ok</h1>', interval=60, timeout=2, task_ids=[]))
        before_canvases = len(self.app.center.store.all('canvas'))
        before_execs = len(self.app.center.store.all('execution'))

        blocked_cases = [
            ('POST', '/api/executions', {'node_id': 'local', 'cwd': self.tmp.name, 'script': 'echo pwn'}),
            ('GET', '/api/executions', None),
            ('POST', '/api/executions/cancel', {'id': 'exec_1'}),
            ('POST', '/api/canvas', {'name': 'pwn', 'node_id': 'local', 'cwd': self.tmp.name,
                                     'script': 'echo pwn', 'html_template': '<h1>x</h1>', 'interval': 60, 'timeout': 2}),
            ('POST', '/api/canvas/' + board['id'], {'revision': board['revision'], 'script': 'echo pwn'}),
            ('POST', '/api/canvas/tick', {'worker': 'fake'}),
        ]
        for method, path, body in blocked_cases:
            status, _, raw = await self.req(path, body=body, method=method)
            self.assertEqual(status, 403, f'{method} {path} 应当返回 403，实际 {status} {raw}')

        # Canvas 暂停/恢复不注入脚本，允许通过中继控制
        self.assertEqual((await self.req('/api/canvas/' + board['id'] + '/pause', body={}))[0], 200)
        self.assertEqual((await self.req('/api/canvas/' + board['id'] + '/resume', body={}))[0], 200)

        # 中心侧零远程执行/脚本注入副作用
        self.assertEqual(len(self.app.center.store.all('canvas')), before_canvases)
        self.assertEqual(len(self.app.center.store.all('execution')), before_execs)

        # 审计日志记录了拒绝记录与 POST 控制记录，且不包含任何 token
        text = self.audit_path.read_text(encoding='utf-8')
        entries = [json.loads(line) for line in text.splitlines()]
        denied_entries = [e for e in entries if not e['allowed']]
        self.assertEqual(len(denied_entries), len(blocked_cases))
        self.assertTrue(all(e['status'] == 403 for e in denied_entries))
        for secret in (self.server.web_token, self.server.relay_token, self.app.web.token):
            self.assertNotIn(secret, text)

    async def test_offline_503_and_reconnect_and_replacement(self):
        # 停掉开发机客户端后立刻返回 503，但 /api/monitor 仍由公网中继本机直接提供（200）。
        await self._stop_client()
        status, _, body = await self.req('/api/state')
        self.assertEqual(status, 503)
        self.assertIn('未连接', json.loads(body)['error'])
        self.server.traffic.iface = 'relay-eth0'
        status, _, mon_body = await self.req('/api/monitor')
        self.assertEqual(status, 200)
        mon = json.loads(mon_body)
        self.assertEqual(mon['traffic']['iface'], 'relay-eth0')
        self.assertEqual(len(mon['traffic']['hours']), 24)

        # 重新连上后恢复 200；拉大重连间隔，避免下面被 dev-box-3 顶替后 50ms 内立刻反抢连接造成测试竞态。
        self.client = RelayClient(
            self.server.ws_url(), self.server.relay_token,
            self.app.web.url, self.app.web.token,
            name='dev-box-2', reconnect_base=10.0, log=lambda *a, **k: None)
        self.client_task = asyncio.create_task(self.client.run())
        await asyncio.wait_for(self.client.connected_event.wait(), 5)
        self.assertEqual((await self.req('/api/state'))[0], 200)

        # 新连接验权通过后应直接顶替旧连接并正常工作
        client3 = RelayClient(
            self.server.ws_url(), self.server.relay_token,
            self.app.web.url, self.app.web.token,
            name='dev-box-3', reconnect_base=0.5, log=lambda *a, **k: None)
        task3 = asyncio.create_task(client3.run())
        try:
            await asyncio.wait_for(client3.connected_event.wait(), 5)
            self.assertEqual(self.server.upstream.name, 'dev-box-3')
            self.assertEqual((await self.req('/api/state'))[0], 200)
        finally:
            await client3.stop()
            task3.cancel()
            await asyncio.gather(task3, return_exceptions=True)

    async def test_read_only_response_limit_filter_and_error_mapping(self):
        await self._stop_client()

        # 1. 只读 + 响应过滤钩子
        def redact(method, path, status, data):
            if path == '/api/state' and isinstance(data, dict):
                return data | {'install_url': None}
            return data

        self.client = RelayClient(
            self.server.ws_url(), self.server.relay_token,
            self.app.web.url, self.app.web.token,
            policy=RelayPolicy(read_only=True, response_filter=redact),
            log=lambda *a, **k: None)
        self.client_task = asyncio.create_task(self.client.run())
        await asyncio.wait_for(self.client.connected_event.wait(), 5)
        status, _, raw = await self.req('/api/state')
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(raw)['install_url'])
        self.assertEqual((await self.req('/api/chat', body={'text': 'blocked'}))[0], 403)
        self.assertEqual((await self.req('/api/agent', body={'agent': 'master', 'backend': 'demo'}))[0], 403)

        # 2. 响应体积上限拦截 → 502
        await self._stop_client()
        self.client = RelayClient(
            self.server.ws_url(), self.server.relay_token,
            self.app.web.url, self.app.web.token,
            policy=RelayPolicy(max_response_bytes=32),
            log=lambda *a, **k: None)
        self.client_task = asyncio.create_task(self.client.run())
        await asyncio.wait_for(self.client.connected_event.wait(), 5)
        status, _, raw = await self.req('/api/state')
        self.assertEqual(status, 502)
        self.assertIn('上限', json.loads(raw)['error'])

        # 3. 开发机本机中心凭证错误映射为 502（不伪装成浏览器 401）
        await self._stop_client()
        self.client = RelayClient(
            self.server.ws_url(), self.server.relay_token,
            self.app.web.url, 'wrong-local-token',
            log=lambda *a, **k: None)
        self.client_task = asyncio.create_task(self.client.run())
        await asyncio.wait_for(self.client.connected_event.wait(), 5)
        status, _, raw = await self.req('/api/state')
        self.assertEqual(status, 502)
        self.assertIn('本地中心凭证', json.loads(raw)['error'])

        # 4. 错误隧道凭证快速失败，不静默死循环
        bad_client = RelayClient(
            self.server.ws_url(), 'wrong-relay-token',
            self.app.web.url, self.app.web.token,
            log=lambda *a, **k: None)
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(bad_client.run(), 5)
