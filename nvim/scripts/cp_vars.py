"""Compile a C++ file, run it under gdb, and print main's locals and the globals."""

import os
import re
import shlex
import subprocess
import sys
import tempfile

HOOK = "__cp_dump_vars"
FLUSH = "__cp_flush_io"
EXIT_FUNCS = ("exit", "_exit", "_Exit", "quick_exit")

HOOK_HEAD = """# 1 "<cp_vars_hook>"
extern "C" void __cp_dump_now();
extern "C" int __cp_dump_ret(int);
"""

HOOK_IMPL = """
#include <cstdio>
#include <iostream>
extern "C" __attribute__((noinline)) void __cp_flush_io() {
    ::std::cout.flush(); ::std::cerr.flush(); ::std::clog.flush(); ::std::fflush(nullptr);
}
extern "C" __attribute__((noinline)) void __cp_dump_vars() { __asm__ __volatile__("" ::: "memory"); }
extern "C" void __cp_dump_now() { __cp_flush_io(); __cp_dump_vars(); }
extern "C" int __cp_dump_ret(int value) { __cp_dump_now(); return value; }
"""


def emit(text=""):
    os.write(1, (text + "\n").encode("utf-8", "replace"))


# ---------------------------------------------------------------- instrumentation

MARKER = re.compile(r'^# \d+ "((?:[^"\\]|\\.)*)"(.*)$')
TOKEN = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<raw>(?:u8|u|U|L)?R"(?P<delim>[^()\\\s]{0,16})\(.*?\)(?P=delim)")
  | (?P<str>(?:u8|u|U|L)?"(?:\\.|[^"\\\n])*")
  | (?P<chr>(?:u8|u|U|L)?'(?:\\.|[^'\\\n])+')
  | (?P<num>\.?\d(?:[\w.]|'[\w]|[eEpP][+-])*)
  | (?P<id>[A-Za-z_\u0080-\uffff][\w\u0080-\uffff]*)
  | (?P<op>->|::|\.\.\.|.)
    """,
    re.S | re.X,
)

OPEN = {"(": ")", "[": "]", "{": "}"}
CLOSE = {")": "(", "]": "[", "}": "{"}
LAMBDA_PREFIX_IDS = {"return", "co_return", "co_yield", "co_await", "throw", "case", "else", "do", "and", "or", "not", "xor"}


class Tok:
    __slots__ = ("text", "start", "end", "kind")

    def __init__(self, text, start, end, kind):
        self.text, self.start, self.end, self.kind = text, start, end, kind


def user_tokens(text, source):
    """Tokenize the parts of preprocessed output that come from the user's files."""
    source = os.path.realpath(source)
    source_dir = os.path.dirname(source)
    cache = {}

    def is_user(name):
        if name not in cache:
            if name.startswith("<"):
                cache[name] = False
            else:
                path = os.path.realpath(name)
                cache[name] = path == source or path.startswith(source_dir + os.sep)
        return cache[name]

    regions = []
    pos = 0
    active = False
    region_start = 0
    for line in text.splitlines(keepends=True):
        if line.startswith("#"):
            m = MARKER.match(line.rstrip("\n"))
            if active and pos > region_start:
                regions.append((region_start, pos))
            if m:
                active = is_user(m.group(1))
            pos += len(line)
            region_start = pos
            continue
        pos += len(line)
    if active and pos > region_start:
        regions.append((region_start, pos))

    tokens = []
    for start, end in regions:
        i = start
        while i < end:
            m = TOKEN.match(text, i, end)
            if not m:
                break
            kind = m.lastgroup
            if kind != "ws":
                tokens.append(Tok(m.group(), m.start(), m.end(), kind))
            i = m.end()
    return tokens


class Instrumenter:
    def __init__(self, tokens):
        self.t = tokens
        self.edits = []
        self.match = {}
        stack = []
        for i, tok in enumerate(tokens):
            if tok.text in OPEN:
                stack.append(i)
            elif tok.text in CLOSE:
                if stack and tokens[stack[-1]].text == CLOSE[tok.text]:
                    j = stack.pop()
                    self.match[j] = i
                    self.match[i] = j
                else:
                    stack.clear()

    def at(self, i):
        return self.t[i].text if 0 <= i < len(self.t) else ""

    def skip_group(self, i):
        return self.match.get(i, i) + 1

    def skip_angle(self, i):
        depth = 0
        while i < len(self.t):
            s = self.at(i)
            if s == "<":
                depth += 1
            elif s == ">":
                depth -= 1
                if depth == 0:
                    return i + 1
            elif s in OPEN:
                i = self.skip_group(i)
                continue
            elif s in (";", "}"):
                return -1
            i += 1
        return -1

    def skip_attrs(self, i):
        while True:
            s = self.at(i)
            if s == "[" and self.at(i + 1) == "[" and i in self.match:
                i = self.skip_group(i)
            elif s in ("__attribute__", "__attribute", "alignas", "_Alignas") and self.at(i + 1) == "(":
                i = self.skip_group(i + 1)
            else:
                return i

    def find_main(self):
        i = 0
        n = len(self.t)
        while i < n:
            s = self.at(i)
            if s == "extern" and i + 1 < n and self.t[i + 1].kind == "str" and self.at(i + 2) == "{":
                i += 3
                continue
            if s == "{" and i in self.match:
                i = self.skip_group(i)
                continue
            if s == "main" and self.at(i + 1) == "(" and (i + 1) in self.match and self.at(i - 1) not in (".", "->", "::"):
                j = self.skip_group(i + 1)
                while j < n:
                    j = self.skip_attrs(j)
                    u = self.at(j)
                    if u in ("{", "try"):
                        return j
                    if u == "noexcept":
                        j += 1
                        if self.at(j) == "(":
                            j = self.skip_group(j)
                        continue
                    if u == "->":
                        j += 1
                        while j < n and self.at(j) not in ("{", "try", ";", "="):
                            j = self.skip_group(j) if self.at(j) in ("(", "[") else j + 1
                        continue
                    break
            i += 1
        return -1

    def lambda_body(self, i):
        """If tokens[i] opens a lambda, return the index of its body's '{'."""
        if self.at(i) != "[" or i not in self.match or self.at(i + 1) == "[":
            return -1
        prev = self.t[i - 1] if i > 0 else None
        if prev is not None:
            if prev.kind == "id" and prev.text not in LAMBDA_PREFIX_IDS:
                return -1
            if prev.kind in ("num", "str", "chr", "raw") or prev.text in (")", "]", "}"):
                return -1
        j = self.skip_group(i)
        j = self.skip_attrs(j)
        if self.at(j) == "<":
            j = self.skip_angle(j)
            if j < 0:
                return -1
            j = self.skip_attrs(j)
        if self.at(j) == "requires":
            j = self.skip_requires(j)
        if self.at(j) == "(":
            j = self.skip_group(j)
        while j < len(self.t):
            j = self.skip_attrs(j)
            s = self.at(j)
            if s == "{":
                return j if j in self.match else -1
            if s in ("mutable", "constexpr", "consteval", "static", "const"):
                j += 1
            elif s in ("noexcept", "throw"):
                j += 1
                if self.at(j) == "(":
                    j = self.skip_group(j)
            elif s == "->":
                j += 1
                while j < len(self.t) and self.at(j) not in ("{", "requires"):
                    u = self.at(j)
                    if u in (";", ",", ")", "]", "}", "="):
                        return -1
                    j = self.skip_group(j) if u in ("(", "[") else j + 1
            elif s == "requires":
                j = self.skip_requires(j)
            else:
                return -1
        return -1

    def skip_requires(self, j):
        j += 1
        while j < len(self.t):
            s = self.at(j)
            if s == "requires":
                j += 1
                if self.at(j) == "(":
                    j = self.skip_group(j)
                if self.at(j) == "{":
                    j = self.skip_group(j)
                continue
            if s == "{":
                return j
            if s in ("(", "["):
                j = self.skip_group(j)
                continue
            if s in (";", ")", "}", ","):
                return j
            j += 1
        return j

    def class_body(self, i):
        j = self.skip_attrs(i + 1)
        if self.at(j) == "{":
            return j if j in self.match else -1
        if j >= len(self.t) or self.t[j].kind != "id":
            return -1
        j += 1
        while self.at(j) == "::" and j + 1 < len(self.t) and self.t[j + 1].kind == "id":
            j += 2
        if self.at(j) == "<":
            j = self.skip_angle(j)
            if j < 0:
                return -1
        j = self.skip_attrs(j)
        if self.at(j) == "final":
            j += 1
        if self.at(j) == ":":
            j += 1
            while j < len(self.t) and self.at(j) != "{":
                if self.at(j) in (";", "=", ")", "}"):
                    return -1
                j = self.skip_group(j) if self.at(j) in ("(", "[") else j + 1
        return j if self.at(j) == "{" and j in self.match else -1

    def rewrite_return(self, i, limit):
        j = i + 1
        while j < limit and self.at(j) != ";":
            if self.at(j) in OPEN:
                if j not in self.match:
                    return i + 1
                j = self.skip_group(j)
            elif self.at(j) in CLOSE:
                return i + 1
            else:
                j += 1
        if j >= limit or j == i + 1:
            return j
        first, last = self.t[i + 1], self.t[j - 1]
        if first.text == "{" and self.match.get(i + 1) == j - 1:
            self.edits.append((first.start, "__cp_dump_ret("))
            self.edits.append((last.end, ")"))
        else:
            self.edits.append((first.start, "__cp_dump_ret(("))
            self.edits.append((last.end, "))"))
        return j

    def walk_block(self, open_i):
        close_i = self.match[open_i]
        i = open_i + 1
        while i < close_i:
            s = self.at(i)
            if s == "return":
                i = self.rewrite_return(i, close_i)
                continue
            if s == "[":
                body = self.lambda_body(i)
                if body >= 0:
                    i = self.skip_group(body)
                    continue
            elif s in ("struct", "class", "union"):
                body = self.class_body(i)
                if body >= 0:
                    i = self.skip_group(body)
                    continue
            i += 1
        self.edits.append((self.t[close_i].start, " __cp_dump_now(); "))
        return close_i + 1

    def run(self):
        body = self.find_main()
        if body < 0:
            return None
        if self.at(body) == "{":
            if body not in self.match:
                return None
            self.walk_block(body)
        else:
            j = body + 1
            if self.at(j) != "{" or j not in self.match:
                return None
            j = self.walk_block(j)
            while self.at(j) == "catch" and self.at(j + 1) == "(":
                j = self.skip_group(j + 1)
                if self.at(j) != "{" or j not in self.match:
                    return None
                j = self.walk_block(j)
        return self.edits


def instrument(preprocessed, source):
    edits = Instrumenter(user_tokens(preprocessed, source)).run()
    if edits is None:
        return None
    parts, last = [], 0
    for pos, text in sorted(edits, key=lambda e: e[0]):
        parts.append(preprocessed[last:pos])
        parts.append(text)
        last = pos
    parts.append(preprocessed[last:])
    return HOOK_HEAD + "".join(parts)


# ---------------------------------------------------------------- gdb side


def gdb_main():
    import gdb

    source = os.path.realpath(os.environ["CP_VARS_SOURCE"])
    source_dir = os.path.dirname(source)
    input_file = os.environ.get("CP_VARS_INPUT", "")
    hooked = os.environ.get("CP_VARS_HOOKED") == "1"

    for setting in (
        "set debuginfod enabled off",
        "set pagination off",
        "set confirm off",
        "set width 0",
        "set height 0",
        "set print elements 1000",
        "set print repeats 10",
        "set print object on",
        "set logging file /dev/null",
        "set logging redirect on",
        "set logging enabled on",
    ):
        gdb.execute(setting)

    stops = []
    gdb.events.stop.connect(stops.append)

    def add_bp(spec):
        try:
            bp = gdb.Breakpoint(spec, internal=True)
            bp.silent = True
            return bp
        except (gdb.error, RuntimeError):
            return None

    def frame_name(frame):
        return (frame.name() or "").split("(")[0]

    def find_main():
        frame = gdb.newest_frame()
        while frame is not None:
            if frame_name(frame) == "main":
                return frame
            frame = frame.older()
        return None

    files = {}

    def sym_file(symtab):
        if symtab is None:
            return ""
        name = symtab.filename
        if name not in files:
            try:
                files[name] = os.path.realpath(symtab.fullname())
            except (gdb.error, RuntimeError):
                files[name] = ""
        return files[name]

    def is_var(sym):
        if sym.is_variable or sym.is_argument:
            return True
        return sym.is_constant and sym.line > 0 and sym.type.strip_typedefs().code != gdb.TYPE_CODE_ENUM

    def is_user_global(sym):
        if sym.line <= 0 or not is_var(sym):
            return False
        if sym.name.startswith(("std::", "__", "_GLOBAL")):
            return False
        path = sym_file(sym.symtab)
        if path == source:
            return True
        return path.startswith(source_dir + os.sep) and "<cp_vars_hook>" not in path and "/cp_vars_" not in path

    def fmt(sym, frame):
        try:
            value = sym.value(frame) if frame is not None else sym.value()
            if value.type.strip_typedefs().code in (gdb.TYPE_CODE_REF, gdb.TYPE_CODE_RVALUE_REF):
                value = value.referenced_value()
            text = value.format_string()
            return text if len(text) <= 20000 else text[:20000] + "..."
        except (gdb.error, gdb.MemoryError, RuntimeError) as err:
            return f"<unreadable: {err}>"

    def flush_output():
        try:
            if hooked:
                gdb.parse_and_eval(f"(void){FLUSH}()")
            else:
                gdb.parse_and_eval("((int (*)(void *))fflush)(0)")
        except gdb.error:
            pass

    def dump(reason):
        flush_output()
        main = find_main()
        lines = ["", f"--- variables ({reason}) ---", "[main]"]

        block = None
        if main is not None:
            main.select()
            sal = main.find_sal()
            cur_line = sal.line if sym_file(sal.symtab) == source else 0
            found = []
            block = main.block()
            while block is not None and not block.is_static and not block.is_global:
                for sym in block:
                    if not is_var(sym) or sym.name.startswith("__"):
                        continue
                    if cur_line and sym.line > cur_line and not sym.is_argument:
                        continue
                    found.append(sym)
                block = block.superblock
            found.sort(key=lambda s: (not s.is_argument, s.line, s.name))
            lines += [f"  {s.name} = {fmt(s, main)}" for s in found] or ["  (none)"]
        else:
            lines.append("  (main is not on the stack)")
            try:
                main_sym = gdb.lookup_global_symbol("main")
                block = gdb.block_for_pc(int(main_sym.value().address))
                while block is not None and not block.is_static and not block.is_global:
                    block = block.superblock
            except (gdb.error, AttributeError, RuntimeError):
                block = None

        found = {}
        while block is not None:
            for sym in block:
                if is_user_global(sym):
                    found.setdefault((sym_file(sym.symtab), sym.name), sym)
            block = block.superblock
        ordered = sorted(
            found.values(),
            key=lambda s: (sym_file(s.symtab) != source, sym_file(s.symtab), s.line, s.name),
        )
        lines.append("[global]")
        lines += [f"  {s.name} = {fmt(s, main)}" for s in ordered] or ["  (none)"]
        emit("\n".join(lines))

    breakpoints = []
    if hooked:
        breakpoints.append(add_bp(HOOK))
    for name in EXIT_FUNCS:
        breakpoints.append(add_bp(name))

    def alive():
        return gdb.selected_inferior().pid != 0

    redirect = " < " + shlex.quote(input_file) if input_file else ""
    if hooked:
        breakpoints = [bp for bp in breakpoints if bp is not None]
        gdb.execute("run" + redirect)
    else:
        gdb.execute("start" + redirect)
        if alive():
            main = find_main()
            if main is not None:
                func = main.block()
                while func is not None and func.function is None:
                    func = func.superblock
                if func is not None:
                    table = [
                        e for e in func.function.symtab.linetable() if func.start <= e.pc < func.end and e.line > 0
                    ]
                    lines = [e.line for e in table]
                    distinct = sorted(set(lines))
                    if len(distinct) > 2:
                        last = distinct[-2]
                        pc = min(e.pc for e in table if e.line == last)
                        breakpoints.append(add_bp(f"*{pc:#x}"))
            breakpoints = [bp for bp in breakpoints if bp is not None]
            stops.clear()
            gdb.execute("continue")
    dumped = False
    while alive():
        event = stops[-1] if stops else None
        if isinstance(event, gdb.SignalEvent):
            frame = gdb.newest_frame()
            where = frame_name(frame) or "?"
            while frame is not None:
                sal = frame.find_sal()
                if sym_file(sal.symtab) == source:
                    where = f"{frame_name(frame)} at line {sal.line}"
                    break
                frame = frame.older()
            reason = f"stopped by {event.stop_signal} in {where}"
            if dumped:
                emit(f"--- {reason} ---")
            else:
                dump(reason)
            gdb.execute("kill")
            return

        if dumped:
            gdb.execute("kill")
            return

        name = frame_name(gdb.newest_frame())
        if not hooked and name not in EXIT_FUNCS and name != "main":
            stops.clear()
            gdb.execute("continue")
            continue
        if name == HOOK:
            reason = "main returning"
        elif name in EXIT_FUNCS:
            reason = f"called {name}" if find_main() is not None else "after main"
        else:
            reason = "end of main"
        dump(reason)
        dumped = True
        for bp in breakpoints:
            bp.enabled = False
        stops.clear()
        gdb.execute("continue")

    try:
        emit(f"--- exit code {int(gdb.parse_and_eval('$_exitcode'))} ---")
    except (gdb.error, ValueError):
        emit("--- program exited ---")


# ---------------------------------------------------------------- runner


def runner_main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--flags", default="-x c++ -g -O0 -std=gnu++23")
    parser.add_argument("--input", default="")
    args = parser.parse_args()

    source = os.path.abspath(args.source)
    output = os.path.abspath(args.output)
    flags = shlex.split(args.flags)
    hooked = False

    with tempfile.TemporaryDirectory(prefix="cp_vars_") as tmp:
        pre = os.path.join(tmp, "pre.ii")
        result = subprocess.run(["g++", *flags, "-E", "-o", pre, source], capture_output=True)
        if result.returncode == 0:
            with open(pre, encoding="utf-8", errors="surrogateescape") as f:
                code = instrument(f.read(), source)
            if code is not None:
                inst = os.path.join(tmp, "inst.cpp")
                with open(inst, "w", encoding="utf-8", errors="surrogateescape") as f:
                    f.write(code)
                hook = os.path.join(tmp, "hook.cpp")
                with open(hook, "w") as f:
                    f.write(HOOK_IMPL)
                result = subprocess.run(
                    ["g++", *flags, "-o", output, inst, hook],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                if result.returncode == 0:
                    sys.stdout.buffer.write(result.stdout)
                    sys.stdout.flush()
                    hooked = True

    if not hooked:
        result = subprocess.run(["g++", *flags, "-o", output, source])
        if result.returncode != 0:
            return result.returncode
        print("--- could not hook main's exits; variable dump may be approximate ---", flush=True)

    env = dict(os.environ)
    env.update(
        CP_VARS_SOURCE=source,
        CP_VARS_HOOKED="1" if hooked else "0",
        CP_VARS_INPUT=os.path.abspath(args.input) if args.input else "",
        DEBUGINFOD_URLS="",
    )
    if args.input:
        print(f"--- using {os.path.basename(args.input)} ---", flush=True)
    else:
        print("--- interactive stdin ---", flush=True)
    os.execvpe("gdb", ["gdb", "-q", "-nx", "-batch", "-x", os.path.abspath(__file__), output], env)


try:
    import gdb as _gdb
except ImportError:
    _gdb = None

if _gdb is not None:
    try:
        gdb_main()
    except BaseException as err:
        emit(f"--- variable dump failed: {err} ---")
elif __name__ == "__main__":
    sys.exit(runner_main())
