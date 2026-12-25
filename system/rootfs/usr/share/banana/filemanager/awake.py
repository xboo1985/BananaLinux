#!/usr/bin/env python3
"""主机端防休眠（合盖不断连）——适配 BananaOS bananad 的 transfer_hold()。

bananad 的 transfer_hold() 只在「/run/banana/transfer.pid 指向活进程」且
「/run/banana/game.pid 不存在」时，才在合盖时保持「熄屏但仍运行」；而 Store 应用
（CFM / BFM 的掌机菜单）由 banana-ui 启动，总会写 game.pid，所以老做法只写
transfer.pid 在合盖时仍会进入休眠流程——插着电时还会 SIGSTOP 整个应用进程组，
把网页服务也冻结，网页立即断连。

本模块不修改 bananad 的配置，而是：
- 每个防休眠持有者（掌机菜单 Y 键、网页「☕ 防休眠」）登记一个 hold 标记；
- 只要有活着的持有者，就把属于本应用的 game.pid 临时挪走（原样保存在
  game.saved），并保证 transfer.pid 指向一个活着的持有者；
- 最后一个持有者释放时恢复 game.pid 与 transfer.pid；
- 进程异常退出留下的过期标记由 reap() 清理并恢复。
状态都在 /run/banana/awake-holds（tmpfs），重启自动清空。
"""
import json
import os
import time

try:
    import fcntl
except Exception:          # Windows 本地测试用
    fcntl = None

TAG = "cananafilemanager"  # 本应用目录 / 磁贴名（小写），用来确认 game.pid 是本应用

RUN_DIR = os.environ.get("BANANA_RUN_DIR") or "/run/banana"
HOLD_DIR = os.path.join(RUN_DIR, "awake-holds")
LOCK_FILE = os.path.join(HOLD_DIR, "lock")
GAME_PID = os.path.join(RUN_DIR, "game.pid")
TRANSFER_PID = os.path.join(RUN_DIR, "transfer.pid")
SAVED_GAME = os.path.join(HOLD_DIR, "game.saved")
OWNED_TP = os.path.join(HOLD_DIR, "transfer.owned")
STATE_FILE = os.path.join(HOLD_DIR, "awake.json")
# 防休眠倒计时选项（秒）：10 / 20 / 30 分钟，0 = 不限时
LIMITS = (600, 1200, 1800, 0)
DEFAULT_LIMIT = 600


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _write_atomic(path, text):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _starttime(pid):
    try:
        with open("/proc/%d/stat" % int(pid), encoding="utf-8") as f:
            s = f.read()
        return s[s.rfind(")") + 2:].split()[19]
    except Exception:
        return ""


def _parse(text):
    parts = (text or "").split()
    if not parts:
        return 0, ""
    try:
        pid = int(parts[0])
    except (TypeError, ValueError):
        pid = 0
    return pid, (parts[1] if len(parts) > 1 else "")


def _alive(pid, start=""):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except Exception:
        return False
    if start:
        cur = _starttime(pid)
        if cur and cur != start:
            return False
    return True


def available():
    return os.path.isdir(RUN_DIR)


def _marker(owner):
    safe = "".join(c if c.isalnum() or c in "_.-" else "_" for c in str(owner))
    return os.path.join(HOLD_DIR, "hold-%s-%s" % (TAG, safe))


def _game_is_ours():
    pid, start = _parse(_read(GAME_PID))
    if not _alive(pid, start):
        return False
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace").lower()
    except OSError:
        return False
    return TAG.lower() in cmd


def _with_lock(fn):
    if not available():
        return None
    try:
        os.makedirs(HOLD_DIR, mode=0o700, exist_ok=True)
        f = open(LOCK_FILE, "a+")
    except OSError:
        return None
    try:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        return fn()
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            f.close()
        except OSError:
            pass


def _holders_locked():
    """活着的持有者 [(marker_path, pid, start)]，顺手清掉过期标记。"""
    out = []
    try:
        names = sorted(os.listdir(HOLD_DIR))
    except OSError:
        return out
    for n in names:
        if not n.startswith("hold-"):
            continue
        p = os.path.join(HOLD_DIR, n)
        pid, start = _parse(_read(p))
        if _alive(pid, start):
            out.append((p, pid, start))
        else:
            try:
                os.unlink(p)
            except OSError:
                pass
    return out


def _ensure_locked(holders):
    if not holders:
        return
    # 1) 把本应用的 game.pid 暂时挪走，让 bananad 的 transfer_hold() 认 transfer.pid
    try:
        if not os.path.exists(SAVED_GAME) and os.path.exists(GAME_PID) and _game_is_ours():
            os.replace(GAME_PID, SAVED_GAME)
    except OSError:
        pass
    # 2) transfer.pid 必须指向活进程（最好是持有者）
    cur = _read(TRANSFER_PID)
    pid, start = _parse(cur)
    owned = os.path.exists(OWNED_TP)
    if _alive(pid, start):
        if owned and cur:
            try:
                _write_atomic(OWNED_TP, cur)
            except OSError:
                pass
        return
    _p, hpid, hstart = holders[0]
    line = ("%d %s\n" % (hpid, hstart)) if hstart else ("%d\n" % hpid)
    try:
        _write_atomic(TRANSFER_PID, line)
        _write_atomic(OWNED_TP, line.strip())
    except OSError:
        pass


def _restore_locked():
    if os.path.exists(SAVED_GAME):
        pid, start = _parse(_read(SAVED_GAME))
        try:
            if _alive(pid, start) and not os.path.exists(GAME_PID):
                os.replace(SAVED_GAME, GAME_PID)
            else:
                os.unlink(SAVED_GAME)
        except OSError:
            try:
                os.unlink(SAVED_GAME)
            except OSError:
                pass
    if os.path.exists(OWNED_TP):
        rec = _read(OWNED_TP)
        cur = _read(TRANSFER_PID)
        try:
            if rec and cur == rec:
                os.unlink(TRANSFER_PID)
        except OSError:
            pass
        try:
            os.unlink(OWNED_TP)
        except OSError:
            pass


def _reap_locked():
    holders = _holders_locked()
    if holders:
        _ensure_locked(holders)
    else:
        _restore_locked()
    return holders


# ---------- 共享防休眠开关状态（掌机菜单与网页端联动，/run 下随重启清空） ----------
def _state_default():
    return {"on": False, "limit": DEFAULT_LIMIT, "last": 0.0, "by": "", "reason": ""}


def _state_read_locked():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            out = _state_default()
            out["on"] = bool(d.get("on"))
            try:
                lim = int(d.get("limit"))
                if lim in LIMITS:
                    out["limit"] = lim
            except (TypeError, ValueError):
                pass
            try:
                out["last"] = float(d.get("last") or 0.0)
            except (TypeError, ValueError):
                pass
            out["by"] = str(d.get("by") or "")
            out["reason"] = str(d.get("reason") or "")
            return out
    except Exception:
        pass
    return _state_default()


def _state_write_locked(raw):
    os.makedirs(HOLD_DIR, mode=0o700, exist_ok=True)
    _write_atomic(STATE_FILE, json.dumps(raw, ensure_ascii=False))


def _state_view(raw, now=None, expired=False):
    now = time.time() if now is None else now
    on = bool(raw.get("on"))
    limit = raw.get("limit")
    if limit not in LIMITS:
        limit = DEFAULT_LIMIT
    last = float(raw.get("last") or 0.0) if on else 0.0
    until = (last + limit) if (on and limit > 0 and last) else 0.0
    if not on:
        remaining = 0
    elif limit <= 0:
        remaining = -1
    else:
        remaining = max(0, int(round(until - now)))
    return {"on": on, "limit": limit, "last": last, "until": until, "remaining": remaining,
            "by": str(raw.get("by") or ""), "reason": str(raw.get("reason") or ""),
            "expired": bool(expired)}


def _drop_all_holds_locked():
    try:
        names = os.listdir(HOLD_DIR)
    except OSError:
        names = []
    for n in names:
        if n.startswith("hold-"):
            try:
                os.unlink(os.path.join(HOLD_DIR, n))
            except OSError:
                pass
    _reap_locked()


def get_state():
    """读取共享防休眠状态；到点自动关闭并清掉全部持有标记。"""
    def go():
        raw = _state_read_locked()
        now = time.time()
        expired = False
        if raw.get("on") and raw.get("limit", DEFAULT_LIMIT) > 0:
            until = float(raw.get("last") or 0.0) + raw["limit"]
            if now >= until:
                raw.update({"on": False, "last": 0.0, "reason": "idle", "by": ""})
                _state_write_locked(raw)
                _drop_all_holds_locked()
                expired = True
        return _state_view(raw, now, expired)
    return _with_lock(go) or _state_view(_state_default())


def set_state(on, limit=None, by="", reason=None):
    """设置共享防休眠开关：on=True 打开/改倒计时（重置计时）；on=False 统一关闭并清掉两端保持。"""
    def go():
        raw = _state_read_locked()
        now = time.time()
        if limit is not None:
            try:
                lim = int(limit)
                if lim in LIMITS:
                    raw["limit"] = lim
            except (TypeError, ValueError):
                pass
        if on:
            raw.update({"on": True, "last": now, "by": str(by or ""), "reason": ""})
            _state_write_locked(raw)
        else:
            raw.update({"on": False, "last": 0.0, "by": str(by or ""),
                        "reason": str(reason or "off")})
            _state_write_locked(raw)
            _drop_all_holds_locked()
        return _state_view(raw, now)
    return _with_lock(go) or _state_view(_state_default())


def touch(by=""):
    """有操作 / 传输时续期倒计时（only limit>0）；by 记录最近操作来源。"""
    def go():
        raw = _state_read_locked()
        now = time.time()
        if raw.get("on") and raw.get("limit", DEFAULT_LIMIT) > 0:
            raw["last"] = now
            if by:
                raw["by"] = str(by)
            _state_write_locked(raw)
        return _state_view(raw, now)
    return _with_lock(go) or _state_view(_state_default())


def acquire(owner):
    """登记 / 续期一个防休眠持有者；成功返回 True。"""
    def go():
        try:
            pid, start = os.getpid(), _starttime(os.getpid())
            line = "%d %s %.3f\n" % (pid, start or "-", time.time())
            _write_atomic(_marker(owner), line)
            _ensure_locked(_holders_locked())
            return True
        except OSError:
            return False
    return bool(_with_lock(go))


def release(owner):
    """释放持有者；没有其他活着的持有者时恢复 game.pid / transfer.pid。"""
    def go():
        try:
            os.unlink(_marker(owner))
        except OSError:
            pass
        _reap_locked()
    _with_lock(go)


def reap():
    """清理过期标记，按需恢复 / 保持 game.pid 与 transfer.pid。"""
    _with_lock(_reap_locked)


def is_held(owner):
    pid, start = _parse(_read(_marker(owner)))
    return _alive(pid, start)


def active_count():
    n = _with_lock(lambda: len(_holders_locked()))
    return int(n or 0)


def status():
    """调试 / 自检用：当前持有者数量、game.pid 是否被暂存、transfer.pid 内容。"""
    def go():
        holders = _holders_locked()
        return {
            "holders": len(holders),
            "game_hidden": os.path.exists(SAVED_GAME) and not os.path.exists(GAME_PID),
            "transfer": _read(TRANSFER_PID),
        }
    return _with_lock(go) or {"holders": 0, "game_hidden": False, "transfer": ""}
