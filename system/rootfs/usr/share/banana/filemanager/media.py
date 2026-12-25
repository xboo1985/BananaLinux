"""素材刮削（封面）——独立模块。

流程（全部在掌机端 CFM 内完成，不依赖电脑浏览器）：
  1. 用户在卡里放素材源（例如 /data/media_src/GB媒体资源/封面.zip，
     保留原文件夹结构即可，不必解压；也支持解压成同名文件夹）。
  2. 页面读取卡上 roms/<平台>/ 的 ROM 列表，用随包的 media_index.json.gz（由
     GB GBC GBA NDS 素材汇总对应表.xlsx 生成，中文名/英文名与素材库文件对应）匹配：
       T1 精确（中文名 / 英文名归一化相等）
       T2 去尾数（冒险岛1 -> 冒险岛 等，候选需人工确认）
       T3 包含（候选需人工确认）
  3. 用户勾选要补的封面后，服务端直接从素材 zip 读图（PNG/JPG，WebP 跳过），
     写入 roms/<平台>/media/box/<ROM名>.<png|jpg>，每个文件 fsync + 原子替换，
     整批结束 os.sync() 落盘。
  4. 引擎 MediaIndex 只认 png/jpg、按 ROM 文件名 stem 匹配，所以写入名 = 卡上 ROM 的 stem。
  5. 在线刮削（media_online.py）：走掌机自带 banana-scrape（libretro-thumbnails /
     TwilightBoxart，按 settings.conf 的 boxart_source）补封面。
     界面已移除服务器匹配与实体卡带 / 卡带标签功能，只保留封面。

只使用标准库（掌机端无 Pillow：不缩放不转码，原图复制；WebP 提示先转换）。
"""
import gzip
import html
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import zipfile

try:                      # 在线刮削（掌机 banana-scrape 优先 → 在线素材库 API 兜底）与主题显示能力检测
    import media_online as _online
except Exception:         # pragma: no cover
    _online = None

SYSTEMS = [("gb", "GB"), ("gbc", "GBC"), ("gba", "GBA"), ("nds", "NDS")]
SYSTEM_IDS = [s for s, _ in SYSTEMS]
SYS_LABEL = dict(SYSTEMS)
SLOTS = [("box", "封面"), ("cart", "实体卡带"), ("label", "卡带标签")]
SLOT_IDS = [s for s, _ in SLOTS]
SLOT_LABEL = dict(SLOTS)
SRC_FOLDERS = {s: s.upper() + "媒体资源" for s in SYSTEM_IDS}
ZIP_NAMES = {"box": "封面.zip", "cart": "实体卡带.zip", "label": "卡带标签.zip"}
ROM_EXTS = {"gb": (".gb", ".zip", ".7z"), "gbc": (".gbc", ".gb", ".zip", ".7z"),
            "gba": (".gba", ".zip", ".7z"), "nds": (".nds", ".zip", ".7z")}
IMAGE_EXTS = (".png", ".jpg")
INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media_index.json.gz")

_PUNC = re.compile(r"[\s\-_·・:：!！?？,，.。'\"“”‘’()（）\[\]【】~～+＋&＆]")
_ALT = {"寶": "宝", "龍": "龙", "戰": "战", "傳": "传", "說": "说", "記": "记", "鬥": "斗",
        "獸": "兽", "夢": "梦", "國": "国", "愛": "爱", "機": "机", "動": "动", "薩": "萨",
        "爾": "尔", "達": "达", "賽": "赛", "亞": "亚", "麗": "丽", "銀": "银", "劍": "剑",
        "聖": "圣", "詩": "诗", "編": "编", "號": "号", "惡": "恶", "靈": "灵", "時": "时",
        "間": "间", "飛": "飞", "車": "车", "馬": "马", "魚": "鱼", "鳥": "鸟"}


def norm(s):
    """归一化：NFKC + 小写 + 去空格与常见标点。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    return _PUNC.sub("", s)


def norm_variants(s):
    base = norm(s)
    out = {base}
    simp = "".join(_ALT.get(c, c) for c in unicodedata.normalize("NFKC", s or ""))
    out.add(norm(simp))
    return out


# ---------- 索引（随包 media_index.json.gz） ----------
_IDX = None


def _index():
    global _IDX
    if _IDX is not None:
        return _IDX
    out = {}
    try:
        with gzip.open(INDEX_PATH, "rt", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    for sysn, entries in (raw.get("systems") or {}).items():
        if sysn not in SYSTEM_IDS:
            continue
        zh, en, norms = {}, {}, []
        for i, e in enumerate(entries):
            nz = norm(e[0] if len(e) > 0 else "")
            if nz:
                zh.setdefault(nz, []).append(i)
                norms.append((nz, i))
            ne = norm(e[1] if len(e) > 1 else "")
            if ne:
                en.setdefault(ne, []).append(i)
        out[sysn] = {"entries": entries, "zh": zh, "en": en, "norms": norms}
    _IDX = out
    return out


def _hits(mapping, s):
    seen = []
    for k in norm_variants(s):
        for i in mapping.get(k, []):
            if i not in seen:
                seen.append(i)
    return seen


def _mk_hits(pairs):
    seen, out = set(), []
    for i, ev in pairs:
        if i in seen:
            continue
        seen.add(i)
        out.append((i, ev))
    return out


def _match(sysn, stem):
    """返回 (tier, [(entry_idx, evidence), ...])；tier 为 T1/T2/T3/none。"""
    S = _index().get(sysn)
    if not S:
        return "none", []
    k = norm(stem)
    pairs = [(i, "中文名") for i in _hits(S["zh"], stem)]
    if not pairs:
        pairs = [(i, "英文名") for i in _hits(S["en"], stem)]
    if pairs:
        return "T1", _mk_hits(pairs)[:8]
    base = re.sub(r"(v\d+(?:\.\d+)*|汉化版?|中文版?|完美版?|修正版?|简体|繁体|简中|繁中|汉化|beta\d*|正式版)$", "", k)
    cand = []
    for v in (base, re.sub(r"\d+$", "", base)):
        if v and v != k:
            for i in S["zh"].get(v, []):
                if i not in cand:
                    cand.append(i)
    if cand:
        return "T2", _mk_hits([(i, "去尾数:" + v) for i in cand[:6]])
    L = len(k)
    pool = []
    if L >= 2:
        for a, i in S["norms"]:
            if len(a) >= 2 and (a in k or k in a) and abs(len(a) - L) <= max(2, L // 2):
                pool.append((abs(len(a) - L), i, a))
    if pool:
        pool.sort(key=lambda t: t[0])
        hits = []
        seen = set()
        for _, i, a in pool:
            if i in seen:
                continue
            seen.add(i)
            hits.append((i, "包含:" + a))
            if len(hits) >= 4:
                break
        return "T3", hits
    return "none", []


# ---------- 素材源探测 ----------
def _resolve_in_base(base, rel):
    b = os.path.realpath(base)
    rel = (rel or "").strip().strip("/\\")
    p = b if rel in ("", ".") else os.path.realpath(os.path.join(b, rel))
    if p != b and not p.startswith(b + os.sep):
        return None
    return p


def _probe_slots(sys_dir):
    res = {}
    for slot in SLOT_IDS:
        zp = os.path.join(sys_dir, ZIP_NAMES[slot])
        if os.path.isfile(zp):
            try:
                with zipfile.ZipFile(zp) as z:
                    n = sum(1 for i in z.infolist()
                            if not i.is_dir() and i.filename.lower().endswith(IMAGE_EXTS + (".webp",)))
                res[slot] = {"type": "zip", "path": zp, "count": n, "size": os.path.getsize(zp)}
            except Exception as e:
                res[slot] = {"type": "error", "path": zp, "count": 0, "size": 0, "error": str(e)[:80]}
            continue
        dp = os.path.join(sys_dir, SLOT_LABEL[slot])
        if os.path.isdir(dp):
            try:
                fs = [x for x in os.listdir(dp)
                      if x.lower().endswith(IMAGE_EXTS + (".webp",)) and os.path.isfile(os.path.join(dp, x))]
            except OSError:
                fs = []
            if fs:
                res[slot] = {"type": "dir", "path": dp, "count": len(fs), "size": 0}
    return res


def find_source(base, rel=None):
    rel0 = (rel or "").strip().strip("/\\")
    p = _resolve_in_base(base, rel0)
    if not p or not os.path.isdir(p):
        return {"ok": False, "dir": rel0, "abs": p or "", "systems": {},
                "error": "素材目录不存在：%s" % ("/data/" + rel0 if rel0 else "/data/")}
    systems = {}
    for sysn in SYSTEM_IDS:
        sd = os.path.join(p, SRC_FOLDERS[sysn])
        if os.path.isdir(sd):
            slots = _probe_slots(sd)
            if slots:
                systems[sysn] = slots
    if not systems:
        bn = os.path.basename(p)
        for sysn in SYSTEM_IDS:
            if bn == SRC_FOLDERS[sysn]:
                slots = _probe_slots(p)
                if slots:
                    systems[sysn] = slots
                break
    if not systems:
        return {"ok": False, "dir": rel0, "abs": p, "systems": {},
                "error": "没有在 %s 找到 GB/GBC/GBA/NDS媒体资源（或里面的 封面.zip / 实体卡带.zip / 卡带标签.zip）" % ("/data/" + rel0 if rel0 else "/data")}
    return {"ok": True, "dir": rel0, "abs": p, "systems": systems, "error": ""}


def _has_layout(p):
    for sysn in SYSTEM_IDS:
        sd = os.path.join(p, SRC_FOLDERS[sysn])
        if os.path.isdir(sd) and any(os.path.isfile(os.path.join(sd, ZIP_NAMES[s]))
                                    or os.path.isdir(os.path.join(sd, SLOT_LABEL[s])) for s in SLOT_IDS):
            return True
    return False


def autodetect(base):
    cands = ["media_src", "素材库", "素材", "media_sources", "GB GBC GBA NDS封面+实体卡带+卡带贴纸"]
    try:
        for n in sorted(os.listdir(base)):
            fp = os.path.join(base, n)
            if not os.path.isdir(fp) or n in cands:
                continue
            if n.lower() in ("media", "media_pack", "scrape", "roms_src") or "素材" in n:
                cands.append(n)
    except OSError:
        pass
    for c in cands:
        fs = find_source(base, c)
        if fs.get("ok"):
            return c, fs
    # 兜底：浅扫一层，看谁下面有 *媒体资源 目录
    try:
        for n in sorted(os.listdir(base))[:80]:
            fp = os.path.join(base, n)
            if os.path.isdir(fp) and _has_layout(fp):
                return n, find_source(base, n)
    except OSError:
        pass
    return "", {"ok": False, "dir": "", "abs": "", "systems": {}, "error": "没有自动找到素材目录"}


def _src_public(fs):
    systems = {}
    for sysn, slots in (fs.get("systems") or {}).items():
        systems[sysn] = {s: {"type": v.get("type"), "count": v.get("count", 0),
                            "size": v.get("size", 0), "error": v.get("error", "")}
                         for s, v in slots.items()}
    return {"ok": bool(fs.get("ok")), "dir": fs.get("dir", ""), "systems": systems,
            "error": fs.get("error", "")}


# ---------- 扫描卡上 ROM ----------
def _scan_roms(base):
    out = {}
    roms_root = os.path.join(base, "roms")
    for sysn in SYSTEM_IDS:
        d = os.path.join(roms_root, sysn)
        if not os.path.isdir(d):
            continue
        exts = ROM_EXTS[sysn]
        items, seen = [], set()
        for cur, dirs, files in os.walk(d):
            rel = os.path.relpath(cur, d)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            if depth >= 2:
                dirs[:] = []
            dirs[:] = [x for x in dirs if x.lower() != "media"]
            for f in sorted(files):
                low = f.lower()
                for e in exts:
                    if low.endswith(e) and len(low) > len(e):
                        stem = f[:-len(e)]
                        key = stem.lower()
                        if key in seen:
                            break
                        seen.add(key)
                        fp = os.path.join(cur, f)
                        try:
                            size = os.path.getsize(fp)
                        except OSError:
                            size = 0
                        items.append({"sys": sysn, "stem": stem, "name": f,
                                      "rel": os.path.relpath(fp, d).replace(os.sep, "/"), "size": size})
                        break
        items.sort(key=lambda it: it["rel"].lower())
        out[sysn] = items
    return out


def _scan_have(base, sysn):
    out = {}
    for slot in SLOT_IDS:
        d = os.path.join(base, "roms", sysn, "media", slot)
        m = {}
        if os.path.isdir(d):
            try:
                for n in os.listdir(d):
                    stem, ext = os.path.splitext(n)
                    if stem and ext.lower() in IMAGE_EXTS and os.path.isfile(os.path.join(d, n)):
                        m.setdefault(stem.lower(), n)
            except OSError:
                pass
        out[slot] = m
    # roms/<平台>/Imgs/ 也是封面（大小写不敏感）：有图就算已有封面，不重复刮削/写入
    sys_dir = os.path.join(base, "roms", sysn)
    idir = ""
    if _online is not None and hasattr(_online, "_imgs_dir"):
        idir = _online._imgs_dir(sys_dir)
    elif os.path.isdir(sys_dir):
        for n in os.listdir(sys_dir):
            if n.lower() == "imgs" and os.path.isdir(os.path.join(sys_dir, n)):
                idir = os.path.join(sys_dir, n)
                break
    if idir:
        try:
            for n in os.listdir(idir):
                stem, ext = os.path.splitext(n)
                if stem and ext.lower() in (".png", ".jpg", ".jpeg") and os.path.isfile(os.path.join(idir, n)):
                    out["box"].setdefault(stem.lower(), n)
        except OSError:
            pass
    return out


# ---------- 匹配计划（只读） ----------
def plan(base, src_rel=""):
    ib = _index()
    src_rel = (src_rel or "").strip().strip("/\\")
    if not src_rel:
        guess, fs = autodetect(base)
        if fs.get("ok"):
            src_rel = guess
        else:
            fs = find_source(base, src_rel)
    else:
        fs = find_source(base, src_rel)
    src_systems = fs.get("systems") or {}
    th = _online.theme_info(base) if _online is not None else {"theme": "", "entry": "", "fathead": False}
    allowed = list(SLOT_IDS)
    romsets = _scan_roms(base)
    items = []
    syssum = {}
    for sysn in SYSTEM_IDS:
        roms = romsets.get(sysn, [])
        if not roms:
            continue
        have_map = _scan_have(base, sysn)
        S = ib.get(sysn)
        avail_slots = [s for s in SLOT_IDS if s in allowed and s in src_systems.get(sysn, {})
                       and src_systems[sysn][s].get("type") in ("zip", "dir")]
        cnt = {"roms": 0, "T1": 0, "T2": 0, "T3": 0, "none": 0, "can_slots": 0, "can_roms": 0}
        for rom in roms:
            stem = rom["stem"]
            low = stem.lower()
            have = {s: low in have_map[s] for s in SLOT_IDS}
            tier, hits = _match(sysn, stem)
            cands = []
            if S is not None:
                for idx, ev in hits:
                    e = S["entries"][idx]
                    can = [s for s in avail_slots if (not have[s]) and e[2 + SLOT_IDS.index(s)]]
                    cands.append({"zh": e[0], "en": e[1] if len(e) > 1 else "", "tier": tier,
                                  "can": can, "ev": ev})
            primary = cands[0] if cands else None
            can = primary["can"] if primary else []
            sel = can if (primary and primary["tier"] == "T1") else []
            items.append({"sys": sysn, "stem": stem, "name": rom["name"], "rel": rom["rel"],
                          "size": rom["size"], "tier": tier,
                          "zh": primary["zh"] if primary else "",
                          "en": primary["en"] if primary else "",
                          "have": have, "can": can, "sel": sel, "cands": cands})
            cnt["roms"] += 1
            cnt[tier] = cnt.get(tier, 0) + 1
            if can:
                cnt["can_roms"] += 1
                cnt["can_slots"] += len(can)
        syssum[sysn] = cnt
    total = {k: sum(v.get(k, 0) for v in syssum.values())
             for k in ("roms", "T1", "T2", "T3", "none", "can_slots", "can_roms")}
    pub = _src_public(fs)
    return {"ok": True, "src": src_rel, "src_ok": pub["ok"],
            "src_error": "" if pub["ok"] else pub["error"],
            "sources": pub["systems"], "labels": SYS_LABEL, "slotLabels": SLOT_LABEL,
            "theme": th, "allowed_slots": allowed,
            "items": items, "systems": syssum, "total": total}


# ---------- 写入 ----------
def _sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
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


def _read_source(srcslot, filename, handles):
    if srcslot.get("type") == "zip":
        zp = srcslot["path"]
        z = handles.get(zp)
        if z is None:
            z = zipfile.ZipFile(zp)
            handles[zp] = z
        try:
            return z.read(filename)
        except KeyError:
            base = os.path.basename(filename)
            cand = [n for n in z.namelist() if os.path.basename(n) == base]
            if not cand:
                raise
            return z.read(cand[0])
    p = os.path.join(srcslot["path"], os.path.basename(filename))
    with open(p, "rb") as f:
        return f.read()


def apply_items(base, src_rel, body):
    ib = _index()
    body = body if isinstance(body, dict) else {}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "没有要写入的项目"}
    if len(items) > 200:
        return {"ok": False, "error": "一次最多 200 个"}
    src_rel = (src_rel or "").strip().strip("/\\") or str(body.get("src") or "").strip().strip("/\\")
    fs = find_source(base, src_rel)
    if not fs.get("ok"):
        return {"ok": False, "error": fs.get("error") or "未找到素材源"}
    base_real = os.path.realpath(base)
    src_systems = fs.get("systems") or {}
    handles = {}
    results = []
    written = skipped = failed = 0
    try:
        for it in items:
            if not isinstance(it, dict):
                failed += 1
                continue
            sysn = str(it.get("sys", "")).lower()
            stem = str(it.get("stem", ""))
            zh = str(it.get("zh", ""))
            slots = it.get("slots") or []
            if not isinstance(slots, list):
                slots = []
            if sysn not in SYSTEM_IDS:
                failed += len(slots) or 1
                results.append({"sys": sysn, "stem": stem, "slot": "", "ok": False, "msg": "未知平台"})
                continue
            if (not stem or "/" in stem or "\\" in stem or stem in (".", "..")
                    or any(ord(c) < 32 for c in stem) or len(stem) > 200):
                failed += 1
                results.append({"sys": sysn, "stem": stem, "slot": "", "ok": False, "msg": "ROM 名非法"})
                continue
            S = ib.get(sysn)
            ent = None
            if S:
                for e in S["entries"]:
                    if e and e[0] == zh:
                        ent = e
                        break
            if ent is None:
                failed += len(slots) or 1
                results.append({"sys": sysn, "stem": stem, "slot": "", "ok": False,
                                "msg": "素材库条目不存在：%s" % zh[:60]})
                continue
            for slot in slots:
                if slot not in SLOT_IDS:
                    failed += 1
                    results.append({"sys": sysn, "stem": stem, "slot": str(slot), "ok": False, "msg": "未知槽位"})
                    continue
                fn = ent[2 + SLOT_IDS.index(slot)] if len(ent) > 2 + SLOT_IDS.index(slot) else ""
                srcslot = (src_systems.get(sysn) or {}).get(slot)
                if not fn:
                    skipped += 1
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": False, "skip": True,
                                    "msg": "素材库缺这张图"})
                    continue
                if not srcslot or srcslot.get("type") not in ("zip", "dir"):
                    skipped += 1
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": False, "skip": True,
                                    "msg": "素材源缺该平台/槽位"})
                    continue
                try:
                    data = _read_source(srcslot, fn, handles)
                except Exception as e:
                    failed += 1
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": False,
                                    "msg": "读取失败：%s" % str(e)[:80]})
                    continue
                ext = _sniff(data)
                if not ext:
                    failed += 1
                    extra = "（WebP 需先在电脑转成 PNG/JPG）" if data[:4] == b"RIFF" else ""
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": False,
                                    "msg": "不是 PNG/JPG" + extra})
                    continue
                dest_dir = os.path.realpath(os.path.join(base_real, "roms", sysn, "media", slot))
                if not dest_dir.startswith(base_real + os.sep) or ".." in dest_dir.split(os.sep):
                    failed += 1
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": False, "msg": "路径非法"})
                    continue
                try:
                    _write_atomic(dest_dir, stem + ext, data)
                    written += 1
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": True, "bytes": len(data)})
                except OSError as e:
                    failed += 1
                    results.append({"sys": sysn, "stem": stem, "slot": slot, "ok": False,
                                    "msg": "写入失败：%s" % str(e)[:80]})
    finally:
        for z in handles.values():
            try:
                z.close()
            except Exception:
                pass
    try:
        os.sync()
    except Exception:
        pass
    return {"ok": True, "written": written, "skipped": skipped, "failed": failed, "results": results}


def api(path, q, body=None, base=None):
    """路由入口：/api/media/plan、/api/media/sources、/api/media/apply。"""
    if not base:
        return {"ok": False, "error": "这张卡没有插入或目录不存在"}
    src = (q.get("src") or [""])[0]
    if path == "/api/media/plan":
        return plan(base, src)
    if path == "/api/media/sources":
        src = src.strip().strip("/\\")
        if src:
            return _src_public(find_source(base, src))
        g, fs = autodetect(base)
        r = _src_public(fs)
        r["dir"] = g
        return r
    if path == "/api/media/apply":
        return apply_items(base, src, body)
    if path == "/api/media/state":
        if _online is None:
            return {"ok": False, "error": "media_online module missing"}
        return _online.state(base)
    if path == "/api/media/games":
        if _online is None:
            return {"ok": False, "error": "media_online module missing"}
        return _online.list_games(base)
    if path == "/api/media/scrape":
        if _online is None:
            return {"ok": False, "error": "media_online module missing"}
        return _online.start_scrape(base, body, sys.modules[__name__])
    if path == "/api/media/stop":
        if _online is None:
            return {"ok": False, "error": "media_online module missing"}
        return _online.stop_scrape()
    return {"ok": False, "error": "unknown media api"}


# ---------- 页面 ----------
def render_page(root_key, roots=None, aw_js="", aw_init="awInit();\n"):
    q = urllib.parse.quote(root_key)
    out = MEDIA_TPL
    out = (out.replace("@@ROOT@@", json.dumps(root_key))
              .replace("@@HOME@@", "/?root=" + q)
              .replace("@@LIB@@", "/library?root=" + q)
              .replace("@@STORE@@", "/store?root=" + q)
              .replace("@@THEME@@", "/themes?root=" + q)
              .replace("@@AWJS@@", aw_js)
              .replace("@@AWINIT@@", aw_init))
    return out


MEDIA_TPL = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>素材刮削 · 香蕉全能管理器</title>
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
h2{font-size:15px;margin:0 0 6px}
.hint{color:var(--muted);font-size:12.5px;line-height:1.65}
.hint code{background:var(--chip);padding:1px 5px;border-radius:4px;font-size:12px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.chip{display:inline-block;background:var(--chip);border:1px solid var(--line);border-radius:999px;padding:3px 9px;font-size:12px;color:var(--text)}
.chip.ok{background:#e8f7ee;border-color:#bfe6cd;color:#1c6b3a}
.chip.warn{background:#fff4d6;border-color:#ecd28a;color:#7a5a10}
html.dark .chip.ok{background:#17331f;border-color:#255238;color:#8fe0a8}
html.dark .chip.warn{background:#3a2f14;border-color:#5c3f14;color:#f0d08a}
.btn{padding:7px 11px;border:1px solid #ccd2da;border-radius:8px;background:var(--card);color:var(--text);cursor:pointer;font-size:13px;font-family:inherit}
.btn:hover{border-color:var(--accent)}
.btn:disabled{opacity:.55;cursor:default}
.btn.pri{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.sm{padding:5px 9px;font-size:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input[type=text],input[type=search],select{padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font-size:13px;font-family:inherit}
.sub{font-size:11.5px;color:var(--muted)}
.tabs{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:10px}
.tab{display:inline-flex;align-items:center;gap:6px;padding:8px 13px;border:1px solid var(--line);border-radius:9px;background:var(--card);color:var(--muted);font-size:13.5px;font-weight:600;cursor:pointer;font-family:inherit}
.tab:hover{border-color:var(--accent);color:var(--text)}
.tab.on{background:var(--accent);border-color:var(--accent);color:#fff}
.tabn{font-size:11px;font-weight:500;background:var(--chip);color:var(--text);border-radius:999px;padding:1px 7px;min-width:20px;text-align:center}
.tab.on .tabn{background:#ffffff2e;color:#fff}
.tabs .sp{flex:1}
.mrow{border:1px solid var(--line);border-radius:10px;padding:8px 10px;margin:6px 0;background:var(--card);display:flex;gap:10px;align-items:flex-start;flex-wrap:wrap}
.mmain{flex:1 1 240px;min-width:0}
.mname{font-weight:600;font-size:13.5px;word-break:break-all}
.mmeta{font-size:11.5px;color:var(--muted);margin-top:2px;word-break:break-all}
.mctl{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.badge{font-size:11px;border-radius:999px;padding:1px 7px;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.badge.t1{background:#e8f7ee;color:#1c6b3a;border-color:#bfe6cd}
.badge.t2{background:#fff4d6;color:#7a5a10;border-color:#ecd28a}
.badge.t3{background:#fde9d9;color:#9a4a12;border-color:#f0c9a8}
.badge.none{background:var(--chip);color:var(--muted)}
html.dark .badge.t1{background:#17331f;color:#8fe0a8;border-color:#255238}
html.dark .badge.t2{background:#3a2f14;color:#f0d08a;border-color:#5c3f14}
html.dark .badge.t3{background:#3a2414;color:#f0b080;border-color:#5c3a1f}
.badge.have{background:var(--chip);color:var(--text);border-color:var(--line)}
.slotck{display:inline-flex;align-items:center;gap:3px;font-size:12px;border:1px solid var(--line);border-radius:7px;padding:3px 7px;cursor:pointer;user-select:none;white-space:nowrap}
.slotck input{accent-color:var(--accent);margin:0}
.slotck.dis{opacity:.35;cursor:not-allowed}
.slotck.have{background:var(--chip);color:var(--muted)}
.slotck.on{border-color:var(--accent);background:var(--soft)}
.empty{color:var(--muted);font-size:13px;padding:12px 2px}
.pbar{height:8px;border-radius:6px;background:var(--chip);overflow:hidden}
.pfill{height:100%;width:0;background:var(--accent);transition:width .2s}
.toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(20px);background:#1b2430;color:#fff;padding:9px 15px;border-radius:9px;font-size:13px;opacity:0;transition:.25s;z-index:99;max-width:90vw;text-align:center;pointer-events:none}
.toast.on{opacity:1;transform:translateX(-50%)}
@media (max-width:700px){
 header{position:sticky;top:0;z-index:60;padding:8px 12px;gap:8px}
 header h1{font-size:14.5px}
 .root,.libtag{padding:7px 9px;font-size:13px}
 main{padding:0 10px 36px}
 .tab{padding:7px 10px;font-size:13px}
 .mrow{padding:7px 8px;gap:6px}
}
.mask{position:fixed;inset:0;background:#0008;display:none;align-items:center;justify-content:center;z-index:300;padding:16px}
.mask.on{display:flex}
.dlgbox{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:12px;width:100%;max-width:620px;max-height:88vh;display:flex;flex-direction:column;padding:14px 16px;box-shadow:0 12px 40px #0005}
.dlgbox h3{margin:0 0 8px;font-size:15px}
.dlgbody{overflow:auto;font-size:13px;line-height:1.6;flex:1;min-height:0}
.dlgbtns{display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:10px}
.asd-t{font-weight:600;font-size:12.5px;margin:9px 0 4px}
.asd-chips{display:flex;gap:6px;flex-wrap:wrap}
.asd-chip{display:inline-flex;align-items:center;gap:4px;border:1px solid var(--line);border-radius:999px;padding:3px 9px;font-size:12px;cursor:pointer;user-select:none;background:var(--chip)}
.asd-chip.on{border-color:var(--accent);background:var(--soft);color:var(--accent)}
.asd-games{max-height:190px;overflow:auto;border:1px solid var(--line);border-radius:8px;padding:3px 6px;background:var(--bg)}
.asd-item{display:flex;align-items:center;gap:6px;padding:2px 0;font-size:12.5px;border-bottom:1px dashed var(--line)}
.asd-item:last-child{border-bottom:none}
.asd-item span:first-of-type{flex:1;min-width:0;word-break:break-all}
.asd-opt{display:flex;gap:10px;flex-wrap:wrap;align-items:center;font-size:12.5px}
.asd-opt label{display:inline-flex;align-items:center;gap:4px;cursor:pointer}
.asd-opt label.dis{opacity:.45;cursor:not-allowed}
</style></head><body>
<header>
<h1>🍌 香蕉全能管理器</h1>
<a class="root" href="@@HOME@@">📁 文件管理</a>
<a class="root" href="@@LIB@@">🎮 游戏管理</a>
<a class="root" href="@@STORE@@">🛒 商店管理</a>
<a class="root" href="@@THEME@@">🎨 主题管理</a>
<span class="libtag">🖼 素材刮削</span>
<span class="sp"></span>
<button id="wk" class="wk" onclick="awakeToggle()" title="掌机与网页联动的防休眠开关：可选 10 / 20 / 30 分钟或 不限时倒计时">☕ 防休眠：关</button>
<button id="th" class="wk" onclick="themeToggle()" title="深色 / 浅色主题切换">🌙 深色</button>
</header>
<main>
<div class="card">
 <h2>⚡ 自动刮削（① 卡1/卡2 天马·ES·Imgs 匹配 → ② 在线刮削，仅封面）</h2>
 <div class="hint">
  游戏管理页「3. 游戏列表与操作」右上角也有同款「⚡ 自动刮削」按钮（写入当前选中的卡）。点「开始自动刮削」会先弹出二次菜单：可选择<b>平台</b>、<b>游戏</b>（搜索 / 全选 / 清空）、<b>刮削阶段</b>（本地匹配 / 在线刮削）。按顺序执行：<b>① 卡1/卡2 本地素材匹配</b> — 在两卡里找引擎格式 <code>roms/&lt;平台&gt;/media</code>、<code>roms/&lt;平台&gt;/Imgs</code>（两卡的 <code>Imgs</code> 也是封面）、ES-DE <code>downloaded_media/&lt;system&gt;/covers</code> 与天马 <code>media/&lt;游戏&gt;/boxfront</code>，<b>只补封面</b>（缺 <code>media/box</code> 但 <code>Imgs</code> 有图时会复制到 <code>media/box</code>）；<b>② 在线刮削</b> — 调用掌机自带 <code>banana-scrape</code>（设置 → 盒子封面 同一工具，按 <code>boxart_source</code> 走 libretro-thumbnails / TwilightBoxart），<b>只保留它补的封面</b>（按平台/游戏筛选时会丢弃范围外的新封面）。
 </div>
 <div class="chips" id="onStat"><span class="chip">正在读取主题与接口状态…</span></div>
 <div class="row" style="margin-top:10px">
  <button class="btn pri" id="btnOn" onclick="openScrapeDlg()">🚀 开始自动刮削</button>
  <button class="btn sm" id="btnStop" onclick="stopOnline()" style="display:none">⏹ 停止刮削</button>
  <button class="btn sm" onclick="loadState(false)">🔄 刷新状态</button>
 </div>
 <div id="onProg" style="display:none;margin-top:10px">
  <div class="pbar"><div id="onBar" class="pfill"></div></div>
  <div id="onTxt" class="sub" style="margin-top:4px"></div>
  <pre id="onLog" class="sub" style="margin:6px 0 0;max-height:150px;overflow:auto;white-space:pre-wrap;background:var(--chip);padding:6px 8px;border-radius:8px"></pre>
 </div>
</div>
<div class="card">
 <h2>🗂 本地素材包刮削（封面）</h2>
 <div class="hint">
  先在电脑上把素材包 <code>GB GBC GBA NDS封面+实体卡带+卡带贴纸</code>（或其中的 <code>GB媒体资源</code>、<code>GBC媒体资源</code>、<code>GBA媒体资源</code>、<code>NDS媒体资源</code> 文件夹）拷到卡里，例如卡根目录的 <code>/data/media_src/</code>，保持 <code>GB媒体资源/封面.zip</code> 原样即可，<b>不用解压</b>（解压成同名文件夹也支持）。<br>
  点「扫描并匹配」后，CFM 读取卡上 <code>roms/&lt;平台&gt;</code> 的 ROM，按随包索引（由素材汇总表 xlsx 生成，中文名 / 英文名 / 别名）匹配素材库条目：<span class="badge t1">T1 精确</span> 默认勾选可补槽位；<span class="badge t2">T2 去尾数</span> / <span class="badge t3">T3 包含</span> 为候选，<b>需人工确认</b>后勾选。写入位置 <code>roms/&lt;平台&gt;/media/box/&lt;ROM名&gt;.&lt;png|jpg&gt;</code>，已有同名图不覆盖；只写缺的封面；每个文件 fsync + 原子替换，整批 os.sync 落盘。只接受 PNG/JPG（WebP 需先在电脑转换）。
 </div>
 <div class="chips" id="statline"><span class="chip">正在读取…</span></div>
 <div class="row" style="margin-top:10px">
  <span class="sub">卡内素材目录 <code>/data/</code></span>
  <input id="srcDir" type="text" value="media_src" placeholder="media_src" style="width:210px;max-width:50vw">
  <button class="btn" onclick="probeSrc()">🔎 检测素材源</button>
  <button class="btn pri" onclick="runPlan()">🔄 扫描并匹配</button>
 </div>
 <div id="srcInfo" class="hint" style="margin-top:6px"></div>
</div>
<div class="card">
 <div class="tabs" id="sysTabs"></div>
 <div class="row" style="justify-content:space-between">
  <div class="row">
   <input id="q" type="search" placeholder="搜索 ROM 名 / 匹配条目…" oninput="onSearch()" style="width:220px;max-width:52vw">
   <select id="flt" onchange="onFlt()">
    <option value="all">全部</option>
    <option value="can">可补素材</option>
    <option value="T1">精确匹配</option>
    <option value="cand">候选待确认</option>
    <option value="none">未匹配</option>
    <option value="done">无可补槽位</option>
   </select>
  </div>
  <div class="row">
   <button class="btn sm" onclick="selAllCan()">☑ 全选本页可补</button>
   <button class="btn sm" onclick="clearSel()">取消本页勾选</button>
  </div>
 </div>
 <div id="list" style="margin-top:8px"><div class="empty">点上方「🔄 扫描并匹配」开始。</div></div>
</div>
<div class="card" style="position:sticky;bottom:8px;z-index:5;box-shadow:0 -2px 12px #00000014">
 <div class="row" style="justify-content:space-between">
  <div id="selInfo" class="hint">尚未扫描</div>
  <div class="row"><button class="btn pri" id="btnApply" onclick="doApply()" disabled>⬇ 写入选中素材</button></div>
 </div>
 <div id="progWrap" style="display:none;margin-top:8px">
  <div class="pbar"><div id="prog" class="pfill"></div></div>
  <div id="progTxt" class="sub" style="margin-top:3px"></div>
 </div>
</div>
</main>
<div id="sdlg" class="mask" onclick="if(event.target===this)closeScrapeDlg(0)"><div class="dlgbox">
 <h3>自动刮削 · 选择平台 / 游戏 / 类型</h3>
 <div class="dlgbody" id="asdBody"></div>
 <div class="dlgbtns">
  <button class="btn" onclick="closeScrapeDlg(0)">取消</button>
  <button class="btn pri" onclick="confirmScrapeDlg()">🚀 开始刮削</button>
 </div>
</div></div>
<div id="tst" class="toast"></div>
<script>
const ROOT=@@ROOT@@;
const SYSORDER=['gb','gbc','gba','nds'];
const SLOTDEF=[['box','封面']];
let PLAN=null,CUR='',FQ='',FFLT='all',BUSY=false;
let STATE={};
let _tt=null;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function toast(msg){var t=document.getElementById('tst');t.textContent=msg;t.classList.add('on');clearTimeout(_tt);_tt=setTimeout(function(){t.classList.remove('on')},4600)}
function st(msg){toast(msg)}
function fmtSize(n){n=Number(n||0);if(!n)return '0 B';var u=['B','KB','MB','GB'],i=0;while(n>=1024&&i<3){n/=1024;i++}return (i?n.toFixed(1):n)+' '+u[i]}
function themeToggle(){
 var d=document.documentElement.classList.toggle('dark');
 try{localStorage.setItem('bfm_theme',d?'1':'0')}catch(e){}
 var el=document.getElementById('th');if(el)el.textContent=d?'☀ 浅色':'🌙 深色';
}
@@AWJS@@
document.getElementById('th').textContent=document.documentElement.classList.contains('dark')?'☀ 浅色':'🌙 深色';
@@AWINIT@@
function jget(u){return fetch(u,{cache:'no-store'}).then(function(r){return r.json()})}
function keyOf(it){return it.sys+'|'+it.stem}
function findItem(k){if(!PLAN)return null;for(var i=0;i<PLAN.items.length;i++){var it=PLAN.items[i];if(keyOf(it)===k)return it}return null}
function curCand(it){var s=STATE[keyOf(it)];if(!s)return null;for(var i=0;i<it.cands.length;i++){if(it.cands[i].zh===s.zh)return it.cands[i]}return null}
function srcLine(){
 var el=document.getElementById('srcInfo');if(!PLAN){el.textContent='';return}
 var h='';
 if(PLAN.src_ok){
  h+='<span class="chip ok">素材源：/data/'+esc(PLAN.src)+'</span> ';
  SYSORDER.forEach(function(s){
   if(!PLAN.sources[s])return;
   var L=PLAN.labels[s]||s.toUpperCase();
   var parts=[];
   SLOTDEF.forEach(function(sd){var v=PLAN.sources[s][sd[0]];if(v)parts.push(sd[1]+' '+v.count+'张'+(v.type==='zip'?'(zip)':'(文件夹)'))});
   h+='<span class="chip">'+esc(L)+'：'+esc(parts.join(' / '))+'</span> ';
  });
 }else{
  h+='<span class="chip warn">未找到素材源：'+esc(PLAN.src_error||'')+'</span> <span class="sub">仍可查看匹配结果；把素材包放到 /data/media_src/ 后再点「扫描并匹配」即可写入。</span>';
 }
 el.innerHTML=h;
}
function renderStats(){
 var el=document.getElementById('statline');if(!PLAN){return}
 var t=PLAN.total||{};
 var h='';
 h+='<span class="chip ok">T1 精确匹配 '+t.T1+'</span>';
 h+='<span class="chip warn">候选待确认 '+(t.T2+t.T3)+'（去尾数'+t.T2+' / 包含'+t.T3+'）</span>';
 h+='<span class="chip">未匹配 '+t.none+'</span>';
 h+='<span class="chip">可补 '+t.can_roms+' 个 ROM / '+t.can_slots+' 张图</span>';
 h+='<span class="chip">ROM 共 '+t.roms+' 个</span>';
 el.innerHTML=h;
}
function renderTabs(){
 var el=document.getElementById('sysTabs');if(!PLAN){el.innerHTML='';return}
 var h='';
 var any=false;
 SYSORDER.forEach(function(s){
  var c=PLAN.systems[s];if(!c)return;any=true;
  h+='<button class="tab'+(s===CUR?' on':'')+'" onclick="setSys(\''+s+'\')">'+(PLAN.labels[s]||s.toUpperCase())+' <span class="tabn">'+c.roms+'</span></button>';
 });
 h+='<span class="sp"></span><span class="sub">可补 '+((PLAN.total&&PLAN.total.can_slots)||0)+' 张</span>';
 el.innerHTML=h||'<div class="empty">卡上没有扫描到 GB/GBC/GBA/NDS 的 ROM。</div>';
}
function setSys(s){CUR=s;renderTabs();renderList();updateBar()}
function onSearch(){FQ=(document.getElementById('q').value||'').trim().toLowerCase();renderList()}
function onFlt(){FFLT=document.getElementById('flt').value;renderList()}
function visibleItems(){
 if(!PLAN)return [];
 var arr=[];
 PLAN.items.forEach(function(it){
  if(it.sys!==CUR)return;
  if(FQ){
   var hay=(it.stem+' '+it.name+' '+it.zh+' '+it.en).toLowerCase();
   if(hay.indexOf(FQ)<0)return;
  }
  var cand=curCand(it);
  var can=(cand&&cand.can)||[];
  if(FFLT==='can'&&!can.length)return;
  if(FFLT==='T1'&&it.tier!=='T1')return;
  if(FFLT==='cand'&&!(it.tier==='T2'||it.tier==='T3'))return;
  if(FFLT==='none'&&it.tier!=='none')return;
  if(FFLT==='done'&&(can.length>0||it.tier==='none'))return;
  arr.push(it);
 });
 return arr;
}
function tierBadge(t){
 var m={T1:['t1','T1 精确'],T2:['t2','T2 去尾数·待确认'],T3:['t3','T3 包含·待确认'],none:['none','未匹配']};
 var x=m[t]||m.none;
 return '<span class="badge '+x[0]+'">'+x[1]+'</span>';
}
function rowHtml(it){
 var k=keyOf(it), stt=STATE[k]||{zh:it.zh,slots:new Set()};
 var cand=curCand(it)||it.cands[0]||null;
 var can=(cand&&cand.can)||[];
 var h='<div class="mrow" data-k="'+esc(k)+'">';
 h+='<div class="mmain"><div class="mname">'+tierBadge(it.tier)+' '+esc(it.name)+'</div>';
 h+='<div class="mmeta">'+esc(it.rel)+(it.size?' · '+fmtSize(it.size):'')+'</div>';
 if(it.cands.length){
  h+='<div class="mmeta">匹配：<select data-k="'+esc(k)+'" data-cand="1" style="padding:3px 6px;font-size:12px;max-width:100%">';
  it.cands.forEach(function(c){
   h+='<option value="'+esc(c.zh)+'"'+(c.zh===stt.zh?' selected':'')+'>['+esc(c.tier)+'] '+esc(c.zh)+(c.en?' — '+esc(c.en):'')+'</option>';
  });
  h+='</select>';
  if(cand&&cand.ev)h+=' <span class="sub">依据：'+esc(cand.ev)+'</span>';
  h+='</div>';
 }else{
  h+='<div class="mmeta">素材库里没有匹配到条目</div>';
 }
 h+='</div><div class="mctl">';
 SLOTDEF.forEach(function(sd){
  var id=sd[0],label=sd[1];
  var have=!!(it.have&&it.have[id]);
  var incan=can.indexOf(id)>=0;
  var checked=incan&&stt.slots&&stt.slots.has(id);
  var tip=have?'卡上已有 '+label:(incan?'可补 '+label:'该候选不可补 '+label+'（已有 / 素材库缺图 / 素材源缺该槽位）');
  h+='<label class="slotck'+(have?' have':'')+(incan?'':' dis')+(checked?' on':'')+'" title="'+esc(tip)+'">'+
     '<input type="checkbox" data-k="'+esc(k)+'" data-slot="'+id+'" '+(checked?'checked':'')+' '+(incan?'':'disabled')+'>'+label+(have?' ✓':'')+'</label>';
 });
 h+='</div></div>';
 return h;
}
function renderList(){
 var el=document.getElementById('list');
 if(!PLAN){el.innerHTML='<div class="empty">点上方「🔄 扫描并匹配」开始。</div>';return}
 if(!CUR){el.innerHTML='<div class="empty">卡上没有扫描到 GB/GBC/GBA/NDS 的 ROM。</div>';return}
 var arr=visibleItems();
 if(!arr.length){el.innerHTML='<div class="empty">当前筛选下没有 ROM。</div>';return}
 var h='';arr.forEach(function(it){h+=rowHtml(it)});
 el.innerHTML=h;
}
function selAllCan(){
 if(!PLAN)return;
 var n=0;
 visibleItems().forEach(function(it){
  var k=keyOf(it),cand=curCand(it)||it.cands[0];if(!cand)return;
  var stt=STATE[k];if(!stt)return;
  stt.zh=cand.zh;
  stt.slots=new Set(cand.can);
  if(cand.can.length)n++;
 });
 renderList();updateBar();toast('本页可补 '+n+' 个 ROM 的槽位已全选（写入前请留意 T2/T3 候选是否正确）');
}
function clearSel(){
 if(!PLAN)return;
 visibleItems().forEach(function(it){var stt=STATE[keyOf(it)];if(stt)stt.slots=new Set()});
 renderList();updateBar();
}
function countSel(){
 var roms=0,slots=0;
 if(PLAN){PLAN.items.forEach(function(it){var stt=STATE[keyOf(it)];if(stt&&stt.slots&&stt.slots.size){roms++;slots+=stt.slots.size}})}
 return [roms,slots];
}
function updateBar(){
 var c=countSel();
 var info=document.getElementById('selInfo');
 var canTotal=(PLAN&&PLAN.total&&PLAN.total.can_slots)||0;
 if(!PLAN){info.textContent='尚未扫描';return}
 info.textContent='已勾选 '+c[0]+' 个 ROM · '+c[1]+' 张图（全库当前可补 '+canTotal+' 张，精确匹配默认全选、候选需手动勾选）';
 var b=document.getElementById('btnApply');
 b.disabled=BUSY||c[1]===0;
 b.textContent=BUSY?'写入中…':(c[1]?('⬇ 写入选中素材（'+c[1]+' 张）'):'⬇ 写入选中素材');
}
document.getElementById('list').addEventListener('change',function(e){
 var t=e.target;if(!t||!t.dataset)return;
 var k=t.dataset.k;if(!k)return;
 var it=findItem(k);if(!it)return;
 var stt=STATE[k];if(!stt)return;
 if(t.dataset.slot){
  if(t.checked)stt.slots.add(t.dataset.slot);else stt.slots.delete(t.dataset.slot);
  var lab=t.closest('label');if(lab)lab.classList.toggle('on',t.checked);
  updateBar();
 }else if(t.dataset.cand){
  var cand=null;for(var i=0;i<it.cands.length;i++){if(it.cands[i].zh===t.value){cand=it.cands[i];break}}
  if(!cand)return;
  stt.zh=cand.zh;
  stt.slots=new Set(cand.tier==='T1'?cand.can:[]);
  renderList();updateBar();
 }
});
function probeSrc(){
 var src=(document.getElementById('srcDir').value||'').trim();
 var btnTxt='检测中…';
 jget('/api/media/sources?root='+ROOT+'&src='+encodeURIComponent(src)).then(function(r){
  var el=document.getElementById('srcInfo');
  if(!r||!r.ok){el.innerHTML='<span class="chip warn">'+esc((r&&r.error)||'未找到素材源')+'</span>';toast((r&&r.error)||'未找到素材源');return}
  if(r.dir)document.getElementById('srcDir').value=r.dir;
  var parts=[];
  SYSORDER.forEach(function(s){if(!r.systems[s])return;var ps=[];SLOTDEF.forEach(function(sd){var v=r.systems[s][sd[0]];if(v)ps.push(sd[1]+' '+v.count+'张')});parts.push((PLAN&&PLAN.labels[s]||s.toUpperCase())+' '+ps.join('/'))});
  el.innerHTML='<span class="chip ok">素材源：/data/'+esc(r.dir)+'</span> <span class="chip">'+esc(parts.join('；'))+'</span>';
  toast('素材源可用：'+r.dir);
 }).catch(function(e){toast('检测失败：'+e)});
}
/* ===== 在线刮削（掌机优先 → 在线素材库 API 兜底） ===== */
let ONST=null,ONPOLL=null,ONWAS_RUNNING=false;
function jpost(u,body){return fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})}).then(function(r){return r.json()})}
function loadState(silent){
 return jget('/api/media/state?root='+ROOT).then(function(r){
  if(!r||!r.ok){if(!silent)toast((r&&r.error)||'读取状态失败');return}
  ONST=r;renderOnline();
  var run=!!(r.job&&r.job.running);
  if(run){if(!ONPOLL)ONPOLL=setTimeout(function(){ONPOLL=null;loadState(true)},1200)}
  else if(ONWAS_RUNNING){
   ONWAS_RUNNING=false;
   var j=r.job||{};
   if(j.phase==='error')toast('自动刮削出错：'+(j.error||''));else if(j.phase==='stopped')toast('自动刮削已停止');else toast('自动刮削完成');
   runPlan(true);
  }
  ONWAS_RUNNING=run;
 }).catch(function(e){if(!silent)toast('读取状态失败：'+e)});
}
function renderOnline(){
 var th=(ONST&&ONST.theme)||{},dv=(ONST&&ONST.device)||{},on=(ONST&&ONST.online)||{},job=(ONST&&ONST.job)||{},lib=on.library||{};
 var h='';
 h+='<span class="chip '+(dv.available?'ok':'warn')+'">在线刮削：'+(dv.available?'可用 · 源 '+esc(dv.source||'libretro'):'未找到 banana-scrape')+'</span>';
 document.getElementById('onStat').innerHTML=h;
 var wrap=document.getElementById('onProg'),pb=document.getElementById('onBar'),pt=document.getElementById('onTxt'),lg=document.getElementById('onLog'),btn=document.getElementById('btnOn'),sb=document.getElementById('btnStop');
 if(job.running){btn.disabled=true;btn.textContent='刮削中…'}else{btn.disabled=false;btn.textContent='🚀 开始自动刮削'}
 if(sb){if(job.running){sb.style.display='';sb.disabled=!!ONST.stopping;sb.textContent=ONST.stopping?'停止中…':'⏹ 停止刮削'}else{sb.style.display='none'}}
 if(job.phase){
  wrap.style.display='';
  var pct=job.total>0?Math.min(100,Math.round(job.done*100/job.total)):0;
  pb.style.width=pct+'%';
  pt.textContent=(job.running?'进行中':'已结束')+'：'+(job.phaseText||job.phase)+(job.total?('  '+job.done+'/'+job.total):'')+(job.msg?(' · '+job.msg):'')+(job.error?(' · '+job.error):'');
  lg.textContent=(job.log||[]).slice(-20).join('\n');
 }
}
/* ===== 自动刮削二次菜单：选平台 / 游戏 / 阶段 / 类型 ===== */
let ASD=null;
function asdEsc(s){return esc(s)}
function openScrapeDlg(){
 if(!ONST){toast('状态尚未读取，稍等再试');return}
 jget('/api/media/games?root='+ROOT).then(function(d){
  if(!d||!d.ok){toast((d&&d.error)||'读取 ROM 列表失败');return}
  var dv=(ONST&&ONST.device)||{available:!!(d.device&&d.device.available)}; if(!dv.available&&d.device&&d.device.available)dv.available=true;
  ASD={data:d,systems:{},games:{},q:'',
   stages:{local:true,device:!!dv.available},
   slots:{box:true}};
  (d.systems||[]).forEach(function(s){ASD.systems[s.id]=true});
  (d.games||[]).forEach(function(g){ASD.games[g.key]=true});
  renderScrapeDlg();
  document.getElementById('sdlg').classList.add('on');
 }).catch(function(e){toast('读取 ROM 列表失败：'+e)});
}
function closeScrapeDlg(ok){document.getElementById('sdlg').classList.remove('on');if(!ok)ASD=null}
function asdToggleSys(id){if(!ASD)return;ASD.systems[id]=!ASD.systems[id];renderScrapeDlg()}
function asdSearch(v){if(!ASD)return;ASD.q=(v||'').trim().toLowerCase();asdRenderGames()}
function asdAll(v){
 if(!ASD)return;
 var q=ASD.q,sel=ASD.systems;
 (ASD.data.games||[]).forEach(function(g){
  if(!sel[g.sys])return;
  if(q && (g.stem+' '+g.name).toLowerCase().indexOf(q)<0)return;
  ASD.games[g.key]=v;
 });
 asdRenderGames();
}
function asdSelInSys(){
 var out=[],all=[];
 if(!ASD)return out;
 (ASD.data.games||[]).forEach(function(g){
  if(!ASD.systems[g.sys])return;
  all.push(g);
  if(ASD.games[g.key])out.push(g);
 });
 return {sel:out,all:all};
}
function asdUpdateCnt(){
 var el=document.getElementById('asdCnt');if(!el||!ASD)return;
 var r=asdSelInSys();
 el.textContent='已选 '+r.sel.length+' / 当前平台 '+r.all.length+' / 总计 '+(ASD.data.games||[]).length+'（点游戏名勾选/取消）';
}
function asdRenderGames(){
 var box=document.getElementById('asdGames');if(!box||!ASD)return asdUpdateCnt();
 var q=ASD.q,arr=[];
 (ASD.data.games||[]).forEach(function(g){
  if(!ASD.systems[g.sys])return;
  if(q && (g.stem+' '+g.name+' '+g.folder).toLowerCase().indexOf(q)<0)return;
  arr.push(g);
 });
 var max=300,shown=arr.slice(0,max),h='';
 if(!arr.length)h='<div class="empty" style="padding:6px">当前平台/搜索下没有游戏</div>';
 shown.forEach(function(g){
  var tags=[];
  if(!g.has.box)tags.push('缺封面');
  h+='<label class="asd-item"><input type="checkbox" data-gk="'+esc(g.key)+'"'+(ASD.games[g.key]?' checked':'')+'>'
   +'<span>'+esc(g.name)+'</span><span class="sub">'+esc((g.sys||'').toUpperCase())+'/'+esc(g.folder)+(tags.length?' · '+tags.join(' '):'')+'</span></label>';
 });
 if(arr.length>max)h+='<div class="sub" style="padding:4px">仅列出前 '+max+' 个（共 '+arr.length+' 个），可用搜索缩小范围；全选/清空作用于当前平台+搜索的全部结果</div>';
 box.innerHTML=h;asdUpdateCnt();
}
function asdRenderOpts(){
 var h='';
 function cb(k,label,checked,dis,tip,fn){
  return '<label'+(dis?' class="dis" title="'+esc(tip||'')+'"':'')+'><input type="checkbox" '+(checked?'checked ':'')+(dis?'disabled ':'')+'onchange="'+fn+'(\''+k+'\',this.checked)">'+label+'</label>';
 }
 h+='<div class="asd-t">刮削阶段</div><div class="asd-opt">';
 h+=cb('local','① 本地素材匹配（卡1/卡2 天马 · ES · Imgs）',ASD.stages.local,false,'按卡上素材匹配封面', 'asdSetStage');
 h+=cb('device','② 在线刮削',ASD.stages.device,!(ONST&&ONST.device&&ONST.device.available),'掌机没有 /usr/bin/banana-scrape', 'asdSetStage');
 h+='</div>';
 h+='<div class="asd-t">刮削类型</div><div class="asd-opt">';
 h+=cb('box','封面（box）',ASD.slots.box,false,'本地/掌机/服务器都可补', 'asdSetSlot');
 h+='</div>';
 var note='';
 if(!(ONST&&ONST.device&&ONST.device.available))note+=(note?' ':'')+'在线刮削不可用，已自动跳过。';
 if(ASD.stages.device)note+=(note?' ':'')+'提示：在线刮削只能整卡运行，选部分平台/游戏时只保留所选范围的封面。';
 if(note)h+='<div class="hint" style="margin-top:6px">'+esc(note)+'</div>';
 return h;
}
function asdSetStage(k,v){if(ASD)ASD.stages[k]=!!v}
function asdSetSlot(k,v){if(ASD)ASD.slots[k]=!!v}
function renderScrapeDlg(){
 var body=document.getElementById('asdBody');if(!body||!ASD)return;
 var d=ASD.data,h='';
 h+='<div class="asd-t">平台（可多选）</div><div class="asd-chips" id="asdSys">';
 (d.systems||[]).forEach(function(s){
  h+='<span class="asd-chip'+(ASD.systems[s.id]?' on':'')+'" onclick="asdToggleSys(\''+s.id+'\')">'+
     (ASD.systems[s.id]?'☑':'☐')+' '+esc((s.label||s.id).toUpperCase())+' <b>'+s.count+'</b></span>';
 });
 h+='</div>';
 h+='<div class="asd-t">游戏 <span class="sub" id="asdCnt"></span></div>';
 h+='<div class="row" style="gap:6px;margin-bottom:4px"><input id="asdQ" type="search" placeholder="搜索游戏名（当前平台内）" oninput="asdSearch(this.value)" value="'+esc(ASD.q)+'" style="flex:1;min-width:120px">'
  +'<button class="btn sm" type="button" onclick="asdAll(true)">全选当前</button>'
  +'<button class="btn sm" type="button" onclick="asdAll(false)">清空当前</button></div>';
 h+='<div class="asd-games" id="asdGames"></div>';
 h+=asdRenderOpts();
 body.innerHTML=h;
 asdRenderGames();
 var g=document.getElementById('asdGames');
 if(g&&!g._bound){g._bound=1;g.addEventListener('change',function(e){
  var t=e.target;if(t&&t.dataset&&t.dataset.gk&&ASD){ASD.games[t.dataset.gk]=t.checked;asdUpdateCnt()}
 });}
}
function confirmScrapeDlg(){
 if(!ASD)return;
 var d=ASD.data,sys=[];
 (d.systems||[]).forEach(function(s){if(ASD.systems[s.id])sys.push(s.id)});
 if(!sys.length){toast('至少选择一个平台');return}
 var r=asdSelInSys();
 if(!r.sel.length){toast('至少选择一个游戏');return}
 var stages=[],slots=[];
 ['local','device'].forEach(function(k){if(ASD.stages[k])stages.push(k)});
 if(!stages.length){toast('至少选择一个刮削阶段');return}
 ['box'].forEach(function(k){if(ASD.slots[k])slots.push(k)});
 if(!slots.length){toast('至少选择一个刮削类型');return}
 var sendGames=(r.sel.length===r.all.length)?[]:r.sel.map(function(g){return g.key});
 var payload={systems:sys,games:sendGames,stages:stages,slots:slots};
 closeScrapeDlg(1);
 jpost('/api/media/scrape?root='+ROOT,payload).then(function(res){
  if(!res||!res.ok){toast((res&&res.error)||'启动失败');return}
  toast('自动刮削已开始：'+res.roms+' 个 ROM（'+stages.join('/')+'）');
  ONWAS_RUNNING=true;loadState(true);
 }).catch(function(e){toast('启动失败：'+e)});
}
function stopOnline(){
 jpost('/api/media/stop?root='+ROOT,{}).then(function(r){
  if(!r||!r.ok){toast((r&&r.error)||'停止失败');return}
  toast(r.stopping?'正在停止…':(r.msg||'当前没有运行中的任务'));loadState(true);
 }).catch(function(e){toast('停止失败：'+e)});
}
function startOnline(mode){
 if(!ONST)return;
 var tip='将依次执行：① 卡1/卡2 天马/ES/Imgs 素材匹配（只补封面）→ ② 在线刮削（只保留封面）。继续？';
 if(!confirm(tip))return;
 jpost('/api/media/scrape?root='+ROOT,{mode:mode||'auto'}).then(function(r){
  if(!r||!r.ok){toast((r&&r.error)||'启动失败');return}
  toast('自动刮削已开始');ONWAS_RUNNING=true;loadState(true);
 }).catch(function(e){toast('启动失败：'+e)});
}
function runPlan(silent){
 var src=(document.getElementById('srcDir').value||'').trim();
 var b=document.getElementById('btnApply');
 return jget('/api/media/plan?root='+ROOT+'&src='+encodeURIComponent(src)).then(function(r){
  if(!r||!r.ok){toast((r&&r.error)||'扫描失败');return}
  PLAN=r;
  if(r.src)document.getElementById('srcDir').value=r.src;
  STATE={};
  (r.items||[]).forEach(function(it){STATE[keyOf(it)]={zh:it.zh,slots:new Set(it.sel||[])}});
  if(!CUR||!r.systems[CUR]){
   CUR='';
   SYSORDER.forEach(function(s){if(!CUR&&r.systems[s])CUR=s});
  }
  renderStats();srcLine();renderTabs();renderList();updateBar();
  if(!silent)toast('扫描完成：ROM '+((r.total&&r.total.roms)||0)+' 个，可补 '+((r.total&&r.total.can_slots)||0)+' 张');
 }).catch(function(e){toast('扫描失败：'+e)});
}
function doApply(){
 if(BUSY||!PLAN)return;
 var reqs=[];
 PLAN.items.forEach(function(it){
  var stt=STATE[keyOf(it)];
  if(stt&&stt.slots&&stt.slots.size){
   reqs.push({sys:it.sys,stem:it.stem,zh:stt.zh,slots:Array.from(stt.slots)});
  }
 });
 if(!reqs.length){toast('还没有勾选要写入的素材');return}
 if(!PLAN.src_ok){toast('素材源不可用：'+(PLAN.src_error||''));return}
 var totalSlots=0;reqs.forEach(function(r){totalSlots+=r.slots.length});
 if(!confirm('将把 '+reqs.length+' 个 ROM 的 '+totalSlots+' 张图写入卡上 roms/<平台>/media/（只写缺的槽位，已有同名图会被覆盖为素材库原图）。继续？'))return;
 BUSY=true;updateBar();
 var wrap=document.getElementById('progWrap'),pb=document.getElementById('prog'),pt=document.getElementById('progTxt');
 wrap.style.display='';pb.style.width='0%';pt.textContent='准备写入…';
 var chunks=[];for(var i=0;i<reqs.length;i+=8)chunks.push(reqs.slice(i,i+8));
 var doneRom=0,doneSlots=0,w=0,f=0,sk=0,errs=[];
 function finish(){
  BUSY=false;
  pb.style.width='100%';pt.textContent='完成：成功 '+w+' 张，跳过 '+sk+'，失败 '+f;
  toast('写入完成：成功 '+w+' 张，跳过 '+sk+' 张，失败 '+f+' 张'+(errs.length?'；'+errs[0]:''));
  runPlan(true).then(function(){updateBar();setTimeout(function(){wrap.style.display='none'},3500)});
 }
 function next(){
  if(!chunks.length){finish();return}
  var ch=chunks.shift();
  fetch('/api/media/apply?root='+ROOT+'&src='+encodeURIComponent(PLAN.src||document.getElementById('srcDir').value||''),{
   method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:ch})
  }).then(function(r){return r.json()}).then(function(r){
   if(!r||!r.ok){f+=ch.length;errs.push((r&&r.error)||'写入失败')}
   else{
    w+=r.written||0;sk+=r.skipped||0;f+=r.failed||0;
    (r.results||[]).forEach(function(x){if(x.ok===false&&!x.skip&&errs.length<6)errs.push((x.stem||'')+'/'+(x.slot||'')+'：'+(x.msg||''))});
   }
   doneRom+=ch.length;doneSlots+=ch.reduce(function(a,x){return a+x.slots.length},0);
   var pct=Math.round(doneSlots*100/totalSlots);
   pb.style.width=pct+'%';
   pt.textContent='已处理 ROM '+doneRom+'/'+reqs.length+'，图 '+doneSlots+'/'+totalSlots+'（成功 '+w+'，跳过 '+sk+'，失败 '+f+'）';
   setTimeout(next,30);
  }).catch(function(e){
   f+=ch.length;errs.push(String(e));doneRom+=ch.length;doneSlots+=ch.reduce(function(a,x){return a+x.slots.length},0);
   setTimeout(next,30);
  });
 }
 next();
}
runPlan(true);
loadState(true);
</script>
</body></html>
"""
