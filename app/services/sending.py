# -*- coding: utf-8 -*-
"""打印机 9100 raw 发送（从 app/server.py 平移）。

发送端保持**流式**：KPSL 与光栅同量级（200 页 A4 可到 GB 级），
调用方应优先用 ``send_file``，只有内存数据才用 ``send_to_printer``。
"""
import os
import socket
import time
from contextlib import contextmanager
from typing import Iterator

from app.config import PRINTER_IP, PRINTER_PORT

SEND_RETRIES = 3
SEND_RETRY_WAIT = 5
READ_CHUNK = 1024 * 1024


class SendError(RuntimeError):
    """发送失败：带「已经写给打印机多少字节」。

    KPSL 是**无事务**的裸字节流：一旦已经发出过数据，重试就等于把整份流再接
    一段到打印机——它可能把前半段当残稿丢掉，也可能把重复的页真的印出来。
    所以重试只能发生在「一个字节都没发出去」（连不上/连上就断）的时候；
    已经发出过数据时把 ``sent`` 带出去，由调用方告知用户“未自动重试”。
    """

    def __init__(self, message: str, sent: int = 0) -> None:
        super().__init__(message)
        self.sent = sent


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
    """依次发完若干内存块（块内再按 64KB 切片写），返回总字节数。

    **必须循环到每一片写完**：`socket.send` 允许只写一部分（服务端缓冲满、
    MTU/窗口限制），旧实现把返回值当成“这一片写完了”直接进入下一片，
    部分写入时中间的字节就静默丢了——打印机收到的是缺洞位的 KPSL，
    表现为错页/花屏，而服务端还报成功。这里用 ``while`` 把返回的 n 减干净。
    """
    sent = 0
    for chunk in chunks:
        view = memoryview(chunk)
        for start in range(0, len(view), 65536):
            piece = view[start:start + 65536]
            while piece:
                try:
                    n = sock.send(piece)
                except OSError as exc:
                    # 把已发字节数带出去：决定上层能不能安全重试
                    raise SendError("发送中断", sent) from exc
                if n <= 0:
                    raise SendError("发送中断（连接被对端关闭）", sent)
                sent += n
                piece = piece[n:]
    if sent == 0:
        # 空数据不是“打印机忙”，重试没意义，也让调用方看到真正的原因
        raise RuntimeError("empty payload")
    # 半关写端：让打印机知道数据结束，再等它把应答读回去（超时不算失败）。
    sock.shutdown(socket.SHUT_WR)
    try:
        while sock.recv(65536):
            pass
    except socket.timeout:
        # 数据已经全部发出且半关完成：打印机不回应属正常（它只在异常时说话）
        pass
    return sent


def _with_retry(once) -> int:  # noqa: ANN001 - 内部工具，唯一用途就是包一层重试
    """打印机忙时会短暂拒连：按 3 次 / 间隔 5s 重试，仍失败才抛错。

    **只重试「一个字节都没发出去」的失败**（连不上、连上即断）。
    已发出部分数据后不重试：重新连上并从头发一遍，会让打印机收到
    「残稿 + 完整稿」，可能重复出纸或错页（KPSL 没有事务/去重语义）。
    这种情况直接抛 SendError，由上层把「已发多少字节、未自动重试」告诉用户。
    """
    last = None
    for attempt in range(SEND_RETRIES):
        try:
            return once()
        except SendError as exc:
            if exc.sent:
                raise SendError(
                    "已向打印机发送 %d 字节后中断，为避免重复打印未自动重试；"
                    "请检查打印机与网络后重新提交" % exc.sent, exc.sent) from exc
            last = exc          # 一个字节都没发出去 → 与拒连同等对待，可安全重试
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
    # 文件不存在/不可读属本地错误，跟打印机无关：直接抛，不要耗掉 3 次重试的 10 秒
    if not os.path.isfile(path):
        raise RuntimeError("待发送的打印数据不存在：%s" % os.path.basename(path))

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
