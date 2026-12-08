#!/usr/bin/env python3
"""Bash の rm を検査する PreToolUse フック。作業・一時ディレクトリ内は素通し、外は確認、致命的な対象は拒否。"""
import glob
import json
import os
import re
import shlex
import sys

RM_WORD = re.compile(r"\brm\b")
PUNCT = "();<>|&\n"
HEREDOC_RE = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
MKTEMP_RE = re.compile(r"^\$\(\s*mktemp(\s+-[dqu]+)*(\s+-t\s+[\w.-]+)?\s*\)$")
WRAPPER_ARG_RE = re.compile(r"^(-.*|\d+[smhd]?)$")
GLOB_CHARS = "*?["
WRAPPERS = {"command", "builtin", "nice", "nohup", "time", "exec", "noglob", "caffeinate", "timeout", "gtimeout"}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "}"}
DECLARATIONS = {"export", "local", "declare", "typeset", "readonly"}
SHELLS = {"sh", "bash", "zsh"}
SYSTEM_DIRS = {
    "/", "/System", "/Library", "/Applications", "/Users", "/Volumes", "/usr", "/bin", "/sbin",
    "/etc", "/var", "/tmp", "/opt", "/cores", "/dev", "/private", "/private/etc", "/private/var",
    "/private/tmp",
}
MAX_DEPTH = 5


def within(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def ancestor_or_self(path, roots):
    return any(within(r, path) for r in roots)


def realish(path):
    """親ディレクトリだけ実体パスに解決する（rm はリンク自体を消すため末尾は解決しない）。"""
    if path == "/":
        return "/"
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def strip_heredocs(command):
    lines = command.split("\n")
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in HEREDOC_RE.finditer(line):
            dash, delimiter = m.group(1), m.group(3)
            while i < len(lines):
                body = lines[i].lstrip("\t") if dash else lines[i]
                i += 1
                if body == delimiter:
                    break
    return "\n".join(out)


def tokenize(command):
    lex = shlex.shlex(command, posix=True, punctuation_chars=PUNCT)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def is_punct(token):
    return token != "" and all(c in PUNCT for c in token)


def find_close(tokens, start):
    """tokens[start] の先頭の ( に対応する ) を含むトークンの位置と、その ) より後ろの残りを返す。"""
    depth = 0
    for k in range(start, len(tokens)):
        if not is_punct(tokens[k]):
            continue
        for p, ch in enumerate(tokens[k]):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return k, tokens[k][p + 1:]
    return len(tokens), ""


def substitutions(word):
    found = re.findall(r"`([^`]*)`", word)
    start = word.find("$(")
    while start != -1:
        depth = 0
        for j in range(start + 1, len(word)):
            if word[j] == "(":
                depth += 1
            elif word[j] == ")":
                depth -= 1
                if depth == 0:
                    found.append(word[start + 2:j])
                    break
        else:
            found.append(word[start + 2:])
        start = word.find("$(", start + 2)
    return found


class Context:
    def __init__(self, home, work_roots, tmp_roots, env):
        self.home = home
        self.work_roots = work_roots
        self.tmp_roots = tmp_roots
        self.env = env

    @classmethod
    def from_env(cls, cwd):
        home = os.path.realpath(os.path.expanduser("~"))
        project = os.environ.get("CLAUDE_PROJECT_DIR") or cwd
        candidates = [project]
        settings_files = [
            os.path.join(project, ".claude", "settings.json"),
            os.path.join(project, ".claude", "settings.local.json"),
            os.path.join(home, ".claude", "settings.json"),
            os.path.join(home, ".claude", "settings.local.json"),
        ]
        for path in settings_files:
            # 設定ファイルが無い・読めない場合はその分の作業ディレクトリを足さずに続ける
            try:
                with open(path) as fh:
                    dirs = (json.load(fh).get("permissions") or {}).get("additionalDirectories") or []
            except (OSError, ValueError):
                continue
            candidates += [os.path.join(project, os.path.expanduser(d)) for d in dirs]
        candidates.append(cwd)
        work = []
        for c in candidates:
            r = os.path.realpath(c)
            if ancestor_or_self(r, [home]) or any(within(r, w) for w in work):
                continue
            work.append(r)
        tmp = [os.path.realpath("/tmp")]
        if os.environ.get("TMPDIR"):
            tmp.append(os.path.realpath(os.environ["TMPDIR"]))
        env = {k: os.environ[k] for k in ("HOME", "TMPDIR", "USER", "CLAUDE_PROJECT_DIR") if k in os.environ}
        return cls(home, work, tmp, env)


class Analyzer:
    def __init__(self, ctx, cwd, variables=None, depth=0):
        self.ctx = ctx
        self.cwd = cwd
        self.vars = dict(variables or {})
        self.depth = depth
        self.stack = []
        self.findings = []

    def add(self, level, reason):
        self.findings.append((level, reason))

    def run(self, command):
        if self.depth > MAX_DEPTH:
            self.add("ask", "入れ子が深すぎて rm の対象を判定できない")
            return
        command = strip_heredocs(command).replace("\\\n", " ")
        try:
            tokens = tokenize(command)
        except ValueError:
            if RM_WORD.search(command):
                self.add("ask", "コマンドを解析できず rm の対象を判定できない")
            return
        self.walk(tokens)

    def walk(self, tokens):
        tokens = list(tokens)
        segment = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if not is_punct(tok):
                segment.append(tok)
                i += 1
                continue
            if tok.startswith("(") and segment and segment[-1].endswith("$"):
                end, rest = find_close(tokens, i)
                inner = tokens[i + 1:end]
                sub = Analyzer(self.ctx, self.cwd, self.vars, self.depth + 1)
                sub.walk(inner)
                self.findings += sub.findings
                segment[-1] += "(" + " ".join(inner) + ")"
                if rest:
                    tokens[end] = rest
                    i = end
                else:
                    i = end + 1
                continue
            if "<" in tok or ">" in tok:
                if segment and segment[-1].isdigit():
                    segment.pop()
                i += 2
                continue
            self.process(segment)
            segment = []
            for ch in tok:
                if ch == "(":
                    self.stack.append(self.cwd)
                elif ch == ")" and self.stack:
                    self.cwd = self.stack.pop()
            i += 1
        self.process(segment)

    def sub_analyze(self, command):
        sub = Analyzer(self.ctx, self.cwd, self.vars, self.depth + 1)
        sub.run(command)
        self.findings += sub.findings

    def process(self, words):
        if not words:
            return
        for w in words:
            for inner in substitutions(w):
                self.sub_analyze(inner)
        i = 0
        while i < len(words) and ASSIGN_RE.match(words[i]):
            i += 1
        if i == len(words):
            for w in words:
                self.assign(w)
            return
        cmd, args = words[i], words[i + 1:]
        if cmd in DECLARATIONS:
            for a in args:
                if ASSIGN_RE.match(a):
                    self.assign(a)
            return
        while True:
            name = os.path.basename(cmd)
            if name in KEYWORDS and args:
                cmd, args = args[0], args[1:]
            elif name in WRAPPERS or name == "env":
                j = 0
                while j < len(args) and (WRAPPER_ARG_RE.match(args[j]) or (name == "env" and ASSIGN_RE.match(args[j]))):
                    j += 1
                if j >= len(args):
                    return
                cmd, args = args[j], args[j + 1:]
            else:
                break
        name = os.path.basename(cmd)
        if name in ("cd", "pushd"):
            self.change_dir(args)
        elif name == "popd":
            self.cwd = None
        elif name in SHELLS:
            for j, a in enumerate(args):
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                    if j + 1 < len(args):
                        self.sub_analyze(args[j + 1])
                    break
        elif name == "trap" and args:
            self.sub_analyze(args[0])
        elif name == "eval":
            self.sub_analyze(" ".join(args))
        elif name == "xargs" and any(os.path.basename(a) == "rm" for a in args):
            self.add("ask", "xargs 経由の rm は対象を判定できない")
        elif name == "find" and any(os.path.basename(a) == "rm" for a in args):
            self.add("ask", "find 経由の rm は対象を判定できない")
        elif name == "rm":
            self.check_rm(args)

    def assign(self, word):
        name, value = ASSIGN_RE.match(word).groups()
        if MKTEMP_RE.match(value):
            self.vars[name] = os.path.join(self.ctx.env.get("TMPDIR") or "/tmp", "mktemp.XXXXXXXX")
        else:
            self.vars[name] = self.expand(value)

    def change_dir(self, args):
        if "-" in args:
            self.cwd = None
            return
        rest = [a for a in args if not a.startswith("-")]
        self.cwd = self.resolve(rest[0] if rest else "~")

    def expand(self, word):
        if "$(" in word or "`" in word:
            return None
        unresolved = False

        def repl(m):
            nonlocal unresolved
            name = m.group(1) or m.group(2)
            if name == "PWD":
                value = self.cwd
            elif name in self.vars:
                value = self.vars[name]
            else:
                value = self.ctx.env.get(name)
            if value is None:
                unresolved = True
                return ""
            return value

        out = VAR_RE.sub(repl, word)
        if unresolved or "$" in out:
            return None
        if out == "~" or out.startswith("~/"):
            return self.ctx.home + out[1:]
        if out.startswith("~"):
            return None
        return out

    def resolve(self, word):
        out = self.expand(word)
        if out is None:
            return None
        if not os.path.isabs(out):
            if self.cwd is None:
                return None
            out = os.path.join(self.cwd, out)
        return os.path.normpath(out)

    def check_rm(self, args):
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
    analyzer = Analyzer(ctx, os.path.realpath(cwd) if cwd else None)
    analyzer.run(command)
    for level in ("deny", "ask"):
        reasons = list(dict.fromkeys(r for lv, r in analyzer.findings if lv == level))
        if reasons:
            return level, reasons
    return None, []


def main():
    data = json.load(sys.stdin)
    command = (data.get("tool_input") or {}).get("command") or ""
    if data.get("tool_name") != "Bash" or not RM_WORD.search(command):
        return
    cwd = data.get("cwd") or os.getcwd()
    # 判定中の想定外エラーで素通しにしないよう、失敗時は確認に倒す
    try:
        decision, reasons = decide(command, cwd, Context.from_env(cwd))
    except Exception as e:
        decision, reasons = "ask", [f"判定に失敗した（{type(e).__name__}: {e}）"]
    if decision:
        output = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": "rm ガード: " + " / ".join(reasons[:5]),
            }
        }
        print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
