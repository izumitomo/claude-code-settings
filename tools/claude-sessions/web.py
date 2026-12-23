"""管理画面（http://127.0.0.1:47817/）と、3 秒ごとの一覧の更新（tmux の表示・SwiftBar 用のキャッシュ）。

起動: /usr/bin/python3 -I claude_sessions.py serve（ふだんは launchd が動かす）
受け付けは 127.0.0.1 だけ。Host を確かめ、操作（POST）には起動ごとの token を求める。
"""
from __future__ import annotations

import json
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import claude_sessions as cs

INTERVAL_S = 3
TOPIC_CHECK_S = 60  # 話題の作り直しが要るかを確かめる間隔（作り直すのは 1 時間に 1 回まで）
MAX_BODY = 10 * 1024

# ブラウザーのタブで見分けるための favicon。待ちの色（黄）の地に砂時計（メニューバーの ⏳ に合わせる）
FAVICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
<rect width="32" height="32" rx="7" fill="#f5b800"/>
<path fill="#1f2328" d="M8.5 5.5h15v3.5h-15zM8.5 23h15v3.5h-15zM10.5 9h11L16 16.5zM16 15.5L21.5 23h-11z"/>
</svg>
"""


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.snap = {"generated_at": 0, "sessions": []}
        self.wake = threading.Event()

    def get(self):
        with self.lock:
            return self.snap

    def set(self, snap):
        with self.lock:
            self.snap = snap


def refresher(state, painter, keeper):
    while True:
        try:
            snap = cs.snapshot()
            state.set(snap)
            cs.write_snapshot(snap)
            painter.apply(snap["sessions"], keeper.topics())
        except Exception as e:  # 一時的な失敗で常駐を止めない
            print(f"refresh failed: {e!r}", file=sys.stderr, flush=True)
        state.wake.wait(INTERVAL_S)
        state.wake.clear()


def topic_worker(state, keeper):
    """ペインの上端に出す「いまの話題」を作る。Haiku を待つ間も一覧の更新を止めないよう、別のスレッドで動かす。"""
    while True:
        try:
            snap = state.get()
            if snap["generated_at"] and keeper.update(snap["sessions"]):
                state.wake.set()
        except Exception as e:
            print(f"topic update failed: {e!r}", file=sys.stderr, flush=True)
        time.sleep(TOPIC_CHECK_S if state.get()["generated_at"] else INTERVAL_S)


def make_handler(state, token, port):
    class Handler(BaseHTTPRequestHandler):
        server_version = "claude-sessions"

        def log_message(self, fmt, *args):
            if not self.path.startswith("/api/sessions"):
                sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False))

        def do_GET(self):
            ok, why = cs.check_request("GET", self.headers, token, port)
            if not ok:
                return self._json(403, {"error": why})
            if self.path == "/" or self.path.startswith("/#"):
                return self._send(200, PAGE.replace("__TOKEN__", token), "text/html; charset=utf-8")
            if self.path == "/favicon.svg":
                return self._send(200, FAVICON, "image/svg+xml")
            if self.path == "/api/sessions":
                return self._json(200, state.get())
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            ok, why = cs.check_request("POST", self.headers, token, port)
            if not ok:
                return self._json(403, {"error": why})
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json(415, {"error": "json only"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._json(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._json(400, {"error": "bad json"})
            sid = str(body.get("session_id") or "")
            s = cs.find_session(sid) if sid else None
            if not s:
                return self._json(404, {"ok": False, "message": "セッションが見つかりません"})
            try:
                if self.path == "/api/jump":
                    return self._json(200, {"ok": cs.jump_to(s)})
                if self.path == "/api/propose":
                    text = cs.excerpt_for(s["session_id"])
                    if not text:
                        return self._json(200, {"ok": False, "message": "会話の記録が見つかりません"})
                    return self._json(200, {"ok": True, "name": cs.propose_name(text)})
                if self.path == "/api/hold":
                    ok, message = cs.set_hold(s, body.get("hold") is True)
                    state.wake.set()
                    return self._json(200, {"ok": ok, "message": message})
                if self.path == "/api/end":
                    result = cs.end_session(s["session_id"], body.get("name"), delete=body.get("delete") is True)
                    state.wake.set()
                    return self._json(200, result)
            except Exception as e:
                return self._json(500, {"ok": False, "message": str(e)})
            return self._json(404, {"error": "not found"})

    return Handler


def serve(port=cs.PORT):
    state = State()
    painter = cs.TmuxPainter()
    keeper = cs.TopicKeeper()
    token = secrets.token_urlsafe(24)
    threading.Thread(target=refresher, args=(state, painter, keeper), daemon=True).start()
    threading.Thread(target=topic_worker, args=(state, keeper), daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state, token, port))

    def stop(signum, frame):
        painter.clear()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"serving http://127.0.0.1:{port}/", file=sys.stderr, flush=True)
    httpd.serve_forever()
    time.sleep(0.2)
    return 0


PAGE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="token" content="__TOKEN__">
<title>Claude セッション</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<style>
  :root { --bg:#f7f7f5; --card:#fff; --fg:#1f2328; --muted:#6b7075; --line:#e4e4e0; --wait:#f5b800; --perm:#c026d3; --stale:#e5484d; --work:#8b949e; --hold:#7d8590; --accent:#2f6feb; }
  @media (prefers-color-scheme: dark) { :root { --bg:#16181b; --card:#1e2125; --fg:#e6e6e3; --muted:#9aa0a6; --line:#2c3036; --accent:#5b8def; --perm:#d946ef; } }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--fg); font:14px/1.5 -apple-system, "Hiragino Sans", sans-serif; }
  header { position:sticky; top:0; background:var(--bg); padding:16px 24px 12px; border-bottom:1px solid var(--line); display:flex; gap:16px; align-items:baseline; flex-wrap:wrap; z-index:1; }
  h1 { font-size:18px; margin:0; }
  .summary { color:var(--muted); }
  .summary b { color:var(--fg); }
  .summary .st { color:var(--stale); }
  .summary .pm { background:var(--perm); color:#fff; font-weight:600; padding:1px 8px; border-radius:4px; }
  header .spacer { flex:1; }
  main { padding:16px 24px 48px; display:grid; gap:10px; max-width:1100px; }
  .row { background:var(--card); border:1px solid var(--line); border-left:6px solid var(--wait); border-radius:8px; padding:12px 14px; display:grid; grid-template-columns:96px 1fr auto; gap:4px 16px; }
  .row.waiting { border-left-color:var(--perm); border-color:var(--perm); border-left-width:6px; background:color-mix(in srgb, var(--perm) 9%, var(--card)); }
  .row.waiting .waited { color:var(--perm); }
  .row.held { border-color:var(--line); border-left-color:var(--hold); background:var(--card); opacity:.8; }
  .row.held .waited { color:var(--muted); }
  .row.stale { border-left-color:var(--stale); }
  .row.working { border-left-color:var(--work); opacity:.65; }
  .waited { font-size:20px; font-weight:600; font-variant-numeric:tabular-nums; grid-row:span 3; }
  .row.stale .waited { color:var(--stale); }
  .badge { display:inline-block; font-size:12px; padding:0 6px; border-radius:4px; border:1px solid var(--line); color:var(--muted); margin-left:6px; vertical-align:1px; }
  .badge.perm { background:var(--perm); border-color:var(--perm); color:#fff; font-weight:600; }
  .badge.hold { background:var(--hold); border-color:var(--hold); color:#fff; }
  .name { font-weight:600; }
  .head { min-width:0; overflow-wrap:anywhere; }
  .where { color:var(--muted); font-size:12px; }
  .text { grid-column:2 / 4; color:var(--fg); white-space:pre-wrap; overflow:hidden; display:-webkit-box; -webkit-line-clamp:3; -webkit-box-orient:vertical; cursor:pointer; }
  .text.open { -webkit-line-clamp:unset; }
  .prompt { grid-column:2 / 4; color:var(--muted); font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .actions { display:flex; gap:6px; align-items:start; }
  button { white-space:nowrap; font:inherit; font-size:13px; padding:4px 10px; border-radius:6px; border:1px solid var(--line); background:var(--card); color:var(--fg); cursor:pointer; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
  button.danger { background:var(--stale); border-color:var(--stale); color:#fff; }
  button.danger-outline { color:var(--stale); }
  .confirm { flex:1; min-width:320px; }
  button:disabled { opacity:.5; cursor:default; }
  .editor { grid-column:2 / 4; display:flex; gap:6px; align-items:center; padding-top:6px; flex-wrap:wrap; }
  .editor input { font:inherit; padding:4px 8px; border-radius:6px; border:1px solid var(--line); background:var(--bg); color:var(--fg); min-width:320px; flex:1; }
  .msg { grid-column:2 / 4; font-size:13px; }
  .msg.ng { color:var(--stale); }
  .empty { color:var(--muted); padding:24px 0; }
  .section { color:var(--muted); font-size:12px; margin-top:8px; }
</style>
</head>
<body>
<header>
  <h1>Claude セッション</h1>
  <span class="summary" id="summary">読み込み中…</span>
  <span class="spacer"></span>
  <button id="bulk">3 日超の名前の案をまとめて作る</button>
</header>
<main id="list"></main>
<script>
const TOKEN = document.querySelector('meta[name=token]').content;
const editors = new Map();   // session_id -> {mode:'rename'|'delete'|'stop', name, busy, msg, ok, done}
let sessions = [];

function fmt(ms) {
  if (ms == null) return '–';
  let m = Math.floor(ms / 60000);
  if (m < 1) return '<1m';
  if (m < 60) return m + 'm';
  let h = Math.floor(m / 60); m %= 60;
  if (h < 24) return h + 'h' + String(m).padStart(2, '0') + 'm';
  return Math.floor(h / 24) + 'd' + (h % 24) + 'h';
}
const STATE_LABEL = { idle:'待ち', waiting:'確認待ち', working:'作業中', blocked:'background: 止まっている', done:'background: 完了', failed:'background: 失敗', stopped:'background: 停止' };

async function post(path, body) {
  const r = await fetch(path, { method:'POST', headers:{ 'Content-Type':'application/json', 'X-Token':TOKEN }, body:JSON.stringify(body) });
  const data = await r.json();
  // 常駐を動かし直すと token が替わる。操作はされていないので、読み込み直して新しい token にする
  if (r.status === 403 && data.error === 'token') {
    location.reload();
    return { ok:false, message:'常駐が動き直したので、ページを読み込み直します。もう一度操作してください' };
  }
  return data;
}
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
function button(label, cls, onclick, disabled) { const b = el('button', cls, label); b.onclick = onclick; b.disabled = !!disabled; return b; }

// 終える・削除の対象になるか（作業中・確認待ち・tmux の外の対話セッションは対象外）
function endable(s) {
  if (s.kind === 'background') return s.state !== 'working';
  return s.state === 'idle' && !!s.pane;
}

// 保留: 見たうえで置いておくと決めた待ち。会話が動く（待ち始めの時刻が変わる）と外れる
const flashes = new Map();
async function hold(s, on) {
  const r = await post('/api/hold', { session_id:s.session_id, hold:on });
  if (r.ok) flashes.delete(s.session_id); else flashes.set(s.session_id, r.message || '保留を切り替えられませんでした');
  await load();
}

async function openRename(s) {
  editors.set(s.session_id, { mode:'rename', name:'', busy:true, msg:'名前の案を作っています…', ok:true }); render();
  const r = await post('/api/propose', { session_id:s.session_id });
  const ed = editors.get(s.session_id);
  if (!ed || ed.mode !== 'rename') return;
  Object.assign(ed, { name: r.ok ? r.name : s.name, busy:false, msg: r.ok ? '' : r.message, ok:r.ok });
  render();
}
function openConfirm(s, mode) { editors.set(s.session_id, { mode, busy:false }); render(); }

async function run(s) {
  const ed = editors.get(s.session_id);
  if (!ed) return;
  const input = document.getElementById('name-' + s.session_id);
  const name = input ? input.value : '';
  Object.assign(ed, { name, busy:true, msg: ed.mode === 'delete' ? '削除しています…' : '終えています…', ok:true }); render();
  const r = await post('/api/end', { session_id:s.session_id, name, delete: ed.mode === 'delete' });
  Object.assign(ed, { busy:false, msg:r.message, ok:r.ok, done:r.ok });
  render(); setTimeout(load, 500);
}

function confirmText(s, mode) {
  if (mode === 'delete') {
    if (s.kind !== 'background') return 'このセッションを終えて、会話の記録をゴミ箱に移します。claude --resume では開けなくなります（ゴミ箱から戻せます）。';
    return s.has_record ? '止めて一覧から外し、会話の記録をゴミ箱に移します。claude --resume では開けなくなります（ゴミ箱から戻せます）。'
                        : '止めて一覧から外します。会話の記録はもう残っていません。';
  }
  return s.has_record ? '止めて一覧から外します。会話の記録は残り、claude --resume で開けます。'
                      : '止めて一覧から外します。会話の記録はもう残っていません。';
}

function row(s) {
  const ed = editors.get(s.session_id);
  // 確認待ちは 3 日を超えても確認待ちの色のまま（赤で上書きしない）。保留は 3 日を超えたら終える候補として赤
  const stale = s.stale && s.state !== 'working' && (s.state !== 'waiting' || s.held);
  const div = el('div', 'row ' + s.state + (s.held ? ' held' : '') + (stale ? ' stale' : ''));
  div.id = s.session_id;
  div.append(el('div', 'waited', s.state === 'working' ? '' : fmt(s.waited_ms)));
  const head = el('div', 'head');
  head.append(el('span', 'name', s.name));
  if (s.held) head.append(el('span', 'badge hold', '保留'));
  head.append(el('span', 'badge' + (s.state === 'waiting' && !s.held ? ' perm' : ''), STATE_LABEL[s.state] || s.state));
  if (s.waiting_for) head.append(el('span', 'badge', s.waiting_for));
  head.append(el('div', 'where', [s.location, s.pane ? 'tmux ' + s.tmux_session + ' ' + s.pane : (s.bg_id ? 'bg ' + s.bg_id : 'tmux の外')].join(' · ')));
  div.append(head);
  const actions = el('div', 'actions');
  if (s.pane) actions.append(button('移動', '', () => post('/api/jump', { session_id:s.session_id })));
  if (s.state !== 'working' && !ed) actions.append(button(s.held ? '保留を外す' : '保留', '', () => hold(s, !s.held)));
  if (endable(s) && !ed) {
    if (s.kind === 'background') actions.append(button('止めて一覧から外す…', '', () => openConfirm(s, 'stop')));
    else actions.append(button('名前を付けて終える…', '', () => openRename(s)));
    actions.append(button('削除…', 'danger-outline', () => openConfirm(s, 'delete')));
  }
  div.append(actions);
  if (s.last_text && s.state !== 'working') {
    const t = el('div', 'text', s.last_text);
    t.onclick = () => t.classList.toggle('open');
    div.append(t);
  }
  if (s.last_prompt && s.state !== 'working') div.append(el('div', 'prompt', '最後の依頼: ' + s.last_prompt.replace(/\s+/g, ' ')));
  if (flashes.has(s.session_id) && !ed) div.append(el('div', 'msg ng', flashes.get(s.session_id)));
  if (ed) {
    const box = el('div', 'editor');
    if (ed.mode === 'rename') {
      const input = el('input'); input.id = 'name-' + s.session_id; input.value = ed.name || ''; input.disabled = ed.busy || ed.done;
      input.oninput = () => { ed.name = input.value; };
      box.append(input, button('この名前で終える', 'primary', () => run(s), ed.busy || ed.done));
    } else {
      box.append(el('span', 'confirm', confirmText(s, ed.mode)));
      box.append(button(ed.mode === 'delete' ? '削除する' : '止めて一覧から外す', ed.mode === 'delete' ? 'danger' : 'primary', () => run(s), ed.busy || ed.done));
    }
    box.append(button(ed.done ? '閉じる' : 'やめる', '', () => { editors.delete(s.session_id); render(); }, ed.busy));
    div.append(box);
    if (ed.msg) div.append(el('div', 'msg' + (ed.ok ? '' : ' ng'), ed.msg));
  }
  return div;
}

function render() {
  const focused = document.activeElement && document.activeElement.id;
  const list = document.getElementById('list');
  list.replaceChildren();
  const active = sessions.filter(s => s.state !== 'working' && !s.held);
  const held = sessions.filter(s => s.state !== 'working' && s.held);
  const working = sessions.filter(s => s.state === 'working');
  if (!active.length) list.append(el('div', 'empty', held.length ? 'まだ見ていない待ちはありません。' : '止まって待っているセッションはありません。'));
  active.forEach(s => list.append(row(s)));
  // 終えたあとで一覧から消えたものも、結果が読めるように残す
  editors.forEach((ed, id) => { if (ed.done && !sessions.some(s => s.session_id === id)) { const d = el('div', 'row'); d.append(el('div', 'waited', '✓'), el('div', 'msg', ed.msg), button('閉じる', '', () => { editors.delete(id); render(); })); list.append(d); } });
  if (held.length) { list.append(el('div', 'section', '保留中（会話が動くと外れます）')); held.forEach(s => list.append(row(s))); }
  if (working.length) { list.append(el('div', 'section', '作業中')); working.forEach(s => list.append(row(s))); }
  if (focused) { const f = document.getElementById(focused); if (f) { f.focus(); if (f.setSelectionRange) f.setSelectionRange(f.value.length, f.value.length); } }
}

async function load() {
  try {
    const r = await fetch('/api/sessions'); const snap = await r.json();
    sessions = snap.sessions || [];
    const waiting = sessions.filter(s => s.state !== 'working');
    const active = waiting.filter(s => !s.held);
    const stale = waiting.filter(s => s.stale).length;
    const sum = document.getElementById('summary'); sum.replaceChildren();
    const perm = active.filter(s => s.state === 'waiting').length;
    if (perm) sum.append(el('span', 'pm', '確認待ち ' + perm + ' 件'), ' · ');
    sum.append('待ち ', el('b', '', String(active.length)), ' 件');
    if (stale) sum.append('（', el('span', 'st', '3 日超 ' + stale + ' 件'), '）');
    if (waiting.length > active.length) sum.append(' · 保留 ' + (waiting.length - active.length) + ' 件');
    sum.append(' · 作業中 ' + (sessions.length - waiting.length) + ' 件 · 更新 ' + new Date(snap.generated_at).toLocaleTimeString('ja-JP'));
    const typing = document.activeElement && document.activeElement.tagName === 'INPUT';
    if (!typing) render();
  } catch (e) { document.getElementById('summary').textContent = '常駐とつながりません'; }
}

document.getElementById('bulk').onclick = async () => {
  for (const s of sessions.filter(s => s.kind !== 'background' && s.stale && endable(s) && !editors.has(s.session_id))) await openRename(s);
};
load(); setInterval(load, 3000);
</script>
</body>
</html>
"""
