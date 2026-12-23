"""claude_sessions.py のテスト。実行: /usr/bin/python3 -I ~/work/claude-code-settings/tools/claude-sessions/test_claude_sessions.py"""
import contextlib
import http.client
import http.server
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
import xml.etree.ElementTree

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("claude_sessions", os.path.join(HERE, "claude_sessions.py"))
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

MIN = 60 * 1000
HOUR = 60 * MIN
DAY = 24 * HOUR
NOW = 1797500000000  # 2026-12-17 頃（ミリ秒）


def iso(ms):
    import datetime
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def human(text, ms):
    return {"type": "user", "isSidechain": False, "timestamp": iso(ms), "origin": {"kind": "human"},
            "promptSource": "typed", "message": {"role": "user", "content": text}}


def assistant(text, ms, stop="end_turn"):
    return {"type": "assistant", "isSidechain": False, "timestamp": iso(ms),
            "message": {"role": "assistant", "stop_reason": stop, "content": [{"type": "text", "text": text}]}}


class FmtDurationTest(unittest.TestCase):
    def test_under_a_minute(self):
        self.assertEqual(cs.fmt_duration(59 * 1000), "<1m")

    def test_minutes(self):
        self.assertEqual(cs.fmt_duration(5 * MIN), "5m")

    def test_hours_and_minutes(self):
        self.assertEqual(cs.fmt_duration(2 * HOUR + 5 * MIN), "2h05m")

    def test_days_and_hours(self):
        self.assertEqual(cs.fmt_duration(3 * DAY + 4 * HOUR + 30 * MIN), "3d4h")


class ParseTmuxTargetTest(unittest.TestCase):
    def test_parses_session_window_pane(self):
        self.assertEqual(cs.parse_tmux_target("1:@1.%5"), ("1", "@1", "%5"))

    def test_session_name_with_colon_is_kept(self):
        self.assertEqual(cs.parse_tmux_target("cs:test:@4.%11"), ("cs:test", "@4", "%11"))

    def test_missing_or_broken_is_none(self):
        self.assertIsNone(cs.parse_tmux_target(None))
        self.assertIsNone(cs.parse_tmux_target("garbage"))


class SummarizeEntriesTest(unittest.TestCase):
    def test_last_activity_text_prompt_and_title(self):
        entries = [
            {"type": "ai-title", "aiTitle": "自動の名前"},
            human("int に配備して", NOW - 3 * HOUR),
            assistant("配備しました。\n\n__SELF_REVIEW_COMPLETE__", NOW - 2 * HOUR),
            {"type": "custom-title", "customTitle": "付けた名前"},
        ]
        s = cs.summarize_entries(entries)
        self.assertEqual(s["last_activity"], NOW - 2 * HOUR)
        self.assertEqual(s["last_text"], "配備しました。")
        self.assertEqual(s["last_prompt"], "int に配備して")
        self.assertEqual(s["title"], "付けた名前")

    def test_idle_compaction_and_side_chains_are_not_activity(self):
        entries = [
            assistant("終わりました", NOW - 5 * HOUR),
            {"type": "system", "subtype": "informational", "timestamp": iso(NOW - HOUR)},
            {"type": "user", "isSidechain": False, "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
             "timestamp": iso(NOW - HOUR), "message": {"role": "user", "content": "This session is being continued"}},
            assistant("サブエージェントの返事", NOW - 30 * MIN) | {"isSidechain": True},
        ]
        s = cs.summarize_entries(entries)
        self.assertEqual(s["last_activity"], NOW - 5 * HOUR)
        self.assertEqual(s["last_text"], "終わりました")

    def test_compact_summary_alone_is_not_activity(self):
        entries = [
            assistant("終わりました", NOW - 5 * HOUR),
            {"type": "user", "isSidechain": False, "isCompactSummary": True, "timestamp": iso(NOW - HOUR),
             "message": {"role": "user", "content": "This session is being continued"}},
        ]
        self.assertEqual(cs.summarize_entries(entries)["last_activity"], NOW - 5 * HOUR)

    def test_tool_results_are_not_human_prompts(self):
        entries = [
            human("調べて", NOW - 2 * HOUR),
            {"type": "user", "isSidechain": False, "timestamp": iso(NOW - HOUR),
             "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}},
        ]
        s = cs.summarize_entries(entries)
        self.assertEqual(s["last_prompt"], "調べて")
        self.assertEqual(s["last_activity"], NOW - HOUR)

    def test_ai_title_is_used_without_custom_title(self):
        s = cs.summarize_entries([{"type": "ai-title", "aiTitle": "自動の名前"}])
        self.assertEqual(s["title"], "自動の名前")
        self.assertIsNone(s["last_activity"])


class ReadTailTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "t.jsonl")

    def test_drops_the_cut_first_line_and_broken_lines(self):
        with open(self.path, "w") as f:
            f.write(json.dumps({"type": "first", "pad": "x" * 200}) + "\n")
            f.write("{broken\n")
            f.write(json.dumps({"type": "last"}) + "\n")
        entries = cs.read_tail_entries(self.path, max_bytes=60)
        self.assertEqual([e["type"] for e in entries], ["last"])

    def test_reads_whole_small_file(self):
        with open(self.path, "w") as f:
            f.write(json.dumps({"type": "a"}) + "\n" + json.dumps({"type": "b"}) + "\n")
        self.assertEqual([e["type"] for e in cs.read_tail_entries(self.path, max_bytes=10000)], ["a", "b"])


def interactive(sid, status, name="名前", pid=100, cwd="/Users/yu/src/cht/CHTalent", **extra):
    d = {"pid": pid, "cwd": cwd, "kind": "interactive", "startedAt": NOW - DAY, "sessionId": sid,
         "name": name, "status": status}
    d.update(extra)
    return d


def registry(sid, tmux="1:@1.%5", status_updated=NOW - 10 * MIN, pid=100):
    return {"pid": pid, "sessionId": sid, "tmux": tmux, "statusUpdatedAt": status_updated}


class BuildSessionsTest(unittest.TestCase):
    def build(self, agents, reg, infos=None, jobs=None, holds=None):
        infos = infos or {}
        return cs.build_sessions(agents, reg, lambda sid: infos.get(sid, cs.EMPTY_INFO),
                                 lambda bg_id, config_dir: (jobs or {}).get(bg_id), NOW, holds=holds)

    def test_hold_lasts_until_the_conversation_moves(self):
        info = {"a": dict(cs.EMPTY_INFO, last_activity=NOW - HOUR)}
        held = self.build([interactive("a", "idle")], {"a": registry("a")}, info,
                          holds={"a": {"at": NOW - MIN, "basis": NOW - HOUR}})
        self.assertTrue(held[0]["held"])
        self.assertEqual(held[0]["since"], NOW - HOUR)
        moved = self.build([interactive("a", "idle")], {"a": registry("a")}, info,
                           holds={"a": {"at": NOW - 2 * HOUR, "basis": NOW - 3 * HOUR}})
        self.assertFalse(moved[0]["held"])

    def test_confirmation_can_be_held(self):
        out = self.build([interactive("p", "waiting")], {"p": registry("p", status_updated=NOW - 5 * MIN)},
                         holds={"p": {"at": NOW - MIN, "basis": NOW - 5 * MIN}})
        self.assertTrue(out[0]["held"])

    def test_working_is_never_held(self):
        out = self.build([interactive("w", "busy")], {"w": registry("w")}, holds={"w": {"at": NOW, "basis": None}})
        self.assertFalse(out[0]["held"])

    def test_held_comes_after_unheld_and_before_working(self):
        out = self.build([interactive("hp", "waiting"), interactive("i", "idle"), interactive("w", "busy")],
                         {"hp": registry("hp", status_updated=NOW - MIN), "i": registry("i", status_updated=NOW - MIN),
                          "w": registry("w")},
                         holds={"hp": {"at": NOW, "basis": NOW - MIN}})
        self.assertEqual([s["session_id"] for s in out], ["i", "hp", "w"])

    def test_idle_waits_since_last_conversation(self):
        out = self.build([interactive("a", "idle")], {"a": registry("a", status_updated=NOW - MIN)},
                         {"a": dict(cs.EMPTY_INFO, last_activity=NOW - 4 * DAY, last_text="お返事を待っています")})
        s = out[0]
        self.assertEqual(s["state"], "idle")
        self.assertEqual(s["waited_ms"], 4 * DAY)
        self.assertTrue(s["stale"])
        self.assertEqual(s["pane"], "%5")
        self.assertEqual(s["tmux_session"], "1")
        self.assertEqual(s["last_text"], "お返事を待っています")

    def test_idle_without_transcript_falls_back_to_status_time(self):
        out = self.build([interactive("a", "idle")], {"a": registry("a", status_updated=NOW - 7 * MIN)})
        self.assertEqual(out[0]["waited_ms"], 7 * MIN)
        self.assertFalse(out[0]["stale"])

    def test_waiting_counts_from_status_change(self):
        out = self.build([interactive("a", "waiting", waitingFor="permission prompt")],
                         {"a": registry("a", status_updated=NOW - 3 * MIN)},
                         {"a": dict(cs.EMPTY_INFO, last_activity=NOW - DAY)})
        self.assertEqual(out[0]["state"], "waiting")
        self.assertEqual(out[0]["waiting_for"], "permission prompt")
        self.assertEqual(out[0]["waited_ms"], 3 * MIN)

    def test_busy_is_working_and_sorted_last(self):
        out = self.build([interactive("w", "busy"), interactive("i", "idle")],
                         {"w": registry("w"), "i": registry("i")})
        self.assertEqual([s["session_id"] for s in out], ["i", "w"])
        self.assertEqual(out[1]["state"], "working")
        self.assertIsNone(out[1]["waited_ms"])

    def test_confirmation_comes_first(self):
        """権限などの確認待ちは、待ち時間が短くても先頭に出す（手が止まっているので一番もったいない）。"""
        out = self.build([interactive("idle", "idle"), interactive("perm", "waiting")],
                         {"idle": registry("idle", status_updated=NOW - DAY),
                          "perm": registry("perm", status_updated=NOW - MIN)})
        self.assertEqual([s["session_id"] for s in out], ["perm", "idle"])

    def test_longest_wait_first(self):
        out = self.build([interactive("short", "idle"), interactive("long", "idle")],
                         {"short": registry("short", status_updated=NOW - MIN),
                          "long": registry("long", status_updated=NOW - HOUR)})
        self.assertEqual([s["session_id"] for s in out], ["long", "short"])

    def test_background_uses_job_update_time(self):
        bg = {"id": "b407dfe2", "cwd": "/x", "kind": "background", "startedAt": NOW - 90 * DAY,
              "sessionId": "b407dfe2-full", "name": "理想像", "state": "blocked"}
        out = self.build([bg], {}, jobs={"b407dfe2": {"updatedAt": NOW - 70 * DAY, "detail": "API Error"}})
        s = out[0]
        self.assertEqual(s["kind"], "background")
        self.assertEqual(s["state"], "blocked")
        self.assertEqual(s["bg_id"], "b407dfe2")
        self.assertEqual(s["waited_ms"], 70 * DAY)
        self.assertEqual(s["last_text"], "API Error")
        self.assertTrue(s["stale"])

    def test_has_record(self):
        out = self.build([interactive("a", "idle"), interactive("b", "idle")], {"a": registry("a"), "b": registry("b")},
                         {"a": dict(cs.EMPTY_INFO, has_record=True)})
        by_id = {s["session_id"]: s for s in out}
        self.assertTrue(by_id["a"]["has_record"])
        self.assertFalse(by_id["b"]["has_record"])

    def test_name_falls_back_to_transcript_title(self):
        a = interactive("a", "idle")
        del a["name"]
        out = self.build([a], {"a": registry("a")}, {"a": dict(cs.EMPTY_INFO, title="記録の名前")})
        self.assertEqual(out[0]["name"], "記録の名前")

    def test_naming_calls_are_not_listed(self):
        """名前や話題を作るために動かす claude -p は、動いている間だけ一覧に出てしまうので外す。"""
        out = self.build([interactive("n", "busy", cwd=cs.NAMING_DIR), interactive("a", "idle")],
                         {"n": registry("n"), "a": registry("a")})
        self.assertEqual([s["session_id"] for s in out], ["a"])

    def test_worktree_location(self):
        out = self.build([interactive("a", "idle", cwd="/Users/yu/src/cht/CHTalent/.claude/worktrees/deploy-int")],
                         {"a": registry("a")})
        self.assertEqual(out[0]["location"], "CHTalent:deploy-int")


def sess(sid, state="idle", waited=HOUR, pane="%5", tmux_session="1", name="名前", kind="interactive", stale=False):
    return {"session_id": sid, "state": state, "waited_ms": None if state == "working" else waited, "pane": pane,
            "tmux_session": tmux_session, "name": name, "kind": kind, "stale": stale, "waiting_for": None}


class RenderTest(unittest.TestCase):
    def test_status_line_lists_waiting_sessions_longest_first(self):
        line = cs.render_status_line([sess("a", waited=3 * DAY, stale=True, name="古い#名前", tmux_session="2"),
                                      sess("b", waited=5 * MIN, name="新しい"),
                                      sess("c", state="working")])
        self.assertIn("2件", line)
        self.assertLess(line.index("古い"), line.index("新しい"))
        self.assertIn("3d0h 2 古い", line)  # 待ち時間・tmux のセッション・名前の間に空白
        self.assertNotIn("#名前", line)  # tmux の書式として解釈させない
        self.assertIn("colour196", line)  # 3 日超は赤

    def test_status_line_when_nothing_waits(self):
        self.assertEqual(cs.render_status_line([sess("c", state="working")]), "Claude: 待ちなし")

    def test_status_line_highlights_confirmation(self):
        line = cs.render_status_line([sess("p", state="waiting", waited=MIN, name="確認"),
                                      sess("o", waited=4 * DAY, stale=True, name="古い")])
        self.assertIn("確認待ち 1", line)
        item = line[line.index("1m"):]
        self.assertTrue(line[:line.index("1m")].endswith(f"#[fg={cs.PERM_FG},bg={cs.PERM_BG},bold] "))
        self.assertIn("#[default]", item)

    def test_confirmation_color_is_kept_when_stale(self):
        labels = cs.pane_labels([sess("p", state="waiting", waited=4 * DAY, stale=True, pane="%5")])
        self.assertEqual((labels["%5"]["fg"], labels["%5"]["bg"]), (cs.PERM_FG, cs.PERM_BG))

    def test_status_line_leaves_held_out_and_counts_them(self):
        line = cs.render_status_line([sess("i", waited=MIN, name="見ていない"),
                                      dict(sess("h", waited=HOUR, name="置いておく"), held=True)])
        self.assertIn("⏳ 1件", line)
        self.assertNotIn("置いておく", line)
        self.assertIn("保留 1", line)

    def test_status_line_with_only_held(self):
        line = cs.render_status_line([dict(sess("h", waited=HOUR), held=True)])
        self.assertIn("待ちなし", line)
        self.assertIn("保留 1", line)

    def test_held_pane_labels(self):
        labels = cs.pane_labels([dict(sess("a", waited=2 * HOUR, pane="%5"), held=True),
                                 dict(sess("b", state="waiting", waited=3 * MIN, pane="%6"), held=True),
                                 dict(sess("c", waited=4 * DAY, stale=True, pane="%7"), held=True),
                                 dict(sess("d", state="waiting", waited=4 * DAY, stale=True, pane="%8"), held=True)])
        self.assertEqual(labels["%5"]["text"], "保留 2h00m")
        self.assertEqual(labels["%5"]["bg"], cs.HOLD_BG)
        self.assertEqual(labels["%6"]["text"], "保留・確認待ち 3m")
        self.assertEqual(labels["%7"]["bg"], "colour196")  # 3 日超は終える候補として赤
        self.assertEqual(labels["%8"]["bg"], "colour196")  # 保留にした確認待ちも同じ

    def test_pane_labels(self):
        labels = cs.pane_labels([sess("a", waited=2 * HOUR + 12 * MIN, pane="%5"),
                                 sess("b", state="working", pane="%6"),
                                 sess("c", state="waiting", waited=3 * MIN, pane="%7"),
                                 sess("d", waited=4 * DAY, stale=True, pane="%8"),
                                 sess("e", pane=None)])
        self.assertEqual(labels["%5"]["text"], "待ち 2h12m")
        self.assertEqual(labels["%6"]["text"], "作業中")
        self.assertEqual(labels["%7"]["text"], "確認待ち 3m")
        self.assertEqual(labels["%8"]["bg"], "colour196")
        self.assertEqual(set(labels), {"%5", "%6", "%7", "%8"})


RULE = "\x1b[38;5;244m" + "─" * 40


class TopicTest(unittest.TestCase):
    def topic_sess(self, sid, pane="%5", activity=NOW - MIN, has_record=True):
        return dict(sess(sid, pane=pane), last_activity=activity, has_record=has_record)

    def due(self, sessions, topics):
        return [s["session_id"] for s in cs.topics_due(sessions, topics, NOW)]

    def test_new_session_with_record_is_due(self):
        self.assertEqual(self.due([self.topic_sess("a")], {}), ["a"])

    def test_without_pane_or_record_is_not_due(self):
        self.assertEqual(self.due([self.topic_sess("a", pane=None), self.topic_sess("b", has_record=False)], {}), [])

    def test_redone_hourly_only_when_conversation_moved(self):
        moved = {"topic": "古い話題", "at": NOW - 61 * MIN, "basis": NOW - 2 * HOUR}
        recent = {"topic": "古い話題", "at": NOW - 30 * MIN, "basis": NOW - 2 * HOUR}
        still = {"topic": "古い話題", "at": NOW - 3 * HOUR, "basis": NOW - MIN}
        self.assertEqual(self.due([self.topic_sess("a")], {"a": moved}), ["a"])
        self.assertEqual(self.due([self.topic_sess("a")], {"a": recent}), [])
        self.assertEqual(self.due([self.topic_sess("a")], {"a": still}), [])

    def test_without_topic_retried_after_ten_minutes(self):
        none = {"topic": None, "at": NOW - 11 * MIN, "basis": 0}
        self.assertEqual(self.due([self.topic_sess("a")], {"a": none}), ["a"])
        self.assertEqual(self.due([self.topic_sess("a")], {"a": dict(none, at=NOW - 5 * MIN)}), [])

    def keeper(self, make, path=None):
        self.tmp = tempfile.mkdtemp()
        return cs.TopicKeeper(path or os.path.join(self.tmp, "topics.json"), make=make, now=lambda: NOW)

    def test_update_stores_topic_and_persists(self):
        k = self.keeper(lambda s, prev: "いまの話題")
        k.update([self.topic_sess("a", activity=NOW - 2 * MIN)])
        self.assertEqual(k.topics()["a"], "いまの話題")
        again = cs.TopicKeeper(k.path, make=lambda s, prev: self.fail("作り直さない"), now=lambda: NOW)
        again.update([self.topic_sess("a", activity=NOW - 2 * MIN)])
        self.assertEqual(again.topics()["a"], "いまの話題")

    def test_failure_keeps_previous_topic(self):
        k = self.keeper(lambda s, prev: "最初の話題")
        k.update([self.topic_sess("a", activity=NOW - 3 * HOUR)])

        def broken(s, prev):
            raise RuntimeError("API Error")

        later = cs.TopicKeeper(k.path, make=broken, now=lambda: NOW + 2 * HOUR)
        later.update([self.topic_sess("a", activity=NOW + HOUR)])
        self.assertEqual(later.topics()["a"], "最初の話題")
        self.assertEqual(cs.topics_due([self.topic_sess("a", activity=NOW + HOUR)], later.entries, NOW + 2 * HOUR), [])
        # 失敗したときは、会話が動かなくても 1 時間後に作り直す
        self.assertEqual(len(cs.topics_due([self.topic_sess("a", activity=NOW + HOUR)], later.entries, NOW + 3 * HOUR)), 1)

    def test_empty_excerpt_is_not_retried_until_conversation_moves(self):
        k = self.keeper(lambda s, prev: None)
        k.update([self.topic_sess("a", activity=NOW - MIN)])
        self.assertNotIn("a", k.topics())
        self.assertEqual(cs.topics_due([self.topic_sess("a", activity=NOW - MIN)], k.entries, NOW + HOUR), [])

    def test_forgets_ended_sessions_after_a_week(self):
        k = self.keeper(lambda s, prev: "話題")
        k.entries = {"gone": {"topic": "x", "at": NOW - 8 * DAY, "basis": 0},
                     "live": {"topic": "z", "at": NOW - 8 * DAY, "basis": NOW},
                     "recent": {"topic": "y", "at": NOW - DAY, "basis": 0}}
        k.update([self.topic_sess("live", activity=NOW)])
        self.assertEqual(set(k.entries), {"live", "recent"})
        self.assertEqual(k.topics()["live"], "z")  # 作り直さずに残す

    def test_previous_topic_is_passed_on(self):
        seen = []
        k = self.keeper(lambda s, prev: seen.append(prev) or "二つ目")
        k.entries = {"a": {"topic": "一つ目", "at": NOW - 2 * HOUR, "basis": NOW - 3 * HOUR}}
        k.update([self.topic_sess("a", activity=NOW - MIN)])
        self.assertEqual(seen, ["一つ目"])
        self.assertEqual(k.topics()["a"], "二つ目")

    def test_pane_labels_carry_topic(self):
        labels = cs.pane_labels([sess("a", pane="%5"), sess("b", pane="%6")], {"a": "いまの話題"})
        self.assertEqual(labels["%5"]["topic"], "いまの話題")
        self.assertEqual(labels["%6"]["topic"], "")

    def test_painter_writes_topic(self):
        calls = []

        def tmux(args):
            calls.append(args)
            return "%5\n" if args[0] == "list-panes" else ""

        cs.TmuxPainter(tmux).apply([sess("a", pane="%5")], {"a": "話題#1"})
        self.assertIn(["set-option", "-p", "-t", "%5", "@claude_topic", "話題＃1"], calls)

    def test_topic_prompt_is_passed_to_haiku(self):
        calls = []

        def run(cmd, stdin, cwd):
            calls.append(cmd)
            return json.dumps({"result": "話題", "is_error": False})

        cs.propose_name("抜粋", run=run, cwd="/tmp/x", prompt=cs.TOPIC_PROMPT)
        self.assertEqual(calls[0][calls[0].index("--system-prompt") + 1], cs.TOPIC_PROMPT)


class HoldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.path = os.path.join(self.tmp, "holds.json")

    def test_set_and_clear(self):
        s = dict(sess("a"), since=NOW - HOUR, held=False)
        ok, _ = cs.set_hold(s, True, path=self.path, now=NOW)
        self.assertTrue(ok)
        self.assertEqual(cs.load_holds(self.path), {"a": {"at": NOW, "basis": NOW - HOUR}})
        ok, _ = cs.set_hold(dict(s, held=True), False, path=self.path, now=NOW)
        self.assertTrue(ok)
        self.assertEqual(cs.load_holds(self.path), {})

    def test_working_cannot_be_held(self):
        ok, message = cs.set_hold(dict(sess("w", state="working"), since=None), True, path=self.path, now=NOW)
        self.assertFalse(ok)
        self.assertIn("作業中", message)
        self.assertEqual(cs.load_holds(self.path), {})

    def test_forgets_old_holds_when_writing(self):
        cs.write_json(self.path, {"old": {"at": NOW - 31 * DAY, "basis": 1}, "keep": {"at": NOW - DAY, "basis": 2}})
        cs.set_hold(dict(sess("a"), since=NOW), True, path=self.path, now=NOW)
        self.assertEqual(set(cs.load_holds(self.path)), {"keep", "a"})

    def test_toggle_by_pane(self):
        snap = {"sessions": [dict(sess("a", pane="%5"), since=NOW - HOUR, held=False)]}
        ok, message = cs.toggle_hold_pane("%5", snap, path=self.path, now=NOW)
        self.assertTrue(ok)
        self.assertIn("保留にしました", message)
        snap["sessions"][0]["held"] = True
        ok, message = cs.toggle_hold_pane("%5", snap, path=self.path, now=NOW)
        self.assertIn("保留を外しました", message)
        self.assertEqual(cs.load_holds(self.path), {})

    def test_toggle_pane_without_session(self):
        ok, message = cs.toggle_hold_pane("%9", {"sessions": []}, path=self.path, now=NOW)
        self.assertFalse(ok)


class InputBoxTest(unittest.TestCase):
    def test_empty(self):
        self.assertTrue(cs.input_box_empty("\n".join(["⏺ 終わりました", RULE, "\x1b[39m❯\xa0", RULE, "  🤖 Opus"])))

    def test_placeholder_counts_as_empty(self):
        cap = "\n".join([RULE, '\x1b[39m❯\xa0\x1b[2mTry "create a util logging.py that…"\x1b[0m', RULE])
        self.assertTrue(cs.input_box_empty(cap))

    def test_draft_is_not_empty(self):
        self.assertFalse(cs.input_box_empty("\n".join([RULE, "\x1b[39m❯\xa0abc", RULE])))

    def test_multiline_draft_is_not_empty(self):
        self.assertFalse(cs.input_box_empty("\n".join([RULE, "\x1b[39m❯\xa0", "  2 行目", RULE])))

    def test_past_prompt_echo_is_ignored(self):
        cap = "\n".join(["❯ /rename 古い名前", "  ⎿  Session renamed", RULE, "\x1b[39m❯\xa0", RULE])
        self.assertTrue(cs.input_box_empty(cap))

    def test_no_box_is_unknown(self):
        self.assertIsNone(cs.input_box_empty("Do you want to proceed?\n❯ 1. Yes"))


class SanitizeNameTest(unittest.TestCase):
    def test_strips_quotes_newlines_and_tmux_specials(self):
        self.assertEqual(cs.sanitize_name("「int 配備;\nの確認」"), "int 配備 の確認")

    def test_truncates(self):
        self.assertEqual(len(cs.sanitize_name("あ" * 100)), 40)

    def test_empty_is_error(self):
        with self.assertRaises(ValueError):
            cs.sanitize_name(" \n「」 ")


class ProposeNameTest(unittest.TestCase):
    def test_calls_haiku_without_hooks_tools_or_persistence(self):
        calls = []

        def run(cmd, stdin, cwd):
            calls.append((cmd, stdin, cwd))
            return json.dumps({"result": "「int 配備の確認」", "is_error": False})

        self.assertEqual(cs.propose_name("会話の抜粋", run=run, cwd="/tmp/x"), "int 配備の確認")
        cmd, stdin, cwd = calls[0]
        for flag in ("-p", "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(json.loads(cmd[cmd.index("--settings") + 1]), {"disableAllHooks": True})
        self.assertEqual(stdin, "会話の抜粋")
        self.assertEqual(cwd, "/tmp/x")

    def test_error_result_raises(self):
        with self.assertRaises(RuntimeError):
            cs.propose_name("x", run=lambda c, s, w: json.dumps({"result": "API Error", "is_error": True}), cwd="/tmp")


class NamingExcerptTest(unittest.TestCase):
    def test_has_first_and_recent_prompts_and_last_reply(self):
        head = [human("最初の依頼", NOW - 5 * HOUR), assistant("了解", NOW - 5 * HOUR)]
        tail = [human("次の依頼", NOW - 2 * HOUR), assistant("済みました。返事を待っています", NOW - HOUR)]
        text = cs.naming_excerpt(head, tail)
        self.assertIn("最初の依頼", text)
        self.assertIn("次の依頼", text)
        self.assertIn("返事を待っています", text)

    def test_is_bounded(self):
        head = [human("あ" * 10000, NOW)]
        self.assertLessEqual(len(cs.naming_excerpt(head, [], limit=2000)), 2100)


def write_jsonl(test, entries):
    tmp = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, tmp)
    path = os.path.join(tmp, "s.jsonl")
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n")
    return path


class ThemeTest(unittest.TestCase):
    """ペインの名前は「このセッションが主に取り組んでいること」。短い返事は材料にしない。"""

    def test_long_prompts_skip_short_replies_and_repeats(self):
        a, b = "tmux のペインと Claude のセッションを再起動のあとに戻したい", "復元のときに zsh の履歴へテスト行が残るのを直してほしい"
        path = write_jsonl(self, [human(a, NOW - 5 * HOUR), assistant("了解", NOW - 5 * HOUR),
                                  human("はい", NOW - 4 * HOUR), human("pushして", NOW - 3 * HOUR),
                                  human(a, NOW - 2 * HOUR), human(b, NOW - HOUR), assistant("直しました", NOW - MIN)])
        self.assertEqual(cs.long_prompts(path), [a, b])

    def test_excerpt_has_first_and_newest_long_prompts(self):
        prompts = ["最初の依頼 " + "あ" * 30] + [f"依頼 {i} " + "い" * 30 for i in range(1, 11)]
        text = cs.theme_excerpt(prompts, "最後の発言 " + "う" * 400, "今の名前", budget=200)
        self.assertIn("今の名前: 今の名前", text)
        self.assertIn("最初の依頼", text)
        self.assertIn("依頼 10", text)
        self.assertIn("依頼 9", text)
        self.assertIn("依頼 7 ", text)
        self.assertNotIn("依頼 6 ", text)  # 予算（200 字）で 4 件まで
        self.assertIn("途中は省略", text)
        self.assertLess(text.index("依頼 9"), text.index("依頼 10"))  # 古い順
        self.assertNotIn("う" * 250, text)  # 最後の発言は冒頭だけ

    def test_excerpt_caps_recent_prompts(self):
        prompts = [f"依頼 {i:02d} " + "い" * 30 for i in range(30)]
        text = cs.theme_excerpt(prompts, "", "名前")
        self.assertEqual(text.count("\n- "), 1 + cs.THEME_RECENT_MAX)

    def test_clean_topic(self):
        self.assertEqual(cs.clean_topic("セッション管理の仕組みづくり（未返信・放置セッションの検出と整理）"), "セッション管理の仕組みづくり")
        self.assertEqual(cs.clean_topic("「tmux の復元」"), "tmux の復元")
        self.assertEqual(cs.clean_topic("「tmux の復元（手順の整備）」"), "tmux の復元")
        self.assertIsNone(cs.clean_topic("Claude Codeセッションの名前を生成する係として、このタスクだけを行います"))
        self.assertIsNone(cs.clean_topic(""))
        # 英字は全角の半分の幅なので、字数ではなく表示の幅で測る
        self.assertEqual(cs.clean_topic("Claude/Codex間のagents・skills整理"), "Claude/Codex間のagents・skills整理")

    def test_peer_session_messages_are_not_human_prompts(self):
        e = {"type": "user", "isSidechain": False, "timestamp": iso(NOW), "userType": "external",
             "message": {"role": "user", "content": "Another Claude session sent a message: <teammate-message teammate_id=\"x\">{}</teammate-message>"}}
        self.assertFalse(cs.is_human_prompt(e))
        e["message"]["content"] = "origin の無い古い形式の、人が打った依頼"
        self.assertTrue(cs.is_human_prompt(e))

    def test_make_topic_passes_previous_name_and_rejects_long_names(self):
        path = write_jsonl(self, [human("tmux のペインと Claude のセッションを再起動のあとに戻したい", NOW - HOUR),
                                  assistant("戻せるようにしました", NOW - MIN)])
        calls = []

        def run(result):
            def _run(cmd, stdin, cwd):
                calls.append((cmd, stdin))
                return json.dumps({"result": result, "is_error": False})
            return _run

        s = dict(sess("a"), name="Claude の付けた名前")
        self.assertEqual(cs.make_topic(s, "前の名前", path=path, run=run("tmux の復元"), cwd="/tmp"), "tmux の復元")
        cmd, stdin = calls[0]
        self.assertIn("今の名前: 前の名前", stdin)
        self.assertEqual(cmd[cmd.index("--system-prompt") + 1], cs.TOPIC_PROMPT)
        self.assertIn("今の名前: Claude の付けた名前", (cs.make_topic(s, None, path=path, run=run("x"), cwd="/tmp"), calls[1][1])[1])
        with self.assertRaises(RuntimeError):
            cs.make_topic(s, "前の名前", path=path, run=run("あ" * 30), cwd="/tmp")

    def test_make_topic_without_long_prompts(self):
        path = write_jsonl(self, [human("はい", NOW - HOUR)])
        self.assertIsNone(cs.make_topic(dict(sess("a")), None, path=path, run=lambda *a: self.fail("呼ばない"), cwd="/tmp"))


class TranscriptCacheTest(unittest.TestCase):
    def test_keeps_last_prompt_beyond_the_tail(self):
        """ツールの出力が大きいと、最後の依頼が末尾の読み取り範囲より手前になる。一度見つけたら覚えておく。"""
        path = write_jsonl(self, [human("最初の依頼", NOW - 2 * HOUR), human("直近の依頼", NOW - HOUR),
                                  assistant("x" * 3000, NOW - MIN)])
        cache = cs.TranscriptCache(tail=1000, tail_max=100000)
        cache.paths["s"] = path
        self.assertEqual(cache.info("s")["last_prompt"], "直近の依頼")
        cache.tail_max = 1000  # もう広げて読めなくても、覚えている
        with open(path, "a") as f:
            f.write(json.dumps(assistant("y" * 3000, NOW), ensure_ascii=False) + "\n")
        self.assertEqual(cache.info("s")["last_prompt"], "直近の依頼")
        with open(path, "a") as f:
            f.write(json.dumps(human("新しい依頼", NOW), ensure_ascii=False) + "\n")
        self.assertEqual(cache.info("s")["last_prompt"], "新しい依頼")


class ExcerptForTest(unittest.TestCase):
    def test_reads_further_back_when_tail_has_no_prompt(self):
        """ツールの出力が大きいと、直近の依頼が末尾の読み取り範囲より手前になる。そのときは広げて読む。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "s.jsonl")
        entries = [human("最初の依頼", NOW - 5 * HOUR), assistant("了解", NOW - 5 * HOUR),
                   human("直近の依頼", NOW - HOUR), assistant("長い出力 " + "x" * 3000, NOW - MIN)]
        with open(path, "w") as f:
            f.write("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n")
        text = cs.excerpt_for("s", path=path, tail_sizes=(1000, 100000))
        self.assertIn("直近の依頼", text)


class FakeTmux:
    """tmux の呼び出しを記録する。capture の返り値と、送ったキーに応じた副作用を差し替えられる。"""

    def __init__(self, capture):
        self.calls = []
        self.capture = capture
        self.panes = {"%5"}

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "capture-pane":
            return self.capture
        if args[0] == "display-message":
            return "%5" if "%5" in self.panes else ""
        return ""

    def sent(self):
        return [a for a in self.calls if a[0] == "send-keys"]


EMPTY_BOX = "\n".join([RULE, "\x1b[39m❯\xa0", RULE])


class EndSessionTest(unittest.TestCase):
    def setUp(self):
        self.state = {"name": "古い名前", "alive": True}
        self.session = dict(sess("a", waited=4 * DAY, stale=True), pid=100)
        self.records = {"a": ["/p/a.jsonl", "/p/a"], "b": ["/p/b.jsonl"]}
        self.trashed = []
        self.spawned = []

    def deps(self, tmux, session=None, current_pane=None, on_send=None):
        session = session or self.session
        state = self.state

        def tmux_run(args):
            out = tmux(args)
            if args[0] == "send-keys" and on_send:
                on_send(args)
            return out

        return cs.EndDeps(
            find_session=lambda sid: dict(session, name=state["name"]) if state["alive"] else None,
            tmux=tmux_run,
            pid_alive=lambda pid: state["alive"],
            sleep=lambda s: None,
            current_pane=current_pane,
            run=lambda cmd: "",
            timeout_s=1,
            transcript_paths=lambda sid: self.records.get(sid, []),
            trash=lambda path: self.trashed.append(path),
            spawn=lambda cmd: self.spawned.append(cmd),
        )

    def default_on_send(self, args):
        if args[-1] == "Enter":
            typed = [a[-1] for a in self.tmux_calls_typed]
            if typed and typed[-1].startswith("/rename "):
                self.state["name"] = typed[-1][len("/rename "):]
            elif typed and typed[-1] == "/exit":
                self.state["alive"] = False

    def test_renames_then_exits(self):
        tmux = FakeTmux(EMPTY_BOX)
        self.tmux_calls_typed = []

        def on_send(args):
            if "-l" in args:
                self.tmux_calls_typed.append(args)
            self.default_on_send(args)

        result = cs.end_session("a", "新しい名前", self.deps(tmux, on_send=on_send))
        self.assertTrue(result["ok"], result)
        sent = tmux.sent()
        self.assertEqual(sent[0], ["send-keys", "-t", "%5", "-l", "--", "/rename 新しい名前"])
        self.assertEqual(sent[1], ["send-keys", "-t", "%5", "Enter"])
        self.assertEqual(sent[2], ["send-keys", "-t", "%5", "-l", "--", "/exit"])
        self.assertEqual(sent[3], ["send-keys", "-t", "%5", "Enter"])

    def test_does_not_exit_when_rename_is_not_confirmed(self):
        tmux = FakeTmux(EMPTY_BOX)
        result = cs.end_session("a", "新しい名前", self.deps(tmux))
        self.assertFalse(result["ok"])
        self.assertNotIn(["send-keys", "-t", "%5", "-l", "--", "/exit"], tmux.sent())

    def test_refuses_when_working(self):
        tmux = FakeTmux(EMPTY_BOX)
        result = cs.end_session("a", "x", self.deps(tmux, session=dict(self.session, state="working")))
        self.assertFalse(result["ok"])
        self.assertEqual(tmux.sent(), [])

    def test_refuses_when_waiting_for_permission(self):
        tmux = FakeTmux(EMPTY_BOX)
        result = cs.end_session("a", "x", self.deps(tmux, session=dict(self.session, state="waiting")))
        self.assertFalse(result["ok"])
        self.assertEqual(tmux.sent(), [])

    def test_refuses_own_pane(self):
        tmux = FakeTmux(EMPTY_BOX)
        result = cs.end_session("a", "x", self.deps(tmux, current_pane="%5"))
        self.assertFalse(result["ok"])
        self.assertEqual(tmux.sent(), [])

    def test_refuses_when_draft_in_input(self):
        tmux = FakeTmux("\n".join([RULE, "\x1b[39m❯\xa0書きかけ", RULE]))
        result = cs.end_session("a", "x", self.deps(tmux))
        self.assertFalse(result["ok"])
        self.assertIn("書きかけ", result["message"])
        self.assertEqual(tmux.sent(), [])

    def test_refuses_without_pane(self):
        tmux = FakeTmux(EMPTY_BOX)
        result = cs.end_session("a", "x", self.deps(tmux, session=dict(self.session, pane=None)))
        self.assertFalse(result["ok"])
        self.assertEqual(tmux.sent(), [])

    def test_gone_session(self):
        self.state["alive"] = False
        result = cs.end_session("a", "x", self.deps(FakeTmux(EMPTY_BOX)))
        self.assertFalse(result["ok"])

    def test_background_is_stopped_and_removed(self):
        runs = []
        bg = dict(sess("b", state="blocked", kind="background", pane=None), bg_id="b407dfe2", pid=None)

        def run(cmd):
            runs.append(cmd)
            if cmd[1] == "rm":
                self.state["alive"] = False
            return ""

        deps = self.deps(FakeTmux(EMPTY_BOX), session=bg)._replace(run=run)
        result = cs.end_session("b", None, deps)
        self.assertTrue(result["ok"], result)
        self.assertEqual(runs, [["claude", "stop", "b407dfe2"], ["claude", "rm", "b407dfe2"]])

    def test_background_rm_refused_is_reported(self):
        bg = dict(sess("b", state="blocked", kind="background", pane=None), bg_id="b407dfe2", pid=None)
        deps = self.deps(FakeTmux(EMPTY_BOX), session=bg)._replace(run=lambda cmd: "unpushed commits")
        result = cs.end_session("b", None, deps)
        self.assertFalse(result["ok"])
        self.assertIn("unpushed commits", result["message"])

    def test_background_working_is_refused(self):
        runs = []
        bg = dict(sess("b", state="working", kind="background", pane=None), bg_id="b407dfe2", pid=None)
        deps = self.deps(FakeTmux(EMPTY_BOX), session=bg)._replace(run=lambda cmd: runs.append(cmd) or "")
        self.assertFalse(cs.end_session("b", None, deps)["ok"])
        self.assertEqual(runs, [])


    # ---- 削除 ----
    def exit_on_enter(self, typed):
        def on_send(args):
            if "-l" in args:
                typed.append(args[-1])
            elif args[-1] == "Enter" and typed and typed[-1] == "/exit":
                self.state["alive"] = False
        return on_send

    def test_delete_exits_without_rename_and_trashes_record(self):
        tmux, typed = FakeTmux(EMPTY_BOX), []
        result = cs.end_session("a", None, self.deps(tmux, on_send=self.exit_on_enter(typed)), delete=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(typed, ["/exit"])
        self.assertEqual(self.trashed, ["/p/a.jsonl", "/p/a"])
        self.assertIn("ゴミ箱", result["message"])

    def test_delete_refused_with_draft_does_not_trash(self):
        tmux = FakeTmux("\n".join([RULE, "\x1b[39m❯\xa0書きかけ", RULE]))
        result = cs.end_session("a", None, self.deps(tmux), delete=True)
        self.assertFalse(result["ok"])
        self.assertEqual(tmux.sent(), [])
        self.assertEqual(self.trashed, [])

    def test_delete_does_not_trash_when_exit_fails(self):
        result = cs.end_session("a", None, self.deps(FakeTmux(EMPTY_BOX)), delete=True)
        self.assertFalse(result["ok"])
        self.assertEqual(self.trashed, [])

    def test_delete_keeps_record_while_another_process_has_it_open(self):
        tmux, typed = FakeTmux(EMPTY_BOX), []
        deps = self.deps(tmux, on_send=self.exit_on_enter(typed))
        # このペインの claude は終わったが、同じ会話を開いているプロセスがまだ一覧にいる
        deps = deps._replace(find_session=lambda sid: dict(self.session, name=self.state["name"]))
        result = cs.end_session("a", None, deps, delete=True)
        self.assertFalse(result["ok"])
        self.assertEqual(typed, ["/exit"])
        self.assertEqual(self.trashed, [])

    def test_delete_refused_when_working(self):
        result = cs.end_session("a", None, self.deps(FakeTmux(EMPTY_BOX), session=dict(self.session, state="working")),
                                delete=True)
        self.assertFalse(result["ok"])
        self.assertEqual(self.trashed, [])

    def bg_deps(self, rm_works=True):
        runs = []
        bg = dict(sess("b", state="blocked", kind="background", pane=None), bg_id="b407dfe2", pid=None)

        def run(cmd):
            runs.append(cmd)
            if cmd[1] == "rm" and rm_works:
                self.state["alive"] = False
            return "" if rm_works else "unpushed commits"

        return self.deps(FakeTmux(EMPTY_BOX), session=bg)._replace(run=run), runs

    def daemon_deps(self, running=False, comes_up=True, config_dir=None):
        """daemon が動いているときだけ claude rm が効く、手元と同じ振る舞いの偽物。"""
        runs, daemon = [], {"running": running}
        bg = dict(sess("b", state="blocked", kind="background", pane=None), bg_id="b407dfe2", pid=None,
                  config_dir=config_dir)

        def run(cmd):
            runs.append(cmd)
            cmd = cmd[cmd.index("claude"):]  # ほかのアカウントのときは、前に env CLAUDE_CONFIG_DIR=… が付く
            if cmd[1:3] == ["daemon", "status"]:
                return "pid:     1" if daemon["running"] else "not running"
            if cmd[1:3] == ["daemon", "stop"]:
                daemon["running"] = False
                return "stopped"
            if cmd[1] == "rm":
                if daemon["running"]:
                    self.state["alive"] = False
                    return "removed b407dfe2"
                return "couldn't remove b407dfe2 — the background service may be restarting. Try again in a moment."
            return ""

        def spawn(cmd):
            self.spawned.append(cmd)
            daemon["running"] = comes_up

        deps = self.deps(FakeTmux(EMPTY_BOX), session=bg)._replace(run=run, spawn=spawn)
        return deps, runs, daemon

    def test_background_delete_starts_daemon_when_needed_and_stops_it(self):
        deps, runs, daemon = self.daemon_deps(running=False)
        result = cs.end_session("b", None, deps, delete=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.spawned, [["claude", "daemon", "run"]])
        self.assertEqual(runs.count(["claude", "rm", "b407dfe2"]), 2)
        self.assertEqual(runs[-1], ["claude", "daemon", "stop", "--any", "--keep-workers"])
        self.assertFalse(daemon["running"])
        self.assertEqual(self.trashed, ["/p/b.jsonl"])

    def test_background_does_not_start_daemon_when_already_running(self):
        deps, runs, _ = self.daemon_deps(running=True)
        deps = deps._replace(run=lambda cmd: runs.append(cmd) or ("pid:     1" if cmd[1:3] == ["daemon", "status"] else "unpushed commits"))
        result = cs.end_session("b", None, deps, delete=True)
        self.assertFalse(result["ok"])
        self.assertEqual(self.spawned, [])
        self.assertNotIn(["claude", "daemon", "stop", "--any", "--keep-workers"], runs)

    def test_background_daemon_that_never_comes_up(self):
        deps, runs, _ = self.daemon_deps(running=False, comes_up=False)
        result = cs.end_session("b", None, deps, delete=True)
        self.assertFalse(result["ok"])
        self.assertIn("daemon", result["message"])
        self.assertEqual(self.trashed, [])
        self.assertEqual(runs.count(["claude", "rm", "b407dfe2"]), 1)

    def test_background_delete_trashes_record(self):
        deps, runs = self.bg_deps()
        result = cs.end_session("b", None, deps, delete=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(runs, [["claude", "stop", "b407dfe2"], ["claude", "rm", "b407dfe2"]])
        self.assertEqual(self.trashed, ["/p/b.jsonl"])

    def test_background_delete_without_record_says_so(self):
        self.records = {}
        deps, _ = self.bg_deps()
        result = cs.end_session("b", None, deps, delete=True)
        self.assertTrue(result["ok"], result)
        self.assertIn("会話の記録はもう残っていません", result["message"])

    def test_background_delete_rm_refused_does_not_trash(self):
        deps, _ = self.bg_deps(rm_works=False)
        result = cs.end_session("b", None, deps, delete=True)
        self.assertFalse(result["ok"])
        self.assertEqual(self.trashed, [])

    def test_background_stop_keeps_record(self):
        deps, _ = self.bg_deps()
        self.assertTrue(cs.end_session("b", None, deps)["ok"])
        self.assertEqual(self.trashed, [])

    # ---- ほかのアカウント（CLAUDE_CONFIG_DIR を付けて起動したもの） ----
    ALPHA = "/Users/yu/.claude-alpha"
    ALPHA_PREFIX = ["/usr/bin/env", "CLAUDE_CONFIG_DIR=/Users/yu/.claude-alpha"]

    def test_background_on_another_account_is_stopped_under_that_account(self):
        deps, runs, _ = self.daemon_deps(running=True, config_dir=self.ALPHA)
        result = cs.end_session("b", None, deps)
        self.assertTrue(result["ok"], result)
        self.assertEqual(runs, [self.ALPHA_PREFIX + ["claude", "stop", "b407dfe2"],
                                self.ALPHA_PREFIX + ["claude", "rm", "b407dfe2"]])

    def test_background_daemon_is_started_under_the_sessions_account(self):
        deps, runs, _ = self.daemon_deps(running=False, config_dir=self.ALPHA)
        result = cs.end_session("b", None, deps, delete=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.spawned, [self.ALPHA_PREFIX + ["claude", "daemon", "run"]])
        self.assertEqual(runs[-1], self.ALPHA_PREFIX + ["claude", "daemon", "stop", "--any", "--keep-workers"])
        self.assertEqual([cmd for cmd in runs if cmd[:2] != self.ALPHA_PREFIX], [])


class TranscriptPathsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.proj = os.path.join(self.dir, "-Users-yu-src-x")
        os.makedirs(os.path.join(self.proj, "3364b919-ba0a-4947-9f50-3349634fbd55", "subagents"))
        open(os.path.join(self.proj, "3364b919-ba0a-4947-9f50-3349634fbd55.jsonl"), "w").close()
        open(os.path.join(self.proj, "e4e28608-87d5-474f-b0b0-b6755154665d.jsonl"), "w").close()

    def test_record_and_its_folder(self):
        self.assertEqual(cs.transcript_paths("3364b919-ba0a-4947-9f50-3349634fbd55", dirs=[self.dir]),
                         [os.path.join(self.proj, "3364b919-ba0a-4947-9f50-3349634fbd55.jsonl"), os.path.join(self.proj, "3364b919-ba0a-4947-9f50-3349634fbd55")])

    def test_record_only(self):
        self.assertEqual(cs.transcript_paths("e4e28608-87d5-474f-b0b0-b6755154665d", dirs=[self.dir]), [os.path.join(self.proj, "e4e28608-87d5-474f-b0b0-b6755154665d.jsonl")])

    def test_unsafe_id_is_rejected(self):
        open(os.path.join(self.dir, "outside-file.jsonl"), "w").close()  # ../ で届いてしまう場所
        self.assertEqual(cs.transcript_paths("../outside-file", dirs=[self.dir]), [])
        self.assertEqual(cs.transcript_paths("*", dirs=[self.dir]), [])

    def other_account_record(self):
        """projects/ を共有していない、ほかのアカウントの会話の記録。"""
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other)
        os.makedirs(os.path.join(other, "-Users-yu-src-y"))
        path = os.path.join(other, "-Users-yu-src-y", "9d4065b6-2ae4-4b80-b86e-24e2f2aec5c3.jsonl")
        open(path, "w").close()
        return other, path

    def test_record_of_another_account(self):
        other, path = self.other_account_record()
        self.assertEqual(cs.transcript_paths("9d4065b6-2ae4-4b80-b86e-24e2f2aec5c3", dirs=[self.dir, other]),
                         [path])

    def test_find_transcript_looks_in_every_projects_dir(self):
        other, path = self.other_account_record()
        self.assertEqual(cs.find_transcript("9d4065b6-2ae4-4b80-b86e-24e2f2aec5c3", dirs=[self.dir, other]),
                         path)
        self.assertIsNone(cs.find_transcript("9d4065b6-2ae4-4b80-b86e-24e2f2aec5c3", dirs=[self.dir]))


class MoveToTrashTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.trash = os.path.join(self.dir, "Trash")
        os.makedirs(self.trash)

    def test_moves_files_and_folders_and_keeps_both_on_collision(self):
        a = os.path.join(self.dir, "s.jsonl")
        open(a, "w").write("1")
        open(os.path.join(self.trash, "s.jsonl"), "w").write("old")
        d = os.path.join(self.dir, "s")
        os.makedirs(d)
        dest_a = cs.move_to_trash(a, trash_dir=self.trash)
        dest_d = cs.move_to_trash(d, trash_dir=self.trash)
        self.assertFalse(os.path.exists(a))
        self.assertFalse(os.path.exists(d))
        self.assertEqual(open(dest_a).read(), "1")
        self.assertEqual(open(os.path.join(self.trash, "s.jsonl")).read(), "old")
        self.assertTrue(os.path.isdir(dest_d))

class JumpTest(unittest.TestCase):
    def test_selects_window_and_pane_and_iterm_tab(self):
        calls = []

        def tmux(args):
            calls.append(("tmux", args))
            if args[0] == "list-clients":
                return "/dev/ttys000 2\n/dev/ttys003 0\n"
            return ""

        def run(cmd):
            calls.append(("run", cmd))
            return ""

        s = dict(sess("a", pane="%7", tmux_session="2"), window="@2")
        cs.jump_to(s, tmux=tmux, run=run)
        self.assertIn(("tmux", ["select-window", "-t", "@2"]), calls)
        self.assertIn(("tmux", ["select-pane", "-t", "%7"]), calls)
        osa = [c for c in calls if c[0] == "run"][0][1]
        self.assertEqual(osa[0], "osascript")
        self.assertIn("/dev/ttys000", " ".join(osa))


class CheckRequestTest(unittest.TestCase):
    def test_get_from_localhost_is_ok(self):
        self.assertTrue(cs.check_request("GET", {"Host": "127.0.0.1:47817"}, "tok", 47817)[0])
        self.assertTrue(cs.check_request("GET", {"Host": "localhost:47817"}, "tok", 47817)[0])

    def test_rebinding_host_is_refused(self):
        self.assertFalse(cs.check_request("GET", {"Host": "evil.example:47817"}, "tok", 47817)[0])

    def test_post_needs_token(self):
        h = {"Host": "127.0.0.1:47817", "Origin": "http://127.0.0.1:47817"}
        self.assertFalse(cs.check_request("POST", h, "tok", 47817)[0])
        self.assertFalse(cs.check_request("POST", dict(h, **{"X-Token": "bad"}), "tok", 47817)[0])
        self.assertTrue(cs.check_request("POST", dict(h, **{"X-Token": "tok"}), "tok", 47817)[0])

    def test_post_from_other_origin_is_refused(self):
        h = {"Host": "127.0.0.1:47817", "Origin": "https://evil.example", "X-Token": "tok"}
        self.assertFalse(cs.check_request("POST", h, "tok", 47817)[0])


class SwiftBarTest(unittest.TestCase):
    def test_menu(self):
        snap = {"generated_at": NOW, "sessions": [
            dict(sess("a", waited=4 * DAY, stale=True, name="古い"), location="CHTalent"),
            dict(sess("b", waited=5 * MIN, name="新しい|x"), location="CHTalentInfra"),
            dict(sess("c", state="working", name="作業中"), location="CHTalent"),
        ]}
        out = cs.render_swiftbar(snap, now_ms=NOW + 1000, script="/p/claude_sessions.py", port=47817)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("⏳2"))
        self.assertIn("color=", lines[0])  # 3 日超があれば色を付ける
        body = "\n".join(lines[1:])
        self.assertIn("param3=jump param4=a", body)
        self.assertNotIn("新しい|x", body)  # | は SwiftBar の区切りなので消す
        self.assertIn("href=http://127.0.0.1:47817/", body)

    def test_confirmation_is_colored_in_menu(self):
        snap = {"generated_at": NOW, "sessions": [
            dict(sess("p", state="waiting", waited=MIN, name="確認"), location="CHTalent"),
            dict(sess("o", waited=4 * DAY, stale=True, name="古い"), location="CHTalent"),
        ]}
        lines = cs.render_swiftbar(snap, now_ms=NOW + 1000, script="/p", port=1).splitlines()
        self.assertIn("確認1", lines[0])
        self.assertIn(f"color={cs.PERM_HEX}", lines[0])  # 3 日超の赤より確認待ちを優先する
        self.assertIn(f"color={cs.PERM_HEX}", next(l for l in lines if "確認 —" in l))

    def test_held_are_listed_apart_and_not_counted(self):
        snap = {"generated_at": NOW, "sessions": [
            dict(sess("i", waited=MIN, name="見ていない"), location="CHTalent"),
            dict(sess("h", waited=HOUR, name="置いておく"), location="CHTalent", held=True),
        ]}
        lines = cs.render_swiftbar(snap, now_ms=NOW + 1000, script="/p", port=1).splitlines()
        self.assertTrue(lines[0].startswith("⏳1"))
        held_at = next(i for i, l in enumerate(lines) if l.startswith("保留 1 件"))
        self.assertLess(next(i for i, l in enumerate(lines) if "見ていない" in l), held_at)
        self.assertIn("置いておく", lines[held_at + 1])
        self.assertIn("param3=jump param4=h", lines[held_at + 1])

    def test_stale_snapshot_is_flagged(self):
        out = cs.render_swiftbar({"generated_at": NOW, "sessions": []}, now_ms=NOW + 10 * MIN,
                                 script="/p", port=1)
        self.assertTrue(out.splitlines()[0].startswith("⏳?"))


class AccountsTest(unittest.TestCase):
    """c（~/.claude）と ca（CLAUDE_CONFIG_DIR=~/.claude-alpha）のように、設定のディレクトリを分けたアカウント。
    sessions/ と jobs/ と `claude agents --json` の結果は、アカウントごとに分かれる。"""

    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.main = os.path.join(self.home, ".claude")
        self.alpha = os.path.join(self.home, ".claude-alpha")
        os.makedirs(os.path.join(self.main, "sessions"))
        os.makedirs(os.path.join(self.alpha, "sessions"))

    def test_config_dirs_are_the_default_and_the_others_with_sessions(self):
        os.makedirs(os.path.join(self.home, ".claude-notes"))  # sessions/ がなければ、設定のディレクトリでない
        open(os.path.join(self.home, ".claude.json"), "w").close()
        self.assertEqual(cs.config_dirs(self.home), [self.main, self.alpha])

    def test_registry_is_read_from_the_given_account(self):
        with open(os.path.join(self.alpha, "sessions", "55788.json"), "w") as f:
            json.dump({"sessionId": "a", "tmux": "1:@1.%3"}, f)
        self.assertEqual(list(cs.load_registry(self.alpha)), ["a"])
        self.assertEqual(cs.load_registry(self.main), {})

    def test_agents_are_listed_under_each_account(self):
        cmds = []

        def run(cmd, **kwargs):
            cmds.append(cmd)
            return types.SimpleNamespace(stdout=json.dumps([interactive("a", "idle")]))

        self.assertEqual(cs.run_agents_json({}, cs.CLAUDE_DIR, run=run)[0]["sessionId"], "a")
        cs.run_agents_json({}, self.alpha, run=run)
        self.assertEqual(cmds[0][1:], ["agents", "--json"])
        self.assertEqual(cmds[1][:2], ["/usr/bin/env", "CLAUDE_CONFIG_DIR=" + self.alpha])
        self.assertEqual(cmds[1][3:], ["agents", "--json"])

    def test_gather_merges_accounts_and_marks_each_agent(self):
        regs = {self.main: {"m": registry("m")}, self.alpha: {"a": registry("a", tmux="1:@1.%3")}}
        agents, reg = cs.gather([self.main, self.alpha], load=regs.get,
                                list_agents=lambda r, d: [interactive(sid, "idle") for sid in r])
        self.assertEqual([(a["sessionId"], a["configDir"]) for a in agents], [("m", self.main), ("a", self.alpha)])
        self.assertEqual(sorted(reg), ["a", "m"])

    def test_session_carries_its_account(self):
        out = cs.build_sessions([interactive("a", "idle", configDir=self.alpha)], {"a": registry("a", tmux="1:@1.%3")},
                                lambda sid: cs.EMPTY_INFO, lambda bg_id, config_dir: None, NOW)
        self.assertEqual(out[0]["config_dir"], self.alpha)
        self.assertEqual(out[0]["pane"], "%3")

    def test_background_job_is_asked_from_its_account(self):
        asked = []
        bg = {"id": "b407dfe2", "cwd": "/x", "kind": "background", "startedAt": NOW - DAY,
              "sessionId": "b407dfe2-full", "state": "blocked", "configDir": self.alpha}
        cs.build_sessions([bg], {}, lambda sid: cs.EMPTY_INFO, lambda bg_id, config_dir: asked.append((bg_id, config_dir)),
                          NOW)
        self.assertEqual(asked, [("b407dfe2", self.alpha)])

    def test_job_is_read_from_the_given_account(self):
        os.makedirs(os.path.join(self.alpha, "jobs", "b407dfe2"))
        with open(os.path.join(self.alpha, "jobs", "b407dfe2", "state.json"), "w") as f:
            json.dump({"updatedAt": iso(NOW - HOUR), "detail": "止まった"}, f)
        self.assertEqual(cs.load_job("b407dfe2", self.alpha), {"updatedAt": NOW - HOUR, "detail": "止まった"})
        self.assertIsNone(cs.load_job("b407dfe2", self.main))

    def test_default_account_needs_no_prefix(self):
        self.assertEqual(cs.account_prefix(cs.CLAUDE_DIR), [])
        self.assertEqual(cs.account_prefix(None), [])
        self.assertEqual(cs.account_prefix(self.alpha), ["/usr/bin/env", "CLAUDE_CONFIG_DIR=" + self.alpha])

    def test_callers_account_is_not_inherited(self):
        """ca のペインから呼ばれても、既定のアカウントとして動く（ほかのアカウントは account_prefix で明示する）。"""
        env = {"CLAUDE_CONFIG_DIR": self.alpha, "PATH": "/bin"}
        cs.drop_callers_account(env)
        self.assertEqual(env, {"PATH": "/bin"})

    def test_shared_projects_are_listed_once(self):
        os.makedirs(os.path.join(self.main, "projects"))
        os.symlink(os.path.join(self.main, "projects"), os.path.join(self.alpha, "projects"))
        self.assertEqual(cs.projects_dirs([self.main, self.alpha]), [os.path.join(self.main, "projects")])

    def test_separate_projects_are_all_listed(self):
        os.makedirs(os.path.join(self.main, "projects"))
        os.makedirs(os.path.join(self.alpha, "projects"))
        self.assertEqual(cs.projects_dirs([self.main, self.alpha]),
                         [os.path.join(self.main, "projects"), os.path.join(self.alpha, "projects")])


def load_web():
    """web.py は claude_sessions を import するので、読み込み済みのものを渡してから読む。"""
    sys.modules.setdefault("claude_sessions", cs)
    web_spec = importlib.util.spec_from_file_location("claude_sessions_web", os.path.join(HERE, "web.py"))
    web = importlib.util.module_from_spec(web_spec)
    web_spec.loader.exec_module(web)
    return web


class WebTest(unittest.TestCase):
    """管理画面。空いているポートで本物のサーバーを動かして確かめる。"""

    def setUp(self):
        self.web = load_web()
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), None)
        self.port = self.httpd.server_port
        self.httpd.RequestHandlerClass = self.web.make_handler(self.web.State(), "token", self.port)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        with contextlib.redirect_stderr(io.StringIO()):  # 受け付けのログをテストの出力に混ぜない
            conn.request("GET", path)
            response = conn.getresponse()
            return response, response.read().decode("utf-8")

    def test_favicon_is_served_as_svg(self):
        response, body = self.get("/favicon.svg")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "image/svg+xml")
        self.assertEqual(xml.etree.ElementTree.fromstring(body).tag, "{http://www.w3.org/2000/svg}svg")

    def test_page_links_the_favicon_and_csp_allows_it(self):
        response, body = self.get("/")
        self.assertIn('<link rel="icon" href="/favicon.svg" type="image/svg+xml">', body)
        self.assertIn("img-src 'self'", response.getheader("Content-Security-Policy"))


if __name__ == "__main__":
    unittest.main()
