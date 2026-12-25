#!/usr/bin/env python3
"""掌机浏览器文件服务器（零依赖，只用 Python 标准库；纯中文独立版 1.0.26）。

Store 里的图标启动它（或在本目录 sh launch.sh / sh start.sh），同一 Wi-Fi 下手机或电脑
打开 http://<掌机IP>:8081/ 即可；上传按 4 MB 分片，关掉页面再从原位置续传。
https://<掌机IP>:8444/ 同时开着（首次启动会沿用 cert/ 随包自签证书或包内旧证书到
data/cert，本机有 openssl 时也可现生成）；浏览器提示证书不安全时点「高级 → 继续访问」。

功能：目录浏览 / 下载 / 上传（多选）/ 删除 / 重命名 / 新建文件夹；两个根
（卡1 /data、卡2 /run/sd2 插着才显示）；排序、多选后一次打包下载 / 复制 / 移动 / 删除；
游戏管理（21 平台 ROM 识别与封面匹配）、商店管理（在线安装 / 更新 / 卸载 BananaLinux 商店应用，并支持导入本地应用 / Ports 与本地 Ports 管理）。
"""
import os
import sys
import ssl
import io
import html
import json
import re
import signal
import struct
import threading
import time
import zlib
import traceback
import subprocess
import shutil
import socket
import mimetypes
import http.server
import urllib.parse
import tempfile
import zipfile
from http import HTTPStatus

try:                      # 游戏库（原型）：独立模块；文件缺失时不影响文件管理
    import library as _libpage
except Exception:         # pragma: no cover
    _libpage = None

try:                      # 商店管理：独立模块；文件缺失时不影响文件管理
    import store as _storepage
except Exception:         # pragma: no cover
    _storepage = None

try:                      # 主题管理（BananaThemes 主题库）：独立模块；文件缺失时不影响其他页面
    import themes as _themepage
except Exception:         # pragma: no cover
    _themepage = None

try:                      # 主机端防休眠（合盖不断连）：独立模块；缺失时退化为仅网页 Wake Lock
    import awake as _awake
except Exception:         # pragma: no cover
    _awake = None

try:                      # 素材刮削（封面 / 实体卡带 / 卡带标签）：独立模块
    import media as _mediapage
except Exception:         # pragma: no cover
    _mediapage = None


# ---------- 配置 ----------
def _env_port(name, default):
    """读取端口环境变量；非法值回退默认端口。"""
    try:
        v = int(os.environ.get(name, "") or default)
        return v if 0 < v < 65536 else default
    except ValueError:
        return default


# 纯中文分支（CFM）默认 8081 / 8444，与主线 BFM 的 8080 / 8443 错开，可同时运行。
HTTP_PORT = _env_port("CFM_HTTP_PORT", 8081)  # 明文端口：局域网内比 HTTPS 快 30%~40%
PORT = _env_port("CFM_HTTPS_PORT", 8444)
HTTPS_ON = False  # HTTPS 端口真正监听后置 True（没有 openssl / 没有证书时为 False）
# 证书、日志、pid 文件的位置。Store 的包把 CFM_DIR 指向 data/ 子目录（升级不动它），
# 直接解包运行的副本则和以前一样放在脚本旁边。
SELF_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("CFM_DIR") or SELF_DIR
CERT_DIR = os.path.join(STATE_DIR, "cert")
CERT = os.path.join(CERT_DIR, "cert.pem")
KEY = os.path.join(CERT_DIR, "key.pem")
# (key, 中文名, English name, path)
ROOTS = [
    ("card1", "卡1 /data", "Card 1 /data", "/data"),
    ("card2", "卡2 /run/sd2", "Card 2 /run/sd2", "/run/sd2"),
]
# 登录账号（留空则无认证，打开即用）
USER = ""
PASSWORD = ""
MAX_UPLOAD = 4 * 1024 * 1024 * 1024  # 4 GB
CHUNK_MAX = 16 * 1024 * 1024        # 单个分片上限（前端用 4MB）
CHUNK_READ = 256 * 1024             # 分片写盘时的读块大小
APP_VERSION = "1.0.26"              # 版本号：与 menu.py VERSION / README / 发布包一致

# ---------- 文本文件在线打开 / 编辑 / 保存（txt / md / 配置等） ----------
TEXT_EXTS = {
    ".txt", ".text", ".md", ".markdown", ".log", ".nfo", ".srt", ".ass", ".ssa",
    ".ini", ".conf", ".cfg", ".json", ".xml", ".yml", ".yaml", ".toml",
    ".properties", ".env", ".csv", ".tsv", ".lst", ".list", ".m3u", ".m3u8",
    ".sh", ".bash", ".bat", ".cmd", ".ps1", ".py", ".lua", ".js", ".mjs", ".ts",
    ".css", ".html", ".htm", ".c", ".h", ".cpp", ".hpp", ".java", ".kt", ".go",
    ".rs", ".sql", ".php", ".rb", ".dart", ".vue", ".desktop", ".service", ".rules",
}
TEXT_NAMES = {"readme", "license", "makefile", "dockerfile",
              ".gitignore", ".gitattributes", ".editorconfig"}
TEXT_MAX = 2 * 1024 * 1024       # 单个文本文件读取上限 2 MB
TEXT_SAVE_MAX = 4 * 1024 * 1024  # 单个文本文件保存上限 4 MB
TEXT_ENCODINGS = ("utf-8", "utf-8-sig", "gb18030", "utf-16", "latin-1")

ICON_BY_EXT = {
    ".md": "📝", ".markdown": "📝", ".txt": "📄", ".log": "📜", ".nfo": "📄",
    ".srt": "💬", ".ass": "💬",
    ".json": "⚙️", ".xml": "⚙️", ".yml": "⚙️", ".yaml": "⚙️", ".ini": "⚙️",
    ".conf": "⚙️", ".cfg": "⚙️", ".toml": "⚙️", ".properties": "⚙️", ".env": "⚙️",
    ".sh": "💻", ".py": "💻", ".js": "💻", ".lua": "💻", ".bat": "💻", ".cmd": "💻",
    ".css": "🎨", ".html": "🌐", ".htm": "🌐",
    ".gba": "🎮", ".gbc": "🎮", ".gb": "🎮", ".nds": "🎮", ".nes": "🎮", ".sfc": "🎮",
    ".snes": "🎮", ".n64": "🎮",
    ".zip": "📦", ".7z": "📦", ".rar": "📦", ".gz": "📦", ".tar": "📦",
    ".png": "🖼️", ".jpg": "🖼️", ".jpeg": "🖼️", ".webp": "🖼️", ".gif": "🖼️", ".bmp": "🖼️",
    ".mp3": "🎵", ".wav": "🎵", ".flac": "🎵", ".ogg": "🎵",
    ".mp4": "🎬", ".mkv": "🎬", ".avi": "🎬",
    ".apk": "📱", ".ttf": "🔤", ".otf": "🔤",
}


def is_text_name(name):
    """按扩展名 / 常见无扩展名判断能否当文本打开编辑。"""
    base = os.path.basename(name or "").lower()
    if base in TEXT_NAMES:
        return True
    return os.path.splitext(base)[1] in TEXT_EXTS


def file_icon(name, is_dir):
    if is_dir:
        return "📁"
    return ICON_BY_EXT.get(os.path.splitext(name or "")[1].lower(), "📄")


def read_text_file(path):
    """读文本文件，返回 (text, encoding, size)；读不了时 text=None、第二项是错误说明。"""
    stt = os.stat(path)
    if stt.st_size > TEXT_MAX:
        return None, "文件太大（上限 %s），请下载后编辑" % human_size(TEXT_MAX), stt.st_size
    with open(path, "rb") as f:
        raw = f.read(TEXT_MAX + 1)
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig", stt.st_size
        except UnicodeDecodeError:
            return None, "不是有效的文本文件", stt.st_size
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return raw.decode("utf-16"), "utf-16", stt.st_size
        except UnicodeDecodeError:
            return None, "不是有效的文本文件", stt.st_size
    if b"\x00" in raw[:4096]:
        return None, "这不是文本文件（含二进制内容），无法编辑", stt.st_size
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc), enc, stt.st_size
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1"), "latin-1", stt.st_size


def save_text_file(path, text, encoding):
    """原子写入文本文件：先写同目录临时文件再 os.replace，保留原权限位。"""
    if encoding not in TEXT_ENCODINGS:
        encoding = "utf-8"
    data = text.encode(encoding)
    d = os.path.dirname(path) or "."
    tmp = os.path.join(d, ".%s.cfm-save" % os.path.basename(path))
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    try:
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    except OSError:
        pass
    try:
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

SESSIONS = {}  # token -> (user, last_seen)

# ---------- 实时传输状态（掌机下屏 HUD 用）/ live transfer registry for the handheld HUD ----------
# 浏览器把文件按 4MB 分片传到 /upchunk，这里记每个传输会话的进度、速度、是否在跑，
# 下屏 HUD 轮询 /api/hud/status 画进度条；触摸「继续传输 / 取消传输」走
# /api/hud/cmd 写一条控制命令，浏览器每 0.8 秒轮询 /upctl 取命令执行。
XFER_LOCK = threading.RLock()
LOCAL_COND = threading.Condition(XFER_LOCK)   # 机内复制的暂停 / 继续 / 取消通知
XFER = {}                    # 目标 .part 的绝对路径 -> 会话 dict
XFER_POLL = {"ts": 0.0}      # 浏览器最近一次 /upctl 轮询时间（判断浏览器是否还连着）
XFER_DONE = {"t": 0.0}       # 最近一次传完（HUD 用来闪一下「传输完成」）
HUD_CTL = {"id": 0, "act": "", "ts": 0.0, "ack": 0}
HUD_CTL_TTL = 6.0
# 浏览器上传队列的 /upctl 心跳：文件夹 / 多文件上传时每个文件收尾会清掉 XFER 会话，
# 文件间隙（建目录 / 重名弹窗 / 准备下一文件）心跳仍为 run 或 paused，HUD 据此继续
# 显示传输卡片而不是闪回时钟。
UP_BEAT = {"ts": 0.0, "state": ""}      # state: "" / "run" / "paused"
UP_LAST = {"name": "", "dir": "", "size": 0, "have": 0, "speed": 0.0}
UP_BATCH = {"total": 0, "base": -1, "have": 0, "ts": 0.0}   # 当前上传任务整批：总字节 / 当前文件之前已完成 / 心跳整批已传，HUD 百分比按它算
UP_GRACE = 5.0


class UploadCanceled(Exception):
    """HUD 点了取消：分片读到一半就停，由 /upchunk 删掉 .part 并如实回报。"""


class TransferCanceled(Exception):
    """机内复制 / 移动被取消：停在当前 1MB 块，已写的半成品由 transfer 清理。"""


def _xfer_clean(s, now):
    pts = s.get("samples") or []
    cut = now - 3.2
    while len(pts) > 2 and pts[0][0] < cut:
        pts.pop(0)
    s["samples"] = pts


def _xfer_track(s, have, now=None):
    """更新会话进度：have 变多就记一个采样点（3 秒窗口算平均速度）。"""
    now = time.time() if now is None else now
    have = max(0, int(have))
    if have < s.get("have", 0):
        s["samples"] = [(now, have)]
    elif have > s.get("have", 0) or not s.get("samples"):
        s["samples"].append((now, have))
    s["have"] = have
    s["last_prog"] = now
    s["updated"] = now
    _xfer_clean(s, now)


def _xfer_speed(s, now):
    pts = [p for p in (s.get("samples") or []) if now - p[0] <= 3.2]
    if len(pts) >= 2:
        dt = pts[-1][0] - pts[0][0]
        db = pts[-1][1] - pts[0][1]
        if dt >= 0.2 and db > 0:
            return db / dt
    return 0.0


def _xfer_new(root_key, rel_dir, dest, size, have):
    now = time.time()
    with XFER_LOCK:
        s = XFER.get(dest)
        if s is None:
            s = {"dest": dest, "part": dest + ".part", "root": root_key,
                 "dir": rel_dir or "", "name": os.path.basename(dest),
                 "size": int(size), "have": int(have),
                 "inflight": 0, "started": now, "updated": now, "last_prog": now,
                 "samples": [(now, int(have))]}
            XFER[dest] = s
        else:
            s["size"] = max(int(size), s.get("have", 0))
            s["dir"] = rel_dir or ""
            s["root"] = root_key
            _xfer_track(s, have, now)
        return s


def _xfer_drop(s):
    try:
        os.remove(s.get("part", ""))
    except OSError:
        pass


def _xfer_finish(dest):
    """单个文件收尾（重命名 .part）：只清理进度会话，不再弹 HUD「传输完成」。
    文件夹 / 多文件上传时每个文件都会走这里；由前端在整个上传队列全部成功传完后
    调 /upfinished 统一闪一次完成。顺手记下刚传完的文件，供文件间隙 HUD 续显。"""
    now = time.time()
    with XFER_LOCK:
        s = XFER.pop(dest, None)
        if s:
            UP_LAST.update({"name": s.get("name", ""), "dir": s.get("dir", ""),
                            "size": int(s.get("size", 0) or 0),
                            "have": int(s.get("have", s.get("size", 0)) or 0),
                            "speed": round(_xfer_speed(s, now), 1)})


# ---------- 机内复制 / 移动的实时进度（网页浮窗 + 掌机下屏 HUD 共用） ----------
LOCAL_JOB = None            # 当前正在跑的机内复制 / 移动（网页一次只发一个请求，串行）


def _scan_size(path):
    """要复制的总字节和文件数（目录递归；读不到的项跳过）。"""
    try:
        if os.path.isfile(path):
            return os.path.getsize(path), 1
    except OSError:
        return 0, 0
    total, files = 0, 0
    for dp, dns, fns in os.walk(path):
        for f in fns:
            try:
                total += os.path.getsize(os.path.join(dp, f))
                files += 1
            except OSError:
                pass
    return total, files


def _local_begin(op, root_key, rel, src, dst_root, dst_rel, batch_i=0, batch_total=0):
    global LOCAL_JOB
    total, files = _scan_size(src)
    now = time.time()
    job = {"active": True, "op": op, "name": os.path.basename(src.rstrip(os.sep)),
           "dir": dst_rel or "", "root": dst_root, "src_root": root_key, "src_rel": rel,
           "bytes": int(total), "size": max(1, int(total)), "have": 0,
           "files_total": files, "files_done": 0,
           "batch_i": max(0, int(batch_i or 0)), "batch_total": max(0, int(batch_total or 0)),
           "paused": False, "cancel": False, "started": now, "cur": "",
           "updated": now, "last_prog": now, "samples": [(now, 0)]}
    with XFER_LOCK:
        LOCAL_JOB = job
    return job


def _local_progress(job, n):
    """复制回调：每写完一块记字节数并检查暂停 / 取消。
    返回 False 表示要中止（_copy_file 会抛 TransferCanceled）。"""
    now = time.time()
    with XFER_LOCK:
        if not job.get("active"):
            return False
        while job.get("paused") and not job.get("cancel"):
            LOCAL_COND.wait(timeout=0.25)
            now = time.time()
        if job.get("cancel") or not job.get("active"):
            return False
        job["have"] = min(int(job.get("size", 1)), int(job.get("have", 0)) + int(n))
        job["updated"] = now
        job["last_prog"] = now
        pts = job["samples"]
        pts.append((now, job["have"]))
        cut = now - 3.2
        while len(pts) > 2 and pts[0][0] < cut:
            pts.pop(0)
    return True


def _local_cur(job, name):
    """记下当前正在写的文件名（网页浮窗 / 掌机 HUD 显示用）。"""
    with XFER_LOCK:
        if job.get("active"):
            job["cur"] = str(name or "")
            job["updated"] = time.time()


def _local_file_done(job):
    """每复制完一个文件 +1（HUD / 浮窗显示文件计数）。"""
    with XFER_LOCK:
        if job.get("active"):
            job["files_done"] = min(int(job.get("files_total") or 0) or 1 << 30,
                                    int(job.get("files_done", 0)) + 1)
            job["updated"] = time.time()


def _local_finish(job, ok=True):
    global LOCAL_JOB
    now = time.time()
    with XFER_LOCK:
        job["active"] = False
        job["updated"] = now
        if ok:
            job["have"] = job["size"]
            job["files_done"] = job["files_total"]
            bt, bi = job.get("batch_total") or 0, job.get("batch_i") or 0
            if not (bt > 1 and 0 < bi < bt):   # 一批多选时只在最后一项完成才闪「完成」
                XFER_DONE.update({"t": now, "name": job.get("name", ""),
                                  "size": job.get("bytes", 0), "kind": "local"})
        if LOCAL_JOB is job:
            LOCAL_JOB = None


def _local_status(now):
    """hud_status() 用：把正在跑的机内复制 / 移动整理成和上传一样的字段。"""
    with XFER_LOCK:
        job = LOCAL_JOB
        if not job or not job.get("active"):
            return None
        size = max(1, int(job.get("size", 1)))
        have = max(0, min(int(job.get("have", 0)), size))
        paused = bool(job.get("paused"))
        spd = 0.0 if paused else _xfer_speed(job, now)
        if not paused and spd <= 0 and have > 0:
            # 采样还不够 3 秒或很久没有新块时用平均速度兜底，别让浮窗一直停在「正在计算速度…」
            el = max(0.05, now - float(job.get("started", now) or now))
            spd = have / el
        return {"state": "paused" if paused else "run", "kind": "local",
                "op": job.get("op", "copy"),
                "name": job.get("name", ""), "dir": job.get("dir", ""),
                "file": job.get("cur") or job.get("name", ""),
                "size": size, "have": have, "pct": round(have * 100.0 / size, 1),
                "speed": round(spd, 1),
                "eta": round((size - have) / spd, 1) if spd > 1 and have < size else None,
                "runs": 1, "paused": 1 if paused else 0, "browser": True,
                "files_total": job.get("files_total", 0),
                "files_done": job.get("files_done", 0),
                "batch_i": job.get("batch_i", 0), "batch_total": job.get("batch_total", 0),
                "elapsed": round(max(0.0, now - float(job.get("started", now) or now)), 1)}


def _hud_ctl_set(act):
    with XFER_LOCK:
        HUD_CTL["id"] += 1
        HUD_CTL["act"] = act
        HUD_CTL["ts"] = time.time()
        HUD_CTL["ack"] = 0


def _hud_ctl_pending(now=None):
    now = time.time() if now is None else now
    with XFER_LOCK:
        if (HUD_CTL["act"] and HUD_CTL["ack"] < HUD_CTL["id"]
                and now - HUD_CTL["ts"] < HUD_CTL_TTL):
            return HUD_CTL["act"], HUD_CTL["id"]
    return "", 0


def _xfer_state(s, now):
    """在传（有分片请求且最近有进度）还是已暂停/断线（断点缓存还在）。"""
    if s.get("inflight", 0) > 0 and now - s.get("last_prog", 0) < 12.0:
        return "run"
    if now - s.get("last_prog", 0) < 2.0:
        return "run"
    return "paused"


def _upload_total_pct(now, cur_have=None):
    """上传任务整批百分比（按总文件夹 / 整批总大小）；没有整批数据或心跳过期时返回 None。
    cur_have 给出当前文件（服务端会话 / 刚传完文件）的实时字节时，用 /upstart 上报的
    「当前文件之前已完成字节 + cur_have」实时算，不再等 200ms 心跳；否则退回心跳里的整批已传。"""
    tot = int(UP_BATCH.get("total", 0) or 0)
    if tot > 0 and now - float(UP_BATCH.get("ts", 0.0)) < UP_GRACE:
        base = int(UP_BATCH.get("base", -1))
        if cur_have is not None and base >= 0:
            v = base + max(0, int(cur_have))
        else:
            v = int(UP_BATCH.get("have", 0) or 0)
        return round(max(0, min(v, tot)) * 100.0 / tot, 1)
    return None


def hud_status():
    now = time.time()
    with XFER_LOCK:
        # 清掉已经被删/已经传完的僵尸会话（没在传输中的）
        for dest, s in list(XFER.items()):
            if s.get("inflight", 0) <= 0 and not os.path.exists(s.get("part", "")):
                XFER.pop(dest, None)
        items = []
        for s in XFER.values():
            stt = _xfer_state(s, now)
            spd = _xfer_speed(s, now) if stt == "run" else 0.0
            items.append((s, stt, spd))
        runs = [x for x in items if x[1] == "run"]
        paused = [x for x in items if x[1] == "paused"]
        pick = None
        if runs:
            pick = max(runs, key=lambda x: x[0].get("last_prog", 0))
        elif paused:
            pick = max(paused, key=lambda x: x[0].get("last_prog", 0))
        done = None
        if now - XFER_DONE.get("t", 0.0) < 5.0:
            done = {"name": XFER_DONE.get("name", ""), "size": XFER_DONE.get("size", 0),
                    "kind": XFER_DONE.get("kind", ""),
                    "age": round(now - XFER_DONE.get("t", now), 2)}
        out = {"ok": True, "ts": now, "state": "idle", "name": "", "dir": "",
               "size": 0, "have": 0, "pct": 0.0, "speed": 0.0, "eta": None,
               "runs": len(runs), "paused": len(paused),
               "browser": now - XFER_POLL["ts"] < 4.0, "done": done}
        loc = _local_status(now)
        beat = (UP_BEAT.get("state") in ("run", "paused")
                and now - float(UP_BEAT.get("ts", 0.0)) < UP_GRACE)
        # 正在跑的机内复制 / 移动优先于暂停的上传会话显示；上传确实在传时仍显示上传
        if loc and not runs:
            out.update(loc)
        elif pick:
            s, stt, spd = pick
            if beat:
                # 浏览器心跳是当前真实状态：暂停 / 继续后立刻反映到 HUD，
                # 不被 _xfer_state 的 2 秒缓冲拖慢
                stt = UP_BEAT["state"]
                if stt != "run":
                    spd = 0.0
            size = max(1, int(s.get("size", 0)))
            have = max(0, min(int(s.get("have", 0)), size))
            upd = {"state": stt, "name": s.get("name", ""), "dir": s.get("dir", ""),
                   "size": size, "have": have, "pct": round(have * 100.0 / size, 1),
                   "speed": round(spd, 1), "kind": "upload",
                   "eta": round((size - have) / spd, 1)
                   if spd > 1 and have < size else None}
            tp = _upload_total_pct(now, have if stt == "run" else None)
            if tp is not None:
                upd["tpct"] = tp
            out.update(upd)
        elif beat:
            # 文件间隙：XFER 里暂时没有在传会话，但浏览器心跳说明整个文件夹任务还在跑
            bstate = UP_BEAT["state"]
            size = max(1, int(UP_LAST.get("size", 0) or 1))
            have = max(0, min(int(UP_LAST.get("have", 0) or 0), size))
            upd = {"state": bstate, "kind": "upload",
                   "name": UP_LAST.get("name", ""), "dir": UP_LAST.get("dir", ""),
                   "size": size, "have": have,
                   "pct": round(have * 100.0 / size, 1),
                   "speed": round(float(UP_LAST.get("speed", 0.0) or 0.0), 1),
                   "eta": None,
                   "runs": 1 if bstate == "run" else 0,
                   "paused": 1 if bstate == "paused" else 0,
                   "browser": True}
            tp = _upload_total_pct(now, int(UP_LAST.get("have", 0) or 0))
            if tp is not None:
                upd["tpct"] = tp
            out.update(upd)
        return out


def hud_control(act):
    """掌机 HUD 的触摸操作：pause / resume / cancel。返回 {ok, queued|done, reason}。"""
    now = time.time()
    with XFER_LOCK:
        if act not in ("pause", "resume", "cancel"):
            return {"ok": False, "reason": "bad"}
        states = {d: _xfer_state(s, now) for d, s in XFER.items()}
        beat_state = ""
        if (UP_BEAT.get("state") in ("run", "paused")
                and now - float(UP_BEAT.get("ts", 0.0)) < UP_GRACE):
            beat_state = UP_BEAT["state"]
        upload_running = any(v == "run" for v in states.values()) or beat_state == "run"
        upload_paused = any(v == "paused" for v in states.values()) or beat_state == "paused"
        loc = LOCAL_JOB if (LOCAL_JOB and LOCAL_JOB.get("active")) else None
        if loc and not upload_running:
            if act == "pause":
                if loc.get("paused"):
                    return {"ok": True, "queued": True}
                loc["paused"] = True
                loc["updated"] = now
                return {"ok": True, "queued": True}
            if act == "resume":
                if not loc.get("paused"):
                    return {"ok": False, "reason": "running"}
                loc["paused"] = False
                loc["updated"] = loc["last_prog"] = time.time()
                loc["samples"] = [(loc["last_prog"], int(loc.get("have", 0)))]
                LOCAL_COND.notify_all()
                return {"ok": True, "queued": True}
            # cancel
            loc["cancel"] = True
            loc["paused"] = False
            loc["updated"] = now
            LOCAL_COND.notify_all()
            return {"ok": True, "queued": True}
        if not XFER and not beat_state:
            return {"ok": False, "reason": "idle"}
        if act == "cancel":
            # 没在传（暂停/断线）的直接把 .part 清掉，不等浏览器
            for dest in list(XFER):
                s = XFER[dest]
                if s.get("inflight", 0) <= 0:
                    _xfer_drop(s)
                    XFER.pop(dest, None)
            UP_BEAT["ts"] = 0.0
            UP_BEAT["state"] = ""
            UP_BATCH.update({"total": 0, "base": -1, "have": 0, "ts": 0.0})
            if now - XFER_POLL["ts"] <= 4.0:
                # 浏览器还在线：只下发取消命令，让它自己中止 XHR、清队列、删断点；
                # 服务端不去掐断在途分片，免得浏览器只看到「网络错误」而继续重试。
                if not XFER:
                    XFER_DONE["t"] = 0.0
                _hud_ctl_set("cancel")
                return {"ok": True, "queued": True}
            if not XFER:
                XFER_DONE["t"] = 0.0
                return {"ok": True, "done": True}
            # 浏览器不在线：在途分片由 _on_read 直接中断（见 upchunk 里的取消检查）
            _hud_ctl_set("cancel")
            return {"ok": True, "queued": True}
        if act == "resume":
            if not upload_paused:
                return {"ok": False, "reason": "running"}
            if now - XFER_POLL["ts"] > 4.0:
                return {"ok": False, "reason": "no_browser"}
            UP_BEAT["state"] = "run"          # 立刻反映到 HUD（浏览器下一拍就会继续）
            UP_BEAT["ts"] = now
            _hud_ctl_set("resume")
            return {"ok": True, "queued": True}
        if not upload_running:
            return {"ok": False, "reason": "paused"}
        UP_BEAT["state"] = "paused"           # 立刻反映到 HUD（浏览器下一拍就会暂停）
        UP_BEAT["ts"] = now
        _hud_ctl_set("pause")
        return {"ok": True, "queued": True}


# ---------- 界面语言（纯中文分支） ----------
def cur_lang():
    """纯中文分支：界面固定中文。"""
    return "zh"


def T(zh_txt, en_txt=None):
    """固定取中文文案。"""
    return zh_txt


def root_path(key):
    for k, _, _, p in ROOTS:
        if k == key and os.path.isdir(p):
            return p
    return None


def real_path(root_key, rel):
    """把 URL 传来的相对路径安全地映射到绝对路径，防目录穿越。"""
    base = root_path(root_key)
    if base is None:
        return None
    rel = urllib.parse.unquote(rel or "").lstrip("/")
    p = os.path.realpath(os.path.join(base, rel))
    if p != base and not p.startswith(base + os.sep):
        return None
    return p


def human_size(n):
    for u in ("B", "K", "M", "G", "T"):
        if n < 1024:
            return "%.0f%s" % (n, u)
        n /= 1024.0
    return "%.1fT" % n


def parent_rel(rel):
    parts = [x for x in rel.split("/") if x]
    return "/".join(parts[:-1])


# ---------- 搜索：在当前目录（含所有子目录）里按文件名找 ----------
SEARCH_LIMIT = 400        # 最多返回多少条
SEARCH_SCAN_MAX = 200000  # 最多扫多少项，防止在大卡上卡死
SEARCH_BUDGET = 8.0       # 秒，超时就把已经找到的先返回


def search_tree(root_key, rel, kw, limit=SEARCH_LIMIT, budget=SEARCH_BUDGET):
    """不跟软链接、不跨出这张卡；只比文件名，不读文件内容。"""
    base = real_path(root_key, rel)
    if base is None or not os.path.isdir(base):
        return None
    kwl = kw.lower()
    hits = []
    scanned = 0
    truncated = False
    t0 = time.monotonic()
    stack = [(base, rel.strip("/"))]
    while stack:
        if time.monotonic() - t0 > budget:
            truncated = True
            break
        d, drel = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                scanned += 1
                if scanned > SEARCH_SCAN_MAX:
                    truncated = True
                    break
                name = e.name
                if name.endswith(".part"):      # 断点缓存不算文件
                    continue
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if kwl in name.lower():
                    size = 0
                    mtime = ""
                    if not is_dir:
                        try:
                            stt = e.stat(follow_symlinks=False)
                            size = stt.st_size
                            mtime = time.strftime("%m-%d %H:%M", time.localtime(stt.st_mtime))
                        except OSError:
                            pass
                    hits.append({"n": name, "p": drel, "d": 1 if is_dir else 0,
                                 "s": size, "t": mtime})
                    if len(hits) >= limit:
                        truncated = True
                        break
                if is_dir:
                    stack.append((e.path, (drel + "/" + name).lstrip("/")))
        if truncated:
            break
    hits.sort(key=lambda x: (0 if x["n"].lower() == kwl else
                             1 if x["n"].lower().startswith(kwl) else 2,
                             0 if x["d"] else 1,
                             x["p"].count("/"), x["n"].lower()))
    return {"ok": True, "q": kw, "base": rel, "items": hits,
            "scanned": scanned, "truncated": truncated,
            "ms": int((time.monotonic() - t0) * 1000)}


# ---------- 上传：流式 multipart 解析（内存占用恒定，不吃整个文件） ----------
def _mp_filename(head):
    h = head.decode("utf-8", "replace")
    m = re.search(r"filename\*=UTF-8''([^\r\n;]+)", h)
    if m:
        return urllib.parse.unquote(m.group(1))
    m = re.search(r'filename="([^"]+)"', h)
    if m:
        return m.group(1)
    return None


def _ci_lookup(dir_path, name):
    """在 dir_path 里按「忽略英文大小写」找同名项，返回它真实的名字；找不到返回 None。
    先看完全一致的；没有再找只有大小写不同的（GBA 和 gba 视为同一个文件夹 / 文件）。"""
    try:
        entries = os.listdir(dir_path)
    except OSError:
        return None
    if name in entries:
        return name
    low = name.lower()
    for e in entries:
        if e.lower() == low:
            return e
    return None


def _unique_name(dest_dir, name):
    """Pokemon.nds -> Pokemon (1).nds / (2) ...，挑一个还没被占用的名字（忽略大小写）。"""
    base, ext = os.path.splitext(name)
    for i in range(1, 10000):
        cand = "%s (%d)%s" % (base, i, ext)
        if _ci_lookup(dest_dir, cand) is None and _ci_lookup(dest_dir, cand + ".part") is None:
            return cand
    return "%s (%d)%s" % (base, int(time.time()), ext)


def _safe_basename(raw):
    n = os.path.basename((raw or "").replace("\\", "/")).strip()
    if not n or n in (".", "..") or "\x00" in n:
        return None
    return n


def _part_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def up_begin(dest_dir, name, size, mode="replace", resume=False):
    """开一个分片上传会话：确定最终文件名，必要时保留已有 .part 继续写。

    返回 (name, have)。have 是已经落盘的字节数，前端从这里接着发。
    """
    dest = os.path.join(dest_dir, name)
    actual = _ci_lookup(dest_dir, name)
    if actual is not None and (mode == "keep"
                               or os.path.isdir(os.path.join(dest_dir, actual))):
        # keep（并存改名）或目标是文件夹：另起一个名字
        name = _unique_name(dest_dir, name)
        dest = os.path.join(dest_dir, name)
    elif actual is not None:
        # replace：只有大小写不同也当成同一个文件，沿用目标已有名字覆盖
        name = actual
        dest = os.path.join(dest_dir, name)
    part = dest + ".part"
    have = _part_size(part)
    # 只有「续传」并且已有分片不大于总长时才接着写，否则从头开始
    if resume and have <= size:
        if not os.path.exists(part):
            open(part, "wb").close()
        return name, have
    with open(part, "wb"):
        pass
    return name, 0


def up_chunk(part, fp, length, off, on_progress=None):
    """把这一片追加到 .part。返回实际写入后的字节数。

    on_progress(have, got) 每读到一块就回调一次（HUD 实时进度/速度）；
    返回 False 时抛 UploadCanceled（掌机 HUD 点了取消）。
    """
    if _part_size(part) != off:
        return _part_size(part), False
    got = 0
    reader = getattr(fp, "read1", None) or fp.read
    with open(part, "ab") as f:
        remain = length
        while remain > 0:
            d = reader(min(CHUNK_READ, remain))
            if not d:
                break
            f.write(d)
            got += len(d)
            remain -= len(d)
            if on_progress is not None and on_progress(off + got, got) is False:
                f.flush()
                raise UploadCanceled()
        f.flush()
    return off + got, got == length


def stream_multipart(fp, length, boundary, dest_dir, mode="replace", chunk=256 * 1024):
    """边收边写盘，不把上传内容读进内存。

    返回已保存的文件名列表。写盘时先落到 xxx.part，写完再改名，
    中途断开也不会在当前目录留下半截的「正常文件名」。
    """
    sep = b"--" + boundary
    delim = b"\r\n" + sep
    keep = len(delim) + 8          # 防止分隔符被 chunk 边界切断
    buf = b""
    remain = length
    saved = []

    def pull():
        nonlocal buf, remain
        if remain <= 0:
            return False
        d = fp.read(min(chunk, remain))
        if not d:
            remain = 0
            return False
        remain -= len(d)
        buf += d
        return True

    # 对齐到第一个分隔符之后
    while True:
        i = buf.find(sep)
        if i >= 0:
            buf = buf[i + len(sep):]
            break
        if len(buf) >= len(sep):
            buf = buf[-(len(sep) - 1):]
        if not pull():
            return saved

    while True:
        while len(buf) < 2:
            if not pull():
                return saved
        if buf[:2] == b"--":           # 结束标记
            return saved
        if buf[:2] == b"\r\n":
            buf = buf[2:]
        while b"\r\n\r\n" not in buf:   # 读到 part 头结束
            if not pull() or len(buf) > 64 * 1024:
                return saved
        head, _, buf = buf.partition(b"\r\n\r\n")

        name = _mp_filename(head)
        dest = part = f = None
        if name:
            name = os.path.basename(name.replace("\\", "/"))
            if name:
                dest = os.path.join(dest_dir, name)
                # keep：重名自动改名为 xxx (1).ext；replace：直接覆盖（只差大小写也算重名）
                actual = _ci_lookup(dest_dir, name)
                isdir = actual is not None and os.path.isdir(os.path.join(dest_dir, actual))
                if (mode == "keep" and actual is not None) or isdir:
                    name = _unique_name(dest_dir, name)
                    dest = os.path.join(dest_dir, name)
                elif actual is not None:
                    name = actual
                    dest = os.path.join(dest_dir, name)
                part = dest + ".part"
                try:
                    f = open(part, "wb")
                except OSError:
                    part = f = None
                    name = None

        aborted = False
        while True:                     # 一边收一边写，直到下一个分隔符
            i = buf.find(delim)
            if i >= 0:
                if f:
                    f.write(buf[:i])
                buf = buf[i + len(delim):]
                break
            if len(buf) > keep:
                n = len(buf) - keep
                if f:
                    f.write(buf[:n])
                buf = buf[n:]
            if not pull():
                aborted = True
                break

        if f:
            try:
                f.close()
            except Exception:
                pass
        if aborted:
            if part:
                try:
                    os.remove(part)
                except OSError:
                    pass
            return saved
        if part:
            try:
                os.replace(part, dest)
                saved.append(name)
            except OSError:
                try:
                    os.remove(part)
                except OSError:
                    pass


# ---------- 目录打包下载（纯标准库流式 ZIP64，不占额外磁盘空间） ----------
def _dos_time(ts):
    t = time.localtime(ts)
    return (((t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)),
            (((t.tm_year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday))


def zip_total(items):
    """下面那个写出函数对这批条目会产出多少字节：正好当 Content-Length 用。"""
    total = 0
    for arc, _, size, _ in items:
        nl = len(arc.encode("utf-8"))
        total += 30 + nl + 20 + size + 24   # 本地头 + 数据 + 数据描述符
        total += 46 + nl + 28               # 中央目录条目
    total += 56 + 20 + 22                   # ZIP64 尾 + 定位器 + 传统尾
    return total


def zip_plan(base):
    """扫描目录，返回 (items, total_len)。
    item = (arcname, abspath_or_None, size, mtime)；目录条目 abspath 为 None。
    total_len 与实际输出字节数严格一致，可直接用作 Content-Length。"""
    parent = os.path.dirname(base.rstrip("/"))
    items = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        for fn in sorted(filenames):
            if fn.endswith(".part"):     # 断点缓存不打包，别让它混进 zip
                continue
            fp = os.path.join(dirpath, fn)
            try:
                stt = os.stat(fp)
            except OSError:
                continue
            if not os.path.isfile(fp):
                continue
            arc = os.path.relpath(fp, parent).replace(os.sep, "/")
            items.append((arc, fp, stt.st_size, stt.st_mtime))
        # 空目录也要有条目，否则解压后目录丢失
        if not filenames and not dirnames:
            arc = os.path.relpath(dirpath, parent).replace(os.sep, "/") + "/"
            try:
                mt = os.stat(dirpath).st_mtime
            except OSError:
                mt = time.time()
            items.append((arc, None, 0, mt))
    return items, zip_total(items)


def zip_plan_many(bases):
    """把选中的若干个文件和文件夹打成一个包，每个都按自己的名字放在最外层
    （文件夹连同里面的目录一起保留）。断点缓存一律不进包。"""
    items = []
    for base in bases:
        base = base.rstrip("/")
        if os.path.isdir(base):
            sub, _ = zip_plan(base)
        elif os.path.isfile(base) and not base.endswith(".part"):
            try:
                stt = os.stat(base)
            except OSError:
                continue
            sub = [(os.path.basename(base), base, stt.st_size, stt.st_mtime)]
        else:
            continue
        items.extend(sub)
    return items, zip_total(items)


def zip_write(out, items):
    """把 items 以 ZIP64 + store（不压缩）方式流式写出，边读边发。"""
    pos = 0
    central = []

    def emit(b):
        nonlocal pos
        out.write(b)
        pos += len(b)

    for arc, fp, size, mt in items:
        nb = arc.encode("utf-8")
        tm, dt = _dos_time(mt)
        extra = struct.pack("<HHQQ", 1, 16, size, size)   # ZIP64: 原始大小/压缩后大小
        off = pos
        emit(struct.pack("<IHHHHHIIIHH", 0x04034B50, 45, 0x0808, 0, tm, dt,
                         0, 0xFFFFFFFF, 0xFFFFFFFF, len(nb), len(extra)))
        emit(nb)
        emit(extra)
        crc = 0
        if isinstance(fp, (bytes, bytearray)):
            crc = zlib.crc32(fp, 0)
            emit(bytes(fp))
        elif fp:
            # 严格只发 size 字节：打包过程中文件若在增长（如日志），
            # 多出来的部分会撑破 Content-Length 让客户端截断；变小则补零。
            remain = size
            with open(fp, "rb") as f:
                while remain > 0:
                    b = f.read(min(256 * 1024, remain))
                    if not b:
                        b = b"\x00" * remain
                    remain -= len(b)
                    crc = zlib.crc32(b, crc)
                    emit(b)
        emit(struct.pack("<IIQQ", 0x08074B50, crc & 0xFFFFFFFF, size, size))
        central.append((nb, tm, dt, crc & 0xFFFFFFFF, size, off))

    cd_start = pos
    for nb, tm, dt, crc, size, off in central:
        extra = struct.pack("<HHQQQ", 1, 24, size, size, off)
        emit(struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 45 | (3 << 8), 45,
                         0x0808, 0, tm, dt, crc, 0xFFFFFFFF, 0xFFFFFFFF,
                         len(nb), len(extra), 0, 0, 0, 0o100644 << 16, 0xFFFFFFFF))
        emit(nb)
        emit(extra)
    cd_size = pos - cd_start

    z64_off = pos
    emit(struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, 45, 45, 0, 0,
                     len(central), len(central), cd_size, cd_start))
    emit(struct.pack("<IIQI", 0x07064B50, 0, z64_off, 1))
    emit(struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 0xFFFF, 0xFFFF,
                     0xFFFFFFFF, 0xFFFFFFFF, 0))



# ---------- 一键备份配置 / 一键导入配置（config backup & restore） ----------
# 备份：把选中的目录按「相对卡根目录」的路径打进一个 zip（含 banana-backup.json 清单）。
# 导入：把这种 zip 解压写回所选卡根目录，同名覆盖；只允许写入已知的备份类别顶层目录。
BK_CACHE = {}          # (root_key, lang) -> (ts, groups)
BK_TTL = 20.0
RESTORE_TMP = {}       # token -> {"path", "ts", "name", "size"}  (inspect 后待恢复的临时 zip)
RESTORE_LOCK = threading.Lock()
RESTORE_TTL = 3600.0
RESTORE_KEEP = 4
BK_IMPORT_TOP = {
    "roms", "store", "saves", "states", "saves_ra", "states_ra", "save",
    "save_nnddss", "drastic", "bananads", "banana", "retroarch", "superdrastic",
    "cheats", "shaders", "anbernic",
}


def _bk_skip_dir(name):
    return name in ("__pycache__", "cert", ".cache", ".git")


def _bk_skip_file(name):
    n = name.lower()
    return (n.endswith(".part") or n.endswith(".pid") or n.endswith(".log")
            or ".log." in n or n.endswith(".pyc") or n in (".ds_store", "thumbs.db"))


def _bk_tree_stats(path):
    total = files = 0
    for dp, dn, fn in os.walk(path):
        dn[:] = [d for d in dn
                 if not _bk_skip_dir(d) and not os.path.islink(os.path.join(dp, d))]
        for f in fn:
            if _bk_skip_file(f):
                continue
            fp = os.path.join(dp, f)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            if os.path.isfile(fp):
                total += st.st_size
                files += 1
    return total, files


def _bk_looks_save(name):
    """存档相关目录判断：saves / states / save / nds-saves / save-backups / saves_RA …"""
    low = name.lower()
    if low in ("saves", "states", "save", "state"):
        return True
    for pre in ("save_", "save-", "saves_", "saves-", "state_", "state-", "states_", "states-",
                "nds-saves", "nds_saves", "save-backup", "save_backup", "save-vault", "save_vault"):
        if low.startswith(pre):
            return True
    for suf in ("-saves", "_saves", "-save", "_save", "-states", "_states", "-state", "_state"):
        if low.endswith(suf):
            return True
    return False


def backup_catalog(root_key, fresh=False):
    """列出这张卡上可备份的分组（roms 按机种、cheats、shaders、store、存档）。
    返回 groups 列表；卡不存在返回 None。"""
    base = root_path(root_key)
    if not base or not os.path.isdir(base):
        return None
    ck = (root_key, cur_lang())
    now = time.time()
    hit = BK_CACHE.get(ck)
    if hit and not fresh and now - hit[0] < BK_TTL:
        return hit[1]
    try:
        top = sorted(os.listdir(base))
    except OSError:
        top = []
    dirs = [n for n in top
            if os.path.isdir(os.path.join(base, n)) and not os.path.islink(os.path.join(base, n))]

    def nested(prefix):
        d = os.path.join(base, prefix)
        if not os.path.isdir(d):
            return []
        try:
            return [prefix + "/" + n for n in sorted(os.listdir(d))
                    if os.path.isdir(os.path.join(d, n)) and not os.path.islink(os.path.join(d, n))]
        except OSError:
            return []

    groups = []

    def add_group(gid, label, desc, rels):
        seen = set()
        items = []
        for rel in rels:
            rel = (rel or "").strip("/")
            if not rel or rel in seen:
                continue
            seen.add(rel)
            full = os.path.join(base, *rel.split("/"))
            if os.path.islink(full):
                continue
            if os.path.isdir(full):
                sz, fc = _bk_tree_stats(full)
            elif os.path.isfile(full) and not _bk_skip_file(os.path.basename(full)):
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    continue
                fc = 1
            else:
                continue
            if fc <= 0:
                continue
            items.append({"path": rel, "name": rel, "size": sz, "files": fc})
        if items:
            groups.append({"id": gid, "label": label, "desc": desc, "items": items})

    # ROMs：每个机种子目录一项，可按机种勾选（只列出有文件的机种）
    rom_items = []
    rname = next((n for n in dirs if n.lower() == "roms"), None)
    if rname:
        rd = os.path.join(base, rname)
        try:
            subs = sorted(os.listdir(rd))
        except OSError:
            subs = []
        for sn in subs:
            sp = os.path.join(rd, sn)
            if not os.path.isdir(sp) or os.path.islink(sp):
                continue
            sz, fc = _bk_tree_stats(sp)
            if fc <= 0:
                continue
            rom_items.append({"path": rname + "/" + sn, "name": sn, "size": sz, "files": fc})
        rom_items.sort(key=lambda x: (-x["size"], x["name"].lower()))
    if rom_items:
        groups.append({
            "id": "roms",
            "label": "游戏 ROM（可按机种选）",
            "desc": "只备份勾选的机种",
            "items": rom_items,
        })

    # 金手指
    cheats = ["bananads/cheats", "drastic/cheats", "drastic/usrcheat.dat",
              "banana/cheats", "retroarch/cheats", "cheats"]
    for n in dirs:
        if "cheat" in n.lower() and n.lower() != "bananads":
            cheats.append(n)
    for pre in ("banana", "bananads", "drastic", "retroarch"):
        for rel in nested(pre):
            if "cheat" in rel.split("/")[-1].lower():
                cheats.append(rel)
    add_group("cheats", "金手指", "金手指数据库 / 配置",
              cheats)

    # 着色器
    shaders = ["banana/shaders", "retroarch/shaders", "shaders"]
    for n in dirs:
        if "shader" in n.lower():
            shaders.append(n)
    for pre in ("banana", "retroarch", "drastic", "anbernic"):
        for rel in nested(pre):
            if "shader" in rel.split("/")[-1].lower():
                shaders.append(rel)
    add_group("shaders", "着色器（Shader）",
              "画面滤镜 / 着色器配置", shaders)

    # 商店与应用
    add_group("store", "商店与应用（store）",
              "应用、目录、图标与商店数据", ["store"])

    # 存档相关（包括但不限于 saves、nds-saves、save-backups、save-vault、states 等）
    saves = ["saves", "states", "banana/nds-saves", "banana/save-backups", "banana/save-vault",
             "save", "save_nnddss", "saves_RA", "states_RA",
             "drastic/backup", "drastic/savestates", "anbernic/backup"]
    for n in dirs:
        if _bk_looks_save(n):
            saves.append(n)
    for pre in ("banana", "bananads", "drastic", "retroarch", "superdrastic"):
        for rel in nested(pre):
            if _bk_looks_save(rel.split("/")[-1]):
                saves.append(rel)
    add_group("saves", "存档与即时存档",
              "自动列出这张卡上的存档相关目录",
              saves)

    BK_CACHE[ck] = (now, groups)
    return groups


def _restore_prune(now=None):
    """清掉过期的临时备份 zip，并只保留最近几个。"""
    now = time.time() if now is None else now
    drop = []
    with RESTORE_LOCK:
        for k, v in list(RESTORE_TMP.items()):
            if now - float(v.get("ts", 0)) > RESTORE_TTL:
                drop.append(RESTORE_TMP.pop(k))
        if len(RESTORE_TMP) > RESTORE_KEEP:
            old = sorted(RESTORE_TMP.items(), key=lambda kv: kv[1].get("ts", 0))
            for k, v in old[:len(RESTORE_TMP) - RESTORE_KEEP]:
                RESTORE_TMP.pop(k, None)
                drop.append(v)
    for v in drop:
        try:
            os.remove(v.get("path", ""))
        except OSError:
            pass


def bk_import_classify(parts):
    """把 zip 里的路径分类到 (group_id, item_prefix, item_name)；
    与备份目录的勾选粒度保持一致（roms/机种、banana/cheats、saves 等）。"""
    top = parts[0]
    low_top = top.lower()
    if low_top == "roms":
        if len(parts) >= 2:
            return "roms", top + "/" + parts[1], parts[1]
        return "roms", top, top
    sec = parts[1] if len(parts) >= 2 else ""
    low_sec = sec.lower()
    nested = top if top in ("banana", "bananads", "drastic", "retroarch", "anbernic", "superdrastic") else ""
    # 金手指
    if "cheat" in low_top or (nested and ("cheat" in low_sec or (top == "drastic" and low_sec == "usrcheat.dat"))):
        item = (top + "/" + sec) if (nested and sec) else top
        return "cheats", item, item
    # 着色器
    if "shader" in low_top or (nested in ("banana", "retroarch", "drastic", "anbernic") and "shader" in low_sec):
        item = (top + "/" + sec) if (nested and sec) else top
        return "shaders", item, item
    if low_top == "store":
        return "store", top, top
    # 存档 / 其余系统配置目录
    if nested and sec:
        item = top + "/" + sec
        return "saves", item, item
    return "saves", top, top


def bk_zip_preview(zip_path):
    """读取备份 zip 的条目，返回与备份页一致的勾选分组（只列能导入的路径）。"""
    order = ["roms", "cheats", "shaders", "store", "saves"]
    labels = {
        "roms": ("游戏 ROM（可按机种选）",
                 "只导入勾选的机种"),
        "cheats": ("金手指", "金手指数据库 / 配置"),
        "shaders": ("着色器（Shader）", "画面滤镜 / 着色器配置"),
        "store": ("商店与应用（store）",
                  "应用、目录、图标与商店数据"),
        "saves": ("存档与即时存档",
                  "存档、即时存档及相关目录"),
    }
    groups = {g: {} for g in order}
    manifest = None
    total_files = 0
    total_bytes = 0
    with zipfile.ZipFile(zip_path) as zf:
        for zi in zf.infolist():
            raw = (zi.filename or "").replace("\\", "/")
            parts = [p for p in raw.split("/") if p not in ("", ".")]
            if len(parts) == 1 and parts[0].lower() == "banana-backup.json" and not raw.endswith("/"):
                try:
                    if zi.file_size <= (1 << 20):
                        manifest = json.loads(zf.read(zi).decode("utf-8", "replace"))
                except Exception:
                    manifest = None
                continue
            if not parts or any(p == ".." for p in parts):
                continue
            if parts[0].lower() not in BK_IMPORT_TOP:
                continue
            if raw.endswith("/") or zi.is_dir():
                continue
            gid, item, nm = bk_import_classify(parts)
            sz = max(0, int(zi.file_size or 0))
            rec = groups[gid].setdefault(item, {"path": item, "name": nm, "size": 0, "files": 0})
            rec["size"] += sz
            rec["files"] += 1
            total_files += 1
            total_bytes += sz
    out_groups = []
    for gid in order:
        items = list(groups[gid].values())
        if not items:
            continue
        if gid == "roms":
            items.sort(key=lambda x: (-x["size"], x["name"].lower()))
        else:
            items.sort(key=lambda x: x["path"].lower())
        lab, desc = labels[gid]
        out_groups.append({"id": gid, "label": lab, "desc": desc, "items": items})
    return {"groups": out_groups, "manifest": manifest,
            "files": total_files, "bytes": total_bytes}


def bk_plan_add(base, full, items):
    """把 full（目录或文件）按相对 base 的路径加入 zip 计划；跳过日志 / .part / 缓存。"""
    if os.path.isdir(full) and not os.path.islink(full):
        for dirpath, dirnames, filenames in os.walk(full):
            dirnames[:] = sorted(d for d in dirnames
                                 if not _bk_skip_dir(d) and not os.path.islink(os.path.join(dirpath, d)))
            kept = [f for f in sorted(filenames) if not _bk_skip_file(f)]
            for fn in kept:
                fp = os.path.join(dirpath, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if not os.path.isfile(fp):
                    continue
                arc = os.path.relpath(fp, base).replace(os.sep, "/")
                items.append((arc, fp, st.st_size, st.st_mtime))
            if not kept and not dirnames:
                arc = os.path.relpath(dirpath, base).replace(os.sep, "/") + "/"
                try:
                    mt = os.stat(dirpath).st_mtime
                except OSError:
                    mt = time.time()
                items.append((arc, None, 0, mt))
    elif os.path.isfile(full):
        fn = os.path.basename(full)
        if not _bk_skip_file(fn):
            try:
                st = os.stat(full)
            except OSError:
                return
            arc = os.path.relpath(full, base).replace(os.sep, "/")
            items.append((arc, full, st.st_size, st.st_mtime))


def _bk_in_only(rel, only, is_dir=False):
    if only is None:
        return True
    for s in only:
        if rel == s or rel.startswith(s + "/"):
            return True
        if is_dir and s.startswith(rel + "/"):
            return True
    return False


def bk_extract(zip_path, base, only=None):
    """把备份 zip 解压进 base（卡根目录），同名覆盖；only 给定时只解压这些前缀下的条目。
    返回统计与清单。"""
    files = dirs = skipped = 0
    total_bytes = 0
    manifest = None
    with zipfile.ZipFile(zip_path) as zf:
        for zi in zf.infolist():
            raw = (zi.filename or "").replace("\\", "/")
            parts = [p for p in raw.split("/") if p not in ("", ".")]
            if len(parts) == 1 and parts[0].lower() == "banana-backup.json" and not raw.endswith("/"):
                try:
                    if zi.file_size <= (1 << 20):
                        manifest = json.loads(zf.read(zi).decode("utf-8", "replace"))
                except Exception:
                    manifest = None
                continue
            if not parts or any(p == ".." for p in parts):
                skipped += 1
                continue
            if parts[0].lower() not in BK_IMPORT_TOP:
                skipped += 1
                continue
            rel = "/".join(parts)
            if not _bk_in_only(rel, only, is_dir=(raw.endswith("/") or zi.is_dir())):
                continue
            dest = os.path.realpath(os.path.join(base, *parts))
            babs = os.path.realpath(base)
            if dest != babs and not dest.startswith(babs + os.sep):
                skipped += 1
                continue
            if raw.endswith("/") or zi.is_dir():
                try:
                    os.makedirs(dest, exist_ok=True)
                    dirs += 1
                except OSError:
                    skipped += 1
                continue
            if os.path.isdir(dest):
                skipped += 1
                continue
            part = dest + ".part"
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(zi) as src, open(part, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                os.replace(part, dest)
                try:
                    mt = time.mktime(zi.date_time + (0, 0, -1))
                    os.utime(dest, (mt, mt))
                except (OSError, OverflowError, ValueError):
                    pass
                files += 1
                total_bytes += zi.file_size
            except OSError:
                skipped += 1
                try:
                    if os.path.exists(part):
                        os.remove(part)
                except OSError:
                    pass
    return {"ok": True, "files": files, "dirs": dirs, "bytes": total_bytes,
            "skipped": skipped, "manifest": manifest}


# ---------- 复制 / 移动（掌机内部直接搬，数据不经过浏览器） ----------
def _unique_path(full):
    """dest 已存在时退让成 name (1).ext（是否占用也按忽略大小写判断）。"""
    d, name = os.path.split(full)
    base, ext = os.path.splitext(name)
    for i in range(1, 10000):
        cand = "%s (%d)%s" % (base, i, ext)
        if _ci_lookup(d, cand) is None and _ci_lookup(d, cand + ".part") is None:
            return os.path.join(d, cand)
    return os.path.join(d, "%s (%d)%s" % (base, int(time.time()), ext))


def _copy_file(src, dst, progress=None, on_file=None):
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            buf = fi.read(1024 * 1024)
            if not buf:
                break
            fo.write(buf)
            if progress and progress(len(buf)) is False:
                raise TransferCanceled()
    try:
        shutil.copystat(src, dst)  # 卡是 FAT32/exFAT，权限位可能设不上，忽略
    except OSError:
        pass
    if on_file:
        on_file()


def _copy_file_atomic(src, dst, progress=None, on_file=None):
    """replace 模式用：先写 <dst>.part 再原子替换，复制中途出错不会把原文件写残。"""
    part = dst + ".part"
    try:
        _copy_file(src, part, progress=progress, on_file=None)
        os.replace(part, dst)
    except BaseException:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise
    if on_file:
        on_file()


def _copy_tree(src, dst, replace=False, progress=None, on_file=None, state=None,
               on_cur=None, top=None):
    """递归复制。不用 shutil.copytree：它在 FAT 卡上会因 copystat 报错半途而废。
    replace=True：目标里同名文件覆盖；同名文件夹合并（保留目标里多出来的文件）。
    state 记录本次新建的文件 / 目录，取消时只清理这些，不动目标里原有内容。
    on_cur(rel) 在开始写每个文件前调用，rel 是相对 top（复制源根）的路径。"""
    if state is None:
        state = {"files": [], "dirs": []}
    if top is None:
        top = src
    existed = os.path.isdir(dst)
    os.makedirs(dst, exist_ok=True)
    if not existed and dst not in state["dirs"]:
        state["dirs"].append(dst)
    # 目标目录现有项按小写建索引：同名文件夹 / 文件只差大小写时并进已有那个
    child = {}
    try:
        for e in os.listdir(dst):
            child[e.lower()] = e
    except OSError:
        pass
    for entry in os.scandir(src):
        s = entry.path
        d = os.path.join(dst, child.get(entry.name.lower(), entry.name))
        try:
            if entry.is_dir(follow_symlinks=False):
                if replace and os.path.exists(d) and not os.path.isdir(d):
                    os.remove(d)
                if not os.path.exists(d):
                    child[entry.name.lower()] = entry.name
                _copy_tree(s, d, replace, progress=progress, on_file=on_file, state=state,
                           on_cur=on_cur, top=top)
            elif entry.is_file(follow_symlinks=False):
                if on_cur:
                    try:
                        on_cur(os.path.relpath(s, top))
                    except Exception:
                        on_cur(entry.name)
                if replace and os.path.isdir(d) and not os.path.islink(d):
                    shutil.rmtree(d)
                if not replace:
                    if not os.path.exists(d):
                        state["files"].append(d)
                    _copy_file(s, d, progress=progress, on_file=on_file)
                else:
                    existed_file = os.path.exists(d)
                    if not existed_file:
                        state["files"].append(d)
                    _copy_file_atomic(s, d, progress=progress, on_file=on_file)
        except TransferCanceled:
            raise
        except OSError:
            continue  # 单个坏文件跳过，别让整次复制白干


def _cleanup_created(state):
    for f in reversed(state.get("files") or []):
        try:
            if os.path.exists(f):
                os.remove(f)
        except OSError:
            pass
    for d in reversed(state.get("dirs") or []):
        try:
            if os.path.isdir(d):
                os.rmdir(d)
        except OSError:
            pass


def transfer(src, dest_dir, move=False, mode="keep", progress=None, on_file=None,
             on_cur=None):
    """把 src（文件或目录）搬进 dest_dir。返回最终文件名；mode=skip 跳过时返回 None。
    mode: keep=重名自动改成 xxx (1)；replace=覆盖同名文件（文件夹合并）；skip=重名跳过。
    取消（TransferCanceled）时清理本次写出的半成品，源文件原样保留。"""
    if mode not in ("keep", "replace", "skip"):
        mode = "keep"
    name = os.path.basename(src.rstrip(os.sep))
    # 仅英文大小写不同也视为同一个名字：GBA 和 gba 是同一个文件夹 / 文件
    actual = _ci_lookup(dest_dir, name)
    dest = os.path.join(dest_dir, actual if actual is not None else name)
    same_self = actual is not None and os.path.realpath(src) == os.path.realpath(dest)
    if same_self:
        if mode == "skip":
            return None
        if mode == "replace":
            return actual                # 自己覆盖自己：什么都不用做
        dest = _unique_path(os.path.join(dest_dir, name))
    else:
        conflict = (actual is not None
                    or _ci_lookup(dest_dir, name + ".part") is not None)
        if conflict:
            if mode == "skip":
                return None
            if mode == "keep":
                dest = _unique_path(os.path.join(dest_dir, name))
    is_dir = os.path.isdir(src)
    if move and not os.path.exists(dest) and not os.path.exists(dest + ".part"):
        try:
            os.rename(src, dest)  # 同一分区：改名即可，零拷贝
            return os.path.basename(dest)
        except OSError:
            pass  # 跨分区（卡1 <-> 卡2）：退化成复制 + 删源
    if is_dir:
        if mode == "replace" and os.path.exists(dest) and not os.path.isdir(dest):
            os.remove(dest)
        state = {"files": [], "dirs": []}
        try:
            _copy_tree(src, dest, replace=(mode == "replace"), progress=progress,
                       on_file=on_file, state=state, on_cur=on_cur, top=src)
        except TransferCanceled:
            _cleanup_created(state)
            raise
    else:
        if on_cur:
            on_cur(name)
        if mode == "replace" and os.path.isdir(dest) and not os.path.islink(dest):
            shutil.rmtree(dest)
        dest_existed = os.path.exists(dest)
        try:
            if mode == "replace":
                _copy_file_atomic(src, dest, progress=progress, on_file=on_file)
            else:
                _copy_file(src, dest, progress=progress, on_file=on_file)
        except TransferCanceled:
            if not dest_existed:
                try:
                    if os.path.exists(dest):
                        os.remove(dest)
                except OSError:
                    pass
            raise
    if move:
        if is_dir:
            shutil.rmtree(src)
        else:
            os.remove(src)
    return os.path.basename(dest)


# ---------- 登录 ----------
def check_auth(handler):
    """返回 True 表示已登录。Cookie 或 Basic Auth 都接受。"""
    if not USER and not PASSWORD:
        return True  # 未设置账号密码 -> 免登录
    # 本机掌机菜单（下屏 HUD）走 127.0.0.1 调状态/控制接口：免登录（远程访问仍要认证）
    if (getattr(handler, "client_address", ("", 0))[0] in ("127.0.0.1", "::1")
            and getattr(handler, "path", "").startswith("/api/hud/")):
        return True
    cookie = handler.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("session="):
            tok = part.split("=", 1)[1]
            if tok in SESSIONS:
                SESSIONS[tok] = (SESSIONS[tok][0], __import__("time").time())
                return True
    auth = handler.headers.get("Authorization", "")
    if auth.startswith("Basic "):
        import base64
        try:
            u, p = base64.b64decode(auth[6:]).decode().split(":", 1)
            if u == USER and p == PASSWORD:
                return True
        except Exception:
            pass
    return False


def ask_auth(handler):
    handler.send_response(401)
    handler.send_header("WWW-Authenticate", 'Basic realm="CananaFileManager"')
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.end_headers()
    handler.wfile.write(b"<h1>401 Unauthorized</h1>")


# ---------- 页面 ----------
def local_addresses():
    """本机所有可访问的 IPv4（掌机 Python 没有 getifaddrs，用 ip 命令）。"""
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



# ---------- 页面模板 / page templates ----------
# 页面模板（占位符：@@ROOTS@@ @@ROWS@@ @@SHARE@@ 等）。
TPL_ZH = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>香蕉全能管理器</title><script>try{if(localStorage.getItem('bfm_theme')==='1')
 document.documentElement.className='dark'}catch(e){}</script><style>
*{box-sizing:border-box}body{margin:0;font:14px -apple-system,system-ui,sans-serif;background:#f5f6f8;color:#222}
header{background:#1b1f24;color:#fff;padding:10px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header h1{font-size:16px;margin:0 12px 0 0}.root{color:#9fb4c9;text-decoration:none;padding:5px 10px;border-radius:5px}
header .sp{flex:1}
header .root:hover{color:#fff}
.root.active,header .libtag{background:#3a7bd5;color:#fff;padding:5px 10px;border-radius:5px}
.logout{margin-left:auto;color:#9fb4c9}
main{max-width:1100px;margin:20px auto;padding:0 16px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0;align-items:center}
.bar input,.bar button{padding:7px 10px;font-size:13px;border:1px solid #ccd2da;border-radius:5px;background:#fff}
.bar button{cursor:pointer;background:#eef2f6}.bar button.go{background:#3a7bd5;color:#fff;border-color:#3a7bd5}
.bar button.off{color:#aab4bf;background:#f4f6f8;border-color:#e3e8ed;cursor:not-allowed}
.bar .clipinfo{font-size:12px;color:#7a8fa6}
.bar.sbar{margin-top:-4px}
.bar.sbar #sq{flex:1 1 220px;min-width:150px}
.bar.sbar .cb{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:#5a6a7a;cursor:pointer;white-space:nowrap}
.sres{display:none;margin:6px 0 0}
.sres.on{display:block}
.sres-hd{font-size:12.5px;color:#5a6a7a;margin:8px 2px;line-height:1.75}
.sres-hd b{color:#1a4d80}
.sres-hd .x{float:right;font-size:12px;color:#7a8fa6;text-decoration:none}
.sres-hd .x:hover{color:#3a7bd5;text-decoration:underline}
.sres table mark{background:#ffe9a8;color:inherit;border-radius:2px;padding:0 1px}
td.path{color:#7a8fa6;font-size:12px;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* 触屏（手机 / 平板 / 掌机能摸的屏）：控件至少 40px 高，文件列表一条一张卡片 */
#mbar{display:none}
.upbtns{display:contents}
@media (hover:none){a,button,td a.btn{-webkit-tap-highlight-color:rgba(58,123,213,.18)}}
@media (max-width:700px){
 header{position:sticky;top:0;z-index:60;padding:8px 12px;gap:8px}
 header h1{font-size:14.5px}
 header .root,header .libtag{padding:7px 9px;font-size:13px}
}
@media (max-width:760px){
 body{font-size:15px;-webkit-text-size-adjust:100%}
 main{margin:12px auto 92px;padding:0 10px}
 .share{padding:10px 12px;font-size:12.5px;line-height:1.6}
 .share .hint{display:none}
 .bar{gap:8px;margin:10px 0}
 .bar input,.bar button{padding:10px 12px;font-size:14px;min-height:44px;border-radius:8px}
 .bar input#nd{flex:1 1 120px;min-width:100px}
 .bar .droptip,.bar .clipinfo{display:none}
 #sq{font-size:15px}
 .crumb{white-space:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;padding-bottom:2px;font-size:13px}
 main>table{display:block;width:100%;background:transparent;box-shadow:none;border-radius:0}
 main>table thead{display:none}
 main>table tbody,main>table tr,main>table td{display:block}
 main>table tr{background:#fff;border:1px solid #e6ebf1;border-radius:12px;padding:11px 12px 9px;margin-bottom:10px}
 main>table td{border:0;padding:0}
 main>table td:nth-child(2){font-size:15.5px;line-height:1.45;word-break:break-all}
 main>table td.size,main>table td.date{display:inline-block;font-size:12px;color:#8b9aab;margin:3px 12px 0 0}
 main>table td.ops{display:flex;flex-wrap:wrap;gap:8px;margin-top:9px;white-space:normal;text-align:left}
 main>table td.ops button,main>table td.ops a.btn{flex:1 1 auto;min-height:40px;padding:9px 10px;font-size:13.5px;
  border-radius:9px;text-align:center;margin:0;line-height:20px}
 main>table td.ops button.opc{flex:0 1 auto;min-width:64px}
 #mbar{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:80;background:#fff;
  border-top:1px solid #e2e8ef;padding:8px 10px calc(8px + env(safe-area-inset-bottom));gap:8px;
  box-shadow:0 -4px 16px #0001}
 #mbar button{flex:1;min-height:48px;font-size:14.5px;border:1px solid #ccd2da;border-radius:11px;
  background:#fff;color:#1a4d80;cursor:pointer;font-weight:500}
 #mbar button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
 #mbar button.off{color:#aab4bf;background:#f4f6f8;border-color:#e3e8ed}
 #mbar button:active{transform:scale(.985)}
 .upbtns{display:none}
 .roots2{display:none}
}
html.dark main>table tr{background:#1a212a;border-color:#2c3642}
html.dark #mbar{background:#141a21;border-top-color:#28313c;box-shadow:0 -4px 16px #0006}
html.dark #mbar button{background:#232c37;border-color:#33404e;color:#cfe0f2}
html.dark #mbar button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark #mbar button.off{background:#191f27;color:#5c6a7a;border-color:#28313c}

/* 窄屏（手机 / 竖着拿掌机）：搜索结果改成一条一张卡片，省得五列挤爆 */
@media (max-width:720px){
 #sres .sres-hd{font-size:12px}
 #sres table,#sres tbody,#sres tr,#sres td{display:block}
 #sres thead{display:none}
 #sres tbody tr{background:#fff;border:1px solid #e6ebf1;border-radius:8px;padding:8px 10px 4px;margin-bottom:8px}
 #sres td{border:0;padding:0}
 #sres td:first-child{font-size:13.5px;margin-bottom:2px}
 #sres td.path{max-width:100%;white-space:normal;word-break:break-all;font-size:11.5px;color:#8b9aab;margin-bottom:3px}
 #sres td.size,#sres td.date{display:inline-block;font-size:11.5px;color:#8b9aab;margin-right:10px}
 #sres td.ops{white-space:normal;text-align:left;margin-top:6px;padding-bottom:4px}
 html.dark #sres tbody tr{background:#1a212a;border-color:#2c3642}
}
.droptip{color:#8a97a6;font-size:12px}
.crumb{color:#555;word-break:break-all;margin:10px 0}.crumb a{color:#2c6fbd;text-decoration:none}.sep{margin:0 5px;color:#aaa}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:8px;overflow:hidden;box-shadow:0 1px 3px #0001}
th,td{padding:9px 12px;text-align:left;border-bottom:1px solid #eef0f3}th{background:#f0f3f6;color:#555;font-weight:600}
td.size,td.date{color:#777;white-space:nowrap}.ico{margin-right:7px}td a{color:#1a4d80;text-decoration:none}
td a:hover{text-decoration:underline}.ops{white-space:nowrap;text-align:right}
td button{padding:3px 8px;font-size:12px;border:1px solid #ccd2da;background:#fff;border-radius:4px;cursor:pointer}
td a.btn{display:inline-block;padding:3px 8px;font-size:12px;border:1px solid #ccd2da;background:#fff;border-radius:4px;
 color:#1a4d80;text-decoration:none;margin-right:4px}
td a.btn:hover{background:#eaf2fb;border-color:#a9c6e5}
td button.opc{color:#5a6b7c}td button.opc:hover{background:#f2f6fa;border-color:#a9c6e5}
header .wk{background:#2b333c;color:#cfe0f2;border:1px solid #3d4a58;border-radius:6px;
 padding:5px 10px;font-size:12px;cursor:pointer;white-space:nowrap;font-family:inherit}
header .wk:hover{background:#36404c}header .wk.on{background:#1f6f3f;border-color:#2e8b52;color:#eafaf0}
header .wk.on:hover{background:#25804a}
header .wk.onwarn{background:#6b5010;border-color:#8a6a15;color:#ffe9b0}
header .wk.onwarn:hover{background:#7d5e13}
td button.del{color:#c0392b}.msg{background:#fff8e1;border:1px solid #ffe082;padding:9px 12px;border-radius:6px;margin:10px 0}
small{color:#888}
.share{background:#e8f4ff;border:1px solid #b9d9f5;border-radius:8px;padding:10px 14px;margin:12px 0}
.share b{color:#1a4d80}.share .addr{display:inline-block;background:#fff;border:1px solid #ccd2da;border-radius:5px;
 padding:4px 9px;margin:4px 6px 0 0;font-family:monospace;color:#0b4f8a;cursor:pointer;user-select:all}
.share .addr:hover{background:#f0f7ff}.share .hint{color:#557;font-size:12px;margin-top:6px}
#upbox{position:fixed;right:18px;bottom:18px;width:360px;max-width:calc(100vw - 24px);
 max-height:calc(100vh - 36px);overflow:auto;background:#fff;border:1px solid #d6dde5;
 border-radius:10px;box-shadow:0 8px 28px #0002;padding:12px 14px 13px;font-size:13px;display:none;z-index:99}
#upbox .hd{display:flex;justify-content:space-between;align-items:center;font-weight:600;margin-bottom:8px;color:#333}
#upbox .pct{color:#3a7bd5;font-variant-numeric:tabular-nums}
#upbox .track{height:8px;background:#eef1f4;border-radius:5px;overflow:hidden;contain:paint}
#upbox .fill{height:100%;width:100%;transform:scaleX(0);transform-origin:left center;
 background:linear-gradient(90deg,#3a7bd5,#63abf0);border-radius:5px;
 transition:transform .18s linear;will-change:transform}
#upbox .fn{margin-top:8px;min-height:35px;color:#444;font-size:12px;line-height:1.45;
 display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
 overflow-wrap:anywhere;word-break:break-word}
#upbox .dir{display:block;visibility:hidden;margin-top:3px;height:15px;line-height:15px;color:#7a8fa6;font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#upbox .dir::before{content:'→ '}
#upbox .meta{display:flex;justify-content:space-between;color:#777;font-size:12px;margin-top:4px;
 min-height:17px;line-height:17px;white-space:nowrap;font-variant-numeric:tabular-nums}
#upbox .meta span{min-width:0;overflow:hidden;text-overflow:ellipsis}
#upbox .spd{color:#3a7bd5;font-weight:600}
#upbox .acts{margin-top:10px;text-align:right;display:none}
#upbox .acts button{padding:4px 12px;margin-left:6px;font-size:12px;border:1px solid #9dc3ea;
 background:#fff;color:#1a4d80;border-radius:6px;cursor:pointer;min-width:84px}
#upbox .acts button:hover{background:#eaf2fb}
#upbox .acts #upcancel{border-color:#e0b4b4;color:#c0392b}
#upbox .acts #upcancel:hover{background:#fdf0f0}
#upbox .acts #upcancel.arm{background:#c0392b;border-color:#c0392b;color:#fff}
#upbox .acts #upcancel.arm:hover{background:#a93226}
#rsbox{position:fixed;inset:0;background:rgba(20,30,45,.45);display:none;align-items:center;
 justify-content:center;z-index:310}
#rsbox.on{display:flex}
#rsbox .rs{background:#fff;border-radius:12px;padding:20px 22px 16px;width:520px;max-width:92vw;
 box-shadow:0 18px 50px #0004}
#rsbox .rslist{max-height:46vh;overflow:auto;margin:4px 0 8px}
#rsbox .rli{border:1px solid #e4eaf1;border-radius:8px;padding:9px 11px;margin-bottom:8px;background:#fbfcfe}
#rsbox .rln{font-weight:600;font-size:13px;color:#1a2b3c;word-break:break-all}
#rsbox .rlinfo{font-size:12px;color:#66788a;margin-top:3px;line-height:1.6}
#rsbox .rlb{margin-top:8px;text-align:right}
#rsbox .rlb button{padding:4px 10px;margin-left:6px;font-size:12px;border:1px solid #ccd2da;
 background:#fff;border-radius:5px;cursor:pointer}
#rsbox .rlb button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
#rsbox .rlb button.pri:hover{background:#2f6ac0}
#rsbox .rlb button.warn{color:#c0392b;border-color:#e6c3c3}
#rsbox .rsh{font-size:16px;font-weight:700;color:#1a2b3c;margin-bottom:10px}
#rsbox .rsn{font-family:monospace;background:#f4f7fa;border:1px solid #e2e8ef;border-radius:6px;
 padding:7px 10px;font-size:12px;color:#2b4a67;word-break:break-all;margin-bottom:10px}
#rsbox .rsq{font-size:13px;color:#5a6a7a;margin-bottom:8px;line-height:1.65}
#rsbox .rsb{text-align:right;margin-top:14px}
#rsbox .rsb button{padding:6px 16px;margin-left:8px;font-size:13px;border:1px solid #ccd2da;
 background:#fff;border-radius:6px;cursor:pointer}
#rsbox .rsb button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
#rsbox .rsb button.pri:hover{background:#2f6ac0}
#rsbox .rsb button.warn{color:#c0392b;border-color:#e6c3c3}
#rsbox .rsb button.warn:hover{background:#fdf0f0}
#rsbox .rsl{text-align:right;font-size:12px;margin-top:10px}
#rsbox .rsl a{color:#7a8fa6;text-decoration:none}
#rsbox .rsl a:hover{color:#3a7bd5;text-decoration:underline}
#upbox.done{border-color:#bfe3c3}#upbox.done .fill{background:#43a047}#upbox.done .pct{color:#2e7d32}
#upbox.done .acts{display:block;visibility:hidden}
#upbox .note{margin-top:9px;padding-top:8px;border-top:1px dashed #e6ebf1;color:#7a8fa6;
 font-size:11px;line-height:1.5;min-height:17px}
#upbox .uq{margin-top:9px;padding-top:8px;border-top:1px dashed #e6ebf1;display:none;
 max-height:72px;overflow:auto}
#upbox .qi{display:flex;align-items:baseline;gap:8px;font-size:12px;color:#4a5a6a;padding:2px 0}
#upbox .qi .qn{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#upbox .qi .qp{color:#7a8fa6;font-variant-numeric:tabular-nums;white-space:nowrap}
#upbox .qi.pz .qp{color:#c08a2b}
#opbox{position:fixed;right:14px;bottom:calc(14px + env(safe-area-inset-bottom));width:360px;max-width:calc(100vw - 20px);
 background:#fff;border:1px solid #d6dde5;
 border-radius:10px;box-shadow:0 8px 28px #0002;padding:12px 14px 13px;font-size:13px;display:none;z-index:98}
#opbox .hd{display:flex;justify-content:space-between;align-items:center;font-weight:600;margin-bottom:8px;color:#333}
#opbox .pct{color:#3a7bd5;font-variant-numeric:tabular-nums}
#opbox .track{height:8px;background:#eef1f4;border-radius:5px;overflow:hidden;contain:paint}
#opbox .fill{height:100%;width:100%;transform:scaleX(0);transform-origin:left center;
 background:linear-gradient(90deg,#3a7bd5,#63abf0);border-radius:5px;
 transition:transform .18s linear;will-change:transform}
#opbox .fn{margin-top:8px;color:#444;font-size:12px;line-height:1.45;white-space:normal;
 overflow-wrap:anywhere;word-break:break-word}
#opbox .meta{display:flex;justify-content:space-between;align-items:flex-start;gap:2px 10px;flex-wrap:wrap;color:#777;font-size:12px;margin-top:4px;
 font-variant-numeric:tabular-nums}
#opbox .meta span:first-child{min-width:0;overflow-wrap:anywhere;word-break:break-word}
#opbox .meta span:last-child{flex:none;white-space:nowrap;margin-left:auto}
#opbox .acts{display:none;gap:8px;margin-top:10px}
#opbox .acts button{flex:1 1 0;padding:7px 8px;font-size:12.5px;border:1px solid #ccd2da;border-radius:8px;background:#f4f7fa;color:#33475b;cursor:pointer;font-family:inherit}
#opbox .acts button:hover{background:#e9f0f8}
#opbox .acts button.danger{color:#c0392b;border-color:#e0b4ae}
#opbox .acts button.danger.arm{background:#c0392b;border-color:#c0392b;color:#fff}
#opbox.done{border-color:#bfe3c3}#opbox.done .fill{background:#43a047}#opbox.done .pct{color:#2e7d32}
#opbox.err{border-color:#e6b3ae}#opbox.err .fill{background:#c0392b}#opbox.err .pct{color:#c0392b}
@media (max-width:760px){#opbox{left:8px;right:8px;bottom:calc(76px + env(safe-area-inset-bottom));width:auto;max-width:none}}
#cfbox{position:fixed;inset:0;background:rgba(20,30,45,.45);display:none;align-items:center;
 justify-content:center;z-index:300}
#cfbox.on{display:flex}
#cfbox .cf{background:#fff;border-radius:12px;padding:20px 22px 16px;width:400px;max-width:92vw;
 box-shadow:0 18px 50px #0004}
#cfbox .cfh{font-size:16px;font-weight:700;color:#1a2b3c;margin-bottom:10px}
#cfbox .cfn{font-family:monospace;background:#f4f7fa;border:1px solid #e2e8ef;border-radius:6px;
 padding:7px 10px;font-size:12px;color:#2b4a67;word-break:break-all;margin-bottom:12px}
#cfbox .cfq{font-size:13px;color:#5a6a7a;margin-bottom:8px}
#cfbox .cfx{display:block;font-size:12px;color:#5a6a7a;margin:10px 0 14px;cursor:pointer}
#cfbox .cfa{font-size:12px;margin:-6px 0 10px}
#cfbox .cfa a{color:#b0545a;text-decoration:none}
#cfbox .cfa a:hover{color:#c0392b;text-decoration:underline}
#cfbox .cfb{text-align:right}
#cfbox .cfb button{padding:6px 16px;margin-left:8px;font-size:13px;border:1px solid #ccd2da;
 background:#fff;border-radius:6px;cursor:pointer}
#cfbox .cfb button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
#cfbox .cfb button.pri:hover{background:#2f6ac0}
#pcbox{position:fixed;inset:0;background:rgba(20,30,45,.45);display:none;align-items:center;
 justify-content:center;z-index:305}
#pcbox.on{display:flex}
#pcbox .cf{background:#fff;border-radius:12px;padding:20px 22px 16px;width:450px;max-width:calc(100vw - 20px);
 max-height:calc(100vh - 20px);overflow:auto;box-shadow:0 18px 50px #0004}
#pcbox .cfh{font-size:16px;font-weight:700;color:#1a2b3c;margin-bottom:10px}
#pcbox .cfn{font-family:monospace;background:#f4f7fa;border:1px solid #e2e8ef;border-radius:6px;
 padding:7px 10px;font-size:12px;color:#2b4a67;word-break:break-all;margin-bottom:12px;
 max-height:140px;overflow:auto}
#pcbox .cfq{font-size:13px;color:#5a6a7a;margin-bottom:8px}
#pcbox .cfb{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end}
#pcbox .cfb button{padding:6px 12px;margin-left:0;font-size:13px;border:1px solid #ccd2da;
 background:#fff;border-radius:6px;cursor:pointer}
#pcbox .cfb button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
#pcbox .cfb button.pri:hover{background:#2f6ac0}
#dropov{position:fixed;inset:0;background:rgba(58,123,213,.10);border:3px dashed #3a7bd5;display:none;
 align-items:center;justify-content:center;z-index:200}
#dropov.on{display:flex}
#dropov .box{background:#fff;border:1px solid #cfe0f2;border-radius:14px;padding:24px 34px;text-align:center;
 box-shadow:0 12px 40px #0003;color:#1a4d80;font-size:16px;font-weight:600;pointer-events:none}
#dropov .box small{display:block;margin-top:8px;color:#7a8fa6;font-weight:400;font-size:12px}
/* ---------- 深色主题：html.dark 由页面顶部的内联脚本按 localStorage 先挂上，避免闪白 ---------- */
html.dark body{background:#12161c;color:#dfe6ee}
html.dark header{background:#0e1218}
html.dark .root.active,html.dark header .libtag{background:#2f6ac0}
html.dark .bar input,html.dark .bar button{background:#1e2731;border-color:#2f3a47;color:#dfe6ee}
html.dark .bar button{background:#222b36}
html.dark .bar button.go{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark .bar button.off{background:#191f27;color:#5c6a7a;border-color:#28313c}
html.dark .bar .clipinfo{color:#7d8fa3}
html.dark table{background:#1a212a;box-shadow:none}
html.dark th{background:#222b36;color:#a9b7c6}
html.dark th,html.dark td{border-bottom-color:#28313c}
html.dark td.size,html.dark td.date{color:#8b9aab}
html.dark td a{color:#7fb2e5}
html.dark td a.btn,html.dark td button{background:#232c37;border-color:#33404e;color:#cfe0f2}
html.dark td a.btn{color:#9fc8f0}
html.dark td a.btn:hover,html.dark td button.opc:hover{background:#2b3746;border-color:#44586b}
html.dark td button.del{color:#ef8a80}
html.dark .crumb,.html.dark .crumb .sep{color:#93a3b5}
html.dark .crumb a{color:#7fb2e5}
html.dark .share{background:#18222e;border-color:#2b3a4a}
html.dark .share b{color:#9fc8f0}
html.dark .share .addr{background:#1e2833;border-color:#32404f;color:#a8cdf0}
html.dark .share .hint{color:#8b9aab}
html.dark .msg{background:#2b2718;border-color:#5a4c1f;color:#f0e0b8}
html.dark small,html.dark .droptip{color:#6f7f90}
html.dark header .wk{background:#1e2731;color:#cfe0f2;border-color:#33404e}
html.dark header .wk:hover{background:#27323e}
html.dark header .wk.on{background:#1f6f3f;border-color:#2e8b52;color:#eafaf0}
html.dark header .wk.onwarn{background:#4a3a0f;border-color:#6b5416;color:#ffe9b0}
html.dark #upbox{background:#1a212a;border-color:#2c3642;box-shadow:0 10px 30px #0007}
html.dark #upbox .hd{color:#dfe6ee}
html.dark #upbox .track{background:#232c37}
html.dark #upbox .fn{color:#c7d3df}
html.dark #upbox .dir{color:#7d8fa3}
html.dark #upbox .meta{color:#8b9aab}
html.dark #upbox .note{color:#7d8fa3;border-top-color:#28313c}
html.dark #upbox .uq{border-top-color:#28313c}
html.dark #upbox .qi{color:#a9b7c6}
html.dark #upbox .acts button{background:#232c37;border-color:#34506b;color:#9fc8f0}
html.dark #upbox .acts #upcancel{border-color:#5a3a3a;color:#ef8a80}
html.dark #upbox .acts #upcancel.arm{background:#a93226;border-color:#a93226;color:#fff}
html.dark #opbox{background:#1a212a;border-color:#2c3642;box-shadow:0 10px 30px #0007}
html.dark #opbox .hd{color:#dfe6ee}
html.dark #opbox .track{background:#232c37}
html.dark #opbox .fn{color:#c7d3df}
html.dark #opbox .meta{color:#8b9aab}
html.dark #opbox .acts button{background:#232c37;border-color:#33404e;color:#cfe0f2}
html.dark #opbox .acts button:hover{background:#2b3746}
html.dark #opbox .acts button.danger{color:#ef8a80;border-color:#5a3a3a}
html.dark #opbox .acts button.danger.arm{background:#a93226;border-color:#a93226;color:#fff}
html.dark #rsbox,html.dark #cfbox{background:rgba(4,7,10,.62)}
html.dark #rsbox .rs,html.dark #cfbox .cf{background:#1a212a;box-shadow:0 18px 50px #0009}
html.dark #rsbox .rsh,html.dark #cfbox .cfh{color:#eaf0f6}
html.dark #rsbox .rli{background:#1e2731;border-color:#2f3a47}
html.dark #rsbox .rln{color:#eaf0f6}
html.dark #rsbox .rlinfo{color:#93a3b5}
html.dark #rsbox .rsq,html.dark #cfbox .cfq,html.dark #cfbox .cfx{color:#a9b7c6}
html.dark #rsbox .rsn,html.dark #cfbox .cfn{background:#131a22;border-color:#2c3642;color:#a8cdf0}
html.dark #rsbox .rlb button,html.dark #rsbox .rsb button,html.dark #cfbox .cfb button{
 background:#232c37;border-color:#33404e;color:#dfe6ee}
html.dark #rsbox .rlb button.pri,html.dark #rsbox .rsb button.pri,html.dark #cfbox .cfb button.pri{
 background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark #rsbox .rlb button.pri:hover,html.dark #cfbox .cfb button.pri:hover{background:#2f6ac0}
html.dark #rsbox .rlb button.warn,html.dark #rsbox .rsb button.warn{color:#ef8a80;border-color:#5a3a3a}
html.dark #rsbox .rsl a{color:#7d8fa3}
html.dark #cfbox .cfa a{color:#ef8a80}
html.dark #pcbox{background:rgba(4,7,10,.62)}
html.dark #pcbox .cf{background:#1a212a;box-shadow:0 18px 50px #0009}
html.dark #pcbox .cfh{color:#eaf0f6}
html.dark #pcbox .cfn{background:#131a22;border-color:#2c3642;color:#a8cdf0}
html.dark #pcbox .cfq{color:#a9b7c6}
html.dark #pcbox .cfb button{background:#232c37;border-color:#33404e;color:#dfe6ee}
html.dark #pcbox .cfb button.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark #pcbox .cfb button.pri:hover{background:#2f6ac0}
html.dark #dropov{background:rgba(58,123,213,.16)}
html.dark #dropov .box{background:#1a212a;border-color:#32404f;color:#9fc8f0;box-shadow:0 12px 40px #0007}
html.dark #dropov .box small{color:#7d8fa3}
html.dark .sres-hd{color:#93a3b5}
html.dark .sres-hd b{color:#9fc8f0}
html.dark .sres-hd .x{color:#7d8fa3}
html.dark .sres table mark{background:#6b5416;color:#ffe9b0}
html.dark td.path{color:#8b9aab}
html.dark .bar.sbar .cb{color:#8b9aab}
/* 排序（点表头，手机用旁边的选择框）和多选，一次打包 / 复制 / 移动 / 删除 */
th.sort{cursor:pointer;user-select:none;white-space:nowrap}
th.sort:hover,th.sort.on{color:#1a4d80}
th.sort.on[data-dir=asc]::after{content:" ▲";font-size:10px}
th.sort.on[data-dir=desc]::after{content:" ▼";font-size:10px}
th.s,td.s{width:34px;text-align:center;padding-left:8px;padding-right:4px}
td.s input.ck{width:17px;height:17px;cursor:pointer;vertical-align:-3px}
tr.picked{background:#eaf4ff}
tr.picked td{border-bottom-color:#d3e6fb}
html.dark tr.picked{background:#1d2c3d}
html.dark tr.picked td{border-bottom-color:#28425c}
html.dark th.sort:hover,html.dark th.sort.on{color:#9fc7ee}
.bar select{padding:7px 8px;font-size:13px;border:1px solid #ccd2da;border-radius:5px;background:#fff;color:#222}
.selbar{display:none;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0;padding:8px 10px;
 background:#eaf4ff;border:1px solid #b9d9f5;border-radius:8px}
.selbar.on{display:flex}
.selinfo{font-size:12.5px;color:#1a4d80;margin-right:auto}
.selbar button{padding:6px 10px;font-size:12.5px;border:1px solid #ccd2da;border-radius:5px;background:#fff;cursor:pointer}
.selbar button:hover{background:#f2f6fa;border-color:#a9c6e5}
.selbar button.del{color:#c0392b}
html.dark .selbar{background:#16222f;border-color:#28425c}
html.dark .selinfo{color:#9fc7ee}
html.dark .selbar button{background:#232c37;border-color:#33404e;color:#cfe0f2}
html.dark .bar select{background:#232c37;border-color:#33404e;color:#cfe0f2}
@media (max-width:760px){
 .bar select{min-height:44px;font-size:14px;border-radius:8px}
 main>table td.s{float:right;width:auto;margin:-2px -4px 0 8px;padding:0}
 main>table td.s input.ck{width:22px;height:22px;vertical-align:-5px}
 #selbar.on{position:fixed;left:0;right:0;bottom:0;z-index:81;margin:0;border:0;border-radius:0;
  border-top:1px solid #e2e8ef;padding:8px 10px calc(8px + env(safe-area-inset-bottom));
  background:#fff;box-shadow:0 -4px 16px #0001}
 #selbar button{flex:1 1 auto;min-height:44px;font-size:13.5px;border-radius:10px}
 #selinfo{width:100%;margin:0 0 2px}
 body.selmode #mbar{display:none}
 html.dark #selbar.on{background:#141a21;border-top-color:#28313c;box-shadow:0 -4px 16px #0006}
}
/* ============ v1.0.23：MT 风格排版 / 右键菜单 / 框选 / 文本文件在线编辑 ============ */
header nav.tabs{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header .hver{color:#8ea3b8;font-size:12px;white-space:nowrap;padding:0 4px;user-select:none;letter-spacing:.2px}
main{max-width:1024px}
main>table{background:#fff;border:1px solid #e6ebf1;border-radius:12px;border-collapse:separate;border-spacing:0;
 box-shadow:0 2px 10px #0b254508;overflow:hidden}
main>table th{padding:10px 12px;background:#f3f6f9;color:#5b6b7c;font-size:12.5px;font-weight:600;border-bottom:1px solid #e6ebf1}
main>table td{padding:9px 12px;border-bottom:1px solid #f0f3f6;vertical-align:middle}
main>table tbody tr:last-child td{border-bottom:0}
main>table tbody tr[data-p]:hover{background:#f4f9ff}
main>table tbody tr.picked{background:#e8f3ff}
main>table tbody tr.picked td:first-child{box-shadow:inset 3px 0 0 #3a7bd5}
main>table td:nth-child(2){font-weight:500}
main>table td:nth-child(2) a{color:#17406b;vertical-align:middle}
main>table td:nth-child(2) a.txlink::after{content:" ✎";font-size:11px;color:#8aa0b5}
main>table .ico{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;margin-right:9px;
 border-radius:8px;background:#eef4fb;font-size:16px;line-height:1;vertical-align:middle}
main>table td.size{color:#6b7c8f;font-variant-numeric:tabular-nums}
main>table td.date{color:#8595a7;font-variant-numeric:tabular-nums}
main>table td.ops button,main>table td.ops a.btn{padding:3px 8px;margin:0 0 0 4px;font-size:12px;line-height:1.5;
 border:1px solid #d7dee6;border-radius:6px;background:#fff;color:#33506b;vertical-align:middle}
main>table td.ops button:hover,main>table td.ops a.btn:hover{background:#eaf3fd;border-color:#a9c6e5}
main>table td.ops button.edit{color:#1a6b3c;border-color:#cfe6d6;background:#f6fcf8}
main>table td.ops button.edit:hover{background:#e8f7ee;border-color:#9fd3b1}
main>table td.ops button.del{color:#c0392b}
main>table td.ops button.del:hover{background:#fdf0f0;border-color:#e6b3ae}
html.dark header .hver{color:#8b9aab}
html.dark main>table{background:#1a212a;border-color:#2c3642;box-shadow:none}
html.dark main>table th{background:#222b36;color:#a9b7c6;border-bottom-color:#28313c}
html.dark main>table td{border-bottom-color:#242e3a}
html.dark main>table tbody tr[data-p]:hover{background:#1e2a38}
html.dark main>table tbody tr.picked{background:#1d2c3d}
html.dark main>table td:nth-child(2) a{color:#9fc8f0}
html.dark main>table .ico{background:#232f3d}
html.dark main>table td.ops button,html.dark main>table td.ops a.btn{background:#232c37;border-color:#33404e;color:#cfe0f2}
html.dark main>table td.ops button:hover,html.dark main>table td.ops a.btn:hover{background:#2b3746;border-color:#44586b}
html.dark main>table td.ops button.edit{color:#8fd9a8;border-color:#2e5a3d;background:#1b2a22}
html.dark main>table td.ops button.del{color:#ef8a80}
/* 右键菜单 */
#ctx{position:fixed;z-index:420;display:none;min-width:188px;max-width:280px;padding:5px;background:#fff;
 border:1px solid #d9e1ea;border-radius:11px;box-shadow:0 12px 34px #0b254526;font-size:13.5px;color:#22313f;user-select:none}
#ctx.on{display:block}
#ctx .ct{font-size:11.5px;color:#8b9aab;padding:4px 10px 5px;max-width:250px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#ctx .ci{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:7px;cursor:pointer;white-space:nowrap}
#ctx .ci:hover{background:#edf5ff}
#ctx .ci .ic{width:20px;text-align:center;font-size:15px;flex:none}
#ctx .ci .lb{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}
#ctx .ci.danger{color:#c0392b}
#ctx .ci.danger:hover{background:#fdf0f0}
#ctx .ci.off{color:#a9b6c4;cursor:default;pointer-events:none}
#ctx .sep{height:1px;background:#edf1f5;margin:5px 6px}
html.dark #ctx{background:#1a212a;border-color:#2c3642;color:#dfe6ee;box-shadow:0 12px 34px #0009}
html.dark #ctx .ci:hover{background:#223040}
html.dark #ctx .ci.danger:hover{background:#3a2020}
html.dark #ctx .sep{background:#273240}
/* 框选 */
#boxsel{position:fixed;display:none;z-index:410;border:1px solid #3a7bd5;background:rgba(58,123,213,.12);
 border-radius:3px;pointer-events:none}
#boxsel.on{display:block}
html.boxing,html.boxing *{user-select:none !important;-webkit-user-select:none !important}
html.dark #boxsel{border-color:#6ea8f0;background:rgba(110,168,240,.16)}
/* 文本文件在线编辑 */
#txbox{position:fixed;inset:0;z-index:450;display:none;align-items:center;justify-content:center;background:rgba(12,20,30,.5);padding:18px}
#txbox.on{display:flex}
#txbox .tx{display:flex;flex-direction:column;width:960px;max-width:100%;height:78vh;max-height:100%;background:#fff;
 border:1px solid #d6dde5;border-radius:14px;box-shadow:0 22px 60px #0006;overflow:hidden}
#txbox .txh{display:flex;align-items:center;gap:8px;padding:10px 12px;background:#f3f6f9;border-bottom:1px solid #e2e8ef;flex:none}
#txbox .txico{font-size:18px;flex:none}
#txbox .txname{font-weight:600;font-size:14.5px;color:#1a2b3c;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
#txbox .txmeta{font-size:12px;color:#7a8fa6;white-space:nowrap;flex:none}
#txbox .txsp{flex:1}
#txbox .txb{padding:6px 12px;font-size:13px;border:1px solid #ccd2da;border-radius:8px;background:#fff;color:#2b3e50;
 cursor:pointer;font-family:inherit;flex:none}
#txbox .txb:hover{background:#eef4fa}
#txbox .txb.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
#txbox .txb.pri:hover{background:#2f6ac0}
#txbox .txb.on{background:#1f6f3f;border-color:#1f6f3f;color:#fff}
#txbox .txb[disabled]{opacity:.55;cursor:default}
#txbox .txb2{flex:1;display:flex;min-height:0;background:#fbfcfe}
#txbox .txgutter{flex:none;padding:12px 8px 12px 10px;text-align:right;min-width:46px;overflow:hidden;white-space:pre;
 font:14px/1.55 ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",Menlo,monospace;color:#9aa9b8;background:#f1f4f8;
 border-right:1px solid #e4e9ef;user-select:none}
#txbox #txedit{flex:1;min-width:0;padding:12px 14px;border:0;outline:0;resize:none;background:transparent;color:#1d2b39;
 font:14px/1.55 ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",Menlo,monospace;white-space:pre;overflow:auto;tab-size:4}
#txbox #txview{display:none;flex:1;min-width:0;padding:14px 22px;overflow:auto;font-size:14.5px;line-height:1.7;color:#22313f}
#txbox.view #txedit,#txbox.view .txgutter{display:none}
#txbox.view #txview{display:block}
#txbox #txview h1,#txbox #txview h2,#txbox #txview h3{margin:.7em 0 .4em;line-height:1.35;color:#16283a}
#txbox #txview h1{font-size:1.6em;border-bottom:1px solid #e4e9ef;padding-bottom:.25em}
#txbox #txview h2{font-size:1.32em;border-bottom:1px solid #eef1f5;padding-bottom:.2em}
#txbox #txview h3{font-size:1.14em}
#txbox #txview p{margin:.55em 0}
#txbox #txview ul,#txbox #txview ol{margin:.5em 0;padding-left:1.6em}
#txbox #txview li{margin:.18em 0}
#txbox #txview code{background:#eef2f7;padding:1px 5px;border-radius:4px;font-family:ui-monospace,Consolas,monospace;font-size:.92em}
#txbox #txview pre{background:#f1f4f8;border:1px solid #e2e8ef;border-radius:8px;padding:10px 12px;overflow:auto}
#txbox #txview pre code{background:none;padding:0}
#txbox #txview blockquote{margin:.6em 0;padding:4px 12px;border-left:4px solid #b9d3ee;background:#f4f8fd;color:#4a5f73;border-radius:0 6px 6px 0}
#txbox #txview hr{border:0;border-top:1px solid #e2e8ef;margin:1em 0}
#txbox #txview a{color:#2c6fbd}
#txbox #txview table{border-collapse:collapse;margin:.6em 0;box-shadow:none;border-radius:0}
#txbox #txview th,#txbox #txview td{border:1px solid #dde4ec;padding:5px 9px}
#txbox #txview th{background:#f1f5fa}
#txbox .txf{display:flex;justify-content:space-between;gap:10px;padding:7px 12px;font-size:12px;color:#7a8fa6;
 background:#f3f6f9;border-top:1px solid #e2e8ef;flex:none;white-space:nowrap;overflow:hidden}
#txbox #txdirty{color:#8da0b2}
#txbox #txdirty.on{color:#c0392b;font-weight:600}
html.dark #txbox{background:rgba(2,6,10,.66)}
html.dark #txbox .tx{background:#151c24;border-color:#2c3642}
html.dark #txbox .txh,html.dark #txbox .txf{background:#1a222c;border-color:#28313c}
html.dark #txbox .txname{color:#e6edf5}
html.dark #txbox .txb{background:#232c37;border-color:#33404e;color:#dfe6ee}
html.dark #txbox .txb:hover{background:#2b3746}
html.dark #txbox .txb.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark #txbox .txb2{background:#12181f}
html.dark #txbox .txgutter{background:#18202a;border-right-color:#28313c;color:#5f7184}
html.dark #txbox #txedit{color:#dbe4ee}
html.dark #txbox #txview{color:#d5dfe9}
html.dark #txbox #txview h1,html.dark #txbox #txview h2,html.dark #txbox #txview h3{color:#eaf1f8}
html.dark #txbox #txview h1,html.dark #txbox #txview h2{border-bottom-color:#28313c}
html.dark #txbox #txview code{background:#232d39}
html.dark #txbox #txview pre{background:#18212b;border-color:#28313c}
html.dark #txbox #txview blockquote{background:#1a2430;border-left-color:#3a6ea5;color:#a9bbcd}
html.dark #txbox #txview th,html.dark #txbox #txview td{border-color:#2c3642}
html.dark #txbox #txview th{background:#202a35}
html.dark #txbox #txview a{color:#7fb2e5}
/* 手机竖屏：MT 风格紧凑列表 + 底栏 */
@media (max-width:760px){
 header{flex-wrap:wrap;gap:6px 8px;padding:7px 10px}
 header h1{font-size:14.5px;margin:0;flex:1 1 auto;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
 header .hver{display:none}
 header .sp{display:none}
 header nav.tabs{order:5;flex:1 1 100%;display:flex;flex-wrap:nowrap;gap:6px;overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none;padding:1px 0}
 header nav.tabs::-webkit-scrollbar{display:none}
 header nav.tabs .root,header nav.tabs .libtag{flex:0 0 auto;padding:6px 10px;font-size:12.5px;border-radius:8px;white-space:nowrap}
 header #wk,header #th{flex:0 0 auto;padding:6px 8px;font-size:12px;border-radius:8px}
 main{margin:8px auto 88px;padding:0 10px;max-width:100%}
 .share{padding:8px 10px;font-size:12px;line-height:1.55}
 .share .addr{font-size:11px;padding:3px 6px}
 .bar{gap:6px;margin:8px 0}
 .bar input,.bar button{min-height:40px;padding:8px 8px;font-size:13px;border-radius:9px}
 .bar select{min-height:40px;padding:6px 8px;font-size:13px;border-radius:9px}
 .bar input#nd{display:none}
 .bar.sbar{margin-top:-2px}
 .bar.sbar #sq{flex:1 1 100%;min-width:0}
 main>table{display:block;width:100%;background:#fff;border:1px solid #e6ebf1;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px #0b254508}
 main>table thead{display:none}
 main>table tbody{display:block}
 main>table tr{display:grid;grid-template-columns:34px minmax(0,1fr) auto;grid-template-areas:"s n n" "s m m";
  column-gap:6px;row-gap:1px;align-items:center;padding:9px 12px 8px 4px;margin:0;background:#fff;border:0;
  border-bottom:1px solid #f0f3f6;border-radius:0}
 main>table tr:last-child{border-bottom:0}
 main>table tr.up{background:#f7f9fc}
 main>table tr.picked{background:#e8f3ff}
 main>table tr[data-p]{cursor:pointer;-webkit-tap-highlight-color:rgba(58,123,213,.08)}
 main>table td{display:block;border:0;padding:0}
 main>table td.s{grid-area:s;text-align:center;align-self:center}
 main>table td.s input.ck{width:20px;height:20px;margin:0;vertical-align:middle}
 main>table td:nth-child(2){grid-area:n;font-size:15px;line-height:1.4;word-break:break-all;min-width:0}
 main>table td:nth-child(2) .ico{width:34px;height:34px;font-size:18px;border-radius:10px;margin-right:9px}
 main>table td:nth-child(2) a{display:inline-block;padding:2px 0;vertical-align:middle}
 main>table td.size{grid-area:m;justify-self:start;margin:0;padding-left:43px;font-size:12px;color:#8796a8;white-space:nowrap}
 main>table td.date{grid-area:m;justify-self:end;margin:0;font-size:12px;color:#8796a8;white-space:nowrap}
 main>table td.ops{display:none}
 #selbar.on{gap:6px;padding:8px 10px calc(8px + env(safe-area-inset-bottom))}
 #selbar button{flex:1 1 0;min-width:0;padding:8px 4px;min-height:46px;font-size:13px;border-radius:10px}
 #selinfo{flex:1 1 100%}
 #txbox{padding:0}
 #txbox .tx{width:100%;height:100%;max-width:none;max-height:none;border-radius:0;border:0}
 #txbox .txh{padding:8px;gap:5px}
 #txbox .txname{font-size:13.5px}
 #txbox .txmeta{display:none}
 #txbox .txb{padding:6px 9px;font-size:12.5px;border-radius:8px}
 #txbox #txedit{font-size:13px;padding:10px}
 #txbox .txgutter{font-size:13px;padding:10px 6px;min-width:38px}
 #txbox #txview{padding:12px 14px}
}
html.dark main>table tr{background:#1a212a;border-bottom-color:#242e3a}
html.dark main>table tr.up{background:#1e2631}
html.dark main>table tr.picked{background:#1d2c3d}
</style></head><body>
<header><h1>🍌 香蕉全能管理器</h1><nav class="tabs"><span class="libtag">📁 文件管理</span><a class="root" href="@@LIBLINK@@" title="游戏管理">🎮 游戏管理</a><a class="root" href="@@STORELINK@@" title="商店管理">🛒 商店管理</a><a class="root" href="@@THEMELINK@@" title="主题管理">🎨 主题管理</a></nav><span class="sp"></span><span class="hver" title="CananaFileManager v@@VERSION@@ · Power by acggxx">v@@VERSION@@ · Power by acggxx</span><button id="wk" class="wk"
 onclick="awakeToggle()" title="掌机与网页联动的防休眠开关：可选 10 / 20 / 30 分钟或 不限时倒计时">☕ 防休眠：关</button><button
 id="th" class="wk" onclick="themeToggle()" title="深色 / 浅色主题切换">🌙 深色</button>@@LANGSW@@</header>
<main>
@@SHARE@@
<div class="bar roots2">@@ROOTS2@@</div>
<div class="crumb">@@CRUMBS@@</div>
@@MSG@@
<div class="bar"><span class="upbtns"><button onclick="document.getElementById('u').click()">⬆ 上传文件</button>
<input id="u" type="file" multiple style="display:none" onchange="upload(this)">
<button onclick="document.getElementById('ud').click()">📁 上传文件夹</button>
<input id="ud" type="file" multiple webkitdirectory directory style="display:none" onchange="uploadDir(this)"></span>@@BKBTNS@@
<input id="nd" placeholder="新文件夹名"><button onclick="mkAsk()">新建文件夹</button>
<button id="paste" class="off" disabled onclick="pasteClip()" title="先点某个文件的「复制」或「移动」">📋 粘贴</button>
<button id="clipx" style="display:none" onclick="clipClear()" title="取消这次复制 / 移动并清空剪贴板">✕ 取消</button>
<span id="st"></span></div>
<div class="bar sbar">
<input id="sq" placeholder="🔍 搜索文件名…（含子目录）" autocomplete="off"
 onkeydown="if(event.key==='Enter'){event.preventDefault();doSearch()}else if(event.key==='Escape'){sresClose()}">
<button class="go" onclick="doSearch()">搜索</button>
<label class="cb" title="勾上后从这张卡的最外层开始找，不勾只搜当前目录和它下面的子目录"><input
 type="checkbox" id="sall"> 整张卡</label>
<span id="sst" class="clipinfo"></span>
<select id="sortsel" onchange="sortPick(this.value)" title="这个文件夹怎么排（文件夹总在前面）">
<option value="name:asc">名称 A→Z</option>
<option value="name:desc">名称 Z→A</option>
<option value="size:desc">最大的在前</option>
<option value="size:asc">最小的在前</option>
<option value="time:desc">最新的在前</option>
<option value="time:asc">最旧的在前</option>
</select></div>
<div id="sres" class="sres"></div>
<div id="selbar" class="selbar">
<span id="selinfo" class="selinfo"></span>
<button onclick="selAll()" title="选中当前文件夹里的全部项目">全选</button>
<button onclick="selZip()" title="把选中的都打成一个 zip 下载">⬇ ZIP</button>
<button onclick="selCopy()" title="复制选中的这些：打开目标文件夹再点「📋 粘贴」">复制</button>
<button onclick="selMove()" title="移动选中的这些：打开目标文件夹再点「📋 粘贴」">移动</button>
<button class="del" onclick="selDel()" title="删除选中的全部">删除</button>
<button onclick="selClear()" title="取消选择">取消</button>
</div>
<table><thead><tr><th class="s"><input type="checkbox" id="ckall" title="选中这个文件夹里的全部" onclick="pickAll(this)"></th><th class="sort" data-k="name" onclick="sortBy('name')">名称</th><th class="sort" data-k="size" onclick="sortBy('size')">大小</th><th class="sort" data-k="time" onclick="sortBy('time')">修改时间</th><th style="text-align:right">操作</th></tr></thead>
<tbody>@@ROWS@@</tbody></table>
<p><small>HTTPS 自签证书首次访问请点「高级 → 继续访问」· 单次上传上限 @@MAXUP@@ · 根目录：卡1=/data，卡2=/run/sd2</small></p>
</main>
<div id="mbar"><button class="pri" onclick="document.getElementById('u').click()">⬆ 上传文件</button><button onclick="document.getElementById('ud').click()">📁 文件夹</button><button id="mpaste" class="off" disabled onclick="pasteClip()">📋 粘贴</button></div>
<iframe name="zipframe" id="zipframe" style="display:none" title="ZIP 下载"></iframe>
<div id="upbox">
  <div class="hd"><span id="upt">上传中</span><span class="pct" id="uppct">0%</span></div>
  <div class="track"><div class="fill" id="upfill"></div></div>
  <div class="fn" id="upfn"></div>
  <div class="dir" id="updir"></div>
  <div class="meta"><span id="upsize">0 B / 0 B</span><span class="spd" id="upspd">—</span></div>
  <div class="meta"><span id="upeta"></span><span id="upcnt"></span></div>
  <div id="uq" class="uq"></div>
  <div class="acts"><button id="uppause" onclick="togglePause()">⏸ 暂停上传</button><button id="upcancel" onclick="cancelAll()">✕ 取消上传</button></div>
  <div class="note" id="upnote">可切目录浏览 · 上传不中断 · 多批自动排队 · 暂停后点「继续上传」</div>
</div>
<div id="opbox">
  <div class="hd"><span id="opt">正在移动</span><span class="pct" id="oppct">0%</span></div>
  <div class="track"><div class="fill" id="opfill"></div></div>
  <div class="fn" id="opfn"></div>
  <div class="meta"><span id="opdir"></span><span id="optm"></span></div>
  <div class="meta"><span id="opsize"></span><span id="opspd"></span></div>
  <div class="acts" id="opacts"><button id="oppause" type="button" onclick="opCmd(OP_PAUSED?'resume':'pause')">⏸ 暂停</button><button id="opcancel" type="button" class="danger" onclick="opAskCancel()">✕ 取消复制</button></div>
</div>
<div id="pcbox"><div class="cf">
  <div class="cfh" id="pctitle">⚠️ 目标文件夹里已有同名项</div>
  <div class="cfn" id="pcnames"></div>
  <div class="cfq" id="pcq">要怎么处理？</div>
  <div class="cfb">
    <button onclick="pcDo(null)">取消</button>
    <button onclick="pcDo('skip')">跳过已存在的</button>
    <button onclick="pcDo('keep')">自动改名并存</button>
    <button class="pri" onclick="pcDo('replace')">替换</button>
  </div>
</div></div>
<div id="cfbox"><div class="cf">
  <div class="cfh">⚠️ 文件已存在</div>
  <div class="cfn" id="cfname"></div>
  <div class="cfq">同一个目录下已经有同名文件，要怎么处理？</div>
  <label class="cfx"><input type="checkbox" id="cfall"> 对后续所有冲突文件都用这个选择</label>
  <div class="cfa"><a href="#" onclick="cfAbort();return false">取消整个上传</a></div>
  <div class="cfb">
    <button onclick="cfDo('skip')">跳过这个</button>
    <button onclick="cfDo('keep')">并存（自动改名）</button>
    <button class="pri" onclick="cfDo('replace')">替换</button>
  </div>
</div></div>
<div id="rsbox"><div class="rs">
  <div class="q">
   <div class="rsh">⏸ 有上传任务没传完</div>
   <div class="rslist" id="rslist"></div>
   <div class="rsq">设备上的断点缓存还留着。点「继续传输」会直接打开系统文件框（上次是文件夹就开文件夹框，
    是散文件就开多选框），按上次的目标目录接着传；已经传上去的部分不会重传。</div>
   <div class="rsb"><button class="warn" onclick="rsNoAll()">全都不要，删掉缓存</button></div>
   <div class="rsl"><a href="#" onclick="rsLater();return false">稍后再说</a></div>
  </div>
</div></div>
<div id="dropov"><div class="box">📥 松开即可上传<small>上传到：<b id="dropdir">根目录</b></small></div></div>
<div id="boxsel"></div>
<div id="ctx" role="menu"></div>
<div id="txbox" role="dialog" aria-modal="true">
 <div class="tx">
  <div class="txh">
   <span class="txico" id="txico">📝</span><span class="txname" id="txname"></span><span class="txmeta" id="txmeta"></span>
   <span class="txsp"></span>
   <button id="txprev" class="txb" type="button" onclick="txPreviewToggle()" title="Markdown 预览 / 回到编辑">👁 预览</button>
   <button id="txsave" class="txb pri" type="button" onclick="txSave()" title="保存（Ctrl+S）">💾 保存</button>
   <button class="txb" type="button" onclick="txClose()" title="关闭（Esc）">✕ 关闭</button>
  </div>
  <div class="txb2">
   <div class="txgutter" id="txln" aria-hidden="true">1</div>
   <textarea id="txedit" spellcheck="false" autocomplete="off" autocapitalize="off" wrap="off" placeholder="文件内容…"></textarea>
   <div id="txview" class="txview"></div>
  </div>
  <div class="txf"><span id="txst">就绪</span><span id="txdirty"></span></div>
 </div>
</div>
<script>
let R=@@ROOTJS@@, P=@@PATHJS@@;
/* remember the last folder per card: switching to a card without the current folder goes back there */
try{localStorage.setItem('bfm.lastdir.'+R,P||'')}catch(e){}
const UB=document.getElementById('upbox');
/* 进度条元素只查一次，避免每个进度事件都重排 DOM */
const UE={t:document.getElementById('upt'),pct:document.getElementById('uppct'),
 fill:document.getElementById('upfill'),fn:document.getElementById('upfn'),
 dir:document.getElementById('updir'),
 size:document.getElementById('upsize'),spd:document.getElementById('upspd'),
 eta:document.getElementById('upeta'),cnt:document.getElementById('upcnt'),
 acts:document.querySelector('#upbox .acts'),
 pause:document.getElementById('uppause'),
 cancel:document.getElementById('upcancel'),
 cf:document.getElementById('cfbox'),cfn:document.getElementById('cfname'),
 cfall:document.getElementById('cfall')};
const L={};   /* 上一次写进 DOM 的值：没变化就不碰 DOM，省掉大量重绘 */
function fmt(n){if(n<1024)return n.toFixed(0)+' B';if(n<1048576)return (n/1024).toFixed(1)+' KB';
 if(n<1073741824)return (n/1048576).toFixed(1)+' MB';return (n/1073741824).toFixed(2)+' GB'}
function upUI(o){
 if(o.title!=null&&o.title!==L.title){L.title=o.title;UE.t.textContent=o.title}
 if(o.pct!=null){let x=Math.max(0,Math.min(100,o.pct));
  let pt=Math.floor(x)+'%';if(pt!==L.pt){L.pt=pt;UE.pct.textContent=pt}
  let sx=(x/100).toFixed(3);if(sx!==L.sx){L.sx=sx;UE.fill.style.transform='scaleX('+sx+')'}}
 if(o.fn!=null&&o.fn!==L.fn){L.fn=o.fn;UE.fn.textContent=o.fn;UE.fn.title=o.fn}
 if(o.dir!=null&&o.dir!==L.dir){L.dir=o.dir;UE.dir.textContent=o.dir;UE.dir.title=o.dir;UE.dir.style.visibility=o.dir?'visible':'hidden'}
 if(o.size!=null&&o.size!==L.size){L.size=o.size;UE.size.textContent=o.size}
 if(o.spd!=null&&o.spd!==L.spd){L.spd=o.spd;UE.spd.textContent=o.spd}
 if(o.eta!=null&&o.eta!==L.eta){L.eta=o.eta;UE.eta.textContent=o.eta}
 if(o.cnt!=null&&o.cnt!==L.cnt){L.cnt=o.cnt;UE.cnt.textContent=o.cnt}}

function upload(inp){
 let fs=[...inp.files];if(!fs.length)return;inp.value='';
 /* 续传走自己的临时文件框，这里只管普通上传，互不干扰 */
 enqueue(fs.map(f=>({f:f,sub:''})))}
/* 上传整个文件夹：webkitRelativePath 形如 "照片/2024/a.jpg"，
   去掉文件名后就是要在当前目录里建的子目录结构 */
function uploadDir(inp){
 let fs=[...inp.files];if(!fs.length)return;inp.value='';
 enqueue(fs.map(f=>{
  let r=f.webkitRelativePath||'';
  let a=r.split('/');a.pop();
  return {f:f,sub:a.join('/')}}))}
function ensureDirs(dirs,RB,BASE){
 if(!dirs.length)return Promise.resolve();
 let all=new Set();
 dirs.forEach(d=>{let a=d.split('/').filter(Boolean);
  for(let k=1;k<=a.length;k++)all.add(a.slice(0,k).join('/'))});
 let list=[...all].sort((a,b)=>a.split('/').length-b.split('/').length),chain=Promise.resolve();
 list.forEach(d=>{
  let a=d.split('/'),name=a.pop(),parent=a.join('/');
  let pr=parent?(BASE?BASE+'/'+parent:parent):BASE;
  chain=chain.then(()=>fetch('/mk?root='+encodeURIComponent(RB)+'&p='+encodeURIComponent(pr)
   +'&n='+encodeURIComponent(name)).catch(()=>{}))});
 return chain}
function lsNames(sub,RB,BASE){
 let pp=sub?(BASE?BASE+'/'+sub:sub):BASE;
 return fetch('/ls?root='+encodeURIComponent(RB)+'&p='+encodeURIComponent(pp))
  .then(r=>r.json()).then(j=>new Set((j&&j.ok?(j.names||[]):[]).map(function(n){return String(n).toLowerCase()}))).catch(()=>new Set())}

/* ---------- 复制 / 移动 + 粘贴：掌机内部直接搬，浏览器只发一个请求 ---------- */
const CKEY='bfm_clip';
let CLIP=null,PASTE_BUSY=false;
function clipLoad(){try{let s=localStorage.getItem(CKEY);return s?JSON.parse(s):null}catch(e){return null}}
function clipStore(o){try{
 if(o)localStorage.setItem(CKEY,JSON.stringify(o));else localStorage.removeItem(CKEY)}catch(e){}}
function clipClear(){
 if(!CLIP)return;
 let mv=CLIP.mode==='move';
 CLIP=null;clipStore(null);renderPaste();
 st(mv?'已取消移动':'已取消复制')}
function clipSel(mode,p){
 clipStore(CLIP={mode:mode,root:R,p:p,name:decodeURIComponent(p).split('/').pop(),ts:Date.now()});
 renderPaste();touchAct();
 st((mode==='move'?'已剪切：':'已复制：')+CLIP.name+'　→　打开目标文件夹后点「📋 粘贴」')}
function clipList(){return (CLIP&&(CLIP.paths||(CLIP.p?[CLIP.p]:[])))||[]}
function renderPaste(){
 let b=document.getElementById('paste'),i=document.getElementById('clipinfo'),m=document.getElementById('mpaste');
 let x=document.getElementById('clipx');
 if(!b)return;
 let has=clipList().length>0;
 if(x){x.style.display=has?'':'none';
  if(has)x.textContent=CLIP.mode==='move'?'✕ 取消移动':'✕ 取消复制'}
 if(has){
  b.disabled=false;b.classList.remove('off');
  b.textContent=(CLIP.mode==='move')?'📋 粘贴（移动）':'📋 粘贴';
  b.title=(CLIP.mode==='move'?'移动':'复制')+'：'+CLIP.name;
  if(i)i.textContent='剪贴板：'+(CLIP.mode==='move'?'移动':'复制')+' '+CLIP.name;
 }else{
  b.disabled=true;b.classList.add('off');b.textContent='📋 粘贴';
  b.title='先点某个文件（夹）的「复制」或「移动」';
  if(i)i.textContent=''}
 /* 手机吸底条上的粘贴键跟着一起亮 / 灰 */
 if(m){
  if(has){m.disabled=false;m.classList.remove('off');
   m.textContent=(CLIP.mode==='move')?'📋 粘贴（移动）':'📋 粘贴'}
  else{m.disabled=true;m.classList.add('off');m.textContent='📋 粘贴'}}
}
/* 机内复制 / 移动：右下角进度浮窗 + 重名覆盖询问（切目录不中断，刷新后可自动重新挂上） */
const OE={box:document.getElementById('opbox'),t:document.getElementById('opt'),
 pct:document.getElementById('oppct'),fill:document.getElementById('opfill'),
 fn:document.getElementById('opfn'),dir:document.getElementById('opdir'),
 tm:document.getElementById('optm'),size:document.getElementById('opsize'),
 spd:document.getElementById('opspd'),acts:document.getElementById('opacts'),
 pause:document.getElementById('oppause'),cancel:document.getElementById('opcancel')};
let OP_POLL=null,OP_I=0,OP_TOTAL=0,OP_T0=0,OP_WATCH=false,OP_MV=false,OP_PAUSED=false,OP_ARM=0;
function opActive(){return PASTE_BUSY||OP_WATCH}
function opSetPct(x){
 x=Math.max(0,Math.min(100,x));
 OE.pct.textContent=Math.floor(x)+'%';
 OE.fill.style.transform='scaleX('+(x/100).toFixed(3)+')';
}
function opSyncAct(){
 let active=opActive();
 if(!OE.acts)return;
 OE.acts.style.display=active?'flex':'none';
 if(!active)return;
 let arm=OP_ARM>Date.now();
 if(OE.pause)OE.pause.textContent=OP_PAUSED?'▶ 继续':'⏸ 暂停';
 if(OE.cancel){OE.cancel.textContent=arm?'确认取消？':(OP_MV?'✕ 取消移动':'✕ 取消复制');
  OE.cancel.classList.toggle('arm',arm)}
}
function opCmd(act){
 if(act==='cancel'){OP_ARM=0;opSyncAct()}
 fetch('/api/hud/cmd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({act:act})})
  .then(function(r){return r.json()}).then(function(j){
   if(!j||!j.ok){
    let why=(j&&j.reason)||'';
    st(why==='idle'?'当前没有传输任务':why==='paused'?'已经暂停了':why==='running'?'已经在进行中':'操作没有生效');
    return}
   if(act==='pause'){OP_PAUSED=true;opSyncAct();st('已暂停'+(OP_MV?'移动':'复制'))}
   else if(act==='resume'){OP_PAUSED=false;opSyncAct();st('已继续'+(OP_MV?'移动':'复制'))}
  }).catch(function(){});
}
function opAskCancel(){
 if(!opActive())return;
 if(OP_ARM>Date.now()){OP_ARM=0;opCmd('cancel');return}
 OP_ARM=Date.now()+4000;opSyncAct();
 setTimeout(function(){if(OP_ARM&&Date.now()>=OP_ARM){OP_ARM=0;opSyncAct()}},4050);
}
function opShow(mv,total){
 OP_MV=mv;OP_PAUSED=false;OP_ARM=0;
 OE.box.classList.remove('done','err');OE.box.style.display='block';
 OE.t.textContent=(mv?'正在移动':'正在复制')+' 0 / '+total;
 opSetPct(0);
 OE.fn.textContent='';OE.dir.textContent='→ '+(P?'/'+P:'根目录');OE.tm.textContent='';
 OE.size.textContent='';OE.spd.textContent='';
 OP_I=0;OP_TOTAL=total;OP_T0=Date.now();
 opSyncAct();
}
function opUpdate(j){
 if(!j||j.kind!=='local')return;
 let mv=(j.op==='move');
 OP_MV=mv;OP_PAUSED=(j.state==='paused');
 let bt=Number(j.batch_total||0)||1, bi=Number(j.batch_i||0)||1;
 if(OP_WATCH||!PASTE_BUSY){OP_TOTAL=bt;OP_I=Math.max(1,Math.min(bi,bt))}
 let cur=Number(j.pct||0)||0;
 let y=OP_TOTAL?((((OP_I>0?OP_I-1:0)+cur/100)*100)/OP_TOTAL):0;
 opSetPct(y);
 let pre=OP_PAUSED?'已暂停':(mv?'正在移动':'正在复制');
 OE.t.textContent=pre+' '+Math.max(1,OP_I)+' / '+Math.max(1,OP_TOTAL);
 OE.fn.textContent=j.file||j.name||'';
 OE.dir.textContent='→ /'+(j.dir||'');
 let ft=Number(j.files_total||0), fd=Number(j.files_done||0);
 let s='已处理 '+fmt(j.have||0)+' / '+fmt(j.size||0);
 if(ft>1)s+=' · 文件 '+Math.min(fd,ft)+' / '+ft;
 OE.size.textContent=s;
 if(OP_PAUSED){OE.spd.textContent='已暂停 · 进度保留'}
 else if(j.speed>512){
  let sp='约 '+fmt(j.speed)+'/s';
  if(j.eta!=null){let t=Number(j.eta);
   sp+=' · 剩余约 '+(t>=60?Math.floor(t/60)+' 分 '+Math.round(t%60)+' 秒':(t<1?'<1 秒':t.toFixed(1)+' 秒'))}
  OE.spd.textContent=sp;
 }else{
  let sec=Math.max(0.1,Number(j.elapsed||0)||((Date.now()-OP_T0)/1000));
  OE.spd.textContent=(j.have>0)?('平均约 '+fmt(j.have/sec)+'/s'):'正在计算速度…';
 }
 let el=(OP_WATCH&&j.elapsed!=null)?Number(j.elapsed):((Date.now()-OP_T0)/1000);
 OE.tm.textContent=el.toFixed(1)+' 秒';
 opSyncAct();
}
function opProgress(mv,i,total,name,t0){
 OP_MV=mv;OP_PAUSED=false;OP_ARM=0;
 OP_I=i;OP_TOTAL=total;OP_T0=t0;
 OE.t.textContent=(mv?'正在移动 ':'正在复制 ')+i+' / '+total;
 opSetPct(total?((i-1)*100/total):0);
 OE.fn.textContent=name||'';
 OE.size.textContent='';OE.spd.textContent='';
 OE.tm.textContent='0.0 秒';
 opSyncAct();
}
function opPoll(){
 if(!OP_TOTAL&&!OP_WATCH)return;
 fetch('/api/hud/status',{cache:'no-store'}).then(function(r){return r.json()}).then(function(j){
  if(!j||!j.ok)return;
  if(j.kind==='local'&&(j.state==='run'||j.state==='paused')){opUpdate(j);return}
  if(OP_WATCH&&!PASTE_BUSY){
   let done=j.done&&j.done.kind==='local';
   if(OP_POLL){clearInterval(OP_POLL);OP_POLL=null}
   OP_WATCH=false;OP_TOTAL=0;OP_PAUSED=false;OP_ARM=0;
   if(OE.acts)OE.acts.style.display='none';
   if(done){
    OE.box.classList.remove('err');OE.box.classList.add('done');
    OE.fill.style.transform='scaleX(1)';
    OE.t.textContent=(OP_MV?'已完成移动 ':'已完成复制 ')+(j.done.name||'');
    OE.pct.textContent='100%';OE.fn.textContent='';OE.spd.textContent='';
    OE.size.textContent='';OE.tm.textContent='';
    setTimeout(function(){OE.box.style.display='none'},2400);
    setTimeout(function(){navTo(location.href,true)},1200);
   }else{
    opCanceled(OP_MV,0,0,null);
   }
  }
 }).catch(function(){});
}
function opDone(mv,total,bad,t0){
 if(OP_POLL){clearInterval(OP_POLL);OP_POLL=null}
 OP_TOTAL=0;OP_WATCH=false;OP_PAUSED=false;OP_ARM=0;
 if(OE.acts)OE.acts.style.display='none';
 let s=((Date.now()-t0)/1000).toFixed(1)+' 秒';
 if(bad){
  OE.box.classList.add('err');OE.fill.style.transform='scaleX(1)';
  OE.t.textContent=(mv?'移动':'复制')+'未全部完成';
  OE.pct.textContent=bad+' 项失败';OE.fn.textContent='';
 }else{
  OE.box.classList.add('done');OE.fill.style.transform='scaleX(1)';
  OE.t.textContent=(mv?'已移动 ':'已复制 ')+total+' 项';
  OE.pct.textContent='100%';OE.fn.textContent='';
 }
 OE.tm.textContent=s;OE.size.textContent='';OE.spd.textContent='';
 setTimeout(function(){OE.box.style.display='none'},2600);
}
function opCanceled(mv,doneCount,total,arr){
 PASTE_BUSY=false;OP_WATCH=false;OP_PAUSED=false;OP_ARM=0;
 if(OP_POLL){clearInterval(OP_POLL);OP_POLL=null}
 OP_TOTAL=0;
 if(OE.acts)OE.acts.style.display='none';
 try{
  if(CLIP&&arr&&arr.length){
   let rem=arr.slice(doneCount);
   if(rem.length){CLIP=Object.assign({},CLIP,{paths:rem,p:rem[0]});clipStore(CLIP)}
   else{CLIP=null;clipStore(null)}
   renderPaste();
  }
 }catch(e){}
 OE.box.classList.remove('done');OE.box.classList.add('err');
 OE.fill.style.transform='scaleX(1)';
 OE.t.textContent=(mv?'已取消移动':'已取消复制');
 OE.pct.textContent=(total&&doneCount)?('已完成 '+doneCount+' / '+total):'';
 OE.fn.textContent='';OE.size.textContent='';OE.spd.textContent='';OE.tm.textContent='';
 st(mv?'已取消移动，未完成的半成品已清理':'已取消复制，未完成的半成品已清理');
 setTimeout(function(){OE.box.style.display='none'},2600);
 setTimeout(function(){try{navTo(location.href,true)}catch(e){}},1300);
}
function opAttach(){
 fetch('/api/hud/status',{cache:'no-store'}).then(function(r){return r.json()}).then(function(j){
  if(PASTE_BUSY||OP_WATCH)return;
  if(!j||!j.ok||j.kind!=='local'||(j.state!=='run'&&j.state!=='paused'))return;
  OP_WATCH=true;OP_PAUSED=(j.state==='paused');
  OP_TOTAL=Number(j.batch_total||0)||1;
  OP_I=Math.max(1,Math.min(Number(j.batch_i||0)||1,OP_TOTAL));
  OP_T0=Date.now()-(Number(j.elapsed||0)*1000);
  OE.box.classList.remove('done','err');OE.box.style.display='block';
  opUpdate(j);
  if(OP_POLL)clearInterval(OP_POLL);
  OP_POLL=setInterval(opPoll,250);
 }).catch(function(){});
}
let PCFUN=null;
function askPasteConflict(names){
 return new Promise(function(res){
  let el=document.getElementById('pcbox');
  document.getElementById('pctitle').textContent='⚠️ 目标文件夹里已有同名项';
  document.getElementById('pcnames').textContent=names.slice(0,6).join('、')
    +(names.length>6?' … 等 '+names.length+' 项':'');
  document.getElementById('pcq').textContent='这 '+names.length+' 项在目标文件夹里已经有同名的了，要怎么处理？';
  el.classList.add('on');
  PCFUN=function(a){el.classList.remove('on');PCFUN=null;res(a)};
 })}
function pcDo(a){if(PCFUN)PCFUN(a)}
function pasteClip(){
 let list=clipList();
 if(!list.length||PASTE_BUSY)return;
 let mv=(CLIP.mode==='move'),nm=CLIP.name,root=CLIP.root,to=P,toRoot=R;
 PASTE_BUSY=true;touchAct();
 let names=list.map(function(p){return decodeURIComponent(p.split('/').pop())});
 fetch('/ls?root='+encodeURIComponent(toRoot)+'&p='+encodeURIComponent(to))
  .then(r=>r.json()).then(function(j){return new Set(j&&j.ok?(j.names||[]):[])})
  .catch(function(){return new Set()})
  .then(function(have){
   let low={};have.forEach(function(x){low[String(x).toLowerCase()]=1});
   /* 仅英文大小写不同也视为同名（GBA 和 gba 是同一个文件夹），不能悄悄生成 (1) */
   let clashes=names.filter(function(n){return low[String(n).toLowerCase()]});
   if(!clashes.length){startPaste('keep',list);return}
   return askPasteConflict(clashes).then(function(act){
    if(!act){PASTE_BUSY=false;st('已取消'+(mv?'移动':'复制'));return}
    if(act==='skip'){
     let rest=list.filter(function(p,i){return !low[String(names[i]).toLowerCase()]});
     if(!rest.length){PASTE_BUSY=false;st('都跳过了：目标文件夹里已经有同名项');return}
     startPaste('keep',rest);return
    }
    startPaste(act,list);
   })
  });
 function startPaste(mode,arr){
  let total=arr.length,i=0,bad=[],got='',t0=Date.now();
  OP_MV=mv;OP_ARM=0;OP_PAUSED=false;
  opShow(mv,total);
  if(OP_POLL)clearInterval(OP_POLL);
  OP_POLL=setInterval(opPoll,250);
  if(total===1)st('正在'+(mv?'移动':'复制')+'：'+nm+' …（可切目录浏览，进度弹窗会保留；刷新后可自动接上）');
  function step(){
   if(i>=total){
    PASTE_BUSY=false;
    let s=((Date.now()-t0)/1000).toFixed(1)+' 秒';
    if(mv){CLIP=null;clipStore(null);renderPaste()}
    opDone(mv,total,bad.length,t0);
    if(bad.length)st('有 '+bad.length+' / '+total+' 项没做成（'+s+'）：'+bad.slice(0,3).join('，')
      +(bad.length>3?' …':''));
    else if(total===1)st('已'+(mv?'移动':'复制')+'：'+(got||nm)+'（'+s+'）'
      +((got&&got!==nm&&mode==='keep')?'　目标里已有同名，自动加了序号':''));
    else st('已'+(mv?'移动':'复制')+' '+total+' 项（'+s+'）');
    setTimeout(function(){navTo(location.href,true)},1800);   /* 只刷新列表，保留完成浮窗 */
    return;
   }
   let p=arr[i],cur=names[list.indexOf(p)]||decodeURIComponent(p.split('/').pop());
   i++;
   opProgress(mv,i,total,cur,t0);
   if(total>1)st('正在'+(mv?'移动':'复制')+'：'+i+' / '+total+' …');
   fetch('/'+(mv?'mv':'cp')+'?root='+encodeURIComponent(root)
     +'&toRoot='+encodeURIComponent(toRoot)+'&p='+encodeURIComponent(p)
     +'&to='+encodeURIComponent(to)+'&mode='+encodeURIComponent(mode)
     +'&bi='+i+'&bt='+total)
    .then(r=>r.json()).then(function(j){
     if(j&&j.ok){if(!j.skipped&&j.name){got=j.name};step();return}
     if(j&&j.canceled){opCanceled(mv,i-1,total,arr);return}
     bad.push(decodeURIComponent(p));step()})
    .catch(function(){bad.push(decodeURIComponent(p));step()});
  }
  step()}
}

/* ---------- 深色主题：存在本地，刷新 / 换目录都保持 ---------- */
const THKEY='bfm_theme';
function themeDark(){return document.documentElement.classList.contains('dark')}
function renderTheme(){
 let b=document.getElementById('th');if(!b)return;
 b.textContent=themeDark()?'☀ 浅色':'🌙 深色';
 b.title='深色 / 浅色主题切换';
 b.classList.remove('on');b.classList.remove('onwarn')}
function themeToggle(){
 let d=!themeDark();
 document.documentElement.classList.toggle('dark',d);
 try{localStorage.setItem(THKEY,d?'1':'0')}catch(e){}
 renderTheme();touchAct();
 st(d?'已换成深色主题':'已换成浅色主题')}

/* ---------- 防休眠：掌机端与网页端共享开关 + 倒计时选项（10 / 20 / 30 分钟 / 不限时） ---------- */
const AWKEY='bfm_awake',AWLKEY='bfm_awake_limit';
const AW_OPTS=[[600,'10 分钟'],[1200,'20 分钟'],[1800,'30 分钟'],[0,'不限时']];
let AW={on:false,lock:null,host:false,limit:600,until:0,remaining:0,by:'',reason:'',syncAt:0,touchSent:0,why:'',synced:false};
let AW_TIMER=null;
function awMsg(t){try{if(typeof st==='function')st(t);else if(typeof toast==='function')toast(t)}catch(e){}}
function awLabel(lim){for(let i=0;i<AW_OPTS.length;i++)if(AW_OPTS[i][0]===lim)return AW_OPTS[i][1];return '10 分钟'}
function awLeft(){
 if(!AW.on)return 0;
 if(AW.limit===0)return -1;
 let sec=AW.remaining-Math.floor((Date.now()-AW.syncAt)/1000);
 return sec>0?sec:0;
}
function awmmss(sec){sec=Math.max(0,sec|0);let m=Math.floor(sec/60),s=sec%60;return (m<10?'0':'')+m+':'+(s<10?'0':'')+s}
function awTitle(){
 let base='掌机与网页联动的防休眠：';
 if(!AW.on)return base+'点击选择倒计时开启（10 / 20 / 30 分钟 / 不限时）';
 let s=base+'已开启（'+awLabel()+'）';
 if(AW.limit>0)s+='，剩余 '+awmmss(awLeft())+'；无操作或传输自动关闭';
 else s+='，不限时（需要手动关闭）';
 if(!AW.lock&&AW.why==='noapi')s+='；当前 http 明文地址浏览器不允许阻止本机息屏（换 https 可生效）';
 else if(!AW.lock&&AW.why==='denied')s+='；浏览器拒绝了本机 Wake Lock';
 return s;
}
function renderAwake(){
 let b=document.getElementById('wk');if(!b)return;
 let txt='☕ 防休眠：关';
 if(AW.on){
  txt='☕ 防休眠 '+(AW.limit===0?'不限时':awmmss(awLeft()));
  if(!AW.lock&&!AW.host)txt+='（受限）';
 }
 b.textContent=txt;
 b.classList.remove('on');b.classList.remove('onwarn');
 if(AW.on)b.classList.add((AW.lock||AW.host)?'on':'onwarn');
 b.title=awTitle();
}
function awApply(j){
 if(!j||!j.ok)return;
 let first=!AW.synced;
 let was=AW.on,waslim=AW.limit;
 AW.synced=true;
 AW.on=!!j.on;AW.host=!!j.host;
 let lim=j.limit;
 if(AW_OPTS.some(function(x){return x[0]===lim}))AW.limit=lim;
 AW.until=j.until||0;AW.remaining=(j.remaining===undefined?0:j.remaining);AW.by=j.by||'';AW.reason=j.reason||'';
 AW.syncAt=Date.now();
 renderAwake();
 if(first){if(AW.on)awHoldLock();return}
 if(was&&!AW.on){
  try{if(AW.lock){AW.lock.release();AW.lock=null}}catch(e){}
  let why;
  if(AW.reason==='idle')why='倒计时结束（'+awLabel(waslim)+'）';
  else if(AW.by==='menu')why='掌机端关闭';
  else if(AW.by==='web')why='网页端关闭';
  else why='已关闭';
  awMsg('防休眠已关闭（'+why+'）');
 } else if(!was&&AW.on){
  awHoldLock();
  awMsg('防休眠已开启（已与掌机联动，'+awLabel()+'）');
 } else if(was&&AW.on&&waslim!==AW.limit){
  awMsg('防休眠倒计时改为 '+awLabel());
 }
}
function awPoll(){
 if(document.hidden)return;
 fetch('/api/awake',{cache:'no-store'}).then(function(r){return r.json()}).then(awApply).catch(function(){});
}
function awHoldLock(){
 if(!AW.on)return;
 if(!(navigator.wakeLock&&navigator.wakeLock.request)){
  AW.lock=null;AW.why='noapi';renderAwake();return;
 }
 if(AW.lock)return;
 navigator.wakeLock.request('screen').then(function(l){
  AW.lock=l;AW.why='';renderAwake();
  l.addEventListener('release',function(){
   AW.lock=null;renderAwake();
   if(AW.on&&document.visibilityState==='visible')setTimeout(awHoldLock,600);
  });
 }).catch(function(e){
  AW.lock=null;AW.why='denied';renderAwake();
 });
}
function touchAct(){
 if(!AW.on||AW.limit===0)return;
 let now=Date.now();
 if(now-AW.touchSent<5000){
  if(AW.touchTimer)return;
  AW.touchTimer=setTimeout(function(){AW.touchTimer=null;if(AW.on&&AW.limit>0)touchAct()},5200-(now-AW.touchSent)+10);
  return;
 }
 AW.touchTimer=null;AW.touchSent=now;
 AW.remaining=AW.limit;AW.syncAt=now;
 fetch('/api/awake?on=1&limit='+encodeURIComponent(AW.limit)+'&touch=1',{cache:'no-store'}).then(function(r){return r.json()}).then(awApply).catch(function(){});
}
function awCloseChoose(){
 let d=document.getElementById('awChoose');if(d&&d.parentNode)d.parentNode.removeChild(d);
}
function awChooser(){
 awCloseChoose();
 let dark=document.documentElement.classList.contains('dark');
 let d=document.createElement('div');d.id='awChoose';
 d.style.cssText='position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.45);display:flex;align-items:center;justify-content:center;padding:16px';
 let box=document.createElement('div');
 box.style.cssText='background:'+(dark?'#1a212a':'#fff')+';color:'+(dark?'#e6edf5':'#222')+';border:1px solid '+(dark?'#33404e':'#e2e8ef')+';border-radius:14px;padding:16px 18px;max-width:340px;width:100%;box-shadow:0 12px 40px rgba(0,0,0,.4);font:14px -apple-system,system-ui,"Segoe UI",sans-serif';
 let h=document.createElement('div');h.textContent='☕ 防休眠倒计时';h.style.cssText='font-weight:700;font-size:15px;margin-bottom:6px';box.appendChild(h);
 let tip=document.createElement('div');tip.textContent=AW.on?'当前已开启，可改倒计时或关闭（与掌机端联动）：':'选择自动关闭的倒计时（开启后与掌机端联动）：';tip.style.cssText='font-size:12.5px;opacity:.75;margin-bottom:10px';box.appendChild(tip);
 let row=document.createElement('div');row.style.cssText='display:flex;gap:8px;flex-wrap:wrap';
 AW_OPTS.forEach(function(o){
  let b=document.createElement('button');b.type='button';b.textContent=o[1];
  let sel=(AW.on&&o[0]===AW.limit);
  b.style.cssText='flex:1 1 45%;min-height:44px;border-radius:9px;border:1px solid '+(sel?'#3a7bd5':(dark?'#33404e':'#cfd8e3'))+';background:'+(sel?'#3a7bd5':(dark?'#232c37':'#f4f7fb'))+';color:'+(sel?'#fff':'inherit')+';font-size:14px;cursor:pointer';
  b.onclick=function(){awCloseChoose();awakeStart(o[0]);};
  row.appendChild(b);
 });
 box.appendChild(row);
 let foot=document.createElement('div');foot.style.cssText='display:flex;justify-content:flex-end;gap:8px;margin-top:12px';
 if(AW.on){
  let off=document.createElement('button');off.type='button';off.textContent='关闭防休眠';
  off.style.cssText='min-height:38px;padding:0 14px;border-radius:9px;border:1px solid '+(dark?'#7a3a45':'#e2a3ad')+';background:'+(dark?'#3a2026':'#fdeff1')+';color:'+(dark?'#ffb3bf':'#b3243a')+';cursor:pointer';
  off.onclick=function(){awCloseChoose();awakeOff('手动关闭');};
  foot.appendChild(off);
 }
 let c=document.createElement('button');c.type='button';c.textContent='取消';
 c.style.cssText='min-height:38px;padding:0 16px;border-radius:9px;border:1px solid '+(dark?'#33404e':'#cfd8e3')+';background:transparent;color:inherit;cursor:pointer';
 c.onclick=awCloseChoose;foot.appendChild(c);box.appendChild(foot);
 d.appendChild(box);
 d.addEventListener('click',function(e){if(e.target===d)awCloseChoose()});
 document.body.appendChild(d);
}
function awakeStart(limit){
 if(!AW_OPTS.some(function(x){return x[0]===limit}))limit=600;
 AW.limit=limit;AW.on=true;AW.by='web';AW.reason='';AW.synced=true;
 AW.remaining=(limit===0?-1:limit);AW.syncAt=Date.now();
 try{localStorage.setItem(AWKEY,'1');localStorage.setItem(AWLKEY,String(limit))}catch(e){}
 renderAwake();awHoldLock();
 fetch('/api/awake?on=1&limit='+encodeURIComponent(limit)+'&touch=1',{cache:'no-store'}).then(function(r){return r.json()}).then(function(j){
  awApply(j);
  awMsg('防休眠已开启：'+awLabel(limit)+(limit===0?'（不限时，需手动关闭）':'（无操作或传输自动关闭，与掌机联动）'));
 }).catch(function(){awMsg('防休眠已开启，但同步掌机失败，请检查连接')});
}
function awakeOff(why){
 let was=AW.on;
 AW.on=false;AW.host=false;AW.remaining=0;AW.by='web';
 try{if(AW.lock){AW.lock.release();AW.lock=null}}catch(e){}
 try{localStorage.setItem(AWKEY,'0')}catch(e){}
 fetch('/api/awake?on=0',{cache:'no-store'}).then(function(r){return r.json()}).then(awApply).catch(function(){});
 renderAwake();
 if(was&&why)awMsg('防休眠已关闭（'+why+'）');
}
function awakeToggle(){awChooser()}
function awInit(){
 try{let s=parseInt(localStorage.getItem(AWLKEY)||'600',10);if(AW_OPTS.some(function(x){return x[0]===s}))AW.limit=s}catch(e){}
 renderAwake();
 awPoll();
 if(AW_TIMER)clearInterval(AW_TIMER);
 AW_TIMER=setInterval(function(){if(document.visibilityState==='visible')awPoll()},3000);
 setInterval(renderAwake,500);
 document.addEventListener('click',function(){touchAct()},true);
 document.addEventListener('keydown',function(){touchAct()},true);
 document.addEventListener('visibilitychange',function(){
  if(document.visibilityState==='visible'){awPoll();if(AW.on)awHoldLock()}
 });
}


/* ---------- 断点续传：下次打开把没传完的任务全列出来 ---------- */
const PKEY='bfm_tasks';
let PEND=[],RSTASK=null,RSKIND=null;
function rsEl(id){return document.getElementById(id)}
function rsDir(t,x){return dirOf(x.sub||'',t.path)}
function rsDropFile(t,x){
 return fetch('/updrop?'+qbase(t.root,rsDir(t,x))+'&n='+encodeURIComponent(x.final||x.name))
  .then(function(r){return r.json()}).catch(function(){return null})}
function rsDropAll(t){
 return Promise.all(t.files.map(function(x){return rsDropFile(t,x)}))}
/* 服务端才是权威：把每个文件真实落盘的字节数同步回来，别信本地缓存 */
function rsSync(t){
 if(t.files.length>20)return Promise.resolve(t);
 return Promise.all(t.files.map(function(x){
  return fetch('/upart?'+qbase(t.root,rsDir(t,x))+'&n='+encodeURIComponent(x.final||x.name))
   .then(function(r){return r.json()}).catch(function(){return null})}))
  .then(function(rs){
   t.files.forEach(function(x,i){
    let r=rs[i];
    x.got=(r&&r.ok)?Math.max(0,Math.min(r.have||0,x.size)):0});
   return t})}
function rsMaybe(){
 PEND=storeLoad();
 if(!PEND.length)return;
 Promise.all(PEND.map(function(t){return rsSync(t)})).then(function(ls){
  let keep=[];
  ls.forEach(function(t){
   let total=t.files.reduce(function(a,x){return a+x.size},0);
   let got=t.files.reduce(function(a,x){return a+Math.min(x.got||0,x.size)},0);
   let left=t.files.filter(function(x){return (x.got||0)<x.size});
   if(!total||!left.length)return;        /* 其实早就传完了 */
   if(got<=0){rsDropAll(t);return}        /* 一个字节都没落盘，没什么可续的 */
   t.total=total;t.got=got;keep.push(t)});
  PEND=keep;storeSave();
  if(PEND.length)rsRender()})}
function rsRender(){
 let el=rsEl('rslist');if(!el)return;
 el.innerHTML=PEND.map(function(t,i){
  let pct=t.total?Math.floor(t.got/t.total*100):0;
  let folder=t.files.some(function(x){return (x.sub||'')!==''});
  return '<div class="rli"><div class="rln">'+esc(taskLabel(t))+'</div>'
   +'<div class="rlinfo">已传 '+fmt(t.got)+' / '+fmt(t.total)+'（'+pct+'%），还差 '+fmt(t.total-t.got)
   +'；目标：'+(t.path?('/'+esc(t.path)):'根目录')
   +'<br>点「继续传输」会直接打开'+(folder?'「选择文件夹」框（上次传的是文件夹）'
     :'「选择文件」框（上次传的是散文件）')+'，选好后从断开的位置接着传。</div>'
   +'<div class="rlb"><button class="pri" onclick="rsGoIdx('+i+')">🔄 继续传输</button>'
   +'<button class="warn" onclick="rsNoIdx('+i+')">不要了</button></div></div>'}).join('');
 rsEl('rsbox').classList.add('on')}
/* 点「继续传输」：不再让用户挑「文件 / 文件夹」。上次是文件夹任务就直接开文件夹框，
   散文件就开多选框，选完按上次的目标目录和断点位置接着传。
   系统文件框用临时新建的 input 打开：不复用页面上的按钮，也不会和普通上传互相干扰。 */
let RSWAIT=null,RSFOCUS=null,RSPICK=null;
function rsPickReset(){
 if(RSWAIT){clearTimeout(RSWAIT);RSWAIT=null}
 if(RSFOCUS){window.removeEventListener('focus',RSFOCUS);RSFOCUS=null}
 if(RSPICK){let el=RSPICK;RSPICK=null;
  setTimeout(function(){try{if(el.parentNode)el.parentNode.removeChild(el)}catch(e){}},4000)}
 RSKIND=null;RSTASK=null}
function rsPickCancel(){
 rsPickReset();
 st('没选文件，任务还留着，随时可以再点「继续传输」');
 if(PEND.length)rsRender();else rsEl('rsbox').classList.remove('on')}
function rsGoIdx(i){
 let t=PEND[i];if(!t)return;
 if(RSKIND)return;                       /* 系统文件框已经开着，别叠着再开第二个 */
 let folder=t.files.some(function(x){return (x.sub||'')!==''});
 RSKIND=folder?'dir':'file';RSTASK=t;
 rsEl('rsbox').classList.remove('on');   /* 让开，别挡着系统的文件框 */
 let inp=document.createElement('input');
 inp.type='file';inp.multiple=true;
 if(folder){inp.setAttribute('webkitdirectory','');inp.setAttribute('directory','')}
 inp.style.cssText='position:fixed;left:-9999px;top:0;width:1px;height:1px;opacity:0';
 inp.addEventListener('change',function(){let fs=[...inp.files];inp.value='';rsGo(fs)});
 inp.addEventListener('cancel',function(){rsPickCancel()});   /* Chromium 113+ 会发 cancel */
 RSPICK=inp;document.body.appendChild(inp);
 try{inp.click()}catch(e){rsPickCancel();return}
 /* 老浏览器不发 cancel：窗口重新拿回焦点后再确认一次，没选到东西就当取消 */
 setTimeout(function(){
  if(!RSKIND)return;
  RSFOCUS=function(){
   window.removeEventListener('focus',RSFOCUS);RSFOCUS=null;
   setTimeout(function(){
    if(!RSKIND)return;
    if(RSPICK&&RSPICK.files&&RSPICK.files.length)return;
    rsPickCancel()},1500)};
  window.addEventListener('focus',RSFOCUS)},700);
 RSWAIT=setTimeout(function(){if(RSKIND)rsPickCancel()},180000)}   /* 兜底：3 分钟没动静 */
function rsMatch(t,fs){
 /* 先按「子目录+文件名+大小」精确配，再退一步只按「文件名+大小」配 */
 let pool=t.files.filter(function(x){return (x.got||0)<x.size}),used=[],out=[];
 fs.forEach(function(f){
  let sub='',r=f.webkitRelativePath||'';
  if(r){let a=r.split('/');a.pop();sub=a.join('/')}
  let k=-1,i;
  for(i=0;i<pool.length;i++){if(used[i])continue;
   if(pool[i].name===f.name&&pool[i].size===f.size&&(pool[i].sub||'')===sub){k=i;break}}
  if(k<0)for(i=0;i<pool.length;i++){if(used[i])continue;
   if(pool[i].name===f.name&&pool[i].size===f.size){k=i;break}}
  if(k<0){out.push({f:f,sub:sub,got:0});return}
  used[k]=1;
  out.push({f:f,sub:pool[k].sub||'',got:pool[k].got||0,final:pool[k].final||''})});
 return out}
function rsGo(fs){
 let t=RSTASK;if(!t){rsPickCancel();return}
 if(!fs||!fs.length){rsPickCancel();return}
 rsPickReset();                            /* 会清掉 RSTASK / RSKIND，所以上面先存一份 */
 let all=rsMatch(t,fs);
 let hit=all.filter(function(x){return (x.got||0)>0}),miss=all.length-hit.length;
 if(!hit.length){                          /* 一个都对不上：不硬传，任务留着 */
  st('选中的文件和上次对不上（要同名、同大小），这次没有继续；任务还留着');
  if(PEND.length)rsRender();else rsEl('rsbox').classList.remove('on');return}
 /* 只续真正对上的文件；没被选中的留在待续列表里，断点不丢 */
 let used={};hit.forEach(function(x){used[(x.sub||'')+'/'+x.f.name+'/'+x.f.size]=1});
 let rest=t.files.filter(function(x){return !used[(x.sub||'')+'/'+x.name+'/'+x.size]});
 let i=PEND.indexOf(t);if(i>=0)PEND.splice(i,1);
 if(rest.length)PEND.push({id:t.id+'#'+(SEQ++),ts:t.ts,root:t.root,path:t.path,files:rest});
 enqueue(hit,{root:t.root,path:t.path,label:t.label});
 storeSave();
 if(miss)st('有 '+miss+' 个文件没选中，先把选中的续上，剩下的下次再续')}
function rsNoIdx(i){
 let t=PEND[i];if(!t)return;
 PEND.splice(i,1);storeSave();
 rsDropAll(t).then(function(){st('已删除这个任务的断点缓存')});
 if(PEND.length)rsRender();else rsEl('rsbox').classList.remove('on')}
function rsNoAll(){
 let ls=PEND.slice();PEND=[];storeSave();
 rsEl('rsbox').classList.remove('on');
 Promise.all(ls.map(function(t){return rsDropAll(t)}))
  .then(function(){st('已删除 '+ls.length+' 个任务的断点缓存')})}
/* 先不决定：关掉弹窗，断点留着，下次打开还会问 */
function rsLater(){rsEl('rsbox').classList.remove('on')}

/* ---------- 重名冲突询问 ---------- */
let CFRES=null;
function askConflict(label){
 return new Promise(function(res){
  UE.cfn.textContent=label;UE.cfall.checked=false;UE.cf.classList.add('on');
  CFRES=function(a){UE.cf.classList.remove('on');CFRES=null;
   res({act:a,all:UE.cfall.checked})}})}
function cfDo(a){if(CFRES)CFRES(a)}
function cfAbort(){if(CFRES)CFRES('skip');doCancelAll()}

/* ---------- 分片上传：一片 4MB，断开后能从断点接着传 ---------- */
let Q=[],RUN=null,SEQ=1,CURX=null,CURCTX=null,UPLOADING=false,SUM=null,HELD=false;
const CHUNK=4*1024*1024;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){
 return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function dirOf(sub,BASE){return sub?(BASE?BASE+'/'+sub:sub):BASE}
function qbase(RB,dir){return 'root='+encodeURIComponent(RB)+'&p='+encodeURIComponent(dir||'')}
/* 队列 + 待续任务都存下来：刷新页面、关掉浏览器都不丢 */
function storeSave(){
 let out=[];
 function push(t){
  let f=t.files.filter(function(x){return (x.got||0)>0&&(x.got||0)<x.size});
  if(!f.length)return;
  out.push({id:t.id,ts:t.ts,root:t.root,path:t.path,files:f.map(function(x){
   return{sub:x.sub||'',name:x.name,size:x.size,got:x.got,final:x.final||''}})})}
 Q.forEach(push);PEND.forEach(push);
 try{
  if(out.length)localStorage.setItem(PKEY,JSON.stringify(out));
  else{localStorage.removeItem(PKEY);localStorage.removeItem('bfm_task')}
 }catch(e){}}
function storeLoad(){
 let out=[];
 try{
  let s=localStorage.getItem(PKEY);
  if(s){let a=JSON.parse(s);if(a&&a.length)out=a}
  if(!out.length){                          /* 1.6 的单个任务，顺手迁过来 */
   let o=localStorage.getItem('bfm_task');
   if(o){let t=JSON.parse(o);if(t&&t.files&&t.files.length)out=[t]}}
 }catch(e){}
 return out}
function taskLabel(t){
 let dirs={};t.files.forEach(function(x){if(x.sub)dirs[x.sub]=1});
 let d=Object.keys(dirs),n=t.files.length;
 let nm=t.files[0]?t.files[0].name:'?';
 return (d.length?d[0]+(d.length>1?(' 等 '+d.length+' 个目录'):'/'):'')+nm+(n>1?(' 等 '+n+' 个文件'):'')}
function taskBytes(t){return t.files.reduce(function(a,x){return a+Math.min(x.got||0,x.size)},0)}
function upBatchQ(t,x){
 /* 整批总大小 + 当前文件之前已传字节：/upstart 上报给服务端算掌机 HUD 百分比 */
 let tot=Math.round(t.total||0);
 if(!(tot>0))return '';
 let bd=Math.max(0,Math.min(tot,Math.round(taskBytes(t)-Math.min(x.got||0,x.size))));
 return '&bt='+tot+'&bd='+bd;
}
function queueNote(){
 let w=Q.filter(function(x){return x.state==='wait'}).length;
 let p=Q.filter(function(x){return x.state==='pause'}).length;
 let s='';if(w)s+='队列里还有 '+w+' 个任务等着';
 if(p)s+=(s?' · ':'')+p+' 个已暂停';
 return s}
function mkTask(list,opt){
 let t={id:opt.id||('t'+(SEQ++)),ts:Date.now(),root:opt.root||R,path:(opt.path!=null)?opt.path:P,
        files:[],total:0,state:'wait',fail:[],skip:0,policy:null,label:'',folder:''};
 let roots={};
 list.forEach(function(it){
  let size=it.f.size,got=Math.min(it.got||0,size);
  t.files.push({f:it.f,sub:it.sub||'',name:it.f.name,size:size,got:got,final:it.final||''});
  t.total+=size;
  let a=String(it.sub||'').split('/').filter(Boolean);
  if(a.length)roots[a[0]]=1});
 /* 文件夹上传：所有文件都在同一个顶层文件夹下，完成时显示这个文件夹名 */
 t.folder=(opt.folder!=null)?String(opt.folder):(Object.keys(roots).length===1?Object.keys(roots)[0]:'');
 t.label=opt.label||taskLabel(t);
 return t}
function enqueue(list,opt){
 if(!list.length)return;
 let t=mkTask(list,opt||{});
 Q.push(t);
 storeSave();renderQ();renderActs();
 if(HELD)st('队列已暂停（有任务被暂停），点「继续上传」接着传');
 pump()}
function renderQ(){
 let el=document.getElementById('uq');if(!el)return;
 let items=Q.filter(function(t){return t!==RUN&&t.state!=='done'});
 if(!items.length){el.style.display='none';el.innerHTML='';return}
 el.style.display='block';
 el.innerHTML=items.map(function(t){
  let pct=t.total?Math.floor(taskBytes(t)/t.total*100):0;
  let pz=(t.state==='pause');
  let lbl=pz?'已暂停':((t.state==='run')?'上传中':'排队中');
  return '<div class="qi'+(pz?' pz':'')+'"><span class="qn">'+esc(t.label)+'</span>'
   +'<span class="qp">'+lbl+' · '+pct+'%</span></div>'}).join('')}
let ARM=0;   /* 「取消上传」第一下只是上膛：4 秒内再点一次才真取消 */
function renderActs(){
 let run=!!RUN;
 let pau=Q.some(function(t){return t.state==='pause'});
 let alive=Q.some(function(t){return t.state!=='done'});
 UE.acts.style.display=(run||alive)?'block':'none';
 UE.pause.style.display=(run||pau)?'inline-block':'none';
 UE.pause.textContent=run?'⏸ 暂停上传':(pau?'▶ 继续上传':'⏸ 暂停上传');
 if(!ARM){UE.cancel.textContent='✕ 取消上传';UE.cancel.classList.remove('arm')}}
function pump(){
 if(RUN||HELD)return;
 let t=null;
 for(let i=0;i<Q.length;i++)if(Q[i].state==='wait'){t=Q[i];break}
 if(!t){
  UPLOADING=false;renderQ();renderActs();
  if(!Q.some(function(x){return x.state!=='done'}))finishAll();
  return}
 RUN=t;t.state='run';UPLOADING=true;
 if(!SUM)SUM={tasks:0,files:0,bytes:0,fail:0,skip:0,cancel:0,last:'',name:'',multi:0};
 UB.style.display='block';UB.classList.remove('done');
 renderQ();renderActs();
 upUI({title:'上传中 0/'+t.files.length,pct:t.total?taskBytes(t)/t.total*100:0,
       fn:t.label,dir:'',size:fmt(taskBytes(t))+' / '+fmt(t.total),spd:'—',eta:'',
       cnt:queueNote()});
 runTask(t).then(function(){
  /* 暂停的任务要留在队列里等「继续」，只有跑完 / 被取消的才摘掉 */
  if(t.state==='done'||t.cancel){let i=Q.indexOf(t);if(i>=0)Q.splice(i,1)}
  RUN=null;UPLOADING=false;storeSave();renderQ();renderActs();pump()})}
function finishAll(){
 if(!SUM||!SUM.tasks){UB.style.display='none';SUM=null;renderActs();return}
 let s=SUM;SUM=null;
 if(s.cancel){UB.style.display='none';renderActs();return}
 let dn=s.name||s.last||'';
 if(s.multi&&s.tasks>1)dn=dn+' 等 '+s.tasks+' 项';
 if(!s.fail){try{fetch('/upfinished?root='+encodeURIComponent(R)+'&n='+encodeURIComponent(dn)+'&s='+Math.round(s.bytes||0),{keepalive:true}).catch(function(){})}catch(e){}}
 else{try{fetch('/upfinished?ok=0&c=1',{keepalive:true}).catch(function(){})}catch(e){}}
 UB.classList.add('done');renderActs();
 upUI({title:'全部完成',pct:100,fn:s.fail?(s.fail+' 个文件失败'):dn,dir:'',
      size:fmt(s.bytes)+' / '+fmt(s.bytes),spd:'',eta:'',
      cnt:s.tasks+' 个任务 · '+s.files+' 个文件'
        +(s.skip?(' · 跳过 '+s.skip):'')+(s.fail?(' · 失败 '+s.fail):'')});
 setTimeout(function(){location.reload()},1200)}
function togglePause(){if(RUN)pauseUpload();else resumeAll()}
function pauseUpload(){
 if(!RUN)return;
 let t=RUN;t.state='pause';HELD=true;
 if(CURX){try{CURX.abort()}catch(e){}}
 renderActs();
 upUI({title:'正在暂停…',cnt:''});
 try{hudPoll()}catch(e){}   /* 立刻把「已暂停」告诉服务端 / HUD，不等下一次轮询 */
}
function resumeAll(){
 let n=0,lost=0;
 Q.forEach(function(t){
  if(t.state!=='pause')return;
  if(!t.files.every(function(x){return !!x.f})){lost++;return}
  t.state='wait';n++});
 HELD=false;renderQ();renderActs();
 if(!n){
  if(lost)st('任务的源文件已经不在内存里了（页面刷新过），点「继续传输」重新选文件');
  return}
 pump();
 try{hudPoll()}catch(e){}   /* 立刻把「已继续」告诉服务端 / HUD */
}
function cancelAll(){
 if(!ARM){
  ARM=1;UE.cancel.textContent='确认取消？';UE.cancel.classList.add('arm');
  setTimeout(function(){if(ARM){ARM=0;renderActs()}},4000);
  return}
 ARM=0;doCancelAll()}
function doCancelAll(nextHref){
 if(CURX){try{CURX.abort()}catch(e){}}
 let ls=Q.slice();
 Q=[];RUN=null;HELD=false;UPLOADING=false;SUM=null;
 ls.forEach(function(t){t.state='done'});
 storeSave();renderQ();renderActs();
 UB.style.display='none';UB.classList.remove('done');
 try{fetch('/upfinished?ok=0&c=1',{keepalive:true}).catch(function(){})}catch(e){}
 st('已取消上传，正在清理断点缓存…');
 /* 等中断的那一片落地，再把 .part 删干净，免得留下没主的断点 */
 setTimeout(function(){
  let jobs=[];
  ls.forEach(function(t){t.files.forEach(function(x){
   jobs.push(rsDropFile(t,x))})});
  Promise.all(jobs).then(function(){
   st('已取消上传，断点缓存清掉了');setTimeout(function(){if(nextHref)location.href=nextHref;else refresh()},400)})},600)}
function sendChunk(url,blob,onProg){
 return new Promise(function(res){
  let xhr=new XMLHttpRequest();CURX=xhr;
  xhr.open('POST',url);
  xhr.upload.onprogress=function(e){if(e.lengthComputable)onProg(e.loaded)};
  xhr.onload=function(){CURX=null;
   let j={};try{j=JSON.parse(xhr.responseText)}catch(e){}
   res({status:xhr.status,ok:!!(j&&j.ok),error:(j&&j.error)||('HTTP '+xhr.status),
        have:(j&&typeof j.have==='number')?j.have:-1,done:!!(j&&j.done),
        canceled:!!(j&&j.canceled)})};
  xhr.onerror=function(){CURX=null;res({status:0,ok:false,error:'网络中断',have:-1})};
  xhr.onabort=function(){CURX=null;res({status:0,ok:false,error:'已暂停',aborted:true,have:-1})};
  xhr.send(blob)})}
/* 传一个文件：先问服务端已经落了几个字节，再从那个位置一片片补完 */
function upFile(x,t,ctx,mode){
 return new Promise(function(res){
  let f=x.f,rs=(x.rsub!=null?x.rsub:(x.sub||'')),dir=dirOf(rs,t.path),size=x.size,name=x.final||x.name,qb=qbase(t.root,dir);
  let tries=0,off=0;
  fetch('/upstart?'+qb+'&n='+encodeURIComponent(name)+'&size='+size
        +'&mode='+mode+'&resume='+(((x.got||0)>0)?1:0)+upBatchQ(t,x),{method:'POST'})
   .then(r=>r.json()).then(function(j){
    if(!j||!j.ok){res({ok:false,error:(j&&j.error)||'无法开始上传'});return}
    name=j.name;x.final=name;off=Math.min(j.have||0,size);x.got=off;
    if(j.done||!size){x.got=size;res({ok:true,name:name});return}
    ctx.chunkAt(off,0);
    (function step(){
     if(t.state!=='run'){res({ok:false,error:'已暂停',aborted:true});return}
     if(off>=size){x.got=size;ctx.chunkAt(size,0);res({ok:true,name:name});return}
     let end=Math.min(off+CHUNK,size);
     ctx.chunkAt(off,0);
     sendChunk('/upchunk?'+qb+'&n='+encodeURIComponent(name)+'&size='+size+'&off='+off,
               f.slice(off,end),function(loaded){ctx.chunkAt(off,loaded)})
      .then(function(r){
       if(r.aborted||t.state!=='run'){res({ok:false,error:'已暂停',aborted:true});return}
       if(r.canceled){t.state='cancel';res({ok:false,error:r.error||'Canceled',canceled:true});return}
       if(!r.ok){
        tries++;
        if(tries>5){res({ok:false,error:r.error});return}
        /* 409 说明服务端已有的字节和我们对不上（多页面同时传/上次断在半路），
           以服务端的 have 为准重新对齐，再补 */
        if(r.have>=0&&r.have!==off){off=Math.min(r.have,size);x.got=off;ctx.chunkAt(off,0);
         if(off>=size){res({ok:true,name:name});return}}
        setTimeout(step,300*tries);return}
       tries=0;off=(r.have>=0)?Math.min(r.have,size):end;
       x.got=off;ctx.chunkAt(off,0);storeSave();
       if(r.done||off>=size){x.got=size;ctx.chunkAt(size,0);res({ok:true,name:name});return}
       step()})
    })()
   })
   .catch(function(e){res({ok:false,error:'无法开始上传：'+((e&&e.message)||e)})})
 })}
/* 进度统计：整批文件里已经落盘的字节 + 当前这一片已发出的字节 */
function makeCtx(t){
 let ctx={spd:0,hist:[],lastMove:Date.now(),tick:null,off:0,loaded:0};
 ctx.cur=function(){return Math.min(t.total,taskBytes(t)+ctx.loaded)};
 ctx.chunkAt=function(off,loaded){
  ctx.off=off;ctx.loaded=loaded||0;ctx.lastMove=Date.now();touchAct()};
 ctx.stop=function(){if(ctx.tick){clearInterval(ctx.tick);ctx.tick=null}};
 ctx.start=function(){
  ctx.hist=[];ctx.lastMove=Date.now();
  ctx.tick=setInterval(function(){
   let now=Date.now(),cur=ctx.cur();
   ctx.hist.push([now,cur]);
   while(ctx.hist.length>2&&now-ctx.hist[0][0]>2400)ctx.hist.shift();
   let dt=(now-ctx.hist[0][0])/1000;
   if(dt>1.0){
    /* 用 2.4 秒的窗口算速度，再让显示值每次最多变 8%，避免数字乱跳 */
    let v=(cur-ctx.hist[0][1])/dt;if(v<0)v=0;
    if(ctx.spd<=0||v>ctx.spd*1.08||(v<ctx.spd*0.85&&now-ctx.lastMove>3000))ctx.spd=v}
   upUI({pct:t.total?cur/t.total*100:0,
        size:fmt(cur)+' / '+fmt(t.total),
        spd:ctx.spd>1024?fmt(ctx.spd)+'/s':'—',
        eta:ctx.spd>1024?('剩余约 '+Math.ceil((t.total-cur)/ctx.spd)+' 秒'):''});
  },500)};
 return ctx}
function runTask(t){
 let ctx=makeCtx(t),policy=t.policy; CURCTX={t:t,ctx:ctx};
 return (async function(){
  let skip=0;
  try{
   /* 目录边传边建、目标目录文件名边传边取：不再一上来就把整个文件夹的所有
      子目录和列表全扫一遍，重名询问第一下就能弹出来（大文件夹不用干等） */
   let snaps={},made={'':''},resolved={'':''};
   async function prep(sub){
    sub=sub||'';
    if(Object.prototype.hasOwnProperty.call(resolved,sub)){
     let r0=resolved[sub];
     if(!snaps[r0])snaps[r0]=await lsNames(r0,t.root,t.path);
     return r0}
    let a=sub?sub.split('/').filter(Boolean):[],orig='',act='';
    for(let k=0;k<a.length;k++){
     orig=orig?orig+'/'+a[k]:a[k];
     let nm;
     if(Object.prototype.hasOwnProperty.call(made,orig))nm=made[orig];
     else{
      nm=a[k];
      try{
       let r=await fetch('/mk?root='+encodeURIComponent(t.root)+'&p='+encodeURIComponent(dirOf(act,t.path))
        +'&n='+encodeURIComponent(a[k]));
       let j=await r.json();   /* 仅大小写不同视为同一个文件夹：服务端返回已有目录的真实名字 */
       if(j&&j.ok&&j.name)nm=j.name
      }catch(e){}
      made[orig]=nm}
     act=act?act+'/'+nm:nm}
    resolved[sub]=act;
    if(!snaps[act])snaps[act]=await lsNames(act,t.root,t.path);
    return act}
   ctx.start();
   for(let i=0;i<t.files.length;i++){
    if(t.state!=='run')break;
    let x=t.files[i];
    upUI({title:'上传中 '+(i+1)+'/'+t.files.length,fn:x.name,dir:(x.sub||''),
          cnt:queueNote()});
    let mode='replace';
    /* 续传的文件只有 .part，本来就该覆盖，不用再问一遍 */
    let resuming=((x.got||0)>0);
    let sd=await prep(x.sub||'');
    x.rsub=sd;
    if(t.state!=='run')break;
    if(!resuming&&snaps[sd]&&snaps[sd].has(x.name.toLowerCase())){
     let act=policy;
     if(!act){let r=await askConflict((x.sub?x.sub+'/':'')+x.name);
      if(r.all)policy=t.policy=r.act;act=r.act}
     if(t.state!=='run')break;
     if(act==='skip'){skip++;x.got=x.size;
      if(SUM)SUM.skip++;
      upUI({pct:t.total?taskBytes(t)/t.total*100:0,spd:'—',eta:'',
            cnt:'已跳过 '+skip+' 个（'+x.name+'）'});
      continue}
     mode=(act==='keep')?'keep':'replace';
    }
    let r=await upFile(x,t,ctx,mode);
    if(t.state!=='run')break;
    if(r&&r.canceled){doCancelAll();return}
    if(r.ok){if(r.name&&snaps[sd])snaps[sd].add(r.name.toLowerCase());if(SUM)SUM.last=r.name||x.name}
    else{t.fail.push(x.name);if(SUM)SUM.fail++;ctx.loaded=0;
     upUI({title:'上传出错：'+r.error,pct:t.total?taskBytes(t)/t.total*100:0});
     await new Promise(s=>setTimeout(s,800))}
   }
  }catch(e){t.fail.push('异常：'+e);if(SUM)SUM.fail++}
  ctx.stop();
  if(t.state==='pause'){
   renderActs();
   upUI({title:'已暂停',fn:'',dir:'',spd:'',eta:'',
        cnt:'断点已保存（'+fmt(taskBytes(t))+'）· 点「继续上传」接着传，关了页面下次打开也会问'});
   return}
  if(t.state!=='run')return;            /* 被取消：交给 pump 收拾 */
  t.state='done';
  if(SUM){SUM.tasks++;SUM.files+=t.files.length;SUM.bytes+=t.total;
   let nm=t.folder||t.label||'';
   if(nm){if(!SUM.name)SUM.name=nm;else if(SUM.name!==nm)SUM.multi=1}}
 })()}

function cp(e){let t=e.textContent;if(navigator.clipboard)navigator.clipboard.writeText(t);
 let ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);ta.select();
 try{document.execCommand('copy')}catch(x){}document.body.removeChild(ta);e.style.background='#d4f5d4';
 setTimeout(()=>e.style.background='',800)}
function st(t){document.getElementById('st').textContent=t}
/* ---------- handheld HUD remote control: pause / resume / cancel (touch on the lower screen) ---------- */
let HUDCTL=0;
function batchInfo(){
 /* 当前上传任务（总文件夹 / 整批）的字节进度，服务端用它算掌机 HUD 的百分比 */
 let t=(RUN&&(RUN.state==='run'||RUN.state==='pause'))?RUN:null;
 if(!t){for(let i=0;i<Q.length;i++)if(Q[i].state==='pause'){t=Q[i];break}}
 if(!t||!(t.total>0))return '';
 let cur=taskBytes(t);
 if(RUN===t&&t.state==='run'&&CURCTX&&CURCTX.t===t){try{cur=CURCTX.ctx.cur()}catch(e){}}
 cur=Math.max(0,Math.min(t.total,Math.round(cur)));
 return '&bt='+Math.round(t.total)+'&bh='+cur;
}
function hudPoll(){
 let uph=(RUN&&RUN.state==='run')?'run':(Q.some(function(t){return t.state==='pause'})?'paused':'');
 let uu='/upctl?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(P)+'&ack='+HUDCTL+(uph?'&up='+uph:'')+batchInfo();
 fetch(uu)
  .then(function(r){return r.json()}).then(function(j){
   if(!j||!j.ok||!j.cmd||!j.id||j.id<=HUDCTL)return;
   HUDCTL=j.id;
   if(j.cmd==='pause'){if(RUN)pauseUpload()}
   else if(j.cmd==='resume'){
    if(Q.some(function(t){return t.state==='pause'}))resumeAll();
    else if(PEND.length)rsRender();
   }else if(j.cmd==='cancel'){
    if(RUN||Q.length)doCancelAll();
    else if(PEND.length)rsNoAll();
   }
   fetch('/upctl?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(P)+'&ack='+HUDCTL).catch(function(){});
  }).catch(function(){});
}
let HUDNP=0;
setInterval(function(){
 if(!(RUN||Q.length||PEND.length))return;
 if(!(RUN||Q.length)&&(HUDNP++%4))return;   /* 只有待续提示时 800ms 轮询一次 */
 hudPoll();
},200);
function del_(p){if(!confirm('确定删除 '+decodeURIComponent(p)+' ?'))return;
 fetch('/del?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p)).then(r=>r.json())
  .then(j=>{st(j.ok?'已删除':j.error);if(j.ok)setTimeout(refresh,300)})}
function rn(p){let n=prompt('新名称:',decodeURIComponent(p).split('/').pop());if(!n)return;
 fetch('/rn?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p)+'&n='+encodeURIComponent(n))
  .then(r=>r.json()).then(j=>{st(j.ok?'已重命名':j.error);if(j.ok)setTimeout(refresh,300)})}
function mkdir(){let n=document.getElementById('nd').value.trim();if(!n)return;
 fetch('/mk?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(P)+'&n='+encodeURIComponent(n))
  .then(r=>r.json()).then(j=>{st(j.ok?'已创建':j.error);if(j.ok)setTimeout(refresh,300)})}
/* ---------- 排序：行都在页面里了，直接排，文件夹永远在前面 ---------- */
const SORTKEY='bfm_sort';
let SORT='name:asc';
function sortLoad(){try{let v=localStorage.getItem(SORTKEY);
 if(v&&/^(name|size|time):(asc|desc)$/.test(v))SORT=v}catch(e){}}
function sortSave(){try{localStorage.setItem(SORTKEY,SORT)}catch(e){}}
function sortName(tr){let v=tr.getAttribute('data-n')||'';try{return decodeURIComponent(v)}catch(e){return v}}
function sortRows(){
 let tb=document.querySelector('main>table tbody');if(!tb)return;
 let rows=[],all=tb.rows,i;
 for(i=0;i<all.length;i++)if(all[i].getAttribute('data-p'))rows.push(all[i]);
 if(!rows.length)return;
 let k=SORT.split(':')[0],d=SORT.split(':')[1];
 rows.sort(function(a,b){
  let da=a.getAttribute('data-d')==='1',db=b.getAttribute('data-d')==='1';
  if(da!==db)return da?-1:1;                      /* 不管按什么排，文件夹都在前 */
  let r=0;
  if(k==='size')r=(+a.getAttribute('data-s'))-(+b.getAttribute('data-s'));
  else if(k==='time')r=(+a.getAttribute('data-t'))-(+b.getAttribute('data-t'));
  if(!r)r=String(sortName(a)).localeCompare(String(sortName(b)),undefined,{numeric:true,sensitivity:'base'});
  return d==='desc'?-r:r});
 for(i=0;i<rows.length;i++)tb.appendChild(rows[i]);   /* 「..」不在这个列表里，所以留在最上面 */
 sortMark();
}
function sortMark(){
 let ths=document.querySelectorAll('main>table th.sort'),i;
 for(i=0;i<ths.length;i++){
  let th=ths[i],on=(SORT.split(':')[0]===th.getAttribute('data-k'));
  th.className=on?'sort on':'sort';
  th.setAttribute('data-dir',on?SORT.split(':')[1]:'');
 }
 let sel=document.getElementById('sortsel');if(sel)sel.value=SORT;
}
function sortBy(k){let d=(SORT.split(':')[0]===k&&SORT.split(':')[1]==='asc')?'desc':'asc';
 SORT=k+':'+d;sortSave();sortRows()}
function sortPick(v){SORT=v;sortSave();sortRows()}

/* ---------- 多选：勾几项，然后一次打包 / 复制 / 移动 / 删除 ---------- */
let PICK={};
function pickList(){let out=[];for(let k in PICK)if(PICK[k])out.push(k);return out}
function pickN(){return pickList().length}
function pick(el){
 let tr=el.closest('tr');if(!tr)return;
 let p=tr.getAttribute('data-p');
 if(el.checked)PICK[p]=1;else delete PICK[p];
 tr.classList.toggle('picked',el.checked);
 renderSel();
}
function pickAll(el){
 let rows=document.querySelectorAll('main>table tbody tr[data-p]'),i;
 for(i=0;i<rows.length;i++){
  let b=rows[i].querySelector('td.s input.ck'),p=rows[i].getAttribute('data-p');
  if(!b)continue;
  b.checked=!!el.checked;
  if(el.checked)PICK[p]=1;else delete PICK[p];
  rows[i].classList.toggle('picked',!!el.checked);
 }
 renderSel();
}
function selClear(){
 PICK={};
 let rows=document.querySelectorAll('main>table tbody tr[data-p]'),i;
 for(i=0;i<rows.length;i++){
  let b=rows[i].querySelector('td.s input.ck');
  if(b)b.checked=false;
  rows[i].classList.remove('picked');
 }
 let a=document.getElementById('ckall');if(a)a.checked=false;
 renderSel();
}
function renderSel(){
 let n=pickN(),bar=document.getElementById('selbar'),inf=document.getElementById('selinfo'),
     a=document.getElementById('ckall'),rows=document.querySelectorAll('main>table tbody tr[data-p]').length;
 if(bar)bar.classList.toggle('on',n>0);
 document.body.classList.toggle('selmode',n>0);
 if(inf)inf.textContent=(n>0?n+' 项已选':'');
 if(a)a.checked=(n>0&&n===rows);
}
function selZip(){
 let l=pickList();if(!l.length)return;
 touchAct();
 st('正在打包 '+l.length+' 项 …（在掌机上生成，下载会自动开始）');
 let f=document.getElementById('zipform');
 if(f&&f.parentNode)f.parentNode.removeChild(f);
 f=document.createElement('form');
 f.id='zipform';f.method='POST';f.action='/dlzip?root='+encodeURIComponent(R);
 f.target='zipframe';f.style.display='none';
 for(let i=0;i<l.length;i++){
  let h=document.createElement('input');
  h.type='hidden';h.name='p';h.value=l[i];f.appendChild(h);
 }
 document.body.appendChild(f);f.submit();
}
function selDel(){
 let l=pickList();if(!l.length)return;
 if(!confirm('删除 '+l.length+' 项？删掉就找不回来了。'))return;
 touchAct();
 let i=0,bad=[];
 function step(){
  if(i>=l.length){
   let n=l.length;
   selClear();
   if(bad.length)st('删掉了 '+(n-bad.length)+' / '+n+' 项，失败：'+bad.slice(0,3).join('，')
     +(bad.length>3?' …':''));
   else st('已删除 '+n+' 项');
   setTimeout(refresh,600);
   return;
  }
  let p=l[i++];
  if(l.length>1)st('正在删除 '+i+' / '+l.length+' …');
  fetch('/del?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p))
   .then(r=>r.json()).then(function(j){
    if(!j||!j.ok)bad.push(decodeURIComponent(p));
    step()})
   .catch(function(){bad.push(decodeURIComponent(p));step()});
 }
 step();
}
function clipMany(mode){
 let l=pickList();if(!l.length)return;
 let n=l.length;
 clipStore(CLIP={mode:mode,root:R,paths:l,ts:Date.now(),name:n+' 项'});
 renderPaste();selClear();
 st('已选中 '+n+' 项（'+(mode==='move'?'剪切':'复制')+'），打开目标文件夹点「📋 粘贴」');
}
function selCopy(){clipMany('copy')}
function selMove(){clipMany('move')}
sortLoad();sortRows();renderPaste();renderSel();

/* ---------- 搜索：后端递归比对文件名，结果留在本页，不打断上传 ---------- */
let SREQ=0;
function hlName(s,q){
 let i=s.toLowerCase().indexOf(q.toLowerCase());
 if(i<0)return esc(s);
 return esc(s.slice(0,i))+'<mark>'+esc(s.slice(i,i+q.length))+'</mark>'+esc(s.slice(i+q.length))}
function srUrl(p){return '/?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p)}
function srGo(url){if(UPLOADING||opActive())navTo(url);else location.href=url}
function parentOf(p){let i=p.lastIndexOf('/');return i<0?'':p.slice(0,i)}
function sresHideList(on){
 let tb=document.querySelector('main>table'),cr=document.querySelector('main .crumb');
 if(tb)tb.style.display=on?'none':'';
 if(cr)cr.style.display=on?'none':''}
function sresClose(){
 let el=document.getElementById('sres');
 if(el){el.classList.remove('on');el.innerHTML=''}
 sresHideList(false);
 let s=document.getElementById('sst');if(s)s.textContent=''}
function doSearch(){
 let inp=document.getElementById('sq'),el=document.getElementById('sres');
 if(!inp||!el)return;
 let q=inp.value.trim();
 if(!q){sresClose();st('先输入要搜索的名字（打一半也行）');inp.focus();return}
 let all=!!(document.getElementById('sall')||{}).checked;
 let stt=document.getElementById('sst'),myid=++SREQ,t0=Date.now();
 el.classList.add('on');
 el.innerHTML='<div class="sres-hd">正在搜索「'+esc(q)+'」…</div>';
 sresHideList(true);
 if(stt)stt.textContent='搜索中…';
 fetch('/search?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(all?'':P)
   +'&q='+encodeURIComponent(q),{cache:'no-store'})
  .then(function(r){return r.json()})
  .then(function(j){
   if(myid!==SREQ||!document.body.contains(el))return;
   if(stt)stt.textContent='';
   if(!j.ok){el.innerHTML='<div class="sres-hd">'+esc(j.error||'搜索失败')+'</div>';return}
   sresRender(j,q,Date.now()-t0)})
  .catch(function(e){
   if(myid!==SREQ||!document.body.contains(el))return;
   if(stt)stt.textContent='';
   el.innerHTML='<div class="sres-hd">搜索失败：'+esc(e&&e.message||e)+'</div>'})}
function sresRender(j,q,ms){
 let el=document.getElementById('sres');if(!el)return;
 sresHideList(true);
 let scope=j.base?('/'+esc(j.base)):'整张卡';
 let hd='<div class="sres-hd"><b>「'+esc(q)+'」</b> 找到 <b>'+j.items.length+'</b> 个'
  +(j.truncated?'（太多，只列前 '+j.items.length+' 个）':'')
  +'　·　扫描 '+j.scanned+' 项，用时 '+(j.ms!=null?j.ms:ms)+' ms　·　范围：'+scope
  +'<a class="x" href="#" data-act="close">✕ 关闭，回到文件列表</a></div>';
 if(!j.items.length){
  el.innerHTML=hd+'<div class="sres-hd">没找到。换个关键词，或者勾上「整张卡」从最外层找。</div>';
  return}
 let rows=j.items.map(function(x){
  let full=x.p?x.p+'/'+x.n:x.n;
  return '<tr data-p="'+esc(full)+'" data-d="'+(x.d?1:0)+'">'
   +'<td><span class="ico">'+(x.d?'📁':'📄')+'</span><a href="#" data-act="open">'+hlName(x.n,q)+'</a></td>'
   +'<td class="path" title="/'+esc(x.p)+'">/'+esc(x.p)+'</td>'
   +'<td class="size">'+(x.d?'—':fmt(x.s))+'</td><td class="date">'+esc(x.t)+'</td>'
   +'<td class="ops"><button data-act="open">'+(x.d?'打开':'📂 所在文件夹')+'</button>'
   +(x.d?'':'<a class="btn" href="#" data-act="dl">⬇ 下载</a>')
   +'<button class="opc" data-act="copy" title="复制，然后到目标文件夹点「📋 粘贴」">复制</button>'
   +'<button class="opc" data-act="move" title="移动（剪切），然后到目标文件夹点「📋 粘贴」">移动</button>'
   +'</td></tr>'}).join('');
 el.innerHTML=hd+'<table><thead><tr><th>名称</th><th>位置</th><th>大小</th><th>修改时间</th>'
  +'<th style="text-align:right">操作</th></tr></thead><tbody>'+rows+'</tbody></table>'}
document.addEventListener('click',function(e){
 if(!(e.target&&e.target.closest))return;
 if(e.target.closest('#sres .sres-hd .x')||e.target.closest('#sres [data-act="close"]')){
  e.preventDefault();sresClose();return}
 let t=e.target.closest('#sres [data-act]');if(!t)return;
 e.preventDefault();
 let tr=t.closest('tr');if(!tr)return;
 let p=tr.getAttribute('data-p')||'',isDir=tr.getAttribute('data-d')==='1';
 let act=t.getAttribute('data-act');
 if(act==='open'){srGo(srUrl(isDir?p:parentOf(p)));return}
 if(act==='dl'){location.href='/dl?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p);return}
 if(act==='copy'||act==='move'){clipSel(act,encodeURIComponent(p));sresClose()}
});
/* ---------- 拖拽上传 ---------- */
document.getElementById('dropdir').textContent=P?'/'+P:'根目录';
function hasFiles(e){return !!(e.dataTransfer&&[...(e.dataTransfer.types||[])].indexOf('Files')>=0)}
let _dz=0;
function ov_(on){let o=document.getElementById('dropov');if(on)o.classList.add('on');else o.classList.remove('on')}
document.addEventListener('dragenter',function(e){if(!hasFiles(e))return;e.preventDefault();_dz++;ov_(true)});
document.addEventListener('dragover',function(e){if(!hasFiles(e))return;e.preventDefault();
 e.dataTransfer.dropEffect='copy';ov_(true)});
document.addEventListener('dragleave',function(e){if(!hasFiles(e))return;_dz--;if(_dz<=0){_dz=0;ov_(false)}});
document.addEventListener('drop',function(e){
 if(!hasFiles(e))return;
 e.preventDefault();e.stopPropagation();_dz=0;ov_(false);
 let dt=e.dataTransfer;
 collectDrop(dt).then(function(list){
  if(!list.length){st('没有可上传的文件');return}
  enqueue(list)});
});
/* ---------- 上传中切目录：不整页刷新，只换 header/main（XHR 不会被打断） ---------- */
function navTo(url,replace){
 let fu=url;
 fetch(url,{cache:'no-store'}).then(function(r){if(!r.ok)throw 0;fu=r.url||url;return r.text()})
  .then(function(t){
   let d=new DOMParser().parseFromString(t,'text/html');
   let nh=d.querySelector('header'),nm=d.querySelector('main');
   let ch=document.querySelector('header'),cm=document.querySelector('main');
   if(!nh||!nm||!ch||!cm){location.href=url;return}
   ch.innerHTML=nh.innerHTML;cm.innerHTML=nm.innerHTML;
   PICK={};renderSel();
   /* header / main 是新换进来的，剪贴板按钮和防休眠开关要按当前状态重画一遍 */
   renderPaste();renderAwake();renderTheme();renderQ();renderActs();touchAct();
   try{let u=new URL(fu,location.href);
    R=u.searchParams.get('root')||R;P=u.searchParams.get('p')||'';
    try{localStorage.setItem('bfm.lastdir.'+R,P||'')}catch(e){}
    document.getElementById('dropdir').textContent=P?'/'+P:'根目录';
    if(replace)history.replaceState(null,'',u.href);else history.pushState(null,'',u.href);
   }catch(e){}
   window.scrollTo(0,0);
  }).catch(function(){location.href=url});
}
function refresh(){if(UPLOADING||opActive())navTo(location.href,true);else location.reload()}
/* card switch when the target card lacks the current folder: go to the last folder used on that card */
document.addEventListener('click',function(e){
 if(e.defaultPrevented||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
 let a=e.target&&e.target.closest?e.target.closest('a.root[data-miss]'):null;
 if(!a)return;
 let card=a.getAttribute('data-card')||'',last='';
 try{last=localStorage.getItem('bfm.lastdir.'+card)||''}catch(_){}
 a.href='/?root='+encodeURIComponent(card)+'&p='+encodeURIComponent(last)
   +'&miss='+encodeURIComponent(a.getAttribute('data-miss'));
},true);
document.addEventListener('click',function(e){
 /* 上传或机内复制 / 移动进行中接管目录切换：弹窗与后台任务不中断 */
 if(!(UPLOADING||opActive())||e.defaultPrevented)return;
 if(e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
 let a=e.target&&e.target.closest?e.target.closest('a'):null;if(!a)return;
 let h=a.getAttribute('href')||'';
 if(h.indexOf('/?root=')!==0)return;      /* 下载链接 /dl 不拦，浏览器照样直接下 */
 e.preventDefault();navTo(a.href);
});
window.addEventListener('popstate',function(){
 if(UPLOADING||opActive())navTo(location.href,true);else location.reload();
});
/* 上传中切到「游戏管理」：整页跳转会中断传输，先确认；确认后走取消流程清掉断点再跳 */
document.addEventListener('click',function(e){
 if(e.defaultPrevented||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
 if(!(UPLOADING||Q.some(function(t){return t.state!=='done'})))return;
 let a=e.target&&e.target.closest?e.target.closest('a'):null;if(!a)return;
 let h=a.getAttribute('href')||'';
 if(h.indexOf('/library')!==0&&h.indexOf('/store')!==0&&h.indexOf('/themes')!==0)return;
 e.preventDefault();
 if(!window.confirm('正在上传文件，切到「游戏管理 / 商店管理」会中断当前传输。\\n确定中断传输并离开吗？'))return;
 doCancelAll(a.href);
});
window.addEventListener('beforeunload',function(ev){
 if(UPLOADING||Q.some(function(t){return t.state!=='done'})){ev.preventDefault();ev.returnValue='';return '';}
});
function collectDrop(dt){
 let items=dt.items?[...dt.items]:[],entries=[],plain=[];
 items.forEach(function(it){
  if(it.kind!=='file')return;
  if(it.webkitGetAsEntry){let en=it.webkitGetAsEntry();if(en){entries.push(en);return}}
  let f=it.getAsFile?it.getAsFile():null;if(f)plain.push({f:f,sub:''});
 });
 if(entries.length){
  return Promise.all(entries.map(function(en){return walkEntry(en,'')})).then(function(a){
   return a.reduce(function(x,y){return x.concat(y)},[]).concat(plain)})
 }
 if(plain.length)return Promise.resolve(plain);
 return Promise.resolve([...(dt.files||[])].map(function(f){return {f:f,sub:''}}))
}
function walkEntry(en,base){
 return new Promise(function(res){
  if(en.isFile){en.file(function(f){res([{f:f,sub:base}])},function(){res([])});return}
  if(!en.isDirectory){res([]);return}
  let rd=en.createReader(),all=[];
  (function step(){
   rd.readEntries(function(batch){
    if(!batch.length){
     Promise.all(all.map(function(x){return walkEntry(x,base+en.name+'/')})).then(function(a){
      res(a.reduce(function(p,q){return p.concat(q)},[]))});
     return
    }
    all=all.concat([...batch]);step()
   },function(){res([])})
  })()
 })
}
/* ============ v1.0.23：新建文件夹（手机用弹窗名）、全选、文本编辑、右键菜单、框选 ============ */
function mkAsk(){
 let inp=document.getElementById('nd');
 let n=(inp&&inp.offsetParent)?inp.value.trim():'';
 if(!n){let v=window.prompt('新建文件夹名称：','');if(v==null)return;n=v.trim()}
 if(!n)return;
 fetch('/mk?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(P)+'&n='+encodeURIComponent(n))
  .then(r=>r.json()).then(j=>{st(j.ok?'已创建':j.error);if(j.ok){if(inp)inp.value='';setTimeout(refresh,300)}})
}
function selAll(){let a=document.getElementById('ckall');if(a){a.checked=true;pickAll(a)}}
function syncPickedRows(){
 let rows=document.querySelectorAll('main>table tbody tr[data-p]'),i;
 for(i=0;i<rows.length;i++){
  let p=rows[i].getAttribute('data-p'),on=!!PICK[p],ck=rows[i].querySelector('td.s input.ck');
  if(ck)ck.checked=on;rows[i].classList.toggle('picked',on);
 }
 renderSel();
}
/* ---------- 文本文件在线打开 / 编辑 / 保存（txt / md / 配置等） ---------- */
let TX={p:'',name:'',enc:'utf-8',orig:'',dirty:false,busy:false,md:false,saved:false};
function txEl(id){return document.getElementById(id)}
function txSetDirty(d){
 TX.dirty=!!d;let e=txEl('txdirty'),b=txEl('txsave');
 if(e){e.textContent=d?'● 已修改，未保存':'已保存';e.classList.toggle('on',!!d)}
 if(b)b.disabled=!(d&&!TX.busy);
}
function txStatus(t){let e=txEl('txst');if(e)e.textContent=t}
function txGutter(){
 let ta=txEl('txedit'),ln=txEl('txln');if(!ta||!ln)return;
 let n=ta.value.split('\\n').length;
 if(ln.getAttribute('data-n')!==String(n)){
  ln.setAttribute('data-n',String(n));
  let s='';for(let i=1;i<=n;i++)s+=i+(i<n?'\\n':'');ln.textContent=s;
 }
 ln.scrollTop=ta.scrollTop;
}
function txOpen(p){
 if(!p||TX.busy)return;
 ctxHide();
 TX.p=p;TX.saved=false;TX.busy=true;TX.dirty=false;
 TX.name=decodeURIComponent(p).split('/').pop();
 TX.md=/\\.(md|markdown)$/i.test(TX.name);
 let box=txEl('txbox');box.classList.remove('view');box.classList.add('on');
 let ta=txEl('txedit');ta.value='';ta.scrollTop=0;ta.scrollLeft=0;
 txEl('txview').innerHTML='';txEl('txview').scrollTop=0;
 txEl('txname').textContent=TX.name;txEl('txname').title=decodeURIComponent(p);
 txEl('txmeta').textContent='读取中…';
 txEl('txprev').style.display=TX.md?'':'none';
 txEl('txprev').classList.remove('on');txEl('txprev').textContent='👁 预览';
 txEl('txsave').disabled=true;
 txEl('txdirty').textContent='';txEl('txdirty').classList.remove('on');
 txStatus('正在读取文件…');
 setTimeout(function(){try{ta.focus()}catch(e){}},30);
 fetch('/api/text?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p),{cache:'no-store'})
  .then(function(r){return r.json().catch(function(){return {ok:false,error:'服务返回异常 HTTP '+r.status}})})
  .then(function(j){
   TX.busy=false;
   if(!j||!j.ok){txEl('txmeta').textContent='';txStatus('打开失败：'+((j&&j.error)||'读取失败'));return}
   TX.enc=j.encoding||'utf-8';TX.orig=j.content||'';
   ta.value=TX.orig;
   txEl('txmeta').textContent=(j.size!=null?fmt(j.size):'')+(j.mtime?' · '+j.mtime:'')+' · '+(j.encoding||'');
   txGutter();txSetDirty(false);
   txStatus(TX.md?'编辑中 · 可点右上角「预览」看排版（Ctrl+S 保存）':'编辑中（Ctrl+S 保存）');
  }).catch(function(e){
   TX.busy=false;txEl('txmeta').textContent='';txStatus('读取失败：'+((e&&e.message)||e));
  });
}
function txSave(){
 if(TX.busy||!TX.p)return;
 let ta=txEl('txedit');if(!ta)return;
 if(ta.value===TX.orig){txSetDirty(false);txStatus('内容没有变化，无需保存');return}
 TX.busy=true;txSetDirty(true);txStatus('正在保存…');
 fetch('/api/text/save?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(TX.p),{
  method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({content:ta.value,encoding:TX.enc})
 }).then(function(r){return r.json().catch(function(){return {ok:false,error:'服务返回异常 HTTP '+r.status}})})
  .then(function(j){
   TX.busy=false;
   if(!j||!j.ok){txSetDirty(true);txStatus('保存失败：'+((j&&j.error)||'未知错误'));return}
   TX.orig=ta.value;TX.saved=true;txSetDirty(false);
   if(j.encoding)TX.enc=j.encoding;
   txEl('txmeta').textContent=(j.size!=null?fmt(j.size):'')+(j.mtime?' · '+j.mtime:'')+' · '+TX.enc;
   txStatus('已保存 '+(j.mtime||''));
   try{st('已保存：'+TX.name)}catch(e){}
  }).catch(function(e){
   TX.busy=false;txSetDirty(true);txStatus('保存失败：'+((e&&e.message)||e));
  });
}
function txClose(){
 if(TX.busy)return;
 if(TX.dirty&&!window.confirm('「'+TX.name+'」还有改动没保存，确定放弃并关闭？'))return;
 let box=txEl('txbox');box.classList.remove('on');box.classList.remove('view');
 let saved=TX.saved,name=TX.name;
 TX.p='';TX.dirty=false;TX.saved=false;
 txEl('txedit').value='';txEl('txview').innerHTML='';
 if(saved){try{st('已保存：'+name)}catch(e){};setTimeout(function(){try{refresh()}catch(e){}},120)}
}
function mdInline(s){
 s=s.replace(/`([^`]+)`/g,'<code>$1</code>');
 s=s.replace(/!\\[([^\\]]*)\\]\\(([^)\\s]+)\\)/g,function(m,a,u){return '<span style="color:#8b9aab">[图片：'+a+']</span>'});
 s=s.replace(/\\[([^\\]]+)\\]\\(([^)\\s]+)\\)/g,function(m,t,u){
  return /^(https?:|\\/|#|\\.)/i.test(u)?'<a href="'+u+'" target="_blank" rel="noopener">'+t+'</a>':t});
 s=s.replace(/\\*\\*([^*]+)\\*\\*/g,'<strong>$1</strong>').replace(/__([^_]+)__/g,'<strong>$1</strong>');
 s=s.replace(/~~([^~]+)~~/g,'<del>$1</del>');
 s=s.replace(/(^|[^*])\\*([^*\\n]+)\\*/g,'$1<em>$2</em>');
 return s;
}
function mdToHtml(src){
 let lines=String(src||'').replace(/\\r\\n?/g,'\\n').split('\\n'),out=[],i,list=null,inCode=false,code=[];
 function closeList(){if(list){out.push('</'+list+'>');list=null}}
 for(i=0;i<lines.length;i++){
  let ln=lines[i];
  if(/^\\s*```/.test(ln)){
   if(!inCode){closeList();inCode=true;code=[]}
   else{inCode=false;out.push('<pre><code>'+esc(code.join('\\n'))+'</code></pre>')}
   continue;
  }
  if(inCode){code.push(ln);continue}
  if(/^\\s*$/.test(ln)){closeList();continue}
  let m=ln.match(/^(#{1,6})\\s+(.*)$/);
  if(m){closeList();let lv=Math.min(4,m[1].length);
   out.push('<h'+lv+'>'+mdInline(esc(m[2].trim()))+'</h'+lv+'>');continue}
  if(/^\\s*([-*_])\\s*(\\1\\s*){2,}$/.test(ln)){closeList();out.push('<hr>');continue}
  if(/^\\s*>\\s?/.test(ln)){closeList();out.push('<blockquote>'+mdInline(esc(ln.replace(/^\\s*>\\s?/,''))) +'</blockquote>');continue}
  m=ln.match(/^\\s*[-*+]\\s+(.*)$/);
  if(m){if(list!=='ul'){closeList();list='ul';out.push('<ul>')}out.push('<li>'+mdInline(esc(m[1]))+'</li>');continue}
  m=ln.match(/^\\s*\\d+[.)]\\s+(.*)$/);
  if(m){if(list!=='ol'){closeList();list='ol';out.push('<ol>')}out.push('<li>'+mdInline(esc(m[1]))+'</li>');continue}
  closeList();
  out.push('<p>'+mdInline(esc(ln))+'</p>');
 }
 if(inCode)out.push('<pre><code>'+esc(code.join('\\n'))+'</code></pre>');
 closeList();
 return out.join('\\n')||'<p style="color:#8b9aab">（空文件）</p>';
}
function txPreviewToggle(){
 if(!TX.md)return;
 let box=txEl('txbox'),view=!box.classList.contains('view');
 if(view){
  let ta=txEl('txedit');
  txEl('txview').innerHTML=mdToHtml(ta.value);
  box.classList.add('view');
  txEl('txprev').textContent='✎ 编辑';txEl('txprev').classList.add('on');
  txStatus('预览模式（'+(TX.dirty?'显示的是当前编辑内容，记得保存':'与文件一致')+'）');
 }else{
  box.classList.remove('view');
  txEl('txprev').textContent='👁 预览';txEl('txprev').classList.remove('on');
  txStatus('编辑中（Ctrl+S 保存）');
  try{txEl('txedit').focus()}catch(e){}
 }
}
(function(){
 let ta=txEl('txedit');if(!ta)return;
 ta.addEventListener('input',function(){
  txGutter();txSetDirty(ta.value!==TX.orig);
  if(TX.md&&txEl('txbox').classList.contains('view'))txEl('txview').innerHTML=mdToHtml(ta.value);
 });
 ta.addEventListener('scroll',function(){let g=txEl('txln');if(g)g.scrollTop=ta.scrollTop});
 ta.addEventListener('keydown',function(e){
  if(e.key==='Tab'&&!e.ctrlKey&&!e.altKey&&!e.metaKey){
   e.preventDefault();
   let s=ta.selectionStart,en=ta.selectionEnd,v=ta.value;
   ta.value=v.slice(0,s)+'  '+v.slice(en);ta.selectionStart=ta.selectionEnd=s+2;
   txGutter();txSetDirty(ta.value!==TX.orig);
  }
 });
 let box=txEl('txbox');
 if(box)box.addEventListener('mousedown',function(e){if(e.target===box)txClose()});
})();
document.addEventListener('keydown',function(e){
 let box=txEl('txbox');if(!box||!box.classList.contains('on'))return;
 if(e.key==='Escape'){e.preventDefault();e.stopPropagation();ctxHide();txClose();return}
 if((e.ctrlKey||e.metaKey)&&(e.key==='s'||e.key==='S')){e.preventDefault();e.stopPropagation();txSave();return}
},true);
/* ---------- 电脑网页端右键菜单：行操作 + 空白区操作 ---------- */
let CTXMODE={type:'blank'};
function ctxHide(){let el=document.getElementById('ctx');if(!el)return;el.classList.remove('on');el.innerHTML=''}
function ctxItem(ic,lb,act,danger){
 return '<div class="ci'+(danger?' danger':'')+'" data-act="'+act+'"><span class="ic">'+ic+'</span><span class="lb">'+lb+'</span></div>';
}
function ctxSep(){return '<div class="sep"></div>'}
function ctxShow(x,y,html){
 let el=document.getElementById('ctx');if(!el)return;
 el.innerHTML=html;el.classList.add('on');
 let r=el.getBoundingClientRect(),vw=window.innerWidth,vh=window.innerHeight;
 if(x+r.width>vw-6)x=Math.max(6,vw-r.width-6);
 if(y+r.height>vh-6)y=Math.max(6,vh-r.height-6);
 el.style.left=x+'px';el.style.top=y+'px';
}
function ctxRun(act){
 let m=CTXMODE,p=m.p;ctxHide();
 if(act==='open'){
  if(m.dir)srGo(srUrl(p));
  else if(m.text)txOpen(p);
  else location.href='/dl?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p);
 }else if(act==='edit')txOpen(p);
 else if(act==='dl')location.href='/dl?root='+encodeURIComponent(R)+'&p='+encodeURIComponent(p);
 else if(act==='copy')clipSel('copy',p);
 else if(act==='move')clipSel('move',p);
 else if(act==='rename')rn(p);
 else if(act==='del')del_(p);
 else if(act==='zip')selZip();
 else if(act==='mcopy')selCopy();
 else if(act==='mmove')selMove();
 else if(act==='mdel')selDel();
 else if(act==='clearsel')selClear();
 else if(act==='all')selAll();
 else if(act==='refresh')refresh();
 else if(act==='paste')pasteClip();
 else if(act==='mk')mkAsk();
 else if(act==='upload'){let u=document.getElementById('u');if(u)u.click()}
}
document.addEventListener('contextmenu',function(e){
 let t=e.target;if(!t||!t.closest)return;
 if(t.closest('#ctx,#txbox'))return;
 if(t.closest('input,textarea,select'))return;
 let tr=t.closest('main>table tbody tr[data-p]');
 let inMain=t.closest('main');
 if(!tr&&!inMain)return;
 e.preventDefault();
 if(tr){
  let p=tr.getAttribute('data-p'),dir=tr.getAttribute('data-d')==='1',isText=tr.getAttribute('data-x')==='1';
  if(!PICK[p]){PICK={};PICK[p]=1;syncPickedRows()}
  let sel=pickList(),nm=decodeURIComponent(p).split('/').pop();
  let h='<div class="ct" title="'+esc(decodeURIComponent(p))+'">'+esc(nm)+'</div>';
  if(sel.length>1){
   h+='<div class="ct" style="padding-top:0">已选 '+sel.length+' 项</div>'+ctxSep();
   h+=ctxItem('📦','打包下载 ZIP（'+sel.length+' 项）','zip');
   h+=ctxItem('📋','复制 '+sel.length+' 项','mcopy')+ctxItem('✂️','移动 '+sel.length+' 项','mmove');
   h+=ctxSep()+ctxItem('🗑','删除 '+sel.length+' 项','mdel',true)+ctxSep()+ctxItem('✖','取消选择','clearsel');
   CTXMODE={type:'multi',p:p,dir:dir,text:isText};
  }else{
   if(dir)h+=ctxItem('📂','打开文件夹','open');
   else if(isText)h+=ctxItem('📝','打开编辑（可预览 Markdown）','edit');
   if(dir)h+=ctxItem('📦','打包下载 ZIP','dl');
   else h+=ctxItem('⬇','下载','dl');
   h+=ctxSep()+ctxItem('📋','复制','copy')+ctxItem('✂️','移动','move');
   h+=ctxSep()+ctxItem('✏️','重命名','rename')+ctxItem('🗑','删除','del',true);
   CTXMODE={type:'one',p:p,dir:dir,text:isText};
  }
  ctxShow(e.clientX,e.clientY,h);
  return;
 }
 let h='<div class="ct">文件管理</div>';
 h+=ctxItem('🔄','刷新列表','refresh')+ctxItem('☑️','全选当前文件夹','all');
 if(pickN()>0)h+=ctxItem('✖','取消选择（已选 '+pickN()+' 项）','clearsel');
 h+=ctxSep();
 if(clipList().length)h+=ctxItem('📋',(CLIP.mode==='move'?'粘贴（移动）':'粘贴')+'：'+CLIP.name,'paste');
 h+=ctxItem('📁','新建文件夹','mk')+ctxItem('⬆','上传文件','upload');
 CTXMODE={type:'blank'};
 ctxShow(e.clientX,e.clientY,h);
});
document.addEventListener('click',function(e){
 let el=e.target&&e.target.closest?e.target.closest('#ctx .ci'):null;
 if(el){e.preventDefault();e.stopPropagation();ctxRun(el.getAttribute('data-act'));return}
 if(e.target&&e.target.closest&&!e.target.closest('#ctx'))ctxHide();
},true);
window.addEventListener('scroll',function(){ctxHide()},true);
window.addEventListener('resize',function(){ctxHide()});
window.addEventListener('blur',function(){ctxHide()});
/* ---------- 框选（鼠标在列表里拖出选框，框到哪几行就选中哪几行；按住 Ctrl 追加） ---------- */
let BOX={on:false,x0:0,y0:0,moved:false,base:null};
let SUPPRESS_CLICK=false;
function boxApply(x1,y1,x2,y2){
 let rows=document.querySelectorAll('main>table tbody tr[data-p]'),i;
 let base=BOX.base||{};
 PICK={};
 for(let k in base)PICK[k]=1;
 for(i=0;i<rows.length;i++){
  let r=rows[i].getBoundingClientRect();
  if(r.bottom<y1||r.top>y2||r.right<x1||r.left>x2)continue;
  PICK[rows[i].getAttribute('data-p')]=1;
 }
 for(i=0;i<rows.length;i++){
  let p=rows[i].getAttribute('data-p'),on=!!PICK[p],ck=rows[i].querySelector('td.s input.ck');
  if(ck)ck.checked=on;rows[i].classList.toggle('picked',on);
 }
 renderSel();
}
document.addEventListener('mousedown',function(e){
 if(e.button!==0)return;
 let t=e.target;if(!t||!t.closest)return;
 if(t.closest('#txbox,#ctx,button,a,input,select,textarea,label,#mbar,#selbar'))return;
 if(!t.closest('main>table'))return;
 BOX.on=true;BOX.moved=false;BOX.x0=e.clientX;BOX.y0=e.clientY;
 BOX.base=(e.ctrlKey||e.metaKey)?(function(){let o={};for(let k in PICK)if(PICK[k])o[k]=1;return o})():null;
 e.preventDefault();
},true);
document.addEventListener('mousemove',function(e){
 if(!BOX.on)return;
 let dx=e.clientX-BOX.x0,dy=e.clientY-BOX.y0;
 if(!BOX.moved){
  if(Math.abs(dx)<5&&Math.abs(dy)<5)return;
  BOX.moved=true;
  document.documentElement.classList.add('boxing');
 }
 let x1=Math.max(0,Math.min(BOX.x0,e.clientX)),y1=Math.min(BOX.y0,e.clientY);
 let x2=Math.min(window.innerWidth,Math.max(BOX.x0,e.clientX)),y2=Math.max(BOX.y0,e.clientY);
 let el=document.getElementById('boxsel');
 if(el){el.style.left=x1+'px';el.style.top=y1+'px';el.style.width=Math.max(0,x2-x1)+'px';el.style.height=Math.max(0,y2-y1)+'px';el.classList.add('on')}
 let vh=window.innerHeight;
 if(e.clientY>vh-28)window.scrollBy(0,16);else if(e.clientY<28)window.scrollBy(0,-16);
 boxApply(x1,y1,x2,y2);
});
document.addEventListener('mouseup',function(e){
 if(e.button!==0||!BOX.on)return;
 BOX.on=false;
 let el=document.getElementById('boxsel');if(el)el.classList.remove('on');
 document.documentElement.classList.remove('boxing');
 if(BOX.moved){SUPPRESS_CLICK=true;setTimeout(function(){SUPPRESS_CLICK=false},60)}
 BOX.moved=false;BOX.base=null;
});
/* ---------- 手机长按多选（MT 风格）：按住一行 0.45 秒切换选中 ---------- */
let LP={timer:0,x:0,y:0,tr:null,fired:false};
let LONGPRESSED=false;
document.addEventListener('touchstart',function(e){
 let t=e.target;if(!t||!t.closest||e.touches.length!==1)return;
 if(t.closest('button,a,input,select,textarea,label,#ctx,#txbox,#mbar,#selbar,.ops'))return;
 let tr=t.closest('main>table tbody tr[data-p]');if(!tr)return;
 LP.x=e.touches[0].clientX;LP.y=e.touches[0].clientY;LP.tr=tr;LP.fired=false;
 clearTimeout(LP.timer);
 LP.timer=setTimeout(function(){
  LP.fired=true;
  let p=tr.getAttribute('data-p'),ck=tr.querySelector('td.s input.ck');
  if(PICK[p]){delete PICK[p];if(ck)ck.checked=false;tr.classList.remove('picked')}
  else{PICK[p]=1;if(ck)ck.checked=true;tr.classList.add('picked')}
  renderSel();
  try{if(navigator.vibrate)navigator.vibrate(15)}catch(x){}
 },450);
},{passive:true});
document.addEventListener('touchmove',function(e){
 if(!LP.timer)return;
 let t=e.touches[0];
 if(Math.abs(t.clientX-LP.x)>10||Math.abs(t.clientY-LP.y)>10){clearTimeout(LP.timer);LP.timer=0}
},{passive:true});
document.addEventListener('touchend',function(){
 if(!LP.timer)return;
 clearTimeout(LP.timer);LP.timer=0;
 if(LP.fired){LP.fired=false;LONGPRESSED=true;setTimeout(function(){LONGPRESSED=false},400)}
},{passive:true});
/* 拖选 / 长按结束后吞掉紧跟其后的 click，避免误打开文件；手机点行空白处等于点名称 */
document.addEventListener('click',function(e){
 if(SUPPRESS_CLICK||LONGPRESSED){e.preventDefault();e.stopPropagation();SUPPRESS_CLICK=false;LONGPRESSED=false;return}
 if(e.defaultPrevented||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
 let t=e.target;if(!t||!t.closest)return;
 if(t.closest('a,button,input,select,textarea,label,#ctx,#txbox,#mbar,#selbar'))return;
 if(!window.matchMedia||!window.matchMedia('(max-width:760px)').matches)return;
 let tr=t.closest('main>table tbody tr[data-p]');if(!tr)return;
 if(t.closest('td.s'))return;
 let a=tr.querySelector('td:nth-child(2) a');if(a)a.click();
},true);
/* 文本文件：点名称打开在线编辑器（无脚本时仍走 /dl 下载兜底） */
document.addEventListener('click',function(e){
 if(e.defaultPrevented||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
 let a=e.target&&e.target.closest?e.target.closest('a.txlink'):null;if(!a)return;
 let tr=a.closest('tr[data-p]');if(!tr)return;
 e.preventDefault();e.stopPropagation();touchAct();
 txOpen(tr.getAttribute('data-p'));
},true);
/* 每次打开页面：先恢复剪贴板、主题和防休眠开关，再看一眼有没有没传完的任务 */
CLIP=clipLoad();renderPaste();
renderTheme();
awInit();
rsMaybe();
opAttach();
</script></body></html>"""





# ---------- 页面上的「一键备份配置 / 一键导入配置」弹窗（文字走 T()） ----------
def backup_ui_html():
    bkt = {
        "scan": "正在扫描可备份的目录…",
        "empty": "这张卡上没有找到可备份的目录",
        "selInfo": "已选 %d 项 · %s",
        "none": "未选择任何内容",
        "pick": "请先勾选要备份的内容",
        "starting": "已开始打包下载 … 保存好浏览器下载的 zip 即可",
        "err": "操作失败",
        "net": "网络错误或连接中断",
        "noFile": "请先选择备份 zip 文件",
        "reading": "正在读取备份内容…",
        "pickSome": "请至少勾选一项要导入的内容",
        "confirm": "将把备份写入 %s 的根目录，同名文件会被覆盖，继续吗？",
        "confirm2": "将把选中的 %d 项导入到 %s 的根目录，同名文件会被覆盖，继续吗？",
        "uploading": "正在上传备份…",
        "extracting": "上传完成，正在解压导入…",
        "modeSel": "选择导入",
        "modeSelH": "先读取压缩包目录，可勾选要恢复的分组 / 条目",
        "modeAll": "全部导入",
        "modeAllH": "不读取压缩包，直接上传并恢复备份里的全部内容",
        "allSum": "全部内容（不读取压缩包）",
        "allReady": "已选「全部导入」：不会读取压缩包，点「开始导入」直接上传并恢复全部内容",
        "done": "导入完成：%d 个文件（%s）",
        "skipped": "，跳过 %d 项",
        "from": "备份时间 %s",
        "big": "所选内容约 %s，打包下载会比较慢，继续吗？",
        "card1": "卡1 /data",
        "card2": "卡2 /run/sd2",
        "gmeta": {
            "roms": ["游戏 ROM（可按机种选）",
                     "只导入勾选的机种"],
            "cheats": ["金手指",
                       "金手指数据库 / 配置"],
            "shaders": ["着色器（Shader）",
                        "画面滤镜 / 着色器配置"],
            "store": ["商店与应用（store）",
                      "应用、目录、图标与商店数据"],
            "saves": ["存档与即时存档",
                      "存档、即时存档及相关目录"],
        },
    }
    title = "💾 配置备份与导入"
    close_t = "关闭"
    tab_exp = "💾 一键备份配置"
    tab_imp = "📥 一键导入配置"
    src = "来源卡："
    dst = "导入到："
    scan = "正在扫描可备份的目录…"
    none = "未选择任何内容"
    go = "⬇ 打包并下载备份 ZIP"
    imp_hint = "选择之前用「一键备份配置」生成的 zip（或相同结构的 zip）。按 zip 里的相对路径解压写入所选卡根目录，同名文件会被覆盖。"
    im_go = "⬆ 开始导入"
    css = """<style>
#bkbox{position:fixed;inset:0;background:rgba(20,30,45,.5);display:none;align-items:center;justify-content:center;z-index:130;padding:10px}
#bkbox.on{display:flex}
#bkbox .bkw{background:#fff;color:#1a2b3c;border-radius:12px;width:min(620px,100%);max-height:92vh;display:flex;flex-direction:column;box-shadow:0 18px 50px #0005;overflow:hidden}
#bkbox .bkhd{display:flex;align-items:center;justify-content:space-between;padding:12px 14px 8px;font-weight:700;font-size:15px}
#bkbox .bkx{border:1px solid #ccd2da;background:#f4f7fa;color:#1a2b3c;border-radius:8px;padding:4px 10px;cursor:pointer;font-size:14px}
#bkbox .bktabs{display:flex;gap:6px;padding:0 14px 8px}
#bkbox .bktabs button{flex:1 1 0;padding:8px 6px;font-size:13px;border:1px solid #ccd2da;background:#f4f7fa;color:#33475b;border-radius:8px;cursor:pointer}
#bkbox .bktabs button.on{background:#3a7bd5;border-color:#3a7bd5;color:#fff;font-weight:700}
#bkbox .bkp{padding:4px 14px 10px;overflow:auto;flex:1 1 auto;min-height:0}
#bkbox .bkrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;font-size:13px;color:#33475b}
#bkbox .bkrow select{padding:6px 8px;border:1px solid #ccd2da;border-radius:6px;background:#fff;color:#1a2b3c;font-size:13px}
#bkbox .bksum{margin-left:auto;font-size:12px;color:#5a6a7a;font-variant-numeric:tabular-nums}
#bkbox .bklist{border:1px solid #e2e8ef;border-radius:8px;padding:2px 8px 6px;max-height:46vh;overflow:auto;background:#fbfcfe}
#bkbox #imList{max-height:34vh;margin-top:8px}
#bkbox .bkg{padding:6px 0;border-bottom:1px solid #eef2f6}
#bkbox .bkg:last-child{border-bottom:none}
#bkbox .bkgh{display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:13px;cursor:pointer}
#bkbox .bkhint{font-size:12px;color:#6b7a89}
#bkbox .bkh2{margin:2px 0 8px;line-height:1.55}
#bkbox .bkmodes{display:flex;gap:8px;flex-wrap:wrap;margin:4px 0 8px}
#bkbox .bkmode{flex:1 1 210px;display:flex;align-items:flex-start;gap:7px;border:1px solid #ccd2da;border-radius:8px;padding:7px 9px;font-size:13px;color:#33475b;cursor:pointer;background:#f7fafc;line-height:1.35}
#bkbox .bkmode input{margin-top:2px;flex:none}
#bkbox .bkmode span{min-width:0}
#bkbox .bkmode b{display:block;font-weight:700}
#bkbox .bkmode .bkhint{display:block;font-weight:400;margin-top:2px;line-height:1.4}
#bkbox .bkmode.on{border-color:#3a7bd5;background:#e8f1fd}
#bkbox .bkiw{display:flex;flex-wrap:wrap;gap:5px 10px;padding:5px 0 0 20px}
#bkbox .bki{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;color:#33475b;cursor:pointer;background:#f1f5f9;border:1px solid #e2e8ef;border-radius:7px;padding:4px 8px}
#bkbox .bki .bks{color:#7a8ea1;font-size:11.5px;white-space:nowrap}
#bkbox .bkmany{max-height:168px;overflow:auto;padding-right:4px}
#bkbox .bkacts{display:flex;align-items:center;gap:8px;margin-top:10px;flex-wrap:wrap}
#bkbox .bkacts .bkhint{flex:1 1 120px;min-width:0}
#bkbox .bkacts button.pri{background:#3a7bd5;border:1px solid #3a7bd5;color:#fff;border-radius:8px;padding:9px 14px;font-size:13px;cursor:pointer;font-weight:600}
#bkbox .bkacts button.pri:hover{background:#2f6ac0}
#bkbox .bkacts button.pri:disabled{opacity:.55;cursor:not-allowed}
#bkbox input[type=file]{width:100%;padding:8px;border:1px dashed #b9c6d3;border-radius:8px;background:#f7fafc;color:#33475b;font-size:12.5px;box-sizing:border-box}
#bkbox .bkinfo{margin-top:8px;font-size:12.5px;color:#33475b;word-break:break-all}
#bkbox .bkprog{display:none;height:10px;background:#e6ecf2;border-radius:6px;overflow:hidden;margin-top:8px}
#bkbox .bkprog.on{display:block}
#bkbox .bkprog>div{height:100%;width:0;background:#3a7bd5;transition:width .15s linear}
#bkbox .bkres{margin-top:8px;font-size:12.5px;color:#2e7d32;line-height:1.55;word-break:break-word}
#bkbox .bkres.err{color:#c0392b}
html.dark #bkbox .bkw{background:#1a212a;color:#eaf0f6}
html.dark #bkbox .bkx,html.dark #bkbox .bktabs button{background:#222b36;border-color:#33404e;color:#cfe0f2}
html.dark #bkbox .bktabs button.on{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark #bkbox .bkrow,html.dark #bkbox .bki,html.dark #bkbox .bkinfo{color:#c9d6e3}
html.dark #bkbox .bkrow select{background:#131a22;border-color:#2f3a47;color:#eaf0f6}
html.dark #bkbox .bklist{background:#141a21;border-color:#2c3642}
html.dark #bkbox .bkg{border-bottom-color:#26303b}
html.dark #bkbox .bki{background:#1e2731;border-color:#2f3a47}
html.dark #bkbox .bkmode{background:#1e2731;border-color:#2f3a47;color:#c9d6e3}
html.dark #bkbox .bkmode.on{border-color:#3a7bd5;background:#233246}
html.dark #bkbox .bki .bks,html.dark #bkbox .bksum,html.dark #bkbox .bkhint{color:#8fa0b3}
html.dark #bkbox input[type=file]{background:#131a22;border-color:#3a4a5c;color:#cfe0f2}
html.dark #bkbox .bkprog{background:#26303b}
html.dark #bkbox .bkres{color:#8bd49c}
html.dark #bkbox .bkres.err{color:#ef8a80}
@media (max-width:520px){
 #bkbox{padding:6px}
 #bkbox .bkw{max-height:96vh}
 #bkbox .bklist{max-height:40vh}
 #bkbox #imList{max-height:30vh}
 #bkbox .bkiw{padding-left:6px;gap:5px 6px}
 #bkbox .bki{font-size:12px;padding:5px 7px}
}
</style>"""
    html_ui = """
<div id="bkbox" role="dialog" aria-modal="true">
 <div class="bkw">
  <div class="bkhd"><span>__TITLE__</span><button class="bkx" onclick="bkClose()" title="__CLOSE__">✕</button></div>
  <div class="bktabs">
    <button id="bktabExp" class="on" onclick="bkTab('exp')">__TAB_EXP__</button>
    <button id="bktabImp" onclick="bkTab('imp')">__TAB_IMP__</button>
  </div>
  <div id="bkExp" class="bkp">
    <div class="bkrow"><label for="bkRoot">__SRC__</label>
      <select id="bkRoot" onchange="bkRootChange()"><option value="card1">__CARD1__</option><option value="card2">__CARD2__</option></select>
      <span id="bkSum" class="bksum">__NONE__</span></div>
    <div id="bkList" class="bklist"><div class="bkhint">__SCAN__</div></div>
    <div class="bkacts"><span id="bkMsg" class="bkhint"></span><button class="pri" id="bkGo" onclick="bkDownload()">__GO__</button></div>
  </div>
  <div id="bkImp" class="bkp" style="display:none">
    <div class="bkrow"><label for="imRoot">__DST__</label>
      <select id="imRoot"><option value="card1">__CARD1__</option><option value="card2">__CARD2__</option></select>
      <span id="imSum" class="bksum">__NONE__</span></div>
    <div class="bkhint bkh2">__IMPHINT__</div>
    <div class="bkmodes" id="imModes">
      <label class="bkmode on"><input type="radio" name="imMode" value="sel" checked onchange="imModeChange()"><span><b>__IMMSEL__</b><span class="bkhint">__IMMSELH__</span></span></label>
      <label class="bkmode"><input type="radio" name="imMode" value="all" onchange="imModeChange()"><span><b>__IMMALL__</b><span class="bkhint">__IMMALLH__</span></span></label>
    </div>
    <input type="file" id="imFile" accept=".zip,application/zip,application/x-zip-compressed" onchange="imPick()">
    <div id="imInfo" class="bkinfo"></div>
    <div id="imBarWrap" class="bkprog"><div id="imBar"></div></div>
    <div id="imList" class="bklist" style="display:none"></div>
    <div id="imRes" class="bkres"></div>
    <div class="bkacts"><span id="imMsg" class="bkhint"></span><button class="pri" id="imGo" onclick="imStart()">__IMGO__</button></div>
  </div>
 </div>
</div>
"""
    html_ui = (html_ui.replace("__TITLE__", title).replace("__CLOSE__", close_t)
               .replace("__TAB_EXP__", tab_exp).replace("__TAB_IMP__", tab_imp)
               .replace("__SRC__", src).replace("__DST__", dst)
               .replace("__CARD1__", bkt["card1"]).replace("__CARD2__", bkt["card2"])
               .replace("__SCAN__", scan).replace("__NONE__", none)
               .replace("__GO__", go).replace("__IMPHINT__", imp_hint).replace("__IMGO__", im_go)
               .replace("__IMMSEL__", bkt["modeSel"]).replace("__IMMSELH__", bkt["modeSelH"])
               .replace("__IMMALL__", bkt["modeAll"]).replace("__IMMALLH__", bkt["modeAllH"]))
    js = r"""<script>
(function(){
const BKT=__BKT__;
let IMBUSY=false, IMPFILE=null, IMPREQ=0, IMSTATE=null, IMMODE='sel';
const BKC={};
function $(id){return document.getElementById(id)}
function bkEsc(s){return String(s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function bkFmt(n){if(n<1024)return n.toFixed(0)+' B';if(n<1048576)return (n/1024).toFixed(1)+' KB';if(n<1073741824)return (n/1048576).toFixed(1)+' MB';return (n/1073741824).toFixed(2)+' GB'}
function bkSel(st){return st.sel}
function imModeUI(){
 document.querySelectorAll('#imModes .bkmode').forEach(function(l){
  const r=l.querySelector('input');if(r)l.classList.toggle('on',r.checked)});
 const el=document.querySelector('input[name="imMode"]:checked');
 IMMODE=el?el.value:'sel';
}
window.bkOpen=function(tab){
 $('bkbox').classList.add('on');
 const r=(typeof R!=='undefined'&&R)?R:'card1';
 $('bkRoot').value=r; $('imRoot').value=r;
 imModeUI();
 bkTab(tab||'exp'); bkLoadRoot();
};
window.bkClose=function(){$('bkbox').classList.remove('on')};
window.bkTab=function(t){
 $('bkExp').style.display=(t==='exp'?'':'none');
 $('bkImp').style.display=(t==='imp'?'':'none');
 $('bktabExp').classList.toggle('on',t==='exp');
 $('bktabImp').classList.toggle('on',t==='imp');
};
window.bkRootChange=function(){bkLoadRoot()};
function bkAllPaths(d){let a=[];(d.groups||[]).forEach(g=>g.items.forEach(i=>a.push(i.path)));return a}
function bkLoadRoot(){
 const root=$('bkRoot').value;
 if(BKC[root]){bkRender(root);return}
 $('bkList').innerHTML='<div class="bkhint">'+bkEsc(BKT.scan)+'</div>';
 fetch('/api/backup/list?root='+encodeURIComponent(root),{cache:'no-store'})
  .then(function(r){return r.json()})
  .then(function(j){
   if(!j||!j.ok){$('bkList').innerHTML='<div class="bkhint">'+bkEsc((j&&j.error)||BKT.err)+'</div>';return}
   const valid=new Set(bkAllPaths(j));
   const sel=new Set();
   let saved=null; try{saved=JSON.parse(localStorage.getItem('bfm.bk.'+root)||'null')}catch(e){}
   if(Array.isArray(saved)){saved.forEach(function(p){if(valid.has(p))sel.add(p)})}
   else{(j.groups||[]).forEach(function(g){if(g.id!=='roms')g.items.forEach(function(i){sel.add(i.path)})})}
   BKC[root]={data:j,sel:sel};
   bkRender(root);
  })
  .catch(function(){$('bkList').innerHTML='<div class="bkhint">'+bkEsc(BKT.net)+'</div>'});
}
function bkSave(root){
 const st=BKC[root]; if(!st)return;
 try{localStorage.setItem('bfm.bk.'+root,JSON.stringify(Array.from(st.sel)))}catch(e){}
}
function bkRender(root){
 const st=BKC[root]; if(!st)return;
 const d=st.data, sel=st.sel;
 let h='';
 if(!d.groups||!d.groups.length)h='<div class="bkhint">'+bkEsc(BKT.empty)+'</div>';
 (d.groups||[]).forEach(function(g){
  const all=g.items.length>0&&g.items.every(function(i){return sel.has(i.path)});
  h+='<div class="bkg">';
  h+='<label class="bkgh"><input type="checkbox" class="bkgck" data-g="'+bkEsc(g.id)+'"'+(all?' checked':'')+' onchange="bkGroup(this)"><b>'+bkEsc(g.label)+'</b>'+(g.desc?'<span class="bkhint">'+bkEsc(g.desc)+'</span>':'')+'</label>';
  h+='<div class="bkiw'+(g.items.length>10?' bkmany':'')+'">';
  g.items.forEach(function(i){
   h+='<label class="bki"><input type="checkbox" class="bkck" data-p="'+bkEsc(i.path)+'"'+(sel.has(i.path)?' checked':'')+' onchange="bkPick(this)"><span class="bkn">'+bkEsc(i.name)+'</span><span class="bks">'+bkFmt(i.size)+(i.files?' · '+i.files:'')+'</span></label>';
  });
  h+='</div></div>';
 });
 $('bkList').innerHTML=h;
 bkSync(root);
}
function bkSync(root){
 const st=BKC[root]; if(!st)return;
 const d=st.data, sel=st.sel;
 document.querySelectorAll('#bkList .bkgck').forEach(function(c){
  const g=(d.groups||[]).find(function(x){return x.id===c.dataset.g});
  if(!g)return;
  const on=g.items.filter(function(i){return sel.has(i.path)}).length;
  c.checked=on>0&&on===g.items.length;
  c.indeterminate=on>0&&on<g.items.length;
 });
 let n=0,total=0;
 (d.groups||[]).forEach(function(g){g.items.forEach(function(i){if(sel.has(i.path)){n++;total+=i.size}})});
 $('bkSum').textContent=n?BKT.selInfo.replace('%d',n).replace('%s',bkFmt(total)):BKT.none;
}
window.bkGroup=function(el){
 const root=$('bkRoot').value, st=BKC[root]; if(!st)return;
 const g=(st.data.groups||[]).find(function(x){return x.id===el.dataset.g}); if(!g)return;
 g.items.forEach(function(i){if(el.checked)st.sel.add(i.path);else st.sel.delete(i.path)});
 bkSave(root); bkRender(root);
};
window.bkPick=function(el){
 const root=$('bkRoot').value, st=BKC[root]; if(!st)return;
 if(el.checked)st.sel.add(el.dataset.p); else st.sel.delete(el.dataset.p);
 bkSave(root); bkSync(root);
};
window.bkDownload=function(){
 const root=$('bkRoot').value, st=BKC[root]; if(!st)return;
 const paths=[]; let total=0;
 (st.data.groups||[]).forEach(function(g){g.items.forEach(function(i){if(st.sel.has(i.path)){paths.push(i.path);total+=i.size}})}) ;
 if(!paths.length){$('bkMsg').textContent=BKT.pick;return}
 if(total>1073741824&&!window.confirm(BKT.big.replace('%s',bkFmt(total))))return;
 let u='/api/backup?root='+encodeURIComponent(root);
 paths.forEach(function(p){u+='&p='+encodeURIComponent(p)});
 $('bkMsg').textContent=BKT.starting;
 try{if(typeof st==='function')st(BKT.starting)}catch(e){}
 try{document.getElementById('zipframe').src=u}catch(e){}
};
function imMsg(t){$('imMsg').textContent=t||''}
function imRes(t,err){const e=$('imRes'); e.textContent=t||''; e.className='bkres'+(err?' err':'')}
function imSumSync(){
 if(!IMSTATE){$('imSum').textContent=BKT.none;return 0}
 let n=0,total=0;
 IMSTATE.groups.forEach(function(g){g.items.forEach(function(i){if(IMSTATE.sel.has(i.path)){n++;total+=Number(i.size||0)}})});
 $('imSum').textContent=n?BKT.selInfo.replace('%d',n).replace('%s',bkFmt(total)):BKT.none;
 document.querySelectorAll('#imList .imgck').forEach(function(c){
  const g=IMSTATE.groups.find(function(x){return x.id===c.dataset.g}); if(!g)return;
  const on=g.items.filter(function(i){return IMSTATE.sel.has(i.path)}).length;
  c.checked=on>0&&on===g.items.length; c.indeterminate=on>0&&on<g.items.length;
 });
 return n;
}
function imRender(j,f){
 const sel=new Set();
 (j.groups||[]).forEach(function(g){g.items.forEach(function(i){sel.add(i.path)})});
 IMSTATE={id:j.id,local:!!j.local,groups:j.groups||[],sel:sel,manifest:j.manifest||null};
 $('imInfo').textContent=f.name+' \u00b7 '+bkFmt(f.size)
  +((j.manifest&&j.manifest.created)?(' \u00b7 '+BKT.from.replace('%s',j.manifest.created)):'');
 if(!IMSTATE.groups.length){
  $('imList').style.display='none'; $('imList').innerHTML='';
  imMsg(''); imRes(BKT.empty,true); $('imGo').disabled=true; return;
 }
 let h='';
 IMSTATE.groups.forEach(function(g){
  const all=g.items.length>0&&g.items.every(function(i){return sel.has(i.path)});
  h+='<div class="bkg"><label class="bkgh"><input type="checkbox" class="imgck" data-g="'+bkEsc(g.id)+'"'+(all?' checked':'')+' onchange="imGroup(this)"><b>'+bkEsc(g.label)+'</b>'+(g.desc?'<span class="bkhint">'+bkEsc(g.desc)+'</span>':'')+'</label>';
  h+='<div class="bkiw'+(g.items.length>10?' bkmany':'')+'">';
  g.items.forEach(function(i){
   h+='<label class="bki"><input type="checkbox" class="imck" data-p="'+bkEsc(i.path)+'"'+(sel.has(i.path)?' checked':'')+' onchange="imPickItem(this)"><span class="bkn">'+bkEsc(i.name)+'</span><span class="bks">'+bkFmt(i.size)+(i.files?' \u00b7 '+i.files:'')+'</span></label>';
  });
  h+='</div></div>';
 });
 $('imList').innerHTML=h; $('imList').style.display='';
 $('imGo').disabled=false; imMsg(''); imSumSync();
}
window.imGroup=function(el){
 if(!IMSTATE)return;
 const g=IMSTATE.groups.find(function(x){return x.id===el.dataset.g}); if(!g)return;
 g.items.forEach(function(i){if(el.checked)IMSTATE.sel.add(i.path);else IMSTATE.sel.delete(i.path)});
 document.querySelectorAll('#imList .imck').forEach(function(c){c.checked=IMSTATE.sel.has(c.dataset.p)});
 imSumSync();
};
window.imPickItem=function(el){
 if(!IMSTATE)return;
 if(el.checked)IMSTATE.sel.add(el.dataset.p); else IMSTATE.sel.delete(el.dataset.p);
 imSumSync();
};
/* 本地解析 zip 中央目录：选完文件马上出勾选列表，不用先把 200MB+ 传上掌机；
   解析不了（损坏 / 特殊 zip）再退回上传让服务端解析校验。 */
const BKIMPORT_TOP={roms:1,store:1,saves:1,states:1,saves_ra:1,states_ra:1,save:1,save_nnddss:1,drastic:1,bananads:1,banana:1,retroarch:1,superdrastic:1,cheats:1,shaders:1,anbernic:1};
function bkClassify(parts){
 const top=parts[0],lowTop=top.toLowerCase();
 if(lowTop==='roms'){
  if(parts.length>=2)return ['roms',top+'/'+parts[1],parts[1]];
  return ['roms',top,top];
 }
 const sec=parts.length>=2?parts[1]:'',lowSec=sec.toLowerCase();
 const nested=(top==='banana'||top==='bananads'||top==='drastic'||top==='retroarch'||top==='anbernic'||top==='superdrastic')?top:'';
 if(lowTop.indexOf('cheat')>=0||(nested&&(lowSec.indexOf('cheat')>=0||(top==='drastic'&&lowSec==='usrcheat.dat')))){
  const item=(nested&&sec)?(top+'/'+sec):top;
  return ['cheats',item,item];
 }
 if(lowTop.indexOf('shader')>=0||((nested==='banana'||nested==='retroarch'||nested==='drastic'||nested==='anbernic')&&lowSec.indexOf('shader')>=0)){
  const item=(nested&&sec)?(top+'/'+sec):top;
  return ['shaders',item,item];
 }
 if(lowTop==='store')return ['store',top,top];
 if(nested&&sec){const item=top+'/'+sec;return ['saves',item,item]}
 return ['saves',top,top];
}
function bkReadBlob(b){
 return new Promise(function(res,rej){
  const fr=new FileReader();
  fr.onload=function(){res(new Uint8Array(fr.result))};
  fr.onerror=function(){rej(new Error('read'))};
  fr.readAsArrayBuffer(b);
 });
}
async function zipPreviewLocal(file){
 const size=file.size;
 if(size<22)throw new Error('bad');
 const tailLen=Math.min(size,65557),tailBase=size-tailLen;
 const tail=await bkReadBlob(file.slice(tailBase,size));
 let eo=-1;
 for(let i=tail.length-22;i>=0;i--){
  if(tail[i]===0x50&&tail[i+1]===0x4b&&tail[i+2]===0x05&&tail[i+3]===0x06){eo=i;break}
 }
 if(eo<0)throw new Error('eocd');
 const tv=new DataView(tail.buffer,tail.byteOffset,tail.byteLength);
 let total=tv.getUint16(eo+10,true),cdSize=tv.getUint32(eo+12,true),cdOff=tv.getUint32(eo+16,true);
 if(total===0xffff||cdSize===0xffffffff||cdOff===0xffffffff){
  if(eo>=20&&tail[eo-20]===0x50&&tail[eo-19]===0x4b&&tail[eo-18]===0x06&&tail[eo-17]===0x07){
   const lo=new DataView(tail.buffer,tail.byteOffset+eo-20,20);
   const zoff=Number(lo.getBigUint64(8,true));
   if(zoff>=0&&zoff+56<=size){
    const z=await bkReadBlob(file.slice(zoff,zoff+56));
    const zv=new DataView(z.buffer,z.byteOffset,z.byteLength);
    if(zv.getUint32(0,true)===0x06064b50){
     total=Number(zv.getBigUint64(32,true));
     cdSize=Number(zv.getBigUint64(40,true));
     cdOff=Number(zv.getBigUint64(48,true));
    }
   }
  }
 }
 if(cdOff<0||cdSize<0||cdOff+cdSize>size)throw new Error('cd');
 const cd=await bkReadBlob(file.slice(cdOff,cdOff+cdSize));
 const cv=new DataView(cd.buffer,cd.byteOffset,cd.byteLength);
 const dec=new TextDecoder('utf-8');
 const groups={roms:{},cheats:{},shaders:{},store:{},saves:{}};
 let files=0,bytes=0,p=0,seen=0,minfo=null;
 while(p+46<=cd.length&&(!total||seen<total)){
  if(cv.getUint32(p,true)!==0x02014b50)break;
  let comp=cv.getUint32(p+20,true),usz=cv.getUint32(p+24,true),lho=cv.getUint32(p+42,true);
  const method=cv.getUint16(p+10,true);
  const nl=cv.getUint16(p+28,true),el=cv.getUint16(p+30,true),cl=cv.getUint16(p+32,true);
  const raw=dec.decode(cd.subarray(p+46,p+46+nl));
  if(usz===0xffffffff||comp===0xffffffff||lho===0xffffffff){
   let ep=p+46+nl,eend=ep+el;
   while(ep+4<=eend){
    const eid=cv.getUint16(ep,true),esz=cv.getUint16(ep+2,true),q=ep+4;
    if(eid===0x0001){
     if(usz===0xffffffff&&q+8<=ep+4+esz){usz=Number(cv.getBigUint64(q,true));q+=8}
     if(comp===0xffffffff&&q+8<=ep+4+esz){comp=Number(cv.getBigUint64(q,true));q+=8}
     if(lho===0xffffffff&&q+8<=ep+4+esz){lho=Number(cv.getBigUint64(q,true));q+=8}
     break;
    }
    ep=q+esz;
   }
  }
  p+=46+nl+el+cl;seen++;
  const norm=(raw||'').replace(/\\/g,'/');
  const dir=norm.slice(-1)==='/';
  const parts=norm.split('/').filter(function(x){return x!==''&&x!=='.'});
  if(parts.length===1&&parts[0].toLowerCase()==='banana-backup.json'&&!dir){minfo={lho:lho,method:method,comp:comp,usz:usz};continue}
  if(!parts.length||parts.indexOf('..')>=0||dir)continue;
  if(!BKIMPORT_TOP[parts[0].toLowerCase()])continue;
  const c=bkClassify(parts),gid=c[0],item=c[1],nm=c[2];
  const rec=groups[gid][item]||(groups[gid][item]={path:item,name:nm,size:0,files:0});
  const sz=Math.max(0,usz||0);
  rec.size+=sz;rec.files++;files++;bytes+=sz;
 }
 const order=['roms','cheats','shaders','store','saves'],out=[];
 order.forEach(function(gid){
  const items=Object.keys(groups[gid]).map(function(k){return groups[gid][k]});
  if(!items.length)return;
  if(gid==='roms')items.sort(function(a,b){const x=a.name.toLowerCase(),y=b.name.toLowerCase();return b.size-a.size||(x<y?-1:x>y?1:0)});
  else items.sort(function(a,b){const x=a.path.toLowerCase(),y=b.path.toLowerCase();return x<y?-1:x>y?1:0});
  const meta=(BKT.gmeta&&BKT.gmeta[gid])||[gid,''];
  out.push({id:gid,label:meta[0],desc:meta[1]||'',items:items});
 });
 let manifest=null;
 if(minfo&&minfo.lho>=0&&minfo.usz<=1048576){
  try{
   const lh=await bkReadBlob(file.slice(minfo.lho,minfo.lho+30));
   const lv=new DataView(lh.buffer,lh.byteOffset,lh.byteLength);
   if(lv.getUint32(0,true)===0x04034b50){
    const nlen=lv.getUint16(26,true),xlen=lv.getUint16(28,true);
    const start=minfo.lho+30+nlen+xlen;
    if(start+minfo.comp<=size){
     let buf=await bkReadBlob(file.slice(start,start+minfo.comp));
     if(minfo.method===8){
      const ab=await new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('deflate-raw'))).arrayBuffer();
      buf=new Uint8Array(ab);
     }else if(minfo.method!==0)throw new Error('method');
     manifest=JSON.parse(new TextDecoder('utf-8').decode(buf));
    }
   }
  }catch(e){manifest=null}
 }
 return {groups:out,files:files,bytes:bytes,manifest:manifest};
}
function imUploadInspect(f,onProg){
 return new Promise(function(resolve,reject){
  const xhr=new XMLHttpRequest();
  xhr.open('POST','/api/restore/inspect');
  xhr.setRequestHeader('Content-Type','application/zip');
  if(onProg)xhr.upload.onprogress=function(e){
   if(e.lengthComputable&&e.total>0)onProg(Math.min(100,Math.floor(e.loaded*100/e.total)));
  };
  xhr.onload=function(){
   let j=null;try{j=JSON.parse(xhr.responseText)}catch(e){}
   if(!j||!j.ok){reject({j:j,status:xhr.status});return}
   resolve(j);
  };
  xhr.onerror=function(){reject({net:true,status:0})};
  xhr.onabort=function(){reject({net:true,status:0})};
  xhr.send(f);
 });
}
window.imModeChange=function(){
 imModeUI();
 imPick();
};
window.imPick=function(){
 const f=$('imFile').files&&$('imFile').files[0];
 const my=++IMPREQ;
 IMPFILE=f||null; IMSTATE=null; IMBUSY=false;
 $('imRes').textContent=''; $('imRes').className='bkres';
 $('imList').style.display='none'; $('imList').innerHTML='';
 $('imSum').textContent=BKT.none;
 $('imBarWrap').classList.remove('on'); $('imBar').style.width='0%';
 if(!f){$('imInfo').textContent=''; imMsg(''); $('imGo').disabled=false; return}
 $('imInfo').textContent=f.name+' \u00b7 '+bkFmt(f.size);
 if(IMMODE==='all'){
  /* 全部导入：不读取压缩包（不解析目录、不上传 inspect），选完直接可点开始 */
  imMsg(''); imRes(BKT.allReady,false); $('imSum').textContent=BKT.allSum;
  $('imGo').disabled=false;
  return;
 }
 $('imGo').disabled=true;
 imMsg(BKT.reading);
 zipPreviewLocal(f).then(function(j){
  if(my!==IMPREQ)return;
  imRender({id:null,local:true,groups:j.groups,manifest:j.manifest||null},f);
 }).catch(function(){
  if(my!==IMPREQ)return;
  $('imBarWrap').classList.add('on'); $('imBar').style.width='0%';
  imUploadInspect(f,function(p){
   if(my!==IMPREQ)return;
   $('imBar').style.width=p+'%';
   imMsg(BKT.reading+' '+p+'%');
  }).then(function(j){
   if(my!==IMPREQ)return;
   $('imBarWrap').classList.remove('on');
   imRender(j,f);
  }).catch(function(e){
   if(my!==IMPREQ)return;
   $('imBarWrap').classList.remove('on');
   const m=(e&&e.j&&e.j.error)||(e&&e.net?BKT.net:(BKT.err+' HTTP '+((e&&e.status)||0)));
   IMPFILE=null; imMsg(''); imRes(m,true); $('imGo').disabled=true;
   try{if(typeof st==='function')st(m)}catch(x){}
  });
 });
};
function imUploadRestore(f,root,onProg){
 return new Promise(function(resolve,reject){
  const xhr=new XMLHttpRequest();
  xhr.open('POST','/api/restore?root='+encodeURIComponent(root));
  xhr.setRequestHeader('Content-Type','application/zip');
  if(onProg)xhr.upload.onprogress=function(e){
   if(e.lengthComputable&&e.total>0)onProg(Math.min(100,Math.floor(e.loaded*100/e.total)));
  };
  xhr.onload=function(){
   let j=null;try{j=JSON.parse(xhr.responseText)}catch(e){}
   if(!j||!j.ok){reject({j:j,status:xhr.status});return}
   resolve(j);
  };
  xhr.onerror=function(){reject({net:true,status:0})};
  xhr.onabort=function(){reject({net:true,status:0})};
  xhr.send(f);
 });
}
function imFinish(j,root){
 delete BKC[root];
 $('imBarWrap').classList.remove('on');
 let msg=BKT.done.replace('%d',j.files).replace('%s',bkFmt(j.bytes||0));
 if(j.skipped)msg+=BKT.skipped.replace('%d',j.skipped);
 if(j.manifest&&j.manifest.created)msg+=' \u00b7 '+BKT.from.replace('%s',j.manifest.created);
 IMSTATE=null; IMPFILE=null; ++IMPREQ;
 $('imFile').value=''; $('imList').style.display='none'; $('imList').innerHTML='';
 $('imSum').textContent=BKT.none; $('imGo').disabled=true;
 imMsg(''); imRes(msg,false);
 try{if(typeof st==='function')st(msg)}catch(e){}
 try{if(typeof navTo==='function')navTo(location.href,true)}catch(e){}
}
function imRestore(id,paths,root){
 imMsg(BKT.extracting);
 let u='/api/restore?root='+encodeURIComponent(root)+'&id='+encodeURIComponent(id);
 paths.forEach(function(p){u+='&p='+encodeURIComponent(p)});
 fetch(u,{method:'POST'})
  .then(function(r){return r.json()})
  .then(function(j){
   IMBUSY=false;
   if(!j||!j.ok){
    $('imBarWrap').classList.remove('on');
    const m=(j&&j.error)||BKT.err;
    imMsg(''); imRes(m,true);
    if(j&&j.expired){IMSTATE=null;IMPFILE=null;$('imList').style.display='none';$('imList').innerHTML='';$('imSum').textContent=BKT.none;$('imFile').value='';$('imGo').disabled=true;}
    else $('imGo').disabled=false;
    try{if(typeof st==='function')st(m)}catch(e){}
    return;
   }
   imFinish(j,root);
  })
  .catch(function(){
   IMBUSY=false; $('imGo').disabled=false; $('imBarWrap').classList.remove('on');
   imMsg(''); imRes(BKT.net,true);
   try{if(typeof st==='function')st(BKT.net)}catch(e){}
  });
}
window.imStart=function(){
 if(IMBUSY)return;
 const root=$('imRoot').value;
 const label=(root==='card2'?BKT.card2:BKT.card1);
 if(IMMODE==='all'){
  if(!IMPFILE){imMsg(BKT.noFile);return}
  if(!window.confirm(BKT.confirm.replace('%s',label)))return;
  const f=IMPFILE;
  IMBUSY=true; $('imGo').disabled=true; $('imRes').textContent=''; $('imRes').className='bkres';
  $('imBarWrap').classList.add('on'); $('imBar').style.width='0%';
  imMsg(BKT.uploading+' 0%');
  imUploadRestore(f,root,function(p){
   $('imBar').style.width=p+'%';
   imMsg(p>=100?BKT.extracting:BKT.uploading+' '+p+'%');
  }).then(function(j){
   IMBUSY=false; $('imBar').style.width='100%';
   imFinish(j,root);
  }).catch(function(e){
   IMBUSY=false; $('imGo').disabled=false; $('imBarWrap').classList.remove('on');
   const m=(e&&e.j&&e.j.error)||(e&&e.net?BKT.net:BKT.err+' HTTP '+((e&&e.status)||0));
   imMsg(''); imRes(m,true);
   try{if(typeof st==='function')st(m)}catch(x){}
  });
  return;
 }
 if(!IMPFILE||!IMSTATE){imMsg(BKT.noFile);return}
 const paths=Array.from(IMSTATE.sel);
 if(!paths.length){imMsg(BKT.pickSome);return}
 if(!window.confirm(BKT.confirm2.replace('%d',paths.length).replace('%s',label)))return;
 IMBUSY=true; $('imGo').disabled=true; $('imRes').textContent=''; $('imRes').className='bkres';
 $('imBarWrap').classList.add('on');
 if(IMSTATE.local){
  const f=IMPFILE;
  $('imBar').style.width='0%';
  imMsg(BKT.uploading+' 0%');
  imUploadInspect(f,function(p){
   $('imBar').style.width=p+'%';
   imMsg(BKT.uploading+' '+p+'%');
  }).then(function(j){
   $('imBar').style.width='100%';
   imRestore(j.id,paths,root);
  }).catch(function(e){
   IMBUSY=false; $('imGo').disabled=false; $('imBarWrap').classList.remove('on');
   const m=(e&&e.j&&e.j.error)||(e&&e.net?BKT.net:BKT.err);
   imMsg(''); imRes(m,true);
   try{if(typeof st==='function')st(m)}catch(x){}
  });
  return;
 }
 $('imBar').style.width='100%';
 imRestore(IMSTATE.id,paths,root);
};
imModeUI();
})();
</script>"""
    return css + html_ui + js.replace("__BKT__", json.dumps(bkt, ensure_ascii=False))


def render_index(root_key, rel, entries, msg="", app=False):
    roots_html = ""
    relclean = (rel or "").strip("/")
    qrel = urllib.parse.quote(relclean)
    for k, lz, le, p in ROOTS:
        label = lz
        if not os.path.isdir(p):
            label += " (未插入)"
        cls = " active" if k == root_key else ""
        if k == root_key:
            roots_html += '<a class="root%s" href="/?root=%s&p=">%s</a>' % (cls, k, html.escape(label))
            continue
        # 切到另一张卡：优先停在和当前相同的目录（目标卡确实有才用）；目标卡没有时
        # 前端改用「上次在这张卡停留的目录」（localStorage），没有脚本时服务端退到最近上级
        on = False
        if relclean:
            qp = real_path(k, relclean)
            on = bool(qp and os.path.isdir(qp))
        if on or not relclean:
            roots_html += '<a class="root%s" data-card="%s" href="/?root=%s&p=%s">%s</a>' % (
                cls, k, k, qrel, html.escape(label))
        else:
            roots_html += ('<a class="root%s" data-card="%s" data-miss="%s" '
                           'href="/?root=%s&p=%s&miss=%s">%s</a>') % (
                cls, k, html.escape(relclean), k, qrel, urllib.parse.quote(relclean),
                html.escape(label))

    parts = [x for x in rel.split("/") if x]
    crumbs = ['<a href="/?root=%s&p=">%s</a>' % (root_key, "根目录")]
    acc = ""
    for part in parts:
        acc = (acc + "/" + part).lstrip("/")
        crumbs.append('<a href="/?root=%s&p=%s">%s</a>' % (
            root_key, urllib.parse.quote(acc), html.escape(part)))
    crumbs = '<span class="sep">/</span>'.join(crumbs)

    rows = ""
    if rel:
        up = parent_rel(rel)
        rows += ('<tr class="up"><td class="s"></td><td><a href="/?root=%s&p=%s">📁 ..</a></td>'
                 '<td></td><td></td><td></td></tr>'
                 % (root_key, urllib.parse.quote(up)))
    for name, is_dir, size, mtime, mtime_raw in entries:
        q = urllib.parse.quote(name)
        full = (rel + "/" + name).lstrip("/")
        qfull = urllib.parse.quote(full)
        is_text = (not is_dir) and is_text_name(name)
        if is_dir:
            icon, link, size_s = file_icon(name, True), '/?root=%s&p=%s' % (root_key, qfull), "—"
        else:
            icon, link, size_s = file_icon(name, False), '/dl?root=%s&p=%s' % (root_key, qfull), human_size(size)
        jsfull = html.escape(qfull).replace("'", "\\'")
        dl = '/dl?root=%s&p=%s' % (root_key, qfull)
        dltip = "打包成 zip 下载" if is_dir else ("下载文件" if not is_text else "下载文件（点名称可直接编辑）")
        edit_btn = ('<button class="edit" onclick="txOpen(\'%s\')" title="打开编辑，支持 Markdown 预览">编辑</button>'
                    % jsfull) if is_text else ''
        rows += ('<tr data-p="%s" data-n="%s" data-s="%d" data-t="%d" data-d="%d" data-x="%d">'
                 '<td class="s"><input type="checkbox" class="ck" title="%s" onclick="pick(this)"></td>'
                 '<td><span class="ico">%s</span><a href="%s"%s>%s</a></td>'
                 '<td class="size">%s</td><td class="date">%s</td>'
                 '<td class="ops">'
                 '%s'
                 '<button class="opc" onclick="clipSel(\'copy\',\'%s\')" title="%s">复制</button>'
                 '<button class="opc" onclick="clipSel(\'move\',\'%s\')" title="%s">移动</button>'
                 '<a class="btn" href="%s" title="%s">⬇ 下载</a>'
                 '<button onclick="rn(\'%s\')">重命名</button>'
                 '<button class="del" onclick="del_(\'%s\')">删除</button></td></tr>'
                 % (qfull, qfull, 0 if is_dir else size, int(mtime_raw), 1 if is_dir else 0,
                    1 if is_text else 0,
                    "勾上这一项",
                    icon, link, (' data-text="1" class="txlink"' if is_text else ""),
                    html.escape(name), size_s, mtime,
                    edit_btn,
                    jsfull,
                    "复制，然后到目标文件夹点「📋 粘贴」",
                    jsfull,
                    "移动（剪切），然后到目标文件夹点「📋 粘贴」",
                    dl, dltip,
                    jsfull, jsfull))

    msg_html = ('<div class="msg">%s</div>' % html.escape(msg)) if msg else ""
    addrs = local_addresses()
    addr_parts = []
    for a in addrs:
        addr_parts.append(
            '<span class="addr" title="%s" onclick="cp(this)">http://%s:%d/</span>'
            % ("点击复制 · 明文更快", a, HTTP_PORT))
        if HTTPS_ON:                 # 没有证书时 HTTPS 端口根本没开，别列个连不上的地址
            addr_parts.append(
                '<span class="addr" title="%s" onclick="cp(this)">https://%s:%d/</span>'
                % ("点击复制 · 加密", a, PORT))
    addr_html = "".join(addr_parts) or ("<span class='hint'>%s</span>"
                                        % "(未检测到网络)")
    share_tip = ("<b>http://</b> 那个更快（省掉证书加密开销）；<b>https://</b> 首次访问要过"
                   "证书提示 → 高级 → 继续访问。"
                 if HTTPS_ON
                 else "明文 HTTP 端口（省掉证书加密开销），点地址即复制。")
    share_html = ('<div class="share"><b>📡 %s</b>%s<br>%s'
                  '<div class="hint">%s</div></div>'
                  % ("分享地址",
                     "（点地址即复制，发给别人即可访问）",
                     addr_html, share_tip))

    lang_sw = ""
    bk_btns = ('<button id="bkb" onclick="bkOpen(\'exp\')" title="%s">💾 %s</button>'
               '<button id="bki" onclick="bkOpen(\'imp\')" title="%s">📥 %s</button>'
               % ("一键备份配置：选择卡和内容，打包成 zip 下载",
                  "备份配置",
                  "一键导入配置：选择备份 zip 并恢复到卡里",
                  "导入配置"))
    tpl = TPL_ZH

    return (tpl.replace("@@ROOTS@@", roots_html)
               .replace("@@ROOTS2@@", roots_html)
               .replace("@@CRUMBS@@", crumbs)
               .replace("@@MSG@@", msg_html)
               .replace("@@ROWS@@", rows)
               .replace("@@MAXUP@@", human_size(MAX_UPLOAD))
               .replace("@@ADDRS@@", addr_html)
               .replace("@@SHARE@@", "" if app else share_html)
               .replace("@@LANGSW@@", lang_sw)
               .replace("@@HOMEHREF@@", "/?root=%s&p=" % urllib.parse.quote(root_key))
               .replace("@@LIBLINK@@", "/library?root=%s" % urllib.parse.quote(root_key))
               .replace("@@STORELINK@@", "/store?root=%s" % urllib.parse.quote(root_key))
               .replace("@@THEMELINK@@", "/themes?root=%s" % urllib.parse.quote(root_key))
               .replace("@@MEDIALINK@@", "/media?root=%s" % urllib.parse.quote(root_key))
               .replace("@@BKBTNS@@", bk_btns)
               .replace("@@ROOTJS@@", json.dumps(root_key))
               .replace("@@PATHJS@@", json.dumps(rel))
               .replace("@@VERSION@@", APP_VERSION)
               .replace("</body></html>", backup_ui_html() + "</body></html>"))


# ---------- 防休眠：掌机菜单与网页端共享同一开关状态（awake.py，/run/banana/awake-holds/awake.json） ----------
# 倒计时选项：10 / 20 / 30 分钟 / 不限时（0）；状态由两端共享，任意一端开关或改倒计时都会联动另一端。
_AW_WEB_LOCK = threading.Lock()
_AW_WEB_WATCH = {"started": False}
_AW_LIMITS = (600, 1200, 1800, 0)


def _awake_view(st=None, host=None):
    if st is None:
        if _awake is not None:
            st = _awake.get_state()
        else:
            st = {"on": False, "limit": 600, "until": 0.0, "remaining": 0, "by": "", "reason": ""}
    lim = st.get("limit")
    if lim not in _AW_LIMITS:
        lim = 600
    if host is None:
        host = bool(_awake is not None and st.get("on"))
    return {"ok": True, "on": bool(st.get("on")), "limit": lim, "until": st.get("until") or 0.0,
            "remaining": st.get("remaining", 0), "by": st.get("by") or "",
            "reason": st.get("reason") or "", "host": bool(host), "choices": list(_AW_LIMITS)}


def _awake_watch_start():
    if _awake is None:
        return
    with _AW_WEB_LOCK:
        if _AW_WEB_WATCH["started"]:
            return
        _AW_WEB_WATCH["started"] = True

    def loop():
        last_reap = 0.0
        while True:
            time.sleep(1.0)
            try:
                st = _awake.get_state()      # 到点会自动关并清掉持有标记
                if st.get("on"):
                    if st.get("limit", 0) > 0:
                        try:                 # 正在传输也算有操作，持续续期
                            if hud_status().get("state") == "run":
                                st = _awake.touch("web")
                        except Exception:
                            pass
                    _awake.acquire("web")
                else:
                    _awake.release("web")
                now = time.time()
                if now - last_reap >= 5.0:
                    last_reap = now
                    _awake.reap()
            except Exception:
                pass

    threading.Thread(target=loop, name="awake-watch", daemon=True).start()


def _awake_web_set(on, limit=None, touch=False):
    """网页端开关 / 改倒计时 / 续期：返回共享状态 + 主机端是否已保持。"""
    if _awake is None:
        return {"ok": True, "on": bool(on), "limit": 600 if limit is None else limit,
                "until": 0.0, "remaining": 0, "by": "web", "reason": "", "host": False, "choices": list(_AW_LIMITS)}
    try:
        if on:
            st = _awake.get_state()
            if not st.get("on") or (limit is not None and limit != st.get("limit")):
                st = _awake.set_state(True, limit=limit if limit is not None else st.get("limit"), by="web")
            elif touch:
                st = _awake.touch("web")
            host = _awake.acquire("web")
            _awake_watch_start()
            return _awake_view(st, host)
        st = _awake.set_state(False, by="web", reason="off")
        _awake.release("web")
        return _awake_view(st, False)
    except Exception:
        traceback.print_exc()
        return _awake_view()


def _awake_status():
    """只查询当前共享状态（不重置倒计时）；状态为开时确保主机端持有。"""
    if _awake is None:
        return _awake_view()
    try:
        st = _awake.get_state()
        host = False
        if st.get("on"):
            host = _awake.acquire("web")
            _awake_watch_start()
        return _awake_view(st, host)
    except Exception:
        return _awake_view()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CananaFileManager/" + APP_VERSION
    # 读超时：客户端宣称的长度比实际发的多时，别把线程吊死在那里
    timeout = 120

    def handle_one_request(self):
        """客户端中途取消上传会直接断 TLS，这里静默收尾，别往日志灌一堆 traceback。"""
        try:
            return super().handle_one_request()
        except (ssl.SSLError, ConnectionError, OSError):
            self.close_connection = True
        except Exception:
            self.close_connection = True

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] %s %s\n" % (self.address_string(), fmt % args))

    def _begin(self):
        """解析查询参数。"""
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _api_backup_list(self, root_key, q):
        cat = backup_catalog(root_key, fresh=((q.get("fresh") or [""])[0] == "1"))
        if cat is None:
            return self._json({"ok": False, "error": "这张卡没有插入或目录不存在"}, 404)
        return self._json({"ok": True, "root": root_key, "groups": cat})

    def _api_backup_zip(self, root_key, q):
        base = root_path(root_key)
        cat = backup_catalog(root_key)
        if base is None or cat is None:
            return self._json({"ok": False, "error": "这张卡没有插入或目录不存在"}, 404)
        allowed = set()
        for g in cat:
            for it in g["items"]:
                allowed.add(it["path"])
        picked = []
        for raw in (q.get("p") or []):
            rel = (raw or "").strip("/")
            if rel in allowed and rel not in picked:
                picked.append(rel)
        if not picked:
            return self._json({"ok": False, "error": "没有选择要备份的内容"}, 400)
        items = []
        for rel in picked:
            full = real_path(root_key, rel)
            if full and os.path.exists(full):
                bk_plan_add(base, full, items)
        if not items:
            return self._json({"ok": False, "error": "选中的目录里没有可备份的文件"}, 404)
        manifest = {
            "format": "banana-config-backup",
            "version": 1,
            "app": self.server_version,
            "card": root_key,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "items": picked,
        }
        mb = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        items.append(("banana-backup.json", mb, len(mb), time.time()))
        total = zip_total(items)
        fn = "BananaBackup-%s-%s.zip" % (root_key, time.strftime("%Y%m%d-%H%M%S"))
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % fn)
        self.send_header("Content-Length", str(total))
        self.end_headers()
        try:
            zip_write(self.wfile, items)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _api_restore_inspect(self):
        """接收备份 zip 并解析出可勾选的分组，临时文件留在 STATE_DIR 等 /api/restore 用它。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._json({"ok": False, "error": "没有收到备份文件"}, 400)
        if length > MAX_UPLOAD:
            return self._json({"ok": False, "error": "备份文件过大（上限 %s）" % human_size(MAX_UPLOAD)}, 413)
        try:
            sv = os.statvfs(STATE_DIR)
            free = sv.f_bavail * sv.f_frsize
        except (AttributeError, OSError):
            free = 0
        if free and length + (64 << 20) > free:
            return self._json({"ok": False, "error": "掌机临时空间不足，无法接收这个备份"}, 507)
        _restore_prune()
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=STATE_DIR, prefix="restore-", suffix=".zip",
                                             delete=False) as tf:
                tmp = tf.name
                got = 0
                while got < length:
                    b = self.rfile.read(min(256 * 1024, length - got))
                    if not b:
                        break
                    tf.write(b)
                    got += len(b)
            if got < length:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return self._json({"ok": False, "error": "上传中断，请重试"}, 400)
            try:
                prev = bk_zip_preview(tmp)
            except zipfile.BadZipFile:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return self._json({"ok": False, "error": "不是有效的 zip 备份文件"}, 400)
            tok = os.urandom(8).hex()
            with RESTORE_LOCK:
                RESTORE_TMP[tok] = {"path": tmp, "ts": time.time(), "size": length}
            tmp = None
            return self._json({"ok": True, "id": tok, "size": length,
                               "groups": prev["groups"], "manifest": prev["manifest"],
                               "files": prev["files"], "bytes": prev["bytes"]})
        except Exception as e:
            return self._json({"ok": False, "error": "读取备份失败：%s" % e}, 500)
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _api_restore(self, root_key):
        base = root_path(root_key)
        if base is None or not os.path.isdir(base):
            return self._json({"ok": False, "error": "这张卡没有插入或目录不存在"}, 404)
        rq = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True)
        tok = (rq.get("id") or [""])[0].strip()
        if tok:
            _restore_prune()
            with RESTORE_LOCK:
                ent = RESTORE_TMP.get(tok)
            if not ent or not os.path.exists(ent.get("path", "")):
                return self._json({"ok": False, "expired": True, "error": "备份文件已过期，请重新选择 zip 文件"}, 404)
            only = None
            if "p" in rq:
                only = set(p.strip("/") for p in (rq.get("p") or []) if p.strip("/"))
                if not only:
                    return self._json({"ok": False, "error": "没有选择要导入的内容"}, 400)
            try:
                res = bk_extract(ent["path"], base, only=only)
            except zipfile.BadZipFile:
                return self._json({"ok": False, "error": "不是有效的 zip 备份文件"}, 400)
            except Exception as e:
                return self._json({"ok": False, "error": "导入失败：%s" % e}, 500)
            with RESTORE_LOCK:
                RESTORE_TMP.pop(tok, None)
            try:
                os.remove(ent.get("path", ""))
            except OSError:
                pass
            for k in list(BK_CACHE):
                if k[0] == root_key:
                    BK_CACHE.pop(k, None)
            return self._json(res)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._json({"ok": False, "error": "没有收到备份文件"}, 400)
        if length > MAX_UPLOAD:
            return self._json({"ok": False, "error": "备份文件过大（上限 %s）" % human_size(MAX_UPLOAD)}, 413)
        try:
            sv = os.statvfs(STATE_DIR)
            free = sv.f_bavail * sv.f_frsize
        except (AttributeError, OSError):
            free = 0
        if free and length + (64 << 20) > free:
            return self._json({"ok": False, "error": "掌机临时空间不足，无法接收这个备份"}, 507)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=STATE_DIR, prefix="restore-", suffix=".zip",
                                             delete=False) as tf:
                tmp = tf.name
                got = 0
                while got < length:
                    b = self.rfile.read(min(256 * 1024, length - got))
                    if not b:
                        break
                    tf.write(b)
                    got += len(b)
            if got < length:
                return self._json({"ok": False, "error": "上传中断，请重试"}, 400)
            try:
                res = bk_extract(tmp, base)
            except zipfile.BadZipFile:
                return self._json({"ok": False, "error": "不是有效的 zip 备份文件"}, 400)
            for k in list(BK_CACHE):
                if k[0] == root_key:
                    BK_CACHE.pop(k, None)
            return self._json(res)
        except Exception as e:
            return self._json({"ok": False, "error": "导入失败：%s" % e}, 500)
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def do_POST(self):
        if not check_auth(self):
            return ask_auth(self)
        u = urllib.parse.urlparse(self.path)
        q = self._begin()
        root_key = (q.get("root") or ["card1"])[0]
        rel = (q.get("p") or [""])[0]

        # ---------- 文本文件在线保存：POST /api/text/save?root=&p=，请求体 {"content","encoding"} ----------
        if u.path == "/api/text/save":
            p = real_path(root_key, rel)
            if not p or not os.path.exists(p):
                return self._json({"ok": False, "error": "文件不存在"}, 404)
            if os.path.isdir(p):
                return self._json({"ok": False, "error": "不能写入文件夹"}, 400)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                return self._json({"ok": False, "error": "保存内容为空"}, 400)
            if n > TEXT_SAVE_MAX + 65536:
                self.close_connection = True
                return self._json({"ok": False, "error": "内容太大（上限 %s）" % human_size(TEXT_SAVE_MAX)}, 413)
            raw = b""
            while len(raw) < n:
                chunk = self.rfile.read(min(1 << 20, n - len(raw)))
                if not chunk:
                    break
                raw += chunk
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                return self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            if not isinstance(body, dict) or not isinstance(body.get("content"), str):
                return self._json({"ok": False, "error": "缺少 content"}, 400)
            text = body["content"]
            enc = str(body.get("encoding") or "utf-8")
            try:
                if len(text.encode("utf-8", "ignore")) > TEXT_SAVE_MAX:
                    return self._json({"ok": False, "error": "内容太大（上限 %s）" % human_size(TEXT_SAVE_MAX)}, 413)
                save_text_file(p, text, enc)
                stt = os.stat(p)
                mt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stt.st_mtime))
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json({"ok": True, "size": stt.st_size, "mtime": mt,
                               "encoding": enc if enc in TEXT_ENCODINGS else "utf-8"})

        # ---------- 素材刮削：按勾选写入（apply）/ 启动在线刮削（scrape）；请求体 JSON ----------
        if u.path in ("/api/media/apply", "/api/media/scrape", "/api/media/stop"):
            if _mediapage is None:
                return self._json({"ok": False, "error": "media module missing"}, 404)
            base = root_path(root_key)
            if base is None:
                return self._json({"ok": False, "error": "这张卡没有插入或目录不存在"}, 404)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if u.path == "/api/media/apply" and n <= 0:
                return self._json({"ok": False, "error": "请求体为空"}, 400)
            if n > (1 << 20):
                self.close_connection = True
                return self._json({"ok": False, "error": "请求体太大（上限 1 MB）"}, 413)
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
            except Exception:
                return self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            if u.path == "/api/media/scrape":
                # 自动刮削第一阶段会从卡1 / 卡2 两张卡里找天马 / ES 素材；把现有卡根目录一起带上
                if not isinstance(body, dict):
                    body = {}
                body.setdefault("roots", [p for _k, _lz, _le, p in ROOTS if os.path.isdir(p)])
            try:
                res = _mediapage.api(u.path, q, body, base)
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json(res)

        # ---------- 商店管理：导入本地应用 / 导入本地 Ports（请求体为 ZIP 字节，?kind=app|ports&name=文件名） ----------
        if u.path == "/api/store/import":
            if _storepage is None:
                return self._json({"ok": False, "error": "store module missing"}, 404)
            kind = (q.get("kind") or ["app"])[0]
            name = (q.get("name") or [""])[0]
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                return self._json({"ok": False, "error": "上传内容为空"}, 400)
            lim = getattr(_storepage, "MAX_IMPORT_ZIP", 2 << 30)
            if n > lim:
                self.close_connection = True
                return self._json({"ok": False, "error": "压缩包太大（%s，上限 %s）" % (human_size(n), human_size(lim))}, 413)
            tmp = None
            try:
                os.makedirs(STATE_DIR, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=STATE_DIR, prefix="import-", suffix=".zip", delete=False) as tf:
                    tmp = tf.name
                    got = 0
                    while got < n:
                        b = self.rfile.read(min(1 << 20, n - got))
                        if not b:
                            break
                        tf.write(b)
                        got += len(b)
                if got < n:
                    return self._json({"ok": False, "error": "上传中断，请重试"}, 400)
                res = _storepage.import_upload(kind, name, tmp)
                return self._json(res)
            except Exception as e:
                return self._json({"ok": False, "error": "导入失败：%s" % e}, 500)
            finally:
                if tmp:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass

        # ---------- 主题管理：导入本地主题 ZIP（请求体为 ZIP 字节，?name=文件名） ----------
        if u.path == "/api/themes/import":
            if _themepage is None:
                return self._json({"ok": False, "error": "themes module missing"}, 404)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                return self._json({"ok": False, "error": "上传内容为空"}, 400)
            if n > (64 << 20) + 1024:
                self.close_connection = True
                return self._json({"ok": False, "error": "主题包太大（上限 64 MB）"}, 413)
            data = b""
            while len(data) < n:
                chunk = self.rfile.read(min(1 << 20, n - len(data)))
                if not chunk:
                    break
                data += chunk
            return self._json(_themepage.api(u.path, q, data))

        if u.path == "/api/hud/cmd":
            # 掌机下屏 HUD 的触摸操作：{"act":"pause|resume|cancel"}
            act = (q.get("act") or [""])[0]
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n > 0:
                try:
                    body = json.loads(self.rfile.read(min(n, 4096)).decode("utf-8"))
                    if isinstance(body, dict) and body.get("act"):
                        act = str(body.get("act"))
                except Exception:
                    pass
            return self._json(hud_control(act))

        if u.path == "/dlzip":
            # 批量下载：页面按选中的每一项发一个 p=（一串路径塞进 URL 会太长），
            # 后端把它们打成一个 zip 流回来
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 1 << 20:
                return self._json({"ok": False, "error": "没有选中任何东西"}, 400)
            raw = self.rfile.read(length).decode("utf-8", "replace")
            picked = urllib.parse.parse_qs(raw, keep_blank_values=True).get("p") or []
            bases = []
            for one in picked[:2000]:         # 封顶，别让一个请求把掌机占死
                full = real_path(root_key, one)
                if full and os.path.exists(full):
                    bases.append(full)
            if not bases:
                return self._json({"ok": False, "error": "没有选中任何东西"}, 404)
            items, total = zip_plan_many(bases)
            if len(bases) == 1:
                name = (os.path.basename(bases[0].rstrip("/")) or "selection") + ".zip"
            else:
                name = "selection-%d.zip" % len(bases)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename*=UTF-8\'\'%s'
                             % urllib.parse.quote(name))
            self.send_header("Content-Length", str(total))
            self.end_headers()
            try:
                zip_write(self.wfile, items)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if u.path == "/api/restore/inspect":
            return self._api_restore_inspect()

        if u.path == "/api/restore":
            return self._api_restore(root_key)

        if u.path == "/up":
            p = real_path(root_key, rel)
            if not p or not os.path.isdir(p):
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            ctype = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in ctype:
                return self._json({"ok": False, "error": "需要 multipart"}, 400)
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_UPLOAD:
                return self._json({"ok": False, "error": "文件过大"}, 413)
            # 用 cgi 已弃用，这里手写 multipart 解析（只取 file 字段）
            boundary = None
            for part in ctype.split(";"):
                part = part.strip()
                if part.startswith("boundary="):
                    boundary = part.split("=", 1)[1].strip('"')
            if not boundary:
                return self._json({"ok": False, "error": "无 boundary"}, 400)
            mode = (q.get("mode") or ["replace"])[0]
            if mode not in ("replace", "keep"):
                mode = "replace"
            try:
                saved = stream_multipart(self.rfile, length, boundary.encode(), p, mode)
            except Exception as e:
                return self._json({"ok": False, "error": "写入失败：%s" % e}, 500)
            if not saved:
                return self._json({"ok": False, "error": "没有收到文件内容"}, 400)
            return self._json({"ok": True, "saved": saved})

        # ---------- 分片上传（断点续传的地基） ----------
        if u.path == "/upstart":
            p = real_path(root_key, rel)
            if not p or not os.path.isdir(p):
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            name = _safe_basename((q.get("n") or [""])[0])
            if not name:
                return self._json({"ok": False, "error": "文件名无效"}, 400)
            try:
                size = int((q.get("size") or ["0"])[0])
            except ValueError:
                return self._json({"ok": False, "error": "文件大小无效"}, 400)
            if size < 0 or size > MAX_UPLOAD:
                return self._json({"ok": False, "error": "文件过大"}, 413)
            mode = (q.get("mode") or ["replace"])[0]
            if mode not in ("replace", "keep"):
                mode = "replace"
            resume = (q.get("resume") or ["0"])[0] == "1"
            btot = (q.get("bt") or [""])[0]
            bbase = (q.get("bd") or [""])[0]
            with XFER_LOCK:
                XFER_DONE["t"] = 0.0        # 新文件开始：上一批的「完成」提示作废
                try:
                    tval = int(btot)
                    bval = int(bbase)
                except ValueError:
                    tval, bval = -1, -1
                if tval > 0 and bval >= 0:
                    # 整批总大小 + 本文件之前已完成的字节：HUD 百分比可随当前文件实时更新
                    UP_BATCH.update({"total": tval, "base": min(bval, tval),
                                     "have": min(bval, tval), "ts": time.time()})
            try:
                if size == 0:                 # 空文件：直接落个空壳，不用传分片
                    actual0 = _ci_lookup(p, name)
                    if actual0 is not None and (mode == "keep"
                                                or os.path.isdir(os.path.join(p, actual0))):
                        name = _unique_name(p, name)
                    elif actual0 is not None:
                        name = actual0
                    dest = os.path.join(p, name)
                    with open(dest, "wb"):
                        pass
                    return self._json({"ok": True, "name": name, "have": 0,
                                       "size": 0, "done": True})
                name, have = up_begin(p, name, size, mode, resume)
            except OSError as e:
                return self._json({"ok": False, "error": "无法写入：%s" % e}, 500)
            dest = os.path.join(p, name)
            with XFER_LOCK:
                UP_LAST.update({"name": name, "dir": rel or "",
                                "size": int(size), "have": int(min(have, size)),
                                "speed": 0.0})
            if have < size:
                _xfer_new(root_key, rel, dest, size, have)
            else:
                with XFER_LOCK:
                    XFER.pop(dest, None)
            return self._json({"ok": True, "name": name, "have": have, "size": size})

        if u.path == "/upchunk":
            p = real_path(root_key, rel)
            if not p or not os.path.isdir(p):
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            name = _safe_basename((q.get("n") or [""])[0])
            try:
                off = int((q.get("off") or ["0"])[0])
                size = int((q.get("size") or ["0"])[0])
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._json({"ok": False, "error": "分片参数无效"}, 400)
            if (not name or size <= 0 or size > MAX_UPLOAD or off < 0
                    or length <= 0 or length > CHUNK_MAX or off + length > size):
                return self._json({"ok": False, "error": "分片参数无效"}, 400)
            part = os.path.join(p, name + ".part")
            dest = os.path.join(p, name)
            s = _xfer_new(root_key, rel, dest, size, min(off, size))
            with XFER_LOCK:
                s["inflight"] = s.get("inflight", 0) + 1
                s["last_prog"] = time.time()
                s["size"] = int(size)

            def _on_read(have_b, _got):
                now_r = time.time()
                with XFER_LOCK:
                    _xfer_track(s, have_b, now_r)
                    if (HUD_CTL["act"] == "cancel" and HUD_CTL["ack"] < HUD_CTL["id"]
                            and now_r - HUD_CTL["ts"] < HUD_CTL_TTL
                            and now_r - XFER_POLL["ts"] > 4.0):
                        return False
                return True

            try:
                have, full = up_chunk(part, self.rfile, length, off, _on_read)
            except UploadCanceled:
                with XFER_LOCK:
                    s["inflight"] = max(0, s.get("inflight", 1) - 1)
                    _xfer_drop(s)
                    XFER.pop(dest, None)
                    HUD_CTL["ack"] = HUD_CTL["id"]     # 服务端已执行，别让浏览器再取消下一个任务
                self.close_connection = True
                return self._json({"ok": False, "canceled": True, "have": off,
                                   "error": "已取消"})
            except OSError as e:
                with XFER_LOCK:
                    s["inflight"] = max(0, s.get("inflight", 1) - 1)
                self.close_connection = True
                return self._json({"ok": False, "error": "写入失败：%s" % e}, 500)
            with XFER_LOCK:
                s["inflight"] = max(0, s.get("inflight", 1) - 1)
                _xfer_track(s, have)
            if not full:
                # 内容没读满：可能是客户端断开，也可能偏移对不上。如实回报 have
                self.close_connection = True
                return self._json({"ok": False, "error": "分片未收全", "have": have}, 409)
            if have >= size:
                try:
                    os.replace(part, dest)
                except OSError as e:
                    with XFER_LOCK:
                        XFER.pop(dest, None)
                    return self._json({"ok": False, "error": "收尾失败：%s" % e}, 500)
                _xfer_finish(dest)
                return self._json({"ok": True, "have": have, "done": True})
            return self._json({"ok": True, "have": have, "done": False})

        self.send_error(404)

    # GET 也接受删除/重命名/建目录（前端用 fetch GET，简单）
    def do_GET(self):
        if not check_auth(self):
            return ask_auth(self)
        u = urllib.parse.urlparse(self.path)
        q = self._begin()
        root_key = (q.get("root") or ["card1"])[0]
        rel = (q.get("p") or [""])[0]

        # ---------- 防休眠共享开关：掌机菜单与网页端联动（10/20/30 分钟 / 不限时） ----------
        if u.path == "/api/awake":
            wants = q.get("on")
            if not wants:                      # 仅查询当前状态（网页轮询同步用）
                return self._json(_awake_status())
            want = str(wants[0]).strip().lower()
            on = want not in ("0", "false", "off", "no", "")
            lim = None
            lv = (q.get("limit") or [None])[0]
            if lv is not None:
                try:
                    lim = int(lv)
                    if lim not in _AW_LIMITS:
                        lim = None
                except (TypeError, ValueError):
                    lim = None
            touch = str((q.get("touch") or ["0"])[0]).strip().lower() in ("1", "true", "yes", "on")
            return self._json(_awake_web_set(on, lim, touch))

        # ---------- 主题管理：页面 + 接口（BananaThemes 主题库） ----------
        if u.path in ("/themes", "/themes/"):
            if _themepage is None:
                return self.send_error(404, "themes module missing")
            try:
                body = _themepage.render_themes(root_key, ROOTS).encode("utf-8")
            except Exception as e:
                return self.send_error(500, "themes render failed: %s" % e)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if u.path == "/api/themes/preview":
            # 本地主题库预览图：已安装主题（解压在 /data/banana/themes 的 JSON + 资源文件）里的图片（先在线匹配，在线没有才走这里）
            if _themepage is None:
                return self.send_error(404, "themes module missing")
            code, ctype, body = _themepage.preview_api((q.get("file") or [""])[0], (q.get("p") or [""])[0])
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "private, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass
            return

        if u.path.startswith("/api/themes/"):
            if _themepage is None:
                return self._json({"ok": False, "error": "themes module missing"}, 404)
            return self._json(_themepage.api(u.path, q))

        # ---------- 素材刮削：页面 + 接口（卡上素材包 → roms/<平台>/media/<槽位>） ----------
        if u.path in ("/media", "/media/"):
            if _mediapage is None:
                return self.send_error(404, "media module missing")
            if root_path(root_key) is None:
                for _k, _lz, _le, _p in ROOTS:
                    if os.path.isdir(_p):
                        root_key = _k
                        break
            try:
                awjs = getattr(_themepage, "AW_JS", "") if _themepage is not None else ""
                awin = getattr(_themepage, "AW_INIT", "awInit();\n") if _themepage is not None else ""
                body = _mediapage.render_page(root_key, ROOTS, awjs, awin).encode("utf-8")
            except Exception as e:
                return self.send_error(500, "media render failed: %s" % e)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if u.path.startswith("/api/media/"):
            if _mediapage is None:
                return self._json({"ok": False, "error": "media module missing"}, 404)
            base = root_path(root_key)
            if base is None:
                return self._json({"ok": False, "error": "这张卡没有插入或目录不存在"}, 404)
            try:
                res = _mediapage.api(u.path, q, None, base)
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json(res)

        # ---------- 商店管理：页面 + 接口（包装 BananaOS 的 rocknixds-store） ----------
        if u.path in ("/store", "/store/"):
            if _storepage is None:
                return self.send_error(404, "store module missing")
            try:
                body = _storepage.render_store(root_key, ROOTS).encode("utf-8")
            except Exception as e:
                return self.send_error(500, "store render failed: %s" % e)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if u.path.startswith("/api/store/"):
            if _storepage is None:
                return self._json({"ok": False, "error": "store module missing"}, 404)
            res = _storepage.api(u.path, q)
            if res is None:
                return self._json({"ok": False, "error": "unknown store api"}, 404)
            code, ctype, body = res
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if ctype.startswith("image/"):
                self.send_header("Cache-Control", "private, max-age=3600")
            else:
                self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # ---------- 游戏库（ROM 库助手，原型）：页面 + 掌机现状只读扫描 ----------
        if u.path in ("/library", "/library/"):
            if _libpage is None:
                return self.send_error(404, "library module missing")
            if root_path(root_key) is None:
                for _k, _lz, _le, _p in ROOTS:
                    if os.path.isdir(_p):
                        root_key = _k
                        break
            try:
                body = _libpage.render_library(root_key, cur_lang(), ROOTS).encode("utf-8")
            except Exception as e:
                return self.send_error(500, "library render failed: %s" % e)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if u.path == "/api/library/target":
            if _libpage is None:
                return self._json({"ok": False, "error": "library module missing"}, 404)
            base = root_path(root_key)
            if base is None:
                return self._json({"ok": False, "error": "这张卡没有插入"}, 404)
            try:
                res = _libpage.scan_target(base)
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            res["ok"] = True
            res["root"] = root_key
            return self._json(res)

        if u.path == "/api/library/thumb":
            # 游戏库「掌机已有 ROM」封面预览：只读、只放行 roms/ 下的图片
            rp = (rel or "").lstrip("/")
            ext = os.path.splitext(rp)[1].lower()
            ctypes = {".png": "image/png", ".jpg": "image/jpeg",
                      ".jpeg": "image/jpeg", ".webp": "image/webp"}
            if not rp.startswith("roms/") or ext not in ctypes or ".." in rp.split("/"):
                return self.send_error(404, "Not found")
            p = real_path(root_key, rp)
            if not p or not os.path.isfile(p):
                return self.send_error(404, "Not found")
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                return self.send_error(404, "Not found")
            # 卡上的封面常出现扩展名与实际格式不一致（.png 实为 JPEG 等），按内容嗅探
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                ctype = "image/png"
            elif data[:3] == b"\xff\xd8\xff":
                ctype = "image/jpeg"
            elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                ctype = "image/webp"
            else:
                ctype = ctypes[ext]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if u.path == "/logout":
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                if part.strip().startswith("session="):
                    SESSIONS.pop(part.strip().split("=", 1)[1], None)
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", "session=; Max-Age=0; Path=/")
            self.end_headers()
            return

        if u.path == "/upfinished":
            # 浏览器整个上传队列都成功传完后调一次，HUD 才闪「传输完成」；
            # 文件夹 / 多文件上传中途单文件收尾不会再弹。ok=0 表示失败 / 取消，只清心跳。
            now = time.time()
            if (q.get("ok") or ["1"])[0] == "0":
                with XFER_LOCK:
                    UP_BEAT["ts"] = 0.0
                    UP_BEAT["state"] = ""
                    UP_BATCH.update({"total": 0, "base": -1, "have": 0, "ts": 0.0})
                    if (q.get("c") or ["0"])[0] == "1":
                        # 网页取消 / 失败：立刻把上传会话从 HUD 摘掉（在途分片仍由请求线程收尾），
                        # 下屏不用等 2 秒的 _xfer_state 缓冲才回到时钟。
                        for dest in list(XFER):
                            s0 = XFER.pop(dest, None)
                            if s0 and s0.get("inflight", 0) <= 0:
                                _xfer_drop(s0)
                return self._json({"ok": True, "ignored": True})
            try:
                total = max(0, int((q.get("s") or ["0"])[0]))
            except ValueError:
                total = 0
            name = (q.get("n") or [""])[0][:200]
            with XFER_LOCK:
                UP_BEAT["ts"] = 0.0
                UP_BEAT["state"] = ""
                UP_BATCH.update({"total": 0, "base": -1, "have": 0, "ts": 0.0})
                if XFER or (LOCAL_JOB and LOCAL_JOB.get("active")):
                    return self._json({"ok": False, "busy": True})
                XFER_DONE.update({"t": now, "name": name, "size": total, "kind": "upload"})
            return self._json({"ok": True})

        if u.path == "/upctl":
            # 网页上传脚本每 0.8s 来取一次掌机 HUD 下的操作（暂停 / 继续 / 取消）
            ack = (q.get("ack") or [""])[0]
            upv = (q.get("up") or [""])[0]
            btot = (q.get("bt") or [""])[0]
            bhave = (q.get("bh") or [""])[0]
            now = time.time()
            cmd, cid = "", 0
            with XFER_LOCK:
                XFER_POLL["ts"] = now
                if upv in ("run", "paused"):
                    if not (UP_BEAT["state"] in ("run", "paused")
                            and now - float(UP_BEAT.get("ts", 0.0)) < UP_GRACE):
                        # 新的一轮上传开始：先清掉上一次任务留下的文件名快照与整批进度
                        UP_LAST.update({"name": "", "dir": "", "size": 0,
                                        "have": 0, "speed": 0.0})
                        UP_BATCH.update({"total": 0, "base": -1, "have": 0, "ts": 0.0})
                    UP_BEAT["state"] = upv
                    UP_BEAT["ts"] = now
                    try:
                        tval = int(btot)
                        hval = int(bhave)
                    except ValueError:
                        tval, hval = -1, -1
                    if tval > 0 and hval >= 0:
                        UP_BATCH.update({"total": tval, "have": min(hval, tval), "ts": now})
                if ack:
                    try:
                        if int(ack) >= HUD_CTL["id"]:
                            HUD_CTL["ack"] = int(ack)
                    except ValueError:
                        pass
                if (HUD_CTL["act"] and HUD_CTL["ack"] < HUD_CTL["id"]
                        and now - HUD_CTL["ts"] < HUD_CTL_TTL):
                    cmd, cid = HUD_CTL["act"], HUD_CTL["id"]
            return self._json({"ok": True, "cmd": cmd, "id": cid})

        if u.path == "/api/hud/status":
            # 掌机下屏 HUD 轮询：当前传输进度 / 速度 / 是否连接着浏览器
            return self._json(hud_status())

        if u.path == "/api/backup/list":
            return self._api_backup_list(root_key, q)

        if u.path == "/api/backup":
            return self._api_backup_zip(root_key, q)

        if u.path == "/search":
            # 文件名搜索：递归扫当前目录（勾「整张卡」时 p 传空）
            kw = (q.get("q") or [""])[0].strip()
            if not kw:
                return self._json({"ok": False, "error": "请输入要搜索的关键词"}, 400)
            if len(kw) > 100:
                kw = kw[:100]
            res = search_tree(root_key, rel, kw)
            if res is None:
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            return self._json(res)

        if u.path == "/ls":
            # 上传前取一次目录文件名快照，前端用它判断重名（比逐个文件试传省事）
            p = real_path(root_key, rel)
            if not p or not os.path.isdir(p):
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            try:
                names = os.listdir(p)
            except OSError as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json({"ok": True, "names": names})

        if u.path in ("/del", "/rn", "/mk"):
            p = real_path(root_key, rel)
            base = root_path(root_key)
            if p is None:
                return self._json({"ok": False, "error": "路径无效"}, 400)
            try:
                if u.path == "/mk":
                    n = os.path.basename((q.get("n") or [""])[0])
                    target = p if os.path.isdir(p) else os.path.dirname(p)
                    if not n:
                        return self._json({"ok": False, "error": "名称无效"}, 400)
                    # 仅英文大小写不同视为同一个文件夹：复用已有目录，不再新建重名目录
                    same = _ci_lookup(target, n)
                    if same is not None:
                        if os.path.isdir(os.path.join(target, same)):
                            return self._json({"ok": True, "name": same})
                        return self._json({"ok": False,
                            "error": "同名文件已存在"}, 409)
                    try:
                        os.mkdir(os.path.join(target, n))
                    except FileExistsError:
                        same = _ci_lookup(target, n)
                        if same is None or not os.path.isdir(os.path.join(target, same)):
                            raise
                        return self._json({"ok": True, "name": same})
                    return self._json({"ok": True, "name": n})
                else:
                    if p == base:
                        return self._json({"ok": False, "error": "不能操作根目录"}, 400)
                    if u.path == "/del":
                        if os.path.isdir(p):
                            shutil.rmtree(p)
                        else:
                            os.remove(p)
                    elif u.path == "/rn":
                        n = os.path.basename((q.get("n") or [""])[0])
                        dest = os.path.join(os.path.dirname(p), n)
                        if not n or os.path.exists(dest):
                            return self._json({"ok": False, "error": "名称无效或已存在"}, 400)
                        os.rename(p, dest)
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)

        if u.path in ("/cp", "/mv"):
            # 机内复制 / 移动：源和目标都在掌机的盘上，浏览器只负责发一个请求。
            # 参数：root/p 是源，toRoot/to 是目标文件夹（toRoot 省略就是同一个根）
            src = real_path(root_key, rel)
            if src is None:
                return self._json({"ok": False, "error": "路径无效"}, 400)
            src_base = root_path(root_key)
            if not os.path.exists(src):
                return self._json({"ok": False, "error": "源文件不存在"}, 404)
            if src == src_base:
                return self._json({"ok": False, "error": "不能复制 / 移动根目录"}, 400)
            to_root = (q.get("toRoot") or [root_key])[0]
            dst_dir = real_path(to_root, (q.get("to") or [""])[0])
            if not dst_dir or not os.path.isdir(dst_dir):
                return self._json({"ok": False, "error": "目标文件夹不存在"}, 404)
            if os.path.isdir(src) and (dst_dir == src or dst_dir.startswith(src + os.sep)):
                return self._json({"ok": False, "error": "不能把文件夹放进它自己里面"}, 400)
            moving = (u.path == "/mv")
            if moving and os.path.dirname(src) == dst_dir:
                return self._json({"ok": False, "error": "它已经在这个文件夹里了"}, 400)
            # mode：keep=重名自动改名（默认，兼容旧前端）；replace=覆盖同名；skip=重名跳过
            mode = ((q.get("mode") or ["keep"])[0] or "keep").strip().lower()
            if mode not in ("keep", "replace", "skip"):
                mode = "keep"
            try:
                bi = int((q.get("bi") or ["0"])[0] or 0)
                bt = int((q.get("bt") or ["0"])[0] or 0)
            except ValueError:
                bi, bt = 0, 0
            to_rel = (q.get("to") or [""])[0]
            job = _local_begin("move" if moving else "copy", root_key, rel, src,
                               to_root, to_rel, bi, bt)
            top_nm = os.path.basename(src.rstrip(os.sep))
            src_is_dir = os.path.isdir(src)
            try:
                got = transfer(src, dst_dir, move=moving, mode=mode,
                               progress=lambda n: _local_progress(job, n),
                               on_file=lambda: _local_file_done(job),
                               on_cur=lambda r: _local_cur(
                                   job, (top_nm + "/" + r) if src_is_dir else r))
            except TransferCanceled:
                _local_finish(job, False)
                return self._json({"ok": False, "canceled": True,
                                   "error": "已取消"})
            except Exception as e:
                _local_finish(job, False)
                return self._json({"ok": False, "error": str(e)}, 500)
            if got is None:
                _local_finish(job, False)
                return self._json({"ok": True, "skipped": True})
            _local_finish(job, True)
            return self._json({"ok": True, "name": got})

        if u.path == "/upart":
            # 查断点：返回已经落盘的字节数，前端据此决定从哪接着发
            p = real_path(root_key, rel)
            if not p or not os.path.isdir(p):
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            name = _safe_basename((q.get("n") or [""])[0])
            if not name:
                return self._json({"ok": False, "error": "文件名无效"}, 400)
            part = os.path.join(p, name + ".part")
            return self._json({"ok": True, "have": _part_size(part),
                               "exists": os.path.exists(part),
                               "done": os.path.exists(os.path.join(p, name))})

        if u.path == "/updrop":
            # 删掉一个断点缓存文件（用户选了「不要继续上一个任务」）
            p = real_path(root_key, rel)
            if not p or not os.path.isdir(p):
                return self._json({"ok": False, "error": "目录不存在"}, 404)
            name = _safe_basename((q.get("n") or [""])[0])
            if not name:
                return self._json({"ok": False, "error": "文件名无效"}, 400)
            part = os.path.join(p, name + ".part")
            removed = _part_size(part)
            try:
                if os.path.exists(part):
                    os.remove(part)
            except OSError as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            with XFER_LOCK:
                XFER.pop(os.path.join(p, name), None)
            return self._json({"ok": True, "removed": removed})

        # ---------- 文本文件在线打开：GET /api/text?root=&p= ----------
        if u.path == "/api/text":
            p = real_path(root_key, rel)
            if not p or not os.path.exists(p):
                return self._json({"ok": False, "error": "文件不存在"}, 404)
            if os.path.isdir(p):
                return self._json({"ok": False, "error": "这是文件夹，不能当文本编辑"}, 400)
            try:
                txt, enc, size = read_text_file(p)
                stt = os.stat(p)
                mt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stt.st_mtime))
            except OSError as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            if txt is None:
                return self._json({"ok": False, "error": enc}, 415)
            return self._json({"ok": True, "content": txt, "encoding": enc, "size": size,
                               "mtime": mt, "name": os.path.basename(p)})

        if u.path == "/dl":
            p = real_path(root_key, rel)
            if not p:
                return self.send_error(404, "Not found")
            if os.path.isdir(p):
                # 整个文件夹打包成 zip 边打边发
                items, total = zip_plan(p)
                name = (os.path.basename(p.rstrip("/")) or "root") + ".zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename*=UTF-8\'\'%s'
                                 % urllib.parse.quote(name))
                self.send_header("Content-Length", str(total))
                self.end_headers()
                try:
                    zip_write(self.wfile, items)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if not os.path.isfile(p):
                return self.send_error(404, "File not found")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename*=UTF-8\'\'%s'
                             % urllib.parse.quote(os.path.basename(p)))
            self.send_header("Content-Length", str(os.path.getsize(p)))
            self.end_headers()
            try:
                with open(p, "rb") as f:
                    while True:
                        b = f.read(1024 * 1024)
                        if not b:
                            break
                        self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if u.path in ("/", "/index.html"):
            p = real_path(root_key, rel)
            if p is None:
                root_key, rel = "card1", ""
                p = real_path(root_key, rel)
            if p is not None and not os.path.isdir(p):
                # 切卡后目标卡没有原来的目录：退到最近的上级目录，并把地址改成规范路径
                r2 = (rel or "").strip("/")
                while r2:
                    r2 = parent_rel(r2)
                    q2 = real_path(root_key, r2)
                    if q2 and os.path.isdir(q2):
                        break
                else:
                    r2 = ""
                q2 = real_path(root_key, r2)
                if q2 and os.path.isdir(q2):
                    params = {"root": root_key, "p": r2}
                    if (q.get("lang") or [""])[0]:
                        params["lang"] = q.get("lang")[0]
                    if (q.get("app") or [""])[0]:
                        params["app"] = q.get("app")[0]
                    shown = (q.get("miss") or [""])[0].strip("/") or (rel or "").strip("/")
                    params["msg"] = (
                        "这张卡上没有 /%s，已打开最近的上级目录 /%s" % (shown, r2)
                        if r2 else
                        "这张卡上没有 /%s，已打开这张卡的根目录" % shown)
                    self.send_response(302)
                    self.send_header("Location", "/?" + urllib.parse.urlencode(params))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            if p is None or not os.path.isdir(p):
                return self.send_error(404, "Directory not found")
            try:
                # .part 是断点缓存，不该出现在文件列表里
                names = [x for x in os.listdir(p) if not x.endswith(".part")]
                names.sort(key=lambda x: (not os.path.isdir(os.path.join(p, x)), x.lower()))
            except OSError:
                names = []
            entries = []
            for n in names:
                fp = os.path.join(p, n)
                try:
                    stt = os.stat(fp)
                    entries.append((n, os.path.isdir(fp), stt.st_size,
                                    __import__("time").strftime("%m-%d %H:%M",
                                                                __import__("time").localtime(stt.st_mtime)),
                                    stt.st_mtime))
                except OSError:
                    pass
            cookie = self.headers.get("Cookie", "") or ""
            is_app = ("bfm_app=1" in cookie) or (q.get("app", [""])[0] == "1")
            msg = q.get("msg", [""])[0]
            miss = (q.get("miss") or [""])[0].strip("/")
            if miss and not msg:   # 切卡时目标卡没有当前目录，改用了上次在这张卡停留的目录
                clean = (rel or "").strip("/")
                msg = ("这张卡上没有 /%s，已回到上次在这张卡的目录 /%s" % (miss, clean)
                       if clean else
                       "这张卡上没有 /%s，已打开这张卡的根目录" % miss)
            body = render_index(root_key, rel, entries, msg, app=is_app).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_error(404)


def daemonize():
    """双 fork 守护进程化：脱离控制终端、会话和进程组，避免被启动器的进程组清理杀掉。"""
    try:
        pid = os.fork()
        if pid > 0:
            os._exit(0)
    except OSError:
        os._exit(1)
    os.setsid()
    try:
        pid = os.fork()
        if pid > 0:
            os._exit(0)
    except OSError:
        os._exit(1)
    # 重定向标准流
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.makedirs(STATE_DIR, exist_ok=True)
    log = open(os.path.join(STATE_DIR, "CananaFileManager.log"), "a")
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)
    # 写 pid 文件
    with open(os.path.join(STATE_DIR, "CananaFileManager.pid"), "w") as f:
        f.write(str(os.getpid()))


def make_certificate():
    """首次启动时把证书放到 data/cert：优先沿用旧安装/包内 cert/ 随附的自签证书，
    都没有且系统有 openssl 时再现生成一份。返回证书是否就位。
    """
    if os.path.exists(CERT) and os.path.exists(KEY):
        return True
    # 老安装（/data/CananaFileManager）升级到 Store 包时状态目录搬到了 data/；
    # 没有 openssl 的机器（如 RG DS Plus）本机生不了证书：依次找旧安装目录和
    # 包目录（同目录 cert/）里现成的证书带过来，避免 data/cert 一丢 HTTPS 端口就没了。
    legacy_dirs = ["/data/CananaFileManager/cert", os.path.join(SELF_DIR, "cert")]
    for legacy in legacy_dirs:
        try:
            if os.path.abspath(legacy) == os.path.abspath(CERT_DIR):
                continue
            lc, lk = os.path.join(legacy, "cert.pem"), os.path.join(legacy, "key.pem")
            if os.path.exists(lc) and os.path.exists(lk):
                os.makedirs(CERT_DIR, exist_ok=True)
                shutil.copy2(lc, CERT)
                shutil.copy2(lk, KEY)
                print("[cert] 沿用旧安装的证书: %s"
                      % legacy, flush=True)
                break
        except Exception:
            traceback.print_exc()
            for p in (CERT, KEY):
                try:
                    os.remove(p)
                except OSError:
                    pass
    if os.path.exists(CERT) and os.path.exists(KEY):
        return True
    openssl = shutil.which("openssl")
    if not openssl:
        return False
    try:
        os.makedirs(CERT_DIR, exist_ok=True)
        ips = [ip for ip in local_addresses() if ip != "127.0.0.1"] or ["127.0.0.1"]
        san = ",".join(["DNS:bananafilemanager"] + ["IP:" + ip for ip in ips])
        base = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "3650", "-subj", "/CN=CananaFileManager",
                "-keyout", KEY, "-out", CERT]
        # -addext 是 openssl 1.0.1 才有的：证书里写上掌机当前的地址，浏览器就只
        # 需要跳过自签名的告警
        r = subprocess.run(base + ["-addext", "subjectAltName=" + san],
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(CERT):
            for p in (CERT, KEY):
                try:
                    os.remove(p)
                except OSError:
                    pass
            r = subprocess.run(base, capture_output=True, text=True)
        if r.returncode != 0:
            print("[warn] openssl 没能生成证书: %s"
                  % (r.stderr or "").strip()[:200], flush=True)
    except Exception:
        traceback.print_exc()
    return os.path.exists(CERT) and os.path.exists(KEY)


def serve_forever_once():
    global HTTPS_ON
    if _awake is not None:
        try:
            st = _awake.get_state()
            if st.get("on"):
                _awake.acquire("web")
            else:
                _awake.release("web")
            _awake_watch_start()
        except Exception:
            traceback.print_exc()
    # 先起明文端口：它一定可用，而且更快
    plain = http.server.ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    plain.daemon_threads = True
    https = None
    if make_certificate():
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(CERT, KEY)
            https = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
            https.daemon_threads = True
            https.socket = ctx.wrap_socket(https.socket, server_side=True)
        except Exception:
            traceback.print_exc()
            https = None
    else:
        print("[warn] 没有证书：只监听 http://<IP>:%d/" % HTTP_PORT, flush=True)
    HTTPS_ON = bool(https)
    if https:
        # 掌机 CPU 弱，TLS 加解密会白吃掉三成带宽，所以两个端口都留着
        threading.Thread(target=https.serve_forever, daemon=True).start()
    plain.serve_forever()


def supervise():
    """守护循环：服务进程万一崩了（OOM、异常）自动重启，不需要手动点 Ports 菜单。"""
    stop = {"v": False}
    cur = {"pid": 0}

    def on_term(signum, frame):
        stop["v"] = True
        p = cur["pid"]
        if p:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    while not stop["v"]:
        pid = os.fork()
        if pid == 0:
            # 子进程跑真正的服务；信号恢复默认，父进程负责转发
            try:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                signal.signal(signal.SIGINT, signal.SIG_DFL)
            except Exception:
                pass
            try:
                serve_forever_once()
            except BaseException:
                traceback.print_exc()
            os._exit(0)
        cur["pid"] = pid
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        cur["pid"] = 0
        if stop["v"]:
            break
        print("[supervisor] 服务进程已退出，2 秒后自动重启", flush=True)
        time.sleep(2)


def main():
    if "--daemon" in sys.argv:
        daemonize()
    os.makedirs(STATE_DIR, exist_ok=True)
    tls = make_certificate()
    ips = local_addresses() or ["<掌机IP>"]
    print("CananaFileManager 已启动:")
    for ip in ips:
        if ip != "127.0.0.1":
            print("  http://%s:%d/   (明文，更快)" % (ip, HTTP_PORT))
            if tls:
                print("  https://%s:%d/" % (ip, PORT))
    if not tls:
        print("  没有 openssl：只开明文端口，用 http 那个")
    if USER:
        print("账号: %s / %s" % (USER, PASSWORD))
    else:
        print("未设置账号密码，浏览器打开即用")
    print("Ctrl+C 停止", flush=True)
    if "--no-supervise" in sys.argv:
        try:
            serve_forever_once()
        except KeyboardInterrupt:
            print("\n已停止")
        return
    supervise()


if __name__ == "__main__":
    main()
