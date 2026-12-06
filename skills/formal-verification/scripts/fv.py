#!/usr/bin/env python3
"""Run, check and acknowledge TLA+ models kept in repository ``formal/`` directories.

A model directory is any ``formal/`` directory holding a ``manifest.json``.
The manifest names each model, its TLC configs, the mutations that must make
TLC fail, and the code functions / spec sections / files the model stands for.
``stamp.json`` in the same directory records what the last passing run saw:
model file hash, a hash per covered function, section or file, tool versions
and TLC numbers.

Subcommands
  run    run TLC on every config (must pass) and mutation (must fail with the
         named property); on success rewrite the stamp.  Refused when an
         invariant or property means something else than at the last stamp
         (its definition or a state predicate it uses changed, or it was
         dropped) and the manifest records no approval for that change.
  check  compare current model files and covered code with the stamp; exit 1
         and print what drifted.  Hashes only, never runs TLC.
  ack    record that a code change does not affect a model, with a reason,
         and re-stamp the function hashes.  Refused if model files changed.
  where  list the models covering the given files (used by the edit hook).
  patch  regenerate mutation patches from the anchored edits in the manifest.
"""

import argparse
import ast
import datetime
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tokenize
import urllib.request

TLA2TOOLS_VERSION = "1.7.4"
TLA2TOOLS_URL = ("https://github.com/tlaplus/tlaplus/releases/download/"
                 "v1.7.4/tla2tools.jar")
TLA2TOOLS_SHA256 = (
    "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88")
JRE_URL = ("https://github.com/adoptium/temurin17-binaries/releases/download/"
           "jdk-17.0.21%2B9/OpenJDK17U-jre_x64_linux_hotspot_17.0.21_9.tar.gz")
JRE_SHA256 = "9f41bf88c7900c7097444a1bdeb84146ae692bc08842490ab098063c74bf9a8a"

MANIFEST = "manifest.json"
# Fingerprint scheme written into new stamps.  1: whitespace collapsed
# everywhere (a cfg keyword moved into a comment kept the same hash).
# 2: model files hashed verbatim; code keeps string literals and
# preprocessor line breaks.  3: a model hashes only the modules its spec
# EXTENDS or INSTANCEs (scheme 2 hashed every .tla of the directory, so editing
# one model asked for a rerun of the others), and depth configs are not hashed.
# Stamps carry the scheme they were made with.
FINGERPRINT_VERSION = 3
STAMP = "stamp.json"
TRACES = "traces"
PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy",
              "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


class FvError(Exception):
    """A condition the caller must fix; printed without a traceback."""


# ---------------------------------------------------------------------------
# Toolchain


def cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache")
    return os.path.join(base, "formal-verification")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url, dest, sha256):
    """Download directly first; retry through the configured proxy once."""
    tmp = dest + ".part"
    errors = []
    for use_proxy in (False, True):
        saved = {}
        if not use_proxy:
            for k in PROXY_VARS:
                if k in os.environ:
                    saved[k] = os.environ.pop(k)
        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler() if use_proxy else
                urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=120) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            got = _sha256_file(tmp)
            if got != sha256:
                raise FvError("checksum mismatch for %s: %s" % (url, got))
            os.replace(tmp, dest)
            if use_proxy:
                print("note: direct download failed, used proxy", file=sys.stderr)
            return
        except FvError:
            raise
        except Exception as e:  # network errors: try the other route
            errors.append("%s: %s" % ("proxy" if use_proxy else "direct", e))
        finally:
            os.environ.update(saved)
    raise FvError("download failed for %s (%s)" % (url, "; ".join(errors)))


def _java_major(java):
    try:
        out = subprocess.run([java, "-version"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True,
                             timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    m = re.search(r'version "(\d+)(?:\.(\d+))?', out)
    if not m:
        return 0
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major


def _resolve_jre_spec():
    """Return (url, sha256) for a Temurin 17 JRE tarball on this platform."""
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    arch_map = {"x86_64": "x64", "amd64": "x64", "arm64": "aarch64", "aarch64": "aarch64"}
    arch = arch_map.get(mach)
    if sys_name == "linux" and arch == "x64":
        return JRE_URL, JRE_SHA256
    os_map = {"linux": "linux", "darwin": "mac"}
    ad_os = os_map.get(sys_name)
    if not ad_os or not arch:
        raise FvError(
            "auto-downloading Java 17 is unsupported on %s/%s; "
            "install Java 11+ and set FV_JAVA" % (sys_name, mach))
    meta_url = (
        "https://api.adoptium.net/v3/assets/latest/17/hotspot"
        "?architecture=%s&image_type=jre&os=%s&vendor=eclipse" % (arch, ad_os))
    try:
        with urllib.request.urlopen(meta_url, timeout=30) as r:
            assets = json.loads(r.read().decode("utf-8"))
        for entry in assets:
            pkg = entry.get("binary", {}).get("package", {})
            link = pkg.get("link", "")
            checksum = pkg.get("checksum", "")
            if link.endswith(".tar.gz") and checksum:
                return link, checksum
    except Exception as e:
        raise FvError(
            "could not resolve Temurin 17 JRE for %s/%s (%s); "
            "install Java 11+ (e.g. brew install openjdk@17) or set FV_JAVA"
            % (ad_os, arch, e))
    raise FvError("no .tar.gz JRE found for %s/%s; install Java 11+ or set FV_JAVA"
                  % (ad_os, arch))


def _macos_java_candidates():
    out = []
    if platform.system() != "Darwin":
        return out
    try:
        p = subprocess.run(["/usr/libexec/java_home", "-v", "11+"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=10)
        if p.returncode == 0 and p.stdout.strip():
            out.append(os.path.join(p.stdout.strip(), "bin", "java"))
    except OSError:
        pass
    for prefix in ("/opt/homebrew/opt", "/usr/local/opt"):
        if not os.path.isdir(prefix):
            continue
        for name in sorted(os.listdir(prefix), reverse=True):
            if name == "openjdk" or name.startswith("openjdk@"):
                out.append(os.path.join(prefix, name, "bin", "java"))
    return out


def find_java():
    candidates = [
        os.environ.get("FV_JAVA"),
        shutil.which("java"),
        *_macos_java_candidates(),
        os.path.join(cache_dir(), "jre", "bin", "java"),
        os.path.join(cache_dir(), "jre", "Contents", "Home", "bin", "java"),
    ]
    for java in candidates:
        if java and os.path.exists(java) and _java_major(java) >= 11:
            return java
    os.makedirs(cache_dir(), exist_ok=True)
    jre_url, jre_sha256 = _resolve_jre_spec()
    tgz = os.path.join(cache_dir(), "jre17.tar.gz")
    if not os.path.exists(tgz) or _sha256_file(tgz) != jre_sha256:
        print("downloading Java 17 runtime to %s" % cache_dir(), file=sys.stderr)
        _download(jre_url, tgz, jre_sha256)
    jre = os.path.join(cache_dir(), "jre")
    staging = tempfile.mkdtemp(dir=cache_dir())
    with tarfile.open(tgz) as t:
        t.extractall(staging)
    entries = [e for e in os.listdir(staging) if not e.startswith(".")]
    (top,) = entries
    shutil.rmtree(jre, ignore_errors=True)
    os.replace(os.path.join(staging, top), jre)
    shutil.rmtree(staging, ignore_errors=True)
    for rel in (("bin", "java"), ("Contents", "Home", "bin", "java")):
        java = os.path.join(jre, *rel)
        if os.path.exists(java) and _java_major(java) >= 11:
            return java
    raise FvError("downloaded Java runtime does not start under %s" % jre)


def find_tla2tools():
    jar = os.path.join(cache_dir(), "tla2tools-%s.jar" % TLA2TOOLS_VERSION)
    if os.path.exists(jar) and _sha256_file(jar) == TLA2TOOLS_SHA256:
        return jar
    os.makedirs(cache_dir(), exist_ok=True)
    print("downloading tla2tools %s to %s" % (TLA2TOOLS_VERSION, cache_dir()),
          file=sys.stderr)
    _download(TLA2TOOLS_URL, jar, TLA2TOOLS_SHA256)
    return jar


# ---------------------------------------------------------------------------
# Repository and manifest access


def git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", repo] + list(args), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    if check and p.returncode != 0:
        raise FvError("git %s failed: %s" % (" ".join(args), p.stderr.strip()))
    return p


def repo_root(path):
    p = git(path, "rev-parse", "--show-toplevel", check=False)
    if p.returncode != 0:
        raise FvError("%s is not inside a git repository" % path)
    return p.stdout.strip()


class Source:
    """Reads repository files from the working tree, the index or a commit."""

    def __init__(self, repo, staged=False, rev=None):
        self.repo = repo
        self.staged = staged
        self.rev = rev

    def read(self, rel):
        if self.staged or self.rev:
            spec = (self.rev or "") + ":" + rel
            p = git(self.repo, "show", spec, check=False)
            return p.stdout if p.returncode == 0 else None
        path = os.path.join(self.repo, rel)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()

    def listdir(self, rel_dir):
        if self.rev:
            p = git(self.repo, "ls-tree", "-r", "--name-only", self.rev, "--",
                    rel_dir)
            return sorted(os.path.relpath(x, rel_dir)
                          for x in p.stdout.splitlines() if x)
        if self.staged:
            p = git(self.repo, "ls-files", "--", rel_dir)
            return sorted(os.path.relpath(x, rel_dir)
                          for x in p.stdout.splitlines() if x)
        out = []
        base = os.path.join(self.repo, rel_dir)
        for dirpath, _, files in os.walk(base):
            for name in files:
                out.append(os.path.relpath(os.path.join(dirpath, name), base))
        return sorted(out)


_SKIP_WALK_DIRS = frozenset({
    "node_modules", "build", "dist", "target", "venv", "__pycache__",
    "vendor", "third_party", "fv-runs",
})


def find_model_dirs(repo):
    """Every ``formal/`` directory in the repo with a manifest (tracked or not)."""
    found = []
    for dirpath, dirnames, files in os.walk(repo):
        if MANIFEST in files and os.path.basename(dirpath) == "formal":
            found.append(os.path.relpath(dirpath, repo))
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d not in _SKIP_WALK_DIRS
        ]
    return sorted(found)


def load_json(text, what):
    try:
        return json.loads(text)
    except ValueError as e:
        raise FvError("%s is not valid JSON: %s" % (what, e))


def load_manifest(src, model_dir):
    text = src.read(os.path.join(model_dir, MANIFEST))
    if text is None:
        raise FvError("%s/%s not found" % (model_dir, MANIFEST))
    m = load_json(text, "%s/%s" % (model_dir, MANIFEST))
    names = set()
    for model in m.get("models", []):
        for key in ("name", "spec", "configs"):
            if key not in model:
                raise FvError("%s: model entry lacks %r" % (model_dir, key))
        if model["name"] in names:
            raise FvError("%s: duplicate model %s" % (model_dir, model["name"]))
        names.add(model["name"])
    return m


def load_stamp(src, model_dir):
    text = src.read(os.path.join(model_dir, STAMP))
    if text is None:
        return {"models": {}}
    return load_json(text, "%s/%s" % (model_dir, STAMP))


_TLA_COMMENT = re.compile(r"\(\*.*?\*\)|\\\*[^\n]*", re.S)
_TLA_EXTENDS = re.compile(r"\bEXTENDS\s+(\w+(?:\s*,\s*\w+)*)")
_TLA_INSTANCE = re.compile(r"\bINSTANCE\s+(\w+)")


def local_modules(src, model_dir, spec):
    """The spec and the modules of this directory it EXTENDS or INSTANCEs,
    transitively.  Standard modules have no file here and are left out."""
    seen, stack = set(), [spec]
    while stack:
        rel = stack.pop()
        if rel in seen:
            continue
        text = src.read(os.path.join(model_dir, rel))
        if text is None:
            continue
        seen.add(rel)
        text = _TLA_COMMENT.sub(" ", text)
        names = []
        for m in _TLA_EXTENDS.finditer(text):
            names.extend(n.strip() for n in m.group(1).split(","))
        names.extend(m.group(1) for m in _TLA_INSTANCE.finditer(text))
        stack.extend(n + ".tla" for n in names)
    return seen


def model_files(model, src, model_dir, version=FINGERPRINT_VERSION):
    """Files whose content defines the model: specs, configs, mutation cfgs.
    Depth configs are left out: they never decide a stamp."""
    files = set([model["spec"]] + list(model["configs"]))
    files.update(x["config"] for x in model.get("mutations", []))
    files.update(x["patch"] for x in model.get("mutations", []) if x.get("patch"))
    files.update(model.get("extra_files", []))
    if version >= 3:
        files.update(local_modules(src, model_dir, model["spec"]))
    else:
        present = set(src.listdir(model_dir))
        files.update(f for f in present if f.endswith(".tla") and "/" not in f)
    return sorted(files)


# Manifest keys that do not change what a stamped run checked.
_UNHASHED_KEYS = ("description", "depth_configs")


def model_hash(model, src, model_dir, version=FINGERPRINT_VERSION):
    h = hashlib.sha256()
    skip = _UNHASHED_KEYS if version >= 3 else ("description",)
    entry = {k: v for k, v in model.items() if k not in skip}
    h.update(json.dumps(entry, sort_keys=True).encode())
    for rel in model_files(model, src, model_dir, version):
        text = src.read(os.path.join(model_dir, rel))
        if text is None:
            raise FvError("%s/%s listed for model %s but missing"
                          % (model_dir, rel, model["name"]))
        body = text if version >= 2 else _normalize_ws(text)
        h.update(b"\0" + rel.encode() + b"\0" + body.encode())
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Fingerprints of covered code and spec sections


def _normalize_ws(text):
    return " ".join(text.split())


def mask_cpp(text, keep_strings=False, literals=None):
    """Replace comments (and literals unless keep_strings) by spaces.

    Positions and newlines are preserved, so indices into the masked text are
    valid in the original.  ``literals``, when a list, receives the
    (start, end) span of every string and character literal.
    """
    out = list(text)
    i, n = 0, len(text)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c == "R" and text.startswith('R"', i) and (
                i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            m = re.match(r'R"([^(\s]*)\(', text[i:])
            if not m:
                i += 1
                continue
            end = text.find(")" + m.group(1) + '"', i + m.end())
            j = n if end < 0 else end + len(m.group(1)) + 2
            if literals is not None:
                literals.append((i, j))
            if not keep_strings:
                blank(i, j)
            i = j
        elif c in "\"'":
            if c == "'" and i > 0 and text[i - 1].isalnum():
                i += 1  # digit separator such as 1'000'000
                continue
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            if literals is not None:
                literals.append((i, j))
            if not keep_strings:
                blank(i, j)
            i = j
        else:
            i += 1
    return "".join(out)


def mask_go(text, keep_strings=False, literals=None):
    """mask_cpp for Go: comments, interpreted strings, runes and raw
    (backquoted, possibly multi-line) strings."""
    out = list(text)
    i, n = 0, len(text)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c in "\"'`":
            j = i + 1
            if c == "`":
                j = text.find("`", j)
                j = n if j < 0 else j
            else:
                while j < n and text[j] != c and text[j] != "\n":
                    j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            if literals is not None:
                literals.append((i, j))
            if not keep_strings:
                blank(i, j)
            i = j
        else:
            i += 1
    return "".join(out)


def mask_js(text, keep_strings=False, literals=None):
    """Mask JS/TS comments and string/template literals with spaces."""
    out = list(text)
    i, n = 0, len(text)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif c in "\"'`":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            if keep_strings:
                if literals is not None:
                    literals.append((i, j))
            else:
                blank(i, j)
            i = j
        else:
            i += 1
    return "".join(out)


def mask_rust(text, keep_strings=False, literals=None):
    """Mask Rust comments (including nested block comments) and string literals."""
    out = list(text)
    i, n = 0, len(text)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth > 0:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif c == "r" and i + 1 < n and text[i + 1] in "#\"":
            # Raw string literal r"..." or r#"..."#
            hashes = 0
            j = i + 1
            while j < n and text[j] == "#":
                hashes += 1
                j += 1
            if j < n and text[j] == "\"":
                end_tok = "\"" + ("#" * hashes)
                k = text.find(end_tok, j + 1)
                k = n if k < 0 else k + len(end_tok)
                if keep_strings:
                    if literals is not None:
                        literals.append((i, k))
                else:
                    blank(i, k)
                i = k
                continue
            i += 1
        elif c == "\"":
            j = i + 1
            while j < n and text[j] != "\"":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            if keep_strings:
                if literals is not None:
                    literals.append((i, j))
            else:
                blank(i, j)
            i = j
        elif c == "'" and i + 2 < n:
            # Char literal ('a' or '\n'), avoiding lifetimes ('a)
            if text[i + 1] == "\\":
                j = text.find("'", i + 2)
                if j >= 0 and j - i <= 10:
                    j += 1
                    if keep_strings:
                        if literals is not None:
                            literals.append((i, j))
                    else:
                        blank(i, j)
                    i = j
                    continue
            elif text[i + 2] == "'":
                j = i + 3
                if keep_strings:
                    if literals is not None:
                        literals.append((i, j))
                else:
                    blank(i, j)
                i = j
                continue
            i += 1
        else:
            i += 1
    return "".join(out)


def _mask(lang):
    if lang == "go":
        return mask_go
    if lang == "js":
        return mask_js
    if lang == "rust":
        return mask_rust
    return mask_cpp


def lang_of(path):
    lower = path.lower()
    if lower.endswith(".go"):
        return "go"
    if lower.endswith(".py"):
        return "python"
    if lower.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
        return "js"
    if lower.endswith(".rs"):
        return "rust"
    if lower.endswith((".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".java", ".cs")):
        return "cpp"
    return "generic"


def _match_close(masked, i, open_c, close_c):
    depth = 0
    for j in range(i, len(masked)):
        if masked[j] == open_c:
            depth += 1
        elif masked[j] == close_c:
            depth -= 1
            if depth == 0:
                return j
    return -1


_AFTER_PARAMS = re.compile(
    r"\s*(?:(?:const|override|final|noexcept(?:\s*\([^)]*\))?|volatile|&&|&)\s*)*"
    r"(?:->\s*[^{;]+?)?\s*(?:\{|:(?!:))")


def _skip_initializers(masked, k):
    """Index of the body brace after a member initializer list, or -1.

    Each initializer is a (possibly qualified or templated) name followed by
    a parenthesized or braced argument list; items are separated by commas.
    """
    n = len(masked)
    while True:
        m = re.compile(r"\s*[\w:<>,\s]*?\s*(?=[({])").match(masked, k)
        if not m:
            return -1
        k = m.end()
        close = _match_close(masked, k, masked[k], ")" if masked[k] == "("
                             else "}")
        if close < 0:
            return -1
        k = close + 1
        while k < n and masked[k].isspace():
            k += 1
        if k < n and masked[k] == ",":
            k += 1
            continue
        return k if k < n and masked[k] == "{" else -1


_GO_TYPE_PARAMS = r"(?:\s*\[[^\]]*\])?"


def _go_body_brace(masked, k):
    """Index of the body brace after a Go parameter list, or -1.  Skips the
    result list, including ``interface{...}`` and ``struct{...}`` types."""
    n = len(masked)
    while k < n:
        c = masked[k]
        if c == "{":
            return k
        if c in "\n;":
            return -1
        if c in "([":
            k = _match_close(masked, k, c, ")" if c == "(" else "]")
            if k < 0:
                return -1
        else:
            m = re.compile(r"(?:interface|struct)\s*\{").match(masked, k)
            if m and (k == 0 or not (masked[k - 1].isalnum()
                                     or masked[k - 1] == "_")):
                k = _match_close(masked, m.end() - 1, "{", "}")
                if k < 0:
                    return -1
        k += 1
    return -1


def _find_go_function(text, name):
    masked = mask_go(text)
    if "." in name:
        recv, func = name.rsplit(".", 1)
        head = (r"\s*\(\s*(?:\w+\s+)?\*?\s*" + re.escape(recv) +
                _GO_TYPE_PARAMS + r"\s*\)\s*")
    else:
        head, func = r"\s+", name
    pat = re.compile(r"(?<![\w.])func" + head + re.escape(func) +
                     _GO_TYPE_PARAMS + r"\s*\(")
    spans = []
    for m in pat.finditer(masked):
        rp = _match_close(masked, m.end() - 1, "(", ")")
        brace = -1 if rp < 0 else _go_body_brace(masked, rp + 1)
        close = -1 if brace < 0 else _match_close(masked, brace, "{", "}")
        if close >= 0:
            spans.append((m.start(), close + 1))
    return spans


def _find_python_function(text, name):
    """Locate Python function/method ``func`` or ``Class.method`` via stdlib ast."""
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        raise FvError("python syntax error while locating %s: %s" % (name, e))
    parts = [p for p in name.split(".") if p]
    if not parts:
        return []
    line_offsets = [0]
    for line in text.splitlines(True):
        line_offsets.append(line_offsets[-1] + len(line))

    def span_of(node):
        start_line = min(
            [node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])]
        )
        end_line = getattr(node, "end_lineno", node.lineno)
        start = line_offsets[start_line - 1]
        end = line_offsets[end_line] if end_line < len(line_offsets) else len(text)
        return (start, end)

    matches = []

    def walk_scope(body, idx):
        target = parts[idx]
        is_last = idx == len(parts) - 1
        for node in body:
            if is_last and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == target:
                    matches.append(span_of(node))
            elif not is_last and isinstance(node, ast.ClassDef) and node.name == target:
                walk_scope(node.body, idx + 1)

    walk_scope(tree.body, 0)
    return matches


def _normalize_python(text):
    """Normalize Python code: strip comments/blank lines while preserving tokens & indent."""
    tokens = []
    try:
        gen = tokenize.generate_tokens(io.StringIO(text).readline)
        for tok in gen:
            if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER):
                continue
            if tok.type == tokenize.INDENT:
                tokens.append("<INDENT>")
            elif tok.type == tokenize.DEDENT:
                tokens.append("<DEDENT>")
            elif tok.type == tokenize.NEWLINE:
                tokens.append("\n")
            else:
                tokens.append(tok.string)
    except tokenize.TokenError:
        return _normalize_ws(text)
    return " ".join(tokens).strip()


def _find_js_function(text, name):
    """Locate JS/TS function, const arrow, or ``Class.method``."""
    masked = mask_js(text)
    search_lo, search_hi = 0, len(masked)
    is_method = "." in name
    if is_method:
        cls_name, func_name = name.rsplit(".", 1)
        cpat = re.compile(r"\bclass\s+" + re.escape(cls_name) + r"\b[^{]*\{")
        spans = []
        for cm in cpat.finditer(masked):
            cclose = _match_close(masked, cm.end() - 1, "{", "}")
            if cclose < 0:
                continue
            inner = masked[cm.end():cclose]
            mpat = re.compile(
                r"(?<![\w.$])(?:(?:public|private|protected|static|readonly|override|async|get|set)\s+)*"
                + re.escape(func_name) + r"\s*(?:<[^>{;]*>)?\s*\("
            )
            for mm in mpat.finditer(inner):
                lp = cm.end() + mm.end() - 1
                rp = _match_close(masked, lp, "(", ")")
                if rp < 0 or rp > cclose:
                    continue
                after = re.match(r"\s*(?::\s*[^{;=]+?)?\s*\{", masked[rp + 1:cclose])
                if not after:
                    continue
                brace = rp + 1 + after.end() - 1
                close = _match_close(masked, brace, "{", "}")
                if close >= 0 and close <= cclose:
                    spans.append((cm.end() + mm.start(), close + 1))
        return spans

    spans = []
    # 1. function foo(...) { ... }
    fpat = re.compile(
        r"(?<![\w.$])(?:(?:export\s+)?(?:default\s+)?(?:async\s+)?)?function\s*\*?\s+"
        + re.escape(name) + r"\s*(?:<[^>{;]*>)?\s*\("
    )
    for m in fpat.finditer(masked, search_lo, search_hi):
        rp = _match_close(masked, m.end() - 1, "(", ")")
        if rp < 0:
            continue
        after = re.match(r"\s*(?::\s*[^{;=]+?)?\s*\{", masked[rp + 1:])
        if not after:
            continue
        brace = rp + 1 + after.end() - 1
        close = _match_close(masked, brace, "{", "}")
        if close >= 0:
            spans.append((m.start(), close + 1))

    # 2. const/let/var foo = (...) => { ... } or function(...) { ... }
    vpat = re.compile(
        r"(?<![\w.$])(?:export\s+)?(?:const|let|var)\s+" + re.escape(name)
        + r"\s*(?::\s*[^=]+?)?=\s*(?:async\s+)?(?:function\s*\*?\s*(?:<[^>{;]*>)?\s*\(|(?:<[^>{;]*>)?\s*\()"
    )
    for m in vpat.finditer(masked, search_lo, search_hi):
        rp = _match_close(masked, m.end() - 1, "(", ")")
        if rp < 0:
            continue
        after = re.match(r"\s*(?::\s*[^{=;]+?)?\s*(?:=>\s*)?\{", masked[rp + 1:])
        if after:
            brace = rp + 1 + after.end() - 1
            close = _match_close(masked, brace, "{", "}")
            if close >= 0:
                spans.append((m.start(), close + 1))
    return spans


def _rust_body_brace(masked, k):
    """Find opening ``{`` after a Rust fn parameter list, skipping return type and where clause."""
    n = len(masked)
    while k < n:
        c = masked[k]
        if c == "{":
            return k
        if c == ";":
            return -1
        if c in "([<":
            close_c = ")" if c == "(" else ("]" if c == "[" else ">")
            if c == "<":
                # Could be generic angle brackets; only skip if balanced before '{'/';'
                j = _match_close(masked, k, "<", ">")
                if j >= 0 and ";" not in masked[k:j] and "{" not in masked[k:j]:
                    k = j + 1
                    continue
            else:
                j = _match_close(masked, k, c, close_c)
                if j < 0:
                    return -1
                k = j + 1
                continue
        k += 1
    return -1


def _find_rust_function(text, name):
    """Locate Rust ``fn`` or ``Type::method``."""
    masked = mask_rust(text)
    if "::" in name:
        type_name, fn_name = name.rsplit("::", 1)
        ipat = re.compile(
            r"\bimpl\b[^{]*?\b" + re.escape(type_name) + r"\b[^{]*\{"
        )
        spans = []
        for im in ipat.finditer(masked):
            iclose = _match_close(masked, im.end() - 1, "{", "}")
            if iclose < 0:
                continue
            fpat = re.compile(
                r"\b(?:pub(?:\([^)]*\))?\s+)?(?:(?:async|unsafe|const)\s+)*fn\s+"
                + re.escape(fn_name) + r"\s*(?:<[^>{;]*>)?\s*\("
            )
            for fm in fpat.finditer(masked, im.end(), iclose):
                rp = _match_close(masked, fm.end() - 1, "(", ")")
                brace = -1 if rp < 0 else _rust_body_brace(masked, rp + 1)
                close = -1 if brace < 0 else _match_close(masked, brace, "{", "}")
                if close >= 0 and close <= iclose:
                    spans.append((fm.start(), close + 1))
        return spans

    fpat = re.compile(
        r"\b(?:pub(?:\([^)]*\))?\s+)?(?:(?:async|unsafe|const)\s+)*fn\s+"
        + re.escape(name) + r"\s*(?:<[^>{;]*>)?\s*\("
    )
    spans = []
    for fm in fpat.finditer(masked):
        rp = _match_close(masked, fm.end() - 1, "(", ")")
        brace = -1 if rp < 0 else _rust_body_brace(masked, rp + 1)
        close = -1 if brace < 0 else _match_close(masked, brace, "{", "}")
        if close >= 0:
            spans.append((fm.start(), close + 1))
    return spans


def find_function(text, name, overload=None, lang="cpp"):
    """Return the definitions of ``name`` as (start, end) spans.

    C++: ``Class::Method`` or free function ``Func``.
    Go: ``Type.Method`` or ``Func``.
    Python: ``Class.method`` or ``func``.
    JS/TS: ``Class.method`` or ``func`` / ``const func = (...) => {...}``.
    Rust: ``Type::method`` or ``func``.
    """
    if lang == "go":
        return _find_go_function(text, name)
    if lang == "python":
        return _find_python_function(text, name)
    if lang == "js":
        return _find_js_function(text, name)
    if lang == "rust":
        return _find_rust_function(text, name)
    masked = mask_cpp(text)
    parts = [re.escape(p) for p in name.split("::")]
    pat = re.compile(r"(?<![\w:~])" + r"\s*::\s*".join(parts) + r"\s*\(")
    spans = []
    for m in pat.finditer(masked):
        lp = m.end() - 1
        rp = _match_close(masked, lp, "(", ")")
        if rp < 0:
            continue
        after = _AFTER_PARAMS.match(masked, rp + 1)
        if not after:
            continue
        if masked[after.end() - 1] == ":":  # constructor initializer list
            brace = _skip_initializers(masked, after.end())
            if brace < 0:
                continue
        else:
            brace = after.end() - 1
        close = _match_close(masked, brace, "{", "}")
        if close < 0:
            continue
        if overload is not None and overload not in text[lp:rp + 1]:
            continue
        spans.append((m.start(), close + 1))
    return spans


def _normalize_code(text, lang="cpp"):
    """Comments removed; whitespace collapsed outside literals; literals and
    the line break ending a preprocessor directive kept as written."""
    spans = []
    masked = _mask(lang)(text, keep_strings=True, literals=spans)
    out, i, n = [], 0, len(masked)
    spans.sort()
    k = 0
    line_start = True
    directive = False
    pending_space = False
    while i < n:
        if k < len(spans) and spans[k][0] == i:
            if pending_space and out:
                out.append(" ")
            pending_space = False
            out.append(masked[spans[k][0]:spans[k][1]])
            i = spans[k][1]
            k += 1
            line_start = False
            continue
        c = masked[i]
        if c == "\n":
            if directive and not (out and out[-1].endswith("\\")):
                out.append("\n")
                pending_space = False
                directive = False
            else:
                pending_space = True
            line_start = True
        elif c.isspace():
            pending_space = True
        else:
            if line_start and c == "#":
                directive = True
                if out and not out[-1].endswith("\n"):
                    out.append("\n")
                pending_space = False
            if pending_space and out and not out[-1].endswith("\n"):
                out.append(" ")
            pending_space = False
            out.append(c)
            line_start = False
        i += 1
    return "".join(out).strip()


def function_fingerprint(text, name, overload=None,
                         version=FINGERPRINT_VERSION, lang="cpp"):
    spans = find_function(text, name, overload, lang)
    if not spans:
        raise FvError("function %s%s not found" % (
            name, "" if overload is None else " (overload %r)" % overload))
    if len(spans) > 1:
        raise FvError("function %s has %d definitions; add \"overload\" with a "
                      "substring of the parameter list" % (name, len(spans)))
    a, b = spans[0]
    if lang == "python":
        return hashlib.sha256(_normalize_python(text[a:b]).encode()).hexdigest()
    if version >= 2 or lang in ("go", "js", "rust"):
        return hashlib.sha256(
            _normalize_code(text[a:b], lang).encode()).hexdigest()
    body = mask_cpp(text[a:b], keep_strings=True)
    return hashlib.sha256(_normalize_ws(body).encode()).hexdigest()


def file_fingerprint(text, path):
    """Whole-file fallback fingerprint when no function or section is specified."""
    lang = lang_of(path)
    if lang == "python":
        norm = _normalize_python(text)
    elif lang in ("cpp", "go", "js", "rust"):
        norm = _normalize_code(text, lang)
    else:
        norm = _normalize_ws(text)
    return hashlib.sha256(norm.encode()).hexdigest()


def section_fingerprint(text, heading):
    """Hash a markdown section whose heading starts with ``heading``."""
    lines = text.splitlines()
    start = level = None
    for i, line in enumerate(lines):
        m = re.match(r"(#+)\s+(.*)", line)
        if not m:
            continue
        if start is None:
            if m.group(2).strip().startswith(heading):
                start, level = i, len(m.group(1))
        elif len(m.group(1)) <= level:
            return hashlib.sha256(_normalize_ws(
                "\n".join(lines[start:i])).encode()).hexdigest()
    if start is None:
        raise FvError("section %r not found" % heading)
    return hashlib.sha256(_normalize_ws(
        "\n".join(lines[start:])).encode()).hexdigest()


def cover_key(cover):
    if "function" in cover:
        key = "%s::%s" % (cover["file"], cover["function"])
        if cover.get("overload"):
            key += "(%s)" % cover["overload"]
        return key
    if "section" in cover:
        return "%s#%s" % (cover["file"], cover["section"])
    if "file" in cover:
        return cover["file"]
    raise FvError("cover entry needs \"file\" (plus optional \"function\" or \"section\"): %r" % cover)


def cover_fingerprint(src, cover, version=FINGERPRINT_VERSION):
    text = src.read(cover["file"])
    if text is None:
        raise FvError("covered file %s not found" % cover["file"])
    if "function" in cover:
        return function_fingerprint(text, cover["function"],
                                    cover.get("overload"), version,
                                    lang_of(cover["file"]))
    if "section" in cover:
        return section_fingerprint(text, cover["section"])
    return file_fingerprint(text, cover["file"])


def fingerprints(src, model, version=FINGERPRINT_VERSION):
    """Map cover key -> hash; a cover that cannot be located maps to an error."""
    out = {}
    for cover in model.get("covers", []):
        key = cover_key(cover)
        try:
            out[key] = cover_fingerprint(src, cover, version)
        except FvError as e:
            out[key] = "ERROR: %s" % e
    return out


# ---------------------------------------------------------------------------
# TLC


_RESULT_PATTERNS = [
    (re.compile(r"^Model checking completed\. No error has been found\.", re.M),
     "pass"),
    (re.compile(r"^Error: Invariant (\S+) is violated", re.M), "invariant"),
    (re.compile(r"^Error: Action property (\S+) is violated", re.M), "action"),
    (re.compile(r"^Error: Temporal properties were violated", re.M), "temporal"),
    (re.compile(r"^Error: Deadlock reached", re.M), "deadlock"),
    (re.compile(r"^Error: The following behavior constitutes a counter-example",
                re.M), "temporal"),
]


def parse_tlc(output):
    result = {"outcome": "error", "property": None}
    for pat, kind in _RESULT_PATTERNS:
        m = pat.search(output)
        if m:
            result["outcome"] = "pass" if kind == "pass" else "violation"
            result["kind"] = kind
            if kind in ("invariant", "action"):
                result["property"] = m.group(1).rstrip(".")
            break
    m = re.search(r"([\d,]+) states generated, ([\d,]+) distinct states found",
                  output)
    if m:
        result["states"] = int(m.group(1).replace(",", ""))
        result["distinct"] = int(m.group(2).replace(",", ""))
    m = re.search(r"depth of the complete state graph search is (\d+)", output)
    if m:
        result["depth"] = int(m.group(1))
    return result


_CFG_KEYWORDS = {"SPECIFICATION", "INIT", "NEXT", "CONSTANT", "CONSTANTS",
                 "INVARIANT", "INVARIANTS", "PROPERTY", "PROPERTIES",
                 "CONSTRAINT", "CONSTRAINTS", "ACTION_CONSTRAINT",
                 "ACTION_CONSTRAINTS", "SYMMETRY", "VIEW", "CHECK_DEADLOCK",
                 "POSTCONDITION", "ALIAS"}


def cfg_properties(path):
    """Temporal property names listed under PROPERTY / PROPERTIES."""
    with open(path) as f:
        text = re.sub(r"\\\*.*", "", f.read())
    names, inside = [], False
    for tok in text.split():
        if tok in _CFG_KEYWORDS:
            inside = tok in ("PROPERTY", "PROPERTIES")
        elif inside:
            names.append(tok)
    return names


def cfg_checked(text):
    """Invariant and property names a config checks."""
    text = re.sub(r"\\\*.*", "", text)
    names, inside = [], False
    for tok in text.split():
        if tok in _CFG_KEYWORDS:
            inside = tok in ("INVARIANT", "INVARIANTS", "PROPERTY",
                             "PROPERTIES")
        elif inside:
            names.append(tok)
    return names


_TLA_DEF = re.compile(r"^([A-Za-z_]\w*)\s*(?:\([^)]*\)|\[[^\]]*\])?\s*==",
                      re.M)
_TLA_END = re.compile(r"^(?:={4,}|-{4,})", re.M)
_TLA_IDENT = re.compile(r"[A-Za-z_]\w*")


def tla_definitions(src, model_dir, spec):
    """Top-level operator definitions of the spec and its local modules:
    name -> body with comments removed and whitespace collapsed."""
    defs = {}
    for rel in sorted(local_modules(src, model_dir, spec)):
        text = _TLA_COMMENT.sub(" ", src.read(os.path.join(model_dir, rel)))
        starts = list(_TLA_DEF.finditer(text))
        for i, m in enumerate(starts):
            end = starts[i + 1].start() if i + 1 < len(starts) else len(text)
            stop = _TLA_END.search(text, m.end(), end)
            body = text[m.start():stop.start() if stop else end]
            defs[m.group(1)] = _normalize_ws(body)
    return defs


def property_hashes(model, src, model_dir):
    """What each checked invariant and property means: the hash of its
    definition and of the state predicates it uses, transitively.  Actions
    (definitions with a primed variable) are left out, so a change to the
    protocol does not count as a change of what is required of it."""
    names = []
    for cfg in model["configs"]:
        text = src.read(os.path.join(model_dir, cfg)) or ""
        names.extend(n for n in cfg_checked(text) if n not in names)
    defs = tla_definitions(src, model_dir, model["spec"])
    out = {}
    for name in names:
        seen, stack = set(), [name]
        while stack:
            n = stack.pop()
            if n in seen or n not in defs:
                continue
            if n != name and "'" in defs[n]:
                continue
            seen.add(n)
            stack.extend(_TLA_IDENT.findall(defs[n].split("==", 1)[1]))
        h = hashlib.sha256()
        for n in sorted(seen):
            h.update(b"\0" + n.encode() + b"\0" + defs[n].encode())
        out[name] = h.hexdigest() if seen else "undefined"
    return out


def unapproved_property_changes(model, before, after):
    """Properties whose meaning changed (or that were dropped) since the
    stamp, without a matching entry in the manifest's property_approvals."""
    approved = set()
    for a in model.get("property_approvals", []):
        if str(a.get("approval", "")).strip():
            approved.add((a.get("property"), str(a.get("sha", ""))[:12]))
    out = []
    for name, old in sorted(before.items()):
        new = after.get(name, "removed")
        if new == old:
            continue
        if (name, new[:12]) not in approved:
            out.append((name, old, new))
    return out


def name_temporal(res, cfg_path):
    """TLC does not say which temporal property failed; when the config lists
    exactly one, it is that one."""
    if res.get("kind") == "temporal" and not res.get("property"):
        props = cfg_properties(cfg_path)
        if len(props) == 1:
            res["property"] = props[0]
    return res


def trace_excerpt(output):
    i = output.find("Error:")
    return output[i:] if i >= 0 else output[-4000:]


_PROGRESS = re.compile(
    r"Progress\((\d+)\)[^\n]*?([\d,]+) states generated[^\n]*?"
    r"([\d,]+) distinct states found[^\n]*?([\d,]+) states left on queue")


def parse_bounded(output):
    """How far a search stopped by the time limit got."""
    result = {"outcome": "bounded", "property": None}
    last = None
    for last in _PROGRESS.finditer(output):
        pass
    if last:
        result["depth"] = int(last.group(1))
        result["states"] = int(last.group(2).replace(",", ""))
        result["distinct"] = int(last.group(3).replace(",", ""))
        result["queue"] = int(last.group(4).replace(",", ""))
    return result


def _mem_total_mb():
    try:
        with open("/proc/meminfo") as f:
            kb = int(re.search(r"MemTotal:\s+(\d+)", f.read()).group(1))
        return kb // 1024
    except (OSError, AttributeError):
        pass
    if platform.system() == "Darwin":
        try:
            out = subprocess.run(["sysctl", "-n", "hw.memsize"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True, timeout=5).stdout.strip()
            return int(out) // (1024 * 1024)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def default_heap(total_mb, others):
    """Heap in MB: a quarter of the memory, at most 16 GB, and no more than
    what is left of three quarters after the heaps of the other TLC
    processes ``others`` ((pid, cwd, heap_mb) each), so that concurrent runs
    on one machine do not together exhaust it."""
    if total_mb is None:
        return None
    left = total_mb * 3 // 4 - sum(o[2] for o in others)
    heap = min(total_mb // 4, 16 * 1024, left)
    if heap < 512:
        raise FvError(
            "not enough memory for another TLC: %d MB of %d MB is taken by "
            "other TLC processes: %s; wait for them or pass --heap" % (
                total_mb * 3 // 4 - left, total_mb, ", ".join(
                    "%d (%s) %d MB" % o for o in others)))
    return heap


def _xmx_mb(arg, total_mb):
    m = re.match(r"-Xmx(\d+)([kKmMgG]?)$", arg)
    if not m:
        return None
    unit = {"k": 1.0 / 1024, "m": 1, "g": 1024, "": 1.0 / 1024 / 1024}
    return int(int(m.group(1)) * unit[m.group(2).lower()])


def other_tlc_processes():
    """(pid, cwd, heap_mb) of TLC processes this run did not start; a
    process without -Xmx counts with the JVM default of a quarter of the
    memory."""
    total = _mem_total_mb() or 0
    found = []
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read().split(b"\0")
            if b"tlc2.TLC" not in cmd:
                continue
            cwd = os.readlink("/proc/%s/cwd" % pid)
        except OSError:
            continue
        heaps = [h for h in (_xmx_mb(a.decode(errors="replace"), total)
                             for a in cmd) if h is not None]
        found.append((int(pid), cwd, heaps[-1] if heaps else total // 4))
    return found


def run_tlc(java, jar, model_dir, spec, cfg, workers, check_deadlock,
            heap=None, timeout=None, log_path=None):
    """Run TLC on one config.  The whole output goes to ``log_path`` as it is
    written, so a run that is killed or times out keeps it.  A run stopped by
    ``timeout`` (seconds) is "bounded": it found no counterexample within the
    depth reached, which is neither a pass nor a failure."""
    # TLC's state queue and fingerprint files can reach tens of GB; keep
    # them on the disk that holds the log, not on the system temp disk.
    if log_path is not None:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
    work = tempfile.mkdtemp(prefix="fv-", dir=os.path.dirname(log_path)
                            if log_path else None)
    cmd = [java, "-XX:+UseParallelGC", "-Djava.io.tmpdir=" + work]
    if heap:
        cmd.append("-Xmx%dm" % heap)
    cmd += ["-cp", jar, "tlc2.TLC", "-workers", str(workers),
            "-metadir", os.path.join(work, "states"), "-config", cfg]
    if not check_deadlock:
        cmd.append("-deadlock")
    cmd.append(spec)
    if log_path is None:
        log_path = os.path.join(work, "tlc.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    t0 = time.time()
    timed_out = False
    with open(log_path, "w") as log:
        log.write("# %s\n" % " ".join(cmd))
        log.flush()
        p = subprocess.Popen(cmd, cwd=model_dir, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
        try:
            p.wait(timeout=timeout or None)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(p.pid, 9)
            except OSError:
                p.kill()
            p.wait()
    elapsed = round(time.time() - t0, 1)
    with open(log_path) as f:
        output = f.read()
    shutil.rmtree(work, ignore_errors=True)
    result = parse_bounded(output) if timed_out else parse_tlc(output)
    if timed_out:
        result["timeout"] = timeout
    result["seconds"] = elapsed
    return result, output


def _select_models(manifest, names):
    models = manifest.get("models", [])
    if not names:
        return models
    chosen = [m for m in models if m["name"] in names]
    missing = set(names) - set(m["name"] for m in chosen)
    if missing:
        raise FvError("no such model: %s" % ", ".join(sorted(missing)))
    return chosen


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def _describe(res):
    if res["outcome"] == "bounded":
        return "bounded (time limit %ss): depth=%s distinct=%s queue=%s" % (
            res.get("timeout"), res.get("depth"), res.get("distinct"),
            res.get("queue"))
    return "%s %s distinct=%s depth=%s" % (
        res["outcome"], res.get("property") or "", res.get("distinct"),
        res.get("depth"))


BOUNDED_HINT = ("  no counterexample within this depth; not a pass. Shrink the "
                "constants to the fewest actors the property needs, use a "
                "targeted config (irrelevant actions off), move the config to "
                "depth_configs, or record the bound; --timeout 0 lifts the "
                "limit")


FINDINGS_HINT = ("  if the real code has this defect, report it; a config that "
                 "reproduces it goes under findings/ (not in the manifest) so "
                 "the main configs stay passing and the model can be stamped")


def cmd_run(args):
    model_dir_abs = os.path.abspath(args.model_dir)
    repo = repo_root(model_dir_abs)
    model_dir = os.path.relpath(model_dir_abs, repo)
    src = Source(repo)
    manifest = load_manifest(src, model_dir)
    stamp = load_stamp(src, model_dir)
    java, jar = find_java(), find_tla2tools()
    others = other_tlc_processes()
    heap = default_heap(_mem_total_mb(), others) if args.heap == "auto" else (
        int(args.heap) if args.heap else None)
    common = git(repo, "rev-parse", "--git-common-dir").stdout.strip()
    log_dir = os.path.abspath(args.log_dir or os.path.join(
        repo, common, "fv-runs", model_dir.replace(os.sep, "_"),
        datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    print("TLC logs: %s (workers=%s heap=%s timeout=%ss per config)" % (
        log_dir, args.workers, "%dm" % heap if heap else "jvm-default",
        args.timeout or "none"))
    if others:
        print("note: %d other TLC process(es) on this machine share the CPU "
              "and memory: %s" % (len(others), ", ".join(
                  "%d (%s)" % o[:2] for o in others)))
    # A partial run (some configs only) checks quickly and never stamps.
    partial = bool(args.config) or args.skip_mutations or args.no_stamp

    def tlc(model, cfg, label):
        res, out = run_tlc(java, jar, model_dir_abs, model["spec"], cfg,
                           args.workers, model.get("check_deadlock", False),
                           heap=heap, timeout=args.timeout,
                           log_path=os.path.join(log_dir, "%s.%s.log" % (
                               model["name"], label.replace("/", "_"))))
        name_temporal(res, os.path.join(model_dir_abs, cfg))
        return res, out

    failed = False
    for model in _select_models(manifest, args.model):
        name = model["name"]
        record = {"configs": {}, "mutations": {}}
        main_failed = False
        configs = list(model["configs"])
        if args.depth:
            configs += [c for c in model.get("depth_configs", [])
                        if c not in configs]
        if args.config:
            known = set(model["configs"]) | set(
                model.get("depth_configs", [])) | set(
                m["config"] for m in model.get("mutations", []))
            unknown = [c for c in args.config if c not in known]
            if unknown:
                raise FvError("%s has no config %s; known: %s" % (
                    name, ", ".join(unknown), ", ".join(sorted(known))))
            configs = [c for c in args.config if c not in set(
                m["config"] for m in model.get("mutations", []))]
        for cfg in configs:
            depth = cfg not in model["configs"]
            res, out = tlc(model, cfg, cfg)
            record["depth" if depth else "configs"] = dict(
                record.get("depth" if depth else "configs", {}), **{cfg: res})
            print("%s %s%s: %s %.1fs" % (name, cfg, " (depth)" if depth else "",
                                         _describe(res), res["seconds"]))
            if res["outcome"] == "bounded":
                print(BOUNDED_HINT)
                if not depth:
                    failed = main_failed = True
            elif res["outcome"] != "pass":
                failed = main_failed = True
                path = _save_trace(model_dir_abs, name, cfg, out)
                print("  counterexample: %s" % os.path.relpath(path, repo))
                if not depth:
                    print(FINDINGS_HINT)
        mutations = model.get("mutations", [])
        if args.config:
            mutations = [m for m in mutations if m["config"] in args.config]
        elif args.skip_mutations:
            mutations = []
        if main_failed and mutations:
            # A mutation only shows a property can fail on a model that
            # passes; running them now would just overwrite their traces.
            print("%s: mutations skipped, a main configuration did not pass"
                  % name)
            mutations = []
        for mut in mutations:
            if mut.get("patch"):
                patch = os.path.join(model_dir_abs, mut["patch"])
                p = git(repo, "apply", "--check", patch, check=False)
                if p.returncode != 0:
                    print("%s mutation %s: patch no longer applies to the "
                          "code; %s: %s" % (
                              name, mut["name"],
                              "regenerate it with `fv.py patch`"
                              if mut.get("edits") else "regenerate it",
                              p.stderr.strip()))
                    failed = True
                    continue
            res, out = tlc(model, mut["config"], "mutation-" + mut["name"])
            expect = mut["breaks"]
            ok = (res["outcome"] == "violation" and
                  res.get("property") == expect)
            res["expected"] = expect
            res["as_expected"] = ok
            record["mutations"][mut["name"]] = res
            print("%s mutation %s: %s (expected %s) %s" % (
                name, mut["name"], _describe(res) if res["outcome"] ==
                "bounded" else "%s %s" % (
                    res["outcome"],
                    res.get("property") or res.get("kind") or ""),
                expect, "OK" if ok else "UNEXPECTED"))
            if res["outcome"] == "bounded":
                print(BOUNDED_HINT)
            else:
                path = _save_trace(model_dir_abs, name,
                                   "mutation-" + mut["name"], out)
                if (not ok and res.get("kind") == "temporal"
                        and not res.get("property")):
                    print("  TLC does not name the failed temporal property: "
                          "list only %s under PROPERTY in %s" % (
                              expect, mut["config"]))
                print("  trace: %s" % os.path.relpath(path, repo))
            if not ok:
                failed = True
        if failed or partial:
            continue
        entry = stamp["models"].get(name, {})
        history = entry.get("history", [])
        history.append({"date": _now(), "kind": "run",
                        "note": args.note or ""})
        prints = fingerprints(src, model)
        bad = {k: v for k, v in prints.items() if v.startswith("ERROR")}
        if bad:
            for k, v in bad.items():
                print("cannot fingerprint %s: %s" % (k, v[7:]))
            failed = True
            continue
        props = property_hashes(model, src, model_dir)
        changes = unapproved_property_changes(
            model, entry.get("properties", {}), props)
        if changes:
            for prop, old, new in changes:
                print("%s: property %s %s since the stamp (%s -> %s). A "
                      "property states what the spec requires; changing it "
                      "is a spec decision for the user, not a way to make "
                      "the check pass. Once the user approves, add "
                      '{"property": "%s", "sha": "%s", "approval": '
                      '"<who, when, why>"} to property_approvals of model '
                      "%s in %s and run again." % (
                          name, prop, "was removed" if new == "removed"
                          else "changed", old[:12], new[:12], prop,
                          new[:12], name, MANIFEST))
            failed = True
            continue
        stamp["models"][name] = {
            "fingerprint": FINGERPRINT_VERSION,
            "model_hash": model_hash(model, src, model_dir),
            "covers": prints,
            "properties": props,
            "tools": {"tla2tools": TLA2TOOLS_VERSION,
                      "java": str(_java_major(java))},
            "result": record,
            "history": history,
        }
    if failed:
        print("not stamped: fix the failures above", file=sys.stderr)
        return 1
    if partial:
        print("not stamped (--config / --skip-mutations / --no-stamp)")
        return 0
    known = set(m["name"] for m in manifest.get("models", []))
    stamp["models"] = {k: v for k, v in sorted(stamp["models"].items())
                       if k in known}
    with open(os.path.join(model_dir_abs, STAMP), "w") as f:
        json.dump(stamp, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    print("stamped %s/%s" % (model_dir, STAMP))
    return 0


def _save_trace(model_dir_abs, name, label, output):
    d = os.path.join(model_dir_abs, TRACES)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "%s.%s.txt" % (name, label.replace(".cfg", "")))
    with open(path, "w") as f:
        f.write(trace_excerpt(output))
    return path


# ---------------------------------------------------------------------------
# check / ack / where


def drift(src, model_dir, manifest=None, stamp=None, models=None):
    """List drift findings for each model in a model directory."""
    manifest = manifest or load_manifest(src, model_dir)
    stamp = stamp or load_stamp(src, model_dir)
    findings = []
    for model in manifest.get("models", []):
        if models is not None and model["name"] not in models:
            continue
        name = model["name"]
        entry = stamp.get("models", {}).get(name)
        if entry is None:
            findings.append((name, "never-run", "no passing run is stamped"))
            continue
        version = entry.get("fingerprint", 1)
        try:
            current = model_hash(model, src, model_dir, version)
        except FvError as e:
            findings.append((name, "model-error", str(e)))
            continue
        if current != entry.get("model_hash"):
            findings.append((name, "model-changed",
                             "model files or manifest entry changed since the "
                             "last passing run"))
        old = entry.get("covers", {})
        for key, value in fingerprints(src, model, version).items():
            if value.startswith("ERROR"):
                findings.append((name, "cover-missing", "%s: %s" % (
                    key, value[7:])))
            elif key not in old:
                findings.append((name, "cover-new", key))
            elif old[key] != value:
                findings.append((name, "cover-changed", key))
    return findings


def _affected(src, model_dir, manifest, paths):
    """Model names whose model files or covered files are among ``paths``."""
    names = set()
    for model in manifest.get("models", []):
        files = set(os.path.join(model_dir, f) for f in
                    [MANIFEST, STAMP] + model_files(model, src, model_dir))
        files.update(c["file"] for c in model.get("covers", []))
        if files & paths:
            names.add(model["name"])
    return names


HOW_TO = """\
Decide per model (see the formal-verification skill, "代码变了以后"):
  in sync  the change does not touch what the model abstracts:
           fv.py ack <dir> --model <name> --no-effect "<why>"
  updated  the model must follow the change: edit the model, then
           fv.py run <dir> --model <name>
  bug      TLC reports a violation that the real code also has: do not stamp;
           report the counterexample as a defect
  blocked  the property itself must change: needs the requirement owner's
           approval; never weaken a property or the model just to pass.
Then stage the updated stamp.json (and model files) with the commit."""


def cmd_check(args):
    repo = repo_root(os.path.abspath(args.repo))
    src = Source(repo, staged=args.staged, rev=args.rev)
    paths = None
    if args.rev:
        p = git(repo, "diff-tree", "--root", "--no-commit-id", "-r",
                "--name-only", args.rev)
        paths = set(x for x in p.stdout.splitlines() if x)
    elif args.staged:
        p = git(repo, "diff", "--cached", "--name-only")
        paths = set(x for x in p.stdout.splitlines() if x)
    elif args.files:
        paths = set(os.path.relpath(os.path.abspath(f), repo)
                    for f in args.files)
    report = []
    for model_dir in (args.model_dirs + args.model_dir
                      or find_model_dirs(repo)):
        model_dir = os.path.relpath(os.path.abspath(
            os.path.join(repo, model_dir)), repo)
        manifest = load_manifest(src, model_dir)
        names = None
        if paths is not None:
            names = _affected(src, model_dir, manifest, paths)
            if not names:
                continue
        for name, kind, detail in drift(src, model_dir, manifest,
                                        models=names):
            report.append((model_dir, name, kind, detail))
    if args.json:
        print(json.dumps([dict(zip(("dir", "model", "kind", "detail"), r))
                          for r in report], ensure_ascii=False, indent=2))
    else:
        for model_dir, name, kind, detail in report:
            print("%s [%s] %s: %s" % (model_dir, name, kind, detail))
        if report:
            print()
            print(HOW_TO)
    return 1 if report else 0


def cmd_ack(args):
    model_dir_abs = os.path.abspath(args.model_dir)
    repo = repo_root(model_dir_abs)
    model_dir = os.path.relpath(model_dir_abs, repo)
    src = Source(repo)
    manifest = load_manifest(src, model_dir)
    stamp = load_stamp(src, model_dir)
    (model,) = _select_models(manifest, [args.model])
    entry = stamp.get("models", {}).get(args.model)
    if entry is None:
        raise FvError("model %s has never been stamped; use run" % args.model)
    version = entry.get("fingerprint", 1)
    if model_hash(model, src, model_dir, version) != entry["model_hash"]:
        raise FvError("model files changed; ack only covers code changes. "
                      "Use run.")
    reason = args.no_effect.strip()
    if len(reason) < 15:
        raise FvError("give a concrete reason (which abstraction the change "
                      "stays inside), not a placeholder")
    prints = fingerprints(src, model, version)
    bad = [k for k, v in prints.items() if v.startswith("ERROR")]
    if bad:
        raise FvError("cannot locate %s; update the manifest, then run"
                      % ", ".join(bad))
    changed = sorted(k for k, v in prints.items()
                     if entry.get("covers", {}).get(k) != v)
    if not changed:
        print("nothing to acknowledge for %s" % args.model)
        return 0
    entry["covers"] = prints
    entry.setdefault("history", []).append(
        {"date": _now(), "kind": "ack", "covers": changed, "reason": reason})
    with open(os.path.join(model_dir_abs, STAMP), "w") as f:
        json.dump(stamp, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    print("acknowledged %s for %s" % (", ".join(changed), args.model))
    return 0


def mutation_patch(repo, edits):
    """Unified diff applying ``edits`` ([{file, find, replace}]) to the
    working tree.  Each ``find`` must occur exactly once in its file, after
    the earlier edits of that file, so a drifted anchor fails loudly instead
    of patching the wrong place."""
    import difflib
    by_file = {}
    for e in edits:
        by_file.setdefault(e["file"], []).append(e)
    chunks = []
    for rel, file_edits in by_file.items():
        path = os.path.join(repo, rel)
        try:
            with open(path) as f:
                old = f.read()
        except OSError as e:
            raise FvError("%s: %s" % (rel, e))
        new = old
        for e in file_edits:
            n = new.count(e["find"])
            if n != 1:
                raise FvError("%s: anchor found %d times, needs exactly 1: %r"
                              % (rel, n, e["find"][:80]))
            new = new.replace(e["find"], e["replace"])
        if new == old:
            raise FvError("%s: edits change nothing" % rel)
        if not old.endswith("\n") or not new.endswith("\n"):
            raise FvError("%s: file must end with a newline" % rel)
        chunks.extend(difflib.unified_diff(
            old.splitlines(True), new.splitlines(True),
            "a/" + rel, "b/" + rel))
    return "".join(chunks)


def cmd_patch(args):
    model_dir_abs = os.path.abspath(args.model_dir)
    repo = repo_root(model_dir_abs)
    model_dir = os.path.relpath(model_dir_abs, repo)
    manifest = load_manifest(Source(repo), model_dir)
    failed = written = 0
    for model in _select_models(manifest, args.model):
        for mut in model.get("mutations", []):
            if not mut.get("edits"):
                continue
            if not mut.get("patch"):
                raise FvError("%s mutation %s has edits but no patch path"
                              % (model["name"], mut["name"]))
            label = "%s mutation %s" % (model["name"], mut["name"])
            try:
                text = mutation_patch(repo, mut["edits"])
            except FvError as e:
                print("%s: %s" % (label, e))
                failed += 1
                continue
            path = os.path.join(model_dir_abs, mut["patch"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
            p = git(repo, "apply", "--check", path, check=False)
            if p.returncode != 0:
                print("%s: generated patch does not apply: %s" % (
                    label, p.stderr.strip()))
                failed += 1
                continue
            written += 1
            print("%s: %s" % (label, os.path.relpath(path, repo)))
    if not written and not failed:
        print("no mutation with edits in %s" % model_dir)
    return 1 if failed else 0


def cmd_where(args):
    repo = repo_root(os.path.abspath(args.repo))
    src = Source(repo)
    paths = set(os.path.relpath(os.path.abspath(f), repo) for f in args.files)
    out = []
    for model_dir in find_model_dirs(repo):
        try:
            manifest = load_manifest(src, model_dir)
        except FvError:
            continue
        for model in manifest.get("models", []):
            hit = sorted(set(c["file"] for c in model.get("covers", []))
                         & paths)
            if hit:
                out.append((model_dir, model["name"], hit))
    for model_dir, name, hit in out:
        print("%s [%s] covers %s" % (model_dir, name, ", ".join(hit)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True
    r = sub.add_parser("run", help="run TLC and stamp on success")
    r.add_argument("model_dir")
    r.add_argument("--model", action="append",
                   help="only this model (repeatable)")
    r.add_argument("--config", action="append",
                   help="only this config or mutation config (repeatable), "
                        "e.g. to recheck one counterexample after a fix; "
                        "never stamps")
    r.add_argument("--depth", action="store_true",
                   help="also run the model's depth_configs; they never "
                        "decide the stamp, a counterexample there still fails")
    r.add_argument("--timeout", type=int, default=900,
                   help="seconds per config (default 900; 0: none).  A config "
                        "stopped by it is reported as bounded, never as a "
                        "pass, and blocks the stamp unless it is a depth "
                        "config")
    r.add_argument("--workers", default="auto")
    r.add_argument("--heap", default="auto",
                   help="JVM heap in MB (default: a quarter of the memory, at "
                        "most 16384; empty: JVM default)")
    r.add_argument("--log-dir",
                   help="full TLC output per config (default: under "
                        "~/.cache/formal-verification/runs/)")
    r.add_argument("--skip-mutations", action="store_true",
                   help="iterate quickly; never stamps")
    r.add_argument("--no-stamp", action="store_true")
    r.add_argument("--note", help="one line recorded in the stamp history")
    r.set_defaults(func=cmd_run)
    pt = sub.add_parser("patch", help="regenerate mutation patches from "
                                      "their manifest edits")
    pt.add_argument("model_dir")
    pt.add_argument("--model", action="append")
    pt.set_defaults(func=cmd_patch)
    c = sub.add_parser("check", help="compare code and models with the stamp")
    c.add_argument("--repo", default=".")
    c.add_argument("--staged", action="store_true",
                   help="read the index; only models touched by staged paths")
    c.add_argument("--rev", help="read a commit; only models touched by it")
    c.add_argument("--files", nargs="*",
                   help="only models touching these files")
    c.add_argument("model_dirs", nargs="*", metavar="model_dir",
                   help="model directories (default: all in the repo)")
    c.add_argument("--model-dir", action="append", default=[])
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_check)
    a = sub.add_parser("ack", help="record a no-effect code change")
    a.add_argument("model_dir")
    a.add_argument("--model", required=True)
    a.add_argument("--no-effect", required=True, metavar="REASON")
    a.set_defaults(func=cmd_ack)
    w = sub.add_parser("where", help="models covering the given files")
    w.add_argument("files", nargs="+")
    w.add_argument("--repo", default=".")
    w.set_defaults(func=cmd_where)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except FvError as e:
        print("fv: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
