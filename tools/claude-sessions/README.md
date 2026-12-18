# claude-sessions

止まって待っている Claude Code のセッションを、tmux・メニューバー（SwiftBar）・管理画面に出す。長く止まっているものは、中身から名前を付けて終える。

## 何を「待ち」とするか

作業中（busy）でないセッションは全部「待ち」として出す。選択肢を出して返事を待っているものも、次の指示を待っているものも区別しない（タスクが終わったらセッションを閉じる使い方を前提にしている）。

- 待ち時間は、最後に会話が動いた時刻から数える。放置中の自動 compact や、再起動のあとの `--resume` では増え直さない
- 権限の確認や質問の画面で止まっているもの（`waiting`）は「確認待ち」として分け、マゼンタで一番上に出す（手が止まっているので一番もったいない）。3 日を超えても確認待ちの色のまま
- 3 日以上止まっているもの（確認待ち以外）は赤で出し、終える候補にする
- 見たうえで置いておくと決めたものは「保留」にできる（下の節）
- `/loop` などの予約で待っているセッションも、区別できずに「待ち」として出る

## 出す場所

| 場所 | 中身 |
|---|---|
| tmux のステータス行の 2 行目 | 確認待ちの件数と、待っているセッション（確認待ち → 待ちの長い順）。保留は末尾に件数だけ。数字は tmux のセッション |
| tmux の各ペインの上端 | そのペインの Claude の待ち時間（マゼンタ: 確認待ち、黄: 待ち、灰: 保留、赤: 3 日超）と、いまの話題 |
| メニューバー | 件数（保留は数えない。確認待ちがあれば「確認N」をマゼンタで）。開くと一覧（保留は下に灰色で）で、選ぶと iTerm のそのタブ・ペインへ移る |
| 管理画面 http://127.0.0.1:47817/ | 一覧、移動、保留、名前の案（Haiku）を見て直してから終える、3 日超をまとめて整理 |
| スキル `/session-sweep` | どのセッションからでも、一覧と、確認してからの整理 |

## 保留

見たうえで、しばらく置いておくと決めた待ちを「保留」にする。確認待ちも保留にできる。

- 保留にする・外す: そのペインで `prefix h`（いまの prefix は `C-j`）、管理画面の「保留」「保留を外す」、`claude_sessions.py hold <id> [--off]`
- 保留は、会話が動くまで続く。保留にしたときの待ち始めの時刻（待ちは最後に会話が動いた時刻、確認待ちは確認の画面が出た時刻）を `~/.cache/claude-sessions/holds.json` に残し、それが変わったら外れる。止まり直したものは、また見ていない待ちとして出る
- 保留は件数に数えず、目立たせない（灰色、一覧の下）。3 日を超えたら、終える候補として赤で出す

## ペインの上端の「いまの話題」

ペインの上端には、Claude が付けたセッションの名前（ペインのタイトル。最初の依頼から付くので古くなる）の代わりに、最新の会話から Haiku が付けた話題を出す。セッションの名前そのもの（`/resume` の一覧に出るもの）は変えず、キー入力も送らない。

- 作り直すのは、前回から 1 時間以上たち、その間に会話が動いたセッションだけ。作業中のセッションも作り直す
- 抜粋は、最初の依頼・最近の依頼 3 件・Claude の最後の発言。最近の依頼が末尾 512 KB に無ければ 4 MB まで広げて読む
- 話題は `~/.cache/claude-sessions/topics.json` に残し、常駐を動かし直しても作り直さない。作れなかったときは前の話題を出したまま、話題がまだ無ければ 10 分後に試し直す
- 費用は 1 回 $0.0002 ほど（10 セッションで 1 日 $0.05 程度）
- 名前や話題を作るための `claude -p` は、動いている間だけ一覧に出てしまうので外している

## 終えるとき

セッションごとに、どちらかを選ぶ。

- **名前を付けて終える**: `/rename <名前>` と `/exit` を tmux の send-keys で送る。会話は残り、`claude --resume <名前>` で開ける
- **削除**: `/exit` だけを送り、終わったのを確かめてから、会話の記録（`~/.claude/projects/*/<session-id>.jsonl` と、隣の同じ名前のフォルダー）をゴミ箱へ移す。`/resume` の一覧から消え、ゴミ箱から戻せる。同じ会話をほかのプロセスがまだ開いていれば、記録は移さない

次のどれかなら何も送らずに断る。

- 作業中、または権限の確認や質問の画面が出ている
- 入力欄に書きかけがある
- 操作しているペイン自身
- tmux の外で動いている
- 名前の変更を確かめられない（このときは `/exit` を送らない）

background のセッションは名前を変えられない。「止めて一覧から外す」は `claude stop` と `claude rm`（会話は残る）、「削除」はそのあとで会話の記録もゴミ箱へ移す。

`claude stop` と `claude rm` は daemon（background のサービス）が動いていないと「the background service may be restarting」で失敗し、自分では立ち上げない。外せなかったときに daemon が動いていなければ、`claude daemon run` で一時的に立ち上げてやり直し、終わったら `claude daemon stop --any --keep-workers` で止める。

`/clear`（`/new`）してから `/exit` する方法は採らない。会話が切り替わるだけで、前の会話の記録は残り、`/resume` の一覧にも出続けるため。

## 入れ方

```sh
brew install --cask swiftbar
~/.claude/claude-code-settings/tools/claude-sessions/install.sh
```

`.tmux.conf` に次の 1 行を足す（TPM の `run` より前）。

```tmux
source-file -q ~/.claude/claude-code-settings/tools/claude-sessions/claude-sessions.tmux.conf
```

メニューバーや管理画面から初めて移動するときに、macOS が iTerm の自動操作の許可を求める。

## 外し方

```sh
launchctl bootout "gui/$(id -u)/local.claude-sessions"
rm ~/Library/LaunchAgents/local.claude-sessions.plist ~/.config/swiftbar/claude-sessions.5s.sh ~/.claude/skills/session-sweep
```

`.tmux.conf` の `source-file` の行も消す。

## 壊れやすい所

Claude Code の非公開のファイルを読む。Claude Code を更新したあとで一覧がおかしくなったら、まずここを疑う。

- `~/.claude/sessions/<pid>.json`: tmux のペインと、状態が変わった時刻
- `~/.claude/projects/*/<session-id>.jsonl`: 会話の記録（公式の文書にも「内部形式で、版ごとに変わりうる」とある）
- `~/.claude/jobs/<id>/state.json`: background のセッション
- 入力欄が空かどうかは、ペインの画面（`❯` の行と罫線、案内文の薄字）から見ている

一覧そのものは、文書にある `claude agents --json` から取る。

## テスト

```sh
/usr/bin/python3 -I ~/.claude/claude-code-settings/tools/claude-sessions/test_claude_sessions.py
```

常駐のログは `~/Library/Logs/claude-sessions.log`。
