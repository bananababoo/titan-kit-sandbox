#!/usr/bin/env python3
"""Deterministic Verilator + Yosys lint gate with offline SV analyzer, diff-size, and prototype TTL checks."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Sequence

if __package__:
    from . import common
else:
    _SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import common  # type: ignore[no-redef]

_SV_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_IMPORT_PKG_RE = re.compile(r"\bimport\s+([A-Za-z_][A-Za-z0-9_$]*)\s*::")
_PACKAGE_DECL_RE = re.compile(r"\bpackage\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
_MODULE_DECL_RE = re.compile(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
_ALWAYS_LATCH_RE = re.compile(r"\balways_latch\b")
_VERILATOR_LATCH_SIG_RE = re.compile(r"Latch inferred for signal\s+['\"`]?([A-Za-z0-9_$.\\]+)", re.IGNORECASE)
_YOSYS_LATCH_SIG_RE = re.compile(r"Latch inferred for signal\s+[`'\" ]*([A-Za-z0-9_$.\\]+)", re.IGNORECASE)

_WALK_EXCLUDED_DIRS = frozenset({
    ".git",
    ".titan",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".vite",
    "dist",
    "build",
})

_SV_KEYWORDS = frozenset({
    "alias", "always", "always_comb", "always_ff", "always_latch", "and", "assert",
    "assign", "assume", "automatic", "before", "begin", "bind", "bins", "binsof",
    "bit", "break", "buf", "bufif0", "bufif1", "byte", "case", "casex", "casez",
    "cell", "chandle", "clocking", "cmos", "config", "const", "constraint", "context",
    "continue", "cover", "covergroup", "coverpoint", "cross", "deassign", "default",
    "defparam", "design", "disable", "dist", "do", "edge", "else", "end", "endcase",
    "endclass", "endclocking", "endconfig", "endfunction", "endgenerate", "endgroup",
    "endinterface", "endmodule", "endpackage", "endprimitive", "endprogram",
    "endproperty", "endspecify", "endsequence", "endtable", "endtask", "enum", "event",
    "expect", "export", "extends", "extern", "final", "first_match", "for", "force",
    "foreach", "forever", "fork", "forkjoin", "function", "generate", "genvar",
    "highz0", "highz1", "if", "iff", "ifnone", "ignore_bins", "illegal_bins",
    "import", "incdir", "include", "initial", "inout", "input", "inside", "instance",
    "int", "integer", "interface", "intersect", "join", "join_any", "join_none",
    "large", "liblist", "library", "local", "localparam", "logic", "longint",
    "macromodule", "matches", "medium", "modport", "module", "nand", "negedge",
    "new", "nmos", "nor", "noshowcancelled", "not", "notif0", "notif1", "null",
    "or", "output", "package", "packed", "parameter", "pmos", "posedge", "primitive",
    "priority", "program", "property", "protected", "pull0", "pull1", "pulldown",
    "pullup", "pulsestyle_ondetect", "pulsestyle_onevent", "pure", "rand", "randc",
    "randcase", "randsequence", "rcmos", "real", "realtime", "ref", "reg", "release",
    "repeat", "return", "rnmos", "rpmos", "rtran", "rtranif0", "rtranif1", "scalared",
    "sequence", "shortint", "shortreal", "showcancelled", "signed", "small", "solve",
    "specify", "specparam", "static", "string", "strong0", "strong1", "struct",
    "super", "supply0", "supply1", "table", "tagged", "task", "this", "throughout",
    "time", "timeprecision", "timeunit", "tran", "tranif0", "tranif1", "tri", "tri0",
    "tri1", "triand", "trior", "trireg", "type", "typedef", "union", "unique",
    "unique0", "unsigned", "use", "uwire", "var", "vectored", "virtual", "void",
    "wait", "wait_order", "wand", "weak0", "weak1", "while", "wildcard", "wire",
    "with", "within", "wor", "xnor", "xor",
})

_DECL_TYPE_KEYWORDS = frozenset({
    "logic", "wire", "reg", "bit", "byte", "shortint", "int", "longint", "integer",
    "tri", "tri0", "tri1", "uwire", "wand", "wor", "supply0", "supply1", "var",
    "struct", "enum", "union", "time", "real", "shortreal", "realtime",
})

_PROC_LOCAL_DECL_STARTERS = _DECL_TYPE_KEYWORDS | frozenset({"automatic", "static", "const"})

_GATE_PRIMITIVES = frozenset({
    "and", "nand", "or", "nor", "xor", "xnor", "buf", "not", "bufif0", "bufif1", "notif0", "notif1",
})

_ASSIGN_OPS = frozenset({
    "=", "<=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "<<<=", ">>>=",
})

_LINE_DIRECTIVES = frozenset({
    "timescale", "default_nettype", "include", "define", "undef", "pragma", "line",
})

_COND_ARG_DIRECTIVES = frozenset({"ifdef", "ifndef", "elsif"})
_ZERO_ARG_DIRECTIVES = frozenset({"else", "endif", "resetall", "celldefine", "endcelldefine"})

_NUM_LITERAL_RE = re.compile(
    r"\d[\d_]*(?:\.[0-9_]+)?(?:[eE][+-]?[0-9_]+)?(?:\s*'[sS]?[bBoOdDhH][0-9a-fA-FxXzZ_?]+)?"
)
_BASED_QUOTE_RE = re.compile(r"'[sS]?[bBoOdDhH][0-9a-fA-FxXzZ_?]+")
_UNSIZED_QUOTE_RE = re.compile(r"'[01xXzZ](?![A-Za-z0-9_$])")
_IDENT_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_SYS_TOKEN_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_$]*")

_MULTI_CHAR_OPS = (
    "===", "!==", "<<<=", ">>>=", "<<=", ">>=", "<<<", ">>>",
    "::", "+:", "-:", "<=", ">=", "==", "!=", "&&", "||",
    "<<", ">>", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
    "**", "~&", "~|", "~^", "^~", "->", "@*",
)


@dataclass(frozen=True)
class DiffFileStats:
    old_path: str | None
    new_path: str | None
    is_deleted: bool
    added_lines: int
    removed_lines: int

    @property
    def effective_path(self) -> str:
        return self.new_path or self.old_path or ""

    @property
    def changed_lines(self) -> int:
        return self.added_lines + self.removed_lines


@dataclass(frozen=True)
class RepoHDLContext:
    include_dirs: list[Path]
    library_dirs: list[Path]
    packages_by_name: dict[str, Path]
    rtl_files: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class SVToken:
    kind: str
    value: str
    line: int


@dataclass(frozen=True)
class LHSTarget:
    base: str
    field: str | None
    bit_range: tuple[int, int] | None
    index_reads: frozenset[str]


@dataclass(frozen=True)
class DriverSpan:
    source_id: str
    field: str | None
    bit_range: tuple[int, int] | None


@dataclass
class ProcContext:
    local_vars: set[str] = field(default_factory=set)
    used_signals: set[str] = field(default_factory=set)
    assigned_targets: list[LHSTarget] = field(default_factory=list)


def strip_sv_comments(source: str) -> str:
    return _SV_COMMENT_RE.sub(" ", source)


def has_explicit_always_latch(source: str) -> bool:
    return bool(_ALWAYS_LATCH_RE.search(strip_sv_comments(source)))


def resolve_tool_binary(tool_spec: str) -> str | None:
    spec = tool_spec.strip()
    if not spec:
        return None
    if "/" in spec or os.sep in spec:
        candidate = Path(spec)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
        return None
    return shutil.which(spec)


def tokenize_sv(source: str) -> list[SVToken]:
    tokens: list[SVToken] = []
    n = len(source)
    i = 0
    line = 1

    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in " \t\r\f\v":
            i += 1
            continue

        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i + 2)
            if nl == -1:
                break
            i = nl
            continue

        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end_c = source.find("*/", i + 2)
            if end_c == -1:
                line += source.count("\n", i)
                break
            line += source.count("\n", i, end_c + 2)
            i = end_c + 2
            continue

        prev_val = tokens[-1].value if tokens else ""
        if (
            ch == "("
            and i + 1 < n
            and source[i + 1] == "*"
            and prev_val != "@"
            and source[i : i + 3] != "(*)"
        ):
            end_attr = source.find("*)", i + 2)
            if end_attr != -1:
                line += source.count("\n", i, end_attr + 2)
                i = end_attr + 2
                continue

        if ch == '"':
            j = i + 1
            while j < n:
                if source[j] == "\\":
                    if j + 1 < n and source[j + 1] == "\n":
                        line += 1
                    j += 2
                    continue
                if source[j] == "\n":
                    line += 1
                if source[j] == '"':
                    j += 1
                    break
                j += 1
            tokens.append(SVToken("STR", source[i:j], line))
            i = j
            continue

        if ch == "`":
            m_dir = _IDENT_TOKEN_RE.match(source, i + 1)
            if not m_dir:
                i += 1
                continue
            dir_name = m_dir.group(0)
            i = m_dir.end()
            if dir_name in _LINE_DIRECTIVES:
                while i < n:
                    nl = source.find("\n", i)
                    if nl == -1:
                        i = n
                        break
                    has_cont = nl > i and source[nl - 1] == "\\"
                    line += 1
                    i = nl + 1
                    if not has_cont:
                        break
                continue
            if dir_name in _COND_ARG_DIRECTIVES:
                while i < n and source[i] in " \t\r":
                    i += 1
                m_arg = _IDENT_TOKEN_RE.match(source, i)
                if m_arg:
                    i = m_arg.end()
                continue
            if dir_name in _ZERO_ARG_DIRECTIVES:
                continue
            tokens.append(SVToken("MACRO", dir_name, line))
            continue

        if ch == "\\":
            j = i + 1
            while j < n and source[j] not in " \t\r\n":
                j += 1
            tokens.append(SVToken("IDENT", source[i + 1 : j], line))
            i = j
            continue

        if ch == "$":
            m_sys = _SYS_TOKEN_RE.match(source, i)
            if m_sys:
                tokens.append(SVToken("SYS", m_sys.group(0), line))
                i = m_sys.end()
                continue

        if ch.isdigit():
            m_num = _NUM_LITERAL_RE.match(source, i)
            if m_num:
                raw_num = m_num.group(0)
                line += raw_num.count("\n")
                tokens.append(SVToken("NUM", raw_num, line))
                i = m_num.end()
                continue

        if ch == "'":
            m_based = _BASED_QUOTE_RE.match(source, i)
            if m_based:
                tokens.append(SVToken("NUM", m_based.group(0), line))
                i = m_based.end()
                continue
            m_unsized = _UNSIZED_QUOTE_RE.match(source, i)
            if m_unsized:
                tokens.append(SVToken("NUM", m_unsized.group(0), line))
                i = m_unsized.end()
                continue
            tokens.append(SVToken("OP", "'", line))
            i += 1
            continue

        m_id = _IDENT_TOKEN_RE.match(source, i)
        if m_id:
            tokens.append(SVToken("IDENT", m_id.group(0), line))
            i = m_id.end()
            continue

        matched_op: str | None = None
        for op in _MULTI_CHAR_OPS:
            if source.startswith(op, i):
                matched_op = op
                break
        if matched_op is not None:
            tokens.append(SVToken("OP", matched_op, line))
            i += len(matched_op)
        else:
            tokens.append(SVToken("OP", ch, line))
            i += 1

    return tokens


def _find_matching_delim(tokens: Sequence[SVToken], open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    for idx in range(open_idx, len(tokens)):
        val = tokens[idx].value
        if val == open_ch:
            depth += 1
        elif val == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return len(tokens) - 1


def _find_stmt_end(tokens: Sequence[SVToken], start_idx: int) -> int:
    depth = 0
    for idx in range(start_idx, len(tokens)):
        val = tokens[idx].value
        if val in ("(", "[", "{"):
            depth += 1
        elif val in (")", "]", "}"):
            depth = max(0, depth - 1)
        elif val == ";" and depth == 0:
            return idx
    return len(tokens) - 1


def _split_top_level(tokens: Sequence[SVToken], sep: str = ",") -> list[list[SVToken]]:
    parts: list[list[SVToken]] = []
    cur: list[SVToken] = []
    depth = 0
    for tok in tokens:
        val = tok.value
        if val in ("(", "[", "{"):
            depth += 1
            cur.append(tok)
        elif val in (")", "]", "}"):
            depth = max(0, depth - 1)
            cur.append(tok)
        elif val == sep and depth == 0:
            if cur:
                parts.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        parts.append(cur)
    return parts


def _find_top_level_op(tokens: Sequence[SVToken], ops: set[str] | frozenset[str]) -> int:
    depth = 0
    for idx, tok in enumerate(tokens):
        val = tok.value
        if val in ("(", "[", "{"):
            depth += 1
        elif val in (")", "]", "}"):
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "OP" and val in ops:
            return idx
    return -1


def _extract_expr_reads(
    expr_tokens: Sequence[SVToken],
    known_types: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    reads: set[str] = set()
    total = len(expr_tokens)
    for idx, tok in enumerate(expr_tokens):
        if tok.kind != "IDENT" or tok.value in _SV_KEYWORDS:
            continue
        if idx > 0 and expr_tokens[idx - 1].value in (".", "::"):
            continue
        if idx + 1 < total and expr_tokens[idx + 1].value == "::":
            continue
        if idx + 1 < total and expr_tokens[idx + 1].value == "(":
            continue
        if idx + 1 < total and expr_tokens[idx + 1].value == "'" and tok.value in known_types:
            continue
        reads.add(tok.value)
    return reads


def _parse_const_int(tokens: Sequence[SVToken]) -> int | None:
    if not tokens:
        return None
    if len(tokens) == 1 and tokens[0].kind == "NUM":
        raw = tokens[0].value.replace("_", "").strip()
        if "'" in raw:
            _, rhs = raw.split("'", 1)
            rhs = rhs.lstrip("sS")
            if not rhs:
                return None
            base_ch = rhs[0].lower()
            digits = rhs[1:]
            if any(c in digits.lower() for c in ("x", "z", "?")):
                return None
            base_map = {"d": 10, "h": 16, "b": 2, "o": 8}
            if base_ch in base_map and digits:
                try:
                    return int(digits, base_map[base_ch])
                except ValueError:
                    return None
            return None
        if raw.isdigit():
            return int(raw, 10)
    return None


def _extract_lhs_targets(
    lhs_tokens: Sequence[SVToken],
    known_types: set[str] | frozenset[str] = frozenset(),
) -> list[LHSTarget]:
    if not lhs_tokens:
        return []
    if lhs_tokens[0].value == "{" and lhs_tokens[-1].value == "}":
        targets: list[LHSTarget] = []
        for elem in _split_top_level(lhs_tokens[1:-1], ","):
            targets.extend(_extract_lhs_targets(elem, known_types))
        return targets

    base: str | None = None
    pos = 0
    total = len(lhs_tokens)
    while pos < total:
        tok = lhs_tokens[pos]
        if tok.kind == "IDENT" and tok.value not in _SV_KEYWORDS:
            if pos + 1 < total and lhs_tokens[pos + 1].value == "::":
                pos += 2
                continue
            base = tok.value
            pos += 1
            break
        pos += 1

    if base is None:
        return []

    member_field: str | None = None
    bit_range: tuple[int, int] | None = None
    saw_dynamic_slice = False
    index_reads: set[str] = set()

    while pos < total:
        tok = lhs_tokens[pos]
        if tok.value == "." and pos + 1 < total and lhs_tokens[pos + 1].kind == "IDENT":
            if member_field is None:
                member_field = lhs_tokens[pos + 1].value
            pos += 2
            continue
        if tok.value == "[":
            close_b = _find_matching_delim(lhs_tokens, pos, "[", "]")
            inside = lhs_tokens[pos + 1 : close_b]
            index_reads.update(_extract_expr_reads(inside, known_types))
            if not saw_dynamic_slice and member_field is None and bit_range is None:
                colon_idx = _find_top_level_op(inside, {":", "+:", "-:"})
                if colon_idx == -1:
                    c_idx = _parse_const_int(inside)
                    if c_idx is not None:
                        bit_range = (c_idx, c_idx)
                    else:
                        saw_dynamic_slice = True
                elif inside[colon_idx].value == ":":
                    hi_v = _parse_const_int(inside[:colon_idx])
                    lo_v = _parse_const_int(inside[colon_idx + 1 :])
                    if hi_v is not None and lo_v is not None:
                        bit_range = (min(hi_v, lo_v), max(hi_v, lo_v))
                    else:
                        saw_dynamic_slice = True
                else:
                    saw_dynamic_slice = True
            else:
                bit_range = None
                saw_dynamic_slice = True
            pos = close_b + 1
            continue
        pos += 1

    return [
        LHSTarget(
            base=base,
            field=member_field,
            bit_range=None if saw_dynamic_slice else bit_range,
            index_reads=frozenset(index_reads),
        )
    ]


def _extract_decl_name_and_reads(
    decl_tokens: Sequence[SVToken],
    known_types: set[str] | frozenset[str],
    constants_out: set[str] | None = None,
) -> tuple[str | None, bool, set[str]]:
    eq_idx = _find_top_level_op(decl_tokens, {"="})
    head = decl_tokens[:eq_idx] if eq_idx != -1 else decl_tokens
    rhs = decl_tokens[eq_idx + 1 :] if eq_idx != -1 else []

    reads: set[str] = set()
    if rhs:
        reads.update(_extract_expr_reads(rhs, known_types))

    candidate_idents: list[str] = []
    pos = 0
    has_enum = any(t.value == "enum" for t in head)
    while pos < len(head):
        tok = head[pos]
        if tok.value == "[":
            close_b = _find_matching_delim(head, pos, "[", "]")
            reads.update(_extract_expr_reads(head[pos + 1 : close_b], known_types))
            pos = close_b + 1
            continue
        if tok.value == "{":
            close_c = _find_matching_delim(head, pos, "{", "}")
            if has_enum and constants_out is not None:
                for item in _split_top_level(head[pos + 1 : close_c], ","):
                    if item and item[0].kind == "IDENT" and item[0].value not in _SV_KEYWORDS:
                        constants_out.add(item[0].value)
            pos = close_c + 1
            continue
        if tok.kind == "IDENT" and tok.value not in _SV_KEYWORDS:
            if pos + 1 < len(head) and head[pos + 1].value == "::":
                pos += 2
                continue
            candidate_idents.append(tok.value)
        pos += 1

    decl_name = candidate_idents[-1] if candidate_idents else None
    return decl_name, (eq_idx != -1), reads


def _collect_package_symbols(tokens: Sequence[SVToken]) -> tuple[set[str], set[str]]:
    constants: set[str] = set()
    types: set[str] = set()
    pos = 0
    n = len(tokens)
    while pos < n:
        val = tokens[pos].value
        if val == "package":
            end_pkg = pos + 1
            while end_pkg < n and tokens[end_pkg].value != "endpackage":
                end_pkg += 1
            sub = tokens[pos + 1 : end_pkg]
            j = 0
            while j < len(sub):
                sval = sub[j].value
                if sval in ("parameter", "localparam"):
                    semi = _find_stmt_end(sub, j)
                    for item in _split_top_level(sub[j + 1 : semi], ","):
                        name, _, _ = _extract_decl_name_and_reads(item, types, constants)
                        if name:
                            constants.add(name)
                    j = semi + 1
                    continue
                if sval == "typedef":
                    semi = _find_stmt_end(sub, j)
                    name, _, _ = _extract_decl_name_and_reads(sub[j + 1 : semi], types, constants)
                    if name:
                        types.add(name)
                    j = semi + 1
                    continue
                if sval in ("function", "task"):
                    end_kw = "endfunction" if sval == "function" else "endtask"
                    end_fn = j + 1
                    header_idents: list[str] = []
                    hit_sep = False
                    while end_fn < len(sub) and sub[end_fn].value != end_kw:
                        if sub[end_fn].value in ("(", ";"):
                            hit_sep = True
                        if not hit_sep and sub[end_fn].kind == "IDENT" and sub[end_fn].value not in _SV_KEYWORDS:
                            header_idents.append(sub[end_fn].value)
                        end_fn += 1
                    if header_idents:
                        constants.add(header_idents[-1])
                    j = end_fn + 1
                    continue
                j += 1
            pos = end_pkg + 1
            continue
        pos += 1
    return constants, types


def _extract_module_ports_map(tokens: Sequence[SVToken]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    pos = 0
    n = len(tokens)
    while pos < n:
        if tokens[pos].value in ("module", "macromodule") and pos + 1 < n and tokens[pos + 1].kind == "IDENT":
            mod_name = tokens[pos + 1].value
            end_mod = pos + 2
            while end_mod < n and tokens[end_mod].value != "endmodule":
                end_mod += 1
            ports: dict[str, str] = {}
            cur = pos + 2
            while cur < end_mod and tokens[cur].value not in ("#", "(", ";"):
                if tokens[cur].value == "import":
                    cur = _find_stmt_end(tokens, cur) + 1
                else:
                    cur += 1
            if cur < end_mod and tokens[cur].value == "#" and cur + 1 < end_mod and tokens[cur + 1].value == "(":
                cur = _find_matching_delim(tokens, cur + 1, "(", ")") + 1
            is_ansi = False
            if cur < end_mod and tokens[cur].value == "(":
                close_p = _find_matching_delim(tokens, cur, "(", ")")
                port_items = _split_top_level(tokens[cur + 1 : close_p], ",")
                if any(
                    t.value in ("input", "output", "inout", "ref")
                    for item in port_items
                    for t in item
                ):
                    is_ansi = True
                    sticky_dir = "input"
                    for item in port_items:
                        for t in item:
                            if t.value in ("input", "output", "inout"):
                                sticky_dir = t.value
                                break
                            if t.value == "ref":
                                sticky_dir = "inout"
                                break
                        pname, _, _ = _extract_decl_name_and_reads(item, frozenset())
                        if pname:
                            ports[pname] = sticky_dir
                cur = close_p + 1
            if cur < end_mod and tokens[cur].value == ";":
                cur += 1
            if not is_ansi:
                while cur < end_mod:
                    if tokens[cur].value in ("input", "output", "inout"):
                        pdir = tokens[cur].value
                        semi = _find_stmt_end(tokens, cur)
                        for item in _split_top_level(tokens[cur + 1 : semi], ","):
                            pname, _, _ = _extract_decl_name_and_reads(item, frozenset())
                            if pname:
                                ports[pname] = pdir
                        cur = semi + 1
                    else:
                        cur += 1
            result[mod_name] = ports
            pos = end_mod + 1
            continue
        pos += 1
    return result


def _parse_proc_stmt(
    tokens: Sequence[SVToken],
    pos: int,
    end_limit: int,
    ctx: ProcContext,
    known_types: set[str],
) -> tuple[set[str], set[str], int]:
    if pos >= end_limit:
        return set(), set(), pos

    while pos < end_limit and tokens[pos].value in ("unique", "unique0", "priority"):
        pos += 1
    if pos >= end_limit:
        return set(), set(), pos

    tok = tokens[pos]
    val = tok.value

    if val == ";":
        return set(), set(), pos + 1

    if val == "@":
        pos += 1
        if pos < end_limit and tokens[pos].value == "*":
            pos += 1
        elif pos < end_limit and tokens[pos].value == "(":
            close_p = _find_matching_delim(tokens, pos, "(", ")")
            ctx.used_signals.update(_extract_expr_reads(tokens[pos + 1 : close_p], known_types))
            pos = close_p + 1
        return _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)

    if val == "@*":
        return _parse_proc_stmt(tokens, pos + 1, end_limit, ctx, known_types)

    if val == "#":
        pos += 1
        if pos < end_limit and tokens[pos].value == "(":
            pos = _find_matching_delim(tokens, pos, "(", ")") + 1
        elif pos < end_limit:
            pos += 1
        return _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)

    if val == "begin":
        pos += 1
        if pos < end_limit and tokens[pos].value == ":":
            pos += 2
        may_acc: set[str] = set()
        must_acc: set[str] = set()
        while pos < end_limit and tokens[pos].value != "end":
            if tokens[pos].value in _PROC_LOCAL_DECL_STARTERS or (
                tokens[pos].kind == "IDENT"
                and tokens[pos].value in known_types
                and pos + 1 < end_limit
                and tokens[pos + 1].kind == "IDENT"
                and _find_top_level_op(tokens[pos : _find_stmt_end(tokens, pos)], _ASSIGN_OPS - {"="}) == -1
            ):
                semi = min(_find_stmt_end(tokens, pos), end_limit - 1)
                for item in _split_top_level(tokens[pos:semi], ","):
                    vname, _, rds = _extract_decl_name_and_reads(item, known_types)
                    ctx.used_signals.update(rds)
                    if vname:
                        ctx.local_vars.add(vname)
                pos = semi + 1
                continue
            s_may, s_must, next_pos = _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)
            may_acc |= s_may
            must_acc |= s_must
            pos = next_pos if next_pos > pos else pos + 1
        if pos < end_limit and tokens[pos].value == "end":
            pos += 1
            if pos < end_limit and tokens[pos].value == ":":
                pos += 2
        return may_acc, must_acc, pos

    if val == "if":
        pos += 1
        if pos < end_limit and tokens[pos].value == "(":
            close_c = _find_matching_delim(tokens, pos, "(", ")")
            ctx.used_signals.update(_extract_expr_reads(tokens[pos + 1 : close_c], known_types))
            pos = close_c + 1
        then_may, then_must, pos = _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)
        if pos < end_limit and tokens[pos].value == "else":
            else_may, else_must, pos = _parse_proc_stmt(tokens, pos + 1, end_limit, ctx, known_types)
            return then_may | else_may, then_must & else_must, pos
        return then_may, set(), pos

    if val in ("case", "casez", "casex"):
        pos += 1
        if pos < end_limit and tokens[pos].value == "(":
            close_s = _find_matching_delim(tokens, pos, "(", ")")
            ctx.used_signals.update(_extract_expr_reads(tokens[pos + 1 : close_s], known_types))
            pos = close_s + 1
        if pos < end_limit and tokens[pos].value == "inside":
            pos += 1
        item_mays: list[set[str]] = []
        item_musts: list[set[str]] = []
        has_default = False
        while pos < end_limit and tokens[pos].value != "endcase":
            if tokens[pos].value == "default" and (pos + 1 >= end_limit or tokens[pos + 1].value != ":"):
                has_default = True
                pos += 1
            else:
                depth = 0
                colon_pos = -1
                scan = pos
                while scan < end_limit and tokens[scan].value != "endcase":
                    sval = tokens[scan].value
                    if sval in ("(", "[", "{"):
                        depth += 1
                    elif sval in (")", "]", "}"):
                        depth = max(0, depth - 1)
                    elif sval == ":" and depth == 0:
                        colon_pos = scan
                        break
                    scan += 1
                if colon_pos == -1:
                    break
                label_tokens = tokens[pos:colon_pos]
                if any(t.value == "default" for t in label_tokens):
                    has_default = True
                ctx.used_signals.update(_extract_expr_reads(label_tokens, known_types))
                pos = colon_pos + 1
            c_may, c_must, next_pos = _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)
            item_mays.append(c_may)
            item_musts.append(c_must)
            pos = next_pos if next_pos > pos else pos + 1
        if pos < end_limit and tokens[pos].value == "endcase":
            pos += 1
        may_union: set[str] = set().union(*item_mays) if item_mays else set()
        if has_default and item_musts:
            must_inter = set(item_musts[0])
            for m_set in item_musts[1:]:
                must_inter &= m_set
        else:
            must_inter = set()
        return may_union, must_inter, pos

    if val == "for":
        pos += 1
        loop_iters: set[str] = set()
        if pos < end_limit and tokens[pos].value == "(":
            close_f = _find_matching_delim(tokens, pos, "(", ")")
            header_parts = _split_top_level(tokens[pos + 1 : close_f], ";")
            if header_parts:
                init_tokens = header_parts[0]
                if init_tokens and (
                    init_tokens[0].value in _PROC_LOCAL_DECL_STARTERS
                    or init_tokens[0].value in ("genvar",)
                    or init_tokens[0].value in known_types
                ):
                    for item in _split_top_level(init_tokens, ","):
                        vname, _, rds = _extract_decl_name_and_reads(item, known_types)
                        ctx.used_signals.update(rds)
                        if vname:
                            ctx.local_vars.add(vname)
                            loop_iters.add(vname)
                else:
                    eq_i = _find_top_level_op(init_tokens, _ASSIGN_OPS)
                    if eq_i != -1:
                        for t in _extract_lhs_targets(init_tokens[:eq_i], known_types):
                            loop_iters.add(t.base)
                        ctx.used_signals.update(_extract_expr_reads(init_tokens[eq_i + 1 :], known_types))
            for extra in header_parts[1:]:
                eq_s = _find_top_level_op(extra, _ASSIGN_OPS)
                if eq_s != -1:
                    ctx.used_signals.update(_extract_expr_reads(extra[:eq_s], known_types))
                    ctx.used_signals.update(_extract_expr_reads(extra[eq_s + 1 :], known_types))
                else:
                    ctx.used_signals.update(_extract_expr_reads(extra, known_types))
            pos = close_f + 1
        b_may, b_must, pos = _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)
        return b_may - loop_iters, b_must - loop_iters, pos

    if val in ("repeat", "while"):
        pos += 1
        if pos < end_limit and tokens[pos].value == "(":
            close_w = _find_matching_delim(tokens, pos, "(", ")")
            ctx.used_signals.update(_extract_expr_reads(tokens[pos + 1 : close_w], known_types))
            pos = close_w + 1
        b_may, _, pos = _parse_proc_stmt(tokens, pos, end_limit, ctx, known_types)
        return b_may, set(), pos

    semi = min(_find_stmt_end(tokens, pos), end_limit - 1)
    stmt_tokens = tokens[pos:semi]
    next_pos = semi + 1

    if not stmt_tokens:
        return set(), set(), next_pos

    if stmt_tokens[0].kind == "SYS" or stmt_tokens[0].value in ("assert", "assume", "cover", "return"):
        ctx.used_signals.update(_extract_expr_reads(stmt_tokens, known_types))
        return set(), set(), next_pos

    op_idx = _find_top_level_op(stmt_tokens, _ASSIGN_OPS)
    if op_idx != -1:
        op_val = stmt_tokens[op_idx].value
        lhs_toks = stmt_tokens[:op_idx]
        rhs_toks = stmt_tokens[op_idx + 1 :]
        ctx.used_signals.update(_extract_expr_reads(rhs_toks, known_types))
        if op_val not in ("=", "<="):
            ctx.used_signals.update(_extract_expr_reads(lhs_toks, known_types))
        targets = _extract_lhs_targets(lhs_toks, known_types)
        assigned_bases: set[str] = set()
        for tgt in targets:
            ctx.used_signals.update(tgt.index_reads)
            if tgt.base not in ctx.local_vars:
                ctx.assigned_targets.append(tgt)
            assigned_bases.add(tgt.base)
        return assigned_bases, set(assigned_bases), next_pos

    ctx.used_signals.update(_extract_expr_reads(stmt_tokens, known_types))
    return set(), set(), next_pos


def _spans_conflict(a: DriverSpan, b: DriverSpan) -> bool:
    if a.source_id == b.source_id:
        return False
    if a.field is not None and b.field is not None and a.field != b.field:
        return False
    if a.bit_range is not None and b.bit_range is not None:
        return max(a.bit_range[0], b.bit_range[0]) <= min(a.bit_range[1], b.bit_range[1])
    return True


def _check_structural_balance(tokens: Sequence[SVToken]) -> str | None:
    delim_stack: list[str] = []
    match_open = {")": "(", "]": "[", "}": "{"}
    block_stack: list[str] = []
    block_pairs = {
        "module": "endmodule",
        "macromodule": "endmodule",
        "package": "endpackage",
        "interface": "endinterface",
        "begin": "end",
        "case": "endcase",
        "casez": "endcase",
        "casex": "endcase",
        "generate": "endgenerate",
        "function": "endfunction",
        "task": "endtask",
    }
    close_to_expected = {v: v for v in block_pairs.values()}

    for tok in tokens:
        val = tok.value
        if tok.kind == "OP":
            if val in ("(", "[", "{"):
                delim_stack.append(val)
            elif val in match_open:
                if not delim_stack or delim_stack[-1] != match_open[val]:
                    return f"Unmatched delimiter '{val}' on line {tok.line}"
                delim_stack.pop()
        elif tok.kind == "IDENT":
            if val in block_pairs:
                block_stack.append(block_pairs[val])
            elif val in close_to_expected:
                if not block_stack or block_stack[-1] != val:
                    return f"Unexpected '{val}' on line {tok.line}"
                block_stack.pop()

    if delim_stack:
        return f"Unclosed delimiter '{delim_stack[-1]}'"
    if block_stack:
        return f"Missing closing '{block_stack[-1]}'"
    return None


def analyze_sv_file_builtin(
    target_path: Path,
    display_rel: str,
    raw_source: str,
    pkg_files: Sequence[Path],
    repo_module_ports: dict[str, dict[str, str]],
) -> list[str]:
    errors: list[str] = []
    tokens = tokenize_sv(raw_source)

    balance_err = _check_structural_balance(tokens)
    if balance_err is not None:
        return [f"ERROR [LINT]: {display_rel}: {balance_err}."]

    if target_path.suffix.lower() in (".svh", ".vh"):
        return []

    pkg_constants: set[str] = set()
    pkg_types: set[str] = set()
    for pfile in pkg_files:
        try:
            ptoks = tokenize_sv(pfile.read_text(encoding="utf-8", errors="replace"))
            c_set, t_set = _collect_package_symbols(ptoks)
            pkg_constants |= c_set
            pkg_types |= t_set
        except OSError:
            pass

    local_pkg_consts, local_pkg_types = _collect_package_symbols(tokens)
    pkg_constants |= local_pkg_consts
    pkg_types |= local_pkg_types

    modules: list[tuple[str, int, int]] = []
    has_non_module_unit = False
    pos = 0
    n = len(tokens)
    while pos < n:
        val = tokens[pos].value
        if val in ("module", "macromodule") and pos + 1 < n and tokens[pos + 1].kind == "IDENT":
            m_name = tokens[pos + 1].value
            end_m = pos + 2
            while end_m < n and tokens[end_m].value != "endmodule":
                end_m += 1
            modules.append((m_name, pos, end_m))
            pos = end_m + 1
            continue
        if val in ("package", "interface", "program", "primitive"):
            has_non_module_unit = True
        pos += 1

    if not modules and not has_non_module_unit:
        return [f"ERROR [LINT]: {display_rel}: No SystemVerilog module, package, or interface found."]

    if modules:
        stem = target_path.stem
        declared_names = [m[0] for m in modules]
        if stem not in declared_names:
            errors.append(
                f"ERROR [DECLFILENAME]: {display_rel}: Declared module '{declared_names[0]}' "
                f"does not match filename '{stem}'."
            )

    local_ports_map = _extract_module_ports_map(tokens)
    combined_ports_map = {**repo_module_ports, **local_ports_map}

    for mod_name, m_start, m_end in modules:
        constants: set[str] = set(pkg_constants)
        known_types: set[str] = set(pkg_types)
        has_wildcard_import = False
        input_ports: set[str] = set()
        output_ports: set[str] = set()
        inout_ports: set[str] = set()
        header_ports: set[str] = set()
        internal_signals: set[str] = set()
        used_signals: set[str] = set()
        unknown_inst_lvalues: set[str] = set()
        drivers: dict[str, list[DriverSpan]] = {}
        stmt_seq = 0

        def add_driver(sig: str, span: DriverSpan) -> None:
            drivers.setdefault(sig, []).append(span)

        cur = m_start + 2
        if cur < m_end and tokens[cur].value in ("automatic", "static"):
            cur += 1

        while cur < m_end and tokens[cur].value == "import":
            semi = _find_stmt_end(tokens, cur)
            imp_slice = tokens[cur + 1 : semi]
            if any(t.value == "*" for t in imp_slice):
                has_wildcard_import = True
            else:
                for idx_t, t in enumerate(imp_slice):
                    if t.value == "::" and idx_t + 1 < len(imp_slice) and imp_slice[idx_t + 1].kind == "IDENT":
                        constants.add(imp_slice[idx_t + 1].value)
            cur = semi + 1

        if cur < m_end and tokens[cur].value == "#" and cur + 1 < m_end and tokens[cur + 1].value == "(":
            close_param = _find_matching_delim(tokens, cur + 1, "(", ")")
            for p_item in _split_top_level(tokens[cur + 2 : close_param], ","):
                pname, _, prds = _extract_decl_name_and_reads(p_item, known_types, constants)
                used_signals.update(prds)
                if pname:
                    constants.add(pname)
            cur = close_param + 1

        is_ansi = False
        if cur < m_end and tokens[cur].value == "(":
            close_ports = _find_matching_delim(tokens, cur, "(", ")")
            p_items = _split_top_level(tokens[cur + 1 : close_ports], ",")
            if any(
                t.value in ("input", "output", "inout", "ref")
                for item in p_items
                for t in item
            ):
                is_ansi = True
                sticky_dir = "input"
                for item in p_items:
                    for t in item:
                        if t.value in ("input", "output", "inout"):
                            sticky_dir = t.value
                            break
                        if t.value == "ref":
                            sticky_dir = "inout"
                            break
                    pname, has_init, prds = _extract_decl_name_and_reads(item, known_types, constants)
                    used_signals.update(prds)
                    if pname:
                        if sticky_dir == "input":
                            input_ports.add(pname)
                            add_driver(pname, DriverSpan(f"port:{pname}", None, None))
                        elif sticky_dir == "inout":
                            inout_ports.add(pname)
                            add_driver(pname, DriverSpan(f"port:{pname}", None, None))
                        else:
                            output_ports.add(pname)
                            if has_init:
                                add_driver(pname, DriverSpan(f"port_init:{pname}", None, None))
            else:
                for item in p_items:
                    pname, _, _ = _extract_decl_name_and_reads(item, known_types)
                    if pname:
                        header_ports.add(pname)
            cur = close_ports + 1

        if cur < m_end and tokens[cur].value == ";":
            cur += 1

        def scan_module_body(b_pos: int, b_end: int, in_generate: bool = False) -> None:
            nonlocal stmt_seq
            while b_pos < b_end:
                tok = tokens[b_pos]
                val = tok.value

                if val == ";":
                    b_pos += 1
                    continue

                if val == "import":
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    imp_slice = tokens[b_pos + 1 : semi]
                    nonlocal has_wildcard_import
                    if any(t.value == "*" for t in imp_slice):
                        has_wildcard_import = True
                    else:
                        for idx_t, t in enumerate(imp_slice):
                            if t.value == "::" and idx_t + 1 < len(imp_slice) and imp_slice[idx_t + 1].kind == "IDENT":
                                constants.add(imp_slice[idx_t + 1].value)
                    b_pos = semi + 1
                    continue

                if val in ("parameter", "localparam", "specparam"):
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    for item in _split_top_level(tokens[b_pos + 1 : semi], ","):
                        pname, _, rds = _extract_decl_name_and_reads(item, known_types, constants)
                        used_signals.update(rds)
                        if pname:
                            constants.add(pname)
                    b_pos = semi + 1
                    continue

                if val == "genvar":
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    for t in tokens[b_pos + 1 : semi]:
                        if t.kind == "IDENT" and t.value not in _SV_KEYWORDS:
                            constants.add(t.value)
                    b_pos = semi + 1
                    continue

                if val == "typedef":
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    tname, _, rds = _extract_decl_name_and_reads(tokens[b_pos + 1 : semi], known_types, constants)
                    used_signals.update(rds)
                    if tname:
                        known_types.add(tname)
                    b_pos = semi + 1
                    continue

                if val in ("function", "task"):
                    end_kw = "endfunction" if val == "function" else "endtask"
                    end_fn = b_pos + 1
                    fn_idents: list[str] = []
                    hit_sep = False
                    while end_fn < b_end and tokens[end_fn].value != end_kw:
                        if tokens[end_fn].value in ("(", ";"):
                            hit_sep = True
                        if not hit_sep and tokens[end_fn].kind == "IDENT" and tokens[end_fn].value not in _SV_KEYWORDS:
                            fn_idents.append(tokens[end_fn].value)
                        end_fn += 1
                    if fn_idents:
                        constants.add(fn_idents[-1])
                    b_pos = end_fn + 1
                    continue

                if not is_ansi and val in ("input", "output", "inout"):
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    stmt_seq += 1
                    for item in _split_top_level(tokens[b_pos + 1 : semi], ","):
                        pname, has_init, rds = _extract_decl_name_and_reads(item, known_types, constants)
                        used_signals.update(rds)
                        if pname:
                            if val == "input":
                                input_ports.add(pname)
                                add_driver(pname, DriverSpan(f"port:{pname}", None, None))
                            elif val == "inout":
                                inout_ports.add(pname)
                                add_driver(pname, DriverSpan(f"port:{pname}", None, None))
                            else:
                                output_ports.add(pname)
                                if has_init:
                                    add_driver(pname, DriverSpan(f"decl:{stmt_seq}", None, None))
                    b_pos = semi + 1
                    continue

                if val == "assign":
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    assign_body = tokens[b_pos + 1 : semi]
                    if assign_body and assign_body[0].value == "#":
                        if len(assign_body) > 1 and assign_body[1].value == "(":
                            c_del = _find_matching_delim(assign_body, 1, "(", ")")
                            assign_body = assign_body[c_del + 1 :]
                        else:
                            assign_body = assign_body[2:]
                    for net_item in _split_top_level(assign_body, ","):
                        eq_i = _find_top_level_op(net_item, {"="})
                        if eq_i == -1:
                            continue
                        stmt_seq += 1
                        lhs_t = net_item[:eq_i]
                        rhs_t = net_item[eq_i + 1 :]
                        used_signals.update(_extract_expr_reads(rhs_t, known_types))
                        for tgt in _extract_lhs_targets(lhs_t, known_types):
                            used_signals.update(tgt.index_reads)
                            bit_r = None if in_generate else tgt.bit_range
                            add_driver(tgt.base, DriverSpan(f"assign:{stmt_seq}", tgt.field, bit_r))
                    b_pos = semi + 1
                    continue

                if val in ("always_comb", "always_ff", "always_latch", "always", "initial"):
                    stmt_seq += 1
                    block_id = f"{val}:{stmt_seq}"
                    p_cur = b_pos + 1
                    is_comb = False
                    if val == "always_comb":
                        is_comb = True
                    elif val == "always":
                        if p_cur < b_end and tokens[p_cur].value == "@*":
                            is_comb = True
                            p_cur += 1
                        elif p_cur < b_end and tokens[p_cur].value == "@":
                            p_cur += 1
                            if p_cur < b_end and tokens[p_cur].value == "*":
                                is_comb = True
                                p_cur += 1
                            elif p_cur < b_end and tokens[p_cur].value == "(":
                                close_sens = _find_matching_delim(tokens, p_cur, "(", ")")
                                sens_slice = tokens[p_cur + 1 : close_sens]
                                if len(sens_slice) == 1 and sens_slice[0].value == "*":
                                    is_comb = True
                                elif any(t.value in ("posedge", "negedge", "edge") for t in sens_slice):
                                    is_comb = False
                                    used_signals.update(_extract_expr_reads(sens_slice, known_types))
                                else:
                                    is_comb = True
                                    used_signals.update(_extract_expr_reads(sens_slice, known_types))
                                p_cur = close_sens + 1
                    elif val in ("always_ff", "always_latch"):
                        if p_cur < b_end and tokens[p_cur].value == "@*":
                            p_cur += 1
                        elif p_cur < b_end and tokens[p_cur].value == "@":
                            p_cur += 1
                            if p_cur < b_end and tokens[p_cur].value == "*":
                                p_cur += 1
                            elif p_cur < b_end and tokens[p_cur].value == "(":
                                close_sens = _find_matching_delim(tokens, p_cur, "(", ")")
                                used_signals.update(
                                    _extract_expr_reads(tokens[p_cur + 1 : close_sens], known_types)
                                )
                                p_cur = close_sens + 1

                    p_ctx = ProcContext()
                    may_s, must_s, next_p = _parse_proc_stmt(tokens, p_cur, b_end, p_ctx, known_types)
                    used_signals.update(p_ctx.used_signals - p_ctx.local_vars)

                    if val != "initial":
                        for tgt in p_ctx.assigned_targets:
                            bit_r = None if in_generate else tgt.bit_range
                            add_driver(tgt.base, DriverSpan(block_id, tgt.field, bit_r))

                    if is_comb:
                        latched = sorted((may_s - must_s) - p_ctx.local_vars)
                        for l_sig in latched:
                            errors.append(
                                f"ERROR [LATCH]: {display_rel}: Inferred latch on signal '{l_sig}' "
                                "in combinational block. Assign all outputs across every combinational "
                                "branch or use always_ff."
                            )

                    b_pos = next_p if next_p > b_pos else b_pos + 1
                    continue

                if val == "generate":
                    end_g = b_pos + 1
                    depth_g = 1
                    while end_g < b_end:
                        if tokens[end_g].value == "generate":
                            depth_g += 1
                        elif tokens[end_g].value == "endgenerate":
                            depth_g -= 1
                            if depth_g == 0:
                                break
                        end_g += 1
                    scan_module_body(b_pos + 1, end_g, in_generate=True)
                    b_pos = end_g + 1
                    continue

                if val == "begin":
                    end_blk = b_pos + 1
                    depth_blk = 1
                    while end_blk < b_end:
                        if tokens[end_blk].value == "begin":
                            depth_blk += 1
                        elif tokens[end_blk].value == "end":
                            depth_blk -= 1
                            if depth_blk == 0:
                                break
                        end_blk += 1
                    inner_start = b_pos + 1
                    if inner_start < end_blk and tokens[inner_start].value == ":":
                        inner_start += 2
                    scan_module_body(inner_start, end_blk, in_generate=True)
                    b_pos = end_blk + 1
                    if b_pos < b_end and tokens[b_pos].value == ":":
                        b_pos += 2
                    continue

                if val == "for":
                    g_cur = b_pos + 1
                    if g_cur < b_end and tokens[g_cur].value == "(":
                        close_gf = _find_matching_delim(tokens, g_cur, "(", ")")
                        gf_parts = _split_top_level(tokens[g_cur + 1 : close_gf], ";")
                        if gf_parts:
                            init_g = gf_parts[0]
                            if init_g and init_g[0].value in ("genvar", "int", "integer"):
                                vname, _, rds = _extract_decl_name_and_reads(init_g, known_types)
                                used_signals.update(rds)
                                if vname:
                                    constants.add(vname)
                            else:
                                eq_g = _find_top_level_op(init_g, {"="})
                                if eq_g != -1:
                                    for t in _extract_lhs_targets(init_g[:eq_g], known_types):
                                        constants.add(t.base)
                                    used_signals.update(_extract_expr_reads(init_g[eq_g + 1 :], known_types))
                        for extra_g in gf_parts[1:]:
                            used_signals.update(_extract_expr_reads(extra_g, known_types))
                        g_cur = close_gf + 1
                    b_pos = g_cur
                    continue

                if val in ("if", "else"):
                    g_cur = b_pos + 1
                    if val == "if" and g_cur < b_end and tokens[g_cur].value == "(":
                        close_gi = _find_matching_delim(tokens, g_cur, "(", ")")
                        used_signals.update(_extract_expr_reads(tokens[g_cur + 1 : close_gi], known_types))
                        g_cur = close_gi + 1
                    b_pos = g_cur
                    continue

                if val in _DECL_TYPE_KEYWORDS:
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    stmt_seq += 1
                    for item in _split_top_level(tokens[b_pos:semi], ","):
                        vname, has_init, rds = _extract_decl_name_and_reads(item, known_types, constants)
                        used_signals.update(rds)
                        if vname:
                            internal_signals.add(vname)
                            if has_init:
                                add_driver(vname, DriverSpan(f"decl:{stmt_seq}", None, None))
                    b_pos = semi + 1
                    continue

                if val in _GATE_PRIMITIVES:
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    stmt_toks = tokens[b_pos + 1 : semi]
                    p_open = _find_top_level_op(stmt_toks, {"("})
                    if p_open != -1:
                        p_close = _find_matching_delim(stmt_toks, p_open, "(", ")")
                        args_list = _split_top_level(stmt_toks[p_open + 1 : p_close], ",")
                        if args_list:
                            stmt_seq += 1
                            for tgt in _extract_lhs_targets(args_list[0], known_types):
                                used_signals.update(tgt.index_reads)
                                bit_r = None if in_generate else tgt.bit_range
                                add_driver(tgt.base, DriverSpan(f"gate:{stmt_seq}", tgt.field, bit_r))
                            for in_arg in args_list[1:]:
                                used_signals.update(_extract_expr_reads(in_arg, known_types))
                    b_pos = semi + 1
                    continue

                if tok.kind == "IDENT" and val not in _SV_KEYWORDS:
                    semi = min(_find_stmt_end(tokens, b_pos), b_end - 1)
                    stmt_toks = tokens[b_pos:semi]
                    eq_pos = _find_top_level_op(stmt_toks, {"="})
                    paren_pos = _find_top_level_op(stmt_toks, {"("})

                    if paren_pos != -1 and (eq_pos == -1 or paren_pos < eq_pos):
                        mod_type = val
                        scan_i = 1
                        if (
                            scan_i + 1 < len(stmt_toks)
                            and stmt_toks[scan_i].value == "#"
                            and stmt_toks[scan_i + 1].value == "("
                        ):
                            close_mp = _find_matching_delim(stmt_toks, scan_i + 1, "(", ")")
                            for mp_item in _split_top_level(stmt_toks[scan_i + 2 : close_mp], ","):
                                if mp_item and mp_item[0].value == "." and len(mp_item) >= 4:
                                    sub_p = _find_top_level_op(mp_item, {"("})
                                    if sub_p != -1:
                                        sub_c = _find_matching_delim(mp_item, sub_p, "(", ")")
                                        used_signals.update(
                                            _extract_expr_reads(mp_item[sub_p + 1 : sub_c], known_types)
                                        )
                                else:
                                    used_signals.update(_extract_expr_reads(mp_item, known_types))
                            scan_i = close_mp + 1

                        inst_open = _find_top_level_op(stmt_toks[scan_i:], {"("})
                        if inst_open != -1:
                            abs_open = scan_i + inst_open
                            abs_close = _find_matching_delim(stmt_toks, abs_open, "(", ")")
                            conn_items = _split_top_level(stmt_toks[abs_open + 1 : abs_close], ",")
                            known_ports = combined_ports_map.get(mod_type)
                            stmt_seq += 1
                            inst_id = f"inst:{stmt_seq}"

                            for conn in conn_items:
                                if not conn:
                                    continue
                                if conn[0].value == "." and len(conn) >= 2 and conn[1].kind == "IDENT":
                                    port_name = conn[1].value
                                    if len(conn) == 2:
                                        conn_expr = [conn[1]]
                                    else:
                                        c_open = _find_top_level_op(conn, {"("})
                                        if c_open == -1:
                                            continue
                                        c_close = _find_matching_delim(conn, c_open, "(", ")")
                                        conn_expr = conn[c_open + 1 : c_close]
                                    if not conn_expr:
                                        continue
                                    pdir = known_ports.get(port_name) if known_ports is not None else None
                                    if pdir in ("output", "inout"):
                                        for tgt in _extract_lhs_targets(conn_expr, known_types):
                                            used_signals.update(tgt.index_reads)
                                            bit_r = None if in_generate else tgt.bit_range
                                            add_driver(
                                                tgt.base,
                                                DriverSpan(f"{inst_id}:{port_name}", tgt.field, bit_r),
                                            )
                                    elif pdir == "input":
                                        used_signals.update(_extract_expr_reads(conn_expr, known_types))
                                    else:
                                        lvals = _extract_lhs_targets(conn_expr, known_types)
                                        is_simple_lval = (
                                            len(lvals) == 1
                                            and conn_expr[0].kind == "IDENT"
                                            and _find_top_level_op(
                                                conn_expr,
                                                {"+", "-", "*", "/", "&", "|", "^", "&&", "||", "==", "!=", "?"},
                                            )
                                            == -1
                                        )
                                        if is_simple_lval:
                                            unknown_inst_lvalues.add(lvals[0].base)
                                            used_signals.update(lvals[0].index_reads)
                                        else:
                                            used_signals.update(_extract_expr_reads(conn_expr, known_types))
                                else:
                                    used_signals.update(_extract_expr_reads(conn, known_types))
                                    if known_ports is None and len(conn) == 1 and conn[0].kind == "IDENT":
                                        unknown_inst_lvalues.add(conn[0].value)
                    else:
                        stmt_seq += 1
                        for item in _split_top_level(stmt_toks, ","):
                            vname, has_init, rds = _extract_decl_name_and_reads(item, known_types, constants)
                            used_signals.update(rds)
                            if vname:
                                internal_signals.add(vname)
                                if has_init:
                                    add_driver(vname, DriverSpan(f"decl:{stmt_seq}", None, None))

                    b_pos = semi + 1
                    continue

                b_pos += 1

        scan_module_body(cur, m_end, in_generate=False)

        for sig in sorted(drivers.keys()):
            spans = drivers[sig]
            has_conflict = False
            for i_s in range(len(spans)):
                for j_s in range(i_s + 1, len(spans)):
                    if _spans_conflict(spans[i_s], spans[j_s]):
                        has_conflict = True
                        break
                if has_conflict:
                    break
            if has_conflict:
                errors.append(
                    f"ERROR [MULTIDRIVEN]: {display_rel}: Multiple conflicting drivers on signal '{sig}'."
                )

        reported_undriven: set[str] = set()
        for out_sig in sorted(output_ports):
            if out_sig not in drivers and out_sig not in unknown_inst_lvalues:
                reported_undriven.add(out_sig)
                errors.append(
                    f"ERROR [UNDRIVEN]: {display_rel}: Output port '{out_sig}' has no driver."
                )

        for u_sig in sorted(used_signals):
            if u_sig in reported_undriven or u_sig in constants or u_sig in known_types:
                continue
            if u_sig in internal_signals or u_sig in header_ports:
                if u_sig not in drivers and u_sig not in unknown_inst_lvalues:
                    reported_undriven.add(u_sig)
                    errors.append(
                        f"ERROR [UNDRIVEN]: {display_rel}: Signal '{u_sig}' is used in an expression "
                        "but has no driver."
                    )
            elif (
                u_sig not in input_ports
                and u_sig not in inout_ports
                and u_sig not in output_ports
                and not has_wildcard_import
                and u_sig not in drivers
                and u_sig not in unknown_inst_lvalues
            ):
                reported_undriven.add(u_sig)
                errors.append(
                    f"ERROR [UNDRIVEN]: {display_rel}: Net '{u_sig}' is used in an expression "
                    "without a driver."
                )

    return errors


def _clean_diff_header_path(raw: str) -> str | None:
    token = raw.split("\t", 1)[0].strip()
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        token = token[1:-1]
    if token == "/dev/null" or not token:
        return None
    if token.startswith("a/") or token.startswith("b/"):
        token = token[2:]
    return common.normalize_rel_posix_path(token)


def parse_unified_diff(diff_text: str) -> list[DiffFileStats]:
    entries: list[DiffFileStats] = []
    old_path: str | None = None
    new_path: str | None = None
    is_deleted = False
    added = 0
    removed = 0
    in_file = False
    in_hunk = False

    def flush_current() -> None:
        nonlocal old_path, new_path, is_deleted, added, removed, in_file, in_hunk
        if in_file and (old_path is not None or new_path is not None):
            entries.append(
                DiffFileStats(
                    old_path=old_path,
                    new_path=new_path,
                    is_deleted=is_deleted,
                    added_lines=added,
                    removed_lines=removed,
                )
            )
        old_path = None
        new_path = None
        is_deleted = False
        added = 0
        removed = 0
        in_file = False
        in_hunk = False

    lines = diff_text.splitlines()
    total = len(lines)
    for idx, line in enumerate(lines):
        if line.startswith("diff --git "):
            flush_current()
            in_file = True
            parts = line.split()
            if len(parts) >= 4:
                old_path = _clean_diff_header_path(parts[2])
                new_path = _clean_diff_header_path(parts[3])
            continue

        if (
            not in_hunk
            and line.startswith("--- ")
            and idx + 1 < total
            and lines[idx + 1].startswith("+++ ")
        ):
            if not in_file or (old_path is not None and (added > 0 or removed > 0)):
                flush_current()
                in_file = True
            parsed_old = _clean_diff_header_path(line[4:])
            if parsed_old is not None:
                old_path = parsed_old
            continue

        if not in_hunk and line.startswith("+++ "):
            in_file = True
            raw_target = line[4:].split("\t", 1)[0].strip()
            if raw_target == "/dev/null":
                is_deleted = True
                new_path = None
            else:
                new_path = _clean_diff_header_path(line[4:])
            continue

        if not in_hunk and line.startswith("deleted file mode"):
            is_deleted = True
            continue

        if line.startswith("@@ "):
            in_file = True
            in_hunk = True
            continue

        if in_hunk:
            if (
                line.startswith("--- ")
                and idx + 1 < total
                and lines[idx + 1].startswith("+++ ")
            ):
                flush_current()
                in_file = True
                old_path = _clean_diff_header_path(line[4:])
                continue
            if line.startswith("\\ No newline at end of file"):
                continue
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1

    flush_current()
    return entries


def discover_repo_hdl_context(repo_root: Path, rtl_globs: Sequence[str]) -> RepoHDLContext:
    include_dirs: list[Path] = []
    library_dirs: list[Path] = []
    packages_by_name: dict[str, Path] = {}
    rtl_files: list[Path] = []
    seen_inc: set[Path] = set()
    seen_lib: set[Path] = set()

    if not repo_root.is_dir():
        return RepoHDLContext(include_dirs=[], library_dirs=[], packages_by_name={}, rtl_files=[])

    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _WALK_EXCLUDED_DIRS)
        root_path = Path(root).resolve()
        for fname in sorted(files):
            fpath = root_path / fname
            try:
                rel = fpath.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if fname.endswith((".svh", ".vh")):
                if root_path not in seen_inc:
                    seen_inc.add(root_path)
                    include_dirs.append(root_path)
            if common.matches_globs(rel, rtl_globs):
                rtl_files.append(fpath)
                if root_path not in seen_lib:
                    seen_lib.add(root_path)
                    library_dirs.append(root_path)
                if fname.endswith("_pkg.sv") or "pkg" in fname.lower():
                    try:
                        stripped = strip_sv_comments(fpath.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        continue
                    for pkg_match in _PACKAGE_DECL_RE.finditer(stripped):
                        packages_by_name.setdefault(pkg_match.group(1), fpath)

    return RepoHDLContext(
        include_dirs=include_dirs,
        library_dirs=library_dirs,
        packages_by_name=packages_by_name,
        rtl_files=rtl_files,
    )


def build_repo_module_ports_index(rtl_files: Sequence[Path]) -> dict[str, dict[str, str]]:
    ports_index: dict[str, dict[str, str]] = {}
    for fpath in rtl_files:
        try:
            toks = tokenize_sv(fpath.read_text(encoding="utf-8", errors="replace"))
            ports_index.update(_extract_module_ports_map(toks))
        except OSError:
            continue
    return ports_index


def resolve_imported_packages(
    target_path: Path,
    source_stripped: str,
    packages_by_name: dict[str, Path],
) -> list[Path]:
    resolved: list[Path] = []
    seen: set[Path] = {target_path.resolve()}

    def visit_imports(text_stripped: str) -> None:
        for match in _IMPORT_PKG_RE.finditer(text_stripped):
            pkg_name = match.group(1)
            pkg_file = packages_by_name.get(pkg_name)
            if pkg_file is None:
                continue
            pkg_resolved = pkg_file.resolve()
            if pkg_resolved in seen:
                continue
            seen.add(pkg_resolved)
            try:
                nested_text = strip_sv_comments(pkg_resolved.read_text(encoding="utf-8", errors="replace"))
                visit_imports(nested_text)
            except OSError:
                pass
            resolved.append(pkg_resolved)

    visit_imports(source_stripped)
    return resolved


def build_verilator_command(
    verilator_bin: str,
    target_file: Path,
    inc_dirs: Sequence[Path],
    lib_dirs: Sequence[Path],
    pkg_files: Sequence[Path],
) -> list[str]:
    cmd = [verilator_bin, "--lint-only", "-Wall"]
    for inc in inc_dirs:
        cmd.append(f"-I{inc}")
    for lib in lib_dirs:
        cmd.extend(["-y", str(lib)])
    for pkg in pkg_files:
        cmd.append(str(pkg))
    cmd.append(str(target_file))
    return cmd


def build_yosys_command(
    yosys_bin: str,
    target_file: Path,
    inc_dirs: Sequence[Path],
    pkg_files: Sequence[Path],
    *,
    explicit_always_latch: bool = False,
) -> list[str]:
    inc_tokens = [shlex.quote(f"-I{inc}") for inc in inc_dirs]
    file_tokens = [shlex.quote(str(p)) for p in (*pkg_files, target_file)]
    read_args = " ".join([*inc_tokens, *file_tokens])
    yosys_script = (
        f"read_verilog -sv {read_args}; "
        "proc; "
        "check -assert; "
        + ("" if explicit_always_latch else "select -assert-none t:$dlatch*;")
    )
    return [yosys_bin, "-Q", "-T", "-p", yosys_script]


def _extract_latch_signal(verilator_output: str, yosys_output: str) -> str | None:
    v_match = _VERILATOR_LATCH_SIG_RE.search(verilator_output)
    if v_match:
        sig = v_match.group(1).split("\\")[-1].strip("`'\"")
        if sig:
            return sig
    y_match = _YOSYS_LATCH_SIG_RE.search(yosys_output)
    if y_match:
        sig = y_match.group(1).split("\\")[-1].strip("`'\"")
        if sig:
            return sig
    return None


def _resolve_git_branch(explicit_branch: str | None, repo_root: Path, offline_dry_run: bool) -> str:
    for candidate in (
        explicit_branch,
        os.environ.get("GITHUB_HEAD_REF"),
        os.environ.get("GITHUB_REF_NAME"),
    ):
        if candidate and candidate.strip():
            cleaned = candidate.strip()
            return cleaned[11:] if cleaned.startswith("refs/heads/") else cleaned

    if offline_dry_run:
        return ""

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _resolve_branch_created_at(
    explicit_iso: str | None,
    base_ref: str | None,
    repo_root: Path,
    offline_dry_run: bool,
) -> datetime | None:
    if explicit_iso is not None and explicit_iso.strip():
        return common.parse_iso_datetime(explicit_iso)

    if offline_dry_run:
        return None

    rev_spec = f"{base_ref}...HEAD" if base_ref else "HEAD"
    cmd = ["git", "log", "--reverse", "--format=%cI", rev_spec]
    if not base_ref:
        cmd.extend(["-n", "1"])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            first_line = proc.stdout.strip().splitlines()[0].strip()
            return common.parse_iso_datetime(first_line)
    except (OSError, ValueError):
        return None
    return None


def _collect_git_diff_text(base_ref: str, repo_root: Path) -> str:
    cleaned_base = base_ref.strip()
    candidates: tuple[str, ...] = (
        ("HEAD",) if cleaned_base == "HEAD" else (f"{cleaned_base}...HEAD", cleaned_base)
    )
    for range_expr in candidates:
        try:
            proc = subprocess.run(
                ["git", "diff", "--unified=0", "--no-renames", range_expr],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if proc.returncode == 0:
                return proc.stdout
        except OSError as exc:
            raise RuntimeError(f"Failed to invoke git diff: {exc}") from exc
    raise RuntimeError(f"Could not compute git diff against base ref '{base_ref}'")


def lint_single_file(
    target_path: Path,
    display_rel: str,
    hdl_ctx: RepoHDLContext,
    verilator_bin: str | None,
    yosys_bin: str | None,
    repo_module_ports: dict[str, dict[str, str]],
) -> bool:
    try:
        raw_source = target_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"ERROR [READ]: {display_rel}: {exc}")
        return False

    stripped = strip_sv_comments(raw_source)
    has_module = bool(_MODULE_DECL_RE.search(stripped))
    has_package = bool(_PACKAGE_DECL_RE.search(stripped))
    explicit_latch = _ALWAYS_LATCH_RE.search(stripped) is not None

    inc_dirs = list(hdl_ctx.include_dirs)
    parent_resolved = target_path.resolve().parent
    if parent_resolved not in inc_dirs:
        inc_dirs.insert(0, parent_resolved)

    lib_dirs = list(hdl_ctx.library_dirs)
    if parent_resolved not in lib_dirs:
        lib_dirs.insert(0, parent_resolved)

    pkg_files = resolve_imported_packages(target_path, stripped, hdl_ctx.packages_by_name)

    verilator_failed = False
    verilator_out = ""
    if verilator_bin is not None and (has_module or not has_package):
        v_cmd = build_verilator_command(verilator_bin, target_path, inc_dirs, lib_dirs, pkg_files)
        v_proc = subprocess.run(v_cmd, capture_output=True, text=True, check=False)
        verilator_out = "\n".join(part for part in (v_proc.stdout, v_proc.stderr) if part).strip()
        if v_proc.returncode != 0 or "%Error" in verilator_out or "%Warning-" in verilator_out:
            verilator_failed = True

    yosys_failed = False
    yosys_out = ""
    if yosys_bin is not None:
        y_cmd = build_yosys_command(
            yosys_bin,
            target_path,
            inc_dirs,
            pkg_files,
            explicit_always_latch=explicit_latch,
        )
        y_proc = subprocess.run(y_cmd, capture_output=True, text=True, check=False)
        yosys_out = "\n".join(part for part in (y_proc.stdout, y_proc.stderr) if part).strip()
        yosys_failed = y_proc.returncode != 0

    eda_failed = verilator_failed or yosys_failed
    if eda_failed:
        combined = f"{verilator_out}\n{yosys_out}"
        latch_detected = (
            "%Warning-LATCH" in verilator_out
            or "%Error-LATCH" in verilator_out
            or "Latch inferred for signal" in yosys_out
            or (not explicit_latch and "Assertion failed: selection is not empty" in yosys_out)
            or bool(re.search(r"\blatch\b", combined, re.IGNORECASE))
        )

        if latch_detected:
            sig = _extract_latch_signal(verilator_out, yosys_out)
            sig_detail = f" on signal '{sig}'" if sig else ""
            print(
                f"ERROR [LATCH]: {display_rel}: Inferred latch{sig_detail}. "
                "Assign all outputs across every combinational branch or use always_ff."
            )
        elif (
            "multiple conflicting drivers" in yosys_out
            or "%Warning-MULTIDRIVEN" in verilator_out
            or bool(re.search(r"multiple\s+.*drivers|multidriven", combined, re.IGNORECASE))
        ):
            print(f"ERROR [MULTIDRIVEN]: {display_rel}: Multiple conflicting drivers detected.")
        elif (
            "used but has no driver" in yosys_out
            or "%Warning-UNDRIVEN" in verilator_out
            or bool(re.search(r"no\s+driver|undriven", combined, re.IGNORECASE))
        ):
            print(f"ERROR [UNDRIVEN]: {display_rel}: Undriven net or signal detected.")
        elif "%Warning-DECLFILENAME" in verilator_out or "DECLFILENAME" in combined:
            print(f"ERROR [DECLFILENAME]: {display_rel}: Module declaration name does not match filename.")
        elif "found logic loop" in yosys_out or "%Warning-UNOPTFLAT" in verilator_out:
            print(f"ERROR [COMB-LOOP]: {display_rel}: Combinational logic loop detected.")
        else:
            print(f"ERROR [LINT]: {display_rel}: HDL lint/elaboration check failed.")

        if verilator_failed and verilator_out:
            for line in verilator_out.splitlines()[:12]:
                print(f"  [verilator] {line}")
        if yosys_failed and yosys_out:
            relevant = [
                ln
                for ln in yosys_out.splitlines()
                if any(
                    kw in ln
                    for kw in ("Warning:", "ERROR:", "Latch inferred", "Assertion failed", "driver", "loop")
                )
            ]
            for line in (relevant or yosys_out.splitlines()[-8:])[:12]:
                print(f"  [yosys] {line}")

    builtin_failed = False
    if verilator_bin is None or yosys_bin is None:
        builtin_errors = analyze_sv_file_builtin(
            target_path,
            display_rel,
            raw_source,
            pkg_files,
            repo_module_ports,
        )
        if builtin_errors:
            builtin_failed = True
            if not eda_failed:
                for err_line in builtin_errors:
                    print(err_line)

    return not (eda_failed or builtin_failed)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Verilator + Yosys RTL lint checks, diff split checks, and prototype TTL checks."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument(
        "--files",
        nargs="+",
        action="extend",
        default=None,
        help="Explicit HDL files to lint.",
    )
    parser.add_argument("--diff-file", default=None, help="Unified diff patch file to evaluate.")
    parser.add_argument("--base", default=None, help="Base git ref for computing changed RTL lines and files.")
    parser.add_argument("--branch", default=None, help="Current branch name (for exp/* prototype TTL check).")
    parser.add_argument(
        "--branch-created-at",
        default=None,
        help="ISO-8601 timestamp when the branch or PR was created.",
    )
    parser.add_argument("--pr-title", default=None, help="Pull request title (checks [prototype] tag).")
    parser.add_argument(
        "--require-eda",
        action="store_true",
        help="Require external verilator and yosys binaries; exit 2 if either is absent.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate diff-size and prototype-TTL warnings and print planned tool invocations without running EDA binaries.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run local lint checks offline without GitHub API calls.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        config = common.load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
        return 2

    verilator_bin = resolve_tool_binary(config.tools.verilator)
    yosys_bin = resolve_tool_binary(config.tools.yosys)

    if args.require_eda:
        missing_eda: list[str] = []
        if verilator_bin is None:
            missing_eda.append(config.tools.verilator)
        if yosys_bin is None:
            missing_eda.append(config.tools.yosys)
        if missing_eda:
            print(
                f"ERROR [TOOL-MISSING]: Required EDA binary not found in PATH: {', '.join(missing_eda)}.",
                file=sys.stderr,
            )
            return 2

    repo_root = (config.repo_root or Path.cwd()).resolve()

    branch = _resolve_git_branch(args.branch, repo_root, offline_dry_run=bool(args.dry_run))
    pr_title = (args.pr_title if args.pr_title is not None else os.environ.get("TITAN_PR_TITLE", "")).strip()
    is_prototype = branch.startswith("exp/") or ("[prototype]" in pr_title.lower())

    try:
        created_at = _resolve_branch_created_at(
            args.branch_created_at,
            args.base,
            repo_root,
            offline_dry_run=bool(args.dry_run),
        )
    except ValueError as exc:
        print(f"ERROR [INVALID-ARGS]: Invalid --branch-created-at timestamp: {exc}", file=sys.stderr)
        return 2

    if is_prototype and created_at is not None:
        age_days = (datetime.now(timezone.utc) - created_at).total_seconds() / 86400.0
        if age_days > config.thresholds.prototype_ttl_days:
            label = f"branch '{branch}'" if branch else f"PR '{pr_title}'"
            print(
                f"WARNING [PROTOTYPE-TTL]: Prototype {label} is {int(age_days)} days old, "
                f"exceeding prototype_ttl_days ({config.thresholds.prototype_ttl_days}). "
                "Convert this prototype into a justified architecture PR or retire the branch."
            )

    diff_stats: list[DiffFileStats] | None = None
    if args.diff_file is not None:
        patch_path = Path(args.diff_file)
        if not patch_path.is_file():
            print(f"ERROR [INVALID-ARGS]: Diff file not found: {args.diff_file}", file=sys.stderr)
            return 2
        diff_stats = parse_unified_diff(patch_path.read_text(encoding="utf-8", errors="replace"))
    elif args.files is None:
        raw_cli_base = (args.base or "").strip()
        raw_env_base = os.environ.get("GITHUB_BASE_REF", "").strip()
        explicit_base = bool(raw_cli_base or raw_env_base)
        base_ref = raw_cli_base or raw_env_base
        if base_ref:
            if not raw_cli_base and not base_ref.startswith("origin/"):
                base_ref = f"origin/{base_ref}"
        else:
            base_ref = "HEAD"
        if not args.dry_run:
            try:
                diff_text = _collect_git_diff_text(base_ref, repo_root)
                diff_stats = parse_unified_diff(diff_text)
            except RuntimeError as exc:
                if explicit_base:
                    print(f"ERROR [GIT-DIFF]: {exc}", file=sys.stderr)
                    return 2
                diff_stats = []
        else:
            diff_stats = []

    if diff_stats is not None:
        rtl_changed_lines = sum(
            entry.changed_lines
            for entry in diff_stats
            if entry.effective_path and common.matches_globs(entry.effective_path, config.globs.rtl)
        )
        if rtl_changed_lines > config.thresholds.max_rtl_diff_lines:
            print(
                f"WARNING [SPLIT-PR]: RTL diff changes {rtl_changed_lines} lines, "
                f"exceeding max_rtl_diff_lines ({config.thresholds.max_rtl_diff_lines}). "
                "Split this PR across logical boundaries: (1) interfaces/packages, "
                "(2) leaf submodules, and (3) top-level interconnect wiring."
            )

    candidate_targets: list[tuple[Path, str]] = []
    seen_rel: set[str] = set()

    if args.files is not None:
        for raw_file in args.files:
            candidate = Path(raw_file)
            if not candidate.is_absolute():
                cwd_candidate = (Path.cwd() / candidate).resolve()
                root_candidate = (repo_root / candidate).resolve()
                resolved_path = cwd_candidate if cwd_candidate.is_file() else root_candidate
            else:
                resolved_path = candidate.resolve()

            if not resolved_path.is_file():
                print(f"ERROR [INVALID-ARGS]: File not found: {raw_file}", file=sys.stderr)
                return 2

            try:
                rel_posix = resolved_path.relative_to(repo_root).as_posix()
            except ValueError:
                rel_posix = resolved_path.name

            if common.matches_globs(rel_posix, config.globs.rtl) and rel_posix not in seen_rel:
                seen_rel.add(rel_posix)
                candidate_targets.append((resolved_path, rel_posix))
    elif diff_stats is not None:
        for entry in diff_stats:
            if entry.is_deleted or not entry.new_path:
                continue
            rel_posix = common.normalize_rel_posix_path(entry.new_path)
            if not common.matches_globs(rel_posix, config.globs.rtl) or rel_posix in seen_rel:
                continue
            resolved_path = (repo_root / rel_posix).resolve()
            if not args.dry_run and not resolved_path.is_file():
                continue
            seen_rel.add(rel_posix)
            candidate_targets.append((resolved_path, rel_posix))

    if not candidate_targets:
        print("PASS [NO-RTL-CHANGES]: Zero non-deleted RTL files matched configured globs.")
        return 0

    hdl_ctx = discover_repo_hdl_context(repo_root, config.globs.rtl)

    if args.dry_run:
        for target_path, rel_posix in candidate_targets:
            inc_dirs = [target_path.parent, *hdl_ctx.include_dirs]
            lib_dirs = [target_path.parent, *hdl_ctx.library_dirs]
            v_cmd = build_verilator_command(config.tools.verilator, Path(rel_posix), inc_dirs, lib_dirs, [])
            y_cmd = build_yosys_command(config.tools.yosys, Path(rel_posix), inc_dirs, [])
            print(f"[DRY-RUN] Verilator: {' '.join(shlex.quote(tok) for tok in v_cmd)}")
            print(f"[DRY-RUN] Yosys:     {' '.join(shlex.quote(tok) for tok in y_cmd)}")
        print(f"PASS [DRY-RUN]: Planned lint checks for {len(candidate_targets)} RTL file(s).")
        return 0

    missing_optional: list[str] = []
    if verilator_bin is None:
        missing_optional.append(config.tools.verilator)
    if yosys_bin is None:
        missing_optional.append(config.tools.yosys)
    if missing_optional:
        print(
            f"NOTE [FALLBACK-LINT]: External binary {', '.join(missing_optional)} not found in PATH; "
            "running built-in SystemVerilog lint/proc/latch analyzer."
        )

    repo_module_ports = (
        build_repo_module_ports_index(hdl_ctx.rtl_files)
        if (verilator_bin is None or yosys_bin is None)
        else {}
    )

    all_passed = True
    for target_path, rel_posix in candidate_targets:
        ok = lint_single_file(
            target_path,
            rel_posix,
            hdl_ctx,
            verilator_bin,
            yosys_bin,
            repo_module_ports,
        )
        if not ok:
            all_passed = False

    if not all_passed:
        return 1

    print(f"PASS [LINT-CLEAN]: {len(candidate_targets)} RTL file(s) passed lint and elaboration checks.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
