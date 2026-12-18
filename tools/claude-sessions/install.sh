#!/bin/sh
# claude-sessions を入れる。何度実行しても同じ状態になる。
# - launchd に常駐を登録する（管理画面 http://127.0.0.1:47817/ と、3 秒ごとの一覧の更新）
# - SwiftBar のプラグイン置き場（~/.config/swiftbar）にプラグインをリンクする
# - スキル session-sweep を ~/.claude/skills にリンクする
# tmux の設定は .tmux.conf に source-file の 1 行を足す（README.md）。SwiftBar 本体は brew install --cask swiftbar で入れる。
set -eu

SETTINGS="$HOME/.claude/claude-code-settings"
TOOL="$SETTINGS/tools/claude-sessions"
LABEL="local.claude-sessions"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/claude-sessions.log"
DOMAIN="gui/$(id -u)"

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>-I</string>
    <string>$TOOL/claude_sessions.py</string>
    <string>serve</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>LANG</key><string>ja_JP.UTF-8</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
# bootout は非同期なので、消えるのを待ってから登録し直す
i=0
while launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 && [ "$i" -lt 50 ]; do sleep 0.2; i=$((i + 1)); done
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "launchd: $LABEL を登録しました（ログ: ${LOG}）"

mkdir -p "$HOME/.config/swiftbar"
ln -sfn "$TOOL/swiftbar/claude-sessions.5s.sh" "$HOME/.config/swiftbar/claude-sessions.5s.sh"
defaults write com.ameba.SwiftBar PluginDirectory "$HOME/.config/swiftbar"
echo "SwiftBar: プラグインを $HOME/.config/swiftbar にリンクしました"

mkdir -p "$HOME/.claude/skills"
ln -sfn "$SETTINGS/skills/session-sweep" "$HOME/.claude/skills/session-sweep"
echo "スキル: session-sweep を ~/.claude/skills にリンクしました"
