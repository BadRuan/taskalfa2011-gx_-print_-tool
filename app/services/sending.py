# -*- coding: utf-8 -*-
"""打印机 9100 raw 发送（从 app/server.py 平移）。

发送端保持**流式**：KPSL 与光栅同量级（200 页 A4 可到 GB 级），
调用方应优先用 ``send_file``，只有内存数据才用 ``send_to_printer``。
"""
import socket
import time
from contextlib import contextmanager
from typing import Iterator

from app.config import PRINTER_IP, PRINTER_PORT

SEND_RETRIES = 3
SEND_RETRY_WAIT = 5
READ_CHUNK = 1024 * 1024


@contextmanager
def _connection(timeout: float) -> Iterator[socket.socket]:
    """建立到打印机 9100 的连接（退出时关闭）。"""
    sock = socket.create_connection((PRINTER_IP, PRINTER_PORT), 10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(timeout)
    try:
        yield sock
    finally:
        sock.close()


def _send_chunks(sock: socket.socket, chunks) -> int:  # noqa: ANN001 - 迭代器
    """依次发完若干内存块（块内再按 64KB 切片写），返回总字节数。"""
    sent = 0
    for chunk in chunks:
        view = memoryview(chunk)
        for start in range(0, len(view), 65536):
            n = sock.send(view[start:start + 65536])
            if n <= 0:
                raise RuntimeError("send aborted")
            sent += n
    if sent == 0:
        raise RuntimeError("empty payload")
    # 半关写端：让打印机知道数据结束，再等它把应答读回去（超时不算失败）。
    sock.shutdown(socket.SHUT_WR)
    try:
        while sock.recv(65536):
            pass
    except socket.timeout:
        pass
    return sent


def _with_retry(once) -> int:  # noqa: ANN001 - 内部工具，唯一用途就是包一层重试
    """打印机忙时会短暂拒连：按 3 次 / 间隔 5s 重试，仍失败才抛错。"""
    last = None
    for attempt in range(SEND_RETRIES):
        try:
            return once()
        except (ConnectionRefusedError, socket.timeout, OSError) as exc:
            last = exc
            if attempt + 1 < SEND_RETRIES:
                time.sleep(SEND_RETRY_WAIT)
    raise RuntimeError("打印机未响应或未就绪：%s" % last)


def send_file(path: str, timeout: float = 120) -> int:
    """把 KPSL 文件流式发到 9100，返回发送字节数。

    旧实现是 ``sending.send_to_printer(f.read())``：把整份文件读进内存再发，
    是打印链路最后一个「整文件驻留」点。这里边读边发，峰值内存与文件大小无关。
    """
    def once() -> int:
        with open(path, "rb") as fp, _connection(timeout) as sock:
            return _send_chunks(sock, iter(lambda: fp.read(READ_CHUNK), b""))

    return _with_retry(once)


def send_to_printer(data: bytes, timeout: float = 120) -> int:
    """发到 9100（已在内存里的数据；测试页、离线端到端脚本用）。"""
    def once() -> int:
        with _connection(timeout) as sock:
            return _send_chunks(sock, [memoryview(data)])

    return _with_retry(once)
