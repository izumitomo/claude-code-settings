#!/bin/sh
# <xbar.title>Claude セッション</xbar.title>
# <xbar.desc>止まって待っている Claude Code のセッションを出す。クリックでそのペインへ移る</xbar.desc>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>
# <swiftbar.hideSwiftBar>true</swiftbar.hideSwiftBar>
# 一覧は常駐（launchd の local.claude-sessions）が書くキャッシュから読むだけなので軽い。
exec /usr/bin/python3 -I "$HOME/.claude/claude-code-settings/tools/claude-sessions/claude_sessions.py" swiftbar
