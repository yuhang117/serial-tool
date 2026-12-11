#!/usr/bin/env python
"""探测 4G shell 的命令响应。

用法: python probe4g.py "命令1" "命令2" ...
"""
import base64
import json
import socket
import sys
import time
import urllib.request

WEB = 8090
KEY = '4g'


class Probe:
    def __init__(self, key=KEY):
        self.key = key
        self.sock = None
        self.buf = b''

    def connect(self):
        self.sock = socket.create_connection(('127.0.0.1', WEB), timeout=10)
        self.sock.sendall(
            ('GET /api/stream?k=%s HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n' % self.key).encode())
        self.sock.settimeout(0.2)

    def drain(self, seconds=1.0):
        """收集指定时长的数据。"""
        end = time.time() + seconds
        out = b''
        while time.time() < end:
            try:
                c = self.sock.recv(8192)
                if not c:
                    break
                out += c
            except socket.timeout:
                continue
        # 解析 SSE
        raw = b''
        for e in out.decode('ascii', 'replace').split('\n\n'):
            if e.startswith('data: '):
                try:
                    raw += base64.b64decode(e[6:])
                except Exception:
                    pass
        return raw

    def clear(self):
        self.drain(0.3)

    def send(self, text):
        req = urllib.request.Request(
            'http://127.0.0.1:%d/api/send?k=%s' % (WEB, self.key),
            data=json.dumps({'text': text}).encode(),
            headers={'Content-Type': 'application/json'},
            method='POST')
        return json.loads(urllib.request.urlopen(req, timeout=8).read().decode())

    def run(self, cmd, wait=2.0):
        self.clear()
        self.send(cmd + '\r')
        return self.drain(wait).decode('utf-8', 'replace')

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def main():
    p = Probe()
    p.connect()
    try:
        for cmd in (sys.argv[1:] or ['info']):
            print('=== %s ===' % cmd)
            out = p.run(cmd, 2.5)
            for ln in out.split('\n'):
                s = ln.strip()
                if s:
                    print('  ' + s[:180])
            print()
    finally:
        p.close()


if __name__ == '__main__':
    main()
