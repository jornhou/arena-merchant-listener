# -*- coding: utf-8 -*-
"""战地行商 · 拾取音实时鉴定（本机监听版）

原理：用 WASAPI 回环录下扬声器正在播放的声音（等于录游戏的输出），
      检测到一次「拾取音」事件后，取 1.4s 波形与 17 段原声做归一化互相关，
      取最相似的一组，弹窗显示组名、价位带与该组藏品上限。

用法：
    python listen.py               正常监听（游戏开着就行，不用切窗口）
    python listen.py --list        列出可用的回环设备
    python listen.py --device 耳机  指定设备（名称片段）
    python listen.py --selftest    自检：依次播放 4 段原声，看能否认回来
"""
import argparse
import collections
import json
import os
import queue
import re
import sys
import threading
import time

_T0 = time.time()   # 进程里能记的最早时刻，配合 ZD_TIMING 看启动卡在哪一段
import wave

np = None           # 延迟导入：numpy 冷启动要一两秒，先让小窗出来再导（见 _load_numpy）

HERE = os.path.dirname(os.path.abspath(__file__))
# 打包后 HERE 指向 exe 旁边的资源目录（onedir 结构下是 exe 同级的 _internal），
# 这一版不再每次启动把整个程序解压到 %TEMP%，杀软误报和"首次十几秒没窗口"都没了。

APP_NAME = "战地行商 · 听声辨物"
APP_VERSION = "1.0.11"
APP_ID = "arena-merchant-listener"


def state_dir():
    """用户状态目录（记住的设备、界面偏好）：%LOCALAPPDATA%\战地行商听声辨物。

    免安装版里 HERE 是临时解压目录，进程一退就删，不能往里写。
    """
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    p = os.path.join(base, "战地行商听声辨物")
    try:
        os.makedirs(p, exist_ok=True)
    except Exception:
        pass
    return p


SR = 48000          # 采集与素材采样率
TSR = 16000         # 比对用降采样率
STRIDE = SR // TSR
NFFT = 32768
WIN_SEC = 1.45      # 每次事件取多长的窗口
PREROLL = 0.06      # 提前一点，避免切掉起音
DEVICE = None       # --device 指定的设备名片段
SOURCE = "auto"     # 采集来源：auto（默认，先试只抓游戏）/ process / device
SELFTEST_LOG = None # 自检时记录识别序列
READY = threading.Event()   # 采集流就绪
DEVICE_CHANGED = threading.Event()  # 小窗里换过设备，让监听线程自动重连
RECORD_PATH = None  # 调试：把采集到的声音存成 wav

# 音色指纹：16k 采样下 2048 点 FFT（频率分辨率 7.8Hz），24 个对数频带
NBAND = 24
W_NCC = 0.85        # 波形相关权重（离线核对：≥0.85 全对，再低就会把 04/05 认混）
W_TONE = 0.15       # 音色余弦权重（实测 0.15 最优，调到 0.25/0.35 反而更差）
AUG_N = 3           # 每类模板的增广份数：叠不同频响倾斜，吸收扬声器/耳机差异
COARSE_K = 8        # 粗筛保留的候选类数，避免全量比对拖慢实时
RECHECK_SCORE = 0.60  # 首选分数低于这个值就退回全量精算，防止粗筛漏掉真答案
BEDGE = None        # 24 个频带的边界，和 numpy 一起推迟计算（见 _load_numpy）


def _load_numpy():
    """把 numpy 的导入推迟到小窗已经出现之后。

    冷启动时 numpy 那一堆 pyd 要被杀软扫一遍，一秒多就没跑；放在模块顶部的话
    用户看到的就是"双击了、什么都没发生"。窗口先出来，再慢慢导。
    """
    global np, BEDGE
    if np is not None:
        return
    import numpy
    np = numpy
    BEDGE = np.round(np.geomspace(80.0, 7000.0, NBAND + 1) / (TSR / 2048)).astype(int)


# ---------------------------------------------------------------- 素材
def load_refs(snd_dir, groups):
    rng = np.random.default_rng(20261114)
    refs = []
    for g in groups:
        path = os.path.join(snd_dir, "snd%02d.wav" % g["id"])
        if not os.path.exists(path):
            raise SystemExit(
                "缺少声音样本：%s\n"
                "本仓库不附带游戏原声（版权原因）。请按 docs/samples.md "
                "把自己录制的 %d 段 wav 放进 snd\\ 后再运行。" % (path, len(groups))
            )
        with wave.open(path, "rb") as w:
            n, ch, sw, fr = w.getnframes(), w.getnchannels(), w.getsampwidth(), w.getframerate()
            raw = w.readframes(n)
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if ch > 1:
            x = x.reshape(-1, ch).mean(axis=1)
        if fr != SR:
            raise SystemExit("素材采样率不是 48k：%s" % path)
        t = preprocess(x)
        for k in range(AUG_N):
            tv = t if k == 0 else tilt_var(t, float(rng.uniform(-0.32, 0.32)))
            refs.append({
                "id": g["id"], "name": g["name"], "info": g,
                "len": len(tv),
                "fft": np.fft.rfft(tv, NFFT),
                "energy": float(np.sum(tv * tv)),
                "band": bandvec(tv),
                "aug": k,
            })
    return refs


def preprocess(x):
    """一阶高通 + 降采样到 16k，去掉低频轰鸣，让比对更稳。"""
    x = np.asarray(x, dtype=np.float32)
    d = np.empty_like(x)
    d[0] = x[0]
    d[1:] = x[1:] - 0.965 * x[:-1]
    n = len(d) // STRIDE
    d = d[: n * STRIDE].reshape(n, STRIDE)
    y = d.mean(axis=1)
    y = y - y.mean()
    return y.astype(np.float32)


def tilt_var(t, a):
    """给模板叠一个一阶倾斜，模拟别的扬声器/耳机听同一段声音时的频响差异。"""
    y = np.empty_like(t)
    y[0] = t[0]
    y[1:] = t[1:] - a * t[:-1]
    y = y - y.mean()
    return y.astype(np.float32)


def bandvec(seg):
    """24 个对数频带的能量形状（去掉整体响度，只留音色），用于第二道鉴别。"""
    seg = np.asarray(seg, dtype=np.float32)
    if len(seg) < 64:
        return np.zeros(NBAND)
    n = 2048
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)), n)) ** 2
    v = np.zeros(NBAND)
    for b in range(NBAND):
        lo, hi = BEDGE[b], BEDGE[b + 1]
        v[b] = spec[lo:hi].sum()
    v = np.log(v + 1e-12)
    v -= v.mean()
    nrm = np.linalg.norm(v) + 1e-9
    return v / nrm


def _ncc_at(w, W, cs, n, r):
    """单条模板的归一化互相关峰值，返回 (峰值, 峰值处起点 lag)。"""
    L = r["len"]
    den_e = max(r["energy"], 1e-12)
    if L >= n:
        t = np.fft.irfft(np.conj(r["fft"]) * W, NFFT)[:n]
        return float(np.sum(t)) / np.sqrt(max(cs[n], 1e-12) * den_e), 0
    m = n - L + 1
    cc = np.fft.irfft(W * np.conj(r["fft"]), NFFT)[:m]
    es = cs[L:] - cs[:m]
    ratio = cc / np.sqrt(np.maximum(es, 1e-12) * den_e)
    k = int(np.argmax(ratio))
    return float(ratio[k]), k


def _score_class(w, W, cs, n, r, out):
    """算一类里最优的一份模板；同类多份变体之间按波形相关取最好。"""
    ncc, lag = _ncc_at(w, W, cs, n, r)
    seg = w[lag:lag + r["len"]]
    cos = float(np.dot(bandvec(seg), r["band"]))
    cur = out.get(r["id"])
    if cur is None or ncc > cur[0][0]:
        out[r["id"]] = ((ncc, cos), r, lag)


def _order(out):
    """排序：波形相关优先，音色余弦只在波形几乎并列时用来区分。

    低分场景下音色余弦会失真（整段都对不齐时频谱形状也变），让它主导
    会把"波形明明最像"的那类压下去，所以只当并列时的判据。
    """
    items = list(out.values())
    items.sort(key=lambda p: (-p[0][0], -p[0][1]))
    return [(W_NCC * p[0][0] + W_TONE * (p[0][1] + 1.0) * 0.5, p[1], p[2]) for p in items]


def match(refs, win):
    """返回 [(score, ref, lag16), ...] 降序，每类只保留最高分的一条。

    score = 0.85 * 波形相关 + 0.15 * 音色余弦。
    两段式：先用原始模板粗筛出最像的几类，再对这些类和它们的频响增广精算；
    全都偏暗时退回全量精算，避免粗筛把真答案挡在外面。
    """
    w = preprocess(win)
    if len(w) < 64:
        return []
    n = len(w)
    W = np.fft.rfft(w, NFFT)
    cs = np.concatenate(([0.0], np.cumsum(w * w, dtype=np.float64)))

    rough = []
    for r in refs:
        if r.get("aug"):
            continue
        rough.append((_ncc_at(w, W, cs, n, r)[0], r["id"]))
    rough.sort(key=lambda p: -p[0])
    keep = {p[1] for p in rough[:COARSE_K]}

    best = {}
    for r in refs:
        if r["id"] in keep:
            _score_class(w, W, cs, n, r, best)
    ranked = _order(best)

    if not ranked or ranked[0][0] < RECHECK_SCORE:
        best = {}
        for r in refs:
            _score_class(w, W, cs, n, r, best)
        ranked = _order(best)
    return ranked


# ---------------------------------------------------------------- 采集
class DeviceOpenError(RuntimeError):
    """设备列得出来、但系统不给开流（PortAudio -9996 Invalid device 之类）。"""

    def __init__(self, name, detail=""):
        self.name = name
        self.detail = detail or ""
        RuntimeError.__init__(self, "%s 打不开：%s" % (self.name, self.detail))


def _lp_fir(cut, taps=63):
    """Hamming 窗低通，cut 为归一化截止频率（相对 src 采样率，0~0.5）。"""
    m = np.arange(taps) - (taps - 1) / 2.0
    h = np.sinc(2.0 * cut * m) * np.hamming(taps)
    s = float(h.sum())
    return (h / s).astype(np.float32) if s else h.astype(np.float32)


class _Resampler:
    """把设备实际采样率统一搬到 48k。

    2.4G 接收器（HECATE G5 那类）常被驱动锁在 96k/192k，Windows 面板里还改不动。
    原实现按设备标称率存 buf、却按 48k 算窗口和步进，时间轴被拉长 2~4 倍，
    波形相关度直接摊平，于是永远认不出来（小窗一直"等待拾取音"）。
    这里降采样前先过一道低通防混叠，块之间用 pending + 分数插值保持相位连续。
    """

    def __init__(self, src_rate, dst_rate=SR):
        self.src = int(src_rate)
        self.dst = int(dst_rate or SR)
        self.step = self.src / float(self.dst)
        self.pend = np.zeros(0, dtype=np.float32)
        self.pos = 0.0
        self.fir = _lp_fir(0.47 * self.dst / float(self.src)) if self.src > self.dst else None

    def __call__(self, x):
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        if len(x) == 0 or abs(self.step - 1.0) < 1e-9:
            return x
        buf = np.concatenate((self.pend, x)) if len(self.pend) else x
        if self.fir is not None and len(buf) > 3:
            buf = np.convolve(buf, self.fir, mode="same").astype(np.float32)
        if len(buf) < 2:
            self.pend = buf
            return np.zeros(0, dtype=np.float32)
        n_out = int((len(buf) - 1 - self.pos) / self.step) + 1
        if n_out <= 0:
            self.pend = buf
            return np.zeros(0, dtype=np.float32)
        idx = self.pos + np.arange(n_out) * self.step
        i0 = np.floor(idx).astype(np.int64)
        frac = (idx - i0).astype(np.float32)
        i1 = np.minimum(i0 + 1, len(buf) - 1)
        out = buf[i0] * (1.0 - frac) + buf[i1] * frac
        self.pos = float(idx[-1] + self.step)
        keep = int(np.floor(self.pos))
        if keep > 0:
            buf = buf[keep:]
            self.pos -= keep
        self.pend = buf
        return out


def _norm_devname(name):
    """设备名归一化：去 [Loopback]、去 "3- " / "(3) " 这类端口前缀、去空白大小写。

    同一只 2.4G 接收器插到不同口（或驱动重复安装）会被枚举成
    "扬声器 (HECATE G5)"、"3- 扬声器 (HECATE G5)"，原来按全等匹配保活永远配不上，
    回环没人喂静音，read 就永久卡住。
    """
    s = (name or "").replace("[Loopback]", "").strip().lower()
    s = re.sub(r"^\(?\d+\)?[-\s]+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


HFP_HINTS = ("hands-free", "handsfree", "ag audio", "免持", "免手持", "headset earphone")
BT_HINTS = ("蓝牙", "bluetooth", "airpods", "buds", "freebuds", "soundcore", "edifier",
            "漫步者", "jbl", "bose", "beats", "wh-1000", "wf-1000", "galaxy",
            "stereo", "立体声", " bt", "bt)")

# 游戏进程名里可能出现的字样：默认自动认，用户不用再设置。
# "uagame" 是 WeGame 渠道实测的容器进程名（窗口标题就叫「暗区突围：无限」）。
PROC_HINTS = ("arenabreakout", "arena breakout", "arenabreakoutinfinite",
              "ab-infinite", "abinfinite", "ab infinite", "暗区突围",
              "abgame", "abgameclient", "abclient", "uagame")

# 这些进程名一眼就不是游戏，自动识别时跳过
PROC_SKIP = ("python", "pythonw", "explorer", "svchost", "chrome", "msedge", "firefox",
             "discord", "wechat", "weixin", "qq", "yy", "kook", "steam", "steamwebhelper",
             "battle.net", "epicgameslauncher", "launcher", "obs64", "vmware", "code")


def _pid_alive(pid):
    """进程还活着吗（只看得到就不算，要真的还在跑）。"""
    import ctypes
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok) and code.value == 259      # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return False


def _iter_procs(with_title=True):
    """枚举进程：[(pid, exe 名, 窗口标题)]，只保留看得见窗口的（游戏一定有窗口）。"""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    titles = {}
    if with_title:
        try:
            k32 = ctypes.windll.kernel32
            u32 = ctypes.windll.user32
            buf = ctypes.create_unicode_buffer(512)
            pids = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _cb(hwnd, _lp):
                if not u32.IsWindowVisible(hwnd):
                    return True
                n = u32.GetWindowTextW(hwnd, buf, 512)
                if n:
                    p = wintypes.DWORD()
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                    titles.setdefault(int(p.value), buf.value)
                return True
            u32.EnumWindows(_cb, 0)
        except Exception:
            titles = {}

    out = []
    try:
        snap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap == -1:
            return out
        try:
            e = PROCESSENTRY32W()
            e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = ctypes.windll.kernel32.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                pid = int(e.th32ProcessID)
                name = (e.szExeFile or "").strip()
                if name and pid:
                    out.append((pid, name, titles.get(pid, "")))
                ok = ctypes.windll.kernel32.Process32NextW(snap, ctypes.byref(e))
        finally:
            ctypes.windll.kernel32.CloseHandle(snap)
    except Exception:
        return out
    return out


def find_pid_by_exe(exe):
    """按 exe 名找 pid（不分大小写、允许只写一部分）。"""
    want = (exe or "").strip().lower()
    if not want:
        return None
    want_base = want[:-4] if want.endswith(".exe") else want
    best = None
    for pid, name, _t in _iter_procs():
        n = name.lower()
        if n == want or n == (want_base + ".exe") or want_base == (n[:-4] if n.endswith(".exe") else n):
            return pid
        if want_base and want_base in n and best is None:
            best = pid
    return best


def guess_game_exe():
    """猜哪个进程是游戏：先按名字对，命中就返回 exe 名。

    只在"用户没指定过"时用；猜不到就返回 None，老老实实听整机。
    """
    cands = []
    for pid, name, title in _iter_procs():
        low = name.lower()
        if any(s in low for s in PROC_SKIP):
            continue
        hit = any(k in low for k in PROC_HINTS) or any(k in (title or "") for k in ("暗区突围",))
        if hit:
            cands.append((0 if title else 1, name))
    if not cands:
        return None
    cands.sort()
    return cands[0][1]


def _is_hfp(name):
    """是不是蓝牙「免持 / Hands-Free」那条端点（16k 单声道，音质最差、最容易断）。"""
    s = (name or "").lower()
    return any(k in s for k in HFP_HINTS)


def _is_bt(name):
    """粗判是不是蓝牙端点。

    Windows 给蓝牙耳机的名字几乎都带 Stereo / 立体声（A2DP）或
    Hands-Free AG Audio（免持），再不然就是品牌名。判错的代价只是缓冲开大一点，
    不会影响有线设备。
    """
    s = (name or "").lower()
    if _is_hfp(s):
        return True
    return any(k in s for k in BT_HINTS)


class Capture:
    def __init__(self, device_name=None, dev=None, pa=None):
        import pyaudiowpatch as pyaudio
        self.p = pyaudio
        self.own_pa = pa is None
        self.pa = pa if pa is not None else pyaudio.PyAudio()
        self.dev = dev if dev is not None else self._pick(device_name)
        self.dev_name = self.dev.get("name") or ""
        self.bt = _is_bt(self.dev_name)        # 蓝牙：缓冲要大、重连要按名字重新找
        self.hfp = _is_hfp(self.dev_name)      # 免持端点：16k 单声道，要提示换立体声
        self.rate = int(self.dev["defaultSampleRate"])
        self.fpb = 4800 if self.bt else 2048   # 蓝牙一包约 100ms，缓冲给小了会溢出断流
        self.read_chunk = int(min(4800, max(1200, (self.rate or SR) * 0.1)))
        self.buf = np.zeros(0, dtype=np.float32)
        self.blocks = []            # 按块存，避免每读一次就整段拼接（会越读越慢、越读越旧）
        self.counter = 0
        self.t_start = time.time()  # 用来核对"读到哪了"和真实时间差多少
        self.noise = 0.004
        self.last_t = time.time()
        self.ch = 1
        self.work_rate = SR      # 内部统一按 48k 存、按 48k 比对
        self.rs = None           # 设备采样率不是 48k 时的重采样器
        try:
            self._open_stream(pyaudio)
        except DeviceOpenError:
            if self.own_pa:
                try:
                    self.pa.terminate()
                except Exception:
                    pass
            raise
        # 关键：给同一个扬声器喂静音，让回环一直有数据流，否则设备一空闲 read 就永久卡住
        self._keepalive()
        self.silent_since = time.time()
        self.alive = True
        threading.Thread(target=self._pump, daemon=True).start()

    def _open_stream(self, pyaudio):
        """开采集流：参数不合就换一组再试。

        真机上见过三种：回环端点 maxInputChannels 报 0，channels 就成 0，
        PortAudio 直接判 -9996 Invalid device；蓝牙/部分 USB 耳机只吃 44100；
        蓝牙免持端点只有 16000 单声道。
        """
        chs = []
        native = int(self.dev.get("maxInputChannels") or 0)
        # 7.1 耳机（如 iKF-V11 Pro）回环报 8 声道，只按 2ch 开会被驱动判 -9996，
        # 所以先按原生声道开，再依次降到 4 / 2 / 1。
        for c in (native if 1 <= native <= 16 else 0, 4, 2, 1):
            c = int(c or 0)
            if c >= 1 and c not in chs and (native <= 0 or c <= native):
                chs.append(c)
        self.tried = []          # 诊断/日志里要知道试过哪些组合
        rates = []
        for r in (int(self.rate or 0), 48000, 44100, 32000, 16000):
            if r >= 8000 and r not in rates:
                rates.append(r)
        combos = [(r, c) for r in rates for c in chs]
        # 先问驱动这套参数收不收：蓝牙端点每硬开一次都要重新协商，很贵，
        # 顺序排对了就少折腾。明确不支持（False）的排最后但仍然试一遍，免得驱动瞎报。
        try:
            pc = getattr(self, "_pcache", None)
            if pc is None:
                pc = self._pcache = {}

            def prio(rc):
                key = (self.dev.get("index"), rc[0], rc[1])
                if key not in pc:
                    pc[key] = self._probe(rc[0], rc[1])
                ok = pc[key]
                return 0 if ok else (1 if ok is None else 2)
            combos.sort(key=prio)
        except Exception:
            pass
        last = None
        for r, c in combos:
            try:
                self.stream = self.pa.open(
                    format=pyaudio.paFloat32,
                    channels=c,
                    rate=r,
                    input=True,
                    input_device_index=self.dev["index"],
                    frames_per_buffer=self.fpb,
                )
                self.rate, self.ch = r, c
                self.read_chunk = int(min(4800, max(1200, r * 0.1)))
                self.rs = _Resampler(r, SR) if r != SR else None
                self.work_rate = SR
                self.tried.append("%dch@%d OK" % (c, r))
                return True
            except Exception as e:
                last = e
                self.tried.append("%dch@%d %s" % (c, r, str(e)[:48]))
                try:
                    if getattr(self, "stream", None) is not None:
                        self.stream.close()
                except Exception:
                    pass
                self.stream = None
        self.stream = None
        raise DeviceOpenError(self.dev.get("name") or "音频设备", "%s" % (last,))

    def _probe(self, rate, ch):
        """问驱动：(采样率, 声道) 这套收不收。True / False / None（问不出来）。"""
        try:
            return bool(self.pa.is_format_supported(
                rate, input_device=self.dev["index"], input_channels=ch,
                input_format=self.p.paFloat32))
        except Exception:
            return None

    def _resolve(self, name):
        """按名字重新找这台设备：蓝牙重连 / 换端口后 index 一定会变。"""
        want = _norm_devname(name)
        try:
            devs = list(self.pa.get_loopback_device_info_generator())
        except Exception:
            devs = []
        for d in devs:
            if _norm_devname(d["name"]) == want:
                return d
        for d in devs:
            nd = _norm_devname(d["name"])
            if want and (want in nd or nd in want):
                return d
        return None

    def _reopen(self):
        """设备闲置太久 / 蓝牙掉线之后，老的回环句柄就听不到新声音了：整条链路重来。

        蓝牙耳机断开重连、或者在「立体声 / 免持」之间切 profile 时，Windows 会把
        音频端点重新枚举一遍，index 必定变。老实现原地复用旧 index，重开一次就是
        -9996 无效设备，试 6 次全失败，小窗就一直停在「等待拾取音」。
        这里改成：丢掉旧 PyAudio → 新建 → 按名字重新认设备 → 再开流。
        """
        self.silent_since = time.time()
        self.keep_alive = False
        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass
        self.stream = None
        try:
            if getattr(self, "keep", None) is not None:
                self.keep.stop_stream()
                self.keep.close()
        except Exception:
            pass
        self.keep = None
        for _ in range(8):
            try:
                try:                 # 设备表也可能已经变了，整个 PyAudio 重建
                    self.pa.terminate()
                except Exception:
                    pass
                self.pa = self.p.PyAudio()
                dev = self._resolve(self.dev_name)
                if dev is not None:
                    self.dev = dev
                    self.dev_name = dev.get("name") or self.dev_name
                    self.bt = _is_bt(self.dev_name)
                    self.hfp = _is_hfp(self.dev_name)
                self._open_stream(self.p)
                self._keepalive()
                self.silent_since = time.time()
                if os.environ.get("ZD_DEBUG"):
                    print("  (重开采集流成功：%s)" % self.dev_name, flush=True)
                return True
            except Exception as e:
                if os.environ.get("ZD_DEBUG"):
                    print("  (重开失败 %s)" % e, flush=True)
                time.sleep(0.35)
        self.silent_since = time.time()
        return False

    def _to_work(self, a):
        """把设备实际采样率的单声道数据搬到 48k；已经是 48k 就直接返回。"""
        if getattr(self, "rs", None) is None:
            return a
        try:
            y = self.rs(a)
        except Exception:
            self.rs = None
            return a
        return y if len(y) else np.zeros(0, dtype=np.float32)

    def _pump(self):
        """后台按设备的真实节奏连续读，保证音频不断、不丢、不落后。"""
        ch = getattr(self, "ch", 1) or 1
        while getattr(self, "alive", False):
            # 一直没声音超过一段时间：把流重开一下，老句柄会开始只吐静音。
            # 蓝牙端点闲置 8 秒就会被驱动挂起（A2DP 省电），所以蓝牙这边等得短一点。
            limit = 8.0 if getattr(self, "bt", False) else 20.0
            if self.silent_since is not None and time.time() - self.silent_since > limit:
                self._reopen()
            try:
                raw = self.stream.read(getattr(self, "read_chunk", 2400),
                                       exception_on_overflow=False)
            except Exception:
                time.sleep(0.15)
                continue
            a = np.frombuffer(raw, dtype=np.float32)
            if ch > 1:
                a = a.reshape(-1, ch).mean(axis=1)
            a = self._to_work(a)
            if len(a) == 0:
                continue
            self.buf = np.concatenate((self.buf, a))[-int(self.work_rate * 3.2):]
            self.counter += len(a)
            if float(np.sqrt(np.mean(np.square(a)))) > 1e-3:
                self.silent_since = None
            elif self.silent_since is None:
                self.silent_since = time.time()

    def _keepalive(self):
        """往这个设备对应的扬声器持续写静音，回环才不会因为"没人放声音"而卡死。"""
        try:
            base = self.dev["name"].replace("[Loopback]", "").strip()
            nb = _norm_devname(base)
            out = None
            outs = []
            for i in range(self.pa.get_device_count()):
                d = self.pa.get_device_info_by_index(i)
                nd = _norm_devname(d["name"])
                if (int(d["maxOutputChannels"]) > 0 and "Loopback" not in d["name"]
                        and (nd == nb or (nb and (nb in nd or nd in nb)))):
                    outs.append(d)
            if not outs:
                return
            # 蓝牙：优先喂立体声（A2DP）那一台。喂到「免持」上会把耳机按在通话音质里，
            # 有些驱动还会顺势把立体声端点摘掉，回环跟着一起断。
            outs.sort(key=lambda d: 1 if _is_hfp(d["name"]) else 0)
            out = outs[0]
            st = None
            keep_ch = 2
            o_native = int(out.get("maxOutputChannels") or 0)
            for r in (self.rate, 48000, 44100):
                for c in (o_native if 1 <= o_native <= 16 else 0, 2, 1):
                    c = int(c or 0)
                    if c < 1:
                        continue
                    try:
                        st = self.pa.open(format=self.p.paFloat32, channels=c, rate=r,
                                          output=True, output_device_index=out["index"],
                                          frames_per_buffer=1024)
                        keep_ch = c
                        break
                    except Exception:
                        st = None
                if st is not None:
                    break
            if st is None:
                self.keep = None
                return
        except Exception:
            self.keep = None
            return
        self.keep = st
        self.keep_alive = True
        # 静音保活：让回环一直有数据流，否则设备一空闲 read 会卡住
        keep_sig = np.zeros(1024 * int(keep_ch), dtype=np.float32).tobytes()

        def feed():
            while getattr(self, "keep_alive", False):
                try:
                    st.write(keep_sig)     # 阻塞写，节奏由设备自己定，不会写太快
                except Exception:
                    return

        threading.Thread(target=feed, daemon=True).start()

    def _pick(self, want):
        cands = list(self.pa.get_loopback_device_info_generator())
        if not cands:
            raise SystemExit("没有找到回环录制设备（WASAPI loopback 不可用）")
        if want:
            for d in cands:
                if want in d["name"]:
                    return d
            print("没找到含「%s」的设备，改用默认输出对应的回环。" % want)
        try:
            dflt = self.pa.get_default_wasapi_loopback()
            if "index" not in dflt:
                raise KeyError("index")
            return dflt
        except Exception as e:
            print("取默认回环失败（%s），改按名字对一台…" % e, flush=True)
        out_name = self._wasapi_default_out_name()
        if out_name:
            base = out_name.replace(" [Loopback]", "").strip()
            for d in cands:
                if d["name"].replace(" [Loopback]", "").strip() == base or base in d["name"]:
                    return d
        return cands[0]

    def _wasapi_default_out_name(self):
        """老版 PyAudioWPatch 没有 paWASAPI，用 host api type==13 取 WASAPI 默认输出。"""
        try:
            for i in range(self.pa.get_host_api_count()):
                info = self.pa.get_host_api_info_by_index(i)
                if int(info.get("type", -1)) == 13:       # 13 = WASAPI
                    idx = int(info.get("defaultOutputDevice", -1))
                    if idx >= 0:
                        return self.pa.get_device_info_by_index(idx)["name"]
        except Exception:
            pass
        try:
            return self.pa.get_device_info_by_index(
                self.pa.get_default_output_device_info()["index"])["name"]
        except Exception:
            return ""

    def read(self, frames):
        raw = self.stream.read(frames, exception_on_overflow=False)
        a = np.frombuffer(raw, dtype=np.float32)
        ch = getattr(self, "ch", 1) or 1
        if ch > 1:
            a = a.reshape(-1, ch).mean(axis=1)
        a = self._to_work(a)
        self.buf = np.concatenate((self.buf, a))[-int(self.work_rate * 3.2):]
        self.counter += len(a)
        return a

    def pick(self, scan, floor=0.0008):
        """音频由后台线程连续读，这里只取最近一段窗口。"""
        if len(self.buf) < scan:
            return None
        return self.buf[-scan:], self.counter - scan, self.counter, self.dev["name"]

    def window(self, onset_counter, sec):
        start = max(0, onset_counter - self.counter + len(self.buf))
        n = int(self.work_rate * sec)
        seg = self.buf[start:start + n]
        return seg

    def close(self):
        self.keep_alive = False
        self.alive = False
        try:
            time.sleep(0.25)
        except Exception:
            pass
        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass
        try:
            if getattr(self, "keep", None) is not None:
                self.keep.stop_stream()
                self.keep.close()
        except Exception:
            pass
        if self.own_pa:
            try:
                self.pa.terminate()
            except Exception:
                pass


class ProcCapture:
    """只抓某一个程序（和它拉起的子进程）的声音。

    用的是 Windows 自带的"进程级回环"（WASAPI Process Loopback），
    它根本不去碰整台设备的混音，所以微信 / YY / Discord 的语音、
    系统提示音、浏览器里的歌都不会进来——这是设备回环做不到的。

    对外接口故意和 Capture 长得一样（dev / counter / pick / window / close），
    这样 listen() 不用改就能直接跑。
    """

    def __init__(self, pid, exe):
        self.pid = int(pid)
        self.exe = exe
        self.dev = {"name": "只抓：%s" % exe, "index": -1}
        self.dev_name = self.dev["name"]
        self.rate = SR
        self.work_rate = SR
        self.buf = np.zeros(0, dtype=np.float32)
        self.counter = 0
        self.bt = False            # 进程级采集不看设备，蓝牙那套限制一概不适用
        self.hfp = False
        self.t_start = time.time()
        self.noise = 0.004
        self.last_t = time.time()
        self.silent_since = time.time()
        self.alive = True
        self.idle_ok = True        # 游戏不出声时没数据是正常的，上层别当设备掉线
        self._n = None
        self._open(self.pid)
        threading.Thread(target=self._pump, daemon=True).start()

    # --- 开流 -----------------------------------------------------------
    def _open(self, pid):
        try:
            from pyloop import _native
        except Exception as e:
            raise RuntimeError("缺少进程级采集组件（pyloop）：%s" % (e,))
        n = _native.ProcessLoopback(int(pid))
        # 关键：这个原生模块在系统不支持时会"悄悄退回整机捕获"，
        # 必须问一句，否则我们以为只抓了游戏，其实连语音一起抓了。
        if not n.is_process_specific():
            err = ""
            try:
                err = n.get_last_error() or ""
            except Exception:
                pass
            raise RuntimeError("这台系统不支持只抓单个程序（需要 Win10 2004 / build 20348 以上）%s"
                               % (("：" + err) if err else ""))
        n.start()
        self._n = n
        self.pid = int(pid)
        return n

    # --- 内部 -----------------------------------------------------------
    def _append(self, a):
        if a is None or len(a) == 0:
            return
        self.buf = np.concatenate((self.buf, a))[-int(self.work_rate * 3.2):]
        self.counter += len(a)
        if float(np.sqrt(np.mean(np.square(a)))) > 1e-3:
            self.silent_since = None
        elif self.silent_since is None:
            self.silent_since = time.time()

    def _pump(self):
        """后台连续读。

        注意：目标没出声时这里**不补静音**。试过补，结果 WASAPI 把静音期的包
        攒起来一次性吐出来，补的静音就插进了真实声音中间，波形被拉长错位，
        01 号直接认不出来。所以宁可让 buffer 停着——进程模式本来就只有游戏
        出声时才有声音，`idle_ok` 会让上层别把"没数据"当成设备掉线。
        """
        tick = 0
        while getattr(self, "alive", False):
            data = None
            try:
                if self._n is not None:
                    data = self._n.read()
            except Exception:
                data = None
            if data:
                a = np.frombuffer(data, dtype=np.float32)
                if len(a) % 2:
                    a = a[:-1]
                if len(a):
                    a = a.reshape(-1, 2).mean(axis=1)
                    self._append(a)
                    tick = 0
                    continue
            tick += 1
            if tick % 200 == 0 and not _pid_alive(self.pid):
                print("（%s 好像关掉了，等它重新开起来…）" % self.exe, flush=True)
                if not self._respawn():
                    return
            time.sleep(0.005)

    def _respawn(self):
        """游戏退出后重开：按 exe 名重新找回新 pid，无缝接上。"""
        while getattr(self, "alive", False):
            pid = find_pid_by_exe(self.exe)
            if pid and _pid_alive(pid):
                try:
                    old = self._n
                    self._n = None
                    try:
                        if old is not None:
                            old.stop()
                    except Exception:
                        pass
                    self._open(pid)
                    print("（重新接上 %s，pid %d）" % (self.exe, pid), flush=True)
                    return True
                except Exception as e:
                    print("（重接失败：%s）" % (e,), flush=True)
            time.sleep(1.0)
        return False

    def _to_work(self, a):
        return a

    # --- 对外 -----------------------------------------------------------
    def read(self, frames):
        return None

    def pick(self, scan, floor=0.0008):
        if len(self.buf) < scan:
            return None
        return self.buf[-scan:], self.counter - scan, self.counter, self.dev["name"]

    def window(self, onset_counter, sec):
        start = max(0, onset_counter - self.counter + len(self.buf))
        n = int(self.work_rate * sec)
        return self.buf[start:start + n]

    def close(self):
        self.alive = False
        try:
            time.sleep(0.2)
        except Exception:
            pass
        n = self._n
        self._n = None
        try:
            if n is not None:
                n.stop()
        except Exception:
            pass


class AutoCapture:
    """采集入口，两种模式：

    process —— 只抓指定的那个游戏进程（首选）。语音、提示音、浏览器都进不来。
    device  —— 抓整台输出设备的混音（v1.0.9 的老行为），系统太旧时用它兜底。

    顺序：记住的进程 → 按名字猜一次 → 记住的设备 → 系统默认输出 → 挨个设备试。
    """

    SAVE = "记住的设备.txt"
    SAVE_PROC = "记住的进程.txt"
    passive = False

    def __init__(self, device_name=None, source=None):
        self.cap = None
        self.errs = []
        self.mode = "device"
        self.fallback_from = None      # 兜底成功时记下"本来想用但打不开"的那台
        self.proc_wait = None          # 记住了进程但游戏没开时，留个名字给界面提示
        self.proc_fail = ""            # 想只抓游戏但没抓成的原因
        src = (source or SOURCE or "auto").lower()
        if src in ("auto", "process"):
            if self._open_proc(src):
                return
        if not self._open(device_name, self.errs) and not self._open_any(self.errs):
            detail = "；".join("%s：%s" % (n, e) for n, e in self.errs[:3]) or "没有任何设备能开流"
            raise DeviceOpenError("回环录制设备", detail)
        print("监听设备：%s（采集 %d Hz → 比对 %d Hz）" % (self.cap.dev["name"], self.cap.rate, self.cap.work_rate), flush=True)

    # --- 进程模式 -------------------------------------------------------
    def _saved_proc(self):
        for p in (os.path.join(state_dir(), self.SAVE_PROC), os.path.join(HERE, self.SAVE_PROC)):
            try:
                if os.path.exists(p):
                    v = open(p, encoding="utf-8").read().strip()
                    if v:
                        return v
            except Exception:
                pass
        return None

    def _open_proc(self, src):
        """只抓《暗区突围》的声音。默认就会自动认，用户不用设置。

        认的顺序：用户记住过的 → 自动识别（exe 名 + 窗口标题）→ 显式
        `--source process` 时再弹窗让人挑。

        认到但游戏没开（或认不到）：先按整机混音听，把名字挂到 proc_wait 上，
        游戏一开起来上层会自动切回进程模式——这样不会出现"开了程序却没声音"。
        """
        name = self._saved_proc()
        if not name and src in ("auto", "process"):
            name = guess_game_exe()
            if name:
                print("自动认出游戏进程：%s" % name, flush=True)
        if not name and src == "process":
            name = pick_process_gui()
        if not name:
            if src in ("auto", "process"):
                # 没认出来（游戏还没开）：挂个"自动等"的标记，游戏一起来就切过去
                self.proc_wait = "__auto__"
            return False
        pid = find_pid_by_exe(name)
        if not pid:
            self.proc_wait = name
            print("记住了「%s」，但它现在没在运行，先按整机混音听；"
                  "游戏一开起来会自动切回去。" % name, flush=True)
            return False
        try:
            self.cap = ProcCapture(pid, name)
            self.mode = "process"
            print("只抓这个程序的声音：%s（pid %d，%d Hz）" % (name, pid, self.cap.rate), flush=True)
            return True
        except Exception as e:
            print("「只抓单个程序」用不了，改用整机混音：%s" % (e,), flush=True)
            self.proc_fail = str(e)
            return False

    # --- 设备模式 -------------------------------------------------------
    def _saved(self):
        # 免安装版的 HERE 是临时解压目录，写入会被清掉，所以状态统一放 %LOCALAPPDATA%
        for p in (os.path.join(state_dir(), self.SAVE), os.path.join(HERE, self.SAVE)):
            try:
                if os.path.exists(p):
                    v = open(p, encoding="utf-8").read().strip()
                    if v:
                        return v
            except Exception:
                pass
        return None

    def _open(self, want, errs=None):
        errs = errs if errs is not None else []
        cands = [want, self._saved()]
        if not any(cands):
            # 什么都没指定时必须跟着「系统默认输出」走。
            # 旧版这里直接返回 False，交给 _open_any 按设备枚举顺序去挑，
            # 于是默认输出是蓝牙耳机、而枚举里排在前面的板载扬声器先能开时，
            # 程序就去听扬声器了 —— 用户看到的就是「蓝牙耳机根本没反应」。
            dflt = self._default_loopback_name()
            if dflt:
                cands.append(dflt)
        for cand in cands:
            if not cand:
                continue
            try:
                self.cap = Capture(cand)
                print("使用指定设备：%s" % self.cap.dev["name"], flush=True)
                return True
            except Exception as e:       # SystemExit / DeviceOpenError / OSError 一视同仁
                msg = getattr(e, "code", None) or str(e)
                errs.append((cand, msg))
                print("设备「%s」用不了：%s" % (cand, msg), flush=True)
                continue
        return False

    @staticmethod
    def _default_loopback_name():
        """单独开一份 PyAudio 只问一句：系统默认输出对应的回环叫什么。"""
        try:
            import pyaudiowpatch as pyaudio
            pa = pyaudio.PyAudio()
            try:
                return pa.get_default_wasapi_loopback()["name"]
            finally:
                try:
                    pa.terminate()
                except Exception:
                    pass
        except Exception:
            return None

    def _open_any(self, errs=None):
        """兜底：把回环设备从头到尾试一遍，能开哪台用哪台。

        默认输出挂在虚拟声卡、蓝牙耳机换端点、设备索引变了的时候，
        只试"默认回环"这一台会直接 -9996 崩掉；多试几台基本都能救回来。
        """
        errs = errs if errs is not None else []
        try:
            import pyaudiowpatch as pyaudio
            pa = pyaudio.PyAudio()
        except Exception as e:
            errs.append(("PyAudio", str(e)))
            return False
        try:
            devs = list(pa.get_loopback_device_info_generator())
        except Exception as e:
            errs.append(("枚举设备", str(e)))
            devs = []
        try:
            dflt = pa.get_default_wasapi_loopback()["index"]
        except Exception:
            dflt = None
        try:
            pa.terminate()
        except Exception:
            pass
        virt = ("fxsound", "voicemeeter", "virtual", "vb-audio", "yy", "虚拟",
                "steam streaming", "nvidia broadcast")

        def rank(d):
            n = (d.get("name") or "").lower()
            if dflt is not None and d.get("index") == dflt:
                return -1          # 系统默认输出永远排第一
            if _is_hfp(n):
                return 2          # 蓝牙「免持」端点：16k 单声道、最容易断，放最后试
            return 1 if any(v in n for v in virt) else 0

        for d in sorted(devs, key=rank):
            try:
                self.cap = Capture(dev=d)
                print("自动改用回环设备：%s" % d["name"], flush=True)
                if errs:
                    self.fallback_from = errs[0][0]
                return True
            except Exception as e:
                errs.append((d.get("name") or "?", str(e)))
                continue
        return False

    @property
    def dev(self):
        return self.cap.dev

    @property
    def rate(self):
        return getattr(self.cap, "work_rate", None) or self.cap.rate

    @property
    def counter(self):
        """已读到的采样数；设备掉线时它就不涨了，用来判断"还活着没"。"""
        return getattr(self.cap, "counter", 0)

    @property
    def pa(self):
        return self.cap.pa

    def pick(self, scan, floor=0.0008):
        return self.cap.pick(scan)

    def close(self):
        self.cap.close()


def reconnect(old, overlay=None, tries=10):
    """设备被拔掉、系统默认输出换走之后，关掉旧的重新接一台。

    老实现只在启动时开一次设备：设备一消失，后台读数据的线程会把异常吞掉，
    counter 不再增长，界面还写着"正在听"，其实早就听不见了。这里负责恢复。
    """
    try:
        old.close()
    except Exception:
        pass
    delay = 0.5
    for n in range(1, tries + 1):
        if overlay:
            overlay.set_dev("正在重连音频设备…")
        try:
            c = AutoCapture(DEVICE)
            print("已接上设备：%s（采集 %d Hz → 比对 %d Hz）" % (c.dev["name"], c.cap.rate, c.cap.work_rate), flush=True)
            if overlay:
                overlay.set_dev(c.dev["name"])
            return c
        except SystemExit:
            pass
        except Exception as e:
            if VERBOSE:
                print("  重连失败：%s" % e, flush=True)
        if n >= 4:
            delay = 1.0
        time.sleep(delay)
    print("重连 10 次都失败：现在找不到能用的音频设备。"
          "请确认游戏出声的输出设备还在，然后重新打开程序。", flush=True)
    print("（如果只是临时拔了耳机，一直插回去再开就行。）", flush=True)
    raise SystemExit(0)


def rms(a):
    return float(np.sqrt(np.mean(a * a) + 1e-12))


def pick_device_gui():
    """弹窗列出所有回环设备，选一个记到 %LOCALAPPDATA%，下次启动直接听它。"""
    import tkinter as tk
    import pyaudiowpatch as pyaudio

    pa = pyaudio.PyAudio()
    try:
        devs = list(pa.get_loopback_device_info_generator())
    except Exception:
        devs = []
    if not devs:
        print("没找到回环录制设备（WASAPI 不可用）。", flush=True)
        show_error("没找到任何可监听的输出设备（WASAPI 回环不可用）。\n\n"
                   "这一般是声卡驱动异常或输出设备被禁用：\n"
                   "1) 设备管理器里把声卡驱动重装一次；\n"
                   "2) 或者把扬声器/耳机重新插拔、设为默认输出，再开一次。\n\n"
                   "还不行就双击 诊断.bat，把生成的 诊断.txt 发给我。")
        return 1
    try:
        dflt = pa.get_default_wasapi_loopback()["index"]
    except Exception:
        dflt = None

    saved = None
    sp = os.path.join(state_dir(), AutoCapture.SAVE)
    try:
        if os.path.exists(sp):
            saved = open(sp, encoding="utf-8").read().strip() or None
    except Exception:
        pass

    root = tk.Tk()
    root.title("战地行商 · 选输出设备")
    root.geometry("680x430")
    root.configure(bg="#0e1411")
    root.attributes("-topmost", True)
    tk.Label(root, text="游戏声音在哪个设备播，就听哪个。选完会记住，下次不用再选。\n"
                        "蓝牙耳机选「… Stereo / 立体声」那条，别选「免持 / Hands-Free」。",
             bg="#0e1411", fg="#e9e4d6", font=("Microsoft YaHei", 10), anchor="w",
             wraplength=650, justify="left").pack(fill="x", padx=14, pady=(12, 8))
    lb = tk.Listbox(root, font=("Microsoft YaHei", 9), bg="#141b17", fg="#cfe0d2",
                    selectbackground="#c9a24a", selectforeground="#0e1411",
                    bd=0, highlightthickness=0, activestyle="none")
    lb.pack(fill="both", expand=True, padx=14, pady=6)
    for i, d in enumerate(devs):
        mark = "   ← 系统默认" if d["index"] == dflt else ""
        tail = "   ← 现在记住的" if saved and saved == d["name"] else ""
        tag = "  [蓝牙·免持：音质差]" if _is_hfp(d["name"]) else (
            "  [蓝牙]" if _is_bt(d["name"]) else "")
        lb.insert("end", "%s%s%s   (%d Hz)%s" % (d["name"], mark, tail, d["defaultSampleRate"], tag))
        if saved and saved == d["name"]:
            lb.selection_set(i)

    res = {"ok": False, "name": None}

    def remember():
        sel = lb.curselection()
        if not sel:
            return
        d = devs[sel[0]]
        res["name"] = d["name"]
        res["ok"] = True
        if _is_hfp(d["name"]):
            try:
                from tkinter import messagebox
                messagebox.showwarning(
                    "这是蓝牙「免持」端点",
                    "你选的是：\n%s\n\n"
                    "免持（Hands-Free）只有 16k 单声道，游戏声会发闷，而且开着麦克风时\n"
                    "系统最容易把这条通路的回环掐断（表现就是一直「等待拾取音」）。\n\n"
                    "建议改选同一只耳机的「… Stereo / 立体声」那一条。" % d["name"],
                    parent=root)
            except Exception:
                print("提醒：这是蓝牙免持端点，音质差、容易断，建议改选 Stereo 那条。", flush=True)
        root.destroy()

    def follow_default():
        res["ok"] = True
        res["name"] = None
        root.destroy()

    bar = tk.Frame(root, bg="#0e1411")
    bar.pack(fill="x", padx=14, pady=(6, 14))
    tk.Button(bar, text="记住这个", command=remember, bg="#c9a24a", fg="#0e1411",
              bd=0, font=("Microsoft YaHei", 9), padx=14, pady=4, cursor="hand2").pack(side="left")
    tk.Button(bar, text="跟着系统默认", command=follow_default, bg="#1a231d", fg="#8d968f",
              bd=0, font=("Microsoft YaHei", 9), padx=14, pady=4,
              cursor="hand2").pack(side="left", padx=8)
    tk.Button(bar, text="取消", command=root.destroy, bg="#1a231d", fg="#8d968f",
              bd=0, font=("Microsoft YaHei", 9), padx=14, pady=4,
              cursor="hand2").pack(side="left")
    lb.bind("<Double-Button-1>", lambda e: remember())
    root.mainloop()

    try:
        pa.terminate()
    except Exception:
        pass

    if not res["ok"]:
        print("已取消，没有改动。", flush=True)
        return 0
    try:
        if res["name"]:
            with open(sp, "w", encoding="utf-8") as f:
                f.write(res["name"])
            print("已记住：%s（下次启动直接听它）" % res["name"], flush=True)
        else:
            if os.path.exists(sp):
                os.remove(sp)
            print("已改回：跟着系统默认输出", flush=True)
    except Exception as e:
        print("保存失败：%s" % e, flush=True)
        return 1
    return 0


def _probe_proc(pid):
    """试着开一下进程级采集：能用返回 ""，不能用返回原因。"""
    try:
        from pyloop import _native
    except Exception as e:
        return "缺少进程级采集组件（pyloop）：%s" % (e,)
    try:
        n = _native.ProcessLoopback(int(pid))
    except Exception as e:
        return "%s" % (e,)
    try:
        if not n.is_process_specific():
            return "这台系统不支持只抓单个程序（需要 Win10 2004 / build 20348 以上）"
        return ""
    finally:
        try:
            n.stop()
        except Exception:
            pass


def pick_process_gui():
    """弹窗选游戏进程并记住：之后只抓它，打语音、开网页都不会干扰。"""
    import tkinter as tk

    rows = []
    for pid, name, title in _iter_procs():
        low = name.lower()
        if any(low.startswith(s) for s in PROC_SKIP):
            continue
        rows.append((pid, name, title))
    rows.sort(key=lambda x: (0 if x[2] else 1, x[1].lower()))

    if not rows:
        print("一个进程都没枚举到。", flush=True)
        show_error("没看到任何有窗口的程序。\n\n先把游戏开起来，再来选一次。")
        return 1

    sp = os.path.join(state_dir(), AutoCapture.SAVE_PROC)
    saved = None
    try:
        if os.path.exists(sp):
            saved = open(sp, encoding="utf-8").read().strip() or None
    except Exception:
        pass

    root = tk.Tk()
    root.title("战地行商 · 只抓游戏的声音")
    root.geometry("780x500")
    root.configure(bg="#0e1411")
    root.attributes("-topmost", True)
    tk.Label(root, text="选中《暗区突围：无限》那个进程，之后本程序只抓它的声音。\n"
                        "微信 / YY / Discord 的语音、系统提示音都不会再干扰识别。\n"
                        "先把游戏开起来再来选——列表里带窗口标题的就是。",
             bg="#0e1411", fg="#e9e4d6", font=("Microsoft YaHei", 10), anchor="w",
             wraplength=740, justify="left").pack(fill="x", padx=14, pady=(12, 6))

    fbar = tk.Frame(root, bg="#0e1411")
    fbar.pack(fill="x", padx=14)
    tk.Label(fbar, text="过滤", bg="#0e1411", fg="#8d968f",
             font=("Microsoft YaHei", 9)).pack(side="left")
    kw = tk.StringVar()
    ent = tk.Entry(fbar, textvariable=kw, bg="#141b17", fg="#cfe0d2",
                   insertbackground="#cfe0d2", bd=0, font=("Microsoft YaHei", 9))
    ent.pack(side="left", fill="x", expand=True, padx=8, ipady=3)

    lb = tk.Listbox(root, font=("Microsoft YaHei", 9), bg="#141b17", fg="#cfe0d2",
                    selectbackground="#c9a24a", selectforeground="#0e1411",
                    bd=0, highlightthickness=0, activestyle="none")
    lb.pack(fill="both", expand=True, padx=14, pady=6)

    shown = []

    def fill(*_a):
        k = kw.get().strip().lower()
        lb.delete(0, "end")
        shown.clear()
        for pid, name, title in rows:
            if k and k not in name.lower() and k not in (title or "").lower():
                continue
            shown.append((pid, name, title))
            hit = saved and saved.lower() in name.lower()
            lb.insert("end", "%-30s pid %-7d %s%s" % (
                name, pid, title or "（无窗口标题）", "   ← 现在记住的" if hit else ""))
            if hit:
                lb.selection_set("end")

    try:
        kw.trace_add("write", fill)
    except Exception:
        ent.bind("<KeyRelease>", fill)
    fill()

    res = {"ok": False, "exe": None}

    def remember():
        sel = lb.curselection()
        if not sel:
            return
        pid, name, _t = shown[sel[0]]
        bad = _probe_proc(pid)
        if bad:
            try:
                from tkinter import messagebox
                messagebox.showerror(
                    "这台机器抓不了单个程序",
                    "%s\n\n可以先用「听整机」顶着（语音会干扰）；"
                    "要彻底不打扰得 Win10 2004 / Win11。" % bad, parent=root)
            except Exception:
                print("抓不了单个程序：%s" % bad, flush=True)
            return
        res["exe"] = name
        res["ok"] = True
        root.destroy()

    def use_mix():
        res["ok"] = True
        res["exe"] = None
        root.destroy()

    bar = tk.Frame(root, bg="#0e1411")
    bar.pack(fill="x", padx=14, pady=(6, 14))
    tk.Button(bar, text="就抓这个", command=remember, bg="#c9a24a", fg="#0e1411",
              bd=0, font=("Microsoft YaHei", 9), padx=14, pady=4,
              cursor="hand2").pack(side="left")
    tk.Button(bar, text="不用了，听整机", command=use_mix, bg="#1a231d", fg="#8d968f",
              bd=0, font=("Microsoft YaHei", 9), padx=14, pady=4,
              cursor="hand2").pack(side="left", padx=8)
    tk.Button(bar, text="取消", command=root.destroy, bg="#1a231d", fg="#8d968f",
              bd=0, font=("Microsoft YaHei", 9), padx=14, pady=4,
              cursor="hand2").pack(side="left")
    lb.bind("<Double-Button-1>", lambda e: remember())
    ent.focus_set()
    root.mainloop()

    if not res["ok"]:
        print("已取消，没有改动。", flush=True)
        return 0
    try:
        dp = os.path.join(state_dir(), AutoCapture.SAVE)
        if res["exe"]:
            with open(sp, "w", encoding="utf-8") as f:
                f.write(res["exe"])
            if os.path.exists(dp):
                os.remove(dp)      # 进程优先，旧的设备记忆清掉免得打架
            print("已记住：只抓 %s（下次启动直接用它）" % res["exe"], flush=True)
        else:
            if os.path.exists(sp):
                os.remove(sp)
            print("已改回：听整机混音（语音会进来）", flush=True)
    except Exception as e:
        print("保存失败：%s" % e, flush=True)
        return 1
    return 0


# ---------------------------------------------------------------- 界面
UI_CFG = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                      "战地行商听声辨物", "ui.json")

def load_shape_filter():
    """上次点的格型（宽,高）；没选过就是 None＝全部。"""
    try:
        with open(UI_CFG, encoding="utf-8") as f:
            v = json.load(f).get("shape")
        if isinstance(v, list) and len(v) == 2:
            return (int(v[0]), int(v[1]))
    except Exception:
        pass
    return None


def save_shape_filter(v):
    try:
        os.makedirs(os.path.dirname(UI_CFG), exist_ok=True)
        with open(UI_CFG, "w", encoding="utf-8") as f:
            json.dump({"shape": list(v) if v else None}, f, ensure_ascii=False)
    except Exception:
        pass


class Overlay:
    """置顶小窗，显示最近一次鉴定结果；可点格型按钮只看横6格 / 竖6格。"""

    def __init__(self, groups):
        import tkinter as tk
        self.tk = tk
        self.q = queue.Queue()
        self.root = tk.Tk()
        self.root.title("%s v%s" % (APP_NAME, APP_VERSION))
        self.root.geometry("452x120+40+40")
        self.root.configure(bg="#0e1411")
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        self.dead = False
        self._tip = ""
        self.proc = None

        # 空态：只一句提示
        self.idle = tk.Label(self.root, text="等待拾取音…", bg="#0e1411", fg="#8d968f",
                             font=("Microsoft YaHei", 11), anchor="w", justify="left")
        self.idle.place(x=16, y=16)
        # 底部小字：正在听哪个设备（听错设备时点「select-device.bat」换一个）
        self.devhint = tk.Label(self.root, text="", bg="#0e1411", fg="#5f6a63",
                                font=("Microsoft YaHei", 8), anchor="w", justify="left",
                                wraplength=420)
        self.devhint.place(x=16, y=100)
        # 内容：只有大金，按占格分行
        self.t4 = tk.Label(self.root, text="", bg="#0e1411", fg="#e9e4d6",
                           font=("Microsoft YaHei", 10), anchor="nw", justify="left", wraplength=422)
        # 格型选择条：点一下只看某种格子，点「全部」回来
        self.chip_frame = tk.Frame(self.root, bg="#0e1411")
        self.chip_widgets = []
        # 概率
        self.t3 = tk.Label(self.root, text="", bg="#0e1411", fg="#c9a24a",
                           font=("Consolas", 15, "bold"), anchor="w", justify="left")
        self.bar = tk.Frame(self.root, bg="#e3a93a", height=3, width=0)
        self.btn = type("Holder", (object,), {})()
        self.btn.clear = tk.Button(self.root, text="清空", command=self._clear, bg="#1a231d",
                                   fg="#8d968f", bd=0, font=("Microsoft YaHei", 9), cursor="hand2")
        self.btn.clear.place(x=406, y=60)
        # 换设备：不用退出程序、也不用去双击 bat
        self.btn.dev = tk.Button(self.root, text="设备", command=self._open_device, bg="#1a231d",
                                 fg="#8d968f", bd=0, font=("Microsoft YaHei", 9), cursor="hand2")
        # 灰色提示：没结果时告诉用户听的是哪台、为什么没声音
        self.tip = tk.Label(self.root, text="", bg="#0e1411", fg="#7d857e",
                            font=("Microsoft YaHei", 8), anchor="w", justify="left",
                            wraplength=420)

        # 最近一次结果 + 当前选的格型
        self.last_info = None
        self.last_score = 0.0
        self.last_weak = False
        self.shape_filter = load_shape_filter()
        self._layout()
        self.root.after(80, self._poll)

    def _quit(self):
        self.dead = True
        try:
            self.root.destroy()
        finally:
            os._exit(0)       # 后台还在读音频，直接收摊，别留进程

    def set_dev(self, name):
        try:
            self.devhint.configure(text="正在听：" + name)
        except Exception:
            pass

    def set_tip(self, text):
        """底部灰色提示。只在还没有结果时显示，有结果就不打扰。"""
        text = text or ""
        if getattr(self, "_tip", "") == text:
            return
        self._tip = text
        try:
            self.tip.configure(text=self._tip)
            self._layout()
        except Exception:
            pass

    def _open_device(self):
        """换设备：单开一个自己的 --select-device 窗口，选完关掉就自动重连。"""
        try:
            import subprocess
            if getattr(sys, "frozen", False):
                args = [sys.executable, "--select-device"]
            else:
                args = [sys.executable, os.path.abspath(__file__), "--select-device"]
            self.proc = subprocess.Popen(args)
            self.set_tip("在弹窗里选游戏真正出声的那台，点「记住这个」；关掉那个窗口就会自动换过去。")
        except Exception as e:
            self.set_tip("打不开选设备窗口：%s" % e)

    def _clear(self):
        self.last_info = None
        self.last_score = 0.0
        self.t4.configure(text="")
        self.t4.place_forget()
        self.t3.configure(text="")
        self.t3.place_forget()
        self.bar.configure(width=0)
        self.bar.place_forget()
        self.chip_frame.place_forget()
        self.idle.place(x=16, y=16)
        self._layout()

    def push(self, res, weak=False):
        self.q.put((res, weak))

    # ------------------------------------------------------------------ 格型条
    def _pick(self, key):
        """点某个格型：只看它；再点「全部」回到全显示。选择会记住。"""
        self.shape_filter = key
        save_shape_filter(key)
        self._render()

    def _build_chips(self, specs):
        tk = self.tk
        for w in self.chip_widgets:
            w.destroy()
        self.chip_widgets = []
        if not specs:
            return
        for i, s in enumerate(specs):
            text = "全部" if s is None else shape_label(s[0], s[1])
            on = (s == self.shape_filter)
            lb = tk.Label(self.chip_frame, text=text,
                          bg="#c9a24a" if on else "#1a231d",
                          fg="#0e1411" if on else "#8d968f",
                          font=("Microsoft YaHei", 9), padx=8, pady=2, cursor="hand2")
            lb.grid(row=i // 4, column=i % 4, padx=(0, 6), pady=(0, 4), sticky="ew")
            lb.bind("<Button-1>", lambda e, k=s: self._pick(k))
            self.chip_widgets.append(lb)
        for c in range(4):
            self.chip_frame.grid_columnconfigure(c, weight=1)

    def _render(self):
        """按当前选的格型重排小窗：红金紫 + 概率 + 格型条。"""
        g = self.last_info
        if g is None:
            return
        rows = big_groups(g)
        specs = [(r["gw"], r["gh"]) for r in rows]
        chips = [None, (3, 2), (2, 3)]      # 全部 / 横6格 / 竖6格 常驻，其余按本组补
        for s in specs:
            if s not in chips:
                chips.append(s)
        if self.shape_filter is not None and self.shape_filter not in chips:
            chips.append(self.shape_filter)
        self._build_chips(chips)

        txt = big_lines(g, only=self.shape_filter)
        dim = self.last_weak
        if self.shape_filter is not None and self.shape_filter not in specs:
            dim = True                     # 这一组没有这种格子，灰字说清楚
        self.t4.configure(text=txt, fg="#a8b3a8" if dim else "#e9e4d6")
        pct = round(self.last_score * 100)
        self.t3.configure(text=("概率 %d%%（偏低）" % pct) if self.last_weak else ("概率 %d%%" % pct),
                          fg="#c9a24a" if not self.last_weak else "#7d857e")
        self.bar.configure(width=int(416 * min(1.0, max(0.0, self.last_score))),
                           bg="#e3a93a" if not self.last_weak else "#6b736c")
        self._layout()

    def _layout(self):
        """内容 + 概率 + 格型条，窗口按内容高度收缩。

        没结果时也要把「正在听：哪台设备」和「换设备」摆出来——上一版这两个
        都藏在只有出过结果才会显示的位置，听错设备的人永远看不到。
        """
        if self.last_info is None:
            self.t4.place_forget()
            self.chip_frame.place_forget()
            self.t3.place_forget()
            self.bar.place_forget()
            self.btn.clear.place_forget()
            self.idle.place(x=16, y=18)
            self.btn.dev.place(x=372, y=12, width=64, height=26)
            y = 52
            if self._tip:
                self.tip.place(x=16, y=y)
                self.root.update_idletasks()
                y = y + max(18, self.tip.winfo_reqheight()) + 8
            else:
                self.tip.place_forget()
            total = max(96, y + 30)
            self.devhint.place(x=16, y=total - 26)
            self.root.geometry("452x%d+%d+%d" % (total, self.root.winfo_x(), self.root.winfo_y()))
            return
        self.idle.place_forget()
        self.tip.place_forget()
        self.t4.place(x=16, y=16)
        self.root.update_idletasks()
        h4 = max(16, self.t4.winfo_reqheight())
        y3 = 16 + h4 + 8
        ybar = y3 + 34
        ychip = ybar + 10
        chip_h = 0
        if self.chip_widgets:
            self.chip_frame.place(x=16, y=ychip, width=422)
            self.root.update_idletasks()
            chip_h = self.chip_frame.winfo_reqheight()
        ydev = (ychip + chip_h + 8) if chip_h else (ybar + 32)
        total = ydev + 24
        self.root.geometry("452x%d+%d+%d" % (total, self.root.winfo_x(), self.root.winfo_y()))
        self.t3.place(x=16, y=y3)
        self.bar.place(x=16, y=ybar)
        self.btn.dev.place(x=330, y=y3 + 1, width=56, height=24)
        self.btn.clear.place(x=406, y=y3 + 4)
        self.devhint.place(x=16, y=ydev)

    def _poll(self):
        try:
            while True:
                res, weak = self.q.get_nowait()
                self.last_info = res[0][1]["info"]
                self.last_score = res[0][0]
                self.last_weak = weak
                # 只有大金（按占格分行）+ 概率，其余一律不显示
                self._tip = ""
                self.idle.place_forget()
                self._render()
        except queue.Empty:
            pass
        # 选设备窗口关掉了：让监听线程按新选的设备重连，不用退出程序
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
            DEVICE_CHANGED.set()
        if not self.dead:
            self.root.after(80, self._poll)

    def run(self):
        self.root.mainloop()


def shape_label(gw, gh):
    """宽×高 → 听得懂的说法（6 格的分横着、竖着两种说法）。"""
    if gw == 1 and gh == 1:
        return "单格"
    if gw == 1:
        return "竖%d格" % gh
    if gh == 1:
        return "横%d格" % gw
    if gw == 2 and gh == 2:
        return "2×2方块"
    if gw * gh == 6:
        return "横6格" if gw > gh else "竖6格"
    return "%d×%d格" % (gw, gh)


def shape_note(gw, gh):
    """横6格＝3×2、竖6格＝2×3，写成小字跟在后面。"""
    if gw * gh == 6 and gw > 1 and gh > 1:
        return "%d×%d" % (gw, gh)
    return ""


def shape_line(g):
    """这一组里的格子分布，例如「单格8 · 竖2格7 · 2×2方块7」。"""
    sh = g.get("shapes") or []
    if not sh:
        return ""
    parts = []
    for k, n in sh:
        try:
            gw, gh = [int(x) for x in k.split("×")]
        except Exception:
            continue
        parts.append("%s%d" % (shape_label(gw, gh), n))
    return "格子：" + "·".join(parts)


def item_line(g, limit=6):
    """把这一组里最值钱的几件物品连占格一起列出来。"""
    items = g.get("items") or []
    if not items:
        return ""
    head = "、".join("%s %s %s" % (i["name"], shape_label(i.get("gw", 1), i.get("gh", 1)),
                              wan(i["price"])) for i in items[:limit])
    if len(items) > limit:
        head += " 等 %d 件" % len(items)
    return head


BIG_MIN_RARITY = 4   # 4=紫、5=金、6=红；紫也要显示，这样一组里的值钱货是齐的


def big_groups(g):
    """把这一组的红金紫按格子归堆，返回 [(格式, [物品...]), ...]，按价钱降序。"""
    big = [i for i in (g.get("items") or []) if i.get("r", 1) >= BIG_MIN_RARITY]
    bucket = {}
    for it in big:
        key = (shape_label(it.get("gw", 1), it.get("gh", 1)), it.get("gw", 1), it.get("gh", 1))
        bucket.setdefault(key, []).append(it)
    rows = []
    for (label, gw, gh), arr in bucket.items():
        arr.sort(key=lambda x: -x["price"])
        rows.append({"label": label, "gw": gw, "gh": gh, "items": arr})
    rows.sort(key=lambda r: -r["items"][0]["price"])
    return rows


def big_lines(g, max_rows=9, per_row=3, only=None):
    """每个格子一行，列红金紫。only=(宽,高) 时只留这一种格型。"""
    rows = big_groups(g)
    if only is not None:
        rows = [r for r in rows if (r["gw"], r["gh"]) == tuple(only)]
        if not rows:
            return "这一组没有 %s" % shape_label(only[0], only[1])
    if not rows:
        return item_line(g, 5)
    out = []
    for r in rows[:max_rows]:
        cells = " · ".join("%s %s" % (i["name"], wan(i["price"])) for i in r["items"][:per_row])
        more = " 等%d件" % len(r["items"]) if len(r["items"]) > per_row else ""
        out.append("%s｜%s%s" % (r["label"], cells, more))
    if len(rows) > max_rows:
        rest = sum(len(r["items"]) for r in rows[max_rows:])
        out.append("…还有 %d 种格子 %d 件" % (len(rows) - max_rows, rest))
    return "\n".join(out)


def big_summary(g):
    rows = big_groups(g)
    if not rows:
        return "本组没有红金紫，只有更小的件"
    total = sum(len(r["items"]) for r in rows)
    return "红金紫 %d 件 · 按占格分 %d 行" % (total, len(rows))


def wan(v):
    v = float(v)
    if v >= 1e8:
        return "%.2f亿" % (v / 1e8)
    if v >= 1e4:
        return "%.1f万" % (v / 1e4) if v < 1e6 else "%d万" % round(v / 1e4)
    return "%d" % round(v)


# ---------------------------------------------------------------- 主循环
FRAME_SEC = 0.02
FLOOR = 0.0025      # 触发阈值下限（--sensitivity 可调）
MIN_SCORE = 0.45    # 够这个分才当主结果
MIN_MARGIN = 0.10   # 与次选的最小差距
WEAK_SCORE = 0.26   # 低可信提示线
VERBOSE = False
TICK = 0.16         # 比对间隔；--light 时放宽到 0.24。太短会让采集线程抢不到 CPU 而丢样



def listen(refs, overlay=None, seconds=None, cap=None):
    # 音频流必须在主线程里开，放到子线程里开会听不到别的程序（比如游戏）放出来的声音
    if cap is None:
        cap = AutoCapture(DEVICE)
    rate = int(getattr(cap, "work_rate", None) or getattr(cap, "rate", SR) or SR)
    if overlay:
        overlay.set_dev(cap.dev["name"])
    tick = TICK                # 每 0.12s 对最近 1.2s 音频做一次全量比对
    scan = int(rate * 1.2)
    t0 = time.time()
    due = 0.0
    last_peak = {}
    last_weak = {}      # 这一声上次报的是"低可信"吗？是的话允许被高分结果更正
    last_cnt = getattr(cap, "counter", 0)
    last_progress = time.time()
    last_devchk = time.time()
    try:
        # 进程模式下没有"设备"可跟，也就不能因为系统默认输出变了就重连
        follow_default = (getattr(cap, "mode", "device") != "process") and not cap._saved()
    except Exception:
        follow_default = True
    force_at = float(os.environ.get("ZD_RECONNECT_AFTER", "0") or 0)
    print("比对窗口 %.1fs，间隔 %.2fs" % (scan / rate, tick), flush=True)
    rec = [] if RECORD_PATH else None
    last_real = time.time()     # 最近一次真的听到声音的时刻
    no_sound_hint = False
    try:
        while True:
            if seconds and time.time() - t0 > seconds:
                break
            if DEVICE_CHANGED.is_set():
                DEVICE_CHANGED.clear()
                print("小窗里换过设备，按新选的设备重连…", flush=True)
                cap = reconnect(cap, overlay)
                last_cnt, last_progress, due = cap.counter, time.time(), 0.0
                last_peak.clear()      # 新对象计数从 0 重来，旧的去重记录必须丢掉
                last_weak.clear()
                last_real = time.time()
                no_sound_hint = False
                if overlay:
                    overlay.set_tip("")
                continue
            READY.set()
            got = cap.pick(scan)          # 拿最新窗口（Capture 顺便读一小块，AutoCapture 由后台线程喂）
            now_t = time.time()

            # 设备守护：①「还活着没」看 counter 涨不涨；② 系统默认输出换了就跟过去
            if force_at and now_t - t0 > force_at:
                force_at = 0.0
                print("（自检）手动触发一次设备重连", flush=True)
                cap = reconnect(cap, overlay)
                last_cnt, last_progress, due = cap.counter, time.time(), 0.0
                last_peak.clear()      # 新对象计数从 0 重来，旧的去重记录必须丢掉
                last_weak.clear()
                continue
            cur_cnt = cap.counter
            if cur_cnt != last_cnt:
                last_cnt, last_progress = cur_cnt, now_t
            elif now_t - last_progress > 3.0 and not getattr(cap, "idle_ok", False):
                print("音频设备停了（3 秒没读到新数据），自动重连…", flush=True)
                cap = reconnect(cap, overlay)
                last_cnt, last_progress, due = cap.counter, time.time(), 0.0
                last_peak.clear()      # 新对象计数从 0 重来，旧的去重记录必须丢掉
                last_weak.clear()
                continue
            # 默认只抓《暗区突围》：启动时游戏还没开，就先听整机，等它出现再自动切回去
            wait_exe = getattr(cap, "proc_wait", None)
            if wait_exe and now_t - last_devchk > 5.0:
                last_devchk = now_t
                found = guess_game_exe() if wait_exe == "__auto__" else (
                    wait_exe if find_pid_by_exe(wait_exe) else None)
                if found:
                    print("游戏起来了，切回「只抓 %s」…" % found, flush=True)
                    cap.proc_wait = found
                    cap = reconnect(cap, overlay)
                    last_cnt, last_progress, due = cap.counter, time.time(), 0.0
                    last_peak.clear()
                    last_weak.clear()
                    continue
            if follow_default and now_t - last_devchk > 5.0:
                last_devchk = now_t
                dflt = None
                try:
                    dflt = cap.pa.get_default_wasapi_loopback()["index"]
                except Exception:
                    dflt = None
                if dflt is not None and dflt != cap.dev["index"]:
                    print("系统默认输出变成了别的设备，跟着切过去…", flush=True)
                    cap = reconnect(cap, overlay)
                    last_cnt, last_progress, due = cap.counter, time.time(), 0.0
                    continue

            if now_t - due < tick:
                time.sleep(0.03)      # 别空转，空转会把后台读音频的线程饿死
                continue
            due = now_t
            if got is None:
                continue
            win, base_abs, now_c, dev_name = got
            if rec is not None:
                rec.append(win.copy())
            # 25 秒一点声音都没有：十有八九是听错了设备，直接在窗口上说出来
            rms_now = float(np.sqrt(np.mean(win * win)))
            if rms_now > 0.0025:
                last_real = now_t
                if no_sound_hint:
                    no_sound_hint = False
                    if overlay:
                        overlay.set_tip("")
            elif overlay and not no_sound_hint and now_t - last_real > 25.0:
                no_sound_hint = True
                tip = ("已经 25 秒没听到任何声音：确认游戏是从下面这台设备出声的；"
                       "不对就点右上「设备」换一台。")
                if _is_bt(dev_name):
                    tip = ("已经 25 秒没听到声音。蓝牙耳机同一时间只能「放声音」或「用麦克风」："
                           "先把游戏语音 / 微信 / YY 的麦克风关掉，或者把输入设备换成别的麦克风，"
                           "再拖一次；还不行就把系统输出选成「… Stereo / 立体声」那条。")
                overlay.set_tip(tip)
            res = match(refs, win)
            if os.environ.get("ZD_DEBUG"):
                lag = (time.time() - getattr(cap, "t_start", now_t)) - now_c / rate
                print("tick c=%d lag=%.1f rms=%.4f peak=%.3f top=%s" % (
                    now_c, lag, float(np.sqrt(np.mean(win * win))), float(abs(win).max()),
                    ("%02d %.2f" % (res[0][1]["id"], res[0][0]) if res else "-")), flush=True)
            if not res:
                continue
            s0 = res[0][0]
            s1 = res[1][0] if len(res) > 1 else 0.0
            ref = res[0][1]
            peak_t = (base_abs + res[0][2] * STRIDE) / rate
            now = now_c / rate
            if VERBOSE and dev_name != getattr(cap, "last_name", None):
                cap.last_name = dev_name
                print("（现在的声音来自：%s）" % dev_name, flush=True)
            lp = last_peak.get(dev_name, -9.0)
            lw = last_weak.get(dev_name, 0)
            if s0 >= MIN_SCORE and (s0 - s1) >= MIN_MARGIN:
                # 同一次声音会被反复扫到，只报一次（按峰值时刻去重）；
                # 但之前只报了低可信的那一声，允许用这次的高分结果更正
                if (peak_t - lp > 0.55 or lw) and now - peak_t < 1.3:
                    last_peak[dev_name] = peak_t
                    last_weak[dev_name] = 0
                    report(res, overlay, weak=False)
            elif s0 >= WEAK_SCORE + 0.04 and (s0 - s1) >= 0.08:
                if peak_t - lp > 0.55 and now - peak_t < 1.0:
                    last_peak[dev_name] = peak_t
                    last_weak[dev_name] = 1
                    report(res, overlay, weak=True)
            elif VERBOSE and s0 >= 0.12:
                print("  (略过 %.1fs) 最高 %02d %.2f 差距 %.2f" % (
                    peak_t, ref["id"], s0, s0 - s1), flush=True)
    finally:
        cap.close()
        if rec:
            pcm = (np.clip(np.concatenate(rec), -1, 1) * 32767).astype("<i2")
            with wave.open(RECORD_PATH, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
                w.writeframes(pcm.tobytes())
            print("已存录音 %s" % RECORD_PATH, flush=True)


def report(res, overlay, weak=False):
    best = res[0][1]
    scores = [res[0][0], res[1][0] if len(res) > 1 else 0.0]
    g = best["info"]
    alt = ""
    if len(res) > 1 and (scores[0] - scores[1]) < 0.12:
        g2 = res[1][1]["info"]
        alt = "｜也可能是 %02d %s" % (g2["id"], g2["name"])
    line = "%02d %-16s 相似 %.2f 差距 %.2f | %d件 %s-%s 中位%s%s%s" % (
        g["id"], g["name"], scores[0], scores[0] - scores[1], g["n"],
        wan(g["min"]), wan(g["max"]), wan(g["med"]),
        (" 红货%d" % g["red"]) if g["red"] else "", alt)
    if weak:
        line = "低可信 · " + line
    print(time.strftime("%H:%M:%S"), line, flush=True)
    print("         └ " + big_summary(g), flush=True)
    for ln in big_lines(g, max_rows=12).split("\n"):
        print("         │ " + ln, flush=True)
    if SELFTEST_LOG is not None:
        SELFTEST_LOG.append((g["id"], scores[0], scores[0] - scores[1], weak))
    if overlay:
        overlay.push(res, weak)


def check_offline(refs):
    """离线核对：把 17 段原声塞进带噪声的窗口，看能不能认回自己。"""
    rng = np.random.default_rng(20261114)
    ok_all, fails = [], []
    ids = sorted({r["id"] for r in refs})
    for n_try in range(3):
        for gid in ids:
            with wave.open(os.path.join(HERE, "snd", "snd%02d.wav" % gid), "rb") as w:
                ch = w.getnchannels()
                raw = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
            if ch > 1:
                raw = raw.reshape(-1, ch).mean(axis=1)
            win_len = int(SR * 1.2)
            gain = float(rng.uniform(0.4, 2.0))
            sig = raw * gain
            off = int(SR * rng.uniform(0.08, 0.30))
            win = np.zeros(win_len, dtype=np.float32)
            seg = sig[: max(0, min(len(sig), win_len - off))]
            win[off:off + len(seg)] = seg
            rms = float(np.sqrt(np.mean(seg ** 2)) + 1e-9)
            noise = rng.normal(0, rms / (10 ** (18 / 20.0)), win_len).astype(np.float32)
            win = win + noise
            res = match(refs, win)
            got = res[0][1]["id"]
            if got == gid:
                ok_all.append((gid, res[0][0]))
            else:
                fails.append((gid, got, round(res[0][0], 2)))
    hits = len(ok_all)
    total = len(ids) * 3
    print("离线核对（17 段×3 次，带噪声/不同音量/不同位置，SNR≈18dB）：命中 %d/%d" % (hits, total), flush=True)
    if fails:
        print("  错判：%s" % fails, flush=True)
    low = [i for i, s in ok_all if s < 0.5]
    if low:
        print("  其中分数偏低（<0.5）的：%s" % sorted(set(low)), flush=True)
    return hits == total


# ---------------------------------------------------------------- 排障兜底
def _msgbox(kind, title, text):
    """没有控制台时也要把话摆到用户眼前。

    上一版最坑的一点：窗口版 exe 一旦启动失败就静默退出，用户只看到"双击没反应"。
    """
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        r.attributes("-topmost", True)
        getattr(messagebox, kind)(title, text)
        r.destroy()
    except Exception:
        print(text, flush=True)


def show_error(text, title=None):
    _msgbox("showerror", title or APP_NAME, text)


_MUTEX = None


def acquire_single_instance():
    """同一个程序开两份会抢同一台音频设备，表现为"有时出结果有时不出"。"""
    global _MUTEX
    if os.name != "nt":
        return True
    try:
        import ctypes
        _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\" + APP_ID)
        return ctypes.windll.kernel32.GetLastError() != 183   # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def saved_device():
    p = os.path.join(state_dir(), AutoCapture.SAVE)
    try:
        if os.path.exists(p):
            return open(p, encoding="utf-8").read().strip() or None
    except Exception:
        pass
    return None


def saved_proc():
    p = os.path.join(state_dir(), AutoCapture.SAVE_PROC)
    try:
        if os.path.exists(p):
            return open(p, encoding="utf-8").read().strip() or None
    except Exception:
        pass
    return None


def _diag_proc():
    """诊断用：这台机器到底能不能"只抓单个程序"。"""
    try:
        from pyloop import _native
    except Exception as e:
        return False, "缺少采集组件（pyloop）：%r" % (e,)
    try:
        n = _native.ProcessLoopback(os.getpid())
    except Exception as e:
        return False, "%s" % (e,)
    try:
        ok = bool(n.is_process_specific())
        err = ""
        try:
            err = n.get_last_error() or ""
        except Exception:
            pass
        return ok, err
    finally:
        try:
            n.stop()
        except Exception:
            pass


def write_diag():
    """把排障要看的东西一次性写成一个 txt，让报"不能用"的人只回传这一个文件。"""
    out = []
    a = out.append
    a("%s  v%s  诊断信息" % (APP_NAME, APP_VERSION))
    a("生成时间：" + time.strftime("%Y-%m-%d %H:%M:%S"))
    a("程序路径：" + (sys.executable if getattr(sys, "frozen", False)
                  else os.path.abspath(__file__)))
    a("运行方式：" + ("打包版（文件夹）" if getattr(sys, "frozen", False) else "源码"))
    a("资源目录：" + HERE)
    a("状态目录：" + state_dir())
    try:
        import platform
        a("系统：" + platform.platform() + " / " + platform.machine())
    except Exception:
        pass
    a("Python：" + sys.version.split()[0])
    a("")
    a("—— 音频设备 ——")
    pa = None
    try:
        import pyaudiowpatch as pyaudio
        pa = pyaudio.PyAudio()
    except Exception as e:
        a("音频库加载失败：%r" % (e,))
    if pa is not None:
        try:
            loops, outs = [], []
            try:
                for d in pa.get_loopback_device_info_generator():
                    loops.append("  [%d] %s  %d Hz  %d ch" % (
                        d["index"], d["name"], d["defaultSampleRate"], d["maxInputChannels"]))
            except Exception as e:
                a("列回环设备出错：%r" % (e,))
            try:                     # WASAPI 的 hostApi 索引（别用 pa.paWASAPI，这个版本没这个常量）
                wasapi_idx = None
                for hi in range(pa.get_host_api_count()):
                    if pa.get_host_api_info_by_index(hi)["type"] == 13:   # 13 = WASAPI
                        wasapi_idx = hi
                        break
            except Exception:
                wasapi_idx = None
            try:
                for i in range(pa.get_device_count()):
                    d = pa.get_device_info_by_index(i)
                    if wasapi_idx is not None and d.get("hostApi") != wasapi_idx:
                        continue          # 只列 WASAPI 的，免得 MME/DirectSound 的重复项刷屏
                    if int(d.get("maxOutputChannels", 0)) > 0 and "Loopback" not in d["name"]:
                        outs.append("  [%d] %s  %d Hz" % (i, d["name"], d["defaultSampleRate"]))
            except Exception as e:
                a("列输出设备出错：%r" % (e,))
            a("输出设备 %d 台：" % len(outs))
            out.extend(outs or ["  （没有）"])
            a("")
            a("回环设备 %d 台：" % len(loops))
            out.extend(loops or ["  （没有：这台机器没开回环录制，程序听不到系统声音）"])
            a("")
            try:
                a("系统默认输出对应回环：" + pa.get_default_wasapi_loopback()["name"])
            except Exception as e:
                a("取不到系统默认回环：%r" % (e,))
            a("")
            a("—— 蓝牙端点（连了蓝牙耳机才有内容）——")
            bt_all, bt_loop = [], []
            try:
                for i in range(pa.get_device_count()):
                    d = pa.get_device_info_by_index(i)
                    if _is_bt(d["name"]):
                        bt_all.append("  [%d] %s  in=%d out=%d  %d Hz%s" % (
                            i, d["name"],
                            int(d.get("maxInputChannels") or 0),
                            int(d.get("maxOutputChannels") or 0),
                            int(d.get("defaultSampleRate") or 0),
                            "  ← 免持（HFP，16k 单声道）" if _is_hfp(d["name"]) else ""))
                bt_loop = ["  [%d] %s" % (d["index"], d["name"])
                           for d in pa.get_loopback_device_info_generator()
                           if _is_bt(d["name"])]
            except Exception as e:
                a("列蓝牙端点出错：%r" % (e,))
            if not bt_all:
                a("  （没看到蓝牙音频端点：耳机没连，或这台机器没蓝牙）")
            else:
                a("蓝牙端点 %d 台：" % len(bt_all))
                out.extend(bt_all)
                a("其中带 [Loopback] 的 %d 台%s" % (
                    len(bt_loop), "" if bt_loop else "（没有：这版蓝牙驱动不给回环，只能听另一台输出设备）"))
                out.extend(bt_loop)
                try:
                    if _is_hfp(pa.get_default_wasapi_loopback()["name"]):
                        a("系统默认是蓝牙免持端点：音质只有 16k，且开麦时回环容易被掐断。")
                except Exception:
                    pass
            a("提示：蓝牙耳机同一时间只有一条通路 —— 放声音（A2DP 立体声）或 用麦克风（免持）。")
            a("      只要有程序在用这只耳机的麦克风（游戏语音/微信/YY/Discord），")
            a("      系统就会把耳机切到免持，立体声那条的回环会收不到数据。")
            a("      要用蓝牙听声，请把「输入设备」设成别的麦克风，或先关掉游戏语音。")
            a("")
            a("—— 开流测试（只试一下马上关，不占用设备）——")
            try:                     # 用独立的 PyAudio，别动正在跑的实例
                probe = pyaudio.PyAudio()
            except Exception:
                probe = None
            if probe is not None:
                try:
                    for d in probe.get_loopback_device_info_generator():
                        native = int(d.get("maxInputChannels") or 0)
                        chs = []
                        for c in (native if 1 <= native <= 16 else 0, 4, 2, 1):
                            c = int(c or 0)
                            if c >= 1 and c not in chs and (native <= 0 or c <= native):
                                chs.append(c)
                        rates = []
                        for r in (int(d.get("defaultSampleRate") or 0), 48000):
                            if r >= 8000 and r not in rates:
                                rates.append(r)
                        res = []
                        for r in rates:
                            for c in chs:
                                try:
                                    st = probe.open(format=pyaudio.paFloat32, channels=c,
                                                    rate=r, input=True,
                                                    input_device_index=d["index"],
                                                    frames_per_buffer=1024)
                                    st.close()
                                    res.append("%dch@%d OK" % (c, r))
                                except Exception as e:
                                    msg = "-9996 无效设备" if "-9996" in str(e) else str(e)[:50]
                                    res.append("%dch@%d 失败(%s)" % (c, r, msg))
                        a("  [%d] %s（原生 %dch）：%s" % (
                            d["index"], d["name"], native, " / ".join(res)))
                        # 老版本（≤1.0.7）拿设备标称率的数据当 48k 算窗口：44.1k 的回环
                        # 上时间轴被压 8%，波形相关永远只剩 0.3 左右，表现就是"能听到、
                        # 认不准、低可信"。1.0.10 起统一重采样到 48k，这里标出来方便自查。
                        if int(d.get("defaultSampleRate") or 0) != SR:
                            a("      ↑ 这台设备是 %d Hz：程序会自动重采样到 %d Hz 再比对" % (
                                int(d.get("defaultSampleRate") or 0), SR))
                            a("        （1.0.10 起才修好；旧版在 44.1k 上相似度只有 0.3 上下）")
                except Exception as e:
                    a("开流测试出错：%r" % (e,))
                finally:
                    try:
                        probe.terminate()
                    except Exception:
                        pass
        finally:
            try:
                pa.terminate()
            except Exception:
                pass
    a("")
    a("记住的设备：" + (saved_device() or "（跟随系统默认）"))
    a("")
    a("—— 只抓游戏（进程级采集）——")
    okp, whyp = _diag_proc()
    a("这台系统支持吗：" + ("支持" if okp else "不支持") + (("（%s）" % whyp) if whyp else ""))
    a("记住的进程：" + (saved_proc() or "（没指定）"))
    g = guess_game_exe()
    a("自动识别：" + (g or "没认出来"))
    if g:
        pid = find_pid_by_exe(g)
        a("现在找到：" + (("pid %d" % pid) if pid else "进程没在运行"))
    a("")
    a("—— 资源完整性 ——")
    for sub, want in (("snd", 17), ("snd_boost", 17)):
        d = os.path.join(HERE, sub)
        try:
            n = len([x for x in os.listdir(d) if str(x).lower().endswith(".wav")])
            a("%s：%d 段%s" % (sub, n, "" if n >= want else "（不完整，可能是解压没解全）"))
        except Exception as e:
            a("%s：读不了 %r（文件夹缺失？）" % (sub, e))
    try:
        a("groups.json：%d 字节" % os.path.getsize(os.path.join(HERE, "groups.json")))
    except Exception as e:
        a("groups.json：读不了 %r" % (e,))
    a("")
    a("—— 日志 ——")
    for fname, keep in (("run.log", 30), ("run.prev.log", 30), ("出错日志.txt", 40)):
        p = os.path.join(state_dir(), fname)
        a("")
        if not os.path.exists(p):
            a("—— %s：不存在 ——" % fname)
            continue
        try:
            size = os.path.getsize(p)
        except Exception:
            size = -1
        a("—— %s 末尾 %d 行（文件共 %d 字节）——" % (fname, keep, size))
        try:
            lines = open(p, encoding="utf-8", errors="replace").read().splitlines()
            out.extend(lines[-keep:] or ["（空文件：这次运行还没来得及写内容）"])
        except Exception as e:
            a("读不了：%r" % (e,))
    a("")
    a("—— 说明 ——")
    a("这个文件是程序自动生成的，把它发给作者就能定位问题；不含任何游戏数据。")
    # 先写程序目录（用户一眼能找到），不行退状态目录，再不行退桌面
    targets = []
    if getattr(sys, "frozen", False):
        targets.append(os.path.dirname(os.path.abspath(sys.executable)))
    targets += [state_dir(), os.path.join(os.path.expanduser("~"), "Desktop")]
    for d in targets:
        path = os.path.join(d, "诊断.txt")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(out))
            return path
        except Exception:
            continue
    return os.path.join(state_dir(), "诊断.txt")


def main():
    global DEVICE, FLOOR, VERBOSE, TICK, SOURCE
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default=None, help="回环设备名片段，如 耳机 / XIBERIA")
    ap.add_argument("--source", default="auto", choices=["auto", "process", "device"],
                    help="声音从哪来：auto 先试着只抓游戏（默认）/ process 只抓游戏 / device 整机混音")
    ap.add_argument("--select-process", action="store_true", dest="select_process",
                    help="弹窗选游戏进程并记住，之后只抓它（打语音不会被干扰）")
    ap.add_argument("--list-procs", action="store_true", dest="list_procs",
                    help="列出能看到的进程（找游戏叫什么名字用）")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--selftest-all", action="store_true", dest="selftest_all",
                    help="把 17 段已知原声全部播一遍，逐段核对识别对不对")
    ap.add_argument("--sensitivity", default="normal", choices=["low", "normal", "high"],
                    help="节流：low 只认很响的，high 更灵敏（游戏音量小时用）")
    ap.add_argument("--light", action="store_true",
                    help="省 CPU 模式：比对间隔放宽到 0.24s，识别略慢一点点")
    ap.add_argument("--check", action="store_true",
                    help="离线核对识别：17 段原声加噪声/改音量，看是否都认回自己")
    ap.add_argument("--select-device", action="store_true", dest="select_device",
                    help="弹窗选回环设备并记住，下次启动直接听它")
    ap.add_argument("--boost", action="store_true",
                    help="自检时用放大音量的副本（环境噪声大时用）")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--record", default=None, help="调试：把采集的声音存成 wav")
    ap.add_argument("--diag", action="store_true",
                    help="把设备与日志信息写成 诊断.txt（反馈问题时发这个文件）")
    args = ap.parse_args()
    DEVICE = args.device
    SOURCE = args.source
    VERBOSE = args.verbose
    if args.light:
        TICK = 0.24
    global RECORD_PATH
    RECORD_PATH = args.record
    FLOOR = {"low": 0.012, "normal": 0.0025, "high": 0.0015}[args.sensitivity]

    if args.select_device:
        return pick_device_gui()

    if args.select_process:
        return pick_process_gui()

    if args.list_procs:
        rows = sorted(_iter_procs(), key=lambda x: (x[1].lower(), x[0]))
        print("%8s  %-34s %s" % ("PID", "进程", "窗口标题"))
        for pid, name, title in rows:
            print("%8d  %-34s %s" % (pid, name, title))
        print("\n共 %d 个。" % len(rows))
        return 0

    if args.diag:
        p = write_diag()
        print("诊断信息已写到：%s" % p, flush=True)
        if getattr(sys, "frozen", False):      # 源码跑有控制台，不用弹框
            _msgbox("showinfo", APP_NAME, "诊断信息已写到：\n\n%s\n\n把这个文件发给我就行。" % p)
        return 0

    ov = None
    if not (args.list or args.check or args.selftest or args.selftest_all):
        # 先把小窗亮出来：加载 17 段样本要两三秒，别让人对着空白桌面等、以为没打开
        ov = Overlay(None)
        ov.set_dev("正在加载声音样本…")
        try:
            ov.root.update()
        except Exception:
            pass
        _mark("窗口已出现")

    _load_numpy()      # 窗口已经看得见了，这才开始导 numpy、读样本
    _mark("numpy 就绪")

    groups = json.load(open(os.path.join(HERE, "groups.json"), encoding="utf-8"))
    refs = load_refs(os.path.join(HERE, "snd"), groups)
    _mark("样本就绪")

    if args.list:
        import pyaudiowpatch as pyaudio
        pa = pyaudio.PyAudio()
        try:
            for d in pa.get_loopback_device_info_generator():
                print("%3d  %s  %d Hz  %d ch%s" % (
                    d["index"], d["name"], d["defaultSampleRate"], d["maxInputChannels"],
                    "  [蓝牙·免持]" if _is_hfp(d["name"]) else (
                        "  [蓝牙]" if _is_bt(d["name"]) else "")))
        finally:
            pa.terminate()
        return

    if args.check:
        check_offline(refs)
        return

    if args.selftest or args.selftest_all:
        global SELFTEST_LOG
        picks = list(range(1, 18)) if args.selftest_all else [1, 6, 12, 17]
        SELFTEST_LOG = []
        READY.clear()
        print("自检：将依次播放 %s 号原声，看是否认回同一个编号。" % picks, flush=True)
        cap0 = AutoCapture(DEVICE, "device")      # 自检必须走整机混音：样本是自检自己播的
        th = threading.Thread(target=listen, args=(refs, None, len(picks) * 2.05 + 5.0),
                              kwargs={"cap": cap0}, daemon=True)
        th.start()
        if not READY.wait(6.0):
            print("采集流没起来，检查回环设备。", flush=True)
            return
        time.sleep(2.4)
        threading.Thread(target=_play_seq,
                         args=(picks, args.boost), daemon=True).start()
        th.join(timeout=len(picks) * 2.05 + 9.0)
        # 按播放分段核对：每段里取分最高的那条当本段答案
        segs, cur = [], None
        for e in SELFTEST_LOG:
            if e[0] == "gap":
                segs.append([])
                cur = segs[-1]
            elif cur is not None:
                cur.append(e)
        ids, reals = [], []
        for k, seg in enumerate(segs[:len(picks)]):
            if seg:
                best = max(seg, key=lambda x: x[1])
                ids.append(best[0])
                reals.append((best[0] - picks[k] == 0, best[1], best[3]))
            else:
                ids.append(0)
                reals.append((False, 0.0, False))
        hit = sum(1 for ok, _, _ in reals if ok)
        miss = [picks[k] for k, (ok, s, w) in enumerate(reals) if s < 0.26 or ids[k] == 0]
        wrong = [(picks[k], ids[k]) for k, (ok, s, w) in enumerate(reals) if ids[k] != picks[k]]
        weakhit = [picks[k] for k, (ok, s, w) in enumerate(reals) if ok and w]
        print("—— 识别序列 %s；期望 %s；命中 %d/%d" % (ids, picks, hit, len(picks), ), flush=True)
        print("—— 错判 %s；没出结果 %s%s" % (
            wrong or "无", miss or "无",
            ("；其中低可信命中 %s" % weakhit) if weakhit else ""), flush=True)
        if th.is_alive():      # 读线程在等声音，不陪它等了
            os._exit(0)
        SELFTEST_LOG = None
        return

    if ov is None:
        ov = Overlay(None)
    cap0 = AutoCapture(DEVICE)      # 主线程开流
    _mark("采集流就绪")
    ov.set_dev(cap0.dev["name"])
    if getattr(cap0, "mode", "device") == "process":
        pass        # 已经在只抓游戏，小窗只留「等待拾取音」这一句，不再多写说明
    elif getattr(cap0, "proc_fail", ""):
        ov.set_tip("想只抓游戏没成功（%s）…现在听整机，语音会干扰。" % str(cap0.proc_fail)[:70])
    elif getattr(cap0, "proc_wait", None):
        w = cap0.proc_wait
        ov.set_tip(("还没找到《暗区突围》的进程；现在先听整机，游戏一开起来就自动切过去。"
                    if w == "__auto__" else
                    "游戏还没开（%s）；现在先听整机，游戏一开起来就自动切回去。" % w))
    elif _is_hfp(cap0.dev["name"]):
        ov.set_tip("现在听的是蓝牙「免持」端点（16k 单声道）：声音会发闷，开麦时还容易被系统掐断。"
                   "把输出换成同一只耳机的「… Stereo / 立体声」那条就正常了。")
    elif _is_bt(cap0.dev["name"]):
        ov.set_tip("蓝牙设备已接上。如果一直没反应：检查有没有程序在用这只耳机的麦克风"
                   "（那会把耳机切到免持，回环就收不到声音）。")
    if getattr(cap0, "fallback_from", None):
        ov.set_tip("提醒：%s 打不开，已自动改用 %s（想换回来点右上角「设备」）" % (
            cap0.fallback_from, cap0.dev["name"]))
    th = threading.Thread(target=listen, args=(refs, ov), kwargs={"cap": cap0}, daemon=True)
    th.start()
    ov.run()


def _play_seq(picks, boost=False):
    """自检播放：用系统默认回放播素材，尽量贴近游戏出声的链路。"""
    import winsound
    d = os.path.join(HERE, "snd_boost" if boost else "snd")
    time.sleep(0.8)
    for i in picks:
        print("  play %02d" % i, flush=True)
        if SELFTEST_LOG is not None:
            SELFTEST_LOG.append(("gap", -1.0, 0.0, False))
        winsound.PlaySound(os.path.join(d, "snd%02d.wav" % i),
                           winsound.SND_FILENAME)
        time.sleep(1.2)


def _setup_frozen_log():
    """打包成无控制台 exe 后没有 stdout，把输出重定向到本地日志，免得 print 直接崩。

    启动时先把上一次的 run.log 转存成 run.prev.log：这样出问题后跑 诊断.bat，
    诊断文件里既有上一次（可能崩掉的）那次运行，也有这次的，不至于把现场清空。
    """
    if not getattr(sys, "frozen", False):
        return None
    base = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                        "战地行商听声辨物")
    try:
        os.makedirs(base, exist_ok=True)
        log = os.path.join(base, "run.log")
        try:
            if os.path.exists(log) and os.path.getsize(log) > 0:
                os.replace(log, os.path.join(base, "run.prev.log"))
        except Exception:
            pass
        f = open(log, "w", encoding="utf-8", buffering=1)
        sys.stdout = f
        sys.stderr = f
        return base
    except Exception:
        return None


def _mark(name):
    """启动分段计时（ZD_TIMING=1 时写进 run.log），平时不输出。"""
    if os.environ.get("ZD_TIMING"):
        print("计时 %-14s %+.2fs" % (name, time.time() - _T0), flush=True)


if __name__ == "__main__":
    # 同一个程序开两份会抢同一台音频设备（表现为"有时出结果有时不出"），先挡住。
    CLI_ONLY = ("--select-device", "--diag", "--list", "--check", "--selftest",
                "--selftest-all", "--record", "-h", "--help")
    if not any(a in sys.argv for a in CLI_ONLY) and not acquire_single_instance():
        show_error("这个程序已经在开着呢，不用开第二份。\n\n"
                   "看屏幕左上角那个「%s」小窗；如果找不到它，"
                   "在任务管理器里结束 ArenaMerchantListener.exe 再重新打开。" % APP_NAME)
        sys.exit(0)

    FROZEN_DIR = _setup_frozen_log()
    _mark("模块导入")
    try:
        main()
    except SystemExit as e:
        # 关键修复：以前这里直接 raise，窗口版 exe 就静默退出，用户只看到"双击没反应"。
        msg = e.code
        if isinstance(msg, str) and msg.strip():
            msg = msg.strip()
            print("启动中止：" + msg, flush=True)
            try:
                with open(os.path.join(state_dir(), "出错日志.txt"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "  启动中止：" + msg + "\n")
            except Exception:
                pass
            show_error(msg + "\n\n换设备可以点小窗右上角「设备」；"
                             "反馈问题请双击 诊断.bat，把生成的 诊断.txt 发给我。")
            sys.exit(1)
        raise
    except DeviceOpenError as e:
        msg = ("这台电脑上没有能打开的回环录制设备。\n\n"
               "常见原因：默认输出接的是蓝牙耳机，或 FxSound / YY AI 这类虚拟声卡；"
               "也可能扬声器在声音设置里被禁用、或被别的程序独占。\n\n"
               "用蓝牙耳机的话：把输出切成「… Stereo / 立体声」那条（别用「免持」），"
               "并让别的程序不要占用这只耳机的麦克风。\n\n")
        if getattr(e, "detail", ""):
            msg += "细节：" + str(e.detail)[:300] + "\n\n"
        msg += ("怎么办：右键任务栏音量 → 声音设置，把输出改成真实的扬声器"
                "（Realtek / 显示器音箱都行），把虚拟声卡禁用掉，再打开本程序；"
                "也可以双击 诊断.bat，把生成的 诊断.txt 发给我。")
        print("启动失败：" + msg.replace("\n\n", " "), flush=True)
        try:
            with open(os.path.join(state_dir(), "出错日志.txt"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "  设备打不开：" + msg + "\n")
        except Exception:
            pass
        show_error(msg)
        sys.exit(1)
    except Exception:
        import traceback
        txt = traceback.format_exc()
        log_dir = FROZEN_DIR or os.path.dirname(
            os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
        try:
            with open(os.path.join(log_dir, "出错日志.txt"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + txt + "\n")
        except Exception:
            pass
        print(txt, flush=True)
        show_error("程序出错了：\n\n" + txt[-1200:] +
                   "\n\n反馈问题请双击 诊断.bat，把生成的 诊断.txt 发给我。")
        raise
