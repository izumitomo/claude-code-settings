#!/usr/bin/env python3
"""Bash の rm を検査する PreToolUse フック。作業・一時ディレクトリ内は素通し、外は確認、致命的な対象は拒否。"""
import glob
import os
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import shellguard  # noqa: E402
from shellguard import Context, ancestor_or_self, within  # noqa: E402,F401

GLOB_CHARS = "*?["
# find が見つけたパスを差し込む位置（shellguard.executed_commands が {} を置き換えた変数）
FOUND = "$FIND_ARG"
FIND_OPTIONS = {"-H", "-P", "-E", "-X", "-d", "-s", "-x"}
FIND_PRIMARY_RE = re.compile(r"-[a-z][a-z0-9]+$")
SYSTEM_DIRS = {
    "/", "/System", "/Library", "/Applications", "/Users", "/Volumes", "/usr", "/bin", "/sbin",
    "/etc", "/var", "/tmp", "/opt", "/cores", "/dev", "/private", "/private/etc", "/private/var",
    "/private/tmp",
}


def realish(path):
    """親ディレクトリだけ実体パスに解決する（rm はリンク自体を消すため末尾は解決しない）。"""
    if path == "/":
        return "/"
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


class RmAnalyzer(shellguard.Analyzer):
    TARGET = "rm"
    WORD_RE = re.compile(r"\brm\b")
    found_inside = False

    def handle(self, name, args, seg, prefix):
        if name == "rm":
            self.check_rm(args)

    def check_rm(self, args):
        args, _ = self.split_words(args)
        recursive = False
        targets = []
        options_done = False
        for a in args:
            if not options_done and a == "--":
                options_done = True
            elif not options_done and a.startswith("-") and len(a) > 1:
                if a == "--recursive" or (not a.startswith("--") and ("r" in a or "R" in a)):
                    recursive = True
            else:
                targets.append(a)
        for t in targets:
            if self.found_inside and t.startswith(FOUND):
                continue
            candidates = self.resolve_all(t)
            if candidates is None:
                if not self.parent_allows(t, recursive):
                    self.add("ask", f"削除対象 {t} を解決できない")
                continue
            for path in candidates:
                if any(c in path for c in GLOB_CHARS):
                    wipes = set(os.path.basename(path)) <= set("*?.")
                    if wipes and self.is_wipe_target(realish(os.path.dirname(path))):
                        self.add("deny", f"{t} はホーム・システムディレクトリなどの中身を一括削除する")
                        continue
                    paths = [os.path.normpath(m) for m in glob.glob(path)] or [path]
                else:
                    paths = [path]
                for p in paths:
                    finding = self.classify(p, recursive, t)
                    if finding:
                        self.add(*finding)

    def parent_allows(self, target, recursive):
        """解決できない削除対象でも、確定している先頭部分から作業・一時ディレクトリの中だと分かるか。
        先頭部分が / で終わるときは、そのディレクトリ自体を消す場合として判定する。"""
        prefix = self.expand_prefix(target)
        if prefix == "~" or prefix.startswith("~/"):
            prefix = self.ctx.home + prefix[1:]
        if not prefix or prefix.startswith("~") or any(c in prefix for c in GLOB_CHARS):
            return False
        path = self.absolute(prefix)
        return path is not None and self.classify(path, recursive, target) is None

    def run_executed(self, name, args, seg):
        outer, self.found_inside = self.found_inside, name == "find" and self.find_starts_inside(args)
        super().run_executed(name, args, seg)
        self.found_inside = outer

    def executed_target(self, name):
        if not self.found_inside:
            super().executed_target(name)

    def find_starts_inside(self, args):
        """find の起点がすべて作業・一時ディレクトリの中（.git の中を除く）か。"""
        k = 0
        while k < len(args) and args[k] in FIND_OPTIONS:
            k += 1
        starts = []
        while k < len(args) and not args[k].startswith("-") and shellguard.restore(args[k]) not in ("(", "!"):
            starts.append(args[k])
            k += 1
        if not starts and k < len(args) and not FIND_PRIMARY_RE.match(args[k]):
            # 起点の前に、-L（リンクをたどる）など扱いを決めていないオプションがある
            return False
        for start in starts or ["."]:
            for path in self.resolve_all(start) or [None]:
                if path is None or any(c in path for c in GLOB_CHARS):
                    return False
                real = os.path.realpath(path)
                if not self.is_inside(real) or ".git" in real.split("/"):
                    return False
        return True

    def is_inside(self, real):
        if any(within(real, root) for root in self.ctx.work_roots + self.ctx.tmp_roots):
            return True
        # ~/.claude/projects/<プロジェクト>/memory の中（メモリのファイル）
        parts = real[len(self.ctx.home) + 1:].split("/") if within(real, self.ctx.home) else []
        return parts[:2] == [".claude", "projects"] and parts[3:4] == ["memory"] and len(parts) > 4

    def is_wipe_target(self, real):
        if real in SYSTEM_DIRS or ancestor_or_self(real, [self.ctx.home]):
            return True
        return any(within(w, real) and w != real for w in self.ctx.work_roots)

    def is_fatal(self, real):
        if real in SYSTEM_DIRS or real in self.ctx.tmp_roots:
            return True
        return ancestor_or_self(real, [self.ctx.home] + self.ctx.work_roots)

    def classify(self, path, recursive, original):
        """削除対象の判定を (判定, 理由) で返す。問題がなければ None。"""
        real = realish(path)
        if self.is_fatal(real):
            return "deny", f"{original}（{real}）はシステム・ホーム・作業ディレクトリそのものかその親"
        if not self.is_inside(real):
            return "ask", f"{original}（{real}）は作業ディレクトリ・一時ディレクトリの外"
        if ".git" in real.split("/"):
            return "ask", f"{original} は .git の中"
        if os.path.basename(real).startswith(".env"):
            return "ask", f"{original} は .env ファイル"
        in_work = any(within(real, w) for w in self.ctx.work_roots)
        if in_work and recursive and os.path.dirname(real) in self.ctx.work_roots:
            return "ask", f"{original} は作業ディレクトリ直下の再帰削除"
        return None


def decide(command, cwd, ctx):
    return shellguard.decide(RmAnalyzer, command, cwd, ctx)


def main():
    shellguard.run_hook(RmAnalyzer, "rm ガード")


if __name__ == "__main__":
    main()
