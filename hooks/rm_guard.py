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
            path = self.resolve(t)
            if path is None:
                self.add("ask", f"削除対象 {t} を解決できない")
                continue
            if any(c in path for c in GLOB_CHARS):
                if set(os.path.basename(path)) <= set("*?.") and self.is_wipe_target(realish(os.path.dirname(path))):
                    self.add("deny", f"{t} はホーム・システムディレクトリなどの中身を一括削除する")
                    continue
                paths = [os.path.normpath(m) for m in glob.glob(path)] or [path]
            else:
                paths = [path]
            for p in paths:
                self.classify(p, recursive, t)

    def is_wipe_target(self, real):
        if real in SYSTEM_DIRS or ancestor_or_self(real, [self.ctx.home]):
            return True
        return any(within(w, real) and w != real for w in self.ctx.work_roots)

    def is_fatal(self, real):
        if real in SYSTEM_DIRS or real in self.ctx.tmp_roots:
            return True
        return ancestor_or_self(real, [self.ctx.home] + self.ctx.work_roots)

    def classify(self, path, recursive, original):
        real = realish(path)
        if self.is_fatal(real):
            self.add("deny", f"{original}（{real}）はシステム・ホーム・作業ディレクトリそのものかその親")
            return
        in_work = any(within(real, w) for w in self.ctx.work_roots)
        in_tmp = any(within(real, t) for t in self.ctx.tmp_roots)
        if not (in_work or in_tmp):
            self.add("ask", f"{original}（{real}）は作業ディレクトリ・一時ディレクトリの外")
        elif ".git" in real.split("/"):
            self.add("ask", f"{original} は .git の中")
        elif os.path.basename(real).startswith(".env"):
            self.add("ask", f"{original} は .env ファイル")
        elif in_work and recursive and os.path.dirname(real) in self.ctx.work_roots:
            self.add("ask", f"{original} は作業ディレクトリ直下の再帰削除")


def decide(command, cwd, ctx):
    return shellguard.decide(RmAnalyzer, command, cwd, ctx)


def main():
    shellguard.run_hook(RmAnalyzer, "rm ガード")


if __name__ == "__main__":
    main()
