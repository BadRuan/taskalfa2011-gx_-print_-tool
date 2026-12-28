# -*- coding: utf-8 -*-
"""SNMP 探测服务（从 app/server.py 平移）：BER 编解码、逐 OID 查询、状态缓存。"""
import logging
import socket
import threading
import time
from typing import Any

from app.config import PRINTER_IP, PRINTER_PORT, SNMP_COMMUNITY

log = logging.getLogger(__name__)

SNMP_OIDS = {
    "page_count": "1.3.6.1.2.1.43.10.2.1.4.1.1",
    "panel": "1.3.6.1.2.1.43.16.5.1.2.1.1",
    "device_status": "1.3.6.1.2.1.25.3.2.1.5.1",
    "model": "1.3.6.1.2.1.25.3.2.1.3.1",
}

DEVICE_STATES = {1: "其他", 2: "未知", 3: "空闲", 4: "打印中", 5: "预热中", 6: "停止中"}


# ---------------------------------------------------------------- SNMP
def _ber_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _ber_int(n: int) -> bytes:
    if n == 0:
        return b"\x02\x01\x00"
    b = n.to_bytes((n.bit_length() + 8) // 8, "big", signed=True)
    return b"\x02" + _ber_len(len(b)) + b


def _ber_oid(oid: str) -> bytes:
    parts = [int(x) for x in oid.split(".")]
    # 首子标识符 = arc1*40+arc2，可能 >=128（如 1.80 → 120 没事，2.x 可到 4 位数），
    # 必须按 base-128 多字节编码，单字节会像旧实现那样直接 ValueError。
    first = parts[0] * 40 + parts[1]
    body = bytearray(_ber_subid(first))
    for p in parts[2:]:
        body += _ber_subid(p)
    return b"\x06" + _ber_len(len(body)) + bytes(body)


def _ber_subid(p: int) -> bytes:
    """一个子标识符的 base-128 变长编码。"""
    if p < 0x80:
        return bytes([p])
    chunk = []
    while p:
        chunk.append(p & 0x7F)
        p >>= 7
    chunk.reverse()
    return bytes([c | 0x80 for c in chunk[:-1]] + [chunk[-1]])


def _ber_parse(data: bytes, pos: int = 0) -> tuple[int, int, int]:
    tag = data[pos]
    pos += 1
    ln = data[pos]
    pos += 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(data[pos:pos + n], "big")
        pos += n
    return tag, pos, ln


def _snmp_get_one(oid: str, timeout: float = 1.5) -> dict[str, str | int]:
    """京瓷 SNMP 代理不处理多 varbind 请求，必须一次只查一个 OID。"""
    # VarBind 必须是 SEQUENCE { name, NULL }，少一层会导致打印机直接丢包
    varbind = b"\x30" + _ber_len(len(_ber_oid(oid)) + 2) + _ber_oid(oid) + b"\x05\x00"
    vb_list = b"\x30" + _ber_len(len(varbind)) + varbind
    pdu_body = _ber_int(int(time.time()) & 0x7FFFFFFF) + b"\x02\x01\x00" + b"\x02\x01\x00"
    pdu = b"\xa0" + _ber_len(len(pdu_body) + len(vb_list)) + pdu_body + vb_list
    msg_body = (
        b"\x02\x01\x00"
        + b"\x04" + _ber_len(len(SNMP_COMMUNITY)) + SNMP_COMMUNITY.encode()
        + pdu
    )
    pkt = b"\x30" + _ber_len(len(msg_body)) + msg_body

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(pkt, (PRINTER_IP, 161))
        data, _ = s.recvfrom(65535)
    finally:
        s.close()

    # 逐层定位：外层 -> version -> community -> pdu(进入) -> req-id -> err-status
    # -> err-index -> varbind-list(进入)
    _, pos, _ = _ber_parse(data, 0)
    for _ in range(2):            # version, community
        _, c, l = _ber_parse(data, pos)
        pos = c + l
    _, pos, _ = _ber_parse(data, pos)   # pdu，进入其内容
    for _ in range(3):            # req-id, err-status, err-index
        _, c, l = _ber_parse(data, pos)
        pos = c + l
    _, pos, _ = _ber_parse(data, pos)   # varbind-list，进入其内容
    out = {}
    while pos < len(data):
        try:
            _, p1, l1 = _ber_parse(data, pos)
            end = p1 + l1
            _, p2, l2 = _ber_parse(data, p1)
            oid_raw = data[p2:p2 + l2]
            tag, p3, l3 = _ber_parse(data, p2 + l2)
            raw = data[p3:p3 + l3]
            if tag == 0x04:
                val = raw.decode("utf-8", "replace").strip()
            elif tag == 0x02:
                val = int.from_bytes(raw, "big", signed=True)
            elif tag in (0x41, 0x42, 0x43, 0x44, 0x46):
                val = int.from_bytes(raw, "big")
            else:
                val = raw.hex()
            out[_oid_to_str(oid_raw)] = val
            pos = end
        except Exception:
            break
    return out


def snmp_get(oids: list[str], timeout: float = 1.5) -> dict[str, str | int]:
    """逐个 OID 查询，返回 {oid: value}；全部失败时抛异常。"""
    out = {}
    for oid in oids:
        try:
            vals = _snmp_get_one(oid, timeout)
        except Exception:
            continue
        if oid in vals:
            out[oid] = vals[oid]
    if not out:
        raise RuntimeError("snmp timeout")
    return out


def _oid_to_str(raw: bytes) -> str:
    if not raw:
        return ""
    # 逐字节收 base-128，首子标识符解出来后再拆成 arc1/arc2（与 _ber_oid 对称）
    vals, val = [], 0
    for b in raw:
        val = (val << 7) | (b & 0x7F)
        if not b & 0x80:
            vals.append(val)
            val = 0
    if not vals:
        return ""
    first = vals[0]
    # X.690：arc1∈{0,1,2}，arc2<40；arc1=2 时 arc2 无上界（first>=80）
    if first < 40:
        arcs = [0, first]
    elif first < 80:
        arcs = [1, first - 40]
    else:
        arcs = [2, first - 80]
    parts = [str(a) for a in arcs] + [str(v) for v in vals[1:]]
    return ".".join(parts)


_status_cache: dict[str, Any] = {"ts": 0, "value": None}
_status_lock = threading.Lock()      # 串行化真实探测，避免并发 SNMP 风暴
_refresh_lock = threading.Lock()
_refreshing = False

# 缓存有效期 / 后台刷新周期：探测（TCP 3s + 4 次 SNMP 1.5s）离线时约 9s，
# 放在请求线程里做会把 /api/state 卡死 9 秒——所以只在后台跑，请求侧
# stale-while-revalidate：有旧值立刻回旧值，同时踢一脚后台刷新。
STATUS_TTL = 8
STATUS_REFRESH = 5


def _fetch_status() -> dict[str, Any]:
    """真实探测（同一时刻只允许一个在跑），结果写入 _status_cache。"""
    with _status_lock:
        now = time.time()
        if _status_cache["value"] and now - _status_cache["ts"] < STATUS_TTL:
            return _status_cache["value"]          # 等待期间别人已刷过
        result = {
            "reachable": False,
            "model": "TASKalfa 2011",
            "page_count": None,
            "panel": "",
            "state": "",
            "snmp_ok": False,
            "port_open": False,
        }
        try:
            s = socket.create_connection((PRINTER_IP, PRINTER_PORT), 3)
            s.close()
            result["reachable"] = True
            result["port_open"] = True
        except Exception:
            # 打印机离线是**常见**情形（关电源/换网线），而状态轮询每 5 秒一轮：
            # 这里用 debug + traceback，既不静默吞掉异常，又不会把日志刷满；
            # 真正意外的情况由 _status_loop 的 warning 兑底。
            log.debug("打印机 TCP 端口探测失败 (%s:%s)", PRINTER_IP, PRINTER_PORT,
                      exc_info=True)

        try:
            vals = snmp_get(list(SNMP_OIDS.values()))
            result["snmp_ok"] = True
            result["reachable"] = True
            result["page_count"] = vals.get(SNMP_OIDS["page_count"])
            result["panel"] = vals.get(SNMP_OIDS["panel"], "")
            ds = vals.get(SNMP_OIDS["device_status"])
            if isinstance(ds, int):
                result["state"] = DEVICE_STATES.get(ds, str(ds))
            else:
                result["state"] = str(ds)
            model = vals.get(SNMP_OIDS["model"])
            if model:
                result["model"] = model
        except Exception:
            # 同上：SNMP 超时在离线/不支持 SNMP 时属预期，用 debug 保留取证能力
            result["snmp_ok"] = False
            log.debug("SNMP 探测失败 (%s)", PRINTER_IP, exc_info=True)

        _status_cache.update(ts=time.time(), value=result)
        return result


def _kick_refresh() -> None:
    """起一个后台探测线程（同一时刻至多一个）；不阻塞调用方。"""
    global _refreshing
    with _refresh_lock:
        if _refreshing:
            return
        _refreshing = True

    def run() -> None:
        global _refreshing
        try:
            _fetch_status()
        finally:
            with _refresh_lock:
                _refreshing = False

    threading.Thread(target=run, daemon=True).start()


def _status_loop() -> None:
    while True:
        try:
            _fetch_status()
        except Exception:
            # 后台线程不退出（否则状态永远卡在旧值），且不能像以前那样静默吃掉
            log.warning("打印机状态轮询异常，继续下一轮", exc_info=True)
        time.sleep(STATUS_REFRESH)


def printer_status(force: bool = False) -> dict[str, Any]:
    """返回打印机状态（stale-while-revalidate：过期时回旧值并后台补测）。"""
    now = time.time()
    cached = _status_cache["value"]
    if cached and now - _status_cache["ts"] < STATUS_TTL:
        return cached
    if force:
        return _fetch_status()
    # 过期（或启动后还没测过）：立刻回旧值/占位值，后台补测
    _kick_refresh()
    return cached or {
        "reachable": False,
        "model": "TASKalfa 2011",
        "page_count": None,
        "panel": "",
        "state": "",
        "snmp_ok": False,
        "port_open": False,
    }
