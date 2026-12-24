#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
奥克斯（Broadlink 模块）空调 -> 巴法云 -> 米家 的独立服务（飞牛 fnOS 应用后端）。

- 直接通过局域网 Broadlink 协议控制空调（无需 Home Assistant / 无需 Mosquitto）
- 通过巴法云 MQTT 把空调同步到米家 / 小爱
- 在本机端口提供管理页面与 REST API（供飞牛桌面 iframe 打开）
"""

import argparse
import copy
import json
import logging
import os
import socket
import ssl
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ac_db  # noqa: E402

LOG_LINES = deque(maxlen=400)
LOG_LOCK = threading.Lock()


class RingHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with LOG_LOCK:
            LOG_LINES.append(msg)


def setup_logging(level="INFO"):
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    rh = RingHandler()
    rh.setFormatter(fmt)
    root.addHandler(rh)


log = logging.getLogger("auxbemfa")

MODE_TO_BL = {1: "AUTO", 2: "COOLING", 3: "HEATING", 4: "FAN", 5: "DRY"}
MODE_FROM_HA = {"auto": 1, "cool": 2, "heat": 3, "fan_only": 4, "dry": 5}
MODE_FROM_BL = {"AUTO": 1, "COOLING": 2, "HEATING": 3, "FAN": 4, "DRY": 5}
FAN_TO_BL = {0: "AUTO", 1: "LOW", 2: "MEDIUM", 3: "HIGH", 4: "HIGH", 5: "LOW"}
FAN_FROM_BL = {"AUTO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "TURBO": 4, "MUTE": 5, "NONE": 0}
SCHEDULE_MODE_NAMES = {1: "自动", 2: "制冷", 3: "制热", 4: "送风", 5: "除湿", 6: "睡眠"}
SCHEDULE_FAN_NAMES = {0: "自动", 1: "1档", 2: "2档", 3: "3档", 4: "4档", 5: "5档"}
STALE_SECONDS = 90
RECONNECT_BACKOFF = 300

controllers = {}
BY_TOPIC = {}
BY_MAC = {}
cfg = {}
bemfa = None
CONFIG_PATH = None
STATE_LOCK = threading.RLock()
SCHEDULE_RUNS = deque(maxlen=50)
SCHEDULE_RUN_LOCK = threading.Lock()
_SCHEDULE_LAST = {}
_SCHEDULER_STARTED = False


def scan_acs(timeout=4.0):
    """局域网广播发现 Broadlink 空调，返回 ip/mac/devtype/name（不做认证）。"""
    results = []
    try:
        tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tmp.connect(("8.8.8.8", 53))
        local_ip = tmp.getsockname()[0]
        tmp.close()
    except Exception:
        local_ip = "0.0.0.0"
    cs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    cs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    cs.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        cs.bind((local_ip if local_ip != "0.0.0.0" else "", 0))
    except Exception:
        cs.bind(("", 0))
    port = cs.getsockname()[1]
    now = datetime.now()
    packet = bytearray(0x30)
    tz = int(time.timezone / -3600)
    year = now.year
    if tz < 0:
        packet[0x08] = (0xFF + tz - 1) & 0xFF
        packet[0x09] = 0xFF
        packet[0x0A] = 0xFF
        packet[0x0B] = 0xFF
    else:
        packet[0x08] = tz
    packet[0x0C] = year & 0xFF
    packet[0x0D] = year >> 8
    packet[0x0E] = now.minute
    packet[0x0F] = now.hour
    packet[0x10] = int(str(year)[2:])
    packet[0x11] = now.isoweekday()
    packet[0x12] = now.day
    packet[0x13] = now.month
    parts = local_ip.split(".")
    if len(parts) == 4:
        for i, p in enumerate(parts):
            try:
                packet[0x18 + i] = int(p)
            except ValueError:
                pass
    packet[0x1C] = port & 0xFF
    packet[0x1D] = port >> 8
    packet[0x26] = 6
    ck = 0xBEEF
    for b in packet:
        ck += b
    ck &= 0xFFFF
    packet[0x20] = ck & 0xFF
    packet[0x21] = ck >> 8
    try:
        cs.sendto(packet, ("255.255.255.255", 80))
    except Exception as e:  # noqa: BLE001
        cs.close()
        return {"error": "广播发送失败: %s" % e, "devices": []}

    cs.settimeout(0.5)
    end = time.time() + timeout
    seen = set()
    while time.time() < end:
        try:
            data, addr = cs.recvfrom(1024)
        except socket.timeout:
            continue
        except Exception:  # noqa: BLE001
            break
        resp = bytearray(data)
        if len(resp) < 0x40:
            continue
        devtype = resp[0x34] | (resp[0x35] << 8)
        mac = bytes(resp[0x3A:0x40][::-1]).hex()
        if mac in seen:
            continue
        seen.add(mac)
        name = bytes(resp[0x40:]).split(b"\x00")[0].decode("utf-8", "ignore")
        results.append({"ip": addr[0], "mac": mac, "devtype": "0x%04x" % devtype, "name": name})
    cs.close()
    return {"error": "", "devices": results}


class DeviceController:
    def __init__(self, dev_cfg, poll_interval=10.0):
        self.name = dev_cfg.get("name") or dev_cfg.get("mac")
        self.ip = dev_cfg["ip"]
        self.port = int(dev_cfg.get("port", 80))
        self.mac = (dev_cfg["mac"] or "").lower().replace(":", "").replace("-", "").replace(" ", "")
        self.topic = dev_cfg["topic"]
        self.poll_interval = float(dev_cfg.get("poll_interval", poll_interval))
        self.dev = None
        self.lock = threading.RLock()
        self.status = {}
        self.online = False
        self.last_ok = 0.0
        self.last_pub = None
        self.stop_flag = False
        self.thread = None
        self._last_auth_log = 0.0
        self._last_reconnect = 0.0
        self.last_error = ""

    def start(self):
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _ensure(self):
        if self.dev is not None:
            return True
        try:
            self.dev = ac_db.gendevice(
                0x4E2A, (self.ip, self.port), bytearray.fromhex(self.mac), name=self.name, update_interval=0
            )
            log.info("已连接空调 %s (%s:%s)", self.name, self.ip, self.port)
            self.last_error = ""
            return True
        except ac_db.AuthError as e:
            self.last_error = "认证失败（设备可能被 AC Freedom / 旧HA 占用，需释放）"
            now = time.time()
            if now - self._last_auth_log > 60:
                self._last_auth_log = now
                log.warning(
                    "空调 %s (%s) 认证失败：设备很可能仍被「AC Freedom App」或旧 HA 占用（同一模块只允许一个控制端）。"
                    "请先在 App 里释放该设备后再试。细节: %s",
                    self.name,
                    self.ip,
                    e,
                )
            self.dev = None
            return False
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)
            now = time.time()
            if now - self._last_auth_log > 60:
                self._last_auth_log = now
                log.warning("连接空调 %s (%s:%s) 失败: %s", self.name, self.ip, self.port, e)
            self.dev = None
            return False

    def _loop(self):
        while not self.stop_flag:
            try:
                ok = False
                with self.lock:
                    if self._ensure():
                        st = self.dev.get_ac_status()
                        if st:
                            self.status = st
                            self.online = True
                            self.last_ok = time.time()
                            self.last_error = ""
                            ok = True
                        elif time.time() - self.last_ok > STALE_SECONDS:
                            now = time.time()
                            self.last_error = "设备暂无响应，正在自动重连"
                            if self.dev is not None and now - self._last_reconnect > RECONNECT_BACKOFF:
                                self._last_reconnect = now
                                log.warning("空调 %s 状态查询无有效响应，尝试重新连接", self.name)
                                self.dev = None
                if ok:
                    self._publish_state()
                elif time.time() - self.last_ok > STALE_SECONDS:
                    self.online = False
            except Exception as e:  # noqa: BLE001
                log.warning("轮询 %s 失败: %s", self.name, e)
                if time.time() - self.last_ok > STALE_SECONDS:
                    self.online = False
                self.dev = None
            time.sleep(self.poll_interval)

    def mode_code(self):
        st = self.status
        if str(st.get("sleep", "")).upper() == "ON":
            return 6
        if st.get("mode_homeassistant"):
            c = MODE_FROM_HA.get(str(st["mode_homeassistant"]).lower())
            if c:
                return c
        if st.get("mode"):
            c = MODE_FROM_BL.get(str(st["mode"]).upper())
            if c:
                return c
        return 1

    def payload(self):
        st = self.status
        if not st:
            return None
        power = str(st.get("power", "")).upper()
        if not power:
            return None
        if power == "OFF":
            return "off"
        if "temp" not in st:
            return None
        try:
            temp = int(round(float(st["temp"])))
        except (TypeError, ValueError):
            return None
        temp = max(16, min(32, temp))
        fan = FAN_FROM_BL.get(str(st.get("fanspeed", "AUTO")).upper(), 0)
        return "on#%d#%d#%d" % (self.mode_code(), temp, fan)

    def _publish_state(self):
        if bemfa is None:
            return
        payload = self.payload()
        if payload is None or payload == self.last_pub:
            return
        self.last_pub = payload
        bemfa.publish(self.topic + "/up", payload, qos=1)
        log.info("→ 巴法 %s/up : %s", self.topic, payload)

    def _set_status(self, st):
        if st:
            self.status = st
            self.online = True
            self.last_ok = time.time()

    def apply(self, power=None, mode=None, temp=None, fan=None):
        with self.lock:
            if not self._ensure():
                return False
            try:
                st = None
                if power is not None:
                    if str(power).lower() == "off":
                        self._set_status(self.dev.switch_off())
                        return True
                    st = self.dev.switch_on()
                    self._set_status(st)
                if mode is not None:
                    m = int(mode)
                    if m == 6:
                        st = self.dev.set_sleep("ON")
                    elif m == 7:
                        st = self.dev.set_sleep("OFF")
                        st = self.dev.set_mode("AUTO")
                    else:
                        self.dev.set_sleep("OFF")
                        bl = MODE_TO_BL.get(m)
                        st = self.dev.set_mode(bl) if bl else st
                    self._set_status(st)
                if temp is not None:
                    t = max(16.0, min(32.0, float(temp)))
                    st = self.dev.set_temperature(t)
                    self._set_status(st)
                if fan is not None:
                    bl = FAN_TO_BL.get(int(fan))
                    if bl:
                        st = self.dev.set_fanspeed(bl)
                        self._set_status(st)
                self._publish_state()
                return True
            except Exception as e:  # noqa: BLE001
                log.warning("控制 %s 失败: %s", self.name, e)
                self.dev = None
                return False

    def api(self):
        st = self.status or {}
        return {
            "name": self.name,
            "mac": self.mac,
            "ip": self.ip,
            "topic": self.topic,
            "port": self.port,
            "online": bool(self.online and (time.time() - self.last_ok < STALE_SECONDS)),
            "last_ok": self.last_ok,
            "power": "on" if str(st.get("power", "")).upper() == "ON" else "off",
            "mode": self.mode_code(),
            "temp": st.get("temp"),
            "ambient": st.get("ambient_temp"),
            "fan": FAN_FROM_BL.get(str(st.get("fanspeed", "")).upper(), 0),
            "sleep": str(st.get("sleep", "")).upper() == "ON",
            "error": self.last_error,
            "raw": {k: st.get(k) for k in ("power", "mode", "mode_homeassistant", "fanspeed", "sleep")},
        }


def mask(uid):
    uid = uid or ""
    return uid[:4] + "****" + uid[-4:] if len(uid) > 8 else "****"


def state_json():
    with SCHEDULE_RUN_LOCK:
        runs = list(reversed(SCHEDULE_RUNS))
    return {
        "ok": True,
        "bemfa": {"connected": bool(bemfa.is_connected()) if bemfa else False},
        "devices": [c.api() for c in controllers.values()],
        "schedule_runs": runs,
        "ts": time.time(),
    }


def config_public():
    with STATE_LOCK:
        b = cfg.get("bemfa", {})
        devs = []
        for d in cfg.get("devices", []):
            devs.append(
                {
                    "name": d.get("name", ""),
                    "ip": d.get("ip", ""),
                    "mac": d.get("mac", ""),
                    "port": d.get("port", 80),
                    "topic": d.get("topic", ""),
                    "enabled": bool(d.get("enabled", True)),
                }
            )
        if not devs:
            for c in controllers.values():
                devs.append({"name": c.name, "ip": c.ip, "mac": c.mac, "port": c.port, "topic": c.topic, "enabled": True})
        return {
            "bemfa": {
                "uid": b.get("uid", ""),
                "host": b.get("host", "bemfa.com"),
                "port": b.get("port", 9503),
                "tls": bool(b.get("tls", True)),
            },
            "poll_interval": cfg.get("poll_interval", 10),
            "devices": devs,
            "schedules": copy.deepcopy(cfg.get("schedules", [])),
        }


def probe_ac(ip, mac, port=80, timeout=3.0):
    """对单台空调做一次底层认证握手，返回可读的诊断细节（用于定位为什么连不上）。"""
    mac = (mac or "").lower().replace(":", "").replace("-", "").replace(" ", "")
    info = {"ip": ip, "mac": mac, "port": int(port)}
    try:
        macbytes = bytearray.fromhex(mac)
    except Exception:
        info.update({"ok": False, "stage": "mac", "error": "MAC 格式错误"})
        return info
    if len(macbytes) != 6:
        info.update({"ok": False, "stage": "mac", "error": "MAC 必须是 6 字节(12 位十六进制)"})
        return info
    try:
        dev = ac_db.device(host=(ip, int(port)), mac=macbytes, timeout=timeout, devtype=0x4E2A)
    except Exception as e:  # noqa: BLE001
        info.update({"ok": False, "stage": "init", "error": "%s: %s" % (type(e).__name__, e)})
        return info
    payload = bytearray(0x50)
    for i in range(0x04, 0x13):
        payload[i] = 0x31
    payload[0x1E] = 0x01
    payload[0x2D] = 0x01
    for off, ch in zip(range(0x30, 0x37), b"Test  1"):
        payload[off] = ch
    try:
        resp = dev.send_packet(0x65, payload)
    except Exception as e:  # noqa: BLE001
        info.update(
            {
                "ok": False,
                "stage": "send",
                "error": "%s: %s" % (type(e).__name__, e),
                "hint": "无响应：多半是不同网段/防火墙/模块没联网；若刚断电重启请等 1~2 分钟再试",
            }
        )
        return info
    finally:
        pass
    info["ok"] = True
    info["stage"] = "recv"
    info["response_len"] = len(resp)
    if len(resp) >= 0x24:
        info["err_code"] = resp[0x22] | (resp[0x23] << 8)
    enc = bytes(resp[0x38:]) if len(resp) > 0x38 else b""
    info["enc_len"] = len(enc)
    info["enc_ok16"] = (len(enc) > 0 and len(enc) % 16 == 0)
    if info["enc_ok16"]:
        try:
            dec = dev.decrypt(enc)
            info["dec_len"] = len(dec)
            key = dec[0x04:0x14]
            info["key_len"] = len(key)
            info["auth_ok"] = (len(key) > 0 and len(key) % 16 == 0)
        except Exception as e:  # noqa: BLE001
            info["decrypt_error"] = "%s: %s" % (type(e).__name__, e)
    info["resp_hex"] = bytes(resp[:0x60]).hex()

    if info.get("err_code"):
        info["hint"] = "设备返回错误码 %d：通常是被占用/认证失败" % info["err_code"]
    elif not info["enc_ok16"]:
        info["hint"] = "响应长度异常(enc_len=%d)：设备可能返回错误包 / 不是该协议 / 被锁" % len(enc)
    elif not info.get("auth_ok"):
        info["hint"] = "解密后密钥长度=%s：认证密码不匹配（模块被 AC Freedom 改过密码/仍锁定）" % info.get("key_len")
    else:
        info["hint"] = "认证握手看起来成功；若应用仍失败，检查 MAC/IP/端口或并发占用"
    return info


def probe_endpoint_payload(obj):
    mac = str(obj.get("mac", "")).lower()
    ip = str(obj.get("ip", "")).strip()
    port = obj.get("port", 80)
    if not ip:
        for d in cfg.get("devices", []):
            if (d.get("mac") or "").lower() == mac:
                ip = d.get("ip", "")
                port = d.get("port", 80)
                break
    if not ip:
        return {"ok": False, "error": "找不到该设备的 IP"}
    info = probe_ac(ip, mac, port)
    log.warning("探测 %s(%s): %s", ip, mac, json.dumps(info, ensure_ascii=False))
    return info


def diag_json():
    devs = []
    for d in cfg.get("devices", []):
        mac = (d.get("mac") or "").lower()
        c = controllers.get(mac)
        devs.append(
            {
                "name": d.get("name", ""),
                "ip": d.get("ip", ""),
                "mac": mac,
                "topic": d.get("topic", ""),
                "enabled": bool(d.get("enabled", True)),
                "ac_connected": bool(c and c.dev is not None),
                "ac_online": bool(c and c.online and (time.time() - c.last_ok < STALE_SECONDS)),
                "last_error": c.last_error if c else ("" if d.get("enabled", True) else "已停用"),
            }
        )
    return {"bemfa_connected": bool(bemfa and bemfa.is_connected()), "devices": devs}


def publish_test(mac):
    dev = None
    for d in cfg.get("devices", []):
        if (d.get("mac") or "").lower() == mac:
            dev = d
            break
    if not dev:
        return False, "unknown device"
    if not bemfa or not bemfa.is_connected():
        return False, "巴法云未连接"
    topic = dev.get("topic", "")
    bemfa.publish(topic + "/up", "on#2#26#3", qos=1)
    log.info("测试：→ 巴法 %s/up : on#2#26#3", topic)
    return True, ""


def _write_cfg():
    with STATE_LOCK:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        uid_env = os.environ.get("TRIM_UID")
        if uid_env:
            try:
                os.chown(CONFIG_PATH, int(uid_env), int(os.environ.get("TRIM_GID", uid_env)))
            except Exception:
                pass


def _normalize_devices(raw):
    devices = []
    seen = set()
    for d in raw or []:
        mac = str(d.get("mac", "")).lower().replace(":", "").replace("-", "").replace(" ", "")
        if not mac or mac in seen:
            continue
        seen.add(mac)
        devices.append(
            {
                "name": str(d.get("name") or "空调"),
                "ip": str(d.get("ip", "")).strip(),
                "mac": mac,
                "port": int(d.get("port") or 80),
                "topic": str(d.get("topic") or "ac005").strip(),
                "enabled": bool(d.get("enabled", True)),
            }
        )
    return devices


def _normalize_macs(raw):
    macs = []
    for m in raw or []:
        mac = str(m or "").lower().replace(":", "").replace("-", "").replace(" ", "")
        if mac and mac not in macs:
            macs.append(mac)
    return macs


def _normalize_schedules(raw):
    """清洗定时任务；无效项丢弃，缺失 id 的自动编号。"""
    items = [t for t in (raw or []) if isinstance(t, dict)]
    max_id = 0
    for t in items:
        try:
            tid = int(t.get("id") or 0)
        except (TypeError, ValueError):
            tid = 0
        if tid > max_id:
            max_id = tid
    next_id = max_id + 1
    used = set()
    result = []
    for t in items:
        try:
            tid = int(t.get("id") or 0)
        except (TypeError, ValueError):
            tid = 0
        if tid <= 0 or tid in used:
            tid = next_id
            next_id += 1
        used.add(tid)

        macs = _normalize_macs(t.get("macs"))
        if not macs:
            continue

        action = str(t.get("action") or "on").lower()
        if action not in ("on", "off"):
            continue

        time_text = str(t.get("time") or "").strip()
        try:
            time_text = datetime.strptime(time_text, "%H:%M").strftime("%H:%M")
        except ValueError:
            continue

        mode = str(t.get("mode") or "weekday").lower()
        if mode not in ("weekday", "calendar"):
            continue

        weekdays = []
        days = []
        if mode == "weekday":
            for d in t.get("weekdays") or []:
                try:
                    d = int(d)
                except (TypeError, ValueError):
                    continue
                if 1 <= d <= 7 and d not in weekdays:
                    weekdays.append(d)
            weekdays.sort()
            if not weekdays:
                continue
        else:
            for d in t.get("days") or []:
                try:
                    d = int(d)
                except (TypeError, ValueError):
                    continue
                if 1 <= d <= 31 and d not in days:
                    days.append(d)
            days.sort()
            if not days:
                continue

        try:
            auto_off = int(t.get("auto_off_minutes") or 0)
        except (TypeError, ValueError):
            auto_off = 0
        auto_off = max(0, min(1440, auto_off))
        if action == "off":
            auto_off = 0

        has_ac_settings = any(t.get(k) is not None for k in ("ac_mode", "temp", "fan"))
        if has_ac_settings:
            try:
                ac_mode = int(t.get("ac_mode") if t.get("ac_mode") is not None else 1)
            except (TypeError, ValueError):
                ac_mode = 1
            if ac_mode < 1 or ac_mode > 6:
                ac_mode = 1

            try:
                temp = int(t.get("temp") if t.get("temp") is not None else 26)
            except (TypeError, ValueError):
                temp = 26
            temp = max(16, min(32, temp))

            try:
                fan = int(t.get("fan") if t.get("fan") is not None else 0)
            except (TypeError, ValueError):
                fan = 0
            if fan < 0 or fan > 5:
                fan = 0
        else:
            ac_mode = None
            temp = None
            fan = None

        result.append(
            {
                "id": tid,
                "name": str(t.get("name") or "").strip() or "定时任务",
                "macs": macs,
                "action": action,
                "time": time_text,
                "enabled": bool(t.get("enabled", True)),
                "mode": mode,
                "weekdays": weekdays,
                "days": days,
                "auto_off_minutes": auto_off,
                "ac_mode": ac_mode,
                "temp": temp,
                "fan": fan,
            }
        )
    return result


def _normalize_pending_offs(raw):
    result = []
    for p in raw or []:
        if not isinstance(p, dict):
            continue
        try:
            due = float(p.get("due"))
        except (TypeError, ValueError):
            continue
        macs = _normalize_macs(p.get("macs"))
        if not macs:
            continue
        result.append(
            {
                "id": str(p.get("id") or uuid.uuid4().hex),
                "due": due,
                "macs": macs,
                "name": str(p.get("name") or "").strip() or "定时任务",
            }
        )
    return result


def save_bemfa(obj):
    """只保存巴法云部分，保留空调设备配置。"""
    global cfg
    with STATE_LOCK:
        b = obj.get("bemfa") or {}
        uid = str(b.get("uid", "")).strip() or cfg.get("bemfa", {}).get("uid", "")
        try:
            port = int(b.get("port") or 9503)
        except ValueError:
            port = 9503
        cfg.setdefault("bemfa", {})
        cfg["bemfa"] = {
            "uid": uid,
            "host": str(b.get("host") or "bemfa.com").strip(),
            "port": port,
            "tls": bool(b.get("tls", True)),
        }
        cfg.setdefault("poll_interval", 10)
        cfg.setdefault("devices", [])
        cfg.setdefault("schedules", [])
        cfg.setdefault("pending_offs", [])
        _write_cfg()
        return cfg["bemfa"]


def save_devices(obj):
    """只保存空调设备部分，保留巴法云配置。"""
    global cfg
    with STATE_LOCK:
        cfg["devices"] = _normalize_devices(obj.get("devices"))
        try:
            cfg["poll_interval"] = float(obj.get("poll_interval") or 10)
        except ValueError:
            cfg["poll_interval"] = 10.0
        cfg.setdefault(
            "bemfa", {"uid": "", "host": "bemfa.com", "port": 9503, "tls": True}
        )
        cfg.setdefault("schedules", [])
        cfg.setdefault("pending_offs", [])
        _write_cfg()
        return cfg["devices"]


def save_config(obj):
    with STATE_LOCK:
        save_bemfa(obj)
        save_devices(obj)
        return cfg


def save_schedules(obj):
    """只保存定时任务；热更新，不重启服务。"""
    global cfg
    raw = obj.get("schedules") if isinstance(obj, dict) else obj
    schedules = _normalize_schedules(raw)
    with STATE_LOCK:
        cfg.setdefault("bemfa", {"uid": "", "host": "bemfa.com", "port": 9503, "tls": True})
        cfg.setdefault("poll_interval", 10)
        cfg.setdefault("devices", [])
        cfg.setdefault("pending_offs", [])
        cfg["schedules"] = schedules
        _write_cfg()
    return copy.deepcopy(schedules)


def reset_config():
    """恢复出厂：清空巴法云与空调配置（供『关于』页手动触发）。"""
    global cfg
    with STATE_LOCK:
        cfg = {
            "bemfa": {"uid": "", "host": "bemfa.com", "port": 9503, "tls": True},
            "poll_interval": 10,
            "devices": [],
            "schedules": [],
            "pending_offs": [],
        }
        _write_cfg()
        return cfg


def about_json():
    data = {
        "name": "奥克斯空调 · 设备桥",
        "desc": "把奥克斯（Broadlink 模块）空调直接接入米家/小爱，无需 Home Assistant。",
        "author": "—",
        "url": "",
        "version": "",
        "license": "MIT",
    }
    path = os.path.join(HERE, "about.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data.update(json.load(f))
        except Exception:
            pass
    return data


def _record_schedule_run(ok, text):
    with SCHEDULE_RUN_LOCK:
        SCHEDULE_RUNS.append({"ts": time.time(), "ok": bool(ok), "text": str(text)})


def _schedule_success(name, device_name, action, suffix=""):
    verb = "开机" if action == "on" else "关机"
    text = "「%s」执行成功：%s 已%s%s" % (name, device_name, verb, suffix)
    log.info("定时任务%s", text)
    _record_schedule_run(True, text)


def _schedule_failure(name, device_name, action, reason):
    verb = "开机" if action == "on" else "关机"
    text = "「%s」执行失败：%s %s" % (name, device_name, reason or (verb + "控制未成功"))
    log.warning("定时任务%s", text)
    _record_schedule_run(False, text)


def _delayed_off_success(name, device_name):
    text = "「%s」延时关机成功：%s 已关机" % (name, device_name)
    log.info("定时任务%s", text)
    _record_schedule_run(True, text)


def _delayed_off_failure(name, device_name, reason):
    text = "「%s」延时关机失败：%s %s" % (name, device_name, reason or "控制未成功")
    log.warning("定时任务%s", text)
    _record_schedule_run(False, text)


def _schedule_device_name(mac):
    with STATE_LOCK:
        for d in cfg.get("devices", []):
            if (d.get("mac") or "").lower() == mac:
                return d.get("name") or mac
    return "设备（%s）" % mac


def _add_pending_off(name, macs, minutes):
    entry = {
        "id": uuid.uuid4().hex,
        "due": time.time() + minutes * 60,
        "macs": list(macs),
        "name": name,
    }
    with STATE_LOCK:
        cfg.setdefault("pending_offs", []).append(entry)
        _write_cfg()
    log.info("定时任务「%s」已安排 %d 分钟后自动关机（%d 台）", name, minutes, len(macs))


def _schedule_settings_text(t):
    if t.get("ac_mode") is None and t.get("temp") is None and t.get("fan") is None:
        return ""
    mode = SCHEDULE_MODE_NAMES.get(int(t.get("ac_mode") if t.get("ac_mode") is not None else 1), "自动")
    temp = int(t.get("temp") if t.get("temp") is not None else 26)
    fan = SCHEDULE_FAN_NAMES.get(int(t.get("fan") if t.get("fan") is not None else 0), "自动")
    return "%s %d°C %s" % (mode, temp, fan)


def _execute_schedule(t):
    action = t.get("action")
    name = t.get("name") or "定时任务"
    has_ac_settings = not (t.get("ac_mode") is None and t.get("temp") is None and t.get("fan") is None)
    suffix = ("（%s）" % _schedule_settings_text(t)) if action == "on" and has_ac_settings else ""
    success_macs = []
    for mac in t.get("macs") or []:
        c = BY_MAC.get(mac)
        if c is None:
            _schedule_failure(name, _schedule_device_name(mac), action, "已停用或不存在")
            continue
        if action == "on":
            if has_ac_settings:
                ok = c.apply(power="on", mode=t.get("ac_mode"), temp=t.get("temp"), fan=t.get("fan"))
            else:
                ok = c.apply(power="on")
        else:
            ok = c.apply(power="off")
        if ok:
            _schedule_success(name, c.name, action, suffix)
            success_macs.append(mac)
        else:
            _schedule_failure(name, c.name, action, c.last_error or "控制未成功")
    if action == "on":
        minutes = int(t.get("auto_off_minutes") or 0)
        if minutes > 0 and success_macs:
            _add_pending_off(name, success_macs, minutes)


def _execute_pending_off(p):
    name = p.get("name") or "定时任务"
    for mac in p.get("macs") or []:
        c = BY_MAC.get(mac)
        if c is None:
            _delayed_off_failure(name, _schedule_device_name(mac), "已停用或不存在")
            continue
        ok = c.apply(power="off")
        if ok:
            _delayed_off_success(name, c.name)
        else:
            _delayed_off_failure(name, c.name, c.last_error or "控制未成功")
    with STATE_LOCK:
        cfg["pending_offs"] = [x for x in cfg.get("pending_offs", []) if x.get("id") != p.get("id")]
        _write_cfg()


def _scheduler_tick():
    now = datetime.now()
    now_hm = now.strftime("%H:%M")
    now_key = now.strftime("%Y-%m-%d %H:%M")
    with STATE_LOCK:
        schedules = copy.deepcopy(cfg.get("schedules", []))
        pending = copy.deepcopy(cfg.get("pending_offs", []))
    for p in pending:
        try:
            due = float(p.get("due", 0))
        except (TypeError, ValueError):
            due = 0
        if due <= time.time():
            _execute_pending_off(p)
    for t in schedules:
        if not t.get("enabled", True):
            continue
        if t.get("time") != now_hm:
            continue
        if t.get("mode") == "weekday":
            if now.isoweekday() not in (t.get("weekdays") or []):
                continue
        elif t.get("mode") == "calendar":
            if now.day not in (t.get("days") or []):
                continue
        else:
            continue
        key = "%s|%s" % (t.get("id"), now_key)
        if _SCHEDULE_LAST.get(t.get("id")) == key:
            continue
        _SCHEDULE_LAST[t.get("id")] = key
        _execute_schedule(t)


def _scheduler_loop():
    log.info("定时调度已启动")
    while True:
        try:
            _scheduler_tick()
        except Exception:  # noqa: BLE001
            log.exception("定时调度异常")
        time.sleep(5)


def start_scheduler():
    global _SCHEDULER_STARTED
    if _SCHEDULER_STARTED:
        return
    _SCHEDULER_STARTED = True
    threading.Thread(target=_scheduler_loop, name="schedule", daemon=True).start()


def schedule_restart(delay=0.8):
    def _do():
        try:
            log.info("正在重启服务以应用新配置")
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:  # noqa: BLE001
            log.warning("重启服务失败: %s", e)

    threading.Timer(delay, _do).start()


def apply_command(c, payload):
    payload = payload.strip()
    if payload.startswith("{"):
        obj = json.loads(payload)
        on = obj.get("on")
        if on is False:
            c.apply(power="off")
            return
        c.apply(
            power="on" if on is True else None,
            mode=int(obj["mode"]) if obj.get("mode") is not None else None,
            temp=obj.get("t") if obj.get("t") is not None else None,
            fan=int(obj["fan"]) if obj.get("fan") is not None else None,
        )
        return
    parts = [p.strip() for p in payload.split("#")]
    action = parts[0].lower()
    if action in ("off", "0"):
        c.apply(power="off")
        return
    if action not in ("on", "1"):
        log.warning("未知空调指令: %r", payload)
        return
    mode = int(parts[1]) if len(parts) > 1 and parts[1] != "" else None
    temp = parts[2] if len(parts) > 2 and parts[2] != "" else None
    fan = int(parts[3]) if len(parts) > 3 and parts[3] != "" else None
    c.apply(power="on", mode=mode, temp=temp, fan=fan)


def on_bemfa_connect(client, userdata, flags, rc):
    log.info("巴法云 MQTT 已连接 rc=%s", rc)
    for c in controllers.values():
        client.subscribe(c.topic, qos=1)
        client.subscribe(c.topic + "/set", qos=1)
        log.info("订阅 %s 与 %s/set", c.topic, c.topic)
    for c in controllers.values():
        c._publish_state()


def on_bemfa_message(client, userdata, msg):
    try:
        topic = msg.topic
        base = topic[:-4] if topic.endswith("/set") else topic
        c = BY_TOPIC.get(base)
        if not c:
            return
        payload = msg.payload.decode("utf-8", "ignore").strip()
        if not payload:
            return
        log.info("← 米家/巴法 %s : %s", topic, payload)
        apply_command(c, payload)
    except Exception:  # noqa: BLE001
        log.exception("处理巴法消息失败")


class Handler(BaseHTTPRequestHandler):
    server_version = "AUXBemfa/1.0"

    def log_message(self, fmt, *args):
        log.debug("http " + (fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception:
                self._send(500, "index.html missing", "text/plain; charset=utf-8")
        elif path == "/api/state":
            self._send(200, json.dumps(state_json(), ensure_ascii=False))
        elif path == "/api/logs":
            with LOG_LOCK:
                lines = list(LOG_LINES)[-120:]
            self._send(200, json.dumps({"lines": lines}, ensure_ascii=False))
        elif path == "/api/config":
            self._send(200, json.dumps(config_public(), ensure_ascii=False))
        elif path == "/api/about":
            self._send(200, json.dumps(about_json(), ensure_ascii=False))
        elif path == "/api/diag":
            self._send(200, json.dumps(diag_json(), ensure_ascii=False))
        elif path == "/api/scan":
            self._send(200, json.dumps(scan_acs(), ensure_ascii=False))
        elif path == "/api/health":
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/schedules":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n).decode("utf-8") if n else "{}"
                obj = json.loads(body or "{}")
                schedules = save_schedules(obj)
                self._send(200, json.dumps({"ok": True, "schedules": schedules}, ensure_ascii=False))
            except Exception as e:  # noqa: BLE001
                log.warning("保存定时任务失败: %s", e)
                self._send(500, json.dumps({"error": str(e)}))
            return
        if path == "/api/reset":
            try:
                reset_config()
                self._send(200, json.dumps({"ok": True}))
                schedule_restart(0.8)
            except Exception as e:  # noqa: BLE001
                log.warning("重置配置失败: %s", e)
                self._send(500, json.dumps({"error": str(e)}))
            return
        if path in ("/api/bemfa", "/api/devices", "/api/config", "/api/settings"):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n).decode("utf-8") if n else "{}"
                obj = json.loads(body or "{}")
                if path == "/api/bemfa":
                    save_bemfa(obj)
                elif path == "/api/devices":
                    save_devices(obj)
                else:
                    save_config(obj)
                self._send(200, json.dumps({"ok": True}))
                schedule_restart(0.8)
            except Exception as e:  # noqa: BLE001
                log.warning("保存配置失败: %s", e)
                self._send(500, json.dumps({"error": str(e)}))
            return
        if path != "/api/control":
            if path == "/api/test":
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(n).decode("utf-8") if n else "{}"
                    obj = json.loads(body or "{}")
                    ok, err = publish_test(str(obj.get("mac", "")).lower())
                    self._send(200, json.dumps({"ok": ok, "error": err}, ensure_ascii=False))
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"error": str(e)}))
                return
            if path == "/api/probe":
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(n).decode("utf-8") if n else "{}"
                    obj = json.loads(body or "{}")
                    self._send(200, json.dumps(probe_endpoint_payload(obj), ensure_ascii=False))
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"error": str(e)}))
                return
            self._send(404, json.dumps({"error": "not found"}))
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n).decode("utf-8") if n else "{}"
            obj = json.loads(body or "{}")
            mac = str(obj.get("mac", "")).lower()
            c = BY_MAC.get(mac)
            if not c:
                self._send(404, json.dumps({"error": "unknown device"}))
                return
            ok = c.apply(
                power=obj.get("power"),
                mode=obj.get("mode"),
                temp=obj.get("temp"),
                fan=obj.get("fan"),
            )
            self._send(200, json.dumps({"ok": bool(ok)}))
        except Exception as e:  # noqa: BLE001
            log.warning("控制请求失败: %s", e)
            self._send(500, json.dumps({"error": str(e)}))


def main():
    ap = argparse.ArgumentParser(description="AUX -> Bemfa -> Mi Home service")
    ap.add_argument("--config", required=True)
    ap.add_argument("--port", type=int, default=int(os.environ.get("TRIM_SERVICE_PORT", "18087")))
    ap.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = ap.parse_args()
    setup_logging(args.log_level)

    global cfg, bemfa, CONFIG_PATH
    CONFIG_PATH = args.config
    cfg = {
        "bemfa": {"uid": "", "host": "bemfa.com", "port": 9503, "tls": True},
        "poll_interval": 10,
        "devices": [],
        "schedules": [],
        "pending_offs": [],
    }
    if os.path.exists(args.config):
        try:
            with open(args.config, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:  # noqa: BLE001
            log.warning("读取配置失败，使用空配置: %s", e)
    with STATE_LOCK:
        cfg.setdefault("bemfa", {"uid": "", "host": "bemfa.com", "port": 9503, "tls": True})
        cfg.setdefault("poll_interval", 10)
        cfg.setdefault("devices", [])
        cfg.setdefault("schedules", [])
        cfg.setdefault("pending_offs", [])
        cfg["schedules"] = _normalize_schedules(cfg.get("schedules", []))
        cfg["pending_offs"] = _normalize_pending_offs(cfg.get("pending_offs", []))

    b = cfg.get("bemfa", {})
    poll_interval = float(cfg.get("poll_interval", 10))

    seen_mac = set()
    for d in cfg.get("devices", []):
        if d.get("enabled", True) is False:
            log.info("已停用空调，跳过: %s", d.get("name", d.get("mac")))
            continue
        dmac = (d.get("mac") or "").lower()
        if dmac in seen_mac:
            log.warning("配置里有重复的空调 MAC %s，已忽略重复项（同一台只能有一个控制器）", dmac)
            continue
        seen_mac.add(dmac)
        c = DeviceController(d, poll_interval=poll_interval)
        controllers[c.mac] = c
        BY_TOPIC[c.topic] = c
        BY_MAC[c.mac] = c

    for c in controllers.values():
        c.start()

    if b.get("uid"):
        bemfa = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
            client_id=b.get("uid"),
            clean_session=True,
        )
        if b.get("tls", True):
            bemfa.tls_set(cert_reqs=ssl.CERT_REQUIRED)
            bemfa.tls_insecure_set(False)
        bemfa.on_connect = on_bemfa_connect
        bemfa.on_message = on_bemfa_message
        bemfa.reconnect_delay_set(1, 60)
        try:
            bemfa.connect_async(b.get("host", "bemfa.com"), int(b.get("port", 9503)), 60)
            bemfa.loop_start()
            log.info("正在连接巴法云 %s:%s", b.get("host", "bemfa.com"), b.get("port", 9503))
        except Exception as e:  # noqa: BLE001
            log.error("启动巴法云连接失败: %s", e)
    else:
        log.warning("尚未配置巴法云私钥，请打开管理页面填写「应用设置」")

    start_scheduler()
    log.info("设备数量: %d", len(controllers))
    log.info("定时任务数量: %d", len(cfg.get("schedules", [])))
    log.info("管理页面: http://0.0.0.0:%s/", args.port)
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
