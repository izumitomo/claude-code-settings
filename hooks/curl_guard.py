#!/usr/bin/env python3
"""Bash の curl を検査する PreToolUse フック。ローカル宛ては素通し、外部宛ては確認、取得物の実行と外部へのファイル送信は拒否。"""
import os
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import shellguard  # noqa: E402
from shellguard import ASSIGN_RE, Context, inner_commands, restore, script_source  # noqa: E402,F401

# 値を取るオプション
VALUE_OPTS = {
    "--abstract-unix-socket", "--alt-svc", "--aws-sigv4", "--cacert", "--capath", "--cert", "--cert-type",
    "--ciphers", "--config", "--connect-timeout", "--connect-to", "--continue-at", "--cookie", "--cookie-jar",
    "--create-file-mode", "--crlfile", "--curves", "--data", "--data-ascii", "--data-binary", "--data-raw",
    "--data-urlencode", "--delegation", "--dns-interface", "--dns-ipv4-addr", "--dns-ipv6-addr", "--dns-servers",
    "--doh-url", "--dump-header", "--egd-file", "--engine", "--etag-compare", "--etag-save",
    "--expect100-timeout", "--form", "--form-string", "--ftp-account", "--ftp-alternative-to-user",
    "--ftp-method", "--ftp-port", "--ftp-ssl-ccc-mode", "--happy-eyeballs-timeout-ms", "--haproxy-clientip",
    "--header", "--hostpubmd5", "--hostpubsha256", "--hsts", "--interface", "--ipfs-gateway", "--json",
    "--keepalive-time", "--key", "--key-type", "--krb", "--libcurl", "--limit-rate", "--local-port",
    "--login-options", "--mail-auth", "--mail-from", "--mail-rcpt", "--max-filesize", "--max-redirs",
    "--max-time", "--netrc-file", "--noproxy", "--oauth2-bearer", "--output", "--output-dir", "--parallel-max",
    "--pass", "--pinnedpubkey", "--preproxy", "--proto", "--proto-default", "--proto-redir", "--proxy",
    "--proxy-cacert", "--proxy-capath", "--proxy-cert", "--proxy-cert-type", "--proxy-ciphers",
    "--proxy-crlfile", "--proxy-header", "--proxy-key", "--proxy-key-type", "--proxy-pass",
    "--proxy-pinnedpubkey", "--proxy-service-name", "--proxy-tls13-ciphers", "--proxy-tlsauthtype",
    "--proxy-tlspassword", "--proxy-tlsuser", "--proxy-user", "--proxy1.0", "--pubkey", "--quote",
    "--random-file", "--range", "--rate", "--referer", "--request", "--request-target", "--resolve", "--retry",
    "--retry-delay", "--retry-max-time", "--sasl-authzid", "--service-name", "--socks4", "--socks4a", "--socks5",
    "--socks5-gssapi-service", "--socks5-hostname", "--speed-limit", "--speed-time", "--stderr",
    "--telnet-option", "--tftp-blksize", "--time-cond", "--tls-max", "--tls13-ciphers", "--tlsauthtype",
    "--tlspassword", "--tlsuser", "--trace", "--trace-ascii", "--trace-config", "--unix-socket", "--upload-file",
    "--url", "--url-query", "--user", "--user-agent", "--variable", "--write-out",
}
SHORT_VALUE_OPTS = {
    "-A": "--user-agent", "-b": "--cookie", "-C": "--continue-at", "-c": "--cookie-jar", "-d": "--data",
    "-D": "--dump-header", "-E": "--cert", "-e": "--referer", "-F": "--form", "-H": "--header", "-K": "--config",
    "-m": "--max-time", "-o": "--output", "-P": "--ftp-port", "-Q": "--quote", "-r": "--range",
    "-t": "--telnet-option", "-T": "--upload-file", "-U": "--proxy-user", "-u": "--user", "-w": "--write-out",
    "-x": "--proxy", "-X": "--request", "-Y": "--speed-limit", "-y": "--speed-time", "-z": "--time-cond",
}
NEXT_OPTS = {"-:", "--next"}
LOCATION_OPTS = {"-L", "--location", "--location-trusted"}
INFO_OPTS = {"-V", "--version", "-h", "--help", "-M", "--manual"}
PROXY_OPTS = {"--proxy", "--preproxy", "--socks4", "--socks4a", "--socks5", "--socks5-hostname", "--proxy1.0",
              "--ipfs-gateway"}
REROUTE_OPTS = {"--connect-to", "--resolve", "--doh-url", "--dns-servers"}
AT_FILE_OPTS = {"--data", "--data-ascii", "--data-binary", "--json", "--header", "--proxy-header"}
# [名前]@ファイル の形でファイルを読むオプションと、名前の前に付けられる記号
NAMED_FILE_OPTS = {"--data-urlencode": "", "--url-query": "+", "--variable": "%"}
CONFIG_ENV = {"CURL_HOME", "XDG_CONFIG_HOME", "HOME"}
# 引数に curl という語があっても curl を実行しないコマンド
MENTIONS = {
    "echo", "printf", "print", "grep", "egrep", "fgrep", "rg", "ag", "ack", "git", "man", "which", "whence",
    "where", "whereis", "type", "hash", "brew", "tldr", "apropos", "whatis", "info", "ls", "file", "stat",
    "test", "[", "[[", "otool", "codesign", "strings", "mdls", "xattr",
}
URL_SCHEMES = {"http", "https"}
PROXY_SCHEMES = {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}
SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
AUTHORITY_RE = re.compile(r"(?:[^@/?#\\\s]*@)?(\[[^\]]*\]|[^:/?#@\[\]\\\s]+)(?::\d{1,5})?")
LOCAL_HOST_RE = re.compile(
    r"(?:[a-z0-9-]+\.)*localhost\.?|127(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}|0\.0\.0\.0|\[::1\]", re.I)


def is_local(target, schemes, names=frozenset()):
    m = SCHEME_RE.match(target)
    if m:
        if m.group(1).lower() not in schemes:
            return False
        target = target[m.end():]
    authority = re.split(r"[/?#]", target, maxsplit=1)[0]
    a = AUTHORITY_RE.fullmatch(authority)
    if a is None:
        return False
    host = a.group(1).lower()
    return LOCAL_HOST_RE.fullmatch(host) is not None or host in names


def closed_authority(prefix):
    """宛先の先頭部分でホスト部が閉じていれば、その先頭部分を返す。"""
    m = SCHEME_RE.match(prefix)
    rest = prefix[m.end():] if m else prefix
    return prefix if re.search(r"[/?#]", rest) else None


def sends_file(name, value, template=False):
    if name == "--upload-file":
        return True
    if value is None:
        return False
    if template and "{{" in value and (name in AT_FILE_OPTS or name in NAMED_FILE_OPTS or name == "--form"):
        return True
    if name in AT_FILE_OPTS:
        return value.startswith("@")
    if name in NAMED_FILE_OPTS:
        return re.match(r"[^=]*@", value.lstrip(NAMED_FILE_OPTS[name])) is not None
    if name == "--form":
        _, eq, content = value.partition("=")
        return bool(eq) and content.startswith(("@", "<"))
    return False


def parse_args(args):
    """curl の引数を --next ごとの転送に分け、(宛先の候補, [(オプション名, 値, 展開するか)]) の一覧で返す。"""
    transfers = [([], [])]
    options_done = False
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        urls, opts = transfers[-1]
        if options_done or not a.startswith("-") or a == "-":
            urls.append(a)
        elif a == "--":
            options_done = True
        elif a in NEXT_OPTS:
            transfers.append(([], []))
        elif a.startswith("--"):
            name, eq, value = a.partition("=")
            template = name.startswith("--expand-")
            if template:
                name = "--" + name[len("--expand-"):]
            if name in VALUE_OPTS:
                if not eq:
                    value = args[i] if i < len(args) else None
                    i += 1
                opts.append((name, value, template))
            else:
                opts.append((name, None, False))
        else:
            for j in range(1, len(a)):
                flag = "-" + a[j]
                if flag in SHORT_VALUE_OPTS:
                    value = a[j + 1:]
                    if not value:
                        value = args[i] if i < len(args) else None
                        i += 1
                    opts.append((SHORT_VALUE_OPTS[flag], value, False))
                    break
                if flag in NEXT_OPTS:
                    transfers.append(([], []))
                    urls, opts = transfers[-1]
                else:
                    opts.append((flag, None, False))
    return transfers


class CurlAnalyzer(shellguard.Analyzer):
    TARGET = "curl"
    WORD_RE = re.compile("curl", re.I)

    def new_shared(self):
        return {"curl": False, "pipe_runners": [], "pipe_unknown": []}

    def handle(self, name, args, seg, prefix):
        if name == "curl":
            self.check_curl(args, prefix)
            return
        self.check_runner(name, args, seg)
        if name in MENTIONS:
            return
        k = next((k for k, a in enumerate(args) if os.path.basename(restore(a)) == "curl"), None)
        if k is not None:
            self.check_curl(args[k + 1:], prefix)

    def unresolved_command(self, word, args, seg, prefix):
        if self.word_runs_curl(word):
            self.add("deny", f"curl の出力 {word} をコマンドとして実行する")
            return
        if seg.piped:
            self.shared["pipe_unknown"].append(word)
        super().unresolved_command(word, args, seg, prefix)

    def finalize(self):
        runners = "・".join(dict.fromkeys(self.shared["pipe_runners"]))
        if runners and self.shared["curl"]:
            self.add("deny", f"curl を含むコマンドで、パイプで渡したものを {runners} がコードとして実行する")
        elif runners:
            self.add("ask", f"パイプで渡したコードを {runners} が実行する")
        unknown = "・".join(dict.fromkeys(self.shared["pipe_unknown"]))
        if unknown and self.shared["curl"]:
            self.add("ask", f"curl を含むコマンドで、パイプの先のコマンド {unknown} を解決できない")

    def runs_curl(self, command):
        probe = self.child(shared=self.new_shared())
        probe.run(command)
        return probe.shared["curl"]

    def word_runs_curl(self, word, seen=None):
        """語の中のコマンド置換か、語が参照する変数の代入元で curl を実行するか。"""
        seen = set() if seen is None else seen
        if any(self.runs_curl(text) for text, _ in inner_commands(word)):
            return True
        return any(self.word_runs_curl(self.raw[n], seen) for n in self.referenced(word, seen))

    def check_runner(self, name, args, seg):
        """シェル・インタプリタが curl の出力などをコードとして実行する形を調べる。"""
        source = script_source(name, args)
        if source is None:
            return
        kind, value = source
        if kind == "stdin":
            redirected = any(op in ("<", "<<", "<<<", "<>") for op, _ in seg.redirects)
            if seg.piped and not redirected and self.pipe_code(seg) is None:
                self.shared["pipe_runners"].append(name)
            words = [t for op, t in seg.redirects if op in ("<", "<<<") and t]
        elif kind == "file" or value is not None:
            words = [value]
        else:
            words = list(args)
        if any(self.word_runs_curl(w) for w in words):
            self.add("deny", f"curl の出力を {name} がコードとして実行する")
        elif any(inner_commands(w) for w in words):
            self.add("ask", f"{name} が実行するコードを判定できない")

    def check_curl(self, args, prefix):
        self.shared["curl"] = True
        if args and args[0] in INFO_OPTS and len(args) <= (2 if args[0] in ("-h", "--help") else 1):
            return
        args, unresolved = self.split_words(args)
        unknown = [f"引数 {a} は引用符の外で展開され、内容を判定できない" for a in unresolved]
        if not args or args[0] not in ("-q", "--disable"):
            path = next((p for p in self.curlrc_paths() if os.path.isfile(p)), None)
            if path:
                unknown.append(f"{path} の設定を読み込む")
        env_external = []
        self.check_environment(prefix, env_external, unknown)
        for urls, opts in parse_args(args):
            self.check_transfer(urls, opts, env_external, unknown)
        for reason in unknown:
            self.add("ask", reason)

    def check_transfer(self, urls, opts, env_external, unknown):
        external = list(env_external)
        sends = []
        location = False
        for name, value, template in opts:
            expanded = None if value is None else self.expand(value)
            if name == "--url" and value is not None:
                urls.append(value)
            elif name in PROXY_OPTS:
                self.check_proxy(name, value, expanded, external, unknown)
            elif name in REROUTE_OPTS:
                unknown.append(f"{name} で接続先を変える")
            elif name == "--config":
                unknown.append(f"-K {value} の設定ファイルから引数を読む")
            elif name == "--proto-default" and (expanded or "").lower() not in URL_SCHEMES:
                unknown.append(f"--proto-default {value} で既定のプロトコルを変える")
            elif name in LOCATION_OPTS:
                location = True
            if sends_file(name, expanded if expanded is not None else value, template):
                sends.append(f"{name} {value}")
        for url in urls:
            targets = self.url_targets(url)
            if targets is None:
                unknown.append(f"宛先 {url} を解決できない")
            else:
                external += [t for t in targets if not is_local(t, URL_SCHEMES, self.ctx.local_names)]
        if sends and external:
            self.add("deny", f"{'・'.join(sends)} でファイルを外部（{'・'.join(external)}）へ送る")
            return
        for target in external:
            self.add("ask", f"外部（{target}）へ接続する")
        if sends and location:
            self.add("ask", f"{'・'.join(sends)} をリダイレクト先へ送り直す可能性がある")

    def url_targets(self, url):
        """宛先の候補の一覧。ホスト部までが決まらない候補があれば None。"""
        targets = []
        for chosen in self.choices(url) or ():
            target = self.expand(url, chosen)
            if target is None and not getattr(url, "splits", False):
                target = closed_authority(self.expand_prefix(url, chosen))
            if target is None:
                return None
            targets.append(target)
        return list(dict.fromkeys(targets)) or None

    def check_proxy(self, name, value, expanded, external, unknown):
        if value == "":
            return
        if expanded is None:
            unknown.append(f"{name} {value or ''} を解決できない")
        elif not is_local(expanded, PROXY_SCHEMES, self.ctx.local_names):
            external.append(f"{name} {expanded}")

    def check_environment(self, prefix, external, unknown):
        """プロキシ・設定ファイルの場所を変える環境変数を調べる。"""
        assigned = {n: (v, v) for n, v in self.ctx.env.items() if n.lower().endswith("_proxy")}
        changed = set()
        for n, v in self.vars.items():
            assigned[n] = (self.raw.get(n), None if isinstance(v, shellguard.Partial) else v)
            changed.add(n)
        for w in prefix:
            n, _, _, v = ASSIGN_RE.match(w).groups()
            assigned[n] = (v, self.expand(v))
            changed.add(n)
        for n, (raw, value) in assigned.items():
            low = n.lower()
            if low.endswith("_proxy") and low != "no_proxy":
                self.check_proxy(n, raw, value, external, unknown)
            elif n in CONFIG_ENV and n in changed:
                unknown.append(f"{n} で設定ファイルの場所を変える")

    def curlrc_paths(self):
        env = self.ctx.env
        paths = []
        if env.get("CURL_HOME"):
            paths.append(os.path.join(env["CURL_HOME"], ".curlrc"))
        if env.get("XDG_CONFIG_HOME"):
            paths.append(os.path.join(env["XDG_CONFIG_HOME"], "curlrc"))
        paths.append(os.path.join(self.ctx.home, ".curlrc"))
        return paths


def decide(command, cwd, ctx):
    return shellguard.decide(CurlAnalyzer, command, cwd, ctx)


def main():
    shellguard.run_hook(CurlAnalyzer, "curl ガード")


if __name__ == "__main__":
    main()
