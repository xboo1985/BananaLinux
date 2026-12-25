#!/usr/bin/env python3
"""CananaFileManager 掌机交互菜单（SDL2/KMSDRM）。

由 Ports/商店入口调用，此时 banana-ui 已让出 DRM master。
单屏掌机：640×480 逻辑画布，显示状态、IP 与二维码；每次打开自动开启服务（没在跑
就先拉起），A 仍可手动开/关服务，Y 开/关防休眠，B 退出；不再自动退出。
RG DS / RG DS Plus（双屏）：自动从 KMS 读面板分辨率（640×480 或 1024×768），
同一份 640×480 逻辑布局缩放到两块屏：
  上屏 = 状态 / 地址 / 二维码 / 操作卡片 / 右上角电量（充电、低电变色）；
  下屏 = 触摸 HUD：空闲显示时钟，有传输时显示实时进度（文件名、百分比、速度、
         剩余时间），触摸「继续传输 / 取消传输」直接控制浏览器里的上传；暂停时
         可触摸「继续传输」从断点接着传。
防休眠（主机端）：跟网页端共用开关状态并联动；开启时在下屏弹窗选倒计时 10 / 20 / 30 分钟或 不限时
（方向键选择、A 确定、B 取消、Y 关闭），下屏防休眠条可点击；无操作或传输时续期，到点自动关闭。
CFM_SINGLE_SCREEN=1 可强制单屏，CFM_FORCE_DUAL=0 也可强制单屏（调试用）。

纯中文分支：界面固定中文，文案统一走 T()。
"""
import os
import sys
import re
import glob
import time
import json
import socket
import ctypes
import warnings
import traceback
import struct
import subprocess
import urllib.request

try:
    import awake as _awake       # 主机端防休眠：让 bananad 的 transfer_hold 认得出（合盖不断连）
except Exception:
    _awake = None

warnings.filterwarnings("ignore", category=DeprecationWarning)
try:
    urllib.request.ProxyHandler  # noqa
    _HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
except Exception:
    _HTTP = urllib.request.build_opener()

# 装在哪就在哪跑：脚本/库/字体跟着 menu.py 所在的目录；可变状态（日志、证书、pid）
# 在 CFM_DIR（Store 包指向自己的 data/，Ports/本地包默认就是这一目录）。
_HERE = os.path.dirname(os.path.abspath(__file__))
D = _HERE
LOG = (os.environ.get("CFM_DIR") or _HERE) + "/menu.log"

# ---- 让 sdl2 找得到：包内优先，其次 PortMaster，最后系统 ----
for _p in (
    os.path.join(_HERE, "libs"),
    "/data/roms/ports/PortMaster/exlibs",
    "/data/portmaster-fix",
    "/usr/share/banana/portmaster-fix",
    "/usr/share/banana/portmaster",
):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
os.environ.setdefault("SDL_KMSDRM_REQUIRE_DRM_MASTER", "0")
os.environ.setdefault("PYSDL2_DLL_PATH", "/usr/lib")

# 防休眠倒计时选项（与网页端共享开关）：10 / 20 / 30 分钟、不限时（0）
AW_LIMITS = ((600, "10 分钟"), (1200, "20 分钟"), (1800, "30 分钟"), (0, "不限时"))
AW_DEFAULT = 600
NOSLEEP_FILE = "/run/banana/transfer.pid"
def _env_port(name, default):
    try:
        v = int(os.environ.get(name, "") or default)
        return v if 0 < v < 65536 else default
    except ValueError:
        return default


# 纯中文分支（CFM）默认 8081 / 8444，与主线 BFM 的 8080 / 8443 错开，可同时运行。
HTTP_PORT = _env_port("CFM_HTTP_PORT", 8081)
HTTPS_PORT = _env_port("CFM_HTTPS_PORT", 8444)
HUD_URL = "http://127.0.0.1:%d" % HTTP_PORT
VERSION = "1.0.26"   # 上屏标题栏显示的版本号，与发布包/网页 server_version 保持一致


def log(m):
    try:
        with open(LOG, "a") as f:
            f.write(time.strftime("%F %T ") + str(m) + "\n")
    except Exception:
        pass


# ---- 字体：优先系统中文像素字体，退到包内 Pixelify（只有拉丁字形） ----
def _first_existing(paths):
    for p in paths:
        if p and os.path.exists(p):
            return p
    return ""


CJK = _first_existing([
    "/usr/share/banana/rnds/fonts/fusion-pixel-12px-proportional-zh_hans.ttf",
    "/usr/share/banana/rnds/fonts/fusion-pixel-12px-proportional-zh_hans.otf",
] + sorted(glob.glob("/usr/share/banana/**/fonts/*zh*.*", recursive=True))
  + sorted(glob.glob("/usr/share/banana/**/fonts/*CJK*.*", recursive=True))
  + sorted(glob.glob("/usr/share/banana/**/fonts/*Noto*.*", recursive=True)))

LATIN = _first_existing([
    "/usr/share/banana/rnds/fonts/PixelifySans-Medium.ttf",
    os.path.join(_HERE, "fonts", "PixelifySans-Medium.ttf"),
] + sorted(glob.glob("/usr/share/banana/**/fonts/*.ttf", recursive=True))
  + sorted(glob.glob("/usr/share/banana/**/fonts/*.otf", recursive=True)))

def T(zh, en=None):
    """纯中文分支：固定返回中文文案。"""
    return zh


# ---- Pure-Python QR Code (Version 2, 25x25, ECC-L, byte mode, up to 32 bytes) ----
def _qr_matrix(text):
    data = text.encode("utf-8")[:32]
    # Build bit stream: mode 0100 (4b) + len (8b) + data + terminator + pad to 34 bytes
    bits = [0, 1, 0, 0]
    n = len(data)
    for i in range(7, -1, -1):
        bits.append((n >> i) & 1)
    for b in data:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)
    bits.extend([0] * min(4, 34 * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    cw = []
    for i in range(0, len(bits), 8):
        v = 0
        for j in range(8):
            v = (v << 1) | bits[i + j]
        cw.append(v)
    pad = [0xEC, 0x11]
    pi = 0
    while len(cw) < 34:
        cw.append(pad[pi & 1])
        pi += 1

    # Reed-Solomon ECC (10 error correction codewords for V2-L)
    def gf_mul(a, b):
        res = 0
        for _ in range(8):
            if b & 1:
                res ^= a
            hi = a & 0x80
            a = (a << 1) & 0xFF
            if hi:
                a ^= 0x1D
            b >>= 1
        return res

    gen = [1]
    p = 1
    for _ in range(10):
        ng = [0] * (len(gen) + 1)
        for i, c in enumerate(gen):
            ng[i] ^= c
            ng[i + 1] ^= gf_mul(c, p)
        gen = ng
        p = gf_mul(p, 2)
    ecc = list(cw) + [0] * 10
    for i in range(34):
        coef = ecc[i]
        if coef:
            for j in range(1, 11):
                ecc[i + j] ^= gf_mul(gen[j], coef)
    all_cw = cw + ecc[34:]

    sz = 25
    m = [[-1] * sz for _ in range(sz)]
    fn = [[False] * sz for _ in range(sz)]

    def put_finder(r0, c0):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < sz and 0 <= c < sz:
                    in7 = 0 <= dr <= 6 and 0 <= dc <= 6
                    on = in7 and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                    m[r][c] = 1 if on else 0
                    fn[r][c] = True

    put_finder(0, 0)
    put_finder(0, sz - 7)
    put_finder(sz - 7, 0)

    # Alignment pattern at (18, 18) for Version 2
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            r, c = 18 + dr, 18 + dc
            m[r][c] = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
            fn[r][c] = True

    # Timing patterns & dark module
    for i in range(8, sz - 8):
        m[6][i] = m[i][6] = 1 if (i % 2 == 0) else 0
        fn[6][i] = fn[i][6] = True
    m[sz - 8][8] = 1
    fn[sz - 8][8] = True

    # Reserve format info cells
    for i in range(9):
        if i != 6:
            fn[8][i] = fn[i][8] = True
    for i in range(8):
        fn[8][sz - 1 - i] = fn[sz - 1 - i][8] = True

    # Place data bits with mask 0 ((r + c) % 2 == 0)
    stream = []
    for b in all_cw:
        for i in range(7, -1, -1):
            stream.append((b >> i) & 1)
    bi = 0
    col = sz - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(sz - 1, -1, -1) if up else range(sz)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not fn[row][c]:
                    bit = stream[bi] if bi < len(stream) else 0
                    bi += 1
                    if (row + c) % 2 == 0:
                        bit ^= 1
                    m[row][c] = bit
        col -= 2
        up = not up

    # Format info for ECC-L (01) + Mask 0 (000) -> 0x77C4 (MSB first)
    fmt = 0x77C4
    coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
               (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    coords2 = [(sz - 1, 8), (sz - 2, 8), (sz - 3, 8), (sz - 4, 8), (sz - 5, 8),
               (sz - 6, 8), (sz - 7, 8), (8, sz - 8), (8, sz - 7), (8, sz - 6),
               (8, sz - 5), (8, sz - 4), (8, sz - 3), (8, sz - 2), (8, sz - 1)]
    for i in range(15):
        bit = (fmt >> (14 - i)) & 1
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        m[r1][c1] = bit
        m[r2][c2] = bit
    return m


# ---- 主机端防休眠（/run/banana/transfer.pid：bananad 的 transfer_hold 认它） ----
def _read_pidfile():
    try:
        raw = open(NOSLEEP_FILE, encoding="utf-8").read().split()
        if not raw:
            return None
        start = raw[1] if len(raw) > 1 else ""
        return int(raw[0]), start
    except Exception:
        return None


def _proc_start(pid):
    try:
        s = open("/proc/%d/stat" % pid, encoding="utf-8").read()
        fields = s[s.rfind(")") + 2:].split()
        return fields[19]
    except Exception:
        return ""


def _pid_alive(pid, start=""):
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    if start:
        cur = _proc_start(int(pid))
        if cur and cur != start:
            return False
    return True


NOSLEEP_OWNER = "menu"


def nosleep_on():
    if _awake is not None:
        return _awake.is_held(NOSLEEP_OWNER)
    info = _read_pidfile()
    return bool(info and _pid_alive(info[0], info[1]))


def _write_nosleep(pid=None):
    if _awake is not None:
        ok = _awake.acquire(NOSLEEP_OWNER)
        if not ok:
            log("write nosleep failed: awake.acquire")
        return ok
    pid = pid or os.getpid()
    try:
        st = _proc_start(pid)
        os.makedirs(os.path.dirname(NOSLEEP_FILE), exist_ok=True)
        tmp = NOSLEEP_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(("%d %s\n" % (pid, st)) if st else ("%d\n" % pid))
        os.replace(tmp, NOSLEEP_FILE)
        return True
    except OSError:
        log("write nosleep failed:\n" + traceback.format_exc())
        return False


def _clear_nosleep():
    if _awake is not None:
        _awake.release(NOSLEEP_OWNER)
        return
    try:
        os.unlink(NOSLEEP_FILE)
    except OSError:
        pass


def _server_pid():
    """正在跑的 CananaFileManager.py 进程 pid；没有就返 0。"""
    try:
        out = subprocess.run(["pgrep", "-f", D + "/CananaFileManager.py"],
                             capture_output=True, text=True, timeout=2).stdout.strip()
        for line in out.splitlines():
            try:
                pid = int(line.strip())
            except ValueError:
                continue
            if _pid_alive(pid):
                return pid
    except Exception:
        pass
    return 0


def running():
    """本实例的服务是否在听（明文 HTTP_PORT 或 https HTTPS_PORT）；本地 socket 探测，比 netstat 快。"""
    for port in (HTTP_PORT, HTTPS_PORT):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.15)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        except OSError:
            pass
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
    return False


def https_on():
    """https HTTPS_PORT 端口是否真的在听（没有 openssl 生成不了证书时就只开明文 HTTP_PORT）。"""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.15)
        return s.connect_ex(("127.0.0.1", HTTPS_PORT)) == 0
    except OSError:
        return False
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass


def ips():
    out = []
    try:
        txt = subprocess.run(["ip", "-4", "addr"], capture_output=True, text=True, timeout=2).stdout
        for line in txt.splitlines():
            m = re.search(r"inet\s+([0-9.]+)/", line)
            if m and not m.group(1).startswith("127."):
                out.append(m.group(1))
    except Exception:
        pass
    return sorted(set(out))


POWER_SUPPLY_DIR = "/sys/class/power_supply"


def _read_sysfs(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def battery_info(base=None):
    """读掌机电池（/sys/class/power_supply 里 type=Battery 的节点，RK817 是 battery）。

    返回 {"ok": True, "pct": 0-100, "status": 原始状态,
          "charging": 正在充电, "full": 已充满, "low": 放电且 <=15%}；
    读不到电池（台式机 / 无电池节点）返回 {"ok": False}，界面就不画电量。
    """
    base = base or POWER_SUPPLY_DIR
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return {"ok": False}
    for name in names:
        d = os.path.join(base, name)
        if _read_sysfs(os.path.join(d, "type")) != "Battery":
            continue
        present = _read_sysfs(os.path.join(d, "present"))
        if present and present != "1":
            continue
        try:
            pct = int(round(float(_read_sysfs(os.path.join(d, "capacity")))))
        except ValueError:
            continue
        pct = max(0, min(100, pct))
        status = _read_sysfs(os.path.join(d, "status")) or "Unknown"
        charging = status == "Charging"
        full = status == "Full"
        return {"ok": True, "pct": pct, "status": status,
                "charging": charging, "full": full,
                "low": not charging and not full and pct <= 15}
    return {"ok": False}


def control(start):
    subprocess.run(["sh", D + ("/start.sh" if start else "/stop.sh")],
                   capture_output=True, timeout=20)


def start_server_direct():
    """菜单起不来的兜底：把服务直接拉起来（daemon 自己脱离，Ports 退出也不影响）。"""
    try:
        subprocess.run(["sh", D + "/start.sh"], capture_output=True, timeout=20)
        log("fallback: start.sh 已执行, running=%s" % running())
    except Exception:
        log("fallback start.sh failed:\n" + traceback.format_exc())


# ---- 跟本机服务的 HUD 接口（127.0.0.1:HTTP_PORT，免登录） ----
def fetch_hud():
    """服务端 HUD 状态 dict；超时 / 服务忙 / 解析失败返回 None（调用方保留上一帧，别闪回时钟）。"""
    try:
        with _HTTP.open(HUD_URL + "/api/hud/status", timeout=0.6) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
            return j if isinstance(j, dict) else None
    except Exception:
        return None


def post_hud_cmd(act):
    try:
        req = urllib.request.Request(
            HUD_URL + "/api/hud/cmd", data=json.dumps({"act": act}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with _HTTP.open(req, timeout=0.4) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return {}


def fmt_size(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%.0f %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0
    return "%.1f TB" % n


def eta_text(sec):
    try:
        sec = max(1, int(round(float(sec))))
    except (TypeError, ValueError):
        return "?"
    if sec < 60:
        return "%d 秒" % sec
    return "%d:%02d" % (sec // 60, sec % 60)


def mmss(sec):
    sec = max(0, int(round(sec)))
    return "%02d:%02d" % (sec // 60, sec % 60)


_WD_ZH = "一二三四五六日"


def date_text(tm):
    return "%d年%d月%d日 星期%s" % (tm.tm_year, tm.tm_mon, tm.tm_mday, _WD_ZH[tm.tm_wday])


# retrogame_joypad 的按钮编号来自 PortMaster/gamecontrollerdb.txt：
#   190000004b4800000111000000010000,retrogame_joypad,a:b1,b:b0,...
# 注意 A 是 1、B 是 0（和常见的 Xbox 顺序相反）
BTN_A = 1
BTN_B = 0
BTN_Y = 3


def _joy_evdev_path():
    """找到 retrogame_joypad 对应的 /dev/input/eventX（用来读方向键，SDL 下方向键编号不稳定）。"""
    for e in sorted(glob.glob("/sys/class/input/event*")):
        try:
            with open(os.path.join(e, "device", "name"), encoding="utf-8") as f:
                if f.read().strip() == "retrogame_joypad":
                    return "/dev/input/" + os.path.basename(e)
        except OSError:
            pass
    return ""


def main():
    import sdl2
    import sdl2.ext
    import sdl2.sdlttf as ttf

    if ttf.TTF_Init() != 0:
        log("TTF init failed: %s" % sdl2.SDL_GetError())
        return 1
    sdl2.SDL_Init(sdl2.SDL_INIT_VIDEO | sdl2.SDL_INIT_JOYSTICK)

    # RG DS / RG DS Plus 都有两块面板：从 KMS 读真实分辨率（RG DS 640×480，
    # RG DS Plus 1024×768），按 4:3 缩放到同一份 640×480 逻辑布局。
    wins, renderers = [], []
    win, renderer = None, None
    dual = False
    panel_w, panel_h = 640, 480
    ndisp = sdl2.SDL_GetNumVideoDisplays()
    if ndisp:
        mode = sdl2.SDL_DisplayMode()
        if sdl2.SDL_GetDesktopDisplayMode(0, mode) == 0 and mode.w > 0 and mode.h > 0:
            panel_w, panel_h = mode.w, mode.h
    log("panel mode: %dx%d, displays=%d" % (panel_w, panel_h, ndisp))
    if (ndisp >= 2
            and not os.environ.get("CFM_SINGLE_SCREEN")
            and os.environ.get("CFM_FORCE_DUAL") != "0"):
        try:
            for x in (0, panel_w):
                w = sdl2.SDL_CreateWindow("香蕉全能管理器".encode("utf-8"), x, 0, panel_w, panel_h,
                                          sdl2.SDL_WINDOW_FULLSCREEN | sdl2.SDL_WINDOW_SHOWN)
                if not w:
                    raise RuntimeError("SDL_CreateWindow(x=%d): %s" % (x, sdl2.SDL_GetError()))
                r = sdl2.SDL_CreateRenderer(
                    w, -1, sdl2.SDL_RENDERER_ACCELERATED | sdl2.SDL_RENDERER_PRESENTVSYNC)
                if not r:
                    r = sdl2.SDL_CreateRenderer(w, -1, sdl2.SDL_RENDERER_SOFTWARE)
                if not r:
                    raise RuntimeError("SDL_CreateRenderer(x=%d): %s" % (x, sdl2.SDL_GetError()))
                log("window x=%d -> display %d (%dx%d)" % (
                    x, sdl2.SDL_GetWindowDisplayIndex(w), panel_w, panel_h))
                wins.append(w)
                renderers.append(r)
            dual = True
        except Exception:
            log("dual screen init failed, fallback to single:\n" + traceback.format_exc())
            for r in renderers:
                sdl2.SDL_DestroyRenderer(r)
            for w in wins:
                sdl2.SDL_DestroyWindow(w)
            wins, renderers = [], []
    if not dual:
        # 用 sdl2.ext 高层 API（PortMaster 同款）——底层窗口在部分屏上报 CRTC 错误
        win = sdl2.ext.Window("香蕉全能管理器", size=(640, 480),
                              flags=sdl2.SDL_WINDOW_FULLSCREEN)
        win.show()
        renderer = sdl2.ext.Renderer(win)

    cjk = CJK or LATIN
    latin = LATIN or CJK
    fs = (panel_w / 640.0) if dual else 1.0
    fbig = ttf.TTF_OpenFont(latin.encode(), int(34 * fs))
    fmed = ttf.TTF_OpenFont(cjk.encode(), int(22 * fs))
    fsmall = ttf.TTF_OpenFont(cjk.encode(), int(18 * fs))
    fclock = ttf.TTF_OpenFont(latin.encode(), int(62 * fs))
    # 中文品牌名「香蕉全能管理器」用中文字体单独开一号；英文仍是 Pixelify 34px
    fbrand = ttf.TTF_OpenFont(cjk.encode(), int(30 * fs))
    # 下屏署名 Power by acggxx：正体、比标题小一号（28px）
    facg = ttf.TTF_OpenFont(latin.encode(), int(28 * fs))
    if not fbig or not fmed or not fsmall or not fclock or not facg or not fbrand:
        log("font open failed: cjk=%r latin=%r err=%s" % (CJK, LATIN, sdl2.SDL_GetError()))
        return 1

    # 关键：必须打开手柄设备，否则 SDL 只枚举不收事件，JOYBUTTONDOWN 永远不来
    joy = sdl2.SDL_JoystickOpen(0)
    if joy:
        sdl2.SDL_JoystickEventState(sdl2.SDL_ENABLE)
        log("joystick opened: %s buttons=%d" % (
            sdl2.SDL_JoystickName(joy), sdl2.SDL_JoystickNumButtons(joy)))
    else:
        log("joystick open failed: %s" % sdl2.SDL_GetError())
    log("menu started (cjk=%r driver=%s/%s dual=%s displays=%d panel=%dx%d scale=%.2f)" % (
        CJK, os.environ.get("SDL_VIDEODRIVER"), os.environ.get("SDL_KMSDRM_FIRST"),
        dual, ndisp, panel_w, panel_h, fs))

    event = sdl2.SDL_Event()
    top_wid = sdl2.SDL_GetWindowID(wins[0]) if dual else sdl2.SDL_GetWindowID(win.window)
    bottom_wid = sdl2.SDL_GetWindowID(wins[1]) if dual else 0
    view_w, view_h = (panel_w, panel_h) if dual else (640, 480)

    PAL = dict(
        BG=(30, 34, 51), GRID=(37, 42, 64), CARD=(36, 40, 59), PANEL=(26, 30, 46),
        PANEL2=(47, 53, 73), EDGE=(59, 66, 97), BORDER=(86, 95, 137), GOLD=(245, 197, 66),
        GOLD_D=(58, 46, 22), TEAL=(79, 214, 190), TEAL_D=(31, 77, 58),
        GREEN=(115, 218, 202), GREEN2=(158, 206, 106), BLUE=(122, 162, 247),
        RED=(247, 118, 142), ORANGE=(255, 205, 110),
        BODY=(192, 202, 245), GRAY=(154, 165, 206), DIM=(120, 124, 153), INK=(26, 27, 38),
    )

    # ---- 状态（main 内闭包共享） ----
    state_on = running()
    _st0 = None
    if _awake is not None:
        try:
            _st0 = _awake.get_state()
        except Exception:
            _st0 = None
    if isinstance(_st0, dict):
        awake_on = bool(_st0.get("on"))
        awake_limit = _st0.get("limit") if _st0.get("limit") in (600, 1200, 1800, 0) else AW_DEFAULT
        awake_until = float(_st0.get("until") or 0.0) if awake_on else 0.0
    else:
        awake_on = nosleep_on()
        awake_limit = AW_DEFAULT
        awake_until = (time.time() + awake_limit) if awake_on else 0.0
    awake_touch_ts = 0.0
    awake_sel = 0                # 弹窗里当前高亮的倒计时选项下标（方向键移动）
    modal = None                 # None | "awake_on"
    cancel_arm_until = 0.0
    toast_text = ""
    toast_until = 0.0
    hud = {}
    hud_active = None            # 最近一次真实传输状态（文件间隙 / 轮询偶发失败时续显，避免闪回时钟）
    hud_active_ts = 0.0
    hud_hold_until = 0.0         # 用户点了取消后不再续显旧进度
    HUD_HOLD = 2.0
    done_key = None
    addrs_cache = []
    addrs_ts = 0.0
    batt = {"ok": False}
    batt_ts = 0.0

    def set_toast(txt, secs=3.5):
        nonlocal toast_text, toast_until
        toast_text = txt
        toast_until = time.time() + secs

    def awake_label(lim=None):
        lim = awake_limit if lim is None else lim
        for sec, lab in AW_LIMITS:
            if sec == lim:
                return lab
        return "10 分钟"

    def awake_index(lim):
        for i, (sec, _lab) in enumerate(AW_LIMITS):
            if sec == lim:
                return i
        return 0

    def sync_awake(st):
        """把共享状态同步到菜单本地变量，返回 (was_on, now_on)。"""
        nonlocal awake_on, awake_limit, awake_until, awake_sel
        if not isinstance(st, dict):
            return awake_on, awake_on
        was = awake_on
        awake_on = bool(st.get("on"))
        lim = st.get("limit")
        if lim in (600, 1200, 1800, 0):
            awake_limit = lim
        awake_sel = awake_index(awake_limit)
        awake_until = float(st.get("until") or 0.0) if awake_on else 0.0
        return was, awake_on

    def note_activity(now=None):
        nonlocal awake_until, awake_touch_ts
        if not awake_on or awake_limit <= 0:
            return
        t = time.time() if now is None else now
        awake_until = t + awake_limit
        if _awake is not None and t - awake_touch_ts >= 1.0:
            awake_touch_ts = t
            try:
                sync_awake(_awake.touch(NOSLEEP_OWNER))
            except Exception:
                pass

    def awake_chip_text(now):
        if awake_limit <= 0:
            # 只写中文字形：中文字体里没有 ∞（U+221E），画出来是一个乱码方框
            return "防休眠 开 不限时"
        return "防休眠 开 " + mmss(awake_until - now)

    def ensure_awake_file():
        """保持主机端防休眠：暂存本应用的 game.pid 并让 transfer.pid 指向活进程（合盖不断连）。"""
        if _awake is not None:
            _awake.acquire(NOSLEEP_OWNER)
            return
        pid = _server_pid() or os.getpid()
        cur = _read_pidfile()
        if cur and cur[0] == pid and cur[1]:
            return
        _write_nosleep(pid)

    def awake_off(reason):
        nonlocal awake_on
        was = awake_on
        if _awake is not None:
            try:
                sync_awake(_awake.set_state(False, by=NOSLEEP_OWNER, reason=reason))
            except Exception:
                awake_on = False
        else:
            awake_on = False
        _clear_nosleep()
        if not was:
            return
        if reason == "idle":
            set_toast("防休眠已关闭（%s无操作或传输）" % awake_label(), 4.0)
        elif reason == "service":
            set_toast("防休眠已关闭（服务已停止）", 3.5)
        else:
            set_toast("防休眠已关闭", 2.5)
        log("awake off: %s" % reason)

    def awake_set(on, limit=None, reason="manual"):
        nonlocal awake_on, awake_limit, awake_until
        if limit in (600, 1200, 1800, 0):
            awake_limit = limit
        if _awake is not None:
            try:
                sync_awake(_awake.set_state(on, limit=limit, by=NOSLEEP_OWNER,
                                           reason=None if on else reason))
            except Exception:
                awake_on = bool(on)
                awake_until = (time.time() + awake_limit) if (awake_on and awake_limit > 0) else 0.0
        else:
            awake_on = bool(on)
            awake_until = (time.time() + awake_limit) if (awake_on and awake_limit > 0) else 0.0
        if awake_on:
            ensure_awake_file()
        else:
            _clear_nosleep()

    def awake_toggle():
        nonlocal modal, awake_sel
        if awake_on:
            awake_off("manual")
            modal = None
            return
        awake_set(True, limit=awake_limit)
        awake_sel = awake_index(awake_limit)
        modal = "awake_on"           # 打开时在下屏弹窗提醒（方向键选倒计时 / A 确定 / B 取消 / Y 关闭）
        log("awake on limit=%s pidfile=%r" % (awake_limit, _read_pidfile()))

    def choose_awake_limit(lim):
        if lim not in (600, 1200, 1800, 0):
            return
        awake_set(True, limit=lim)
        log("awake limit=%s" % lim)

    def modal_step(step, now=None):
        """弹窗内方向键：循环切换倒计时选项，切换即生效。"""
        nonlocal awake_sel
        if not modal:
            return
        awake_sel = (awake_sel + step) % len(AW_LIMITS)
        choose_awake_limit(AW_LIMITS[awake_sel][0])
        note_activity(now)

    def modal_close(now=None, off=False):
        """关闭弹窗；off=True 时同时关闭防休眠（两端联动）。"""
        nonlocal modal
        if now is not None:
            note_activity(now)
        if off and awake_on:
            awake_off("manual")
        modal = None

    def refresh_hud(now):
        nonlocal hud, done_key, hud_active, hud_active_ts, hud_hold_until
        h = fetch_hud()
        if h is None:
            return False             # 服务忙 / 超时：保留上一帧，绝不把传输卡片闪成时钟
        hud = h
        hs = hud.get("state", "idle")
        if hs in ("run", "paused"):
            hud_active = dict(hud)
            hud_active_ts = now
            if now < hud_hold_until:  # 新的传输已经开始，取消后的抑制失效
                hud_hold_until = 0.0
        if awake_on and hs == "run":
            note_activity(now)       # 传输中算有操作，跟网页分片进度续期一致
        done = hud.get("done")
        if done:
            k = (done.get("name"), done.get("size"))
            if k != done_key:
                done_key = k
                note_activity(now)
        else:
            done_key = None
        return True

    def hud_view(now):
        """下屏该画什么：("xfer", 状态) / ("done", 完成信息) / ("clock", None)。
        文件间隙或服务端短暂空闲时保留最近的传输卡片一小会儿，避免闪回时钟；
        真正的完成提示（done）永远优先。"""
        h = hud if isinstance(hud, dict) else {}
        hs = h.get("state", "idle")
        if hs in ("run", "paused"):
            return "xfer", h
        done = h.get("done")
        if done and done.get("age", 99) < 5.0:
            return "done", done
        if (hud_active is not None and now >= hud_hold_until
                and now - hud_active_ts <= HUD_HOLD):
            return "xfer", hud_active
        return "clock", None

    def perform_hud(act):
        nonlocal cancel_arm_until, hud_active, hud_hold_until
        _vm, _vh = hud_view(time.time())
        _h = _vh if _vm == "xfer" else (hud if isinstance(hud, dict) else {})
        local_now = _h.get("kind") == "local"
        local_move = _h.get("op") == "move"
        res = post_hud_cmd(act)
        if not res or not res.get("ok"):
            reason = (res or {}).get("reason", "")
            if reason == "idle":
                msg = "当前没有传输任务"
            elif reason == "no_browser":
                msg = "浏览器已断开：请在手机 / 电脑上重新打开页面并选文件继续"
            elif reason == "paused":
                msg = "传输已经是暂停状态"
            elif reason == "running":
                msg = "传输正在进行中"
            else:
                msg = "操作没有生效，请查看 menu.log"
            set_toast(msg, 4.0)
        else:
            if act == "cancel":
                hud_hold_until = time.time() + 60.0
                hud_active = None
            if local_now:
                what = "移动" if local_move else "复制"
                if act == "pause":
                    set_toast("已暂停机内%s · 进度保留" % what)
                elif act == "resume":
                    set_toast("已继续机内%s" % what)
                elif act == "cancel":
                    set_toast("已取消机内%s，半成品已清理" % what)
            elif act == "pause":
                set_toast("已暂停传输（断点已保存）")
            elif act == "resume":
                set_toast("已继续传输")
            elif act == "cancel":
                set_toast("已取消传输，断点缓存已清理")
        cancel_arm_until = 0.0
        refresh_hud(time.time())
        log("hud cmd %s -> %r" % (act, res))

    # ---- SDL 绘制工具：逻辑 640×480，按面板尺寸缩放 ----
    def _tools(r, logical, k=1.0):
        sdl2.SDL_RenderSetLogicalSize(r, logical[0], logical[1])
        sdl2.SDL_SetRenderDrawBlendMode(r, sdl2.SDL_BLENDMODE_BLEND)

        def px(v):
            return int(round(v * k))

        def rect(x, y, w, h, col, a=255):
            sdl2.SDL_SetRenderDrawColor(r, col[0], col[1], col[2], a)
            sdl2.SDL_RenderFillRect(r, sdl2.SDL_Rect(px(x), px(y), px(w), px(h)))

        def box(x, y, w, h, fill, border, bw=2):
            rect(x, y, w, h, border)
            rect(x + bw, y + bw, w - 2 * bw, h - 2 * bw, fill)

        def tw(font, s_txt):
            w = ctypes.c_int(0)
            h = ctypes.c_int(0)
            try:
                ttf.TTF_SizeUTF8(font, s_txt.encode("utf-8"), ctypes.byref(w), ctypes.byref(h))
            except Exception:
                return 0, 0
            return w.value, h.value

        def fit(font, s_txt, max_w):
            s_txt = "" if s_txt is None else str(s_txt)
            if tw(font, s_txt)[0] <= px(max_w):
                return s_txt
            out = s_txt
            while len(out) > 1 and tw(font, out + "…")[0] > px(max_w):
                out = out[:-1]
            return out + "…"

        def text(font, s_txt, x, y, col, center=False, right=False):
            surf = ttf.TTF_RenderUTF8_Blended(font, str(s_txt).encode("utf-8"),
                                              sdl2.SDL_Color(col[0], col[1], col[2], 255))
            if not surf:
                return 0
            tex = sdl2.SDL_CreateTextureFromSurface(r, surf)
            w, h = surf.contents.w, surf.contents.h
            if tex:
                dx = px(x) - w // 2 if center else (px(x) - w if right else px(x))
                sdl2.SDL_RenderCopy(r, tex, None, sdl2.SDL_Rect(dx, px(y), w, h))
                sdl2.SDL_DestroyTexture(tex)
            sdl2.SDL_FreeSurface(surf)
            return h

        return rect, box, text, fit, tw

    def _bg(rect, box):
        P = PAL
        rect(0, 0, 640, 480, P["BG"])
        for gy in range(0, 480, 16):
            rect(0, gy, 640, 1, P["GRID"])
        for gx in range(0, 640, 16):
            rect(gx, 0, 1, 480, P["GRID"])
        box(24, 20, 592, 440, P["CARD"], P["BORDER"], 2)

    def _battery_pill(rect, box, text, info):
        """上屏右上角电量胶囊：电池图标（按百分比填充）+ 百分比；
        充电时电池里叠一枚金色闪电并整块变绿，充满绿色，放电且 ≤15% 红色。"""
        P = PAL
        pct = max(0, min(100, int(info.get("pct", 0))))
        charging = bool(info.get("charging"))
        full = bool(info.get("full"))
        low = bool(info.get("low"))
        col = P["GREEN"] if (charging or full) else (P["RED"] if low else P["BODY"])
        x, y, w, h = 488, 49, 96, 34
        box(x, y, w, h, P["PANEL"], col if (charging or full or low) else P["EDGE"], 1)
        bx, by = x + 9, y + 9
        rect(bx, by, 28, 16, col)               # 电池外框
        rect(bx + 2, by + 2, 24, 12, P["PANEL"])
        rect(bx + 28, by + 4, 4, 8, col)        # 正极凸点
        fw = int(round(24 * pct / 100.0))
        if fw > 0:
            rect(bx + 2, by + 2, fw, 12, col)
        if charging:                            # 电池图标里的金色闪电
            for dy_, dx_, bw_ in ((2, 16, 3), (3, 15, 3), (4, 14, 3), (5, 13, 3),
                                  (6, 11, 8), (7, 15, 3), (8, 14, 3), (9, 13, 3),
                                  (10, 12, 3), (11, 11, 3), (12, 10, 3)):
                rect(bx + dx_, by + dy_, bw_, 1, P["GOLD"])
        text(fsmall, "%d%%" % pct, bx + 40, y + 7, col)

    def _head(rect, box, text, right_txt, batt=None, brand=None, brand_font=None):
        P = PAL
        box(44, 40, 552, 52, P["PANEL"], P["EDGE"], 2)
        text(brand_font or fbig, brand or "香蕉全能管理器",
             64, 46 if brand_font is fbrand else (48 if brand_font is facg else 44), P["GOLD"])
        if batt and batt.get("ok"):
            _battery_pill(rect, box, text, batt)
        else:
            text(fsmall, right_txt, 576, 56, P["GRAY"], right=True)

    def _chips(rect, box, text, now):
        """下屏底部状态条：服务运行状态 + 防休眠倒计时（样式与上屏状态块一致）。"""
        P = PAL
        box(44, 360, 300, 48, P["PANEL"], P["EDGE"], 2)
        if state_on:
            box(58, 370, 132, 30, P["TEAL_D"], P["TEAL"], 2)
            text(fsmall, "● 运行中", 124, 376, P["GREEN"], center=True)
        else:
            box(58, 370, 132, 30, (51, 56, 77), P["BORDER"], 2)
            text(fsmall, "○ 未运行", 124, 376, (169, 177, 214), center=True)
        text(fsmall, "HTTP %d" % HTTP_PORT, 206, 376, P["BODY"])
        if awake_on:
            # 下屏只显示开关状态（倒计时只在上屏显示）
            box(356, 360, 240, 48, P["GOLD_D"], P["GOLD"], 2)
            text(fsmall, "防休眠 开 · 点此设置", 476, 376, P["GOLD"], center=True)
        else:
            box(356, 360, 240, 48, (40, 44, 62), P["EDGE"], 2)
            text(fsmall, "防休眠 关 · 点此设置", 476, 376, P["DIM"], center=True)

    def _toast_bottom(rect, box, text, fit, now):
        P = PAL
        if toast_text and now < toast_until:
            box(44, 418, 552, 28, P["PANEL2"], P["BLUE"], 1)
            text(fsmall, fit(fsmall, toast_text, 524), 320, 422, P["ORANGE"], center=True)

    def _modal(T_):
        rect, box, text, fit, tw = T_
        P = PAL
        rect(0, 0, 640, 480, (8, 10, 18), 182)
        box(64, 66, 512, 348, P["CARD"], P["GOLD"], 3)
        box(80, 82, 480, 44, P["GOLD_D"], P["GOLD"], 2)
        text(fmed, "防休眠已开启" if awake_on else "防休眠", 320, 90, P["GOLD"], center=True)
        text(fsmall, fit(fsmall, "掌机不会因空闲休眠或合盖断开连接", 460),
             320, 142, P["BODY"], center=True)
        text(fsmall, fit(fsmall, "方向键选择倒计时 · A 确定 · B 取消 · Y 关闭", 480),
             320, 170, P["GRAY"], center=True)
        for i, (sec, lab) in enumerate(AW_LIMITS):
            bx = 94 + i * 115
            sel = (awake_sel == i)
            box(bx, 192, 106, 46, P["GOLD"] if sel else P["PANEL2"],
                P["GOLD"] if sel else P["BORDER"], 2)
            text(fsmall, lab, bx + 53, 201, P["INK"] if sel else P["BODY"], center=True)
        if awake_on:
            if awake_limit <= 0:
                cur = "当前：不限时，需要手动关闭"
            else:
                cur = "当前：%s无操作或传输后自动关闭" % awake_label()
        else:
            cur = "当前：未开启"
        text(fsmall, fit(fsmall, cur, 460), 320, 254, P["GOLD"], center=True)
        if awake_on:
            text(fsmall, fit(fsmall, "点选项立即生效；「关闭防休眠」会同时关闭掌机与网页端", 480),
                 320, 280, P["GRAY"], center=True)
            box(110, 312, 200, 48, P["PANEL2"], P["RED"], 2)
            text(fmed, "关闭防休眠", 210, 322, P["RED"], center=True)
            box(330, 312, 200, 48, P["GOLD"], P["GOLD"], 2)
            text(fmed, "确定", 430, 322, P["INK"], center=True)
        else:
            text(fsmall, fit(fsmall, "选择倒计时后自动开启，与网页端联动", 470),
                 320, 280, P["GRAY"], center=True)
            box(200, 312, 240, 48, P["GOLD"], P["GOLD"], 2)
            text(fmed, "确定", 320, 322, P["INK"], center=True)

    # ---- 上屏：状态 / 地址 / 二维码 / 按钮 ----
    def _draw_top(T_, addrs, now):
        rect, box, text, fit, tw = T_
        P = PAL
        _bg(rect, box)
        _head(rect, box, text, "无线文件传输", batt,
              "香蕉全能管理器", fbrand or fbig)
        # 版本号：标题右侧小字，落在标题与电量胶囊之间的空隙，不与两者重叠
        text(fsmall, "v" + VERSION, 412, 58, P["GRAY"])

        # 服务状态 + 防休眠
        box(44, 102, 356, 50, P["PANEL"], P["TEAL"] if state_on else P["EDGE"], 2)
        if state_on:
            box(58, 112, 132, 30, P["TEAL_D"], P["TEAL"], 2)
            text(fsmall, "● 运行中", 124, 118, P["GREEN"], center=True)
        else:
            box(58, 112, 132, 30, (51, 56, 77), P["BORDER"], 2)
            text(fsmall, "○ 未运行", 124, 118, (169, 177, 214), center=True)
        text(fsmall, fit(fsmall, ("端口 %d / %d" % (HTTP_PORT, HTTPS_PORT) if https_on()
                                  else "端口 %d" % HTTP_PORT), 190), 202, 118, P["BODY"])
        if awake_on:
            box(412, 102, 184, 50, P["GOLD_D"], P["GOLD"], 2)
            text(fsmall, fit(fsmall, awake_chip_text(now), 168), 504, 118, P["GOLD"], center=True)
        else:
            box(412, 102, 184, 50, (40, 44, 62), P["EDGE"], 2)
            text(fsmall, "防休眠 关", 504, 118, P["DIM"], center=True)

        # 地址 + 二维码
        box(44, 160, 552, 176, P["PANEL"], P["EDGE"], 1)
        text(fsmall, "电脑或手机浏览器打开（右侧可扫码）：",
             64, 168, P["GRAY"])
        ay = 190
        if addrs:
            has_https = https_on()
            for ip in addrs[:2]:
                text(fmed, "http://%s:%d/" % (ip, HTTP_PORT), 66, ay, P["GREEN2"])
                ay += 26
                if has_https:
                    text(fsmall, "https://%s:%d/" % (ip, HTTPS_PORT), 66, ay, (250, 245, 200))
                    ay += 24
            qm = _qr_matrix("http://%s:%d/" % (addrs[0], HTTP_PORT))
            qsz = len(qm)
            cell = 5
            qx, qy = 454, 178
            rect(qx - 6, qy - 6, qsz * cell + 12, qsz * cell + 12, (255, 255, 255))
            for rr in range(qsz):
                for cc in range(qsz):
                    if qm[rr][cc]:
                        rect(qx + cc * cell, qy + rr * cell, cell, cell, P["INK"])
            text(fsmall, "手机扫码直达",
                 qx + (qsz * cell) // 2, qy + qsz * cell + 8, P["DIM"], center=True)
        else:
            text(fmed, "未检测到局域网连接", 68, 206, P["RED"])

        # 提示行：有传输时显示进度摘要（单屏掌机也能看到）
        _vm, _vh = hud_view(now)
        hd = _vh if _vm == "xfer" else None
        if hd:
            nm = fit(fsmall, hd.get("name", ""), 186)
            if hd.get("kind") == "local":
                verb = "移动" if hd.get("op") == "move" else "复制"
                hint = "机内%s：%s %d%% · 下屏可控制" % (
                    verb, nm, int(round(float(hd.get("pct", 0)))))
            else:
                hint = "传输：%s %d%% · 下屏触摸可控制" % (
                    nm, int(round(float(hd.get("tpct", hd.get("pct", 0))))))
        elif dual:
            hint = "下屏 HUD：空闲显示时钟，传输时显示实时进度"
        else:
            hint = "无需账号密码 · 传大文件按 Y 开启防休眠"
        text(fsmall, fit(fsmall, hint, 524), 64, 338, P["DIM"])

        # toast（双屏时只在下方触摸屏显示，上屏不重复；单屏仍显示在这里）
        if toast_text and now < toast_until and not dual:
            box(44, 364, 552, 30, P["PANEL2"], P["BLUE"], 1)
            text(fsmall, fit(fsmall, toast_text, 524), 320, 368, P["ORANGE"], center=True)

        # 按钮
        box(44, 400, 176, 48, P["GOLD"], P["GOLD"], 2)
        text(fsmall, "[A] " + ("停止服务" if state_on else "启动服务"),
             132, 412, P["INK"], center=True)
        box(232, 400, 176, 48, P["PANEL2"], P["GOLD"] if awake_on else P["GREEN"], 2)
        text(fsmall, "[Y] " + ("关防休眠" if awake_on else "开防休眠"),
             320, 412, P["GOLD"] if awake_on else P["GREEN"], center=True)
        box(420, 400, 176, 48, P["PANEL2"], P["BLUE"], 2)
        text(fsmall, "[B] " + "退出菜单", 508, 412, (224, 230, 255), center=True)

    # ---- 下屏 HUD：空闲时钟 / 实时传输 / 传输完成 ----
    def _clock_card(rect, box, text, fit, tw, now):
        P = PAL
        box(44, 104, 552, 240, P["PANEL"], P["EDGE"], 2)
        text(fsmall, "待机 · 等待传输", 320, 118, P["GRAY"], center=True)
        tm = time.localtime(now)
        text(fclock, time.strftime("%H:%M:%S", tm), 320, 150, P["GOLD"], center=True)
        text(fmed, date_text(tm), 320, 236, P["BODY"], center=True)
        text(fsmall, fit(fsmall, "手机 / 电脑浏览器上传时，这里实时显示进度", 480),
             320, 290, P["DIM"], center=True)

    def _done_card(rect, box, text, fit, tw, done):
        P = PAL
        box(44, 104, 552, 240, P["PANEL"], P["TEAL"], 2)
        text(fmed, "传输完成", 320, 124, P["GREEN"], center=True)
        text(fmed, fit(fmed, done.get("name", ""), 480), 320, 176, P["BODY"], center=True)
        text(fbig, fmt_size(done.get("size", 0)), 320, 222, P["GREEN2"], center=True)
        text(fsmall, "稍后回到时钟", 320, 292, P["DIM"], center=True)

    def _xfer_card(rect, box, text, fit, tw, h, now):
        P = PAL
        run = h.get("state") == "run"
        local = h.get("kind") == "local"
        op_move = h.get("op") == "move"
        pct = max(0.0, min(100.0, float(h.get("pct", 0.0))))
        # 百分比按整批 / 总文件夹大小（tpct，上传时由服务端给），进度条仍按当前文件（pct）
        tpct = max(0.0, min(100.0, float(h.get("tpct", pct))))
        accent = P["TEAL"] if run else P["GOLD"]
        # 状态标题 + 百分比
        box(44, 104, 552, 52, P["PANEL"], accent, 2)
        if local:
            if run:
                head = "● 正在移动" if op_move else "● 正在复制"
            else:
                head = "● 已暂停移动" if op_move else "● 已暂停复制"
        else:
            head = "● 正在传输" if run else "● 已暂停"
        text(fmed, head, 64, 116, accent)
        text(fbig, "%d%%" % int(round(tpct)), 576, 111, accent, right=True)
        # 进度条
        box(64, 164, 512, 16, (26, 30, 46), P["EDGE"], 1)
        fw = int(round(510.0 * pct / 100.0))
        if fw > 0:
            rect(65, 165, fw, 14, P["GREEN"] if run else P["GOLD"])
        # 文件名（机内复制 / 移动：当前正在传输的文件；上传：目标目录 + 文件名）
        if local:
            name = h.get("file") or h.get("name") or "?"
        else:
            name = ((h.get("dir", "") + "/") if h.get("dir") else "") + (h.get("name", "") or "?")
        text(fmed, fit(fmed, name, 512), 64, 190, P["BODY"])
        # 大小 / 速度 / 剩余时间
        if local:
            size_l = ("已移动 %s / %s" if op_move
                      else "已复制 %s / %s") % (
                fmt_size(h.get("have", 0)), fmt_size(h.get("size", 0)))
        else:
            size_l = "已传 %s / %s" % (
                fmt_size(h.get("have", 0)), fmt_size(h.get("size", 0)))
        text(fsmall, size_l, 64, 220, P["GRAY"])
        if run:
            spd = float(h.get("speed", 0) or 0)
            if spd > 512:
                right = fmt_size(spd) + "/s"
                if h.get("eta") is not None:
                    right += " · " + ("剩余约 %s" % eta_text(h.get("eta")))
            else:
                right = "测速中…"
        elif local:
            right = "已暂停 · 进度保留"
        else:
            right = "断点已保存"
        text(fsmall, right, 576, 220, P["TEAL"] if run else P["GOLD"], right=True)
        # 说明：机内复制/移动显示第几项 / 控制提示，上传则显示浏览器连接状态
        if local:
            bi, bt = int(h.get("batch_i") or 0), int(h.get("batch_total") or 0)
            verb = "移动" if op_move else "复制"
            if not run:
                hint = "掌机内%s已暂停 · 触摸「继续」接着搬" % verb
            elif bt > 1 and 0 < bi <= bt:
                hint = "掌机内%s第 %d / %d 项 · 触摸可暂停 / 取消" % (verb, bi, bt)
            else:
                hint = "掌机内%s中 · 触摸可暂停 / 取消" % verb
        elif run:
            n = int(h.get("runs", 1) or 1)
            hint = ("共 %d 个传输任务" % n) if n > 1 else \
                "触摸按钮：暂停传输 / 取消传输"
        elif h.get("browser"):
            hint = "触摸「继续传输」从断点接着传"
        else:
            hint = "浏览器已断开 · 需在手机 / 电脑上重新选择文件"
        text(fsmall, fit(fsmall, hint, 512), 64, 246, P["DIM"])
        # 两个大触摸按钮：上传与机内复制 / 移动都能暂停 / 继续 / 取消
        if run:
            box(44, 282, 268, 58, P["PANEL2"], P["GOLD"], 2)
            text(fmed, "暂停", 178, 296, P["GOLD"], center=True)
        else:
            box(44, 282, 268, 58, P["TEAL_D"], P["GREEN"], 2)
            text(fmed, "继续", 178, 296, P["GREEN"], center=True)
        cancel_lbl = ("取消移动" if op_move else "取消复制") \
            if local else "取消传输"
        if now < cancel_arm_until:
            box(328, 282, 268, 58, P["RED"], P["RED"], 2)
            text(fmed, "确认取消？", 462, 296, P["INK"], center=True)
        else:
            box(328, 282, 268, 58, P["PANEL2"], P["RED"], 2)
            text(fmed, cancel_lbl, 462, 296, P["RED"], center=True)

    def _draw_bottom(T_, now):
        rect, box, text, fit, tw = T_
        P = PAL
        _bg(rect, box)
        _head(rect, box, text, "传输监控 HUD", None,
              "Power by acggxx", facg)
        vm, vh = hud_view(now)
        if vm == "xfer":
            _xfer_card(rect, box, text, fit, tw, vh, now)
        elif vm == "done":
            _done_card(rect, box, text, fit, tw, vh)
        else:
            _clock_card(rect, box, text, fit, tw, now)
        _chips(rect, box, text, now)
        _toast_bottom(rect, box, text, fit, now)

    def draw_all():
        now = time.time()
        if dual:
            rt = _tools(renderers[0], (panel_w, panel_h), fs)
            _draw_top(rt, addrs_cache, now)
            sdl2.SDL_RenderPresent(renderers[0])
            rb = _tools(renderers[1], (panel_w, panel_h), fs)
            _draw_bottom(rb, now)
            if modal:                 # 弹窗画在下屏（触摸屏），上屏保持状态显示
                _modal(rb)
            sdl2.SDL_RenderPresent(renderers[1])
        else:
            rs = _tools(renderer.renderer, (640, 480), 1.0)
            _draw_top(rs, addrs_cache, now)
            if modal:
                _modal(rs)
            renderer.present()

    # ---- 操作 ----
    def toggle_service():
        nonlocal state_on, hud, hud_active, hud_active_ts, done_key
        on = running()
        set_toast("正在" + ("停止" if on else "启动")
                  + " 服务…", 20.0)
        draw_all()                       # 先把提示画出来，别让界面像卡住
        control(not on)
        now_on = running()
        state_on = now_on
        if now_on == on:
            set_toast("操作没生效，请查看 menu.log", 3.5)
        else:
            set_toast("服务已" + ("启动" if now_on else "停止"), 3.0)
            if not now_on:
                hud = {}
                hud_active = None
                hud_active_ts = 0.0
                done_key = None
            if awake_on:
                if now_on:
                    ensure_awake_file()
                else:
                    awake_off("service")
        log("toggle: running %s -> %s" % (on, now_on))

    def handle_tap(wid, lx, ly, now):
        """触摸/鼠标点击：按窗口和逻辑坐标（640×480）分发。"""
        nonlocal modal, awake_sel, cancel_arm_until, done
        if modal and wid == (bottom_wid if dual else top_wid):   # 弹窗在下屏（单屏时为唯一屏）
            if 192 <= ly <= 238:
                for i, (sec, _lab) in enumerate(AW_LIMITS):
                    bx = 94 + i * 115
                    if bx <= lx <= bx + 106:
                        awake_sel = i
                        choose_awake_limit(sec)
                        note_activity(now)
                        break
                return
            if awake_on:
                if 110 <= lx <= 310 and 312 <= ly <= 360:
                    awake_off("manual")
                    modal = None
                    note_activity(now)
                elif 330 <= lx <= 530 and 312 <= ly <= 360:
                    modal = None
                    note_activity(now)
            elif 200 <= lx <= 440 and 312 <= ly <= 360:
                modal = None
                note_activity(now)
            return
        note_activity(now)
        if dual and wid == bottom_wid:
            if 356 <= lx <= 596 and 360 <= ly <= 408:      # 下屏防休眠条可点击：打开 / 调整弹窗
                if awake_on:
                    awake_sel = awake_index(awake_limit)
                    modal = "awake_on"
                else:
                    awake_toggle()
                return
            vm, vh = hud_view(now)
            hs = vh.get("state", "idle") if vm == "xfer" else "idle"
            if vm == "xfer" and hs in ("run", "paused") and 282 <= ly <= 340:
                if 44 <= lx <= 312:
                    if hs == "paused":
                        perform_hud("resume")
                    else:
                        perform_hud("pause")
                    cancel_arm_until = 0.0
                elif 328 <= lx <= 596:
                    if now < cancel_arm_until:
                        perform_hud("cancel")
                    else:
                        cancel_arm_until = now + 4.0
                        set_toast("再点一次「取消传输」确认", 3.5)
            return
        if (dual and wid == top_wid) or (not dual and wid == top_wid):
            if 400 <= ly <= 448:
                if 44 <= lx <= 220:
                    toggle_service()
                elif 232 <= lx <= 408:
                    awake_toggle()
                elif 420 <= lx <= 596:
                    done = True

    def dismiss_or_act_key(action, now):
        """键盘/手柄按键（弹窗未打开时）：执行 A/Y/B。"""
        nonlocal done
        note_activity(now)
        if action == "A":
            toggle_service()
        elif action == "Y":
            awake_toggle()
        elif action == "B":
            done = True

    # 方向键：直接读 retrogame_joypad 的 evdev 事件（SDL 下方向键编号不稳定）
    evfd = None
    evbuf = b""
    EV_SIZE = struct.calcsize("llHHi")
    try:
        ep = _joy_evdev_path()
        if ep:
            evfd = os.open(ep, os.O_RDONLY | os.O_NONBLOCK)
            log("evdev dpad: %s" % ep)
    except OSError:
        evfd = None

    done = False
    last_poll = 0.0
    last_sig = None
    last_draw = 0.0
    last_ensure = 0.0
    reap_ts = 0.0

    # 每次打开掌机端菜单都默认开启服务：没在跑就自动拉起（不用先按 A）
    if not state_on:
        log("打开菜单自动开服务：服务未运行，正在拉起…")
        set_toast("正在启动服务…", 20.0)
        draw_all()
        control(True)
        state_on = running()
        if state_on:
            set_toast("服务已启动", 3.0)
            if awake_on:
                ensure_awake_file()
        else:
            set_toast("服务启动失败，请看 menu.log", 5.0)
        log("打开菜单自动开服务：running=%s" % state_on)

    try:
        while not done:
            now = time.time()
            while sdl2.SDL_PollEvent(event):
                et = event.type
                now = time.time()
                if et == sdl2.SDL_QUIT:
                    done = True
                elif et == sdl2.SDL_JOYBUTTONDOWN:
                    b = event.jbutton.button
                    log("joy button %d" % b)
                    if modal:
                        if b == BTN_A:
                            modal_close(now)              # 确定
                        elif b == BTN_B:
                            modal_close(now)              # 取消（选项已即时生效）
                        elif b == BTN_Y:
                            modal_close(now, off=True)    # 关闭防休眠
                        else:
                            note_activity(now)
                    elif b == BTN_A:
                        dismiss_or_act_key("A", now)
                    elif b == BTN_Y:
                        dismiss_or_act_key("Y", now)
                    elif b == BTN_B:
                        dismiss_or_act_key("B", now)
                    else:
                        note_activity(now)
                elif et == getattr(sdl2, "SDL_JOYHATMOTION", -1):
                    hv = event.jhat.value
                    if modal:
                        if hv & sdl2.SDL_HAT_LEFT or hv & sdl2.SDL_HAT_UP:
                            modal_step(-1, now)
                        elif hv & sdl2.SDL_HAT_RIGHT or hv & sdl2.SDL_HAT_DOWN:
                            modal_step(1, now)
                    else:
                        note_activity(now)
                elif et == sdl2.SDL_KEYDOWN:
                    k = event.key.keysym.sym
                    if modal:
                        if k in (sdl2.SDLK_LEFT, sdl2.SDLK_UP):
                            modal_step(-1, now)
                        elif k in (sdl2.SDLK_RIGHT, sdl2.SDLK_DOWN):
                            modal_step(1, now)
                        elif k in (sdl2.SDLK_RETURN, sdl2.SDLK_SPACE):
                            modal_close(now)
                        elif k == sdl2.SDLK_ESCAPE:
                            modal_close(now)
                        elif k == sdl2.SDLK_y:
                            modal_close(now, off=True)
                        else:
                            note_activity(now)
                    elif k in (sdl2.SDLK_RETURN, sdl2.SDLK_SPACE):
                        dismiss_or_act_key("A", now)
                    elif k == sdl2.SDLK_y:
                        dismiss_or_act_key("Y", now)
                    elif k == sdl2.SDLK_ESCAPE:
                        dismiss_or_act_key("B", now)
                    else:
                        note_activity(now)
                elif et == sdl2.SDL_MOUSEBUTTONDOWN and event.button.button == 1:
                    # 触摸屏（下屏）按下会被 SDL 同时派发成鼠标按键事件，坐标是窗口像素
                    lx = int(event.button.x * 640.0 / (view_w or 640))
                    ly = int(event.button.y * 480.0 / (view_h or 480))
                    lx = max(0, min(639, lx))
                    ly = max(0, min(479, ly))
                    handle_tap(event.button.windowID, lx, ly, now)
            # 读手柄方向键（evdev）：弹窗打开时左右/上下切换倒计时选项
            if evfd is not None:
                try:
                    chunk = os.read(evfd, EV_SIZE * 32)
                    if chunk:
                        evbuf += chunk
                        while len(evbuf) >= EV_SIZE:
                            raw, evbuf = evbuf[:EV_SIZE], evbuf[EV_SIZE:]
                            _s, _us, etyp, ecode, eval_ = struct.unpack("llHHi", raw)
                            if etyp == 1 and eval_ == 1:      # EV_KEY 按下
                                if ecode in (0x222, 0x220):   # BTN_DPAD_LEFT / UP
                                    if modal:
                                        modal_step(-1, now)
                                    else:
                                        note_activity(now)
                                elif ecode in (0x223, 0x221): # BTN_DPAD_RIGHT / DOWN
                                    if modal:
                                        modal_step(1, now)
                                    else:
                                        note_activity(now)
                except BlockingIOError:
                    pass
                except OSError:
                    evfd = None

            # 每 0.35 秒：查服务、拉 HUD、维护防休眠倒计时、刷新地址
            if now - last_poll >= 0.25:
                last_poll = now
                prev_on = state_on
                state_on = running()
                if state_on:
                    refresh_hud(now)
                elif refresh_hud(now):
                    state_on = True          # 端口探测偶发超时，HUD 接口能通说明服务还在
                elif prev_on and hud_active is not None and now - hud_active_ts < 1.0:
                    state_on = True          # 传输刚还在、两种探测都落空：再等一轮，别闪回时钟
                else:
                    hud = {}
                    hud_active = None
                    hud_active_ts = 0.0
                    done_key = None
                if now - addrs_ts > 5.0:
                    addrs_ts = now
                    addrs_cache = ips()
                if now - batt_ts > 5.0:
                    batt_ts = now
                    batt = battery_info()
                if _awake is not None and now - reap_ts > 5.0:
                    reap_ts = now
                    try:
                        _awake.reap()
                    except Exception:
                        pass
                if _awake is not None:
                    try:
                        st = _awake.get_state()
                    except Exception:
                        st = None
                    if isinstance(st, dict):
                        was_on = awake_on
                        sync_awake(st)
                        if was_on and not awake_on:
                            modal = None
                            rsn = st.get("reason") or "off"
                            by = st.get("by") or ""
                            if rsn == "idle":
                                set_toast("防休眠已关闭（%s无操作或传输）" % awake_label(), 4.0)
                            elif rsn == "service":
                                set_toast("防休眠已关闭（服务已停止）", 3.5)
                            elif by == "web":
                                set_toast("防休眠已关闭（网页端）", 3.5)
                            else:
                                set_toast("防休眠已关闭", 2.5)
                            log("awake off by shared state: reason=%s by=%s" % (rsn, by))
                        elif not was_on and awake_on:
                            set_toast("防休眠已开启（网页端，%s）" % awake_label(), 3.5)
                            log("awake on by shared state: by=%s" % (st.get("by") or ""))
                else:
                    if awake_on and awake_limit > 0 and now >= awake_until:
                        awake_off("idle")
                if awake_on and state_on and now - last_ensure > 5.0:
                    last_ensure = now
                    ensure_awake_file()

            # 只在画面内容变化时重画（时钟每秒、进度每 0.35 秒），外加 1 秒兜底
            hs = hud.get("state", "idle") if isinstance(hud, dict) else "idle"
            dn = hud.get("done") if isinstance(hud, dict) else None
            vm, _vh = hud_view(now)
            sig = (
                time.strftime("%H:%M:%S", time.localtime(now)),
                state_on, awake_on,
                awake_limit,
                (-1 if awake_limit <= 0 else int(awake_until - now)) if awake_on else -1,
                modal, hs, vm,
                (int(round(float(hud.get("pct", 0)))),
                 int(round(float(hud.get("tpct", hud.get("pct", 0))))),
                 int(hud.get("have", 0)),
                 int(float(hud.get("speed", 0)) // 65536), hud.get("name", ""),
                 bool(hud.get("browser")), hud.get("runs", 0),
                 hud.get("kind"), hud.get("op"), hud.get("dir"),
                 hud.get("batch_i"), hud.get("batch_total")) if hs in ("run", "paused") else None,
                (dn.get("name"), dn.get("size")) if dn else None,
                toast_text if now < toast_until else "",
                now < cancel_arm_until,
                tuple(addrs_cache),
                (batt.get("ok"), batt.get("pct"), batt.get("status")),
            )
            if sig != last_sig or now - last_draw > 1.0:
                last_sig = sig
                last_draw = now
                draw_all()
            sdl2.SDL_Delay(30)
    finally:
        if evfd is not None:
            try:
                os.close(evfd)
            except OSError:
                pass
        if _awake is not None:
            try:
                _awake.release(NOSLEEP_OWNER)
            except Exception:
                pass
        elif awake_on:
            _clear_nosleep()
        if awake_on:
            log("menu exit: sleep guard released")
        if joy:
            sdl2.SDL_JoystickClose(joy)
        for r in renderers:
            sdl2.SDL_DestroyRenderer(r)
        for w in wins:
            sdl2.SDL_DestroyWindow(w)
        if renderer is not None:
            sdl2.SDL_DestroyRenderer(renderer.renderer)
        if win is not None:
            sdl2.SDL_DestroyWindow(win.window)
        for f in (fbig, fmed, fsmall, fclock, fbrand, facg):
            if f:
                try:
                    ttf.TTF_CloseFont(f)
                except Exception:
                    pass
        ttf.TTF_Quit()
        sdl2.SDL_Quit()
        log("menu exited (dual=%s)" % dual)
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except SystemExit:
        raise
    except BaseException:
        # 菜单起不来（缺库、屏不对、字体没有、手柄异常……）都走这里：
        # 把真相写进日志，服务照样拉起来，用户至少还能用网页
        log("menu crashed:\n" + traceback.format_exc())
        start_server_direct()
        rc = 0
    sys.exit(rc)
