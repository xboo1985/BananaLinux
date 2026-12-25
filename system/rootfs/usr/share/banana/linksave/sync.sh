#!/bin/sh
# 只同步游戏内存档。即时存档留给掌机本地。
# 用法：sync.sh [sync|upload|download]
ROOT=/data
APP=$ROOT/linksave
BIN=/usr/bin/linksave
[ -x "$BIN" ] || BIN=$APP/linksave
CFG=$APP/Config/config.toml
OUT=$APP/last-result.txt
TMP=$APP/sync-count
MODE=${1:-sync}

write_result() {
  printf 'status=%s\ndetail=%s\n' "$1" "$2" > "$OUT"
}

run_bin() {
  if "$BIN" version >/dev/null 2>&1; then
    "$BIN" "$@"
  else
    /lib/ld-linux-aarch64.so.1 "$BIN" "$@"
  fi
}

# 家庭服务器（romsync.json 里有配对令牌）和 LinkSave 都会改游戏内存档。已配对就停在这里，不读写存档。
if [ -f /data/banana/romsync.json ] && tr -d ' \t\r\n' < /data/banana/romsync.json | grep -q '"token":"[^"]'; then
  write_result error "家庭服务器已配对，LinkSave 已停用。两边都会改游戏内存档，请只留一个。"
  exit 3
fi
if [ ! -f "$BIN" ] && [ ! -x "$BIN" ]; then
  write_result error "缺少 linksave 程序"
  exit 1
fi
chmod +x "$BIN" 2>/dev/null || true
mkdir -p "$APP/Logs"
if [ ! -f "$CFG" ]; then
  run_bin config init --root "$ROOT" --data-dir "$APP" >/dev/null 2>&1 || true
fi
if ! grep -E '^[[:space:]]*url[[:space:]]*=[[:space:]]*"https?://[^"]' "$CFG" 2>/dev/null | grep -Fqv '"https://nas.example.com/dav"'; then
  write_result unconfigured "请在电脑上编辑 /data/linksave/Config/config.toml"
  exit 3
fi

resolve=
case $MODE in
  upload) resolve="--resolve upload" ;;
  download) resolve="--resolve download" ;;
esac

: > "$TMP"
: > "$APP/Logs/sync.log"

count_sync() {
  plat=$1
  rom=$2
  game=$3
  profile=$4
  sav=$5
  [ -f "$sav" ] || return 0
  echo s >> "$TMP"
  # resolve 为空时不要留下空参数
  if [ -n "$resolve" ]; then
    run_bin sync --root "$ROOT" --data-dir "$APP" --profile "$profile" \
      --platform "$plat" --game "$game" --rom "$rom" --only sav $resolve --json \
      > "$APP/last.json" 2>>"$APP/Logs/sync.log"
  else
    run_bin sync --root "$ROOT" --data-dir "$APP" --profile "$profile" \
      --platform "$plat" --game "$game" --rom "$rom" --only sav --json \
      > "$APP/last.json" 2>>"$APP/Logs/sync.log"
  fi
  code=$?
  if [ "$code" -eq 2 ]; then echo c >> "$TMP"
  elif [ "$code" -ne 0 ]; then echo e >> "$TMP"; fi
}

scan() {
  plat=$1
  profile=$2
  shift 2
  dir=$ROOT/roms/$plat
  [ -d "$dir" ] || return 0
  find "$dir" -type f "$@" | while IFS= read -r rom; do
    base=${rom##*/}
    game=${base%.*}
    case $plat in
      gba) sav=$ROOT/saves/gba/$game.srm ;;
      nds) sav=$ROOT/saves/nds/$game.sav ;;
      *) sav=$ROOT/saves/$game.srm ;;
    esac
    count_sync "$plat" "$rom" "$game" "$profile" "$sav"
  done
}

scan gba "$APP/profiles/gba.json" \( -iname '*.gba' -o -iname '*.zip' -o -iname '*.7z' \)
scan nds "$APP/profiles/nds.json" \( -iname '*.nds' -o -iname '*.zip' -o -iname '*.7z' \)
for plat in gb gbc nes snes megadrive c64 zxspectrum psx n64 gameandwatch pico-8; do
  scan "$plat" "$APP/profiles/flat.json" \( -iname '*.zip' -o -iname '*.7z' -o -iname '*.gb' -o -iname '*.gbc' \
    -o -iname '*.nes' -o -iname '*.sfc' -o -iname '*.smc' -o -iname '*.md' -o -iname '*.gen' \
    -o -iname '*.chd' -o -iname '*.pbp' -o -iname '*.cue' -o -iname '*.z64' -o -iname '*.n64' \
    -o -iname '*.d64' -o -iname '*.z80' -o -iname '*.p8' -o -iname '*.png' \)
done

seen=$(grep -c s "$TMP" || true)
conflicts=$(grep -c c "$TMP" || true)
errors=$(grep -c e "$TMP" || true)

if [ "$conflicts" -gt 0 ]; then
  write_result conflict "${conflicts} 个存档两边都改过"
  exit 2
fi
if [ "$errors" -gt 0 ]; then
  write_result error "有 ${errors} 个存档没同步成，详见 Logs/sync.log"
  exit 1
fi
if [ "$seen" -eq 0 ]; then
  write_result ok "没有找到游戏内存档"
  exit 0
fi
write_result ok "已同步 ${seen} 个游戏内存档"
exit 0
