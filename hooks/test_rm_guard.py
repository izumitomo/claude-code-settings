"""rm_guard.py のテスト。実行: /usr/bin/python3 -I ~/.claude/hooks/test_rm_guard.py"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "rm_guard.py")
spec = importlib.util.spec_from_file_location("rm_guard", SCRIPT)
rm_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm_guard)


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp())
        self.home = os.path.join(self.base, "home")
        self.work = os.path.join(self.home, "src", "proj")
        self.other = os.path.join(self.home, "src", "other")
        self.tmp = os.path.join(self.base, "tmp")
        self.outside = os.path.join(self.home, "Documents")
        for d in (self.work, self.other, self.tmp, self.outside,
                  os.path.join(self.work, "console"), os.path.join(self.work, "sub")):
            os.makedirs(d, exist_ok=True)
        open(os.path.join(self.work, "README.md"), "w").close()
        self.ctx = rm_guard.Context(
            home=self.home,
            work_roots=[self.work, self.other],
            tmp_roots=[self.tmp],
            env={"HOME": self.home},
        )

    def decide(self, command, cwd=None):
        decision, _ = rm_guard.decide(command, cwd or self.work, self.ctx)
        return decision

    # 作業ディレクトリ・一時ディレクトリ内は判定なし（通常の権限処理に任せる）
    def test_file_in_work(self):
        self.assertIsNone(self.decide("rm -f foo.txt"))

    def test_nested_dir_in_work(self):
        self.assertIsNone(self.decide("rm -rf tmp/build"))

    def test_direct_child_file_non_recursive(self):
        self.assertIsNone(self.decide("rm -f README.md"))

    def test_additional_work_dir(self):
        self.assertIsNone(self.decide(f"rm -f {self.other}/file.txt"))

    def test_tmp_absolute(self):
        self.assertIsNone(self.decide(f"rm -rf {self.tmp}/scratch/dir"))

    def test_named_glob_in_system_tmp(self):
        self.ctx.tmp_roots.append("/private/tmp")
        self.assertIsNone(self.decide("rm -f /tmp/zz-rm-guard-test-*"))

    def test_mktemp_variable(self):
        self.ctx.env["TMPDIR"] = self.tmp
        self.assertIsNone(self.decide('F=$(mktemp) && echo hi > "$F" && rm -f "$F"'))

    def test_mktemp_dir_variable_quoted(self):
        self.ctx.env["TMPDIR"] = self.tmp
        self.assertIsNone(self.decide('D="$(mktemp -d)"; rm -rf "$D"'))

    def test_mktemp_in_trap(self):
        self.ctx.env["TMPDIR"] = self.tmp
        self.assertIsNone(self.decide("body=$(mktemp)\ntrap 'rm -f \"$body\"' EXIT\necho x > \"$body\""))

    def test_heredoc_in_quoted_substitution(self):
        self.assertIsNone(self.decide("git rm x && git commit -m \"$(cat <<'EOF'\nmsg don't\nEOF\n)\""))

    def test_cd_into_sub_then_rm(self):
        self.assertIsNone(self.decide("cd sub && rm -f x"))

    def test_assigned_variable(self):
        self.assertIsNone(self.decide(f"SP={self.tmp}/s; rm -f $SP/build.log ${{SP}}/other"))

    def test_redirect_is_not_target(self):
        self.assertIsNone(self.decide("rm -f foo 2>/dev/null"))

    def test_subshell_cd_does_not_leak(self):
        self.assertIsNone(self.decide(f"(cd {self.outside}); rm -f x"))

    def test_git_rm_is_not_rm(self):
        self.assertIsNone(self.decide("git rm -r console"))

    def test_echo_rm_is_not_rm(self):
        self.assertIsNone(self.decide("echo rm -rf /"))

    def test_heredoc_body_is_ignored(self):
        self.assertIsNone(self.decide("cat <<'EOF' > note.txt\nrm -rf /\ndon't\nEOF\necho done"))

    def test_docker_exec_is_not_host_rm(self):
        self.assertIsNone(self.decide("docker exec app sh -c 'rm -rf /tmp/x'"))

    # 外側・判定できない・保護対象は確認
    def test_outside_file(self):
        self.assertEqual("ask", self.decide(f"rm -f {self.outside}/notes.txt"))

    def test_home_file(self):
        self.assertEqual("ask", self.decide("rm -f ~/notes.txt"))

    def test_system_file(self):
        self.assertEqual("ask", self.decide("rm -f /etc/hosts"))

    def test_cd_outside_then_rm(self):
        self.assertEqual("ask", self.decide(f"cd {self.outside} && rm -f x"))

    def test_unknown_variable(self):
        self.assertEqual("ask", self.decide("rm -f $UNKNOWN/x"))

    def test_quoted_unknown_variable_with_slash(self):
        self.assertEqual("ask", self.decide('rm -rf "$DIR"/'))

    def test_command_substitution(self):
        self.assertEqual("ask", self.decide("rm -f $(cat list)"))

    def test_recursive_direct_child_of_work_root(self):
        self.assertEqual("ask", self.decide("rm -rf console"))

    def test_glob_at_work_root(self):
        self.assertEqual("ask", self.decide("rm -rf *"))

    def test_env_file(self):
        self.assertEqual("ask", self.decide("rm -f .env"))

    def test_nested_env_file(self):
        self.assertEqual("ask", self.decide("rm -f config/.env.local"))

    def test_git_dir(self):
        self.assertEqual("ask", self.decide("rm -rf .git"))

    def test_inside_git_dir(self):
        self.assertEqual("ask", self.decide("rm -f .git/index.lock"))

    def test_mktemp_with_template_is_unknown(self):
        self.assertEqual("ask", self.decide("F=$(mktemp /etc/x.XXXX); rm -f $F"))

    def test_xargs_rm(self):
        self.assertEqual("ask", self.decide("cat list | xargs rm -f"))

    def test_unparsable_quote(self):
        self.assertEqual("ask", self.decide("rm -f 'foo"))

    # 致命的な対象は拒否
    def test_root(self):
        self.assertEqual("deny", self.decide("rm -rf /"))

    def test_system_dir(self):
        self.assertEqual("deny", self.decide("rm -rf /usr"))

    def test_tilde(self):
        self.assertEqual("deny", self.decide("rm -rf ~"))

    def test_tilde_slash(self):
        self.assertEqual("deny", self.decide("rm -rf ~/"))

    def test_home_variable(self):
        self.assertEqual("deny", self.decide("rm -rf $HOME"))

    def test_work_root_itself(self):
        self.assertEqual("deny", self.decide("rm -rf ."))

    def test_work_root_trailing_slash(self):
        self.assertEqual("deny", self.decide("rm -rf ./"))

    def test_parent_of_work_root(self):
        self.assertEqual("deny", self.decide("rm -rf .."))

    def test_tmp_root_itself(self):
        self.assertEqual("deny", self.decide(f"rm -rf {self.tmp}"))

    def test_after_and(self):
        self.assertEqual("deny", self.decide("ls && rm -rf ~"))

    def test_after_semicolon(self):
        self.assertEqual("deny", self.decide("echo ok; rm -rf ~"))

    def test_after_or(self):
        self.assertEqual("deny", self.decide("true || rm -rf ~"))

    def test_after_newline(self):
        self.assertEqual("deny", self.decide("echo ok\nrm -rf ~"))

    def test_after_comment_line(self):
        self.assertEqual("deny", self.decide("echo hi # note\nrm -rf ~"))

    def test_inside_bash_c(self):
        self.assertEqual("deny", self.decide("bash -c 'rm -rf ~'"))

    def test_inside_quoted_substitution(self):
        self.assertEqual("deny", self.decide('echo "$(rm -rf ~)"'))

    def test_inside_unquoted_substitution(self):
        self.assertEqual("deny", self.decide("echo $(rm -rf ~)"))

    def test_inside_trap(self):
        self.assertEqual("deny", self.decide("trap 'rm -rf ~' EXIT"))

    def test_inside_eval(self):
        self.assertEqual("deny", self.decide("eval 'rm -rf ~'"))

    def test_backslash_rm(self):
        self.assertEqual("deny", self.decide("\\rm -rf ~"))

    def test_command_wrapper(self):
        self.assertEqual("deny", self.decide("command rm -rf ~"))

    def test_absolute_rm_path(self):
        self.assertEqual("deny", self.decide("/bin/rm -rf ~"))

    def test_env_wrapper(self):
        self.assertEqual("deny", self.decide("env FOO=1 rm -rf ~"))

    def test_glob_under_home(self):
        self.assertEqual("deny", self.decide("rm -rf ~/*"))

    def test_glob_under_root(self):
        self.assertEqual("deny", self.decide("rm -rf /*"))

    def test_inside_for_loop(self):
        self.assertEqual("deny", self.decide("for f in a; do rm -rf ~; done"))

    def test_inside_if(self):
        self.assertEqual("deny", self.decide("if true; then rm -rf ~; fi"))

    def test_timeout_wrapper(self):
        self.assertEqual("deny", self.decide("timeout 10 rm -rf ~"))

    def test_deny_wins_over_ask(self):
        self.assertEqual("deny", self.decide(f"rm -f {self.outside}/a; rm -rf ~"))


class MainTest(unittest.TestCase):
    def run_hook(self, command, cwd):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
        env = dict(os.environ, CLAUDE_PROJECT_DIR=cwd)
        out = subprocess.run([sys.executable, "-I", SCRIPT], input=payload, capture_output=True,
                             text=True, env=env, check=True)
        return out.stdout

    def test_no_output_for_non_rm(self):
        self.assertEqual("", self.run_hook("ls -la", os.getcwd()))

    def test_no_output_in_project(self):
        cwd = os.path.realpath(tempfile.mkdtemp())
        self.assertEqual("", self.run_hook("rm -f sub/foo.txt", cwd))

    def test_deny_output_shape(self):
        cwd = os.path.realpath(tempfile.mkdtemp())
        out = json.loads(self.run_hook("rm -rf ~", cwd))
        hso = out["hookSpecificOutput"]
        self.assertEqual("PreToolUse", hso["hookEventName"])
        self.assertEqual("deny", hso["permissionDecision"])
        self.assertTrue(hso["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
