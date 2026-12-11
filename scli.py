#!/usr/bin/env python
"""串口工具 API 客户端 —— 供脚本/AI 调用，与网页共享同一个串口。

网页工具（server.py）独占串口，本脚本通过它的 HTTP API 收发数据，
因此可以和人在网页上同时操作，互不干扰。

命令行用法:
  python scli.py send "echo hello"          # 发一条命令（自动加 \\r）
  python scli.py raw $'\\x03'                 # 发原始字节（\\x03 = Ctrl-C）
  python scli.py watch 10                   # 看 10 秒输出
  python scli.py login                      # 自动登录 T33（Ctrl-C → root → 密码）
  python scli.py run "ls /mnt"              # 登录后执行并返回结果
  python scli.py ports                      # 列出串口状态

作为模块使用:
  from scli import Port
  t = Port('t33')
  t.login()
  print(t.run('ls /mnt'))
"""
import json
import re
import socket
import sys
import time
import threading
import urllib.request

BASE = 'http://127.0.0.1:8090'
USER = 'root'
PASSWD = 'Imi@123'

# 应用日志行特征：时间戳开头，或 [I]/[W]/[E]/[D] 模块标记
LOG_RE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[')


def is_log_line(line):
    """判断是否为应用日志噪声行（非命令输出）。

    设备日志会与 shell 提示符粘连，如 "# 2026-12-11 11:21:42 [I]..."，
    因此先剥掉行首的提示符再判断。
    """
    s = line.strip()
    if not s:
        return True
    # 剥掉行首可能粘连的提示符
    s = s.lstrip('#$> ').strip()
    if not s:
        return True
    if LOG_RE.match(s):
        return True
    if '[4glog]' in s:
        return True
    return False


class PortError(Exception):
    pass


class Port:
    """一个串口的客户端句柄。"""

    def __init__(self, key='t33', base=BASE):
        self.key = key
        self.base = base
        self.buf = []
        self.lock = threading.Lock()
        self.sock = None
        self.stop = threading.Event()
        self._th = None

    # ---------- HTTP ----------
    def _post(self, path, obj):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(obj).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST')
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode('utf-8'))
        except Exception as e:
            raise PortError('API 请求失败: %s' % e)

    def _get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as r:
                return json.loads(r.read().decode('utf-8'))
        except Exception as e:
            raise PortError('API 请求失败: %s' % e)

    def ports(self):
        return self._get('/api/ports')

    # ---------- 收发 ----------
    def send(self, text):
        """发送文本，自动补 \\r（除非已含）。"""
        if not text.endswith('\r'):
            text += '\r'
        return self.raw(text)

    def raw(self, text):
        """发送原始内容，不做任何加工。"""
        d = self._post('/api/send?k=' + self.key, {'text': text})
        if not d.get('ok'):
            raise PortError('发送失败: %s' % d.get('error', 'port not ready'))
        return True

    def start(self):
        """启动后台接收线程，把串口输出收进 self.buf。"""
        if self._th and self._th.is_alive():
            return
        self.stop.clear()
        self._th = threading.Thread(target=self._reader, daemon=True)
        self._th.start()

    def _reader(self):
        try:
            self.sock = socket.create_connection(
                (self.base.split('//')[1].split(':')[0],
                 int(self.base.rsplit(':', 1)[1])), timeout=10)
            self.sock.sendall(
                ('GET /api/stream?k=%s HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n' % self.key).encode())
            self.sock.settimeout(2)
            while not self.stop.is_set():
                try:
                    data = self.sock.recv(8192)
                except socket.timeout:
                    continue
                except Exception:
                    break
                if not data:
                    break
                txt = data.decode('utf-8', 'replace')
                for block in txt.split('\n\n'):
                    if not block.startswith('data: '):
                        continue
                    try:
                        arr = json.loads(block[6:])
                    except Exception:
                        continue
                    with self.lock:
                        self.buf.extend(arr)
                        if len(self.buf) > 20000:
                            del self.buf[:10000]
        finally:
            try:
                self.sock.close()
            except Exception:
                pass

    def stop_reader(self):
        self.stop.set()
        if self._th:
            self._th.join(timeout=2)

    def clear(self):
        with self.lock:
            self.buf.clear()

    def text(self):
        with self.lock:
            return '\n'.join(self.buf)

    def wait_for(self, pattern, timeout=10, clear=True):
        """等待某段文本出现，返回 True/False。"""
        if clear:
            self.clear()
        end = time.time() + timeout
        import re
        rex = re.compile(pattern)
        while time.time() < end:
            with self.lock:
                cur = '\n'.join(self.buf)
            if rex.search(cur):
                return True
            time.sleep(0.1)
        return False

    # ---------- 高层操作 ----------
    def is_shell(self, timeout=3):
        """探测当前是否已在 shell（发个探针看有没有回显结果）。"""
        self.start()
        probe = '__PROBE_%d__' % int(time.time() % 100000)
        self.clear()
        self.send('echo ' + probe)
        if self.wait_for(probe + r'\s*\r?\n', timeout=timeout, clear=False):
            return True
        return False

    def login(self, user=USER, passwd=PASSWD, tries=6):
        """确保进入 shell。已在 shell 直接返回 True，否则走登录流程。"""
        self.start()

        # 先看是不是已经在 shell 里
        if self.is_shell():
            return True

        for i in range(tries):
            self.clear()
            self.raw('\x03')
            if self.wait_for(r'login:', timeout=1.5, clear=False):
                break
        else:
            return False

        self.clear()
        self.send(user)
        if not self.wait_for(r'[Pp]assword', timeout=5):
            return False

        self.clear()
        self.send(passwd)
        if self.wait_for(r'#\s*$', timeout=8):
            return True
        # 稳妥起见再探一次
        time.sleep(0.5)
        return self.is_shell(timeout=5)

    def run(self, cmd, timeout=15, quiet=True):
        """执行一条命令，返回输出文本。

        quiet=True 时过滤掉应用日志噪声，只留命令输出。
        """
        self.start()
        # 先发一个空回车清掉残留（登录探针可能留下半个命令行）
        self.send('')
        time.sleep(0.3)
        self.clear()
        self.send(cmd)
        time.sleep(0.3)
        # 等输出稳定
        last = ''
        stable = 0
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(0.25)
            cur = self.text()
            if cur == last:
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
                last = cur
        lines = self.text().split('\n')
        out = []
        for l in lines:
            if cmd.strip() in l:
                continue
            if quiet and is_log_line(l):
                continue
            out.append(l.rstrip())
        return '\n'.join(out).strip()


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    act = sys.argv[1]
    arg = sys.argv[2] if len(sys.argv) > 2 else ''
    key = 't33'
    for a in sys.argv[2:]:
        if a.startswith('--port='):
            key = a.split('=', 1)[1]

    p = Port(key)
    try:
        if act == 'ports':
            for x in p.ports():
                print('%-4s %-8s %s' % (x['key'], x['com'], '就绪' if x['ok'] else '不可用'))
            return 0

        if act == 'send':
            p.send(arg)
            print('已发送:', arg)
            return 0

        if act == 'raw':
            p.raw(arg)
            print('已发送原始字节')
            return 0

        if act == 'watch':
            secs = float(arg) if arg else 5
            p.start()
            p.clear()
            time.sleep(secs)
            print(p.text())
            p.stop_reader()
            return 0

        if act == 'login':
            ok = p.login()
            print('登录:', '成功' if ok else '失败')
            p.stop_reader()
            return 0 if ok else 2

        if act == 'run':
            if not p.login():
                print('登录失败，无法执行命令')
                return 2
            print(p.run(arg))
            p.stop_reader()
            return 0

        print('未知动作:', act)
        return 1
    except PortError as e:
        print('错误:', e)
        return 3


if __name__ == '__main__':
    sys.exit(main())
