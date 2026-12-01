"""
Breakpoint Proximity Chat - built-in voice chat (Windows).
pip install pymem customtkinter sounddevice numpy
Run the game, then: python prox_app.py   (the game is optional for voice-only testing)
"""
import asyncio, ctypes, json, math, os, queue, random, re, socket, struct, sys, threading, time
from collections import deque
import tkinter as tk
import customtkinter as ctk

import pymem
import pymem.process

try:
    import numpy as np
    import sounddevice as sd
    VOICE_IMPORT_ERROR = None
except Exception as _e:   # missing package or PortAudio problem
    np = sd = None
    VOICE_IMPORT_ERROR = str(_e)

# ================= GAME OFFSETS / DEFAULTS =================
PROCESS_NAME = "GRB.exe"
MODULE_NAME = "GRB.exe"
BASE_OFFSET = 0x5150F60      # [GRB.exe + 0x5150F60] + 0xD68 = X; Y = +4, Z (height) = +8
OFFSETS = []                 # no extra pointer hops
POS_OFFSET = 0xD68

DEFAULTS = {
    "ver": 2,             # settings version (2 = new default offsets)
    "prox_mode": "auto",  # "auto" (voice activation) or "ptt" (push to talk)
    "radio_mode": "auto",
    "prox_key": 0x56,     # V  (Windows virtual-key codes)
    "radio_key": 0x42,    # B
    "mute_key": 0,        # 0 = not set
    "mute_beep": True,    # short beep when the mute key toggles
    "radio_vol": 100,     # radio volume in percent (100 = about 65% of normal voice after the radio filter)
    "name": "",           # shown to other players
    "player_vol": {},     # per-player max volume in percent, by player id
    "player_id": "",
    "process": PROCESS_NAME,
    "base_offset": hex(BASE_OFFSET),
    "offsets": ",".join(hex(o) for o in OFFSETS),
    "pos_offset": hex(POS_OFFSET),
    "server_ip": "",
    "port": "7777",
    "host": False,
    "full": 5,            # meters: full volume
    "max": 50,            # meters: hearing range
    "radio": True,        # beyond range: heard over the radio
    "distortion": 60,     # radio distortion (0-100)
    "static_pct": 20,     # radio hiss (0-100, 100 = loudest)
    "mic_thr": 10,        # mic threshold (0-100)
    "mute": False,
    "in_dev": "Default",
    "out_dev": "Default",
}
UPDATE_HZ = 10
STATIC_MAX = 0.30         # hiss loudness at slider 100%
# ===========================================================


def resource_path(name):
    """Path to a bundled file (works from source and from a PyInstaller exe)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "prox_settings.json")


def static_level(pct):
    return max(0.0, min(1.0, pct / 100.0)) * STATIC_MAX


# ---- push-to-talk keys (Windows virtual-key codes, read globally so they work inside the game) ----
_KEY_NAMES = {0x04: "Mouse 3", 0x05: "Mouse 4", 0x06: "Mouse 5", 0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter",
              0x10: "Shift", 0x11: "Ctrl", 0x12: "Alt", 0x13: "Pause", 0x14: "Caps Lock", 0x20: "Space",
              0x21: "Page Up", 0x22: "Page Down", 0x23: "End", 0x24: "Home", 0x25: "Left", 0x26: "Up",
              0x27: "Right", 0x28: "Down", 0x2D: "Insert", 0x2E: "Delete", 0x6A: "Num *", 0x6B: "Num +",
              0x6D: "Num -", 0x6E: "Num .", 0x6F: "Num /", 0x90: "Num Lock", 0x91: "Scroll Lock",
              0xA0: "Left Shift", 0xA1: "Right Shift", 0xA2: "Left Ctrl", 0xA3: "Right Ctrl",
              0xA4: "Left Alt", 0xA5: "Right Alt", 0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".",
              0xBF: "/", 0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'"}


def key_name(vk):
    if not vk:
        return "Not set"
    if vk in _KEY_NAMES:
        return _KEY_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"Num {vk - 0x60}"
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    return f"Key 0x{vk:02X}"


def beep_async(freq):
    """Short local beep (not sent to other players) so you hear the mute state change in game."""
    try:
        import winsound
        threading.Thread(target=winsound.Beep, args=(freq, 90), daemon=True).start()
    except Exception:
        pass


def key_down(vk):
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(int(vk)) & 0x8000)
    except Exception:
        return False


# Voice packet types: 1 = auto (listeners decide by distance), 2 = radio, 3 = proximity only
def pick_channel(pm, rm, active, prox_key, radio_key):
    """What to transmit right now: 0 = nothing, 1 = auto, 2 = radio, 3 = proximity only.
    pm / rm are "auto" or "ptt"; active = mic is above the threshold; *_key = push-to-talk key held."""
    if pm == "auto" and rm == "auto":
        return 1 if active else 0
    if rm == "ptt" and pm == "auto":
        return 2 if radio_key else (3 if active else 0)       # radio key silences proximity
    if pm == "ptt" and rm == "auto":
        return 3 if prox_key else (2 if active else 0)        # proximity key silences radio
    return 2 if radio_key else (3 if prox_key else 0)


def chan_gain(cfg, chan, fade, pv, far):
    """How loud a received frame is. Returns (gain, use_radio_effect)."""
    rv = max(0.0, cfg.get("radio_vol", 100) / 100.0)
    if chan == 2:                            # radio: heard by everyone at radio volume
        return pv * rv, True
    if chan == 3:                            # proximity only: fades to silence beyond the range
        return fade * pv, False
    if far:                                  # auto voice beyond the range: over the radio (if enabled)
        return (pv * rv, True) if cfg.get("radio", True) else (0.0, False)
    return fade * pv, False


def fade_for(dist, full, mx):
    """Distance fade 0..1 and whether the player is beyond the hearing range."""
    if dist <= full:
        return 1.0, False
    if dist >= mx:
        return 0.0, True
    t = (dist - full) / (mx - full)
    return (1 - t) ** 2, False


def player_fade(pos, me, now, full, mx):
    """pos = (x, y, z, last_seen) or None. Returns (fade, beyond_range, stale)."""
    if pos is not None and now - pos[3] > 3:
        return 1.0, False, True
    if pos is None or me is None:
        return 1.0, False, False
    f, far = fade_for(math.dist(me, pos[:3]), full, mx)
    return f, far, False


# ---------------- Game memory ----------------
class Game:
    def __init__(self, process, base_offset, offsets, pos_offset, abs_addr=None):
        self.process = process
        self.abs_addr = abs_addr
        self.base_offset, self.offsets, self.pos_offset = base_offset, offsets, pos_offset
        self.pm = pymem.Pymem(process)
        self.base = pymem.process.module_from_name(self.pm.process_handle, process).lpBaseOfDll

    def describe(self):
        """What exactly did we attach to? (helps when one PC behaves differently)"""
        try:
            pid = self.pm.process_id
            size = ctypes.c_ulong(520)
            buf = ctypes.create_unicode_buffer(520)
            ctypes.windll.kernel32.QueryFullProcessImageNameW(self.pm.process_handle, 0, buf, ctypes.byref(size))
            same = [p.th32ProcessID for p in pymem.process.list_processes()
                    if p.szExeFile.decode(errors="ignore").lower() == self.process.lower()]
            return (f"Attached to {self.process} PID {pid}, file: {buf.value}, module base {self.base:#x}, "
                    f"processes with this name: {len(same)} {same}")
        except Exception as e:
            return f"Attached to {self.process} (details unavailable: {e})"

    def position(self):
        if self.abs_addr:                      # session address found by Calibrate
            addr = self.abs_addr
        else:
            addr = self.pm.read_longlong(self.base + self.base_offset)
            for off in self.offsets:
                addr = self.pm.read_longlong(addr + off)
            addr += self.pos_offset
        return (self.pm.read_float(addr), self.pm.read_float(addr + 4), self.pm.read_float(addr + 8))


# ---------------- Calibrate (memory scan) ----------------
def plausible(p):
    """Looks like a real Auroa position: finite, sensible ranges, at most one tiny component."""
    x, y, z = p
    return (all(math.isfinite(v) for v in p) and abs(x) < 20000 and abs(y) < 20000
            and -200 < z < 3000 and sum(abs(v) < 3 for v in p) <= 1)


def loose(p):
    return all(math.isfinite(v) and abs(v) < 100000 for v in p)


def track_walk(read, start, walk_s, step_s, sleep, ok=plausible):
    """Sample candidates while the player walks; returns per-candidate movement statistics."""
    st = {c: {"min": [p[0], p[1]], "max": [p[0], p[1]], "last": p, "step": 0.0, "travel": 0.0, "bad": 0}
          for c, p in start.items()}
    t_end = time.time() + walk_s
    while time.time() < t_end:
        sleep(step_s)
        for c, s_ in st.items():
            try:
                p = read(c)
            except Exception:
                s_["bad"] += 1
                continue
            if not ok(p):
                s_["bad"] += 1
                continue
            d = math.dist(p, s_["last"])
            s_["step"] = max(s_["step"], d)
            s_["travel"] += d
            s_["last"] = p
            s_["min"] = [min(s_["min"][0], p[0]), min(s_["min"][1], p[1])]
            s_["max"] = [max(s_["max"][0], p[0]), max(s_["max"][1], p[1])]
    return st


def pick_walkers(st):
    """Keep paths that move like a walking player: smooth, no jitter, realistic distance."""
    good = []
    for c, s_ in st.items():
        rx, ry = s_["max"][0] - s_["min"][0], s_["max"][1] - s_["min"][1]
        moved = math.hypot(rx, ry)
        # real walking: both axes change (walk in a curve), smooth steps, little back-and-forth jitter
        if (s_["bad"] <= 2 and s_["step"] < 60 and 4 < moved < 3000 and rx > 1 and ry > 1
                and s_["travel"] <= 6 * moved):
            good.append((c, dict(s_, moved=moved)))
    return good


# ---- memory scan (Calibrate) ----
class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", ctypes.c_ulong), ("PartitionId", ctypes.c_ushort),
                ("RegionSize", ctypes.c_size_t), ("State", ctypes.c_ulong),
                ("Protect", ctypes.c_ulong), ("Type", ctypes.c_ulong)]


def parse_ref(text):
    nums = re.findall(r"-?\d+(?:\.\d+)?", text or "")
    return tuple(float(n) for n in nums[:3]) if len(nums) >= 3 else None


def read_chunks(handle, chunk=32 << 20):
    """Yield (address, bytes, owned_bytes) for every writable committed region of the process."""
    k32 = ctypes.windll.kernel32
    k32.VirtualQueryEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_MBI), ctypes.c_size_t]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                      ctypes.POINTER(ctypes.c_size_t)]
    k32.ReadProcessMemory.restype = ctypes.c_int
    h = ctypes.c_void_p(handle)
    addr, mbi = 0, _MBI()
    while addr < 0x7FFFFFFF0000:
        if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        base, size = mbi.BaseAddress or 0, mbi.RegionSize
        if mbi.State == 0x1000 and (mbi.Protect & 0xCC) and not (mbi.Protect & 0x100):   # committed, writable
            off = 0
            while off < size:
                n = min(chunk, size - off)
                want = min(n + 8, size - off)                 # +8: triples that straddle a chunk edge
                buf = ctypes.create_string_buffer(want)
                got = ctypes.c_size_t(0)
                if k32.ReadProcessMemory(h, ctypes.c_void_p(base + off), buf, want, ctypes.byref(got)) and got.value >= 12:
                    yield base + off, buf.raw[:got.value], n
                off += n
        addr = base + size


def scan_triples(chunks, ref, tol=40.0, tolz=40.0, limit=300000):
    """Find float triples (x, y, z) near the reference position. Returns (addresses, truncated)."""
    rx, ry, rz = ref
    found = []
    for addr, data, owned in chunks:
        n = len(data) // 4
        if n < 3:
            continue
        f = np.frombuffer(data, dtype=np.float32, count=n)
        own = min(owned // 4, n - 2)
        if own <= 0:
            continue
        with np.errstate(invalid="ignore"):
            idx = np.flatnonzero(np.abs(f[:own] - rx) < tol)
            if idx.size:
                idx = idx[(np.abs(f[idx + 1] - ry) < tol) & (np.abs(f[idx + 2] - rz) < tolz)]
        found.extend(addr + int(i) * 4 for i in idx)
        if len(found) > limit:
            return found, True
    return found, False


def read3(handle, address):
    k32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(12)
    got = ctypes.c_size_t(0)
    if not k32.ReadProcessMemory(ctypes.c_void_p(handle), ctypes.c_void_p(address), buf, 12, ctypes.byref(got)) or got.value < 12:
        raise OSError("read failed")
    return struct.unpack("<3f", buf.raw)


# ---------------- Relay server (TCP positions + UDP voice) ----------------
class VoiceRelay(asyncio.DatagramProtocol):
    """Forwards voice packets (UDP) to every other known peer."""
    def __init__(self):
        self.peers = {}

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        now = time.time()
        self.peers[addr] = now            # hello packets register / refresh the peer
        if not data or data[0] not in (1, 2, 3):
            return
        for a, seen in list(self.peers.items()):
            if now - seen > 10:
                del self.peers[a]
            elif a != addr:
                self.transport.sendto(data, a)


class Relay(threading.Thread):
    def __init__(self, port, log):
        super().__init__(daemon=True)
        self.port, self.log = port, log
        self.stop_evt = threading.Event()
        self.clients = set()

    async def handle(self, reader, writer):
        self.clients.add(writer)
        self.log(f"Relay: player connected {writer.get_extra_info('peername')[0]}")
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                for w in list(self.clients):
                    if w is not writer:
                        try:
                            w.write(line)
                        except Exception:
                            self.clients.discard(w)
        except Exception:
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    async def main(self):
        loop = asyncio.get_running_loop()
        server = udp = None
        try:
            server = await asyncio.start_server(self.handle, "0.0.0.0", self.port)
            udp, _ = await loop.create_datagram_endpoint(VoiceRelay, local_addr=("0.0.0.0", self.port))
        except OSError as e:
            self.log(f"Relay failed to start (is another copy already hosting?): {e}")
            if server:
                server.close()
            return
        self.log(f"Relay listening on port {self.port} (TCP positions + UDP voice)")
        while not self.stop_evt.is_set():
            await asyncio.sleep(0.3)
        server.close()
        udp.close()
        for w in list(self.clients):
            w.close()
        await server.wait_closed()

    def run(self):
        asyncio.run(self.main())

    def stop(self):
        self.stop_evt.set()


# ---------------- Voice chat ----------------
RATE = 16000              # 16 kHz mono
FRAME = 320               # 20 ms per packet
VOICE_HDR = struct.Struct("<BQI")   # packet type, sender id, sequence


def mulaw_encode(x):
    """int16 samples -> 8-bit mu-law bytes (halves the bandwidth)."""
    x = np.clip(x.astype(np.float32) / 32768.0, -1.0, 1.0)
    y = np.sign(x) * np.log1p(255.0 * np.abs(x)) / np.log1p(255.0)
    return np.round((y + 1.0) * 127.5).astype(np.uint8).tobytes()


def mulaw_decode(b):
    q = np.frombuffer(b, dtype=np.uint8).astype(np.float32)
    y = q / 127.5 - 1.0
    return (np.sign(y) * ((256.0 ** np.abs(y)) - 1.0) / 255.0).astype(np.float32)


def list_devices():
    ins, outs = ["Default"], ["Default"]
    if sd is None:
        return ins, outs
    try:
        devs = list(sd.query_devices())
        apis = sd.query_hostapis()

        def build(use_filter):
            try:
                allowed = set(apis[sd.default.hostapi]["devices"]) if use_filter else None
            except Exception:
                allowed = None
            i_, o_ = ["Default"], ["Default"]
            for idx, d in enumerate(devs):
                if allowed is not None and idx not in allowed:
                    continue
                tag = "" if use_filter else f" [{apis[d['hostapi']]['name']}]"
                if d["max_input_channels"] > 0:
                    i_.append(f"{idx}: {d['name']}{tag}")
                if d["max_output_channels"] > 0:
                    o_.append(f"{idx}: {d['name']}{tag}")
            return i_, o_

        ins, outs = build(True)
        if len(ins) == 1 or len(outs) == 1:      # fallback: list every device
            ins2, outs2 = build(False)
            ins = ins2 if len(ins) == 1 else ins
            outs = outs2 if len(outs) == 1 else outs
    except Exception:
        pass
    return ins, outs


class Voice:
    def __init__(self, ip, port, my_id, cfg, log):
        self.addr = (ip, port)
        self.my_id = int(my_id)
        self.cfg, self.log = cfg, log
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock.ioctl(socket.SIO_UDP_CONNRESET, False)   # Windows: ignore ICMP resets
        except Exception:
            pass
        self.sock.settimeout(0.5)
        self.lock = threading.Lock()
        self.buffers, self.prefill, self.state, self.fx = {}, {}, {}, {}
        self.level = 0.0
        self.seq = 0
        self.hang = 0
        self.tail = 0
        self.last_chan = 0
        self.dup_warned = False
        self.stop_evt = threading.Event()
        self.in_stream = self.out_stream = None
        self.rng = np.random.default_rng()

    @staticmethod
    def _dev(name):
        return None if name in (None, "", "Default") else int(str(name).split(":")[0])

    def start(self):
        self.in_stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME,
                                        device=self._dev(self.cfg.get("in_dev")), callback=self._mic_cb)
        self.out_stream = sd.OutputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=FRAME,
                                          device=self._dev(self.cfg.get("out_dev")), callback=self._out_cb)
        threading.Thread(target=self._recv_loop, daemon=True).start()
        threading.Thread(target=self._hello_loop, daemon=True).start()
        self.in_stream.start()
        self.out_stream.start()

    def stop(self):
        self.stop_evt.set()
        for st in (self.in_stream, self.out_stream):
            try:
                if st:
                    st.stop()
                    st.close()
            except Exception:
                pass
        try:
            self.sock.close()
        except Exception:
            pass

    def set_state(self, sid, fade, pv, far):
        with self.lock:
            self.state[sid] = (fade, pv, far)

    def known_ids(self):
        with self.lock:
            return list(self.buffers)

    def clear_state(self, sid):
        with self.lock:
            self.state.pop(sid, None)

    def _send(self, data):
        try:
            self.sock.sendto(data, self.addr)
        except OSError:
            pass

    def _hello_loop(self):
        while not self.stop_evt.is_set():
            self._send(VOICE_HDR.pack(0, self.my_id, 0))
            self.stop_evt.wait(1.0)

    def _recv_loop(self):
        while not self.stop_evt.is_set():
            try:
                data, _ = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                if self.stop_evt.is_set():
                    break
                time.sleep(0.05)
                continue
            if len(data) <= VOICE_HDR.size or data[0] not in (1, 2, 3):
                continue
            _, sid, _ = VOICE_HDR.unpack_from(data)
            if sid == self.my_id:                 # never play my own voice back
                if not self.dup_warned:
                    self.dup_warned = True
                    self.log("Heard a voice packet with MY player ID. Another PC probably copied your "
                             "prox_settings.json: delete that file on one of the PCs and restart it.")
                continue
            frame = mulaw_decode(data[VOICE_HDR.size:])
            with self.lock:
                self.buffers.setdefault(sid, deque(maxlen=10)).append((frame, data[0]))

    def _mic_cb(self, indata, frames, t, status):
        x = indata[:, 0]
        rms = float(np.sqrt(np.mean((x.astype(np.float32) / 32768.0) ** 2)))
        self.level = min(1.0, rms / 0.1)
        if self.cfg.get("mute"):
            self.hang = self.tail = 0
            return
        thr = self.cfg.get("mic_thr", 10) / 100.0 * 0.1
        if rms > thr:
            self.hang = 15                      # voice-activation tail (~300 ms)
            active = True
        elif self.hang > 0:
            self.hang -= 1
            active = True
        else:
            active = False
        pm, rm = self.cfg.get("prox_mode", "auto"), self.cfg.get("radio_mode", "auto")
        prox_key = pm == "ptt" and key_down(self.cfg.get("prox_key", 0x56))
        radio_key = rm == "ptt" and key_down(self.cfg.get("radio_key", 0x42))
        chan = pick_channel(pm, rm, active, prox_key, radio_key)
        if chan and (prox_key or radio_key):
            self.tail, self.last_chan = 8, chan         # keep the channel ~160 ms after releasing a key
        elif not chan and self.tail > 0:
            self.tail -= 1
            chan = self.last_chan
        if not chan:
            return
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self._send(VOICE_HDR.pack(chan, self.my_id, self.seq) + mulaw_encode(x))

    def _out_cb(self, outdata, frames, t, status):
        mix = np.zeros(frames, dtype=np.float32)
        with self.lock:
            for sid, dq in self.buffers.items():
                if self.prefill.get(sid, True):
                    if len(dq) < 3:             # small jitter buffer before playback starts
                        continue
                    self.prefill[sid] = False
                if not dq:
                    self.prefill[sid] = True
                    continue
                f, chan = dq.popleft()
                fade, pv, far = self.state.get(sid, (1.0, 1.0, False))
                gain, radio = chan_gain(self.cfg, chan, fade, pv, far)
                if gain <= 0.001:
                    continue
                if len(f) != frames:
                    g = np.zeros(frames, dtype=np.float32)
                    n = min(frames, len(f))
                    g[:n] = f[:n]
                    f = g
                if radio:
                    f = self._radio_fx(sid, f)
                mix += f * gain
        np.clip(mix, -1.0, 1.0, out=mix)
        outdata[:, 0] = mix

    def _radio_fx(self, sid, x):
        """Walkie-talkie voice: band-limit, soft overdrive, crunch, crackle, hiss.
        Kept at roughly the same loudness as normal voice (the Radio volume slider scales it)."""
        amt = max(0.0, min(1.0, self.cfg.get("distortion", 60) / 100.0))
        st = self.fx.setdefault(sid, [0.0, 0.0, 0.0])    # prev input, highpass, lowpass
        px, hp, lp = st
        out = [0.0] * len(x)
        for i, v in enumerate(x.tolist()):
            hp = 0.93 * (hp + v - px)
            px = v
            lp += 0.6 * (hp - lp)
            out[i] = lp
        st[0], st[1], st[2] = px, hp, lp
        n = len(out)
        k = 1.0 + 8.0 * amt
        y = np.tanh(np.array(out, dtype=np.float32) * k) / k       # unity gain for speech, soft-limits peaks
        if amt > 0.25:
            c = 1 + int(3 * amt)                                   # sample-rate crunch
            if c > 1:
                y = np.repeat(y[::c], c)[:n]
            step = 0.003 + 0.027 * amt * amt                       # bit crush (scaled to speech level)
            y = np.round(y / step) * step
        if amt > 0:                                                # crackle
            spikes = self.rng.random(n, dtype=np.float32) < (0.004 * amt)
            y = y + spikes * (self.rng.random(n, dtype=np.float32) * 2.0 - 1.0) * 0.12
        hiss = static_level(self.cfg.get("static", 20)) * 0.4      # hiss
        if hiss > 0:
            y = y + (self.rng.random(n, dtype=np.float32) * 2.0 - 1.0) * hiss
        return y.astype(np.float32)


# ---------------- Engine ----------------
class Engine(threading.Thread):
    def __init__(self, cfg, ip, port, player_id, log, on_state):
        super().__init__(daemon=True)
        self.cfg, self.ip, self.port, self.my_id = cfg, ip, port, player_id
        self.log, self.on_state = log, on_state
        self.stop_evt = threading.Event()
        self.positions = {}
        self.names = {}
        self.seen = {}
        self.roster = {}
        self.voice = None
        self.info = {"me": None, "dists": {}, "pos": {}}

    def stop(self):
        self.stop_evt.set()

    def net_loop(self, sock):
        buf = b""
        while not self.stop_evt.is_set():
            try:
                chunk = sock.recv(4096)
            except OSError:
                break
            if not chunk:
                if not self.stop_evt.is_set():
                    self.log("Server closed the connection.")
                    self.stop_evt.set()
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    m = json.loads(line)
                    uid = str(m["id"])
                    if not uid.isdigit() or uid == str(self.my_id):
                        continue
                    self.seen[uid] = time.time()
                    if m.get("name"):
                        self.names[uid] = str(m["name"])[:24]
                    if "x" in m:
                        p = (m["x"], m["y"], m["z"])
                        if all(math.isfinite(v) and abs(v) < 100000 for v in p) and any(p):
                            self.positions[uid] = (p[0], p[1], p[2], time.time())
                except Exception:
                    pass

    def run(self):
        sock = voice = None
        try:
            self.log("Opening game memory...")
            game = None
            try:
                game = Game(self.cfg["process"], self.cfg["base_offset"], self.cfg["offsets"], self.cfg["pos_offset"],
                            self.cfg.get("abs_addr"))
                self.log(game.describe())
            except Exception as e:
                self.log(f"Game not found ({e}). Voice only: everyone will be at full volume.")
            self.log(f"Connecting to server {self.ip}:{self.port}...")
            sock = socket.create_connection((self.ip, self.port), timeout=5)
            sock.settimeout(None)
            threading.Thread(target=self.net_loop, args=(sock,), daemon=True).start()
            voice = Voice(self.ip, self.port, self.my_id, self.cfg, self.log)
            voice.start()
            self.voice = voice
            self.on_state(True)
            self.log("Running. Use headphones to avoid echo.")

            last_err = None
            last_hello = 0.0
            while not self.stop_evt.is_set():
                now = time.time()
                me = None
                msg = {"id": self.my_id, "name": self.cfg.get("name", "")}
                if game:
                    try:
                        me = game.position()
                    except Exception as e:
                        if str(e) != last_err:
                            self.log(f"Position read failed: {e}")
                            last_err = str(e)
                        time.sleep(1)
                        continue
                    if not all(math.isfinite(v) and abs(v) < 100000 for v in me) or not any(me):
                        if last_err != "invalid":
                            self.log("Your position reads 0,0,0 or garbage, so the pointer isn't tracking your character. "
                                     "Voice only for you (not sharing a position). Check the offsets or use Calibrate.")
                            last_err = "invalid"
                        me = None
                    else:
                        if last_err:
                            self.log("Position read OK.")
                            last_err = None
                        msg.update(x=me[0], y=me[1], z=me[2])
                        sock.sendall((json.dumps(msg) + "\n").encode())
                        last_hello = now

                if "x" not in msg and now - last_hello > 2:      # presence + name when no position
                    sock.sendall((json.dumps(msg) + "\n").encode())
                    last_hello = now

                mx = float(self.cfg["max"])
                full = min(float(self.cfg["full"]), mx - 1)
                dists = {}
                pos_seen = {}
                pvols = self.cfg.get("player_vol", {})
                for uid in set(self.positions) | {str(i) for i in voice.known_ids()}:
                    pos = self.positions.get(uid)
                    pv = max(0.0, min(2.0, pvols.get(uid, 100) / 100.0))
                    fade, far, stale = player_fade(pos, me, now, full, mx)
                    if stale:                    # player left the game: no position, just their own volume
                        self.positions.pop(uid, None)
                    elif pos is not None:
                        pos_seen[uid] = pos[:3]
                        if me is not None:
                            dists[uid] = math.dist(me, pos[:3])
                    voice.set_state(int(uid), fade, pv, far)
                self.roster = {u: self.names.get(u, "") for u, t in list(self.seen.items()) if now - t < 8}
                self.info = {"me": me, "dists": dists, "pos": pos_seen}
                time.sleep(1 / UPDATE_HZ)
        except Exception as e:
            self.log(f"Error: {e}")
        finally:
            try:
                if voice:
                    voice.stop()
                    self.voice = None
                if sock:
                    sock.close()
            finally:
                self.on_state(False)
                self.log("Stopped.")


# ---------------- UI ----------------
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

GREEN, GREEN_H = "#22c55e", "#16a34a"
RED, RED_H = "#ef4444", "#dc2626"
BG = "#0e1016"
SIDEBAR = "#141824"
CARD = "#171c2b"
BORDER = "#262e44"
FIELD = "#0e1016"
ACCENT, ACCENT_H = "#7c83ff", "#a3a8ff"
MUTED = "#8f99b2"
NAVTXT = "#a3acc0"


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Breakpoint Proximity Chat")
        self.geometry("800x820")
        self.resizable(True, True)
        self.minsize(720, 520)
        self.logq = queue.Queue()
        self.stateq = queue.Queue()
        self.engine = None
        self.relay = None
        self.preview = None
        self.preview_level = 0.0
        self.uiq = queue.Queue()
        self.finding = False

        s = dict(DEFAULTS)
        saved = {}
        try:
            saved = json.load(open(SETTINGS_FILE))
            s.update(saved)
        except Exception:
            pass
        if saved and saved.get("ver") != 2:                 # old saved offsets -> new defaults
            for k in ("process", "base_offset", "offsets", "pos_offset"):
                s[k] = DEFAULTS[k]
        pid = str(s.get("player_id", ""))
        if not (pid.isdigit() and len(pid) >= 15):          # unique id, created once per install
            pid = str(random.randint(10 ** 16, 10 ** 17))
        self.player_id = pid

        self.v_name = tk.StringVar(value=s["name"])
        self.player_vol = {str(k): int(v) for k, v in dict(s.get("player_vol", {})).items()}
        self.v_name.trace_add("write", lambda *_: self.sync())
        self.roster_key = None
        self.v_ip = tk.StringVar(value=s["server_ip"])
        self.v_port = tk.StringVar(value=s["port"])
        self.v_host = tk.BooleanVar(value=s["host"])
        self.v_full = tk.DoubleVar(value=s["full"])
        self.v_max = tk.DoubleVar(value=s["max"])
        self.v_radio = tk.BooleanVar(value=s["radio"])
        self.v_dist = tk.DoubleVar(value=s["distortion"])
        self.v_static = tk.DoubleVar(value=s["static_pct"])
        self.v_thr = tk.DoubleVar(value=s["mic_thr"])
        self.v_mute = tk.BooleanVar(value=s["mute"])
        self.v_pmode = tk.StringVar(value=s["prox_mode"])
        self.v_rmode = tk.StringVar(value=s["radio_mode"])
        self.v_pkey = tk.IntVar(value=int(s["prox_key"]))
        self.v_rkey = tk.IntVar(value=int(s["radio_key"]))
        self.v_rvol = tk.DoubleVar(value=s["radio_vol"])
        self.capturing = None
        self.v_mkey = tk.IntVar(value=int(s["mute_key"]))
        self.v_beep = tk.BooleanVar(value=s["mute_beep"])
        self.key_vars = {"prox": self.v_pkey, "radio": self.v_rkey, "mute": self.v_mkey}
        self._mute_was_down = False
        self.v_proc = tk.StringVar(value=s["process"])
        self.v_base = tk.StringVar(value=s["base_offset"])
        self.v_offs = tk.StringVar(value=s["offsets"])
        self.v_pos = tk.StringVar(value=s["pos_offset"])
        self.v_abs = tk.StringVar(value="")      # session address (not saved)
        self.v_ref = tk.StringVar(value="")
        self.dev_in, self.dev_out = list_devices()
        self.v_in = tk.StringVar(value=s["in_dev"] if s["in_dev"] in self.dev_in else "Default")
        self.v_out = tk.StringVar(value=s["out_dev"] if s["out_dev"] in self.dev_out else "Default")
        self.cfg = {}
        self.sync()

        # window icon (used when icon.ico sits next to the script / is bundled in the exe)
        ico = resource_path("icon.ico")
        if os.path.exists(ico):
            self.after(250, lambda: self.iconbitmap(ico))   # delayed: CTk resets the icon at startup

        # logo shown top-left (logo.png next to the script / bundled in the exe; needs: pip install pillow)
        self.logo_img = None
        try:
            from PIL import Image
            lp = resource_path("logo.png")
            if os.path.exists(lp):
                self.logo_img = ctk.CTkImage(light_image=Image.open(lp), dark_image=Image.open(lp), size=(36, 36))
        except Exception:
            self.logo_img = None

        # ---- layout: sidebar (left) + pages (right) ----
        self.configure(fg_color=BG)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        side = ctk.CTkFrame(self, width=210, corner_radius=0, fg_color=SIDEBAR)
        side.grid(row=0, column=0, sticky="nsew")
        side.pack_propagate(False)
        content = ctk.CTkFrame(self, fg_color="transparent")
        content.grid(row=0, column=1, sticky="nsew")

        logo_row = ctk.CTkFrame(side, fg_color="transparent")
        logo_row.pack(fill="x", padx=16, pady=(22, 18))
        if self.logo_img:
            ctk.CTkLabel(logo_row, image=self.logo_img, text="").pack(side="left")
        else:
            ctk.CTkFrame(logo_row, width=34, height=34, corner_radius=10, fg_color=ACCENT).pack(side="left")
        txt = ctk.CTkFrame(logo_row, fg_color="transparent")
        txt.pack(side="left", padx=(10, 0))
        ctk.CTkLabel(txt, text="Proximity Chat", font=ctk.CTkFont(size=15, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(txt, text="Ghost Recon Breakpoint", text_color=MUTED, font=ctk.CTkFont(size=10)).pack(anchor="w")

        self.nav_btns = {}
        for name in ("Overview", "Connection", "Game offsets", "Console"):
            b = ctk.CTkButton(side, text=name, anchor="w", height=38, corner_radius=10, fg_color="transparent",
                              hover_color="#1c2236", text_color=NAVTXT, font=ctk.CTkFont(size=13),
                              command=lambda n=name: self.show_page(n))
            b.pack(fill="x", padx=12, pady=2)
            self.nav_btns[name] = b

        # bottom of the sidebar: Start / Stop (lowest) and the status above it
        self.btn = ctk.CTkButton(side, text="Start", height=44, corner_radius=12,
                                 font=ctk.CTkFont(size=15, weight="bold"),
                                 fg_color=GREEN, hover_color=GREEN_H, command=self.toggle)
        self.btn.pack(side="bottom", fill="x", padx=16, pady=(8, 18))
        self.status = ctk.CTkLabel(side, text="\u25cf Stopped", text_color=MUTED, anchor="w",
                                   font=ctk.CTkFont(weight="bold"))
        self.status.pack(side="bottom", fill="x", padx=20, pady=(0, 2))

        self.pages = {}
        self.wrap_labels = []
        self._wrap_w = 0
        self.content = content
        content.bind("<Configure>", self.on_content_resize)

        def new_page(name, scroll=True):
            self._page = (ctk.CTkScrollableFrame(content, fg_color="transparent") if scroll
                          else ctk.CTkFrame(content, fg_color="transparent"))
            self.pages[name] = self._page
            return self._page

        def gfield(parent, r, c, text, var, ph=None):
            f = ctk.CTkFrame(parent, fg_color="transparent")
            f.grid(row=r, column=c, sticky="ew", padx=(0, 6) if c == 0 else (6, 0), pady=(0, 6))
            ctk.CTkLabel(f, text=text, text_color=MUTED, font=ctk.CTkFont(size=11)).pack(anchor="w")
            e = ctk.CTkEntry(f, textvariable=var, height=32, fg_color=FIELD, border_color=BORDER,
                             corner_radius=8, placeholder_text=ph)
            e.pack(fill="x", pady=(3, 0))
            return e

        def grid2(card):
            g = ctk.CTkFrame(card, fg_color="transparent")
            g.pack(fill="x", padx=12, pady=(0, 4))
            g.grid_columnconfigure((0, 1), weight=1)
            return g

        def menu_row(card, text, values, var, cmd):
            r = ctk.CTkFrame(card, fg_color="transparent")
            r.pack(fill="x", padx=12, pady=(0, 6))
            ctk.CTkLabel(r, text=text).pack(side="left")
            m = ctk.CTkOptionMenu(r, values=values, variable=var, width=160, height=32, fg_color=FIELD,
                                  button_color=BORDER, button_hover_color=BORDER, dynamic_resizing=False,
                                  command=cmd)
            m.pack(side="right", fill="x", expand=True, padx=(16, 0))
            return m

        # ================= Overview =================
        new_page("Overview")
        card = self.card("Voice")
        self.m_in = menu_row(card, "Microphone", self.dev_in, self.v_in, self.on_device)
        self.m_out = menu_row(card, "Speakers / headphones", self.dev_out, self.v_out, lambda _v: self.sync())
        self.thr_val = self.slider(card, "Mic threshold", self.v_thr, 0, 100, "")
        self.label(card, "Mic level (talk above the threshold to transmit)")
        self.mic_bar = ctk.CTkProgressBar(card, height=8, progress_color=GREEN, fg_color="#2a3250")
        self.mic_bar.set(0)
        self.mic_bar.pack(fill="x", padx=12, pady=(2, 10))
        for which, title, vmode, vkey in (("prox", "Proximity", self.v_pmode, self.v_pkey),
                                          ("radio", "Radio", self.v_rmode, self.v_rkey)):
            row = ctk.CTkFrame(card, fg_color="transparent")
            row.pack(fill="x", padx=12, pady=(0, 6))
            ctk.CTkLabel(row, text=title, width=90, anchor="w").pack(side="left")
            seg = ctk.CTkSegmentedButton(row, values=["Auto", "Push to talk"], fg_color="#1d2336",
                                         selected_color="#3a4366", selected_hover_color="#3a4366",
                                         unselected_color="#1d2336", unselected_hover_color="#252d45",
                                         text_color="#e8eaf0", corner_radius=8,
                                         command=lambda v, vm=vmode: self.on_tx_mode(vm, v))
            seg.set("Push to talk" if vmode.get() == "ptt" else "Auto")
            seg.pack(side="left", padx=(0, 10))
            kb = ctk.CTkButton(row, text=key_name(vkey.get()), width=96, height=28, fg_color=FIELD,
                               border_width=1, border_color=BORDER, hover_color=BORDER,
                               command=lambda w=which: self.capture_key(w))
            kb.pack(side="left")
            setattr(self, f"btn_key_{which}", kb)
        mrow = ctk.CTkFrame(card, fg_color="transparent")
        mrow.pack(fill="x", padx=12, pady=(0, 6))
        ctk.CTkLabel(mrow, text="Mute key", width=90, anchor="w").pack(side="left")
        self.btn_key_mute = ctk.CTkButton(mrow, text=key_name(self.v_mkey.get()), width=96, height=28,
                                          fg_color=FIELD, border_width=1, border_color=BORDER,
                                          hover_color=BORDER, command=lambda: self.capture_key("mute"))
        self.btn_key_mute.pack(side="left", padx=(0, 6))
        ctk.CTkButton(mrow, text="Clear", width=50, height=28, fg_color="transparent", text_color=ACCENT_H,
                      hover_color=CARD, command=self.clear_mute_key).pack(side="left")
        srow = ctk.CTkFrame(card, fg_color="transparent")
        srow.pack(fill="x", padx=12, pady=(4, 4))
        ctk.CTkSwitch(srow, text="Mute my mic", variable=self.v_mute, command=self.sync,
                      progress_color=RED).pack(side="left", padx=(0, 24))
        ctk.CTkSwitch(srow, text="Beep when muting / unmuting", variable=self.v_beep,
                      progress_color=GREEN).pack(side="left")
        self.note(card, "Auto = mic threshold. Push to talk = hold the key (click a key box to change it). "
                        "A held key overrides the other channel: radio key > proximity key. "
                        "The mute key mutes every channel.")

        card = self.card("Proximity & radio")
        self.full_val = self.slider(card, "Full-volume distance", self.v_full, 1, 50, " m")
        self.max_val = self.slider(card, "Hearing range", self.v_max, 10, 300, " m")
        self.rvol_val = self.slider(card, "Radio volume", self.v_rvol, 0, 150, "%")
        self.dist_val = self.slider(card, "Radio distortion", self.v_dist, 0, 100, "%")
        self.static_val = self.slider(card, "Radio hiss", self.v_static, 0, 100, "%")
        ctk.CTkSwitch(card, text="Auto voice beyond range plays over the radio", variable=self.v_radio,
                      command=self.sync, progress_color=GREEN).pack(anchor="w", padx=12, pady=(4, 12))

        card = self.card("Players")
        self.note(card, "Each player's max volume. Their volume fades with distance as a percentage of it, "
                        "and over the radio it is this level times the Radio volume.")
        self.players_frame = ctk.CTkFrame(card, fg_color="transparent")
        self.players_frame.pack(fill="x", pady=(4, 6))
        self.refresh_players({})

        # ================= Connection =================
        new_page("Connection")
        card = self.card("Connection")
        self.label(card, "Your name (shown to other players)")
        self.e_name = self.field(card, self.v_name)
        self.label(card, "Server")
        srv = ctk.CTkFrame(card, fg_color="transparent")
        srv.pack(fill="x", padx=12, pady=(0, 4))
        self.e_ip = ctk.CTkEntry(srv, textvariable=self.v_ip, height=34, fg_color=FIELD, border_color=BORDER,
                                 corner_radius=8, placeholder_text="Host's Radmin VPN IP")
        self.e_ip.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.e_port = ctk.CTkEntry(srv, textvariable=self.v_port, width=80, height=34, fg_color=FIELD,
                                   border_color=BORDER, corner_radius=8)
        self.e_port.pack(side="right")
        self.sw_host = ctk.CTkSwitch(card, text="I'm hosting the server on this PC", variable=self.v_host,
                                     command=self.toggle_host, progress_color=GREEN)
        self.sw_host.pack(anchor="w", padx=12, pady=(6, 2))
        self.host_hint = self.note(card, "")

        card = self.card("You")
        for text, attr, value in (("Player ID", None, f"...{self.player_id[-6:]}"),
                                  ("Players connected", "lbl_count", "0")):
            r = ctk.CTkFrame(card, fg_color="transparent")
            r.pack(fill="x", padx=12, pady=(0, 8))
            ctk.CTkLabel(r, text=text).pack(side="left")
            lab = ctk.CTkLabel(r, text=value, text_color=MUTED if attr is None else "#e8eaf0",
                               font=ctk.CTkFont(weight="bold" if attr else "normal"))
            lab.pack(side="right")
            if attr:
                setattr(self, attr, lab)

        card = self.card("Hosting checklist")
        for line in ("Share your Radmin VPN IP with your friends",
                     "Allow TCP and UDP port 7777 in the Windows firewall",
                     "Everyone runs the same version of the app"):
            ctk.CTkLabel(card, text="\u2022  " + line, anchor="w").pack(fill="x", padx=12, pady=(0, 6))

        # ================= Game offsets =================
        new_page("Game offsets")
        card = self.card("Game offsets")
        self.note(card, "Defaults work for the current game version. Change them only if a PC reads wrong.")
        g = grid2(card)
        self.e_proc = gfield(g, 0, 0, "Process name", self.v_proc)
        self.e_base = gfield(g, 0, 1, "Base offset (hex)", self.v_base)
        self.e_offs = gfield(g, 1, 0, "Pointer offsets (hex, comma separated)", self.v_offs, "none")
        self.e_pos = gfield(g, 1, 1, "Final offset (hex, where X is)", self.v_pos)
        self.btn_reset = ctk.CTkButton(card, text="Reset to defaults", height=32, width=140, fg_color=FIELD,
                                       border_width=1, border_color=BORDER, hover_color=BORDER,
                                       text_color="#c9d0ff", command=self.reset_offsets)
        self.btn_reset.pack(anchor="w", padx=12, pady=(2, 12))

        card = self.card("Calibrate (memory scan)")
        self.note(card, "Use if the offsets read wrong: stand within ~20 m of a player who stays still, paste "
                        "their position (the 'You:' numbers on THEIR Live card), press Calibrate, walk away.")
        g = grid2(card)
        self.e_ref = gfield(g, 0, 0, "Their position (x, y, z)", self.v_ref, "e.g. -8940, -3103, 344")
        self.e_abs = gfield(g, 0, 1, "Session address (valid until the game restarts)", self.v_abs)
        self.btn_cal = ctk.CTkButton(card, text="Calibrate (memory scan)", height=32, width=190, fg_color=FIELD,
                                     border_width=1, border_color=BORDER, hover_color=BORDER,
                                     text_color="#c9d0ff", command=self.calibrate)
        self.btn_cal.pack(anchor="w", padx=12, pady=(2, 12))

        card = self.card("Live")
        self.live = ctk.CTkLabel(card, text="Not running", justify="left", anchor="w", wraplength=480,
                                 font=ctk.CTkFont(family="Consolas", size=12), text_color=MUTED)
        self.live.pack(fill="x", padx=12, pady=(0, 12))
        self.wrap_labels.append(self.live)

        # ================= Console =================
        new_page("Console", scroll=False)
        card = self.card("Console")
        card.pack_configure(fill="both", expand=True, pady=(6, 12))
        self.logbox = ctk.CTkTextbox(card, fg_color=FIELD, border_width=1, border_color=BORDER, corner_radius=10,
                                     font=ctk.CTkFont(family="Consolas", size=12), wrap="word")
        self.logbox.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.logbox.configure(state="disabled")

        self.show_page("Overview")

        self.refresh_labels()
        self.toggle_host()
        if sd is None:
            if getattr(sys, "frozen", False):
                self.log(f"Voice libraries missing ({VOICE_IMPORT_ERROR}). Rebuild the exe with sounddevice and numpy installed.")
            else:
                self.log(f"Voice libraries not found ({VOICE_IMPORT_ERROR}). Install them into THIS Python with:")
                self.log(f'"{sys.executable}" -m pip install sounddevice numpy')
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.poll)
        self.after(25, self.hotkey_poll)
        self.after(400, self.start_preview)

    # ---- widget helpers ----
    def card(self, title):
        frame = ctk.CTkFrame(self._page, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER)
        frame.pack(fill="x", padx=12, pady=6)
        ctk.CTkLabel(frame, text=title.upper(), text_color=MUTED,
                     font=ctk.CTkFont(size=10, weight="bold")).pack(anchor="w", padx=12, pady=(8, 2))
        return frame

    def note(self, parent, text):
        """Muted help text that wraps to the window width."""
        lab = ctk.CTkLabel(parent, text=text, text_color=MUTED, font=ctk.CTkFont(size=11), justify="left",
                           anchor="w", wraplength=480)
        lab.pack(fill="x", padx=12, pady=(0, 8))
        self.wrap_labels.append(lab)
        return lab

    def on_content_resize(self, event=None):
        w = max(220, (event.width if event is not None else self.content.winfo_width()) - 100)
        if w != self._wrap_w:
            self._wrap_w = w
            for lab in self.wrap_labels:
                lab.configure(wraplength=w)

    def label(self, parent, text):
        ctk.CTkLabel(parent, text=text, text_color=MUTED, font=ctk.CTkFont(size=11)).pack(anchor="w", padx=12)

    def slider(self, parent, text, var, lo, hi, unit):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(2, 0))
        ctk.CTkLabel(row, text=text).pack(side="left")
        val = ctk.CTkLabel(row, text="", font=ctk.CTkFont(weight="bold"))
        val.pack(side="right")
        val.unit = unit
        ctk.CTkSlider(parent, from_=lo, to=hi, number_of_steps=int(hi - lo), variable=var,
                      progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_H,
                      command=lambda _v: self.on_slide()).pack(fill="x", padx=12, pady=(0, 5))
        return val

    def field(self, parent, var):
        e = ctk.CTkEntry(parent, textvariable=var, height=32, fg_color=FIELD, border_color=BORDER, corner_radius=8)
        e.pack(fill="x", padx=12, pady=(0, 6))
        return e

    def parse_game_cfg(self):
        for e in (self.e_proc, self.e_base, self.e_offs, self.e_pos):
            e.configure(border_color=BORDER)
        try:
            proc = self.v_proc.get().strip()
            if not proc:
                raise ValueError
            base = int(self.v_base.get().strip(), 16)
            offs = [int(x.strip(), 16) for x in self.v_offs.get().split(",") if x.strip()]
            pos = int(self.v_pos.get().strip(), 16)
            abs_txt = self.v_abs.get().strip()
            abs_addr = int(abs_txt, 16) if abs_txt else None
        except ValueError:
            for e in (self.e_base, self.e_offs, self.e_pos):
                e.configure(border_color=RED)
            self.log("Game offsets must be hex numbers like 0x59A39C8 (offsets separated by commas).")
            return None
        return {"process": proc, "base_offset": base, "offsets": offs, "pos_offset": pos, "abs_addr": abs_addr}

    def calibrate(self):
        if self.engine is not None or self.finding:
            return
        ref = parse_ref(self.v_ref.get())
        if ref is None:
            self.e_ref.configure(border_color=RED)
            self.log("Calibrate: paste the other player's position as three numbers (x, y, z).")
            return
        self.e_ref.configure(border_color=BORDER)
        proc = self.v_proc.get().strip()
        self.finding = True
        self.btn_cal.configure(state="disabled", text="Scanning... follow the console")
        threading.Thread(target=self._calibrate_worker, args=(proc, ref), daemon=True).start()

    def _calibrate_worker(self, proc, ref):
        def done(text, addr=None):
            def fn():
                self.finding = False
                self.btn_cal.configure(state="normal", text="Calibrate (memory scan)")
                if addr:
                    self.v_abs.set(hex(addr))
            self.uiq.put(fn)
            self.log(text)
        try:
            game = Game(proc, 0, [], 0)
        except Exception as e:
            done(f"Calibrate: can't open the game ({e}). Start the game first.")
            return
        handle = game.pm.process_handle
        self.log(game.describe())
        self.log("Calibrate: scanning memory near (%.0f, %.0f, %.0f). The other player must stand still. "
                 "This can take 20-90 seconds..." % ref)
        try:
            t0 = time.time()
            found, truncated = scan_triples(read_chunks(handle), ref)
        except Exception as e:
            done(f"Calibrate: scan failed: {e}")
            return
        self.log(f"Scan finished in {time.time() - t0:.0f} s: {len(found)} candidate addresses.")
        if truncated:
            done("Calibrate: far too many matches. Check the pasted position and try again.")
            return
        if not found:
            done("Calibrate: no matches. Check the position you pasted, and stand within ~20 m of that player.")
            return
        self.log("NOW WALK away from that player, about 30 m, curving a little (not perfectly straight), over the next 12 seconds. Starting in 3 s...")
        time.sleep(3)

        def read(a):
            return read3(handle, a)
        start = {}
        for a in found:
            try:
                start[a] = read(a)
            except Exception:
                pass
        st = track_walk(read, start, 12.0, 0.3, time.sleep, ok=loose)
        good = pick_walkers(st)
        good.sort(key=lambda t: (t[1]["travel"] / max(t[1]["moved"], 1.0), -t[1]["moved"]))
        if not good:
            done("Calibrate: nothing moved like a walking player. Walk 30 m+ in a gentle curve and try again.")
            return
        for a, s_ in good[:3]:
            self.log("  candidate %s: moved %.0f m" % (hex(a), s_["moved"]))
        done(f"Calibrate: {len(good)} address(es) track you. Using {hex(good[0][0])} for this game session. "
             "Press Start. If you restart the game or respawn, calibrate again.", addr=good[0][0])

    def reset_offsets(self):
        self.v_proc.set(DEFAULTS["process"])
        self.v_base.set(DEFAULTS["base_offset"])
        self.v_offs.set(DEFAULTS["offsets"])
        self.v_pos.set(DEFAULTS["pos_offset"])
        self.v_abs.set("")

    def refresh_players(self, roster):
        key = tuple(sorted(roster.items()))
        if key == self.roster_key:
            return
        self.roster_key = key
        for w in self.players_frame.winfo_children():
            w.destroy()
        if not roster:
            ctk.CTkLabel(self.players_frame, text="No other players connected.", text_color=MUTED,
                         font=ctk.CTkFont(size=11)).pack(anchor="w", padx=12)
            return
        for uid, name in sorted(roster.items(), key=lambda t: (t[1] or "~", t[0])):
            var = tk.DoubleVar(value=self.player_vol.get(uid, 100))
            row = ctk.CTkFrame(self.players_frame, fg_color="transparent")
            row.pack(fill="x", padx=12, pady=(2, 0))
            ctk.CTkLabel(row, text=name or f"Player ...{uid[-6:]}").pack(side="left")
            val = ctk.CTkLabel(row, text=f"{int(var.get())}%", font=ctk.CTkFont(weight="bold"))
            val.pack(side="right")

            def cmd(_v, uid=uid, var=var, val=val):
                self.player_vol[uid] = int(var.get())
                val.configure(text=f"{int(var.get())}%")
            ctk.CTkSlider(self.players_frame, from_=0, to=200, number_of_steps=200, variable=var,
                          progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_H,
                          command=cmd).pack(fill="x", padx=12, pady=(0, 5))

    def on_tx_mode(self, var, value):
        var.set("ptt" if value == "Push to talk" else "auto")
        self.sync()

    def capture_key(self, which):
        """Click, then press any key or mouse button 3/4/5 (Esc cancels)."""
        if self.capturing:
            return
        self.capturing = which
        var = self.key_vars[which]
        btn = getattr(self, f"btn_key_{which}")
        btn.configure(text="Press a key...")
        held = {vk for vk in range(1, 255) if key_down(vk)}

        def poll():
            if self.capturing != which:
                return
            for vk in range(3, 255):
                if vk in held:
                    if not key_down(vk):
                        held.discard(vk)          # was held when we started: ignore until released
                    continue
                if key_down(vk):
                    if vk != 0x1B:
                        var.set(vk)
                        self.sync()
                    btn.configure(text=key_name(var.get()))
                    self.capturing = None
                    self._mute_was_down = True    # don't let the key we just picked toggle the mute
                    return
            self.after(30, poll)
        self.after(30, poll)

    def clear_mute_key(self):
        self.v_mkey.set(0)
        self.btn_key_mute.configure(text=key_name(0))

    def hotkey_poll(self):
        """Mute key: toggles the mic mute (works while stopped too). Polled ~40x per second."""
        vk = int(self.v_mkey.get())
        down = bool(vk) and not self.capturing and key_down(vk)
        if down and not self._mute_was_down:
            self.v_mute.set(not self.v_mute.get())
            self.sync()
            muted = self.v_mute.get()
            self.log("Mic muted" if muted else "Mic unmuted")
            if self.v_beep.get():
                beep_async(450 if muted else 900)
        self._mute_was_down = down
        self.after(25, self.hotkey_poll)

    def show_page(self, name):
        for p in self.pages.values():
            p.pack_forget()
        self.pages[name].pack(fill="both", expand=True, padx=(6, 6), pady=(8, 6))
        for n, b in self.nav_btns.items():
            on = n == name
            b.configure(fg_color="#232a45" if on else "transparent", text_color="#ffffff" if on else NAVTXT,
                        font=ctk.CTkFont(size=13, weight="bold" if on else "normal"))

    def on_slide(self):
        self.sync()
        self.refresh_labels()

    def refresh_labels(self):
        self.full_val.configure(text=f"{int(self.v_full.get())}{self.full_val.unit}")
        self.max_val.configure(text=f"{int(self.v_max.get())}{self.max_val.unit}")
        self.dist_val.configure(text=f"{int(self.v_dist.get())}%")
        self.static_val.configure(text=f"{int(self.v_static.get())}%")
        self.rvol_val.configure(text=f"{int(self.v_rvol.get())}%")
        self.thr_val.configure(text=f"{int(self.v_thr.get())}")

    def sync(self):
        self.cfg["full"] = int(self.v_full.get())
        self.cfg["max"] = int(self.v_max.get())
        self.cfg["radio"] = self.v_radio.get()
        self.cfg["distortion"] = int(self.v_dist.get())
        self.cfg["static"] = int(self.v_static.get())
        self.cfg["mic_thr"] = int(self.v_thr.get())
        self.cfg["mute"] = self.v_mute.get()
        self.cfg["in_dev"] = self.v_in.get()
        self.cfg["out_dev"] = self.v_out.get()
        self.cfg["name"] = self.v_name.get().strip()[:24]
        self.cfg["prox_mode"] = self.v_pmode.get()
        self.cfg["radio_mode"] = self.v_rmode.get()
        self.cfg["prox_key"] = int(self.v_pkey.get())
        self.cfg["radio_key"] = int(self.v_rkey.get())
        self.cfg["radio_vol"] = int(self.v_rvol.get())
        self.cfg["player_vol"] = self.player_vol

    # ---- live mic meter while stopped ----
    def on_device(self, _value=None):
        self.sync()
        self.start_preview()

    def start_preview(self):
        self.stop_preview()
        if self.engine is not None or sd is None:
            return
        try:
            def cb(indata, frames, t, status):
                x = indata[:, 0].astype(np.float32) / 32768.0
                self.preview_level = min(1.0, float(np.sqrt(np.mean(x * x))) / 0.1)
            self.preview = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME,
                                          device=Voice._dev(self.v_in.get()), callback=cb)
            self.preview.start()
        except Exception as e:
            self.preview = None
            self.log(f"Mic test unavailable: {e}")

    def stop_preview(self):
        p = self.preview
        self.preview = None
        self.preview_level = 0.0
        if p:
            try:
                p.stop()
                p.close()
            except Exception:
                pass

    # ---- state ----
    def toggle_host(self):
        locked = self.engine is not None
        if self.v_host.get():
            self.e_ip.configure(state="disabled")
            self.host_hint.configure(text="Friends connect to your Radmin IP. Allow TCP + UDP port 7777 in the firewall.")
        else:
            self.e_ip.configure(state="disabled" if locked else "normal")
            self.host_hint.configure(text="Untick to connect to someone else's server.")

    def log(self, text):
        self.logq.put(text)

    def poll(self):
        try:
            while True:
                line = self.logq.get_nowait()
                self.logbox.configure(state="normal")
                self.logbox.insert("end", time.strftime("%H:%M:%S  ") + line + "\n")
                self.logbox.see("end")
                self.logbox.configure(state="disabled")
        except queue.Empty:
            pass
        try:
            while True:
                self.apply_running(self.stateq.get_nowait())
        except queue.Empty:
            pass
        try:
            while True:
                fn = self.uiq.get_nowait()
                try:
                    fn()
                except Exception:
                    pass
        except queue.Empty:
            pass
        eng = self.engine
        v = getattr(eng, "voice", None) if eng else None
        self.mic_bar.set(v.level if v else self.preview_level)
        self.refresh_players(dict(eng.roster) if (eng and v) else {})
        if eng and v:
            n = len(eng.roster)
            self.status.configure(text="\u25cf Running \u00b7 %d player%s" % (n, "" if n == 1 else "s"), text_color=GREEN)
            self.lbl_count.configure(text=str(n))
            me = eng.info["me"]
            lines = [("You:         %.0f, %.0f, %.0f" % me) if me else "You: no valid position (voice only)"]
            for uid, (px, py, pz) in sorted(eng.info["pos"].items()):
                d = eng.info["dists"].get(uid)
                dist = ("%.0f m  " % d) if d is not None else ""
                lines.append("...%s: %s(%.0f, %.0f, %.0f)" % (uid[-6:], dist, px, py, pz))
            if len(lines) == 1 and me:
                lines.append("No other players with a position yet")
            self.live.configure(text="\n".join(lines))
        elif not eng:
            self.live.configure(text="Not running")
            self.lbl_count.configure(text="0")
        self.after(100, self.poll)

    def apply_running(self, running):
        if running:
            self.stop_preview()
            self.btn.configure(text="Stop", fg_color=RED, hover_color=RED_H, state="normal")
            self.status.configure(text="\u25cf Running", text_color=GREEN)
        else:
            self.after(200, self.start_preview)
            self.btn.configure(text="Start", fg_color=GREEN, hover_color=GREEN_H, state="normal")
            self.status.configure(text="\u25cf Stopped", text_color=MUTED)
            self.engine = None
            self.save()
            if self.relay:
                self.relay.stop()
                self.relay = None
        state = "disabled" if running else "normal"
        self.e_port.configure(state=state)
        for w in (self.e_proc, self.e_base, self.e_offs, self.e_pos, self.btn_reset, self.e_ref, self.btn_cal, self.e_abs):
            w.configure(state=state)
        self.sw_host.configure(state=state)
        self.m_in.configure(state=state)
        self.m_out.configure(state=state)
        self.toggle_host()

    def save(self):
        data = {"ver": 2, "name": self.v_name.get().strip()[:24], "player_vol": self.player_vol,
                "player_id": self.player_id, "process": self.v_proc.get().strip(),
                "base_offset": self.v_base.get().strip(), "offsets": self.v_offs.get().strip(),
                "pos_offset": self.v_pos.get().strip(), "server_ip": self.v_ip.get().strip(),
                "port": self.v_port.get().strip(), "host": self.v_host.get(),
                "full": int(self.v_full.get()), "max": int(self.v_max.get()), "radio": self.v_radio.get(),
                "prox_mode": self.v_pmode.get(), "radio_mode": self.v_rmode.get(),
                "prox_key": int(self.v_pkey.get()), "radio_key": int(self.v_rkey.get()),
                "mute_key": int(self.v_mkey.get()), "mute_beep": self.v_beep.get(),
                "radio_vol": int(self.v_rvol.get()),
                "distortion": int(self.v_dist.get()), "static_pct": int(self.v_static.get()),
                "mic_thr": int(self.v_thr.get()), "mute": self.v_mute.get(),
                "in_dev": self.v_in.get(), "out_dev": self.v_out.get()}
        try:
            json.dump(data, open(SETTINGS_FILE, "w"))
        except Exception:
            pass

    def toggle(self):
        if self.engine is not None:
            self.engine.stop()
            self.btn.configure(state="disabled", text="Stopping...")
            self.after(6000, lambda: self.btn.configure(state="normal"))
            return
        if self.finding:
            self.log("Calibrate is still running. Wait for it to finish.")
            return
        if sd is None or np is None:
            self.log("Voice needs two extra packages. Run: pip install sounddevice numpy")
            return
        self.e_ip.configure(border_color=BORDER)
        try:
            port = int(self.v_port.get())
        except ValueError:
            self.log("Port must be a number (default 7777).")
            return
        ip = self.v_ip.get().strip()
        if not self.v_host.get() and not ip:
            self.e_ip.configure(border_color=RED)
            self.log("Enter the host's Radmin VPN IP, or tick 'I'm hosting' if you are the host.")
            return
        g = self.parse_game_cfg()
        if g is None:
            return
        self.cfg.update(g)
        self.save()
        self.sync()
        if self.v_host.get():
            self.relay = Relay(port, self.log)
            self.relay.start()
            ip = "127.0.0.1"
            time.sleep(0.5)
        self.status.configure(text="\u25cf Starting...", text_color="#f59e0b")
        self.stop_preview()
        self.engine = Engine(self.cfg, ip, port, self.player_id, self.log, self.stateq.put)
        self.engine.start()

    def on_close(self):
        self.save()
        self.stop_preview()
        if self.engine:
            self.engine.stop()
            self.engine.join(timeout=3)
        if self.relay:
            self.relay.stop()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
