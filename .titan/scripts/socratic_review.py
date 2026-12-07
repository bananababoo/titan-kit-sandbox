#!/usr/bin/env python3
"""Socratic architectural review gatekeeper with !dismiss audit logging and multi-turn rubric tracking."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Sequence
import urllib.error
import urllib.request

if __package__:
    from . import common
else:
    _SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import common  # type: ignore[no-redef]

SOCRATIC_MARKER = "<!-- titan-socratic -->"

RUBRIC_ORDER: tuple[str, ...] = (
    "goal_link",
    "quantitative_ppa",
    "rejected_alternative",
    "corner_case_risks",
)

RUBRIC_DESCRIPTIONS: dict[str, str] = {
    "goal_link": "subsystem and target milestone architectural goal linkage",
    "quantitative_ppa": "quantitative timing, latency, bitwidth, or buffer depth math",
    "rejected_alternative": "at least one rejected microarchitectural alternative and trade-off",
    "corner_case_risks": "reset assertion, overflow/underflow boundary, and handshake stall risks",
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
    r"\b\d+(?:\.\d+)?\s*(?:-\s*)?(?:bits?|bytes?|kb|kib|mb|mib|entries|entry|deep|depth|"
    r"stages?|cycles?|clks?|mhz|ghz|khz|ns|ps|um2|mm2|gates?|luts?|ffs?|flops?|regs?|"
    r"srams?|brams?|macs?|ops?|lanes?|words?|beats?|gb/s|gbps|mb/s|tb/s|mw|uw|w|%|db)\b"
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
    r"\b(?:clear|clears|cleared|flush|flushes|zero|zeroes|deassert|assert|recovery|active|mid-transfer|stall|idle|known|x-prop)\b"
    r"|\b(?:clear|clears|flush|flushes|zero|deassert|assert)\b[^.!?\n]{0,80}\b(?:rst_n|aresetn|reset_n|reset)\b"
    r"|\b(?:overflow|underflow|wrap-?around|saturat(?:e|es|ed|ion|ing)|guard\s+bits?|"
    r"backpressure\s+stall|alternating\s+ready|ready_in\s+stall|out_ready\s+stall|stall\s+every\s+cycle|"
    r"simultaneous\s+push\s+and\s+pop|full\s+depth|empty\s+to\s+full|dropped\s+beats?|double-count(?:ed|ing)?|"
    r"duplicate\s+beats?|deadlock|livelock|starvation|metastab(?:le|ility)|x-propagation|"
    r"corner\s+cases?|edge\s+cases?|boundary\s+conditions?)\b"
    r")",
    re.IGNORECASE,
)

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


def _clean_diff_path(raw_token: str) -> str | None:
    token = raw_token.split("\t", 1)[0].strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        token = token[1:-1]
    if not token or token == "/dev/null":
        return None
    if token.startswith(("a/", "b/")):
        token = token[2:]
    return common.normalize_rel_posix_path(token)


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
            parts = line.split()
            if len(parts) >= 4:
                old_path = _clean_diff_path(parts[2])
                new_path = _clean_diff_path(parts[3])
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
            parsed_old = _clean_diff_path(line[4:])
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
                new_path = _clean_diff_path(line[4:])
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
    )


def parse_comment_entry(raw_entry: Any, default_author: str = "") -> PRComment:
    if isinstance(raw_entry, PRComment):
        return raw_entry
    if isinstance(raw_entry, str):
        body = raw_entry
        author = default_author.strip() or "contributor"
        is_bot = (
            SOCRATIC_MARKER in body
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
        created_raw = raw_entry.get("created_at") or raw_entry.get("timestamp")
        created_at = str(created_raw).strip() if isinstance(created_raw, str) and created_raw.strip() else None
        is_bot = bool(
            raw_entry.get("is_bot") is True
            or user_type.lower() == "bot"
            or author.lower() in {"github-actions[bot]", "github-actions"}
            or author.lower().endswith("[bot]")
            or SOCRATIC_MARKER in body
        )
        return PRComment(author=author, body=body, is_bot=is_bot, created_at=created_at)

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


def scan_dismiss_directive(
    human_comments: Sequence[PRComment],
    fallback_author: str,
) -> tuple[str, tuple[str, str, str | None] | None]:
    """Scan human comments for !dismiss directives.

    Returns ("valid", (author, reason, created_at)), ("empty_reason", None), or ("none", None).
    """
    latest_valid: tuple[int, str, str, str | None] | None = None
    latest_bare_idx = -1

    for idx, comment in enumerate(human_comments):
        for raw_line in comment.body.splitlines():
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


def _normalize_question_for_dedup(text: str) -> str:
    stripped = text.replace(SOCRATIC_MARKER, " ")
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _format_ident_list(items: Sequence[str], limit: int = 3, fallback: str = "the module interface") -> str:
    picked = [item for item in items[:limit] if item]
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
    mod_ref = diff_analysis.modules[0] if diff_analysis.modules else "this RTL block"
    datapath_sigs = _prioritize_signals(diff_analysis.signals, prefer_datapath=True)
    hazard_sigs = _prioritize_signals(diff_analysis.signals, prefer_datapath=False)
    param_or_sig = _format_ident_list(
        [*diff_analysis.parameters[:2], *datapath_sigs[:2]],
        limit=3,
        fallback="its ports and parameters",
    )
    sig_ref = _format_ident_list(
        hazard_sigs,
        limit=3,
        fallback=param_or_sig,
    )

    if variant == 0:
        if rubric == "goal_link":
            raw = (
                f"Which {config.project_name} subsystem and {config.target_milestone} throughput or latency "
                f"budget does {mod_ref} serve? State the architectural requirement and sizing math behind {param_or_sig}."
            )
        elif rubric == "quantitative_ppa":
            raw = (
                f"Quantify the cycle latency, bitwidth or buffer depth, and flip-flop or SRAM cost of {mod_ref} "
                f"across {param_or_sig}. Include the target clock frequency and peak bandwidth calculation."
            )
        elif rubric == "rejected_alternative":
            raw = (
                f"Which alternative microarchitecture did you reject when designing {mod_ref} with {param_or_sig}? "
                f"Give the area, timing, or stall-latency trade-off that ruled out that design."
            )
        else:
            raw = (
                f"How does {mod_ref} prevent overflow, dropped beats, or corrupted state on {sig_ref} "
                f"when reset asserts mid-transfer or downstream backpressure stalls every cycle?"
            )
    else:
        desc = RUBRIC_DESCRIPTIONS.get(rubric, rubric)
        raw = (
            f"{mod_ref} still lacks concrete engineering detail for {desc} on {sig_ref}. "
            f"Provide exact numbers and boundary behavior, or reply with !dismiss and a technical reason."
        )

    return common.enforce_anti_ai_voice(raw, max_sentences=3)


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
    prior_bot_texts = [
        _normalize_question_for_dedup(c.body)
        for c in bot_comments
        if _normalize_question_for_dedup(c.body)
    ]
    prior_set = set(prior_bot_texts)

    chosen_rubric = missing_rubrics[0]
    chosen_variant = 0
    for rubric in missing_rubrics:
        candidate_q = _build_deterministic_question(rubric, diff_analysis, config, variant=0)
        if _normalize_question_for_dedup(candidate_q) not in prior_set:
            chosen_rubric = rubric
            chosen_variant = 0
            break
    else:
        chosen_variant = 1

    if not offline:
        mod_summary = ", ".join(diff_analysis.modules[:4]) or "none"
        param_summary = ", ".join(diff_analysis.parameters[:6]) or "none"
        sig_summary = ", ".join(diff_analysis.signals[:8]) or "none"
        missing_summary = ", ".join(
            f"{r} ({RUBRIC_DESCRIPTIONS.get(r, r)})" for r in missing_rubrics
        )
        prior_questions_block = "\n".join(
            c.body.replace(SOCRATIC_MARKER, "").strip() for c in bot_comments[-3:]
        ) or "None"
        human_replies_block = "\n".join(c.body.strip() for c in human_comments[-4:]) or "None"

        system_instruction = (
            "You are a principal ASIC architect conducting a Socratic RTL design review. "
            "Ask exactly ONE direct engineering question in 1 to 3 sentences targeting the highest-priority "
            "missing justification rubric. Reference concrete module, parameter, and signal names from the diff. "
            "Never include praise, greetings, hedging, bullet lists, or markdown headings, and never repeat "
            "a prior review question verbatim."
        )
        diff_excerpt = diff_text[:12000].strip()
        workspace_note = (
            f"Workspace context: When repository files are present in the current workspace, "
            f"connected hardware modules and existing ADRs under {config.paths.adrs} may be inspected for context.\n"
        )
        diff_block = f"Diff excerpt:\n{diff_excerpt}\n" if diff_excerpt else ""
        user_prompt = (
            f"Project: {config.project_name} ({config.target_milestone})\n"
            f"Configured subsystems: {', '.join(config.subsystems)}\n"
            f"{workspace_note}"
            f"PR Title: {pr_title}\n"
            f"PR Body: {pr_body}\n"
            f"Contributor Replies: {human_replies_block}\n"
            f"Prior Bot Questions (do not repeat): {prior_questions_block}\n"
            f"Changed RTL files: {', '.join(diff_analysis.non_deleted_rtl_files)}\n"
            f"Detected modules: {mod_summary}\n"
            f"Detected parameters: {param_summary}\n"
            f"Detected signals: {sig_summary}\n"
            f"Missing rubrics: {missing_summary}\n"
            f"Focus rubric: {chosen_rubric} ({RUBRIC_DESCRIPTIONS.get(chosen_rubric, chosen_rubric)})\n"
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
                cleaned_llm = common.enforce_anti_ai_voice(
                    common.scrub_secrets(raw_llm),
                    max_sentences=3,
                )
            except ValueError:
                cleaned_llm = ""
            if cleaned_llm and _normalize_question_for_dedup(cleaned_llm) not in prior_set:
                return cleaned_llm

    return _build_deterministic_question(
        chosen_rubric,
        diff_analysis,
        config,
        variant=chosen_variant,
    )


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

    question = synthesize_socratic_question(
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


def _github_get_paginated_list(
    path: str,
    token: str,
    *,
    max_pages: int = 10,
) -> list[Any]:
    batch = _github_api_request("GET", path, token)
    if not isinstance(batch, list):
        return []
    results: list[Any] = list(batch)
    page = 2
    while isinstance(batch, list) and len(batch) == 100 and page <= max_pages:
        if "?" in path:
            paged_path = f"{path}&page={page}"
        else:
            paged_path = f"{path}?per_page=100&page={page}"
        batch = _github_api_request("GET", paged_path, token)
        if isinstance(batch, list):
            results.extend(batch)
        page += 1
    return results


def post_socratic_comment_idempotent(
    repo_slug: str,
    pr_number: int,
    question: str,
    existing_bot_comments: Sequence[PRComment],
    token: str,
) -> bool:
    latest_bot_socratic: str | None = None
    for bot_c in existing_bot_comments:
        if SOCRATIC_MARKER in bot_c.body:
            latest_bot_socratic = _normalize_question_for_dedup(bot_c.body)

    if latest_bot_socratic is not None and latest_bot_socratic == _normalize_question_for_dedup(question):
        return False

    owner, repo_name = repo_slug.split("/", 1)
    comment_body = f"{SOCRATIC_MARKER}\n{question}"
    _github_api_request(
        "POST",
        f"/repos/{owner}/{repo_name}/issues/{pr_number}/comments",
        token,
        payload={"body": comment_body},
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
        help="Write structured evaluation JSON ({status, question, missing_rubrics}) to path.",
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
    payload = {
        "status": outcome.status,
        "question": outcome.question,
        "missing_rubrics": list(outcome.missing_rubrics),
    }
    common.atomic_write_text(Path(json_out_path), json.dumps(payload, indent=2) + "\n")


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

    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    repo_slug = common.resolve_repo_slug(args.repo, repo_root=repo_root)

    raw_pr_num = (
        args.pr_number
        if args.pr_number is not None
        else pr_bundle.get("number", pr_bundle.get("pr_number", 0))
    )
    pr_number = _coerce_pr_identifier(raw_pr_num)

    if (
        not offline
        and token
        and repo_slug
        and pr_file_path is None
        and isinstance(pr_number, int)
        and pr_number > 0
        and "head" not in pr_bundle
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
    ):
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
    if isinstance(bundle_comments, list):
        raw_comments.extend(bundle_comments)
    elif not offline and token and repo_slug and isinstance(pr_number, int) and pr_number > 0:
        owner, repo_name = repo_slug.split("/", 1)
        try:
            fetched_comments = _github_get_paginated_list(
                f"/repos/{owner}/{repo_name}/issues/{pr_number}/comments?per_page=100",
                token,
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
        print(f"ERROR [DISMISS-REASON]: {exc}", file=sys.stderr)
        return 2

    if outcome.status == "dismissed" and outcome.dismissal_record is not None:
        if args.dismissals_out:
            dismissals_path = Path(args.dismissals_out)
            display_target = str(args.dismissals_out)
        else:
            try:
                dismissals_path = common.resolve_confined_repo_path(repo_root, config.paths.dismissals)
            except ValueError as exc:
                print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
                return 2
            display_target = config.paths.dismissals

        if not args.dry_run or args.dismissals_out:
            try:
                common.append_dismissal_idempotent(dismissals_path, outcome.dismissal_record)
            except ValueError as exc:
                print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
                return 2
        _write_json_out(args.json_out, outcome)
        print(f"PASS [DISMISSED]: Override logged to {display_target}")
        return 0

    _write_json_out(args.json_out, outcome)

    if outcome.status in {"prototype_bypass", "below_threshold", "passed"}:
        print(outcome.message)
        return 0

    if not offline and token and repo_slug and isinstance(pr_number, int) and pr_number > 0:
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

    print(outcome.question)
    return 1 if args.gate else 0


if __name__ == "__main__":
    sys.exit(main())
