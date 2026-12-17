"""rm_guard.py のテスト。実行: /usr/bin/python3 -I ~/.claude/claude-code-settings/hooks/test_rm_guard.py"""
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

    # 削除対象の一部が決まらなくても、確定している先頭部分が作業・一時ディレクトリの中なら判定なし
    def test_unknown_name_in_tmp_dir(self):
        self.assertIsNone(self.decide(f'S={self.tmp}/scratch; rm -f "$S/plan-$e.txt"'))

    def test_unknown_name_in_tmp_dir_unquoted(self):
        self.assertIsNone(self.decide(f"S={self.tmp}/scratch; rm -f $S/plan-$e.txt"))

    def test_unknown_name_with_suffix(self):
        self.assertIsNone(self.decide(f'S={self.tmp}/scratch; rm -f "$S/$r.tgz" "$S/$r.err"'))

    def test_pid_suffix_in_tmp_root(self):
        self.assertIsNone(self.decide(f"rm -f {self.tmp}/x_$$"))

    def test_unknown_name_in_work_subdir(self):
        self.assertIsNone(self.decide('rm -rf "tmp/cache/$x"'))

    def test_variable_with_unknown_tail(self):
        self.assertIsNone(self.decide(f'for e in int stg; do D="{self.tmp}/logs-$e"; rm -rf "$D"; done'))

    def test_substitution_tail_in_tmp_dir(self):
        self.assertIsNone(self.decide(f'rm -f "{self.tmp}/scratch/$(date +%s).log"'))

    def test_loop_variable_targets(self):
        self.assertIsNone(self.decide('for f in a.txt sub/b.txt; do rm -f "$f"; done'))

    def test_loop_variable_targets_unquoted(self):
        self.assertIsNone(self.decide("for f in a.txt sub/b.txt; do rm -f $f; done"))

    def test_mktemp_template_in_tmp(self):
        self.assertIsNone(self.decide(f'H=$(mktemp -d "{self.tmp}/fake.XXXX"); rm -rf "$H"'))

    def test_mktemp_template_with_suffix(self):
        self.assertIsNone(self.decide(f'F=$(mktemp {self.tmp}/plan-XXXXXX.md); rm -f "$F"'))

    def test_mktemp_template_with_variable(self):
        self.assertIsNone(self.decide(f'S={self.tmp}/s; H=$(mktemp -d "$S/fake.XXXX"); rm -rf "$H"'))

    # 関数を呼んでも、関数が書き換えない変数は覚えている
    def test_function_call_keeps_variables(self):
        self.assertIsNone(self.decide(f'S={self.tmp}/s; f() {{ echo hi; }}; f; rm -rf "$S/a.log"'))

    def test_function_with_arguments_and_local(self):
        self.assertIsNone(self.decide(
            f'S={self.tmp}/s; g() {{ local x=$1; git -C "$x" status "$@"; }}; g a b; rm -rf "$S/a.log"'))

    def test_zsh_function_without_semicolon(self):
        self.assertIsNone(self.decide(f'S={self.tmp}/s; f() {{ echo hi }}; f; rm -rf "$S/a.log"'))

    def test_function_keyword(self):
        self.assertIsNone(self.decide(f'S={self.tmp}/s; function f {{ echo hi; }}; f; rm -rf "$S/a.log"'))

    # メモリのファイルは判定なし
    def test_memory_file(self):
        self.assertIsNone(self.decide(f"rm {self.home}/.claude/projects/-x-proj/memory/note.md"))

    def test_memory_files_after_cd(self):
        memory = os.path.join(self.home, ".claude", "projects", "-x-proj", "memory")
        os.makedirs(memory)
        self.assertIsNone(self.decide(f"cd {memory} && rm a.md b.md"))

    # find が見つけたものの削除は、起点が作業・一時ディレクトリの中なら判定なし
    def test_find_exec_rm_in_work(self):
        self.assertIsNone(self.decide("find . -name __pycache__ -type d -prune -exec rm -rf {} +"))

    def test_find_exec_rm_in_tmp(self):
        self.assertIsNone(self.decide(f"find {self.tmp}/x sub -name '*.log' -exec rm {{}} \\;"))

    # 同じコマンドで作ったディレクトリへの cd は追う
    def test_cd_to_made_directory(self):
        self.assertIsNone(self.decide(f"mkdir -p {self.tmp}/new/src/archive; cd {self.tmp}/new/src; rm -rf out"))

    # bash -c に渡した引数は $0・$1… として読む
    def test_shell_code_positional(self):
        self.assertIsNone(self.decide(f"bash -c 'rm -rf \"$1/x\"' _ {self.tmp}"))

    def test_shell_code_positional_via_variable(self):
        script = (f"S={self.tmp} && cd {self.outside} && bash -c '\nset -euo pipefail\n"
                  "S=$1; F=docs/a.md\nrm -rf \"$S/tree\"; mkdir -p \"$S/tree\"\n"
                  "cd \"$S/tree\"; set +e; rm -f \"$F\"\n' _ \"$S\"")
        self.assertIsNone(self.decide(script))

    def test_shell_code_positional_braced(self):
        self.assertIsNone(self.decide(f"sh -c 'rm -rf \"${{2}}/x\"' _ a {self.tmp}"))

    def test_shell_code_dollar_zero(self):
        self.assertIsNone(self.decide(f"bash -c 'rm -f \"$0\"' {self.tmp}/x"))

    def test_shell_code_positional_split_value(self):
        self.assertIsNone(self.decide(f"A='a {self.tmp}'; bash -c 'rm -rf \"$2/x\"' _ $A"))

    def test_shell_code_positional_partial(self):
        self.assertIsNone(self.decide(f"D={self.tmp}/x/$(date +%s); bash -c 'rm -rf \"$1\"' _ \"$D\""))

    def test_shell_code_positional_in_substitution(self):
        self.assertIsNone(self.decide(f"bash -c 'echo $(rm -f \"$1/x\")' _ {self.tmp}"))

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

    def test_unknown_name_under_work_root(self):
        self.assertEqual("ask", self.decide('rm -rf "./$x"'))

    def test_unknown_name_under_work_root_child(self):
        self.assertEqual("ask", self.decide('rm -rf "console/$x"'))

    def test_unknown_name_under_home(self):
        self.assertEqual("ask", self.decide('rm -rf "$HOME/$x"'))

    def test_unknown_name_under_tilde(self):
        self.assertEqual("ask", self.decide('rm -rf ~/"$x"'))

    def test_unknown_name_under_tmp_root(self):
        self.assertEqual("ask", self.decide(f'rm -rf "{self.tmp}/$x"'))

    def test_unknown_name_outside(self):
        self.assertEqual("ask", self.decide(f'rm -f "{self.outside}/$x.txt"'))

    def test_unknown_name_after_glob(self):
        self.assertEqual("ask", self.decide(f'rm -rf {self.tmp}/*/"$x"'))

    def test_unknown_env_file_name(self):
        self.assertEqual("ask", self.decide('rm -f "config/.env$x"'))

    def test_unknown_name_in_git_dir(self):
        self.assertEqual("ask", self.decide('rm -rf ".git/hooks/$x"'))

    def test_unknown_name_without_cwd(self):
        self.assertEqual("ask", self.decide('cd "$SOMEWHERE"; rm -rf "build/$x"'))

    def test_mktemp_template_outside(self):
        self.assertEqual("ask", self.decide(f'H=$(mktemp -d "{self.outside}/fake.XXXX"); rm -rf "$H"'))

    def test_function_assigning_variable(self):
        self.assertEqual("ask", self.decide(f'S={self.tmp}/s; f() {{ S=$1; }}; f /; rm -rf "$S/a.log"'))

    def test_function_reading_variable(self):
        self.assertEqual("ask", self.decide(f'S={self.tmp}/s; f() {{ read -r S < x; }}; f; rm -rf "$S/a.log"'))

    def test_function_with_eval(self):
        self.assertEqual("ask", self.decide(f"S={self.tmp}/s; f() {{ eval \"$1\"; }}; f 'S=/'; rm -rf \"$S/a.log\""))

    def test_function_running_arguments(self):
        self.assertEqual("ask", self.decide(f'S={self.tmp}/s; run() {{ "$@"; }}; run eval S=/; rm -rf "$S/a.log"'))

    def test_function_calling_function(self):
        self.assertEqual("ask", self.decide(
            f'S={self.tmp}/s; f() {{ g "$1"; }}; g() {{ S=$1; }}; f /; rm -rf "$S/a.log"'))

    def test_function_without_braces(self):
        self.assertEqual("ask", self.decide(f'S={self.tmp}/s; f() S=/; f; rm -rf "$S/a.log"'))

    def test_memory_dir_itself(self):
        self.assertEqual("ask", self.decide(f"rm -rf {self.home}/.claude/projects/-x-proj/memory"))

    def test_session_file_next_to_memory(self):
        self.assertEqual("ask", self.decide(f"rm {self.home}/.claude/projects/-x-proj/session.jsonl"))

    def test_find_exec_rm_outside(self):
        self.assertEqual("ask", self.decide(f"find {self.outside} -name '*.log' -exec rm {{}} +"))

    def test_find_exec_rm_under_home(self):
        self.assertEqual("ask", self.decide("find ~ -name '*.log' -exec rm {} +"))

    def test_find_exec_rm_unknown_start(self):
        self.assertEqual("ask", self.decide("find $DIR -name '*.log' -exec rm {} +"))

    def test_find_exec_rm_following_links(self):
        self.assertEqual("ask", self.decide("find -L sub -name '*.log' -exec rm {} +"))

    def test_function_redefined(self):
        self.assertEqual("ask", self.decide(
            f'f() {{ S=/; }}; S={self.tmp}/s; f; f() {{ :; }}; rm -rf "$S/a.log"'))

    def test_find_exec_rm_in_git_dir(self):
        self.assertEqual("ask", self.decide("find .git -name '*.lock' -exec rm {} +"))

    def test_find_exec_rm_mixed_starts(self):
        self.assertEqual("ask", self.decide(f"find sub {self.outside} -name '*.log' -exec rm {{}} +"))

    def test_cd_to_directory_made_elsewhere(self):
        self.assertEqual("ask", self.decide(f"mkdir -p {self.tmp}/new; cd tmp/build; rm -rf *"))

    def test_shell_code_positional_outside(self):
        self.assertEqual("ask", self.decide(f"bash -c 'rm -rf \"$1\"' _ {self.outside}/x"))

    def test_shell_code_positional_missing(self):
        self.assertEqual("ask", self.decide(f"bash -c 'rm -rf \"$2/x\"' _ {self.tmp}"))

    def test_shell_code_positional_not_from_outer(self):
        self.assertEqual("ask", self.decide(f"bash -c 'S=$1; bash -c \"rm -rf \\\"\\$1/x\\\"\"' _ {self.tmp}"))

    def test_shell_code_positional_after_shift(self):
        self.assertEqual("ask", self.decide(f"bash -c 'shift; rm -rf \"$1/x\"' _ {self.tmp}"))

    def test_shell_code_positional_after_set(self):
        self.assertIsNotNone(self.decide(f"bash -c 'set -- /etc; rm -rf \"$1/x\"' _ {self.tmp}"))

    def test_shell_code_positional_in_function(self):
        self.assertIsNotNone(self.decide(f"bash -c 'f() {{ rm -rf \"$1\"; }}; f ~' _ {self.tmp}"))

    def test_shell_code_positional_after_glob(self):
        self.assertEqual("ask", self.decide(f"bash -c 'rm -rf \"$2/x\"' _ * {self.tmp}"))

    def test_shell_code_positional_after_unknown_split(self):
        self.assertEqual("ask", self.decide(f"bash -c 'rm -rf \"$2/x\"' _ $(ls) {self.tmp}"))

    def test_shell_code_positional_after_all_arguments(self):
        self.assertEqual("ask", self.decide(f"bash -c 'rm -rf \"$2\"' _ \"$@\" {self.tmp}/x"))

    def test_positional_at_top_level(self):
        self.assertEqual("ask", self.decide('rm -rf "$1/x"'))

    # 致命的な対象は拒否
    def test_root(self):
        self.assertEqual("deny", self.decide("rm -rf /"))

    def test_shell_code_positional_home(self):
        self.assertEqual("deny", self.decide("bash -c 'rm -rf \"$1\"' _ ~"))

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

    def test_loop_variable_target_is_home(self):
        self.assertEqual("deny", self.decide('for d in build ~; do rm -rf "$d"; done'))

    def test_find_exec_shell_code(self):
        self.assertEqual("deny", self.decide("find . -name x -exec sh -c 'rm -rf ~' \\;"))

    def test_find_exec_rm_with_literal_target(self):
        self.assertEqual("deny", self.decide("find . -name x -exec rm -rf {} ~ +"))

    def test_deny_wins_over_ask(self):
        self.assertEqual("deny", self.decide(f"rm -f {self.outside}/a; rm -rf ~"))

    def test_inside_process_substitution(self):
        self.assertEqual("deny", self.decide("diff <(rm -rf ~) x"))

    def test_inside_here_string_substitution(self):
        self.assertEqual("deny", self.decide('cat <<< "$(rm -rf ~)"'))

    def test_inside_redirect_target_substitution(self):
        self.assertEqual("deny", self.decide('echo x > "$(rm -rf ~)"'))

    def test_zsh_equals_command(self):
        self.assertEqual("deny", self.decide("=rm -rf ~"))

    def test_variable_command_name(self):
        self.assertEqual("deny", self.decide("r=rm; $r -rf ~"))

    def test_heredoc_to_shell(self):
        self.assertEqual("deny", self.decide("bash <<'EOF'\nrm -rf ~\nEOF"))

    def test_here_string_to_shell(self):
        self.assertEqual("deny", self.decide("bash <<< 'rm -rf ~'"))

    def test_heredoc_to_shell_in_work(self):
        self.assertIsNone(self.decide("bash <<'EOF'\nrm -rf tmp/build\nEOF"))

    def test_deep_unrelated_substitution(self):
        self.assertIsNone(self.decide("echo $(echo $(echo $(echo $(echo $(echo $(echo hi)))))); rm -f x"))

    def test_mkdir_then_cd_chain(self):
        self.assertIsNone(self.decide("mkdir -p build && cd build && rm -rf *"))

    def test_single_quoted_substitution(self):
        self.assertIsNone(self.decide("echo '$(rm -rf ~)'"))

    def test_quoted_separator_inside_substitution(self):
        self.assertIsNone(self.decide("x=$(echo 'a; rm -rf ~')"))

    def test_comment(self):
        self.assertIsNone(self.decide("# foo; rm -rf ~\necho ok"))

    def test_heredoc_of_other_command(self):
        self.assertIsNone(self.decide("cat > note.sh <<'EOF'\nrm -rf ~\nEOF\nbash <<'X'\necho ok\nX"))

    def test_mktemp_in_and_chain(self):
        self.ctx.env["TMPDIR"] = self.tmp
        self.assertIsNone(self.decide(
            'A=$(mktemp) && B=$(mktemp) && bash x.sh >"$A" 2>"$B"; cat "$A"; rm -f "$A" "$B"'))

    def test_unquoted_variable_is_split(self):
        self.assertEqual("deny", self.decide('X="build $HOME"; rm -rf $X'))

    def test_quoted_variable_is_not_split(self):
        self.assertIsNone(self.decide('X="build $HOME"; rm -rf "$X"'))

    def test_alias_via_eval(self):
        self.assertEqual("deny", self.decide("alias x='rm -rf ~'; eval x"))

    def test_zsh_brace_group_without_spaces(self):
        self.assertEqual("deny", self.decide("{rm -rf ~}"))

    def test_substitution_in_unquoted_heredoc(self):
        self.assertEqual("deny", self.decide("cat <<EOF\n$(rm -rf ~)\nEOF"))

    def test_zsh_split_flag(self):
        self.assertEqual("deny", self.decide("X='rm -rf /'; $=X"))

    def test_substitution_in_quoted_heredoc(self):
        self.assertIsNone(self.decide("cat <<'EOF'\n$(rm -rf ~)\nEOF"))

    def test_cd_to_missing_directory(self):
        self.assertEqual("ask", self.decide("cd tmp/build; rm -rf *"))

    def test_conditional_cd(self):
        self.assertEqual("ask", self.decide("[ -d dist ] && cd dist; rm -rf *"))

    def test_shell_s_and_c(self):
        self.assertEqual("deny", self.decide("bash -s -c 'rm -rf ~'"))

    def test_shell_bundled_option_value(self):
        self.assertEqual("deny", self.decide("bash -euo pipefail -c 'rm -rf ~'"))

    def test_shell_c_double_dash(self):
        self.assertEqual("deny", self.decide("bash -c -- 'rm -rf ~'"))

    def test_unresolved_directory_command(self):
        self.assertEqual("deny", self.decide("$BIN/rm -rf ~"))

    def test_echoed_code_to_shell(self):
        self.assertEqual("deny", self.decide("echo 'rm -rf ~' | sh"))

    def test_heredoc_piped_to_shell(self):
        self.assertEqual("deny", self.decide("cat <<'EOF' | bash\nrm -rf ~\nEOF"))

    def test_prefix_assignment_after_then(self):
        self.assertEqual("deny", self.decide("if true; then X=1 rm -rf ~; fi"))

    def test_backtick_substitution(self):
        self.assertEqual("deny", self.decide("echo `rm -rf ~`"))

    def test_env_split_string(self):
        self.assertEqual("deny", self.decide("env -S 'rm -rf ~'"))

    def test_loop_variable_is_not_stale(self):
        self.assertEqual("ask", self.decide(f"D={self.tmp}/x; for D in ~/Documents; do rm -rf $D; done"))

    def test_xargs_shell_code(self):
        self.assertEqual("ask", self.decide("cat list | xargs -I{} sh -c 'rm -rf {}'"))

    def test_subshell_with_redirect_restores_cwd(self):
        self.assertIsNone(self.decide(f"(cd {self.outside})>/dev/null; rm -f x"))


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

    def test_quote_split_command_name(self):
        cwd = os.path.realpath(tempfile.mkdtemp())
        out = json.loads(self.run_hook("r''m -rf ~", cwd))
        self.assertEqual("deny", out["hookSpecificOutput"]["permissionDecision"])

    def test_deny_output_shape(self):
        cwd = os.path.realpath(tempfile.mkdtemp())
        out = json.loads(self.run_hook("rm -rf ~", cwd))
        hso = out["hookSpecificOutput"]
        self.assertEqual("PreToolUse", hso["hookEventName"])
        self.assertEqual("deny", hso["permissionDecision"])
        self.assertTrue(hso["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
