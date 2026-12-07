#!/usr/bin/env python3
"""Socratic architectural review gatekeeper with !dismiss audit logging and multi-turn rubric tracking."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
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

SOCRATIC_MARKER = common.SOCRATIC_MARKER
LINT_MARKER = common.LINT_MARKER
REVIEW_MARKER = common.REVIEW_MARKER
FINDING_MARKER_PREFIX = common.FINDING_MARKER_PREFIX

RUBRIC_ORDER: tuple[str, ...] = (
    "goal_link",
    "quantitative_ppa",
    "rejected_alternative",
    "corner_case_risks",
)

RUBRIC_DESCRIPTIONS: dict[str, str] = {
    "goal_link": "which project subsystem this module belongs to and what job it performs",
    "quantitative_ppa": "concrete numbers with units (such as bit-width, entry count, or cycle count) behind the design",
    "rejected_alternative": "one simpler or different design approach that was ruled out and why",
    "corner_case_risks": "how outputs behave during reset or when enable/ready inputs stay 0",
}

_SV_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_PORT_OR_IFACE_KW_RE = re.compile(r"\b(?:input|output|inout|interface|modport)\b")
_PARAM_KW_RE = re.compile(r"\b(?:parameter|localparam)\b")
_PACKAGE_DECL_RE = re.compile(r"\bpackage\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
_MODULE_OR_IFACE_DECL_RE = re.compile(r"\b(?:module|interface|package)\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
_PARAM_DECL_NAME_RE = re.compile(
    r"\b(?:parameter|localparam)\b(?:\s+(?:int|integer|logic|bit|byte|shortint|longint|signed|unsigned))*"
    r"(?:\s*\[[^\]]+\])?\s+([A-Za-z_][A-Za-z0-9_$]*)\b"
)
_PORT_DECL_NAME_RE = re.compile(
    r"\b(?:input|output|inout)\b"
    r"(?:\s+(?:wire|logic|reg|bit|signed|unsigned|var))*"
    r"(?:\s*\[[^\]]+\])?\s+([A-Za-z_][A-Za-z0-9_$]*)\b"
)
_SIG_DECL_NAME_RE = re.compile(
    r"\b(?:logic|wire|reg)\b(?:\s+(?:signed|unsigned))?(?:\s*\[[^\]]+\])?\s+([A-Za-z_][A-Za-z0-9_$]*)\b"
)

_DISMISS_LINE_RE = re.compile(r"^\s*!dismiss(?:$|\s+(.*))$", re.IGNORECASE)

_GOAL_KEYWORDS_RE = re.compile(
    r"\b(?:subsystem|milestone|tape-?out|adr-\d{1,4}|systolic\s+array|memory\s+hierarchy|"
    r"command\s+processor|architecture\s+goal|throughput\s+target|clock\s+target)\b",
    re.IGNORECASE,
)

_QUANT_UNIT_RE = re.compile(
    r"(?:"
    r"\b\d+(?:\.\d+)?`?\s*(?:-\s*)?(?:bits?|bytes?|kb|kib|mb|mib|entries|entry|wide|deep|depth|"
    r"stages?|cycles?|clks?|mhz|ghz|khz|ns|ps|um2|mm2|gates?|luts?|ffs?|flops?|regs?|"
    r"srams?|brams?|macs?|ops?|lanes?|words?|beats?|elements?|items?|slots?|ports?|channels?|banks?|"
    r"gb/s|gbps|mb/s|tb/s|mw|uw|w|%|db)\b"
    r"|\b\d+\s*[bB]\b"
    r"|\b(?:bit-?width|width|depth|size|entries|latency|delay|stages?)\s*(?:of|=|:|\bis\b)\s*`?\d+`?\b"
    r"|\b\d+\s*[x*\u00d7]\s*\d+\b"
    r"|\b2\s*\^\s*\d+\b"
    r"|\b\$?clog2\s*\(\s*\d+"
    r")",
    re.IGNORECASE,
)

_REJECTED_ALT_RE = re.compile(
    r"(?:"
    r"\brejected\b"
    r"|\binstead\s+of\b"
    r"|\brather\s+than\b"
    r"|\bruled\s+out\b"
    r"|\bchose\s+not\s+to\b"
    r"|\b(?:didn'?t|did\s+not|decided\s+not\s+to)\s+use\b"
    r"|\bavoided\b"
    r"|\bversus\b"
    r"|\bvs\.?\s+[A-Za-z0-9_`]"
    r"|\bchose\b[^.!?\n]{1,60}\bover\b"
    r"|\bwould\s+have\s+(?:added|cost|taken|caused|required|introduced)\b"
    r"|\bopted\s+against\b"
    r"|\bdiscarded\b"
    r"|\bcompared\s+(?:against|with|to)\b"
    r"|\btrade-?off\s+(?:against|between|versus|vs\.?)\b"
    r"|\balternative(?:s)?\s+(?:considered|evaluated|rejected|was|were|such\s+as|like)\b"
    r"|\bover\s+(?:a\s+|an\s+|the\s+|using\s+)?[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,2}\s+"
    r"(?:fifo|sram|lutram|ram|register|latch|mux|arbiter|pipeline|adder|multiplier|slice|tree|scheme|design|topology)\b"
    r")",
    re.IGNORECASE,
)

_CORNER_RESET_HAZARD_RE = re.compile(
    r"(?:"
    r"\b(?:rst_n|aresetn|reset_n|srst|reset)\b[^.!?\n]{0,120}"
    r"\b(?:clear|clears|cleared|flush|flushes|zero|zeroes|deassert|assert|recovery|active|mid-transfer|stall|idle|known|x-prop|holds?|outputs?|drives?|defaults?)\b"
    r"|\b(?:clear|clears|flush|flushes|zero|deassert|assert|resets?)\b[^.!?\n]{0,80}\b(?:rst_n|aresetn|reset_n|reset)\b"
    r"|\bwhen\s+`?[A-Za-z_][A-Za-z0-9_]*`?\s*(?:==\s*(?:0|1'b0|'0)|\bis\s+(?:`?0`?|low|false|deasserted|inactive))\b"
    r"|\b(?:holds?|defaults?\s+to|stays?|outputs?|drives?)\s+(?:`?0`?|zero|low|previous|last)\b"
    r"|\b(?:purely\s+)?combinational\b[^.!?\n]{0,80}\b(?:no\s+reset|stateless|default|else)\b"
    r"|\b(?:overflow|underflow|wrap-?around|saturat(?:e|es|ed|ion|ing)|guard\s+bits?|"
    r"backpressure\s+stall|alternating\s+ready|ready_in\s+stall|out_ready\s+stall|stall\s+every\s+cycle|"
    r"simultaneous\s+push\s+and\s+pop|full\s+depth|empty\s+to\s+full|dropped\s+beats?|double-count(?:ed|ing)?|"
    r"duplicate\s+beats?|deadlock|livelock|starvation|metastab(?:le|ility)|x-propagation|"
    r"corner\s+cases?|edge\s+cases?|boundary\s+conditions?)\b"
    r")",
    re.IGNORECASE,
)

_HTML_COMMENT_STRIP_RE = re.compile(r"<!--[\s\S]*?-->")
_RAW_RUBRIC_INNER = (
    r"(?<![A-Za-z0-9_$])\[\s*(?:GOAL[_ -]?LINK|QUANTITATIVE[_ -]?PPA|PPA[_ -]?MATH|"
    r"(?:REJECTED[_ -]?)?ALTERNATIVES?|CORNER[_ -]?CASES?(?:[_ -]?RISKS?)?|"
    r"SOCRATIC(?:[_ -]?REVIEW)?)\s*\]"
)
_RAW_RUBRIC_UNIT = (
    rf"(?:\(\s*{_RAW_RUBRIC_INNER}\s*\)|(`|\*{{1,2}}){_RAW_RUBRIC_INNER}\1|{_RAW_RUBRIC_INNER})"
)
_RAW_RUBRIC_TAG_RE = re.compile(
    rf"{_RAW_RUBRIC_INNER}[ \t]*:?[ \t]*",
    re.IGNORECASE,
)
_LEADING_RAW_RUBRIC_SPAN_RE = re.compile(
    rf"^[ \t]*(?:{_RAW_RUBRIC_UNIT}[ \t]*(?:[:\-\u2013\u2014]+[ \t]*)*)+",
    re.IGNORECASE,
)
_RAW_RUBRIC_SPAN_RE = re.compile(
    rf"[ \t]*(?:{_RAW_RUBRIC_UNIT}[ \t]*:?[ \t]*)+",
    re.IGNORECASE,
)
_LEADING_RUBRIC_TAG_RE = re.compile(
    r"^\s*\[[A-Z][A-Z0-9 _&-]{1,31}\]\s*(?:[:\-\u2013\u2014]+\s*)*",
    re.IGNORECASE,
)
_FINDING_ID_EXTRACT_RE = re.compile(r"<!--\s*titan-finding:([^\s>]+)\s*-->")
_DIFF_HUNK_LINE_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ALWAYS_KW_RE = re.compile(r"\b(always_comb|always_ff|always_latch|always)\b")
_BEGIN_END_TOKEN_RE = re.compile(r"\b(begin|end)\b")
_SUBSYSTEM_STOPWORDS = frozenset({"and", "the", "for", "with", "from", "into"})
_KNOWN_THIRD_PARTY_BOT_LOGINS = frozenset({
    "sourcery-ai",
    "sourcery-ai[bot]",
    "dependabot",
    "dependabot[bot]",
    "renovate",
    "renovate[bot]",
    "codecov",
    "codecov[bot]",
    "sonarcloud",
    "sonarcloud[bot]",
    "copilot",
    "copilot[bot]",
    "github-copilot[bot]",
})

_RESERVED_IDENT_NAMES = frozenset({
    "logic", "wire", "reg", "bit", "byte", "int", "integer", "signed", "unsigned",
    "input", "output", "inout", "parameter", "localparam", "module", "interface",
    "package", "modport", "always_ff", "always_comb", "posedge", "negedge", "begin", "end",
})


@dataclass(frozen=True)
class PRComment:
    author: str
    body: str
    is_bot: bool
    created_at: str | None = None
    comment_id: int | None = None
    in_reply_to_id: int | None = None
    path: str = ""
    line: int | None = None
    source: str = "issue"

    @property
    def is_titan_socratic(self) -> bool:
        return common.SOCRATIC_MARKER in self.body

    @property
    def is_titan_lint(self) -> bool:
        return common.LINT_MARKER in self.body


@dataclass(frozen=True)
class DiffFilePatch:
    old_path: str | None
    new_path: str | None
    is_deleted: bool
    added_lines: tuple[str, ...]
    removed_lines: tuple[str, ...]

    @property
    def effective_path(self) -> str:
        return self.new_path or self.old_path or ""

    @property
    def changed_line_count(self) -> int:
        return len(self.added_lines) + len(self.removed_lines)


@dataclass(frozen=True)
class DiffAnalysis:
    patches: list[DiffFilePatch]
    non_deleted_rtl_files: list[str]
    all_changed_rtl_files: list[str]
    rtl_changed_lines: int
    modifies_ports_or_ifaces: bool
    modifies_parameters: bool
    modifies_pkg: bool
    exceeds_line_threshold: bool
    modules: list[str]
    parameters: list[str]
    signals: list[str]
    module_anchors: dict[str, tuple[str, int, int]] = field(default_factory=dict)
    always_anchors: list[tuple[str, int, int, str]] = field(default_factory=list)

    @property
    def primary_rtl_file(self) -> str:
        if self.non_deleted_rtl_files:
            return self.non_deleted_rtl_files[0]
        if self.all_changed_rtl_files:
            return self.all_changed_rtl_files[0]
        return ""

    @property
    def triggers_socratic(self) -> bool:
        return bool(self.non_deleted_rtl_files) and (
            self.modifies_ports_or_ifaces
            or self.modifies_parameters
            or self.modifies_pkg
            or self.exceeds_line_threshold
        )


@dataclass(frozen=True)
class SocraticOutcome:
    status: str
    question: str = ""
    missing_rubrics: list[str] = field(default_factory=list)
    dismissal_record: dict[str, Any] | None = None
    message: str = ""
    focus_rubric: str = ""


def _unescape_git_quoted_path(inner: str) -> str:
    out = bytearray()
    i = 0
    n = len(inner)
    escape_map = {
        "a": 0x07,
        "b": 0x08,
        "f": 0x0C,
        "n": 0x0A,
        "r": 0x0D,
        "t": 0x09,
        "v": 0x0B,
        "\\": ord("\\"),
        '"': ord('"'),
    }
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt in escape_map:
                out.append(escape_map[nxt])
                i += 2
                continue
            if (
                i + 3 < n
                and nxt in "01234567"
                and inner[i + 2] in "01234567"
                and inner[i + 3] in "01234567"
            ):
                out.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
            out.extend(nxt.encode("utf-8"))
            i += 2
            continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _extract_leading_quoted_token(text: str) -> tuple[str, str] | None:
    stripped = text.lstrip()
    if not stripped.startswith('"'):
        return None
    i = 1
    n = len(stripped)
    while i < n:
        ch = stripped[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            return stripped[: i + 1], stripped[i + 1 :]
        i += 1
    return None


def _clean_diff_path(raw_token: str, *, strip_ab_prefix: bool = True) -> str | None:
    stripped = raw_token.strip()
    if not stripped:
        return None
    quoted = _extract_leading_quoted_token(stripped)
    if quoted is not None:
        token = _unescape_git_quoted_path(quoted[0][1:-1])
    else:
        token = stripped.split("\t", 1)[0].strip()
    if not token or token == "/dev/null":
        return None
    if strip_ab_prefix and token.startswith(("a/", "b/")):
        token = token[2:]
    norm = common.normalize_rel_posix_path(token)
    return norm or None


def _parse_diff_git_header_paths(line: str) -> tuple[str | None, str | None]:
    if not line.startswith("diff --git "):
        return (None, None)
    rest = line[len("diff --git ") :].strip()
    if not rest:
        return (None, None)

    first_quoted = _extract_leading_quoted_token(rest)
    if first_quoted is not None:
        tok1, rem = first_quoted
        old_p = _clean_diff_path(tok1, strip_ab_prefix=True)
        new_p = _clean_diff_path(rem, strip_ab_prefix=True) if rem.strip() else None
        return (old_p, new_p)

    second_quoted = re.search(r'\s+("(?:\\.|[^"\\])*")\s*$', rest)
    if second_quoted is not None:
        tok1 = rest[: second_quoted.start()].strip()
        tok2 = second_quoted.group(1)
        return (
            _clean_diff_path(tok1, strip_ab_prefix=True),
            _clean_diff_path(tok2, strip_ab_prefix=True),
        )

    if rest.startswith("a/") and " b/" in rest:
        if len(rest) % 2 == 1:
            mid = len(rest) // 2
            if rest[mid] == " " and rest[:mid].startswith("a/") and rest[mid + 1 :] == f"b/{rest[2:mid]}":
                sym_p = _clean_diff_path(rest[:mid], strip_ab_prefix=True)
                return (sym_p, sym_p)
        split_idx = rest.find(" b/")
        tok1 = rest[:split_idx]
        tok2 = rest[split_idx + 1 :]
        return (
            _clean_diff_path(tok1, strip_ab_prefix=True),
            _clean_diff_path(tok2, strip_ab_prefix=True),
        )

    parts = rest.split()
    if len(parts) >= 2:
        return (
            _clean_diff_path(parts[0], strip_ab_prefix=True),
            _clean_diff_path(parts[1], strip_ab_prefix=True),
        )
    return (None, None)


def parse_unified_diff(diff_text: str) -> list[DiffFilePatch]:
    patches: list[DiffFilePatch] = []
    old_path: str | None = None
    new_path: str | None = None
    is_deleted = False
    added: list[str] = []
    removed: list[str] = []
    in_file = False
    in_hunk = False

    def flush_current() -> None:
        nonlocal old_path, new_path, is_deleted, added, removed, in_file, in_hunk
        if in_file and (old_path is not None or new_path is not None):
            patches.append(
                DiffFilePatch(
                    old_path=old_path,
                    new_path=new_path,
                    is_deleted=is_deleted,
                    added_lines=tuple(added),
                    removed_lines=tuple(removed),
                )
            )
        old_path = None
        new_path = None
        is_deleted = False
        added = []
        removed = []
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

        if not in_hunk and line.startswith(("rename from ", "copy from ")):
            in_file = True
            parsed_from = _clean_diff_path(line.split(" from ", 1)[1], strip_ab_prefix=False)
            if parsed_from is not None:
                old_path = parsed_from
            continue

        if not in_hunk and line.startswith(("rename to ", "copy to ")):
            in_file = True
            parsed_to = _clean_diff_path(line.split(" to ", 1)[1], strip_ab_prefix=False)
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
            if not in_file or (old_path is not None and (added or removed)):
                flush_current()
                in_file = True
            parsed_old = _clean_diff_path(line[4:], strip_ab_prefix=True)
            if parsed_old is not None:
                old_path = parsed_old
            continue

        if not in_hunk and line.startswith("+++ "):
            in_file = True
            raw_target = line[4:].split("\t", 1)[0].strip().strip('"')
            if raw_target == "/dev/null":
                is_deleted = True
                new_path = None
            else:
                new_path = _clean_diff_path(line[4:], strip_ab_prefix=True)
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
                old_path = _clean_diff_path(line[4:])
                continue
            if line.startswith("\\ No newline at end of file"):
                continue
            if line.startswith("+"):
                added.append(line[1:])
            elif line.startswith("-"):
                removed.append(line[1:])

    flush_current()
    return patches


def _append_unique(target: list[str], seen: set[str], candidate: str) -> None:
    cleaned = candidate.strip()
    if not cleaned or cleaned.lower() in _RESERVED_IDENT_NAMES:
        return
    if cleaned not in seen:
        seen.add(cleaned)
        target.append(cleaned)


def _strip_sv_comments_preserving_lines(lines: Sequence[str]) -> list[str]:
    cleaned_lines: list[str] = []
    in_block_comment = False
    for raw_line in lines:
        out_chars: list[str] = []
        i = 0
        n = len(raw_line)
        while i < n:
            if in_block_comment:
                end_idx = raw_line.find("*/", i)
                if end_idx < 0:
                    i = n
                else:
                    in_block_comment = False
                    out_chars.append(" ")
                    i = end_idx + 2
            else:
                if i + 1 < n and raw_line[i] == "/" and raw_line[i + 1] == "/":
                    break
                if i + 1 < n and raw_line[i] == "/" and raw_line[i + 1] == "*":
                    in_block_comment = True
                    out_chars.append(" ")
                    i += 2
                else:
                    out_chars.append(raw_line[i])
                    i += 1
        cleaned_lines.append("".join(out_chars))
    return cleaned_lines


def _extract_rtl_diff_anchors(
    diff_text: str,
    config: common.TitanConfig,
) -> tuple[dict[str, tuple[str, int, int]], list[tuple[str, int, int, str]]]:
    if not diff_text.strip():
        return {}, []

    module_anchors: dict[str, tuple[str, int, int]] = {}
    added_always: list[tuple[str, int, int, str]] = []
    context_always: list[tuple[str, int, int, str]] = []

    cur_path: str | None = None
    is_deleted = False
    in_hunk = False
    cur_right = 0
    old_rem = 0
    new_rem = 0
    hunk_rows: list[tuple[int, str, bool]] = []

    def flush_hunk() -> None:
        nonlocal in_hunk, cur_right, old_rem, new_rem, hunk_rows
        if (
            in_hunk
            and cur_path
            and not is_deleted
            and hunk_rows
            and common.matches_globs(cur_path, config.globs.rtl)
        ):
            rel_path = common.normalize_rel_posix_path(cur_path)
            stripped_rows = _strip_sv_comments_preserving_lines([r[1] for r in hunk_rows])
            total_rows = len(hunk_rows)

            for idx, (ln_no, _raw_txt, _is_add) in enumerate(hunk_rows):
                clean_txt = stripped_rows[idx]
                mod_m = _MODULE_OR_IFACE_DECL_RE.search(clean_txt)
                if mod_m:
                    mod_name = mod_m.group(1).strip()
                    if (
                        mod_name
                        and mod_name.lower() not in _RESERVED_IDENT_NAMES
                        and mod_name not in module_anchors
                    ):
                        end_ln = ln_no
                        max_j = min(total_rows - 1, idx + 25)
                        for j in range(idx, max_j + 1):
                            seg = stripped_rows[j][mod_m.start() :] if j == idx else stripped_rows[j]
                            if ";" in seg:
                                end_ln = hunk_rows[j][0]
                                break
                            if j > idx and re.search(
                                r"\b(?:endmodule|endinterface|endpackage|always_comb|always_ff|always_latch|always|assign)\b",
                                seg,
                            ):
                                end_ln = hunk_rows[j - 1][0]
                                break
                        if end_ln - ln_no > 14:
                            end_ln = ln_no + 14
                        module_anchors[mod_name] = (rel_path, ln_no, max(ln_no, end_ln))

                alw_m = _ALWAYS_KW_RE.search(clean_txt)
                if alw_m:
                    kw = alw_m.group(1)
                    end_ln = ln_no
                    depth = 0
                    saw_begin = False
                    has_added = False
                    max_j = min(total_rows - 1, idx + 30)
                    for j in range(idx, max_j + 1):
                        if hunk_rows[j][2]:
                            has_added = True
                        seg = stripped_rows[j][alw_m.start() :] if j == idx else stripped_rows[j]
                        for tok_m in _BEGIN_END_TOKEN_RE.finditer(seg):
                            if tok_m.group(1) == "begin":
                                depth += 1
                                saw_begin = True
                            else:
                                depth -= 1
                        if saw_begin and depth <= 0:
                            end_ln = hunk_rows[j][0]
                            break
                        if not saw_begin and ";" in seg:
                            end_ln = hunk_rows[j][0]
                            break
                    else:
                        end_ln = hunk_rows[min(total_rows - 1, idx + 10)][0]
                    if end_ln - ln_no > 25:
                        end_ln = ln_no + 25
                    anchor_entry = (rel_path, ln_no, max(ln_no, end_ln), kw)
                    if has_added:
                        added_always.append(anchor_entry)
                    else:
                        context_always.append(anchor_entry)

        in_hunk = False
        cur_right = 0
        old_rem = 0
        new_rem = 0
        hunk_rows = []

    raw_lines = diff_text.splitlines()
    total_lines = len(raw_lines)
    for idx, line in enumerate(raw_lines):
        if line.startswith("diff --git "):
            flush_hunk()
            _old_p, cur_path = _parse_diff_git_header_paths(line)
            is_deleted = False
            continue

        if (
            line.startswith("--- ")
            and idx + 1 < total_lines
            and raw_lines[idx + 1].startswith("+++ ")
            and (
                not in_hunk
                or (old_rem <= 0 and new_rem <= 0)
                or raw_lines[idx + 1].startswith(("+++ b/", "+++ /dev/null", '+++ "b/', '+++ "/dev/null"'))
            )
        ):
            was_in_hunk = in_hunk
            flush_hunk()
            if was_in_hunk:
                cur_path = None
            is_deleted = False
            continue

        if not in_hunk and line.startswith("deleted file mode"):
            is_deleted = True
            cur_path = None
            continue

        if not in_hunk and line.startswith(("rename to ", "copy to ")):
            parsed_dest = _clean_diff_path(line.split(" to ", 1)[1], strip_ab_prefix=False)
            if parsed_dest is not None:
                cur_path = parsed_dest
                is_deleted = False
            continue

        if not in_hunk and line.startswith("+++ "):
            raw_target = line[4:].split("\t", 1)[0].strip().strip('"')
            if raw_target == "/dev/null":
                is_deleted = True
                cur_path = None
            else:
                parsed_new = _clean_diff_path(line[4:], strip_ab_prefix=True)
                if parsed_new is not None:
                    cur_path = parsed_new
                    is_deleted = False
            continue

        if line.startswith("@@ "):
            m_hunk = _DIFF_HUNK_LINE_RE.match(line)
            if m_hunk is not None:
                flush_hunk()
                in_hunk = True
                old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                cur_right = int(m_hunk.group(3))
                new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
                continue

        if in_hunk:
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                if cur_right >= 1:
                    hunk_rows.append((cur_right, line[1:], True))
                cur_right += 1
                new_rem -= 1
            elif line.startswith("-"):
                old_rem -= 1
            elif line.startswith(" ") or (line == "" and old_rem > 0 and new_rem > 0):
                if cur_right >= 1:
                    hunk_rows.append((cur_right, line[1:] if line.startswith(" ") else "", False))
                cur_right += 1
                old_rem -= 1
                new_rem -= 1

    flush_hunk()
    return module_anchors, [*added_always, *context_always]


def analyze_rtl_diff(
    diff_text: str,
    config: common.TitanConfig,
    fallback_files: Sequence[str] = (),
) -> DiffAnalysis:
    patches = parse_unified_diff(diff_text) if diff_text.strip() else []
    non_deleted_rtl: list[str] = []
    all_rtl: list[str] = []
    seen_non_del: set[str] = set()
    seen_all: set[str] = set()

    rtl_changed_lines = 0
    modifies_ports_or_ifaces = False
    modifies_parameters = False
    modifies_pkg = False

    modules: list[str] = []
    seen_modules: set[str] = set()
    parameters: list[str] = []
    seen_params: set[str] = set()
    signals: list[str] = []
    seen_signals: set[str] = set()

    for patch in patches:
        eff = common.normalize_rel_posix_path(patch.effective_path) if patch.effective_path else ""
        if eff and common.matches_globs(eff, config.globs.rtl):
            if eff not in seen_all:
                seen_all.add(eff)
                all_rtl.append(eff)

        if patch.is_deleted or not patch.new_path:
            continue

        rel_new = common.normalize_rel_posix_path(patch.new_path)
        if not common.matches_globs(rel_new, config.globs.rtl):
            continue

        if rel_new not in seen_non_del:
            seen_non_del.add(rel_new)
            non_deleted_rtl.append(rel_new)

        rtl_changed_lines += patch.changed_line_count
        fname_lower = Path(rel_new).name.lower()
        if fname_lower.endswith(("_pkg.sv", "_pkg.v", "_pkg.svh")):
            modifies_pkg = True

        changed_text = "\n".join([*patch.added_lines, *patch.removed_lines])
        stripped_code = _SV_COMMENT_RE.sub(" ", changed_text)

        if _PORT_OR_IFACE_KW_RE.search(stripped_code):
            modifies_ports_or_ifaces = True
        if _PARAM_KW_RE.search(stripped_code):
            modifies_parameters = True
        if _PACKAGE_DECL_RE.search(stripped_code):
            modifies_pkg = True

        for mod_m in _MODULE_OR_IFACE_DECL_RE.finditer(stripped_code):
            _append_unique(modules, seen_modules, mod_m.group(1))
        for param_m in _PARAM_DECL_NAME_RE.finditer(stripped_code):
            _append_unique(parameters, seen_params, param_m.group(1))
        for port_m in _PORT_DECL_NAME_RE.finditer(stripped_code):
            _append_unique(signals, seen_signals, port_m.group(1))
        for sig_m in _SIG_DECL_NAME_RE.finditer(stripped_code):
            _append_unique(signals, seen_signals, sig_m.group(1))

        stem = Path(rel_new).stem
        if stem and stem not in seen_modules:
            _append_unique(modules, seen_modules, stem)

    if not patches and fallback_files:
        for raw_f in fallback_files:
            rel_f = common.normalize_rel_posix_path(raw_f)
            if common.matches_globs(rel_f, config.globs.rtl):
                if rel_f not in seen_all:
                    seen_all.add(rel_f)
                    all_rtl.append(rel_f)
                if rel_f not in seen_non_del:
                    seen_non_del.add(rel_f)
                    non_deleted_rtl.append(rel_f)
                if Path(rel_f).name.lower().endswith(("_pkg.sv", "_pkg.v", "_pkg.svh")):
                    modifies_pkg = True
                _append_unique(modules, seen_modules, Path(rel_f).stem)

    exceeds_line_threshold = rtl_changed_lines > config.thresholds.socratic_rtl_lines
    module_anchors, always_anchors = _extract_rtl_diff_anchors(diff_text, config)

    return DiffAnalysis(
        patches=patches,
        non_deleted_rtl_files=non_deleted_rtl,
        all_changed_rtl_files=all_rtl,
        rtl_changed_lines=rtl_changed_lines,
        modifies_ports_or_ifaces=modifies_ports_or_ifaces,
        modifies_parameters=modifies_parameters,
        modifies_pkg=modifies_pkg,
        exceeds_line_threshold=exceeds_line_threshold,
        modules=modules,
        parameters=parameters,
        signals=signals,
        module_anchors=module_anchors,
        always_anchors=always_anchors,
    )


def _has_titan_bot_marker(body: str) -> bool:
    return (
        common.SOCRATIC_MARKER in body
        or common.LINT_MARKER in body
        or common.REVIEW_MARKER in body
        or common.FINDING_MARKER_PREFIX in body
    )


def _coerce_optional_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str) and val.strip().isdigit():
        parsed = int(val.strip())
        return parsed if parsed > 0 else None
    return None


def parse_comment_entry(raw_entry: Any, default_author: str = "") -> PRComment:
    if isinstance(raw_entry, PRComment):
        return raw_entry
    if isinstance(raw_entry, str):
        body = raw_entry
        author = default_author.strip() or "contributor"
        is_bot = (
            _has_titan_bot_marker(body)
            or author.lower() in {"github-actions[bot]", "github-actions"}
            or author.lower().endswith("[bot]")
        )
        return PRComment(author=author, body=body, is_bot=is_bot, created_at=None)

    if isinstance(raw_entry, dict):
        user_obj = raw_entry.get("user") if isinstance(raw_entry.get("user"), dict) else {}
        raw_author = (
            raw_entry.get("author")
            or user_obj.get("login")
            or raw_entry.get("login")
            or default_author
            or "contributor"
        )
        author = str(raw_author).strip() or "contributor"
        user_type = str(
            raw_entry.get("user_type")
            or user_obj.get("type")
            or raw_entry.get("role")
            or ""
        ).strip()
        body = str(raw_entry.get("body") if raw_entry.get("body") is not None else raw_entry.get("text", ""))
        created_raw = (
            raw_entry.get("created_at")
            or raw_entry.get("submitted_at")
            or raw_entry.get("timestamp")
        )
        created_at = str(created_raw).strip() if isinstance(created_raw, str) and str(created_raw).strip() else None
        comment_id = _coerce_optional_int(raw_entry.get("id"))
        if comment_id is None:
            comment_id = _coerce_optional_int(raw_entry.get("comment_id"))
        in_reply_to_id = _coerce_optional_int(raw_entry.get("in_reply_to_id"))
        raw_path = raw_entry.get("path")
        path = (
            common.normalize_rel_posix_path(raw_path)
            if isinstance(raw_path, str) and raw_path.strip()
            else ""
        )
        line = _coerce_optional_int(raw_entry.get("line"))
        if line is None:
            line = _coerce_optional_int(raw_entry.get("original_line"))
        raw_source = raw_entry.get("_source") or raw_entry.get("source") or "issue"
        source = str(raw_source).strip() or "issue"
        is_bot = bool(
            raw_entry.get("is_bot") is True
            or user_type.lower() == "bot"
            or author.lower() in {"github-actions[bot]", "github-actions"}
            or author.lower().endswith("[bot]")
            or _has_titan_bot_marker(body)
        )
        return PRComment(
            author=author,
            body=body,
            is_bot=is_bot,
            created_at=created_at,
            comment_id=comment_id,
            in_reply_to_id=in_reply_to_id,
            path=path,
            line=line,
            source=source,
        )

    raise ValueError(f"Unsupported PR comment entry: {raw_entry!r}")


def partition_comments(
    comments: Sequence[PRComment],
) -> tuple[list[PRComment], list[PRComment]]:
    bot_comments: list[PRComment] = []
    human_comments: list[PRComment] = []
    for item in comments:
        if item.is_bot:
            bot_comments.append(item)
        else:
            human_comments.append(item)
    return bot_comments, human_comments


def _iter_unfenced_lines(markdown_text: str) -> list[str]:
    unfenced: list[str] = []
    active_fence_char = ""
    active_fence_len = 0
    for raw_line in markdown_text.splitlines():
        m_fence = _FENCE_OPEN_RE.match(raw_line)
        if not active_fence_char:
            if m_fence is not None:
                fence_run = m_fence.group(1)
                info_str = m_fence.group(2) or ""
                f_char = fence_run[0]
                if f_char == "~" or "`" not in info_str:
                    active_fence_char = f_char
                    active_fence_len = len(fence_run)
                    continue
            unfenced.append(raw_line)
        else:
            if m_fence is not None:
                fence_run = m_fence.group(1)
                trailing = m_fence.group(2) or ""
                if (
                    fence_run[0] == active_fence_char
                    and len(fence_run) >= active_fence_len
                    and not trailing.strip()
                ):
                    active_fence_char = ""
                    active_fence_len = 0
    return unfenced


def scan_dismiss_directive(
    human_comments: Sequence[PRComment],
    fallback_author: str,
) -> tuple[str, tuple[str, str, str | None] | None]:
    """Scan human comments for !dismiss directives outside fenced code blocks.

    Returns ("valid", (author, reason, created_at)), ("empty_reason", None), or ("none", None).
    """
    latest_valid: tuple[int, str, str, str | None] | None = None
    latest_bare_idx = -1

    for idx, comment in enumerate(human_comments):
        for raw_line in _iter_unfenced_lines(comment.body):
            match = _DISMISS_LINE_RE.match(raw_line)
            if not match:
                continue
            reason = (match.group(1) or "").strip()
            if reason:
                resolved_author = comment.author.strip() if comment.author.strip() else fallback_author.strip()
                latest_valid = (
                    idx,
                    resolved_author or "contributor",
                    reason,
                    comment.created_at,
                )
            else:
                latest_bare_idx = idx

    if latest_valid is not None and latest_valid[0] >= latest_bare_idx:
        _, author, reason, created_at = latest_valid
        return "valid", (author, reason, created_at)
    if latest_bare_idx >= 0:
        return "empty_reason", None
    return "none", None


def _matches_goal_rubric(text: str, config: common.TitanConfig) -> bool:
    lowered = text.lower()
    milestone_lower = config.target_milestone.strip().lower()
    if milestone_lower and milestone_lower in lowered:
        return True
    milestone_head = milestone_lower.split()[0] if milestone_lower else ""
    if len(milestone_head) >= 4 and milestone_head in lowered:
        return True

    for sub in config.subsystems:
        sub_lower = sub.strip().lower()
        if not sub_lower:
            continue
        if sub_lower in lowered:
            return True
        compact = re.sub(r"\s*/\s*", "/", sub_lower)
        if compact in lowered:
            return True
        spaced = re.sub(r"[/\-]+", " ", sub_lower)
        spaced = re.sub(r"\s+", " ", spaced).strip()
        if len(spaced) >= 5 and spaced in lowered:
            return True
        for word_tok in re.findall(r"[a-z0-9]{3,}", sub_lower):
            if word_tok not in _SUBSYSTEM_STOPWORDS and re.search(rf"\b{re.escape(word_tok)}\b", lowered):
                return True

    return bool(_GOAL_KEYWORDS_RE.search(text))


def evaluate_rubrics(contributor_text: str, config: common.TitanConfig) -> list[str]:
    cleaned_lines = [
        line
        for line in contributor_text.splitlines()
        if not _DISMISS_LINE_RE.match(line)
    ]
    corpus = "\n".join(cleaned_lines).strip()
    if not corpus:
        return list(RUBRIC_ORDER)

    missing: list[str] = []
    if not _matches_goal_rubric(corpus, config):
        missing.append("goal_link")
    if not _QUANT_UNIT_RE.search(corpus):
        missing.append("quantitative_ppa")
    if not _REJECTED_ALT_RE.search(corpus):
        missing.append("rejected_alternative")
    if not _CORNER_RESET_HAZARD_RE.search(corpus):
        missing.append("corner_case_risks")
    return missing


def _replace_raw_rubric_span(match: re.Match[str]) -> str:
    line = match.string
    start = match.start()
    end = match.end()
    if start == 0 or end == len(line):
        return ""
    prev_ch = line[start - 1]
    next_ch = line[end]
    is_after_open = prev_ch in "([{" or (prev_ch in "`\"'" and line[start] not in " \t")
    is_before_close = next_ch in ",.;?!)]}" or (next_ch in "`\"'" and line[end - 1] not in " \t")
    if is_after_open or is_before_close:
        return ""
    return " "


def _strip_raw_rubric_tags_from_plain_line(raw_line: str) -> str:
    had_leading = bool(_LEADING_RAW_RUBRIC_SPAN_RE.match(raw_line))
    working = _LEADING_RAW_RUBRIC_SPAN_RE.sub("", raw_line) if had_leading else raw_line
    if _RAW_RUBRIC_TAG_RE.search(working):
        working = _RAW_RUBRIC_SPAN_RE.sub(_replace_raw_rubric_span, working)
    cleaned = working.strip()
    if had_leading and cleaned:
        cleaned = common._capitalize_first_sentence(cleaned)
    return cleaned


def strip_raw_rubric_tags(text: str) -> str:
    if not isinstance(text, str) or not text or not _RAW_RUBRIC_TAG_RE.search(text):
        return text
    out_lines: list[str] = []
    for raw_line in text.splitlines():
        stripped_line = raw_line.strip()
        if not stripped_line:
            out_lines.append(raw_line)
            continue
        if (
            stripped_line.startswith("<!--") and stripped_line.endswith("-->")
        ) or not _HTML_COMMENT_STRIP_RE.sub("", stripped_line).strip():
            out_lines.append(raw_line)
            continue
        if not _RAW_RUBRIC_TAG_RE.search(raw_line):
            out_lines.append(raw_line)
            continue
        if "<!--" in raw_line and "-->" in raw_line:
            segments = re.split(r"(<!--[\s\S]*?-->)", raw_line)
            rebuilt_parts: list[str] = []
            for seg in segments:
                if not seg:
                    continue
                if seg.startswith("<!--") and seg.endswith("-->"):
                    rebuilt_parts.append(seg)
                else:
                    cleaned_seg = _strip_raw_rubric_tags_from_plain_line(seg)
                    if cleaned_seg:
                        rebuilt_parts.append(cleaned_seg)
            cleaned_line = " ".join(rebuilt_parts).strip()
        else:
            cleaned_line = _strip_raw_rubric_tags_from_plain_line(raw_line)
        if cleaned_line:
            out_lines.append(cleaned_line)
    return "\n".join(out_lines)


def _normalize_question_for_dedup(text: str) -> str:
    without_comments = _HTML_COMMENT_STRIP_RE.sub(" ", text).strip()
    without_rubric = strip_raw_rubric_tags(without_comments)
    without_tag = _LEADING_RUBRIC_TAG_RE.sub("", without_rubric)
    return re.sub(r"\s+", " ", without_tag).strip().lower()


def _format_ident_list(
    items: Sequence[str],
    limit: int = 3,
    fallback: str = "its ports and parameters",
    *,
    code: bool = False,
) -> str:
    picked = [
        (f"`{item}`" if code else item)
        for item in items[:limit]
        if item
    ]
    if not picked:
        return fallback
    if len(picked) == 1:
        return picked[0]
    if len(picked) == 2:
        return f"{picked[0]} and {picked[1]}"
    return f"{', '.join(picked[:-1])}, and {picked[-1]}"


def _prioritize_signals(signals: Sequence[str], *, prefer_datapath: bool = False) -> list[str]:
    clock_names = {"clk", "clock", "i_clk", "clk_i"}
    reset_names = {"rst", "rst_n", "reset", "reset_n", "aresetn", "srst"}
    if prefer_datapath:
        primary = [s for s in signals if s.lower() not in clock_names and s.lower() not in reset_names]
        secondary = [s for s in signals if s.lower() in reset_names]
        clocks = [s for s in signals if s.lower() in clock_names]
        return [*primary, *secondary, *clocks]
    non_clocks = [s for s in signals if s.lower() not in clock_names]
    clocks = [s for s in signals if s.lower() in clock_names]
    return [*non_clocks, *clocks]


def _build_deterministic_question(
    rubric: str,
    diff_analysis: DiffAnalysis,
    config: common.TitanConfig,
    *,
    variant: int = 0,
) -> str:
    mod_label = f"`{diff_analysis.modules[0]}`" if diff_analysis.modules else "this module"
    subsystems_preview = ", ".join(config.subsystems[:6]) or "project subsystems"
    datapath_sigs = _prioritize_signals(diff_analysis.signals, prefer_datapath=True)
    hazard_sigs = _prioritize_signals(diff_analysis.signals, prefer_datapath=False)
    param_list = _format_ident_list(
        diff_analysis.parameters,
        limit=2,
        fallback="its parameters",
        code=True,
    )
    param_or_sig = _format_ident_list(
        [*diff_analysis.parameters[:2], *datapath_sigs[:2]],
        limit=3,
        fallback="its ports and parameters",
        code=True,
    )
    sig_ref = _format_ident_list(
        hazard_sigs,
        limit=3,
        fallback=param_or_sig,
        code=True,
    )

    if variant == 0:
        if rubric == "goal_link":
            raw = (
                f"Which {config.project_name} subsystem does {mod_label} belong to ({subsystems_preview}), "
                f"and what concrete job does it perform there? Reply in this PR naming one subsystem from "
                f"that list and what {mod_label} connects or computes, or reply `!dismiss <reason>` if this is a test PR."
            )
        elif rubric == "quantitative_ppa":
            if diff_analysis.parameters:
                raw = (
                    f"Why did you choose the specific values for {param_list} in {mod_label}? "
                    f"Reply with at least one concrete number and unit (for example, `16 bits`, `4 entries`, "
                    f"or `1 cycle`) explaining that choice, or reply `!dismiss <reason>` to skip."
                )
            else:
                raw = (
                    f"What bit-width, entry count, or cycle delay does {mod_label} use on {param_or_sig}, "
                    f"and why? Reply with at least one concrete number and unit (for example, `16 bits`, "
                    f"`4 entries`, or `1 cycle`), or reply `!dismiss <reason>` to skip."
                )
        elif rubric == "rejected_alternative":
            raw = (
                f"What simpler or different design did you rule out for {mod_label} on {param_or_sig}, and why? "
                f"Reply using `instead of` or `ruled out` (for example, `used a 2-stage register instead of a "
                f"single combinational block to avoid long delay`), or reply `!dismiss <reason>` to skip."
            )
        else:
            raw = (
                f"What happens to {sig_ref} in {mod_label} during reset or when an enable or ready input stays `0`? "
                f"Reply describing the exact reset or idle output behavior (for example, `when load_en is 0, "
                f"data_out holds 0` or `rst_n clears count_q to 0`), or reply `!dismiss <reason>` to skip."
            )
    else:
        if rubric == "goal_link":
            raw = (
                f"Which listed {config.project_name} subsystem ({subsystems_preview}) owns {mod_label}, "
                f"and what data or control path does it handle? Reply naming one subsystem from ({subsystems_preview}) "
                f"(for example, `belongs to Memory / Buffers to queue incoming words`), or reply `!dismiss <reason>` to skip."
            )
        elif rubric == "quantitative_ppa":
            raw = (
                f"We still need one concrete number with a unit explaining {param_or_sig} in {mod_label}. "
                f"Reply with the chosen width, entry count, or cycle count (for example, `8 bits wide` or `2 cycles`), "
                f"or reply `!dismiss <reason>` to skip."
            )
        elif rubric == "rejected_alternative":
            raw = (
                f"We still need one alternative design you decided not to use for {mod_label} on {param_or_sig}. "
                f"Reply stating what you ruled out and why (for example, `ruled out a plain wire instead of a "
                f"register because outputs must hold steady`), or reply `!dismiss <reason>` to skip."
            )
        else:
            raw = (
                f"We still need the reset or idle behavior for {sig_ref} in {mod_label}. "
                f"Reply stating what {sig_ref} drives during reset or when enable or ready is `0` "
                f"(for example, `defaults to 0 when load_en is low`), or reply `!dismiss <reason>` to skip."
            )

    return common.enforce_anti_ai_voice(raw, max_sentences=3)


def _select_focus_rubric_and_variant(
    missing_rubrics: Sequence[str],
    diff_analysis: DiffAnalysis,
    config: common.TitanConfig,
    prior_set: set[str],
) -> tuple[str, int]:
    chosen_rubric = missing_rubrics[0]
    for rubric in missing_rubrics:
        candidate_q = _build_deterministic_question(rubric, diff_analysis, config, variant=0)
        if _normalize_question_for_dedup(candidate_q) not in prior_set:
            return rubric, 0
    return chosen_rubric, 1


def _synthesize_socratic_question_and_rubric(
    missing_rubrics: Sequence[str],
    diff_analysis: DiffAnalysis,
    config: common.TitanConfig,
    *,
    pr_title: str,
    pr_body: str,
    human_comments: Sequence[PRComment],
    bot_comments: Sequence[PRComment],
    offline: bool,
    diff_text: str = "",
    workspace_dir: Path | None = None,
    require_bwrap: bool = False,
) -> tuple[str, str]:
    socratic_bot_comments = [c for c in bot_comments if common.SOCRATIC_MARKER in c.body]
    prior_bot_texts = [
        _normalize_question_for_dedup(c.body)
        for c in socratic_bot_comments
        if _normalize_question_for_dedup(c.body)
    ]
    prior_set = set(prior_bot_texts)
    chosen_rubric, chosen_variant = _select_focus_rubric_and_variant(
        missing_rubrics,
        diff_analysis,
        config,
        prior_set,
    )

    if not offline:
        mod_summary = ", ".join(diff_analysis.modules[:4]) or "none"
        param_summary = ", ".join(diff_analysis.parameters[:6]) or "none"
        sig_summary = ", ".join(diff_analysis.signals[:8]) or "none"
        subsystems_str = ", ".join(config.subsystems)
        missing_summary = ", ".join(
            f"{r} ({RUBRIC_DESCRIPTIONS.get(r, r)})" for r in missing_rubrics
        )
        prior_questions_block = "\n".join(
            strip_raw_rubric_tags(_HTML_COMMENT_STRIP_RE.sub(" ", c.body)).strip()
            for c in socratic_bot_comments[-3:]
            if strip_raw_rubric_tags(_HTML_COMMENT_STRIP_RE.sub(" ", c.body)).strip()
        ) or "None"
        human_replies_block = "\n".join(c.body.strip() for c in human_comments[-4:]) or "None"

        if chosen_rubric == "goal_link":
            rubric_guidance = (
                f"Explicitly list the valid subsystems ({subsystems_str}) and ask which one the module "
                f"connects to and what concrete job it performs there."
            )
        elif chosen_rubric == "quantitative_ppa":
            rubric_guidance = (
                "Ask in plain English why the specific numbers in the diff were chosen (such as bit-width, "
                "entry count, or cycle count) and include a short concrete example with a unit like "
                "`16 bits`, `4 entries`, or `2 cycles`."
            )
        elif chosen_rubric == "rejected_alternative":
            rubric_guidance = (
                "Ask in plain English what simpler or different design was ruled out and why, giving a "
                "concrete example like `used a register instead of a mux` or `ruled out 1-stage logic`."
            )
        else:
            rubric_guidance = (
                "Ask in plain English what happens to specific outputs or state signals during reset or "
                "when an enable or ready input stays `0`, giving a concrete example like `when load_en is 0, data_out holds 0`."
            )

        system_instruction = (
            "You write clear, discrete, beginner-friendly hardware review questions in 1 to 3 sentences for "
            "a contributor who knows zero chip-design jargon. Ask exactly ONE self-explanatory question for "
            "the Focus rubric referencing concrete module, parameter, or signal names from the diff, tell the "
            "contributor what concrete detail clears the check, and end by noting they can reply `!dismiss <reason>` "
            "(wrapped in backticks) if this is a test or throwaway PR. Never use undefined jargon such as "
            "'architectural requirement', 'sizing math', 'throughput or latency budget', 'PPA', or 'microarchitecture'. "
            "Never emit bracketed rubric tags, enum identifiers, or template-like placeholders such as "
            "'[GOAL_LINK]', '[GOAL-LINK]', '[PPA_MATH]', '[ALTERNATIVES]', '[CORNER_CASES]', or '[SOCRATIC]'. "
            "Never emit praise, greetings, hedging, bullet lists, markdown headings, fenced suggestion blocks, or auto-fixes, "
            "and never repeat a prior question. All required diff and PR context is already inside <TASK_INPUT>; answer "
            "directly without calling run_command, write_file, edit_file, or search_web."
        )
        diff_excerpt = diff_text[:12000].strip()
        diff_block = f"Diff excerpt:\n{diff_excerpt}\n" if diff_excerpt else ""
        user_prompt = (
            f"Project: {config.project_name} ({config.target_milestone})\n"
            f"Configured subsystems: {subsystems_str}\n"
            f"PR Title: {pr_title}\n"
            f"PR Body: {pr_body}\n"
            f"Contributor Replies: {human_replies_block}\n"
            f"Prior Bot Questions (do not repeat): {prior_questions_block}\n"
            f"Changed files: {', '.join(diff_analysis.non_deleted_rtl_files)}\n"
            f"Detected modules: {mod_summary}\n"
            f"Detected parameters: {param_summary}\n"
            f"Detected signals: {sig_summary}\n"
            f"Missing rubrics: {missing_summary}\n"
            f"Focus rubric: {chosen_rubric} ({RUBRIC_DESCRIPTIONS.get(chosen_rubric, chosen_rubric)})\n"
            f"Required prompt shape: {rubric_guidance}\n"
            f"{diff_block}"
        )
        raw_llm = common.generate_llm_text(
            config,
            system_instruction,
            user_prompt,
            offline=False,
            workspace_dir=workspace_dir,
            require_bwrap=require_bwrap,
        )
        if raw_llm:
            try:
                sanitized_llm = strip_raw_rubric_tags(common.scrub_secrets(raw_llm))
                cleaned_llm = common.enforce_anti_ai_voice(
                    sanitized_llm,
                    max_sentences=3,
                )
                cleaned_llm = strip_raw_rubric_tags(cleaned_llm).strip()
            except ValueError:
                cleaned_llm = ""
            if cleaned_llm and _normalize_question_for_dedup(cleaned_llm) not in prior_set:
                return cleaned_llm, chosen_rubric

    return (
        _build_deterministic_question(
            chosen_rubric,
            diff_analysis,
            config,
            variant=chosen_variant,
        ),
        chosen_rubric,
    )


def synthesize_socratic_question(
    missing_rubrics: Sequence[str],
    diff_analysis: DiffAnalysis,
    config: common.TitanConfig,
    *,
    pr_title: str,
    pr_body: str,
    human_comments: Sequence[PRComment],
    bot_comments: Sequence[PRComment],
    offline: bool,
    diff_text: str = "",
    workspace_dir: Path | None = None,
    require_bwrap: bool = False,
) -> str:
    question, _rubric = _synthesize_socratic_question_and_rubric(
        missing_rubrics,
        diff_analysis,
        config,
        pr_title=pr_title,
        pr_body=pr_body,
        human_comments=human_comments,
        bot_comments=bot_comments,
        offline=offline,
        diff_text=diff_text,
        workspace_dir=workspace_dir,
        require_bwrap=require_bwrap,
    )
    return question


def _coerce_pr_identifier(raw_pr: Any) -> int | str:
    if isinstance(raw_pr, int) and not isinstance(raw_pr, bool):
        return raw_pr
    if isinstance(raw_pr, str):
        stripped = raw_pr.strip().lstrip("#")
        if stripped.isdigit():
            return int(stripped)
        if stripped:
            return stripped
    return 0


def _format_utc_timestamp(raw_ts: str | None) -> str:
    if raw_ts:
        try:
            dt = common.parse_iso_datetime(raw_ts)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def evaluate_pr_socratic(
    config: common.TitanConfig,
    *,
    diff_text: str,
    pr_number: int | str = 0,
    pr_author: str = "",
    pr_title: str = "",
    pr_body: str = "",
    branch: str = "",
    created_at: datetime | None = None,
    comments: Sequence[Any] = (),
    fallback_files: Sequence[str] = (),
    now: datetime | None = None,
    offline: bool = True,
    workspace_dir: Path | None = None,
    require_bwrap: bool = False,
) -> SocraticOutcome:
    parsed_comments = [parse_comment_entry(c, default_author=pr_author) for c in comments]
    bot_comments, human_comments = partition_comments(parsed_comments)
    diff_analysis = analyze_rtl_diff(diff_text, config, fallback_files=fallback_files)

    dismiss_state, dismiss_info = scan_dismiss_directive(
        human_comments,
        fallback_author=pr_author or "contributor",
    )
    if dismiss_state == "empty_reason":
        raise ValueError(
            "Provide a non-empty engineering reason after !dismiss to log the override."
        )
    if dismiss_state == "valid" and dismiss_info is not None:
        dismiss_author, dismiss_reason, comment_ts = dismiss_info
        record = {
            "pr": _coerce_pr_identifier(pr_number),
            "author": dismiss_author,
            "timestamp": _format_utc_timestamp(comment_ts),
            "reason": dismiss_reason,
            "file": diff_analysis.primary_rtl_file,
        }
        return SocraticOutcome(
            status="dismissed",
            question="",
            missing_rubrics=[],
            dismissal_record=record,
        )

    clean_branch = branch.strip()
    if clean_branch.startswith("refs/heads/"):
        clean_branch = clean_branch[len("refs/heads/") :]
    is_prototype = clean_branch.startswith("exp/") or ("[prototype]" in pr_title.lower())
    if is_prototype:
        ref_now = now or datetime.now(timezone.utc)
        age_days = (
            max(0.0, (ref_now - created_at).total_seconds() / 86400.0)
            if created_at is not None
            else 0.0
        )
        if age_days <= config.thresholds.prototype_ttl_days:
            return SocraticOutcome(
                status="prototype_bypass",
                question="",
                missing_rubrics=[],
                message="PASS [PROTOTYPE-BYPASS]: Prototype branch/PR within TTL bypasses Socratic review.",
            )

    if not diff_analysis.triggers_socratic:
        return SocraticOutcome(
            status="below_threshold",
            question="",
            missing_rubrics=[],
            message=(
                "PASS [BELOW-THRESHOLD]: RTL changes do not modify interfaces, parameters, "
                "packages, or exceed the line threshold."
            ),
        )

    contributor_segments = [pr_body.strip()] if pr_body.strip() else []
    for h_comment in human_comments:
        if h_comment.body.strip():
            contributor_segments.append(h_comment.body.strip())
    combined_contributor_text = "\n\n".join(contributor_segments)

    missing_rubrics = evaluate_rubrics(combined_contributor_text, config)
    if not missing_rubrics:
        return SocraticOutcome(
            status="passed",
            question="",
            missing_rubrics=[],
            message="PASS [SOCRATIC-VERIFIED]: Architectural justification satisfies all four engineering rubrics.",
        )

    question, focus_rubric = _synthesize_socratic_question_and_rubric(
        missing_rubrics,
        diff_analysis,
        config,
        pr_title=pr_title,
        pr_body=pr_body,
        human_comments=human_comments,
        bot_comments=bot_comments,
        offline=offline,
        diff_text=diff_text,
        workspace_dir=workspace_dir,
        require_bwrap=require_bwrap,
    )
    return SocraticOutcome(
        status="needs_justification",
        question=question,
        missing_rubrics=missing_rubrics,
        focus_rubric=focus_rubric,
    )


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
        raise RuntimeError(f"GitHub API {method} {path} failed ({exc.code}): {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API {method} {path} connection error: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GitHub API {method} {path} returned invalid JSON") from exc


def _extract_http_status_code(exc: BaseException) -> int | None:
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, urllib.error.HTTPError) and isinstance(cause.code, int):
        return cause.code
    m = re.search(r"failed \((\d{3})\):", str(exc))
    if m:
        return int(m.group(1))
    return None


def _github_get_paginated_list(
    path: str,
    token: str,
    *,
    max_pages: int = 10,
    api_base: str = "https://api.github.com",
) -> list[Any]:
    batch = _github_api_request("GET", path, token, api_base=api_base)
    if not isinstance(batch, list):
        return []
    results: list[Any] = list(batch)
    page = 2
    while isinstance(batch, list) and len(batch) == 100 and page <= max_pages:
        if "?" in path:
            paged_path = f"{path}&page={page}"
        else:
            paged_path = f"{path}?per_page=100&page={page}"
        batch = _github_api_request("GET", paged_path, token, api_base=api_base)
        if isinstance(batch, list):
            results.extend(batch)
        page += 1
    return results


def _comment_chronological_key(entry: Mapping[str, Any]) -> tuple[str, int]:
    raw_ts = str(entry.get("created_at") or entry.get("submitted_at") or entry.get("timestamp") or "").strip()
    norm_ts = raw_ts
    if raw_ts:
        try:
            dt = common.parse_iso_datetime(raw_ts)
            norm_ts = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            norm_ts = raw_ts
    cid = _coerce_optional_int(entry.get("id")) or 0
    return (norm_ts, cid)


def fetch_pr_conversation_comments(
    repo_slug: str,
    pr_number: int,
    token: str,
    *,
    include_review_comments: bool = True,
    include_reviews: bool = True,
    api_base: str = "https://api.github.com",
) -> list[dict[str, Any]]:
    owner, repo_name = repo_slug.split("/", 1)
    combined: list[dict[str, Any]] = []

    issue_comments = _github_get_paginated_list(
        f"/repos/{owner}/{repo_name}/issues/{pr_number}/comments?per_page=100",
        token,
        api_base=api_base,
    )
    for item in issue_comments:
        if isinstance(item, dict):
            combined.append({**item, "_source": "issue"})

    if include_review_comments:
        try:
            rev_comments = _github_get_paginated_list(
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}/comments?per_page=100",
                token,
                api_base=api_base,
            )
            for item in rev_comments:
                if isinstance(item, dict):
                    combined.append({**item, "_source": "review_comment"})
        except RuntimeError as exc:
            if _extract_http_status_code(exc) != 404:
                raise

    if include_reviews:
        try:
            reviews = _github_get_paginated_list(
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}/reviews?per_page=100",
                token,
                api_base=api_base,
            )
            for item in reviews:
                if isinstance(item, dict) and str(item.get("body") or "").strip():
                    combined.append({**item, "_source": "review_body"})
        except RuntimeError as exc:
            if _extract_http_status_code(exc) != 404:
                raise

    if include_review_comments or include_reviews:
        combined.sort(key=_comment_chronological_key)
    return combined


def select_socratic_inline_anchor(
    diff_analysis: DiffAnalysis,
    rubric: str,
    hunks_by_path: Mapping[str, Sequence[common.DiffHunkRange]],
) -> tuple[str, int | None, int] | None:
    if not hunks_by_path:
        return None

    def _clamp_span(path: str, start_l: int | None, end_l: int) -> tuple[str, int | None, int] | None:
        clamped = common.clamp_inline_review_comment(
            common.InlineReviewCommentDraft(
                path=path,
                line=end_l,
                start_line=start_l,
                body="anchor",
            ),
            hunks_by_path,
        )
        if clamped is None:
            return None
        c_start = clamped.get("start_line")
        return (
            str(clamped["path"]),
            int(c_start) if isinstance(c_start, int) else None,
            int(clamped["line"]),
        )

    if rubric == "corner_case_risks":
        for a_path, a_start, a_end, _kw in diff_analysis.always_anchors:
            hit = _clamp_span(a_path, a_start if a_start < a_end else None, a_end)
            if hit is not None:
                return hit

    ordered_mods: list[str] = [
        *diff_analysis.modules,
        *(m for m in diff_analysis.module_anchors if m not in diff_analysis.modules),
    ]
    for mod_name in ordered_mods:
        anchor_info = diff_analysis.module_anchors.get(mod_name)
        if anchor_info is None:
            continue
        m_path, m_start, m_end = anchor_info
        hit = _clamp_span(m_path, m_start if m_start < m_end else None, m_end)
        if hit is not None:
            return hit

    candidate_files = [
        *(
            [diff_analysis.primary_rtl_file]
            if diff_analysis.primary_rtl_file
            else []
        ),
        *(f for f in diff_analysis.non_deleted_rtl_files if f != diff_analysis.primary_rtl_file),
        *hunks_by_path.keys(),
    ]
    seen_paths: set[str] = set()
    for raw_f in candidate_files:
        norm_f = common.normalize_rel_posix_path(raw_f)
        if not norm_f or norm_f in seen_paths:
            continue
        seen_paths.add(norm_f)
        hunks = hunks_by_path.get(norm_f) or ()
        for hunk in hunks:
            if hunk.added_right_lines:
                return (norm_f, None, min(hunk.added_right_lines))
        for hunk in hunks:
            if hunk.valid_right_lines:
                return (norm_f, None, min(hunk.valid_right_lines))
    return None


def _extract_lint_finding_fields(raw_finding: Any) -> dict[str, Any]:
    if isinstance(raw_finding, Mapping):
        data = raw_finding
    elif hasattr(raw_finding, "to_dict") and callable(raw_finding.to_dict):
        data = raw_finding.to_dict()
    else:
        data = {
            k: getattr(raw_finding, k, None)
            for k in ("severity", "rule", "file", "line", "end_line", "signal", "summary", "fix_hint")
        }
    return {
        "severity": str(data.get("severity") or "ERROR").strip().upper(),
        "rule": str(data.get("rule") or "LINT").strip().upper(),
        "file": common.normalize_rel_posix_path(str(data.get("file") or "")) if data.get("file") else "",
        "line": _coerce_optional_int(data.get("line")),
        "end_line": _coerce_optional_int(data.get("end_line")),
        "signal": str(data.get("signal") or "").strip(),
        "summary": str(data.get("summary") or "").strip(),
        "fix_hint": str(data.get("fix_hint") or "").strip(),
    }


def _find_unanswered_issue_socratic_comment_ids(comments: Sequence[PRComment]) -> list[int]:
    last_human_idx = -1
    for idx, c in enumerate(comments):
        if not c.is_bot:
            last_human_idx = idx
    stale_ids: list[int] = []
    for idx, c in enumerate(comments):
        if (
            idx > last_human_idx
            and c.source == "issue"
            and common.SOCRATIC_MARKER in c.body
            and c.comment_id is not None
        ):
            stale_ids.append(c.comment_id)
    return stale_ids


def _dismiss_prior_titan_reviews_best_effort(
    owner: str,
    repo_name: str,
    pr_number: int,
    review_ids: Sequence[int],
    token: str,
    *,
    message: str,
    api_base: str = "https://api.github.com",
) -> bool:
    dismissed_any = False
    for rev_id in review_ids:
        try:
            _github_api_request(
                "PUT",
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}/reviews/{rev_id}/dismissals",
                token,
                payload={"message": message},
                api_base=api_base,
            )
            dismissed_any = True
        except RuntimeError:
            pass
    return dismissed_any


def _resolve_titan_app_bot_logins(
    auth_mode: str,
    app_slug: str = "",
    viewer_login: str = "",
) -> set[str]:
    cand_slug = app_slug.strip().lower()
    if not cand_slug and auth_mode.strip().lower() == "github_app":
        viewer_clean = viewer_login.strip().lower()
        if viewer_clean.endswith("[bot]"):
            cand_slug = viewer_clean[:-5].strip()
        elif viewer_clean:
            cand_slug = viewer_clean
    if not cand_slug:
        try:
            env_creds = common.load_github_app_credentials_from_env()
        except (ValueError, OSError):
            env_creds = None
        if env_creds is not None and env_creds.app_slug:
            cand_slug = env_creds.app_slug.strip().lower()
    if cand_slug.endswith("[bot]"):
        cand_slug = cand_slug[:-5].strip()
    if not cand_slug:
        return set()
    return {cand_slug, f"{cand_slug}[bot]"}


def _is_titan_actor(
    login: str,
    user_type: str = "",
    *,
    auth_mode: str,
    app_bot_logins: set[str],
    viewer_login: str = "",
) -> bool:
    norm_login = login.strip().lower()
    norm_type = user_type.strip().lower()
    norm_viewer = viewer_login.strip().lower()
    mode = auth_mode.strip().lower() or "token"

    if mode == "github_app":
        if app_bot_logins:
            return norm_login in app_bot_logins
        return (
            (norm_type == "bot" or norm_login.endswith("[bot]"))
            and norm_login not in _KNOWN_THIRD_PARTY_BOT_LOGINS
        )

    if mode == "actions_token":
        return norm_login in {"github-actions[bot]", "github-actions"} or (
            bool(app_bot_logins) and norm_login in app_bot_logins
        )

    if norm_viewer:
        return norm_login == norm_viewer
    if app_bot_logins and norm_login in app_bot_logins:
        return True
    return norm_login not in _KNOWN_THIRD_PARTY_BOT_LOGINS


def _auto_resolve_titan_review_threads_best_effort(
    owner: str,
    repo_name: str,
    pr_number: int,
    token: str,
    *,
    auth_mode: str = "token",
    app_slug: str = "",
    viewer_login: str = "",
    api_base: str = "https://api.github.com",
) -> int:
    app_bot_logins = _resolve_titan_app_bot_logins(auth_mode, app_slug, viewer_login)

    query = """
    query($owner: String!, $name: String!, $pr: Int!) {
      repository(owner: $owner, name: $name) {
        pullRequest(number: $pr) {
          reviewThreads(first: 100) {
            nodes {
              id
              isResolved
              comments(first: 10) {
                nodes {
                  body
                  author { __typename login }
                }
              }
            }
          }
        }
      }
    }
    """
    mutation = """
    mutation($threadId: ID!) {
      resolveReviewThread(input: {threadId: $threadId}) {
        thread {
          id
          isResolved
        }
      }
    }
    """
    resolved_count = 0
    try:
        resp = _github_api_request(
            "POST",
            "/graphql",
            token,
            payload={"query": query, "variables": {"owner": owner, "name": repo_name, "pr": int(pr_number)}},
            api_base=api_base,
        )
        if not isinstance(resp, dict) or resp.get("errors"):
            return 0
        threads = (
            (((resp.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
            .get("reviewThreads")
            or {}
        ).get("nodes") or []
        for thread in threads:
            if not isinstance(thread, dict) or bool(thread.get("isResolved", False)):
                continue
            tid = str(thread.get("id") or "").strip()
            if not tid:
                continue
            c_nodes = ((thread.get("comments") or {}).get("nodes")) or []
            if not c_nodes or not isinstance(c_nodes[0], Mapping):
                continue
            root_node = c_nodes[0]
            root_body = str(root_node.get("body") or "")
            author_obj = (
                root_node.get("author")
                if isinstance(root_node.get("author"), Mapping)
                else (root_node.get("user") if isinstance(root_node.get("user"), Mapping) else {})
            )
            root_login = str(author_obj.get("login") or "").strip().lower()
            root_type = str(author_obj.get("__typename") or author_obj.get("type") or "").strip().lower()
            owned_by_titan = _has_titan_bot_marker(root_body) and _is_titan_actor(
                root_login,
                root_type,
                auth_mode=auth_mode,
                app_bot_logins=app_bot_logins,
                viewer_login=viewer_login,
            )
            if not owned_by_titan:
                continue
            try:
                _github_api_request(
                    "POST",
                    "/graphql",
                    token,
                    payload={"query": mutation, "variables": {"threadId": tid}},
                    api_base=api_base,
                )
                resolved_count += 1
            except Exception:
                pass
    except Exception:
        return resolved_count
    return resolved_count


def _cleanup_stale_issue_socratic_comments_best_effort(
    owner: str,
    repo_name: str,
    stale_comment_ids: Sequence[int],
    clean_question: str,
    token: str,
    *,
    api_base: str = "https://api.github.com",
) -> None:
    sanitized_q = strip_raw_rubric_tags(clean_question).strip()
    for cid in stale_comment_ids:
        try:
            _github_api_request(
                "DELETE",
                f"/repos/{owner}/{repo_name}/issues/comments/{cid}",
                token,
                api_base=api_base,
            )
        except RuntimeError as exc:
            if _extract_http_status_code(exc) == 403 and sanitized_q:
                try:
                    _github_api_request(
                        "PATCH",
                        f"/repos/{owner}/{repo_name}/issues/comments/{cid}",
                        token,
                        payload={"body": f"{common.SOCRATIC_MARKER}\n{sanitized_q}"},
                        api_base=api_base,
                    )
                except RuntimeError:
                    pass


def submit_or_sync_pr_review(
    repo_slug: str,
    pr_number: int,
    head_sha: str,
    pr_author: str,
    diff_text: str,
    token: str,
    *,
    socratic_outcome: SocraticOutcome,
    clean_question: str,
    diff_analysis: DiffAnalysis,
    lint_findings: Sequence[Mapping[str, Any]] = (),
    lint_passed: bool = True,
    two_key_is_dv_pr: bool = False,
    two_key_ok: bool = True,
    existing_comments: Sequence[PRComment] = (),
    existing_reviews: Sequence[Mapping[str, Any]] | None = None,
    max_inline_comments: int = 5,
    auth_mode: str = "token",
    app_slug: str = "",
    viewer_login: str = "",
    api_base: str = "https://api.github.com",
) -> dict[str, Any]:
    owner, repo_name = repo_slug.split("/", 1)
    parsed_existing_comments = [parse_comment_entry(c, default_author=pr_author) for c in existing_comments]
    existing_bots = [c for c in parsed_existing_comments if c.is_bot]

    reviews_list: list[Mapping[str, Any]] = []
    if existing_reviews is None:
        try:
            fetched_revs = _github_get_paginated_list(
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}/reviews?per_page=100",
                token,
                api_base=api_base,
            )
            reviews_list = [r for r in fetched_revs if isinstance(r, Mapping)]
        except RuntimeError as exc:
            if _extract_http_status_code(exc) != 404:
                raise
    else:
        reviews_list = [r for r in existing_reviews if isinstance(r, Mapping)]

    socratic_blocking = socratic_outcome.status in {"needs_justification", "bare_dismiss_error"}
    blocking = (not lint_passed) or (not two_key_ok) or socratic_blocking

    effective_viewer_login = viewer_login.strip()
    app_bot_logins = _resolve_titan_app_bot_logins(auth_mode, app_slug, effective_viewer_login)
    if (
        (auth_mode.strip().lower() or "token") == "token"
        and not effective_viewer_login
        and token.strip()
        and (
            any(common.REVIEW_MARKER in str(r.get("body") or "") for r in reviews_list)
            or any(_has_titan_bot_marker(c.body) for c in parsed_existing_comments)
        )
    ):
        try:
            u_resp = _github_api_request("GET", "/user", token, api_base=api_base)
            if isinstance(u_resp, Mapping) and isinstance(u_resp.get("login"), str):
                effective_viewer_login = u_resp["login"].strip()
        except Exception:
            effective_viewer_login = ""

    self_review = bool(
        effective_viewer_login
        and pr_author
        and effective_viewer_login.lower() == pr_author.strip().lower()
    )

    latest_titan_decisive: str | None = None
    latest_titan_review_body = ""
    active_titan_changes_requested_ids: list[int] = []
    for rev in reviews_list:
        rev_body = str(rev.get("body") or "")
        rev_user = rev.get("user") if isinstance(rev.get("user"), Mapping) else {}
        rev_login = str(rev_user.get("login") or rev.get("author") or "").strip().lower()
        rev_user_type = str(rev_user.get("type") or rev.get("user_type") or "").strip().lower()
        owned = (common.REVIEW_MARKER in rev_body) and _is_titan_actor(
            rev_login,
            rev_user_type,
            auth_mode=auth_mode,
            app_bot_logins=app_bot_logins,
            viewer_login=effective_viewer_login,
        )
        if not owned:
            continue
        latest_titan_review_body = rev_body
        rev_state = str(rev.get("state") or "").strip().upper()
        rev_id = _coerce_optional_int(rev.get("id"))
        if rev_state == "CHANGES_REQUESTED":
            latest_titan_decisive = "CHANGES_REQUESTED"
            if rev_id is not None and rev_id not in active_titan_changes_requested_ids:
                active_titan_changes_requested_ids.append(rev_id)
        elif rev_state == "APPROVED":
            latest_titan_decisive = "APPROVED"
            active_titan_changes_requested_ids.clear()
        elif rev_state == "DISMISSED":
            latest_titan_decisive = "DISMISSED"
            if rev_id is not None and rev_id in active_titan_changes_requested_ids:
                active_titan_changes_requested_ids.remove(rev_id)

    hunks_by_path = common.parse_diff_right_side_hunks(diff_text)
    existing_finding_ids: set[str] = set()
    latest_socratic_norm: str | None = None
    has_titan_inline_threads = False
    for raw_c, c in zip(existing_comments, parsed_existing_comments):
        raw_u_type = ""
        if isinstance(raw_c, Mapping):
            u_map = raw_c.get("user") if isinstance(raw_c.get("user"), Mapping) else {}
            raw_u_type = str(u_map.get("type") or raw_c.get("user_type") or "").strip().lower()
        if not _is_titan_actor(
            c.author,
            raw_u_type,
            auth_mode=auth_mode,
            app_bot_logins=app_bot_logins,
            viewer_login=effective_viewer_login,
        ):
            continue
        for m in _FINDING_ID_EXTRACT_RE.finditer(c.body):
            fid_val = m.group(1).strip()
            if fid_val:
                existing_finding_ids.add(fid_val)
        if c.source == "review_comment" and _has_titan_bot_marker(c.body):
            has_titan_inline_threads = True
        if common.SOCRATIC_MARKER in c.body:
            norm_c = _normalize_question_for_dedup(c.body)
            if norm_c:
                latest_socratic_norm = norm_c

    clean_q = strip_raw_rubric_tags(clean_question).strip()
    norm_clean_q = _normalize_question_for_dedup(clean_q) if clean_q else ""
    question_already_posted = bool(
        norm_clean_q and latest_socratic_norm is not None and latest_socratic_norm == norm_clean_q
    )

    cap = max(0, int(max_inline_comments))
    clamped_comments: list[dict[str, Any]] = []
    socratic_anchored_inline = False
    unanchored_socratic_needed = False

    if socratic_blocking and clean_q and not question_already_posted:
        rubric = socratic_outcome.focus_rubric or (
            socratic_outcome.missing_rubrics[0] if socratic_outcome.missing_rubrics else "socratic"
        )
        anchor = select_socratic_inline_anchor(diff_analysis, rubric, hunks_by_path) if cap >= 1 else None
        if anchor is not None:
            a_path, a_start, a_line = anchor
            q_hash = hashlib.sha256(norm_clean_q.encode("utf-8")).hexdigest()[:10]
            soc_fid = f"socratic:{rubric}:{a_path}:{a_line}:{q_hash}"
            if soc_fid not in existing_finding_ids:
                soc_draft = common.InlineReviewCommentDraft(
                    path=a_path,
                    start_line=a_start,
                    line=a_line,
                    body=f"{common.SOCRATIC_MARKER}\n{clean_q}",
                    finding_id=soc_fid,
                )
                soc_clamped = common.clamp_inline_review_comment(soc_draft, hunks_by_path)
                if soc_clamped is not None:
                    clamped_comments.append(soc_clamped)
                    socratic_anchored_inline = True
            else:
                socratic_anchored_inline = True
        if not socratic_anchored_inline:
            unanchored_socratic_needed = True

    parsed_lint_items = [_extract_lint_finding_fields(f) for f in lint_findings]
    parsed_lint_items.sort(key=lambda item: (0 if item["severity"] == "ERROR" else 1, item["file"], item["line"] or 0))
    unanchored_lint_count = 0
    for item in parsed_lint_items:
        f_file = item["file"]
        f_line = item["line"]
        f_end_line = item["end_line"]
        f_rule = item["rule"]
        if not f_file or f_line is None or f_line <= 0:
            unanchored_lint_count += 1
            continue
        lint_fid = f"lint:{f_rule}:{f_file}:{f_line}"
        if lint_fid in existing_finding_ids:
            continue
        if len(clamped_comments) >= cap:
            unanchored_lint_count += 1
            continue
        raw_desc = f"{item['summary']} {item['fix_hint']}".strip()
        if not raw_desc:
            raw_desc = f"{item['severity']} [{f_rule}] reported at {f_file}:{f_line}."
        try:
            clean_desc = common.enforce_anti_ai_voice(
                common.scrub_secrets(raw_desc, extra_literals=[token] if token else ()),
                max_sentences=3,
            )
        except ValueError:
            clean_desc = f"Resolve {f_rule} at {f_file}:{f_line}."
        span_start = f_line if (f_end_line is not None and f_end_line > f_line) else None
        span_end = f_end_line if (f_end_line is not None and f_end_line > f_line) else f_line
        lint_draft = common.InlineReviewCommentDraft(
            path=f_file,
            start_line=span_start,
            line=span_end,
            body=f"{common.LINT_MARKER}\n[{f_rule}] {clean_desc}",
            finding_id=lint_fid,
        )
        lint_clamped = common.clamp_inline_review_comment(lint_draft, hunks_by_path)
        if lint_clamped is not None:
            clamped_comments.append(lint_clamped)
        else:
            unanchored_lint_count += 1

    if blocking:
        target_event = "COMMENT" if self_review else "REQUEST_CHANGES"
    elif two_key_is_dv_pr or auth_mode == "actions_token" or self_review:
        target_event = "COMMENT"
    else:
        target_event = "APPROVE"

    if blocking:
        reasons: list[str] = []
        if not lint_passed:
            if unanchored_lint_count > 0:
                reasons.append(f"RTL lint failed ({unanchored_lint_count} non-inline finding(s) in lint summary)")
            else:
                reasons.append("RTL lint reported blocking hardware findings")
        if not two_key_ok:
            reasons.append("Two-Key DV sign-off requires a reviewer other than the RTL author")
        if socratic_outcome.status == "bare_dismiss_error":
            reasons.append("`!dismiss <reason>` requires a non-empty reason")
        elif socratic_outcome.status == "needs_justification" and not unanchored_socratic_needed:
            reasons.append("1 design question requires a reply in this PR")

        if unanchored_socratic_needed and clean_q:
            prefix_sentence = f"Blocking checks failed ({', '.join(reasons)}). " if reasons else ""
            summary_txt = common.enforce_anti_ai_voice(f"{prefix_sentence}{clean_q}", max_sentences=3)
            review_body = f"{common.REVIEW_MARKER}\n{common.SOCRATIC_MARKER}\n{summary_txt}"
        else:
            reason_joined = ", and ".join(reasons) if len(reasons) <= 2 else f"{', '.join(reasons[:-1])}, and {reasons[-1]}"
            raw_summary = (
                f"Review blocked because {reason_joined or 'checks require attention'}. "
                f"Address the inline comments or reply `!dismiss <reason>` to record an override."
            )
            review_body = f"{common.REVIEW_MARKER}\n{common.enforce_anti_ai_voice(raw_summary, max_sentences=2)}"
    else:
        if two_key_is_dv_pr:
            raw_summary = (
                "Automated checks passed on this DV verification PR. "
                "Human approval from an independent reviewer is still required under the Two-Key DV rule."
            )
        elif socratic_outcome.status == "dismissed":
            raw_summary = "Automated checks passed and the `!dismiss` override is logged."
        elif socratic_outcome.status == "prototype_bypass":
            raw_summary = "RTL lint passed and prototype TTL bypass is active."
        else:
            raw_summary = "RTL lint and design justification checks passed."
        review_body = f"{common.REVIEW_MARKER}\n{common.enforce_anti_ai_voice(raw_summary, max_sentences=2)}"

    stale_issue_ids = _find_unanswered_issue_socratic_comment_ids(parsed_existing_comments)

    if blocking:
        if (
            target_event == "REQUEST_CHANGES"
            and latest_titan_decisive == "CHANGES_REQUESTED"
            and not clamped_comments
            and not unanchored_socratic_needed
            and not stale_issue_ids
        ):
            return {
                "action": "noop",
                "event": target_event,
                "blocking": True,
                "inline_comments": 0,
                "review_id": None,
                "question_already_posted": question_already_posted,
            }
        if (
            target_event == "COMMENT"
            and not clamped_comments
            and not unanchored_socratic_needed
            and not stale_issue_ids
            and latest_titan_review_body.strip() == review_body.strip()
        ):
            return {
                "action": "noop",
                "event": target_event,
                "blocking": True,
                "inline_comments": 0,
                "review_id": None,
                "question_already_posted": question_already_posted,
            }
    else:
        if target_event == "APPROVE" and latest_titan_decisive == "APPROVED" and not clamped_comments:
            return {
                "action": "noop",
                "event": "APPROVE",
                "blocking": False,
                "inline_comments": 0,
                "review_id": None,
                "question_already_posted": question_already_posted,
            }
        if target_event == "COMMENT":
            dismissed_prior = False
            if active_titan_changes_requested_ids:
                dismissed_prior = _dismiss_prior_titan_reviews_best_effort(
                    owner,
                    repo_name,
                    pr_number,
                    active_titan_changes_requested_ids,
                    token,
                    message="Automated checks passed; clearing prior blocking review.",
                    api_base=api_base,
                )
            if not dismissed_prior and not active_titan_changes_requested_ids and not clamped_comments:
                if stale_issue_ids:
                    _cleanup_stale_issue_socratic_comments_best_effort(
                        owner,
                        repo_name,
                        stale_issue_ids,
                        "",
                        token,
                        api_base=api_base,
                    )
                if has_titan_inline_threads:
                    _auto_resolve_titan_review_threads_best_effort(
                        owner,
                        repo_name,
                        pr_number,
                        token,
                        auth_mode=auth_mode,
                        app_slug=app_slug,
                        viewer_login=effective_viewer_login,
                        api_base=api_base,
                    )
                return {
                    "action": "noop",
                    "event": "COMMENT",
                    "blocking": False,
                    "inline_comments": 0,
                    "review_id": None,
                    "question_already_posted": question_already_posted,
                }

    def _build_review_payload(ev_name: str, inline_list: Sequence[dict[str, Any]], body_str: str) -> dict[str, Any]:
        req_payload: dict[str, Any] = {
            "body": body_str,
            "event": ev_name,
        }
        if head_sha and head_sha.strip():
            req_payload["commit_id"] = head_sha.strip()
        if inline_list:
            req_payload["comments"] = list(inline_list)
        return req_payload

    review_resp: Any = None
    effective_event = target_event
    posted_inline = len(clamped_comments)

    try:
        review_resp = _github_api_request(
            "POST",
            f"/repos/{owner}/{repo_name}/pulls/{pr_number}/reviews",
            token,
            payload=_build_review_payload(target_event, clamped_comments, review_body),
            api_base=api_base,
        )
    except RuntimeError as exc:
        code = _extract_http_status_code(exc)
        if code == 404:
            if clean_q:
                post_socratic_comment_idempotent(
                    repo_slug,
                    pr_number,
                    clean_q,
                    existing_bots,
                    token,
                    api_base=api_base,
                )
            return {
                "action": "fallback_issue_comment",
                "event": target_event,
                "blocking": blocking,
                "inline_comments": 0,
                "review_id": None,
                "question_already_posted": question_already_posted,
            }

        if code not in {403, 422}:
            raise

        if not blocking and active_titan_changes_requested_ids:
            _dismiss_prior_titan_reviews_best_effort(
                owner,
                repo_name,
                pr_number,
                active_titan_changes_requested_ids,
                token,
                message="Automated checks passed; clearing prior blocking review.",
                api_base=api_base,
            )

        effective_event = "COMMENT"
        if not blocking and not clamped_comments and code == 422:
            if stale_issue_ids:
                _cleanup_stale_issue_socratic_comments_best_effort(
                    owner,
                    repo_name,
                    stale_issue_ids,
                    "",
                    token,
                    api_base=api_base,
                )
            if has_titan_inline_threads:
                _auto_resolve_titan_review_threads_best_effort(
                    owner,
                    repo_name,
                    pr_number,
                    token,
                    auth_mode=auth_mode,
                    app_slug=app_slug,
                    viewer_login=effective_viewer_login,
                    api_base=api_base,
                )
            return {
                "action": "dismissed_only",
                "event": "COMMENT",
                "blocking": False,
                "inline_comments": 0,
                "review_id": None,
                "question_already_posted": question_already_posted,
            }

        try:
            review_resp = _github_api_request(
                "POST",
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}/reviews",
                token,
                payload=_build_review_payload("COMMENT", clamped_comments, review_body),
                api_base=api_base,
            )
        except RuntimeError as retry_exc:
            retry_code = _extract_http_status_code(retry_exc)
            if retry_code in {401, 403}:
                raise
            if retry_code == 404:
                if clean_q:
                    post_socratic_comment_idempotent(
                        repo_slug,
                        pr_number,
                        clean_q,
                        existing_bots,
                        token,
                        api_base=api_base,
                    )
                return {
                    "action": "fallback_issue_comment",
                    "event": "COMMENT",
                    "blocking": blocking,
                    "inline_comments": 0,
                    "review_id": None,
                    "question_already_posted": question_already_posted,
                }
            if retry_code == 422 and clamped_comments:
                posted_inline = 0
                fallback_body = review_body
                if socratic_anchored_inline and clean_q and common.SOCRATIC_MARKER not in fallback_body:
                    fallback_body = (
                        f"{common.REVIEW_MARKER}\n{common.SOCRATIC_MARKER}\n"
                        f"{common.enforce_anti_ai_voice(clean_q, max_sentences=3)}"
                    )
                try:
                    review_resp = _github_api_request(
                        "POST",
                        f"/repos/{owner}/{repo_name}/pulls/{pr_number}/reviews",
                        token,
                        payload=_build_review_payload("COMMENT", (), fallback_body),
                        api_base=api_base,
                    )
                except RuntimeError as plain_exc:
                    plain_code = _extract_http_status_code(plain_exc)
                    if plain_code in {401, 403}:
                        raise
                    if clean_q:
                        post_socratic_comment_idempotent(
                            repo_slug,
                            pr_number,
                            clean_q,
                            existing_bots,
                            token,
                            api_base=api_base,
                        )
                    return {
                        "action": "fallback_issue_comment",
                        "event": "COMMENT",
                        "blocking": blocking,
                        "inline_comments": 0,
                        "review_id": None,
                        "question_already_posted": question_already_posted,
                    }
            else:
                if clean_q:
                    post_socratic_comment_idempotent(
                        repo_slug,
                        pr_number,
                        clean_q,
                        existing_bots,
                        token,
                        api_base=api_base,
                    )
                    return {
                        "action": "fallback_issue_comment",
                        "event": "COMMENT",
                        "blocking": blocking,
                        "inline_comments": 0,
                        "review_id": None,
                        "question_already_posted": question_already_posted,
                    }
                raise

    if stale_issue_ids:
        _cleanup_stale_issue_socratic_comments_best_effort(
            owner,
            repo_name,
            stale_issue_ids,
            clean_q,
            token,
            api_base=api_base,
        )

    if not blocking:
        _auto_resolve_titan_review_threads_best_effort(
            owner,
            repo_name,
            pr_number,
            token,
            auth_mode=auth_mode,
            app_slug=app_slug,
            viewer_login=effective_viewer_login,
            api_base=api_base,
        )

    created_rev_id = _coerce_optional_int(review_resp.get("id")) if isinstance(review_resp, Mapping) else None
    return {
        "action": "submitted",
        "event": effective_event,
        "blocking": blocking,
        "inline_comments": posted_inline,
        "review_id": created_rev_id,
        "question_already_posted": question_already_posted,
    }


def post_socratic_comment_idempotent(
    repo_slug: str,
    pr_number: int,
    question: str,
    existing_bot_comments: Sequence[PRComment],
    token: str,
    *,
    api_base: str = "https://api.github.com",
) -> bool:
    clean_q = strip_raw_rubric_tags(question).strip()
    if not clean_q:
        return False

    latest_bot_socratic: str | None = None
    for bot_c in existing_bot_comments:
        if SOCRATIC_MARKER in bot_c.body:
            latest_bot_socratic = _normalize_question_for_dedup(bot_c.body)

    if latest_bot_socratic is not None and latest_bot_socratic == _normalize_question_for_dedup(clean_q):
        return False

    owner, repo_name = repo_slug.split("/", 1)
    comment_body = f"{SOCRATIC_MARKER}\n{clean_q}"
    _github_api_request(
        "POST",
        f"/repos/{owner}/{repo_name}/issues/{pr_number}/comments",
        token,
        payload={"body": comment_body},
        api_base=api_base,
    )
    return True


def _collect_local_git_diff(repo_root: Path, base_ref: str | None = None) -> str:
    target_ref = base_ref or os.environ.get("GITHUB_BASE_REF", "").strip()
    candidates = [f"origin/{target_ref}...HEAD", f"{target_ref}...HEAD"] if target_ref else ["HEAD"]
    for rev in candidates:
        try:
            proc = subprocess.run(
                ["git", "diff", "--no-renames", rev],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if proc.returncode == 0:
                return proc.stdout
        except OSError:
            break
    return ""


def _looks_like_json_bundle(path: Path) -> bool:
    if path.suffix.lower() == ".json":
        return True
    try:
        head = path.read_text(encoding="utf-8", errors="replace").lstrip()[:1]
    except OSError:
        return False
    return head == "{"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Socratic RTL design review, !dismiss override logging, and multi-turn rubric checks."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<name>).")
    parser.add_argument(
        "--local",
        nargs="?",
        const=True,
        default=None,
        help="Run offline without network/API calls; optionally pass a diff or PR bundle path.",
    )
    parser.add_argument("--diff-file", default=None, help="Path to unified diff file.")
    parser.add_argument("--pr-file", default=None, help="Path to PR metadata/comments JSON bundle.")
    parser.add_argument("--pr-number", default=None, help="Pull request number.")
    parser.add_argument("--author", default=None, help="Pull request or comment author handle.")
    parser.add_argument("--branch", default=None, help="Pull request head branch name.")
    parser.add_argument(
        "--branch-created-at",
        default=None,
        help="ISO-8601 timestamp when the branch or pull request was created.",
    )
    parser.add_argument("--pr-title", default=None, help="Pull request title.")
    parser.add_argument("--pr-body", default=None, help="Pull request description body.")
    parser.add_argument(
        "--comment",
        nargs="+",
        action="extend",
        default=[],
        help="Additional PR thread comment(s) to evaluate.",
    )
    parser.add_argument(
        "--dismissals-out",
        default=None,
        help="Override output path for dismissals.jsonl.",
    )
    parser.add_argument(
        "--gate",
        action="store_true",
        help="Exit 1 when status is needs_justification (used by CI checks).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Write structured evaluation JSON ({status, question, missing_rubrics, focus_rubric}) to path.",
    )
    parser.add_argument(
        "--report-in",
        default=None,
        help="Load saved Socratic evaluation JSON instead of re-running LLM synthesis.",
    )
    parser.add_argument(
        "--lint-report",
        default=None,
        help="Optional path to lint_gate.py --json-out report (ignored when file does not exist).",
    )
    parser.add_argument(
        "--include-review-comments",
        action="store_true",
        help="Include inline PR review thread comments and review bodies during evaluation.",
    )
    parser.add_argument(
        "--post-review",
        action="store_true",
        help="Submit or synchronize a formal GitHub Pull Request Review with per-line diff comments.",
    )
    parser.add_argument(
        "--no-post",
        action="store_true",
        help="Evaluate and write --json-out / dismissals without posting GitHub comments or reviews.",
    )
    parser.add_argument(
        "--head-sha",
        default=None,
        help="Explicit pull request head commit SHA for review binding.",
    )
    parser.add_argument(
        "--two-key-is-dv-pr",
        action="store_true",
        help="Mark PR as closing/verifying a DV-XXXX issue so bot never submits APPROVE.",
    )
    parser.add_argument(
        "--two-key-failed",
        action="store_true",
        help="Mark PR as failing Two-Key DV verification.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run deterministically offline without posting GitHub comments or mutating repo state.",
    )
    return parser


def _write_json_out(json_out_path: str | None, outcome: SocraticOutcome) -> None:
    if not json_out_path:
        return
    payload: dict[str, Any] = {
        "status": outcome.status,
        "question": outcome.question,
        "missing_rubrics": list(outcome.missing_rubrics),
        "focus_rubric": outcome.focus_rubric,
    }
    if outcome.dismissal_record is not None:
        payload["dismissal_record"] = outcome.dismissal_record
    if outcome.message:
        payload["message"] = outcome.message
    common.atomic_write_text(Path(json_out_path), json.dumps(payload, indent=2) + "\n")


def _load_outcome_from_report(report_path: Path) -> SocraticOutcome:
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {report_path}")
    raw_dis = raw.get("dismissal_record")
    raw_missing = raw.get("missing_rubrics")
    return SocraticOutcome(
        status=str(raw.get("status") or "needs_justification"),
        question=str(raw.get("question") or ""),
        missing_rubrics=[str(r) for r in raw_missing] if isinstance(raw_missing, list) else [],
        dismissal_record=dict(raw_dis) if isinstance(raw_dis, dict) else None,
        message=str(raw.get("message") or ""),
        focus_rubric=str(raw.get("focus_rubric") or ""),
    )


def _load_optional_lint_report(lint_report_arg: str | None) -> tuple[bool, list[dict[str, Any]]]:
    if not lint_report_arg:
        return True, []
    lr_path = Path(lint_report_arg)
    if not lr_path.is_file():
        return True, []
    try:
        loaded = json.loads(lr_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True, []
    if not isinstance(loaded, dict):
        return True, []
    passed = bool(loaded.get("passed", True))
    findings: list[dict[str, Any]] = []
    if isinstance(loaded.get("all_findings"), list):
        findings.extend(f for f in loaded["all_findings"] if isinstance(f, dict))
    else:
        for pw in loaded.get("policy_warnings") or []:
            if isinstance(pw, dict):
                findings.append(pw)
        for fr in loaded.get("file_results") or []:
            if isinstance(fr, dict):
                for item in fr.get("findings") or []:
                    if isinstance(item, dict):
                        findings.append(item)
    return passed, findings


def _resolve_cli_github_auth(
    repo_slug: str | None,
    *,
    offline: bool,
    api_base: str = "https://api.github.com",
) -> tuple[str, str, str]:
    default_mode = "actions_token" if os.environ.get("GITHUB_ACTIONS", "").lower() == "true" else "token"
    if offline:
        return common.resolve_github_token_for_repo(repo_slug, offline=True), default_mode, ""

    app_creds: common.GitHubAppCredentials | None = None
    try:
        app_creds = common.load_github_app_credentials_from_env()
    except (ValueError, OSError) as exc:
        safe_err = common.scrub_secrets(str(exc))
        print(
            f"NOTICE [GITHUB-APP]: Invalid GitHub App credentials ({safe_err}); falling back to token auth.",
            file=sys.stderr,
        )
        app_creds = None

    if app_creds is not None:
        try:
            tok, _inst_id, disc_slug = common.mint_github_app_installation_token(
                app_creds,
                repo_slug=repo_slug,
                api_base=api_base,
            )
            if tok:
                resolved_slug = (disc_slug or app_creds.app_slug or "").strip()
                return tok, "github_app", resolved_slug
        except Exception as exc:
            safe_err = common.scrub_secrets(str(exc), extra_literals=[app_creds.private_key_pem])
            print(
                f"NOTICE [GITHUB-APP]: Could not mint installation token for {repo_slug or 'app'} "
                f"({safe_err}); falling back to token auth.",
                file=sys.stderr,
            )
        fb_tok = common.resolve_github_token_for_repo(repo_slug, creds=None, offline=True)
        return fb_tok, default_mode, ""

    tok = common.resolve_github_token_for_repo(repo_slug, offline=False, api_base=api_base)
    return tok, default_mode, ""


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        config = common.load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
        return 2

    repo_root = (config.repo_root or Path.cwd()).resolve()
    is_local = args.local is not None
    offline = bool(is_local or args.dry_run)

    pr_file_path: Path | None = Path(args.pr_file) if args.pr_file else None
    diff_file_path: Path | None = Path(args.diff_file) if args.diff_file else None

    if isinstance(args.local, str):
        local_candidate = Path(args.local)
        if not local_candidate.is_file():
            print(f"ERROR [INVALID-ARGS]: Local input file not found: {args.local}.", file=sys.stderr)
            return 2
        if _looks_like_json_bundle(local_candidate) and pr_file_path is None:
            pr_file_path = local_candidate
        elif diff_file_path is None:
            diff_file_path = local_candidate

    pr_bundle: dict[str, Any] = {}
    if pr_file_path is not None:
        if not pr_file_path.is_file():
            print(f"ERROR [INVALID-ARGS]: PR bundle file not found: {pr_file_path}.", file=sys.stderr)
            return 2
        try:
            loaded = json.loads(pr_file_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"ERROR [INVALID-ARGS]: Invalid JSON in {pr_file_path}: {exc}.", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print(f"ERROR [INVALID-ARGS]: PR bundle in {pr_file_path} must be a JSON object.", file=sys.stderr)
            return 2
        pr_bundle = loaded
    elif not offline:
        event_path_env = os.environ.get("GITHUB_EVENT_PATH", "").strip()
        if event_path_env and Path(event_path_env).is_file():
            try:
                ev = json.loads(Path(event_path_env).read_text(encoding="utf-8"))
                if isinstance(ev, dict):
                    if isinstance(ev.get("pull_request"), dict):
                        pr_bundle = ev["pull_request"]
                    elif isinstance(ev.get("issue"), dict) and isinstance(ev["issue"].get("pull_request"), dict):
                        pr_bundle = {"number": ev["issue"].get("number", 0)}
            except json.JSONDecodeError:
                pass

    repo_slug = common.resolve_repo_slug(args.repo, repo_root=repo_root)
    token, auth_mode, app_slug = _resolve_cli_github_auth(repo_slug, offline=offline)

    raw_pr_num = (
        args.pr_number
        if args.pr_number is not None
        else pr_bundle.get("number", pr_bundle.get("pr_number", 0))
    )
    pr_number = _coerce_pr_identifier(raw_pr_num)

    need_pr_fetch = (
        not offline
        and bool(token)
        and bool(repo_slug)
        and pr_file_path is None
        and isinstance(pr_number, int)
        and pr_number > 0
        and "head" not in pr_bundle
        and (
            (args.post_review and not args.head_sha)
            or (
                not args.report_in
                and any(
                    opt is None
                    for opt in (
                        args.pr_title,
                        args.pr_body,
                        args.branch,
                        args.author,
                        args.branch_created_at,
                    )
                )
            )
        )
    )
    if need_pr_fetch and repo_slug:
        owner, repo_name = repo_slug.split("/", 1)
        try:
            fetched_pr = _github_api_request(
                "GET",
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}",
                token,
            )
            if isinstance(fetched_pr, dict):
                pr_bundle = {**pr_bundle, **fetched_pr}
        except RuntimeError as exc:
            print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
            return 1

    bundle_user = pr_bundle.get("user") if isinstance(pr_bundle.get("user"), dict) else {}
    pr_author = str(
        args.author
        or pr_bundle.get("author")
        or pr_bundle.get("rtl_author")
        or bundle_user.get("login")
        or os.environ.get("GITHUB_ACTOR")
        or "contributor"
    ).strip()

    pr_title = str(
        args.pr_title
        if args.pr_title is not None
        else pr_bundle.get("title", "")
    )
    pr_body = str(
        args.pr_body
        if args.pr_body is not None
        else (pr_bundle.get("body") or "")
    )

    head_obj = pr_bundle.get("head") if isinstance(pr_bundle.get("head"), dict) else {}
    branch = str(
        args.branch
        or pr_bundle.get("branch")
        or head_obj.get("ref")
        or os.environ.get("GITHUB_HEAD_REF")
        or ""
    ).strip()
    head_sha = str(
        args.head_sha
        or head_obj.get("sha")
        or pr_bundle.get("head_sha")
        or os.environ.get("GITHUB_SHA")
        or ""
    ).strip()

    raw_created_at = (
        args.branch_created_at
        or pr_bundle.get("branch_created_at")
        or pr_bundle.get("created_at")
    )
    created_at: datetime | None = None
    if raw_created_at is not None and str(raw_created_at).strip():
        try:
            created_at = common.parse_iso_datetime(str(raw_created_at))
        except ValueError as exc:
            print(f"ERROR [INVALID-ARGS]: Invalid creation timestamp: {exc}.", file=sys.stderr)
            return 2

    raw_comments: list[Any] = []
    bundle_comments = pr_bundle.get("comments")
    bundle_rev_comments = pr_bundle.get("review_comments")
    bundle_reviews = pr_bundle.get("reviews")
    has_bundle_lists = any(
        isinstance(lst, list)
        for lst in (bundle_comments, bundle_rev_comments, bundle_reviews)
    )
    if has_bundle_lists:
        combined_bundle_dicts: list[dict[str, Any]] = []
        non_dict_entries: list[Any] = []
        if isinstance(bundle_comments, list):
            for entry in bundle_comments:
                if isinstance(entry, dict):
                    combined_bundle_dicts.append({"_source": "issue", **entry})
                else:
                    non_dict_entries.append(entry)
        if isinstance(bundle_rev_comments, list):
            for entry in bundle_rev_comments:
                if isinstance(entry, dict):
                    combined_bundle_dicts.append({"_source": "review_comment", **entry})
        if isinstance(bundle_reviews, list):
            for entry in bundle_reviews:
                if isinstance(entry, dict) and str(entry.get("body") or "").strip():
                    combined_bundle_dicts.append({"_source": "review_body", **entry})
        if isinstance(bundle_rev_comments, list) or isinstance(bundle_reviews, list):
            combined_bundle_dicts.sort(key=_comment_chronological_key)
        raw_comments.extend(combined_bundle_dicts)
        raw_comments.extend(non_dict_entries)
    elif not offline and token and repo_slug and isinstance(pr_number, int) and pr_number > 0:
        inc_reviews = bool(args.include_review_comments or args.post_review)
        try:
            fetched_comments = fetch_pr_conversation_comments(
                repo_slug,
                pr_number,
                token,
                include_review_comments=inc_reviews,
                include_reviews=inc_reviews,
            )
            raw_comments.extend(fetched_comments)
        except RuntimeError as exc:
            print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
            return 1

    for cli_c in args.comment:
        raw_comments.append(parse_comment_entry(cli_c, default_author=pr_author))

    diff_text = ""
    if diff_file_path is not None:
        if not diff_file_path.is_file():
            print(f"ERROR [INVALID-ARGS]: Diff file not found: {diff_file_path}.", file=sys.stderr)
            return 2
        diff_text = diff_file_path.read_text(encoding="utf-8", errors="replace")
    elif isinstance(pr_bundle.get("diff"), str) and pr_bundle["diff"].strip():
        diff_text = pr_bundle["diff"]
    elif isinstance(pr_bundle.get("patch"), str) and pr_bundle["patch"].strip():
        diff_text = pr_bundle["patch"]
    elif isinstance(pr_bundle.get("diff_file"), str) and pr_bundle["diff_file"].strip():
        bundle_diff_rel = pr_bundle["diff_file"].strip()
        candidates = [Path(bundle_diff_rel)]
        if pr_file_path is not None:
            candidates.append((pr_file_path.parent / bundle_diff_rel).resolve())
        candidates.append((repo_root / bundle_diff_rel).resolve())
        resolved_diff = next((p for p in candidates if p.is_file()), None)
        if resolved_diff is not None:
            diff_text = resolved_diff.read_text(encoding="utf-8", errors="replace")
    elif not offline and token and repo_slug and isinstance(pr_number, int) and pr_number > 0:
        owner, repo_name = repo_slug.split("/", 1)
        try:
            fetched_diff = _github_api_request(
                "GET",
                f"/repos/{owner}/{repo_name}/pulls/{pr_number}",
                token,
                accept="application/vnd.github.v3.diff",
            )
            if isinstance(fetched_diff, str):
                diff_text = fetched_diff
        except RuntimeError as exc:
            print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
            return 1
    elif not args.dry_run:
        base_ref = str(pr_bundle.get("base_ref") or "").strip() or None
        diff_text = _collect_local_git_diff(repo_root, base_ref=base_ref)

    fallback_files: list[str] = []
    raw_files = pr_bundle.get("files") or pr_bundle.get("changed_files")
    if isinstance(raw_files, list):
        for item in raw_files:
            if isinstance(item, str) and item.strip():
                fallback_files.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("filename"), str):
                if item.get("status") != "removed":
                    fallback_files.append(item["filename"])

    bare_dismiss_err_msg = ""
    loaded_from_report = False
    if args.report_in and Path(args.report_in).is_file():
        try:
            outcome = _load_outcome_from_report(Path(args.report_in))
            loaded_from_report = True
            if outcome.status == "bare_dismiss_error":
                bare_dismiss_err_msg = (
                    outcome.question
                    or "Provide a non-empty engineering reason after !dismiss to log the override."
                )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"ERROR [INVALID-ARGS]: Invalid --report-in JSON in {args.report_in}: {exc}.", file=sys.stderr)
            return 2
    else:
        try:
            outcome = evaluate_pr_socratic(
                config,
                diff_text=diff_text,
                pr_number=pr_number,
                pr_author=pr_author,
                pr_title=pr_title,
                pr_body=pr_body,
                branch=branch,
                created_at=created_at,
                comments=raw_comments,
                fallback_files=fallback_files,
                offline=offline,
                workspace_dir=repo_root,
                require_bwrap=False,
            )
        except ValueError as exc:
            bare_dismiss_err_msg = str(exc)
            outcome = SocraticOutcome(
                status="bare_dismiss_error",
                question=bare_dismiss_err_msg,
                missing_rubrics=[],
            )
            _write_json_out(args.json_out, outcome)
            if not args.post_review:
                print(f"ERROR [DISMISS-REASON]: {bare_dismiss_err_msg}", file=sys.stderr)
                return 2

    display_dismissals_target = str(args.dismissals_out) if args.dismissals_out else config.paths.dismissals
    if outcome.status == "dismissed" and outcome.dismissal_record is not None and not loaded_from_report:
        if args.dismissals_out:
            dismissals_path = Path(args.dismissals_out)
        else:
            try:
                dismissals_path = common.resolve_confined_repo_path(repo_root, config.paths.dismissals)
            except ValueError as exc:
                print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
                return 2

        if not args.dry_run or args.dismissals_out:
            try:
                common.append_dismissal_idempotent(dismissals_path, outcome.dismissal_record)
            except ValueError as exc:
                print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
                return 2

    _write_json_out(args.json_out, outcome)

    if not args.no_post:
        if args.post_review:
            diff_analysis = analyze_rtl_diff(diff_text, config, fallback_files=fallback_files)
            lint_passed, lint_findings = _load_optional_lint_report(args.lint_report)
            two_key_ok = not bool(args.two_key_failed)
            two_key_is_dv_pr = bool(args.two_key_is_dv_pr or args.two_key_failed)
            clean_q = ""
            if outcome.status in {"needs_justification", "bare_dismiss_error"}:
                sanitized_outcome_q = strip_raw_rubric_tags(
                    common.scrub_secrets(outcome.question, extra_literals=[token] if token else ())
                )
                if sanitized_outcome_q.strip():
                    try:
                        clean_q = common.enforce_anti_ai_voice(
                            sanitized_outcome_q,
                            max_sentences=3,
                        )
                        clean_q = strip_raw_rubric_tags(clean_q).strip()
                    except ValueError:
                        clean_q = ""
                if not clean_q:
                    if outcome.status == "bare_dismiss_error":
                        clean_q = "Provide a non-empty engineering reason after `!dismiss` to log the override."
                    else:
                        eff_rubric = outcome.focus_rubric or (
                            outcome.missing_rubrics[0] if outcome.missing_rubrics else "goal_link"
                        )
                        clean_q = _build_deterministic_question(eff_rubric, diff_analysis, config)

            if offline:
                blocking_preview = (
                    (not lint_passed)
                    or (not two_key_ok)
                    or (outcome.status in {"needs_justification", "bare_dismiss_error"})
                )
                planned_event = (
                    "REQUEST_CHANGES"
                    if blocking_preview
                    else ("COMMENT" if two_key_is_dv_pr else "APPROVE")
                )
                hunks_preview = common.parse_diff_right_side_hunks(diff_text)
                anchor_preview = (
                    select_socratic_inline_anchor(
                        diff_analysis,
                        outcome.focus_rubric or "goal_link",
                        hunks_preview,
                    )
                    if clean_q
                    else None
                )
                print(
                    f"[DRY-RUN] Planned PR review: event={planned_event}, "
                    f"status={outcome.status}, lint_passed={lint_passed}, "
                    f"socratic_anchor={anchor_preview[0] + ':' + str(anchor_preview[2]) if anchor_preview else 'body'}"
                )
            elif token and repo_slug and isinstance(pr_number, int) and pr_number > 0:
                parsed_all = [parse_comment_entry(c, default_author=pr_author) for c in raw_comments]
                viewer_login = ""
                if auth_mode == "token":
                    try:
                        user_resp = _github_api_request("GET", "/user", token)
                        if isinstance(user_resp, dict) and isinstance(user_resp.get("login"), str):
                            viewer_login = user_resp["login"].strip()
                    except RuntimeError:
                        viewer_login = ""
                elif auth_mode == "github_app" and app_slug:
                    clean_app_slug = app_slug.strip().lower()
                    if clean_app_slug.endswith("[bot]"):
                        clean_app_slug = clean_app_slug[:-5].strip()
                    if clean_app_slug:
                        viewer_login = f"{clean_app_slug}[bot]"
                existing_revs: list[Mapping[str, Any]] | None = None
                if isinstance(bundle_reviews, list):
                    existing_revs = [r for r in bundle_reviews if isinstance(r, Mapping)]
                try:
                    submit_or_sync_pr_review(
                        repo_slug,
                        pr_number,
                        head_sha,
                        pr_author,
                        diff_text,
                        token,
                        socratic_outcome=outcome,
                        clean_question=clean_q,
                        diff_analysis=diff_analysis,
                        lint_findings=lint_findings,
                        lint_passed=lint_passed,
                        two_key_is_dv_pr=two_key_is_dv_pr,
                        two_key_ok=two_key_ok,
                        existing_comments=parsed_all,
                        existing_reviews=existing_revs,
                        max_inline_comments=config.thresholds.max_inline_comments,
                        auth_mode=auth_mode,
                        app_slug=app_slug,
                        viewer_login=viewer_login,
                    )
                except RuntimeError as exc:
                    print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
                    return 1
        elif (
            outcome.status == "needs_justification"
            and not offline
            and token
            and repo_slug
            and isinstance(pr_number, int)
            and pr_number > 0
        ):
            parsed_all = [parse_comment_entry(c, default_author=pr_author) for c in raw_comments]
            existing_bots, _ = partition_comments(parsed_all)
            try:
                post_socratic_comment_idempotent(
                    repo_slug,
                    pr_number,
                    outcome.question,
                    existing_bots,
                    token,
                )
            except RuntimeError as exc:
                print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
                return 1

    if outcome.status == "bare_dismiss_error":
        print(
            f"ERROR [DISMISS-REASON]: {bare_dismiss_err_msg or outcome.question}",
            file=sys.stderr,
        )
        return 2
    if outcome.status == "dismissed":
        print(f"PASS [DISMISSED]: Override logged to {display_dismissals_target}")
        return 0
    if outcome.status in {"prototype_bypass", "below_threshold", "passed"}:
        print(
            outcome.message
            or f"PASS [{outcome.status.upper().replace('_', '-')}]: Socratic check cleared."
        )
        return 0

    print(outcome.question)
    return 1 if args.gate else 0


if __name__ == "__main__":
    sys.exit(main())
