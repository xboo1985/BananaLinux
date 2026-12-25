"""在线刮削：掌机自带封面刮削（banana-scrape）优先 → 在线素材库 API 兜底。

流程（由 CFM 素材刮削页触发，后台线程执行，页面轮询 /api/media/state 看进度）：
  ① 本地匹配：卡1/卡2 内的引擎格式 / Imgs / ES-DE / 天马素材，只补封面(box)，不写 cart/label；
     卡带标签(label) / 实体卡带(cart) 只走服务器 API；两卡的 roms/<平台>/Imgs 也是封面来源。
  ② 在线刮削：调用 /usr/bin/banana-scrape（设置 → 盒子封面 用的同一工具，按 settings.conf
     的 boxart_source 走 libretro-thumbnails / TwilightBoxart），只保留它补的封面
     roms/<平台>/media/box/<stem>.jpg；它顺手写的标题画面 media/label 会被丢弃。
  ③ 在线兜底：对仍缺「封面」的 ROM（以及胖头鱼魔改主题下缺「实体卡带」的 ROM），
     只用 API 密钥（X-API-Key）调用在线素材库 API：/api/v1/roms 分页读取 ROM 库（每页扣 1 积分），
     按素材库中文名归一化匹配，下载 /api/roms/<id>/cover 或 /cart 写回（每张扣 1 积分）。
     卡带标签(label) 与实体卡带(cart) 只走服务器 API；接口当前只有 cover/cart，label 不自动写。

配置：接口地址与密钥不入库、不写死，从卡1上的 banana/cfm_media_online.json 读取，
也支持环境变量 CFM_ONLINE_BASE / CFM_ONLINE_API_KEY（格式见该 JSON 的 base / api_key）。

主题说明：settings.conf 的 theme 为 user:<入口>，入口名是胖头鱼魔改主题（dsog_* 或 DS Original *）
时菜单可显示 cart（实体卡带）与 label（卡带标签）槽位；这只是主题显示能力，不锁定下载/写入：
media/box、media/cart、media/label 文件夹对所有主题开放，刮削类型与写入不按主题限制
（服务器接口目前只有 cover / cart，没有 label 图）。
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SYSTEM_IDS = ["gb", "gbc", "gba", "nds"]
SLOT_IDS = ["box", "cart", "label"]

# 接口地址与密钥不入库，只在卡上 banana/cfm_media_online.json（或环境变量）配置
ONLINE_DEFAULT = {"base": "", "api_key": ""}
CONF_REL = os.path.join("banana", "cfm_media_online.json")
CACHE_DIR_REL = os.path.join("banana", "cache")
CACHE_REL = os.path.join(CACHE_DIR_REL, "cfm_online_library.json")
META_REL = os.path.join(CACHE_DIR_REL, "cfm_online_library.meta.json")
# 兼容旧版本已经拉好的索引缓存文件名（只读回退，新写入仍用上面的新名字）
_LEGACY_CACHE_REL = os.path.join(CACHE_DIR_REL, "cfm_" + "linkrom" + "_library.json")
INDEX_TTL = 24 * 3600

STATUS_PATH = os.environ.get("CFM_SCRAPE_STATUS", "/run/banana/scrape.status")
AWAKE_PID = os.environ.get("CFM_SCRAPE_AWAKE_PID", "/run/banana/awake.pid")

# 胖头鱼魔改：Edge 3D 主题包（主菜单运行 /data/store/apps/edge-3d/banana-ui*），
# 以及支持 Edge 的 DS Original 主题入口名（ART 的 dsog_* 与 LIGHT/DARK 的 "DS Original *"）
_FATHEAD_RE = re.compile(r"^(?:dsog_[a-z0-9_]+|DS Original .+)$", re.I)

_JOB = {
    "running": False, "phase": "", "phaseText": "", "msg": "",
    "done": 0, "total": 0, "log": [], "result": None,
    "started": 0.0, "finished": 0.0, "error": "",
}
_JOB_LOCK = threading.RLock()
_STOP = threading.Event()          # 手动停止标志（start_scrape 时清除）
_DEV_PROC = {"p": None}            # 正在运行的 banana-scrape 子进程（停止时 terminate）


# ---------- 主题 ----------
def _theme_root(base):
    """设置/主题都在系统盘（card1=/data）的 banana 下；卡2 没有 banana 目录，
    因此按 base → /data → /run/sd2 → / 依次找真正放着 settings.conf / themes 的根。"""
    cands = []
    for c in (base, "/data", "/run/sd2", "/"):
        if c and c not in cands:
            cands.append(c)
    for c in cands:
        if os.path.isfile(os.path.join(c, "banana", "settings.conf")):
            return c
    for c in cands:
        if os.path.isdir(os.path.join(c, "banana", "themes")):
            return c
    return base


def _read_settings(base):
    out = {}
    p = os.path.join(_theme_root(base), "banana", "settings.conf")
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, _, v = ln.partition("=")
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def _edge3d_active():
    """掌机主菜单当前是否运行 Edge 3D 胖头鱼魔改界面（进程位于 /data/store/apps/edge-3d）。"""
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for d in names:
        if not d.isdigit():
            continue
        try:
            exe = os.readlink("/proc/%s/exe" % d)
        except OSError:
            continue
        low = exe.replace("\\", "/").lower()
        if os.path.basename(low).startswith("banana-ui") and "/store/apps/edge-3d/" in low:
            return True
    return False


def theme_info(base):
    st = _read_settings(base)
    theme = st.get("theme", "") or ""
    entry = theme[5:] if theme.lower().startswith("user:") else theme
    if entry.lower().endswith(".json"):
        entry = entry[:-5]
    tdir = os.path.join(_theme_root(base), "banana", "themes")
    installed = bool(entry) and os.path.isfile(os.path.join(tdir, entry + ".json"))
    edge = _edge3d_active()
    fathead = edge or (bool(entry) and bool(_FATHEAD_RE.match(entry)) and installed)
    return {
        "theme": theme,
        "entry": entry,
        "installed": installed,
        "fathead": fathead,
        "edge3d": edge,
        "boxart_source": st.get("boxart_source", "libretro") or "libretro",
    }


def allowed_slots(base):
    """可刮削/可写入的槽位：主题不锁文件夹，box / cart / label 对所有主题都开放；
    胖头鱼魔改主题只是菜单会显示 cart / label 图（theme_info 的 fathead 仅作显示提示）。"""
    return list(SLOT_IDS)


# ---------- 小工具 ----------
def _sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(dest_dir, fname, data):
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, fname)
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    _fsync_dir(dest_dir)


def _log(msg):
    with _JOB_LOCK:
        _JOB["log"].append(time.strftime("%H:%M:%S ") + str(msg))
        if len(_JOB["log"]) > 160:
            _JOB["log"] = _JOB["log"][-160:]


def _set(**kw):
    with _JOB_LOCK:
        _JOB.update(kw)


def _snapshot():
    with _JOB_LOCK:
        d = dict(_JOB)
        d["log"] = list(_JOB["log"])
        return d


# ---------- 在线刮削（banana-scrape） ----------
def _scrape_tool():
    env = os.environ.get("CFM_SCRAPE_TOOL")
    if env:
        return env if (os.path.isfile(env) or os.path.exists(env)) else ""
    for p in ("/usr/bin/banana-scrape", "/usr/local/bin/banana-scrape"):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def _read_status():
    try:
        with open(STATUS_PATH, encoding="utf-8", errors="replace") as f:
            return f.read().strip().splitlines()[-1].strip() if True else ""
    except Exception:
        return ""


def _parse_status(line):
    """返回 (state, done, total, text)；state = running/done/error/''。"""
    if not line:
        return "", 0, 0, ""
    parts = line.split(" ", 3)
    st = parts[0]
    if st == "running" and len(parts) >= 4:
        try:
            return "running", int(parts[1]), int(parts[2]), parts[3]
        except ValueError:
            return "running", 0, 0, line[8:]
    if st == "done" and len(parts) >= 3:
        try:
            return "done", int(parts[1]), int(parts[2]), "找到 %s / %s" % (parts[1], parts[2])
        except ValueError:
            return "done", 0, 0, line
    if st == "error":
        return "error", 0, 0, line[6:].strip()
    return "", 0, 0, line


def _device_busy():
    """掌机自带刮削（设置里启动的）是否在运行；返回 pid 或 0。"""
    try:
        pid = int(open(AWAKE_PID).read().strip() or 0)
    except Exception:
        return 0
    if pid <= 0:
        return 0
    try:
        os.kill(pid, 0)
        return pid
    except Exception:
        return 0


def _label_files(base):
    """列出 base/roms/<平台>/media/label 下现有文件（用于丢弃 banana-scrape 新写的标题画面）。"""
    out = set()
    rr = os.path.join(base, "roms")
    try:
        for folder in os.listdir(rr):
            ld = os.path.join(rr, folder, "media", "label")
            if not os.path.isdir(ld):
                continue
            try:
                for n in os.listdir(ld):
                    fp = os.path.join(ld, n)
                    if os.path.isfile(fp):
                        out.add(fp)
            except OSError:
                pass
    except OSError:
        pass
    return out


def _run_device_stage(base, res, opts=None):
    opts = opts or {}
    if "box" not in (opts.get("slots") or SLOT_IDS):
        _log("在线刮削只产出封面；未选择「封面」类型，跳过在线刮削")
        res["device"] = {"ran": False, "skipped": True}
        return
    tool = _scrape_tool()
    if not tool:
        _log("未找到 /usr/bin/banana-scrape，跳过在线刮削")
        res["device"] = {"ran": False, "error": "banana-scrape not found"}
        return
    th = theme_info(base)
    _set(phase="device", phaseText="② 在线刮削", done=0, total=0,
         msg="启动中…")
    _log("启动在线刮削：%s（boxart_source=%s）" % (tool, th.get("boxart_source")))
    # 选了部分平台/游戏时：banana-scrape 没有范围参数，只能整卡跑；结束后丢弃范围外的新封面
    scope = None
    if opts.get("systems") or opts.get("games"):
        scoped = _filter_folders(scan_rom_folders(base), opts.get("systems"), opts.get("games"))
        scope = set()
        for fd in scoped:
            dlow = os.path.realpath(fd["dir"]).lower()
            for rom in fd["roms"]:
                scope.add((dlow, rom["stem"].lower()))
        _log("已按平台/游戏筛选：掌机 banana-scrape 会整卡运行，结束后只保留所选游戏的封面")
    try:
        with open(STATUS_PATH, "w", encoding="utf-8") as f:
            f.write("running 0 0 |starting\n")
    except Exception:
        pass
    env = dict(os.environ)
    env["BANANA_ROMS"] = os.path.join(base, "roms")
    labels_before = _label_files(base)
    boxes_before = _box_files(base)
    try:
        proc = subprocess.Popen([tool], env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except Exception as e:
        _log("启动 banana-scrape 失败：%s" % e)
        res["device"] = {"ran": False, "error": str(e)[:200]}
        return
    _DEV_PROC["p"] = proc
    last_line = ""
    last_sys = ""
    last_mark = 0
    while proc.poll() is None:
        if _STOP.is_set():
            _set(msg="正在停止在线刮削…")
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            break
        ln = _read_status()
        if ln != last_line:
            last_line = ln
            st, done, total, text = _parse_status(ln)
            if st == "running":
                _set(done=done, total=total, msg=text)
                sysname = text.split("|", 1)[0].strip() if "|" in text else ""
                if sysname and sysname != last_sys:
                    last_sys = sysname
                    _log("在线刮削：%s（%d/%d）" % (sysname, done, total))
                if done > 0 and done - last_mark >= 100:
                    last_mark = done
                    _log("在线刮削进度 %d/%d（%s）" % (done, total, last_sys or "…"))
        time.sleep(0.8)
    rc = proc.wait()
    _DEV_PROC["p"] = None
    st, done, total, text = _parse_status(_read_status())
    # banana-scrape 会把「标题画面」写进 media/label；卡带标签只走服务器 API，丢弃本次新写的 label
    dropped = 0
    for fp in sorted(_label_files(base) - labels_before):
        try:
            os.remove(fp)
            dropped += 1
        except OSError:
            pass
    if dropped:
        _log("已忽略在线刮削写入的标题画面 %d 张（media/label 卡带标签只走 API）" % dropped)
    # 按平台/游戏筛选时，丢弃范围外的新封面
    box_dropped = 0
    if scope is not None:
        for fp in sorted(_box_files(base) - boxes_before):
            folder_dir = os.path.realpath(os.path.dirname(os.path.dirname(os.path.dirname(fp)))).lower()
            stem = os.path.splitext(os.path.basename(fp))[0].lower()
            if (folder_dir, stem) not in scope:
                try:
                    os.remove(fp)
                    box_dropped += 1
                except OSError:
                    pass
        if box_dropped:
            _log("已丢弃所选范围外的新封面 %d 张" % box_dropped)
    if dropped or box_dropped:
        try:
            os.sync()
        except Exception:
            pass
    res["device"] = {"ran": True, "rc": rc, "state": st, "done": done, "total": total,
                     "text": text, "label_dropped": dropped, "box_dropped": box_dropped}
    _log("在线刮削结束：rc=%s %s %s" % (rc, st or "", text or ""))


# ---------- 在线素材库 API（只用 API 密钥，不再使用 Cookie 账号登录） ----------
class OnlineSession:
    """只使用 X-API-Key 密钥走 API：/api/v1/roms 分页读库（每页扣 1 积分）+
    /api/roms/<id>/cover|cart 下载（每张扣 1 积分），响应头 X-Api-Quota-Remaining 带余额。"""

    def __init__(self, conf):
        self.conf = conf
        self.base = (conf.get("base") or "").rstrip("/")
        self.op = _make_bare_opener()
        self.mode = "key"
        self.last_quota = None
        self.key = (conf.get("api_key") or "").strip()

    def get(self, path, timeout=45):
        """所有请求都带 X-API-Key；path 以 /api/ 开头（仅允许 ROM 列表与图片接口）。"""
        if not self.key:
            return 401, {}, b'{"ok":false,"error":"missing API key"}'
        return self._get_key(path, timeout)

    def _note_quota(self, hd):
        try:
            for k, v in (hd or {}).items():
                if k.lower() == "x-api-quota-remaining":
                    self.last_quota = int(v)
        except Exception:
            pass

    def _get_key(self, path, timeout=45):
        # /api/library 是账号/Cookie 专用，密钥模式改用 /api/v1/roms 分页（_library_fetch_v1）
        if path.startswith("/api/library"):
            return 403, {}, b'{"ok":false,"error":"API key cannot call /api/library"}'
        if path.startswith("/api/roms/"):
            # /api/roms/{id}/cover 与 /cart 直接接受带 media:read 的密钥
            pass
        elif not path.startswith("/api/v1/"):
            return 403, {}, b'{"ok":false,"error":"API key cannot call this endpoint"}'
        code, hd, body = _http_req(self.op or _make_bare_opener(), self.base + path,
                                   headers={"X-API-Key": self.key}, timeout=timeout)
        self._note_quota(hd)
        return code, hd, body

def _make_bare_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _err_text(body):
    try:
        d = json.loads(body.decode("utf-8", "replace"))
        if isinstance(d, dict) and d.get("error"):
            return str(d["error"])[:120]
    except Exception:
        pass
    return (body[:120].decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)[:120])


def _http_req(opener, url, data=None, headers=None, timeout=30):
    hdr = {"Accept": "application/json, */*"}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdr["Content-Type"] = "application/json"
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdr)
    try:
        resp = opener.open(req, timeout=timeout)
        return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        try:
            b = e.read()
        except Exception:
            b = b""
        return e.code, dict(e.headers or {}), b
    except Exception as e:
        return 0, {}, str(e).encode("utf-8", "replace")


def online_conf(base):
    """读取在线接口配置（只从卡上的 banana/cfm_media_online.json 或环境变量取，无内置明文）。"""
    conf = dict(ONLINE_DEFAULT)
    seen = []
    for root in (base, "/data", "/run/sd2"):
        if root and root not in seen:
            seen.append(root)
    for root in seen:
        p = os.path.join(root, CONF_REL)
        try:
            if os.path.isfile(p):
                d = json.load(open(p, encoding="utf-8"))
                if isinstance(d, dict):
                    for k in ("base", "api_key"):
                        if d.get(k):
                            conf[k] = str(d[k])
                break
        except Exception:
            pass
    if os.environ.get("CFM_ONLINE_BASE"):
        conf["base"] = os.environ["CFM_ONLINE_BASE"]
    if os.environ.get("CFM_ONLINE_API_KEY"):
        conf["api_key"] = os.environ["CFM_ONLINE_API_KEY"]
    conf["base"] = str(conf.get("base") or "").rstrip("/")
    conf["api_key"] = str(conf.get("api_key") or "").strip()
    return conf


def online_ready(conf):
    return bool((conf.get("base") or "").strip() and (conf.get("api_key") or "").strip())


def _norm_title(s):
    return re.sub(r"[\s\-_·・:：!！?？,，.。'\"“”‘’()（）\[\]【】~～+＋&＆]+", "", str(s or "")).lower()


def _library_fetch_v1(sess):
    """API 密钥模式：/api/v1/roms 分页（每页 200 条，按平台；每页扣 1 积分）。"""
    platforms, counts = {}, {}
    for sysn in SYSTEM_IDS:
        plat = sysn.upper()
        rows = []
        offset = 0
        while True:
            path = "/api/v1/roms?platform=%s&limit=200&offset=%d" % (plat, offset)
            code, _, body = sess.get(path, timeout=60)
            if code != 200:
                raise RuntimeError("读取在线 ROM 列表失败（%s HTTP %s）：%s" % (plat, code, _err_text(body)))
            d = json.loads(body.decode("utf-8", "replace"))
            batch = d.get("roms") or []
            for r in batch:
                cu = r.get("cover_url") or ""
                tu = r.get("cart_url") or ""
                rows.append([r.get("id"), r.get("title") or "",
                             1 if "/cover" in cu else 0, 1 if "/cart" in tu else 0])
            total = int(d.get("total") or 0)
            offset += len(batch)
            if not batch or offset >= total:
                break
        if rows:
            platforms[sysn] = rows
            counts[sysn] = {"total": len(rows),
                            "cover": sum(1 for r in rows if r[2]),
                            "cart": sum(1 for r in rows if r[3])}
    return {"ts": int(time.time()), "platforms": platforms}, counts


def _library_fetch(sess):
    return _library_fetch_v1(sess)


def _library_load(base):
    """读卡上缓存；返回 (raw, counts) 或 (None, {})。"""
    p = os.path.join(base, CACHE_REL)
    if not os.path.isfile(p):
        leg = os.path.join(base, _LEGACY_CACHE_REL)
        if os.path.isfile(leg):
            p = leg
    try:
        d = json.load(open(p, encoding="utf-8"))
        if not isinstance(d, dict) or not isinstance(d.get("platforms"), dict):
            return None, {}
        counts = {}
        for sysn, rows in d["platforms"].items():
            counts[sysn] = {
                "total": len(rows),
                "cover": sum(1 for r in rows if len(r) > 2 and r[2]),
                "cart": sum(1 for r in rows if len(r) > 3 and r[3]),
            }
        return d, counts
    except Exception:
        return None, {}


def _library_index(raw):
    idx = {}
    for sysn, rows in (raw.get("platforms") or {}).items():
        m = {}
        for r in rows:
            if not isinstance(r, (list, tuple)) or len(r) < 4:
                continue
            m.setdefault(_norm_title(r[1]), []).append((r[0], r[1], int(r[2]), int(r[3])))
        idx[sysn] = m
    return idx


def _online_state(base):
    conf = online_conf(base)
    raw, counts = _library_load(base)
    total = sum(v.get("total", 0) for v in counts.values())
    cover = sum(v.get("cover", 0) for v in counts.values())
    cart = sum(v.get("cart", 0) for v in counts.values())
    ready = online_ready(conf)
    return {
        "ready": ready,
        "auth": "API 密钥（X-API-Key，每个请求扣 1 积分）" + (" · 已配置" if ready else " · 未配置"),
        "library": {
            "cached": bool(raw), "ts": (raw or {}).get("ts", 0),
            "total": total, "cover": cover, "cart": cart, "platforms": counts,
        },
    }


# ---------- 匹配（素材库中文名 → 在线标题） ----------
def _api_candidates(media_mod, sysn, stem):
    """用素材刮削模块的匹配结果，给出可能对应的素材库条目中文名/英文名 + 原 stem。"""
    keys = []
    try:
        S = media_mod._index().get(sysn) or {}
        tier, hits = media_mod._match(sysn, stem)
        entries = S.get("entries") or []
        for i, _ev in hits:
            if 0 <= i < len(entries):
                e = entries[i]
                keys.append(e[0] if len(e) > 0 else "")
                if len(e) > 1:
                    keys.append(e[1])
    except Exception:
        pass
    keys.append(stem)
    out, seen = [], set()
    for k in keys:
        nk = _norm_title(k)
        if nk and nk not in seen:
            seen.add(nk)
            out.append(nk)
    return out


def _api_match(lib_idx, media_mod, sysn, stem):
    m = lib_idx.get(sysn) or {}
    if not m:
        return []
    for k in _api_candidates(media_mod, sysn, stem):
        recs = m.get(k)
        if recs:
            return recs
    return []


# ---------- ① 卡1 / 卡2 内部天马 / ES-DE 素材匹配 ----------
_ROM_EXTS4 = {"gb": (".gb", ".zip", ".7z"), "gbc": (".gbc", ".gb", ".zip", ".7z"),
              "gba": (".gba", ".zip", ".7z"), "nds": (".nds", ".zip", ".7z")}
_IMG_READ = (".png", ".jpg", ".jpeg")
_REGION_TAIL = re.compile(
    r"(?:usa|europe|eu|japan|jp|world|asia|korea|china|cn|taiwan|rev\d+|v\d+(?:\.\d+)*|"
    r"beta\d*|proto|demo|en|zh|chs|cht|hack)+$")
_LOCAL_SKIP = {
    "android", "dcim", "movies", "music", "pictures", "podcasts", "recordings",
    "ringtones", "alarms", "notifications", "audiobooks", "documents", "download",
    "ebook", "pdf", "tv", "video", "system volume information", "lost.dir",
    "$recycle.bin", "roms", "save", "saves", "states", "saves_ra", "states_ra",
    "store", "backup", "cache", "banana", "retroarch", "home", "tmp", "bios",
    "screenshots", "drastic", "superdrastic", "bananads", "ports", "anbernic",
}


def _sys_of_folder(name):
    """把卡上的系统目录名（gba / GBA hack / NDS / GBC官方 …）归到 gb/gbc/gba/nds。"""
    low = str(name or "").strip().lower()
    if low in _ROM_EXTS4:
        return low
    try:
        import library as _lib
        if low in _lib.BANANA_SYSTEMS and low in _ROM_EXTS4:
            return low
        a = _lib._ALIAS_LOWER.get(low)
        if a in _ROM_EXTS4:
            return a
    except Exception:
        pass
    for sid in ("gbc", "gba", "gb", "nds"):
        if low.startswith(sid):
            rest = low[len(sid):].strip()
            if not rest or not rest[0].isascii() or not rest[0].isalnum() or rest[0] in " _-":
                return sid
    return ""


def scan_rom_folders(base):
    """扫描一张卡 roms/ 下的全部平台目录（含 GBA hack 这类别名目录）。

    返回 [{folder, sys, dir, roms: [{stem, name, rel, size}]}]。
    """
    out = []
    roms_root = os.path.join(base, "roms")
    if not os.path.isdir(roms_root):
        return out
    try:
        names = sorted(os.listdir(roms_root))
    except OSError:
        return out
    for name in names:
        d = os.path.join(roms_root, name)
        if not os.path.isdir(d):
            continue
        sid = _sys_of_folder(name)
        if not sid:
            continue
        exts = _ROM_EXTS4[sid]
        roms, seen = [], set()
        try:
            for cur, dirs, files in os.walk(d):
                rel = os.path.relpath(cur, d)
                depth = 0 if rel == "." else rel.count(os.sep) + 1
                if depth >= 2:
                    dirs[:] = []
                dirs[:] = [x for x in dirs if x.lower() != "media"]
                for f in sorted(files):
                    low = f.lower()
                    for ext in exts:
                        if low.endswith(ext) and len(low) > len(ext):
                            stem = f[:-len(ext)]
                            key = stem.lower()
                            if key in seen:
                                break
                            seen.add(key)
                            fp = os.path.join(cur, f)
                            try:
                                size = os.path.getsize(fp)
                            except OSError:
                                size = 0
                            roms.append({"stem": stem, "name": f,
                                         "rel": os.path.relpath(fp, d).replace(os.sep, "/"),
                                         "size": size})
                            break
        except OSError:
            pass
        if roms:
            roms.sort(key=lambda it: it["rel"].lower())
            out.append({"folder": name, "sys": sid, "dir": d, "roms": roms})
    return out


def _imgs_dir(folder_dir):
    """平台目录下的 Imgs 封面文件夹（大小写不敏感：Imgs / imgs）；没有返回空串。"""
    try:
        for n in os.listdir(folder_dir):
            if n.lower() == "imgs" and os.path.isdir(os.path.join(folder_dir, n)):
                return os.path.join(folder_dir, n)
    except OSError:
        pass
    return ""


_IMG_EXTS_READ = (".png", ".jpg", ".jpeg")


def _imgs_files(folder_dir):
    """平台目录 Imgs/ 下的图片：[(文件名, 绝对路径)]。"""
    d = _imgs_dir(folder_dir)
    if not d:
        return []
    out = []
    try:
        for n in sorted(os.listdir(d)):
            fp = os.path.join(d, n)
            if os.path.isfile(fp) and os.path.splitext(n)[1].lower() in _IMG_EXTS_READ:
                out.append((n, fp))
    except OSError:
        pass
    return out


def _have_map(folder_dir, include_imgs=True):
    """卡上某平台目录已有的槽位图：{slot: {stem.lower(): 文件名}}。

    include_imgs=True 时把 roms/<平台>/Imgs/ 也算作封面（box），避免已有封面还去刮削；
    本地匹配阶段传 False 只检查标准 media/box（缺时会把 Imgs 的图复制进 media/box）。
    """
    out = {s: {} for s in SLOT_IDS}
    for slot in SLOT_IDS:
        sd = os.path.join(folder_dir, "media", slot)
        if not os.path.isdir(sd):
            continue
        try:
            for n in os.listdir(sd):
                st, ex = os.path.splitext(n)
                if st and ex.lower() in _IMG_EXTS_READ and os.path.isfile(os.path.join(sd, n)):
                    out[slot].setdefault(st.lower(), n)
        except OSError:
            pass
    if include_imgs:
        for n, _fp in _imgs_files(folder_dir):
            st = os.path.splitext(n)[0]
            if st:
                out["box"].setdefault(st.lower(), n)
    return out


def _listdir_safe(d):
    try:
        return sorted(os.listdir(d))
    except OSError:
        return []


def _iter_images(d):
    out = []
    for n in _listdir_safe(d):
        fp = os.path.join(d, n)
        if os.path.isfile(fp) and os.path.splitext(n)[1].lower() in _IMG_READ:
            out.append((n, fp))
    return out


def _box_files(base):
    """列出 base/roms/<平台>/media/box 下现有文件（用于丢弃在线刮削超出所选范围的新封面）。"""
    out = set()
    rr = os.path.join(base, "roms")
    try:
        for folder in os.listdir(rr):
            bd = os.path.join(rr, folder, "media", "box")
            if not os.path.isdir(bd):
                continue
            try:
                for n in os.listdir(bd):
                    fp = os.path.join(bd, n)
                    if os.path.isfile(fp):
                        out.add(fp)
            except OSError:
                pass
    except OSError:
        pass
    return out


def _filter_folders(folders, systems=None, game_keys=None):
    """按所选平台 / 游戏过滤 scan_rom_folders 的结果；空表示全部。"""
    sys_sel = set(systems or [])
    keys = set(game_keys or [])
    out = []
    for fd in folders:
        if sys_sel and fd["sys"] not in sys_sel:
            continue
        roms = []
        for rom in fd["roms"]:
            if keys:
                k = "%s|%s|%s" % (fd["sys"], fd["folder"], rom["rel"])
                if k not in keys:
                    continue
            roms.append(rom)
        if roms:
            nd = dict(fd)
            nd["roms"] = roms
            out.append(nd)
    return out


def _norm_keys(text, media_mod):
    """归一化键：素材库同一套 norm/norm_variants，另加去掉 (USA)/v1.0 等尾部后的变体。"""
    out = []

    def add(v):
        if v and v not in out:
            out.append(v)

    try:
        vals = media_mod.norm_variants(text)
    except Exception:
        vals = [re.sub(r"[\s\-_·・:：!！?？,，.。'\"“”‘’()（）\[\]【】~～+＋&＆]+", "",
                       str(text or "")).lower()]
    for v in vals:
        add(v)
        cleaned = _REGION_TAIL.sub("", v)
        add(cleaned)
    return out


def _candidate_keys(sysn, stem, media_mod):
    keys = []

    def add_text(s):
        for k in _norm_keys(s, media_mod):
            if k not in keys:
                keys.append(k)

    add_text(stem)
    try:
        S = media_mod._index().get(sysn) or {}
        tier, hits = media_mod._match(sysn, stem)
        if tier == "T1":
            entries = S.get("entries") or []
            for i, _ev in hits:
                if 0 <= i < len(entries):
                    e = entries[i]
                    if len(e) > 0:
                        add_text(e[0])
                    if len(e) > 1:
                        add_text(e[1])
    except Exception:
        pass
    return keys


def _looks_legacy_media(d):
    for n in _listdir_safe(d):
        fp = os.path.join(d, n)
        if not os.path.isdir(fp):
            continue
        for x in _listdir_safe(fp):
            xl = x.lower()
            if xl.startswith("boxfront.") or xl.startswith("logo."):
                return True
    return False


def find_card_media_dirs(root):
    """在一张卡里浅扫天马（media/<游戏>/boxfront|logo）与 ES-DE（downloaded_media）目录。"""
    es, legacy = [], []
    rp = os.path.realpath(root)
    if not os.path.isdir(rp):
        return es, legacy
    stack = [(rp, 0)]
    visited = 0
    while stack and visited < 6000:
        d, depth = stack.pop()
        visited += 1
        for n in _listdir_safe(d):
            fp = os.path.join(d, n)
            if not os.path.isdir(fp):
                continue
            low = n.lower()
            if low in _LOCAL_SKIP or n.startswith("."):
                continue
            if low == "downloaded_media":
                es.append(fp)
                continue
            if low == "media":
                if _looks_legacy_media(fp):
                    legacy.append(fp)
                continue
            if depth < 4 and not os.path.islink(fp):
                stack.append((fp, depth + 1))
    return es, legacy


def _collect_local_sources(source_roots, media_mod):
    """汇总卡内所有本地素材：引擎格式 roms/<平台>/media 与 roms/Roms/<平台>/Imgs、
    ES-DE downloaded_media/<system>/covers|marquees、天马 media/<游戏>/boxfront|logo。"""
    local = {"engine": {}, "es": {}, "legacy": {}}
    stats = {"engine": 0, "imgs": 0, "es": 0, "legacy": 0, "dirs": []}
    roots = []
    for r in source_roots or []:
        try:
            rp = os.path.realpath(r)
        except Exception:
            continue
        if os.path.isdir(rp) and rp not in roots:
            roots.append(rp)
    for root in roots:
        # 1) 引擎格式（卡上/另一张卡上已有的 roms/<平台>/media/<槽位> 与 Roms/<平台>/Imgs/Imgs）
        seen_rr = set()
        for rn in ("roms", "Roms"):
            rr = os.path.join(root, rn)
            if not os.path.isdir(rr):
                continue
            rr_real = os.path.realpath(rr)
            if rr_real in seen_rr:
                continue
            seen_rr.add(rr_real)
            for folder in _listdir_safe(rr):
                fd = os.path.join(rr, folder)
                sid = _sys_of_folder(folder)
                if not sid or not os.path.isdir(fd):
                    continue
                em = local["engine"].setdefault(sid, {})
                # roms/<平台>/Imgs 也是封面（大小写不敏感）；后扫描的 media/box 会覆盖同键
                for n, fp in _imgs_files(fd):
                    stem = os.path.splitext(n)[0]
                    for k in _norm_keys(stem, media_mod):
                        em.setdefault(k, {}).setdefault("box", fp)
                    stats["imgs"] += 1
                    stats["engine"] += 1
                for slot in SLOT_IDS:
                    for n, fp in _iter_images(os.path.join(fd, "media", slot)):
                        stem = os.path.splitext(n)[0]
                        for k in _norm_keys(stem, media_mod):
                            em.setdefault(k, {})[slot] = fp
                        stats["engine"] += 1
        es_dirs, legacy_dirs = find_card_media_dirs(root)
        # 2) 天马 legacy
        for md in legacy_dirs:
            stats["dirs"].append(md)
            for gname in _listdir_safe(md):
                gd = os.path.join(md, gname)
                if not os.path.isdir(gd):
                    continue
                box = label = ""
                for n in _listdir_safe(gd):
                    fp = os.path.join(gd, n)
                    if not os.path.isfile(fp) or os.path.splitext(n)[1].lower() not in _IMG_READ:
                        continue
                    low = n.lower()
                    if low.startswith("boxfront.") and not box:
                        box = fp
                    elif low.startswith("logo.") and not label:
                        label = fp
                if not box and not label:
                    continue
                stats["legacy"] += 1
                for k in _norm_keys(gname, media_mod):
                    rec = local["legacy"].setdefault(k, {})
                    if box:
                        rec.setdefault("box", box)
                    if label:
                        rec.setdefault("label", label)
        # 3) ES-DE downloaded_media/<system>/covers|marquees
        for ed in es_dirs:
            stats["dirs"].append(ed)
            for sname in _listdir_safe(ed):
                sd = os.path.join(ed, sname)
                sid = _sys_of_folder(sname)
                if not sid or not os.path.isdir(sd):
                    continue
                em = local["es"].setdefault(sid, {})
                for kind, slot in (("covers", "box"), ("marquees", "label")):
                    for n, fp in _iter_images(os.path.join(sd, kind)):
                        stem = os.path.splitext(n)[0]
                        for k in _norm_keys(stem, media_mod):
                            em.setdefault(k, {})[slot] = fp
                        stats["es"] += 1
    return local, stats


def _run_local_stage(base, opts, res, media_mod, source_roots):
    # 卡带标签(label) / 实体卡带(cart) 只走服务器 API；卡1/卡2 本地素材匹配只补封面(box)
    want = opts.get("slots") or SLOT_IDS
    allowed = [s for s in SLOT_IDS if s == "box" and s in want]
    if not allowed:
        _log("本地匹配：未选择「封面」类型，跳过")
        res["local"] = {"checked": 0, "written": 0, "box": 0, "cart": 0, "label": 0,
                        "failed": 0, "skipped": True}
        return
    folders = _filter_folders(scan_rom_folders(base), opts.get("systems"), opts.get("games"))
    total_roms = sum(len(f["roms"]) for f in folders)
    _set(phase="local", phaseText="① 卡1/卡2 天马 · ES · Imgs 素材匹配", done=0, total=total_roms,
         msg="扫描卡内素材…")
    local, lstats = _collect_local_sources(source_roots, media_mod)
    stats = {"checked": 0, "written": 0, "box": 0, "cart": 0, "label": 0,
             "failed": 0, "sources": lstats}
    _log("卡内素材：引擎格式 %d 张（含 Imgs %d 张）/ ES-DE %d 张 / 天马 %d 组%s" % (
        lstats["engine"], lstats.get("imgs", 0), lstats["es"], lstats["legacy"],
        ("（" + "；".join(lstats["dirs"][:6]) + "）") if lstats["dirs"] else ""))
    if not total_roms:
        _log("所选范围内没有可刮削的 GB/GBC/GBA/NDS ROM")
        res["local"] = stats
        return
    if not (lstats["engine"] or lstats["es"] or lstats["legacy"]):
        _log("卡1/卡2 内没有找到天马 / ES-DE / 引擎格式 / Imgs 封面素材，跳过本地匹配")
        res["local"] = stats
        return
    legacy = local.get("legacy") or {}
    i = 0
    stopped_local = False
    for fd in folders:
        if _STOP.is_set():
            stopped_local = True
            break
        sysn = fd["sys"]
        fdir = fd["dir"]
        folder = fd["folder"]
        # 只检查标准 media/box 是否缺图；缺时从 Imgs（本卡或另一张卡）复制到 media/box
        have = _have_map(fdir, include_imgs=False)
        em_engine = (local.get("engine") or {}).get(sysn) or {}
        em_es = (local.get("es") or {}).get(sysn) or {}
        for rom in fd["roms"]:
            if _STOP.is_set():
                stopped_local = True
                break
            i += 1
            stats["checked"] += 1
            stem = rom["stem"]
            low = stem.lower()
            miss = [s for s in allowed if low not in have[s]]
            if miss:
                keys = _candidate_keys(sysn, stem, media_mod)
                for slot in miss:
                    src, kind = "", ""
                    for k in keys:
                        src = (em_engine.get(k) or {}).get(slot) or ""
                        if src:
                            kind = "Imgs" if os.path.basename(os.path.dirname(src)).lower() == "imgs" else "引擎"
                            break
                        src = (em_es.get(k) or {}).get(slot) or ""
                        if src:
                            kind = "ES"
                            break
                        src = (legacy.get(k) or {}).get(slot) or ""
                        if src:
                            kind = "天马"
                            break
                    if not src:
                        continue
                    try:
                        with open(src, "rb") as f:
                            data = f.read()
                    except OSError:
                        stats["failed"] += 1
                        continue
                    ext = _sniff(data)
                    if ext not in (".png", ".jpg"):
                        stats["failed"] += 1
                        _log("✘ 素材不是 PNG/JPG：%s" % src)
                        continue
                    try:
                        _write_atomic(os.path.join(fdir, "media", slot), stem + ext, data)
                        stats[slot] += 1
                        stats["written"] += 1
                        _log("✔ [%s] %s/%s %s ← %s" % (
                            kind, folder, stem,
                            SLOT_LABEL_CN.get(slot, slot), os.path.basename(src)))
                    except OSError as e:
                        stats["failed"] += 1
                        _log("✘ 写入失败：%s/%s %s：%s" % (folder, stem, slot, e))
            _set(done=i, msg="%s/%s" % (folder, rom["rel"]))
        if stopped_local:
            break
    _log("%s：检查 %d 个 ROM，写入 封面 %d，失败 %d（含 Imgs 封面；只补封面，实体卡带/卡带标签只走服务器 API）" % (
        "本地匹配已停止" if stopped_local else "本地匹配完成",
        stats["checked"], stats["box"], stats["failed"]))
    res["local"] = stats


SLOT_LABEL_CN = {"box": "封面", "cart": "实体卡带", "label": "卡带标签"}

# ---------- 在线阶段 ----------
def _run_online_stage(base, opts, res, media_mod):
    want = opts.get("slots") or SLOT_IDS
    allowed = [s for s in SLOT_IDS if s in want]
    if "label" in want:
        _log("服务器接口只有 cover/cart，没有卡带标签(label) 图，label 跳过")
    allowed = [s for s in allowed if s in ("box", "cart")]
    if not allowed:
        _log("服务器匹配：未选择「封面 / 实体卡带」，跳过")
        res["online"] = {"checked": 0, "matched": 0, "box": 0, "cart": 0, "missing": 0,
                         "failed": 0, "skipped": True,
                         "label_note": "卡带标签/实体卡带只走服务器 API；接口只有 cover/cart，label 不自动填充"}
        return
    folders = _filter_folders(scan_rom_folders(base), opts.get("systems"), opts.get("games"))
    need = []
    for fd in folders:
        sysn = fd["sys"]
        # 已有 media/box 或 Imgs 封面都算已有封面
        have_map = _have_map(fd["dir"])
        for rom in fd["roms"]:
            low = rom["stem"].lower()
            miss = [s for s in allowed if low not in have_map[s]]
            if miss:
                need.append((sysn, rom, miss, fd["dir"], fd["folder"]))
    stats = {"checked": 0, "matched": 0, "box": 0, "cart": 0, "missing": 0,
             "failed": 0, "label_note": "卡带标签/实体卡带只走服务器 API；接口只有 cover/cart，label 不自动填充"}
    if not need:
        _log("服务器匹配：没有需要补封面/实体卡带的 ROM")
        res["online"] = stats
        return
    _set(phase="online", phaseText="③ 服务器匹配（在线素材库 API）",
         done=0, total=len(need), msg="加载在线索引…")
    conf = online_conf(base)
    if not online_ready(conf):
        _log("未配置在线服务器地址/密钥（需在卡1 banana/cfm_media_online.json 提供 base 与 api_key），跳过服务器匹配")
        stats["error"] = "未配置在线接口"
        res["online"] = stats
        return
    sess = OnlineSession(conf)
    _log("在线接口：使用已配置的 API 密钥（每个请求扣 1 积分）")
    raw, _counts = _library_load(base)
    fresh = raw is not None and (time.time() - (raw.get("ts") or 0)) < INDEX_TTL
    try:
        if raw is None or not fresh or opts.get("refresh_index"):
            _log("在线索引缓存%s，向在线素材库读取 ROM 库…" % ("过期" if raw else "不存在"))
            raw, counts = _library_fetch(sess)
            raw_now, counts_now = raw, counts
            try:
                cd = os.path.join(base, CACHE_DIR_REL)
                _write_atomic(cd, os.path.basename(CACHE_REL), json.dumps(raw, ensure_ascii=False).encode("utf-8"))
                _write_atomic(cd, os.path.basename(META_REL), json.dumps(
                    {"ts": raw_now["ts"], "counts": counts_now}, ensure_ascii=False).encode("utf-8"))
            except OSError as e:
                _log("缓存在线索引失败（不影响本次）：%s" % e)
            _log("索引完成：%s" % "，".join(
                "%s %d（封面 %d / 卡带 %d）" % (k.upper(), v["total"], v["cover"], v["cart"])
                for k, v in counts_now.items()))
        else:
            _log("使用卡上缓存索引（%s）" % time.strftime("%m-%d %H:%M", time.localtime(raw.get("ts") or 0)))
    except Exception as e:
        _log("在线 API 不可用：%s" % e)
        stats["error"] = str(e)[:200]
        res["online"] = stats
        return
    lib_idx = _library_index(raw)
    stopped_online = False
    for i, (sysn, rom, miss, fdir, folder) in enumerate(need):
        if _STOP.is_set():
            stopped_online = True
            break
        stats["checked"] += 1
        stem = rom["stem"]
        tag = folder if folder != sysn else sysn
        recs = _api_match(lib_idx, media_mod, sysn, stem)
        if not recs:
            stats["missing"] += 1
        else:
            stats["matched"] += 1
            picked = None
            wrote = []
            for slot in miss:
                rec = None
                for r in recs:
                    if slot == "box" and r[2]:
                        rec = r
                        break
                    if slot == "cart" and r[3]:
                        rec = r
                        break
                if rec is None:
                    continue
                code, hd, data = 0, {}, b""
                ep = "cover" if slot == "box" else "cart"
                for attempt in range(3):
                    if _STOP.is_set():
                        break
                    code, hd, data = sess.get("/api/roms/%s/%s" % (rec[0], ep), timeout=45)
                    if code == 200 and data:
                        break
                    if code in (401, 403, 429):
                        break
                    time.sleep(0.5 + 0.5 * attempt)
                if code != 200 or not data:
                    stats["failed"] += 1
                    _log("✘ %s/%s %s 下载失败（HTTP %s）" % (tag, stem, slot, code))
                    continue
                ext = _sniff(data)
                if ext not in (".png", ".jpg"):
                    stats["failed"] += 1
                    _log("✘ %s/%s %s 不是 PNG/JPG（%s）" % (tag, stem, slot, ext or "未知"))
                    continue
                try:
                    dest_dir = os.path.join(fdir, "media", slot)
                    _write_atomic(dest_dir, stem + ext, data)
                    stats[slot] += 1
                    wrote.append("封面" if slot == "box" else "实体卡带")
                    picked = rec
                except OSError as e:
                    stats["failed"] += 1
                    _log("✘ %s/%s %s 写入失败：%s" % (tag, stem, slot, e))
            if picked:
                _log("✔ %s/%s ← %s [%s]" % (tag, stem, picked[1], ",".join(wrote)))
        _set(done=i + 1, msg="%s/%s" % (tag, stem))
    stats["auth"] = "api_key"
    if sess.last_quota is not None:
        stats["quota_remaining"] = sess.last_quota
    if stopped_online:
        _log("服务器匹配已停止：已检查 %d，匹配 %d，写入封面 %d、实体卡带 %d" % (
            stats["checked"], stats["matched"], stats["box"], stats["cart"]))
    else:
        _log("服务器匹配完成：检查 %d，匹配 %d，写入封面 %d、实体卡带 %d，未匹配 %d，失败 %d" % (
            stats["checked"], stats["matched"], stats["box"], stats["cart"],
            stats["missing"], stats["failed"]))
    res["online"] = stats


def list_games(base):
    """给「自动刮削」二次菜单用：当前卡可刮削的平台 / 游戏 / 已有槽位。"""
    th = theme_info(base)
    have_all = {s: {} for s in SLOT_IDS}
    systems = {}
    games = []
    folders = scan_rom_folders(base)
    for fd in folders:
        sid = fd["sys"]
        folder = fd["folder"]
        have = _have_map(fd["dir"])
        s = systems.setdefault(sid, {"id": sid, "label": sid.upper(), "count": 0, "folders": []})
        if folder not in s["folders"]:
            s["folders"].append(folder)
        for rom in fd["roms"]:
            low = rom["stem"].lower()
            has = {slot: (low in have[slot]) for slot in SLOT_IDS}
            for slot in SLOT_IDS:
                if has[slot]:
                    have_all[slot][low] = 1
            games.append({
                "key": "%s|%s|%s" % (sid, folder, rom["rel"]),
                "sys": sid, "folder": folder, "rel": rom["rel"],
                "stem": rom["stem"], "name": rom["name"], "size": rom.get("size", 0),
                "has": has,
            })
            s["count"] += 1
    return {
        "ok": True,
        "theme": th,
        "allowed_slots": allowed_slots(base),
        "device": {"available": bool(_scrape_tool()), "source": th.get("boxart_source")},
        "systems": [systems[s] for s in SYSTEM_IDS if s in systems],
        "games": games,
        "total": len(games),
    }


def _job_run(base, opts, media_mod):
    stages = opts.get("stages") or ["local", "device", "online"]
    res = {"theme": theme_info(base), "allowed_slots": allowed_slots(base),
           "scope": {"systems": list(opts.get("systems") or []),
                     "games": len(opts.get("games") or []),
                     "roms": opts.get("roms_count", 0),
                     "stages": list(stages),
                     "slots": list(opts.get("slots") or SLOT_IDS)}}
    _log("刮削范围：平台 %s；游戏 %s；阶段 %s；类型 %s" % (
        "/".join(x.upper() for x in res["scope"]["systems"]) or "全部",
        ("已选 %d 个" % res["scope"]["games"]) if res["scope"]["games"] else "全部",
        " → ".join({"local": "本地匹配", "device": "在线刮削", "online": "服务器匹配"}.get(s, s) for s in stages),
        "/".join(SLOT_LABEL_CN.get(s, s) for s in res["scope"]["slots"])))
    try:
        if "local" in stages and not _STOP.is_set():
            _run_local_stage(base, opts, res, media_mod, opts.get("source_roots") or [base])
        if "device" in stages and not _STOP.is_set():
            _run_device_stage(base, res, opts)
        if "online" in stages and not _STOP.is_set():
            _run_online_stage(base, opts, res, media_mod)
        if _STOP.is_set():
            _set(phase="stopped", phaseText="已手动停止", msg="", result=res)
            _log("自动刮削已手动停止")
        else:
            _set(phase="done", phaseText="完成", msg="", result=res)
            _log("自动刮削全部完成")
    except Exception as e:
        _set(phase="error", phaseText="出错", error=str(e)[:300], result=res)
        _log("任务出错：%s" % e)
    finally:
        _DEV_PROC["p"] = None
        _STOP.clear()
        try:
            os.sync()
        except Exception:
            pass
        _set(running=False, finished=time.time(), stopping=False)


def start_scrape(base, body, media_mod):
    body = body if isinstance(body, dict) else {}
    mode = str(body.get("mode") or "auto")
    if mode not in ("auto", "local", "device", "online"):
        mode = "auto"
    raw_stages = body.get("stages")
    if isinstance(raw_stages, (list, tuple)):
        stages = [s for s in ("local", "device", "online") if s in raw_stages]
    else:
        stages = {"auto": ["local", "device", "online"], "local": ["local"],
                  "device": ["device"], "online": ["online"]}[mode]
    if not stages:
        return {"ok": False, "error": "至少选择一个刮削阶段（本地匹配 / 在线刮削）"}
    raw_slots = body.get("slots")
    if isinstance(raw_slots, (list, tuple)):
        slots = [s for s in SLOT_IDS if s in raw_slots]
    else:
        slots = list(SLOT_IDS)
    if not slots:
        return {"ok": False, "error": "至少选择一个刮削类型（封面 / 实体卡带 / 卡带标签）"}
    systems = []
    if isinstance(body.get("systems"), (list, tuple)):
        systems = [str(s) for s in body["systems"] if str(s) in SYSTEM_IDS]
    games = []
    if isinstance(body.get("games"), (list, tuple)):
        games = [str(k) for k in body["games"] if isinstance(k, str) and 0 < len(k) < 600][:20000]
    scoped = _filter_folders(scan_rom_folders(base), systems, games)
    if not scoped:
        return {"ok": False, "error": "所选平台/游戏范围内没有可刮削的 ROM"}
    roms_count = sum(len(f["roms"]) for f in scoped)
    with _JOB_LOCK:
        if _JOB.get("running"):
            return {"ok": False, "error": "已有刮削任务在运行，请稍候"}
        tool = _scrape_tool()
        if "device" in stages and not tool:
            if stages == ["device"]:
                return {"ok": False, "error": "掌机上没有找到 /usr/bin/banana-scrape"}
            stages = [s for s in stages if s != "device"]
        if "device" in stages:
            pid = _device_busy()
            if pid:
                return {"ok": False, "error": "掌机自带刮削正在运行（pid %s），请等它结束，或先取消勾选「在线刮削」" % pid}
        # 素材来源（卡1 / 卡2 两张卡都扫，含两卡的 roms/<平台>/Imgs）；写入目标始终是 base 这张卡
        roots = []
        src_list = [base]
        if isinstance(body.get("roots"), (list, tuple)):
            src_list.extend([str(x) for x in body["roots"] if x])
        for r in src_list:
            try:
                rp = os.path.realpath(r)
            except Exception:
                continue
            if os.path.isdir(rp) and rp not in roots:
                roots.append(rp)
        _STOP.clear()
        _JOB.update({
            "running": True, "phase": "starting", "phaseText": "准备中", "msg": "",
            "done": 0, "total": 0, "log": [], "result": None,
            "started": time.time(), "finished": 0.0, "error": "", "stopping": False,
        })
        t = threading.Thread(target=_job_run, args=(
            base, {"stages": stages, "slots": slots, "systems": systems, "games": games,
                   "roms_count": roms_count, "source_roots": roots,
                   "refresh_index": bool(body.get("refresh_index"))}, media_mod), daemon=True)
        t.start()
    return {"ok": True, "started": True, "mode": mode, "stages": stages,
            "systems": systems, "games": len(games), "roms": roms_count, "slots": slots}


def stop_scrape():
    """手动停止当前自动刮削：置停止标志；若在在线刮削阶段则终止 banana-scrape。"""
    with _JOB_LOCK:
        if not _JOB.get("running"):
            return {"ok": True, "stopping": False, "msg": "当前没有运行中的刮削任务"}
        _STOP.set()
        _JOB["stopping"] = True
        _JOB["msg"] = "正在停止…"
    p = _DEV_PROC.get("p")
    if p is not None and p.poll() is None:
        try:
            p.terminate()
        except Exception:
            pass
    _log("收到停止请求，正在停止…")
    return {"ok": True, "stopping": True}


def state(base):
    th = theme_info(base)
    tool = _scrape_tool()
    return {
        "ok": True,
        "theme": th,
        "allowed_slots": list(SLOT_IDS),
        "device": {
            "available": bool(tool), "tool": tool or "",
            "source": th.get("boxart_source"), "busy_pid": _device_busy(),
        },
        "online": _online_state(base),
        "job": _snapshot(),
        "stopping": _STOP.is_set(),
    }
