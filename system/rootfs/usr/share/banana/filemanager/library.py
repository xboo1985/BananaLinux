"""游戏管理（ROM 库助手）——把 BananaOS 管理器 0.2.13 的核心能力搬进 CFM 网页。

功能范围：
  浏览器选本地 ROM 文件夹 + 素材文件夹 → 页面内识别平台、索引封面
  （天马 legacy / ES-DE / SaveDeck）、按 5 级规则匹配 → 读取掌机 /roms 现状对比 →
  勾选后经 CFM 现有 4MB 分片上传（/mk 建目录 → /upstart → /upchunk），
  掌机下屏 HUD 的进度 / 暂停 / 继续 / 取消沿用 /upctl 心跳。
  体验：列表 / 封面墙、搜索与平台筛选、多选 / 反选、失败重试、WebP 转 PNG、手动封面。
  清理：从掌机删除 ROM 与封面 / 仅删封面、同名冲突提示。

平台表与匹配规则移植自 BananaOS管理器-0.2.13/core/{platforms,scan,match,target}.py
（2026-12-12 从 0.7.0 实机 systems.conf 核对的那一份）。浏览器拿不到本地硬盘路径，
所以扫描 / 匹配在页面 JS 里做；服务端只提供只读的掌机现状扫描 /api/library/target。
"""
import html
import json
import os
import re
import urllib.parse

# ---------- 平台表（与 core/platforms.py 一致；dict 顺序即扩展名兜底优先级） ----------
BANANA_SYSTEMS = {
    "nds": {"name": "Nintendo DS", "ext": ("nds", "dsi", "cia", "zip", "7z")},
    "gba": {"name": "Game Boy Advance", "ext": ("gba", "zip", "7z")},
    "gbc": {"name": "Game Boy Color", "ext": ("gbc", "gb", "zip", "7z")},
    "gb": {"name": "Game Boy", "ext": ("gb", "zip", "7z")},
    "nes": {"name": "NES", "ext": ("nes", "zip", "7z")},
    "snes": {"name": "Super Nintendo", "ext": ("sfc", "smc", "zip", "7z")},
    "megadrive": {"name": "Mega Drive", "ext": ("md", "gen", "bin", "smd", "zip", "7z")},
    "c64": {"name": "Commodore 64", "ext": ("d64", "d71", "d81", "tap", "t64", "prg", "crt", "zip", "7z")},
    "zxspectrum": {"name": "ZX Spectrum", "ext": ("tap", "tzx", "z80", "sna", "szx", "dsk", "trd", "zip", "7z")},
    "psx": {"name": "PlayStation", "ext": ("chd", "cue", "pbp", "m3u")},
    "n64": {"name": "Nintendo 64", "ext": ("n64", "z64", "v64", "zip", "7z")},
    "3ds": {"name": "Nintendo 3DS", "ext": ("3ds", "cci", "cxi", "app", "cia", "3dsx", "zip", "7z")},
    "gameandwatch": {"name": "Game & Watch", "ext": ("zip",)},
    "pico-8": {"name": "PICO-8", "ext": ("p8", "p8.png")},
    "psp": {"name": "PSP", "ext": ("iso", "cso", "chd", "pbp")},
    "ps2": {"name": "PlayStation 2", "ext": ("iso", "chd", "cso", "bin", "cue", "m3u", "zip", "7z")},
    "arcade": {"name": "Arcade (FBNEO)", "ext": ("zip", "7z")},
    "neogeo": {"name": "Neo Geo", "ext": ("zip", "7z")},
    "cps1": {"name": "CPS-1", "ext": ("zip", "7z")},
    "cps2": {"name": "CPS-2", "ext": ("zip", "7z")},
    "cps3": {"name": "CPS-3", "ext": ("zip", "7z")},
}

SOURCE_ALIASES = {
    "GBA": "gba", "GBA hack": "gba", "GBA vib": "gba", "GB": "gb", "GBC": "gbc",
    "NES": "nes", "MD": "megadrive", "Megadrive": "megadrive", "Mega Drive": "megadrive",
    "NDS": "nds", "N64": "n64", "PS1": "psx", "PSX": "psx", "SFC": "snes", "SNES": "snes",
    "C64": "c64", "ZX": "zxspectrum", "PICO-8": "pico-8", "PSP": "psp", "ARCADE": "arcade",
    "FBNEO": "arcade", "FBNeo": "arcade", "NeoGeo": "neogeo", "NEOGEO": "neogeo",
    "CPS1": "cps1", "CPS2": "cps2", "CPS3": "cps3",
    "PS2": "ps2", "PlayStation 2": "ps2", "PCSX2": "ps2",
    "3DS": "3ds", "N3DS": "3ds", "Nintendo 3DS": "3ds",
    # SaveDeck / 整合包平台目录名（官方 / 非官方 / hack 变体）
    "FC": "nes", "FC官方": "nes", "FC非官方": "nes", "FC hack": "nes", "FC Hack": "nes",
    "SFC hack": "snes", "SFC Hack": "snes", "SFC hack版": "snes",
    "MD hack": "megadrive", "MD Hack": "megadrive",
    "GBC官方": "gbc", "GBC非官方": "gbc", "GBC hack": "gbc",
    "GB官方": "gb", "GB非官方": "gb", "GB hack": "gb",
    "GBA官方": "gba", "GBA非官方": "gba",
    # ES-DE（EmulationStation Desktop Edition）的默认系统目录名
    "famicom": "nes", "genesis": "megadrive", "megadrivejp": "megadrive",
    "megadrive-japan": "megadrive", "pico8": "pico-8", "fba": "arcade", "fbneo": "arcade",
    "mame": "arcade", "snesna": "snes",
}
_ALIAS_LOWER = {k.lower(): v for k, v in SOURCE_ALIASES.items()}

UNSUPPORTED_HINTS = ("DC", "NGC", "PSVITA", "SS", "WII", "NAOMI")

MEDIA_SLOTS = ("box", "cart", "label")
ES_MEDIA_TYPES = (
    "3dboxes", "backcovers", "covers", "custom", "fanart", "manuals",
    "marquees", "miximages", "physicalmedia", "screenshots", "titlescreens", "videos",
)
ES_IMAGE_EXT = (".png", ".jpg", ".webp")
ES_SLOT_TYPES = {"box": "covers", "label": "marquees"}
ES_FOLDER_NAMES = {
    "nes": ("famicom",),
    "snes": ("sfc", "snesna"),
    "megadrive": ("genesis", "megadrivejp", "megadrive-japan"),
    "pico-8": ("pico8",),
    "arcade": ("fba", "fbneo", "mame"),
}


def _build_ext_to_system():
    m = {}
    for sid, info in BANANA_SYSTEMS.items():
        for e in info["ext"]:
            m.setdefault(str(e).lower().lstrip("."), sid)
    for e in ("zip", "7z"):
        m.pop(e, None)
    m["cue"] = "psx"
    m["chd"] = "psx"
    m["gb"] = "gb"
    m["gbc"] = "gbc"
    return m


EXT_TO_SYSTEM = _build_ext_to_system()


def split_rom_name(name, exts):
    """去掉最长的合法扩展名，返回 (stem, ext_without_dot)。与管理器的口径一致。"""
    low = str(name).lower()
    best = ""
    for e in exts:
        e = str(e).lower().lstrip(".")
        if e and low.endswith("." + e) and len(e) > len(best):
            best = e
    if best:
        return name[:-(len(best) + 1)], best
    stem, ext = os.path.splitext(name)
    return stem, ext.lower().lstrip(".")


def platforms_payload():
    """注入页面 JS 的平台表（与 core/platforms.py 同源）。"""
    return {
        "systems": {sid: {"name": info["name"], "ext": list(info["ext"])}
                    for sid, info in BANANA_SYSTEMS.items()},
        "aliases": dict(SOURCE_ALIASES),
        "unsupported": list(UNSUPPORTED_HINTS),
        "esMediaTypes": list(ES_MEDIA_TYPES),
        "esSlotTypes": dict(ES_SLOT_TYPES),
        "esImageExt": list(ES_IMAGE_EXT),
        "esFolderNames": {k: list(v) for k, v in ES_FOLDER_NAMES.items()},
        "mediaSlots": list(MEDIA_SLOTS),
    }


# ---------- 掌机端现状扫描（只读） ----------
def _free_total(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
    except Exception:
        try:
            import shutil
            du = shutil.disk_usage(path)
            return du.free, du.total
        except Exception:
            return None, None


def scan_target(root):
    """读掌机卡里的 /roms：每个平台已有 ROM（stem.lower() -> 相对路径）与封面 stem 集合。

    只读，不写任何东西。返回：
      {free, total, systems: {sid: {folder, roms: {stem: rel}, items: [{stem, ext, name, rel, size, folder}],
        media: {box: [stem...], ...}, mediaFiles: {box: {stem: 实际文件名}, ...},
        folders: [目录名...], mediaByFolder: {目录名: mediaFiles 同构},
        romsByFolder: {目录名: {stem: rel}}}}}
    items 供「掌机已有 ROM」管理页列出/删除卡上全部 ROM（含子目录、真实文件名与大小）；
    roms / media / mediaFiles 仍用于本地 ROM 对比。

    同一平台可能散在多个目录（如卡 2 上同时有 roms/gba 与 roms/GBA hack，大小写不同
    在 Linux 上是两个目录）：items 逐项带 folder，封面映射按目录分开放在
    mediaByFolder，避免预览 / 删除时拿 A 目录的素材去 B 目录拼路径。
    """
    out = {"systems": {}}
    free, total = _free_total(root)
    out["free"], out["total"] = free, total
    roms_root = os.path.join(root, "roms")
    if not os.path.isdir(roms_root):
        return out
    try:
        names = sorted(os.listdir(roms_root))
    except OSError:
        return out

    for name in names:
        base = os.path.join(roms_root, name)
        if not os.path.isdir(base):
            continue
        low = name.lower()
        if low in BANANA_SYSTEMS:
            sid = low
        elif low in _ALIAS_LOWER and _ALIAS_LOWER[low] in BANANA_SYSTEMS:
            sid = _ALIAS_LOWER[low]
        else:
            continue
        exts = {str(e).lower() for e in BANANA_SYSTEMS[sid]["ext"]}
        entry = out["systems"].setdefault(
            sid, {"folder": name, "roms": {}, "items": [],
                  "media": {s: [] for s in MEDIA_SLOTS},
                  "mediaFiles": {s: {} for s in MEDIA_SLOTS},
                  "folders": [], "mediaByFolder": {}, "mediaPathByFolder": {},
                  "romsByFolder": {}})
        # 目录名与平台 id 完全同名（gba / NDS 等）的视为主目录；别名目录（GBA hack / FC）不抢主目录
        if low == sid:
            entry["folder"] = name
        fmedia = {s: {} for s in MEDIA_SLOTS}
        fstems = {s: set() for s in MEDIA_SLOTS}
        fpaths = {s: {} for s in MEDIA_SLOTS}
        f_roms = {}
        fitems = []
        # ROM：最多两层子目录，跳过 media
        try:
            for cur, dirs, files in os.walk(base):
                depth = os.path.relpath(cur, base).count(os.sep)
                if depth >= 2:
                    dirs[:] = []
                dirs[:] = [d for d in dirs if d.lower() != "media"]
                for f in files:
                    stem, ext = split_rom_name(f, exts)
                    if ext in exts and stem:
                        fp = os.path.join(cur, f)
                        rel = os.path.relpath(fp, base).replace(os.sep, "/")
                        entry["roms"].setdefault(stem.lower(), rel)
                        f_roms.setdefault(stem.lower(), rel)
                        try:
                            size = os.path.getsize(fp)
                        except OSError:
                            size = 0
                        fitems.append({"stem": stem, "ext": ext, "name": f,
                                       "rel": rel, "size": size, "folder": name})
        except OSError:
            pass
        fitems.sort(key=lambda it: it["rel"].lower())
        entry["items"].extend(fitems)
        # 封面槽：文件 stem 集合（png / jpg / webp / jpeg 都算；大小写不敏感）
        for slot in MEDIA_SLOTS:
            d = os.path.join(base, "media", slot)
            files = {}
            if os.path.isdir(d):
                try:
                    for n in os.listdir(d):
                        fp = os.path.join(d, n)
                        if not os.path.isfile(fp):
                            continue
                        st_, ext_ = os.path.splitext(n)
                        if st_ and ext_.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                            low_stem = st_.lower()
                            fstems[slot].add(low_stem)
                            files.setdefault(low_stem, n)
                            fpaths[slot].setdefault(low_stem, "media/%s/%s" % (slot, n))
                            entry["mediaFiles"][slot].setdefault(low_stem, n)
                except OSError:
                    pass
            fmedia[slot] = files
        # roms/<平台>/Imgs/ 也是封面：media/box 没覆盖到的 stem 用它兜底（路径记录实际目录）
        imgs_name = ""
        try:
            for n in os.listdir(base):
                if n.lower() == "imgs" and os.path.isdir(os.path.join(base, n)):
                    imgs_name = n
                    break
        except OSError:
            pass
        if imgs_name:
            idir = os.path.join(base, imgs_name)
            try:
                for n in os.listdir(idir):
                    fp = os.path.join(idir, n)
                    if not os.path.isfile(fp):
                        continue
                    st_, ext_ = os.path.splitext(n)
                    if not st_ or ext_.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
                        continue
                    low_stem = st_.lower()
                    if low_stem in fmedia.get("box", {}):
                        continue
                    fstems["box"].add(low_stem)
                    fmedia.setdefault("box", {})[low_stem] = n
                    fpaths.setdefault("box", {})[low_stem] = "%s/%s" % (imgs_name, n)
                    entry["mediaFiles"].setdefault("box", {}).setdefault(low_stem, n)
            except OSError:
                pass
        entry["folders"].append(name)
        entry["mediaByFolder"][name] = fmedia
        entry["mediaPathByFolder"][name] = fpaths
        entry["romsByFolder"][name] = f_roms
        # 合并的 media 仅给本地 ROM 对比 / 计数用（各目录 stem 取并集）
        for slot in MEDIA_SLOTS:
            merged = set(entry["media"][slot]) | fstems[slot]
            entry["media"][slot] = sorted(merged)
    # 主目录排前，其余按名字
    for sid, entry in out["systems"].items():
        main = entry.get("folder")
        entry["items"].sort(key=lambda it: (0 if it.get("folder") == main else 1,
                                            it.get("folder", ""), it.get("rel", "").lower()))
    return out


# ---------- 页面文案（静态部分走 token，动态部分走页面里的 L(zh)） ----------
_TEXTS = {
    "title": "游戏管理 · 香蕉全能管理器",
    "brand": "香蕉全能管理器",
    "back": "📁 文件管理",
    "libtag": "🎮 游戏管理",
    "intro_t": "游戏管理",
    "intro_b": "选电脑上的 ROM 文件夹和素材 / 封面文件夹，页面里识别平台、匹配封面，再和掌机 roms 对比；"
        "选 ROM 文件夹时会自动寻找并匹配其中的封面素材，也可另选素材文件夹；"
        "素材支持天马 media、ES-DE downloaded_media、SaveDeck（savedeck.toml + media/<游戏>/cover）。"
        "支持列表 / 封面墙、搜索与平台筛选、多选 / 反选、手动封面、WebP 转 PNG、失败重试；"
        "缺的项目勾上后传输（复用 4MB 分片上传，掌机下屏看进度，可暂停 / 取消）；"
        "勾选已有游戏后点「删除所选」可从掌机删 ROM 或仅删封面；"
        "也可切到「掌机已有 ROM」不选本地目录，直接查看 / 清理卡上已有 ROM 与封面，"
        "点「匹配封面」时也可直接选择本地素材文件夹，给卡上缺封面的游戏补图。",
    "s1": "1. 本地 ROM 文件夹与素材",
    "pickrom": "📁 选择 ROM 文件夹（可多选）",
    "picktip": "选择框一次只能点一个目录：可多次点按钮累加；或选上级目录后勾选多个子文件夹；"
        "也可在资源管理器里框选 / Ctrl 多选多个文件夹，直接拖到本卡片。",
    "subpick_t": "选择要管理的 ROM 子文件夹",
    "subpick_h": "勾选要扫描的子文件夹，确定后只处理选中的：",
    "subpick_cnt": "已选 ",
    "subpick_none": "没有勾选任何子文件夹",
    "drop_nonfolder": "请拖入 ROM 文件夹（可在资源管理器里框选 / Ctrl 多选多个文件夹一起拖入）",
    "drop_empty": "拖入的文件夹里没有文件",
    "pickmedia": "🖼 选择素材 / 封面文件夹（可选）",
    "clearmedia": "清除素材",
    "romnone": "未选择 ROM 文件夹",
    "mednone": "未选择素材（天马 media / ES-DE downloaded_media / SaveDeck）",
    "s2": "2. 掌机目标",
    "refresh": "🔄 刷新掌机现状",
    "s3": "3. 游戏列表与操作",
    "tab_local": "本地 ROM 对比",
    "tab_card": "掌机已有 ROM",
    "empty_card": "这张卡上没有扫描到 ROM（roms/<平台> 为空）。",
    "f_hascover": "有封面",
    "f_nocover": "缺封面",
    "searchph": "搜索游戏名…",
    "fsysall": "全部平台",
    "f_all": "全部",
    "f_need": "待传输",
    "f_rom": "缺 ROM",
    "f_box": "缺封面",
    "f_done": "已完整",
    "f_nomatch": "未匹配封面",
    "csize_title": "封面大小",
    "csize_def": "默认封面形状",
    "csize_square": "正方形",
    "csize_rect": "长方形",
    "view_list": "☰ 列表",
    "view_wall": "▦ 封面墙",
    "selon": "勾选当前筛选",
    "seloff": "取消勾选",
    "invert": "⇄ 反选",
    "matchcovers": "🖼 匹配封面",
    "delbtn": "🗑 删除所选",
    "gobtn": "⬆ 传输选中项",
    "empty": "还没有识别到 ROM。选一个本地 ROM 文件夹开始。",
    "empty2": "当前筛选下没有游戏",
    "footnote": "封面目标路径：roms/<平台>/media/box/<名字>.<png|jpg>（字标在 media/label）。"
        "掌机上已有同名 ROM 时跳过 ROM，只补缺的封面 / 字标；WebP 会在浏览器里转成 PNG。"
        "右上角「⚡ 自动刮削」会先弹出二次菜单选择平台 / 游戏 / 刮削阶段，依次执行："
        "① 卡1/卡2 内部天马 · ES-DE · Imgs 素材匹配 → ② 在线刮削，只补缺失的封面；"
        "两卡 roms/<平台>/Imgs 也是封面。"
        "手动封面只影响本次上传；要从掌机清理，先勾选游戏再点「删除所选」（可选仅删封面或删 ROM 与封面）。"
        "切到「掌机已有 ROM」可不选本地目录，直接列出卡上已有游戏与封面并清理；"
        "点「匹配封面」可单独选择本地素材文件夹匹配封面（也可用第 1 段已选素材），不动 ROM 与已有封面。",
    "uptitle": "准备传输",
    "pause": "⏸ 暂停",
    "resume": "▶ 继续",
    "cancel": "✕ 取消",
    "retry": "🔁 重试失败",
    "arm": "确认取消？",
}


def _root_links(root_key, roots):
    parts = []
    for k, lz, le, p in roots:
        label = html.escape(lz)
        if not os.path.isdir(p):
            label += " (未插入)"
            parts.append('<span class="root" style="opacity:.45">%s</span>' % label)
        elif k == root_key:
            parts.append('<span class="root active">%s</span>' % label)
        else:
            parts.append('<a class="root" href="/library?root=%s">%s</a>' % (k, label))
    return "".join(parts)


def render_library(root_key, lang="zh", roots=None):
    roots = roots or []
    root_links = _root_links(root_key, roots)
    plat_json = json.dumps(platforms_payload(), ensure_ascii=False).replace("</", "<\\/")
    out = LIB_TPL
    for key, text in _TEXTS.items():
        out = out.replace("[[" + key + "]]", html.escape(text))
    out = (out.replace("@@LANG@@", "zh")
              .replace("@@ROOTKEY@@", json.dumps(root_key))
              .replace("@@PLATFORMS@@", plat_json)
              .replace("@@ROOTLINKS@@", root_links)
              .replace("@@BACKHREF@@", "/?root=" + html.escape(root_key))
              .replace("@@STOREHREF@@", "/store?root=" + urllib.parse.quote(root_key))
              .replace("@@THEMEHREF@@", "/themes?root=" + urllib.parse.quote(root_key))
              .replace("@@MEDIAHREF@@", "/media?root=" + urllib.parse.quote(root_key)))
    return out


LIB_TPL = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>[[title]]</title>
<script>try{if(localStorage.getItem('bfm_theme')==='1')document.documentElement.className='dark'}catch(e){}</script>
<style>
*{box-sizing:border-box}
body{margin:0;font:14px -apple-system,system-ui,"Segoe UI",sans-serif;background:#f5f6f8;color:#222}
header{background:#1b1f24;color:#fff;padding:10px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header h1{font-size:16px;margin:0 12px 0 0}
header .sp{flex:1}
.root{color:#9fb4c9;text-decoration:none;padding:5px 10px;border-radius:5px}
.root.active,.libtag{background:#3a7bd5;color:#fff;padding:5px 10px;border-radius:5px}
.wk{background:#2b333c;color:#cfe0f2;border:1px solid #3d4a58;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;text-decoration:none;font-family:inherit}
.wk:hover{background:#36404c}
header .wk.on{background:#1f6f3f;border-color:#2e8b52;color:#eafaf0}
header .wk.onwarn{background:#6b5010;border-color:#8a6a15;color:#ffe9b0}
main{max-width:1180px;margin:16px auto;padding:0 14px 40px}
.card{background:#fff;border:1px solid #e3e8ef;border-radius:12px;padding:12px 14px;margin:12px 0;box-shadow:0 1px 3px #0000000d}
.card h2{font-size:14px;margin:0 0 9px;color:#1a4d80}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.hint{color:#7a8fa6;font-size:12px}
.btn{padding:8px 12px;border:1px solid #ccd2da;border-radius:8px;background:#fff;color:#1a4d80;cursor:pointer;font-size:13px;font-family:inherit}
.btn:hover{background:#eef5fd;border-color:#a9c6e5}
.btn.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
.btn.pri:hover{background:#2f6ac0}
.btn:disabled{opacity:.45;cursor:not-allowed}
select,input[type=text]{padding:7px 9px;border:1px solid #ccd2da;border-radius:8px;background:#fff;font:inherit}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.chip{background:#eef3f9;border:1px solid #dbe5f0;color:#33516e;border-radius:999px;padding:3px 10px;font-size:12px}
.chip b{font-weight:600}
.chip.click{cursor:pointer;font-family:inherit;line-height:inherit}
.chip.click:hover{filter:brightness(0.97)}
.chip.cursel{outline:2px solid #3a7bd5;outline-offset:1px}
.chip.warn{background:#fff4e0;border-color:#f3d9a4;color:#7a5312}
.chip.ok{background:#e9f7ee;border-color:#bfe3cd;color:#1d5c34}
.chip.bad{background:#fdecec;border-color:#f2c5c5;color:#8c2b2b}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.modes{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.asbar{height:8px;border-radius:5px;background:#e9eef5;overflow:hidden}
.asbar>i{display:block;height:100%;width:0;background:#3a7bd5;transition:width .2s}
#asLog{display:none;margin:6px 0 0;max-height:130px;overflow:auto;white-space:pre-wrap;background:#f4f7fa;border:1px solid #e2e8ef;border-radius:8px;padding:6px 8px;font:11.5px/1.5 ui-monospace,Consolas,monospace;color:#4a5a6a}
html.dark .asbar{background:#232c37}
html.dark #asLog{background:#161d26;border-color:#2c3642;color:#9fb0c2}
.toolbar input[type=text]{flex:1 1 200px;min-width:140px}
#selInfo{margin-left:auto;font-size:12px;color:#5a6a7a}
.glist{margin-top:10px;border:1px solid #e3e8ef;border-radius:10px;overflow:hidden;background:#fff}
.g{display:flex;align-items:center;gap:10px;padding:8px 10px;border-bottom:1px solid #eef0f3;cursor:pointer}
.g:last-child{border-bottom:0}
.g:hover{background:#f6f9fd}
.g.on{background:#eef6ff}
.g input{width:17px;height:17px;flex:none;margin:0}
.thumb{width:46px;height:46px;flex:none;border-radius:7px;background:#e9eef5;overflow:hidden;display:flex;align-items:center;justify-content:center;font-size:20px}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.gmain{flex:1;min-width:0}
.gname{font-size:13.5px;color:#1b2a3a;word-break:break-all;line-height:1.35}
.gsub{margin-top:3px;display:flex;gap:5px;flex-wrap:wrap;align-items:center}
.sys{font-size:11px;font-weight:700;color:#3a7bd5;text-transform:uppercase;letter-spacing:.3px}
.gsize{font-size:11px;color:#7a8fa6;margin-left:4px}
.tg{font-size:11px;padding:1px 6px;border-radius:4px;border:1px solid transparent;white-space:nowrap}
.tg.ok{background:#e9f7ee;color:#1d5c34;border-color:#bfe3cd}
.tg.need{background:#e8f1ff;color:#1a4d80;border-color:#b9d4f5}
.tg.bad{background:#fdecec;color:#8c2b2b;border-color:#f2c5c5}
.tg.warn{background:#fff4e0;color:#7a5312;border-color:#f3d9a4}
.tg.mute{background:#f1f4f8;color:#7a8fa6;border-color:#e0e7ef}
.tg.fuzzy{background:#f3ecff;color:#5b3b8c;border-color:#d9c8f5}
#tst{position:fixed;left:50%;bottom:26px;transform:translate(-50%,20px);background:#1b2430;color:#fff;padding:10px 16px;border-radius:10px;font-size:13px;opacity:0;pointer-events:none;transition:.2s;z-index:200;max-width:90vw;text-align:center}
#tst.on{opacity:.96;transform:translate(-50%,0)}
#upbox{position:fixed;right:16px;bottom:16px;width:340px;max-width:calc(100vw - 20px);background:#fff;border:1px solid #d6dde5;border-radius:12px;box-shadow:0 8px 28px #0002;padding:12px 14px;z-index:150;display:none}
#upbox.on{display:block}
#upbox .hd{display:flex;justify-content:space-between;font-weight:600;color:#333;margin-bottom:8px;font-size:13px}
#upbox .pct{color:#3a7bd5;font-variant-numeric:tabular-nums}
.track{height:8px;background:#eef1f4;border-radius:5px;overflow:hidden}
.fill{height:100%;width:100%;transform:scaleX(0);transform-origin:left center;background:#3a7bd5;border-radius:5px;transition:transform .18s linear;will-change:transform}
#upbox .fn{margin-top:8px;color:#444;font-size:12.5px;word-break:break-all;min-height:17px}
#upbox .dir{color:#7a8fa6;font-size:11px;word-break:break-all;margin-top:2px;min-height:15px}
.meta{display:flex;justify-content:space-between;color:#777;font-size:12px;margin-top:5px;font-variant-numeric:tabular-nums;gap:8px}
.acts{margin-top:10px;display:flex;justify-content:flex-end;gap:6px}
.acts .btn{padding:5px 11px;font-size:12px}
#upCancel.arm{background:#c0392b;border-color:#c0392b;color:#fff}
.racts{display:flex;gap:4px;flex:none;align-items:center}
.ract{border:1px solid #d5dce5;background:#fff;color:#33516e;border-radius:6px;padding:4px 6px;font-size:12px;cursor:pointer;line-height:1.2;font-family:inherit}
.ract:hover{background:#eef5fd;border-color:#a9c6e5}
.wallgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(148px,1fr));gap:10px;margin-top:10px}
.wcard{position:relative;background:#fff;border:1px solid #e3e8ef;border-radius:10px;overflow:hidden;cursor:pointer;display:flex;flex-direction:column}
.wcard:hover{border-color:#a9c6e5}
.wcard.on{border-color:#3a7bd5;box-shadow:0 0 0 2px #3a7bd5}
.wcard>input{position:absolute;top:8px;left:8px;width:18px;height:18px;z-index:2;margin:0}
.wcover{aspect-ratio:3/4;background:#e9eef5;display:flex;align-items:center;justify-content:center;font-size:34px;overflow:hidden}
.wcover img{width:100%;height:100%;object-fit:cover;display:block}
/* 封面大小：默认随封面原图比例；正方形 1:1；长方形 3:4 竖版 */
.wallgrid.szc-auto .wcover{aspect-ratio:auto}
.wallgrid.szc-auto .wcover img{height:auto;object-fit:contain}
.wallgrid.szc-auto .wcover.noimg{aspect-ratio:3/4}
.wallgrid.szc-square .wcover{aspect-ratio:1/1}
.wallgrid.szc-rect .wcover{aspect-ratio:3/4}
.wbody{padding:7px 8px 9px;flex:1}
.wname{font-size:12.5px;line-height:1.35;color:#1b2a3a;word-break:break-word}
.wtags{margin-top:5px;display:flex;gap:4px;flex-wrap:wrap;align-items:center}
.wacts{position:absolute;top:6px;right:6px;display:flex;gap:4px;z-index:2}
.wacts .ract{background:#ffffffd9}
.mask{position:fixed;inset:0;background:#0008;display:none;align-items:center;justify-content:center;z-index:300;padding:16px}
.mask.on{display:flex}
.asd-t{font-weight:600;font-size:12.5px;margin:9px 0 4px;color:#1b2a3a}
.asd-chips{display:flex;gap:6px;flex-wrap:wrap}
.asd-chip{display:inline-flex;align-items:center;gap:4px;border:1px solid #dbe5f0;border-radius:999px;padding:3px 9px;font-size:12px;cursor:pointer;user-select:none;background:#eef3f9;color:#33516e}
.asd-chip.on{border-color:#3a7bd5;background:#e3f0ff;color:#1a4d80}
.asd-games{max-height:170px;overflow:auto;border:1px solid #dbe5f0;border-radius:8px;padding:3px 6px;background:#f7fafd}
.asd-item{display:flex;align-items:center;gap:6px;padding:2px 0;font-size:12.5px;border-bottom:1px dashed #e3e8ef}
.asd-item:last-child{border-bottom:none}
.asd-item span:first-of-type{flex:1;min-width:0;word-break:break-all}
.asd-opt{display:flex;gap:10px;flex-wrap:wrap;align-items:center;font-size:12.5px}
.asd-opt label{display:inline-flex;align-items:center;gap:4px;cursor:pointer}
.asd-opt label.dis{opacity:.45;cursor:not-allowed}
html.dark .asd-t{color:#cfe0f2}
html.dark .asd-chip{background:#223041;border-color:#2f4256;color:#a9c4df}
html.dark .asd-chip.on{background:#1b2a3d;border-color:#6aa9ff;color:#cfe4ff}
html.dark .asd-games{background:#141b23;border-color:#2a3644}
html.dark .asd-item{border-color:#26313f}
.dlgbox{background:#fff;color:#222;border-radius:12px;width:100%;max-width:560px;max-height:84vh;display:flex;flex-direction:column;padding:14px 16px;box-shadow:0 12px 40px #0005}
.dlgbox h3{margin:0 0 8px;font-size:15px;color:#1a4d80}
.dlgbody{overflow:auto;font-size:13px;line-height:1.6;color:#334}
.dlgbody ul{margin:6px 0;padding-left:20px}
.dlgbtns{display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:12px}
.dlgbtns .btn.danger{background:#c0392b;border-color:#c0392b;color:#fff}
.dlgbtns .btn.danger:hover{background:#a93226}
#pickCard.dropon{outline:2px dashed #3a7bd5;outline-offset:-6px;background:#eef5ff}
html.dark #pickCard.dropon{background:#15243a}
.dpquick{display:flex;align-items:center;gap:8px;margin:6px 0}
.dpquick .btn{padding:4px 9px;font-size:12px}
.dirpick{display:flex;flex-direction:column;gap:2px;margin-top:4px;max-height:46vh;overflow:auto}
.dprow{display:flex;align-items:center;gap:8px;padding:5px 6px;border-radius:6px;cursor:pointer}
.dprow:hover{background:#eef4fb}
html.dark .dprow:hover{background:#233142}
.dprow input{margin:0;width:15px;height:15px;flex:none}
.dprow .dpname{font-weight:600;word-break:break-all}
.dprow .dpn{margin-left:auto;color:#7b8a9a;font-size:12px;white-space:nowrap}
html.dark .dprow .dpn{color:#93a4b8}
.dlgwarn{color:#8c2b2b;background:#fdecec;border:1px solid #f2c5c5;border-radius:8px;padding:7px 9px;margin:8px 0;font-size:12.5px}
html.dark body{background:#11161c;color:#dfe6ee}
html.dark .card,html.dark .glist{background:#1a212a;border-color:#2c3642;box-shadow:none}
html.dark .card h2{color:#8fbdf0}
html.dark .g{border-bottom-color:#232c37}
html.dark .g:hover{background:#1f2a35}
html.dark .g.on{background:#1e2f42}
html.dark .gname{color:#e6edf5}
html.dark .btn,html.dark select,html.dark input[type=text]{background:#232c37;border-color:#33404e;color:#dfe6ee}
html.dark .btn:hover{background:#2b3746}
html.dark .btn.pri{background:#3a7bd5;border-color:#3a7bd5;color:#fff}
html.dark .thumb{background:#232c37}
html.dark .chip{background:#223041;border-color:#2f4256;color:#a9c4df}
html.dark .chip.ok{background:#17331f;border-color:#255238;color:#8fe0a8}
html.dark .chip.warn{background:#3a2f14;border-color:#5c4a1f;color:#f0d08a}
html.dark .chip.bad{background:#3a1d1d;border-color:#5c2d2d;color:#f0a3a3}
html.dark header{background:#0e1218}
html.dark header .wk.on{background:#1f6f3f;border-color:#2e8b52;color:#eafaf0}
html.dark header .wk.onwarn{background:#4a3a0f;border-color:#6b5416;color:#ffe9b0}
html.dark .root.active,html.dark .libtag{background:#2f6ac0}
html.dark .chip.click:hover{filter:brightness(1.18)}
html.dark .chip.cursel{outline-color:#6aa9ff}
html.dark .tg.ok{background:#17331f;border-color:#255238;color:#8fe0a8}
html.dark .tg.need{background:#1b2f47;border-color:#2d4d70;color:#9ec8f5}
html.dark .tg.bad{background:#3a1d1d;border-color:#5c2d2d;color:#f0a3a3}
html.dark .tg.mute{background:#232c37;border-color:#33404e;color:#8b9aab}
html.dark .tg.warn{background:#3a2f14;border-color:#5c4a1f;color:#f0d08a}
html.dark .tg.fuzzy{background:#2b2140;border-color:#463469;color:#c6a9f0}
html.dark #upbox{background:#1a212a;border-color:#2c3642;box-shadow:0 10px 30px #0007}
html.dark .track{background:#232c37}
html.dark #upbox .hd{color:#dfe6ee}
html.dark #upbox .fn{color:#c7d3df}
html.dark .meta{color:#8b9aab}
html.dark .ract,html.dark .wcard{background:#1a212a;border-color:#2c3642;color:#dfe6ee}
html.dark .ract:hover{background:#2b3746}
html.dark .wacts .ract{background:#1a212ae0}
html.dark .wcover{background:#232c37}
html.dark .wname{color:#e6edf5}
html.dark .dlgbox{background:#1a212a;color:#dfe6ee}
html.dark .dlgbox h3{color:#8fbdf0}
html.dark .dlgbody{color:#c7d3df}
html.dark .dlgwarn{background:#3a1d1d;border-color:#5c2d2d;color:#f0a3a3}
@media (max-width:700px){
 header{position:sticky;top:0;z-index:60;padding:8px 12px;gap:8px}
 header h1{font-size:14.5px}
 .root,.libtag{padding:7px 9px;font-size:13px}
 main{padding:0 10px 30px}
 .g{align-items:flex-start}
 .thumb{width:42px;height:42px}
 .card{padding:10px}
 #selInfo{margin-left:0;width:100%}
 .wallgrid{grid-template-columns:repeat(auto-fill,minmax(124px,1fr));gap:8px}
 .toolbar .btn{padding:7px 9px;font-size:12px}
}
</style></head><body>
<header>
<h1>🍌 [[brand]]</h1>
<a class="root" href="@@BACKHREF@@">[[back]]</a>
<span class="libtag">[[libtag]]</span>
<a class="root" href="@@STOREHREF@@" title="商店管理">🛒 商店管理</a>
<a class="root" href="@@THEMEHREF@@" title="主题管理">🎨 主题管理</a>

<span class="sp"></span>
<button id="wk" class="wk" onclick="awakeToggle()" title="掌机与网页联动的防休眠开关：可选 10 / 20 / 30 分钟或 不限时倒计时">☕ 防休眠：关</button>
<button id="th" class="wk" onclick="themeToggle()" title="深色 / 浅色主题切换">🌙 深色</button>
</header>
<main>
<div class="card">
 <h2>[[intro_t]]</h2>
 <div class="hint" style="line-height:1.65">[[intro_b]]</div>
</div>
<div class="card" id="pickCard">
 <h2>[[s1]]</h2>
 <div class="row">
  <button class="btn pri" onclick="document.getElementById('romdir').click()">[[pickrom]]</button>
  <input id="romdir" type="file" webkitdirectory directory multiple style="display:none" onchange="onRomPick(this)">
  <button class="btn" onclick="document.getElementById('mediadir').click()">[[pickmedia]]</button>
  <input id="mediadir" type="file" webkitdirectory directory multiple style="display:none" onchange="onMediaPick(this)">
  <button class="btn" onclick="clearMedia()">[[clearmedia]]</button>
 </div>
 <div class="row" style="margin-top:8px">
  <span id="romInfo" class="hint">[[romnone]]</span>
  <span class="hint">·</span>
  <span id="mediaInfo" class="hint">[[mednone]]</span>
 </div>
 <div id="romDirs" class="chips" style="margin-top:6px"></div>
 <div class="hint" style="margin-top:4px">[[picktip]]</div>
</div>
<div class="card">
 <h2>[[s2]]</h2>
 <div class="row">
  <span id="roots">@@ROOTLINKS@@</span>
  <button class="btn" onclick="refreshTarget(false)">[[refresh]]</button>
  <span id="tgtInfo" class="hint"></span>
 </div>
</div>
<div class="card">
 <h2>[[s3]]</h2>
 <div class="modes">
  <button class="btn" id="mLib" onclick="setMode('local')">[[tab_local]]</button>
  <button class="btn" id="mCard" onclick="setMode('card')">[[tab_card]]</button>
  <span style="flex:1"></span>
  <button class="btn pri" id="asBtn" onclick="openAutoScrapeDlg()" title="弹出二次菜单选择平台 / 游戏 / 刮削阶段；顺序：① 卡1/卡2 天马·ES·Imgs 素材匹配 → ② 在线刮削，只补封面，已有图不覆盖">⚡ 自动刮削</button>
 </div>
 <div id="asPanel" style="display:none;margin:-4px 0 10px">
  <div class="asbar"><i id="asBar"></i></div>
  <div id="asTxt" class="hint" style="margin-top:4px"></div>
  <div style="margin-top:6px"><button class="btn sm" id="asStop" onclick="stopAutoScrape()">⏹ 停止刮削</button></div>
  <pre id="asLog"></pre>
 </div>
 <div id="summary" class="chips" style="margin-top:0"></div>
 <div class="toolbar" style="margin-top:10px">
  <input id="q" type="text" placeholder="[[searchph]]" oninput="renderList()" autocomplete="off">
  <select id="fsys" style="display:none" onchange="setSysFilter(this.value)"><option value="">[[fsysall]]</option></select>
  <select id="fst" onchange="onStatusChange()">
   <option value="">[[f_all]]</option>
   <option value="need">[[f_need]]</option>
   <option value="rom">[[f_rom]]</option>
   <option value="box">[[f_box]]</option>
   <option value="done">[[f_done]]</option>
   <option value="nomatch">[[f_nomatch]]</option>
  </select>
  <select id="csize" title="[[csize_title]]" onchange="setCoverSize(this.value)">
   <option value="auto">[[csize_def]]</option>
   <option value="square">[[csize_square]]</option>
   <option value="rect">[[csize_rect]]</option>
  </select>
  <button class="btn" id="vList" onclick="setView('list')">[[view_list]]</button>
  <button class="btn" id="vWall" onclick="setView('wall')">[[view_wall]]</button>
 </div>
 <div id="sysChips" class="chips" style="margin-top:8px"></div>
 <div class="toolbar" style="margin-top:8px">
  <button class="btn" onclick="selFiltered(true)">[[selon]]</button>
  <button class="btn" onclick="selFiltered(false)">[[seloff]]</button>
  <button class="btn" onclick="invertSel()">[[invert]]</button>
  <button class="btn" id="matchBtn" onclick="matchCardCovers()" style="display:none">[[matchcovers]]</button>
  <input id="cmediadir" type="file" webkitdirectory directory multiple style="display:none" onchange="onCardMediaPick(this)">
  <button class="btn" id="delBtn" onclick="openDelete()">[[delbtn]]</button>
  <span id="selInfo"></span>
  <button class="btn pri" id="goBtn" onclick="startTransfer()">[[gobtn]]</button>
 </div>
 <div id="list"></div>
 <div id="more" class="hint" style="margin-top:6px"></div>
 <div class="hint" style="margin-top:10px;line-height:1.6">[[footnote]]</div>
</div>
</main>
<div id="upbox">
 <div class="hd"><span id="upTitle">[[uptitle]]</span><span class="pct" id="upPct">0%</span></div>
 <div class="track"><div class="fill" id="upFill"></div></div>
 <div class="fn" id="upFn"></div>
 <div class="dir" id="upDir"></div>
 <div class="meta"><span id="upSize"></span><span id="upSpd"></span></div>
 <div class="meta"><span id="upEta"></span><span id="upCnt"></span></div>
 <div class="acts">
  <button class="btn pri" id="upRetry" style="display:none" onclick="retryFailed()">[[retry]]</button>
  <button class="btn" id="upPause" onclick="togglePauseUI()">[[pause]]</button>
  <button class="btn" id="upCancel" onclick="cancelBtn()">[[cancel]]</button>
 </div>
</div>
<input id="mcover" type="file" accept="image/png,image/jpeg,image/webp,image/*" style="display:none" onchange="onManualPick(this)">
<div id="dlg" class="mask" onclick="if(event.target===this)closeDialog(null)"><div class="dlgbox">
 <h3 id="dlgTitle"></h3>
 <div id="dlgBody" class="dlgbody"></div>
 <div id="dlgBtns" class="dlgbtns"></div>
</div></div>
<div id="tst"></div>
<script>
'use strict';
function L(zh){return zh;}
const R=@@ROOTKEY@@;
const P=@@PLATFORMS@@;
const SYSTEMS=P.systems;
const CHUNK=4*1024*1024;
const SHOW_MAX=300;
const ALIAS_LOWER={};(function(){for(const k in P.aliases)ALIAS_LOWER[k.toLowerCase()]=P.aliases[k];})();
const ES_TYPES=P.esMediaTypes.map(function(x){return x.toLowerCase();});
const IMG_EXT=['.png','.jpg','.jpeg','.webp'];
const ALL_EXTS=(function(){const a=[];for(const s in SYSTEMS)for(const e0 of SYSTEMS[s].ext){const e=String(e0).toLowerCase();if(a.indexOf(e)<0)a.push(e);}return a;})();
const EXT_TO_SYSTEM=(function(){
 const m={};
 for(const s in SYSTEMS)for(const e0 of SYSTEMS[s].ext){const e=String(e0).toLowerCase();if(!(e in m))m[e]=s;}
 delete m['zip'];delete m['7z'];
 m['gb']='gb';m['gbc']='gbc';m['cue']='psx';m['chd']='psx';
 return m;})();

/* ===== LIB-CORE-START：纯逻辑（平台识别 / 名称匹配 / 素材索引），可单独在 Node 里跑测试 ===== */
function idForFolder(name){
 if(!name)return null;
 const key=String(name).trim(),low=key.toLowerCase();
 if(Object.prototype.hasOwnProperty.call(ALIAS_LOWER,low)&&SYSTEMS[ALIAS_LOWER[low]])return ALIAS_LOWER[low];
 if(Object.prototype.hasOwnProperty.call(SYSTEMS,low))return low;
 /* SaveDeck / 整合包目录名变体：FC官方 / GBC非官方 / GBA hack / SFC汉化版 … 去掉后缀再认 */
 const base=low.replace(/\s+/g,' ').replace(/(?:非官方|官方|改版|汉化版?|中文版?|vib|hack)$/,'').trim();
 if(base&&base!==low){
  if(Object.prototype.hasOwnProperty.call(ALIAS_LOWER,base)&&SYSTEMS[ALIAS_LOWER[base]])return ALIAS_LOWER[base];
  if(Object.prototype.hasOwnProperty.call(SYSTEMS,base))return base;
 }
 return null;
}
function unsupportedDir(name){
 const up=String(name||'').trim().toUpperCase().replace(/\s+/g,'');
 for(const h of P.unsupported){
  if(up===h)return true;
  if(up.slice(0,h.length)===h){
   const rest=up.slice(h.length);
   if(!rest||/^(?:官方|非官方|HACK|改版|汉化版?|VIB)$/.test(rest))return true;
  }
 }
 return false;
}
function sysExts(sys){return SYSTEMS[sys].ext.map(function(e){return String(e).toLowerCase();});}
function splitRomName(name,exts){
 const low=name.toLowerCase();let best='';
 for(const e0 of exts){const e=String(e0).toLowerCase().replace(/^\./,'');
  if(e&&low.length>e.length+1&&low.slice(-(e.length+1))==='.'+e&&e.length>best.length)best=e;}
 if(best)return [name.slice(0,-(best.length+1)),best];
 const i=name.lastIndexOf('.');
 if(i<=0)return [name,''];
 return [name.slice(0,i),name.slice(i+1).toLowerCase()];
}
function isUnsupported(name){const up=String(name).toUpperCase().replace(/\s+/g,'');
 return P.unsupported.some(function(h){return up===h||up.indexOf(h)===0;});}

const RE_BRACKET_TAIL=/\s*[\(（\[【][^\)）\]】]*[\)）\]】]\s*$/;
const RE_DISC_TAIL=/\s*[\(（\[【]?\s*(?:disc|disk|cd)\s*\d+\s*[\)）\]】]?\s*$/i;
const RE_VARIANT_TAIL=/^\s*(?:[\(（\[【].*|(?:中文|汉化|简体|繁体|官译|语音|配音|版|重制|精修|加强|收藏|完整|体验|试玩)|(?:v|V)\d+(?:\.\d+)*)/;
function stripBrackets(s){s=String(s);for(let i=0;i<4;i++){const t=s.replace(RE_BRACKET_TAIL,'').trim();if(!t||t===s)break;s=t;}return s;}
function stripDisc(s){return String(s).replace(RE_DISC_TAIL,'').trim();}
function candidates(stem){const out=[stem];const b=stripBrackets(stem);if(out.indexOf(b)<0)out.push(b);
 const d=stripDisc(stem);if(out.indexOf(d)<0)out.push(d);
 const bd=stripBrackets(stripDisc(stem));if(out.indexOf(bd)<0)out.push(bd);return out;}
function isVariantTail(rest){if(!rest)return true;return RE_VARIANT_TAIL.test(rest);}
/* difflib.SequenceMatcher.ratio 的近似：2*LCS/(len(a)+len(b))，cutoff 0.80 */
function closeRatio(a,b){
 if(a===b)return 1;
 const n=a.length,m=b.length;if(!n||!m)return 0;
 if(2*Math.min(n,m)/(n+m)<0.80)return 0;
 const dp=new Array(m+1).fill(0);
 for(let i=1;i<=n;i++){
  let prev=0,ca=a.charCodeAt(i-1);
  for(let j=1;j<=m;j++){
   const tmp=dp[j];
   if(ca===b.charCodeAt(j-1))dp[j]=prev+1;else if(dp[j-1]>dp[j])dp[j]=dp[j-1];
   prev=tmp;}
 }
 return 2*dp[m]/(n+m);
}
/* namesMap: Map(lower -> {display, value})；返回 [level, value|null] */
function matchNames(namesMap,stem){
 const low=String(stem).toLowerCase();
 if(namesMap.has(low))return ['exact',namesMap.get(low)];
 const cs=candidates(stem);
 for(let i=1;i<cs.length;i++){const cl=cs[i].toLowerCase();if(namesMap.has(cl))return ['exact',namesMap.get(cl)];}
 let best=null,bestLen=0;
 namesMap.forEach(function(val,lname){
  if(lname.length<4||low.length<=lname.length||low.indexOf(lname)!==0)return;
  const rest=low.slice(lname.length);
  if(!isVariantTail(rest))return;
  if(lname.length>bestLen){best=val;bestLen=lname.length;}
 });
 if(best)return ['fuzzy',best];
 let close=null,cr=0.80;
 namesMap.forEach(function(val){
  const r=closeRatio(stem,val.display);
  if(r>=cr&&(close===null||r>cr)){close=val;cr=r;}
 });
 if(close)return ['fuzzy',close];
 return ['none',null];
}
/* ---- SaveDeck 库：savedeck.toml（name / file / cover）+ <平台>/media/<游戏>/cover.(png|jpg) ----
   toml 只需单个字段：解析单/双引号字符串；'''…''' / \"\"\"…\"\"\" 多行块（description）整块跳过。 */
function parseTomlString(val){
 const q=val.charAt(0);
 if(q==="'"){const e=val.indexOf("'",1);return e<0?val.slice(1):val.slice(1,e);}
 let out='';
 for(let i=1;i<val.length;i++){
  const c=val.charAt(i);
  if(c==='"')break;
  if(c==='\\'&&i+1<val.length){i++;const n=val.charAt(i);out+=(n==='n'?'\n':(n==='t'?'\t':n));}
  else out+=c;
 }
 return out;
}
function parseSaveDeckToml(text){
 const out={platform:'',games:[]};
 const lines=String(text||'').split(/\r?\n/);
 let cur=null,ml='';
 for(let i=0;i<lines.length;i++){
  const raw=lines[i];
  if(ml){if(raw.indexOf(ml)>=0)ml='';continue;}
  const t=raw.trim();
  if(!t||t.charAt(0)==='#')continue;
  if(t==='[[games]]'){cur={};out.games.push(cur);continue;}
  if(t.charAt(0)==='[')continue;
  const eq=t.indexOf('=');if(eq<0)continue;
  const key=t.slice(0,eq).trim();
  let val=t.slice(eq+1).trim();
  if(!val)continue;
  if(val.slice(0,3)==="'''"||val.slice(0,3)===('"' + '""')){
   const q=val.slice(0,3);
   if(val.slice(3).indexOf(q)<0)ml=q;   /* 多行块只跳过，不要内容 */
   continue;
  }
  if(val.charAt(0)==="'"||val.charAt(0)==='"')val=parseTomlString(val);
  else {const m=val.match(/^[^\s#]+/);val=m?m[0]:val;}
  if(cur)cur[key]=val;
  else if(key==='platform')out.platform=val;
 }
 return out;
}
function baseStemOf(rel){
 const b=String(rel||'').replace(/\\/g,'/').split('/').pop()||'';
 const i=b.lastIndexOf('.');
 return i>0?b.slice(0,i):b;
}
/* 素材索引：{legacy:{gdirLower:{display,box,label}}, es:{type:{sysKey:{relLower:{stemLower:{rank,stem,file}}}}},
              save:{sys:{keyLower:{display,file}}}} */
async function buildMediaIndex(files){
 const legacy={},legacyRank={},es={},save={};let count=0,savePlatforms=0,saveGames=0,saveSkipped=0;
 const recs=[];
 for(const f of files){
  const rp=String(f.webkitRelativePath||f.name||'').replace(/\\/g,'/');
  const segs=rp.split('/').filter(Boolean);
  const fname=segs.length?segs[segs.length-1]:'';
  recs.push({f:f,fname:fname,dirs:segs.slice(0,-1),rp:rp,low:fname.toLowerCase()});
 }
 const imgPath={},imgList=[];
 for(const r of recs){
  let ext='';for(const x of IMG_EXT){if(r.low.length>x.length&&r.low.slice(-x.length)===x){ext=x;break;}}
  if(!ext)continue;
  imgPath[r.rp.toLowerCase()]=r.f;imgList.push(r);
 }

 /* ---- SaveDeck：先读 savedeck.toml 建 {sys: {name/file/cover目录 -> {display, box, label}}} ---- */
 /* 图片目录索引：同一媒体目录里共享封面（多版本游戏共用 boxFront / logo）或 cover/jpeg/webp 都能找到 */
 const dirImg={};
 for(const r of imgList){
  const segs=r.rp.split('/');if(segs.length<2)continue;
  const par=(segs[segs.length-2]||'').toLowerCase(),fn=(segs[segs.length-1]||'').toLowerCase();
  let slot='',rank=0;
  if(fn==='boxfront.png'||fn==='boxfront.jpg'||fn==='boxfront.jpeg'||fn==='boxfront.webp'){slot='box';rank=4;}
  else if(fn==='cover.png'||fn==='cover.jpg'||fn==='cover.jpeg'||fn==='cover.webp'){slot='box';rank=2;}
  else if(fn==='logo.png'||fn==='logo.jpg'||fn==='logo.jpeg'||fn==='logo.webp'){slot='label';rank=2;}
  if(!slot)continue;
  const cur=dirImg[par]||(dirImg[par]={});
  if(!cur[slot+'_r']||rank>cur[slot+'_r']){cur[slot]=r.f;cur[slot+'_r']=rank;}
 }
 for(const r of recs){
  if(r.low!=='savedeck.toml')continue;
  const plats=r.dirs.length?r.dirs[r.dirs.length-1]:'';
  let td=null;
  try{td=parseSaveDeckToml(await r.f.text());}catch(err){td=null;}
  if(!td)continue;
  const sys=idForFolder(td.platform)||idForFolder(plats);
  if(!sys){if(unsupportedDir(td.platform||plats))saveSkipped++;continue;}
  savePlatforms++;
  const prefix=r.dirs.join('/').toLowerCase()+'/';
  const bucket=save[sys]||(save[sys]={});
  const resolveImg=function(p){
   const rel=String(p||'').replace(/\\/g,'/').replace(/^\.?\//,'');if(!rel)return null;
   const cf=imgPath[(prefix+rel).toLowerCase()];
   if(cf)return cf;
   const tail='/'+rel.toLowerCase();
   for(const im of imgList){if(('/'+im.rp.toLowerCase()).slice(-tail.length)===tail)return im.f;}
   return null;
  };
  const dirOfRel=function(p){
   const rel=String(p||'').replace(/\\/g,'/').replace(/^\.?\//,'');const parts=rel.split('/');
   return parts.length>=2?parts[parts.length-2]:'';
  };
  for(const g of td.games){
   saveGames++;
   const nm=String(g.name||'').trim(),fl=String(g.file||'').trim();
   const display=nm||baseStemOf(fl);
   const keys=[];
   const addKey=function(k){k=String(k||'').trim();if(k&&keys.indexOf(k)<0)keys.push(k);};
   addKey(nm);addKey(baseStemOf(fl));
   if(fl)addKey(fl.replace(/\\/g,'/'));
   if(nm.indexOf(' · ')>=0){const ps=nm.split(/\s*·\s*/);for(const p of ps)addKey(p);}
   const boxPath=String(g.cover||g.x_pegasus_assets_box_front||g.box_front||g.boxfront||'');
   const logoPath=String(g.x_pegasus_assets_logo||g.logo||'');
   if(g.cover)addKey(dirOfRel(g.cover));
   if(boxPath)addKey(dirOfRel(boxPath));
   if(logoPath)addKey(dirOfRel(logoPath));
   let boxF=resolveImg(boxPath),labelF=resolveImg(logoPath);
   if(!boxF||!labelF){
    for(const k of keys){
     const di=dirImg[k.toLowerCase()];
     if(!di)continue;
     if(!boxF&&di.box)boxF=di.box;
     if(!labelF&&di.label)labelF=di.label;
     if(boxF&&labelF)break;
    }
   }
   if(boxF||labelF)count++;
   if(!boxF&&!labelF)continue;
   const val={display:display,file:boxF||labelF,box:boxF||null,label:labelF||null};
   for(const k of keys){
    const kl=String(k||'').trim().toLowerCase();
    if(kl&&!Object.prototype.hasOwnProperty.call(bucket,kl))bucket[kl]=val;
   }
  }
 }

 /* ---- ES-DE / 天马 legacy（按图片逐张走） ---- */
 for(const r of imgList){
  const f=r.f,fname=r.fname,dirs=r.dirs;
  let ext='';for(const x of IMG_EXT){if(r.low.length>x.length&&r.low.slice(-x.length)===x){ext=x;break;}}
  if(!ext)continue;
  /* ES-DE：路径里有 covers / marquees 等媒体类型目录 */
  let k=-1;
  for(let i=dirs.length-1;i>=0;i--){if(ES_TYPES.indexOf(dirs[i].toLowerCase())>=0){k=i;break;}}
  if(k>=0){
   const type=dirs[k].toLowerCase();
   if(type!=='covers'&&type!=='marquees')continue;
   const sys=idForFolder(dirs[k-1])||'*';
   const relDir=dirs.slice(k+1).join('/').toLowerCase();
   const stem=fname.replace(/\.[^.]+$/,'');
   const rank=P.esImageExt.indexOf(ext);
   if(rank<0)continue;
   const bySys=es[type]=es[type]||{};
   const byRel=bySys[sys]=bySys[sys]||{};
   const bucket=byRel[relDir]=byRel[relDir]||{};
   const key=String(stem).toLowerCase();
   const cur=bucket[key];
   if(!cur||rank<cur.rank)bucket[key]={rank:rank,stem:stem,file:f};
   count++;continue;
  }
  /* 天马 legacy：<media>/<游戏目录>/boxfront.(png|jpg) | logo.(png|jpg)
     直接选 media 文件夹（未带 savedeck.toml）时，也把 <游戏目录>/cover.(png|jpg) 当作封面 */
  if(!dirs.length)continue;
  const gdir=dirs[dirs.length-1];
  const base=fname.toLowerCase();let slot='',pri=1;
  if(base==='boxfront.png'||base==='boxfront.jpg'||base==='boxfront.jpeg'||base==='boxfront.webp'){slot='box';pri=3;}
  else if(base==='logo.png'||base==='logo.jpg'||base==='logo.jpeg'||base==='logo.webp'){slot='label';pri=1;}
  else if((base==='cover.png'||base==='cover.jpg'||base==='cover.jpeg'||base==='cover.webp')&&!saveGames){slot='box';pri=2;}
  if(!slot)continue;
  const key=gdir.toLowerCase();
  const cur=legacy[key]||(legacy[key]={display:gdir,box:null,label:null});
  const rk=key+'|'+slot,rank=pri*2+(/\.png$/i.test(fname)?1:0);
  if(!legacyRank[rk]||rank>legacyRank[rk]){cur[slot]={file:f};legacyRank[rk]=rank;}
  count++;
 }
 return {legacy:legacy,es:es,save:save,count:count,savePlatforms:savePlatforms,saveGames:saveGames,saveSkipped:saveSkipped};
}
/* 给一个游戏找图：先 ES-DE（covers→box / marquees→label），再用 legacy 补空槽 */
function matchMedia(g,idx){
 const art={box:null,label:null};let level='none';let mediaName='';
 if(!idx)return {level:level,art:art,mediaName:mediaName};
 let hitExact=false,hitFuzzy=false;
 const slots=['box','label'];
 for(const slot of slots){
  const type=P.esSlotTypes[slot];const byType=idx.es[type];if(!byType)continue;
  const sysKeys=Object.keys(byType).filter(function(k){return k===g.sys||k==='*';});
  sysKeys.sort(function(a,b){return (a==='*'?1:0)-(b==='*'?1:0);});
  let found=null;
  for(const sk of sysKeys){
   const bySys=byType[sk];
   const rks=[g.dir?g.dir.toLowerCase():'', ''];
   const tried={};
   for(const rk of rks){
    if(tried[rk])continue;tried[rk]=1;
    const bucket=bySys[rk];if(!bucket)continue;
    const m=new Map();
    for(const k in bucket){const val=bucket[k];m.set(k,{display:val.stem,value:val});}
    const res=matchNames(m,g.esStem||g.stem);
    const v=res[1]&&res[1].value;
    if(res[0]!=='none'&&v&&v.file){
     found=v.file;
     if(res[0]==='exact')hitExact=true;else hitFuzzy=true;
     if(!mediaName)mediaName='ES-DE:'+v.stem;
     break;}
   }
   if(found)break;
  }
  if(found)art[slot]=found;
 }
 /* SaveDeck：cover / boxFront 填 box 槽，logo 填 label 槽（按游戏 name / file 名 / 封面目录名匹配） */
 if((!art.box||!art.label)&&idx.save&&idx.save[g.sys]){
  const bucket=idx.save[g.sys],m=new Map();
  for(const k in bucket){const val=bucket[k];m.set(k,{display:val.display,value:val});}
  let res=matchNames(m,g.stem);
  if(res[0]==='none'&&g.esStem&&g.esStem.toLowerCase()!==String(g.stem).toLowerCase())res=matchNames(m,g.esStem);
  if(res[0]!=='none'&&res[1]&&res[1].value){
   const val=res[1].value,bf=val.box||val.file;
   if(!art.box&&bf)art.box=bf;
   if(!art.label&&val.label)art.label=val.label;
   if(res[0]==='exact')hitExact=true;else hitFuzzy=true;
   if(!mediaName)mediaName='SaveDeck:'+(val.display||'');
  }
 }
 if((!art.box||!art.label)&&idx.legacy){
  const keys=Object.keys(idx.legacy);
  if(keys.length){
   const m=new Map();
   for(const k of keys){const val=idx.legacy[k];m.set(k,{display:val.display,value:val});}
   const lv=matchNames(m,g.stem);
   let res=lv[0]!=='none'?[lv[0],lv[1]&&lv[1].value]:null;
   if((!res||res[0]==='none')&&g.esStem&&g.esStem.toLowerCase()!==g.stem.toLowerCase()){
    const r2=matchNames(m,g.esStem);
    if(r2[0]!=='none')res=[r2[0],r2[1]&&r2[1].value];}
   if(res&&res[0]!=='none'&&res[1]){
    const val=res[1];
    if(!art.box&&val.box&&val.box.file)art.box=val.box.file;
    if(!art.label&&val.label&&val.label.file)art.label=val.label.file;
    if(res[0]==='exact')hitExact=true;else hitFuzzy=true;
    if(!mediaName)mediaName='media:'+val.display;
   }
  }
 }
 level=hitExact?'exact':(hitFuzzy?'fuzzy':'none');
 return {level:level,art:art,mediaName:mediaName};
}
/* ===== LIB-CORE-END ===== */

const $=function(id){return document.getElementById(id);};
function e(s){return encodeURIComponent(String(s==null?'':s));}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function fmt(n){n=Number(n)||0;if(n<0)n=0;const u=['B','K','M','G','T'];let i=0;while(n>=1024&&i<u.length-1){n/=1024;i++;}
 return (i===0?Math.round(n):(n<10?n.toFixed(2):(n<100?n.toFixed(1):Math.round(n))))+' '+u[i];}
async function jget(u){try{const r=await fetch(u);return await r.json();}catch(err){return {ok:false,error:String(err&&err.message||err)};}}
let _toastT=null;
function toast(msg){const t=$('tst');t.textContent=msg;t.classList.add('on');clearTimeout(_toastT);_toastT=setTimeout(function(){t.classList.remove('on');},4200);}

/* ===== 状态 ===== */
let GAMES=[],CGAMES=[],MEDIA=null,MEDIA_AUTO=false,TARGET=null,SEL={},DIRS={},ROMSTAT={files:0,unknown:0};
let MODE='local',MODE_TOUCHED=false;
let VIEW='list',MANUAL_KEY=null,DLG_RES=null;
try{VIEW=localStorage.getItem('bfm_libview')==='wall'?'wall':'list';}catch(err){}
let COVER_SIZE='auto';
try{const cs=localStorage.getItem('bfm_coversize');if(cs==='square'||cs==='rect')COVER_SIZE=cs;}catch(err){}
let up={running:false,paused:false,canceled:false,actions:[],idx:0,done:0,curHave:0,curFile:'',curDir:'',
        total:0,arm:false,xhr:null,hudAck:0,hudTimer:null,uiTimer:null,hist:[],speed:0,fails:[],okCount:0,lastCur:0,lastTs:0};

/* ===== 扫描本地文件 ===== */
function parsePath(file){return String(file.webkitRelativePath||file.name).replace(/\\/g,'/').split('/').filter(Boolean);}
function scanRomFiles(files){
 const out=[];let unknown=0;
 for(const f of files){
  const segs=parsePath(f);if(!segs.length)continue;
  const fname=segs[segs.length-1],dirs=segs.slice(0,-1);
  const full=dirs.concat([fname]).join('/');const src=full.toLowerCase();
  let skip=false;
  for(const d of dirs){const l=d.toLowerCase();if(l==='media'||l==='images'||l==='videos'||l==='manuals'||l==='downloaded_images'){skip=true;break;}}
  if(skip)continue;
  let sys=null,cut=-1,blocked=false;
  for(let i=dirs.length-1;i>=0;i--){const sid=idForFolder(dirs[i]);if(sid){sys=sid;cut=i;break;}
   if(unsupportedDir(dirs[i])){blocked=true;break;}}
  if(blocked){unknown++;continue;}
  if(sys){
   const exts=sysExts(sys);
   const sp=splitRomName(fname,exts);
   if(sp[1]&&exts.indexOf(sp[1])>=0&&sp[0]){
    const dir=dirs.slice(cut+1).join('/');
    out.push({sys:sys,name:fname,stem:sp[0],ext:sp[1],size:f.size||0,file:f,dir:dir,rel:dir?dir+'/'+fname:fname,src:src,full:full});
   }
   continue;
  }
  /* 目录名不像平台：按扩展名兜底（歧义扩展名 zip/7z 不参与） */
  const sp=splitRomName(fname,ALL_EXTS);
  const guess=sp[1]?EXT_TO_SYSTEM[sp[1]]:null;
  if(guess&&SYSTEMS[guess]&&sp[0]){
   const dir=dirs.slice(1).join('/');
   out.push({sys:guess,name:fname,stem:sp[0],ext:sp[1],size:f.size||0,file:f,dir:dir,rel:dir?dir+'/'+fname:fname,src:src,full:full});
  }else if(sp[1]&&(ALL_EXTS.indexOf(sp[1])>=0||sp[1]==='zip'||sp[1]==='7z')){
   unknown++;
  }
 }
 return {games:out,unknown:unknown};
}
function clearGames(){
 for(const g of GAMES){if(g._url){try{URL.revokeObjectURL(g._url);}catch(err){}g._url=null;}}
 GAMES=[];SEL={};
}
let ROM_PICKS=[];
function romPickFiles(){
 let out=[];
 for(const p of ROM_PICKS)for(const f of p.files)out.push(f);
 return out;
}
function renderRomPicks(){
 const box=$('romDirs');if(!box)return;
 if(!ROM_PICKS.length){box.innerHTML='';return;}
 let h='';
 for(let i=0;i<ROM_PICKS.length;i++){
  const p=ROM_PICKS[i];
  h+='<span class="chip" title="'+esc(p.files.length+' '+L('个文件'))+'">📁 '+esc(p.root)+' <b>'+p.files.length+'</b>'
   +'<button type="button" style="border:0;background:none;padding:0 2px;margin-left:4px;cursor:pointer;color:inherit;font-size:12px" title="'+esc(L('移除这个文件夹'))+'" onclick="removeRomPick('+i+')">✕</button></span>';
 }
 if(ROM_PICKS.length>1)h+='<button type="button" class="chip click" onclick="clearRomPicks()" title="'+esc(L('清空所有已选 ROM 文件夹'))+'">'+L('清空 ROM')+'</button>';
 box.innerHTML=h;
}
async function clearRomPicks(){
 ROM_PICKS=[];
 clearGames();ROMSTAT={files:0,unknown:0};
 if(MEDIA_AUTO){MEDIA=null;MEDIA_AUTO=false;
  $('mediaInfo').textContent=L('未选择素材（天马 media / ES-DE downloaded_media / SaveDeck）');}
 $('romInfo').textContent=L('未选择 ROM 文件夹');
 renderRomPicks();
 buildStatusFilter();buildSysFilter();renderAll();
}
async function removeRomPick(i){
 if(i<0||i>=ROM_PICKS.length)return;
 ROM_PICKS.splice(i,1);
 if(!ROM_PICKS.length){await clearRomPicks();return;}
 await applyRomFiles(romPickFiles());
}
async function addRomFolder(root,files){
 /* 同一文件夹重选替换；选父目录时清掉它已选的子文件夹（反之亦然），避免上下级重复计数 */
 ROM_PICKS=ROM_PICKS.filter(function(p){return p.root!==root&&p.root.indexOf(root+'/')!==0&&root.indexOf(p.root+'/')!==0;});
 ROM_PICKS.push({root:root,files:files});
 await applyRomFiles(romPickFiles());
}
/* 选中的目录下按第一层子文件夹分组，只留含可识别 ROM 的（含直接放在本目录下的 ROM） */
function subfoldersOf(files){
 const rootFiles=[],subs={},order=[];
 for(const f of files){
  const segs=parsePath(f);
  if(segs.length<=2){rootFiles.push(f);continue;}
  const sub=segs[1];
  if(!subs[sub]){subs[sub]=[];order.push(sub);}
  subs[sub].push(f);
 }
 const cands=[];
 if(rootFiles.length){
  const n=scanRomFiles(rootFiles).games.length;
  if(n)cands.push({key:'__root__',name:L('（本文件夹下的 ROM）'),count:n,files:rootFiles});
 }
 for(const sub of order){
  const n=scanRomFiles(subs[sub]).games.length;
  if(n)cands.push({key:sub,name:sub,count:n,files:subs[sub]});
 }
 return cands;
}
function dpBoxes(){return document.querySelectorAll('#dpList input[type=checkbox]');}
function dpSync(){
 const bs=dpBoxes();let n=0;for(let i=0;i<bs.length;i++)if(bs[i].checked)n++;
 const c=$('dpCnt');if(c)c.textContent=L('已选 ')+n+' / '+bs.length;
}
function dpAll(v){const bs=dpBoxes();for(let i=0;i<bs.length;i++)bs[i].checked=!!v;dpSync();}
function dpInvert(){const bs=dpBoxes();for(let i=0;i<bs.length;i++)bs[i].checked=!bs[i].checked;dpSync();}
/* 上级目录里含多个平台的子文件夹时，弹窗一次勾选多个子文件夹；返回 true 表示已接管本次选择 */
async function offerSubfolders(root,files){
 const cands=subfoldersOf(files);
 if(cands.length<2)return false;
 let rows='';
 for(let i=0;i<cands.length;i++){
  const c=cands[i];
  rows+='<label class="dprow"><input type="checkbox" data-i="'+i+'" checked onchange="dpSync()">'
   +'<span class="dpname">📁 '+esc(c.name)+'</span><span class="dpn">'+c.count+L(' 个 ROM')+'</span></label>';
 }
 const body='<div class="hint">'+L('勾选要扫描的子文件夹，确定后只处理选中的：')+'</div>'
  +'<div class="dpquick"><button type="button" class="btn" onclick="dpAll(true)">'+L('全选')+'</button>'
  +'<button type="button" class="btn" onclick="dpAll(false)">'+L('全不选')+'</button>'
  +'<button type="button" class="btn" onclick="dpInvert()">'+L('反选')+'</button>'
  +'<span id="dpCnt" class="hint" style="margin-left:auto">'+L('已选 ')+cands.length+' / '+cands.length+'</span></div>'
  +'<div class="dirpick" id="dpList">'+rows+'</div>';
 const val=await openDialog({title:L('选择要管理的 ROM 子文件夹'),body:body,
  buttons:[{label:L('取消'),val:null},{label:L('确定'),val:'ok',cls:'pri'}]});
 if(val!=='ok')return true;
 const bs=dpBoxes(),picked=[];
 for(let i=0;i<bs.length;i++)if(bs[i].checked)picked.push(cands[+bs[i].getAttribute('data-i')]);
 if(!picked.length){toast(L('没有勾选任何子文件夹'));return true;}
 if(picked.length===cands.length){await addRomFolder(root,files);return true;}
 const got={};
 for(const c of picked){const name=(c.key==='__root__')?root:(root+'/'+c.name);got[name]=c.files;}
 ROM_PICKS=ROM_PICKS.filter(function(p){return p.root!==root&&p.root.indexOf(root+'/')!==0&&root.indexOf(p.root+'/')!==0;});
 for(const name in got)ROM_PICKS.push({root:name,files:got[name]});
 await applyRomFiles(romPickFiles());
 return true;
}
async function onRomPick(inp){
 const files=Array.prototype.slice.call(inp.files||[]);inp.value='';
 if(!files.length)return;
 const root=parsePath(files[0])[0]||L('已选文件夹');
 /* 真实选择框一次只能选一个目录：选到含多个平台子文件夹的上级目录时，弹窗里一次勾选多个子文件夹 */
 if(inp&&inp.tagName==='INPUT'&&await offerSubfolders(root,files))return;
 await addRomFolder(root,files);
}
/* ===== 拖拽多个文件夹（资源管理器里可框选 / Ctrl 多选后一起拖进来） ===== */
let _dropDepth=0;
function initRomDrop(){
 const box=$('pickCard');if(!box)return;
 const has=function(e){const dt=e.dataTransfer;if(!dt)return false;const t=dt.types;
  return !!(t&&Array.prototype.indexOf.call(t,'Files')>=0);};
 box.addEventListener('dragenter',function(e){if(!has(e))return;e.preventDefault();_dropDepth++;box.classList.add('dropon');});
 box.addEventListener('dragover',function(e){if(!has(e))return;e.preventDefault();
  try{e.dataTransfer.dropEffect='copy';}catch(err){}});
 box.addEventListener('dragleave',function(e){if(!has(e))return;_dropDepth=Math.max(0,_dropDepth-1);
  if(!_dropDepth)box.classList.remove('dropon');});
 box.addEventListener('drop',function(e){if(!has(e))return;e.preventDefault();_dropDepth=0;box.classList.remove('dropon');
  onRomDrop(e.dataTransfer);});
}
function entryAsFile(entry){
 return new Promise(function(res){
  try{entry.file(function(f){
   try{Object.defineProperty(f,'webkitRelativePath',{value:String(entry.fullPath||('/'+entry.name)).replace(/^\/+/,'')});}catch(err){}
   res(f);
  },function(){res(null);});}catch(err){res(null);}
 });
}
function readDirBatch(reader){
 return new Promise(function(res){
  try{reader.readEntries(function(list){res(Array.prototype.slice.call(list));},function(){res([]);});}catch(err){res([]);}
 });
}
async function readDropEntry(entry){
 if(!entry)return [];
 if(entry.isFile){const f=await entryAsFile(entry);return f?[f]:[];}
 if(!entry.isDirectory)return [];
 const out=[];let reader=null;
 try{reader=entry.createReader();}catch(err){return out;}
 while(true){
  const batch=await readDirBatch(reader);
  if(!batch.length)break;
  for(const en of batch){const sub=await readDropEntry(en);for(const f of sub)out.push(f);}
 }
 return out;
}
async function onRomDrop(dt){
 const items=dt&&dt.items?Array.prototype.slice.call(dt.items):[];
 const dirs=[];
 for(const it of items){
  if(!it||it.kind!=='file'||!it.webkitGetAsEntry)continue;
  let en=null;try{en=it.webkitGetAsEntry();}catch(err){}
  if(en&&en.isDirectory)dirs.push(en);
 }
 if(!dirs.length){toast(L('请拖入 ROM 文件夹（可在资源管理器里框选 / Ctrl 多选多个文件夹一起拖入）'));return;}
 const got={},names=[];
 for(const en of dirs){
  const files=await readDropEntry(en);
  if(!files.length)continue;
  const name=String(en.name||parsePath(files[0])[0]||'ROM');
  got[name]=files;names.push(name);
 }
 if(!names.length){toast(L('拖入的文件夹里没有文件'));return;}
 ROM_PICKS=ROM_PICKS.filter(function(p){return !Object.prototype.hasOwnProperty.call(got,p.root);});
 for(const name of names)ROM_PICKS.push({root:name,files:got[name]});
 await applyRomFiles(romPickFiles());
}
async function applyRomFiles(files){
 clearGames();
 const res=scanRomFiles(files);ROMSTAT={files:files.length,unknown:res.unknown};
 const groups={};
 for(const g of res.games){const k=g.sys+'\u0000'+g.stem.toLowerCase();(groups[k]=groups[k]||[]).push(g);}
 for(const k in groups){if(groups[k].length>1)for(const g of groups[k])g.conflict=true;}
 GAMES=res.games.map(function(g,i){g.idx=i;g.key=g.sys+'|'+(g.src||g.rel.toLowerCase());g.art={box:null,label:null};
  g.manualBox=null;g.level='none';g.mediaName='';g.esStem=g.name.replace(/\.[^.]+$/,'');return g;});
 if(MEDIA)matchAllMedia();
 compareAll();
 initSelDefault();
 const wasLocal=MODE==='local';
 MODE='local';MODE_TOUCHED=true;if(!wasLocal)$('fst').value='';
 $('romInfo').textContent=fmRomInfo();
 renderRomPicks();
 buildStatusFilter();buildSysFilter();renderAll();
 if(!GAMES.length){toast(L('没识别到 ROM：确认选的是 ROM 所在文件夹'));return;}
 /* 自动寻找 ROM 文件夹内的封面素材（天马 media / ES-DE downloaded_media / SaveDeck）；手动另选的素材优先 */
 let found=null;
 try{found=await buildMediaIndex(files);}catch(err){found=null;}
 const wantsAuto=!MEDIA||MEDIA_AUTO;
 if(found&&found.count&&wantsAuto){
  MEDIA=found;MEDIA_AUTO=true;
  $('mediaInfo').textContent=mediaInfoText(MEDIA)+L('（来自 ROM 文件夹）');
  matchAllMedia();compareAll();initSelDefault();renderAll();
  let matched=0;for(const g of GAMES)if(g.art.box||g.art.label)matched++;
  toast(L('已从 ROM 文件夹找到 ')+MEDIA.count+L(' 张封面素材，匹配到 ')+matched+L(' 个游戏'));
 }else if((!found||!found.count)&&MEDIA_AUTO){
  MEDIA=null;MEDIA_AUTO=false;
  $('mediaInfo').textContent=L('未选择素材（天马 media / ES-DE downloaded_media / SaveDeck）');
  matchAllMedia();compareAll();initSelDefault();renderAll();
 }
}
function fmRomInfo(){
 return (ROM_PICKS.length>1?L('已选 ')+ROM_PICKS.length+L(' 个文件夹 · '):L('已选 '))
  +ROMSTAT.files+L(' 个文件，识别到 ')+GAMES.length+L(' 个 ROM')
  +(ROMSTAT.unknown?(L('，未识别 ')+ROMSTAT.unknown+L(' 个文件')):'');
}
function mediaInfoText(M){
 if(!M||!M.count)return L('没有发现可用的封面图（天马 boxfront / logo、ES-DE covers / marquees 或 SaveDeck savedeck.toml + cover）');
 let s=L('已索引 ')+M.count+L(' 张素材图');
 if(M.saveGames)s+=' · SaveDeck '+M.savePlatforms+L(' 个平台 / ')+M.saveGames+L(' 个游戏');
 if(M.saveSkipped)s+='（'+M.saveSkipped+L(' 个不支持的平台已跳过')+'）';
 return s;
}
async function onMediaPick(inp){
 const files=Array.prototype.slice.call(inp.files||[]);inp.value='';
 if(!files.length)return;
 MEDIA=await buildMediaIndex(files);MEDIA_AUTO=false;
 $('mediaInfo').textContent=mediaInfoText(MEDIA);
 if(GAMES.length){matchAllMedia();compareAll();initSelDefault();renderAll();}
 else if(MODE==='card')toast(L('素材已就绪，点「匹配封面」给掌机缺封面的游戏补图'));
}
function clearMedia(){
 MEDIA=null;MEDIA_AUTO=false;$('mediadir').value='';if($('cmediadir'))$('cmediadir').value='';
 $('mediaInfo').textContent=L('未选择素材（天马 media / ES-DE downloaded_media / SaveDeck）');
 if(GAMES.length){matchAllMedia();compareAll();initSelDefault();renderAll();}
}
/* ===== 掌机已有 ROM：不选本地目录，直接浏览 / 清理卡上 ROM 与封面 ===== */
function activeGames(){return MODE==='card'?CGAMES:GAMES;}
function mediaFilesOf(ts,folder){
 if(!ts)return {};
 const by=ts.mediaByFolder||{};
 if(folder&&by[folder])return by[folder];
 if(Object.keys(by).length&&folder)return {box:{},cart:{},label:{}};
 return ts.mediaFiles||{};
}
function mediaPathOf(ts,folder,slot,low,fn){
 const pb=((ts&&ts.mediaPathByFolder)||{})[folder]||{};
 const rel=((pb[slot]||{})[low])||'';
 if(rel)return rel;
 return 'media/'+slot+'/'+fn;
}
function buildCardGames(){
 CGAMES=[];
 const sys=(TARGET&&TARGET.systems)||{};
 for(const sid in sys){
  const ts=sys[sid],items=ts.items||[];
  for(const it of items){
   const low=String(it.stem||'').toLowerCase();
   const folder=it.folder||ts.folder||sid;
   const mf=mediaFilesOf(ts,folder);
   const box=(mf.box||{})[low]||'',cart=(mf.cart||{})[low]||'',label=(mf.label||{})[low]||'';
   const rel=String(it.rel||''),i=rel.lastIndexOf('/');
   CGAMES.push({sys:sid,folder:folder,stem:it.stem,name:it.name||it.stem,ext:it.ext||'',rel:rel,size:it.size||0,
    dir:i>0?rel.slice(0,i):'',key:'c|'+sid+'|'+folder+'|'+rel,card:true,artStem:low,hasRom:true,
    hasBox:!!box,hasCart:!!cart,hasLabel:!!label,art:{box:null,cart:null,label:null},need:false});
  }
 }
}
function syncModeBtns(){
 const l=$('mLib'),c=$('mCard');if(!l||!c)return;
 l.classList.toggle('pri',MODE!=='card');
 c.classList.toggle('pri',MODE==='card');
 l.textContent=L('本地 ROM 对比')+(GAMES.length?' ('+GAMES.length+')':'');
 c.textContent=L('掌机已有 ROM')+(TARGET?' ('+CGAMES.length+')':'');
 if($('goBtn'))$('goBtn').style.display=MODE==='card'?'none':'';
 if($('matchBtn'))$('matchBtn').style.display=MODE==='card'?'':'none';
 const db=$('delBtn');
 if(db){
  if(MODE==='card'){db.textContent=L('🗑 删除所选');db.onclick=openDelete;}
  else{db.textContent=L('🗑 清除 ROM 传输列表');db.onclick=clearRomListBtn;}
 }
}
function clearRomListBtn(){
 if(up.running)return;
 if(!GAMES.length&&!ROM_PICKS.length)return;
 openDialog({title:L('清除 ROM 传输列表'),
  body:'<div style="line-height:1.65">'+esc(L('会清空已选的 ROM 文件夹和本地 ROM 列表（不会删除电脑上的文件）。'))+'</div>',
  buttons:[{label:L('取消'),val:null},{label:L('清除'),cls:'pri',val:'clear'}]
 }).then(function(v){if(v==='clear')clearRomPicks();});
}
function buildStatusFilter(){
 const sel=$('fst');if(!sel)return;const cur=sel.value;
 const opts=MODE==='card'
  ?[['',L('全部')],['hascover',L('有封面')],['nocover',L('缺封面')]]
  :[['',L('全部')],['need',L('待传输')],['rom',L('缺 ROM')],['box',L('缺封面')],['done',L('已完整')],['nomatch',L('未匹配封面')]];
 let h='',ok=false;
 for(const o of opts){h+='<option value="'+o[0]+'">'+esc(o[1])+'</option>';if(o[0]===cur)ok=true;}
 sel.innerHTML=h;sel.value=ok?cur:'';
}
function setMode(m){
 m=m==='card'?'card':'local';
 MODE_TOUCHED=true;
 if(MODE===m){syncModeBtns();return;}
 MODE=m;SEL={};$('fst').value='';
 syncModeBtns();buildStatusFilter();buildSysFilter();renderAll();
}
function setCardFilter(v){
 const sel=$('fst');if(!sel||MODE!=='card')return;
 if(v&&sel.value===v)v='';
 sel.value=v;renderSummary();renderList();
}
function setLocalFilter(v){
 const sel=$('fst');if(!sel||MODE==='card')return;
 if(v&&sel.value===v)v='';
 sel.value=v||'';renderSummary();renderList();renderSelInfo();
}
function onStatusChange(){renderSummary();renderList();}
function matchAllMedia(){
 for(const g of GAMES){const m=matchMedia(g,MEDIA);g.level=m.level;g.art=m.art;g.mediaName=m.mediaName;
  if(g.manualBox)g.art.box=g.manualBox;}
}
/* ===== 掌机已有 ROM：用第 1 段的本地素材匹配缺的封面并只上传封面 ===== */
function cardFolderOf(g){if(g&&g.folder)return g.folder;const ts=targetSys(g&&g.sys);return (ts&&ts.folder)||g.sys;}
function buildCardCoverActions(games){
 const out=[],seen={};
 function add(a){const k=a.dir+'|'+String(a.name).toLowerCase();if(seen[k])return;seen[k]=1;out.push(a);}
 for(const g of games){
  const base='roms/'+cardFolderOf(g);
  if(g.needBox&&g.art&&g.art.box)add({kind:'box',game:g,file:g.art.box,size:g.art.box.size||0,dir:base+'/media/box',name:artTargetName(g,g.art.box),webp:/\.webp$/i.test(g.art.box.name||'')});
  if(g.needLabel&&g.art&&g.art.label)add({kind:'label',game:g,file:g.art.label,size:g.art.label.size||0,dir:base+'/media/label',name:artTargetName(g,g.art.label),webp:/\.webp$/i.test(g.art.label.name||'')});
 }
 return out;
}
let CARD_MEDIA_RES=null;
function pickCardMediaFolder(){
 return new Promise(function(res){
  CARD_MEDIA_RES=res;
  const inp=$('cmediadir');
  if(!inp){CARD_MEDIA_RES=null;res(false);return;}
  inp.value='';inp.click();
 });
}
async function onCardMediaPick(inp){
 const files=Array.prototype.slice.call(inp.files||[]);inp.value='';
 const res=CARD_MEDIA_RES;CARD_MEDIA_RES=null;
 if(!files.length){if(res)res(false);return;}
 let M=null;try{M=await buildMediaIndex(files);}catch(err){M=null;}
 if(!M||!M.count){
  $('mediaInfo').textContent=mediaInfoText(M);
  toast(L('这个文件夹里没找到可用的封面素材（天马 media / ES-DE downloaded_media / SaveDeck）'));
  if(res)res(false);return;
 }
 MEDIA=M;MEDIA_AUTO=false;
 $('mediaInfo').textContent=mediaInfoText(M);
 if(GAMES.length){matchAllMedia();compareAll();initSelDefault();}
 renderAll();
 if(res)res(true);
}
async function matchCardCovers(){
 if(MODE!=='card')return;
 if(up.running)return;
 if(!TARGET){toast(L('还没读到掌机现状，稍等一下'));return;}
 if(!MEDIA){
  toast(L('请选择本地封面素材文件夹（天马 media / ES-DE downloaded_media / SaveDeck）'));
  const ok=await pickCardMediaFolder();
  if(!ok)return;
 }
 const games=CGAMES;
 let matched=0;
 for(const g of games){
  g.needBox=false;g.needLabel=false;g.art={box:null,label:null};g.artLevel='none';g.artMediaName='';
  if(g.hasBox&&g.hasLabel)continue;
  const tmp={sys:g.sys,stem:g.stem,name:g.name,dir:'',artStem:g.artStem,esStem:String(g.stem)};
  const m=matchMedia(tmp,MEDIA);
  g.art={box:m.art.box,label:m.art.label};g.artLevel=m.level;g.artMediaName=m.mediaName;
  g.needBox=!!m.art.box&&!g.hasBox;g.needLabel=!!m.art.label&&!g.hasLabel;
  if(g.needBox||g.needLabel)matched++;
 }
 const actions=buildCardCoverActions(games);
 if(!actions.length){
  renderAll();
  toast(matched?L('匹配到的封面掌机上已经有了'):L('没有匹配到可用的封面图'));
  return;
 }
 const ans=await openDialog({title:L('匹配封面'),
  body:'<div>'+esc(L('已为 ')+matched+L(' 个游戏匹配到 ')+actions.length+L(' 张封面图。'))+'</div>'
   +'<div class="hint">'+esc(L('只上传封面 / 字标，不改动 ROM；已有封面的项目会跳过。'))+'</div>',
  buttons:[{label:L('取消'),val:null},{label:L('上传封面')+' ('+actions.length+')',cls:'pri',val:'ok'}]});
 if(ans!=='ok'){
  for(const g of games){g.needBox=false;g.needLabel=false;g.art={box:null,label:null};g.artLevel='none';g.artMediaName='';}
  renderAll();return;
 }
 await runQueue(actions,false);
}

/* ===== 掌机现状对比 ===== */
function targetSys(sys){return (TARGET&&TARGET.systems&&TARGET.systems[sys])||null;}
function compareAll(){
 for(const g of GAMES){
  const ts=targetSys(g.sys);
  const roms=(ts&&ts.roms)||{},media=(ts&&ts.media)||{};
  const low=g.stem.toLowerCase();
  g.hasRom=Object.prototype.hasOwnProperty.call(roms,low);
  let artStem=low;
  if(g.hasRom){const rel=roms[low]||'';const base=String(rel).split('/').pop()||'';const sp=splitRomName(base,sysExts(g.sys));
   artStem=(sp[0]||base).toLowerCase();}
  g.artStem=artStem;
  g.hasBox=(media.box||[]).indexOf(artStem)>=0;
  g.hasLabel=(media.label||[]).indexOf(artStem)>=0;
  g.needRom=!g.hasRom;
  g.needBox=!!g.art.box&&!g.hasBox;
  g.needLabel=!!g.art.label&&!g.hasLabel;
  g.need=g.needRom||g.needBox||g.needLabel;
  if(!g.need)delete SEL[g.key];
 }
}
function initSelDefault(){
 SEL={};
 for(const g of GAMES)if(g.need&&!g.conflict)SEL[g.key]=1;
}
function updateTargetInfo(){
 if(!TARGET){$('tgtInfo').textContent='';return;}
 let n=0;for(const k in GAMES){}
 const sys=TARGET.systems||{};let romCnt=0,artCnt=0;
 for(const s in sys){const t=sys[s];romCnt+=Object.keys(t.roms||{}).length;
  for(const sl of P.mediaSlots){artCnt+=((t.media||{})[sl]||[]).length;}}
 let s=L('掌机已有 ')+romCnt+L(' 个 ROM、')+artCnt+L(' 张图');
 if(TARGET.free!=null)s+=L(' · 可用 ')+fmt(TARGET.free);
 $('tgtInfo').textContent=s;
}
/* ===== 自动刮削：① 卡1/卡2 天马·ES 素材匹配 → ② 在线刮削（仅封面） ===== */
let AS_POLL=null,AS_RUN=false,AS_PREV=false,AS_ST=null;
function jpost(u,body){return fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})}).then(function(r){return r.json();});}
function asRender(st){
 const panel=$('asPanel'),bar=$('asBar'),txt=$('asTxt'),log=$('asLog'),btn=$('asBtn');
 if(!panel)return;
 const job=(st&&st.job)||{},running=!!job.running;
 if(!job.phase&&!running){
  panel.style.display='none';
  if(btn){btn.disabled=!!up.running;btn.textContent=L('⚡ 自动刮削');}
  return;
 }
 panel.style.display='';
 if(btn){btn.disabled=running||!!up.running;btn.textContent=running?L('⏳ 刮削中…'):L('⚡ 自动刮削');}
 const sb=$('asStop');if(sb){const stopping=!!(st&&st.stopping);sb.disabled=stopping;sb.textContent=stopping?L('停止中…'):L('⏹ 停止刮削');}
 const pct=job.total>0?Math.min(100,Math.round(job.done*100/job.total)):0;
 bar.style.width=((job.phase==='done'&&!running)?100:pct)+'%';
 let line=(running?L('进行中'):L('已结束'))+'：'+(job.phaseText||job.phase||'');
 if(job.total)line+='  '+job.done+'/'+job.total;
 if(job.msg)line+=' · '+job.msg;
 if(job.error)line+=' · '+job.error;
 txt.textContent=line;
 const logs=(job.log||[]).slice(-30);
 log.textContent=logs.join('\n');
 log.style.display=logs.length?'block':'none';
}
function asSummary(job){
 const r=(job&&job.result)||{},parts=[];
 if(r.local)parts.push(L('本地天马/ES ')+(r.local.written||0)+L(' 张'));
 if(r.online)parts.push(L('服务器 ')+((r.online.box||0)+(r.online.cart||0))+L(' 张'));
 if(r.device&&r.device.ran)parts.push(L('在线刮削已执行'));
 return parts.length?('：'+parts.join('，')):'';
}
function asPoll(silent){
 return jget('/api/media/state?root='+e(R)).then(function(st){
  if(!st||st.ok===false){if(!silent)toast((st&&st.error)||L('读取刮削状态失败'));return;}
  AS_ST=st;
  const job=st.job||{},running=!!job.running;
  asRender(st);
  if(running){
   AS_RUN=true;AS_PREV=true;
   if(!AS_POLL)AS_POLL=setTimeout(function(){AS_POLL=null;asPoll(true);},1200);
  }else{
   AS_RUN=false;
   if(AS_PREV){
    AS_PREV=false;
    if(job.phase==='error')toast(L('自动刮削出错：')+(job.error||''));
    else if(job.phase==='stopped')toast(L('自动刮削已停止'));
    else toast(L('自动刮削完成')+asSummary(job));
    refreshTarget(true);
   }
  }
 }).catch(function(err){if(!silent)toast(L('读取刮削状态失败：')+((err&&err.message)||err));});
}
function stopAutoScrape(){
 jpost('/api/media/stop?root='+e(R),{}).then(function(r){
  if(!r||!r.ok){toast((r&&r.error)||L('停止失败'));return;}
  toast(r.stopping?L('正在停止…'):(r.msg||L('当前没有运行中的任务')));
  asPoll(true);
 }).catch(function(err){toast(L('停止失败：')+((err&&err.message)||err));});
}
/* ===== 自动刮削二次菜单：选平台 / 游戏 / 阶段 / 类型 ===== */
let ASD=null;
function asDlgSys(id){
 if(!ASD)return;
 ASD.systems[id]=!ASD.systems[id];
 asDlgRender();
}
function asDlgSetStage(k,v){if(ASD)ASD.stages[k]=!!v;}
function asDlgSetSlot(k,v){if(ASD)ASD.slots[k]=!!v;}
function asDlgSearch(v){if(!ASD)return;ASD.q=(v||'').trim().toLowerCase();asDlgRenderGames();}
function asDlgAll(v){
 if(!ASD)return;
 const q=ASD.q;
 (ASD.data.games||[]).forEach(function(g){
  if(!ASD.systems[g.sys])return;
  if(q&&(g.stem+' '+g.name+' '+g.folder).toLowerCase().indexOf(q)<0)return;
  ASD.games[g.key]=v;
 });
 asDlgRenderGames();
}
function asDlgSelInSys(){
 const out=[],all=[];
 if(!ASD)return {sel:out,all:all};
 (ASD.data.games||[]).forEach(function(g){
  if(!ASD.systems[g.sys])return;
  all.push(g);
  if(ASD.games[g.key])out.push(g);
 });
 return {sel:out,all:all};
}
function asDlgCnt(){
 const el=$('asdCnt');if(!el||!ASD)return;
 const r=asDlgSelInSys();
 el.textContent=L('已选 ')+r.sel.length+L(' / 当前平台 ')+r.all.length+L(' / 总计 ')+(ASD.data.games||[]).length;
}
function asDlgRenderGames(){
 const box=$('asdGames');if(!box||!ASD){asDlgCnt();return;}
 const q=ASD.q,arr=[];
 (ASD.data.games||[]).forEach(function(g){
  if(!ASD.systems[g.sys])return;
  if(q&&(g.stem+' '+g.name+' '+g.folder).toLowerCase().indexOf(q)<0)return;
  arr.push(g);
 });
 const max=300,shown=arr.slice(0,max);
 let h='';
 if(!arr.length)h='<div class="hint" style="padding:6px">'+L('当前平台/搜索下没有游戏')+'</div>';
 for(const g of shown){
  const tags=[];
  if(!g.has.box)tags.push(L('缺封面'));
  h+='<label class="asd-item"><input type="checkbox" data-gk="'+esc(g.key)+'"'+(ASD.games[g.key]?' checked':'')+'>'
   +'<span>'+esc(g.name)+'</span><span class="hint" style="flex:none">'+esc((g.sys||'').toUpperCase())+'/'+esc(g.folder)+(tags.length?' · '+tags.join(' '):'')+'</span></label>';
 }
 if(arr.length>max)h+='<div class="hint" style="padding:4px">'+L('仅列出前 ')+max+L(' 个（共 ')+arr.length+L(' 个），可用搜索缩小范围；全选/清空作用于当前平台+搜索的全部结果')+'</div>';
 box.innerHTML=h;
 asDlgCnt();
}
function asDlgOptsHtml(){
 function ck(k,label,checked,dis,tip,fn){
  return '<label'+(dis?' class="dis" title="'+esc(tip||'')+'"':'')+'><input type="checkbox" '+(checked?'checked ':'')+(dis?'disabled ':'')+'onchange="'+fn+'(\''+k+'\',this.checked)">'+esc(label)+'</label>';
 }
 let h='<div class="asd-t">'+L('刮削阶段')+'</div><div class="asd-opt">';
 h+=ck('local',L('① 本地素材匹配（卡1/卡2 天马 · ES · Imgs）'),ASD.stages.local,false,'按卡上素材匹配封面','asDlgSetStage');
 h+=ck('device',L('② 在线刮削'),ASD.stages.device,!ASD.devAvail,L('掌机没有 /usr/bin/banana-scrape'),'asDlgSetStage');
 h+='</div>';
 h+='<div class="asd-t">'+L('刮削类型')+'</div><div class="asd-opt">';
 h+=ck('box',L('封面（box）'),ASD.slots.box,false,'本地/掌机/服务器都可补','asDlgSetSlot');
 h+='</div>';
 let note='';
 if(!ASD.devAvail)note+=(note?' ':'')+L('在线刮削不可用，已自动跳过。');
 if(ASD.stages.device)note+=(note?' ':'')+L('提示：在线刮削只能整卡运行，选部分平台/游戏时只保留所选范围的封面。');
 if(note)h+='<div class="hint" style="margin-top:6px">'+esc(note)+'</div>';
 return h;
}
function asDlgRender(){
 const body=$('asdBody');if(!body||!ASD)return;
 const d=ASD.data;
 let h='<div class="asd-t">'+L('平台（可多选）')+'</div><div class="asd-chips">';
 for(const s of (d.systems||[])){
  h+='<span class="asd-chip'+(ASD.systems[s.id]?' on':'')+'" onclick="asDlgSys(\''+s.id+'\')">'+(ASD.systems[s.id]?'☑':'☐')+' '+esc((s.label||s.id).toUpperCase())+' <b>'+s.count+'</b></span>';
 }
 h+='</div>';
 h+='<div class="asd-t">'+L('游戏')+' <span class="hint" id="asdCnt"></span></div>';
 h+='<div class="row" style="gap:6px;margin-bottom:4px"><input id="asdQ" type="search" placeholder="'+esc(L('搜索游戏名（当前平台内）'))+'" oninput="asDlgSearch(this.value)" value="'+esc(ASD.q)+'" style="flex:1;min-width:120px">'
  +'<button type="button" class="btn sm" onclick="asDlgAll(true)">'+L('全选当前')+'</button>'
  +'<button type="button" class="btn sm" onclick="asDlgAll(false)">'+L('清空当前')+'</button></div>';
 h+='<div class="asd-games" id="asdGames"></div>';
 h+=asDlgOptsHtml();
 body.innerHTML=h;
 asDlgRenderGames();
}
function asDlgPayload(){
 const d=ASD.data,sys=[];
 for(const s of (d.systems||[]))if(ASD.systems[s.id])sys.push(s.id);
 if(!sys.length){toast(L('至少选择一个平台'));return null;}
 const r=asDlgSelInSys();
 if(!r.sel.length){toast(L('至少选择一个游戏'));return null;}
 const stages=[],slots=[];
 ['local','device'].forEach(function(k){if(ASD.stages[k])stages.push(k)});
 if(!stages.length){toast(L('至少选择一个刮削阶段'));return null;}
 ['box'].forEach(function(k){if(ASD.slots[k])slots.push(k)});
 if(!slots.length){toast(L('至少选择一个刮削类型'));return null;}
 return {systems:sys,games:(r.sel.length===r.all.length)?[]:r.sel.map(function(g){return g.key}),stages:stages,slots:slots};
}
function openAutoScrapeDlg(){
 if(up.running){toast(L('正在传输中，等传输结束再刮削'));return;}
 if(AS_RUN){toast(L('自动刮削正在进行中…'));return;}
 if(!TARGET){toast(L('还没读到掌机现状，稍等一下'));return;}
 jget('/api/media/games?root='+e(R)).then(function(d){
  if(!d||!d.ok){toast((d&&d.error)||L('读取 ROM 列表失败'));return;}
  const devAvail=!!(d.device&&d.device.available);
  ASD={data:d,systems:{},games:{},q:'',stages:{local:true,device:devAvail},
       slots:{box:true},devAvail:devAvail};
  for(const s of (d.systems||[]))ASD.systems[s.id]=true;
  for(const g of (d.games||[]))ASD.games[g.key]=true;
  const db=$('dlgBody');
  if(db&&!db._asdBound){db._asdBound=1;db.addEventListener('change',function(ev){
   const t=ev.target;if(t&&t.dataset&&t.dataset.gk&&ASD){ASD.games[t.dataset.gk]=t.checked;asDlgCnt();}
  });}
  openDialog({title:L('自动刮削 · 选择平台 / 游戏 / 类型'),body:'<div id="asdBody"></div>',buttons:[
   {label:L('取消'),val:null},{label:L('开始刮削'),cls:'pri',val:'go'}
  ]}).then(function(ans){
   if(ans!=='go'){ASD=null;return;}
   const payload=asDlgPayload();
   if(!payload){return;}
   ASD=null;
   jpost('/api/media/scrape?root='+e(R),payload).then(function(r){
    if(!r||!r.ok){toast((r&&r.error)||L('启动失败'));return;}
    toast(L('自动刮削已开始：')+(r.roms||0)+L(' 个 ROM'));
    AS_RUN=true;AS_PREV=true;asPoll(true);
   }).catch(function(err){toast(L('启动失败：')+((err&&err.message)||err));});
  });
  asDlgRender();
 }).catch(function(err){toast(L('读取 ROM 列表失败：')+((err&&err.message)||err));});
}
function startAutoScrape(){openAutoScrapeDlg();}
async function refreshTarget(silent){
 try{
  const j=await jget('/api/library/target?root='+e(R));
  if(!j||!j.ok)throw new Error((j&&j.error)||'target');
  TARGET=j;buildCardGames();updateTargetInfo();
  if(!MODE_TOUCHED&&!GAMES.length&&CGAMES.length){MODE='card';$('fst').value='';buildStatusFilter();}
  compareAll();initSelDefault();buildSysFilter();renderAll();
 }catch(err){
  if(!silent)toast(L('读取掌机现状失败：')+((err&&err.message)||err));
  else $('tgtInfo').textContent=L('读取掌机现状失败（')+((err&&err.message)||err)+'）';
 }
}

/* ===== 列表渲染 ===== */
function planBytes(g){return (g.needRom?g.size:0)+(g.needBox?g.art.box.size:0)+(g.needLabel?g.art.label.size:0);}
function thumbUrl(g){
 if(g.card){
  if(!g._cardThumb){
   const ts=targetSys(g.sys),mf=mediaFilesOf(ts,g.folder),low=g.artStem||g.stem.toLowerCase();
   let p='';
   for(const slot of ['box','label']){const fn=((mf[slot]||{})[low]);if(fn){p='roms/'+(g.folder||ts.folder)+'/'+mediaPathOf(ts,g.folder||ts.folder,slot,low,fn);break;}}
   g._cardThumb=p?('/api/library/thumb?root='+e(R)+'&p='+e(p)):'';
  }
  return g._cardThumb;
 }
 const f=g.art.box||g.art.label;if(!f)return '';
 if(!g._url){try{g._url=URL.createObjectURL(f);}catch(err){g._url='';}}
 return g._url;
}
function renderSysChips(){
 const box=$('sysChips');if(!box)return;
 const sel=$('fsys'),cur=(sel&&sel.value)||'';
 const counts={};let total=0;
 for(const g of activeGames()){counts[g.sys]=(counts[g.sys]||0)+1;total++;}
 if(!total){box.innerHTML='';box.style.display='none';return;}
 box.style.display='';
 let h='<button type="button" class="chip click'+(cur===''?' cursel':'')+'" data-sys="" onclick="setSysFilter(this.getAttribute(\'data-sys\'))" title="'+esc(L('显示全部平台'))+'">'+L('全部平台 ')+'<b>'+total+'</b></button>';
 const ids=Object.keys(counts).sort(function(a,b){return (counts[b]-counts[a])||String(a).localeCompare(String(b));});
 for(const sid of ids){
  const nm=SYSTEMS[sid]?SYSTEMS[sid].name:sid;
  h+='<button type="button" class="chip click'+(cur===sid?' cursel':'')+'" data-sys="'+esc(sid)+'" onclick="setSysFilter(this.getAttribute(\'data-sys\'))" title="'+esc(nm)+'">'+esc(nm)+' <b>'+counts[sid]+'</b></button>';
 }
 box.innerHTML=h;
}
function setSysFilter(sid){
 const sel=$('fsys');if(!sel)return;
 sel.value=sid||'';
 renderSysChips();renderSummary();renderList();renderSelInfo();
}
function buildSysFilter(){
 const sel=$('fsys'),cur=sel.value,counts={};
 for(const g of activeGames())counts[g.sys]=(counts[g.sys]||0)+1;
 sel.innerHTML='<option value="">'+esc(L('全部平台'))+'</option>';
 for(const sid in counts){
  const o=document.createElement('option');o.value=sid;
  o.textContent=(SYSTEMS[sid]?SYSTEMS[sid].name:sid)+' ('+counts[sid]+')';sel.appendChild(o);
 }
 sel.value=(cur&&counts[cur])?cur:'';
 renderSysChips();
}
function renderSummary(){
 if(MODE==='card'){
  let has=0;for(const g of CGAMES)if(g.hasBox||g.hasLabel)has++;
  const miss=CGAMES.length-has;
  const st=$('fst')?$('fst').value:'';
  let h='';
  h+='<button type="button" class="chip click'+(st===''?' cursel':'')+'" onclick="setCardFilter(\'\')" title="'+esc(L('显示全部 ROM'))+'">'+L('共 ')+'<b>'+CGAMES.length+'</b>'+L(' 个 ROM')+'</button>';
  h+='<button type="button" class="chip ok click'+(st==='hascover'?' cursel':'')+'" onclick="setCardFilter(\'hascover\')" title="'+esc(L('只看有封面的 ROM'))+'">'+L('有封面 ')+'<b>'+has+'</b></button>';
  h+='<button type="button" class="chip'+(miss?' warn':'')+' click'+(st==='nocover'?' cursel':'')+'" onclick="setCardFilter(\'nocover\')" title="'+esc(L('只看缺封面的 ROM'))+'">'+L('缺封面 ')+'<b>'+miss+'</b></button>';
  $('summary').innerHTML=h;
  renderSelInfo();return;
 }
 const c={total:GAMES.length,need:0,rom:0,box:0,done:0,nomatch:0,conflict:0};
 for(const g of GAMES){
  if(g.need)c.need++;if(g.needRom)c.rom++;if(g.needBox||g.needLabel)c.box++;
  if(!g.need)c.done++;if(!g.art.box&&!g.art.label)c.nomatch++;if(g.conflict)c.conflict++;
 }
 const st=$('fst')?$('fst').value:'';
 let h='';
 h+='<button type="button" class="chip click'+(st===''?' cursel':'')+'" onclick="setLocalFilter(\'\')" title="'+esc(L('显示全部游戏'))+'">'+L('共 ')+'<b>'+c.total+'</b>'+L(' 个游戏')+'</button>';
 h+='<button type="button" class="chip bad click'+(st==='rom'?' cursel':'')+'" onclick="setLocalFilter(\'rom\')" title="'+esc(L('只看缺 ROM 的游戏'))+'">'+L('缺 ROM ')+'<b>'+c.rom+'</b></button>';
 h+='<button type="button" class="chip click'+(st==='box'?' cursel':'')+'" onclick="setLocalFilter(\'box\')" title="'+esc(L('只看缺封面的游戏'))+'">'+L('缺封面 ')+'<b>'+c.box+'</b></button>';
 h+='<button type="button" class="chip ok click'+(st==='done'?' cursel':'')+'" onclick="setLocalFilter(\'done\')" title="'+esc(L('只看已完整的游戏'))+'">'+L('已完整 ')+'<b>'+c.done+'</b></button>';
 if(c.nomatch)h+='<button type="button" class="chip click'+(st==='nomatch'?' cursel':'')+'" onclick="setLocalFilter(\'nomatch\')" title="'+esc(L('只看未匹配封面的游戏'))+'">'+L('未匹配封面 ')+'<b>'+c.nomatch+'</b></button>';
 if(c.conflict)h+='<span class="chip warn" style="cursor:pointer" onclick="showConflicts()" title="'+esc(L('点击查看冲突详情'))+'">'+L('同名冲突 ')+'<b>'+c.conflict+'</b></span>';
 $('summary').innerHTML=h;
 renderSelInfo();
}
function selDeletableCount(){
 let n=0;
 for(const g of activeGames())if(SEL[g.key]&&(g.hasRom||g.hasBox||g.hasLabel))n++;
 return n;
}
function renderSelInfo(){
 let n=0,bytes=0;
 for(const g of activeGames())if(SEL[g.key]){n++;if(MODE!=='card')bytes+=planBytes(g);}
 $('selInfo').textContent=n?(MODE==='card'?(L('已选 ')+n+L(' 项')):(L('已选 ')+n+L(' 项 · 待传 ')+fmt(bytes))):L('未勾选');
 $('goBtn').disabled=!n||up.running||!TARGET;
 if($('matchBtn'))$('matchBtn').disabled=!!up.running||!TARGET;
 if($('delBtn')){
  if(MODE==='card')$('delBtn').disabled=!selDeletableCount()||up.running||!TARGET;
  else $('delBtn').disabled=up.running||(!GAMES.length&&!ROM_PICKS.length);
 }
}
function visibleGames(){
 const q=($('q').value||'').trim().toLowerCase(),fs=$('fsys').value,st=$('fst').value;
 return activeGames().filter(function(g){
  if(fs&&g.sys!==fs)return false;
  if(q&&g.stem.toLowerCase().indexOf(q)<0&&String(g.name||'').toLowerCase().indexOf(q)<0)return false;
  if(g.card){
   if(st==='hascover')return g.hasBox||g.hasLabel;
   if(st==='nocover')return !g.hasBox&&!g.hasLabel;
   return true;
  }
  if(st==='need')return g.need;
  if(st==='rom')return g.needRom;
  if(st==='box')return g.needBox||g.needLabel;
  if(st==='done')return !g.need;
  if(st==='nomatch')return !g.art.box&&!g.art.label;
  return true;
 });
}
function rowTags(g){
 if(g.card){
  let t=['<span class="tg ok">✓ ROM</span>'];
  if(g.hasBox)t.push('<span class="tg ok">✓ '+L('封面')+'</span>');
  if(g.hasCart)t.push('<span class="tg ok">✓ '+L('实体卡带')+'</span>');
  if(g.hasLabel)t.push('<span class="tg ok">✓ '+L('卡带标签')+'</span>');
  if(!g.hasBox&&!g.hasLabel&&!g.hasCart)t.push('<span class="tg mute">'+L('无封面')+'</span>');
  return t.join('');
 }
 let t=[];
 if(g.conflict)t.push('<span class="tg warn">⚠ '+L('同名冲突')+'</span>');
 t.push(g.hasRom?'<span class="tg ok">✓ ROM</span>':'<span class="tg bad">'+L('缺 ROM')+'</span>');
 if(g.art.box)t.push(g.hasBox?'<span class="tg ok">✓ '+L('封面')+'</span>':'<span class="tg need">+ '+L('封面')+'</span>');
 else t.push('<span class="tg mute">'+L('无封面')+'</span>');
 if(g.art.label)t.push(g.hasLabel?'<span class="tg ok">✓ '+L('字标')+'</span>':'<span class="tg need">+ '+L('字标')+'</span>');
 if(g.manualBox)t.push('<span class="tg fuzzy">🖼 '+L('手动封面')+'</span>');
 if(g.level==='fuzzy')t.push('<span class="tg fuzzy">≈ '+L('模糊匹配')+'</span>');
 return t.join('');
}
function gameMeta(g){
 if(g.card)return fmt(g.size)+(g.ext?' · .'+esc(g.ext):'')+(g.dir?' · '+esc(g.dir):'');
 return fmt(g.size)+(g.dir?' · '+esc(g.dir):'');
}
function gameRowHtml(g){
 const on=!!SEL[g.key],url=thumbUrl(g),k=esc(g.key);
 const mbtn='<button class="ract" title="'+esc(L('手动封面（PNG/JPG/WebP）'))+'" onclick="event.stopPropagation();pickManualFrom(this)">🖼</button>';
 const cbtn=g.manualBox?'<button class="ract" title="'+esc(L('取消手动封面'))+'" onclick="event.stopPropagation();clearManualFrom(this)">✕</button>':'';
 return '<div class="g'+(on?' on':'')+'" data-k="'+k+'" onclick="rowToggle(this,event)">'
  +'<input type="checkbox"'+(on?' checked':'')+'>'
  +'<div class="thumb">'+(url?'<img loading="lazy" src="'+esc(url)+'" alt="">':'🎮')+'</div>'
  +'<div class="gmain"><div class="gname">'+esc(g.stem)+' <span class="sys">'+esc(g.sys)+'</span>'
  +'<span class="gsize">'+gameMeta(g)+'</span></div>'
  +'<div class="gsub">'+rowTags(g)+'</div></div>'
  +'<div class="racts">'+(g.card?'':mbtn+cbtn)+'</div></div>';
}
function gameCardHtml(g){
 const on=!!SEL[g.key],url=thumbUrl(g),k=esc(g.key);
 const mbtn='<button class="ract" title="'+esc(L('手动封面（PNG/JPG/WebP）'))+'" onclick="event.stopPropagation();pickManualFrom(this)">🖼</button>';
 const cbtn=g.manualBox?'<button class="ract" title="'+esc(L('取消手动封面'))+'" onclick="event.stopPropagation();clearManualFrom(this)">✕</button>':'';
 return '<div class="wcard'+(on?' on':'')+'" data-k="'+k+'" onclick="rowToggle(this,event)">'
  +'<input type="checkbox"'+(on?' checked':'')+'>'
  +'<div class="wacts">'+(g.card?'':mbtn+cbtn)+'</div>'
  +'<div class="wcover'+(url?'':' noimg')+'">'+(url?'<img loading="lazy" src="'+esc(url)+'" alt="">':'🎮')+'</div>'
  +'<div class="wbody"><div class="wname">'+esc(g.stem)+' <span class="sys">'+esc(g.sys)+'</span></div>'
  +'<div class="wtags">'+rowTags(g)+'</div></div></div>';
}
function renderList(){
 const boxEl=$('list'),list=activeGames();
 if(!list.length){
  boxEl.className='';
  const em=MODE==='card'?L('这张卡上没有扫描到 ROM（roms/<平台> 为空）。'):L('还没有识别到 ROM。选一个本地 ROM 文件夹开始。');
  boxEl.innerHTML='<div class="hint" style="padding:26px 8px;text-align:center">'+esc(em)+'</div>';
  $('more').textContent='';renderSelInfo();return;
 }
 const vis=visibleGames();
 if(!vis.length){
  boxEl.className='';
  boxEl.innerHTML='<div class="hint" style="padding:22px 8px;text-align:center">'+esc(L('当前筛选下没有游戏'))+'</div>';
  $('more').textContent='';renderSelInfo();return;
 }
 const shown=vis.slice(0,SHOW_MAX);
 let h='';
 if(VIEW==='wall'){
  h='<div class="wallgrid szc-'+COVER_SIZE+'">'+shown.map(gameCardHtml).join('')+'</div>';
  boxEl.className='wall';
 }else{
  h='<div class="glist">'+shown.map(gameRowHtml).join('')+'</div>';
  boxEl.className='';
 }
 boxEl.innerHTML=h;
 $('more').textContent=vis.length>SHOW_MAX?(L('还有 ')+(vis.length-SHOW_MAX)+L(' 个未显示，用搜索 / 筛选缩小范围')):'';
 renderSelInfo();
}
function renderAll(){syncModeBtns();renderSummary();renderSysChips();renderList();renderSelInfo();}
function rowToggle(row,ev){
 const cb=row.querySelector('input[type=checkbox]');if(!cb)return;
 if(ev.target!==cb)cb.checked=!cb.checked;
 const k=row.getAttribute('data-k');
 if(cb.checked)SEL[k]=1;else delete SEL[k];
 row.classList.toggle('on',cb.checked);
 renderSummary();
}
function selFiltered(on){
 const vis=visibleGames();
 for(const g of vis){if(on)SEL[g.key]=1;else delete SEL[g.key];}
 renderAll();
}
function invertSel(){
 for(const g of visibleGames()){if(SEL[g.key])delete SEL[g.key];else SEL[g.key]=1;}
 renderAll();
}
function setView(v){
 VIEW=v==='wall'?'wall':'list';
 try{localStorage.setItem('bfm_libview',VIEW);}catch(err){}
 syncViewBtns();renderList();
}
function setCoverSize(v){
 COVER_SIZE=(v==='square'||v==='rect')?v:'auto';
 try{localStorage.setItem('bfm_coversize',COVER_SIZE);}catch(err){}
 syncCoverSize();renderList();
}
function syncCoverSize(){
 const s=$('csize');if(s)s.value=COVER_SIZE;
}
function syncViewBtns(){
 const l=$('vList'),w=$('vWall');if(!l||!w)return;
 l.classList.toggle('pri',VIEW==='list');
 w.classList.toggle('pri',VIEW==='wall');
}
function byKey(k){for(const g of GAMES)if(g.key===k)return g;return null;}
function pickManualFrom(btn){const el=btn.closest('[data-k]');if(el)pickManualCover(el.getAttribute('data-k'));}
function clearManualFrom(btn){const el=btn.closest('[data-k]');if(el)clearManualCover(el.getAttribute('data-k'));}
function pickManualCover(k){MANUAL_KEY=k;$('mcover').value='';$('mcover').click();}
function onManualPick(inp){
 const f=(inp.files||[])[0],k=MANUAL_KEY;inp.value='';MANUAL_KEY=null;
 if(!f||!k)return;
 const g=byKey(k);if(!g)return;
 if(!/^image\//.test(f.type||'')&&!/\.(png|jpe?g|webp)$/i.test(f.name||'')){
  toast(L('请选择图片文件（PNG/JPG/WebP）'));return;
 }
 applyManualCover(g,f);
}
function applyManualCover(g,f){
 if(g._url){try{URL.revokeObjectURL(g._url);}catch(err){}g._url=null;}
 g.manualBox=f;g.art.box=f;
 compareAll();
 const already=g.hasBox;
 if(g.need&&!g.conflict)SEL[g.key]=1;
 renderAll();
 toast(already?L('已设置手动封面；掌机已有封面，不会自动覆盖（如需替换请先删除封面）'):L('已设置手动封面：')+f.name);
}
function clearManualCover(k){
 const g=byKey(k);if(!g||!g.manualBox)return;
 g.manualBox=null;
 if(g._url){try{URL.revokeObjectURL(g._url);}catch(err){}g._url=null;}
 matchAllMedia();compareAll();renderAll();
}

/* ===== 弹窗 / 从掌机删除 / 同名冲突 ===== */
function openDialog(opts){
 return new Promise(function(resolve){
  if(DLG_RES){const old=DLG_RES;DLG_RES=null;old(null);}
  DLG_RES=resolve;
  $('dlgTitle').textContent=opts.title||'';
  $('dlgBody').innerHTML=opts.body||'';
  const btns=$('dlgBtns');btns.innerHTML='';
  const list=opts.buttons||[];
  for(const b of list){
   const el=document.createElement('button');
   el.className='btn'+(b.cls?' '+b.cls:'');
   el.textContent=b.label;
   if(b.val!==undefined&&b.val!==null)el.setAttribute('data-val',String(b.val));
   if(b.disabled)el.disabled=true;
   el.onclick=function(){closeDialog(b.val===undefined?null:b.val);};
   btns.appendChild(el);
  }
  $('dlg').classList.add('on');
 });
}
function closeDialog(val){
 $('dlg').classList.remove('on');
 const r=DLG_RES;DLG_RES=null;
 if(r)r(val);
}
function mediaFileFor(ts,slot,keys,folder){
 const m=((mediaFilesOf(ts,folder)||{})[slot])||{};
 for(const k of keys)if(m[k])return m[k];
 return '';
}
function cardPathsFor(g,includeRom){
 const ts=targetSys(g.sys);if(!ts)return [];
 const folder=g.folder||ts.folder;
 const out=[];const low=g.stem.toLowerCase();
 if(includeRom){
  if(g.card){
   if(g.rel)out.push('roms/'+folder+'/'+g.rel);
  }else{
   const rel=((ts.roms||{})[low])||'';
   if(rel)out.push('roms/'+folder+'/'+rel);
  }
 }
 const keys=[g.artStem||low,low];
 for(const slot of ['box','label']){
  const fn=mediaFileFor(ts,slot,keys,folder);
  if(fn)out.push('roms/'+folder+'/'+mediaPathOf(ts,folder,slot,keys.find(function(k){return ((mediaFilesOf(ts,folder)||{})[slot]||{})[k];}),fn));
 }
 return out;
}
function collectDeletePlan(games,onlyCovers){
 const files=[],seen={};
 for(const g of games){
  for(const p of cardPathsFor(g,!onlyCovers)){
   if(p.indexOf('roms/')!==0||p.indexOf('..')>=0)continue;
   if(!seen[p]){seen[p]=1;files.push(p);}
  }
 }
 return files;
}
function openDelete(){
 if(up.running)return;
 const games=selectedGames();
 if(!games.length){toast(L('先勾选要删除的游戏'));return;}
 let romGames=0,artGames=0;
 for(const g of games){
  if(g.hasRom)romGames++;
  if(g.hasBox||g.hasLabel)artGames++;
 }
 const coverFiles=collectDeletePlan(games,true);
 const allFiles=collectDeletePlan(games,false);
 const romFiles=allFiles.length-coverFiles.length;
 if(!allFiles.length){toast(L('选中的游戏在掌机上没有可删除的 ROM 或封面'));return;}
 const sum='已选 '+games.length+' 个游戏：掌机上有 ROM 的 '+romGames+' 个，有封面 / 字标的 '+artGames+' 个。';
 const li1='仅删除封面：<b>'+coverFiles.length+'</b> 个图片文件（保留 ROM，可稍后用本地素材重新补传）';
 const li2='删除 ROM 与封面：<b>'+allFiles.length+'</b> 个文件（ROM '+romFiles+' + 封面 '+coverFiles.length+'）';
 const body='<div>'+esc(sum)+'</div>'
  +'<div class="dlgwarn">'+esc(L('删除会直接从掌机卡上移除文件，不可恢复。'))+'</div>'
  +'<ul><li>'+li1+'</li><li>'+li2+'</li></ul>';
 openDialog({title:L('从掌机删除'),body:body,buttons:[
  {label:L('取消'),val:null},
  {label:L('仅删封面')+' ('+coverFiles.length+')',cls:'danger',val:'cov',disabled:!coverFiles.length},
  {label:L('删 ROM 与封面')+' ('+allFiles.length+')',cls:'danger',val:'all',disabled:!allFiles.length}
 ]}).then(function(choice){if(choice)doDelete(choice==='cov');});
}
async function doDelete(onlyCovers){
 const games=selectedGames();
 const files=collectDeletePlan(games,onlyCovers);
 if(!files.length){toast(L('没有可删除的文件'));return;}
 toast(onlyCovers?L('正在删除封面…'):L('正在删除 ROM 与封面…'));
 let ok=0;const errs=[];
 for(const p of files){
  const j=await jget('/del?root='+e(R)+'&p='+e(p));
  if(j&&j.ok)ok++;else errs.push(p+': '+((j&&j.error)||''));
 }
 await refreshTarget(true);
 SEL={};renderAll();
 const msg=(onlyCovers?L('已删除封面 '):L('已删除 '))+ok+'/'+files.length+(errs.length?L('，失败 ')+errs.length:'');
 toast(msg+(errs.length?(' · '+errs[0]):''));
}
function conflictGroups(games){
 const gs={};
 for(const g of games){const k=g.sys+'\u0000'+g.stem.toLowerCase();(gs[k]=gs[k]||[]).push(g);}
 const out=[];
 for(const k in gs)if(gs[k].length>1)out.push({sys:gs[k][0].sys,stem:gs[k][0].stem,items:gs[k]});
 return out;
}
function showConflictList(groups){
 let h='<div>'+esc(L('以下同名游戏在同一平台下重名：'))+'</div><ul>';
 for(const gr of groups.slice(0,12)){
  h+='<li><b>'+esc(gr.stem)+'</b> <span class="hint">('+esc(gr.sys)+')</span><br><span class="hint">'+esc(gr.items.map(function(g){return g.full||g.rel;}).join(' + '))+'</span></li>';
 }
 if(groups.length>12)h+='<li>… +'+(groups.length-12)+'</li>';
 return h+'</ul>';
}
function showConflicts(){
 const groups=conflictGroups(GAMES);
 if(!groups.length){toast(L('没有同名冲突'));return;}
 openDialog({title:L('同名冲突'),body:showConflictList(groups),buttons:[{label:L('关闭'),cls:'pri',val:null}]});
}

/* ===== 上传（复用 CFM 的 /mkdir /upstart /upchunk /upctl /upfinished） ===== */
async function ensureDir(rel){
 if(DIRS[rel])return DIRS[rel];
 const parts=rel.split('/').filter(Boolean);let cur='';
 for(const seg of parts){
  const j=await jget('/mk?root='+e(R)+'&p='+e(cur)+'&n='+e(seg));
  if(!j||!j.ok)throw new Error((j&&j.error)||L('无法创建目录：')+seg);
  const nm=j.name||seg;cur=cur?cur+'/'+nm:nm;
 }
 DIRS[rel]=cur;return cur;
}
function artTargetName(g,file){
 const stem=g.artStem||g.stem.toLowerCase();
 let ext=(String(file.name).match(/\.[^.]+$/)||[''])[0].toLowerCase();
 if(ext==='.jpeg')ext='.jpg';
 if(ext!=='.png'&&ext!=='.jpg')ext='.png';   /* webp → 浏览器里转 PNG */
 return stem+ext;
}
function buildActions(games){
 const out=[],seen={};
 function add(a){const k=a.dir+'|'+String(a.name).toLowerCase();if(seen[k])return;seen[k]=1;out.push(a);}
 for(const g of games){
  const base='roms/'+g.sys;
  if(g.needRom)add({kind:'rom',game:g,file:g.file,size:g.file.size||0,dir:g.dir?(base+'/'+g.dir):base,name:g.file.name});
  if(g.needBox&&g.art.box)add({kind:'box',game:g,file:g.art.box,size:g.art.box.size||0,dir:base+'/media/box',name:artTargetName(g,g.art.box),webp:/\.webp$/i.test(g.art.box.name)});
  if(g.needLabel&&g.art.label)add({kind:'label',game:g,file:g.art.label,size:g.art.label.size||0,dir:base+'/media/label',name:artTargetName(g,g.art.label),webp:/\.webp$/i.test(g.art.label.name)});
 }
 return out;
}
function selectedGames(){return activeGames().filter(function(g){return !!SEL[g.key];});}
async function webpToPng(file,name){
 const bmp=await createImageBitmap(file);
 const c=document.createElement('canvas');c.width=bmp.width;c.height=bmp.height;
 c.getContext('2d').drawImage(bmp,0,0);
 const blob=await new Promise(function(res,rej){c.toBlob(function(b){b?res(b):rej(new Error('画布导出 PNG 失败'));},'image/png');});
 try{bmp.close&&bmp.close();}catch(err){}
 return new File([blob],name.replace(/\.webp$/i,'.png'),{type:'image/png'});
}
function sendChunk(dir,name,size,off,blob,onLoaded){
 return new Promise(function(res){
  const xhr=new XMLHttpRequest();up.xhr=xhr;
  xhr.open('POST','/upchunk?root='+e(R)+'&p='+e(dir)+'&n='+e(name)+'&size='+size+'&off='+off);
  xhr.upload.onprogress=function(ev){if(ev.lengthComputable&&onLoaded)onLoaded(ev.loaded);};
  xhr.onload=function(){up.xhr=null;let j={};try{j=JSON.parse(xhr.responseText);}catch(err){}
   res({status:xhr.status,ok:!!(j&&j.ok),error:(j&&j.error)||('HTTP '+xhr.status),
        have:(j&&typeof j.have==='number')?j.have:-1,done:!!(j&&j.done),canceled:!!(j&&j.canceled)});};
  xhr.onerror=function(){up.xhr=null;res({status:0,ok:false,error:'network',have:-1});};
  xhr.onabort=function(){up.xhr=null;res({status:0,ok:false,aborted:true,have:-1});};
  xhr.send(blob);
 });
}
async function waitPaused(){while(up.paused&&!up.canceled)await new Promise(function(r){setTimeout(r,120);});}
function abortXhr(){if(up.xhr){try{up.xhr.abort();}catch(err){}}}
async function doAction(act){
 let file=act.file,name=act.name;const dir=act.dir;
 if(act.webp||/\.webp$/i.test(file.name||'')||/\.webp$/i.test(name)||file.type==='image/webp'){
  try{file=await webpToPng(file,name);name=name.replace(/\.webp$/i,'.png');}
  catch(err){throw new Error(L('WebP 转 PNG 失败：')+((err&&err.message)||err));}
 }
 const size=file.size;let off=0,tries=0;
 await ensureDir(dir);
 for(;;){
  if(up.canceled)throw {canceled:true};
  await waitPaused();
  if(up.canceled)throw {canceled:true};
  const bd=Math.min(up.total,up.done);
  let st;
  try{
   const r=await fetch('/upstart?root='+e(R)+'&p='+e(dir)+'&n='+e(name)+'&size='+size+'&mode=replace&resume='+(off>0?1:0)
    +'&bt='+Math.round(up.total)+'&bd='+Math.round(bd),{method:'POST'});
   st=await r.json();
  }catch(err){st={ok:false,error:'network'};}
  if(!st||!st.ok)throw new Error((st&&st.error)||'启动上传失败');
  if(st.name)name=st.name;
  off=Math.max(0,Math.min(size,st.have||0));up.curHave=off;
  if(st.done||size===0||off>=size){up.curHave=size;return name;}
  while(off<size){
   if(up.canceled)throw {canceled:true};
   if(up.paused)break;
   const end=Math.min(off+CHUNK,size);
   up.curHave=off;
   const r=await sendChunk(dir,name,size,off,file.slice(off,end),function(loaded){up.curHave=Math.min(size,off+loaded);});
   if(up.canceled)throw {canceled:true};
   if(up.paused)break;
   if(r.aborted)break;
   if(r.canceled)throw {canceled:true,serverCanceled:true};
   if(!r.ok){
    tries++;
    if(r.have>=0&&r.have!==off){off=Math.min(size,Math.max(0,r.have));up.curHave=off;continue;}
    if(tries>5)throw new Error(r.error||L('上传失败'));
    await new Promise(function(s){setTimeout(s,400*tries);});
    break;
   }
   tries=0;
   off=(r.have>=0)?Math.min(size,r.have):end;up.curHave=off;
   if(r.done||off>=size){up.curHave=size;return name;}
  }
 }
}
function upCur(){return Math.min(up.total,up.done+(up.running?up.curHave:0));}
function hudSend(){
 if(!up.running)return;
 const uph=up.paused?'paused':'run';
 const bh=Math.max(0,Math.min(up.total,Math.round(up.done+up.curHave)));
 fetch('/upctl?root='+e(R)+'&p=&ack='+up.hudAck+'&up='+uph+'&bt='+Math.round(up.total)+'&bh='+bh)
  .then(function(r){return r.json();}).then(function(j){
   if(!j||!j.ok||!j.cmd||!j.id||j.id<=up.hudAck)return;
   up.hudAck=j.id;
   if(j.cmd==='pause')pauseUp();
   else if(j.cmd==='resume')resumeUp();
   else if(j.cmd==='cancel')cancelUp();
   fetch('/upctl?root='+e(R)+'&p=&ack='+up.hudAck).catch(function(){});
  }).catch(function(){});
}
function pauseUp(){
 if(!up.running||up.paused)return;
 up.paused=true;up.speed=0;abortXhr();hudSend();renderUp();
}
function resumeUp(){
 if(!up.running||!up.paused)return;
 up.paused=false;up.hist=[];hudSend();renderUp();
}
function cancelUp(){
 if(!up.running)return;
 up.canceled=true;up.paused=false;abortXhr();renderUp();
}
function togglePauseUI(){if(!up.running)return;if(up.paused)resumeUp();else pauseUp();}
function cancelBtn(){
 if(!up.running){$('upbox').classList.remove('on');return;}
 if(!up.arm){up.arm=true;$('upCancel').textContent=L('确认取消？');$('upCancel').classList.add('arm');
  setTimeout(function(){if(up.arm){up.arm=false;$('upCancel').textContent=L('✕ 取消');$('upCancel').classList.remove('arm');}},4000);
  return;}
 up.arm=false;$('upCancel').classList.remove('arm');cancelUp();
}
/* ===== 传输中离开保护：点顶栏标签 / 换卡 / 切语言 / 关闭刷新，先确认，避免误触中断传输 ===== */
let LEAVING=false;
function leaveConfirm(href){
 if(!up.running||LEAVING){location.href=href;return;}
 openDialog({title:L('传输进行中'),
  body:'<div style="line-height:1.65">'+esc(L('正在上传游戏文件，离开本页会中断当前传输（当前未传完的文件会取消，已经传完的不会受影响）。'))+'</div>',
  buttons:[{label:L('留在本页继续传输'),cls:'pri',val:null},
           {label:L('中断传输并离开'),val:'leave'}]
 }).then(function(ans){
  if(ans!=='leave'||!up.running||LEAVING)return;
  LEAVING=true;
  cancelUp();
  /* 等取消流程把 /upfinished 和 .part 清理发完，再跳转 */
  setTimeout(function(){location.href=href;},900);
 });
}
document.addEventListener('click',function(ev){
 if(!up.running||LEAVING)return;
 if(ev.defaultPrevented||ev.button!==0||ev.ctrlKey||ev.metaKey||ev.shiftKey||ev.altKey)return;
 const a=ev.target&&ev.target.closest?ev.target.closest('a[href]'):null;
 if(!a)return;
 const h=a.getAttribute('href')||'';
 if(h.charAt(0)!=='/'||h.indexOf('//')===0||h.indexOf('/dl')===0)return;
 ev.preventDefault();
 leaveConfirm(a.href||h);
},true);
window.addEventListener('beforeunload',function(ev){
 if(up.running&&!LEAVING){ev.preventDefault();ev.returnValue='';return '';}
});
function renderUp(){
 if(!up.running)return;
 const cur=upCur(),pct=up.total?Math.max(0,Math.min(100,cur/up.total*100)):0;
 const now=Date.now();
 if(up.lastTs){const dt=(now-up.lastTs)/1000;if(dt>0.05){const v=(cur-up.lastCur)/dt;
  if(v>=0){if(!up.speed)up.speed=v;else up.speed=up.speed*0.7+v*0.3;}}}
 up.lastTs=now;up.lastCur=cur;
 if(up.paused)up.speed=0;
 $('upTitle').textContent=up.paused?L('已暂停'):(L('上传中 ')+(up.idx+1)+'/'+up.actions.length);
 $('upPct').textContent=Math.floor(pct)+'%';
 $('upFill').style.transform='scaleX('+(pct/100).toFixed(4)+')';
 $('upFn').textContent=up.curFile||'';
 $('upDir').textContent=up.curDir?('→ '+(up.idx+1)+'/'+up.actions.length+' · '+up.curDir):('→ '+(up.idx+1)+'/'+up.actions.length);
 $('upSize').textContent=fmt(cur)+' / '+fmt(up.total);
 $('upSpd').textContent=(up.speed>1024&&!up.paused)?fmt(up.speed)+'/s':'—';
 $('upEta').textContent=(up.speed>1024&&!up.paused)?L('剩余约 ')+Math.ceil((up.total-cur)/up.speed)+L(' 秒'):'';
 $('upCnt').textContent=L('已完成 ')+up.okCount+'/'+up.actions.length;
 $('upPause').style.display=up.running?'inline-block':'none';
 $('upPause').textContent=up.paused?L('▶ 继续'):L('⏸ 暂停');
 if(!up.arm)$('upCancel').textContent=L('✕ 取消');
}
function showUp(){$('upbox').classList.add('on');$('upCancel').textContent=L('✕ 取消');$('upCancel').classList.remove('arm');}
async function startTransfer(){
 if(up.running||MODE==='card')return;
 const games=selectedGames();
 if(!games.length){toast(L('先勾选要传输的游戏'));return;}
 if(!TARGET){toast(L('还没读到掌机现状，稍等一下'));return;}
 const cg=conflictGroups(games);
 if(cg.length){
  const ans=await openDialog({title:L('同名冲突提示'),
   body:showConflictList(cg)+'<div class="dlgwarn">'+esc(L('同名项目共用一个目标路径，只会上传一次、不会互相覆盖；掌机上已有的文件会自动跳过。'))+'</div>',
   buttons:[{label:L('取消'),val:null},{label:L('继续传输'),cls:'pri',val:'ok'}]});
  if(ans!=='ok')return;
 }
 const actions=buildActions(games);
 if(!actions.length){toast(L('选中的游戏在掌机上都已经完整了'));return;}
 await runQueue(actions,false);
}
async function runQueue(actions,isRetry){
 up.running=true;up.paused=false;up.canceled=false;up.actions=actions;up.idx=0;up.done=0;up.curHave=0;
 up.total=actions.reduce(function(a,x){return a+x.size;},0);
 up.fails=[];up.okCount=0;up.speed=0;up.lastTs=0;up.lastCur=0;up.hudAck=0;up.arm=false;up.curFile='';up.curDir='';
 DIRS={};
 $('upRetry').style.display='none';
 showUp();$('goBtn').disabled=true;if($('delBtn'))$('delBtn').disabled=true;renderUp();
 up.uiTimer=setInterval(renderUp,400);
 up.hudTimer=setInterval(hudSend,800);
 hudSend();
 try{
  for(let i=0;i<actions.length;i++){
   if(up.canceled)break;
   up.idx=i;const a=actions[i];
   up.curFile=a.name;up.curDir=a.dir;up.curHave=0;up.lastTs=0;
   renderUp();
   try{await doAction(a);up.okCount++;up.done+=a.size;up.curHave=0;}
   catch(err){
    if(err&&err.canceled)break;
    up.fails.push({act:a,name:a.name||'',error:(err&&err.message)||String(err)});
   }
  }
 }finally{
  clearInterval(up.uiTimer);clearInterval(up.hudTimer);
  const canceled=up.canceled,fails=up.fails;
  up.running=false;up.paused=false;
  $('upPause').style.display='none';
  if(canceled){
   up.fails=[];
   try{await fetch('/upfinished?ok=0&c=1',{keepalive:true});}catch(err){}
   const a=up.actions[up.idx];
   setTimeout(function(){if(a){fetch('/updrop?root='+e(R)+'&p='+e(a.dir)+'&n='+e(up.curFile)).catch(function(){});}},500);
   toast(L('已取消传输'));
   $('upTitle').textContent=L('已取消');
   $('upFn').textContent=up.curFile||'';
   $('upRetry').style.display='none';
   $('upCancel').textContent=L('关闭');
   setTimeout(function(){$('upbox').classList.remove('on');},1800);
  }else if(fails.length){
   try{await fetch('/upfinished?ok=0&c=1',{keepalive:true});}catch(err){}
   toast(L('完成，但有 ')+fails.length+L(' 个文件失败，可点「重试失败」'));
   $('upTitle').textContent=L('完成（有失败）');
   $('upPct').textContent='100%';
   $('upFill').style.transform='scaleX(1)';
   $('upFn').textContent=fails[0].name+': '+fails[0].error;
   $('upDir').textContent='';
   $('upSize').textContent=L('成功 ')+up.okCount+'/'+up.actions.length+L(' · 失败 ')+fails.length;
   $('upSpd').textContent='';$('upEta').textContent='';
   $('upCnt').textContent=L('失败 ')+fails.length;
   $('upRetry').style.display='inline-block';
   $('upCancel').textContent=L('关闭');
  }else{
   try{await fetch('/upfinished?root='+e(R)+'&n='+e(L('游戏管理'))+'&s='+Math.round(up.total));}catch(err){}
   $('upTitle').textContent=isRetry?L('重试完成'):L('全部完成');
   $('upPct').textContent='100%';
   $('upFill').style.transform='scaleX(1)';
   if(up.total>0){$('upSize').textContent=fmt(up.total)+' / '+fmt(up.total);}
   $('upSpd').textContent='';$('upEta').textContent='';
   $('upCnt').textContent=L('已完成 ')+up.okCount+'/'+up.actions.length;
   $('upRetry').style.display='none';
   $('upCancel').textContent=L('关闭');
   toast((isRetry?L('重试完成：'):L('传输完成：'))+up.okCount+L(' 个文件'));
   setTimeout(function(){$('upbox').classList.remove('on');},2600);
  }
  $('goBtn').disabled=false;
  try{await refreshTarget(true);}catch(err){}
 }
}
async function retryFailed(){
 if(up.running||!up.fails.length)return;
 const acts=up.fails.map(function(f){return f.act;});
 await runQueue(acts,true);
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


function themeToggle(){
 const d=document.documentElement.classList.toggle('dark');
 try{localStorage.setItem('bfm_theme',d?'1':'0');}catch(err){}
 $('th').textContent=d?L('☀ 浅色'):L('🌙 深色');
}
(function init(){
 $('th').textContent=document.documentElement.classList.contains('dark')?L('☀ 浅色'):L('🌙 深色');
 buildStatusFilter();
 syncViewBtns();syncModeBtns();syncCoverSize();initRomDrop();
 renderSummary();renderList();
 refreshTarget(true);
 asPoll(true);
})();

awInit();
</script>
</body></html>
"""
