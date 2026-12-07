#!/usr/bin/env python3
"""Deterministic Verilator + Yosys lint gate with offline SV analyzer, diff-size, and prototype TTL checks."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.request

if __package__:
    from . import common
else:
    _SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import common  # type: ignore[no-redef]

LINT_MARKER = common.LINT_MARKER

_SV_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_IMPORT_PKG_RE = re.compile(r"\bimport\s+([A-Za-z_][A-Za-z0-9_$]*)\s*::")
_PACKAGE_DECL_RE = re.compile(r"\bpackage\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
_MODULE_DECL_RE = re.compile(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
_ALWAYS_LATCH_RE = re.compile(r"\balways_latch\b")
_VERILATOR_LATCH_SIG_RE = re.compile(r"Latch inferred for signal\s+['\"`]?([A-Za-z0-9_$.\\]+)", re.IGNORECASE)
_YOSYS_LATCH_SIG_RE = re.compile(r"Latch inferred for signal\s+[`'\" ]*([A-Za-z0-9_$.\\]+)", re.IGNORECASE)
_VERILATOR_DIAG_HEADER_RE = re.compile(r"^%(Warning|Error)(?:-([A-Za-z0-9_]+))?:\s*(.*)$")
_VERILATOR_FILE_LOC_RE = re.compile(r"^(.+?):(\d+):(?:(\d+):)?\s*(.*)$")
_VERILATOR_CONT_PADDING_RE = re.compile(r"^\s*:\s*(?:\.\.\.\s*)?(.*)$")
_VERILATOR_SNIPPET_LINE_RE = re.compile(r"^(\s*(?:\d+\s*)?\|.*)$")
_VERILATOR_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"For warning description see https?://verilator\.org\S*"
    r"|Use\s+\"/\*\s*verilator\s+lint_off\b.*"
    r"|Suggest use of always_latch for intentional latches.*"
    r")",
    re.IGNORECASE,
)
_YOSYS_PROC_LINE_RE = re.compile(r"\$proc\$[^'\"`\n]*?:(\d+)\$\d+")
_YOSYS_PROC_NOISE_RE = re.compile(
    r"(?:"
    r"\s+(?:from|in)\s+(?:always[A-Za-z0-9_]*\s+)?process\s+"
    r"(?:[`'\"][\\A-Za-z0-9_$.]*\$proc\$[^'\"`\n]*['\"`]|[\\A-Za-z0-9_$.]*\$proc\$(?:[^'\"`\n]*?:\d+\$\d+|[^\s'\"`.:;]+)):?"
    r"|[`'\"][\\A-Za-z0-9_$.]*\$proc\$[^'\"`\n]*['\"`]"
    r"|[\\A-Za-z0-9_$.]*\$proc\$(?:[^'\"`\n]*?:\d+\$\d+|[^\s'\"`.:;]+)"
    r")",
    re.IGNORECASE,
)
_YOSYS_FILE_ERR_RE = re.compile(r"^(.+?):(\d+):\s*(?:ERROR|Warning):\s*(.*)$")
_YOSYS_MULTIDRIVEN_RE = re.compile(
    r"multiple\s+conflicting\s+drivers\s+for\s+[`'\"\s]*([A-Za-z0-9_$.\\]+)",
    re.IGNORECASE,
)
_YOSYS_UNDRIVEN_RE = re.compile(
    r"(?:Wire|Signal|Net)\s+[`'\"\s]*([A-Za-z0-9_$.\\]+)[`'\"]?\s+is\s+used\s+but\s+has\s+no\s+driver",
    re.IGNORECASE,
)
_QUOTED_SIGNAL_RE = re.compile(r"['\"`]([A-Za-z_\\][A-Za-z0-9_$.\\]*)['\"]")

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


def _optional_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str) and val.strip().lstrip("-").isdigit():
        return int(val.strip())
    return None


@dataclass(frozen=True)
class LintFinding:
    severity: str
    rule: str
    file: str
    line: int | None = None
    end_line: int | None = None
    col: int | None = None
    signal: str = ""
    summary: str = ""
    fix_hint: str = ""
    snippet: str = ""
    tool: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "rule": self.rule,
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "col": self.col,
            "signal": self.signal,
            "summary": self.summary,
            "fix_hint": self.fix_hint,
            "snippet": self.snippet,
            "tool": self.tool,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LintFinding:
        raw_file = str(data.get("file") or "").strip()
        norm_file = common.normalize_rel_posix_path(raw_file) if raw_file else ""
        return cls(
            severity=str(data.get("severity") or "ERROR").strip().upper(),
            rule=str(data.get("rule") or "LINT").strip(),
            file=norm_file,
            line=_optional_int(data.get("line")),
            end_line=_optional_int(data.get("end_line")),
            col=_optional_int(data.get("col")),
            signal=str(data.get("signal") or "").strip(),
            summary=common.strip_suggestion_blocks(str(data.get("summary") or "").strip()),
            fix_hint=common.strip_suggestion_blocks(str(data.get("fix_hint") or "").strip()),
            snippet=common.strip_suggestion_blocks(str(data.get("snippet") or "").rstrip()),
            tool=str(data.get("tool") or "").strip(),
        )


@dataclass(frozen=True)
class FileLintResult:
    file: str
    passed: bool
    findings: tuple[LintFinding, ...] = ()
    raw_verilator: str = ""
    raw_yosys: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "passed": bool(self.passed),
            "findings": [f.to_dict() for f in self.findings],
            "raw_verilator": self.raw_verilator,
            "raw_yosys": self.raw_yosys,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FileLintResult:
        raw_findings = data.get("findings")
        parsed_findings = (
            tuple(LintFinding.from_dict(item) for item in raw_findings if isinstance(item, Mapping))
            if isinstance(raw_findings, Sequence) and not isinstance(raw_findings, (str, bytes))
            else ()
        )
        raw_file = str(data.get("file") or "").strip()
        return cls(
            file=common.normalize_rel_posix_path(raw_file) if raw_file else "",
            passed=bool(data.get("passed", len(parsed_findings) == 0)),
            findings=parsed_findings,
            raw_verilator=str(data.get("raw_verilator") or ""),
            raw_yosys=str(data.get("raw_yosys") or ""),
        )


@dataclass(frozen=True)
class LintReport:
    passed: bool
    checked_files: tuple[str, ...] = ()
    policy_warnings: tuple[LintFinding, ...] = ()
    file_results: tuple[FileLintResult, ...] = ()
    used_fallback_analyzer: bool = False
    missing_eda_tools: tuple[str, ...] = ()

    @property
    def all_findings(self) -> list[LintFinding]:
        combined: list[LintFinding] = list(self.policy_warnings)
        for fr in self.file_results:
            combined.extend(fr.findings)
        return combined

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.all_findings if f.severity.upper() == "ERROR")

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.all_findings if f.severity.upper() == "WARNING")

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "checked_files": list(self.checked_files),
            "policy_warnings": [f.to_dict() for f in self.policy_warnings],
            "file_results": [fr.to_dict() for fr in self.file_results],
            "findings": [f.to_dict() for f in self.all_findings],
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "used_fallback_analyzer": bool(self.used_fallback_analyzer),
            "missing_eda_tools": list(self.missing_eda_tools),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LintReport:
        raw_checked = data.get("checked_files")
        checked_files = (
            tuple(common.normalize_rel_posix_path(str(p)) for p in raw_checked if str(p).strip())
            if isinstance(raw_checked, Sequence) and not isinstance(raw_checked, (str, bytes))
            else ()
        )
        raw_policy = data.get("policy_warnings")
        policy_warnings = (
            tuple(LintFinding.from_dict(item) for item in raw_policy if isinstance(item, Mapping))
            if isinstance(raw_policy, Sequence) and not isinstance(raw_policy, (str, bytes))
            else ()
        )
        raw_results = data.get("file_results")
        file_results = (
            tuple(FileLintResult.from_dict(item) for item in raw_results if isinstance(item, Mapping))
            if isinstance(raw_results, Sequence) and not isinstance(raw_results, (str, bytes))
            else ()
        )
        raw_missing = data.get("missing_eda_tools")
        missing_eda = (
            tuple(str(t).strip() for t in raw_missing if str(t).strip())
            if isinstance(raw_missing, Sequence) and not isinstance(raw_missing, (str, bytes))
            else ()
        )
        default_passed = all(fr.passed for fr in file_results)
        return cls(
            passed=bool(data.get("passed", default_passed)),
            checked_files=checked_files,
            policy_warnings=policy_warnings,
            file_results=file_results,
            used_fallback_analyzer=bool(data.get("used_fallback_analyzer", False)),
            missing_eda_tools=missing_eda,
        )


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


def _check_structural_balance(tokens: Sequence[SVToken]) -> tuple[str, int | None] | None:
    delim_stack: list[tuple[str, int]] = []
    match_open = {")": "(", "]": "[", "}": "{"}
    block_stack: list[tuple[str, int]] = []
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
                delim_stack.append((val, tok.line))
            elif val in match_open:
                if not delim_stack or delim_stack[-1][0] != match_open[val]:
                    return (f"Unmatched delimiter '{val}' on line {tok.line}", tok.line)
                delim_stack.pop()
        elif tok.kind == "IDENT":
            if val in block_pairs:
                block_stack.append((block_pairs[val], tok.line))
            elif val in close_to_expected:
                if not block_stack or block_stack[-1][0] != val:
                    return (f"Unexpected '{val}' on line {tok.line}", tok.line)
                block_stack.pop()

    if delim_stack:
        open_ch, open_ln = delim_stack[-1]
        return (f"Unclosed delimiter '{open_ch}'", open_ln)
    if block_stack:
        exp_kw, open_ln = block_stack[-1]
        return (f"Missing closing '{exp_kw}'", open_ln)
    return None


def _extract_always_block_spans(tokens: Sequence[SVToken]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    n = len(tokens)
    pos = 0
    while pos < n:
        tok = tokens[pos]
        val = tok.value
        if tok.kind == "IDENT" and val in ("always_comb", "always_ff", "always"):
            start_line = tok.line
            cur = pos + 1
            is_proc_always = val in ("always_comb", "always_ff")
            if cur < n and tokens[cur].value == "@*":
                is_proc_always = True
                cur += 1
            elif cur < n and tokens[cur].value == "@":
                is_proc_always = True
                cur += 1
                if cur < n and tokens[cur].value == "*":
                    cur += 1
                elif cur < n and tokens[cur].value == "(":
                    cur = _find_matching_delim(tokens, cur, "(", ")") + 1
            if not is_proc_always:
                pos += 1
                continue
            end_limit = cur
            while end_limit < n and tokens[end_limit].value != "endmodule":
                end_limit += 1
            if cur < end_limit and tokens[cur].value == "begin":
                depth = 1
                scan = cur + 1
                end_tok_idx = cur
                while scan < end_limit:
                    sval = tokens[scan].value
                    if tokens[scan].kind == "IDENT" and sval == "begin":
                        depth += 1
                    elif tokens[scan].kind == "IDENT" and sval == "end":
                        depth -= 1
                        if depth == 0:
                            end_tok_idx = scan
                            break
                    scan += 1
                spans.append((start_line, tokens[end_tok_idx].line))
                pos = end_tok_idx + 1
                continue
            if cur < end_limit:
                _, _, next_p = _parse_proc_stmt(tokens, cur, end_limit, ProcContext(), set())
                last_idx = max(cur, min(next_p - 1, end_limit - 1))
                spans.append((start_line, tokens[last_idx].line))
                pos = max(pos + 1, next_p)
                continue
        pos += 1
    return spans


def _resolve_block_end_line(
    line: int | None,
    spans: Sequence[tuple[int, int]],
    *,
    max_span: int = 25,
) -> int | None:
    if line is None or line < 1:
        return None
    best: tuple[int, int] | None = None
    for b_start, b_end in spans:
        if b_start <= line <= b_end:
            if best is None or (b_end - b_start) < (best[1] - best[0]):
                best = (b_start, b_end)
    if best is None:
        return None
    if best[1] > line and (best[1] - line) <= max_span:
        return best[1]
    return None


def _synthesize_source_snippet(
    source_lines: Sequence[str],
    line: int | None,
    col: int | None = None,
) -> str:
    if line is None or line < 1 or line > len(source_lines):
        return ""
    src_line = source_lines[line - 1].rstrip("\r\n")
    if not src_line.strip():
        return ""
    if col is not None and 1 <= col <= len(src_line):
        offset = col - 1
    else:
        offset = len(src_line) - len(src_line.lstrip(" \t"))
    m_tok = re.match(r"[A-Za-z0-9_$]+", src_line[offset:])
    tok_len = len(m_tok.group(0)) if m_tok else 1
    caret_pad = "".join("\t" if ch == "\t" else " " for ch in src_line[:offset])
    caret = f"{caret_pad}^{'~' * max(0, tok_len - 1)}"
    gutter = str(line)
    return f"{gutter} | {src_line}\n{' ' * len(gutter)} | {caret}"


def _normalize_snippet_lines(raw_lines: Sequence[str]) -> str:
    pairs: list[tuple[str, str]] = []
    for raw in raw_lines:
        pipe_idx = raw.find("|")
        if pipe_idx == -1:
            continue
        left = raw[:pipe_idx].strip()
        right = raw[pipe_idx + 1 :].rstrip("\r\n")
        pairs.append((left, right))
    if not pairs:
        return ""
    gutter_w = max((len(left) for left, _ in pairs), default=0)
    rendered: list[str] = []
    for left, right in pairs:
        prefix = f"{left.rjust(gutter_w)} |" if gutter_w > 0 else "|"
        rendered.append(f"{prefix}{right}".rstrip())
    return "\n".join(rendered)


def _rule_default_fix_hint(rule: str) -> str:
    upper = rule.upper()
    if upper == "LATCH":
        return "Assign all outputs across every combinational branch or use always_ff."
    if upper == "MULTIDRIVEN":
        return "Drive each signal from a single always block or continuous assign statement."
    if upper == "UNDRIVEN":
        return "Connect a valid source or assign a value to this signal, or remove it if unused."
    if upper == "DECLFILENAME":
        return "Rename the module declaration or the file so the module name matches the file stem."
    if upper in {"COMB-LOOP", "UNOPTFLAT", "UNOPT"}:
        return "Break the combinational feedback cycle by registering the feedback path in an always_ff block."
    if upper == "BLKSEQ":
        return "Use non-blocking assignments (<=) inside clocked sequential always_ff blocks."
    if upper == "CASEINCOMPLETE":
        return "Add a default branch or cover all case values explicitly."
    if upper in {"WIDTH", "WIDTHTRUNC", "WIDTHEXPAND"}:
        return "Match LHS and RHS bit-widths explicitly using slices, concatenation, or parameter widths."
    if upper in {"UNUSED", "UNUSEDSIGNAL", "UNUSEDPARAM"}:
        return "Connect or reference the unused declaration, or remove it from the module."
    return "Update the SystemVerilog construct at this location to resolve the lint error."


def _analyze_sv_file_builtin_findings(
    target_path: Path,
    display_rel: str,
    raw_source: str,
    pkg_files: Sequence[Path],
    repo_module_ports: dict[str, dict[str, str]],
) -> list[LintFinding]:
    findings: list[LintFinding] = []
    source_lines = raw_source.splitlines()
    tokens = tokenize_sv(raw_source)

    balance_res = _check_structural_balance(tokens)
    if balance_res is not None:
        balance_err, err_line = balance_res
        return [
            LintFinding(
                severity="ERROR",
                rule="LINT",
                file=display_rel,
                line=err_line,
                summary=f"{balance_err}.",
                fix_hint=_rule_default_fix_hint("LINT"),
                snippet=_synthesize_source_snippet(source_lines, err_line),
                tool="builtin",
            )
        ]

    if target_path.suffix.lower() in (".svh", ".vh"):
        return []

    always_spans = _extract_always_block_spans(tokens)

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
        return [
            LintFinding(
                severity="ERROR",
                rule="LINT",
                file=display_rel,
                line=1 if source_lines else None,
                summary="No SystemVerilog module, package, or interface found.",
                fix_hint="Declare a valid module, package, or interface in this file.",
                snippet=_synthesize_source_snippet(source_lines, 1 if source_lines else None),
                tool="builtin",
            )
        ]

    if modules:
        stem = target_path.stem
        declared_names = [m[0] for m in modules]
        if stem not in declared_names:
            decl_line = tokens[modules[0][1]].line
            findings.append(
                LintFinding(
                    severity="ERROR",
                    rule="DECLFILENAME",
                    file=display_rel,
                    line=decl_line,
                    signal=declared_names[0],
                    summary=f"Declared module '{declared_names[0]}' does not match filename '{stem}'.",
                    fix_hint=_rule_default_fix_hint("DECLFILENAME"),
                    snippet=_synthesize_source_snippet(source_lines, decl_line),
                    tool="builtin",
                )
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
        sig_decl_lines: dict[str, int] = {}
        stmt_seq = 0

        def add_driver(sig: str, span: DriverSpan, line_no: int | None = None) -> None:
            drivers.setdefault(sig, []).append(span)
            if line_no is not None and sig not in sig_decl_lines:
                sig_decl_lines[sig] = line_no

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
                        p_line = item[-1].line if item else tokens[cur].line
                        sig_decl_lines.setdefault(pname, p_line)
                        if sticky_dir == "input":
                            input_ports.add(pname)
                            add_driver(pname, DriverSpan(f"port:{pname}", None, None), p_line)
                        elif sticky_dir == "inout":
                            inout_ports.add(pname)
                            add_driver(pname, DriverSpan(f"port:{pname}", None, None), p_line)
                        else:
                            output_ports.add(pname)
                            if has_init:
                                add_driver(pname, DriverSpan(f"port_init:{pname}", None, None), p_line)
            else:
                for item in p_items:
                    pname, _, _ = _extract_decl_name_and_reads(item, known_types)
                    if pname:
                        header_ports.add(pname)
                        if item:
                            sig_decl_lines.setdefault(pname, item[-1].line)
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
                            p_line = item[-1].line if item else tok.line
                            sig_decl_lines.setdefault(pname, p_line)
                            if val == "input":
                                input_ports.add(pname)
                                add_driver(pname, DriverSpan(f"port:{pname}", None, None), p_line)
                            elif val == "inout":
                                inout_ports.add(pname)
                                add_driver(pname, DriverSpan(f"port:{pname}", None, None), p_line)
                            else:
                                output_ports.add(pname)
                                if has_init:
                                    add_driver(pname, DriverSpan(f"decl:{stmt_seq}", None, None), p_line)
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
                            add_driver(tgt.base, DriverSpan(f"assign:{stmt_seq}", tgt.field, bit_r), tok.line)
                    b_pos = semi + 1
                    continue

                if val in ("always_comb", "always_ff", "always_latch", "always", "initial"):
                    stmt_seq += 1
                    block_id = f"{val}:{stmt_seq}"
                    proc_line = tok.line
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
                            add_driver(tgt.base, DriverSpan(block_id, tgt.field, bit_r), proc_line)

                    if is_comb:
                        latched = sorted((may_s - must_s) - p_ctx.local_vars)
                        proc_end = _resolve_block_end_line(proc_line, always_spans)
                        for l_sig in latched:
                            findings.append(
                                LintFinding(
                                    severity="ERROR",
                                    rule="LATCH",
                                    file=display_rel,
                                    line=proc_line,
                                    end_line=proc_end,
                                    signal=l_sig,
                                    summary=f"Inferred latch on signal '{l_sig}' in combinational block.",
                                    fix_hint=_rule_default_fix_hint("LATCH"),
                                    snippet=_synthesize_source_snippet(source_lines, proc_line),
                                    tool="builtin",
                                )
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
                            d_line = item[-1].line if item else tok.line
                            sig_decl_lines.setdefault(vname, d_line)
                            internal_signals.add(vname)
                            if has_init:
                                add_driver(vname, DriverSpan(f"decl:{stmt_seq}", None, None), d_line)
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
                                add_driver(tgt.base, DriverSpan(f"gate:{stmt_seq}", tgt.field, bit_r), tok.line)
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
                                                conn[0].line,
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
                                d_line = item[-1].line if item else tok.line
                                sig_decl_lines.setdefault(vname, d_line)
                                internal_signals.add(vname)
                                if has_init:
                                    add_driver(vname, DriverSpan(f"decl:{stmt_seq}", None, None), d_line)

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
                d_ln = sig_decl_lines.get(sig)
                findings.append(
                    LintFinding(
                        severity="ERROR",
                        rule="MULTIDRIVEN",
                        file=display_rel,
                        line=d_ln,
                        signal=sig,
                        summary=f"Multiple conflicting drivers on signal '{sig}'.",
                        fix_hint=_rule_default_fix_hint("MULTIDRIVEN"),
                        snippet=_synthesize_source_snippet(source_lines, d_ln),
                        tool="builtin",
                    )
                )

        reported_undriven: set[str] = set()
        for out_sig in sorted(output_ports):
            if out_sig not in drivers and out_sig not in unknown_inst_lvalues:
                reported_undriven.add(out_sig)
                d_ln = sig_decl_lines.get(out_sig)
                findings.append(
                    LintFinding(
                        severity="ERROR",
                        rule="UNDRIVEN",
                        file=display_rel,
                        line=d_ln,
                        signal=out_sig,
                        summary=f"Output port '{out_sig}' has no driver.",
                        fix_hint=_rule_default_fix_hint("UNDRIVEN"),
                        snippet=_synthesize_source_snippet(source_lines, d_ln),
                        tool="builtin",
                    )
                )

        for u_sig in sorted(used_signals):
            if u_sig in reported_undriven or u_sig in constants or u_sig in known_types:
                continue
            if u_sig in internal_signals or u_sig in header_ports:
                if u_sig not in drivers and u_sig not in unknown_inst_lvalues:
                    reported_undriven.add(u_sig)
                    d_ln = sig_decl_lines.get(u_sig)
                    findings.append(
                        LintFinding(
                            severity="ERROR",
                            rule="UNDRIVEN",
                            file=display_rel,
                            line=d_ln,
                            signal=u_sig,
                            summary=f"Signal '{u_sig}' is used in an expression but has no driver.",
                            fix_hint=_rule_default_fix_hint("UNDRIVEN"),
                            snippet=_synthesize_source_snippet(source_lines, d_ln),
                            tool="builtin",
                        )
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
                d_ln = sig_decl_lines.get(u_sig)
                findings.append(
                    LintFinding(
                        severity="ERROR",
                        rule="UNDRIVEN",
                        file=display_rel,
                        line=d_ln,
                        signal=u_sig,
                        summary=f"Net '{u_sig}' is used in an expression without a driver.",
                        fix_hint=_rule_default_fix_hint("UNDRIVEN"),
                        snippet=_synthesize_source_snippet(source_lines, d_ln),
                        tool="builtin",
                    )
                )

    return findings


def analyze_sv_file_builtin(
    target_path: Path,
    display_rel: str,
    raw_source: str,
    pkg_files: Sequence[Path],
    repo_module_ports: dict[str, dict[str, str]],
) -> list[str]:
    findings = _analyze_sv_file_builtin_findings(
        target_path,
        display_rel,
        raw_source,
        pkg_files,
        repo_module_ports,
    )
    rendered: list[str] = []
    for f in findings:
        if f.rule == "LATCH" and f.fix_hint:
            rendered.append(f"ERROR [{f.rule}]: {f.file}: {f.summary} {f.fix_hint}".strip())
        else:
            rendered.append(f"ERROR [{f.rule}]: {f.file}: {f.summary}".strip())
    return rendered


def _unquote_git_path_token(raw: str) -> str:
    token = raw.split("\t", 1)[0].strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        inner = token[1:-1]
        out: list[str] = []
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt == "\\":
                    out.append("\\")
                    i += 2
                    continue
                if nxt == '"':
                    out.append('"')
                    i += 2
                    continue
                if nxt == "t":
                    out.append("\t")
                    i += 2
                    continue
                if nxt == "n":
                    out.append("\n")
                    i += 2
                    continue
                if nxt == "r":
                    out.append("\r")
                    i += 2
                    continue
            out.append(ch)
            i += 1
        return "".join(out)
    return token


def _clean_diff_header_path(raw: str) -> str | None:
    token = _unquote_git_path_token(raw)
    if token == "/dev/null" or not token:
        return None
    if token.startswith("a/") or token.startswith("b/"):
        token = token[2:]
    norm = common.normalize_rel_posix_path(token)
    return norm or None


def _clean_rename_header_path(raw: str) -> str | None:
    token = _unquote_git_path_token(raw)
    if token == "/dev/null" or not token:
        return None
    norm = common.normalize_rel_posix_path(token)
    return norm or None


def _parse_diff_git_header_paths(line: str) -> tuple[str | None, str | None]:
    rest = line[len("diff --git ") :].strip()
    if not rest:
        return (None, None)

    if rest.startswith('"'):
        i = 1
        n = len(rest)
        while i < n:
            if rest[i] == "\\":
                i += 2
                continue
            if rest[i] == '"':
                first_raw = rest[: i + 1]
                second_raw = rest[i + 1 :].strip()
                return (_clean_diff_header_path(first_raw), _clean_diff_header_path(second_raw))
            i += 1

    if rest.endswith('"') and ' "' in rest:
        q_pos = rest.find(' "')
        first_raw = rest[:q_pos].strip()
        second_raw = rest[q_pos + 1 :].strip()
        return (_clean_diff_header_path(first_raw), _clean_diff_header_path(second_raw))

    if rest.startswith("a/") and " b/" in rest:
        b_idx = rest.find(" b/")
        first_raw = rest[:b_idx]
        second_raw = rest[b_idx + 1 :]
        return (_clean_diff_header_path(first_raw), _clean_diff_header_path(second_raw))

    parts = rest.split(None, 1)
    if len(parts) == 2:
        return (_clean_diff_header_path(parts[0]), _clean_diff_header_path(parts[1]))
    return (None, None)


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
            old_path, new_path = _parse_diff_git_header_paths(line)
            continue

        if not in_hunk and (line.startswith("rename from ") or line.startswith("copy from ")):
            in_file = True
            prefix_len = len("rename from ") if line.startswith("rename from ") else len("copy from ")
            parsed_from = _clean_rename_header_path(line[prefix_len:])
            if parsed_from is not None:
                old_path = parsed_from
            continue

        if not in_hunk and (line.startswith("rename to ") or line.startswith("copy to ")):
            in_file = True
            prefix_len = len("rename to ") if line.startswith("rename to ") else len("copy to ")
            parsed_to = _clean_rename_header_path(line[prefix_len:])
            if parsed_to is not None:
                new_path = parsed_to
                is_deleted = False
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


def _quote_yosys_arg(raw_arg: str) -> str:
    if not raw_arg or any(ch.isspace() or ch in '";#\'\\' for ch in raw_arg):
        escaped = raw_arg.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return raw_arg


def build_yosys_command(
    yosys_bin: str,
    target_file: Path,
    inc_dirs: Sequence[Path],
    pkg_files: Sequence[Path],
    *,
    explicit_always_latch: bool = False,
) -> list[str]:
    inc_tokens = [_quote_yosys_arg(f"-I{inc}") for inc in inc_dirs]
    file_tokens = [_quote_yosys_arg(str(p)) for p in (*pkg_files, target_file)]
    read_args = " ".join([*inc_tokens, *file_tokens])
    yosys_script = (
        f"read_verilog -sv {read_args}; "
        "proc; "
        "check -assert; "
        + ("" if explicit_always_latch else "select -assert-none t:$dlatch*;")
    )
    return [yosys_bin, "-Q", "-T", "-p", yosys_script]


def _clean_signal_name(
    raw_sig: str,
    declared_modules: set[str] | frozenset[str] = frozenset(),
) -> str:
    cleaned = raw_sig.strip().strip("`'\".,:;()[]{}")
    cleaned = cleaned.replace("\\", "").strip(".")
    if not cleaned:
        return ""
    if "." in cleaned:
        head, tail = cleaned.split(".", 1)
        if head in declared_modules or ("." not in tail and _IDENT_TOKEN_RE.fullmatch(tail)):
            cleaned = tail
    return cleaned.strip("`'\".,:;")


def _extract_latch_signal(
    verilator_output: str,
    yosys_output: str,
    declared_modules: set[str] | frozenset[str] = frozenset(),
) -> str | None:
    v_match = _VERILATOR_LATCH_SIG_RE.search(verilator_output)
    if v_match:
        sig = _clean_signal_name(v_match.group(1), declared_modules)
        if sig:
            return sig
    y_match = _YOSYS_LATCH_SIG_RE.search(yosys_output)
    if y_match:
        sig = _clean_signal_name(y_match.group(1), declared_modules)
        if sig:
            return sig
    return None


def _normalize_diagnostic_paths(
    text: str,
    repo_root: Path,
    target_path: Path,
    display_rel: str,
) -> str:
    if not text:
        return ""
    out = text
    for cand_target in (str(target_path.resolve()), str(target_path)):
        if cand_target and cand_target != display_rel:
            out = out.replace(cand_target, display_rel)
    for cand_root in (str(repo_root.resolve()), str(repo_root)):
        root_prefix = cand_root.rstrip("/") + "/"
        if root_prefix != "/":
            out = out.replace(root_prefix, "")
    if display_rel:
        abs_rel_re = re.compile(
            r"(?:(?<=^)|(?<=[\s`'\"(=$]))(?:[A-Za-z]:)?/"
            r"(?:[^\s/:\n\r'\"`$]+(?: +[^\s/:\n\r'\"`$]+)*/)*"
            + re.escape(display_rel)
        )
        out = abs_rel_re.sub(display_rel, out)
    return common.scrub_secrets(out)


def _normalize_reported_file(
    raw_file: str,
    repo_root: Path,
    target_path: Path,
    display_rel: str,
) -> str:
    cleaned = raw_file.strip().strip("'\"")
    if not cleaned:
        return display_rel
    if cleaned in {str(target_path), str(target_path.resolve()), target_path.name, display_rel}:
        return display_rel
    if display_rel and cleaned.replace("\\", "/").endswith("/" + display_rel):
        return display_rel
    cand = Path(cleaned)
    if cand.is_absolute():
        try:
            return cand.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return cand.name
    return common.normalize_rel_posix_path(cleaned) or display_rel


def _normalize_verilator_rule(raw_code: str | None, msg: str) -> str:
    if raw_code:
        upper = raw_code.strip().upper()
        if upper in {"UNOPTFLAT", "UNOPT"}:
            return "COMB-LOOP"
        return upper
    low = msg.lower()
    if "latch" in low:
        return "LATCH"
    if "multidriven" in low or ("multiple" in low and "driver" in low):
        return "MULTIDRIVEN"
    if "no driver" in low or "undriven" in low:
        return "UNDRIVEN"
    if "declfilename" in low:
        return "DECLFILENAME"
    if "loop" in low:
        return "COMB-LOOP"
    return "LINT"


def _extract_signal_from_message(
    msg: str,
    declared_modules: set[str] | frozenset[str],
) -> str:
    m_latch = _VERILATOR_LATCH_SIG_RE.search(msg)
    if m_latch:
        return _clean_signal_name(m_latch.group(1), declared_modules)
    for m_q in _QUOTED_SIGNAL_RE.finditer(msg):
        cand = _clean_signal_name(m_q.group(1), declared_modules)
        if cand and cand not in declared_modules and cand.lower() not in _SV_KEYWORDS:
            return cand
    return ""


def _build_clean_summary(
    rule: str,
    raw_msg: str,
    signal: str,
    declared_modules: set[str] | frozenset[str],
) -> str:
    upper = rule.upper()
    if upper == "LATCH":
        return f"Inferred latch on signal '{signal}'." if signal else "Inferred latch."
    if upper == "MULTIDRIVEN":
        return (
            f"Multiple conflicting drivers on signal '{signal}'."
            if signal
            else "Multiple conflicting drivers detected."
        )
    if upper == "UNDRIVEN":
        return f"Signal '{signal}' has no driver." if signal else "Undriven net or signal detected."
    if upper == "DECLFILENAME":
        cleaned_decl = _YOSYS_PROC_NOISE_RE.sub("", raw_msg).strip()
        if cleaned_decl:
            return cleaned_decl if cleaned_decl.endswith(".") else f"{cleaned_decl}."
        return "Module declaration name does not match filename."
    if upper == "COMB-LOOP":
        return (
            f"Combinational logic loop on signal '{signal}'."
            if signal
            else "Combinational logic loop detected."
        )

    cleaned = _VERILATOR_BOILERPLATE_RE.sub("", raw_msg)
    cleaned = _YOSYS_PROC_NOISE_RE.sub("", cleaned)
    for mod in declared_modules:
        if mod:
            cleaned = cleaned.replace(f"'{mod}.", "'").replace(f"\\{mod}.\\", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(":;,")
    if not cleaned:
        return "HDL lint or elaboration check failed."
    return cleaned if cleaned[-1] in ".?!" else f"{cleaned}."


def _parse_verilator_findings(
    verilator_out: str,
    *,
    verilator_failed: bool,
    repo_root: Path,
    target_path: Path,
    display_rel: str,
    declared_modules: set[str] | frozenset[str],
    always_spans: Sequence[tuple[int, int]],
    source_lines: Sequence[str],
) -> list[LintFinding]:
    if not verilator_failed and "%Error" not in verilator_out and "%Warning-" not in verilator_out:
        return []

    findings: list[LintFinding] = []
    cur_header: dict[str, Any] | None = None
    cur_snippet_lines: list[str] = []

    def flush_current() -> None:
        nonlocal cur_header, cur_snippet_lines
        if cur_header is None:
            cur_snippet_lines = []
            return
        rule = cur_header["rule"]
        f_path = cur_header["file"]
        line_no = cur_header["line"]
        col_no = cur_header["col"]
        sig = cur_header["signal"]
        raw_msg = cur_header["msg"]

        end_ln = _resolve_block_end_line(line_no, always_spans) if f_path == display_rel else None
        norm_snip = _normalize_snippet_lines(cur_snippet_lines)
        if not norm_snip and f_path == display_rel:
            norm_snip = _synthesize_source_snippet(source_lines, line_no, col_no)

        summary = _build_clean_summary(rule, raw_msg, sig, declared_modules)
        fix_hint = _rule_default_fix_hint(rule)
        findings.append(
            LintFinding(
                severity="ERROR",
                rule=rule,
                file=f_path,
                line=line_no,
                end_line=end_ln,
                col=col_no,
                signal=sig,
                summary=common.strip_suggestion_blocks(summary),
                fix_hint=common.strip_suggestion_blocks(fix_hint),
                snippet=common.strip_suggestion_blocks(norm_snip),
                tool="verilator",
            )
        )
        cur_header = None
        cur_snippet_lines = []

    for raw_line in verilator_out.splitlines():
        m_hdr = _VERILATOR_DIAG_HEADER_RE.match(raw_line.strip())
        if m_hdr:
            flush_current()
            raw_code = m_hdr.group(2)
            rest = m_hdr.group(3).strip()
            if raw_code is None and rest.lower().startswith("exiting due to "):
                continue

            f_path = display_rel
            line_no: int | None = None
            col_no: int | None = None
            msg = rest
            m_loc = _VERILATOR_FILE_LOC_RE.match(rest)
            if m_loc:
                f_path = _normalize_reported_file(m_loc.group(1), repo_root, target_path, display_rel)
                line_no = int(m_loc.group(2))
                col_no = int(m_loc.group(3)) if m_loc.group(3) is not None else None
                msg = m_loc.group(4).strip()

            msg = _normalize_diagnostic_paths(msg, repo_root, target_path, display_rel)
            if not msg or _VERILATOR_BOILERPLATE_RE.search(msg):
                continue

            rule = _normalize_verilator_rule(raw_code, msg)
            sig = _extract_signal_from_message(msg, declared_modules)
            cur_header = {
                "rule": rule,
                "file": f_path,
                "line": line_no,
                "col": col_no,
                "signal": sig,
                "msg": msg,
            }
            continue

        if cur_header is None:
            continue

        if _VERILATOR_BOILERPLATE_RE.search(raw_line):
            continue
        if _VERILATOR_CONT_PADDING_RE.match(raw_line):
            continue
        m_snip = _VERILATOR_SNIPPET_LINE_RE.match(raw_line)
        if m_snip:
            cur_snippet_lines.append(m_snip.group(1))

    flush_current()

    if verilator_failed and not findings:
        cleaned_out = _normalize_diagnostic_paths(verilator_out, repo_root, target_path, display_rel)
        rule = _normalize_verilator_rule(None, cleaned_out)
        sig = _extract_signal_from_message(cleaned_out, declared_modules)
        fallback_line = always_spans[0][0] if (rule == "LATCH" and always_spans) else None
        findings.append(
            LintFinding(
                severity="ERROR",
                rule=rule,
                file=display_rel,
                line=fallback_line,
                end_line=_resolve_block_end_line(fallback_line, always_spans),
                signal=sig,
                summary=_build_clean_summary(rule, "", sig, declared_modules),
                fix_hint=_rule_default_fix_hint(rule),
                snippet=_synthesize_source_snippet(source_lines, fallback_line),
                tool="verilator",
            )
        )

    return findings


def _parse_yosys_findings(
    yosys_out: str,
    *,
    yosys_failed: bool,
    explicit_latch: bool,
    repo_root: Path,
    target_path: Path,
    display_rel: str,
    declared_modules: set[str] | frozenset[str],
    always_spans: Sequence[tuple[int, int]],
    source_lines: Sequence[str],
) -> list[LintFinding]:
    if not yosys_failed:
        return []

    findings: list[LintFinding] = []
    saw_specific_latch = False

    for raw_line in yosys_out.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        proc_line_match = _YOSYS_PROC_LINE_RE.search(stripped)
        proc_line = int(proc_line_match.group(1)) if proc_line_match else None

        m_latch = _YOSYS_LATCH_SIG_RE.search(stripped)
        if m_latch:
            saw_specific_latch = True
            sig = _clean_signal_name(m_latch.group(1), declared_modules)
            eff_line = proc_line if proc_line is not None else (always_spans[0][0] if always_spans else None)
            findings.append(
                LintFinding(
                    severity="ERROR",
                    rule="LATCH",
                    file=display_rel,
                    line=eff_line,
                    end_line=_resolve_block_end_line(eff_line, always_spans),
                    signal=sig,
                    summary=_build_clean_summary("LATCH", "", sig, declared_modules),
                    fix_hint=_rule_default_fix_hint("LATCH"),
                    snippet=_synthesize_source_snippet(source_lines, eff_line),
                    tool="yosys",
                )
            )
            continue

        m_multi = _YOSYS_MULTIDRIVEN_RE.search(stripped)
        if m_multi:
            sig = _clean_signal_name(m_multi.group(1), declared_modules)
            findings.append(
                LintFinding(
                    severity="ERROR",
                    rule="MULTIDRIVEN",
                    file=display_rel,
                    line=proc_line,
                    signal=sig,
                    summary=_build_clean_summary("MULTIDRIVEN", "", sig, declared_modules),
                    fix_hint=_rule_default_fix_hint("MULTIDRIVEN"),
                    snippet=_synthesize_source_snippet(source_lines, proc_line),
                    tool="yosys",
                )
            )
            continue

        m_undrv = _YOSYS_UNDRIVEN_RE.search(stripped)
        if m_undrv:
            sig = _clean_signal_name(m_undrv.group(1), declared_modules)
            findings.append(
                LintFinding(
                    severity="ERROR",
                    rule="UNDRIVEN",
                    file=display_rel,
                    line=proc_line,
                    signal=sig,
                    summary=_build_clean_summary("UNDRIVEN", "", sig, declared_modules),
                    fix_hint=_rule_default_fix_hint("UNDRIVEN"),
                    snippet=_synthesize_source_snippet(source_lines, proc_line),
                    tool="yosys",
                )
            )
            continue

        if "found logic loop" in stripped.lower():
            findings.append(
                LintFinding(
                    severity="ERROR",
                    rule="COMB-LOOP",
                    file=display_rel,
                    line=proc_line,
                    summary="Combinational logic loop detected.",
                    fix_hint=_rule_default_fix_hint("COMB-LOOP"),
                    snippet=_synthesize_source_snippet(source_lines, proc_line),
                    tool="yosys",
                )
            )
            continue

        if "Assertion failed: selection is not empty" in stripped:
            continue

        if re.match(r"^ERROR:\s*Found\s+\d+\s+problems?\s+in\s+'check\s+-assert'", stripped, re.IGNORECASE):
            continue

        m_ferr = _YOSYS_FILE_ERR_RE.match(stripped)
        if m_ferr and "ERROR:" in stripped:
            f_path = _normalize_reported_file(m_ferr.group(1), repo_root, target_path, display_rel)
            err_ln = int(m_ferr.group(2))
            clean_msg = _normalize_diagnostic_paths(m_ferr.group(3), repo_root, target_path, display_rel)
            clean_msg = _YOSYS_PROC_NOISE_RE.sub("", clean_msg).strip()
            rule = _normalize_verilator_rule(None, clean_msg)
            findings.append(
                LintFinding(
                    severity="ERROR",
                    rule=rule,
                    file=f_path,
                    line=err_ln,
                    end_line=_resolve_block_end_line(err_ln, always_spans) if f_path == display_rel else None,
                    summary=_build_clean_summary(rule, clean_msg, "", declared_modules),
                    fix_hint=_rule_default_fix_hint(rule),
                    snippet=_synthesize_source_snippet(source_lines, err_ln) if f_path == display_rel else "",
                    tool="yosys",
                )
            )
            continue

    if not saw_specific_latch and not explicit_latch and "Assertion failed: selection is not empty" in yosys_out:
        eff_line = always_spans[0][0] if always_spans else None
        findings.append(
            LintFinding(
                severity="ERROR",
                rule="LATCH",
                file=display_rel,
                line=eff_line,
                end_line=_resolve_block_end_line(eff_line, always_spans),
                signal="",
                summary="Inferred latch.",
                fix_hint=_rule_default_fix_hint("LATCH"),
                snippet=_synthesize_source_snippet(source_lines, eff_line),
                tool="yosys",
            )
        )

    if not findings:
        cleaned_out = _normalize_diagnostic_paths(yosys_out, repo_root, target_path, display_rel)
        cleaned_out = _YOSYS_PROC_NOISE_RE.sub("", cleaned_out)
        rule = _normalize_verilator_rule(None, cleaned_out)
        err_lines = [
            ln.split("ERROR:", 1)[1].strip()
            for ln in cleaned_out.splitlines()
            if "ERROR:" in ln and "Assertion failed: selection is not empty" not in ln
        ]
        raw_msg = err_lines[0] if err_lines else ""
        eff_line = always_spans[0][0] if (rule == "LATCH" and always_spans) else None
        findings.append(
            LintFinding(
                severity="ERROR",
                rule=rule,
                file=display_rel,
                line=eff_line,
                end_line=_resolve_block_end_line(eff_line, always_spans),
                summary=_build_clean_summary(rule, raw_msg, "", declared_modules),
                fix_hint=_rule_default_fix_hint(rule),
                snippet=_synthesize_source_snippet(source_lines, eff_line),
                tool="yosys",
            )
        )

    return findings


def _combine_tool_labels(tool_a: str, tool_b: str) -> str:
    parts: set[str] = set()
    for raw in (tool_a, tool_b):
        for seg in raw.split("+"):
            cleaned = seg.strip().lower()
            if cleaned:
                parts.add(cleaned)
    if "verilator" in parts and "yosys" in parts:
        return "verilator+yosys"
    if "verilator" in parts:
        return "verilator"
    if "yosys" in parts:
        return "yosys"
    return tool_a or tool_b


def _deduplicate_findings(findings: Sequence[LintFinding]) -> list[LintFinding]:
    merged: list[LintFinding] = []
    for cand in findings:
        matched_idx: int | None = None
        cand_sig = cand.signal.lower()
        for idx, existing in enumerate(merged):
            if existing.file != cand.file or existing.rule != cand.rule:
                continue
            ex_sig = existing.signal.lower()
            if ex_sig == cand_sig or not ex_sig or not cand_sig:
                matched_idx = idx
                break
        if matched_idx is None:
            merged.append(cand)
            continue

        prev = merged[matched_idx]
        sig = prev.signal or cand.signal
        summary = prev.summary if (prev.signal or not cand.signal) else cand.summary
        line = prev.line if prev.line is not None else cand.line
        end_line = prev.end_line if prev.end_line is not None else cand.end_line
        if line is not None and end_line is not None and end_line <= line:
            end_line = None
        col = prev.col if prev.col is not None else cand.col
        severity = "ERROR" if "ERROR" in (prev.severity.upper(), cand.severity.upper()) else prev.severity
        merged[matched_idx] = LintFinding(
            severity=severity,
            rule=prev.rule,
            file=prev.file,
            line=line,
            end_line=end_line,
            col=col,
            signal=sig,
            summary=summary,
            fix_hint=prev.fix_hint or cand.fix_hint,
            snippet=prev.snippet or cand.snippet,
            tool=_combine_tool_labels(prev.tool, cand.tool),
        )
    return merged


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


def _lint_single_file_structured(
    target_path: Path,
    display_rel: str,
    repo_root: Path,
    hdl_ctx: RepoHDLContext,
    verilator_bin: str | None,
    yosys_bin: str | None,
    repo_module_ports: dict[str, dict[str, str]],
) -> FileLintResult:
    try:
        raw_source = target_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return FileLintResult(
            file=display_rel,
            passed=False,
            findings=(
                LintFinding(
                    severity="ERROR",
                    rule="READ",
                    file=display_rel,
                    summary=f"Could not read source file ({exc}).",
                    fix_hint="Verify file permissions and UTF-8 encoding.",
                    tool="builtin",
                ),
            ),
        )

    source_lines = raw_source.splitlines()
    tokens = tokenize_sv(raw_source)
    always_spans = _extract_always_block_spans(tokens)
    stripped = strip_sv_comments(raw_source)
    declared_modules = {m.group(1) for m in _MODULE_DECL_RE.finditer(stripped)}
    if target_path.stem:
        declared_modules.add(target_path.stem)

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

    collected: list[LintFinding] = []
    if verilator_failed or "%Error" in verilator_out or "%Warning-" in verilator_out:
        collected.extend(
            _parse_verilator_findings(
                verilator_out,
                verilator_failed=verilator_failed,
                repo_root=repo_root,
                target_path=target_path,
                display_rel=display_rel,
                declared_modules=declared_modules,
                always_spans=always_spans,
                source_lines=source_lines,
            )
        )

    if yosys_failed:
        collected.extend(
            _parse_yosys_findings(
                yosys_out,
                yosys_failed=yosys_failed,
                explicit_latch=explicit_latch,
                repo_root=repo_root,
                target_path=target_path,
                display_rel=display_rel,
                declared_modules=declared_modules,
                always_spans=always_spans,
                source_lines=source_lines,
            )
        )

    builtin_failed = False
    if verilator_bin is None or yosys_bin is None:
        builtin_findings = _analyze_sv_file_builtin_findings(
            target_path,
            display_rel,
            raw_source,
            pkg_files,
            repo_module_ports,
        )
        if builtin_findings:
            builtin_failed = True
            collected.extend(builtin_findings)

    deduped = _deduplicate_findings(collected)
    passed = not (verilator_failed or yosys_failed or builtin_failed or bool(deduped))

    clean_raw_v = _normalize_diagnostic_paths(verilator_out, repo_root, target_path, display_rel)
    clean_raw_y = _normalize_diagnostic_paths(yosys_out, repo_root, target_path, display_rel)
    return FileLintResult(
        file=display_rel,
        passed=passed,
        findings=tuple(deduped),
        raw_verilator=clean_raw_v,
        raw_yosys=clean_raw_y,
    )


def _format_cli_finding_lines(finding: LintFinding) -> list[str]:
    if not finding.file:
        detail = f"{finding.summary} {finding.fix_hint}".strip()
        return [f"{finding.severity} [{finding.rule}]: {detail}"]

    if finding.line is not None and finding.col is not None:
        loc = f":{finding.line}:{finding.col}: "
    elif finding.line is not None:
        loc = f":{finding.line}: "
    else:
        loc = ": "

    detail = f"{finding.summary} {finding.fix_hint}".strip()
    lines = [f"{finding.severity} [{finding.rule}]: {finding.file}{loc}{detail}"]
    if finding.snippet:
        for snip_ln in finding.snippet.splitlines():
            lines.append(f"    {snip_ln}")
    return lines


def lint_single_file(
    target_path: Path,
    display_rel: str,
    hdl_ctx: RepoHDLContext,
    verilator_bin: str | None,
    yosys_bin: str | None,
    repo_module_ports: dict[str, dict[str, str]],
) -> bool:
    try:
        inferred_root = target_path.resolve().parent
    except OSError:
        inferred_root = Path.cwd().resolve()
    res = _lint_single_file_structured(
        target_path=target_path,
        display_rel=display_rel,
        repo_root=inferred_root,
        hdl_ctx=hdl_ctx,
        verilator_bin=verilator_bin,
        yosys_bin=yosys_bin,
        repo_module_ports=repo_module_ports,
    )
    if not res.passed:
        for finding in res.findings:
            for out_line in _format_cli_finding_lines(finding):
                print(out_line)
    return res.passed


def _build_policy_warnings(
    config: common.TitanConfig,
    *,
    diff_stats: Sequence[DiffFileStats] | None = None,
    branch: str = "",
    created_at: datetime | None = None,
    pr_title: str = "",
) -> list[LintFinding]:
    warnings: list[LintFinding] = []
    clean_branch = branch.strip()
    if clean_branch.startswith("refs/heads/"):
        clean_branch = clean_branch[11:]
    clean_title = pr_title.strip()
    is_prototype = clean_branch.startswith("exp/") or ("[prototype]" in clean_title.lower())

    if is_prototype and created_at is not None:
        created_utc = (
            created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
        )
        age_days = (datetime.now(timezone.utc) - created_utc).total_seconds() / 86400.0
        if age_days > config.thresholds.prototype_ttl_days:
            label = f"branch '{clean_branch}'" if clean_branch else f"PR '{clean_title}'"
            warnings.append(
                LintFinding(
                    severity="WARNING",
                    rule="PROTOTYPE-TTL",
                    file="",
                    summary=(
                        f"Prototype {label} is {int(age_days)} days old, "
                        f"exceeding prototype_ttl_days ({config.thresholds.prototype_ttl_days})."
                    ),
                    fix_hint="Convert this prototype into a justified architecture PR or retire the branch.",
                    tool="policy",
                )
            )

    if diff_stats is not None:
        rtl_changed_lines = sum(
            entry.changed_lines
            for entry in diff_stats
            if entry.effective_path and common.matches_globs(entry.effective_path, config.globs.rtl)
        )
        if rtl_changed_lines > config.thresholds.max_rtl_diff_lines:
            warnings.append(
                LintFinding(
                    severity="WARNING",
                    rule="SPLIT-PR",
                    file="",
                    summary=(
                        f"RTL diff changes {rtl_changed_lines} lines, "
                        f"exceeding max_rtl_diff_lines ({config.thresholds.max_rtl_diff_lines})."
                    ),
                    fix_hint=(
                        "Split this PR across logical boundaries: (1) interfaces/packages, "
                        "(2) leaf submodules, and (3) top-level interconnect wiring."
                    ),
                    tool="policy",
                )
            )

    return warnings


def evaluate_files_lint_report(
    config: common.TitanConfig,
    repo_root: Path,
    rel_files: Sequence[str],
    *,
    diff_stats: Sequence[DiffFileStats] | None = None,
    branch: str = "",
    created_at: datetime | None = None,
    pr_title: str = "",
    require_eda: bool = False,
) -> LintReport:
    resolved_root = Path(repo_root).resolve()
    verilator_bin = resolve_tool_binary(config.tools.verilator)
    yosys_bin = resolve_tool_binary(config.tools.yosys)

    missing_tools: list[str] = []
    if verilator_bin is None:
        missing_tools.append(config.tools.verilator)
    if yosys_bin is None:
        missing_tools.append(config.tools.yosys)

    if require_eda and missing_tools:
        raise FileNotFoundError(
            f"ERROR [TOOL-MISSING]: Required EDA binary not found in PATH: {', '.join(missing_tools)}."
        )

    policy_warnings = _build_policy_warnings(
        config,
        diff_stats=diff_stats,
        branch=branch,
        created_at=created_at,
        pr_title=pr_title,
    )

    candidate_targets: list[tuple[Path, str]] = []
    seen_rel: set[str] = set()
    for raw_file in rel_files:
        if not isinstance(raw_file, str) or not raw_file.strip():
            continue
        cand = Path(raw_file.strip())
        if cand.is_absolute():
            resolved_path = cand.resolve()
        else:
            root_cand = (resolved_root / cand).resolve()
            cwd_cand = (Path.cwd() / cand).resolve()
            resolved_path = root_cand if root_cand.is_file() else cwd_cand

        if not resolved_path.is_file():
            continue

        try:
            rel_posix = resolved_path.relative_to(resolved_root).as_posix()
        except ValueError:
            rel_posix = resolved_path.name

        if common.matches_globs(rel_posix, config.globs.rtl) and rel_posix not in seen_rel:
            seen_rel.add(rel_posix)
            candidate_targets.append((resolved_path, rel_posix))

    if not candidate_targets:
        return LintReport(
            passed=True,
            checked_files=(),
            policy_warnings=tuple(policy_warnings),
            file_results=(),
            used_fallback_analyzer=False,
            missing_eda_tools=tuple(missing_tools),
        )

    hdl_ctx = discover_repo_hdl_context(resolved_root, config.globs.rtl)
    used_fallback = bool(missing_tools)
    repo_module_ports = (
        build_repo_module_ports_index(hdl_ctx.rtl_files) if used_fallback else {}
    )

    file_results: list[FileLintResult] = []
    for target_path, rel_posix in candidate_targets:
        file_results.append(
            _lint_single_file_structured(
                target_path=target_path,
                display_rel=rel_posix,
                repo_root=resolved_root,
                hdl_ctx=hdl_ctx,
                verilator_bin=verilator_bin,
                yosys_bin=yosys_bin,
                repo_module_ports=repo_module_ports,
            )
        )

    passed = all(fr.passed for fr in file_results)
    return LintReport(
        passed=passed,
        checked_files=tuple(rel for _, rel in candidate_targets),
        policy_warnings=tuple(policy_warnings),
        file_results=tuple(file_results),
        used_fallback_analyzer=used_fallback,
        missing_eda_tools=tuple(missing_tools),
    )


def render_cli_report(report: LintReport) -> str:
    lines: list[str] = []
    for pw in report.policy_warnings:
        lines.extend(_format_cli_finding_lines(pw))

    if not report.checked_files:
        lines.append("PASS [NO-RTL-CHANGES]: Zero non-deleted RTL files matched configured globs.")
        return "\n".join(lines)

    if report.used_fallback_analyzer and report.missing_eda_tools:
        lines.append(
            f"NOTE [FALLBACK-LINT]: External binary {', '.join(report.missing_eda_tools)} not found in PATH; "
            "running built-in SystemVerilog lint/proc/latch analyzer."
        )

    for fr in report.file_results:
        if not fr.passed:
            for finding in fr.findings:
                lines.extend(_format_cli_finding_lines(finding))

    if report.passed:
        lines.append(
            f"PASS [LINT-CLEAN]: {len(report.checked_files)} RTL file(s) passed lint and elaboration checks."
        )
    else:
        failed_files = sum(1 for fr in report.file_results if not fr.passed)
        lines.append(
            f"FAIL [LINT-GATE]: {report.error_count} error(s) in {failed_files} of {len(report.checked_files)} RTL file(s)."
        )
    return "\n".join(lines)


def _escape_gha_data(val: str) -> str:
    return val.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_gha_prop(val: str) -> str:
    return (
        val.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(":", "%3A")
        .replace(",", "%2C")
    )


def render_github_annotations(report: LintReport) -> str:
    out_lines: list[str] = []
    for finding in report.all_findings:
        level = "error" if finding.severity.upper() == "ERROR" else "warning"
        props: list[str] = []
        if finding.file:
            props.append(f"file={_escape_gha_prop(finding.file)}")
        if finding.line is not None and finding.line >= 1:
            props.append(f"line={finding.line}")
            if finding.end_line is not None and finding.end_line >= finding.line:
                props.append(f"endLine={finding.end_line}")
            if finding.col is not None and finding.col >= 1:
                props.append(f"col={finding.col}")
        props.append(f"title={_escape_gha_prop(f'RTL Lint [{finding.rule}]')}")
        msg = f"{finding.summary} {finding.fix_hint}".strip()
        out_lines.append(f"::{level} {','.join(props)}::{_escape_gha_data(msg)}")
    return "\n".join(out_lines)


def _escape_md_cell(val: str) -> str:
    return common.strip_suggestion_blocks(val).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _format_finding_location_cell(finding: LintFinding) -> str:
    if not finding.file:
        return "PR policy"
    if finding.line is not None and finding.end_line is not None and finding.end_line > finding.line:
        return f"`{finding.file}:{finding.line}-{finding.end_line}`"
    if finding.line is not None:
        return f"`{finding.file}:{finding.line}`"
    return f"`{finding.file}`"


def _format_finding_issue_cell(finding: LintFinding) -> str:
    if finding.signal and finding.signal not in finding.summary:
        return _escape_md_cell(f"`{finding.signal}`: {finding.summary}")
    return _escape_md_cell(finding.summary)


def render_step_summary_markdown(report: LintReport) -> str:
    sections: list[str] = []
    if not report.checked_files:
        sections.append("### RTL Lint Gate: Passed (No RTL Changes)")
        sections.append("Zero non-deleted RTL files matched configured globs.")
    elif report.passed:
        sections.append(
            f"### RTL Lint Gate: Passed ({len(report.checked_files)} RTL file(s) checked)"
        )
    else:
        sections.append(
            f"### RTL Lint Gate: Failed ({report.error_count} error(s), "
            f"{report.warning_count} warning(s) across {len(report.checked_files)} RTL file(s))"
        )

    findings = report.all_findings
    if findings:
        table_lines = [
            "| Severity | Rule | File:Line | Signal / Issue | How to Fix |",
            "| --- | --- | --- | --- | --- |",
        ]
        for f in findings:
            sev = _escape_md_cell(f.severity)
            rule = f"`{_escape_md_cell(f.rule)}`"
            loc = _format_finding_location_cell(f)
            issue = _format_finding_issue_cell(f)
            fix = _escape_md_cell(f.fix_hint)
            table_lines.append(f"| {sev} | {rule} | {loc} | {issue} | {fix} |")
        sections.append("\n".join(table_lines))

    raw_chunks: list[str] = []
    for fr in report.file_results:
        if fr.raw_verilator.strip():
            raw_chunks.append(f"[{fr.file} - verilator]\n{fr.raw_verilator.strip()}")
        if fr.raw_yosys.strip():
            raw_chunks.append(f"[{fr.file} - yosys]\n{fr.raw_yosys.strip()}")

    raw_body = "\n\n".join(raw_chunks) if raw_chunks else "No external Verilator or Yosys log output."
    safe_raw = common.strip_suggestion_blocks(raw_body).replace("```", "'''")
    sections.append(
        "<details><summary>Raw Verilator and Yosys output</summary>\n\n"
        f"```text\n{safe_raw}\n```\n"
        "</details>"
    )
    return "\n\n".join(sections) + "\n"


def render_pr_lint_comment(report: LintReport, *, head_sha: str = "") -> str:
    short_sha = head_sha.strip()[:7] if head_sha and head_sha.strip() else ""
    sha_note = f" for commit `{short_sha}`" if short_sha else ""

    lines: list[str] = [LINT_MARKER]
    if report.passed:
        checked = len(report.checked_files)
        lines.append(
            f"**RTL Lint Gate: Passed**{sha_note} ({checked} RTL file(s) clean)."
        )
        if report.policy_warnings:
            lines.append("")
            lines.append("| Severity | Rule | File:Line | Signal / Issue | How to Fix |")
            lines.append("| --- | --- | --- | --- | --- |")
            for pw in report.policy_warnings:
                lines.append(
                    f"| {_escape_md_cell(pw.severity)} | `{_escape_md_cell(pw.rule)}` | "
                    f"{_format_finding_location_cell(pw)} | {_format_finding_issue_cell(pw)} | "
                    f"{_escape_md_cell(pw.fix_hint)} |"
                )
        return common.strip_suggestion_blocks("\n".join(lines)).strip()

    lines.append(
        f"**RTL Lint Gate: Failed**{sha_note} "
        f"({report.error_count} error(s), {report.warning_count} warning(s) across {len(report.checked_files)} RTL file(s))."
    )
    lines.append("")
    lines.append("| Severity | Rule | File:Line | Signal / Issue | How to Fix |")
    lines.append("| --- | --- | --- | --- | --- |")
    for f in report.all_findings:
        lines.append(
            f"| {_escape_md_cell(f.severity)} | `{_escape_md_cell(f.rule)}` | "
            f"{_format_finding_location_cell(f)} | {_format_finding_issue_cell(f)} | "
            f"{_escape_md_cell(f.fix_hint)} |"
        )

    snippets_shown = 0
    for f in report.all_findings:
        if f.severity.upper() == "ERROR" and f.snippet and snippets_shown < 3:
            loc_hdr = f"{f.file}:{f.line}" if (f.file and f.line) else f.file
            safe_snip = common.strip_suggestion_blocks(f.snippet).replace("```", "'''")
            lines.append("")
            lines.append(f"`{loc_hdr}` (`{f.rule}`):")
            lines.append(f"```text\n{safe_snip}\n```")
            snippets_shown += 1

    return common.strip_suggestion_blocks("\n".join(lines)).strip()


class _GitHubHTTPError(RuntimeError):
    def __init__(self, method: str, path: str, status_code: int, response_body: str) -> None:
        self.method = method
        self.path = path
        self.status_code = status_code
        self.response_body = response_body
        super().__init__(f"GitHub API {method} {path} failed ({status_code}): {response_body}")


def _github_api_request(
    method: str,
    path: str,
    token: str,
    *,
    payload: dict[str, Any] | None = None,
    accept: str = "application/vnd.github+json",
    api_base: str = "https://api.github.com",
) -> Any:
    url = f"{api_base.rstrip('/')}/{path.lstrip('/')}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PortableHardwareWorkflowKit/1.0",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
            if accept == "application/vnd.github.v3.diff":
                return raw_text
            return json.loads(raw_text) if raw_text.strip() else None
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        clean_err = common.scrub_secrets(err_body, extra_literals=[token] if token else ())
        raise _GitHubHTTPError(method, path, exc.code, clean_err) from exc
    except urllib.error.URLError as exc:
        clean_reason = common.scrub_secrets(str(exc.reason), extra_literals=[token] if token else ())
        raise RuntimeError(f"GitHub API {method} {path} connection error: {clean_reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GitHub API {method} {path} returned invalid JSON") from exc


def _extract_comment_id_and_body(entry: Any) -> tuple[int | None, str]:
    if isinstance(entry, Mapping):
        raw_id = entry.get("id", entry.get("comment_id"))
        raw_body = entry.get("body", "")
        return (_optional_int(raw_id), str(raw_body or ""))
    raw_id = getattr(entry, "comment_id", getattr(entry, "id", None))
    raw_body = getattr(entry, "body", "")
    return (_optional_int(raw_id), str(raw_body or ""))


def sync_pr_lint_comment(
    repo_slug: str,
    pr_number: int,
    report: LintReport,
    token: str,
    *,
    head_sha: str = "",
    existing_comments: Sequence[Any] | None = None,
    api_base: str = "https://api.github.com",
) -> str:
    cleaned_slug = repo_slug.strip().strip("/")
    if "/" not in cleaned_slug:
        raise ValueError(f"Invalid repository slug: {repo_slug!r}")
    owner, repo_name = cleaned_slug.split("/", 1)

    comments_list: Sequence[Any]
    if existing_comments is None:
        base_path = f"/repos/{owner}/{repo_name}/issues/{pr_number}/comments?per_page=100"
        batch = _github_api_request("GET", base_path, token, api_base=api_base)
        fetched: list[Any] = list(batch) if isinstance(batch, list) else []
        page = 2
        while isinstance(batch, list) and len(batch) == 100 and page <= 10:
            batch = _github_api_request(
                "GET",
                f"{base_path}&page={page}",
                token,
                api_base=api_base,
            )
            if isinstance(batch, list):
                fetched.extend(batch)
            page += 1
        comments_list = fetched
    else:
        comments_list = existing_comments

    latest_id: int | None = None
    latest_body: str | None = None
    for item in comments_list:
        cid, cbody = _extract_comment_id_and_body(item)
        if LINT_MARKER in cbody:
            latest_id = cid
            latest_body = cbody

    if report.passed and latest_body is None:
        return "noop"

    desired_body = render_pr_lint_comment(report, head_sha=head_sha)
    if latest_body is not None and latest_body.strip() == desired_body.strip():
        return "unchanged"

    if latest_body is not None and latest_id is not None:
        try:
            _github_api_request(
                "PATCH",
                f"/repos/{owner}/{repo_name}/issues/comments/{latest_id}",
                token,
                payload={"body": desired_body},
                api_base=api_base,
            )
            return "updated"
        except _GitHubHTTPError as exc:
            if exc.status_code not in {403, 404}:
                raise
        except RuntimeError as exc:
            if "(403)" not in str(exc) and "(404)" not in str(exc):
                raise

    _github_api_request(
        "POST",
        f"/repos/{owner}/{repo_name}/issues/{pr_number}/comments",
        token,
        payload={"body": desired_body},
        api_base=api_base,
    )
    return "created"


def _write_step_summaries(report: LintReport, summary_out: str | None, *, dry_run: bool) -> None:
    env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip() if not dry_run else ""
    if not summary_out and not env_summary:
        return
    summary_md = render_step_summary_markdown(report)
    if summary_out:
        common.atomic_write_text(Path(summary_out), summary_md)
    if env_summary:
        env_path = Path(env_summary)
        env_path.parent.mkdir(parents=True, exist_ok=True)
        with env_path.open("a", encoding="utf-8") as fh:
            fh.write(summary_md)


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
    parser.add_argument("--json-out", default=None, help="Write structured LintReport JSON to path.")
    parser.add_argument("--report-in", default=None, help="Load precomputed LintReport JSON from path.")
    parser.add_argument("--summary-out", default=None, help="Write Markdown step summary to path.")
    parser.add_argument(
        "--sync-pr-comment",
        action="store_true",
        help="Create or update sticky <!-- titan-lint --> PR comment.",
    )
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<repo>).")
    parser.add_argument("--pr-number", type=int, default=None, help="Pull request number.")
    parser.add_argument("--head-sha", default="", help="Pull request head commit SHA.")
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


def _run_pr_comment_sync_cli(
    args: argparse.Namespace,
    report: LintReport,
    repo_root: Path | None,
) -> int:
    offline = bool(args.dry_run or args.local)
    repo_slug = common.resolve_repo_slug(args.repo, repo_root)
    if not repo_slug or args.pr_number is None or args.pr_number <= 0:
        print(
            "ERROR [INVALID-ARGS]: --sync-pr-comment requires --repo <owner/repo> and --pr-number <int>.",
            file=sys.stderr,
        )
        return 2
    if offline:
        print(
            f"[DRY-RUN] Would sync sticky PR lint comment on {repo_slug}#{args.pr_number} "
            f"(passed={report.passed}, errors={report.error_count}, warnings={report.warning_count})."
        )
        return 0

    token = common.resolve_github_token_for_repo(repo_slug, offline=False, fallback_env=True)
    if not token:
        print(
            "ERROR [AUTH]: Missing GitHub token for --sync-pr-comment "
            "(set GITHUB_TOKEN, GH_TOKEN, or TITAN_APP_ID + TITAN_APP_PRIVATE_KEY).",
            file=sys.stderr,
        )
        return 2

    try:
        action = sync_pr_lint_comment(
            repo_slug,
            int(args.pr_number),
            report,
            token,
            head_sha=str(args.head_sha or ""),
        )
    except Exception as exc:
        clean_err = common.scrub_secrets(str(exc), extra_literals=[token])
        print(f"ERROR [GITHUB-API]: {clean_err}", file=sys.stderr)
        return 1

    print(f"SYNC [LINT-COMMENT]: {action} on {repo_slug}#{args.pr_number}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.report_in is not None:
        report_path = Path(args.report_in)
        if not report_path.is_file():
            print(f"ERROR [INVALID-ARGS]: Report file not found: {args.report_in}", file=sys.stderr)
            return 2
        try:
            raw_report = json.loads(report_path.read_text(encoding="utf-8"))
            if not isinstance(raw_report, Mapping):
                raise ValueError("Report root must be a JSON object")
            loaded_report = LintReport.from_dict(raw_report)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"ERROR [INVALID-ARGS]: Invalid lint report JSON in {args.report_in}: {exc}", file=sys.stderr)
            return 2

        if args.json_out:
            common.atomic_write_text(
                Path(args.json_out),
                json.dumps(loaded_report.to_dict(), indent=2) + "\n",
            )
        _write_step_summaries(loaded_report, args.summary_out, dry_run=bool(args.dry_run))

        if args.sync_pr_comment:
            inferred_root: Path | None = None
            try:
                cfg_opt = common.load_config(args.config)
                inferred_root = cfg_opt.repo_root
            except Exception:
                inferred_root = None
            return _run_pr_comment_sync_cli(args, loaded_report, inferred_root)

        print(render_cli_report(loaded_report))
        if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true" and not args.dry_run:
            ann = render_github_annotations(loaded_report)
            if ann:
                print(ann)
        return 0 if loaded_report.passed else 1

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

    policy_warnings = _build_policy_warnings(
        config,
        diff_stats=diff_stats,
        branch=branch,
        created_at=created_at,
        pr_title=pr_title,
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

    if args.dry_run:
        for pw in policy_warnings:
            for out_ln in _format_cli_finding_lines(pw):
                print(out_ln)
        if not candidate_targets:
            dry_report = LintReport(
                passed=True,
                checked_files=(),
                policy_warnings=tuple(policy_warnings),
            )
            if args.json_out:
                common.atomic_write_text(
                    Path(args.json_out),
                    json.dumps(dry_report.to_dict(), indent=2) + "\n",
                )
            _write_step_summaries(dry_report, args.summary_out, dry_run=True)
            if args.sync_pr_comment:
                sync_rc = _run_pr_comment_sync_cli(args, dry_report, repo_root)
                if sync_rc != 0:
                    return sync_rc
            print("PASS [NO-RTL-CHANGES]: Zero non-deleted RTL files matched configured globs.")
            return 0

        hdl_ctx = discover_repo_hdl_context(repo_root, config.globs.rtl)
        for target_path, rel_posix in candidate_targets:
            inc_dirs = [target_path.parent, *hdl_ctx.include_dirs]
            lib_dirs = [target_path.parent, *hdl_ctx.library_dirs]
            v_cmd = build_verilator_command(config.tools.verilator, Path(rel_posix), inc_dirs, lib_dirs, [])
            y_cmd = build_yosys_command(config.tools.yosys, Path(rel_posix), inc_dirs, [])
            print(f"[DRY-RUN] Verilator: {' '.join(shlex.quote(tok) for tok in v_cmd)}")
            print(f"[DRY-RUN] Yosys:     {' '.join(shlex.quote(tok) for tok in y_cmd)}")

        dry_report = LintReport(
            passed=True,
            checked_files=tuple(rel for _, rel in candidate_targets),
            policy_warnings=tuple(policy_warnings),
        )
        if args.json_out:
            common.atomic_write_text(
                Path(args.json_out),
                json.dumps(dry_report.to_dict(), indent=2) + "\n",
            )
        _write_step_summaries(dry_report, args.summary_out, dry_run=True)
        if args.sync_pr_comment:
            sync_rc = _run_pr_comment_sync_cli(args, dry_report, repo_root)
            if sync_rc != 0:
                return sync_rc
        print(f"PASS [DRY-RUN]: Planned lint checks for {len(candidate_targets)} RTL file(s).")
        return 0

    report = evaluate_files_lint_report(
        config,
        repo_root,
        [ str(target_path) if not target_path.is_relative_to(repo_root) else rel_posix for target_path, rel_posix in candidate_targets ],
        diff_stats=diff_stats,
        branch=branch,
        created_at=created_at,
        pr_title=pr_title,
        require_eda=bool(args.require_eda),
    )

    if args.json_out:
        common.atomic_write_text(
            Path(args.json_out),
            json.dumps(report.to_dict(), indent=2) + "\n",
        )
    _write_step_summaries(report, args.summary_out, dry_run=False)

    print(render_cli_report(report))
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        ann = render_github_annotations(report)
        if ann:
            print(ann)

    if args.sync_pr_comment:
        sync_rc = _run_pr_comment_sync_cli(args, report, repo_root)
        if sync_rc != 0:
            return sync_rc

    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
