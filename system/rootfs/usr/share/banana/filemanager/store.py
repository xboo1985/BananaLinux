#!/usr/bin/env python3
"""商店管理（BananaOS 商店应用管理）—— CananaFileManager 网页端模块。

在线目录来自 BananaLinux 仓库 zjz1012/BananaLinux 的 china-edition 分支（store/catalog.json，
https://github.com/zjz1012/BananaLinux/tree/china-edition），安装 / 更新 /
卸载与刷新目录交给 BananaOS 自带的商店管理器（/usr/share/banana/apps/store/rocknixds-store，
RNDS_STORE_PLATFORM=banana），所以校验、布局与掌机菜单里的 Store 完全一致。
安装包优先走 GitHub 镜像（gh-proxy.com → ghfast.top），不通再直连，下载期间实时汇报
进度与速度；pinned 直链应用也先下载校验，再借临时商店目录交给 CLI 安装。

页面：
  /store?root=...            商店管理页（在线商店 + 本地应用）
接口（都返回 JSON，图标 / 截图返回图片字节）：
  /api/store/list            在线目录 + 本地应用列表
  /api/store/run?action=...  刷新目录 / 安装 / 更新 / 卸载（后台任务）
  /api/store/job             当前后台任务进度
  /api/store/cancel          取消正在进行的下载 / 刷新目录
  /api/store/local_remove?dir=...  删除未收录在商店目录里的本地应用目录
  /api/store/icon?id=...     应用图标（商店缓存或在线拉取）
  /api/store/shot?id=...&i=0 应用截图
"""
import concurrent.futures
import hashlib
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("CFM_DIR") or SELF_DIR
CACHE_DIR = os.path.abspath(os.path.join(STATE_DIR, "store-cache"))
STORE_DIR = os.environ.get("CFM_STORE_DIR") or "/data/store"
DATA_ROOT = os.path.dirname(STORE_DIR.rstrip("/\\")) or "/"
APPS_DIR = os.path.join(STORE_DIR, "apps")
TILES_DIR = os.path.join(STORE_DIR, "tiles")
GAMELIST = os.path.join(TILES_DIR, "gamelist.xml")
PORTS_DIR = os.path.join(DATA_ROOT, "roms", "ports")
PORTS_GAMELIST = os.path.join(PORTS_DIR, "gamelist.xml")
STORE_DATA = os.path.join(STORE_DIR, "data")
MEDIA_DIR = os.path.join(STORE_DATA, "media")
CATALOG_CACHE = os.path.join(STORE_DATA, "catalog.json")
LATEST_CACHE = os.path.join(STORE_DATA, "latest.json")
PACKAGED_CATALOG = "/usr/share/banana/apps/store/catalog.json"
STORE_CATALOG_PAGE = "https://github.com/zjz1012/BananaLinux/tree/china-edition"
# 国区目录强定位：原始目录 + 中文汉化目录，都固定在 china-edition 分支，
# 不受系统内置商店刷新时写入 /data/store/data/catalog.json 的上游地址影响。
CN_CATALOG_URL = "https://raw.githubusercontent.com/zjz1012/BananaLinux/china-edition/store/catalog.json"
CN_CATALOG_ZH_URL = "https://raw.githubusercontent.com/zjz1012/BananaLinux/china-edition/store/catalog.zh-CN.json"
DEFAULT_CATALOG_URL = CN_CATALOG_URL
RAW_BASE = "https://raw.githubusercontent.com/zjz1012/BananaLinux/china-edition/store"
# 随应用发布的国区目录权威副本：掌机网络不通时也用它，绝不会被内置商店改写。
CN_CATALOG_LOCAL = os.path.join(SELF_DIR, "store-catalog", "catalog.json")
CN_CATALOG_ZH_LOCAL = os.path.join(SELF_DIR, "store-catalog", "catalog.zh-CN.json")
# CFM 自己的目录工作副本（含中文汉化），CLI 从这里读，独立于系统商店缓存。
CN_WORK_DIR = os.path.join(CACHE_DIR, "cn-catalog")
CN_WORK_CATALOG = os.path.join(CN_WORK_DIR, "catalog.json")
CN_WORK_LATEST = os.path.join(CN_WORK_DIR, "latest.json")
# 拉目录的镜像：掌机直连 raw.githubusercontent.com 常超时 / 被限流，
# 这些镜像实测 0.5~2s 可取到同一份国区目录（内容 sha 一致）。
CN_MIRRORS = [
    lambda u: "https://gh-proxy.com/" + u,
    lambda u: "https://cdn.jsdelivr.net/gh/zjz1012/BananaLinux@china-edition/store/"
              + u.rsplit("/", 1)[-1],
    lambda u: "https://ghfast.top/" + u,
    lambda u: "https://fastly.jsdelivr.net/gh/zjz1012/BananaLinux@china-edition/store/"
              + u.rsplit("/", 1)[-1],
    lambda u: u,
]
API_TEMPLATE = os.environ.get("CFM_STORE_API") or "https://api.github.com/repos/{repo}/releases?per_page=100"
DOWNLOAD_TEMPLATE = os.environ.get("CFM_STORE_DOWNLOAD") or "https://github.com/{repo}/releases/download/{tag}/{asset}"
DEFAULT_MIRRORS = ["https://gh-proxy.com/", "https://ghfast.top/"]
GITHUB_HOSTS = ("github.com", "api.github.com", "raw.githubusercontent.com",
                "objects.githubusercontent.com", "release-assets.githubusercontent.com", "codeload.github.com")
CLI_CANDIDATES = [
    os.environ.get("CFM_STORE_CLI", ""),
    "/usr/share/banana/apps/store/rocknixds-store",
    "/usr/bin/rocknixds-store",
]
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_STEP_RULES = [
    (r"^Looking for it$", "查找最新版本…"),
    (r"^Downloading (.+)$", "正在下载 %s…"),
    (r"^Checking it$", "校验安装包…"),
    (r"^Installing (.+)$", "正在安装 %s…"),
    (r"^Setting it up$", "运行安装后配置…"),
    (r"^Adding it to the menu$", "写入掌机菜单…"),
    (r"^Putting it back on the menu$", "恢复到掌机菜单…"),
    (r"^Taking it off the menu$", "从掌机菜单移除…"),
    (r"^Running its installer$", "运行应用自带的安装程序…"),
    (r"^Its setup script failed \((\d+)\)$", "应用的安装后脚本失败（退出码 %s）"),
]

_FAIL_RULES = [
    (r"^Store is busy with another job$", "商店正忙：另一个商店任务正在进行，请稍后再试"),
    (r"^The Store is busy with another job$", "商店正忙：另一个商店任务正在进行，请稍后再试"),
    (r"^Download failed$", "下载失败：网络不通，或 GitHub 访问受限"),
    (r"^No network$", "无法联网获取版本信息"),
    (r"^No release yet$", "这个应用还没有可下载的发布版本"),
    (r"^Download damaged$", "安装包校验失败（sha256 不匹配），可能下载不完整"),
    (r"^Package damaged$", "安装包已损坏，无法解压"),
    (r"^Package incomplete$", "安装包内容不完整"),
    (r"^Wrong version inside$", "安装包里的版本与发布版本不一致"),
    (r"^Wrong app inside$", "安装包里的应用与目录条目不一致"),
    (r"^No checksum published for it$", "发布页没有提供校验值，无法校验安装包"),
    (r"^Not enough space$", "存储卡空间不足"),
    (r"^Not made for this handheld$", "这个应用不支持当前掌机机型"),
    (r"^Needs BananaOS (.+)$", "需要 BananaOS %s 或更高版本"),
    (r"^Needs a newer BananaOS$", "需要更新的 BananaOS 系统"),
    (r"^It's running: quit it first$", "应用正在运行，请先退出它再操作"),
    (r"^Its installer failed \((\d+)\)$", "应用自带的安装程序失败（退出码 %s）"),
    (r"^Not in this BananaOS$", "当前系统里没有这个内置应用"),
    (r"^The Store doesn't remove itself.*$", "商店本体不能从这里卸载"),
]


def _q1(q, name, default=""):
    v = (q or {}).get(name)
    if isinstance(v, list):
        return v[0] if v else default
    return v if isinstance(v, str) else default


def _find_cli():
    for c in CLI_CANDIDATES:
        if c and os.path.isfile(c):
            return c
    return None


def _cli_env(extra=None):
    e = dict(os.environ)
    e["RNDS_STORE_PLATFORM"] = "banana"
    # 让 CLI 读 CFM 的国区工作副本（本地 file://），不再从被内置商店改写的
    # /data/store/data/catalog.json 读取，也不再直连 GitHub 拉目录。
    e["RNDS_STORE_CATALOG"] = _file_url(CN_WORK_CATALOG)
    e["RNDS_STORE_DATA"] = CN_WORK_DIR
    e["RNDS_STORE_RAW"] = RAW_BASE
    # 版本检查的 GitHub API 也走镜像（实测 0.8s），避开掌机直连 20s 超时 / 403 限流
    e["RNDS_STORE_API"] = os.environ.get("CFM_STORE_API") or (
        "https://gh-proxy.com/https://api.github.com/repos/{repo}/releases?per_page=100")
    e["PYTHONIOENCODING"] = "utf-8"
    e["PYTHONUNBUFFERED"] = "1"
    if extra:
        e.update(extra)
    return e


def _json(obj, code=200):
    b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return code, "application/json; charset=utf-8", b


def _img_type(b):
    if not b:
        return ""
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def _human(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u in ("B", "KB") else ("%.1f %s" % (n, u))
        n /= 1024.0
    return ""


def _step_zh(msg):
    msg = (msg or "").strip()
    for pat, rep in _STEP_RULES:
        m = re.match(pat, msg)
        if m:
            try:
                return rep % m.groups() if m.groups() else rep
            except TypeError:
                return rep
    return msg


def _fail_zh(msg):
    msg = (msg or "").strip()
    for pat, rep in _FAIL_RULES:
        m = re.match(pat, msg)
        if m:
            try:
                return rep % m.groups() if m.groups() else rep
            except TypeError:
                return rep
    return msg


def _file_url(path):
    return "file://" + urllib.parse.quote(os.path.abspath(path), safe="/")


def _valid_catalog(d):
    return isinstance(d, dict) and isinstance(d.get("apps"), list) and bool(d["apps"])


def _mirror_raw(url):
    """把直连 raw.githubusercontent.com 的绝对地址改走 gh-proxy 镜像。

    目录里少数应用（如 pixelado-party）的图标 / 截图是绝对 raw URL，掌机直连会
    fetch(timeout=30) 卡满 30s；改走镜像后 CLI 的 media_for 与 CFM 自己的图标接口
    都能秒取。相对路径不动（由 RAW_BASE 解析到国区 raw base）。
    """
    if isinstance(url, str) and url.startswith("https://raw.githubusercontent.com/"):
        return "https://gh-proxy.com/" + url
    return url


def _merge_zh(catalog, zh):
    """把中文汉化目录（按 id 索引的 summary/description）叠加到应用条目，并把绝对 raw URL 改走镜像。"""
    if not isinstance(catalog, dict):
        return catalog
    for a in catalog.get("apps", []):
        if not isinstance(a, dict):
            continue
        if isinstance(zh, dict):
            t = zh.get(a.get("id"))
            if isinstance(t, dict):
                for k in ("summary", "description", "name"):
                    if t.get(k):
                        a[k] = t[k]
        if a.get("icon"):
            a["icon"] = _mirror_raw(a["icon"])
        if isinstance(a.get("screenshots"), list):
            a["screenshots"] = [_mirror_raw(x) for x in a["screenshots"]]
        rel = a.get("release")
        if isinstance(rel, dict) and rel.get("url"):
            rel["url"] = _mirror_raw(rel["url"])
    return catalog


def _catalog_source():
    """当前目录来自哪里，给页面显示。"""
    try:
        with open(CN_WORK_CATALOG, encoding="utf-8") as f:
            d = json.load(f)
        return d.get("_source") or "国区 china-edition"
    except Exception:
        return "国区 china-edition"


def _write_cn_catalog(d, source):
    """把（已合并中文的）国区目录写到 CFM 工作副本，供 CLI 与页面共用。"""
    try:
        os.makedirs(CN_WORK_DIR, exist_ok=True)
        d = dict(d)
        d["_from"] = DEFAULT_CATALOG_URL
        d["_source"] = source
        tmp = CN_WORK_CATALOG + ".tmp-%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CN_WORK_CATALOG)
        return True
    except OSError:
        return False


def _fetch_cn_catalog(timeout=8):
    """从镜像快速拉取国区原始目录 + 中文汉化目录，合并后写工作副本。

    返回 (ok, source, error)。优先 gh-proxy / jsDelivr（掌机实测 0.5~2s），
    直连 raw 放最后兜底；两个文件互相独立，中文缺失不影响原始目录使用。
    """
    nonce = str(int(time.time()))

    def get_one(url):
        for mk in CN_MIRRORS:
            u = mk(url)
            u += ("&" if "?" in u else "?") + "cb=" + nonce
            b = _fetch(u, timeout=timeout, limit=8 << 20)
            if b:
                try:
                    d = json.loads(b.decode("utf-8", "replace"))
                    return d, u
                except Exception:
                    pass
        return None, ""

    cat, src = get_one(CN_CATALOG_URL)
    if not _valid_catalog(cat):
        return False, "", "国区目录所有下载源均不可用"
    zh, _ = get_one(CN_CATALOG_ZH_URL)
    merged = _merge_zh(cat, zh)
    merged["_zh"] = bool(zh)
    if not _write_cn_catalog(merged, src):
        return False, "", "无法写入本地目录副本"
    # 目录来自镜像时，绝对路径图标/截图走国区 raw base；镜像地址只用于拉目录 JSON。
    return True, src, ""


def _ensure_cn_catalog(background=True):
    """确保有可用的国区工作副本：优先在线拉最新，失败则用随包权威副本。"""
    ok, src, err = _fetch_cn_catalog(timeout=6 if background else 10)
    if ok:
        return True, src
    # 回退到随应用发布的权威副本
    try:
        with open(CN_CATALOG_LOCAL, encoding="utf-8") as f:
            cat = json.load(f)
        try:
            with open(CN_CATALOG_ZH_LOCAL, encoding="utf-8") as f:
                zh = json.load(f)
        except Exception:
            zh = None
        if _valid_catalog(cat):
            merged = _merge_zh(cat, zh)
            merged["_zh"] = bool(zh)
            if _write_cn_catalog(merged, "随包国区目录副本"):
                return True, "随包国区目录副本"
    except Exception:
        pass
    return False, err


def _load_catalog():
    """只读 CFM 的国区工作副本，绝不再读可能被内置商店改写成上游的地址。"""
    for p in (CN_WORK_CATALOG, CN_CATALOG_LOCAL):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            if _valid_catalog(d):
                return d
        except Exception:
            pass
    return {"apps": []}


def _fetch_release_cache(timeout=10, force=True):
    """并行预取各 repo 的 releases 到 CN_WORK_DIR/api/<repo>.json，供 CLI 读本地文件。

    CLI 的 resolve() 原本对每个 repo 串行访问 GitHub API（掌机 20s 超时 / 403 限流，
    15 个应用能拖到 80s）。这里用镜像 + 多线程并发拉好，CLI 只需读本地 JSON。
    force=True（手动刷新）时总是重新拉取，避免旧缓存把刚发布的新版本一直挡在外面；
    拉取失败则保留旧缓存供 CLI 使用。返回 (api_template, ok_count, total)。repo 名含 '/' 时编码进文件名。
    """
    api_dir = os.path.join(CN_WORK_DIR, "api")
    try:
        os.makedirs(api_dir, exist_ok=True)
    except OSError:
        return None, 0, 0
    repos = set()
    for a in _load_catalog().get("apps", []):
        rel = (a or {}).get("release") or {}
        if rel.get("github"):
            repos.add(rel["github"])
    if not repos:
        return None, 0, 0

    def one(repo):
        # CLI 用 API.format(repo=repo)，文件名须是 <repo>.json（repo 含 '/' 即子目录）
        fn = os.path.join(api_dir, repo + ".json")
        have = os.path.isfile(fn) and os.path.getsize(fn) > 64
        if have and not force:
            return True
        nonce = int(time.time())
        urls = [
            "https://gh-proxy.com/https://api.github.com/repos/%s/releases?per_page=100&cb=%d" % (repo, nonce),
            "https://api.github.com/repos/%s/releases?per_page=100" % repo,
        ]
        for u in urls:
            b = _fetch(u, timeout=timeout, limit=12 << 20)
            if b:
                try:
                    d = json.loads(b.decode("utf-8", "replace"))
                    if isinstance(d, list):
                        os.makedirs(os.path.dirname(fn), exist_ok=True)
                        tmp = fn + ".tmp-%d" % os.getpid()
                        with open(tmp, "w", encoding="utf-8") as f:
                            json.dump(d, f, ensure_ascii=False)
                        os.replace(tmp, fn)
                        return True
                except Exception:
                    pass
        return have

    ok = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for r in ex.map(one, sorted(repos)):
            if r:
                ok += 1
    return _file_url(api_dir) + "/{repo}.json", ok, len(repos)


def _catalog_map():
    return {a.get("id"): a for a in _load_catalog().get("apps", []) if isinstance(a, dict) and a.get("id")}


def _raw_url(ref):
    ref = (ref or "").strip()
    if ref.startswith("http://") or ref.startswith("https://") or ref.startswith("file://"):
        return ref
    return RAW_BASE + "/" + ref.lstrip("/")


def _fetch(url, timeout=15, limit=8 << 20):
    """拉取在线资源：优先用 curl（掌机上比 Python 的 TLS 更稳，先 IPv4 再默认），失败退回 urllib。"""
    if not url:
        return None
    if url.startswith("file://"):
        try:
            p = urllib.request.url2pathname(urllib.parse.urlparse(url).path)
            if os.path.isfile(p) and os.path.getsize(p) <= limit:
                with open(p, "rb") as f:
                    return f.read()
        except Exception:
            pass
        return None
    if not (url.startswith("http://") or url.startswith("https://")):
        return None
    for extra in (["-4"], []):
        try:
            r = subprocess.run(
                ["curl", "-fsSL", "--max-time", str(timeout), "-A", "CananaFileManager/1.0.26"] + extra + [url],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout + 6,
            )
            if r.returncode == 0 and r.stdout:
                if len(r.stdout) <= limit:
                    return r.stdout
                return None
        except Exception:
            pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CananaFileManager/1.0.12"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(limit + 1)
            return data if len(data) <= limit else None
    except Exception:
        return None


def _cache_read(path):
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= (8 << 20):
            with open(path, "rb") as f:
                return f.read()
    except OSError:
        pass
    return None


def _cache_write(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp-%d" % os.getpid()
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        pass


# ---------- 商店管理器（rocknixds-store）调用 ----------
def _cli_list():
    """跑一次 `rocknixds-store list` 并解析。返回 (apps, descs, notes, stamp, err)。"""
    cli = _find_cli()
    if not cli:
        return None, {}, {}, 0, "没有找到 BananaOS 商店管理器（rocknixds-store）"
    try:
        r = subprocess.run([sys.executable or "python3", cli, "list"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25, env=_cli_env())
    except subprocess.TimeoutExpired:
        return None, {}, {}, 0, "商店管理器响应超时"
    except Exception as e:
        return None, {}, {}, 0, "商店管理器无法运行：%s" % e
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip().splitlines()
        return None, {}, {}, 0, "商店管理器返回错误：%s" % (tail[-1] if tail else ("代码 %d" % r.returncode))
    text = (r.stdout or b"").decode("utf-8", "replace")
    apps, descs, notes, stamp = [], {}, {}, 0
    for line in text.splitlines():
        parts = line.split("\t")
        if not parts:
            continue
        k = parts[0]
        try:
            if k == "CATALOG" and len(parts) >= 3:
                stamp = int(parts[2])
            elif k == "APP" and len(parts) >= 13:
                try:
                    size = int(parts[8])
                except ValueError:
                    size = 0
                apps.append({
                    "id": parts[1], "kind": parts[2], "name": parts[3], "developer": parts[4],
                    "have": parts[5], "new": parts[6], "state": parts[7], "size": size,
                    "summary": parts[9], "accent": parts[10], "genre": parts[11], "players": parts[12],
                })
            elif k == "DESC" and len(parts) >= 3:
                descs[parts[1]] = parts[2]
            elif k == "NOTES" and len(parts) >= 3:
                notes[parts[1]] = parts[2]
        except Exception:
            continue
    return apps, descs, notes, stamp, ""


def _state_zh(a):
    st = a.get("state") or ""
    if st == "install":
        return "可安装"
    if st == "update":
        return "可更新"
    if st == "installed":
        return "已安装"
    if st == "unsupported":
        return "本机不支持"
    if st == "unavailable":
        return "暂无安装包"
    if st.startswith("needs-"):
        return "需要系统 %s" % st[6:]
    return st or "未知"


# ---------- 本地目录（/data/store/apps 与磁贴） ----------
def _read_gamelist(path=None):
    entries = []
    try:
        root = ET.parse(path or GAMELIST).getroot()
    except Exception:
        return entries
    for g in root.findall("game"):
        def gv(tag):
            e = g.find(tag)
            return (e.text or "") if e is not None else ""
        pth = gv("path")
        tile = pth[2:] if pth.startswith("./") else pth.lstrip("./")
        entries.append({"tile": tile, "name": gv("name"), "desc": gv("desc"),
                        "image": gv("image"), "developer": gv("developer")})
    return entries


def _tile_targets():
    """磁贴脚本名 -> 它启动的 /data/store/apps/<目录名>"""
    res = {}
    try:
        names = os.listdir(TILES_DIR)
    except OSError:
        return res
    for fn in names:
        if not fn.endswith(".sh"):
            continue
        try:
            with open(os.path.join(TILES_DIR, fn), encoding="utf-8", errors="replace") as f:
                txt = f.read(4096)
        except OSError:
            continue
        m = re.search(r"/data/store/apps/([A-Za-z0-9._-]+)/", txt)
        if m:
            res[fn] = m.group(1)
    return res


def _safe_tiles_path(rel):
    rel = (rel or "").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel:
        return None
    p = rel if os.path.isabs(rel) else os.path.join(TILES_DIR, rel)
    try:
        rp = os.path.realpath(p)
        root = os.path.realpath(TILES_DIR)
    except OSError:
        return None
    if rp.startswith(root + os.sep) and os.path.isfile(rp):
        return rp
    return None


def _dir_size(path):
    total = 0
    try:
        stack = [path]
        while stack:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        try:
                            if e.is_symlink():
                                continue
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                total += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass
    return total


def _extras(cat_ids):
    """本地 /data/store/apps 里不在商店目录中的目录。"""
    try:
        dirs = sorted(os.listdir(APPS_DIR))
    except OSError:
        return []
    entries = {e["tile"]: e for e in _read_gamelist()}
    tiles = _tile_targets()
    out = []
    for name in dirs:
        if name in cat_ids or name.startswith("."):
            continue
        p = os.path.join(APPS_DIR, name)
        if not os.path.isdir(p):
            continue
        tile_fn = next((fn for fn, d in tiles.items() if d == name), "")
        ent = entries.get(tile_fn, {}) if tile_fn else {}
        ver = ""
        for vf in ("VERSION", "version"):
            try:
                with open(os.path.join(p, vf), encoding="utf-8", errors="replace") as f:
                    t = f.read().strip()
                if 0 < len(t) <= 40 and "\n" not in t:
                    ver = t
                    break
            except OSError:
                pass
        size = _dir_size(p)
        try:
            mt = int(os.path.getmtime(p))
        except OSError:
            mt = 0
        out.append({
            "id": name,
            "name": ent.get("name") or name,
            "desc": ent.get("desc") or "",
            "version": ver,
            "size": size,
            "size_text": _human(size),
            "tile": tile_fn,
            "self": os.path.realpath(p) == os.path.realpath(SELF_DIR),
            "imported": name in _apps_manifest(),
            "mtime": mt,
            "icon": "/api/store/icon?id=" + urllib.parse.quote(name, safe="")
                    + "&v=" + str(mt),
        })
    return out


def _extra_image(ident):
    """未收录应用的图标：从磁贴的 gamelist 条目找图片，找不到再看 images/<dir>-icon-256.png。"""
    entries = {e["tile"]: e for e in _read_gamelist()}
    tiles = _tile_targets()
    tile_fn = next((fn for fn, d in tiles.items() if d == ident), "")
    if tile_fn and entries.get(tile_fn, {}).get("image"):
        p = _safe_tiles_path(entries[tile_fn]["image"])
        if p:
            b = _cache_read(p)
            if b and _img_type(b):
                return b
    for cand in ("%s-icon-256.png" % ident, "%s-icon.png" % ident, "%s-image.png" % ident):
        p = _safe_tiles_path(os.path.join("images", cand))
        if p:
            b = _cache_read(p)
            if b and _img_type(b):
                return b
    return None


# ---------- 本地应用 / 本地 Ports：ZIP 导入（多级目录识别 + 多级嵌套 ZIP 解压）与卸载 ----------
# 规则（与机内原有文件一致）：
#   本地应用 → /data/store/apps/<id>/ + 磁贴 /data/store/tiles/<名称>.sh + gamelist 条目 + 图标 images/<id>-icon.png
#   本地 Ports → /data/roms/ports/<名称>.sh（+ 同名文件夹 / 资源）+ 图标 /data/roms/ports/images/<名称>.png + gamelist 条目
MAX_IMPORT_ZIP = 2 << 30          # 单次上传 ZIP 上限 2 GiB
MAX_IMPORT_UNZIP = 8 << 30        # 解压后累计上限 8 GiB（防压缩炸弹）
MAX_IMPORT_FILES = 30000
MAX_NEST_DEPTH = 4
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp")
APPS_MANIFEST = os.path.join(CACHE_DIR, "imported-apps.json")
PORTS_MANIFEST = os.path.join(CACHE_DIR, "imported-ports.json")
_PORT_HELPER_RE = re.compile(r"^(install|uninstall|setup|build|make|remove|stop)[-_a-z0-9]*\.sh$", re.I)
_APP_HELPER_SH = ("start.sh", "stop.sh")


def _manifest_load(path):
    try:
        with open(path, encoding="utf-8") as f:
            j = json.load(f)
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}


def _manifest_save(path, obj):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass


def _apps_manifest():
    return _manifest_load(APPS_MANIFEST)


def _ports_manifest():
    return _manifest_load(PORTS_MANIFEST)


def _free_bytes(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except Exception:
        try:
            return shutil.disk_usage(path).free
        except Exception:
            return None


def _zip_parts(name):
    raw = (name or "").replace("\\", "/")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or raw.startswith("/") or any(p == ".." for p in parts):
        return None
    if any(p == "__MACOSX" or p.startswith("._") for p in parts):
        return None
    if any(p in (".git", "__pycache__", ".DS_Store") for p in parts):
        return None
    return parts


class _ImportBudget(object):
    def __init__(self):
        self.bytes = 0
        self.files = 0


def _copytree_merge(src, dst):
    for cur, dirs, files in os.walk(src):
        rel = os.path.relpath(cur, src)
        tdir = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(tdir, exist_ok=True)
        for fn in files:
            sp = os.path.join(cur, fn)
            dp = os.path.join(tdir, fn)
            if os.path.islink(sp):
                try:
                    if not os.path.exists(dp):
                        os.symlink(os.readlink(sp), dp)
                except OSError:
                    pass
                continue
            shutil.copy2(sp, dp)


def _extract_zip_safe(zpath, dest, budget, notes):
    """安全解压一个 ZIP 到 dest（跳过越界路径 / __MACOSX，校验总大小、文件数、剩余空间）。"""
    try:
        z = zipfile.ZipFile(zpath)
    except Exception as e:
        notes.append("跳过无法打开的压缩包 %s（%s）" % (os.path.basename(zpath), e))
        return False
    ok_any = False
    try:
        infos = z.infolist()
        need = 0
        for zi in infos:
            if zi.is_dir():
                continue
            parts = _zip_parts(zi.filename)
            if not parts:
                continue
            need += max(0, zi.file_size)
        if budget.bytes + need > MAX_IMPORT_UNZIP:
            notes.append("压缩包展开后超过上限（%s），已停止导入" % _human(MAX_IMPORT_UNZIP))
            return ok_any
        os.makedirs(dest, exist_ok=True)
        free = _free_bytes(dest)
        if free is not None and free < need + (64 << 20):
            notes.append("存储卡剩余空间不足（展开约需 %s）" % _human(need))
            return ok_any
        for zi in infos:
            parts = _zip_parts(zi.filename)
            if not parts:
                continue
            out_path = os.path.join(dest, *parts)
            rp = os.path.realpath(out_path)
            rd = os.path.realpath(dest)
            if not (rp == rd or rp.startswith(rd + os.sep)):
                continue
            try:
                if zi.is_dir():
                    os.makedirs(out_path, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                raw_mode = (zi.external_attr >> 16) & 0o170000
                if raw_mode == 0o120000:
                    # 符号链接：仅允许指向包内已解出的相对路径，转成真实拷贝
                    try:
                        target = z.read(zi).decode("utf-8", "replace").strip().replace("\\", "/")
                    except Exception:
                        continue
                    if not target or target.startswith("/") or ".." in target.split("/"):
                        continue
                    src_link = os.path.normpath(os.path.join(os.path.dirname(out_path), target))
                    if not (src_link == rd or src_link.startswith(rd + os.sep)):
                        continue
                    if os.path.isdir(src_link):
                        _copytree_merge(src_link, out_path)
                    elif os.path.isfile(src_link):
                        shutil.copy2(src_link, out_path)
                    continue
                if budget.files >= MAX_IMPORT_FILES:
                    notes.append("压缩包文件数量超过上限（%d 个），已停止解压" % MAX_IMPORT_FILES)
                    return ok_any
                if budget.bytes + zi.file_size > MAX_IMPORT_UNZIP:
                    notes.append("压缩包展开后超过上限（%s），已停止解压" % _human(MAX_IMPORT_UNZIP))
                    return ok_any
                with z.open(zi) as src, open(out_path, "wb") as dst:
                    while True:
                        b = src.read(256 * 1024)
                        if not b:
                            break
                        dst.write(b)
                        budget.bytes += len(b)
                budget.files += 1
                ok_any = True
                perm = (zi.external_attr >> 16) & 0o777
                if perm & 0o111:
                    try:
                        os.chmod(out_path, 0o755)
                    except OSError:
                        pass
            except Exception as e:
                notes.append("解压 %s 失败：%s" % ("/".join(parts), e))
    finally:
        try:
            z.close()
        except Exception:
            pass
    return ok_any


def _expand_nested_zips(root, budget, notes):
    """把解压目录里的内层 ZIP 逐个解到旁边的同名目录（最多 MAX_NEST_DEPTH 层，支持「压缩包套压缩包」）。"""
    for _round in range(MAX_NEST_DEPTH):
        found = []
        for cur, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in ("__MACOSX", ".git", "__pycache__"))
            for fn in sorted(files):
                if fn.lower().endswith(".zip") and not fn.startswith("."):
                    found.append(os.path.join(cur, fn))
        if not found:
            break
        did = False
        for zp in found:
            if not os.path.isfile(zp):
                continue
            if not zipfile.is_zipfile(zp):
                continue
            base = zp[:-4]
            dest = base + "__zip"
            i = 2
            while os.path.exists(dest):
                dest = "%s__zip%d" % (base, i)
                i += 1
            os.makedirs(dest, exist_ok=True)
            if _extract_zip_safe(zp, dest, budget, notes):
                try:
                    os.remove(zp)
                except OSError:
                    pass
                did = True
            else:
                shutil.rmtree(dest, ignore_errors=True)
        if not did:
            break


def _ver_tuple(v):
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(x) for x in nums[:4]) if nums else ()


def _clean_pkg_name(name):
    n = os.path.basename(str(name or "").replace("\\", "/").rstrip("/"))
    if n.lower().endswith(".zip"):
        n = n[:-4]
    n = re.sub(r"__zip\d*$", "", n, flags=re.I)
    n = re.sub(r"[-_ .]+v?\d+(?:\.\d+)+.*$", "", n, flags=re.I)
    n = re.sub(r"[-_ .]+(?:aarch64|arm64|x86_64|amd64|rootdir|win64|linux).*$", "", n, flags=re.I)
    n = n.strip(" -_.")
    return n or "app"


def _safe_display(name, fallback="app"):
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(name or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:60] or fallback


def _safe_tile_stem(name):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", str(name or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:48] or "app"


def _app_id_of(name):
    s = re.sub(r"[^a-z0-9._-]+", "-", str(name or "").lower()).strip("-._")
    s = s[:40].strip("-._")
    if not s or not re.match(r"^[a-z0-9]", s):
        s = "app" + (("-" + s) if s else "")
    return s


def _xml_save(root, path):
    try:
        mode = os.stat(path).st_mode & 0o7777
    except OSError:
        mode = None
    try:
        ET.indent(root, space="\t")
    except Exception:
        pass
    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    data = b"<?xml version='1.0' encoding='utf-8'?>\n" + body + b"\n"
    tmp = path + ".cfm-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def _gamelist_upsert(path, entry, fields):
    """在 gamelist.xml 里新增 / 更新一条 <game>（按 ./<entry> 匹配）；目录或文件不存在则新建。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pv = "./" + entry
    try:
        tree = ET.parse(path)
        root = tree.getroot()
    except Exception:
        root = ET.Element("gameList")
    for g in list(root.findall("game")):
        pe = g.find("path")
        pth = (pe.text or "") if pe is not None else ""
        if pth in (pv, entry):
            root.remove(g)
    g = ET.SubElement(root, "game")
    ET.SubElement(g, "path").text = pv
    for k, v in fields:
        if v:
            ET.SubElement(g, k).text = str(v)
    _xml_save(root, path)


def _gamelist_remove(path, entry):
    """从 gamelist.xml 删除 ./<entry> 并返回它引用的 image 字段；文件不存在或没这条返回 None。"""
    pv = "./" + entry
    try:
        tree = ET.parse(path)
        root = tree.getroot()
    except Exception:
        return None
    found = False
    img = ""
    for g in list(root.findall("game")):
        pe = g.find("path")
        pth = (pe.text or "") if pe is not None else ""
        if pth in (pv, entry):
            ie = g.find("image")
            if ie is not None and ie.text:
                img = ie.text
            root.remove(g)
            found = True
    if not found:
        return None
    try:
        _xml_save(root, path)
    except Exception:
        return None
    return img


def _safe_under(rel, base):
    rel = (rel or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None
    p = os.path.join(base, rel)
    try:
        rp = os.path.realpath(p)
        rb = os.path.realpath(base)
        if (rp == rb or rp.startswith(rb + os.sep)) and os.path.isfile(rp):
            return rp
    except OSError:
        pass
    return None


# ---- 本地应用：识别与安装 ----
def _looks_like_version_file(p):
    try:
        if not os.path.isfile(p) or os.path.getsize(p) > 4096:
            return False
        with open(p, encoding="utf-8", errors="replace") as f:
            t = f.read().strip()
        return bool(t) and len(t) <= 40 and "\n" not in t
    except OSError:
        return False


def _read_app_json(d):
    p = os.path.join(d, "app.json")
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            j = json.load(f)
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}


def _app_candidate_reason(d):
    if _read_app_json(d):
        return "app.json"
    for vf in ("VERSION", "version", "version.txt"):
        if _looks_like_version_file(os.path.join(d, vf)):
            return vf
    try:
        names = os.listdir(d)
    except OSError:
        return ""
    for n in names:
        if n.lower().endswith(".sh") and not n.startswith(".") and os.path.isfile(os.path.join(d, n)):
            return "sh"
    return ""


def _find_app_candidates(root):
    cands = []

    def walk(d, depth):
        if depth > 6:
            return
        if _app_candidate_reason(d):
            cands.append(d)
            return
        try:
            subs = sorted(os.listdir(d))
        except OSError:
            return
        for n in subs:
            if n.startswith(".") or n in ("__MACOSX", "__pycache__"):
                continue
            p = os.path.join(d, n)
            if os.path.isdir(p) and not os.path.islink(p):
                walk(p, depth + 1)

    walk(root, 0)
    return cands


def _find_app_icon(d, aj):
    cands = []
    menu = aj.get("menu") if isinstance(aj.get("menu"), dict) else {}
    med = menu.get("media") if isinstance(menu.get("media"), dict) else {}
    for k in ("image", "box"):
        if med.get(k):
            cands.append(str(med[k]))
    for rel in ("images/icon-256.png", "images/icon.png", "assets/icon-256.png", "assets/icon.png",
                "icon-256.png", "icon.png", "images/icon-256.jpg", "icon.jpg", "icon.webp",
                "images/icon.webp", "media/box/icon.png"):
        cands.append(rel)
    scan_dirs = []
    for sub in ("", "images", "assets", "media", "media/box"):
        sd = os.path.join(d, sub) if sub else d
        if os.path.isdir(sd):
            scan_dirs.append(sd)
    for sd in scan_dirs:
        try:
            ns = sorted(os.listdir(sd))
        except OSError:
            continue
        base = os.path.basename(sd).lower()
        for n in ns:
            p = os.path.join(sd, n)
            if not os.path.isfile(p):
                continue
            low = n.lower()
            if not low.endswith(IMG_EXTS):
                continue
            if base in ("images", "assets") or "icon" in low:
                cands.append(os.path.relpath(p, d).replace(os.sep, "/"))
    seen = set()
    for rel in cands:
        r = str(rel).replace("\\", "/").strip()
        if not r or r in seen or ".." in r.split("/") or r.startswith("/"):
            continue
        seen.add(r)
        p = os.path.join(d, r)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "rb") as f:
                head = f.read(16)
            if _img_type(head):
                return p, r
        except OSError:
            continue
    return "", ""


def _find_app_launch(d, name, ident, aj):
    pkg = aj.get("package") if isinstance(aj.get("package"), dict) else {}
    menu = aj.get("menu") if isinstance(aj.get("menu"), dict) else {}
    for cand in (menu.get("launch"), pkg.get("launch"), "launch.sh", "start.sh"):
        if isinstance(cand, str) and cand:
            r = cand.replace("\\", "/").lstrip("./")
            if ".." not in r.split("/"):
                p = os.path.join(d, *r.split("/"))
                if os.path.isfile(p):
                    return r
    try:
        shs = sorted(n for n in os.listdir(d)
                     if n.lower().endswith(".sh") and not n.startswith(".") and os.path.isfile(os.path.join(d, n)))
    except OSError:
        shs = []
    lowered = {n.lower(): n for n in shs}
    for key in (_safe_tile_stem(name).lower() + ".sh", ident + ".sh"):
        if key in lowered:
            return lowered[key]
    real = [n for n in shs if n.lower() not in _APP_HELPER_SH]
    if real:
        return real[0]
    if shs:
        return shs[0]
    return ""


def _read_version_of(d):
    for vf in ("VERSION", "version", "version.txt"):
        try:
            with open(os.path.join(d, vf), encoding="utf-8", errors="replace") as f:
                t = f.read().strip()
            if t:
                return t.splitlines()[0].strip()[:40]
        except OSError:
            continue
    return ""


def _chmod_scripts(root):
    for cur, dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(cur, fn)
            if os.path.islink(p):
                continue
            low = fn.lower()
            try:
                if low.endswith(".sh"):
                    os.chmod(p, 0o755)
                    continue
                with open(p, "rb") as f:
                    head = f.read(4)
                if head[:2] in (b"#!",) or head == b"\x7fELF":
                    os.chmod(p, 0o755)
            except OSError:
                continue


def _install_local_app(cand_dir, hint_name, notes):
    """把识别到的应用目录安装为本地应用：/data/store/apps/<id>/ + 磁贴 + gamelist + 图标。"""
    aj = _read_app_json(cand_dir)
    disp = _safe_display(aj.get("name") or _clean_pkg_name(hint_name or os.path.basename(cand_dir)))
    ident = _app_id_of(disp)
    if not ID_RE.match(ident):
        return {"ok": False, "kind": "app", "name": disp, "id": ident, "error": "应用名无法生成合法目录名"}
    launch = _find_app_launch(cand_dir, disp, ident, aj)
    if not launch:
        return {"ok": False, "kind": "app", "name": disp, "id": ident,
                "error": "没有找到启动脚本（需要 launch.sh / <名称>.sh 等）"}
    version = _read_version_of(cand_dir) or str(aj.get("version") or "").strip()
    target = os.path.join(APPS_DIR, ident)
    is_self = os.path.realpath(target) == os.path.realpath(SELF_DIR)
    if is_self:
        cur_ver = _read_version_of(SELF_DIR)
        if not cur_ver:
            try:
                with open(os.path.join(SELF_DIR, "CananaFileManager.py"), encoding="utf-8", errors="replace") as f:
                    m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', f.read(4096))
                cur_ver = m.group(1) if m else ""
            except OSError:
                cur_ver = ""
        if cur_ver and version and _ver_tuple(version) < _ver_tuple(cur_ver):
            return {"ok": False, "kind": "app", "name": disp, "id": ident, "version": version,
                    "error": "这是当前管理器自身：包内版本 %s 低于正在运行的 %s，不能降级覆盖" % (version, cur_ver)}
    existed = os.path.isdir(target)
    try:
        os.makedirs(APPS_DIR, exist_ok=True)
        _copytree_merge(cand_dir, target)
        _chmod_scripts(target)
    except Exception as e:
        return {"ok": False, "kind": "app", "name": disp, "id": ident, "error": "写入应用目录失败：%s" % e}

    # 磁贴脚本：与机内既有磁贴同为「一行 exec '<应用目录>/<启动脚本>' "$@"」
    os.makedirs(TILES_DIR, exist_ok=True)
    tile_stem = _safe_tile_stem(disp)
    tile_fn = tile_stem + ".sh"
    owners = _tile_targets()
    if tile_fn in owners and owners.get(tile_fn) not in (ident, None):
        tile_stem = _safe_tile_stem(disp + " " + ident)
        tile_fn = tile_stem + ".sh"
    launch_path = "/data/store/apps/%s/%s" % (ident, launch.lstrip("/"))
    try:
        with open(os.path.join(TILES_DIR, tile_fn), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n# %s，本地应用（由 CananaFileManager 导入）\nexec '%s' \"$@\"\n" % (
                disp.replace("\n", " "), launch_path.replace("'", "'\\''")))
        os.chmod(os.path.join(TILES_DIR, tile_fn), 0o755)
    except OSError as e:
        return {"ok": False, "kind": "app", "name": disp, "id": ident, "error": "写入磁贴脚本失败：%s" % e}

    # 图标：拷到 /data/store/tiles/images/<id>-icon.<ext>，与商店安装的命名规则一致
    icon_rel = ""
    icon_src, _rel = _find_app_icon(cand_dir, aj)
    if icon_src:
        ext_ = os.path.splitext(icon_src)[1].lower() or ".png"
        img_dir = os.path.join(TILES_DIR, "images")
        try:
            os.makedirs(img_dir, exist_ok=True)
            icon_name = "%s-icon%s" % (ident, ext_)
            shutil.copyfile(icon_src, os.path.join(img_dir, icon_name))
            icon_rel = "./images/" + icon_name
        except OSError:
            icon_rel = ""

    fields = [
        ("name", disp),
        ("desc", str(aj.get("summary") or aj.get("description") or "")[:2000]),
        ("image", icon_rel),
        ("developer", str(aj.get("developer") or "")),
        ("genre", str(aj.get("genre") or "")),
    ]
    try:
        _gamelist_upsert(GAMELIST, tile_fn, fields)
    except Exception as e:
        notes.append("写入菜单条目失败（%s）：%s" % (disp, e))

    man = _apps_manifest()
    man[ident] = {"name": disp, "tile": tile_fn, "launch": launch, "version": version,
                  "icon": icon_rel, "imported_at": int(time.time()), "source": "zip"}
    _manifest_save(APPS_MANIFEST, man)
    return {"ok": True, "kind": "app", "name": disp, "id": ident, "version": version,
            "tile": tile_fn, "action": "updated" if existed else "installed"}


def _install_apps_from_tree(root, hint_name, notes):
    items = []
    cands = _find_app_candidates(root)
    if not cands:
        return items
    for d in cands:
        rel = os.path.relpath(d, root)
        hint = hint_name if rel in (".", "") else os.path.basename(d)
        try:
            r = _install_local_app(d, hint, notes)
        except Exception as e:
            r = {"ok": False, "kind": "app", "name": os.path.basename(d), "error": str(e)}
        items.append(r)
    return items


# ---- 本地 Ports：识别、安装、图标、列表与卸载 ----
def _port_protect_reason(stem):
    low = (stem or "").lower()
    if low == "portmaster":
        return "PortMaster 是商店组件与运行库，请在「在线商店」里管理"
    if _PORT_HELPER_RE.match((stem or "") + ".sh") or low.endswith("-install") or low.endswith("_install"):
        return "这是安装 / 卸载脚本，不当作 Ports 游戏卸载"
    return ""


def _port_img_in_dir(d, stem):
    try:
        ns = sorted(os.listdir(d))
    except OSError:
        return ""
    sl = stem.lower()
    cand = []
    for n in ns:
        p = os.path.join(d, n)
        if not os.path.isfile(p):
            continue
        st_, ext_ = os.path.splitext(n)
        if st_.lower() == sl and ext_.lower() in IMG_EXTS:
            cand.append(p)
    if not cand:
        return ""
    cand.sort(key=lambda x: (0 if x.lower().endswith(".png") else 1, x))
    return cand[0]


def _port_icon_path(stem):
    """按机内约定找 Ports 图标：roms/ports/images/<名称>.png 优先，其次根目录 / 同名文件夹 / media / gamelist。"""
    if not stem or "/" in stem or "\\" in stem or stem.startswith("."):
        return ""
    for d in (os.path.join(PORTS_DIR, "images"), PORTS_DIR,
              os.path.join(PORTS_DIR, "media", "box"), os.path.join(PORTS_DIR, "media"),
              os.path.join(PORTS_DIR, stem)):
        if os.path.isdir(d):
            hit = _port_img_in_dir(d, stem)
            if hit:
                return hit
    sd = os.path.join(PORTS_DIR, stem)
    if os.path.isdir(sd):
        for nm in ("icon.png", "icon.jpg", "icon.webp", "box.png", "box.jpg", "cover.png", "logo.png"):
            p = os.path.join(sd, nm)
            if os.path.isfile(p):
                return p
        try:
            for cur, dirs, files in os.walk(sd):
                if os.path.relpath(cur, sd).count(os.sep) >= 1:
                    dirs[:] = []
                for fn in sorted(files):
                    if "icon" in fn.lower() and fn.lower().endswith(IMG_EXTS):
                        return os.path.join(cur, fn)
        except OSError:
            pass
    for e in _read_gamelist(PORTS_GAMELIST):
        if e.get("tile") == stem + ".sh" and e.get("image"):
            p = _safe_under(e["image"], PORTS_DIR)
            if p:
                return p
    return ""


def _ensure_port_icon(stem):
    """导入后保证图标在 /data/roms/ports/images/<名称>.<ext>，掌机 Ports 栏据此显示图标。"""
    hit = _port_icon_path(stem)
    if not hit:
        return ""
    images = os.path.join(PORTS_DIR, "images")
    try:
        if os.path.dirname(os.path.realpath(hit)) == os.path.realpath(images):
            return os.path.basename(hit)
        ext_ = os.path.splitext(hit)[1].lower() or ".png"
        os.makedirs(images, exist_ok=True)
        dest = os.path.join(images, stem + ext_)
        if os.path.realpath(hit) != os.path.realpath(dest):
            shutil.copyfile(hit, dest)
        return os.path.basename(dest)
    except OSError:
        return os.path.basename(hit)


def _port_find_units(root):
    """在解压目录里找 Ports 单元：
    mode=folder  → 单个 port 文件夹（如 Game/Game.sh），拷到 roms/ports/Game/ 并生成 roms/ports/Game.sh 启动器
    mode=overlay → ports 根（如 roms/ports/ 或平铺的 Game.sh + Game/ + images/），内容直接合并进 roms/ports
    """
    units = []

    def sh_stems(d):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return []
        out = []
        for n in names:
            if n.startswith(".") or not n.lower().endswith(".sh"):
                continue
            if not os.path.isfile(os.path.join(d, n)):
                continue
            if _PORT_HELPER_RE.match(n):
                continue
            out.append(n[:-3])
        return out

    def walk(d, depth):
        if depth > 8:
            return
        stems = sh_stems(d)
        if stems:
            # 这一层就是 Ports 根（例如 包名/Ports/Balatro for RGDSplus.sh + BalatroDual/）：
            # 同级子文件夹（如 BalatroDual/ 里的 launch.sh、installer/ 等）是 Ports 的负载文件，
            # 不再往里递归寻找启动脚本，避免把 launch.sh / dual_touch.sh 等误识别成新 Ports。
            base = os.path.basename(d)
            if len(stems) == 1 and base.lower() == stems[0].lower():
                units.append({"mode": "folder", "dir": d, "stem": stems[0], "base": base})
            else:
                units.append({"mode": "overlay", "dir": d, "stems": stems})
            return
        try:
            subs = sorted(os.listdir(d))
        except OSError:
            return
        for n in subs:
            if n.startswith("."):
                continue
            p = os.path.join(d, n)
            if os.path.isdir(p) and not os.path.islink(p):
                walk(p, depth + 1)

    walk(root, 0)
    return units


def _install_ports_from_tree(root, notes):
    items = []
    units = _port_find_units(root)
    if not units:
        return items
    man = _ports_manifest()
    for u in units:
        if u["mode"] == "folder":
            stem = u["stem"]
            base = u["base"]
            src = u["dir"]
            try:
                os.makedirs(PORTS_DIR, exist_ok=True)
                dst_dir = os.path.join(PORTS_DIR, base)
                overwritten = os.path.exists(dst_dir) or os.path.exists(os.path.join(PORTS_DIR, stem + ".sh"))
                _copytree_merge(src, dst_dir)
                _chmod_scripts(dst_dir)
                # 根启动器：cd 进同名文件夹再执行里面的 <stem>.sh（Ports 栏只列 roms/ports/*.sh）
                launcher = os.path.join(PORTS_DIR, stem + ".sh")
                inner = None
                try:
                    for fn in sorted(os.listdir(dst_dir)):
                        if fn.lower() == (stem + ".sh").lower() and os.path.isfile(os.path.join(dst_dir, fn)):
                            inner = fn
                            break
                except OSError:
                    inner = None
                with open(launcher, "w", encoding="utf-8") as f:
                    f.write("#!/bin/sh\n# %s（由 CananaFileManager 导入的本地 Ports）\n"
                            "cd \"$(dirname \"$0\")/%s\" || exit 1\nexec ./%s \"$@\"\n" % (
                                stem.replace("\n", " "), base.replace('"', ""), inner or (stem + ".sh")))
                os.chmod(launcher, 0o755)
            except Exception as e:
                items.append({"ok": False, "kind": "ports", "stem": stem, "name": stem, "error": "写入失败：%s" % e})
                continue
            # 文件夹旁边并排的 <名称>.png（PortMaster 常见布局：Game/ 与 Game.png 同级）也收集为图标
            try:
                parent = os.path.dirname(src)
                for fn in sorted(os.listdir(parent)):
                    fp = os.path.join(parent, fn)
                    if not os.path.isfile(fp):
                        continue
                    st_, ext_ = os.path.splitext(fn)
                    if st_.lower() in (stem.lower(), base.lower()) and ext_.lower() in IMG_EXTS:
                        img_dir = os.path.join(PORTS_DIR, "images")
                        os.makedirs(img_dir, exist_ok=True)
                        dest = os.path.join(img_dir, stem + ext_.lower())
                        if not os.path.exists(dest):
                            shutil.copyfile(fp, dest)
                        break
            except OSError:
                pass
            icon_file = _ensure_port_icon(stem)
            ent = None
            for e in _read_gamelist(PORTS_GAMELIST):
                if e.get("tile") == stem + ".sh":
                    ent = e
                    break
            fields = [("name", (ent or {}).get("name") or stem)]
            if (ent or {}).get("desc"):
                fields.append(("desc", ent["desc"]))
            if icon_file:
                fields.append(("image", "./images/" + icon_file))
            try:
                _gamelist_upsert(PORTS_GAMELIST, stem + ".sh", fields)
            except Exception as e:
                notes.append("写入 Ports 菜单条目失败（%s）：%s" % (stem, e))
            files = [stem + ".sh", base + "/"]
            if icon_file:
                files.append("images/" + icon_file)
            old = man.get(stem) or {}
            prev_files = old.get("files") or []
            man[stem] = {"name": (ent or {}).get("name") or stem, "imported_at": int(time.time()),
                         "files": sorted(set(prev_files) | set(files))}
            items.append({"ok": True, "kind": "ports", "stem": stem, "name": man[stem]["name"],
                          "action": "updated" if overwritten else "installed", "icon": bool(icon_file)})
            continue

        # overlay：把该目录的内容按原结构合并进 /data/roms/ports
        src = u["dir"]
        stems = u["stems"]
        try:
            os.makedirs(PORTS_DIR, exist_ok=True)
            before = set(os.listdir(PORTS_DIR))
            _copytree_merge(src, PORTS_DIR)
            _chmod_scripts(PORTS_DIR)
            after = set(os.listdir(PORTS_DIR))
            new_top = sorted(after - before)
        except Exception as e:
            for stem in stems:
                items.append({"ok": False, "kind": "ports", "stem": stem, "name": stem, "error": "写入失败：%s" % e})
            continue
        # overlay 顶层的新条目：单 port 时全部归它；多 port 时按名称归属
        def owned_by(stem, top):
            tl = top.rstrip("/").lower()
            sl = stem.lower()
            if tl == sl or tl == sl + ".sh" or tl.startswith(sl + ".") or tl.startswith(sl + "-") or tl.startswith(sl + "_"):
                return True
            return False
        for stem in stems:
            overwritten = (stem + ".sh") in before
            icon_file = _ensure_port_icon(stem)
            ent = None
            for e in _read_gamelist(PORTS_GAMELIST):
                if e.get("tile") == stem + ".sh":
                    ent = e
                    break
            fields = [("name", (ent or {}).get("name") or stem)]
            if (ent or {}).get("desc"):
                fields.append(("desc", ent["desc"]))
            if icon_file:
                fields.append(("image", "./images/" + icon_file))
            try:
                _gamelist_upsert(PORTS_GAMELIST, stem + ".sh", fields)
            except Exception as e:
                notes.append("写入 Ports 菜单条目失败（%s）：%s" % (stem, e))
            if len(stems) == 1:
                mine = [t if os.path.isdir(os.path.join(PORTS_DIR, t)) else t for t in new_top]
            else:
                mine = [t for t in new_top if owned_by(stem, t)]
            for rel in (stem + ".sh",):
                if rel not in mine:
                    mine.append(rel)
            if icon_file:
                rel = "images/" + icon_file
                if rel not in mine:
                    mine.append(rel)
            old = man.get(stem) or {}
            prev = old.get("files") or []
            man[stem] = {"name": (ent or {}).get("name") or stem, "imported_at": int(time.time()),
                         "files": sorted(set(prev) | set(mine))}
            items.append({"ok": True, "kind": "ports", "stem": stem, "name": man[stem]["name"],
                          "action": "updated" if overwritten else "installed", "icon": bool(icon_file)})
    _manifest_save(PORTS_MANIFEST, man)
    return items


def _ports_list():
    """本地 Ports 列表：/data/roms/ports 下每个 .sh 启动器即一个 Ports 入口。"""
    try:
        names = sorted(os.listdir(PORTS_DIR))
    except OSError:
        return []
    gl = {e["tile"]: e for e in _read_gamelist(PORTS_GAMELIST)}
    man = _ports_manifest()
    out = []
    for fn in names:
        if fn.startswith(".") or not fn.lower().endswith(".sh"):
            continue
        p = os.path.join(PORTS_DIR, fn)
        if not os.path.isfile(p):
            continue
        stem = fn[:-3]
        ent = gl.get(fn, {})
        meta = man.get(stem) or {}
        try:
            stt = os.stat(p)
            mt = int(stt.st_mtime)
            size = stt.st_size
        except OSError:
            mt, size = 0, 0
        d = os.path.join(PORTS_DIR, stem)
        if os.path.isdir(d):
            size += _dir_size(d)
        prot = _port_protect_reason(stem)
        ico = _port_icon_path(stem)
        out.append({
            "stem": stem,
            "name": ent.get("name") or meta.get("name") or stem,
            "desc": ent.get("desc") or "",
            "size": size, "size_text": _human(size),
            "mtime": mt,
            "protected": prot,
            "imported": stem in man,
            "has_icon": bool(ico),
            "icon": ("/api/store/port_icon?name=" + urllib.parse.quote(stem, safe="")
                     + "&v=" + str(mt)) if ico else "",
        })
    return out


def _port_remove(q):
    stem = _q1(q, "name").strip()
    if not stem or "/" in stem or "\\" in stem or stem.startswith(".") or ".." in stem:
        return _json({"ok": False, "error": "Ports 名称无效"}, 400)
    prot = _port_protect_reason(stem)
    if prot:
        return _json({"ok": False, "error": prot}, 403)
    man = _ports_manifest()
    meta = man.get(stem) or {}
    launcher = os.path.join(PORTS_DIR, stem + ".sh")
    if not os.path.isfile(launcher) and not meta:
        return _json({"ok": False, "error": "这个 Ports 游戏不存在"}, 404)
    base_rp = os.path.realpath(PORTS_DIR)
    removed = []
    errors = []

    def inside(p):
        rp = os.path.realpath(p)
        return rp == base_rp or rp.startswith(base_rp + os.sep) or os.path.dirname(rp) == base_rp

    def rm_file(p):
        try:
            rp = os.path.realpath(p)
            if not rp.startswith(base_rp + os.sep):
                return
            if os.path.isfile(rp) or os.path.islink(rp):
                os.remove(rp)
                removed.append(os.path.relpath(rp, base_rp).replace(os.sep, "/"))
        except OSError as e:
            errors.append(str(e))

    def rm_entry(rel):
        rel = str(rel or "").replace("\\", "/").strip("/")
        if not rel or ".." in rel.split("/"):
            return
        p = os.path.join(PORTS_DIR, *rel.split("/"))
        rp = os.path.realpath(p)
        if not rp.startswith(base_rp + os.sep):
            return
        try:
            if os.path.isdir(rp) and not os.path.islink(rp):
                shutil.rmtree(rp)
                removed.append(rel.rstrip("/") + "/")
            elif os.path.exists(rp):
                os.remove(rp)
                removed.append(rel)
        except OSError as e:
            errors.append(str(e))

    # 1) 清单里记录的本次导入写入的条目（支持含空格 / 特殊文件夹名，卸载无残留）
    for rel in (meta.get("files") or []):
        rm_entry(rel)
    # 2) 通用约定：启动器、同名文件夹、各处图标
    rm_entry(stem + ".sh")
    rm_entry(stem + "/")
    for d in (os.path.join(PORTS_DIR, "images"), PORTS_DIR,
              os.path.join(PORTS_DIR, "media", "box"), os.path.join(PORTS_DIR, "media")):
        hit = _port_img_in_dir(d, stem)
        if hit:
            rm_file(hit)
    # 3) gamelist 条目（并清掉不再被引用的图片）
    gl_img = _gamelist_remove(PORTS_GAMELIST, stem + ".sh")
    still_used = set()
    for e in _read_gamelist(PORTS_GAMELIST):
        if e.get("image"):
            sp = _safe_under(e["image"], PORTS_DIR)
            if sp:
                still_used.add(os.path.realpath(sp))
    for img in ([gl_img] if gl_img else []):
        sp = _safe_under(img, PORTS_DIR) if img else None
        if sp and os.path.realpath(sp) not in still_used:
            rm_file(sp)

    if meta:
        man.pop(stem, None)
        _manifest_save(PORTS_MANIFEST, man)
    if errors and not removed:
        return _json({"ok": False, "error": "删除失败：%s" % errors[0]}, 500)
    return _json({"ok": True, "removed": stem, "files": removed})


def _port_icon(q):
    stem = _q1(q, "name").strip()
    if not stem or "/" in stem or "\\" in stem or stem.startswith(".") or ".." in stem:
        return 404, "image/png", b""
    p = _port_icon_path(stem)
    if not p:
        return 404, "image/png", b""
    try:
        if os.path.getsize(p) > (8 << 20):
            return 404, "image/png", b""
        with open(p, "rb") as f:
            b = f.read()
    except OSError:
        return 404, "image/png", b""
    t = _img_type(b)
    if not t:
        return 404, "image/png", b""
    return 200, t, b


# ---- 导入入口：上传 ZIP → 解压（含多级嵌套 ZIP）→ 识别 → 安装 ----
def import_upload(kind, name, zip_path):
    """导入浏览器上传的压缩包：kind=app 导入本地应用，kind=ports 导入本地 Ports。"""
    if kind not in ("app", "ports"):
        return {"ok": False, "error": "未知的导入类型"}
    if not zip_path or not os.path.isfile(zip_path):
        return {"ok": False, "error": "上传内容为空"}
    if not zipfile.is_zipfile(zip_path):
        return {"ok": False, "error": "不是有效的 ZIP 压缩包"}
    os.makedirs(CACHE_DIR, exist_ok=True)
    work = os.path.join(CACHE_DIR, "import", "%d-%d" % (os.getpid(), int(time.time() * 1000)))
    raw = os.path.join(work, "raw")
    os.makedirs(raw, exist_ok=True)
    notes = []
    budget = _ImportBudget()
    try:
        if not _extract_zip_safe(zip_path, raw, budget, notes):
            if notes and any("空间不足" in n or "上限" in n for n in notes):
                return {"ok": False, "error": notes[-1]}
            return {"ok": False, "error": "压缩包无法解压，或里面没有任何文件"}
        _expand_nested_zips(raw, budget, notes)
        if kind == "app":
            items = _install_apps_from_tree(raw, name or "", notes)
            what = "本地应用"
        else:
            items = _install_ports_from_tree(raw, notes)
            what = "Ports 游戏"
        if not items:
            hint = ("压缩包里没有找到可导入的本地应用（需要含启动脚本 .sh，或 VERSION / app.json 的应用目录；支持多级目录与嵌套 ZIP）"
                    if kind == "app" else
                    "压缩包里没有找到可导入的 Ports 游戏（需要 .sh 启动脚本，例如 Game.sh + Game/ 或 roms/ports/ 结构；支持多级目录与嵌套 ZIP）")
            return {"ok": False, "error": hint, "notes": notes}
        ok_n = sum(1 for x in items if x.get("ok"))
        fail_n = len(items) - ok_n
        return {"ok": ok_n > 0, "kind": kind, "items": items, "imported": ok_n, "failed": fail_n,
                "notes": notes,
                "error": ("" if ok_n else (items[0].get("error") if items else "导入失败"))}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------- 后台任务（安装 / 更新 / 卸载 / 刷新） ----------
_JOB_LOCK = threading.Lock()
_JOB = {
    "id": 0, "action": "", "app": "", "name": "", "state": "idle",
    "stage": "", "cancel_requested": False,
    "steps": [], "result": "", "error": "", "t0": 0.0, "t1": 0.0,
    "dl": {"active": False, "done": 0, "total": 0, "pct": 0, "speed": 0, "source": "", "phase": ""},
}
_JOB_CANCEL = None      # 当前任务的取消事件（_job_worker 轮询它）
_JOB_THREAD = None      # 当前任务线程，取消接口等它收尾
_JOB_PROCS = []         # 当前任务启动的子进程（curl / 商店 CLI），取消时结束整组


def _job_snapshot():
    with _JOB_LOCK:
        j = dict(_JOB)
        j["steps"] = [dict(s) for s in _JOB["steps"]]
        j["dl"] = dict(_JOB["dl"])
        t_end = j["t1"] or time.time()
        j["elapsed"] = round(max(0.0, t_end - j["t0"]), 1) if j["t0"] else 0.0
        return j


_JOB_ACTIONS = {
    "refresh": "刷新商店目录",
    "install": "安装应用",
    "update": "更新应用",
    "remove": "卸载应用",
}


def _start_job(action, ident, name, cmd):
    global _JOB_ID, _JOB_CANCEL, _JOB_THREAD
    with _JOB_LOCK:
        if _JOB["state"] == "running":
            return False, "已有商店任务正在进行，请等它结束"
        _JOB_ID = _JOB.get("id", 0) + 1
        evt = threading.Event()
        _JOB.update({
            "id": _JOB_ID, "action": action, "app": ident, "name": name, "state": "running",
            "stage": "refresh" if action == "refresh" else "prepare",
            "cancel_requested": False,
            "steps": [], "result": "", "error": "", "t0": time.time(), "t1": 0.0,
            "dl": {"active": False, "done": 0, "total": 0, "pct": 0, "speed": 0, "source": "", "phase": ""},
        })
        _JOB_CANCEL = evt
        _JOB_PROCS[:] = []
        th = threading.Thread(target=_job_worker, args=(action, cmd, ident, evt), daemon=True)
        _JOB_THREAD = th
        th.start()
    return True, ""


def _snapshot_latest():
    """刷新前记下 latest.json 里各应用已知的最新版本，刷新后用来补回 GitHub 连不上时丢掉的条目。"""
    try:
        with open(LATEST_CACHE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {}
    apps = d.get("apps") if isinstance(d, dict) else None
    return dict(apps) if isinstance(apps, dict) else {}


def _restore_latest(old_apps):
    """把刷新前已知、刷新后消失的版本条目补回 latest.json；返回补回的条数。"""
    if not old_apps:
        return 0
    try:
        with open(LATEST_CACHE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return 0
    apps = d.get("apps") if isinstance(d, dict) else None
    if not isinstance(apps, dict):
        return 0
    added = 0
    for k, v in old_apps.items():
        if k not in apps and isinstance(v, dict) and v.get("version"):
            apps[k] = v
            added += 1
    if not added:
        return 0
    tmp = LATEST_CACHE + ".cfm-tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, LATEST_CACHE)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return 0
    return added


def _job_add_step(kind, text):
    with _JOB_LOCK:
        _JOB["steps"].append({"kind": kind, "text": text})


def _job_set_stage(stage):
    with _JOB_LOCK:
        _JOB["stage"] = stage


def _job_enter_stage(stage, cancel_evt=None):
    """切换阶段；取消与进入安装阶段在同一把锁下判定，避免点了取消却刚好开始安装。"""
    with _JOB_LOCK:
        if cancel_evt is not None and cancel_evt.is_set():
            return False
        _JOB["stage"] = stage
        return True


def _proc_register(proc):
    with _JOB_LOCK:
        _JOB_PROCS.append(proc)


def _proc_unregister(proc):
    with _JOB_LOCK:
        try:
            _JOB_PROCS.remove(proc)
        except ValueError:
            pass


def _stop_proc(proc, hard=False):
    """结束下载 / 商店 CLI 及其子进程（两者都在 POSIX 下用新会话启动，按进程组杀）。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)
        elif hard:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


def _job_finish(state, result="", error=""):
    with _JOB_LOCK:
        _JOB["state"] = state
        _JOB["result"] = result
        _JOB["error"] = error
        _JOB["t1"] = time.time()
        _JOB["dl"]["active"] = False
        if state in ("fail", "canceled") and _JOB["dl"].get("phase") == "download":
            _JOB["dl"]["phase"] = state
        if state != "running":
            _JOB["cancel_requested"] = False


def _cancel_job():
    """取消正在下载 / 刷新目录的任务；下载完进入安装阶段后不打断，免得装到一半。"""
    with _JOB_LOCK:
        state = _JOB["state"]
        stage = _JOB.get("stage") or ""
        evt = _JOB_CANCEL
        procs = [p for p in _JOB_PROCS if p.poll() is None]
        if state == "running" and stage in ("download", "refresh"):
            _JOB["cancel_requested"] = True
            _JOB["steps"].append({"kind": "info", "text": "正在取消…"})
            ok, err = True, ""
        else:
            ok, err = False, ""
    if state != "running":
        return _json({"ok": False, "error": "没有正在进行的商店任务", "job": _job_snapshot()}, 409)
    if not ok:
        if stage == "prepare":
            err = "正在查找版本，请稍候再试"
        else:
            err = "安装包已下载完，正在安装 / 写入菜单，请等它完成"
        return _json({"ok": False, "error": err, "job": _job_snapshot()}, 409)
    if evt is not None:
        evt.set()
    for p in procs:
        _stop_proc(p)
    th = _JOB_THREAD
    if th is not None and th is not threading.current_thread():
        th.join(1.2)
        if th.is_alive():
            with _JOB_LOCK:
                procs = [p for p in _JOB_PROCS if p.poll() is None]
            for p in procs:
                _stop_proc(p, hard=True)
            th.join(1.0)
    return _json({"ok": True, "job": _job_snapshot()})


# ---------- 下载：镜像优先、直连兜底，带进度与速度 ----------
def _vkey(v):
    return [int(x) for x in re.findall(r"\d+", v or "")]


def _newer(a, b):
    return _vkey(a) > _vkey(b)


def _mirror_prefixes():
    raw = os.environ.get("CFM_STORE_MIRRORS")
    items = DEFAULT_MIRRORS if raw is None else [x.strip() for x in raw.split(",") if x.strip()]
    out = []
    for p in items:
        p = p if p.endswith("/") else p + "/"
        host = urllib.parse.urlparse(p).hostname or p
        out.append((host, p))
    return out


def _mirrors_for(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host not in GITHUB_HOSTS and os.environ.get("CFM_STORE_MIRRORS") is None:
        return []
    return _mirror_prefixes()


def _fetch_releases(repo):
    """GitHub releases 列表：先走镜像 API，不通再直连；返回 (list, 来源标签) 或 (None, '')。"""
    api = API_TEMPLATE.format(repo=repo)
    cands = [("镜像 " + host, prefix + api) for host, prefix in _mirrors_for(api)] + [("直连", api)]
    for label, url in cands:
        body = _fetch(url, timeout=20, limit=4 << 20)
        if not body:
            continue
        try:
            lst = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(lst, list) and lst:
            return lst, label
    return None, ""


def _resolve_release(app):
    """按商店 CLI 的规则找出最新 release（GitHub 发布型应用）；找不到或非此类应用返回 None。"""
    rel = app.get("release") or {}
    if rel.get("url"):
        return None
    repo, prefix, asset_t = rel.get("github"), rel.get("tag_prefix"), rel.get("asset")
    if not (repo and prefix and asset_t):
        return None
    lst, _label = _fetch_releases(repo)
    if not lst:
        return None
    best = None
    for r in lst:
        t = r.get("tag_name") or ""
        if r.get("draft") or not t.startswith(prefix):
            continue
        v = t[len(prefix):]
        if not re.match(r"^[0-9]+(\.[0-9]+)*$", v):
            continue
        if best and not _newer(v, best["version"]):
            continue
        name = asset_t.format(version=v)
        size, sha = 0, ""
        for a in r.get("assets") or []:
            if a.get("name") == name:
                try:
                    size = int(a.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                dg = str(a.get("digest") or "")
                if re.match(r"^sha256:[0-9a-fA-F]{64}$", dg):
                    sha = dg[7:].lower()
        best = {"version": v, "tag": t, "asset": name, "size": size, "sha256": sha,
                "url": DOWNLOAD_TEMPLATE.format(repo=repo, tag=t, asset=name)}
    return best


def _file_url(path):
    p = os.path.abspath(path).replace(os.sep, "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file://" + urllib.parse.quote(p, safe="/:~")


def _pinned_release(app):
    """pinned 直链应用（release.url + version + sha256）：返回与 _resolve_release 相同结构的下载信息。"""
    rel = app.get("release") or {}
    url, ver = rel.get("url"), rel.get("version")
    sha = (rel.get("sha256") or "").lower()
    if not (url and ver and sha):
        return None
    url = url if re.match(r"^[a-z]+://", url) else _raw_url(url)
    name = os.path.basename(urllib.parse.urlparse(url).path) or ("pkg-" + str(ver))
    try:
        size = int(rel.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {"version": str(ver), "tag": str(ver), "asset": name, "size": size,
            "sha256": sha, "url": url, "pinned": True}


def _write_pinned_catalog(ident, pkg_url, dest_dir):
    """为 pinned 应用准备一份临时商店目录：把它的下载地址换成已下好的本地文件，CLI 用 RNDS_STORE_DATA 读取。"""
    cat = _load_catalog()
    apps = []
    hit = False
    for a in cat.get("apps", []):
        if not isinstance(a, dict):
            continue
        b = json.loads(json.dumps(a))
        if b.get("id") == ident:
            rel = b.get("release") if isinstance(b.get("release"), dict) else {}
            rel["url"] = pkg_url
            b["release"] = rel
            hit = True
        apps.append(b)
    if not hit:
        return False
    out = dict(cat)
    out["apps"] = apps
    out.pop("_from", None)
    try:
        shutil.rmtree(dest_dir, ignore_errors=True)
        os.makedirs(dest_dir)
        with open(os.path.join(dest_dir, "catalog.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        src_media = os.path.join(STORE_DATA, "media")
        if os.path.isdir(src_media):
            try:
                os.symlink(src_media, os.path.join(dest_dir, "media"))
            except OSError:
                pass
        return True
    except OSError:
        return False


def _download_candidates(url):
    cands = [("镜像 " + host, prefix + url) for host, prefix in _mirrors_for(url)]
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    label = "直连 GitHub" if host in GITHUB_HOSTS else "直连"
    cands.append((label, url))
    return cands


def _dl_set(**kw):
    with _JOB_LOCK:
        _JOB["dl"].update(kw)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _curl_download(url, dest, total, source, timeout=1800, cancel_evt=None):
    """用 curl 下载到 dest（.part 中转），期间持续更新任务进度与速度。返回 (ok, 字节数或错误信息)。"""
    tmp = dest + ".part"
    try:
        os.remove(tmp)
    except OSError:
        pass
    cmd = ["curl", "-fSL", "--connect-timeout", "6", "--speed-time", "25", "--speed-limit", "2048",
           "--max-time", str(timeout), "-A", "CananaFileManager/1.0.12", "-o", tmp, url]
    kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "posix":
        kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kw)
    except OSError as e:
        return False, str(e)
    _proc_register(proc)
    canceled = False
    t0 = time.time()
    last_t, last_sz, speed, last_emit = t0, 0, 0.0, 0.0
    try:
        while proc.poll() is None:
            if cancel_evt is not None and cancel_evt.is_set():
                canceled = True
                _stop_proc(proc)
                break
            time.sleep(0.25)
            try:
                sz = os.path.getsize(tmp)
            except OSError:
                sz = 0
            now = time.time()
            if now - last_t >= 0.6:
                sp = max(0.0, (sz - last_sz) / (now - last_t))
                speed = sp if speed <= 0 else speed * 0.6 + sp * 0.4
                last_t, last_sz = now, sz
            if now - last_emit >= 0.4:
                last_emit = now
                pct = min(100.0, sz * 100.0 / total) if total > 0 else 0.0
                _dl_set(active=True, done=sz, total=total or 0, pct=pct, speed=speed, source=source, phase="download")
            if now - t0 > timeout + 30:
                proc.kill()
                break
        rc = proc.wait()
    finally:
        _proc_unregister(proc)
    if canceled or (cancel_evt is not None and cancel_evt.is_set()):
        try:
            proc.kill()
        except OSError:
            pass
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, "canceled"
    if rc != 0:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, "curl 退出码 %d" % rc
    try:
        sz = os.path.getsize(tmp)
    except OSError:
        sz = 0
    if sz <= 0:
        return False, "下载文件为空"
    os.replace(tmp, dest)
    return True, sz


def _stage_package(ident, rel, cancel_evt=None):
    """把安装包下载到本地：镜像优先，失败换下一个，最后走直连；校验大小与 GitHub 公布的 sha256。"""
    work = os.path.join(STORE_DATA, ".cfm-dl-" + ident)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    pkg = os.path.join(work, "pkg")
    total = int(rel.get("size") or 0)
    errs = []
    _job_set_stage("download")
    for label, url in _download_candidates(rel["url"]):
        if cancel_evt is not None and cancel_evt.is_set():
            _dl_set(active=False, speed=0)
            return {"ok": False, "canceled": True, "errs": errs, "work": work}
        _dl_set(active=True, done=0, total=total, pct=0, speed=0, source=label, phase="download")
        ok, res = _curl_download(url, pkg, total, label, cancel_evt=cancel_evt)
        if not ok:
            if res == "canceled" or (cancel_evt is not None and cancel_evt.is_set()):
                _dl_set(active=False, speed=0)
                return {"ok": False, "canceled": True, "errs": errs, "work": work}
            errs.append("%s（%s）" % (label, res))
            continue
        size = res
        if total > 0 and size != total:
            errs.append("%s（大小不符 %s/%s）" % (label, _human(size), _human(total)))
            continue
        sha = _sha256_file(pkg)
        want = (rel.get("sha256") or "").lower()
        if want and sha != want:
            errs.append("%s（校验不一致）" % label)
            continue
        if cancel_evt is not None and cancel_evt.is_set():
            _dl_set(active=False, speed=0)
            return {"ok": False, "canceled": True, "errs": errs, "work": work}
        api_file = os.path.join(work, "releases.json")
        lst = [{
            "tag_name": rel["tag"], "name": rel["tag"], "draft": False, "prerelease": False, "body": "",
            "assets": [{"name": rel["asset"], "size": size, "digest": "sha256:" + sha}],
        }]
        try:
            with open(api_file, "w", encoding="utf-8") as f:
                json.dump(lst, f, ensure_ascii=False)
        except OSError as e:
            return {"ok": False, "errs": errs + ["写入临时文件失败：%s" % e], "work": work}
        return {"ok": True, "pkg": pkg, "api": api_file, "work": work, "size": size,
                "total": total or size, "sha": sha, "source": label, "errs": errs}
    return {"ok": False, "errs": errs, "work": work}


class _PkgWatcher(threading.Thread):
    """CLI 自己下载时（pinned 直链 / 兜底）：盯着 .work-<id>/pkg 的增长，换算进度与速度。"""

    def __init__(self, ident, total):
        super().__init__(daemon=True)
        self.app_id = ident
        self.total = int(total or 0)
        self.stop_evt = threading.Event()

    def run(self):
        p = os.path.join(STORE_DATA, ".work-" + self.app_id, "pkg")
        last_t, last_sz, speed = time.time(), 0, 0.0
        while not self.stop_evt.wait(0.35):
            try:
                sz = os.path.getsize(p)
            except OSError:
                sz = 0
            now = time.time()
            if sz <= 0:
                continue
            if now - last_t >= 0.6:
                sp = max(0.0, (sz - last_sz) / (now - last_t))
                speed = sp if speed <= 0 else speed * 0.6 + sp * 0.4
                last_t, last_sz = now, sz
            pct = min(100.0, sz * 100.0 / self.total) if self.total > 0 else 0.0
            _dl_set(active=True, done=sz, total=self.total, pct=pct, speed=speed, source="直连下载", phase="download")

    def stop(self):
        self.stop_evt.set()


def _job_worker(action, cmd, ident="", cancel_evt=None):
    try:
        _job_worker_main(action, cmd, ident, cancel_evt)
    except Exception as e:
        if ident:
            shutil.rmtree(os.path.join(STORE_DATA, ".cfm-dl-" + ident), ignore_errors=True)
            shutil.rmtree(os.path.join(STORE_DATA, ".cfm-cli-" + ident), ignore_errors=True)
            shutil.rmtree(os.path.join(STORE_DATA, ".work-" + ident), ignore_errors=True)
        if _job_snapshot().get("state") == "running":
            if cancel_evt is not None and cancel_evt.is_set():
                _job_finish("canceled", result="已取消任务")
            else:
                _job_finish("fail", error="商店任务执行出错：%s" % e)


def _job_worker_main(action, cmd, ident="", cancel_evt=None):
    saw_done = False
    done_val = ""
    fail_msg = ""
    saw_ok = False
    saw_offline = False
    err = ""
    old_latest = {}
    extra_env = None
    pre_downloaded = False
    work_dir = ""
    cli_data = ""
    watcher = None
    dl_t0 = 0.0
    if action == "refresh":
        old_latest = _snapshot_latest()
        _job_add_step("info", "正在从国区 china-edition 拉取商店目录（镜像加速）…")
        ok_cat, cat_src = _ensure_cn_catalog(background=False)
        if ok_cat:
            _job_add_step("info", "国区目录已就绪（%s，含中文汉化）" % cat_src)
        else:
            _job_add_step("warn", "在线目录暂不可用，已使用随包国区目录副本")
        _job_add_step("info", "正在检查各应用最新版本（并行加速）…")
        api_tpl, rel_ok, rel_total = _fetch_release_cache(timeout=8)
        if api_tpl and rel_ok:
            extra_env = {"RNDS_STORE_API": api_tpl}
            _job_add_step("info", "已缓存 %d/%d 个仓库的版本信息，本地快速比对" % (rel_ok, rel_total))
        else:
            _job_add_step("warn", "部分仓库版本信息不可用，保留原有缓存")
    elif action in ("install", "update") and ident:
        app = _catalog_map().get(ident) or {}
        have, expect = "", 0
        try:
            rows, _d, _n, _s, _e = _cli_list()
            row = next((a for a in (rows or []) if a.get("id") == ident), None)
            if row:
                have, expect = row.get("have") or "", int(row.get("size") or 0)
        except Exception:
            pass
        rel = None
        pinned = False
        if app:
            rel = _resolve_release(app)
            if rel is None:
                rel = _pinned_release(app)
                pinned = bool(rel)
        if rel and not (have and not _newer(rel["version"], have)):
            _job_add_step("info", "正在下载 %s（%s）…" % (rel["version"], _human(rel.get("size") or 0) or "大小未知"))
            dl_t0 = time.time()
            st = _stage_package(ident, rel, cancel_evt)
            work_dir = st.get("work") or ""
            if not st.get("ok"):
                if st.get("canceled") or (cancel_evt is not None and cancel_evt.is_set()):
                    shutil.rmtree(work_dir, ignore_errors=True)
                    _job_finish("canceled", result="已取消下载")
                    return
                detail = "；".join((st.get("errs") or [])[-2:])
                _job_finish("fail", error="下载失败：镜像都不可用，直连 GitHub 也没成功" + ("（%s）" % detail if detail else ""))
                shutil.rmtree(work_dir, ignore_errors=True)
                return
            if cancel_evt is not None and cancel_evt.is_set():
                shutil.rmtree(work_dir, ignore_errors=True)
                _job_finish("canceled", result="已取消下载")
                return
            pre_downloaded = True
            if pinned:
                cli_data = os.path.join(STORE_DATA, ".cfm-cli-" + ident)
                if cancel_evt is not None and cancel_evt.is_set():
                    shutil.rmtree(work_dir, ignore_errors=True)
                    _job_finish("canceled", result="已取消下载")
                    return
                if not _write_pinned_catalog(ident, _file_url(st["pkg"]), cli_data):
                    _job_finish("fail", error="下载失败：无法准备本地安装包")
                    shutil.rmtree(work_dir, ignore_errors=True)
                    shutil.rmtree(cli_data, ignore_errors=True)
                    return
                extra_env = {"RNDS_STORE_DATA": cli_data}
            else:
                extra_env = {"RNDS_STORE_API": _file_url(st["api"]), "RNDS_STORE_DOWNLOAD": _file_url(st["pkg"])}
            tried = st.get("errs") or []
            secs = max(0.1, time.time() - dl_t0)
            avg = st["size"] / secs
            _dl_set(active=False, done=st["size"], total=st["total"], pct=100.0, speed=0,
                    source=st["source"], phase="done")
            _job_add_step("info", "已通过%s下载 %s（%s，平均 %s）" % (
                st["source"], rel["version"], _human(st["size"]), _human(avg) + ("/s" if avg >= 1 else "")))
            if tried:
                _job_add_step("info", "前面的下载源不可用：" + "；".join(tried))
        else:
            # pinned 直链 / 内置应用 / 版本已是最新：交给商店 CLI 处理；若它在下载，盯住包文件显示进度
            if action in ("install", "update") and ident:
                watcher = _PkgWatcher(ident, expect)
                watcher.start()
    if cancel_evt is not None and cancel_evt.is_set():
        if watcher is not None:
            watcher.stop()
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        if cli_data:
            shutil.rmtree(cli_data, ignore_errors=True)
        _dl_set(active=False, speed=0)
        _job_finish("canceled", result="已取消刷新" if action == "refresh" else "已取消下载")
        return
    stage = "refresh" if action == "refresh" else ("download" if watcher is not None else "apply")
    if not _job_enter_stage(stage, cancel_evt):
        if watcher is not None:
            watcher.stop()
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        if cli_data:
            shutil.rmtree(cli_data, ignore_errors=True)
        _dl_set(active=False, speed=0)
        _job_finish("canceled", result="已取消刷新" if action == "refresh" else "已取消下载")
        return
    proc = None
    try:
        popen_kw = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, env=_cli_env(extra_env))
        if os.name == "posix":
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kw)
        _proc_register(proc)
        if cancel_evt is not None and cancel_evt.is_set():
            _stop_proc(proc)
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if line.startswith("STEP "):
                step_msg = line[5:]
                if pre_downloaded and step_msg.startswith("Downloading "):
                    continue
                _job_add_step("step", _step_zh(step_msg))
            elif line == "DONE" or line.startswith("DONE "):
                saw_done = True
                done_val = line[5:].strip()
            elif line.startswith("FAIL "):
                fail_msg = line[5:].strip()
            elif line == "OK":
                saw_ok = True
            elif line == "OFFLINE":
                saw_offline = True
        rc = proc.wait()
    except Exception as e:
        err = str(e)
        rc = -1
    finally:
        if proc is not None:
            _proc_unregister(proc)
        if watcher is not None:
            watcher.stop()
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        if cli_data:
            shutil.rmtree(cli_data, ignore_errors=True)

    if cancel_evt is not None and cancel_evt.is_set() and not saw_done and not saw_ok:
        if ident:
            shutil.rmtree(os.path.join(STORE_DATA, ".work-" + ident), ignore_errors=True)
        _dl_set(active=False, speed=0)
        _job_finish("canceled", result=("已取消刷新" if action == "refresh"
                                         else ("已取消下载" if action in ("install", "update") else "已取消任务")))
        return

    if action == "refresh":
        if saw_ok and rc == 0:
            kept = _restore_latest(old_latest)
            if kept:
                _job_add_step("info", "已保留 %d 个应用的本地缓存版本（这次没能连上 GitHub 检查它们）" % kept)
            _job_finish("done", "商店目录已刷新")
        elif saw_offline:
            _job_finish("fail", error="无法连接商店目录（网络离线或 GitHub 访问超时），已保留本地缓存")
        elif fail_msg:
            _job_finish("fail", error=_fail_zh(fail_msg))
        else:
            _job_finish("fail", error=err or "刷新失败（退出码 %s）" % rc)
        return

    if watcher is not None:
        with _JOB_LOCK:
            d = _JOB["dl"]
            if d.get("phase") == "download" and d.get("done", 0) > 0:
                d.update({"active": False, "phase": "done", "pct": 100.0 if not d.get("total") or d["done"] >= d["total"] else d.get("pct", 0), "speed": 0})

    if saw_done:
        if action == "remove":
            _job_finish("done", "已卸载")
        elif action == "update":
            _job_finish("done", "已更新到 %s" % done_val)
        else:
            _job_finish("done", "已安装 %s" % done_val)
        return
    if fail_msg:
        _job_finish("fail", error=_fail_zh(fail_msg))
        return
    _job_finish("fail", error=err or ("商店管理器没有返回结果（退出码 %s）" % rc))


def _run(q):
    action = _q1(q, "action")
    ident = _q1(q, "id").strip()
    cli = _find_cli()
    if not cli:
        return _json({"ok": False, "error": "没有找到 BananaOS 商店管理器（rocknixds-store）"}, 400)
    cmap = _catalog_map()
    if action == "refresh":
        cmd = [sys.executable or "python3", cli, "refresh"]
        ask = _JOB_ACTIONS["refresh"]
        ok, err = _start_job("refresh", "", "", cmd)
        if not ok:
            return _json({"ok": False, "error": err}, 409)
        return _json({"ok": True, "job": _job_snapshot()})
    if action not in ("install", "update", "remove"):
        return _json({"ok": False, "error": "未知操作"}, 400)
    if not ID_RE.match(ident):
        return _json({"ok": False, "error": "应用 ID 无效"}, 400)
    if cmap and ident not in cmap:
        return _json({"ok": False, "error": "商店目录里没有这个应用"}, 404)
    if action == "remove":
        cmd = [sys.executable or "python3", cli, "remove", ident]
    else:
        cmd = [sys.executable or "python3", cli, "install", ident]
    c = cmap.get(ident, {})
    name = c.get("name") or ident
    ok, err = _start_job(action, ident, name, cmd)
    if not ok:
        return _json({"ok": False, "error": err}, 409)
    return _json({"ok": True, "job": _job_snapshot()})


# ---------- 删除未收录在商店目录里的本地目录 ----------
def _save_gamelist(root):
    try:
        st = os.stat(GAMELIST)
        mode = st.st_mode & 0o7777
    except OSError:
        mode = None
    try:
        ET.indent(root, space="\t")
    except Exception:
        pass
    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    data = b"<?xml version='1.0' encoding='utf-8'?>\n" + body + b"\n"
    tmp = GAMELIST + ".cfm-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, GAMELIST)


def _local_remove(q):
    d = _q1(q, "dir").strip()
    if not ID_RE.match(d):
        return _json({"ok": False, "error": "目录名无效"}, 400)
    cmap = _catalog_map()
    if d in cmap:
        return _json({"ok": False, "error": "这是商店目录里的应用，请用「卸载」交给商店管理器处理"}, 400)
    target = os.path.join(APPS_DIR, d)
    if not os.path.isdir(target) or os.path.islink(target):
        return _json({"ok": False, "error": "目录不存在"}, 404)
    rp = os.path.realpath(target)
    if os.path.dirname(rp) != os.path.realpath(APPS_DIR):
        return _json({"ok": False, "error": "目录不在商店应用目录内"}, 400)
    if rp == os.path.realpath(SELF_DIR):
        return _json({"ok": False, "error": "不能卸载正在运行的 CananaFileManager 自身"}, 403)

    removed_tiles = set()
    try:
        for fn in os.listdir(TILES_DIR):
            if not fn.endswith(".sh"):
                continue
            p = os.path.join(TILES_DIR, fn)
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    txt = f.read()
            except OSError:
                continue
            if re.search(r"/data/store/apps/" + re.escape(d) + r"(?:/|\b)", txt):
                removed_tiles.add(fn)
                try:
                    os.remove(p)
                except OSError:
                    pass
    except OSError:
        pass

    removed_imgs = []
    if removed_tiles and os.path.isfile(GAMELIST):
        try:
            tree = ET.parse(GAMELIST)
            root = tree.getroot()
            remaining_imgs = set()
            for g in list(root.findall("game")):
                pe = g.find("path")
                pth = (pe.text or "") if pe is not None else ""
                tile = pth[2:] if pth.startswith("./") else pth.lstrip("./")
                ie = g.find("image")
                img = (ie.text or "") if ie is not None else ""
                if tile in removed_tiles:
                    if img:
                        removed_imgs.append(img)
                    root.remove(g)
                elif img:
                    sp = _safe_tiles_path(img)
                    if sp:
                        remaining_imgs.add(os.path.realpath(sp))
            _save_gamelist(root)
            for img in removed_imgs:
                sp = _safe_tiles_path(img)
                if sp and os.path.realpath(sp) not in remaining_imgs:
                    try:
                        os.remove(sp)
                    except OSError:
                        pass
        except Exception:
            pass

    try:
        shutil.rmtree(target)
    except OSError as e:
        return _json({"ok": False, "error": "删除失败：%s" % e}, 500)
    man = _apps_manifest()
    if d in man:
        man.pop(d, None)
        _manifest_save(APPS_MANIFEST, man)
    return _json({"ok": True, "removed": d, "tiles": sorted(removed_tiles)})


# ---------- 图标 / 截图 ----------
def _icon(q):
    ident = _q1(q, "id").strip()
    if not ID_RE.match(ident):
        return 404, "image/png", b""
    cands = [
        os.path.join(MEDIA_DIR, ident, "icon.png"),
        os.path.join(CACHE_DIR, "icons", ident),
    ]
    for p in cands:
        b = _cache_read(p)
        if b:
            t = _img_type(b)
            if t:
                return 200, t, b
    c = _catalog_map().get(ident)
    if c:
        ref = c.get("icon") or ""
        if ref:
            b = _fetch(_raw_url(ref), timeout=12, limit=4 << 20)
            if b and _img_type(b):
                _cache_write(cands[1], b)
                return 200, _img_type(b), b
        return 404, "image/png", b""
    b = _extra_image(ident)
    if b:
        return 200, _img_type(b) or "image/png", b
    return 404, "image/png", b""


def _shot(q):
    ident = _q1(q, "id").strip()
    if not ID_RE.match(ident):
        return 404, "image/png", b""
    c = _catalog_map().get(ident) or {}
    shots = c.get("screenshots") or []
    try:
        idx = int(_q1(q, "i", "0"))
    except ValueError:
        idx = 0
    if idx < 0 or idx >= len(shots):
        return 404, "image/png", b""
    cache_path = os.path.join(CACHE_DIR, "shots", "%s_%d" % (ident, idx))
    b = _cache_read(cache_path)
    if b and _img_type(b):
        return 200, _img_type(b), b
    b = _fetch(_raw_url(shots[idx]), timeout=20, limit=6 << 20)
    if b and _img_type(b):
        _cache_write(cache_path, b)
        return 200, _img_type(b), b
    return 404, "image/png", b""


# ---------- 列表 ----------
def api_list():
    cli = _find_cli()
    cmap = _catalog_map()
    apps, descs, notes, stamp, err = _cli_list()
    out_apps = []
    if apps is not None:
        for a in apps:
            c = cmap.get(a["id"], {})
            req = c.get("requires") or {}
            size = a.get("size") or 0
            out_apps.append({
                "id": a["id"], "name": a["name"], "kind": a.get("kind", "app"),
                "developer": a.get("developer", ""), "genre": a.get("genre", ""),
                "players": a.get("players", ""),
                "have": a.get("have", ""), "new": a.get("new", ""),
                "state": a.get("state", ""), "state_zh": _state_zh(a),
                "size": size, "size_text": _human(size),
                "summary": a.get("summary", ""), "desc": descs.get(a["id"], c.get("description", "")),
                "notes": notes.get(a["id"], ""), "accent": a.get("accent", ""),
                "builtin": bool(c.get("builtin")),
                "devices": c.get("devices") or [],
                "requires_os": req.get("bananaos", ""),
                "shots": len(c.get("screenshots") or []),
                "icon": "/api/store/icon?id=" + urllib.parse.quote(a["id"], safe="")
                        + "&v=" + urllib.parse.quote(a.get("have") or a.get("new") or "", safe=""),
            })
    extras = _extras(set(cmap.keys()) | {a["id"] for a in (apps or [])})
    ports = _ports_list()
    inst = sum(1 for a in out_apps if a["have"])
    upd = sum(1 for a in out_apps if a["state"] == "update")
    res = {
        "ok": True, "cli": bool(cli), "cli_error": err, "catalog_time": stamp,
        "apps": out_apps, "extras": extras, "ports": ports,
        "counts": {"online": len(out_apps), "installed": inst, "updates": upd, "extras": len(extras),
                   "ports": len(ports)},
        "job": _job_snapshot(),
    }
    if not cli:
        res["cli_error"] = err or "没有找到 BananaOS 商店管理器（rocknixds-store）"
    return _json(res)


def api(path, q):
    """返回 (code, content_type, body) 或 None。"""
    try:
        if path.startswith("/api/store/"):
            # 按需准备国区工作副本（只读本地，毫秒级）；刷新按钮会再走在线镜像更新
            if not os.path.isfile(CN_WORK_CATALOG):
                _ensure_cn_catalog(background=True)
        if path == "/api/store/list":
            return api_list()
        if path == "/api/store/icon":
            return _icon(q)
        if path == "/api/store/shot":
            return _shot(q)
        if path == "/api/store/run":
            return _run(q)
        if path == "/api/store/job":
            return _json({"ok": True, "job": _job_snapshot()})
        if path == "/api/store/cancel":
            return _cancel_job()
        if path == "/api/store/local_remove":
            return _local_remove(q)
        if path == "/api/store/port_icon":
            return _port_icon(q)
        if path == "/api/store/port_remove":
            return _port_remove(q)
    except Exception as e:
        return _json({"ok": False, "error": str(e)}, 500)
    return None


# ---------- 页面 ----------
STORE_TPL = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>商店管理 · 香蕉全能管理器</title>
<script>try{if(localStorage.getItem('bfm_theme')==='1')document.documentElement.className='dark'}catch(e){}</script>
<style>
*{box-sizing:border-box}
:root{--bg:#f5f6f8;--card:#fff;--line:#e3e8ef;--text:#222;--muted:#7a8fa6;--head:#1b1f24;--accent:#3a7bd5;--accent2:#2f6ac0;
 --soft:#eef3f9;--softline:#dbe5f0;--chiptext:#33516e;--btnb:#ccd2da;--btnh:#eef5fd;--btnc:#1a4d80;
 --ok:#1d5c34;--okbg:#e9f7ee;--okline:#bfe3cd;--warn:#7a5312;--warnbg:#fff4e0;--warnline:#f3d9a4;
 --bad:#8c2b2b;--badbg:#fdecec;--badline:#f2c5c5;--need:#1a4d80;--needbg:#e8f1ff;--needline:#b9d4f5;
 --mutec:#5b6b7b;--mutebg:#f1f4f8;--muteline:#e0e7ef;--shadow:0 1px 3px #0000000d;--mask:#0008}
html.dark{--bg:#11161c;--card:#1a212a;--line:#2c3642;--text:#dfe6ee;--muted:#8b9aab;--head:#0e1218;--accent:#3a7bd5;--accent2:#2f6ac0;
 --soft:#223041;--softline:#2f4256;--chiptext:#a9c4df;--btnb:#33404e;--btnh:#2b3746;--btnc:#dfe6ee;
 --ok:#8fe0a8;--okbg:#17331f;--okline:#255238;--warn:#f0d08a;--warnbg:#3a2f14;--warnline:#5c4a1f;
 --bad:#f0a3a3;--badbg:#3a1d1d;--badline:#5c2d2d;--need:#9ec8f5;--needbg:#1b2f47;--needline:#2d4d70;
 --mutec:#8b9aab;--mutebg:#232c37;--muteline:#33404e;--shadow:none;--mask:#000a}
body{margin:0;font:14px -apple-system,system-ui,"Segoe UI",sans-serif;background:var(--bg);color:var(--text)}
header{background:var(--head);color:#fff;padding:10px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header h1{font-size:16px;margin:0 12px 0 0}
header .sp{flex:1}
.root{color:#9fb4c9;text-decoration:none;padding:5px 10px;border-radius:5px}
.root:hover{color:#fff}
.root.active,.libtag{background:var(--accent);color:#fff;padding:5px 10px;border-radius:5px}
.wk{background:#2b333c;color:#cfe0f2;border:1px solid #3d4a58;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;text-decoration:none;font-family:inherit}
.wk:hover{background:#36404c}
header .wk.on{background:#1f6f3f;border-color:#2e8b52;color:#eafaf0}
header .wk.onwarn{background:#6b5010;border-color:#8a6a15;color:#ffe9b0}
main{max-width:1180px;margin:16px auto;padding:0 14px 44px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:13px 15px;margin:12px 0;box-shadow:var(--shadow)}
.hero{display:flex;gap:14px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap}
.hero h2{font-size:16px;margin:0 0 6px;color:var(--need)}
.hint{color:var(--muted);font-size:12px;line-height:1.65}
.chips{display:flex;gap:7px;flex-wrap:wrap;margin-top:9px}
.chip{background:var(--soft);border:1px solid var(--softline);color:var(--chiptext);border-radius:999px;padding:3px 10px;font-size:12px;white-space:nowrap}
.chip b{font-weight:600}
.chip.ok{background:var(--okbg);border-color:var(--okline);color:var(--ok)}
.chip.warn{background:var(--warnbg);border-color:var(--warnline);color:var(--warn)}
.chip.bad{background:var(--badbg);border-color:var(--badline);color:var(--bad)}
.btn{padding:8px 12px;border:1px solid var(--btnb);border-radius:8px;background:var(--card);color:var(--btnc);cursor:pointer;font-size:13px;font-family:inherit;line-height:1.2}
.btn:hover{background:var(--btnh);border-color:#a9c6e5}
.btn.pri{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.pri:hover{background:var(--accent2)}
.btn.sm{padding:5px 9px;font-size:12px;border-radius:6px;white-space:nowrap}
.btn.danger-ghost{color:#b03a2e;border-color:#e6b8b3}
.btn.danger-ghost:hover{background:#fdeeec}
html.dark .btn.danger-ghost{color:#f0a3a3;border-color:#5c2d2d}
html.dark .btn.danger-ghost:hover{background:#3a1d1d}
.btn:disabled{opacity:.45;cursor:not-allowed}
.btn.pri:disabled{opacity:.55}
.banner{display:none;margin:10px 0;padding:9px 12px;border-radius:10px;background:var(--warnbg);border:1px solid var(--warnline);color:var(--warn);font-size:12.5px;line-height:1.6}
.banner.on{display:block}
.banner.err{background:var(--badbg);border-color:var(--badline);color:var(--bad)}
.tabs{display:flex;gap:8px;margin:14px 0 10px;flex-wrap:wrap}
.tab{padding:8px 14px;border-radius:9px;border:1px solid var(--line);background:var(--card);color:var(--text);cursor:pointer;font:inherit;font-size:13.5px}
.tab.on{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.tab .n{opacity:.75;font-size:12px;margin-left:3px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
input[type=search]{flex:1 1 220px;min-width:160px;padding:8px 11px;border:1px solid var(--btnb);border-radius:8px;background:var(--card);color:var(--text);font:inherit;font-size:13.5px}
input[type=search]:focus{outline:2px solid var(--accent);outline-offset:-1px}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.fchip{border:1px solid var(--softline);background:var(--soft);color:var(--chiptext);border-radius:999px;padding:4px 11px;font-size:12px;cursor:pointer;font-family:inherit}
.fchip.on{background:var(--accent);border-color:var(--accent);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px}
.acard{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:11px 12px;display:flex;gap:11px;cursor:pointer;transition:border-color .15s,box-shadow .15s;box-shadow:var(--shadow);min-height:118px}
.acard:hover{border-color:#a9c6e5}
.icon{width:58px;height:58px;flex:none;border-radius:12px;background:var(--soft);overflow:hidden;display:flex;align-items:center;justify-content:center;position:relative}
.icon img{width:100%;height:100%;object-fit:contain;display:block}
.icon.noimg::after{content:"🧩";font-size:24px;opacity:.55}
.icon.sm{width:44px;height:44px;border-radius:10px}
.icon.big{width:82px;height:82px;border-radius:16px}
.amain{flex:1;min-width:0;display:flex;flex-direction:column}
.atop{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.aname{font-size:14.5px;font-weight:600;line-height:1.3;word-break:break-word}
.adev{font-size:11.5px;color:var(--muted);margin-top:2px}
.asum{font-size:12px;color:var(--muted);line-height:1.5;margin-top:5px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.afoot{display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;margin-top:auto;padding-top:8px}
.aver{font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.aacts{display:flex;gap:5px;flex-wrap:wrap;justify-content:flex-end}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:4px;border:1px solid transparent;white-space:nowrap;line-height:1.55}
.tag.ok{background:var(--okbg);border-color:var(--okline);color:var(--ok)}
.tag.warn{background:var(--warnbg);border-color:var(--warnline);color:var(--warn)}
.tag.need{background:var(--needbg);border-color:var(--needline);color:var(--need)}
.tag.bad{background:var(--badbg);border-color:var(--badline);color:var(--bad)}
.tag.mute{background:var(--mutebg);border-color:var(--muteline);color:var(--mutec)}
.sec{font-size:12.5px;color:var(--muted);margin:14px 0 6px;font-weight:600;letter-spacing:.2px}
.lwrap{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;box-shadow:var(--shadow)}
.lrow{display:flex;align-items:center;gap:11px;padding:10px 12px;border-bottom:1px solid var(--line)}
.lrow:last-child{border-bottom:0}
.lmain{flex:1;min-width:0}
.lname{font-size:13.5px;font-weight:600;word-break:break-word;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.lsub{font-size:11.5px;color:var(--muted);margin-top:3px;line-height:1.5;word-break:break-all}
.lsub code{font-family:ui-monospace,Consolas,monospace;font-size:11px}
.lacts{display:flex;gap:5px;flex-wrap:wrap;justify-content:flex-end;flex:none}
.empty{padding:26px 12px;text-align:center;color:var(--muted);font-size:13px;line-height:1.7}
#toast{position:fixed;left:50%;bottom:26px;transform:translate(-50%,16px);background:#1b2430;color:#fff;padding:10px 16px;border-radius:10px;font-size:13px;opacity:0;pointer-events:none;transition:.2s;z-index:500;max-width:90vw;text-align:center}
#toast.on{opacity:.96;transform:translate(-50%,0)}
.mask{position:fixed;inset:0;background:var(--mask);display:none;align-items:center;justify-content:center;z-index:400;padding:16px}
.mask.on{display:flex}
.dlg{background:var(--card);border:1px solid var(--line);border-radius:14px;width:100%;max-width:600px;max-height:88vh;display:flex;flex-direction:column;padding:15px 17px;box-shadow:0 14px 44px #0006}
.dlg h3{margin:0 0 8px;font-size:15.5px;color:var(--need)}
.dbody{overflow:auto;font-size:13px;line-height:1.7;flex:1;min-height:0}
.dfoot{display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:12px}
.dhead{display:flex;gap:13px;align-items:center;flex-wrap:wrap}
.dhead .dn{flex:1;min-width:150px}
.dhead .dn .t{font-size:17px;font-weight:700;line-height:1.3}
.dhead .dn .s{font-size:12px;color:var(--muted);margin-top:3px}
.dmeta{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.shots{display:flex;gap:8px;overflow-x:auto;padding:2px 0 6px;margin-top:8px}
.shots img{height:150px;border-radius:8px;border:1px solid var(--line);background:var(--soft);flex:none;object-fit:cover}
.block{margin-top:12px}
.block h4{margin:0 0 4px;font-size:12.5px;color:var(--muted);font-weight:600}
.text{white-space:pre-wrap;word-break:break-word;font-size:13px;line-height:1.72}
.warnbox{margin-top:10px;padding:8px 10px;border-radius:8px;background:var(--warnbg);border:1px solid var(--warnline);color:var(--warn);font-size:12.5px;line-height:1.6}
.jobdlg{max-width:520px}
.jobhead{display:flex;align-items:center;gap:10px}
.jobhead h3{margin:0;flex:1;font-size:15px;color:var(--need)}
.jobapp{font-size:12.5px;color:var(--muted);margin-top:3px}
.spin{width:18px;height:18px;border:2.5px solid var(--softline);border-top-color:var(--accent);border-radius:50%;animation:sp 0.8s linear infinite;flex:none}
.spin.ok{border-color:var(--okline);border-top-color:var(--ok);animation:none;position:relative}
.spin.ok::after{content:"✓";position:absolute;inset:-4px 0 0 2px;font-size:13px;color:var(--ok);font-weight:700}
.spin.fail{border-color:var(--badline);border-top-color:var(--bad);animation:none;position:relative}
.spin.fail::after{content:"✕";position:absolute;inset:-4px 0 0 3px;font-size:12px;color:var(--bad);font-weight:700}
.spin.cancel{border-color:var(--softline);border-top-color:var(--muted);animation:none;position:relative}
.spin.cancel::after{content:"■";position:absolute;inset:2px 0 0 3px;font-size:9px;color:var(--muted);font-weight:700}
@keyframes sp{to{transform:rotate(360deg)}}
.jdl{margin:9px 0 3px}
.jdlbar{height:10px;border-radius:6px;background:var(--soft);border:1px solid var(--softline);overflow:hidden}
.jdlbar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--accent),var(--ok));transition:width .3s linear}
.jdl.done .jdlbar>i{background:var(--ok)}
.jdltext{margin-top:4px;font-size:12px;color:var(--chiptext);line-height:1.6;font-variant-numeric:tabular-nums;word-break:break-word}
.jsteps{overflow:auto;max-height:46vh;margin:10px 0 4px;padding:9px 11px;border-radius:10px;background:var(--soft);border:1px solid var(--softline);font-size:12.5px;line-height:1.8;color:var(--chiptext)}
.jstep{padding:1px 0;word-break:break-word}
.jstep.dim{opacity:.7}
.jstate{margin-top:8px;font-size:13px;font-weight:600;padding:8px 10px;border-radius:8px;display:none;line-height:1.6}
.jstate.on{display:block}
.jstate.ok{background:var(--okbg);border:1px solid var(--okline);color:var(--ok)}
.jstate.bad{background:var(--badbg);border:1px solid var(--badline);color:var(--bad)}
.jstate.warn{background:var(--warnbg);border:1px solid var(--warnline);color:var(--warn)}
html.dark header .wk.on{background:#1f6f3f;border-color:#2e8b52;color:#eafaf0}
html.dark header .wk.onwarn{background:#4a3a0f;border-color:#6b5416;color:#ffe9b0}
.jfoot{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:10px}
.jacts{display:flex;align-items:center;gap:8px;margin-left:auto}
.jelap{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.impcard{padding:11px 13px}
.imphead{font-size:13px;font-weight:600;margin-bottom:6px}
.impbar{height:7px;border-radius:99px;background:rgba(128,128,128,.22);overflow:hidden;margin:4px 0 7px;position:relative}
.impbar>i{display:block;height:100%;width:0;background:#3b82f6;border-radius:99px;transition:width .18s linear}
.impbar.busy>i{background-image:linear-gradient(45deg,rgba(255,255,255,.32) 25%,transparent 25%,transparent 50%,rgba(255,255,255,.32) 50%,rgba(255,255,255,.32) 75%,transparent 75%,transparent);background-size:18px 18px;animation:impstripes .6s linear infinite}
@keyframes impstripes{from{background-position:0 0}to{background-position:18px 0}}
.impmsg{font-size:12px;color:var(--muted);line-height:1.6;word-break:break-all}
.improw{display:flex;align-items:flex-start;gap:6px;font-size:12.5px;line-height:1.7;padding:2px 0;word-break:break-word}
.improw .impi{flex:none;width:14px;text-align:center}
.improw.ok{color:var(--ok)}
.improw.bad{color:var(--bad)}
.improw.dim{color:var(--muted);font-size:12px}
.improw .impd{color:var(--muted);font-size:11.5px;margin-left:4px;word-break:break-all}
.hero .impbtns{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.inline-acts{display:inline-flex;gap:5px;flex-wrap:wrap;justify-content:flex-end}
@media (max-width:700px){
 header{position:sticky;top:0;z-index:60;padding:8px 12px;gap:8px}
 header h1{font-size:14.5px}
 .root,.libtag{padding:7px 9px;font-size:13px}
 main{padding:0 10px 36px}
 .grid{grid-template-columns:1fr}
 .acard{padding:10px}
 .icon{width:50px;height:50px}
}
</style></head><body>
<header>
<h1>🍌 香蕉全能管理器</h1>
<a class="root" href="@@HOME@@">📁 文件管理</a>
<a class="root" href="@@LIB@@">🎮 游戏管理</a>
<span class="libtag">🛒 商店管理</span>
<a class="root" href="@@THEME@@" title="主题管理">🎨 主题管理</a>

<span class="sp"></span>
<button id="wk" class="wk" onclick="awakeToggle()" title="掌机与网页联动的防休眠开关：可选 10 / 20 / 30 分钟或 不限时倒计时">☕ 防休眠：关</button>
<button id="th" class="wk" onclick="themeToggle()" title="深色 / 浅色主题切换">🌙 深色</button>
</header>
<main>
<div class="card hero">
 <div>
  <h2>🛒 商店管理</h2>
  <div class="hint">管理掌机上的商店应用；在线目录<b>固定</b>为 BananaLinux 仓库 <a href="https://github.com/zjz1012/BananaLinux/tree/china-edition" target="_blank" rel="noopener">zjz1012/BananaLinux · china-edition</a> 的国区商店目录（catalog.json），并自动叠加中文汉化（catalog.zh-CN.json），不受系统内置商店刷新影响。刷新走 GitHub 镜像加速（gh-proxy / jsDelivr / ghfast），几秒内完成；网络不通时用随应用发布的国区目录副本。安装包优先走 GitHub 镜像（gh-proxy.com → ghfast.top），不通再走直连；校验与安装交给掌机自带的商店管理器完成。「📥 导入本地应用」「🧩 导入 Ports」可导入 ZIP 压缩包：自动识别多级目录，支持压缩包里再套压缩包（最多 4 层）；应用放到 <code>/data/store/apps/</code> 并生成磁贴，Ports 放到 <code>/data/roms/ports/</code> 并自动识别图标，导入后在「📦 本地应用」「🎮 本地 Ports」里查看和卸载。</div>
  <div class="chips" id="statline"><span class="chip">正在读取…</span></div>
 </div>
 <div class="impbtns">
  <button id="btnRefresh" class="btn pri" onclick="doRefresh()">🔄 刷新商店目录</button>
  <button id="btnImpApp" class="btn" onclick="$('impApp').click()" title="导入本地应用 ZIP（支持多级目录与嵌套 ZIP）">📥 导入本地应用</button>
  <input id="impApp" type="file" accept=".zip,application/zip" multiple style="display:none" onchange="doImport('app',this)">
  <button id="btnImpPorts" class="btn" onclick="$('impPorts').click()" title="导入 Ports 游戏 ZIP（支持多级目录与嵌套 ZIP）">🧩 导入 Ports</button>
  <input id="impPorts" type="file" accept=".zip,application/zip" multiple style="display:none" onchange="doImport('ports',this)">
 </div>
</div>
<div id="banner" class="banner"></div>
<div id="impRes"></div>
<div class="tabs">
 <button id="tabOnline" class="tab on" onclick="setTab('online')">🌐 在线商店 <span class="n" id="cntOnline"></span></button>
 <button id="tabLocal" class="tab" onclick="setTab('local')">📦 本地应用 <span class="n" id="cntLocal"></span></button>
 <button id="tabPorts" class="tab" onclick="setTab('ports')">🎮 本地 Ports <span class="n" id="cntPorts"></span></button>
</div>
<div id="onlinePane">
 <div class="toolbar">
  <input id="q" type="search" placeholder="🔍 搜索应用名 / 开发者 / 分类 / 简介…" autocomplete="off" oninput="QRY=this.value;renderOnline()">
  <div class="filters" id="filters">
   <button class="fchip on" data-f="all" onclick="setFilter('all')">全部</button>
   <button class="fchip" data-f="update" onclick="setFilter('update')">可更新</button>
   <button class="fchip" data-f="installed" onclick="setFilter('installed')">已安装</button>
   <button class="fchip" data-f="install" onclick="setFilter('install')">可安装</button>
  </div>
 </div>
 <div id="grid" class="grid"></div>
</div>
<div id="localPane" style="display:none">
 <div id="localList"></div>
</div>
<div id="portsPane" style="display:none">
 <div id="portsList"></div>
</div>
</main>

<div id="detailMask" class="mask" onclick="if(event.target===this)closeDetail()">
 <div class="dlg">
  <div id="detailBody" class="dbody"></div>
  <div class="dfoot" id="detailFoot"></div>
 </div>
</div>

<div id="cfMask" class="mask" onclick="if(event.target===this)closeConfirm()">
 <div class="dlg" style="max-width:460px">
  <h3 id="cfTitle"></h3>
  <div id="cfBody" class="dbody"></div>
  <div class="dfoot">
   <button class="btn" onclick="closeConfirm()">取消</button>
   <button id="cfOk" class="btn pri" style="background:#c0392b;border-color:#c0392b" onclick="confirmOk()">确定</button>
  </div>
 </div>
</div>

<div id="jobMask" class="mask">
 <div class="dlg jobdlg">
  <div class="jobhead"><span id="jobSpin" class="spin"></span><h3 id="jobTitle">正在处理…</h3></div>
  <div id="jobApp" class="jobapp"></div>
  <div id="jobDl" class="jdl" style="display:none"><div class="jdlbar"><i id="jobDlFill"></i></div><div id="jobDlText" class="jdltext"></div></div>
  <div id="jobSteps" class="jsteps"></div>
  <div id="jobState" class="jstate"></div>
  <div class="jfoot"><span id="jobElapsed" class="jelap"></span><div class="jacts"><button id="jobCancel" class="btn danger-ghost sm" style="display:none" onclick="cancelJob()">✕ 取消下载</button><button id="jobClose" class="btn pri" style="display:none" onclick="closeJob()">关闭</button></div></div>
 </div>
</div>
<div id="toast"></div>
<script>
var DATA=null, TAB='online', FILTER='all', QRY='', JOB=null, POLL_T=null, ELAP_T=null, CF_CB=null, DETAIL_ID='';
var ESC={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
function e(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return ESC[c]})}
function $(id){return document.getElementById(id)}
function themeToggle(){
 var d=document.documentElement.classList.toggle('dark');
 try{localStorage.setItem('bfm_theme',d?'1':'0')}catch(err){}
 $('th').textContent=d?'☀ 浅色':'🌙 深色';
}
$('th').textContent=document.documentElement.classList.contains('dark')?'☀ 浅色':'🌙 深色';
function jget(url){
 return fetch(url,{cache:'no-store'}).then(function(r){return r.json()});
}
function toast(msg){
 var t=$('toast'); t.textContent=msg; t.classList.add('on');
 clearTimeout(t._tm); t._tm=setTimeout(function(){t.classList.remove('on')},3200);
}
function fmtTime(ts){
 if(!ts) return '未刷新';
 try{return new Date(ts*1000).toLocaleString('zh-CN',{hour12:false})}catch(err){return String(ts)}
}
function findApp(id){ if(!DATA) return null; for(var i=0;i<DATA.apps.length;i++) if(DATA.apps[i].id===id) return DATA.apps[i]; return null; }
function findExtra(id){ if(!DATA) return null; for(var i=0;i<DATA.extras.length;i++) if(DATA.extras[i].id===id) return DATA.extras[i]; return null; }
function devText(d){ if(d==='rgds-plus') return 'RG DS Plus'; if(d==='rgds') return 'RG DS'; return d||''; }

/* ---------- 加载与渲染 ---------- */
function load(first){
 return jget('/api/store/list').then(function(r){
  if(!r.ok){ banner(r.error||'读取失败', true); return; }
  DATA=r; renderAll();
  if(first){ if(location.hash==='#local') setTab('local'); else if(location.hash==='#ports') setTab('ports'); }
  if(r.cli_error) banner(r.cli_error, !r.cli);
  else if(!r.cli) banner('没有找到 BananaOS 商店管理器（rocknixds-store）：当前环境无法在线安装商店应用，只能查看与清理本地目录。', false);
  else if(!r.apps.length) banner('商店目录还是空的：点右上角「🔄 刷新商店目录」联网获取应用列表与最新版本。', false);
  else hideBanner();
  var j=r.job;
  if(j && j.state==='running' && (!JOB || JOB.id!==j.id)){ JOB=j; showJob(); startElapsed(); pollJob(); }
 }).catch(function(err){ banner('读取商店信息失败：'+err, true); });
}
function banner(msg, isErr){
 var b=$('banner'); b.textContent=msg; b.className='banner on'+(isErr?' err':'');
}
function hideBanner(){ if($('banner').className.indexOf('err')<0) $('banner').className='banner'; }

function renderAll(){ renderStats(); renderOnline(); renderLocal(); renderPorts(); }

function renderStats(){
 if(!DATA) return;
 var c=DATA.counts||{};
 var html='';
 html+='<span class="chip">目录应用 <b>'+e(c.online||0)+'</b> 个</span>';
 html+='<span class="chip ok">已安装 <b>'+e(c.installed||0)+'</b></span>';
 html+='<span class="chip'+(c.updates?' warn':'')+'">可更新 <b>'+e(c.updates||0)+'</b></span>';
 html+='<span class="chip">目录时间 <b>'+e(fmtTime(DATA.catalog_time))+'</b></span>';
 $('statline').innerHTML=html;
 $('cntOnline').textContent='('+(c.online||0)+')';
 $('cntLocal').textContent='('+((c.installed||0)+(c.extras||0))+')';
 $('cntPorts').textContent='('+(c.ports||0)+')';
 $('btnRefresh').disabled=!!(JOB&&JOB.state==='running')||IMP_BUSY;
}

function stateCls(st){
 if(st==='installed') return 'ok';
 if(st==='update') return 'warn';
 if(st==='install') return 'need';
 if(st==='unsupported'||st==='unavailable') return 'mute';
 if((st||'').indexOf('needs-')===0) return 'warn';
 return 'mute';
}
function actsHtml(a){
 var h='';
 if(a.state==='update')
  h+='<button class="btn pri sm" onclick="act(\'update\',\''+e(a.id)+'\',event)">⬆ 更新</button>';
 else if(a.state==='install')
  h+='<button class="btn pri sm" onclick="act(\'install\',\''+e(a.id)+'\',event)">⬇ '+(a.builtin?'恢复':'安装')+'</button>';
 if(a.have)
  h+='<button class="btn sm danger-ghost" onclick="askRemove(\''+e(a.id)+'\',event)">'+(a.builtin?'隐藏':'卸载')+'</button>';
 h+='<button class="btn sm" onclick="openDetail(\''+e(a.id)+'\',event)">详情</button>';
 return h;
}
function matchFilter(a){
 if(FILTER==='update') return a.state==='update';
 if(FILTER==='installed') return !!a.have;
 if(FILTER==='install') return a.state==='install';
 return true;
}
function matchQuery(a){
 if(!QRY) return true;
 var q=QRY.toLowerCase();
 return ((a.name||'')+' '+(a.id||'')+' '+(a.developer||'')+' '+(a.genre||'')+' '+(a.summary||'')).toLowerCase().indexOf(q)>=0;
}
function appCard(a){
 var ico=a.icon+'&t='+encodeURIComponent(a.have||a.new||'')+'_'+(DATA.catalog_time||0);
 var ver='';
 if(a.have&&a.new&&a.have!==a.new) ver='已装 '+e(a.have)+' → 最新 '+e(a.new);
 else if(a.have) ver='已装 '+e(a.have)+(a.new&&a.new!==a.have?' · 最新 '+e(a.new):'');
 else if(a.new) ver='最新 '+e(a.new)+(a.size_text?' · '+e(a.size_text):'');
 else ver=a.size_text||'';
 var tags='<span class="tag '+stateCls(a.state)+'">'+e(a.state_zh||a.state)+'</span>';
 if(a.builtin) tags+='<span class="tag mute">内置</span>';
 return '<div class="acard" onclick="openDetail(\''+e(a.id)+'\',event)">'
  +'<div class="icon"><img loading="lazy" src="'+e(ico)+'" alt="" onerror="this.parentNode.classList.add(\'noimg\');this.remove()"></div>'
  +'<div class="amain">'
  +'<div class="atop"><span class="aname">'+e(a.name)+'</span>'+tags+'</div>'
  +'<div class="adev">'+e(a.developer||'—')+(a.genre?' · '+e(a.genre):'')+(a.kind==='game'?' · 游戏':'')+'</div>'
  +'<div class="asum">'+e(a.summary||a.desc||'')+'</div>'
  +'<div class="afoot"><span class="aver">'+ver+'</span><span class="aacts">'+actsHtml(a)+'</span></div>'
  +'</div></div>';
}
function renderOnline(){
 if(!DATA) return;
 var list=DATA.apps.filter(function(a){return matchFilter(a)&&matchQuery(a)});
 if(!DATA.apps.length){
  $('grid').innerHTML='<div class="empty" style="grid-column:1/-1">还没有商店目录数据。点右上角「🔄 刷新商店目录」联网获取。</div>';
  return;
 }
 if(!list.length){
  $('grid').innerHTML='<div class="empty" style="grid-column:1/-1">没有符合条件的应用'+(QRY?'（搜索：'+e(QRY)+'）':'')+'。</div>';
  return;
 }
 $('grid').innerHTML=list.map(appCard).join('');
}
function localRowApp(a){
 var ico=a.icon+'&t='+encodeURIComponent(a.have||'')+'_'+(DATA.catalog_time||0);
 var tags='<span class="tag '+stateCls(a.state)+'">'+e(a.state==='update'?'可更新':'已安装')+'</span>';
 if(a.builtin) tags+='<span class="tag mute">系统内置</span>';
 var sub='<code>'+e(a.id)+'</code> · 已装 '+e(a.have)+(a.new&&a.new!==a.have?' · 最新 '+e(a.new):'')+(a.size_text?' · '+e(a.size_text):'');
 var acts='';
 if(a.state==='update') acts+='<button class="btn pri sm" onclick="act(\'update\',\''+e(a.id)+'\',event)">⬆ 更新</button>';
 acts+='<button class="btn sm danger-ghost" onclick="askRemove(\''+e(a.id)+'\',event)">'+(a.builtin?'从菜单隐藏':'卸载')+'</button>';
 acts+='<button class="btn sm" onclick="openDetail(\''+e(a.id)+'\',event)">详情</button>';
 return '<div class="lrow"><div class="icon sm"><img loading="lazy" src="'+e(ico)+'" alt="" onerror="this.parentNode.classList.add(\'noimg\');this.remove()"></div>'
  +'<div class="lmain"><div class="lname">'+e(a.name)+tags+'</div><div class="lsub">'+sub+'</div></div>'
  +'<div class="lacts">'+acts+'</div></div>';
}
function localRowExtra(x){
 var ico=x.icon+'&t='+encodeURIComponent(x.version||'')+'_'+(DATA.catalog_time||0);
 var sub='<code>/data/store/apps/'+e(x.id)+'</code> · 版本 '+e(x.version||'—')+(x.size_text?' · '+e(x.size_text):'')+' · 未收录在商店目录';
 var acts='';
 if(x.self) acts+='<button class="btn sm" disabled title="不能卸载正在运行的 CananaFileManager 自身">卸载</button>';
 else acts+='<button class="btn sm danger-ghost" onclick="askRemoveExtra(\''+e(x.id)+'\',event)">卸载</button>';
 return '<div class="lrow"><div class="icon sm"><img loading="lazy" src="'+e(ico)+'" alt="" onerror="this.parentNode.classList.add(\'noimg\');this.remove()"></div>'
  +'<div class="lmain"><div class="lname">'+e(x.name)+'<span class="tag mute">本地目录</span>'+(x.imported?'<span class="tag ok">本地导入</span>':'')+(x.self?'<span class="tag need">当前管理器</span>':'')+'</div><div class="lsub">'+sub+'</div></div>'
  +'<div class="lacts">'+acts+'</div></div>';
}
function renderLocal(){
 if(!DATA) return;
 var inst=DATA.apps.filter(function(a){return !!a.have});
 var html='';
 if(inst.length){
  html+='<div class="sec">已安装的商店应用（'+inst.length+'）</div><div class="lwrap">'+inst.map(localRowApp).join('')+'</div>';
 }
 if(DATA.extras.length){
  html+='<div class="sec">其他本地目录（未收录在商店目录 · '+DATA.extras.length+'）</div><div class="lwrap">'+DATA.extras.map(localRowExtra).join('')+'</div>';
 }
 if(!html) html='<div class="empty">还没有安装任何商店应用。去「🌐 在线商店」看看有什么可以装的吧。</div>';
 $('localList').innerHTML=html;
}
function portRow(p){
 var ico=p.icon?('<img loading="lazy" src="'+e(p.icon)+'" alt="" onerror="this.parentNode.classList.add(\'noimg\');this.remove()">'):'';
 var tags='';
 if(p.imported) tags+='<span class="tag ok">本地导入</span>';
 if(p.protected) tags+='<span class="tag mute" title="'+e(p.protected)+'">系统组件</span>';
 var sub='<code>/data/roms/ports/'+e(p.stem)+'.sh</code>'+(p.size_text?' · '+e(p.size_text):'')+(p.desc?' · '+e(p.desc):'');
 var acts='';
 if(p.protected) acts+='<button class="btn sm" disabled title="'+e(p.protected)+'">卸载</button>';
 else acts+='<button class="btn sm danger-ghost" onclick="askRemovePort(\''+e(p.stem)+'\',event)">卸载</button>';
 return '<div class="lrow"><div class="icon sm'+(ico?'':' noimg')+'">'+ico+'</div>'
  +'<div class="lmain"><div class="lname">'+e(p.name||p.stem)+tags+'</div><div class="lsub">'+sub+'</div></div>'
  +'<div class="lacts">'+acts+'</div></div>';
}
function renderPorts(){
 if(!DATA) return;
 var list=DATA.ports||[];
 if(!list.length){
  $('portsList').innerHTML='<div class="empty">还没有本地 Ports 游戏。<br>点上方「🧩 导入 Ports」选择 Ports 压缩包（.zip，支持多级目录与嵌套 ZIP），导入后会自动放到 <code>/data/roms/ports/</code> 并生成图标，在掌机 Ports 栏显示。</div>';
  return;
 }
 $('portsList').innerHTML='<div class="sec">本地 Ports（'+list.length+'） · 位于 /data/roms/ports，图标自动识别自 images/ 与同名图片</div><div class="lwrap">'+list.map(portRow).join('')+'</div>';
}
function askRemovePort(stem, ev){
 if(ev) ev.stopPropagation();
 ask('卸载 Ports 游戏', '<p>确定要卸载 Ports 游戏 <b>'+e(stem)+'</b> 吗？</p><p>会删除 <code>/data/roms/ports/'+e(stem)+'.sh</code>、同名文件夹 <code>/data/roms/ports/'+e(stem)+'/</code>、导入的图标与菜单条目，不留下残留文件。</p>',
  '卸载', function(){
   jget('/api/store/port_remove?name='+encodeURIComponent(stem)).then(function(r){
    if(!r.ok){ toast(r.error||'卸载失败'); return; }
    toast('已卸载 '+stem); setTab('ports'); load(false);
   }).catch(function(err){ toast('卸载失败：'+err); });
  });
}

/* ---------- 导入本地应用 / 导入 Ports（ZIP） ---------- */
var IMP_BUSY=false;
function setImpBusy(b){
 IMP_BUSY=!!b;
 ['btnImpApp','btnImpPorts'].forEach(function(id){var x=$(id); if(x) x.disabled=!!b;});
 var r=$('btnRefresh'); if(r) r.disabled=!!b||!!(JOB&&JOB.state==='running');
}
function doImport(kind, inp){
 var fs=[].slice.call(inp.files||[]); inp.value='';
 if(!fs.length) return;
 if(IMP_BUSY){ toast('正在导入，请稍候…'); return; }
 if(JOB&&JOB.state==='running'){ toast('已有商店任务正在进行，请等它结束'); return; }
 IMP_BUSY=true; setImpBusy(true);
 var resEl=$('impRes');
 resEl.innerHTML='<div class="card impcard"><div class="imphead">⏳ 正在导入'+(kind==='ports'?' Ports':'本地应用')+'…</div><div class="impbar" id="impBar"><i id="impBarFill"></i></div><div id="impProg" class="impmsg"></div></div>';
 var all=[], chain=Promise.resolve(), n=fs.length;
 fs.forEach(function(f, i){
  chain=chain.then(function(){
   setImpBar((i / n) * 100, false);
   var pr=$('impProg'); if(pr) pr.textContent='第 '+(i+1)+'/'+n+' 个：'+f.name+' · 准备上传…';
   return impOne(kind, f, function(pct, loaded, total, phase){
    var pr=$('impProg'); if(!pr) return;
    if(phase==='proc'){
     setImpBar(((i + 0.94) / n) * 100, true);
     pr.textContent='第 '+(i+1)+'/'+n+' 个：'+f.name+' · 已上传，解压识别中…';
    } else {
     setImpBar(((i + (pct / 100) * 0.9) / n) * 100, false);
     pr.textContent='第 '+(i+1)+'/'+n+' 个：'+f.name+' · 上传 '+pct+'%'+(total ? '（'+fmtSize(loaded)+' / '+fmtSize(total)+'）' : '');
    }
   }).then(function(r){ setImpBar(((i + 1) / n) * 100, false); all.push({file:f.name, r:r}); });
  });
 });
 chain.then(function(){
  setImpBusy(false);
  showImportResult(kind, all);
  if(kind==='ports') setTab('ports'); else setTab('local');
  load(false);
 }).catch(function(err){ setImpBusy(false); toast('导入失败：'+err); });
}
function fmtSize(b){
 if(b==null || isNaN(b)) return '';
 if(b<1024) return Math.round(b)+' B';
 var u=['KB','MB','GB'], i=-1;
 do{ b/=1024; i++; }while(b>=1024 && i<u.length-1);
 return b.toFixed(b>=10?1:2)+' '+u[i];
}
function setImpBar(pct, busy){
 var fill=$('impBarFill'), bar=$('impBar');
 if(fill) fill.style.width=Math.max(0,Math.min(100,pct))+'%';
 if(bar) bar.className='impbar'+(busy?' busy':'');
}
function impOne(kind, file, onp){
 return new Promise(function(resolve){
  var xhr=new XMLHttpRequest();
  xhr.open('POST','/api/store/import?kind='+encodeURIComponent(kind)+'&name='+encodeURIComponent(file.name));
  xhr.setRequestHeader('Content-Type','application/zip');
  xhr.upload.onprogress=function(ev){ if(ev.lengthComputable) onp(Math.min(100, Math.round(ev.loaded*100/ev.total)), ev.loaded, ev.total, 'up'); };
  xhr.upload.onload=function(){ onp(100, file.size||0, file.size||0, 'proc'); };
  xhr.onload=function(){
   var r=null; try{ r=JSON.parse(xhr.responseText); }catch(err){}
   if(!r) r={ok:false, error:'服务器返回异常（HTTP '+xhr.status+'）'};
   resolve(r);
  };
  xhr.onerror=function(){ resolve({ok:false, error:'上传中断或网络错误'}); };
  xhr.send(file);
 });
}
function showImportResult(kind, all){
 var box=$('impRes'); if(!box) return;
 var total=0, fail=0, html='';
 all.forEach(function(x){
  var r=x.r||{};
  if(r.ok && r.items && r.items.length){
   r.items.forEach(function(it){
    if(it.ok){
     total++;
     html+='<div class="improw ok"><span class="impi">✓</span><span>'+e(it.name||it.id||it.stem||'')+'</span><span class="impd">'+e(it.kind==='ports'?('/data/roms/ports/'+(it.stem||'')+'.sh'):('/data/store/apps/'+(it.id||'')+(it.version?' · v'+it.version:'')))+(it.action==='updated'?' · 已覆盖更新':'')+(it.kind==='ports'&&!it.icon?' · 未找到图标':'')+'</span></div>';
    } else {
     fail++;
     html+='<div class="improw bad"><span class="impi">✕</span><span>'+e(it.name||it.id||it.stem||x.file)+'</span><span class="impd">'+e(it.error||'导入失败')+'</span></div>';
    }
   });
  } else {
   fail++;
   html+='<div class="improw bad"><span class="impi">✕</span><span>'+e(x.file)+'</span><span class="impd">'+e(r.error||'导入失败')+'</span></div>';
  }
  (r.notes||[]).forEach(function(n){ html+='<div class="improw dim"><span class="impi">•</span><span>'+e(n)+'</span></div>'; });
 });
 var head=total?('✅ 导入完成：成功 '+total+' 个'+(fail?('，失败 '+fail+' 个'):'')):('⚠ 未能导入'+(fail?('（'+fail+' 个失败）'):''));
 html='<div class="card impcard"><div class="imphead">'+head+'</div>'+html+'<div style="text-align:right;margin-top:8px"><button class="btn sm" onclick="$(\'impRes\').innerHTML=\'\'">关闭</button></div></div>';
 box.innerHTML=html;
 toast(total?('成功导入 '+total+' 个'+(kind==='ports'?' Ports':'本地应用')):(fail?'导入失败，请查看原因':'没有可导入的内容'));
}

/* ---------- 选项卡与筛选 ---------- */
function setTab(t){
 TAB=t;
 $('tabOnline').className='tab'+(t==='online'?' on':'');
 $('tabLocal').className='tab'+(t==='local'?' on':'');
 $('tabPorts').className='tab'+(t==='ports'?' on':'');
 $('onlinePane').style.display=t==='online'?'':'none';
 $('localPane').style.display=t==='local'?'':'none';
 $('portsPane').style.display=t==='ports'?'':'none';
}
function setFilter(f){
 FILTER=f;
 var bs=document.querySelectorAll('#filters .fchip');
 for(var i=0;i<bs.length;i++) bs[i].className='fchip'+(bs[i].getAttribute('data-f')===f?' on':'');
 renderOnline();
}

/* ---------- 详情弹窗 ---------- */
function openDetail(id, ev){
 if(ev) ev.stopPropagation();
 var a=findApp(id); if(!a) return;
 DETAIL_ID=id;
 var tags='<span class="tag '+stateCls(a.state)+'">'+e(a.state_zh||a.state)+'</span>';
 if(a.builtin) tags+='<span class="tag mute">系统内置</span>';
 if(a.devices&&a.devices.length) tags+='<span class="tag mute">支持：'+e(a.devices.map(devText).join(' / '))+'</span>';
 if(a.requires_os) tags+='<span class="tag warn">需要 BananaOS '+e(a.requires_os)+'</span>';
 var meta='';
 if(a.have) meta+='<span class="chip ok">已装 <b>'+e(a.have)+'</b></span>';
 if(a.new) meta+='<span class="chip'+(a.state==='update'?' warn':'')+'">最新 <b>'+e(a.new)+'</b></span>';
 if(a.size_text) meta+='<span class="chip">大小 <b>'+e(a.size_text)+'</b></span>';
 if(a.genre) meta+='<span class="chip">分类 <b>'+e(a.genre)+'</b></span>';
 if(a.players) meta+='<span class="chip">人数 <b>'+e(a.players)+'</b></span>';
 var h='<div class="dhead"><div class="icon big"><img src="'+e(a.icon)+'&t='+encodeURIComponent(a.have||a.new||'')+'" alt="" onerror="this.parentNode.classList.add(\'noimg\');this.remove()"></div>'
  +'<div class="dn"><div class="t">'+e(a.name)+'</div><div class="s">'+e(a.developer||'—')+(a.genre?' · '+e(a.genre):'')+' · <code>'+e(a.id)+'</code></div><div class="dmeta">'+tags+'</div><div class="chips">'+meta+'</div></div></div>';
 if(a.summary) h+='<div class="block"><h4>简介</h4><div class="text">'+e(a.summary)+'</div></div>';
 if(a.desc) h+='<div class="block"><h4>详细说明</h4><div class="text">'+e(a.desc)+'</div></div>';
 if(a.notes) h+='<div class="block"><h4>版本更新说明</h4><div class="text">'+e(a.notes)+'</div></div>';
 if(a.shots>0){
  var sc='';
  for(var i=0;i<a.shots;i++){
   sc+='<img loading="lazy" src="/api/store/shot?id='+encodeURIComponent(id)+'&i='+i+'&t='+(DATA.catalog_time||0)+'" alt="" onerror="this.style.display=\'none\'">';
  }
  h+='<div class="block"><h4>应用截图</h4><div class="shots">'+sc+'</div></div>';
 }
 if(a.state==='unsupported') h+='<div class="warnbox">这个应用没有为当前掌机机型提供版本（支持的机型：'+e((a.devices||[]).map(devText).join(' / ')||'未知')+'）。</div>';
 if(a.state.indexOf('needs-')===0) h+='<div class="warnbox">当前系统版本偏低，安装需要 '+e(a.state_zh)+'。</div>';
 if(a.builtin) h+='<div class="warnbox">这是 BananaOS 系统自带的内置应用：「'+(a.have?'卸载只是从掌机菜单里隐藏，随时可以再「恢复」':'恢复后会重新出现在掌机菜单里')+'」。</div>';
 $('detailBody').innerHTML=h;
 var foot='';
 if(a.state==='update') foot+='<button class="btn pri" onclick="closeDetail();act(\'update\',\''+e(a.id)+'\')">⬆ 更新到 '+e(a.new)+'</button>';
 else if(a.state==='install') foot+='<button class="btn pri" onclick="closeDetail();act(\'install\',\''+e(a.id)+'\')">⬇ '+(a.builtin?'恢复到菜单':'安装')+'</button>';
 if(a.have) foot+='<button class="btn danger-ghost" onclick="closeDetail();askRemove(\''+e(a.id)+'\')">'+(a.builtin?'从菜单隐藏':'卸载')+'</button>';
 foot+='<button class="btn" onclick="closeDetail()">关闭</button>';
 $('detailFoot').innerHTML=foot;
 $('detailMask').classList.add('on');
}
function closeDetail(){ $('detailMask').classList.remove('on'); DETAIL_ID=''; }

/* ---------- 确认弹窗 ---------- */
function ask(title, bodyHtml, okText, cb){
 $('cfTitle').textContent=title;
 $('cfBody').innerHTML=bodyHtml;
 $('cfOk').textContent=okText||'确定';
 CF_CB=cb;
 $('cfMask').classList.add('on');
}
function closeConfirm(){ $('cfMask').classList.remove('on'); CF_CB=null; }
function confirmOk(){ var cb=CF_CB; closeConfirm(); if(cb) cb(); }
function askRemove(id, ev){
 if(ev) ev.stopPropagation();
 var a=findApp(id); if(!a) return;
 var body;
 if(a.builtin) body='<p>「'+e(a.name)+'」是系统内置应用。</p><p>“'+'从菜单隐藏'+'”只是把它从掌机菜单里去掉，不会删除系统文件，之后随时可以在商店里重新「恢复」。</p>';
 else body='<p>确定要卸载 <b>'+e(a.name)+'</b>（'+e(a.id)+'）吗？</p><p>应用本体及其磁贴会从掌机移除；应用保存的数据（如存档、缓存、设置）按商店规则保留。</p>';
 ask(a.builtin?'从菜单隐藏 ':'卸载 '+e(a.name), body, a.builtin?'从菜单隐藏':'卸载', function(){ runAction('remove', id, a.name); });
}
function askRemoveExtra(id, ev){
 if(ev) ev.stopPropagation();
 var x=findExtra(id); if(!x) return;
 ask('删除本地目录', '<p>确定要删除本地目录 <b>'+e(x.name)+'</b>（<code>/data/store/apps/'+e(id)+'</code>）吗？</p><p>目录里所有文件以及对应的磁贴 / 菜单条目都会被一起删除，且无法恢复。</p>',
  '删除', function(){ removeExtra(id, x.name); });
}
function removeExtra(id, name){
 fetch('/api/store/local_remove?dir='+encodeURIComponent(id),{cache:'no-store'}).then(function(r){return r.json()}).then(function(r){
  if(!r.ok){ toast(r.error||'删除失败'); return; }
  toast('已删除 '+name); load(false);
 }).catch(function(err){ toast('删除失败：'+err); });
}

/* ---------- 后台任务 ---------- */
function jobTitle(j){
 var map={refresh:'刷新商店目录',install:'安装应用',update:'更新应用',remove:'卸载应用'};
 var t=map[j.action]||'商店任务';
 if(j.name) t+='：'+j.name;
 return t;
}
function doRefresh(){
 if(!DATA||!DATA.cli){ toast(DATA&&DATA.cli_error?DATA.cli_error:'没有找到 BananaOS 商店管理器'); return; }
 if(JOB&&JOB.state==='running'){ toast('已有商店任务正在进行，请等它结束'); return; }
 runAction('refresh','','');
}
function act(action, id, ev){
 if(ev) ev.stopPropagation();
 var a=findApp(id); var name=a?a.name:id;
 runAction(action, id, name);
}
function runAction(action, id, name){
 jget('/api/store/run?action='+encodeURIComponent(action)+(id?'&id='+encodeURIComponent(id):'')).then(function(r){
  if(!r.ok){ toast(r.error||'无法开始操作'); return; }
  JOB=r.job; showJob(); startElapsed(); pollJob(); renderStats();
 }).catch(function(err){ toast('请求失败：'+err); });
}
function showJob(){
 $('jobMask').classList.add('on');
 renderJob();
}
function startElapsed(){
 clearInterval(ELAP_T);
 ELAP_T=setInterval(renderElapsed, 500);
}
function stopElapsed(){ clearInterval(ELAP_T); ELAP_T=null; }
function renderElapsed(){
 if(!JOB){ $('jobElapsed').textContent=''; return; }
 var sec=JOB.elapsed||0;
 if(JOB.state==='running'&&JOB.t0) sec=Math.max(0, Math.floor(Date.now()/1000-JOB.t0));
 var m=Math.floor(sec/60), s=Math.floor(sec%60);
 $('jobElapsed').textContent=(JOB.state==='running'?'已用时 ':'耗时 ')+(m?m+' 分 ':'')+s+' 秒';
}
function fmtSize(n){
 n=Number(n)||0;
 if(n<=0) return '0 B';
 var u=['B','KB','MB','GB'],i=0;
 while(n>=1024&&i<u.length-1){n/=1024;i++}
 return (i===0?String(Math.round(n)):n.toFixed(n>=100?0:(n>=10?1:2)))+' '+u[i];
}
function renderDl(j){
 var box=$('jobDl'), dl=(j&&j.dl)||{};
 var show=(j&&j.state==='running'&&dl.active)||dl.phase==='done';
 if(!show){ box.style.display='none'; return; }
 box.style.display='';
 var pct=dl.total>0?Math.max(0,Math.min(100,Number(dl.pct)||0)):(dl.done>0?100:0);
 if(dl.phase==='done') pct=100;
 $('jobDlFill').style.width=pct.toFixed(1)+'%';
 box.className='jdl'+(dl.phase==='done'?' done':'');
 var txt;
 if(dl.phase==='done'){
  txt='✓ 已下载 '+fmtSize(dl.done)+(dl.source?' · 来源：'+dl.source:'');
 } else {
  txt='正在下载 '+(dl.total>0?(fmtSize(dl.done)+' / '+fmtSize(dl.total)+' · '+pct.toFixed(0)+'%'):fmtSize(dl.done));
  if(dl.speed>0) txt+=' · '+fmtSize(dl.speed)+'/s';
  if(dl.source) txt+=' · '+dl.source;
 }
 $('jobDlText').textContent=txt;
}
function renderJob(){
 if(!JOB) return;
 var j=JOB;
 $('jobTitle').textContent=jobTitle(j);
 $('jobApp').textContent=j.action==='refresh'?'在线目录：BananaLinux 仓库 china-edition 分支（zjz1012/BananaLinux）的商店应用目录':((j.app?'应用 ID：'+j.app:''));
 renderDl(j);
 var steps='';
 if(j.steps&&j.steps.length){
  steps=j.steps.map(function(s,i){
   return '<div class="jstep'+(s.kind==='info'?' dim':'')+'">▸ '+e(s.text)+'</div>';
  }).join('');
 } else if(j.state==='running'){
  steps='<div class="jstep dim">处理中，请稍候…</div>';
 }
 $('jobSteps').innerHTML=steps;
 var sp=$('jobSpin'), st=$('jobState'), cl=$('jobClose'), cb=$('jobCancel');
 if(j.state==='running'){
  sp.className='spin'; st.className='jstate'; st.textContent='';
  cl.style.display='none';
 } else if(j.state==='done'){
  sp.className='spin ok';
  st.className='jstate on ok'; st.textContent='✓ '+(j.result||'完成');
  cl.style.display='';
 } else if(j.state==='canceled'){
  sp.className='spin cancel';
  st.className='jstate on warn'; st.textContent='■ '+(j.result||'已取消');
  cl.style.display='';
 } else {
  sp.className='spin fail';
  st.className='jstate on bad'; st.textContent='✕ 失败：'+(j.error||'未知错误');
  cl.style.display='';
 }
 if(j.state==='running'&&(j.stage==='download'||j.stage==='refresh')){
  cb.style.display='';
  if(j.cancel_requested){ cb.disabled=true; cb.textContent='正在取消…'; }
  else { cb.disabled=false; cb.textContent=(j.stage==='refresh'?'✕ 取消刷新':'✕ 取消下载'); }
 } else {
  cb.style.display='none'; cb.disabled=false;
 }
 if(j.state!=='running') stopElapsed();
 renderElapsed();
 renderStats();
}
function pollJob(){
 clearTimeout(POLL_T);
 POLL_T=setTimeout(function(){
  jget('/api/store/job').then(function(r){
   if(!r.ok){ POLL_T=setTimeout(pollJob,1200); return; }
   var prevState=JOB?JOB.state:'';
   JOB=r.job; renderJob();
   if(JOB.state==='running'){ pollJob(); }
   else {
    if(prevState==='running'||prevState==='') load(false);
   }
  }).catch(function(){ POLL_T=setTimeout(pollJob,1500); });
 }, 750);
}
function closeJob(){
 if(JOB&&JOB.state==='running') return;
 $('jobMask').classList.remove('on');
 JOB=null; renderStats();
 load(false);
}
function cancelJob(){
 if(!JOB||JOB.state!=='running') return;
 var b=$('jobCancel'); if(b){ b.disabled=true; b.textContent='正在取消…'; }
 jget('/api/store/cancel').then(function(r){
  if(r.job){ JOB=r.job; renderJob(); }
  if(!r.ok){ toast(r.error||'取消失败'); pollJob(); return; }
  if(JOB&&JOB.state==='running'){ pollJob(); }
 }).catch(function(err){
  toast('取消失败：'+err);
  if(b){ b.disabled=false; }
  if(JOB&&JOB.state==='running'){ renderJob(); pollJob(); }
 });
}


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


/* ---------- 启动 ---------- */
load(true);

awInit();
</script>
</body></html>
"""


def render_store(root_key=None, roots=None):
    rk = html.escape(root_key or "card1")
    q = urllib.parse.quote(rk, safe="")
    return (STORE_TPL
            .replace("@@HOME@@", "/?root=" + q)
            .replace("@@LIB@@", "/library?root=" + q)
            .replace("@@THEME@@", "/themes?root=" + q)
            .replace("@@MEDIA@@", "/media?root=" + q))
