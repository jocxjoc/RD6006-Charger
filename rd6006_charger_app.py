#!/usr/bin/env python3
"""
RD6006 EFB Smart Charger - Web App
Motolite Excel 3SM EFB (12V, 85Ah) - 4-stage charge + float maintainer

Run:     python3 rd6006_charger_app.py   (Windows: py rd6006_charger_app.py)
         Optional: --server-ip 192.168.1.20  --device-ip 192.168.1.225  (both can also be
         typed in the web page; they are remembered in ~/.rd6006_charger.json)
Also includes one-time Wi-Fi setup for the RD6006 module (ESP-Touch), so no vendor software is needed.

No third-party packages needed (USB mode additionally needs `pip install rd6006`).

Why a local server? A browser page cannot open raw TCP sockets to the RD6006,
so this script talks Modbus to the PSU and serves the dashboard to your browser.
Leave this script running on the PC while a charge is in progress.

Fixes vs v3: the original main() passed a non-existent `wifi_port=WIFI_LISTEN_PORT`
(crash on start); WIFI_CLIENT reconnect used the server socket (crash on a dropped
link); Modbus replies are now length/CRC-checked.

Changes in this version:
- "Send Wi-Fi settings" returns instantly (BSSID/IP detection moved off the request
  thread) and the ESP-Touch packets are paced one every 8 ms like the Espressif
  reference (the old code sent them in bursts, which the module often missed).
- Setup finishes as soon as the module is seen: either its ESP-Touch ack, or it
  dialling this computer's server port. Its IP is filled in automatically.
- Server IP (this computer) and RD6006 IP are plain settings: auto-detected on any
  Windows / macOS / Linux machine, overridable in the page or with --server-ip /
  --device-ip, and remembered between runs. Charge presets no longer overwrite them.
"""

import argparse
import csv
import ipaddress
import json
import os
import platform
import re
import signal
import socket
import struct
import subprocess
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import List, Optional

# ==============================================================================
# DEFAULTS (all editable in the web UI while idle)
# ==============================================================================
def default_usb_port():
    system = platform.system()
    if system == "Windows":
        return "COM3"
    return "/dev/tty.usbserial" if system == "Darwin" else "/dev/ttyUSB0"


# Network settings that belong to this computer / this PSU, not to a charge preset.
NET_KEYS = ("mode", "client_ip", "client_port", "server_ip", "server_port", "usb_port")
SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".rd6006_charger.json")

DEFAULTS = {
    "mode": "WIFI_SERVER",        # WIFI_CLIENT | WIFI_SERVER | USB
    "client_ip": "192.168.1.225",   # RD6006's own IP ("connect to IP" mode); auto-filled after Wi-Fi setup
    "client_port": 8080,
    "server_ip": "",                # this computer's IP as the RD6006 should see it; "" = auto-detect
    "server_port": 8080,
    "usb_port": default_usb_port(),
    "start_at_float": False,
    "hold_float": True,
    "log_csv": True,
    "soft_v": 13.80, "soft_i": 1.50, "soft_max_min": 15,
    "bulk_v": 14.40, "bulk_i": 4.50, "bulk_max_min": 360,
    "absorb_v": 14.40, "absorb_i": 4.50, "absorb_cutoff_i": 0.85, "absorb_max_min": 240,
    "float_v": 13.60, "float_i": 1.00,
}

# Hard safety limits enforced on the server, whatever the browser sends.
LIMITS = {"v_max": 14.80, "i_max": 8.00}

LOG_DIR = os.path.join(os.path.expanduser("~"), "RD6006 Charger Logs")
SAMPLE_SEC = 10
FLOAT_SAMPLE_SEC = 15


def load_saved_settings():
    """Merge ~/.rd6006_charger.json (network settings only) into DEFAULTS."""
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except Exception:
        return
    for k in NET_KEYS:
        if k in saved and type(saved[k]) is type(DEFAULTS[k]):
            DEFAULTS[k] = saved[k]


def remember_net(values):
    """Update the network defaults (shown in the page next time) and save them to disk."""
    changed = {k: v for k, v in values.items() if k in NET_KEYS}
    DEFAULTS.update(changed)
    try:
        if not engine.active:
            with engine.lock:
                engine.cfg.update(changed)
    except NameError:
        pass
    try:
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: DEFAULTS[k] for k in NET_KEYS}, f, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except OSError:
        pass


# ==============================================================================
# MODBUS
# ==============================================================================
def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class RD6006:
    def __init__(self, cfg):
        self.cfg = cfg
        self.mode = cfg["mode"].upper()
        self.sock = None
        self.server_sock = None
        self.serial_psu = None
        self.on_status = lambda msg: None

    # --- connection ---------------------------------------------------------
    def connect(self):
        if self.mode == "USB":
            from rd6006 import RD6006 as USBDev
            self.serial_psu = USBDev(self.cfg["usb_port"])
            self.on_status(f"Connected via USB ({self.cfg['usb_port']})")
        elif self.mode == "WIFI_CLIENT":
            self._open_client()
        else:
            self.server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server_sock.bind(("0.0.0.0", int(self.cfg["server_port"])))
            self.server_sock.listen(1)
            self._accept()

    def _open_client(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)
        self.sock.connect((self.cfg["client_ip"], int(self.cfg["client_port"])))
        self.on_status(f"Connected to {self.cfg['client_ip']}:{self.cfg['client_port']}")

    def _accept(self):
        self.on_status(f"Waiting for RD6006 to connect on "
                       f"{self.cfg.get('server_ip') or _local_ip()}:{self.cfg['server_port']}")
        conn, addr = self.server_sock.accept()
        conn.settimeout(5.0)
        self.sock = conn
        self.on_status(f"Connected from {addr[0]}:{addr[1]}")

    def _reconnect(self):
        self.on_status("Link dropped, reconnecting...")
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        if self.mode == "WIFI_SERVER":
            self._accept()
        else:
            self._open_client()

    def close(self):
        for s in (self.sock, self.server_sock):
            try:
                if s:
                    s.close()
            except Exception:
                pass

    # --- Modbus RTU-over-TCP ------------------------------------------------
    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("socket closed")
            buf += chunk
        return buf

    def _tx_rx(self, pdu: bytes, expect_len) -> bytes:
        frame = b"\x01" + pdu
        packet = frame + struct.pack("<H", crc16_modbus(frame))
        last = None
        for attempt in range(3):
            try:
                self.sock.sendall(packet)
                resp = self._recv_exact(expect_len)
                if crc16_modbus(resp[:-2]) != struct.unpack("<H", resp[-2:])[0]:
                    raise ValueError("bad CRC")
                if resp[1] & 0x80:
                    raise ValueError(f"Modbus exception {resp[2]}")
                return resp
            except Exception as e:
                last = e
                try:
                    self._reconnect()
                except Exception as e2:
                    last = e2
                    time.sleep(2)
        raise ConnectionError(f"RD6006 not responding: {last}")

    def read(self, reg, count=1):
        if self.mode == "USB":
            return self.serial_psu.instrument.read_registers(reg, count)
        resp = self._tx_rx(struct.pack(">BHH", 0x03, reg, count), 5 + 2 * count)
        return [struct.unpack(">H", resp[3 + 2 * i: 5 + 2 * i])[0] for i in range(count)]

    def write(self, reg, value):
        if self.mode == "USB":
            self.serial_psu.instrument.write_register(reg, value)
            return
        self._tx_rx(struct.pack(">BHH", 0x06, reg, value), 8)

    # --- friendly accessors -------------------------------------------------
    def set_ovp(self, v): self.write(82, int(round(v * 100)))
    def set_ocp(self, a): self.write(83, int(round(a * 1000)))
    def set_v(self, v): self.write(8, int(round(v * 100)))
    def set_i(self, a): self.write(9, int(round(a * 1000)))
    def set_enable(self, on): self.write(18, 1 if on else 0)
    def v_out(self): return self.read(10)[0] / 100.0
    def i_out(self): return self.read(11)[0] / 1000.0
    def is_on(self): return bool(self.read(18)[0])

    def telemetry(self):
        """One Modbus read of registers 4..37: V, I, power, internal/external temperature,
        battery-terminal voltage. Returns a dict (temps/battery may be None)."""
        r = self.read(4, 34)                       # r[n] is register 4+n
        def temp(sign, val):
            t = r[val - 4]
            return -t if r[sign - 4] else t
        power = ((r[12 - 4] << 16) | r[13 - 4]) / 100.0
        ext = temp(34, 35)
        return {
            "v": r[10 - 4] / 100.0, "i": r[11 - 4] / 1000.0, "p": power,
            "batt_v": r[33 - 4] / 100.0,
            "vin": r[14 - 4] / 100.0,
            "prot": r[16 - 4],                      # 0 normal, 1 OVP, 2 OCP (others: other trips)
            "cc": bool(r[17 - 4]),                  # False = CV, True = CC
            "temp_int": float(temp(4, 5)),
            # No probe plugged in typically reads 0 or an absurd value: treat as absent.
            "temp_ext": float(ext) if ext != 0 and -40 <= ext <= 150 else None,
        }


# ==============================================================================
# NETWORK HELPERS (standard library only; Windows, macOS and Linux)
# ==============================================================================
# Interfaces that never reach a home Wi-Fi router (VPNs, VMs, Docker, Apple internals).
_SKIP_IFACE = ("docker", "veth", "br-", "virbr", "vmnet", "vboxnet", "utun", "awdl", "llw",
               "bridge", "gif", "stf", "anpi", "tun", "tap", "ap1", "bluetooth", "isatap",
               "teredo", "vethernet", "lo0")
_net_lock = threading.Lock()
_net_cache = {"t": 0.0, "ips": []}


def _run_cmd(cmd, timeout=3.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout or ""
    except Exception:
        return ""


def _wifi_device_names() -> set:
    """macOS: the Wi-Fi device (en0 on a laptop, often en1 on a Mac mini/Studio)."""
    names = set()
    if platform.system() == "Darwin":
        port = ""
        for line in _run_cmd(["networksetup", "-listallhardwareports"]).splitlines():
            if line.startswith("Hardware Port:"):
                port = line.split(":", 1)[1].strip().lower()
            elif line.startswith("Device:") and port in ("wi-fi", "airport"):
                names.add(line.split(":", 1)[1].strip())
    return names


def _looks_wifi(name: str, wifi_names: set) -> bool:
    n = name.lower()
    return name in wifi_names or n.startswith("wl") or any(w in n for w in ("wi-fi", "wifi", "wireless", "wlan"))


def _scan_interfaces() -> list:
    """[(interface name, IPv4)] by parsing the OS's own tool; no third-party packages."""
    system = platform.system()
    pairs = []
    if system == "Windows":
        iface = ""
        for line in _run_cmd(["ipconfig"], 5).splitlines():
            if line and not line[0].isspace() and line.rstrip().endswith(":"):
                iface = re.sub(r"^.*?adapter\s+", "", line.rstrip()[:-1])
            else:
                m = re.search(r"IPv4.*?:\s*(\d+\.\d+\.\d+\.\d+)", line)
                if m:
                    pairs.append((iface, m.group(1)))
    else:
        if system == "Linux":
            for line in _run_cmd(["ip", "-4", "-o", "addr", "show"]).splitlines():
                m = re.match(r"\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)", line)
                if m:
                    pairs.append((m.group(1), m.group(2)))
        if not pairs:  # macOS / BSD, or a Linux without iproute2
            iface = ""
            for line in _run_cmd(["ifconfig"], 5).splitlines():
                if line and not line[0].isspace() and ":" in line:
                    iface = line.split(":")[0]
                else:
                    m = re.match(r"\s+inet\s+(?:addr:)?(\d+\.\d+\.\d+\.\d+)", line)
                    if m and iface:
                        pairs.append((iface, m.group(1)))
    return pairs


def _default_route_ip() -> Optional[str]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent; just asks the OS which address it would use
            return s.getsockname()[0]
    except OSError:
        return None


def local_ips(refresh=False) -> list:
    """This computer's usable LAN addresses as [(interface, ip)], Wi-Fi first. Cached for 15 s."""
    with _net_lock:
        if not refresh and _net_cache["ips"] and time.time() - _net_cache["t"] < 15:
            return list(_net_cache["ips"])
    pairs = _scan_interfaces()
    default_ip = _default_route_ip()
    if default_ip and default_ip not in [ip for _, ip in pairs]:
        pairs.append(("default", default_ip))
    wifi = _wifi_device_names()
    seen, out = set(), []
    for name, ip in pairs:
        if ip in seen or ip.startswith(("127.", "169.254.", "0.")):
            continue
        n = name.lower()
        if n == "lo" or n.startswith(_SKIP_IFACE):
            continue
        seen.add(ip)
        out.append((name, ip))
    out.sort(key=lambda p: (0 if _looks_wifi(p[0], wifi) else 1, 0 if p[1] == default_ip else 1))
    with _net_lock:
        _net_cache.update(t=time.time(), ips=out)
    return list(out)


def best_local_ip() -> Optional[str]:
    ips = local_ips()
    return ips[0][1] if ips else None


def _local_ip() -> str:
    return best_local_ip() or "127.0.0.1"


def pick_adapter_ip(server_ip: str) -> Optional[str]:
    """The local address the ESP-Touch broadcast is sent from: server_ip if it is ours,
    otherwise the best (Wi-Fi) address, so a server IP on another machine still works."""
    ips = local_ips()
    if any(ip == server_ip for _, ip in ips):
        return server_ip
    return ips[0][1] if ips else None


# ==============================================================================
# WI-FI SETUP (ESP-Touch broadcaster for the RD6006 module)
# ==============================================================================
ACK_PORT = 18266  # ESP-Touch modules send their "I joined Wi-Fi" ack here (UDP)


# --------------------------------------------------------------------------- #
# CRC / data-code helpers (unchanged logic, matches the Espressif reference)
# --------------------------------------------------------------------------- #
class EspTouchCRC:
    CRC_POLYNOM = 0x8C
    crcTable = None

    def __init__(self, init=0):
        if EspTouchCRC.crcTable is None:
            EspTouchCRC.crcTable = [0] * 256
            for i in range(256):
                crc = i
                for _ in range(8):
                    if (crc & 0x01) != 0:
                        crc = (crc >> 1) ^ EspTouchCRC.CRC_POLYNOM
                    else:
                        crc >>= 1
                EspTouchCRC.crcTable[i] = crc
        self.value = init

    def update(self, data: bytes) -> int:
        for d in data:
            d ^= self.value
            self.value = (EspTouchCRC.crcTable[d & 0xFF] ^ (self.value << 8)) & 0xFFFF
        return self.value & 0xFF


class ESPTouchDataCode:
    MAX_INDEX = 127

    def __init__(self, data: int, index: int):
        if index > self.MAX_INDEX:
            raise ValueError(f"index must be <= {self.MAX_INDEX} (SSID + password too long)")
        self.data_high, self.data_low = self._split_byte(data)
        crc = EspTouchCRC().update(bytes([data, index]))
        self.crc_high, self.crc_low = self._split_byte(crc)
        self.seq_no = index

    def to_bytes(self) -> bytes:
        return bytes([
            0x00,
            self._combine_byte(self.crc_high, self.data_high),
            0x01,
            self.seq_no,
            0x00,
            self._combine_byte(self.crc_low, self.data_low),
        ])

    @staticmethod
    def _split_byte(data: int):
        return (data & 0xF0) >> 4, data & 0x0F

    @staticmethod
    def _combine_byte(high: int, low: int) -> int:
        return ((high & 0x0F) << 4) | (low & 0x0F)


# --------------------------------------------------------------------------- #
# BSSID auto-detection (the old script always sent 00:00:00:00:00:00)
# --------------------------------------------------------------------------- #
_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")


def detect_bssid() -> Optional[str]:
    """Best-effort: BSSID of the access point this PC is currently connected to."""
    system = platform.system()
    try:
        if system == "Windows":
            out = subprocess.run(["netsh", "wlan", "show", "interfaces"],
                                 capture_output=True, text=True, timeout=3).stdout
            for line in out.splitlines():
                if line.strip().lower().startswith("bssid"):
                    m = _MAC_RE.search(line.replace("-", ":"))
                    if m:
                        return m.group(1).lower()
        elif system == "Linux":
            out = subprocess.run(["iwgetid", "-a", "-r"], capture_output=True, text=True, timeout=3).stdout
            m = _MAC_RE.search(out)
            if m:
                return m.group(1).lower()
            out = subprocess.run(["nmcli", "-t", "-f", "ACTIVE,BSSID", "dev", "wifi"],
                                 capture_output=True, text=True, timeout=3).stdout
            for line in out.splitlines():
                if line.startswith("yes"):
                    m = _MAC_RE.search(line.replace("\\:", ":"))
                    if m:
                        return m.group(1).lower()
        elif system == "Darwin":
            airport = ("/System/Library/PrivateFrameworks/Apple80211.framework/"
                       "Versions/Current/Resources/airport")
            cmds = [[airport, "-I"]]  # removed in newer macOS, harmless if missing
            if os.geteuid() == 0:     # wdutil needs sudo
                cmds.append(["wdutil", "info"])
            for cmd in cmds:
                try:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
                except Exception:
                    continue
                for line in out.splitlines():
                    if line.strip().startswith("BSSID"):
                        m = _MAC_RE.search(line)
                        if m:
                            return m.group(1).lower()
    except Exception:
        pass
    return None


def bind_to_interface(sock: socket.socket, adapter_ip: str):
    """Force the broadcast out of the interface that owns adapter_ip (otherwise it can leave
    via Ethernet, a VPN or another adapter and never reach the Wi-Fi radio)."""
    iface = next((n for n, ip in local_ips() if ip == adapter_ip), None)
    if not iface:
        return
    try:
        if platform.system() == "Darwin":
            sock.setsockopt(socket.IPPROTO_IP, 25, socket.if_nametoindex(iface))  # IP_BOUND_IF
            print(f"Pinned broadcast to interface {iface}")
        elif platform.system() == "Linux" and hasattr(socket, "SO_BINDTODEVICE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode())
            print(f"Pinned broadcast to interface {iface}")
    except Exception as exc:
        print(f"Warning: could not pin interface ({exc})")


# --------------------------------------------------------------------------- #
# ESP-Touch broadcaster
# --------------------------------------------------------------------------- #
class ESPTouch:
    def __init__(self, ssid: str, password: str, server_ip: str, adapter_ip: str,
                 bssid: str = "00:00:00:00:00:00"):
        self._ssid = ssid
        self._password = password
        self._server_ip = server_ip
        self._adapter_ip = adapter_ip
        self._bssid = bssid

        ssid_enc = ssid.encode("utf-8")
        password_enc = password.encode("utf-8")
        ip_enc = ipaddress.ip_address(server_ip).packed
        bssid_enc = bytes.fromhex(bssid.replace(":", "").replace("-", ""))
        if len(bssid_enc) != 6:
            raise ValueError("BSSID must be 6 bytes, e.g. AA:BB:CC:DD:EE:FF")
        if len(ssid_enc) > 32:
            raise ValueError("SSID longer than 32 bytes")
        if len(password_enc) > 64:
            raise ValueError("Password longer than 64 bytes")

        self._guide_code_packets = [b"\x01" * i for i in (515, 514, 513, 512)]

        password_len = len(password_enc)
        ssid_len = len(ssid_enc)
        ip_len = len(ip_enc)
        ssid_crc = EspTouchCRC().update(ssid_enc)
        bssid_crc = EspTouchCRC().update(bssid_enc)

        extra_head_len = 5
        total_len = extra_head_len + ip_len + password_len + ssid_len

        total_xor = 0
        codes: List[Optional[ESPTouchDataCode]] = []
        for idx, val in enumerate((total_len, password_len, ssid_crc, bssid_crc)):
            codes.append(ESPTouchDataCode(val, idx))
            total_xor ^= val
        codes.append(None)  # slot 4 is reserved for the total-xor code (filled in below)

        for i, b in enumerate(ip_enc):
            codes.append(ESPTouchDataCode(b, extra_head_len + i))
            total_xor ^= b
        for i, b in enumerate(password_enc):
            codes.append(ESPTouchDataCode(b, extra_head_len + ip_len + i))
            total_xor ^= b
        for i, b in enumerate(ssid_enc):
            codes.append(ESPTouchDataCode(b, extra_head_len + ip_len + password_len + i))
            total_xor ^= b

        codes[4] = ESPTouchDataCode(total_xor, 4)

        insert_at = extra_head_len
        for i, b in enumerate(bssid_enc):
            code = ESPTouchDataCode(b, total_len + i)
            if insert_at >= len(codes):
                codes.append(code)
            else:
                codes.insert(insert_at, code)
            insert_at += 4

        datum_bytes = bytearray()
        for code in codes:
            datum_bytes.extend(code.to_bytes())

        extra_length = 40
        lengths = []
        for i in range(len(datum_bytes) // 2):
            high_low = ((datum_bytes[i * 2] & 0xFF) << 8) | (datum_bytes[i * 2 + 1] & 0xFF)
            lengths.append(high_low + extra_length)
        self._datum_code_packets = [b"\x01" * n for n in lengths]

        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._should_be_running = False

    def start(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._sock.bind((self._adapter_ip, 0))
        bind_to_interface(self._sock, self._adapter_ip)
        self._sock.connect(("255.255.255.255", 7001))
        self._should_be_running = True
        self._thread = threading.Thread(target=self._thread_target, daemon=True)
        self._thread.start()

    def stop(self):
        self._should_be_running = False
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _send(self, datagram: bytes):
        try:
            self._sock.send(datagram)
        except OSError:
            pass

    def _thread_target(self):
        # Same cadence as the Espressif reference: ONE packet every 8 ms (guide code for
        # 2 s, then data code for 4 s, repeating). The module identifies packets by their
        # length and order, so sending them in bursts makes it miss or misorder them.
        interval = 0.008
        timeout_guide_s = 2.0
        timeout_data_s = 4.0
        index = 0
        increment = 3
        next_t = time.perf_counter()

        def pace():
            nonlocal next_t
            next_t += interval
            delay = next_t - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.05:          # fell far behind (busy machine): resync, no catch-up burst
                next_t = time.perf_counter()

        while self._should_be_running:
            start = time.time()
            while self._should_be_running and (time.time() - start) < timeout_guide_s:
                for datagram in self._guide_code_packets:
                    self._send(datagram)
                    pace()

            start = time.time()
            while self._should_be_running and (time.time() - start) < timeout_data_s:
                for datagram in self._datum_code_packets[index:index + increment]:
                    self._send(datagram)
                    pace()
                index = (index + increment) % len(self._datum_code_packets)


# --------------------------------------------------------------------------- #
# Join detection + provisioner
# --------------------------------------------------------------------------- #
class AckListener:
    """Listens for the module's ESP-Touch 'I joined Wi-Fi' reply (UDP). It is sent to the
    server IP, so it is only visible here when the server IP is this computer."""

    def __init__(self):
        self.event = threading.Event()
        self.info = ""
        self.ip = ""
        self._sock = None
        self._running = False

    def start(self):
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            self._sock.bind(("0.0.0.0", ACK_PORT))
            self._sock.settimeout(0.5)
        except OSError:
            self._sock = None
            return
        self._running = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while self._running:
            try:
                data, addr = self._sock.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                return
            if len(data) >= 11:
                mac = ":".join(f"{b:02x}" for b in data[1:7])
                self.ip = ".".join(str(b) for b in data[7:11])
                self.info = f"module MAC {mac}, module IP {self.ip}"
            else:
                self.ip = addr[0]
                self.info = f"ack from {addr[0]}"
            self.event.set()
            return

    def stop(self):
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass


class DialBackListener:
    """Second 'it worked' signal: once on Wi-Fi, the module connects to server_ip:server_port.
    Seeing that connection proves it joined, even if the UDP ack was blocked by a firewall."""

    def __init__(self, port):
        self.port = int(port)
        self.event = threading.Event()
        self.ip = ""
        self.info = ""
        self._sock = None
        self._running = False

    def start(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", self.port))
            s.listen(1)
            s.settimeout(0.5)
        except OSError:
            return          # port busy: the ack listener still works
        self._sock = s
        self._running = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while self._running:
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                conn.close()
            except OSError:
                pass
            self.ip = addr[0]
            self.info = f"it connected to this computer from {addr[0]}"
            self.event.set()
            return

    def stop(self):
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass


class Provisioner:
    """Sends Wi-Fi settings to the RD6006 module (ESP-Touch) from background threads.
    start() returns immediately; everything slow happens off the HTTP request thread."""
    TIMEOUT_S = 300
    BUSY = ("starting", "step1", "broadcasting")

    def __init__(self):
        self.lock = threading.Lock()      # guards state/message
        self._ctl = threading.RLock()     # guards session/listeners/token
        self.session = None
        self.listeners = []
        self.token = 0
        self.state = "idle"               # idle | starting | step1 | broadcasting | joined | error | stopped
        self.message = ""
        self.args = None
        self.t0 = 0.0
        self.device_ip = ""
        self.server_ip = ""

    @property
    def busy(self):
        return self.state in self.BUSY

    def snapshot(self):
        with self.lock:
            return {"state": self.state, "message": self.message,
                    "device_ip": self.device_ip, "server_ip": self.server_ip,
                    "elapsed": int(time.time() - self.t0) if self.state in self.BUSY else 0}

    def _set(self, state, message):
        with self.lock:
            self.state, self.message = state, message

    def _teardown(self):
        for obj in [self.session, *self.listeners]:
            try:
                if obj:
                    obj.stop()
            except Exception:
                pass
        self.session, self.listeners = None, []

    def start(self, ssid, password, bssid="", legacy=False, server_ip="", server_port=8080):
        if self.busy:
            return False, "Already sending. Stop it first."
        ssid = (ssid or "").strip()
        if not ssid:
            return False, "Type your Wi-Fi name first."
        typed = (server_ip or "").strip()
        server_ip = typed or best_local_ip() or ""
        if not server_ip:
            return False, "Could not find this computer's LAN IP. Are you on Wi-Fi? Or type it into 'This computer's IP'."
        try:
            addr = ipaddress.ip_address(server_ip)
        except ValueError:
            return False, f"'{server_ip}' is not a valid IP address."
        if addr.version != 4 or addr.is_loopback:
            return False, "The server IP must be this computer's LAN IPv4 address (for example 192.168.1.20), not 127.0.0.1."
        adapter_ip = pick_adapter_ip(server_ip)
        if not adapter_ip:
            return False, "Could not find a network adapter to send from. Are you on Wi-Fi?"
        try:
            port = int(server_port)
        except (TypeError, ValueError):
            port = int(DEFAULTS["server_port"])
        if typed:
            remember_net({"server_ip": typed})
        with self._ctl:
            self.token += 1
            token = self.token
            self.t0 = time.time()
            self.device_ip = ""
            self.server_ip = server_ip
            self._set("starting", "Preparing...")
        threading.Thread(target=self._launch, daemon=True,
                         args=(token, ssid, password or "", (bssid or "").strip(), bool(legacy),
                               server_ip, adapter_ip, port)).start()
        return True, "Started."

    def _launch(self, token, ssid, password, bssid, legacy, server_ip, adapter_ip, port):
        try:
            bssid = bssid or detect_bssid() or "00:00:00:00:00:00"     # the only slow part
            with self._ctl:
                if token != self.token:
                    return                                              # stopped while preparing
                ack, dial = AckListener(), DialBackListener(port)
                ack.start()
                dial.start()
                self.listeners = [ack, dial]
                foreign = server_ip not in [ip for _, ip in local_ips()]
                note = (f" Note: {server_ip} is not an address of this computer, so the join "
                        "can only be confirmed on the RD6006's screen.") if foreign else ""
                if legacy:      # step 1: the server IP goes in the password field
                    self.args = (ssid, password, server_ip, adapter_ip, bssid)
                    self.session = ESPTouch(ssid, server_ip, server_ip, adapter_ip, bssid)
                    self.session.start()
                    self._set("step1", f"Step 1: sending the server IP ({server_ip}). When the RD6006 screen "
                                       "changes from ---.---.---.---, press the next button." + note)
                else:
                    self.session = ESPTouch(ssid, password, server_ip, adapter_ip, bssid)
                    self.session.start()
                    self._set("broadcasting", f"Sending Wi-Fi settings (server IP {server_ip}, router BSSID {bssid}). "
                                              "Waiting for the RD6006 to join..." + note)
            self._watch(token, ack, dial)
        except Exception as e:
            with self._ctl:
                if token == self.token:
                    self._teardown()
                    self._set("error", f"Could not start: {e}")

    def next_step(self):
        with self._ctl:
            if self.state != "step1" or not self.args:
                return False, "Not in step 1."
            ssid, password, server_ip, adapter_ip, bssid = self.args
            try:
                self.session.stop()
                self.session = ESPTouch(ssid, password, server_ip, adapter_ip, bssid)
                self.session.start()
            except Exception as e:
                self._teardown()
                self._set("error", f"Could not start step 2: {e}")
                return False, str(e)
            self._set("broadcasting", "Step 2: sending Wi-Fi password. Waiting for the RD6006 to join...")
            return True, "Step 2."

    def stop(self, message="Stopped."):
        with self._ctl:
            self.token += 1
            was_busy = self.busy
            self._teardown()
            if was_busy:
                self._set("stopped", message)

    def _watch(self, token, ack, dial):
        deadline = time.time() + self.TIMEOUT_S
        while token == self.token and time.time() < deadline:
            for src in (ack, dial):
                if src.event.is_set():
                    self._joined(token, src)
                    return
            time.sleep(0.2)
        with self._ctl:
            if token == self.token:
                self._teardown()
                self._set("stopped", "Stopped after 5 minutes without seeing the RD6006. If its screen shows an IP "
                                     "address it did join: type that IP into 'RD6006 IP'. Otherwise power-cycle "
                                     "the module and try again.")

    def _joined(self, token, src):
        with self._ctl:
            if token != self.token:
                return
            self._teardown()
            self.device_ip = src.ip
            try:
                if ipaddress.ip_address(src.ip).version == 4 and not src.ip.startswith("127."):
                    remember_net({"client_ip": src.ip, "server_ip": self.server_ip})
            except ValueError:
                pass
            self._set("joined", f"The RD6006 joined your Wi-Fi ({src.info}). Its IP is now in 'RD6006 IP'. "
                                "Pick Connection mode 'Wi-Fi (PSU connects to PC)' below to charge.")


prov = Provisioner()


# ==============================================================================
# CHARGE ENGINE (runs in a background thread)
# ==============================================================================
class Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop_evt = threading.Event()
        self.skip_evt = threading.Event()
        self.reset()

    def reset(self):
        self.state = "idle"          # idle | connecting | running | float | done | error | stopped
        self.stage = "-"
        self.message = "Ready"
        self.v = self.i = self.ah = 0.0
        self.p = 0.0
        self.wh = 0.0
        self.vin = None
        self.prot = 0
        self.cc = None
        self.batt_v = self.temp_int = self.temp_ext = None
        self.out_on = False
        self.elapsed_min = 0.0
        self.stage_max_min = 0
        self.started_at = None
        self.history = deque(maxlen=6000)   # [unix_t, v, i, stage]
        self.events = deque(maxlen=200)
        self.csv_name = None
        self.cfg = dict(DEFAULTS)

    # --- helpers ------------------------------------------------------------
    def log(self, msg):
        with self.lock:
            self.events.appendleft(f"{datetime.now():%H:%M:%S}  {msg}")

    def snapshot(self):
        with self.lock:
            return {
                "state": self.state, "stage": self.stage, "message": self.message,
                "v": self.v, "i": self.i, "ah": self.ah, "out_on": self.out_on,
                "p": self.p, "batt_v": self.batt_v, "wh": self.wh,
                "vin": self.vin, "prot": self.prot, "cc": self.cc,
                "temp_int": self.temp_int, "temp_ext": self.temp_ext,
                "elapsed_min": self.elapsed_min, "stage_max_min": self.stage_max_min,
                "started_at": self.started_at, "csv": bool(self.csv_name),
                "history": list(self.history), "events": list(self.events),
                "cfg": self.cfg, "defaults": DEFAULTS, "limits": LIMITS,
            }

    @property
    def active(self):
        return self.thread is not None and self.thread.is_alive()

    # --- control ------------------------------------------------------------
    def start(self, cfg_in):
        if self.active:
            return False, "A charge is already running."
        cfg, err = validate_config(cfg_in)
        if err:
            return False, err
        self.reset()
        self.cfg = cfg
        remember_net(cfg)
        self.stop_evt.clear()
        self.skip_evt.clear()
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return True, "Started."

    def stop(self):
        self.stop_evt.set()
        self.skip_evt.set()
        # Only unblock a pending connect/accept; once connected, the worker
        # needs the live link to switch the output off before it exits.
        psu = getattr(self, "psu", None)
        if psu and self.state == "connecting":
            psu.close()

    def skip(self):
        self.skip_evt.set()

    # --- worker -------------------------------------------------------------
    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _run(self):
        cfg = self.cfg
        psu = self.psu = RD6006(cfg)
        psu.on_status = lambda m: (self._set(message=m), self.log(m))
        csv_file = writer = None
        try:
            if cfg["log_csv"]:
                os.makedirs(LOG_DIR, exist_ok=True)
                self.csv_name = os.path.join(LOG_DIR, f"rd6006_efb_log_{datetime.now():%Y%m%d_%H%M%S}.csv")
                csv_file = open(self.csv_name, "w", newline="")
                writer = csv.writer(csv_file)
                writer.writerow(["Timestamp", "Stage", "Voltage_V", "Current_A", "Cumulative_Ah",
                                 "Power_W", "BattTerminal_V", "TempInternal_C", "TempExternal_C",
                                 "Mode", "Protection", "Vin_V", "Cumulative_Wh"])

            self._set(state="connecting", message="Connecting...")
            psu.connect()
            if self.stop_evt.is_set():
                raise InterruptedError

            if not cfg["start_at_float"]:
                stages = [
                    ("Soft start", cfg["soft_v"], cfg["soft_i"], 15.0, 2.5, cfg["soft_max_min"],
                     lambda v, i, t: v >= 12.40 and t >= 2.0),
                    ("Bulk", cfg["bulk_v"], cfg["bulk_i"], 15.0, 5.0, cfg["bulk_max_min"],
                     lambda v, i, t: v >= cfg["bulk_v"] - 0.02 and t >= 5.0),
                    ("Absorption", cfg["absorb_v"], cfg["absorb_i"], 15.0, 5.0, cfg["absorb_max_min"],
                     lambda v, i, t: i <= cfg["absorb_cutoff_i"] and t >= 5.0),
                ]
                for name, v, i, ovp, ocp, max_min, stop_fn in stages:
                    self._run_stage(psu, writer, name, v, i, ovp, ocp, max_min, stop_fn)

            if cfg["hold_float"] or cfg["start_at_float"]:
                self._run_float(psu, writer)
            else:
                psu.set_enable(False)
                self._set(state="done", stage="Complete", out_on=False, message="Charge complete. Output off.")
                self.log("Charge complete, output OFF")

        except InterruptedError:
            self._safe_off(psu)
            self._set(state="stopped", stage="Stopped", out_on=False, message="Stopped. Output off.")
            self.log("Stopped by user, output OFF")
        except Exception as e:
            if self.stop_evt.is_set():
                self._safe_off(psu)
                self._set(state="stopped", stage="Stopped", out_on=False, message="Stopped. Output off.")
            else:
                self._safe_off(psu)
                self._set(state="error", message=f"Error: {e}. Tried to switch output off.")
                self.log(f"ERROR: {e}")
        finally:
            psu.close()
            if csv_file:
                csv_file.close()

    def _safe_off(self, psu):
        try:
            if psu.sock or psu.serial_psu:
                psu.set_enable(False)
        except Exception:
            pass
        self._set(out_on=False)

    def _sample(self, psu, writer, stage):
        t = psu.telemetry()
        v, i = t["v"], t["i"]
        now = time.time()
        with self.lock:
            dt_h = (now - self._last_t) / 3600.0
            self._last_t = now
            self.ah += i * dt_h
            self.wh += t["p"] * dt_h
            self.v, self.i = v, i
            self.p, self.batt_v = t["p"], t["batt_v"]
            self.vin, self.prot, self.cc = t["vin"], t["prot"], t["cc"]
            self.temp_int, self.temp_ext = t["temp_int"], t["temp_ext"]
            self.history.append([now, v, i, stage])
            ah, wh = self.ah, self.wh
        if writer:
            writer.writerow([f"{datetime.now():%Y-%m-%d %H:%M:%S}", stage, f"{v:.2f}", f"{i:.3f}", f"{ah:.3f}",
                             f"{t['p']:.2f}", f"{t['batt_v']:.2f}", t["temp_int"],
                             "" if t["temp_ext"] is None else t["temp_ext"],
                             "CC" if t["cc"] else "CV", t["prot"], f"{t['vin']:.2f}", f"{wh:.2f}"])
        return v, i

    def _run_stage(self, psu, writer, name, v_set, i_set, ovp, ocp, max_min, stop_fn):
        self._set(state="running", stage=name, stage_max_min=max_min, elapsed_min=0.0,
                  message=f"{v_set:.2f} V / {i_set:.2f} A")
        self.log(f"{name}: {v_set:.2f} V, {i_set:.2f} A, OVP {ovp:.2f}, OCP {ocp:.2f}")
        self.skip_evt.clear()
        psu.set_ovp(ovp); psu.set_ocp(ocp)
        psu.set_v(v_set); psu.set_i(i_set)
        psu.set_enable(True)
        t0 = self._last_t = time.time()
        while True:
            if self.stop_evt.wait(SAMPLE_SEC):
                raise InterruptedError
            elapsed = (time.time() - t0) / 60.0
            try:
                v, i = self._sample(psu, writer, name)
                on = psu.is_on()
            except Exception as e:
                self.log(f"Read hiccup: {e}")
                continue
            self._set(elapsed_min=elapsed, out_on=on)
            if self.skip_evt.is_set():
                self.log(f"{name} skipped by user")
                self.skip_evt.clear()
                return
            if stop_fn(v, i, elapsed):
                self.log(f"Completed {name}")
                return
            if elapsed >= max_min:
                self.log(f"Max duration ({max_min} min) reached for {name}")
                return

    def _run_float(self, psu, writer):
        cfg = self.cfg
        self._set(state="float", stage="Float", stage_max_min=0, elapsed_min=0.0,
                  message=f"{cfg['float_v']:.2f} V maintainer. Runs until you stop it.")
        self.log("Float maintainer started (auto re-enables output if BAT cutoff clicks off)")
        psu.set_enable(False)
        if self.stop_evt.wait(5):
            raise InterruptedError
        psu.set_ovp(14.20); psu.set_ocp(2.00)
        psu.set_v(cfg["float_v"]); psu.set_i(cfg["float_i"])
        psu.set_enable(True)
        t0 = self._last_t = time.time()
        while True:
            if self.stop_evt.wait(FLOAT_SAMPLE_SEC):
                raise InterruptedError
            try:
                if not psu.is_on():
                    psu.set_enable(True)
                    self.log("Output was off at ~0 A, re-enabled")
                    time.sleep(1)
                self._sample(psu, writer, "Float")
                self._set(out_on=True, elapsed_min=(time.time() - t0) / 60.0)
            except Exception as e:
                self.log(f"Read hiccup: {e}")


def validate_config(c):
    cfg = dict(DEFAULTS)
    try:
        for k, default in DEFAULTS.items():
            if k not in c:
                continue
            val = c[k]
            if isinstance(default, bool):
                cfg[k] = bool(val)
            elif isinstance(default, int):
                cfg[k] = int(float(val))
            elif isinstance(default, float):
                cfg[k] = float(val)
            else:
                cfg[k] = str(val).strip()
    except (TypeError, ValueError):
        return None, "One of the settings is not a valid number."
    if cfg["mode"] not in ("WIFI_CLIENT", "WIFI_SERVER", "USB"):
        return None, "Unknown connection mode."
    if cfg["server_ip"]:
        try:
            ipaddress.IPv4Address(cfg["server_ip"])
        except ValueError:
            return None, "'This computer's IP' is not a valid IPv4 address (or leave it empty for auto)."
    if cfg["mode"] == "WIFI_CLIENT" and not cfg["client_ip"]:
        return None, "Type the RD6006's IP address."
    for k in ("client_port", "server_port"):
        if not 1 <= cfg[k] <= 65535:
            return None, f"{k} must be between 1 and 65535."
    for k in ("soft_v", "bulk_v", "absorb_v", "float_v"):
        if not 10.0 <= cfg[k] <= LIMITS["v_max"]:
            return None, f"{k} must be between 10.00 and {LIMITS['v_max']:.2f} V."
    for k in ("soft_i", "bulk_i", "absorb_i", "float_i", "absorb_cutoff_i"):
        if not 0.05 <= cfg[k] <= LIMITS["i_max"]:
            return None, f"{k} must be between 0.05 and {LIMITS['i_max']:.2f} A."
    for k in ("soft_max_min", "bulk_max_min", "absorb_max_min"):
        if not 1 <= cfg[k] <= 1440:
            return None, f"{k} must be between 1 and 1440 minutes."
    return cfg, None


engine = Engine()


# ==============================================================================
# HTTP SERVER
# ==============================================================================
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/status":
            snap = engine.snapshot()
            snap["wifi"] = prov.snapshot()
            self._send(200, json.dumps(snap))
        elif self.path == "/api/netinfo":
            ips = local_ips(refresh=True)
            self._send(200, json.dumps({"ips": [{"iface": n, "ip": ip} for n, ip in ips],
                                        "best": ips[0][1] if ips else ""}))
        elif self.path == "/api/csv":
            name = engine.csv_name
            try:
                with open(name, "rb") as f:
                    self._send(200, f.read(), "text/csv",
                               {"Content-Disposition": f'attachment; filename="{os.path.basename(name)}"'})
            except Exception:
                self._send(404, json.dumps({"error": "No log file yet."}))
        else:
            self._send(404, "{}")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}
        if self.path == "/api/start":
            if prov.busy:
                ok, msg = False, "Finish or stop the Wi-Fi setup before starting a charge."
            else:
                ok, msg = engine.start(body)
            self._send(200 if ok else 400, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/stop":
            engine.stop()
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/skip":
            engine.skip()
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/wifi/start":
            if engine.active:
                ok, msg = False, "Stop the charge before changing Wi-Fi settings."
            else:
                ok, msg = prov.start(body.get("ssid"), body.get("password"), body.get("bssid"),
                                     bool(body.get("legacy")), body.get("server_ip"),
                                     body.get("server_port") or DEFAULTS["server_port"])
            self._send(200 if ok else 400, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/wifi/next":
            ok, msg = prov.next_step()
            self._send(200 if ok else 400, json.dumps({"ok": ok, "message": msg}))
        elif self.path == "/api/wifi/stop":
            prov.stop()
            self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/quit":
            self._send(200, json.dumps({"ok": True}))
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self._send(404, "{}")


# ==============================================================================
# FRONT END
# ==============================================================================
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EFB Charger</title>
<style>
:root{
  --bg:#e8eae4; --panel:#f5f6f1; --ink:#16201d; --mute:#5d6a65; --line:#c9cec6;
  --volt:#0e7c86; --amp:#c47a00; --ok:#2c7a3f; --bad:#b3261e; --btn:#16201d; --btnink:#f5f6f1;
  --font: "Bahnschrift","DIN Alternate","Segoe UI",system-ui,sans-serif;
}
@media (prefers-color-scheme:dark){
  :root{--bg:#141917; --panel:#1c2320; --ink:#e6ebe6; --mute:#93a09a; --line:#2f3935;
  --volt:#4cc2cc; --amp:#f0b13a; --ok:#6cc47e; --bad:#ff8a80; --btn:#e6ebe6; --btnink:#141917;}
}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 var(--font)}
main{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 16px;margin-bottom:16px}
h1{font-size:22px;margin:0;font-weight:700;letter-spacing:.01em}
.sub{color:var(--mute)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:16px;margin-bottom:14px}
h2{font-size:15px;margin:0 0 10px;font-weight:700}
.reads{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px}
.read b{display:block;font-size:44px;line-height:1.05;font-weight:600;font-variant-numeric:tabular-nums}
.read span{color:var(--mute);font-size:13px}
.read.v b{color:var(--volt)} .read.i b{color:var(--amp)}
.read.on b{color:var(--ok)}
.extra{display:flex;flex-wrap:wrap;gap:4px 28px;margin-top:10px;padding-top:8px;border-top:1px solid var(--line);
  font-size:15px;color:var(--mute);font-variant-numeric:tabular-nums}
.extra b{color:var(--ink);font-weight:600;margin-left:4px}
.extra b.warn{color:var(--bad)}
.stage{display:flex;flex-wrap:wrap;align-items:center;gap:10px 18px;margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
.pill{padding:3px 12px;border-radius:99px;border:1.5px solid var(--ink);font-weight:700}
.pill.running,.pill.float{border-color:var(--ok);color:var(--ok)}
.pill.error{border-color:var(--bad);color:var(--bad)}
.bar{flex:1 1 200px;height:6px;background:var(--line);border-radius:3px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--ok)}
.ctl{display:flex;flex-wrap:wrap;gap:10px;margin-top:14px}
button{font:inherit;font-weight:700;padding:9px 18px;border-radius:5px;border:1.5px solid var(--btn);
  background:var(--btn);color:var(--btnink);cursor:pointer}
button.ghost{background:transparent;color:var(--ink)}
button.stop{background:var(--bad);border-color:var(--bad);color:#fff}
button:disabled{opacity:.4;cursor:not-allowed}
button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid var(--volt);outline-offset:2px}
canvas{width:100%;height:280px;display:block}
.legend{display:flex;gap:16px;color:var(--mute);font-size:13px;margin-top:6px}
.legend u{display:inline-block;width:18px;height:3px;vertical-align:middle;margin-right:6px;text-decoration:none}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}
fieldset{border:1px solid var(--line);border-radius:5px;margin:0;padding:10px 12px 12px}
legend{font-weight:700;padding:0 6px}
label{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:8px;color:var(--mute)}
input,select{font:inherit;width:96px;padding:5px 7px;border:1px solid var(--line);border-radius:4px;
  background:var(--bg);color:var(--ink);text-align:right;font-variant-numeric:tabular-nums}
select,input[type=text]{width:120px;text-align:left}
input[type=text].ip{width:150px}
.row{display:flex;gap:6px;align-items:center}
input[type=checkbox]{width:auto}
.err{color:var(--bad);margin-top:10px;min-height:1.4em;font-weight:600}
pre{margin:0;max-height:220px;overflow:auto;font:13px/1.55 ui-monospace,Consolas,monospace;color:var(--mute);white-space:pre-wrap}
.note{color:var(--mute);font-size:13px;margin-top:8px}
.wifi-details summary{cursor:pointer;font-weight:700;font-size:15px;color:var(--ink);padding:8px 0;list-style:none}
.wifi-details summary::-webkit-details-marker{display:none}
.wifi-details summary::before{content:"▶";display:inline-block;transition:transform .2s;margin-right:8px;font-size:10px}
.wifi-details[open] summary::before{transform:rotate(90deg)}
.wifi-details[open] .grid,.wifi-details[open] .ctl,.wifi-details[open] .note,.wifi-details[open] p.note{animation:fadeIn .2s ease}
@keyframes fadeIn{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:translateY(0)}}
@media (prefers-reduced-motion:no-preference){.bar i{transition:width .6s}}
</style>
</head>
<body>
<main>
<header>
  <h1>RD6006 Battery Charger</h1>
  <button id="quit" class="ghost" style="margin-left:auto">Quit app</button>
</header>

<section class="panel" aria-live="polite">
  <div class="reads">
    <div class="read v"><b id="v">--.--</b><span>Volts</span></div>
    <div class="read i"><b id="i">-.---</b><span>Amps</span></div>
    <div class="read"><b id="ah">-.--</b><span>Ah delivered</span></div>
    <div class="read"><b id="out">--</b><span>Output</span></div>
  </div>
  <div class="extra">
    <span>Battery<b id="x_bv">--.--</b> V</span>
    <span>Power<b id="x_p">--.-</b> W</span>
    <span>Temp<b id="x_t">--</b></span>
    <span>Mode<b id="x_m">--</b></span>
    <span>Input<b id="x_vin">--.-</b> V</span>
    <span>Energy<b id="x_wh">--.-</b> Wh</span>
    <span>Protection<b id="x_pr">--</b></span>
  </div>
  <div class="stage">
    <span class="pill" id="stage">Idle</span>
    <span id="msg" class="sub">Ready</span>
    <div class="bar" id="barwrap" hidden><i id="bar"></i></div>
    <span id="clock" class="sub"></span>
  </div>
  <div class="ctl">
    <button id="start">Start charge</button>
    <button id="skip" class="ghost" disabled>Skip stage</button>
    <button id="stop" class="stop" disabled>Stop and turn output off</button>
    <button id="csv" class="ghost" disabled>Download log (CSV)</button>
  </div>
  <div class="err" id="err" role="alert"></div>
</section>

<section class="panel">
  <h2>Voltage and current</h2>
  <canvas id="chart" role="img" aria-label="Voltage and current over time"></canvas>
  <div class="legend">
    <span><u style="background:var(--volt)"></u>Volts</span>
    <span><u style="background:var(--amp)"></u>Amps</span>
    <span id="range"></span>
  </div>
</section>

<section class="panel">
  <details class="wifi-details">
    <summary>Wi-Fi setup (one time: puts the RD6006 on your router)</summary>
    <div class="grid">
      <fieldset><legend>Your router (2.4 GHz only)</legend>
        <label>Wi-Fi name <input type="text" id="w_ssid" autocomplete="off"></label>
        <label>Password <input type="password" id="w_pass" autocomplete="off"></label>
        <label>Show password <input type="checkbox" id="w_show"></label>
        <label>Router BSSID <input type="text" id="w_bssid" placeholder="auto"></label>
        <label>Two-step (RD6006 needs this) <input type="checkbox" id="w_legacy" checked></label>
      </fieldset>
      <fieldset id="f-conn"><legend>Connection</legend>
        <label>Mode <select id="mode">
          <option value="WIFI_CLIENT">Wi-Fi (connect to IP)</option>
          <option value="WIFI_SERVER" selected>Wi-Fi (PSU connects to PC)</option>
          <option value="USB">USB serial</option></select></label>
        <label>This computer's IP
          <span class="row"><input type="text" id="server_ip" class="ip" list="ip_list" placeholder="auto" autocomplete="off">
          <button type="button" id="ip_detect" class="ghost" style="padding:5px 10px">Detect</button></span></label>
        <datalist id="ip_list"></datalist>
        <label>RD6006 IP <input type="text" id="client_ip" class="ip" placeholder="filled after setup" autocomplete="off"></label>
        <label data-m="WIFI_CLIENT">RD6006 port <input type="number" id="client_port"></label>
        <label data-m="WIFI_SERVER">Listen port <input type="number" id="server_port"></label>
        <label data-m="USB">COM port <input type="text" id="usb_port"></label>
        <div class="note" id="ip_hint"></div>
      </fieldset>
    </div>
    <div class="ctl">
      <button id="w_start">Send Wi-Fi settings to RD6006</button>
      <button id="w_next" hidden>Screen changed: send password (step 2)</button>
      <button id="w_stop" class="ghost" disabled>Stop sending</button>
    </div>
    <div class="note" id="w_msg">Put the RD6006 module in config mode (power-cycle it), keep this computer on the same 2.4 GHz Wi-Fi, then press the button and follow the two steps.</div>
    <p class="note"><b>This computer's IP</b> is the server address the RD6006 is told to connect to: leave it on the detected value, or pick another from the list (for example if you have both Ethernet and Wi-Fi). <b>RD6006 IP</b> is filled in automatically once the module joins; you can also type the IP shown on its screen. Both are remembered between runs. If the module will not join, type your router's BSSID (MAC address). Keep Two-step ticked for the RD6006: step 1 sends the server IP (the module's screen should change from ---.---.---.--- to that IP), then step 2 sends your Wi-Fi password. With it unticked the password is sent in the server-IP slot, so the screen shows the password instead of an IP.</p>
  </details>
</section>

<section class="panel">
  <h2>Settings</h2>
  <div class="ctl" style="margin-bottom:14px">
    <label style="display:flex;align-items:center;gap:8px;color:var(--mute);font-weight:700">
      Preset
      <select id="preset_select" style="width:auto;min-width:280px"></select>
    </label>
    <button id="preset_save" class="ghost" style="padding:5px 12px">Save as new</button>
    <button id="preset_delete" class="ghost" style="padding:5px 12px;color:var(--bad)" disabled>Delete</button>
  </div>
  <div class="grid">
    <fieldset><legend>Soft start</legend>
      <label>Volts <input type="number" step="0.01" id="soft_v"></label>
      <label>Amps <input type="number" step="0.01" id="soft_i"></label>
      <label>Max minutes <input type="number" id="soft_max_min"></label>
    </fieldset>
    <fieldset><legend>Bulk</legend>
      <label>Volts <input type="number" step="0.01" id="bulk_v"></label>
      <label>Amps <input type="number" step="0.01" id="bulk_i"></label>
      <label>Max minutes <input type="number" id="bulk_max_min"></label>
    </fieldset>
    <fieldset><legend>Absorption</legend>
      <label>Volts <input type="number" step="0.01" id="absorb_v"></label>
      <label>Amps <input type="number" step="0.01" id="absorb_i"></label>
      <label>Finish below (A) <input type="number" step="0.01" id="absorb_cutoff_i"></label>
      <label>Max minutes <input type="number" id="absorb_max_min"></label>
    </fieldset>
    <fieldset><legend>Float</legend>
      <label>Volts <input type="number" step="0.01" id="float_v"></label>
      <label>Amps <input type="number" step="0.01" id="float_i"></label>
      <label>Hold float after charging <input type="checkbox" id="hold_float"></label>
      <label>Skip to float <input type="checkbox" id="start_at_float"></label>
      <label>Save CSV log <input type="checkbox" id="log_csv"></label>
    </fieldset>
  </div>
  <p class="note">Settings lock while a charge is running. The server rejects anything above 14.80 V or 8 A.</p>
</section>

<section class="panel">
  <h2>Event log</h2>
  <pre id="events">Nothing yet.</pre>
</section>
</main>

<script>
const $ = id => document.getElementById(id);
const FIELDS = ["mode","client_ip","client_port","server_ip","server_port","usb_port",
  "soft_v","soft_i","soft_max_min","bulk_v","bulk_i","bulk_max_min",
  "absorb_v","absorb_i","absorb_cutoff_i","absorb_max_min","float_v","float_i",
  "hold_float","start_at_float","log_csv"];
let filled = false, lastState = "idle", wasActive = false, lastDev = "";
// Network settings belong to this computer/PSU: charge presets must not overwrite them.
const NET_FIELDS = ["mode","client_ip","client_port","server_ip","server_port","usb_port"];
const PRESET_FIELDS = FIELDS.filter(k=>!NET_FIELDS.includes(k));

// Preset management (must be defined before use)
const PRESET_KEY = "rd6006_presets";
const DEFAULT_PRESET = {
  name: "Motolite Excel 3SM EFB (12V, 85Ah)",
  mode: "WIFI_SERVER",
  client_ip: "192.168.1.225",
  client_port: 8080,
  server_port: 8080,
  usb_port: "COM3",
  soft_v: 13.80, soft_i: 1.50, soft_max_min: 15,
  bulk_v: 14.40, bulk_i: 4.50, bulk_max_min: 360,
  absorb_v: 14.40, absorb_i: 4.50, absorb_cutoff_i: 0.85, absorb_max_min: 240,
  float_v: 13.60, float_i: 1.00,
  hold_float: true, start_at_float: false, log_csv: true
};

function loadPresets(){
  try{
    const data = localStorage.getItem(PRESET_KEY);
    if(data) return JSON.parse(data);
  }catch(e){}
  return {};
}
function savePresets(presets){
  localStorage.setItem(PRESET_KEY, JSON.stringify(presets));
}
function refreshPresetSelect(){
  const presets = loadPresets();
  const sel = $("preset_select");
  const current = sel.value;
  sel.innerHTML = "";
  Object.entries(presets).forEach(([key, p])=>{
    const opt = document.createElement("option");
    opt.value = key;
    opt.textContent = p.name;
    sel.appendChild(opt);
  });
  if(current && presets[current]) sel.value = current;
  else if(Object.keys(presets).length) sel.value = Object.keys(presets)[0];
  $("preset_delete").disabled = Object.keys(presets).length <= 1;
}
function applyPreset(key){
  const presets = loadPresets();
  const p = presets[key];
  if(p){
    PRESET_FIELDS.forEach(k=>{
      const el=$(k); if(!el || !(k in p)) return;
      if(el.type==="checkbox") el.checked=!!p[k]; else el.value=p[k];
    });
    showMode();
  }
}

// Initialize default preset if none exists
if(!localStorage.getItem(PRESET_KEY)){
  savePresets({motolite_excel_3sm_efb: DEFAULT_PRESET});
}
refreshPresetSelect();

$("preset_select").onchange = ()=> applyPreset($("preset_select").value);

$("preset_save").onclick = ()=>{
  const name = prompt("Preset name:", "");
  if(!name) return;
  const key = name.toLowerCase().replace(/[^a-z0-9]+/g,"_").replace(/^_|_$/g,"");
  const presets = loadPresets();
  const form = readForm(), entry = {name};
  PRESET_FIELDS.forEach(k=>entry[k]=form[k]);
  presets[key] = entry;
  savePresets(presets);
  refreshPresetSelect();
  $("preset_select").value = key;
};

$("preset_delete").onclick = ()=>{
  const key = $("preset_select").value;
  if(!key) return;
  const presets = loadPresets();
  if(Object.keys(presets).length <= 1){
    alert("Cannot delete the last preset.");
    return;
  }
  if(confirm(`Delete preset "${presets[key].name}"?`)){
    delete presets[key];
    savePresets(presets);
    refreshPresetSelect();
  }
};

function fillForm(cfg){
  FIELDS.forEach(k=>{
    const el=$(k); if(!el) return;
    if(el.type==="checkbox") el.checked=!!cfg[k]; else el.value=cfg[k];
  });
  showMode();
}
function readForm(){
  const o={};
  FIELDS.forEach(k=>{
    const el=$(k);
    o[k]= el.type==="checkbox" ? el.checked : el.value;
  });
  return o;
}
function showMode(){
  const m=$("mode").value;
  document.querySelectorAll("[data-m]").forEach(l=>l.style.display = l.dataset.m===m ? "" : "none");
}
$("mode").addEventListener("change", showMode);

async function post(path, body){
  const r = await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});
  return r.json();
}
$("start").onclick = async ()=>{
  $("err").textContent="";
  const r = await post("/api/start", readForm());
  if(!r.ok) $("err").textContent = r.message;
  poll();
};
$("stop").onclick = async ()=>{ await post("/api/stop"); poll(); };
$("skip").onclick = async ()=>{ await post("/api/skip"); };
$("csv").onclick = ()=>{ location.href="/api/csv"; };

function fmtDur(min){
  const m=Math.floor(min), h=Math.floor(m/60);
  return h ? `${h}h ${String(m%60).padStart(2,"0")}m` : `${m}m`;
}

function draw(hist){
  const c=$("chart"), dpr=window.devicePixelRatio||1;
  const W=c.clientWidth, H=c.clientHeight;
  c.width=W*dpr; c.height=H*dpr;
  const g=c.getContext("2d"); g.scale(dpr,dpr); g.clearRect(0,0,W,H);
  const css=getComputedStyle(document.documentElement);
  const volt=css.getPropertyValue("--volt"), amp=css.getPropertyValue("--amp");
  const line=css.getPropertyValue("--line"), mute=css.getPropertyValue("--mute");
  const L=44,R=44,T=10,B=24, pw=W-L-R, ph=H-T-B;
  g.font="12px system-ui,sans-serif"; g.lineWidth=1;
  if(hist.length<2){ g.fillStyle=mute; g.fillText("The chart fills in once a charge starts.", L, H/2); $("range").textContent=""; return; }
  const t0=hist[0][0], t1=hist[hist.length-1][0], span=Math.max(t1-t0,1);
  const vMin=10, vMax=15, iMax=Math.max(1, Math.ceil(Math.max(...hist.map(p=>p[2]))));
  const X=t=>L+(t-t0)/span*pw, YV=v=>T+ph-(v-vMin)/(vMax-vMin)*ph, YI=i=>T+ph-i/iMax*ph;
  g.strokeStyle=line; g.fillStyle=mute;
  for(let k=0;k<=5;k++){
    const y=T+ph*k/5; g.beginPath(); g.moveTo(L,y); g.lineTo(W-R,y); g.stroke();
    g.textAlign="right"; g.fillText((vMax-(vMax-vMin)*k/5).toFixed(1), L-6, y+4);
    g.textAlign="left"; g.fillText((iMax-iMax*k/5).toFixed(1), W-R+6, y+4);
  }
  g.textAlign="center";
  for(let k=0;k<=4;k++){ const t=t0+span*k/4; g.fillText(fmtDur((t-t0)/60), X(t), H-6); }
  // stage boundaries
  g.setLineDash([3,4]);
  for(let k=1;k<hist.length;k++) if(hist[k][3]!==hist[k-1][3]){
    const x=X(hist[k][0]); g.beginPath(); g.moveTo(x,T); g.lineTo(x,T+ph); g.stroke();
    g.textAlign="left"; g.fillText(hist[k][3], x+4, T+12);
  }
  g.setLineDash([]); g.lineWidth=2;
  const plot=(idx,Y,col)=>{ g.strokeStyle=col; g.beginPath();
    hist.forEach((p,k)=>{ const x=X(p[0]), y=Y(p[idx]); k?g.lineTo(x,y):g.moveTo(x,y); }); g.stroke(); };
  plot(1,YV,volt); plot(2,YI,amp);
  $("range").textContent = "Left axis volts, right axis amps";
}

function render(s){
  if(!filled){ fillForm(s.cfg); filled=true; loadNet(false); }
  const active = ["connecting","running","float"].includes(s.state);
  if(wasActive && !active) fillForm(s.cfg);
  wasActive = active;
  $("v").textContent = s.history.length ? s.v.toFixed(2) : "--.--";
  $("i").textContent = s.history.length ? s.i.toFixed(3) : "-.---";
  $("ah").textContent = s.history.length ? s.ah.toFixed(2) : "-.--";
  const ok = s.history.length > 0, fx=(x,d)=>x==null ? "--" : x.toFixed(d);
  $("x_bv").textContent = ok ? fx(s.batt_v,2) : "--.--";
  $("x_p").textContent  = ok ? fx(s.p,1) : "--.-";
  $("x_t").textContent  = !ok ? "--" : fx(s.temp_int,0) + "\u00b0C" +
    (s.temp_ext==null ? "" : "  (probe " + fx(s.temp_ext,0) + "\u00b0C)");
  $("x_m").textContent   = ok && s.cc!=null ? (s.cc ? "CC" : "CV") : "--";
  $("x_vin").textContent = ok ? fx(s.vin,1) : "--.-";
  $("x_wh").textContent  = ok ? fx(s.wh,1) : "--.-";
  const PR={0:"OK",1:"OVP tripped",2:"OCP tripped"};
  $("x_pr").textContent  = !ok ? "--" : (PR[s.prot] || "Trip code "+s.prot);
  $("x_pr").className    = ok && s.prot ? "warn" : "";
  $("out").textContent = active && s.state!=="connecting" ? (s.out_on ? "ON" : "OFF") : "OFF";
  $("out").closest(".read").classList.toggle("on", active && s.state!=="connecting" && s.out_on);
  const pill=$("stage");
  pill.textContent = s.state==="idle" ? "Idle" : s.state==="connecting" ? "Connecting" : s.stage;
  pill.className = "pill " + s.state;
  $("msg").textContent = s.message;
  const hasMax = s.state==="running" && s.stage_max_min>0;
  $("barwrap").hidden = !hasMax;
  if(hasMax) $("bar").style.width = Math.min(100, s.elapsed_min/s.stage_max_min*100)+"%";
  $("clock").textContent = active && s.state!=="connecting"
    ? "Stage time " + fmtDur(s.elapsed_min) + (hasMax ? " of up to " + fmtDur(s.stage_max_min) : "") : "";
  $("start").disabled = active;
  $("stop").disabled = !active;
  $("skip").disabled = s.state!=="running";
  $("csv").disabled = !s.csv;
  document.querySelectorAll("fieldset input,fieldset select").forEach(el=>el.disabled=active);
  $("events").textContent = s.events.length ? s.events.join("\n") : "Nothing yet.";
  draw(s.history);
  if(s.wifi) renderWifi(s.wifi, active);
}

$("w_show").onchange = ()=>{ $("w_pass").type = $("w_show").checked ? "text" : "password"; };
$("w_start").onclick = async ()=>{
  const r = await post("/api/wifi/start",{ssid:$("w_ssid").value,password:$("w_pass").value,
    bssid:$("w_bssid").value,legacy:$("w_legacy").checked,
    server_ip:$("server_ip").value,server_port:$("server_port").value});
  if(!r.ok) $("w_msg").textContent = r.message;
  poll();
};
$("w_next").onclick = async ()=>{ await post("/api/wifi/next"); poll(); };
$("w_stop").onclick = async ()=>{ await post("/api/wifi/stop"); poll(); };
$("quit").onclick = async ()=>{
  if(!confirm("Quit the app? If a charge is running, the output will be switched off.")) return;
  try{ await post("/api/quit"); }catch(e){}
  document.body.innerHTML = '<main><h1>EFB Charger closed</h1><p>The app has quit. You can close this tab.</p></main>';
};
async function loadNet(force){
  try{
    const n = await (await fetch("/api/netinfo")).json();
    const dl = $("ip_list"); dl.innerHTML = "";
    n.ips.forEach(x=>{ const o=document.createElement("option"); o.value=x.ip; o.label=x.iface; dl.appendChild(o); });
    if(n.best && (force || !$("server_ip").value)) $("server_ip").value = n.best;
    $("ip_hint").textContent = n.ips.length
      ? "Found on this computer: " + n.ips.map(x=>x.ip+" ("+x.iface+")").join(", ")
      : "No network address found on this computer. Is it connected to your router?";
  }catch(e){}
}
$("ip_detect").onclick = ()=>loadNet(true);

function renderWifi(w, charging){
  const busy = ["starting","step1","broadcasting"].includes(w.state);
  if(w.message) $("w_msg").textContent = w.message + (busy && w.elapsed ? "  (" + w.elapsed + " s)" : "");
  if(w.device_ip && w.device_ip!==lastDev){
    lastDev = w.device_ip; $("client_ip").value = w.device_ip;
    if(w.server_ip) $("server_ip").value = w.server_ip;
  }
  $("w_start").disabled = busy || charging;
  $("w_stop").disabled = !busy;
  $("w_next").hidden = w.state!=="step1";
  ["w_ssid","w_pass","w_show","w_bssid","w_legacy"].forEach(id=>$(id).disabled = busy || charging);
}

async function poll(){
  try{ render(await (await fetch("/api/status")).json()); }
  catch(e){ $("msg").textContent="Lost contact with the charger program. Is it still running on the PC?"; }
}
poll(); setInterval(poll, 2000);
window.addEventListener("resize", poll);
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="RD6006 EFB charger web app")
    ap.add_argument("--host", default="127.0.0.1",
                    help="Use 0.0.0.0 to open it from your phone on the same Wi-Fi (no password!)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically")
    ap.add_argument("--server-ip", help="This computer's IP as the RD6006 should reach it "
                                        "(default: auto-detect; also editable in the page)")
    ap.add_argument("--device-ip", help="The RD6006's IP address, for 'connect to IP' mode")
    args = ap.parse_args()

    load_saved_settings()
    for flag, key in ((args.server_ip, "server_ip"), (args.device_ip, "client_ip")):
        if flag:
            try:
                ipaddress.IPv4Address(flag.strip())
            except ValueError:
                ap.error(f"'{flag}' is not a valid IPv4 address")
            DEFAULTS[key] = flag.strip()
    engine.reset()
    threading.Thread(target=local_ips, daemon=True).start()   # warm the interface cache

    url = f"http://127.0.0.1:{args.port}"
    try:
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError:
        print(f"Port {args.port} is busy: the charger app is probably already running. Opening it.")
        if not args.no_browser:
            webbrowser.open(url)
        return

    def _terminate(signum, frame):
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), _terminate)
            except Exception:
                pass

    shown = _local_ip() if args.host == "0.0.0.0" else args.host
    print(f"EFB Charger dashboard: http://{shown}:{args.port}")
    print(f"Server IP for the RD6006: {DEFAULTS['server_ip'] or best_local_ip() or 'not found'}"
          f"   (RD6006 IP: {DEFAULTS['client_ip']})")
    print("Use the Quit app button in the page (or Ctrl+C) to stop; the PSU output is switched off.")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        prov.stop()
        if engine.active:
            engine.stop()
            engine.thread.join(timeout=10)
        srv.server_close()


if __name__ == "__main__":
    main()
