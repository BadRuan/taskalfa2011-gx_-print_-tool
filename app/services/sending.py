# -*- coding: utf-8 -*-
"""打印机 9100 raw 发送（从 app/server.py 平移）。"""
import socket
import time

from app.config import PRINTER_IP, PRINTER_PORT

SEND_RETRIES = 3
SEND_RETRY_WAIT = 5


def send_to_printer(data: bytes, timeout: float = 120) -> int:
    """发到 9100。打印机忙时会短暂拒连，按 3 次 / 间隔 5s 重试。"""
    last = None
    for attempt in range(SEND_RETRIES):
        try:
            return _send_once(data, timeout)
        except (ConnectionRefusedError, socket.timeout, OSError) as exc:
            last = exc
            if attempt + 1 < SEND_RETRIES:
                time.sleep(SEND_RETRY_WAIT)
    raise RuntimeError("打印机未响应或未就绪：%s" % last)


def _send_once(data: bytes, timeout: float = 120) -> int:
    s = socket.create_connection((PRINTER_IP, PRINTER_PORT), 10)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.settimeout(timeout)
    try:
        view = memoryview(data)
        sent = 0
        while sent < len(data):
            n = s.send(view[sent:sent + 65536])
            if n <= 0:
                raise RuntimeError("send aborted")
            sent += n
        s.shutdown(socket.SHUT_WR)
        try:
            while s.recv(65536):
                pass
        except socket.timeout:
            pass
    finally:
        s.close()
    return sent
