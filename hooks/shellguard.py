#!/usr/bin/env python3
"""Bash の PreToolUse フック（rm・curl ガード）が共有する、コマンドの字句解析と判定の部品。"""
import itertools
import json
import os
import re
import sys

OPERATORS = ("<<<", "&>>", "&&", "||", "|&", ";;", ">>", "<<", "<&", ">&", "&>", "<>", ">|",
             "(", ")", "<", ">", "|", ";", "&", "\n")
OPERATOR_SET = frozenset(OPERATORS)
OPERATOR_CHARS = frozenset("();<>|&\n")
REDIRECTS = {"<", ">", ">>", "<<", "<<<", "<&", ">&", "&>", "&>>", "<>", ">|"}
PIPES = {"|", "|&"}
CHAIN_ENDS = {";", ";;", "&", "\n"}
PROCESS_PREFIXES = ("<(", ">(", "=(")
# 引用符の中の特殊文字の置き換え先
QUOTED = {c: chr(0xE000 + k) for k, c in enumerate("$`();<>|&\n")}
UNQUOTE = {ord(v): k for k, v in QUOTED.items()}
HEREDOC_MARK = chr(0xE0FF)
ANSI_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
                "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
VAR_RE = re.compile(r"\$(?:\{[=~^]*([A-Za-z_][A-Za-z0-9_]*|[0-9]+)\}|[=~^]*([A-Za-z_][A-Za-z0-9_]*|[0-9]))")
NAME_TAIL_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)$")
EVAL_FLAG_RE = re.compile(r"\$\{\(([^)]*)\)([A-Za-z_][A-Za-z0-9_]*)?")
BRACE_EXPANSION_RE = re.compile(r"\{[^{}]*(,|\.\.)[^{}]*\}")
DIR_REF_RE = re.compile(r"[^$]*\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)(?:/[^$]*)?")
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?(\+?)=(.*)$", re.S)
MKTEMP_RE = re.compile(r"^\$\(\s*mktemp(\s+-[dqu]+)*(\s+-t\s+[\w.-]+)?\s*\)$")
LITERAL_NAME_RE = re.compile(r"[\w.+-]+")
ECHO_OPT_RE = re.compile(r"^-[neE]+$")
WRAPPER_ARG_RE = re.compile(r"^(-.*|\d+[smhd]?)$")
WRAPPERS = {"command", "builtin", "nice", "nohup", "time", "exec", "noglob", "nocorrect", "caffeinate",
            "timeout", "gtimeout", "stdbuf"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "while", "until", "do", "done", "!", "{", "}", "esac"}
GROUP_CLOSERS = {"{": "}", "if": "fi", "while": "done", "until": "done", "for": "done", "select": "done",
                 "case": "esac"}
DECLARATIONS = {"export", "local", "declare", "typeset", "readonly"}
VAR_WRITERS = {"read", "mapfile", "readarray", "unset", "getopts", "printf", "vared", "zparseopts"}
# 引数に書いた名前の変数を書き換えるコマンドと、どの変数を書き換えるか読み取れないコマンド
NAME_WRITERS = VAR_WRITERS | DECLARATIONS | {"for", "select", "let"}
UNKNOWN_WRITERS = {"eval", "source", "."}
ASSIGN_EXPANSION_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):{0,2}=")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
PYTHON_RE = re.compile(r"^python[0-9.]*$")
# インタプリタごとの、コードを引数で受け取る短いオプションの文字と、値を取るオプション
INTERPRETERS = {
    "python": ("cm", {"-W", "-X"}),
    "ruby": ("e", {"-I", "-r"}),
    "perl": ("eE", {"-I", "-M", "-m"}),
    "node": ("ep", {"-r", "--require", "--import", "--loader"}),
    "nodejs": ("ep", {"-r", "--require", "--import", "--loader"}),
    "php": ("r", {"-c", "-d", "-z"}),
    "osascript": ("e", {"-l", "-s"}),
}
CODE_LONG_OPTS = {"--eval", "--print"}
STDIN_PATHS = {"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
XARGS_VALUE_OPTS = {"-L", "-n", "-P", "-R", "-S", "-s", "-E", "-d", "-a", "-e"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
MAX_DEPTH = 5
MAX_CHOICES = 64
GLOB_CHARS = "*?["
# for の語の先頭にあると、語がそのままの値にならない書き方（プロセス置換・zsh の =コマンド）
LOOP_WORD_EXPANSIONS = PROCESS_PREFIXES + ("=",)


def within(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def ancestor_or_self(path, roots):
    return any(within(r, path) for r in roots)


def strip_quotes(command):
    """引用符とバックスラッシュを除く。"""
    return re.sub(r"[\"'\\]", "", command)


def quote_chars(text):
    return "".join(QUOTED.get(c, c) for c in text)


def restore(text):
    """引用符の中の特殊文字を元に戻す。"""
    return text.translate(UNQUOTE)


class Word(str):
    """字句解析した語。splits は引用符の外に展開（単語分割の対象）が、globs はパス名展開の文字があるか。"""

    splits = False
    globs = False


def reword(old, text):
    word = Word(text)
    word.splits = getattr(old, "splits", False)
    word.globs = getattr(old, "globs", False)
    return word


class Heredoc(str):
    """ヒアドキュメントの本文。expands は区切りが引用されておらず本文が展開されるか。"""

    expands = False


def brace_tail(text):
    """末尾の $名前 を ${名前} にし、後に続く文字と名前がつながらないようにする。"""
    m = NAME_TAIL_RE.search(text)
    return text[:m.start()] + "${" + m.group(1) + "}" if m else text


def shell_quote(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


def lex(text, heredocs, i=0, nested=False):
    """コマンド文字列を語と演算子に分け、(トークン, 読み終えた位置) を返す。ヒアドキュメントの本文は heredocs に入れる。"""
    tokens = []
    word = []
    in_word = False
    splits = False
    globs = False
    pending = []
    depth = 0
    n = len(text)

    def flush():
        nonlocal word, in_word, splits, globs
        if in_word:
            token = Word("".join(word))
            token.splits, token.globs = splits, globs
            tokens.append(token)
        word, in_word, splits, globs = [], False, False, False

    while i < n:
        c = text[i]
        if c in " \t\r":
            flush()
            i += 1
        elif c == "\\":
            if i + 1 < n and text[i + 1] != "\n":
                word.append(QUOTED.get(text[i + 1], text[i + 1]))
                in_word = True
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            if end == -1:
                raise ValueError("' が閉じていない")
            word = [brace_tail("".join(word)), quote_chars(text[i + 1:end])]
            in_word = True
            i = end + 1
        elif c == '"':
            part, i = read_double(text, i + 1)
            word = [brace_tail("".join(word)), part]
            in_word = True
        elif text.startswith("$'", i):
            part, i = read_ansi(text, i + 2)
            word = [brace_tail("".join(word)), part]
            in_word = True
        elif text.startswith("$(", i):
            end = match_paren(text, i + 2)
            word.append(text[i:end + 1])
            in_word = splits = True
            i = end + 1
        elif text.startswith("${", i):
            end = match_brace(text, i + 2)
            word.append(text[i:end + 1])
            in_word = splits = True
            i = end + 1
        elif c == "`":
            end = match_backtick(text, i + 1)
            word.append("$(" + text[i + 1:end] + ")")
            in_word = splits = True
            i = end + 1
        elif c == "#" and not in_word:
            end = text.find("\n", i)
            i = n if end == -1 else end
        elif c in "<>=" and not in_word and text.startswith("(", i + 1):
            end = match_paren(text, i + 2)
            tokens.append(text[i:end + 1])
            i = end + 1
        elif c in OPERATOR_CHARS:
            flush()
            op = next(o for o in OPERATORS if text.startswith(o, i))
            if nested and op == ")" and depth == 0:
                return tokens, i
            i += len(op)
            depth += {"(": 1, ")": -1}.get(op, 0)
            tokens.append(op)
            if op == "<<":
                marker, i = read_heredoc_delimiter(text, i, len(heredocs), pending)
                tokens.append(marker)
            elif op == "\n" and pending:
                i = read_heredoc_bodies(text, i, heredocs, pending)
        else:
            word.append(c)
            in_word = True
            splits = splits or (c == "$" and re.match(r"[A-Za-z_=~^]", text[i + 1:i + 2]) is not None)
            globs = globs or c in GLOB_CHARS
            i += 1
    if nested:
        raise ValueError(") が閉じていない")
    flush()
    return tokens, i


def read_double(text, i):
    out = []
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            return brace_tail("".join(out)), i + 1
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in '$`"\\':
                out.append(QUOTED.get(nxt, nxt))
            elif nxt != "\n":
                out.append("\\" + QUOTED.get(nxt, nxt))
            i += 2
        elif text.startswith("$(", i):
            end = match_paren(text, i + 2)
            out.append(text[i:end + 1])
            i = end + 1
        elif text.startswith("${", i):
            end = match_brace(text, i + 2)
            out.append(text[i:end + 1])
            i = end + 1
        elif c == "`":
            end = match_backtick(text, i + 1)
            out.append("$(" + text[i + 1:end] + ")")
            i = end + 1
        else:
            out.append(c if c == "$" else QUOTED.get(c, c))
            i += 1
    raise ValueError('" が閉じていない')


def read_ansi(text, i):
    out = []
    n = len(text)
    while i < n:
        c = text[i]
        if c == "'":
            return quote_chars("".join(out)), i + 1
        if c != "\\" or i + 1 >= n:
            out.append(c)
            i += 1
            continue
        nxt = text[i + 1]
        m = None
        if nxt == "x":
            m = re.match(r"[0-9A-Fa-f]{1,2}", text[i + 2:i + 4])
        elif nxt in "uU":
            m = re.match(r"[0-9A-Fa-f]{1,%d}" % (4 if nxt == "u" else 8), text[i + 2:])
        if m:
            out.append(chr(int(m.group(), 16)))
            i += 2 + len(m.group())
        elif nxt in "01234567":
            m = re.match(r"[0-7]{1,3}", text[i + 1:])
            out.append(chr(int(m.group(), 8)))
            i += 1 + len(m.group())
        elif nxt == "c" and i + 2 < n:
            out.append(chr(ord(text[i + 2]) & 0x1F))
            i += 3
        else:
            out.append(ANSI_ESCAPES.get(nxt, "\\" + nxt))
            i += 2
    raise ValueError("$' が閉じていない")


def match_paren(text, i):
    """text[i] から読み、対応する ) の位置を返す。"""
    return lex(text, {}, i, nested=True)[1]


def match_brace(text, i):
    depth = 1
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("} が閉じていない")


def match_backtick(text, i):
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            return i
        i += 1
    raise ValueError("` が閉じていない")


def read_heredoc_delimiter(text, i, count, pending):
    dash = text.startswith("-", i)
    i += 1 if dash else 0
    while i < len(text) and text[i] in " \t":
        i += 1
    delimiter = []
    start = i
    while i < len(text) and text[i] not in " \t\r" and text[i] not in OPERATOR_CHARS:
        c = text[i]
        if c in "'\"":
            end = text.find(c, i + 1)
            if end == -1:
                raise ValueError("ヒアドキュメントの区切りの引用符が閉じていない")
            delimiter.append(text[i + 1:end])
            i = end + 1
        elif c == "\\" and i + 1 < len(text):
            delimiter.append(text[i + 1])
            i += 2
        else:
            delimiter.append(c)
            i += 1
    marker = HEREDOC_MARK + str(count + len(pending))
    quoted = any(c in "'\"\\" for c in text[start:i])
    pending.append((marker, "".join(delimiter), dash, quoted))
    return marker, i


def read_heredoc_bodies(text, i, heredocs, pending):
    for marker, delimiter, dash, quoted in pending:
        body = []
        while i < len(text):
            end = text.find("\n", i)
            line = text[i:] if end == -1 else text[i:end]
            i = len(text) if end == -1 else end + 1
            if (line.lstrip("\t") if dash else line) == delimiter:
                break
            body.append(line)
        heredocs[marker] = Heredoc("\n".join(body))
        heredocs[marker].expands = not quoted
    pending.clear()
    return i


def inner_commands(word):
    """語の中のコマンド置換・プロセス置換を (コマンド, 出力を受け取る側か) の一覧で返す。"""
    if word.startswith(PROCESS_PREFIXES) and word.endswith(")"):
        return [(word[2:-1], word[0] == ">")]
    found = []
    start = word.find("$(")
    while start != -1:
        try:
            end = match_paren(word, start + 2)
        except (ValueError, RecursionError):
            found.append((word[start + 2:], False))
            break
        found.append((word[start + 2:end], False))
        start = word.find("$(", end + 1)
    return found


def body_commands(body):
    """展開されるヒアドキュメント本文の中のコマンド置換を返す。"""
    found = []
    i = 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
        elif body.startswith("$(", i):
            end = match_paren(body, i + 2)
            found.append(body[i + 2:end])
            i = end + 1
        elif body[i] == "`":
            end = match_backtick(body, i + 1)
            found.append(body[i + 1:end])
            i = end + 1
        else:
            i += 1
    return found


def closing_loops(words):
    """語の並びが閉じるループの数。done は、予約語として読まれる位置（先頭から続く予約語の中と ]] の直後）のものを数える。"""
    count = 0
    reserved = True
    for w in words:
        if reserved and w == "done":
            count += 1
        reserved = w in KEYWORDS or w == "]]"
    return count


def find_close(tokens, start):
    depth = 0
    for k in range(start, len(tokens)):
        depth += {"(": 1, ")": -1}.get(tokens[k], 0)
        if depth == 0:
            return k
    return len(tokens)


def function_bodies(tokens):
    """トークン列にある関数定義を (名前, 本体のトークン) で返す。本体の範囲を読み取れなければ本体は None。"""
    found = []
    for k, tok in enumerate(tokens):
        if tok == "(" and tokens[k + 1:k + 2] == [")"] and k and tokens[k - 1] not in OPERATOR_SET:
            name, start = tokens[k - 1], k + 2
        elif tok == "function" and tokens[k + 1:k + 2] and tokens[k + 1] not in OPERATOR_SET:
            name, start = tokens[k + 1], k + 2
            if tokens[start:start + 2] == ["(", ")"]:
                start += 2
        else:
            continue
        while tokens[start:start + 1] == ["\n"]:
            start += 1
        body = None
        if tokens[start:start + 1] == ["{"]:
            depth = 0
            for end in range(start, len(tokens)):
                depth += {"{": 1, "}": -1}.get(tokens[end], 0)
                if depth == 0:
                    body = tokens[start + 1:end]
                    break
        elif tokens[start:start + 1] == ["("] and find_close(tokens, start) < len(tokens):
            body = tokens[start + 1:find_close(tokens, start)]
        found.append((str(name), body))
    return found


def body_writes(body):
    """関数の本体が書き換えうる変数の名前と、本体が呼ぶコマンドの名前。読み取れなければ None。"""
    names, commands = set(), set()
    command = None
    skip = False
    for tok in body:
        if skip:
            skip = False
        elif tok in REDIRECTS:
            skip = True
        elif tok in OPERATOR_SET:
            command = None
        else:
            names.update(m.group(1) for m in ASSIGN_EXPANSION_RE.finditer(tok))
            assigned = ASSIGN_RE.match(tok)
            if command is None and assigned:
                names.add(assigned.group(1))
            elif command is None and tok not in KEYWORDS:
                command = restore(tok)
                if command in WRAPPERS or command == "env":
                    command = None
                elif "$" in command or command in UNKNOWN_WRITERS:
                    return None
                else:
                    commands.add(command)
            elif command in NAME_WRITERS:
                arg = assigned.group(1) if assigned else tok
                if NAME_RE.match(arg):
                    names.add(str(arg))
    return names, commands


def script_source(name, args):
    """シェル・インタプリタ・source・eval がコードをどこから読むかを (種類, 値) で返す。対象外は None。"""
    if name in SHELLS:
        return shell_source(args)
    interpreter = "python" if PYTHON_RE.match(name) else name
    if interpreter in INTERPRETERS:
        return interpreter_source(args, *INTERPRETERS[interpreter])
    if name in ("source", ".") and args:
        return ("stdin", None) if args[0] in STDIN_PATHS else ("file", args[0])
    if name == "eval":
        return "code", None
    return None


def shell_source(args):
    code, stdin, rest = shell_operands(args)
    if code:
        return "code", rest[0] if rest else None
    if stdin or not rest or rest[0] in STDIN_PATHS:
        return "stdin", None
    return "file", rest[0]


def shell_operands(args):
    """シェルの引数を (-c があるか, -s があるか, オプションの後に続く引数) に分ける。"""
    code = stdin = False
    j = 0
    while j < len(args):
        a = args[j]
        if a in ("-", "--"):
            j += 1
            break
        if a.startswith("--"):
            j += 2 if a in ("--rcfile", "--init-file") else 1
        elif a[:1] in "-+" and len(a) > 1:
            if a[0] == "-":
                code = code or "c" in a[1:]
                stdin = stdin or "s" in a[1:]
            j += 1 + a.count("o") + a.count("O")
        else:
            break
    return code, stdin, args[j:]


def sets_positionals(args):
    """set の引数が位置パラメータを置き換えるか。"""
    j = 0
    while j < len(args):
        a = args[j]
        if a in ("-", "--") or a[:1] not in "-+" or len(a) == 1:
            return True
        j += 1 + a[1:].count("o")
    return False


def interpreter_source(args, code_letters, value_opts):
    j = 0
    while j < len(args):
        a = args[j]
        following = args[j + 1] if j + 1 < len(args) else None
        if a == "--":
            j += 1
            break
        if a in value_opts:
            j += 2
        elif a.startswith("--"):
            key, eq, value = a.partition("=")
            if key in CODE_LONG_OPTS:
                return "code", value if eq else following
            j += 1
        elif a.startswith("-") and len(a) > 1:
            k = next((k for k in range(1, len(a)) if a[k] in code_letters), None)
            if a[:2] not in value_opts and k is not None:
                return "code", a[k + 1:] or following
            j += 1
        else:
            break
    if j < len(args) and args[j] not in STDIN_PATHS:
        return "file", args[j]
    return "stdin", None


def executed_commands(name, args):
    """xargs・find が実行するコマンドを語の一覧で返す。差し込まれる引数は解決できない変数に置き換える。"""
    placeholder = f"${name.upper()}_ARG"
    if name == "xargs":
        replace = None
        j = 0
        while j < len(args) and args[j].startswith("-"):
            a = args[j]
            if a[:2] in ("-I", "-J"):
                replace = a[2:] or (args[j + 1] if j + 1 < len(args) else None)
                j += 1 if a[2:] else 2
            else:
                j += 2 if a in XARGS_VALUE_OPTS else 1
        words = args[j:]
        if replace:
            words = [w.replace(replace, placeholder) for w in words]
        return [words] if words else []
    found = []
    for k, a in enumerate(args):
        if a in FIND_EXEC:
            end = next((m for m in range(k + 1, len(args)) if restore(args[m]) in (";", "+")), len(args))
            if k + 1 < end:
                found.append([w.replace("{}", placeholder) for w in args[k + 1:end]])
    return found


def loopback_names(path="/etc/hosts"):
    names = set()
    # hosts を読めない場合は既定のローカル名だけで判定を続ける
    try:
        with open(path) as fh:
            for line in fh:
                fields = line.split("#", 1)[0].split()
                if len(fields) > 1 and (fields[0].startswith("127.") or fields[0] == "::1"):
                    names.update(n.lower() for n in fields[1:])
    except OSError:
        pass
    return frozenset(names)


class Partial(str):
    """先頭だけが分かっている変数の値。"""


class Choices(Partial):
    """候補のどれかに決まる変数の値（for の変数）。先頭が分からない値としても扱える。"""

    def __new__(cls, values):
        self = super().__new__(cls, "")
        self.values = tuple(values)
        return self


class Context:
    def __init__(self, home, work_roots, tmp_roots, env, local_names=frozenset()):
        self.home = home
        self.work_roots = work_roots
        self.tmp_roots = tmp_roots
        self.env = env
        self.local_names = local_names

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
        keys = {"HOME", "TMPDIR", "USER", "CLAUDE_PROJECT_DIR", "CURL_HOME", "XDG_CONFIG_HOME"}
        env = {k: v for k, v in os.environ.items() if k in keys or k.lower().endswith("_proxy")}
        return cls(home, work, tmp, env, loopback_names())


class Segment:
    """パイプ・; などで区切られた 1 つの単純コマンド。"""

    def __init__(self, words=None, piped=False, prev_op=None, source=None):
        self.words = list(words or [])
        self.redirects = []
        self.piped = piped
        self.prev_op = prev_op
        self.next_op = None
        self.source = source
        self.name = None
        self.args = []


class Analyzer:
    """コマンドを解析し、実行されるコマンドごとにガードの handle を呼ぶ。"""

    TARGET = ""
    WORD_RE = re.compile(r"(?!)")

    def __init__(self, ctx, cwd, variables=None, raw=None, depth=0, shared=None, state=None):
        self.ctx = ctx
        self.cwd = cwd
        self.vars = dict(variables or {})
        self.raw = dict(raw or {})
        self.depth = depth
        self.shared = self.new_shared() if shared is None else shared
        self.state = ({"heredocs": {}, "functions": set(), "aliases": {}, "writes": {}, "made_dirs": set()}
                      if state is None else state)
        self.stack = []
        self.chain = []
        self.chain_or = False
        self.case_bases = []
        self.piped_closers = []
        self.open_braces = 0
        self.loops = []
        self.pending_loop = None
        self.findings = []

    def new_shared(self):
        return {}

    def child(self, shared=None):
        return type(self)(self.ctx, self.cwd, self.vars, self.raw, self.depth + 1,
                          self.shared if shared is None else shared, self.state)

    def add(self, level, reason):
        self.findings.append((level, reason))

    def run(self, command, piped=False):
        if self.depth > MAX_DEPTH:
            if self.WORD_RE.search(strip_quotes(command)):
                self.add("ask", f"入れ子が深すぎて {self.TARGET} を判定できない")
            return
        try:
            tokens, _ = lex(command, self.state["heredocs"])
        except (ValueError, RecursionError):
            if self.WORD_RE.search(strip_quotes(command)):
                self.add("ask", f"コマンドを解析できず {self.TARGET} を判定できない")
            return
        self.walk(tokens, piped)

    def sub_analyze(self, command, piped=False):
        sub = self.child()
        sub.run(command, piped)
        self.findings += sub.findings

    def analyze_inner(self, word):
        for inner, piped in inner_commands(word):
            self.sub_analyze(inner, piped)

    def analyze_eval_flags(self, word):
        """zsh の (e) フラグで変数の値を評価する展開を調べる。"""
        for m in EVAL_FLAG_RE.finditer(word):
            if "e" not in m.group(1):
                continue
            if m.group(2) and self.raw.get(m.group(2)):
                self.analyze_inner(restore(self.raw[m.group(2)]))
            elif self.WORD_RE.search(strip_quotes(restore(word))):
                self.add("ask", f"zsh の (e) フラグの展開 {word} を判定できない")

    def analyze_body(self, body):
        """展開されるヒアドキュメント本文のコマンド置換を調べる。"""
        try:
            texts = body_commands(body)
        except (ValueError, RecursionError):
            if self.WORD_RE.search(strip_quotes(body)):
                self.add("ask", f"ヒアドキュメントを解析できず {self.TARGET} を判定できない")
            return
        for text in texts:
            self.sub_analyze(text)

    def walk(self, tokens, piped=False):
        for name, body in function_bodies(tokens):
            # 同じ名前の定義が複数あれば、どれが呼ばれてもよいように合わせる
            writes = body_writes(body) if body is not None else None
            known = self.state["writes"].get(name, (set(), set()))
            self.state["writes"][name] = (None if writes is None or known is None
                                          else (known[0] | writes[0], known[1] | writes[1]))
        seg = Segment(piped=piped)
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok not in OPERATOR_SET:
                seg.words.append(tok)
                i += 1
            elif tok in REDIRECTS:
                if seg.words and seg.words[-1].isdigit():
                    seg.words.pop()
                target = tokens[i + 1] if i + 1 < len(tokens) and tokens[i + 1] not in OPERATOR_SET else None
                seg.redirects.append((tok, target))
                i += 1 if target is None else 2
            elif tok == "(" and seg.words and tokens[i + 1:i + 2] == [")"]:
                self.state["functions"].add(seg.words[-1])
                seg = Segment(piped=bool(self.piped_closers))
                i += 2
            elif tok == "(" and seg.words and ASSIGN_RE.match(seg.words[-1]) and seg.words[-1].endswith("="):
                end = find_close(tokens, i)
                for w in tokens[i + 1:end]:
                    self.analyze_inner(w)
                self.forget(ASSIGN_RE.match(seg.words.pop()).group(1), " ".join(tokens[i + 1:end]))
                i = end + 1
            elif tok == "(":
                group_piped = seg.piped and not seg.words
                self.finish(seg, tok)
                self.stack.append((self.cwd, dict(self.vars), dict(self.raw), self.chain, self.chain_or))
                self.chain, self.chain_or = [], False
                if group_piped:
                    self.piped_closers.append(")")
                seg = Segment(piped=bool(self.piped_closers), prev_op=tok)
                i += 1
            elif tok == ")":
                self.finish(seg, tok)
                if self.stack and not self.in_case_patterns():
                    self.end_chain()
                    self.cwd, self.vars, self.raw, self.chain, self.chain_or = self.stack.pop()
                    if self.piped_closers and self.piped_closers[-1] == ")":
                        self.piped_closers.pop()
                seg = Segment(piped=bool(self.piped_closers), prev_op=tok)
                i += 1
            else:
                self.finish(seg, tok)
                if tok == "||":
                    self.chain_or = True
                elif tok in CHAIN_ENDS:
                    self.end_chain()
                seg = Segment(piped=tok in PIPES or bool(self.piped_closers), prev_op=tok,
                              source=seg if tok in PIPES else None)
                i += 1
        self.finish(seg, None)
        self.end_chain()
        while self.loops:
            self.leave_loop()

    def in_case_patterns(self):
        return bool(self.case_bases) and self.case_bases[-1] == len(self.stack)

    def finish(self, seg, next_op):
        seg.next_op = next_op
        self.process(seg)

    def end_chain(self):
        for name in self.chain:
            self.vars[name] = None
        self.chain, self.chain_or = [], False

    def process(self, seg):
        self.track_loop(seg.words)
        for w in seg.words + [t for _, t in seg.redirects if t]:
            self.analyze_inner(w)
            self.analyze_eval_flags(w)
        for op, target in seg.redirects:
            body = self.state["heredocs"].get(target) if op == "<<" else None
            if body is not None and body.expands:
                self.analyze_body(body)
        words = list(seg.words)
        while words and words[0].startswith("{") and len(words[0]) > 1 and not BRACE_EXPANSION_RE.search(words[0]):
            words[0] = reword(words[0], words[0][1:])
            self.open_braces += 1
        if self.open_braces and words and words[-1].endswith("}") and len(words[-1]) > 1 and "{" not in words[-1]:
            words[-1] = reword(words[-1], words[-1][:-1])
            self.open_braces -= 1
        if not words:
            return
        if seg.piped and words[0] in GROUP_CLOSERS:
            self.piped_closers.append(GROUP_CLOSERS[words[0]])
        elif self.piped_closers and words[0] == self.piped_closers[-1]:
            self.piped_closers.pop()
        uncertain = (seg.piped or seg.next_op in ("|", "|&", "&") or seg.prev_op == "||" or self.chain_or
                     or bool(self.case_bases))
        while words and words[0] in KEYWORDS:
            if words.pop(0) == "esac" and self.case_bases:
                self.case_bases.pop()
            uncertain = True
        if not words:
            return
        if words[0] == "case":
            self.case_bases.append(len(self.stack))
            return
        if seg.next_op == ")" and self.in_case_patterns():
            return
        i = 0
        while i < len(words) and ASSIGN_RE.match(words[i]):
            i += 1
        if i == len(words):
            for w in words:
                self.assign(w, seg, uncertain)
            return
        prefix = list(words[:i])
        cmd, args = words[i], words[i + 1:]
        if cmd in DECLARATIONS:
            special = any(a.startswith("-") and set(a[1:]) & set("naA") for a in args)
            for a in args:
                if ASSIGN_RE.match(a):
                    self.assign(a, seg, uncertain or special)
                elif special and NAME_RE.match(a):
                    self.forget(a)
            return
        if getattr(cmd, "splits", False):
            parts = (self.expand(cmd) or "").split()
            if len(parts) > 1:
                cmd, args = parts[0], parts[1:] + args
        while True:
            resolved = self.command_word(cmd)
            if resolved is None:
                self.unresolved_command(cmd, args, seg, prefix)
                return
            name = os.path.basename(resolved)
            if name == "command" and args and args[0] in ("-v", "-V"):
                return
            if name == "env":
                found = self.env_command(args, prefix)
                if found is None:
                    return
                cmd, args = found
            elif name in WRAPPERS:
                j = 0
                while j < len(args) and WRAPPER_ARG_RE.match(args[j]):
                    j += 1
                if j >= len(args):
                    return
                cmd, args = args[j], args[j + 1:]
            else:
                break
        seg.name, seg.args = name, args
        self.dispatch(name, args, seg, prefix)

    def env_command(self, args, prefix):
        """env の引数から実行するコマンドを (コマンド, 引数) で返す。-S の文字列はここで解析し None を返す。"""
        j = 0
        while j < len(args):
            a = args[j]
            if a == "--":
                j += 1
                break
            if a == "--split-string" or a.startswith("--split-string=") or (
                    a.startswith("-") and not a.startswith("--") and "S" in a):
                if a.startswith("--split-string="):
                    value, rest = a.split("=", 1)[1], args[j + 1:]
                elif a.startswith("-S") and len(a) > 2:
                    value, rest = a[2:], args[j + 1:]
                else:
                    value, rest = (args[j + 1] if j + 1 < len(args) else ""), args[j + 2:]
                self.sub_analyze(" ".join([restore(value)] + [shell_quote(restore(r)) for r in rest]))
                return None
            if a.startswith("-"):
                j += 2 if a in ("-u", "-P", "-C", "--unset", "--chdir") else 1
            elif ASSIGN_RE.match(a):
                prefix.append(a)
                j += 1
            else:
                break
        return (args[j], args[j + 1:]) if j < len(args) else None

    def dispatch(self, name, args, seg, prefix):
        if name in self.state["aliases"]:
            self.sub_analyze(" ".join([self.state["aliases"][name]] + [shell_quote(restore(a)) for a in args]))
            return
        if name == "alias":
            for a in args:
                key, eq, value = restore(a).partition("=")
                if eq:
                    self.state["aliases"][key] = value
            return
        if name in ("cd", "pushd"):
            self.change_dir(args, seg)
            return
        if name == "popd":
            self.cwd = None
            return
        if name in ("for", "select"):
            if args:
                listed = name == "for" and args[1:2] == ["in"] and NAME_RE.match(args[0])
                values = self.loop_values(args[2:]) if listed else None
                self.forget(args[0], " ".join(args[2:]))
                if values:
                    self.pending_loop = (str(args[0]), values)
            return
        if name == "function":
            self.define_function(args, seg)
            return
        if name in self.state["functions"]:
            writes = self.function_writes(name)
            if writes is None:
                self.forget_all()
            for written in writes or ():
                self.forget(written)
            return
        if name in ("xargs", "find"):
            self.run_executed(name, args, seg)
            return
        if name == "trap" and args:
            self.sub_analyze(restore(args[0]))
        elif name == "eval":
            self.run_eval(" ".join(restore(a) for a in args))
        elif name in VAR_WRITERS:
            for a in args:
                if NAME_RE.match(a):
                    self.forget(a)
        elif name in SHELLS or name in ("source", "."):
            self.run_script(name, args, seg)
        elif name == "shift" or (name == "set" and sets_positionals(args)):
            self.forget_positionals()
        elif name == "mkdir":
            made = (self.resolve(a) for a in args if not a.startswith("-"))
            self.state["made_dirs"].update(p for p in made if p)
        self.handle(name, args, seg, prefix)

    def function_writes(self, name, seen=None):
        """関数の呼び出しで書き換わりうる変数の名前。読み取れなければ None。"""
        seen = set() if seen is None else seen
        if name in seen:
            return set()
        seen.add(name)
        entry = self.state["writes"].get(name)
        if entry is None:
            return None
        names = set(entry[0])
        for command in entry[1]:
            if command in self.state["functions"] or command in self.state["writes"]:
                inner = self.function_writes(command, seen)
                if inner is None:
                    return None
                names |= inner
        return names

    def loop_values(self, words):
        """for の in に並ぶ語を、変数が取りうる値の一覧にする。値が決まらない語があれば None。"""
        values = []
        for w in words:
            if getattr(w, "globs", False) or BRACE_EXPANSION_RE.search(w) or w.startswith(LOOP_WORD_EXPANSIONS):
                return None
            expanded = self.expand_all(w)
            if expanded is None:
                return None
            if getattr(w, "splits", False):
                if any(c in v for v in expanded for c in GLOB_CHARS):
                    return None
                expanded = [part for v in expanded for part in v.split()]
            values += expanded
        values = tuple(dict.fromkeys(values))
        return values if len(values) <= MAX_CHOICES else None

    def track_loop(self, words):
        """do・done でループの本体への出入りを追う。for の変数は、本体の中でだけ値の候補を持つ。"""
        if not words:
            return
        pending, self.pending_loop = self.pending_loop, None
        if words[0] == "do":
            name, values = pending or (None, ())
            self.loops.append(name)
            if name:
                self.vars[name] = Choices(values)
        for _ in range(min(closing_loops(words), len(self.loops))):
            self.leave_loop()

    def leave_loop(self):
        name = self.loops.pop()
        if name:
            self.forget(name)

    def define_function(self, args, seg):
        if not args:
            return
        self.state["functions"].add(args[0].split("(")[0])
        rest = args[1:]
        while rest and rest[0] in ("()", "{"):
            rest = rest[1:]
        if rest:
            self.process(Segment(rest, piped=seg.piped))

    def run_executed(self, name, args, seg):
        for words in executed_commands(name, args):
            sub = Segment(words, piped=seg.piped)
            self.process(sub)
            if sub.name == self.TARGET:
                self.executed_target(name)

    def executed_target(self, name):
        """xargs・find が対象のコマンドを実行するときの判定。差し込まれる引数は分からない。"""
        self.add("ask", f"{name} 経由の {self.TARGET} は引数を判定できない")

    def run_script(self, name, args, seg):
        source = script_source(name, args)
        if source is None:
            return
        kind, value = source
        if kind == "code" and value is not None:
            self.run_code(restore(value), shell_operands(args)[2][1:] if name in SHELLS else [])
        elif kind == "stdin":
            for text in self.redirect_code(seg) + (self.pipe_code(seg) or []):
                self.sub_analyze(text)
        if name in ("source", "."):
            self.forget_all()

    def run_code(self, code, operands):
        """sh -c のコード。後に続く引数を $0・$1… として渡す。"""
        sub = self.child()
        sub.forget_positionals()
        try:
            tokens, _ = lex(code, {})
        except (ValueError, RecursionError):
            tokens = None
        # 関数の中の $1 は関数の引数なので、関数を定義するコードには渡さない
        if tokens is not None and not function_bodies(tokens):
            for k, value in enumerate(self.positional_values(operands)):
                sub.vars[str(k)] = value
        sub.run(code)
        self.findings += sub.findings

    def positional_values(self, operands):
        """引数を展開した値の並び。並びがずれうる語（展開できない分割・グロブ）の手前まで。"""
        values = []
        for a in operands:
            if getattr(a, "globs", False) or BRACE_EXPANSION_RE.search(a):
                break
            value = self.expand(a)
            # "$@" や "${arr[@]}" は何語に広がるか分からない
            if value is None and "@" in a:
                break
            if getattr(a, "splits", False):
                if value is None or any(c in value for c in GLOB_CHARS):
                    break
                values += value.split()
            else:
                values.append(value if value is not None else Partial(self.expand_prefix(a)) or None)
        return values

    def forget_positionals(self):
        for name in self.vars:
            if name.isdigit():
                self.vars[name] = None

    def redirect_code(self, seg):
        """ヒアドキュメント・ヒアストリングで標準入力に渡す文字列。"""
        texts = []
        for op, target in seg.redirects:
            if op == "<<" and target in self.state["heredocs"]:
                texts.append(self.state["heredocs"][target])
            elif op == "<<<" and target:
                texts.append(restore(target))
        return texts

    def pipe_code(self, seg):
        """パイプの前のコマンドが出力する文字列のうちコマンドに書かれているもの。分からなければ None。"""
        src = seg.source
        if not seg.piped or src is None:
            return None
        if src.name in ("echo", "printf", "print"):
            return [" ".join(restore(a) for a in src.args if not ECHO_OPT_RE.match(a))]
        if src.name == "cat" and not src.args:
            return self.redirect_code(src) or None
        return None

    def run_eval(self, code):
        sub = self.child()
        sub.run(code)
        self.findings += sub.findings
        self.vars, self.raw, self.cwd = sub.vars, sub.raw, sub.cwd

    def handle(self, name, args, seg, prefix):
        """ガードごとの判定。name はコマンド名（basename）、prefix は前置きの変数代入。"""

    def unresolved_command(self, word, args, seg, prefix):
        if self.mentions_target(word):
            self.add("ask", f"コマンド名 {word} を解決できない")

    def mentions_target(self, word, seen=None):
        """語か、語が参照する変数の代入元に、対象コマンドの名前が出てくるか。"""
        seen = set() if seen is None else seen
        if self.WORD_RE.search(strip_quotes(restore(word))):
            return True
        return any(self.mentions_target(self.raw[n], seen) for n in self.referenced(word, seen))

    def referenced(self, word, seen):
        """語が参照する変数のうち、代入元の文字列が分かっていてまだ辿っていないもの。"""
        names = []
        for m in VAR_RE.finditer(word):
            name = m.group(1) or m.group(2)
            if name not in seen and self.raw.get(name):
                seen.add(name)
                names.append(name)
        return names

    def finalize(self):
        """コマンド全体を解析し終えた後のガードごとの判定。"""

    def command_word(self, word):
        if word.startswith("=") and len(word) > 1:
            word = word[1:]
        if "$" not in word:
            return restore(word)
        out = self.expand(word)
        if out is not None:
            return out
        tail = word.rsplit("/", 1)
        if len(tail) == 2 and LITERAL_NAME_RE.fullmatch(tail[1]) and DIR_REF_RE.fullmatch(tail[0]):
            return tail[1]
        return None

    def split_words(self, args):
        """引用符の外の展開を単語分割した引数と、展開できず分割を判定できない引数を返す。"""
        out = []
        unresolved = []
        for a in args:
            if not getattr(a, "splits", False):
                out.append(a)
                continue
            values = self.expand_all(a)
            if values is not None and len(values) == 1:
                out += values[0].split()
                continue
            # 候補が複数ある語は、どの候補でも 1 語のままなら分けずに残す
            if values is None or any(v.split() != [v] for v in values):
                unresolved.append(a)
            out.append(a)
        return out, unresolved

    def assign(self, word, seg, uncertain):
        name, index, append, value = ASSIGN_RE.match(word).groups()
        defined = name in self.vars or name in self.ctx.env
        if index or append or (uncertain and defined):
            self.forget(name, value)
            return
        self.raw[name] = value
        if MKTEMP_RE.match(value):
            self.vars[name] = os.path.join(self.ctx.env.get("TMPDIR") or "/tmp", "mktemp.XXXXXXXX")
        else:
            out = self.expand(value)
            if out is None:
                out = Partial(self.mktemp_prefix(value) or self.expand_prefix(value)) or None
            self.vars[name] = out
        if seg.prev_op == "&&" and defined:
            self.chain.append(name)

    def mktemp_prefix(self, value):
        """$(mktemp [-d] テンプレート) が作るパスのうち、確定している先頭部分。それ以外の値は None。"""
        if not (value.startswith("$(") and value.endswith(")")):
            return None
        try:
            tokens, _ = lex(value[2:-1], {})
        except (ValueError, RecursionError):
            return None
        if tokens[:1] != ["mktemp"] or any(t in OPERATOR_SET for t in tokens):
            return None
        templates = [t for t in tokens[1:] if not re.fullmatch(r"-[dqu]+", t)]
        if len(templates) != 1 or templates[0].startswith("-"):
            return None
        return re.sub(r"XXX+[^/]*$", "", self.expand_prefix(templates[0])) or None

    def forget(self, name, raw=None):
        self.vars[name] = None
        if raw:
            self.raw[name] = ((self.raw.get(name) or "") + " " + raw).strip()

    def forget_all(self):
        for name in self.vars:
            self.vars[name] = None

    def change_dir(self, args, seg):
        if "-" in args:
            self.cwd = None
            return
        rest = [a for a in args if not a.startswith("-")]
        target = self.resolve(rest[0] if rest else "~")
        exists = target and (os.path.isdir(target) or any(within(made, target) for made in self.state["made_dirs"]))
        self.cwd = target if target and (exists or seg.next_op == "&&") else None

    def lookup(self, name, chosen=None):
        if chosen and name in chosen:
            return chosen[name]
        if name == "PWD":
            return self.cwd
        if name in self.vars:
            return self.vars[name]
        return self.ctx.env.get(name, " \t\n" if name == "IFS" else None)

    def expand_prefix(self, word, chosen=None):
        """語を先頭から展開し、解決できない部分の手前までを返す。chosen は値の候補を持つ変数に当てる値。"""
        out = []
        pos = 0
        for m in VAR_RE.finditer(word):
            literal = word[pos:m.start()]
            if "$" in literal:
                out.append(literal[:literal.index("$")])
                return restore("".join(out))
            out.append(literal)
            value = self.lookup(m.group(1) or m.group(2), chosen)
            if value is None or isinstance(value, Partial):
                out.append(value or "")
                return restore("".join(out))
            out.append(value)
            pos = m.end()
        out.append(word[pos:].split("$", 1)[0])
        return restore("".join(out))

    def choices(self, word):
        """語が参照する、値の候補を持つ変数の値の組み合わせ。組み合わせが多すぎれば None。"""
        names = []
        for m in VAR_RE.finditer(word):
            name = m.group(1) or m.group(2)
            if name not in names and isinstance(self.lookup(name), Choices):
                names.append(name)
        pools = [self.lookup(name).values for name in names]
        total = 1
        for pool in pools:
            total *= len(pool)
        if total > MAX_CHOICES:
            return None
        return [dict(zip(names, combo)) for combo in itertools.product(*pools)]

    def expand_all(self, word):
        """語の展開結果の候補を返す。値の候補を持つ変数は候補ごとに展開する。決まらないものがあれば None。"""
        combos = self.choices(word)
        if combos is None:
            return None
        out = [self.expand(word, chosen) for chosen in combos]
        return None if None in out else list(dict.fromkeys(out))

    def expand(self, word, chosen=None):
        if "$(" in word:
            return None
        unresolved = False

        def repl(m):
            nonlocal unresolved
            value = self.lookup(m.group(1) or m.group(2), chosen)
            if value is None or isinstance(value, Partial):
                unresolved = True
                return ""
            return value

        out = VAR_RE.sub(repl, word)
        if unresolved or "$" in out:
            return None
        out = restore(out)
        if out == "~" or out.startswith("~/"):
            return self.ctx.home + out[1:]
        if out.startswith("~"):
            return None
        return out

    def absolute(self, path):
        if not os.path.isabs(path):
            if self.cwd is None:
                return None
            path = os.path.join(self.cwd, path)
        return os.path.normpath(path)

    def resolve(self, word):
        out = self.expand(word)
        return None if out is None else self.absolute(out)

    def resolve_all(self, word):
        """語が指すパスの候補。決まらないものがあれば None。"""
        values = self.expand_all(word)
        if values is None:
            return None
        paths = [self.absolute(v) for v in values]
        return None if None in paths else paths


def decide(analyzer_cls, command, cwd, ctx):
    analyzer = analyzer_cls(ctx, os.path.realpath(cwd) if cwd else None)
    analyzer.run(command)
    analyzer.finalize()
    for level in ("deny", "ask"):
        reasons = list(dict.fromkeys(restore(r) for lv, r in analyzer.findings if lv == level))
        if reasons:
            return level, reasons
    return None, []


def prefilter_text(command):
    """事前判定に使う文字列。引用符を外したコマンドと、字句解析した語を並べる。"""
    text = strip_quotes(command)
    try:
        tokens, _ = lex(command, {})
    except (ValueError, RecursionError):
        return text
    return text + "\n" + restore(" ".join(tokens))


def run_hook(analyzer_cls, label):
    data = json.load(sys.stdin)
    command = (data.get("tool_input") or {}).get("command") or ""
    if data.get("tool_name") != "Bash" or not analyzer_cls.WORD_RE.search(prefilter_text(command)):
        return
    cwd = data.get("cwd") or os.getcwd()
    # 想定外のエラーは確認に倒す
    try:
        decision, reasons = decide(analyzer_cls, command, cwd, Context.from_env(cwd))
    except Exception as e:
        decision, reasons = "ask", [f"判定に失敗した（{type(e).__name__}: {e}）"]
    if decision:
        output = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": f"{label}: " + " / ".join(reasons[:5]),
            }
        }
        print(json.dumps(output, ensure_ascii=False))
