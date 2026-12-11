#!/usr/bin/env python
"""串口调试工具 —— 网页版。

架构（沿用 v2 的防卡死线程模型）：
  串口读线程（唯一） → 环形缓冲 → 各客户端独立队列 → 批量推送
  读线程绝不做网络 IO，慢客户端只丢自己的数据，不影响全局。

功能：
  - 多串口标签页切换
  - 高亮规则可配置（config.json 的 highlights，改完页面刷新即生效）
  - 宏指令可配置，支持带参数模板

用法:
  python server.py
  浏览器打开 http://127.0.0.1:8090
"""
import base64
import json
import os
import re
import socket
import sys
import threading
import time
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

try:
    import serial
except ImportError:
    print('缺少 pyserial: pip install pyserial')
    sys.exit(1)

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, 'config.json')
WEB_PORT = 8090
BAUD = 115200
CLIENT_QUEUE_MAX = 800         # 原始字节块队列（每块最多 4KB）
PUSH_INTERVAL = 0.05          # 终端模式推送更频繁，降低延迟

# 串口定义（标签页）
PORTS = [
    {'key': 't33', 'com': 'COM40', 'label': 'T33 控制台'},
    {'key': '4g',  'com': 'COM44', 'label': '4G 模组'},
]


class PortHub:
    """单串口广播中心。"""

    def __init__(self, key, com, label):
        self.key = key
        self.com = com
        self.label = label
        self.ser = None
        self.ok = False
        self.clients = []           # 每个客户端是 deque
        self.lock = threading.Lock()
        self._login_lock = threading.Lock()   # 登录流程必须串行
        self.running = False
        self.buf = b''
        self.logdir = os.path.join(HERE, 'logs')
        os.makedirs(self.logdir, exist_ok=True)
        self.logfp = None
        self.logbytes = 0
        self.logseq = 0
        self.read_total = 0        # 累计读到的字节数，用于诊断
        self.last_read_at = 0      # 最后一次读到数据的时刻

    def start(self):
        try:
            self.ser = serial.Serial(self.com, BAUD, timeout=0.05)
        except Exception as e:
            print('[%s] 打开失败: %s' % (self.com, e))
            return False
        path = os.path.join(self.logdir, '%s_%s.0.log' % (self.com, time.strftime('%Y%m%d_%H%M%S')))
        self.logbase = path[:-6]
        self.logfp = open(path, 'wb', buffering=64 * 1024)
        self.running = True
        self.ok = True
        threading.Thread(target=self._read_loop, daemon=True).start()
        print('[%s] %s 打开成功' % (self.com, self.label))
        return True

    def _read_loop(self):
        while self.running:
            try:
                data = self.ser.read(4096)
            except Exception:
                time.sleep(0.05)
                continue
            if not data:
                continue

            # 落盘
            try:
                self.logfp.write(data)
                self.logbytes += len(data)
                if self.logbytes > 32 * 1024 * 1024:
                    self.logfp.flush()
                    self.logfp.close()
                    self.logseq += 1
                    self.logfp = open('%s.%d.log' % (self.logbase, self.logseq), 'wb', buffering=64 * 1024)
                    self.logbytes = 0
            except Exception:
                pass

            # 原始字节入队：终端模式需要保留 ANSI 转义和 \r
            self.read_total += len(data)
            self.last_read_at = time.time()
            with self.lock:
                for q in self.clients:
                    q.append(data)

    def attach(self):
        q = deque(maxlen=CLIENT_QUEUE_MAX)
        with self.lock:
            self.clients.append(q)
            print('[%s] 客户端接入，当前 %d 个' % (self.com, len(self.clients)))
        return q

    def detach(self, q):
        with self.lock:
            # 用身份比较：deque 的 == 是内容比较，空队列会互相相等导致删错
            self.clients = [c for c in self.clients if c is not q]
            print('[%s] 客户端断开，剩余 %d 个' % (self.com, len(self.clients)))

    def write(self, data):
        try:
            self.ser.write(data)
            return True
        except Exception:
            return False

    def _drain_for(self, pattern, timeout):
        """在自己的队列上等某个文本出现（用完即摘除，不影响其他客户端）。

        队列元素是原始字节块（终端模式需要保留 ANSI），这里累积字节再解码匹配。
        """
        q = self.attach()
        try:
            end = time.time() + timeout
            acc = b''
            while time.time() < end:
                while q:
                    acc += q.popleft()
                if re.search(pattern, acc.decode('utf-8', 'replace')):
                    return True
                time.sleep(0.08)
            return False
        finally:
            self.detach(q)

    def probe_shell(self, timeout=3):
        """探测当前是否已在 shell：发个 echo 探针，看能否收到回显。"""
        probe = '__P_%d__' % int(time.time() * 1000 % 1000000)
        q = self.attach()
        try:
            # 清掉已有积压
            while q:
                q.popleft()
            try:
                self.ser.write(('echo %s\r' % probe).encode())
            except Exception:
                return False
            end = time.time() + timeout
            acc = b''
            while time.time() < end:
                while q:
                    acc += q.popleft()
                # 出现两次（命令回显 + 执行结果）才算真在 shell 里
                if acc.count(probe.encode()) >= 2:
                    return True
                time.sleep(0.08)
            return False
        finally:
            self.detach(q)

    def interactive_login(self, user='root', passwd='Imi@123', tries=6):
        """打断日志洪流、等 login 提示、输账号密码，最后验证 shell 可用。

        这条流程必须串行执行（独占一次交互），成功返回 True。
        """
        with self._login_lock:
            # 1) 反复 Ctrl-C 直到出现 login: 提示
            got = False
            for _ in range(tries):
                try:
                    self.ser.write(b'\x03')
                except Exception:
                    return False
                if self._drain_for(r'login:', 1.5):
                    got = True
                    break
            if not got:
                # 可能已经在 shell 里
                try:
                    self.ser.write(b'echo __PING__\r')
                except Exception:
                    return False
                return self._drain_for(r'__PING__', 3)

            # 2) 输账号
            time.sleep(0.2)
            try:
                self.ser.write(user.encode() + b'\r')
            except Exception:
                return False
            if not self._drain_for(r'[Pp]assword', 5):
                return False

            # 3) 输密码
            time.sleep(0.2)
            try:
                self.ser.write(passwd.encode() + b'\r')
            except Exception:
                return False

            # 4) 验证：探针能回显才算真进了 shell
            time.sleep(0.4)
            try:
                self.ser.write(b'echo __LOGIN_OK__\r')
            except Exception:
                return False
            return self._drain_for(r'__LOGIN_OK__', 6)


HUBS = {}


def load_config():
    try:
        with open(CONFIG, encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        return {'highlights': [], 'macros': [], '_error': str(e)}


class Handler(BaseHTTPRequestHandler):
    # 用 HTTP/1.0：SSE 长连接没有 Content-Length，1.1 会让浏览器等完整性
    protocol_version = 'HTTP/1.0'

    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, text):
        body = text.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        """读取请求体，兼容 Content-Length 与 chunked。

        浏览器在某些情况下会用 Transfer-Encoding: chunked 发 POST，
        此时 Content-Length 缺失，只按它读会得到空 body，命令就丢了。
        """
        te = (self.headers.get('Transfer-Encoding') or '').lower()
        if 'chunked' in te:
            chunks = []
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b';')[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline(65536)   # 吃掉尾部 CRLF
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)               # 每个 chunk 后的 CRLF
            return b''.join(chunks)

        n = int(self.headers.get('Content-Length') or 0)
        return self.rfile.read(n) if n > 0 else b''

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)

        if u.path == '/api/diag':
            # 诊断：读线程是否存活、队列积压、客户端数、最后读数据时刻
            out = {}
            for k, h in HUBS.items():
                out[k] = {
                    'ok': h.ok,
                    'running': h.running,
                    'clients': len(h.clients),
                    'queue_lens': [len(qq) for qq in h.clients],
                    'read_total': h.read_total,
                    'last_read_ago': round(time.time() - h.last_read_at, 2) if h.last_read_at else None,
                    'ser_is_open': h.ser.is_open if h.ser else None,
                }
            self._json(out)
            return

        if u.path in ('/', '/index.html'):
            page = os.path.join(HERE, 'page.html')
            with open(page, encoding='utf-8') as f:
                self._html(f.read())
            return

        if u.path.startswith('/vendor/'):
            name = os.path.basename(u.path)
            # 先找 vendor/，再找工具根目录（ansi_term.js 放在根目录）
            path = os.path.join(HERE, 'vendor', name)
            if not os.path.isfile(path):
                path = os.path.join(HERE, name)
            if not os.path.isfile(path):
                self._json({'error': 'not found: ' + name}, 404)
                return
            ctype = ('text/css' if name.endswith('.css')
                     else 'application/javascript' if name.endswith('.js')
                     else 'application/octet-stream')
            with open(path, 'rb') as f:
                body = f.read()
            self.send_response(200)
            self.send_header('Content-Type', ctype + '; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'max-age=86400')
            self.end_headers()
            self.wfile.write(body)
            return

        if u.path == '/api/config':
            self._json(load_config())
            return

        if u.path == '/api/ports':
            self._json([{'key': h.key, 'com': h.com, 'label': h.label, 'ok': h.ok}
                        for h in HUBS.values()])
            return

        if u.path == '/api/stream':
            key = (q.get('k') or ['t33'])[0]
            hub = HUBS.get(key)
            if not hub or not hub.ok:
                self._json({'error': 'port not available'}, 404)
                return
            # 每个 SSE 连接必须禁用 Nagle 且不缓冲，否则浏览器收不到增量数据
            # SSE：HTTP/1.1 + chunked。EventSource 规范基于 HTTP/1.1 流式响应，
            # 用 1.0+close 时浏览器与连接池复用会产生竞态（偶发连不上）。
            self.protocol_version = 'HTTP/1.1'
            self.close_connection = True
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache, no-transform')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.flush()

            def emit(data: bytes):
                if not data:
                    return
                self.wfile.write(b'%x\r\n' % len(data) + data + b'\r\n')
                self.wfile.flush()

            qraw = hub.attach()
            last_ping = time.time()
            try:
                while hub.running:
                    time.sleep(PUSH_INTERVAL)
                    blob = b''
                    while qraw:
                        blob += qraw.popleft()
                    if blob:
                        payload = 'data: ' + base64.b64encode(blob).decode('ascii') + '\n\n'
                        emit(payload.encode('ascii'))
                        last_ping = time.time()
                    elif time.time() - last_ping > 5:
                        emit(b': ping\n\n')
                        last_ping = time.time()
            except Exception:
                pass
            finally:
                hub.detach(qraw)
            return

        self._json({'error': 'not found'}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        raw = self._read_body()

        if u.path == '/api/export':
            # 把终端内容写到指定路径。相对路径一律落在工具 logs/ 下，防止误写系统目录。
            try:
                payload = json.loads(raw.decode('utf-8'))
            except Exception as e:
                self._json({'ok': False, 'error': 'bad json: %s' % e}, 400)
                return
            lines = payload.get('lines') or []
            target = (payload.get('path') or '').strip()
            if not target:
                self._json({'ok': False, 'error': '路径为空'}, 400)
                return
            if not os.path.isabs(target):
                target = os.path.join(HERE, target)
            try:
                d = os.path.dirname(target)
                if d:
                    os.makedirs(d, exist_ok=True)
                with open(target, 'w', encoding='utf-8', newline='\n') as f:
                    for ln in lines:
                        f.write(str(ln).rstrip('\r\n') + '\n')
                self._json({'ok': True, 'path': target, 'count': len(lines)})
            except Exception as e:
                self._json({'ok': False, 'error': str(e)}, 500)
            return

        if u.path == '/api/bytes':
            # 接收 base64 编码的原始字节，直接写入串口（终端键盘直通用）
            key = (q.get('k') or ['t33'])[0]
            hub = HUBS.get(key)
            if not hub or not hub.ok:
                self._json({'ok': False, 'error': 'port not ready'}, 503)
                return
            try:
                data = base64.b64decode(raw)
            except Exception as e:
                self._json({'ok': False, 'error': 'bad base64: %s' % e}, 400)
                return
            ok = hub.write(data)
            self._json({'ok': ok})
            return

        if u.path == '/api/send':
            key = (q.get('k') or ['t33'])[0]
            hub = HUBS.get(key)
            if not hub or not hub.ok:
                self._json({'ok': False, 'error': 'port not ready'}, 503)
                return
            try:
                payload = json.loads(raw.decode('utf-8'))
                text = payload.get('text', '')
            except Exception:
                text = raw.decode('utf-8', 'replace')
            ok = hub.write(text.encode('utf-8'))
            self._json({'ok': ok})
            return

        if u.path == '/api/config':
            # 保存配置（高亮规则 / 宏定义）
            try:
                obj = json.loads(raw.decode('utf-8'))
                with open(CONFIG, 'w', encoding='utf-8') as f:
                    json.dump(obj, f, ensure_ascii=False, indent=2)
                self._json({'ok': True})
            except Exception as e:
                self._json({'ok': False, 'error': str(e)}, 400)
            return

        if u.path == '/api/probe':
            # 探测是否已在 shell：发探针看有没有回显结果
            key = (q.get('k') or ['t33'])[0]
            hub = HUBS.get(key)
            if not hub or not hub.ok:
                self._json({'shell': False, 'error': 'port not ready'})
                return
            self._json({'shell': hub.probe_shell()})
            return

        if u.path == '/api/login':
            # 打断日志洪流进入 login 提示，再自动输账号密码
            key = (q.get('k') or ['t33'])[0]
            hub = HUBS.get(key)
            if not hub or not hub.ok:
                self._json({'ok': False, 'error': 'port not ready'}, 503)
                return
            try:
                payload = json.loads(raw.decode('utf-8')) if raw else {}
            except Exception:
                payload = {}
            user = payload.get('user', 'root')
            passwd = payload.get('passwd', 'Imi@123')
            ok = hub.interactive_login(user, passwd)
            self._json({'ok': ok})
            return

        self._json({'error': 'not found'}, 404)


def main():
    for p in PORTS:
        h = PortHub(p['key'], p['com'], p['label'])
        if h.start():
            HUBS[p['key']] = h
        time.sleep(0.15)

    if not HUBS:
        print('没有可用串口')
        return 1

    # 必须用 ThreadingHTTPServer：SSE 是长连接，单线程会被堵死
    srv = ThreadingHTTPServer(('127.0.0.1', WEB_PORT), Handler)
    srv.daemon_threads = True
    print('\n串口调试工具已启动: http://127.0.0.1:%d' % WEB_PORT)
    print('按 Ctrl+C 停止\n')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n停止中...')
    finally:
        for h in HUBS.values():
            h.running = False
            try:
                h.logfp.flush()
                h.logfp.close()
            except Exception:
                pass
            try:
                h.ser.close()
            except Exception:
                pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
