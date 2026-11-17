#!/bin/bash
# 学会通訳要約ちゃん：補助プログラム（server.py）を「起動の操作なし」で使えるようにする（macOS）
#
#   ./tools/install_helper.sh              ブラウザから起動するための小さなアプリを入れる
#   ./tools/install_helper.sh --autostart  それに加えて，ログイン時にも自動で起動する
#   ./tools/install_helper.sh --uninstall  すべて外す
#
# 入れるもの：
#   ~/Applications/TsuyakuYouyakuChan Helper.app … tsuyakuyouyakuchan:// を受け取って補助プログラム（127.0.0.1:8765）を起動する．
#     記録画面の「起動する」ボタンがこの URL を開く（Chrome が「開きますか？」と聞く．「常に許可」にすると次から聞かれない）．
#     起動した補助プログラムは，ログアウトか再起動まで動き続ける
#   --autostart のときだけ：~/Library/LaunchAgents/<LABEL>.plist … ログインすると動き，落ちても自動で立ち上げ直す
set -eu
LABEL="io.github.sayonari.tsuyakuyouyakuchan"
SCHEME="tsuyakuyouyakuchan"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
APP="$HOME/Applications/TsuyakuYouyakuChan Helper.app"
PORT="${PORT:-8765}"
LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
rm -f "$PLIST"
if [ "${1:-}" = "--uninstall" ]; then
  [ -d "$APP" ] && { "$LSREG" -u "$APP" 2>/dev/null || true; rm -rf "$APP"; }
  echo "外しました（自動起動・起動用アプリ）．"
  exit 0
fi

PY="$(python3 -c 'import sys; print(sys.executable)')"
xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# ---- ログイン時の自動起動（--autostart のときだけ）
if [ "${1:-}" = "--autostart" ]; then
# すでに手で起動したものが動いていれば止める（同じポートを取り合うため）
for pid in $(lsof -nP -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true); do
  ps -p "$pid" -o command= | grep -q 'server\.py' && kill "$pid" 2>/dev/null || true
done
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$(xml "$PY")</string><string>$(xml "$ROOT/server.py")</string></array>
  <key>WorkingDirectory</key><string>$(xml "$ROOT")</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$(xml "$PATH")</string>
    <key>PORT</key><string>$PORT</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$(xml "$HOME/Library/Logs/tsuyakuyouyakuchan.log")</string>
  <key>StandardErrorPath</key><string>$(xml "$HOME/Library/Logs/tsuyakuyouyakuchan.log")</string>
</dict>
</plist>
PL
sleep 1
launchctl bootstrap "$DOMAIN" "$PLIST"
fi

# ---- ブラウザから起動するための小さなアプリ（URL スキーム $SCHEME://）
mkdir -p "$HOME/Applications"
rm -rf "$APP"
SRC="$(mktemp -t tyc_helper).applescript"
cat > "$SRC" <<AS
on launchHelper()
	do shell script "launchctl kickstart $DOMAIN/$LABEL >/dev/null 2>&1 || true; sleep 1; if ! /usr/sbin/lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then cd " & quoted form of "$ROOT" & " && PATH=" & quoted form of "$PATH" & " PORT=$PORT nohup " & quoted form of "$PY" & " server.py >/dev/null 2>&1 & fi"
end launchHelper
on open location u
	launchHelper()
end open location
on run
	launchHelper()
end run
AS
osacompile -o "$APP" "$SRC"
rm -f "$SRC"
INFO="$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :CFBundleIdentifier string $LABEL.launcher" "$INFO" 2>/dev/null || /usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $LABEL.launcher" "$INFO"
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$INFO" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes array" "$INFO"
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:0 dict" "$INFO"
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:0:CFBundleURLName string $LABEL" "$INFO"
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:0:CFBundleURLSchemes array" "$INFO"
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:0:CFBundleURLSchemes:0 string $SCHEME" "$INFO"
codesign --force -s - "$APP" >/dev/null 2>&1 || true
"$LSREG" -f "$APP"

echo "起動用アプリを入れました：${APP}（${SCHEME}://）"
[ "${1:-}" = "--autostart" ] || exit 0

# ---- 自動起動を確かめる
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -s -m 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"ok": *true' && { echo "補助プログラムが動いています（http://127.0.0.1:$PORT/）．ログイン時に自動で起動します．"; exit 0; }
  sleep 1
done
echo "⚠ 補助プログラムの起動を確認できませんでした．ログ：$HOME/Library/Logs/tsuyakuyouyakuchan.log" >&2
exit 1
