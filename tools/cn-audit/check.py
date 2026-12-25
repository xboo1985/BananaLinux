"""Read China Edition pins only. Never run code from a checked-out target."""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
SHARE = ROOT / "system/rootfs/usr/share/banana"


def pin(package):
    mk = ROOT / "buildroot/package" / package / (package + ".mk")
    name = package.upper().replace("-", "_")
    return re.search(rf"^{name}_VERSION\s*=\s*([0-9.-]+)\s*$", mk.read_text(), re.M)[1]


def shipped(folder):
    return (SHARE / folder / "VERSION").read_text().strip()


def entries():
    yield "CananaFileManager", shipped("filemanager"), "acggxx/CananaFileManager", "CananaFileManager-{}-aarch64.zip"
    yield "Syncthing", pin("banana-syncthing"), "syncthing/syncthing", "syncthing-linux-arm64-v{}.tar.gz"
    yield "LinkSave", pin("linksave"), "luguiyi/LinkSave", "linksave-v{}-linux-aarch64.tar.gz"
    yield "ONScripter Yuri", shipped("ons"), "zjz1012/bananaos-ons", "bananaos-ons-{}-aarch64.zip"
    yield "EasyRPG", pin("banana-easyrpg"), "xboo1985/easyrpg-banana", "EasyRPG-v{}-BananaOS-aarch64.zip"
    yield "BananOS-PC98", pin("banana-pc98"), "zjz1012/bananos-pc98", "bananos-pc98-{}-aarch64.zip"
    for name, version in zip(("Qmunana", "Bilinana", "Manganana"), pin("banana-media").split("-"), strict=True):
        yield name, version, "Majirefy/" + name, name + "-{}-aarch64.zip"
    yield "NetBoost", "系统集成版", "zjz1012/bananaos-net-boost", None
    yield "BezelSwitch", shipped("bezelswitch"), None, None


def numeric(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value):
        raise ValueError("unsupported tag")
    return tuple(map(int, value.split(".")))


def report():
    print("## 国区内置应用每日巡检\n")
    print("应用 | 内置 | 最新正式版 | 结果\n---|---|---|---")
    errors = updates = 0
    for name, current, repo, pattern in entries():
        result, latest = "定制版，人工核对", "无独立发布源"
        if repo:
            try:
                release = json.loads(subprocess.check_output(
                    ["gh", "api", f"repos/{repo}/releases/latest"], timeout=45))
                tag = release["tag_name"]
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", tag):
                    raise ValueError("unexpected tag")
                latest = f"[{tag}](https://github.com/{repo}/releases/tag/{tag})"
                if pattern:
                    version = tag.removeprefix("v")
                    new, old = numeric(version), numeric(current)
                    if pattern.format(version) not in {asset["name"] for asset in release["assets"]}:
                        result = "缺少匹配的安装包，请核查"
                        errors += 1
                    elif new > old:
                        result = "可升级"
                        updates += 1
                    else:
                        result = "一致" if new == old else "内置版本较高，请核对"
            except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
                result = "核查失败 " + type(exc).__name__
                errors += 1
        print(f"{name} | {current} | {latest} | {result}")
    print(f"\n可升级 {updates} 项，异常 {errors} 项。只比较版本和发布包名称，不自动更改固件。")
    return int(errors > 0)


if __name__ == "__main__":
    sys.exit(report())
