#!/usr/bin/env python3
"""主题管理（BananaThemes 主题库）—— CananaFileManager 网页端模块。

在线主题列表来自 BananaThemes 网站（https://zjz1012.github.io/BananaThemes/index.json）。
「下载安装」与「导入本地主题」都会在临时目录下载 / 接收 ZIP，校验后直接解压覆盖到
/data/banana/themes/（主题 JSON + 资源文件），ZIP 压缩包不会保存在掌机主题库里。
「下载安装」会写入 /data/banana/settings.conf 的 theme = user:<入口名> 并立即让掌机主菜单重新加载
（向 banana-ui 发 SIGINT，由 init 的 respawn 马上重启菜单）；「导入本地主题」只安装登记，
不会自动切换当前主题，需在本地主题列表点「应用主题」。
本地主题库只读取 /data/banana/themes/ 根目录的主题 JSON 文件（每个 JSON 即一个已安装主题），
「应用主题」只切换 theme 设置并立即刷新主菜单；「删除」移除该主题的 JSON 与它安装的文件；
「恢复默认」把 theme 还原为默认（dark），不会删除已安装的主题文件。
默认主题 Banana Dusk 随应用打包（default-theme/），首次启动自动解压到 /data/banana/themes，
不可删除。旧版主题库里的主题 ZIP（data/theme 与 /data/banana/themes）首次启动会自动解压安装并移除 ZIP。

页面：
  /themes?root=...           主题管理页（在线主题 + 主题库 + 导入 + 恢复默认）
接口（都返回 JSON）：
  /api/themes/index          在线主题列表（读网站 index.json，失败回退缓存）
  /api/themes/local          主题库 /data/banana/themes 的已安装主题（读根目录 JSON）+ 当前应用状态
  /api/themes/download?id=   下载并安装网站上的某个主题：临时 ZIP 校验后自动解压覆盖，立即应用，ZIP 随即删除
  /api/themes/delete?file=   删除主题库里的某个主题（入口 JSON 文件名）及其安装的文件
  /api/themes/apply?file=    应用已安装的主题 JSON：写入主题设置并立即刷新主菜单
  /api/themes/restore        恢复默认主题设置并立即刷新主菜单（保留已安装的主题文件）
  POST /api/themes/import?name=...   请求体为 ZIP 字节，校验后自动解压覆盖安装（不自动应用主题）
胖头鱼魔改主题包（Edge 3D）：ZIP 根目录主题 JSON 含 "edge3d": {"dir": "edge3d", "version": ...}，
负载目录是 Edge 3D 应用。导入时校验 SHA256SUMS 并安装到 /data/store/apps/edge-3d（注册 Apps 开关），
主题库只写入口标记 JSON + 图标预览；「应用主题」不写 theme 设置，改为切换主菜单到 Edge 3D；
「恢复默认」若当前在 Edge 3D 则先切回原版。
"""
import hashlib
import html
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile

SELF_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("CFM_DIR") or SELF_DIR
THEME_DEST = os.environ.get("CFM_THEME_DEST") or "/data/banana/themes"
# 本地主题库（主题 ZIP）与解压目标合一：/data/banana/themes，可直接用文件管理器/SSH 往里放 ZIP
LIB_DIR = os.environ.get("CFM_THEME_LIB") or THEME_DEST
# 旧版主题库（data/theme）只迁移 ZIP，applied.json 等状态文件留在 CFM 数据目录
LEGACY_LIB_DIR = os.path.abspath(os.path.join(STATE_DIR, "theme"))
CACHE_DIR = os.path.abspath(os.path.join(STATE_DIR, "theme-cache"))
TMP_DIR = os.path.join(CACHE_DIR, "tmp")   # 下载 / 上传的临时 ZIP（解压安装后立即删除，不进主题库）
INDEX_CACHE = os.path.join(CACHE_DIR, "index.json")
MANIFEST = os.path.join(LEGACY_LIB_DIR, "applied.json")
SITE_URL = "https://zjz1012.github.io/BananaThemes/"
INDEX_URL = os.environ.get("CFM_THEME_INDEX") or (SITE_URL + "index.json")
SETTINGS_CONF = os.environ.get("CFM_THEME_SETTINGS") or "/data/banana/settings.conf"
UA = "CananaFileManager/1.0.26"
MAX_ZIP = 64 << 20            # 单个主题包上限（网站投稿规范：单主题文件总量最多 64 MiB）
MAX_UNZIP = 96 << 20          # 解压后总量上限
MAX_FILES = 4000
# 合集包（多级嵌套 ZIP，如「合集套合集」）：递归扫描内部主题 ZIP 并暂存等待勾选
MAX_NEST_DEPTH = 4            # 最多向下展开几层 ZIP
MAX_NEST_ITEMS = 200          # 一次合集包最多列出的主题数
MAX_NEST_BYTES = 256 << 20    # 递归读取内层 ZIP 的累计字节上限（防压缩炸弹）
IMPORT_STAGE_DIR = os.path.join(CACHE_DIR, "import")   # 合集包解出的待选主题临时目录（TTL 清理）
# 胖头鱼魔改主题包（Edge 3D）：ZIP 根目录主题 JSON 带 "edge3d": {"dir":"edge3d",...}，
# 负载目录是 Edge 3D 应用（banana-ui* / control.py / edge-session ...）。导入时安装到 EDGE_APP，
# 「应用主题」触发切换 Edge 3D 界面；「恢复默认」切回原版。
EDGE_APP = os.environ.get("CFM_EDGE_APP") or "/data/store/apps/edge-3d"
EDGE_STATE = os.environ.get("CFM_EDGE_STATE") or "/run/banana/edge-3d"
EDGE_SESSION = os.environ.get("CFM_EDGE_SESSION") or "/usr/bin/banana-ui-session"
EDGE_PROGS = ("banana-ui", "banana-ui-cn", "banana-ui-stock")
EDGE_PREVIEW = "Edge3D-preview.png"
IMPORT_STAGE_TTL = 1800
MIRRORS = [u.strip() for u in (os.environ.get("CFM_THEME_MIRRORS") if os.environ.get("CFM_THEME_MIRRORS") is not None else "https://gh-proxy.com/,https://ghfast.top/").split(",") if u.strip()]
# GitHub Pages（Fastly）官方 IP：掌机 DNS 给出的节点时快时慢 / 偶发连不上，
# 下载时轮询这些 IP（curl --resolve 只换连接地址，TLS 证书与 Host 不变），哪个通用哪个。
GH_PAGES_IPS = [x.strip() for x in (os.environ.get("CFM_THEME_IPS") if os.environ.get("CFM_THEME_IPS") is not None
                                    else "185.199.110.153,185.199.108.153,185.199.109.153,185.199.111.153").split(",") if x.strip()]
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# 在线索引缓存有效期（秒）：有效期内直接用缓存，不重复联网；点「刷新在线列表」仍强制联网
try:
    INDEX_TTL = int(os.environ.get("CFM_THEME_INDEX_TTL") or 180)
except ValueError:
    INDEX_TTL = 180
# 主题包下载 / 索引联网都串行化：多标签页或连续点击时排队执行，不会并发抢带宽、抢同一个临时文件
_DL_LOCK = threading.Lock()
_INDEX_LOCK = threading.Lock()
# 默认主题：随应用打包的 Banana Dusk（default-theme/），自动预置进 /data/banana/themes 主题库，不可删除
DEFAULT_THEME_ID = "banana-dusk"
DEFAULT_THEME_ENTRY = "banana-dusk.json"
DEFAULT_THEME_FILE = "banana-dusk-1.0.0-58ab6609edaf.zip"
BUNDLED_THEME = os.path.join(SELF_DIR, "default-theme", DEFAULT_THEME_FILE)


# ---------- 基础工具 ----------
def _clean_entry(name):
    """规范化主题入口 JSON 文件名（不需要文件存在）；非法返回空串。"""
    n = os.path.basename((name or "").replace("\\", "/")).strip()
    n = re.sub(r'[\x00-\x1f<>:"|?*]', "_", n)
    if not n or n in (".", "..") or n.startswith(".") or not n.lower().endswith(".json") or len(n) > 140:
        return ""
    return n


def _entry_name(name):
    n = _clean_entry(name)
    return n if (n and os.path.isfile(os.path.join(LIB_DIR, n))) else ""


def _entry_path(name):
    n = _entry_name(name)
    return (n, os.path.join(LIB_DIR, n)) if n else ("", "")


def _read_theme_json(path):
    try:
        if os.path.getsize(path) > (1 << 20):
            return None
        with open(path, "rb") as f:
            d = _json_relaxed(f.read().decode("utf-8", "replace"))
        if isinstance(d, dict) and ("screens" in d or "colors" in d or "base" in d or "accent" in d or "name" in d):
            return d
    except Exception:
        pass
    return None


def _theme_meta_from_json(path, entry="", d=None):
    """读取 /data/banana/themes 根目录的主题 JSON：返回与 _theme_meta_from_zip 类似的元数据。
    可选传入已解析的 d（批量列表时避免重复读同一文件）。"""
    info = {"ok": False, "entry": entry or os.path.basename(path), "id": "", "name": "", "author": "",
            "description": "", "type": "", "base": "", "accent": "", "version": "", "size": 0, "mtime": 0,
            "edge3d": False, "error": ""}
    d = _read_theme_json(path) if d is None else d
    if d is None:
        info["error"] = "不是有效的 BananaOS 主题 JSON（缺少 name / colors / screens）"
        return info
    try:
        info["size"] = os.path.getsize(path)
        info["mtime"] = int(os.path.getmtime(path))
    except OSError:
        pass
    n = info["entry"]
    info["ok"] = True
    info["id"] = n[:-5] if n.lower().endswith(".json") else n
    info["name"] = str(d.get("name") or info["id"])
    info["author"] = str(d.get("author") or "")
    info["description"] = str(d.get("description") or "")
    info["base"] = str(d.get("base") or "")
    _ac = d.get("accent")
    info["accent"] = str(_ac if isinstance(_ac, str) else ((_ac or {}).get("base") if isinstance(_ac, dict) else "") or "")
    info["version"] = str(d.get("version") or "")
    if isinstance(d.get("edge3d"), dict):
        info["edge3d"] = True
        info["type"] = "edge3d"
    else:
        info["type"] = "layout" if "screens" in d else "color"
    return info


def _rel_inside(rel, base=None):
    """相对路径规范化并确认确实位于主题目录内且是普通文件；返回规范相对路径或空串。"""
    base_real = os.path.realpath(base or LIB_DIR)
    try:
        rel = str(rel or "").replace("\\", "/").strip().lstrip("./").lstrip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            return ""
        fp = os.path.join(base_real, *parts)
        if not os.path.isfile(fp) or not os.path.realpath(fp).startswith(base_real + os.sep):
            return ""
        return "/".join(parts)
    except OSError:
        return ""


def _norm_rel(rel):
    """轻量相对路径规范化（不做 realpath，批量扫描时用）：去掉空段与 ./，拒绝 ..；非法返回空串。"""
    rel = str(rel or "").replace("\\", "/").strip().lstrip("./").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return ""
    return "/".join(parts)


def _preview_candidates(entry, m=None):
    """主题可作预览的图片相对路径列表（优先 manifest 登记的文件；没有记录时按同名前缀兜底扫描）。"""
    out = []
    if m is None:
        m = _load_manifest()
    rec = (m.get("installed") or {}).get(entry) or {}
    for f in (rec.get("files") or []):
        r = _norm_rel(f)
        if (r and r.lower().endswith(_PREVIEW_EXT) and r not in out
                and os.path.isfile(os.path.join(LIB_DIR, *r.split("/")))):
            out.append(r)
    if not out:
        # 没有安装记录（手动放进主题目录的文件）：只收与本主题同名的顶层目录 / 同前缀文件名的图片，避免串到别的主题
        stem = entry[:-5].lower() if entry.lower().endswith(".json") else entry.lower()
        try:
            for root, dirs, names in os.walk(LIB_DIR):
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                relroot = os.path.relpath(root, LIB_DIR).replace("\\", "/")
                if relroot != ".":
                    top = relroot.split("/")[0].lower()
                    if not (stem.startswith(top) or top.startswith(stem.split("-")[0])):
                        dirs[:] = []
                        continue
                for n in names:
                    if not n.lower().endswith(_PREVIEW_EXT) or n.startswith("."):
                        continue
                    if relroot == "." and not n.lower().startswith(stem):
                        continue
                    r = _norm_rel(os.path.relpath(os.path.join(root, n), LIB_DIR))
                    if r and r not in out and os.path.isfile(os.path.join(LIB_DIR, *r.split("/"))):
                        out.append(r)
        except OSError:
            pass
    return out


def _pick_fs_preview(entry, which="top", d=None, m=None, files=None):
    """在已解压的主题文件里挑预览图，返回相对 /data/banana/themes 的路径（没有返回空串）。
    which="top" 取卡片主预览（上屏优先）；which="bottom" 取主题 JSON 的 preview_bottom / 下屏截图，找不到不兜底。
    可选参数 d（已解析的主题 JSON）、m（已读取的 manifest）、files（_preview_candidates 结果）供批量列表复用。"""
    if d is None:
        d = _read_theme_json(os.path.join(LIB_DIR, entry)) or {}
    if files is None:
        files = _preview_candidates(entry, m)
    if not files:
        return ""

    def resolve(ref):
        ref = str(ref or "").replace("\\", "/").strip().lstrip("./").lstrip("/")
        if not ref or ".." in ref.split("/"):
            return ""
        hit = _rel_inside(ref)
        if hit:
            return hit
        cands = [f for f in files if f == ref or f.endswith("/" + ref)]
        return sorted(cands, key=len)[0] if cands else ""

    if which == "bottom":
        for key in ("preview_bottom", "previewBottom", "preview_bot", "previewBot", "preview_bottom_image", "bottom_preview"):
            hit = resolve(d.get(key))
            if hit:
                return hit
        for key in ("preview", "previews"):
            v = d.get(key)
            if isinstance(v, dict):
                for k in ("bottom", "bot", "home_bottom", "homeBot", "bottom_screen"):
                    hit = resolve(v.get(k))
                    if hit:
                        return hit
        try:
            infos_b = [(f, os.path.getsize(os.path.join(LIB_DIR, *f.split("/")))) for f in files]
        except OSError:
            infos_b = []
        hits = [x for x in infos_b if ("bot" in x[0].rsplit("/", 1)[-1].lower() or "bottom" in x[0].rsplit("/", 1)[-1].lower())]
        if hits:
            hits.sort(key=lambda x: (0 if any(w in x[0].rsplit("/", 1)[-1].lower() for w in ("preview", "thumb", "screenshot", "shot")) else 1, -x[1]))
            return hits[0][0]
        return ""

    for key in ("preview", "preview_top", "previewTop", "preview_image", "thumbnail", "thumb", "cover"):
        v = d.get(key)
        if isinstance(v, dict):
            v = v.get("top") or v.get("home") or v.get("bottom") or ""
        hit = resolve(v) if isinstance(v, str) else ""
        if hit:
            return hit
    for key in ("screenshots", "shots"):
        vs = d.get(key)
        if isinstance(vs, str):
            vs = [vs]
        if isinstance(vs, dict):
            vs = list(vs.values())
        if isinstance(vs, list):
            for v in vs:
                if isinstance(v, dict):
                    v = v.get("top") or v.get("src") or v.get("path") or ""
                hit = resolve(v) if isinstance(v, str) else ""
                if hit:
                    return hit
    try:
        infos = [(f, os.path.getsize(os.path.join(LIB_DIR, *f.split("/")))) for f in files]
    except OSError:
        infos = []
    base_hint = str(d.get("base") or "").lower()

    def bname(f):
        return f.rsplit("/", 1)[-1].lower()

    def named(pred):
        hits = [x for x in infos if pred(bname(x[0]))]
        if not hits:
            return ""
        hits.sort(key=lambda x: (0 if (not base_hint or base_hint in bname(x[0])) else 1,
                                 0 if ("top" in bname(x[0]) or "home" in bname(x[0])) else 1, -x[1]))
        return hits[0][0]

    for pred in (lambda b: "preview" in b or "thumb" in b or "screenshot" in b or b.startswith("shot"),
                 lambda b: "home-top" in b or "home_top" in b or ("home" in b and ("top" in b or "screen" in b))):
        hit = named(pred)
        if hit:
            return hit
    bg = d.get("background")
    if isinstance(bg, dict):
        for k in ("top", "bottom"):
            hit = resolve(bg.get(k))
            if hit:
                return hit
    logo = d.get("logo")
    if isinstance(logo, str):
        hit = resolve(logo)
        if hit:
            return hit

    def plain(f):
        low = "/" + f.lower()
        if any(seg in low for seg in ("/icons/", "/ui/", "/icon/", "/__macosx/")):
            return False
        try:
            return os.path.getsize(os.path.join(LIB_DIR, *f.split("/"))) >= 4096
        except OSError:
            return False

    rest = [x for x in infos if plain(x[0])]
    if rest:
        rest.sort(key=lambda x: -x[1])
        return rest[0][0]
    return ""


_BOOT = {"busy": False}


def _extract_zip_record(m, zip_path, source):
    """把主题 ZIP 解压安装到 THEME_DEST，并在 manifest 里登记该主题拥有的文件（用于删除 / 预览）。"""
    meta = _theme_meta_from_zip(zip_path)
    if not meta.get("ok"):
        return meta
    written = _safe_extract(zip_path, THEME_DEST)
    entry = meta.get("entry") or ""
    stem = meta.get("id") or ""
    _mark_installed(m, entry, written, name=meta.get("name") or "", source=source,
                    theme_value=("user:" + stem) if stem else "")
    return meta


def _migrate_installed_themes():
    """把旧版主题库里的 ZIP（data/theme 与 /data/banana/themes）自动解压安装并删除 ZIP。"""
    m = _load_manifest()
    zips = []
    try:
        zips += [os.path.join(LEGACY_LIB_DIR, n) for n in sorted(os.listdir(LEGACY_LIB_DIR))
                 if n.lower().endswith(".zip") and not n.startswith(".") and os.path.isfile(os.path.join(LEGACY_LIB_DIR, n))]
    except OSError:
        pass
    try:
        zips += [os.path.join(LIB_DIR, n) for n in sorted(os.listdir(LIB_DIR))
                 if n.lower().endswith(".zip") and not n.startswith(".") and os.path.isfile(os.path.join(LIB_DIR, n))]
    except OSError:
        pass
    changed = False
    for zp in zips:
        try:
            meta = _extract_zip_record(m, zp, "migrate")
            if meta.get("ok"):
                os.remove(zp)
                changed = True
        except Exception:
            pass
    if changed:
        _write_manifest(m)


def _ensure_dirs():
    os.makedirs(LIB_DIR, exist_ok=True)
    os.makedirs(LEGACY_LIB_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    os.makedirs(TMP_DIR, exist_ok=True)
    if _BOOT["busy"]:
        return
    _BOOT["busy"] = True
    try:
        _cleanup_stale_imports()
        _migrate_installed_themes()
        _ensure_default_theme()
    finally:
        _BOOT["busy"] = False


def _is_default_meta(meta):
    """主题元数据是否属于默认主题（按入口 JSON 名 / 主题 id 判断，网站换版本文件名也能认出）。"""
    return bool(meta) and (meta.get("id") == DEFAULT_THEME_ID or meta.get("entry") == DEFAULT_THEME_ENTRY)


def _is_default_theme(path):
    if not path or not os.path.isfile(path):
        return False
    if os.path.basename(path) == DEFAULT_THEME_FILE:
        return True
    return _is_default_meta(_theme_meta_from_zip(path))


def _find_default_theme():
    """主题库里已有的默认主题 ZIP 路径；没有返回空字符串。"""
    p = os.path.join(LIB_DIR, DEFAULT_THEME_FILE)
    if os.path.isfile(p):
        return p
    try:
        names = sorted(n for n in os.listdir(LIB_DIR)
                       if n.lower().endswith(".zip") and not n.startswith(".") and os.path.isfile(os.path.join(LIB_DIR, n)))
    except OSError:
        names = []
    for n in names:
        q = os.path.join(LIB_DIR, n)
        if _is_default_meta(_theme_meta_from_zip(q)):
            return q
    return ""


def _ensure_default_theme():
    """默认主题随应用打包；主题库里没有它的入口 JSON 时自动解压安装到 /data/banana/themes。"""
    p = os.path.join(LIB_DIR, DEFAULT_THEME_ENTRY)
    if os.path.isfile(p):
        return p
    if not os.path.isfile(BUNDLED_THEME):
        return ""
    try:
        written = _safe_extract(BUNDLED_THEME, THEME_DEST)
    except Exception:
        return ""
    m = _load_manifest()
    _mark_installed(m, DEFAULT_THEME_ENTRY, written, name="Banana Dusk", source="bundled",
                    theme_value="user:" + DEFAULT_THEME_ID)
    _write_manifest(m)
    return p if os.path.isfile(p) else ""


def _site_base():
    return INDEX_URL.rsplit("/", 1)[0] + "/"


def _human(n):
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "?"
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0
    return "?"


def _safe_lib_name(name):
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = re.sub(r'[\x00-\x1f<>:"|?*]', "_", name)
    if not name or name in (".", "..") or name.startswith("."):
        return ""
    if not name.lower().endswith(".zip"):
        name += ".zip"
    if len(name) > 140:
        stem = name[:-4][:120]
        name = stem + ".zip"
    return name


def _lib_path(name):
    n = _safe_lib_name(name)
    if not n:
        return ""
    p = os.path.join(LIB_DIR, n)
    return p if os.path.isfile(p) else ""


def _cache_write(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp-%d" % os.getpid()
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        pass


def _cache_read(path, limit=8 << 20):
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= limit:
            with open(path, "rb") as f:
                return f.read()
    except OSError:
        pass
    return None


def _curl_bytes(url, timeout=20, limit=8 << 20):
    for extra in (["-4", "--http1.1"], []):
        try:
            r = subprocess.run(
                ["curl", "-fsSL", "--max-time", str(timeout), "-A", UA] + extra + [url],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout + 8,
            )
            if r.returncode == 0 and r.stdout:
                if len(r.stdout) <= limit:
                    return r.stdout
                return None
        except Exception:
            pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(limit + 1)
            return data if len(data) <= limit else None
    except Exception:
        return None


def _theme_proxy():
    """可选下载代理：环境变量 CFM_THEME_PROXY，或 CFM 数据目录 data/theme-proxy.txt 第一行（如 http://192.168.5.19:7890）。
    配了就先走代理（局域网里电脑开的 Clash / 代理），代理不通的轮次自动回落到直连多节点。"""
    p = (os.environ.get("CFM_THEME_PROXY") or "").strip()
    if p:
        return p
    try:
        with open(os.path.join(STATE_DIR, "theme-proxy.txt"), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
    except OSError:
        pass
    return ""


def _curl_ip_args(url, ip):
    """给 github.io 地址指定连接 IP（仅用于 github.io，其他域名忽略）。"""
    if not ip:
        return []
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except Exception:
        return []
    if not host.endswith(".github.io"):
        return []
    return ["--resolve", "%s:443:%s" % (host, ip)]


def _curl_file(url, dest, timeout=600, resume=True, ip=None, proxy=None):
    """下载到 dest；dest 已有部分内容且 resume=True 时用 curl -C - 断点续传。
    不限制总时长太短（大文件在掌机慢网下要几分钟），靠低速超时识别卡死：连接 10 秒、30 秒平均低于 512B/s 才放弃。
    ip 非空且是 github.io 时用 --resolve 直连指定 GitHub Pages IP（相当于镜像节点）。
    返回 curl 退出码（0 成功；33/36 等可能已续传完，调用方以文件大小为准）。"""
    cmd = ["curl", "-sSL", "--fail", "--http1.1", "-4", "--connect-timeout", "10",
           "--speed-limit", "512", "--speed-time", "30", "--max-time", str(timeout),
           "-A", UA]
    if proxy:
        cmd += ["--proxy", proxy]
    else:
        cmd += _curl_ip_args(url, ip)
    cmd += ["-o", dest]
    if resume and os.path.isfile(dest) and os.path.getsize(dest) > 0:
        cmd += ["-C", "-"]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout + 15)
        return r.returncode
    except Exception:
        return -1


# ---------- 主题包元数据 ----------
def _strip_comments(txt):
    out = []
    i, n = 0, len(txt)
    in_str = False
    esc = False
    while i < n:
        c = txt[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and txt[i + 1] == "/":
            j = txt.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and txt[i + 1] == "*":
            j = txt.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(c)
        i += 1
    s = "".join(out)
    s = re.sub(r",\s*([}\]])", r"\1", s)
    return s


def _json_relaxed(txt):
    # 先按标准 JSON 解析：主题 JSON 绝大多数没有注释，省掉逐字符扫描（360KB 文件在掌机上可省 ~0.3s）
    try:
        return json.loads(txt)
    except Exception:
        pass
    try:
        return json.loads(_strip_comments(txt))
    except Exception:
        return None


_PREVIEW_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_PREVIEW_CT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}


def _pick_zip_preview(path, which="top"):
    """在主题 ZIP 里挑一张最适合当预览图的图片，没有返回空字符串。
    优先级：主题 JSON 写的 preview / 截图字段 → 文件名像 preview / 截图（*home-top* 等）→
    主题背景图 background.top / bottom → logo → 包内最大的一张普通图（跳过 icons/ ui/ 图标目录）。"""
    try:
        with zipfile.ZipFile(path) as z:
            infos = [zi for zi in z.infolist()
                     if not zi.is_dir() and zi.filename.lower().endswith(_PREVIEW_EXT) and not zi.filename.startswith("__MACOSX/")]
            if not infos:
                return ""
            by_name = {zi.filename: zi for zi in infos}

            def resolve(ref):
                ref = str(ref or "").replace("\\", "/").strip().lstrip("./").lstrip("/")
                if not ref or ".." in ref.split("/"):
                    return ""
                if ref in by_name:
                    return ref
                cands = [n for n in by_name if n.endswith("/" + ref)]
                return sorted(cands, key=len)[0] if cands else ""

            d = None
            for n in z.namelist():
                if "/" in n or not n.lower().endswith(".json"):
                    continue
                try:
                    zi = z.getinfo(n)
                    if zi.file_size > (1 << 20):
                        continue
                    cand = _json_relaxed(z.read(n).decode("utf-8", "replace"))
                except Exception:
                    continue
                if isinstance(cand, dict) and ("screens" in cand or "colors" in cand or "base" in cand or "name" in cand):
                    d = cand
                    if "screens" in cand or "colors" in cand:
                        break
            # 1) 主题 JSON 明确写的预览 / 截图
            if isinstance(d, dict):
                if which == "bottom":
                    for key in ("preview_bottom", "previewBottom", "preview_bot", "previewBot", "preview_bottom_image", "bottom_preview"):
                        hit = resolve(d.get(key))
                        if hit:
                            return hit
                    for key in ("preview", "previews"):
                        v = d.get(key)
                        if isinstance(v, dict):
                            for k in ("bottom", "bot", "home_bottom", "homeBot", "bottom_screen"):
                                hit = resolve(v.get(k))
                                if hit:
                                    return hit
                else:
                    for key in ("preview", "preview_top", "previewTop", "preview_image", "thumbnail", "thumb", "cover"):
                        v = d.get(key)
                        if isinstance(v, dict):
                            v = v.get("top") or v.get("home") or v.get("bottom") or ""
                        hit = resolve(v) if isinstance(v, str) else ""
                        if hit:
                            return hit
                for key in ("screenshots", "shots"):
                    vs = d.get(key)
                    if isinstance(vs, str):
                        vs = [vs]
                    if isinstance(vs, dict):
                        vs = list(vs.values())
                    if isinstance(vs, list):
                        for v in vs:
                            if isinstance(v, dict):
                                v = v.get("top") or v.get("src") or v.get("path") or ""
                            hit = resolve(v) if isinstance(v, str) else ""
                            if hit:
                                return hit

            def bname(zi):
                return zi.filename.rsplit("/", 1)[-1].lower()

            def fsize(zi):
                return zi.file_size or 0

            base_hint = str(d.get("base") or "").lower() if isinstance(d, dict) else ""

            def named(pred):
                hits = [zi for zi in infos if pred(bname(zi))]
                if not hits:
                    return ""
                # 先挑和主题 base（dark / light）一致的文件名（如 Glass dark 选 dark-home-top），再挑上屏 / 主界面，最后大的优先
                hits.sort(key=lambda zi: (0 if (not base_hint or base_hint in bname(zi)) else 1,
                                          0 if ("top" in bname(zi) or "home" in bname(zi)) else 1,
                                          -fsize(zi)))
                return hits[0].filename

            if which == "bottom":
                hits = [zi for zi in infos if ("bot" in bname(zi) or "bottom" in bname(zi))]
                if hits:
                    hits.sort(key=lambda zi: (0 if any(w in bname(zi) for w in ("preview", "thumb", "screenshot", "shot")) else 1, -fsize(zi)))
                    return hits[0].filename
                return ""

            # 2) 文件名像预览 / 截图 / 主界面的图
            hit = named(lambda b: ("preview" in b or "thumb" in b or "screenshot" in b or b.startswith("shot")))
            if hit:
                return hit
            hit = named(lambda b: "home-top" in b or "home_top" in b or ("home" in b and ("top" in b or "screen" in b)))
            if hit:
                return hit

            # 3) 主题 JSON 的背景图（上屏优先）、logo
            if isinstance(d, dict):
                bg = d.get("background")
                if isinstance(bg, dict):
                    for k in ("top", "bottom"):
                        hit = resolve(bg.get(k))
                        if hit:
                            return hit
                hit = resolve(d.get("logo"))
                if hit:
                    return hit

            # 4) 兜底：包内最大的一张普通图（跳过 icons/ ui/ 之类的小图标目录）
            def plain(zi):
                low = "/" + zi.filename.lower()
                if any(seg in low for seg in ("/icons/", "/ui/", "/icon/", "/__macosx/")):
                    return False
                return fsize(zi) >= 4096

            rest = [zi for zi in infos if plain(zi)]
            if rest:
                rest.sort(key=lambda zi: -fsize(zi))
                return rest[0].filename
    except Exception:
        pass
    return ""


def _theme_meta_from_zip(path):
    """读取主题 ZIP 根目录的入口 JSON：返回 {ok, entry, id, name, type, base, version, size, error}"""
    info = {"ok": False, "entry": "", "id": "", "name": "", "author": "", "description": "", "type": "", "base": "",
            "version": "", "size": os.path.getsize(path), "edge3d": False, "edge3d_dir": "", "edge3d_version": "", "error": ""}
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            roots = [n for n in names if "/" not in n and n.lower().endswith(".json")]
            if not roots:
                info["error"] = "压缩包里没有根目录的主题 JSON（应直接解压到 banana/themes/）"
                return info
            best = None
            for n in roots:
                try:
                    zi = z.getinfo(n)
                    if zi.file_size > (1 << 20):
                        continue
                    raw = z.read(n).decode("utf-8", "replace")
                except Exception:
                    continue
                d = _json_relaxed(raw)
                looks = isinstance(d, dict) and ("screens" in d or "colors" in d or "base" in d or "accent" in d or "name" in d)
                if looks:
                    best = (n, raw, d)
                    if "name" in d or "screens" in d:
                        break
            if best is None:
                info["error"] = "压缩包根目录的 JSON 不像 BananaOS 主题（缺少 name / colors / screens）"
                return info
            n, raw, d = best
            info["ok"] = True
            info["entry"] = n
            info["id"] = n[:-5]
            info["name"] = str(d.get("name") or n[:-5])
            info["author"] = str(d.get("author") or "")
            info["description"] = str(d.get("description") or "")
            info["base"] = str(d.get("base") or "")
            info["version"] = str(d.get("version") or "")
            if isinstance(d.get("edge3d"), dict):
                info["edge3d"] = True
                info["edge3d_dir"] = str(d["edge3d"].get("dir") or "edge3d").replace("\\", "/").strip("/") or "edge3d"
                info["edge3d_version"] = str(d["edge3d"].get("version") or "")
                info["type"] = "edge3d"
            else:
                info["type"] = "layout" if "screens" in d else "color"
            # 资源清单：根目录的文件夹与文件
            info["has_folder"] = any("/" in x for x in names)
            # 包内适合当预览图的图片（首页截图 / 背景图等），没有为空
            info["preview_entry"] = _pick_zip_preview(path)
            info["preview_bottom_entry"] = _pick_zip_preview(path, "bottom")
            return info
    except zipfile.BadZipFile:
        info["error"] = "不是有效的 ZIP 文件"
    except Exception as e:
        info["error"] = "读取失败：%s" % e
    return info


def _load_index(force=False):
    """读网站在线索引：成功写缓存；失败用缓存。返回 (data, from_cache, error)。
    非强制时，缓存不超过 INDEX_TTL 秒就直接用，不联网。"""
    _ensure_dirs()
    with _INDEX_LOCK:
        if not force:
            raw = _cache_read(INDEX_CACHE)
            if raw:
                try:
                    age = time.time() - os.path.getmtime(INDEX_CACHE)
                except OSError:
                    age = 1e12
                if age <= INDEX_TTL:
                    try:
                        d = json.loads(raw.decode("utf-8", "replace"))
                        if isinstance(d, dict) and isinstance(d.get("themes"), list):
                            return d, True, ""
                    except Exception:
                        pass
        err = ""
        data = None
        url = INDEX_URL
        if force:
            url = INDEX_URL + ("&" if "?" in INDEX_URL else "?") + "_=%d" % int(time.time())
        raw = _curl_bytes(url, timeout=20, limit=4 << 20)
        if raw:
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(d, dict) and isinstance(d.get("themes"), list):
                    data = d
                    _cache_write(INDEX_CACHE, raw)
            except Exception as e:
                err = "在线索引解析失败：%s" % e
        else:
            err = "无法连接主题网站（zjz1012.github.io）"
        from_cache = False
        if data is None:
            raw = _cache_read(INDEX_CACHE)
            if raw:
                try:
                    d = json.loads(raw.decode("utf-8", "replace"))
                    if isinstance(d, dict) and isinstance(d.get("themes"), list):
                        data = d
                        from_cache = True
                except Exception:
                    pass
        if data is None:
            return {"schema_version": 1, "themes": []}, False, err
        return data, from_cache, err


def _index_themes(force=False):
    data, from_cache, err = _load_index(force)
    base = _site_base()
    out = []
    for t in data.get("themes") or []:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        dl = str(t.get("download") or "")
        if not dl:
            continue
        url = urllib.parse.urljoin(base, dl)
        # 多源协议：index.json 里可选的 mirrors 数组（如 GitHub Releases 备用下载地址），兼容没有 mirrors 的旧索引
        mirrors = []
        for m in (t.get("mirrors") or []):
            if not isinstance(m, str) or not m.strip():
                continue
            mu = urllib.parse.urljoin(base, m.strip())
            try:
                scheme = urllib.parse.urlsplit(mu).scheme.lower()
            except Exception:
                continue
            if scheme not in ("http", "https") or mu == url or mu in mirrors:
                continue
            mirrors.append(mu)
        prev = str(t.get("preview") or "")
        ptop = urllib.parse.urljoin(base, prev + "home-top.png") if prev else ""
        pbot = urllib.parse.urljoin(base, prev + "home-bot.png") if prev else ""
        out.append({
            "id": str(t.get("id")),
            "name": str(t.get("name") or t.get("id")),
            "author": str(t.get("author") or ""),
            "type": str(t.get("type") or ("layout" if t.get("screens") else "color")),
            "version": str(t.get("version") or ""),
            "description": str(t.get("description") or ""),
            "license": str(t.get("license") or ""),
            "size": int(t.get("size") or 0),
            "sha256": str(t.get("sha256") or "").lower(),
            "entry": str(t.get("entry") or (str(t.get("id") or "") + ".json")),
            "url": url,
            "mirrors": mirrors,
            "zip": os.path.basename(urllib.parse.urlparse(url).path),
            "preview_top": ptop,
            "preview_bot": pbot,
        })
    out.sort(key=lambda x: (0 if x["type"] == "color" else 1, x["name"].lower()))
    return out, from_cache, err


def _load_manifest():
    out = {"files": [], "active": None, "orig_theme": "", "theme_value": "", "installed": {}}
    try:
        with open(MANIFEST, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            out["files"] = list(d.get("files") or [])
            out["active"] = d.get("active")
            out["orig_theme"] = str(d.get("orig_theme") or "")
            out["theme_value"] = str(d.get("theme_value") or "")
            if isinstance(d.get("installed"), dict):
                out["installed"] = {str(k): v for k, v in d["installed"].items() if isinstance(v, dict)}
    except Exception:
        pass
    return out


def _write_manifest(m):
    os.makedirs(LEGACY_LIB_DIR, exist_ok=True)
    tmp = MANIFEST + ".tmp-%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    os.replace(tmp, MANIFEST)


def _save_manifest(m):
    _ensure_dirs()
    _write_manifest(m)


def _mark_installed(m, entry, files, name="", source="", theme_value=""):
    """在 manifest.installed 里登记某个主题入口 JSON 拥有的解压文件（多次安装累计合并）。"""
    if not entry:
        return {}
    inst = m.setdefault("installed", {})
    rec = dict(inst.get(entry) or {})
    merged = list(rec.get("files") or [])
    seen = set(merged)
    for f in files or []:
        f = str(f).replace("\\", "/").lstrip("/")
        if f and f not in seen:
            merged.append(f)
            seen.add(f)
    rec["files"] = merged
    if name:
        rec["name"] = name
    if source:
        rec["source"] = source
    if theme_value:
        rec["theme"] = theme_value
    inst[entry] = rec
    return rec


def _save_manifest(m):
    _ensure_dirs()
    tmp = MANIFEST + ".tmp-%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    os.replace(tmp, MANIFEST)


_LOCAL_LOCK = threading.Lock()
_LOCAL_CACHE = {"key": None, "data": None}


def _list_theme_names():
    try:
        return sorted([n for n in os.listdir(LIB_DIR)
                       if n.lower().endswith(".json") and not n.startswith(".")
                       and os.path.isfile(os.path.join(LIB_DIR, n))], key=lambda x: x.lower())
    except OSError:
        return []


def _local_sig(names):
    """主题库签名：主题 JSON 的文件名 + mtime_ns + size、manifest、在线索引缓存、主题目录本身的 stat。
    任一主题增删改 / 安装 / 应用切换都会让签名变化，本地列表缓存随之失效。"""
    sig = [LIB_DIR, tuple(names)]
    for path in (MANIFEST, INDEX_CACHE):
        try:
            st = os.stat(path)
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((0, 0))
    for n in names:
        try:
            st = os.stat(os.path.join(LIB_DIR, n))
            sig.append((n, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((n, 0, 0))
    return tuple(sig)


def _local_list():
    """本地主题库：只读取 /data/banana/themes 根目录的主题 JSON（每个 JSON 就是一套已安装主题）。
    结果按主题库签名缓存，主题文件 / manifest / 索引缓存没变时直接返回，不重复解析大 JSON 和逐个探测文件。"""
    _ensure_dirs()
    _cleanup_stale_parts()
    with _LOCAL_LOCK:
        names = _list_theme_names()
        sig = _local_sig(names)
        if _LOCAL_CACHE.get("key") == sig and _LOCAL_CACHE.get("data") is not None:
            return _LOCAL_CACHE["data"]
        data = _local_build(names)
        _LOCAL_CACHE["key"] = sig
        _LOCAL_CACHE["data"] = data
        return data


def _local_build(names):
    m = _load_manifest()
    active = m.get("active") or {}
    installed = m.get("installed") or {}
    index_by_entry = {}
    try:
        raw = _cache_read(INDEX_CACHE)
        if raw:
            base = _site_base()
            for t in (json.loads(raw.decode("utf-8", "replace")).get("themes") or []):
                if not isinstance(t, dict) or not t.get("id"):
                    continue
                ent = str(t.get("entry") or (str(t["id"]) + ".json"))
                prev = str(t.get("preview") or "")
                index_by_entry[ent] = {
                    "id": str(t.get("id")), "entry": ent, "version": str(t.get("version") or ""),
                    "author": str(t.get("author") or ""), "description": str(t.get("description") or ""),
                    "type": str(t.get("type") or "color"),
                    "ptop": urllib.parse.urljoin(base, prev + "home-top.png") if prev else "",
                    "pbot": urllib.parse.urljoin(base, prev + "home-bot.png") if prev else ""}
    except Exception:
        pass
    out = []
    for n in names:
        p = os.path.join(LIB_DIR, n)
        d = _read_theme_json(p)
        if d is None:
            continue
        meta = _theme_meta_from_json(p, n, d=d)
        if not meta.get("ok"):
            continue
        it = dict(meta)
        rec = installed.get(n) or {}
        it["edge3d"] = bool(meta.get("edge3d") or rec.get("edge3d"))
        it["edge3d_version"] = str(rec.get("edge3d_version") or "")
        total = 0
        for f in (rec.get("files") or []):
            rel = str(f).replace("\\", "/").lstrip("/")
            if not rel or ".." in rel.split("/"):
                continue
            fp = os.path.join(LIB_DIR, *rel.split("/"))
            try:
                if os.path.isfile(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
        if rec.get("edge3d"):
            total = int(rec.get("package_size") or 0) or total
        if total <= 0:
            total = meta.get("size", 0)
        it["file"] = n
        it["size"] = total
        it["size_text"] = _human(total)
        it["mtime"] = int(meta.get("mtime") or 0)
        ix = index_by_entry.get(n)
        it["index_id"] = ix["id"] if ix else ""
        it["index_version"] = ix["version"] if ix else ""
        it["author"] = it.get("author") or (ix["author"] if ix else "")
        it["description"] = it.get("description") or (ix["description"] if ix else "")
        it["type"] = it.get("type") or (ix["type"] if ix else "")
        it["applied"] = bool(active and (active.get("entry") == n or active.get("zip") == n))
        it["default"] = bool(_is_default_meta(it)) or n == DEFAULT_THEME_ENTRY
        it["removable"] = not it["default"]
        it["source"] = str(rec.get("source") or "")
        it["preview_online"] = ix["ptop"] if ix else ""
        # 上 / 下屏预览共用同一份解析结果、manifest 与候选图片清单，避免每个主题重复读 JSON / 扫目录
        pf = _preview_candidates(n, m)
        pe = _pick_fs_preview(n, "top", d=d, m=m, files=pf)
        it["preview_path"] = pe
        it["preview_local"] = ("/api/themes/preview?file=%s&p=%s&v=%d" % (
            urllib.parse.quote(n), urllib.parse.quote(pe), it["mtime"])) if pe else ""
        pbe = _pick_fs_preview(n, "bottom", d=d, m=m, files=pf)
        it["preview_bottom_path"] = pbe
        it["preview_bottom_local"] = ("/api/themes/preview?file=%s&p=%s&v=%d" % (
            urllib.parse.quote(n), urllib.parse.quote(pbe), it["mtime"])) if pbe else ""
        out.append(it)
    out.sort(key=lambda x: (0 if x.get("default") else 1, x["file"].lower()))
    return out, m


# ---------- 下载 / 导入 / 删除 ----------
def _cleanup_stale_parts(max_age=900):
    """清掉下载 / 导入遗留的临时片（*.part，超过 max_age 秒没再写入的才删，不碰正在下的）。"""
    now = time.time()
    for d in (TMP_DIR, LIB_DIR):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if ".part" not in n:
                continue
            p = os.path.join(d, n)
            try:
                if os.path.isfile(p) and now - os.path.getmtime(p) > max_age:
                    os.remove(p)
            except OSError:
                pass
    _cleanup_stale_imports()


def _cleanup_stale_imports(max_age=None):
    """清掉合集包导入暂存目录（超过 TTL 没再操作的才删）。"""
    max_age = IMPORT_STAGE_TTL if max_age is None else max_age
    now = time.time()
    try:
        names = os.listdir(IMPORT_STAGE_DIR)
    except OSError:
        return
    for n in names:
        p = os.path.join(IMPORT_STAGE_DIR, n)
        try:
            if now - os.path.getmtime(p) > max_age:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_theme(theme_id):
    _ensure_dirs()
    theme_id = (theme_id or "").strip()
    if not _ID_RE.match(theme_id):
        return {"ok": False, "error": "主题 ID 无效"}
    # 逐个个下载：别的请求正在下时在这里排队等待，不并发抢带宽 / 临时文件
    with _DL_LOCK:
        return _download_theme_locked(theme_id)


def _human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%d B" % int(n)


def _download_theme_locked(theme_id):
    """下载在线主题到临时目录，校验通过后直接解压覆盖安装并立即应用；ZIP 随即删除，不进主题库。"""
    _ensure_dirs()
    themes, _cached, err = _index_themes(False)
    if not themes and err:
        return {"ok": False, "error": err}
    t = next((x for x in themes if x["id"] == theme_id), None)
    if not t:
        return {"ok": False, "error": "在线索引里没有这个主题：%s" % theme_id}
    if t.get("id") == DEFAULT_THEME_ID or str(t.get("entry") or "") == DEFAULT_THEME_ENTRY:
        # 默认主题随应用预置，始终已安装，不重复下载
        have = _ensure_default_theme()
        if have:
            meta = _theme_meta_from_json(have, DEFAULT_THEME_ENTRY)
            return {"ok": True, "already": True, "file": DEFAULT_THEME_ENTRY, "entry": DEFAULT_THEME_ENTRY,
                    "name": meta.get("name") or t.get("name") or "Banana Dusk", "theme": t}
    entry = _clean_entry(t.get("entry") or (t["id"] + ".json"))
    if entry and os.path.isfile(os.path.join(LIB_DIR, entry)):
        meta = _theme_meta_from_json(os.path.join(LIB_DIR, entry), entry)
        if meta.get("ok"):
            return {"ok": True, "already": True, "file": entry, "entry": entry,
                    "name": meta.get("name") or t.get("name") or entry, "theme": t}
    os.makedirs(TMP_DIR, exist_ok=True)
    zipname = _safe_lib_name(t.get("zip") or (t["id"] + ".zip"))
    final = os.path.join(TMP_DIR, zipname)
    size = int(t.get("size") or 0)
    sha = (t.get("sha256") or "").lower()
    # 已持有下载锁：清掉同名旧临时片（*.part-<pid> 等），保留断点文件 *.part 让重试能接着下
    prefix = zipname + ".part"
    try:
        for f in os.listdir(TMP_DIR):
            if f.startswith(prefix) and f != prefix:
                try:
                    os.remove(os.path.join(TMP_DIR, f))
                except OSError:
                    pass
    except OSError:
        pass
    tmp = final + ".part"
    if not size:
        # 索引没给大小就不敢续传（无法判断已完整），一次下完
        try:
            os.remove(tmp)
        except OSError:
            pass

    def cur_size():
        try:
            return os.path.getsize(tmp) if os.path.isfile(tmp) else 0
        except OSError:
            return 0

    def done_ok():
        """临时文件是否已完整且校验通过。"""
        got = cur_size()
        if got <= 0:
            return False
        if size and got != size:
            return False
        if sha and _sha256_file(tmp) != sha:
            return False
        return not size or got == size or not sha

    # 下载源：主源 GitHub Pages → 索引 mirrors 备用源（GitHub Releases）→ 旧版前置镜像兜底。
    # 各源是同一个主题包（同一份 sha256），临时文件共用：主源下到一半断了，备用源能用 curl -C - 接着下。
    primary = t["url"]
    sources = [(primary, "primary")]
    seen = {primary}
    for m in (t.get("mirrors") or []):
        mu = str(m or "").strip()
        if mu and mu not in seen:
            seen.add(mu)
            sources.append((mu, "mirror"))
    for m in MIRRORS:
        mu = m.rstrip("/") + "/" + primary
        if mu not in seen:
            seen.add(mu)
            sources.append((mu, "legacy"))
    ip_plan = list(GH_PAGES_IPS) + [""]
    px = _theme_proxy()
    rounds = 12
    timeout = 150 if (size and size <= 512 * 1024) else 600
    last_err = ""
    sha_retry = 0
    for rnd in range(rounds):
        if done_ok():
            break
        before = cur_size()
        if size and before > size:
            try:
                os.remove(tmp)
            except OSError:
                pass
            before = 0
        for i, (u, kind) in enumerate(sources):
            if size and cur_size() >= size:
                break
            if kind == "legacy" and cur_size() > before:
                continue
            use_ip = ip_plan[rnd % len(ip_plan)] if (kind == "primary" and ip_plan) else ""
            use_proxy = px if (px and rnd % 2 == 0) else ""
            if kind == "primary":
                try:
                    is_gh = (urllib.parse.urlsplit(u).hostname or "").endswith(".github.io")
                except Exception:
                    is_gh = False
                if use_proxy:
                    tag = "主源（代理 %s）" % use_proxy.split("//")[-1]
                else:
                    tag = ("主源（直连 %s）" % use_ip) if (is_gh and use_ip) else "主源（直连）"
            elif kind == "mirror":
                host = urllib.parse.urlsplit(u).hostname or ""
                tag = "备用源（%s）" % ("GitHub Releases" if host == "github.com" else host)
            else:
                tag = "镜像 %s" % (u.split("/")[2] if u.count("/") > 2 else u)
            rc = _curl_file(u, tmp, timeout=timeout, resume=bool(size), ip=use_ip, proxy=use_proxy)
            got = cur_size()
            if size and got == size:
                break
            if got > before:
                before = got
                last_err = "%s 已下载 %s / %s（连接中断，稍后自动续传）" % (tag, _human_size(got), _human_size(size))
            elif rc not in (0,):
                last_err = "%s 连接失败（curl %d）" % (tag, rc)
        got = cur_size()
        if size and got == size:
            if not sha or _sha256_file(tmp) == sha:
                break
            sha_retry += 1
            last_err = "下载完成但 sha256 校验不通过，正在重新下载"
            try:
                os.remove(tmp)
            except OSError:
                pass
            if sha_retry >= 2:
                return {"ok": False, "error": "主题包校验失败（sha256 不匹配，文件可能已损坏）：%s" % t["id"]}
            continue
        if rnd + 1 < rounds:
            time.sleep(1.5)
    if not done_ok():
        got = cur_size()
        if got > 0 and size and got < size:
            return {"ok": False, "error": "主题包下载中断（已下载 %s / %s，网络太慢或不稳）：%s；再点一次「⬇ 下载安装」会从断点继续" % (
                _human_size(got), _human_size(size), last_err or "多次重试仍失败")}
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "主题包下载失败：%s" % (last_err or "主源（GitHub Pages）与备用源（GitHub Releases）都没成功")}
    # 校验 ZIP → 自动解压覆盖安装 → 写入主题设置并立即刷新主菜单 → 删除临时 ZIP
    try:
        meta = _theme_meta_from_zip(tmp)
        if not meta.get("ok"):
            raise ValueError(meta.get("error") or "不是有效的 BananaOS 主题包")
        res = _install_zip(tmp, meta, "online")
    except Exception as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "主题安装失败：%s" % e}
    try:
        os.remove(tmp)
    except OSError:
        pass
    res["already"] = False
    res["theme"] = t
    return res


def _scan_nested_zip(zip_path, stage_dir, rel_prefix, depth, state):
    """递归扫描压缩包里的主题 ZIP（支持合集套合集，多级嵌套）：单主题 ZIP 暂存为候选，合集 ZIP 继续向下找。"""
    if depth > MAX_NEST_DEPTH or state.get("note"):
        return
    try:
        zf = zipfile.ZipFile(zip_path)
    except Exception:
        return
    try:
        infos = zf.infolist()
        for zi in infos:
            if state.get("note"):
                return
            raw = zi.filename.replace("\\", "/")
            parts = [x for x in raw.split("/") if x not in ("", ".")]
            if not parts or any(x == ".." for x in parts) or raw.startswith("/"):
                continue
            if any(x == "__MACOSX" or x.startswith(".") for x in parts):
                continue
            if zi.is_dir() or not raw.lower().endswith(".zip"):
                continue
            rel = ((rel_prefix + "/") if rel_prefix else "") + "/".join(parts)
            try:
                if zi.file_size > MAX_ZIP:
                    continue
                with zf.open(zi) as src:
                    data = src.read(MAX_ZIP + 1)
            except Exception:
                continue
            if not data or len(data) > MAX_ZIP:
                continue
            if state["bytes"] + len(data) > MAX_NEST_BYTES:
                state["note"] = "合集包展开后太大（上限 %s），已停止扫描后续内容" % _human(MAX_NEST_BYTES)
                return
            state["bytes"] += len(data)
            if not zipfile.is_zipfile(io.BytesIO(data)):
                continue
            state["seq"] += 1
            fid = state["seq"]
            fpath = os.path.join(stage_dir, "%03d.zip" % fid)
            try:
                with open(fpath, "wb") as f:
                    f.write(data)
            except OSError:
                continue
            meta = _theme_meta_from_zip(fpath)
            if meta.get("ok"):
                if len(state["items"]) >= MAX_NEST_ITEMS:
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass
                    state["note"] = "合集包里的主题数量超过上限（%d 个）" % MAX_NEST_ITEMS
                    return
                state["items"].append({"id": str(fid), "rel": rel, "name": meta.get("name") or "/".join(parts)[:-4],
                                       "entry": meta.get("entry") or "", "type": meta.get("type") or "",
                                       "size": len(data), "size_text": _human(len(data)),
                                       "author": meta.get("author") or "",
                                       "description": meta.get("description") or ""})
                continue
            # 不是单主题 ZIP：可能是下一级合集包，继续向内找
            if depth < MAX_NEST_DEPTH:
                _scan_nested_zip(fpath, stage_dir, rel, depth + 1, state)
            try:
                os.remove(fpath)
            except OSError:
                pass
    finally:
        try:
            zf.close()
        except Exception:
            pass


def _stage_nested_import(zip_path, name=""):
    """合集包：把内层主题 ZIP 暂存到临时目录，返回候选列表等用户在网页上勾选批量导入。"""
    _cleanup_stale_imports()
    sid = os.urandom(8).hex()
    stage_dir = os.path.join(IMPORT_STAGE_DIR, sid)
    state = {"seq": 0, "bytes": 0, "items": [], "note": ""}
    try:
        os.makedirs(stage_dir, exist_ok=True)
    except OSError as e:
        return {"ok": False, "error": "创建临时目录失败：%s" % e}
    try:
        _scan_nested_zip(zip_path, stage_dir, "", 1, state)
    except Exception as e:
        state["note"] = "扫描失败：%s" % e
    if not state["items"]:
        shutil.rmtree(stage_dir, ignore_errors=True)
        return {"ok": False, "error": state.get("note") or "压缩包里没有找到可导入的主题（需要根目录含主题 JSON 的主题 ZIP，或内含主题 ZIP 的合集包）"}
    inst = (_load_manifest().get("installed") or {})
    for it in state["items"]:
        it["installed"] = bool(it["entry"] in inst or os.path.isfile(os.path.join(LIB_DIR, it["entry"])))
    try:
        with open(os.path.join(stage_dir, "stage.json"), "w", encoding="utf-8") as f:
            json.dump({"name": name, "created": int(time.time()), "items": state["items"]}, f, ensure_ascii=False)
    except OSError as e:
        shutil.rmtree(stage_dir, ignore_errors=True)
        return {"ok": False, "error": "写入临时清单失败：%s" % e}
    keys = ("id", "name", "entry", "type", "size", "size_text", "rel", "author", "description", "installed")
    items = [{k: it.get(k) for k in keys} for it in state["items"]]
    return {"ok": True, "need_select": True, "batch": True, "sid": sid, "name": name,
            "items": items, "count": len(items), "note": state.get("note") or ""}


def import_commit(body):
    """按网页勾选结果批量安装合集包里的主题：body = {"picks": [["sid","id"], ...]}。"""
    _ensure_dirs()
    _cleanup_stale_imports()
    try:
        req = json.loads((body or b"").decode("utf-8", "replace") or "{}")
    except Exception:
        return {"ok": False, "error": "提交内容不是有效的 JSON"}
    picks = req.get("picks") if isinstance(req, dict) else None
    if not isinstance(picks, list) or not picks:
        return {"ok": False, "error": "没有选择要导入的主题"}
    if len(picks) > MAX_NEST_ITEMS:
        return {"ok": False, "error": "一次最多导入 %d 个主题" % MAX_NEST_ITEMS}
    stage_cache = {}
    results = []
    failed = 0
    for pick in picks:
        if not isinstance(pick, (list, tuple)) or len(pick) != 2:
            results.append({"ok": False, "error": "无效的选择项"})
            failed += 1
            continue
        sid, iid = str(pick[0]), str(pick[1])
        if not re.match(r"^[0-9a-f]{16}$", sid) or not iid.isdigit():
            results.append({"ok": False, "error": "无效的选择项"})
            failed += 1
            continue
        if sid not in stage_cache:
            sd = os.path.join(IMPORT_STAGE_DIR, sid)
            meta = None
            try:
                with open(os.path.join(sd, "stage.json"), encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = None
            items = {}
            if isinstance(meta, dict):
                for it in (meta.get("items") or []):
                    if isinstance(it, dict) and it.get("id"):
                        items[str(it["id"])] = it
            stage_cache[sid] = (sd, items)
        sd, items = stage_cache[sid]
        it = items.get(iid)
        zpath = os.path.join(sd, "%03d.zip" % int(iid))
        if not it or not os.path.isfile(zpath):
            results.append({"ok": False, "error": "主题已过期或不存在（临时文件已清理），请重新上传压缩包"})
            failed += 1
            continue
        zmeta = _theme_meta_from_zip(zpath)
        if not zmeta.get("ok"):
            results.append({"ok": False, "name": it.get("name") or "", "error": zmeta.get("error") or "不是有效的主题包"})
            failed += 1
            continue
        try:
            r = _install_zip(zpath, zmeta, "import", activate=False)
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        if r.get("ok"):
            results.append({"ok": True, "entry": r.get("entry"), "name": r.get("name"),
                            "count": r.get("count", 0), "rel": it.get("rel") or ""})
        else:
            failed += 1
            results.append({"ok": False, "name": it.get("name") or "", "error": r.get("error") or "安装失败"})
    installed = sum(1 for x in results if x.get("ok"))
    if not installed:
        err = results[0].get("error") if results else "导入失败"
        return {"ok": False, "error": err or "导入失败", "installed": 0, "failed": failed, "results": results}
    if failed == 0:
        for sid in list(stage_cache.keys()):
            shutil.rmtree(stage_cache[sid][0], ignore_errors=True)
    # 导入只安装与登记，不自动切换当前主题、不刷新主菜单；由用户在本地主题列表点「应用主题」
    return {"ok": True, "installed": installed, "failed": failed, "results": results,
            "dest": THEME_DEST, "applied_auto": False,
            "error": ("" if failed == 0 else ("%d 个主题导入失败" % failed))}


def import_upload(q, data):
    """导入浏览器上传的主题 ZIP：单主题包自动解压覆盖安装（不自动应用主题）；合集包（多级嵌套 ZIP）扫描后返回候选列表等待勾选批量导入。"""
    _ensure_dirs()
    name = (q.get("name") or [""])[0]
    if not name or not name.lower().endswith(".zip"):
        return {"ok": False, "error": "文件名无效（需要 .zip 主题包）"}
    if not data:
        return {"ok": False, "error": "上传内容为空"}
    if len(data) > MAX_ZIP:
        return {"ok": False, "error": "主题包太大（%s，上限 %s）" % (_human(len(data)), _human(MAX_ZIP))}
    os.makedirs(TMP_DIR, exist_ok=True)
    tmp = os.path.join(TMP_DIR, ".import-%d-%d.part" % (os.getpid(), int(time.time() * 1000)))
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        if not zipfile.is_zipfile(tmp):
            return {"ok": False, "error": "不是有效的 ZIP 文件"}
        meta = _theme_meta_from_zip(tmp)
        if meta.get("ok"):
            return _install_zip(tmp, meta, "import", activate=False)
        stage = _stage_nested_import(tmp, name)
        if stage.get("ok"):
            return stage
        return {"ok": False, "error": stage.get("error") or meta.get("error") or "不是 BananaOS 主题包"}
    except Exception as e:
        return {"ok": False, "error": "导入失败：%s" % e}
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def delete_local(file):
    """删除已安装主题：入口 JSON + 它安装的资源文件（其他已安装主题共用的文件保留；默认主题与正在使用的主题不可删）。"""
    _ensure_dirs()
    name, p = _entry_path(file)
    if not p:
        return {"ok": False, "error": "主题库里没有这个主题：%s" % (file or "")}
    meta = _theme_meta_from_json(p, name)
    if _is_default_meta(meta) or name == DEFAULT_THEME_ENTRY:
        return {"ok": False, "error": "默认主题不能删除（默认主题随应用预置，始终保留在主题库里）"}
    m = _load_manifest()
    active = m.get("active") or {}
    if active.get("entry") == name:
        return {"ok": False, "error": "这个主题正在使用中，请先应用其他主题或点「恢复默认」后再删除"}
    inst = m.get("installed") or {}
    rec = inst.get(name) or {}
    owned = [str(f).replace("\\", "/").lstrip("/") for f in (rec.get("files") or []) if f]
    if name not in owned:
        owned.append(name)
    others = {DEFAULT_THEME_ENTRY}
    for k, v in inst.items():
        if k == name or not isinstance(v, dict):
            continue
        for f in (v.get("files") or []):
            others.add(str(f).replace("\\", "/").lstrip("/"))
    to_remove = [f for f in owned if f not in others]
    removed = _remove_managed(to_remove)
    if name in inst:
        inst.pop(name, None)
        m["installed"] = inst
        _save_manifest(m)
    return {"ok": True, "file": name, "name": meta.get("name") or name, "removed": removed}


# ---------- 应用 / 恢复默认 ----------
def _proc_text(path, nul_to_space=False):
    try:
        if nul_to_space:
            with open(path, "rb") as f:
                return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _menu_exe_name(name):
    """主菜单可执行文件名：官方 banana-ui、Edge 3D 补丁的 banana-ui-cn / banana-ui-stock。
    排除启动脚本 banana-ui-session（comm 会被截断成 banana-ui-sessi，不能误杀）。"""
    n = os.path.basename((name or "").strip().strip('"').strip("'")).lower().replace("_", "-")
    if not n.startswith("banana-ui"):
        return False
    if n.startswith("banana-ui-sess"):
        return False
    return True


def _reload_menu():
    """让掌机主菜单立刻应用新主题：向主菜单进程发 SIGINT（正常退出、不播关机动画），
    init 的 respawn 会立刻重新拉起 banana-ui-session 并读取 settings.conf 的新主题。
    若此时有游戏/应用在前台（主菜单正在等待子进程），信号会在它退出后生效，不会打断游戏。
    进程识别同时看 /proc/<pid>/comm、cmdline 与 exe，兼容官方 banana-ui 与 Edge 3D 补丁的
    banana-ui-cn / banana-ui-stock；诊断写到 theme-cache/reload-debug.txt。"""
    me = os.getpid()
    pids, dbg = [], []
    try:
        names = os.listdir("/proc")
    except OSError as e:
        names = []
        dbg.append("listdir /proc 失败：%s" % e)
    for d in names:
        if not d.isdigit() or int(d) == me:
            continue
        comm = _proc_text("/proc/%s/comm" % d)
        cmd = _proc_text("/proc/%s/cmdline" % d, True)
        try:
            exe = os.readlink("/proc/%s/exe" % d)
        except OSError:
            exe = ""
        argv = (cmd or "").split()
        hit = (_menu_exe_name(comm)
               or _menu_exe_name(exe)
               or any(_menu_exe_name(a) for a in argv))
        if hit:
            pids.append(int(d))
            dbg.append("HIT pid=%s comm=%r exe=%r cmd=%r" % (d, comm, exe, cmd[:120]))
    sent = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGINT)
            sent.append(pid)
        except OSError as e:
            dbg.append("kill %s 失败：%s" % (pid, e))
    if not sent:
        dbg.append("未找到/未能通知主菜单进程（共扫描 %d 个进程）" % len(names))
        try:
            seen = []
            for d in names[:200]:
                if d.isdigit():
                    c = _proc_text("/proc/%s/comm" % d)
                    if c:
                        seen.append("%s:%s" % (d, c))
            dbg.append("进程列表：" + ", ".join(seen[:80]))
        except OSError:
            pass
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(os.path.join(CACHE_DIR, "reload-debug.txt"), "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " sent=%r\n" % (sent,))
            f.write("\n".join(dbg[:120]) + "\n")
    except OSError:
        pass
    return sent


def _set_theme_setting(value):
    """改 /data/banana/settings.conf 的 theme = 行；返回 (ok, before, error)"""
    path = SETTINGS_CONF
    before = ""
    try:
        if not os.path.isfile(path):
            return False, "", "找不到主题设置文件 %s" % path
        with open(path, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        m = re.search(r"^[ \t]*theme[ \t]*=[ \t]*(.*?)[ \t]*$", txt, re.M)
        before = m.group(1).strip() if m else ""
        if m:
            new = txt[:m.start()] + "theme = " + value + txt[m.end():]
        else:
            new = txt + ("" if txt.endswith("\n") else "\n") + "theme = " + value + "\n"
        tmp = path + ".cfm-tmp-%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
        return True, before, ""
    except Exception as e:
        return False, before, str(e)


def _safe_extract(zip_path, dest):
    """按网站安装说明把主题 ZIP 直接解压到 banana/themes；先整体校验，再写入（防目录穿越 / 符号链接 / 解压炸弹）。"""
    os.makedirs(dest, exist_ok=True)
    dest_real = os.path.realpath(dest)
    written = []
    total = 0
    plan = []
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        # 第一遍：只校验，不写任何文件
        for zi in infos:
            name = zi.filename.replace("\\", "/")
            if not name:
                continue
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise ValueError("压缩包里有绝对路径：%s" % name)
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if any(p == ".." for p in parts):
                raise ValueError("压缩包里有非法路径：%s" % name)
            if not parts:
                continue
            mode = (zi.external_attr >> 16) & 0xFFFF
            if mode and stat.S_ISLNK(mode):
                raise ValueError("压缩包里有符号链接：%s" % name)
            dst = os.path.join(dest_real, *parts)
            real_parent = os.path.realpath(os.path.dirname(dst))
            if real_parent != dest_real and not real_parent.startswith(dest_real + os.sep):
                raise ValueError("压缩包路径越界：%s" % name)
            if zi.is_dir() or name.endswith("/"):
                plan.append(("dir", zi, dst, "/".join(parts)))
                continue
            if len(plan) >= MAX_FILES:
                raise ValueError("压缩包文件太多（上限 %d 个）" % MAX_FILES)
            total += zi.file_size
            if total > MAX_UNZIP:
                raise ValueError("压缩包解压后太大（上限 %s）" % _human(MAX_UNZIP))
            plan.append(("file", zi, dst, "/".join(parts)))
        # 第二遍：全部合法后写入，覆盖同名文件
        for kind, zi, dst, rel in plan:
            if kind == "dir":
                os.makedirs(dst, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with z.open(zi) as src, open(dst, "wb") as f:
                shutil.copyfileobj(src, f, 64 << 10)
            written.append(rel)
    return written


def _remove_managed(files):
    dest_real = os.path.realpath(THEME_DEST)
    removed = 0
    for rel in files or []:
        try:
            rel = str(rel).replace("\\", "/").lstrip("/")
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts):
                continue
            p = os.path.join(dest_real, *parts)
            if not os.path.realpath(os.path.dirname(p)).startswith(dest_real):
                continue
            if os.path.isfile(p):
                os.remove(p)
                removed += 1
            # 删掉变空的子文件夹（不删 banana/themes 本身）
            d = os.path.dirname(p)
            while d and os.path.realpath(d) != dest_real and os.path.realpath(d).startswith(dest_real + os.sep):
                try:
                    os.rmdir(d)
                except OSError:
                    break
                d = os.path.dirname(d)
        except OSError:
            pass
    return removed


# ---------- 胖头鱼魔改主题包（Edge 3D） ----------
def _edge_check_installed():
    """返回已安装的 Edge 3D 版本（没装或目录损坏返回空串）。"""
    try:
        with open(os.path.join(EDGE_APP, "VERSION"), encoding="utf-8") as f:
            ver = f.read().strip()
    except OSError:
        return ""
    if not os.path.isfile(os.path.join(EDGE_APP, "control.py")):
        return ""
    return ver


def _menu_procs():
    """当前所有主菜单进程 [(pid, exe)]（官方 banana-ui 或 Edge 的 banana-ui-cn/-stock；不含启动脚本）。"""
    me = os.getpid()
    out = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for d in names:
        if not d.isdigit() or int(d) == me:
            continue
        comm = _proc_text("/proc/%s/comm" % d)
        cmd = _proc_text("/proc/%s/cmdline" % d, True)
        try:
            exe = os.readlink("/proc/%s/exe" % d)
        except OSError:
            exe = ""
        argv = (cmd or "").split()
        if (_menu_exe_name(comm) or _menu_exe_name(exe)
                or any(_menu_exe_name(a) for a in argv)):
            out.append((int(d), exe))
    return out


def _edge_menu_pids():
    """正在运行的 Edge 3D 主菜单进程（可执行文件位于 EDGE_APP 下）。"""
    app = os.path.realpath(EDGE_APP).rstrip("/") + "/"
    out = []
    for pid, exe in _menu_procs():
        if not exe:
            continue
        e = os.path.realpath(exe)
        if e.startswith(app) and os.path.basename(e) in EDGE_PROGS:
            out.append(pid)
    return out


def _edge_session_mounted():
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            for row in f:
                parts = row.split()
                if len(parts) > 4 and parts[4] == EDGE_SESSION:
                    return True
    except OSError:
        pass
    return False


def _edge_activate():
    """切换到 Edge 3D 界面：把一次性启动脚本 bind mount 到 banana-ui-session，
    再向原版主菜单发 SIGINT，由 init 重新拉起会话进入 Edge（与 control.py toggle 等价）。"""
    if _edge_menu_pids():
        return True, "already"
    if _edge_session_mounted():
        return False, "已有临时会话挂载，请重启掌机后再试"
    if not os.path.isfile(EDGE_SESSION):
        return False, "掌机上找不到主菜单启动脚本：%s" % EDGE_SESSION
    try:
        os.makedirs(EDGE_STATE, exist_ok=True)
        orig = os.path.join(EDGE_STATE, "stock-session")
        with open(EDGE_SESSION, "rb") as f:
            orig_data = f.read()
        with open(orig, "wb") as f:
            f.write(orig_data)
        sp = os.path.join(EDGE_STATE, "launch-once")
        script = (
            "#!/bin/sh\n"
            "umount -l %s || exec /bin/sh %s\n"
            "for arg in $(cat /proc/cmdline); do\n"
            ' case "$arg" in\n'
            '  banana.top=*) export BANANA_TOP=${arg#*=} ;;\n'
            '  banana.touch=*) export BANANA_TOUCH=${arg#*=} ;;\n'
            " esac\n"
            "done\n"
            "/usr/libexec/banana/systems-merge >/dev/null 2>&1\n"
            "[ ! -s /run/banana/systems.conf ] || export BANANA_SYSTEMS=/run/banana/systems.conf\n"
            "exec sh %s/edge-session >> %s/session.log 2>&1\n"
        ) % (EDGE_SESSION, orig, EDGE_APP, EDGE_STATE)
        with open(sp, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(sp, 0o755)
    except OSError as e:
        return False, "准备 Edge 3D 启动脚本失败：%s" % e
    pids = [pid for pid, _ in _menu_procs()]
    if not pids:
        return False, "没找到正在运行的主菜单进程（稍后重试或重启掌机）"
    r = subprocess.run(["mount", "-o", "bind", sp, EDGE_SESSION], capture_output=True, text=True)
    if r.returncode != 0:
        msg = ((r.stderr or r.stdout or "").strip().splitlines() or [""])[-1]
        return False, "挂载 Edge 3D 启动脚本失败：%s" % (msg or ("退出码 %s" % r.returncode))
    sent = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGINT)
            sent += 1
        except OSError:
            pass
    if not sent:
        subprocess.run(["umount", EDGE_SESSION], capture_output=True)
        return False, "无法通知主菜单进程"
    for _ in range(70):
        if not _edge_session_mounted():
            return True, "started"
        time.sleep(0.1)
    subprocess.run(["umount", EDGE_SESSION], capture_output=True)
    return False, "等待 Edge 3D 接管超时（已恢复原版启动脚本）"


def _edge_stop():
    """从 Edge 3D 界面切回原版（向 Edge 主菜单发 SIGINT，由 edge-session 回退到原版会话）。"""
    pids = _edge_menu_pids()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGINT)
        except OSError:
            pass
    for _ in range(25):
        if not _edge_menu_pids():
            break
        time.sleep(0.15)
    if _edge_session_mounted():
        subprocess.run(["umount", "-l", EDGE_SESSION], capture_output=True)
    return True


def _wait_stock_menu(timeout=5.0):
    """等 Edge 3D 退出、原版主菜单出现；返回原版主菜单 pid 列表（超时返回空）。"""
    end = time.time() + timeout
    while time.time() < end:
        if not _edge_menu_pids():
            pids = [pid for pid, _ in _menu_procs()]
            if pids:
                return pids
        time.sleep(0.1)
    return []


def _edge_install_payload(zip_path, prefix="edge3d"):
    """把 ZIP 里 prefix/ 下的 Edge 3D 负载校验（SHA256SUMS）后安装到 EDGE_APP，并运行 control.py install 注册。返回版本号。"""
    prefix = str(prefix or "edge3d").replace("\\", "/").strip("/") or "edge3d"
    parent = os.path.dirname(os.path.abspath(EDGE_APP)) or "."
    os.makedirs(parent, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix=".edge-3d-", dir=parent)
    payload = os.path.join(tmpdir, "incoming")
    os.makedirs(payload, exist_ok=True)
    old, placed = "", False
    try:
        plan, total = [], 0
        with zipfile.ZipFile(zip_path) as z:
            for zi in z.infolist():
                raw = zi.filename.replace("\\", "/")
                if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
                    raise ValueError("胖头鱼魔改主题包里有绝对路径：%s" % raw)
                parts = [p for p in raw.split("/") if p not in ("", ".")]
                if not parts or any(p == ".." for p in parts):
                    continue
                if parts[0] != prefix or zi.is_dir() or raw.endswith("/"):
                    continue
                rel = parts[1:]
                if not rel:
                    continue
                mode = (zi.external_attr >> 16) & 0xFFFF
                if mode and stat.S_ISLNK(mode):
                    raise ValueError("胖头鱼魔改主题包里有符号链接：%s" % raw)
                total += zi.file_size
                if len(plan) > 64 or total > (64 << 20):
                    raise ValueError("胖头鱼魔改主题包内容异常（文件过多或过大）")
                plan.append((zi, rel))
            if not plan:
                raise ValueError("胖头鱼魔改主题包里找不到 Edge 3D 负载目录：%s/" % prefix)
            for zi, rel in plan:
                dst = os.path.join(payload, *rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with z.open(zi) as src, open(dst, "wb") as f:
                    shutil.copyfileobj(src, f, 64 << 10)
        sums_p = os.path.join(payload, "SHA256SUMS.txt")
        if not os.path.isfile(sums_p):
            raise ValueError("胖头鱼魔改主题包缺少 SHA256SUMS.txt，无法校验完整性")
        with open(sums_p, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        checked = 0
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            pair = ln.split(None, 1)
            if len(pair) != 2:
                raise ValueError("SHA256SUMS.txt 格式错误")
            want, nm = pair[0].lower(), pair[1].strip().lstrip("*")
            if "/" in nm or "\\" in nm or ".." in nm:
                raise ValueError("SHA256SUMS.txt 里有非法文件名：%s" % nm)
            fp = os.path.join(payload, nm)
            if not os.path.isfile(fp):
                raise ValueError("胖头鱼魔改主题包缺少文件：%s" % nm)
            h = hashlib.sha256()
            with open(fp, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != want:
                raise ValueError("胖头鱼魔改主题包校验失败：%s 与 SHA256SUMS.txt 不一致" % nm)
            checked += 1
        if checked < 4:
            raise ValueError("SHA256SUMS.txt 内容不完整")
        if not any(os.path.isfile(os.path.join(payload, n)) for n in EDGE_PROGS):
            raise ValueError("胖头鱼魔改主题包里没有 Edge 3D 主程序（banana-ui*）")
        for n in ("control.py", "install.py", "edge-session") + EDGE_PROGS:
            fp = os.path.join(payload, n)
            if os.path.isfile(fp):
                os.chmod(fp, 0o755)
        try:
            with open(os.path.join(payload, "VERSION"), encoding="utf-8") as f:
                ver = f.read().strip()
        except OSError:
            ver = ""
        if os.path.lexists(EDGE_APP):
            if (os.path.islink(EDGE_APP) or not os.path.isdir(EDGE_APP)
                    or not os.path.isfile(os.path.join(EDGE_APP, "control.py"))):
                raise ValueError("目标位置已有同名但不是 Edge 3D 应用的目录：%s" % EDGE_APP)
            if _edge_menu_pids():
                raise ValueError("Edge 3D 正在运行：请先「恢复默认主题」切回原版界面或重启掌机后再安装/升级")
            old = EDGE_APP + ".old-%d" % int(time.time())
            os.rename(EDGE_APP, old)
        os.rename(payload, EDGE_APP)
        placed = True
        try:
            r = subprocess.run([sys.executable or "python3", "-B", os.path.join(EDGE_APP, "control.py"), "install"],
                               capture_output=True, text=True, timeout=90)
        except Exception as e:
            raise ValueError("运行 Edge 3D 安装注册失败：%s" % e)
        if r.returncode != 0:
            lines = ((r.stderr or r.stdout or "").strip().splitlines())
            raise ValueError("注册 Edge 3D 到掌机应用失败：%s" % (lines[-1] if lines else ("退出码 %s" % r.returncode)))
        if old:
            shutil.rmtree(old, ignore_errors=True)
            old = ""
        return ver
    except Exception:
        # 回滚：撤掉新目录，恢复旧版本，清理临时目录
        try:
            if placed and os.path.isdir(EDGE_APP):
                shutil.rmtree(EDGE_APP, ignore_errors=True)
            if old and os.path.isdir(old) and not os.path.exists(EDGE_APP):
                os.rename(old, EDGE_APP)
                old = ""
        except Exception:
            pass
        raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _install_edge3d_zip(zip_path, meta, source="import", activate=False):
    """安装胖头鱼魔改主题包（Edge 3D）：负载装到 EDGE_APP，主题库只放入口标记 JSON + 图标预览。"""
    _ensure_dirs()
    entry = meta.get("entry") or ""
    if not entry:
        return {"ok": False, "error": "胖头鱼魔改主题包缺少入口 JSON"}
    try:
        ver = _edge_install_payload(zip_path, meta.get("edge3d_dir") or "edge3d")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    stem = entry[:-5] if entry.lower().endswith(".json") else entry
    preview_written = ""
    try:
        with zipfile.ZipFile(zip_path) as z:
            raw = z.read(entry)
            if len(raw) > (1 << 20):
                raise ValueError("入口 JSON 过大")
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                obj = {}
            if isinstance(obj, dict):
                obj["preview"] = EDGE_PREVIEW
                obj["version"] = ver or obj.get("version") or ""
                raw = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
            os.makedirs(LIB_DIR, exist_ok=True)
            dst = os.path.join(LIB_DIR, entry)
            tmp = dst + ".tmp-%d" % os.getpid()
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, dst)
            pref = meta.get("edge3d_dir") or "edge3d"
            icon_name = pref + "/icon.png"
            if icon_name in z.namelist():
                with open(os.path.join(LIB_DIR, EDGE_PREVIEW), "wb") as f:
                    f.write(z.read(icon_name))
                preview_written = EDGE_PREVIEW
    except Exception as e:
        return {"ok": True, "warning": "Edge 3D 已安装，但写入主题入口失败：%s" % e,
                "file": entry, "entry": entry, "name": meta.get("name") or entry, "type": "edge3d",
                "edge3d": True, "edge3d_version": ver, "dest": EDGE_APP, "count": 1, "written": [entry],
                "source": source, "applied_auto": False, "setting_ok": False, "setting_error": "",
                "theme_value": "", "before": "", "reloaded": 0, "description": meta.get("description") or ""}
    m = _load_manifest()
    files = [entry] + ([preview_written] if preview_written else [])
    rec = _mark_installed(m, entry, files, name=meta.get("name") or entry, source=source, theme_value="")
    rec["edge3d"] = True
    rec["edge3d_version"] = ver
    rec["package_size"] = meta.get("size") or 0
    m.setdefault("installed", {})[entry] = rec
    _write_manifest(m)
    res = {"ok": True, "file": entry, "entry": entry, "name": meta.get("name") or entry,
           "description": meta.get("description") or "", "type": "edge3d", "dest": EDGE_APP,
           "count": len(files), "written": files, "edge3d": True, "edge3d_version": ver,
           "source": source, "applied_auto": False, "setting_ok": False, "setting_error": "",
           "theme_value": "", "before": "", "reloaded": 0}
    if activate:
        r = _apply_edge3d(entry, m=m)
        res.update({k: r.get(k) for k in ("setting_ok", "setting_error", "before", "reloaded", "theme_value")})
        res["applied_auto"] = bool(r.get("ok"))
        if not r.get("ok"):
            res["warning"] = r.get("error") or "Edge 3D 已安装，但启用失败"
        else:
            res["active"] = True
    return res


def _apply_edge3d(entry, m=None):
    """应用胖头鱼魔改主题包：不写 theme 设置，直接切换掌机主菜单到 Edge 3D 界面。"""
    _ensure_dirs()
    ver = _edge_check_installed()
    if not ver:
        return {"ok": False, "error": "还没有安装 Edge 3D 应用：请先「导入本地主题」上传胖头鱼魔改主题包 ZIP"}
    meta = _theme_meta_from_json(os.path.join(LIB_DIR, entry), entry)
    if m is None:
        m = _load_manifest()
    before = ""
    try:
        with open(SETTINGS_CONF, encoding="utf-8", errors="replace") as f:
            mm = re.search(r"^[ \t]*theme[ \t]*=[ \t]*(.*?)[ \t]*$", f.read(), re.M)
            before = mm.group(1).strip() if mm else ""
    except Exception:
        pass
    if not m.get("orig_theme"):
        m["orig_theme"] = before or "dark"
    if _edge_menu_pids():
        msg = "Edge 3D 已在运行，无需重复切换"
    else:
        ok, why = _edge_activate()
        if not ok:
            return {"ok": False, "error": why}
        msg = "已启用 Edge 3D 胖头鱼魔改（v%s），掌机主菜单正在切换到 Edge 3D" % ver
    m["active"] = {"entry": entry, "name": meta.get("name") or entry, "type": "edge3d", "theme": "edge3d"}
    m["theme_value"] = ""
    m["edge3d"] = {"entry": entry, "version": ver, "applied": True}
    _write_manifest(m)
    return {"ok": True, "file": entry, "entry": entry, "name": meta.get("name") or entry,
            "type": "edge3d", "edge3d": True, "edge3d_version": ver, "dest": EDGE_APP,
            "theme_value": "Edge 3D " + ver, "before": before, "setting_ok": True, "setting_error": "",
            "reloaded": 1, "message": msg}


def _install_zip(zip_path, meta, source="online", activate=True):
    """解压覆盖安装主题 ZIP 到 THEME_DEST，登记文件；activate=True（在线下载）时写入主题设置并立即刷新主菜单；activate=False（本地导入）只安装登记，不自动切换主题。
    带 edge3d 标记的胖头鱼魔改主题包走 Edge 3D 安装流程（不把负载解压进主题目录）。"""
    if meta.get("edge3d"):
        return _install_edge3d_zip(zip_path, meta, source=source, activate=activate)
    m = _load_manifest()
    try:
        with open(SETTINGS_CONF, encoding="utf-8", errors="replace") as f:
            mm = re.search(r"^[ \t]*theme[ \t]*=[ \t]*(.*?)[ \t]*$", f.read(), re.M)
            cur_theme = mm.group(1).strip() if mm else ""
    except Exception:
        cur_theme = ""
    if not m.get("orig_theme"):
        m["orig_theme"] = cur_theme or "dark"
    try:
        written = _safe_extract(zip_path, THEME_DEST)
    except Exception as e:
        return {"ok": False, "error": "解压失败：%s" % e}
    entry = meta.get("entry") or ""
    if not entry:
        return {"ok": False, "error": "主题包缺少入口 JSON"}
    stem = meta.get("id") or (entry[:-5] if entry.lower().endswith(".json") else "")
    theme_value = ("user:" + stem) if stem else ""
    _mark_installed(m, entry, written, name=meta.get("name") or "", source=source, theme_value=theme_value)
    res = {"ok": True, "file": entry, "entry": entry, "name": meta.get("name") or entry,
           "description": meta.get("description") or "",
           "type": meta.get("type") or "", "dest": THEME_DEST, "count": len(written), "written": written[:60],
           "setting_ok": False, "setting_error": "", "theme_value": theme_value, "before": "",
           "reloaded": 0, "source": source, "applied_auto": bool(activate)}
    if not activate:
        _write_manifest(m)
        return res
    ok_set, before, serr = _set_theme_setting(theme_value) if theme_value else (False, "", "入口 JSON 名无效")
    m["active"] = {"entry": entry, "name": meta.get("name"), "type": meta.get("type"), "theme": theme_value}
    m["theme_value"] = theme_value if ok_set else ""
    _write_manifest(m)
    was_edge = bool(_edge_menu_pids())
    reloaded = _reload_menu() if ok_set else []
    edge_kept = False
    if ok_set and was_edge and _wait_stock_menu():
        time.sleep(0.2)
        edge_kept = bool(_edge_activate()[0])
    res.update({"setting_ok": ok_set, "setting_error": serr, "before": before, "reloaded": len(reloaded),
                "edge3d_kept": edge_kept})
    return res


def apply_theme(file):
    """应用已安装的主题 JSON（或旧式 ZIP 包）：写入 theme 设置并立即刷新主菜单。
    胖头鱼魔改主题包（入口 JSON 含 edge3d 标记）不写 theme 设置，改为启用 Edge 3D 界面。"""
    _ensure_dirs()
    name = (file or "").strip()
    if name and not name.lower().endswith(".zip"):
        _en, _ep = _entry_path(name)
        if _ep:
            _ed = _read_theme_json(_ep)
            if isinstance(_ed, dict) and isinstance(_ed.get("edge3d"), dict):
                return _apply_edge3d(_en)
    if name.lower().endswith(".zip"):
        p = _lib_path(name)
        if not p:
            return {"ok": False, "error": "主题库里没有这个文件：%s" % (file or "")}
        meta = _theme_meta_from_zip(p)
        if not meta.get("ok"):
            return {"ok": False, "error": meta.get("error") or "不是有效的主题包"}
        return _install_zip(p, meta, "zip")
    n, p = _entry_path(name)
    if not p:
        return {"ok": False, "error": "主题库里没有这个主题：%s" % (file or "")}
    meta = _theme_meta_from_json(p, n)
    if not meta.get("ok"):
        return {"ok": False, "error": meta.get("error") or "不是有效的主题 JSON"}
    m = _load_manifest()
    try:
        with open(SETTINGS_CONF, encoding="utf-8", errors="replace") as f:
            mm = re.search(r"^[ \t]*theme[ \t]*=[ \t]*(.*?)[ \t]*$", f.read(), re.M)
            cur_theme = mm.group(1).strip() if mm else ""
    except Exception:
        cur_theme = ""
    if not m.get("orig_theme"):
        m["orig_theme"] = cur_theme or "dark"
    stem = meta.get("id") or ""
    theme_value = ("user:" + stem) if stem else ""
    ok_set, before, serr = _set_theme_setting(theme_value) if theme_value else (False, "", "入口 JSON 名无效")
    m["active"] = {"entry": n, "name": meta.get("name"), "type": meta.get("type"), "theme": theme_value}
    m["theme_value"] = theme_value if ok_set else ""
    _save_manifest(m)
    was_edge = bool(_edge_menu_pids())
    reloaded = _reload_menu() if ok_set else []
    edge_kept = False
    if ok_set and was_edge and _wait_stock_menu():
        time.sleep(0.2)
        edge_kept = bool(_edge_activate()[0])
    return {"ok": True, "file": n, "entry": n, "name": meta.get("name") or n,
            "type": meta.get("type") or "", "dest": THEME_DEST, "count": 0, "written": [],
            "setting_ok": ok_set, "setting_error": serr, "theme_value": theme_value, "before": before,
            "reloaded": len(reloaded), "edge3d_kept": edge_kept}


def restore_default():
    """恢复默认主题：把 theme 设置还原为应用前的值（默认 dark）并立即刷新主菜单；已安装的主题文件保留。"""
    _ensure_dirs()
    m = _load_manifest()
    orig = m.get("orig_theme") or "dark"
    if m.get("theme_value") and orig == m.get("theme_value"):
        orig = "dark"
    edge_stopped = False
    try:
        if _edge_menu_pids():
            _edge_stop()
            edge_stopped = True
            _wait_stock_menu()
    except Exception:
        pass
    ok_set, before, serr = _set_theme_setting(orig or "dark")
    m["active"] = None
    m["theme_value"] = ""
    if isinstance(m.get("edge3d"), dict):
        m["edge3d"]["applied"] = False
    _save_manifest(m)
    reloaded = _reload_menu() if ok_set else []
    return {"ok": True, "removed": 0, "theme": orig or "dark", "setting_ok": ok_set,
            "setting_error": serr, "reloaded": len(reloaded),
            "edge3d_stopped": edge_stopped}


def preview_api(file, rel=""):
    """主题预览图字节：已安装主题按入口 JSON + 相对路径（p 参数）读取；兼容旧式 ZIP。返回 (code, ctype, bytes)。"""
    _ensure_dirs()
    name = (file or "").strip()
    if name.lower().endswith(".zip"):
        p = _lib_path(name)
        if p:
            entry = _pick_zip_preview(p)
            if not entry:
                return 404, "text/plain; charset=utf-8", b"no preview image"
            try:
                with zipfile.ZipFile(p) as z:
                    zi = z.getinfo(entry)
                    if zi.file_size > (48 << 20):
                        return 413, "text/plain; charset=utf-8", b"preview too large"
                    data = z.read(entry)
            except Exception:
                return 404, "text/plain; charset=utf-8", b"preview unreadable"
            ext = "." + entry.rsplit(".", 1)[-1].lower()
            return 200, _PREVIEW_CT.get(ext, "application/octet-stream"), data
        return 404, "text/plain; charset=utf-8", b"theme not found"
    n, ep = _entry_path(name)
    if not ep:
        return 404, "text/plain; charset=utf-8", b"theme not found"
    r = _rel_inside(rel) if rel else _pick_fs_preview(n)
    if not r:
        return 404, "text/plain; charset=utf-8", b"no preview image"
    fp = os.path.join(LIB_DIR, *r.split("/"))
    try:
        if os.path.getsize(fp) > (48 << 20):
            return 413, "text/plain; charset=utf-8", b"preview too large"
        with open(fp, "rb") as f:
            data = f.read()
    except OSError:
        return 404, "text/plain; charset=utf-8", b"preview unreadable"
    ext = "." + r.rsplit(".", 1)[-1].lower()
    return 200, _PREVIEW_CT.get(ext, "application/octet-stream"), data


# ---------- 接口 ----------
def api(path, q, body=None):
    sub = path[len("/api/themes/"):] if path.startswith("/api/themes/") else path
    try:
        if sub == "index":
            themes, cached, err = _index_themes((q.get("force") or ["0"])[0] == "1")
            return {"ok": bool(themes), "themes": themes, "cached": bool(cached), "error": err, "site": SITE_URL,
                    "index_url": INDEX_URL}
        if sub == "local":
            local, m = _local_list()
            return {"ok": True, "themes": local, "applied": m.get("active"), "files": len(m.get("files") or []),
                    "library": LIB_DIR, "dest": THEME_DEST, "settings": SETTINGS_CONF}
        if sub == "download":
            r = download_theme((q.get("id") or [""])[0])
            local, m = _local_list() if r.get("ok") else ([], {})
            if r.get("ok"):
                r["themes"] = local
                r["applied"] = m.get("active")
            return r
        if sub == "delete":
            r = delete_local((q.get("file") or [""])[0])
            if r.get("ok"):
                local, m = _local_list()
                r["themes"] = local
                r["applied"] = m.get("active")
            return r
        if sub == "apply":
            r = apply_theme((q.get("file") or [""])[0])
            if r.get("ok"):
                local, m = _local_list()
                r["themes"] = local
                r["applied"] = m.get("active")
            return r
        if sub == "restore":
            r = restore_default()
            local, m = _local_list()
            r["themes"] = local
            r["applied"] = m.get("active")
            return r
        if sub == "import":
            if (q.get("commit") or [""])[0] == "1":
                r = import_commit(body or b"")
            else:
                r = import_upload(q, body or b"")
            if r.get("ok"):
                local, m = _local_list()
                r["themes"] = local
                r["applied"] = m.get("active")
            return r
        return {"ok": False, "error": "未知接口"}
    except Exception as e:
        return {"ok": False, "error": "内部错误：%s" % e}


# ---------- 页面 ----------
THEME_TPL = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>主题管理 · CananaFileManager</title>
<script>try{if(localStorage.getItem('bfm_theme')==='1')document.documentElement.className='dark'}catch(e){}</script>
<style>
*{box-sizing:border-box}
:root{--bg:#f5f6f8;--card:#fff;--line:#e3e8ef;--text:#222;--muted:#7a8fa6;--head:#1b1f24;--accent:#3a7bd5;--soft:#eef4fc;--chip:#eef3f8}
html.dark{--bg:#12171d;--card:#1a212a;--line:#2a3644;--text:#e6edf5;--muted:#8b9aab;--head:#0e1218;--accent:#3a7bd5;--soft:#1b2a3d;--chip:#232c37}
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
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:13px 15px;margin:12px 0;box-shadow:0 1px 3px #0000000d}
.hero{display:flex;gap:14px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap}
h2{font-size:15px;margin:0 0 6px}
h3{font-size:14px;margin:0 0 8px;color:var(--accent)}
.hint{color:var(--muted);font-size:12.5px;line-height:1.65}
.hint a{color:var(--accent)}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.chip{display:inline-block;background:var(--chip);border:1px solid var(--line);border-radius:999px;padding:3px 9px;font-size:12px;color:var(--text)}
.chip.ok{background:#17331f;border-color:#255238;color:#8fe0a8}
.chip.warn{background:#3a2f14;border-color:#5c4a1f;color:#f0d08a}
.chip.def{background:#fff4d6;border-color:#ecd28a;color:#7a5a10}
html.dark .chip.def{background:#3a2f14;border-color:#5c4a1f;color:#f0d08a}
html:not(.dark) .chip.ok{background:#e8f7ee;border-color:#bfe6cd;color:#1c6b3a}
html:not(.dark) .chip.warn{background:#fff4d6;border-color:#ecd28a;color:#7a5a10}
.btn{padding:7px 11px;border:1px solid #ccd2da;border-radius:8px;background:var(--card);color:var(--text);cursor:pointer;font-size:13px;font-family:inherit}
.btn:hover{border-color:var(--accent)}
.btn:disabled{opacity:.55;cursor:default}
.btn.pri{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.danger{color:#c0392b}
.btn.sm{padding:5px 9px;font-size:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input[type=text],input[type=search],select{padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font-size:13px;font-family:inherit}
.wall{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:10px;margin-top:8px}
.tcard{border:1px solid var(--line);border-radius:10px;padding:10px;background:var(--card);display:flex;gap:10px;align-items:flex-start}
.thumb{width:128px;height:96px;flex:0 0 128px;background:#101820;border-radius:7px;overflow:hidden;display:flex;align-items:center;justify-content:center;color:#6b7a8c;font-size:11px}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.tmeta{min-width:0;flex:1}
.tname{font-weight:600;font-size:13.5px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.tbadge{font-size:11px;border-radius:999px;padding:1px 7px;border:1px solid var(--line);color:var(--muted);font-weight:400}
.tbadge.layout{background:#e9f1ff;color:#2456a6;border-color:#c3d6f7}
.tbadge.color{background:#fff0e6;color:#a65a1f;border-color:#f0d0b5}
.tbadge.edge3d{background:#f0e6ff;color:#6a3fb5;border-color:#d8c2f5}
html.dark .tbadge.layout{background:#1b2f47;color:#9ec8f5;border-color:#2d4d70}
html.dark .tbadge.color{background:#3a2a14;color:#f0c890;border-color:#5c4a1f}
html.dark .tbadge.edge3d{background:#2e2247;color:#cfb0ff;border-color:#4b3a70}
.tdesc{font-size:12px;color:var(--muted);margin:4px 0 6px;line-height:1.5;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.tacts{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.tacts .btn{padding:5px 8px;font-size:12px}
.sub{font-size:11.5px;color:var(--muted)}
.wall .empty{grid-column:1/-1}
.tabs{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:10px}
.tab{display:inline-flex;align-items:center;gap:6px;padding:8px 14px;border:1px solid var(--line);border-radius:9px;background:var(--card);color:var(--muted);font-size:13.5px;font-weight:600;cursor:pointer;font-family:inherit}
.tab:hover{border-color:var(--accent);color:var(--text)}
.tab.on{background:var(--accent);border-color:var(--accent);color:#fff}
.tabn{font-size:11px;font-weight:500;background:var(--chip);color:var(--text);border-radius:999px;padding:1px 7px;min-width:20px;text-align:center}
.tab.on .tabn{background:#ffffff2e;color:#fff}
.tabs .sp{flex:1}
.toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(20px);background:#1b2430;color:#fff;padding:9px 15px;border-radius:9px;font-size:13px;opacity:0;transition:.25s;z-index:99;max-width:90vw;text-align:center;pointer-events:none}
.toast.on{opacity:1;transform:translateX(-50%)}
.empty{color:var(--muted);font-size:13px;padding:12px 2px}
@media (max-width:700px){
 header{position:sticky;top:0;z-index:60;padding:8px 12px;gap:8px}
 header h1{font-size:14.5px}
 .root,.libtag{padding:7px 9px;font-size:13px}
 main{padding:0 10px 36px}
 .wall{grid-template-columns:1fr}
 .thumb{width:92px;height:69px;flex-basis:92px}
 .tab{padding:7px 10px;font-size:13px}
}
</style></head><body>
<header>
<h1>🍌 香蕉全能管理器</h1>
<a class="root" href="@@HOME@@">📁 文件管理</a>
<a class="root" href="@@LIB@@">🎮 游戏管理</a>
<a class="root" href="@@STORE@@">🛒 商店管理</a>
<span class="libtag">🎨 主题管理</span>

<span class="sp"></span>
<button id="wk" class="wk" onclick="awakeToggle()" title="掌机与网页联动的防休眠开关：可选 10 / 20 / 30 分钟或 不限时倒计时">☕ 防休眠：关</button>
<button id="th" class="wk" onclick="themeToggle()" title="深色 / 浅色主题切换">🌙 深色</button>
</header>
<main>
<div class="card hero">
 <div>
  <h2>🎨 主题管理</h2>
  <div class="hint">在线主题来自 BananaThemes 主题库 <a href="https://zjz1012.github.io/BananaThemes/" target="_blank" rel="noopener">zjz1012.github.io/BananaThemes</a>。点「⬇ 下载安装」会把主题 ZIP 下载到临时目录（自动多源切换：主源 <b>GitHub Pages</b> 失败或停滞时改走索引里的备用源 <b>GitHub Releases</b>，断点续传），校验后<b>自动解压覆盖到 /data/banana/themes</b>、写入主题设置并<b>立即刷新主菜单</b>，<b>压缩包不会保存到掌机</b>。本地主题库只读取 /data/banana/themes 里的<b>主题 JSON 文件</b>（每个 JSON 即一个已安装主题），排版与在线主题一致（卡片 + 预览图）：先在在线索引里匹配预览截图，没有就在已解压的主题文件里找图（主界面截图 / 背景图 / logo）。「应用主题」切换 theme 设置并立即刷新主菜单；「删除」移除该主题的 JSON 与它安装的文件；「📥 导入本地主题」可一次选择多个主题 ZIP 批量导入，也支持<b>合集包（内含主题 ZIP，可多级嵌套，如「合集套合集」）</b>：上传后先列出包里找到的主题，勾选后批量解压覆盖安装（不保留 ZIP）；<b>导入不会自动切换当前主题</b>，导入后在本地主题列表点「应用主题」才会生效。「恢复默认」把主题设置还原为默认并立即生效（保留已安装的主题文件）。默认主题 <b>Banana Dusk</b> 随应用预置并自动解压安装，<b>不能删除</b>。</div>
  <div class="chips" id="statline"><span class="chip">正在读取…</span></div>
 </div>
 <div class="row">
  <button class="btn" id="btnRefresh" onclick="loadIndex(true)">🔄 刷新在线列表</button>
  <button class="btn" id="btnImport" onclick="document.getElementById('impFile').click()" title="可一次选择多个主题 ZIP；也支持内含多级 ZIP 的合集包（上传后勾选批量导入；导入不会自动应用主题）">📥 导入本地主题</button>
  <input id="impFile" type="file" accept=".zip,application/zip" multiple style="display:none" onchange="importFiles(this)">
  <button class="btn danger" id="btnRestore" onclick="restoreDefault()">♻ 恢复默认</button>
 </div>
</div>

<div class="card">
 <div class="tabs">
  <button class="tab on" id="tabLocal" onclick="setLibTab('local')">📦 本地主题库 <span class="tabn" id="tabLocalN">0</span></button>
  <button class="tab" id="tabOnline" onclick="setLibTab('online')">🌐 在线主题 <span class="tabn" id="tabOnlineN"></span></button>
  <span class="sp"></span>
  <span class="sub" id="libPath"></span>
 </div>
 <div id="paneLocal">
  <div id="localList" class="wall"><div class="empty">正在读取主题库…</div></div>
 </div>
 <div id="paneOnline" style="display:none">
  <div class="row" style="justify-content:space-between">
   <div id="onlineInfo" class="sub"></div>
   <div class="row">
    <input id="q" type="search" placeholder="搜索主题名 / 作者 / 说明" oninput="renderOnline()">
    <select id="ftype" onchange="renderOnline()">
     <option value="">全部类型</option>
     <option value="layout">布局主题</option>
     <option value="color">配色主题</option>
    </select>
   </div>
  </div>
  <div id="onlineWall" class="wall"><div class="empty">正在从主题网站读取在线列表…</div></div>
 </div>
</div>
</main>
<div id="tst" class="toast"></div>
<script>
const ROOT=@@ROOT@@;
const TKEY='cfm_theme_idx';
let IDX=null,LOCAL=[],APPLIED=null,DEST='',LIB='',SETTINGS='',BUSY={};
let DLQ=[],DLRUN=false,DLSTAT={done:0,fail:0,total:0};
let LIBTAB='local';
function setLibTab(t,save){
 LIBTAB=t==='online'?'online':'local';
 var l=LIBTAB==='local';
 document.getElementById('paneLocal').style.display=l?'':'none';
 document.getElementById('paneOnline').style.display=l?'none':'';
 document.getElementById('tabLocal').className='tab'+(l?' on':'');
 document.getElementById('tabOnline').className='tab'+(l?'':' on');
 if(!save){try{localStorage.setItem('cfm_theme_tab',LIBTAB)}catch(e){}}
}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function fmtSize(n){n=Number(n||0);if(!n)return '0 B';var u=['B','KB','MB','GB'],i=0;while(n>=1024&&i<3){n/=1024;i++}return (i?n.toFixed(1):n)+' '+u[i]}
let _tt=null;
function toast(msg){var t=document.getElementById('tst');t.textContent=msg;t.classList.add('on');clearTimeout(_tt);_tt=setTimeout(function(){t.classList.remove('on')},4200)}
function jget(url){return fetch(url,{cache:'no-store'}).then(function(r){return r.json()})}
function typeText(t){return t==='layout'?'布局':(t==='edge3d'?'魔改':'配色')}
function localByZip(z){for(var i=0;i<LOCAL.length;i++){if(LOCAL[i].file===z)return LOCAL[i]}return null}
function localForIndex(t){for(var i=0;i<LOCAL.length;i++){var l=LOCAL[i];if((l.entry&&l.entry===t.entry)||l.file===t.zip)return l}return null}
function renderStats(){
 var el=document.getElementById('statline');var h='';
 h+='<span class="chip">主题库：'+esc(LIB||'/data/banana/themes')+'（'+LOCAL.length+' 个已安装主题）</span>';
 if(APPLIED&&(APPLIED.entry||APPLIED.zip))h+='<span class="chip ok">当前已应用：'+esc(APPLIED.name||APPLIED.entry||APPLIED.zip)+'（'+esc(APPLIED.theme||'')+'）</span>';
 else h+='<span class="chip">当前：未应用本页主题（系统默认）</span>';
 h+='<span class="chip">主题目录：'+esc(DEST||'/data/banana/themes')+'</span>';
 el.innerHTML=h;
 document.getElementById('libPath').textContent=LIB||'';
 var tn=document.getElementById('tabLocalN');if(tn)tn.textContent=LOCAL.length;
}
function renderLocal(){
 var el=document.getElementById('localList');var arr=LOCAL||[];
 if(!arr.length){el.innerHTML='<div class="empty">主题库还是空的：到「🌐 在线主题」点「下载安装」，或点上方「📥 导入本地主题」，主题会自动解压安装到 /data/banana/themes。</div>';return}
 var h='';
 arr.forEach(function(t){
  var badge=t.type?'<span class="tbadge '+esc(t.type)+'">'+typeText(t.type)+'</span>':'';
  var po=t.preview_online||'',pl=t.preview_local||'',th='';
  if(po||pl)th='<img loading="lazy" alt="" src="'+esc(po||pl)+'"'+(po&&pl?' data-fb="'+esc(pl)+'"':'')+' onerror="previewFail(this)">';
  else th='<span>无预览</span>';
  h+='<div class="tcard">';
  h+='<div class="thumb" style="cursor:zoom-in" data-f="'+esc(t.file)+'" onclick="themeDetail(this.getAttribute(\'data-f\'))" title="'+(po||pl?'主题预览图（点击查看完整说明与双屏预览）':'点击查看完整说明与双屏预览')+'">'+th+'</div>';
  h+='<div class="tmeta"><div class="tname">'+esc(t.name||t.file)+' '+badge+(t.applied?' <span class="chip ok">已应用</span>':'')+(t.default?' <span class="chip def" title="随应用预置的默认主题，不能删除">🔒 默认主题</span>':'')+'</div>';
  h+='<div class="sub">'+esc(t.author||'—')+' · v'+esc(t.index_version||t.version||'?')+' · '+esc(t.size_text||fmtSize(t.size))+'</div>';
  h+='<div class="tdesc">'+(t.ok?esc(t.description||t.file):'<span style="color:#c0392b">'+esc(t.error||'无法读取主题文件')+'</span>')+'</div>';
  h+='<div class="tacts">';
  if(t.ok)h+='<button class="btn sm" data-f="'+esc(t.file)+'" onclick="themeDetail(this.getAttribute(\'data-f\'))">详情</button>';
  if(t.ok)h+='<button class="btn pri sm" data-f="'+esc(t.file)+'" onclick="applyTheme(this.getAttribute(\'data-f\'))" '+(BUSY[t.file]?'disabled':'')+'>'+(BUSY[t.file]==='apply'?'应用中…':'应用主题')+'</button>';
  if(t.default)h+='<button class="btn sm" disabled title="默认主题随应用预置，不能删除">🔒 不可删除</button>';
  else h+='<button class="btn danger sm" data-f="'+esc(t.file)+'" onclick="delTheme(this.getAttribute(\'data-f\'))">删除</button>';
  h+='</div></div></div>';
 });
 el.innerHTML=h;
}
function renderOnline(){
 var el=document.getElementById('onlineWall');var arr=(IDX&&IDX.themes)||[];
 var tn=document.getElementById('tabOnlineN');if(tn)tn.textContent=IDX?arr.length:'';
 var q=(document.getElementById('q').value||'').trim().toLowerCase();
 var ft=document.getElementById('ftype').value;
 var list=arr.filter(function(t){
  if(ft&&t.type!==ft)return false;
  if(!q)return true;
  return (t.name+' '+t.author+' '+t.description+' '+t.id).toLowerCase().indexOf(q)>=0;
 });
 var info=document.getElementById('onlineInfo');
 var qi=dlQueueInfo();
 if(IDX&&IDX.error)info.innerHTML='<span style="color:#c08a2a">'+esc(IDX.error)+'</span>'+(IDX.cached?'（显示上次缓存的列表）':'')+esc(qi);
 else info.textContent=IDX?('共 '+arr.length+' 个主题，显示 '+list.length+' 个'+(IDX.cached?' · 来自缓存':'')+qi):'';
 if(!list.length){el.innerHTML='<div class="empty">'+(arr.length?'没有匹配的主题。':'暂无在线主题。')+'</div>';return}
 var h='';
 list.forEach(function(t){
  var has=localForIndex(t);var busy=BUSY['dl:'+t.id];
  h+='<div class="tcard">';
  h+='<div class="thumb">'+(t.preview_top?'<img loading="lazy" src="'+esc(t.preview_top)+'" alt="" onerror="this.parentNode.textContent=\'无预览\'">':'无预览')+'</div>';
  h+='<div class="tmeta"><div class="tname">'+esc(t.name)+' <span class="tbadge '+esc(t.type)+'">'+typeText(t.type)+'</span></div>';
  h+='<div class="sub">'+esc(t.author||'—')+' · v'+esc(t.version||'?')+' · '+esc(fmtSize(t.size))+(t.license?' · '+esc(t.license):'')+'</div>';
  h+='<div class="tdesc">'+esc(t.description||'')+'</div>';
  h+='<div class="tacts">';
  if(has&&has.ok)h+='<button class="btn sm" disabled>✓ 已安装</button>';
  else h+='<button class="btn pri sm" data-id="'+esc(t.id)+'" onclick="downloadTheme(this.getAttribute(\'data-id\'))" '+(busy?'disabled':'')+'>'+(busy==='run'?'⬇ 安装中…':(busy==='q'?'⏳ 排队中…':'⬇ 下载安装'))+'</button>';
  if(has&&has.ok&&!has.applied)h+='<button class="btn sm" data-f="'+esc(has.file)+'" onclick="applyTheme(this.getAttribute(\'data-f\'))" '+(BUSY[has.file]?'disabled':'')+'>'+(BUSY[has.file]==='apply'?'应用中…':'应用主题')+'</button>';
  h+='</div></div></div>';
 });
 el.innerHTML=h;
}
function previewFail(img){
 var fb=img.getAttribute('data-fb');
 if(fb){img.removeAttribute('data-fb');img.src=fb;return}
 img.onerror=null;img.parentNode.innerHTML='<span>无预览</span>';
}
function applyResult(r){
 if(r.themes){LOCAL=r.themes} if('applied' in r){APPLIED=r.applied}
 renderStats();renderLocal();renderOnline();
}
function loadIndex(force){
 document.getElementById('btnRefresh').disabled=true;
 jget('/api/themes/index'+(force?'?force=1':'')).then(function(r){
  IDX=r;renderOnline();
  if(r.error&&!r.themes.length)toast(r.error);
  else if(r.themes&&r.themes.length)loadLocal();
 }).catch(function(e){toast('读取在线主题失败：'+e)}).then(function(){document.getElementById('btnRefresh').disabled=false});
}
function loadLocal(){
 return jget('/api/themes/local').then(function(r){
  if(!r.ok){toast(r.error||'读取主题库失败');return}
  LOCAL=r.themes||[];APPLIED=r.applied||null;DEST=r.dest||'';LIB=r.library||'';SETTINGS=r.settings||'';
  renderStats();renderLocal();renderOnline();
 }).catch(function(e){toast('读取主题库失败：'+e)});
}
function loadAll(){loadLocal();loadIndex(false)}
/* 下载安装队列：连续点多个「下载安装」按点击顺序逐个下载并解压安装，前一个结束（成功或失败）再下下一个；服务端也串行，不会并发抢带宽 / 临时文件 */
function idxTheme(id){var arr=(IDX&&IDX.themes)||[];for(var i=0;i<arr.length;i++){if(arr[i].id===id)return arr[i]}return null}
function themeName(id){var t=idxTheme(id);return (t&&t.name)||id}
function dlQueueInfo(){var n=DLQ.length;if(!DLRUN&&!n)return '';return ' · 下载队列：'+(DLRUN?'下载中 1 个':'空闲')+(n?'，排队 '+n+' 个':'')}
function downloadTheme(id){
 if(BUSY['dl:'+id])return;
 var t=idxTheme(id);
 if(t&&localForIndex(t)){renderOnline();return}
 BUSY['dl:'+id]='q';DLQ.push(id);DLSTAT.total++;
 var ahead=(DLRUN?1:0)+DLQ.length-1;
 renderOnline();
 toast(ahead>0?('已加入下载安装队列：'+themeName(id)+'（前面还有 '+ahead+' 个）'):('开始下载安装：'+themeName(id)));
 pumpDLQ();
}
function finishDLQ(){
 if(DLSTAT.total<=1){DLSTAT={done:0,fail:0,total:0};return}
 var ok=DLSTAT.done,f=DLSTAT.fail;DLSTAT={done:0,fail:0,total:0};
 toast(f?('下载安装队列结束：成功 '+ok+' 个，失败 '+f+' 个（失败的可以再点一次重试）'):('下载安装队列完成：'+ok+' 个主题已解压安装到主题库'));
}
function pumpDLQ(){
 if(DLRUN)return;
 var id=DLQ.shift();
 if(!id){DLRUN=false;renderOnline();finishDLQ();return}
 DLRUN=true;BUSY['dl:'+id]='run';renderOnline();
 function next(){DLRUN=false;pumpDLQ()}
 jget('/api/themes/download?id='+encodeURIComponent(id)).then(function(r){
  delete BUSY['dl:'+id];
  var rest=DLQ.length;
  if(r&&r.ok){
   DLSTAT.done++;applyResult(r);
   toast((r.already?'主题已安装：':'已下载安装并应用：')+(r.name||r.file)+(rest?'（队列还剩 '+rest+' 个）':''));
  }else{
   DLSTAT.fail++;renderOnline();
   toast('下载安装失败「'+themeName(id)+'」：'+((r&&r.error)||'未知错误')+(rest?'，继续下一个…':''));
  }
  next();
 }).catch(function(e){
  delete BUSY['dl:'+id];DLSTAT.fail++;renderOnline();
  toast('下载安装失败「'+themeName(id)+'」：'+((e&&e.message)||e)+(DLQ.length?'，继续下一个…':''));
  next();
 });
}
/* 主题详情：完整说明 + 实机双屏预览（上屏 / 下屏）+ 应用 / 删除 */
function closeThemeDetail(){var d=document.getElementById('themeDetail');if(d&&d.parentNode)d.parentNode.removeChild(d)}
function themeDetailApply(){var d=document.getElementById('themeDetail');if(!d||!d._file)return;var f=d._file;closeThemeDetail();applyTheme(f)}
function themeDetailDelete(){var d=document.getElementById('themeDetail');if(!d||!d._file)return;var f=d._file;closeThemeDetail();delTheme(f)}
function themeDetail(file){
 var t=null,i;for(i=0;i<(LOCAL||[]).length;i++){if(LOCAL[i].file===file){t=LOCAL[i];break}}
 if(!t)return;
 closeThemeDetail();
 var dark=document.documentElement.classList.contains('dark');
 var mask=document.createElement('div');mask.id='themeDetail';mask._file=t.file;
 mask.style.cssText='position:fixed;inset:0;z-index:9997;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;padding:12px';
 var box=document.createElement('div');
 box.style.cssText='background:'+(dark?'#1a212a':'#fff')+';color:'+(dark?'#e6edf5':'#222')+';border:1px solid '+(dark?'#33404e':'#e2e8ef')+';border-radius:14px;max-width:760px;width:100%;max-height:92vh;overflow:auto;box-shadow:0 12px 40px rgba(0,0,0,.5);font:13.5px -apple-system,system-ui,"Segoe UI",sans-serif';
 var hd=document.createElement('div');
 hd.style.cssText='display:flex;align-items:flex-start;gap:10px;padding:14px 16px 6px;position:sticky;top:0;background:'+(dark?'#1a212a':'#fff')+';z-index:1;border-bottom:1px solid '+(dark?'#2a3644':'#eef2f6')+'';
 hd.innerHTML='<div style="flex:1;min-width:0"><div style="font-weight:700;font-size:16px;line-height:1.35">'+esc(t.name||t.file)+'</div><div style="font-size:12px;opacity:.7;margin-top:3px;word-break:break-all">'+esc(t.file)+(t.applied?' · 已应用':'')+(t.default?' · 默认主题':'')+'</div></div><button type="button" class="btn sm" onclick="closeThemeDetail()">关闭</button>';
 box.appendChild(hd);
 var shots=document.createElement('div');
 shots.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px;padding:10px 16px 4px';
 function shot(label,url){
  var cell=document.createElement('div');
  var cap=document.createElement('div');cap.textContent=label;cap.style.cssText='font-size:12px;opacity:.72;margin-bottom:4px';
  cell.appendChild(cap);
  var fr=document.createElement('div');fr.style.cssText='aspect-ratio:4/3;background:#101820;border:1px solid '+(dark?'#33404e':'#d8dee6')+';border-radius:9px;overflow:hidden;display:flex;align-items:center;justify-content:center;color:#7b8a9a;font-size:12px';
  if(url){var img=document.createElement('img');img.src=url;img.alt=label;img.style.cssText='width:100%;height:100%;object-fit:contain;display:block';img.onerror=function(){fr.textContent='预览图加载失败'};fr.appendChild(img)}else{fr.textContent='暂无'+label}
  cell.appendChild(fr);
  return cell;
 }
 shots.appendChild(shot('上屏预览',t.preview_local||''));
 shots.appendChild(shot('下屏预览',t.preview_bottom_local||''));
 box.appendChild(shots);
 var bd=document.createElement('div');bd.style.cssText='padding:10px 16px 4px';
 var desc=t.description||'（这个主题没有填写描述）';
 bd.innerHTML='<div style="font-size:12px;opacity:.65;margin-bottom:4px">主题说明</div><div style="font-size:13.5px;line-height:1.7;white-space:pre-wrap;word-break:break-word">'+esc(desc)+'</div>';
 box.appendChild(bd);
 var info=document.createElement('div');
 info.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:6px 16px;padding:10px 16px 4px;font-size:12.5px';
 var rows=[['作者',t.author||'—'],['类型',t.type?(t.type==='layout'?'布局主题':'配色主题'):'—'],['底色',t.base==='dark'?'深色':(t.base==='light'?'浅色':(t.base||'—'))],['强调色',t.accent||'—'],['大小',t.size_text||fmtSize(t.size||0)],['版本',t.index_version||t.version||'—'],['来源',t.source==='import'?'本地导入':(t.source==='online'?'在线下载':(t.source==='default'?'内置默认':'预置 / 迁移'))],['入口文件',t.file]];
 var ih='';rows.forEach(function(r){ih+='<div style="display:flex;gap:6px;min-width:0"><span style="opacity:.6;flex:0 0 auto">'+esc(r[0])+'</span><span style="word-break:break-all">'+esc(String(r[1]))+'</span></div>'});
 if(t.accent&&/^#([0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(t.accent)){ih+='<div style="display:flex;align-items:center;gap:6px"><span style="display:inline-block;width:14px;height:14px;border-radius:4px;border:1px solid rgba(128,128,128,.5);background:'+esc(t.accent)+'"></span><span style="opacity:.7">主题强调色</span></div>'}
 info.innerHTML=ih;box.appendChild(info);
 var ft=document.createElement('div');ft.style.cssText='display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;padding:12px 16px 16px';
 var fb='';
 if(t.ok)fb+='<button type="button" class="btn pri" onclick="themeDetailApply()">应用主题</button>';
 if(!t.default)fb+='<button type="button" class="btn danger" onclick="themeDetailDelete()">删除</button>';
 fb+='<button type="button" class="btn" onclick="closeThemeDetail()">关闭</button>';
 ft.innerHTML=fb;box.appendChild(ft);
 mask.appendChild(box);
 mask.addEventListener('click',function(e){if(e.target===mask)closeThemeDetail()});
 document.body.appendChild(mask);
}
document.addEventListener('keydown',function(e){if(e.key==='Escape'||e.key==='Esc')closeThemeDetail()});
function applyTheme(file){
 if(BUSY[file])return;
 var lt=null;for(var i=0;i<(LOCAL||[]).length;i++){if(LOCAL[i].file===file){lt=LOCAL[i];break}}
 var isEdge=!!(lt&&lt.type==='edge3d');
 if(!window.confirm(isEdge?('启用胖头鱼魔改主题包「'+file+'」？\n\n将把掌机主菜单切换到 Edge 3D 界面并立即重载（点「恢复默认主题」或重启掌机回原版）。'):('应用主题「'+file+'」？\n\n将把当前主题切换为它（写入 theme 设置）并立即刷新掌机主菜单。')))return;
 BUSY[file]='apply';renderLocal();renderOnline();
 jget('/api/themes/apply?file='+encodeURIComponent(file)).then(function(r){
  delete BUSY[file];
  if(!r.ok){toast(r.error||'应用失败');renderLocal();renderOnline();return}
  applyResult(r);
  if(r.edge3d){toast(r.message||('已启用胖头鱼魔改主题包：'+(r.name||r.file)));return}
  var msg='已应用：'+r.name+'（theme = '+(r.theme_value||'')+'）';
  if(!r.setting_ok)toast(msg+'；但写入主题设置失败：'+r.setting_error);
  else if(r.reloaded)toast(msg+'；掌机主菜单已立即刷新主题'+(r.edge3d_kept?'（Edge 3D 已保持启用）':''));
  else toast(msg+'；掌机主菜单下次启动生效');
 }).catch(function(e){delete BUSY[file];renderLocal();renderOnline();toast('应用失败：'+e)});
}
function delTheme(file){
 if(!window.confirm('从主题库卸载并删除主题「'+file+'」（入口 JSON 及它安装的主题文件）？'))return;
 jget('/api/themes/delete?file='+encodeURIComponent(file)).then(function(r){
  if(!r.ok){toast(r.error||'删除失败');return}
  applyResult(r);toast('已删除主题：'+(r.name||file)+'（移除 '+(r.removed||0)+' 个文件）');
 }).catch(function(e){toast('删除失败：'+e)});
}
function restoreDefault(){
 if(!window.confirm('恢复默认主题？\n\n将把主题设置还原为默认（dark）并立即刷新主菜单；已经安装到主题库的主题文件会保留。'))return;
 jget('/api/themes/restore').then(function(r){
  if(!r.ok){toast(r.error||'恢复失败');return}
  applyResult(r);
  toast('已恢复默认主题（theme = '+r.theme+'）'+(r.setting_ok?(r.reloaded?'，掌机主菜单已立即刷新':'，下次启动生效'):'；设置写入失败：'+r.setting_error));
 }).catch(function(e){toast('恢复失败：'+e)});
}
/* 导入本地主题：支持一次选多个主题 ZIP 逐个导入；也支持合集包（多级嵌套 ZIP）——扫描后弹窗勾选批量导入 */
let IMP_PENDING=[];
function impCombine(groups){
 var out=[];
 groups.forEach(function(g){(g.items||[]).forEach(function(it){out.push(Object.assign({},it,{_sid:g.sid,_zip:g.name||''}))})});
 return out;
}
function impClosePicker(){var d=document.getElementById('impPick');if(d&&d.parentNode)d.parentNode.removeChild(d)}
function impPickCount(){var d=document.getElementById('impPick');if(!d)return 0;var n=0;d.querySelectorAll('input[type=checkbox][data-idx]').forEach(function(c){if(c.checked)n++});return n}
function impPickRefresh(){
 var d=document.getElementById('impPick');if(!d)return;
 var n=impPickCount();var btn=document.getElementById('impPickGo');if(btn){btn.textContent='导入选中（'+n+' 个）';btn.disabled=!n||!!btn._busy}
 var c=document.getElementById('impPickCnt');if(c)c.textContent='已选 '+n+' / '+IMP_PENDING.length+' 个';
}
function impPickAll(on){var d=document.getElementById('impPick');if(!d)return;d.querySelectorAll('input[type=checkbox][data-idx]').forEach(function(c){c.checked=on});impPickRefresh()}
function impPickNew(){var d=document.getElementById('impPick');if(!d)return;d.querySelectorAll('input[type=checkbox][data-idx]').forEach(function(c){c.checked=!IMP_PENDING[parseInt(c.getAttribute('data-idx'),10)].installed});impPickRefresh()}
function impOpenPicker(groups){
 IMP_PENDING=impCombine(groups);
 if(!IMP_PENDING.length)return;
 impClosePicker();
 var dark=document.documentElement.classList.contains('dark');
 var d=document.createElement('div');d.id='impPick';
 d.style.cssText='position:fixed;inset:0;z-index:9998;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;padding:12px';
 var box=document.createElement('div');
 box.style.cssText='background:'+(dark?'#1a212a':'#fff')+';color:'+(dark?'#e6edf5':'#222')+';border:1px solid '+(dark?'#33404e':'#e2e8ef')+';border-radius:14px;max-width:540px;width:100%;max-height:88vh;display:flex;flex-direction:column;box-shadow:0 12px 40px rgba(0,0,0,.45);font:13.5px -apple-system,system-ui,"Segoe UI",sans-serif';
 var hd=document.createElement('div');hd.style.cssText='padding:14px 16px 8px';
 hd.innerHTML='<div style="font-weight:700;font-size:15px">📦 批量选择导入</div><div style="font-size:12.5px;opacity:.78;margin-top:4px;line-height:1.55">在压缩包里找到 <b>'+IMP_PENDING.length+'</b> 个主题（已自动识别多级嵌套 ZIP）。勾选后点「导入选中」：逐个解压覆盖到主题目录并登记（不保留 ZIP）；<b>导入不会自动切换当前主题</b>，完成后再到本地主题列表点「应用主题」。</div>';
 box.appendChild(hd);
 var tb=document.createElement('div');tb.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:0 16px 8px;font-size:12.5px';
 tb.innerHTML='<button type="button" class="btn sm" onclick="impPickAll(true)">全选</button><button type="button" class="btn sm" onclick="impPickAll(false)">全不选</button><button type="button" class="btn sm" onclick="impPickNew()">仅未安装</button><span id="impPickCnt" style="opacity:.7;margin-left:auto"></span>';
 box.appendChild(tb);
 var list=document.createElement('div');list.style.cssText='overflow:auto;padding:0 10px 6px;flex:1;min-height:120px;-webkit-overflow-scrolling:touch';
 IMP_PENDING.forEach(function(it,idx){
  var row=document.createElement('label');row.style.cssText='display:flex;gap:9px;align-items:flex-start;padding:7px 8px;border-radius:8px;cursor:pointer';
  row.onmouseenter=function(){row.style.background=dark?'#232c37':'#f2f5f9'};
  row.onmouseleave=function(){row.style.background='transparent'};
  var cb=document.createElement('input');cb.type='checkbox';cb.checked=!it.installed;cb.setAttribute('data-idx',String(idx));cb.style.cssText='margin-top:2px;width:16px;height:16px;flex:0 0 auto;accent-color:#3a7bd5';cb.onchange=impPickRefresh;
  row.appendChild(cb);
  var tx=document.createElement('div');tx.style.cssText='min-width:0;flex:1';
  var badge=it.type?' <span class="tbadge '+esc(it.type)+'">'+typeText(it.type)+'</span>':'';
  var inst=it.installed?' <span class="chip def">已安装·重新导入将覆盖</span>':'';
  var parts=[fmtSize(it.size)];
  if(it.rel){var dir=it.rel.split('/').slice(0,-1).join(' / ');if(dir)parts.push(dir)}
  if(it.author)parts.push(it.author);
  tx.innerHTML='<div style="font-weight:600;line-height:1.35">'+esc(it.name)+badge+inst+'</div>'+(it.description?'<div style="font-size:12px;opacity:.82;margin-top:2px;line-height:1.4">'+esc(it.description)+'</div>':'')+'<div style="font-size:11.5px;opacity:.68;margin-top:2px;word-break:break-all">'+esc(parts.join(' · '))+'</div>';
  row.appendChild(tx);
  list.appendChild(row);
 });
 box.appendChild(list);
 var ft=document.createElement('div');ft.style.cssText='display:flex;justify-content:flex-end;gap:8px;padding:10px 16px 14px;flex-wrap:wrap';
 var cancel=document.createElement('button');cancel.type='button';cancel.className='btn';cancel.textContent='取消';cancel.onclick=impClosePicker;
 var go=document.createElement('button');go.type='button';go.id='impPickGo';go.className='btn pri';go.onclick=impCommit;
 ft.appendChild(cancel);ft.appendChild(go);box.appendChild(ft);
 d.appendChild(box);
 d.addEventListener('click',function(e){if(e.target===d)impClosePicker()});
 document.body.appendChild(d);
 impPickRefresh();
}
function impCommit(){
 var d=document.getElementById('impPick');if(!d)return;
 var go=document.getElementById('impPickGo');if(!go||go._busy)return;
 var picks=[];
 d.querySelectorAll('input[type=checkbox][data-idx]').forEach(function(c){
  if(c.checked){var it=IMP_PENDING[parseInt(c.getAttribute('data-idx'),10)];if(it)picks.push([it._sid,it.id])}
 });
 if(!picks.length){toast('请先勾选要导入的主题');return}
 go._busy=true;go.disabled=true;go.textContent='批量导入中…（'+picks.length+' 个，请稍候）';
 fetch('/api/themes/import?commit=1',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({picks:picks})})
 .then(function(r){return r.json()}).then(function(r){
  go._busy=false;
  if(!r||!r.ok){go.disabled=false;impPickRefresh();toast((r&&r.error)||'批量导入失败');return}
  impClosePicker();applyResult(r);
  var ok=r.installed||0,f=r.failed||0;
  var msg='批量导入完成：已安装 '+ok+' 个主题'+(f?('，失败 '+f+' 个（可重新上传重试）'):'');
  msg+='；未自动切换主题，可在本地主题列表点「应用主题」';
  toast(msg);
 }).catch(function(e){go._busy=false;go.disabled=false;impPickRefresh();toast('批量导入失败：'+((e&&e.message)||e))});
}
function importFiles(inp){
 var fs=[];for(var i=0;i<(inp.files?inp.files.length:0);i++)fs.push(inp.files[i]);
 if(!fs.length)return;
 var good=[],bad=[];
 fs.forEach(function(f){
  if(!/\.zip$/i.test(f.name))bad.push('「'+f.name+'」不是 .zip');
  else if(f.size>64*1024*1024)bad.push('「'+f.name+'」超过 64 MB');
  else good.push(f);
 });
 if(!good.length){toast('只能导入不超过 64 MB 的 .zip 主题包');inp.value='';return}
 var btn=document.getElementById('btnImport');btn.disabled=true;
 var groups=[],singles=[],errs=[],idx=0;
 function step(){
  if(idx>=good.length)return Promise.resolve();
  var f=good[idx];idx++;
  btn.textContent=good.length>1?('上传解析 '+idx+'/'+good.length+'…'):'上传解析中…';
  return fetch('/api/themes/import?name='+encodeURIComponent(f.name),{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:f})
   .then(function(r){return r.json()}).then(function(r){
    if(!r||!r.ok){errs.push('「'+f.name+'」'+((r&&r.error)||'导入失败'));return}
    if(r.need_select){groups.push({sid:r.sid,name:f.name,items:r.items||[]});applyResult(r);return}
    applyResult(r);singles.push(r);
   }).catch(function(e){errs.push('「'+f.name+'」'+((e&&e.message)||e))});
 }
 var chain=good.reduce(function(p){return p.then(step)},Promise.resolve());
 chain.then(function(){
  btn.disabled=false;btn.textContent='📥 导入本地主题';inp.value='';
  if(groups.length){
   if(singles.length||errs.length)toast('已直接导入 '+singles.length+' 个主题'+(errs.length?('，失败 '+errs.length+' 个'):'')+'；另有合集包待勾选导入');
   impOpenPicker(groups);return;
  }
  if(good.length===1&&singles.length===1&&!errs.length){
   var r=singles[0];
   if(r.edge3d){toast('已导入胖头鱼魔改主题包：'+(r.name||r.file)+(r.edge3d_version?('（Edge 3D '+r.edge3d_version+'）'):'')+'；已安装到 '+r.dest+'，未自动启用，请到本地主题列表点「应用主题」');return}
   var msg='已导入并安装：'+(r.name||r.file)+'（解压 '+(r.count||0)+' 个文件到 '+r.dest+'）；未自动切换主题，可在本地主题列表点「应用主题」';
   toast(msg);return;
  }
  var msg='批量导入完成：成功 '+singles.length+' 个'+(errs.length?('，失败 '+errs.length+' 个'):'')+(bad.length?('，跳过 '+bad.length+' 个'):'');
  if(errs.length)msg+='（'+errs[0]+'）';else if(bad.length)msg+='（'+bad[0]+'）';
  msg+='；导入的主题未自动切换';
  toast(msg);
 });
}
function themeToggle(){
 var d=document.documentElement.classList.toggle('dark');
 try{localStorage.setItem('bfm_theme',d?'1':'0')}catch(e){}
 document.getElementById('th').textContent=d?'☀ 浅色':'🌙 深色';
}
@@AWJS@@
document.getElementById('th').textContent=document.documentElement.classList.contains('dark')?'☀ 浅色':'🌙 深色';
try{LIBTAB=localStorage.getItem('cfm_theme_tab')==='online'?'online':'local'}catch(e){}
setLibTab(LIBTAB,true);
loadAll();
@@AWINIT@@
</script>
</body></html>
"""

AW_JS = r"""/* ---------- 防休眠：掌机端与网页端共享开关 + 倒计时选项（10 / 20 / 30 分钟 / 不限时） ---------- */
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

"""
AW_INIT = "awInit();\n"


def render_themes(root_key=None, roots=None):
    rk = html.escape(root_key or "card1")
    q = urllib.parse.quote(rk, safe="")
    return (THEME_TPL
            .replace("@@ROOT@@", json.dumps(rk))
            .replace("@@HOME@@", "/?root=" + q)
            .replace("@@LIB@@", "/library?root=" + q)
            .replace("@@STORE@@", "/store?root=" + q)
            .replace("@@MEDIA@@", "/media?root=" + q)
            .replace("@@AWJS@@", AW_JS)
            .replace("@@AWINIT@@", AW_INIT))
