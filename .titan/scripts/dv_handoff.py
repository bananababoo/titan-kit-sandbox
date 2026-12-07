#!/usr/bin/env python3
"""Post-merge ADR compiler, DV-XXXX Break-This handoff generator, Two-Key DV gate, and Projects v2 sync."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request

if __package__:
    from . import common
    from . import socratic_review
else:
    _SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import common  # type: ignore[no-redef]
    import socratic_review  # type: ignore[no-redef]

DV_META_PREFIX = "<!-- titan-dv-meta:"
_DV_META_RE = re.compile(r"<!--\s*titan-dv-meta:\s*(\{.*?\})\s*-->", re.DOTALL)
_DV_ID_RE = re.compile(r"\b(DV-\d{4})\b", re.IGNORECASE)
_ADR_ID_RE = re.compile(r"\b(ADR-\d{4})\b", re.IGNORECASE)
_CLOSES_ISSUE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*"
    r"(?:"
    r"#(\d+)\b"
    r"|https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)(?![A-Za-z0-9_])"
    r"|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b"
    r")",
    re.IGNORECASE,
)
_ADR_FILENAME_RE = re.compile(r"^ADR-(\d{4})(?:-[A-Za-z0-9_.-]+)?\.md$")
_CONVENTIONAL_PREFIX_RE = re.compile(r"^[a-z]+(?:\([^)]+\))?!?:\s*", re.IGNORECASE)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

PROJECT_COLUMNS: tuple[str, ...] = ("Backlog", "In Progress", "Needs DV", "DV Verified")

_SUBSYSTEM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "compute": ("compute", "pe", "pes", "mac", "alu", "fma", "mul", "systolic", "tensor", "lane", "simd"),
    "memory": ("memory", "mem", "buffer", "buffers", "fifo", "skid", "sram", "cache", "scratchpad", "bank", "dma"),
    "control": ("control", "ctrl", "command", "cmd", "fsm", "sequencer", "scheduler", "csr", "decode", "dispatch"),
    "interconnect": ("interconnect", "noc", "xbar", "crossbar", "router", "arbiter", "axi", "bus", "ring", "mesh"),
    "compiler": ("compiler", "runtime", "isa", "codegen", "driver", "firmware", "assembler", "hal"),
    "workloads": ("workload", "workloads", "benchmark", "kernel", "gemm", "conv", "attention", "trace"),
}


@dataclass(frozen=True)
class CompiledHandoff:
    adr_id: str
    dv_id: str
    adr_filename: str
    adr_markdown: str
    dv_packet: dict[str, Any]
    dv_markdown: str


def normalize_handle(handle: str | None) -> str:
    if not isinstance(handle, str):
        return ""
    return handle.strip().lstrip("@").lower()


def clean_pr_title(raw_title: str, fallback_module: str = "hardware-change") -> str:
    cleaned = raw_title.strip()
    cleaned = re.sub(r"\[(?:adr|prototype)\]\s*", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = _CONVENTIONAL_PREFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return f"Update {fallback_module} architecture"
    return cleaned[0].upper() + cleaned[1:] if cleaned[0].islower() else cleaned


def infer_subsystem(
    config: common.TitanConfig,
    *,
    explicit_subsystem: str | None,
    labels: Sequence[str],
    changed_files: Sequence[str],
    title: str,
    body_and_comments: str,
) -> str:
    if explicit_subsystem and explicit_subsystem.strip():
        target_low = explicit_subsystem.strip().lower()
        for sub in config.subsystems:
            if sub.lower() == target_low or common.slugify(sub) == common.slugify(explicit_subsystem):
                return sub

    for label in labels:
        low = label.strip().lower()
        if low.startswith("subsystem:"):
            sub_slug = low.split(":", 1)[1].strip()
            for sub in config.subsystems:
                if common.slugify(sub) == sub_slug:
                    return sub

    search_text = " ".join([*changed_files, title, body_and_comments]).lower()
    tokens = set(re.findall(r"[a-z0-9_]+", search_text))

    best_sub = config.subsystems[0]
    best_score = -1
    for sub in config.subsystems:
        score = 0
        sub_low = sub.lower()
        if sub_low in search_text:
            score += 6
        sub_words = [w for w in re.findall(r"[a-z0-9]+", sub_low) if len(w) >= 2]
        for word in sub_words:
            if word in tokens:
                score += 3
            for family, kw_list in _SUBSYSTEM_KEYWORDS.items():
                if word.startswith(family[:4]) or family in sub_low:
                    for kw in kw_list:
                        if kw in tokens or any(seg.startswith(kw) for seg in tokens):
                            score += 2
        if score > best_score:
            best_score = score
            best_sub = sub

    return best_sub


def parse_yaml_frontmatter(markdown_text: str) -> dict[str, Any]:
    match = _FRONTMATTER_RE.match(markdown_text)
    if not match:
        return {}
    block = match.group(1)
    result: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in block.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        list_match = re.match(r"^\s*-\s+(.*)$", raw_line)
        if list_match and current_list_key is not None:
            item_val = list_match.group(1).strip().strip("'\"")
            existing = result.setdefault(current_list_key, [])
            if isinstance(existing, list):
                existing.append(item_val)
            continue

        kv_match = re.match(r"^([A-Za-z0-9_]+)\s*:\s*(.*)$", raw_line)
        if not kv_match:
            current_list_key = None
            continue
        key = kv_match.group(1).strip()
        raw_val = kv_match.group(2).strip()
        if raw_val == "":
            result[key] = []
            current_list_key = key
            continue

        current_list_key = None
        if raw_val.lower() in {"null", "~", "none"}:
            result[key] = None
        elif raw_val.lower() == "true":
            result[key] = True
        elif raw_val.lower() == "false":
            result[key] = False
        elif raw_val.isdigit():
            result[key] = int(raw_val)
        elif raw_val.startswith("[") and raw_val.endswith("]"):
            inner = raw_val[1:-1].strip()
            result[key] = (
                [p.strip().strip("'\"") for p in inner.split(",") if p.strip()]
                if inner
                else []
            )
        else:
            result[key] = raw_val.strip("'\"")

    return result


def _yaml_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    text = str(val).strip()
    if not text:
        return '""'
    if any(ch in text for ch in (":", "#", "[", "]", "{", "}")) or text.lower() in {
        "null",
        "true",
        "false",
    }:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def resolve_adr_allocation(
    out_adr_dir: Path,
    source_pr: int | str,
    slug: str,
) -> tuple[int, Path | None]:
    """Determine next 4-digit ADR number, reusing existing ADR when source_pr matches."""
    max_num = 0
    matched_existing: tuple[int, Path] | None = None
    norm_source_pr = str(source_pr).strip() if source_pr not in (0, "0", "", None) else ""

    if out_adr_dir.is_dir():
        for entry in sorted(out_adr_dir.iterdir()):
            if not entry.is_file():
                continue
            fname_match = _ADR_FILENAME_RE.match(entry.name)
            if not fname_match:
                continue
            num = int(fname_match.group(1))
            if num > max_num:
                max_num = num
            if norm_source_pr:
                try:
                    fm = parse_yaml_frontmatter(entry.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                if str(fm.get("source_pr", "")).strip() == norm_source_pr:
                    matched_existing = (num, entry)

    if matched_existing is not None:
        return matched_existing[0], matched_existing[1]
    return max_num + 1, None


def _extract_sentences_matching(
    paragraphs: Sequence[str],
    pattern: re.Pattern[str],
    fallback: str,
) -> str:
    matched: list[str] = []
    seen: set[str] = set()
    for para in paragraphs:
        for raw_sent in re.split(r"(?<=[.?!])\s+", para.strip()):
            sent = raw_sent.strip()
            if not sent:
                continue
            if pattern.search(sent):
                norm = sent.lower()
                if norm not in seen:
                    seen.add(norm)
                    if sent[-1] not in ".?!":
                        sent += "."
                    matched.append(sent)
    if matched:
        return " ".join(matched[:4])
    return fallback


def _build_deterministic_checklist(
    diff_analysis: socratic_review.DiffAnalysis,
    corner_cases_text: str,
    block_name: str,
) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()

    def add_item(text: str) -> None:
        cleaned = re.sub(r"\s+", " ", text).strip().lstrip("-* ")
        if not cleaned:
            return
        if cleaned[-1] not in ".?!":
            cleaned += "."
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            items.append(cleaned)

    cleaned_corner = re.sub(r"^corner\s+cases?\s*:\s*", "", corner_cases_text.strip(), flags=re.IGNORECASE)
    for clause in re.split(r";\s*|\.\s+", cleaned_corner):
        clause_clean = re.sub(r"^(?:and|plus)\s+", "", clause.strip(), flags=re.IGNORECASE)
        if len(clause_clean) >= 24 and (
            socratic_review._CORNER_RESET_HAZARD_RE.search(clause_clean)
            or re.search(r"\b(?:rst|reset|overflow|underflow|stall|ready|valid|clear|full|empty)\b", clause_clean, re.I)
        ):
            verb_led = clause_clean[0].upper() + clause_clean[1:]
            if not re.match(r"^(?:Verify|Assert|Drive|Toggle|Test|Check|Inject)\b", verb_led, re.I):
                verb_led = f"Verify {clause_clean[0].lower() + clause_clean[1:]}"
            add_item(verb_led)

    sigs_lower = {s.lower(): s for s in diff_analysis.signals}
    rst_sig = next(
        (sigs_lower[k] for k in ("rst_n", "aresetn", "reset_n", "rst", "reset") if k in sigs_lower),
        "reset",
    )
    valid_sig = next(
        (sigs_lower[k] for k in ("valid_in", "in_valid", "s_valid", "req_valid") if k in sigs_lower),
        "upstream valid",
    )
    ready_sig = next(
        (sigs_lower[k] for k in ("ready_in", "out_ready", "m_ready", "rsp_ready") if k in sigs_lower),
        "downstream ready",
    )
    param_desc = (
        ", ".join(diff_analysis.parameters[:2])
        if diff_analysis.parameters
        else "configured datapath width and depth"
    )

    if len(items) < 3:
        add_item(
            f"Assert {rst_sig} asynchronously or synchronously during active {valid_sig} traffic on {block_name} "
            f"and confirm internal state and output valid flags clear within 1 cycle."
        )
    if len(items) < 3:
        add_item(
            f"Drive extremal signed and unsigned boundary values across {param_desc} in {block_name} "
            f"to check overflow, wraparound, and full-capacity behavior."
        )
    if len(items) < 3:
        add_item(
            f"Toggle {ready_sig} stall backpressure every cycle under continuous {valid_sig} stimulus on {block_name} "
            f"to confirm zero dropped, duplicated, or out-of-order transfers."
        )

    return items[:6]


def _merge_llm_adr_sections(
    raw_llm: str | None,
    defaults: dict[str, Any],
) -> dict[str, Any]:
    if not raw_llm or not raw_llm.strip():
        return defaults

    scrubbed_raw = common.scrub_secrets(raw_llm)
    merged = dict(defaults)
    candidate_json = scrubbed_raw.strip()
    fence_match = _JSON_FENCE_RE.search(candidate_json)
    if fence_match:
        candidate_json = fence_match.group(1)

    if candidate_json.startswith("{"):
        try:
            parsed = json.loads(candidate_json)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            for key_src, key_dst in (
                ("context", "context"),
                ("decision_and_rationale", "decision"),
                ("rationale", "decision"),
                ("rejected_alternatives", "rejected"),
                ("corner_cases", "corner_cases"),
            ):
                val = parsed.get(key_src)
                if isinstance(val, str) and val.strip():
                    try:
                        merged[key_dst] = common.enforce_anti_ai_voice(
                            common.scrub_secrets(val),
                            max_sentences=3,
                        )
                    except ValueError:
                        pass
            raw_chk = parsed.get("checklist")
            if isinstance(raw_chk, list):
                cleaned_chk = [
                    common.strip_suggestion_blocks(common.scrub_secrets(str(item))).strip()
                    for item in raw_chk
                    if isinstance(item, str)
                    and common.strip_suggestion_blocks(common.scrub_secrets(str(item))).strip()
                ]
                if len(cleaned_chk) >= 2:
                    merged["checklist"] = cleaned_chk[:6]
            return merged

    if "## " in scrubbed_raw:
        sections: dict[str, list[str]] = {}
        current: str | None = None
        for line in scrubbed_raw.splitlines():
            if line.startswith("## "):
                current = line[3:].strip().lower()
                sections[current] = []
            elif current is not None:
                sections[current].append(line)
        for sec_name, sec_lines in sections.items():
            body_txt = "\n".join(sec_lines).strip()
            if not body_txt:
                continue
            try:
                sanitized = common.enforce_anti_ai_voice(
                    common.scrub_secrets(body_txt),
                    max_sentences=3,
                )
            except ValueError:
                continue
            if "context" in sec_name:
                merged["context"] = sanitized
            elif "decision" in sec_name or "rationale" in sec_name or "quantitative" in sec_name:
                merged["decision"] = sanitized
            elif "reject" in sec_name or "alternative" in sec_name:
                merged["rejected"] = sanitized
            elif "corner" in sec_name or "risk" in sec_name or "reset" in sec_name:
                merged["corner_cases"] = sanitized
        return merged

    try:
        lead = common.enforce_anti_ai_voice(scrubbed_raw, max_sentences=3)
        merged["context"] = lead
    except ValueError:
        pass
    return merged


def compile_handoff_artifacts(
    config: common.TitanConfig,
    *,
    adr_num: int,
    source_pr: int | str,
    pr_title: str,
    pr_body: str,
    rtl_author: str,
    subsystem: str,
    changed_files: Sequence[str],
    diff_analysis: socratic_review.DiffAnalysis,
    human_comments: Sequence[socratic_review.PRComment],
    merged_date: str,
    created_at_iso: str,
    offline: bool,
    diff_text: str = "",
    workspace_dir: Path | None = None,
    require_bwrap: bool = False,
) -> CompiledHandoff:
    adr_id = f"ADR-{adr_num:04d}"
    dv_id = f"DV-{adr_num:04d}"

    primary_block = (
        diff_analysis.modules[0]
        if diff_analysis.modules
        else (Path(changed_files[0]).stem if changed_files else "rtl_block")
    )
    clean_title = clean_pr_title(pr_title, fallback_module=primary_block)
    slug = common.slugify(clean_title)[:64].strip("-") or common.slugify(primary_block)
    adr_filename = f"{adr_id}-{slug}.md"

    paragraphs: list[str] = []
    if pr_body.strip():
        paragraphs.extend(p.strip() for p in pr_body.strip().split("\n\n") if p.strip())
    for comment in human_comments:
        if comment.body.strip() and not socratic_review._DISMISS_LINE_RE.match(comment.body.strip()):
            paragraphs.extend(p.strip() for p in comment.body.strip().split("\n\n") if p.strip())

    combined_text = "\n\n".join(paragraphs)

    default_context = (
        paragraphs[0]
        if paragraphs
        else (
            f"Introduces {primary_block} in the {subsystem} subsystem for {config.target_milestone} "
            f"(PR #{source_pr})."
        )
    )
    default_decision = _extract_sentences_matching(
        paragraphs,
        socratic_review._QUANT_UNIT_RE,
        fallback=(
            f"Implements {primary_block} across {', '.join(diff_analysis.non_deleted_rtl_files or changed_files)} "
            f"with parameters {', '.join(diff_analysis.parameters) or 'default widths'}."
        ),
    )
    default_rejected = _extract_sentences_matching(
        paragraphs,
        socratic_review._REJECTED_ALT_RE,
        fallback=(
            f"Selected the committed {primary_block} register-transfer structure over unpipelined or "
            f"unbuffered alternatives to preserve timing and handshake modularity."
        ),
    )
    default_corner = _extract_sentences_matching(
        paragraphs,
        socratic_review._CORNER_RESET_HAZARD_RE,
        fallback=(
            f"Requires directed and constrained-random verification of reset assertion, parameter boundary "
            f"values, and backpressure stalls on {primary_block}."
        ),
    )
    default_checklist = _build_deterministic_checklist(
        diff_analysis,
        default_corner,
        primary_block,
    )

    sections: dict[str, Any] = {
        "context": default_context,
        "decision": default_decision,
        "rejected": default_rejected,
        "corner_cases": default_corner,
        "checklist": default_checklist,
    }

    if not offline:
        system_instruction = (
            "You compile merged hardware pull requests and Socratic review threads into concise, factual "
            "Architecture Decision Record sections and a DV Break-This checklist. Return JSON with keys: "
            "context, decision_and_rationale, rejected_alternatives, corner_cases, and checklist (array of 3-5 "
            "concrete verification items). Use zero filler praise, zero hedging, zero fenced suggestion blocks, "
            "and 1 to 3 sentences per section. All required PR and diff context is inside <TASK_INPUT>; answer "
            "directly without calling run_command, write_file, edit_file, or search_web."
        )
        diff_excerpt = diff_text[:12000].strip()
        diff_block = f"Diff excerpt:\n{diff_excerpt}\n" if diff_excerpt else ""
        user_prompt = (
            f"Project: {config.project_name} ({config.target_milestone})\n"
            f"Subsystem: {subsystem}\n"
            f"ADR ID: {adr_id} / DV ID: {dv_id}\n"
            f"PR #{source_pr}: {clean_title}\n"
            f"RTL Author: {rtl_author}\n"
            f"Files: {', '.join(changed_files)}\n"
            f"Modules: {', '.join(diff_analysis.modules)}\n"
            f"Parameters: {', '.join(diff_analysis.parameters)}\n"
            f"Signals: {', '.join(diff_analysis.signals[:12])}\n"
            f"PR Body & Socratic Q&A:\n{combined_text}\n"
            f"{diff_block}"
        )
        llm_resp = common.generate_llm_text(
            config,
            system_instruction,
            user_prompt,
            offline=False,
            workspace_dir=workspace_dir,
            require_bwrap=require_bwrap,
        )
        sections = _merge_llm_adr_sections(llm_resp, sections)

    wiki_targets: list[str] = [subsystem, config.target_milestone]
    seen_wiki: set[str] = {w.lower() for w in wiki_targets}

    block_candidates = list(diff_analysis.modules)
    if not block_candidates:
        for fpath in diff_analysis.non_deleted_rtl_files:
            stem = Path(fpath).stem
            if stem:
                block_candidates.append(stem)

    for blk in block_candidates[:4]:
        if blk.lower() not in seen_wiki:
            seen_wiki.add(blk.lower())
            wiki_targets.append(blk)

    for adr_ref_match in _ADR_ID_RE.finditer(combined_text):
        ref_adr = adr_ref_match.group(1).upper()
        if ref_adr != adr_id and ref_adr.lower() not in seen_wiki:
            seen_wiki.add(ref_adr.lower())
            wiki_targets.append(ref_adr)

    if dv_id.lower() not in seen_wiki:
        seen_wiki.add(dv_id.lower())
        wiki_targets.append(dv_id)

    wiki_links_line = ", ".join(f"[[{target}]]" for target in wiki_targets) + "."

    files_yaml = (
        "\n".join(f"  - {common.normalize_rel_posix_path(f)}" for f in changed_files)
        if changed_files
        else "  []"
    )
    frontmatter_lines = [
        "---",
        f"id: {adr_id}",
        f"title: {_yaml_scalar(clean_title)}",
        "status: accepted",
        f"subsystem: {_yaml_scalar(subsystem)}",
        f"milestone: {_yaml_scalar(config.target_milestone)}",
        f"source_pr: {_yaml_scalar(source_pr)}",
        f"rtl_author: {_yaml_scalar(rtl_author)}",
        f"dv_issue: {dv_id}",
        "superseded_by: null",
        f"date: {merged_date}",
        "files:" if changed_files else "files: []",
    ]
    if changed_files:
        frontmatter_lines.append(files_yaml)
    frontmatter_lines.append("---")

    adr_markdown = (
        "\n".join(frontmatter_lines)
        + f"\n\n# {adr_id}: {clean_title}\n\n"
        + f"Linked context: {wiki_links_line}\n\n"
        + f"## Context\n{sections['context']}\n\n"
        + f"## Decision and quantitative rationale\n{sections['decision']}\n\n"
        + f"## Rejected alternatives\n{sections['rejected']}\n\n"
        + f"## Corner cases and reset risks\n{sections['corner_cases']}\n"
    )

    checklist_structs = [
        {"id": f"chk-{idx}", "text": item_txt, "done": False}
        for idx, item_txt in enumerate(sections["checklist"], start=1)
    ]
    sub_label = f"subsystem:{common.slugify(subsystem)}"
    dv_title = f"{dv_id}: Verify {primary_block} reset, boundary, and backpressure behavior"

    dv_packet: dict[str, Any] = {
        "dv_id": dv_id,
        "adr_id": adr_id,
        "title": dv_title,
        "source_pr": source_pr,
        "rtl_author": rtl_author,
        "subsystem": subsystem,
        "labels": ["needs-dv", sub_label],
        "project_column": "Needs DV",
        "created_at": created_at_iso,
        "verified_by": None,
        "checklist": checklist_structs,
    }

    meta_payload = json.dumps(
        {
            "dv_id": dv_id,
            "adr_id": adr_id,
            "source_pr": source_pr,
            "rtl_author": rtl_author,
            "subsystem": subsystem,
        },
        separators=(",", ":"),
    )
    checklist_md = "\n".join(f"- [ ] {entry['text']}" for entry in checklist_structs)
    dv_markdown = (
        f"<!-- titan-dv-meta: {meta_payload} -->\n\n"
        f"# {dv_title}\n\n"
        f"Linked artifacts: [[{adr_id}]], [[{subsystem}]], [[{primary_block}]].\n\n"
        f"- **Source PR:** #{source_pr}\n"
        f"- **RTL Author (ineligible to verify under Two-Key DV Rule):** `{rtl_author}`\n"
        f"- **Subsystem:** {subsystem}\n"
        f"- **Project Column:** Needs DV\n"
        f"- **Labels:** `needs-dv`, `{sub_label}`\n\n"
        f"## Break-This Checklist\n"
        f"{checklist_md}\n"
    )

    return CompiledHandoff(
        adr_id=adr_id,
        dv_id=dv_id,
        adr_filename=adr_filename,
        adr_markdown=adr_markdown,
        dv_packet=dv_packet,
        dv_markdown=dv_markdown,
    )


def parse_dv_packet_file(packet_path: Path) -> dict[str, Any]:
    raw_text = packet_path.read_text(encoding="utf-8", errors="replace")
    if packet_path.suffix.lower() == ".json" or raw_text.lstrip().startswith("{"):
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            raise ValueError(f"DV packet JSON in {packet_path} must be an object.")
        return parsed

    meta_match = _DV_META_RE.search(raw_text)
    if meta_match:
        parsed_meta = json.loads(meta_match.group(1))
        if isinstance(parsed_meta, dict):
            return parsed_meta

    fm = parse_yaml_frontmatter(raw_text)
    if fm:
        return fm

    raise ValueError(f"Could not extract DV metadata from {packet_path}.")


def extract_dv_meta_from_issue_body(body: str) -> dict[str, Any] | None:
    if not body:
        return None
    match = _DV_META_RE.search(body)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _lookup_rtl_author_in_adrs(adrs_dir: Path, dv_id: str) -> tuple[bool, str]:
    """Return (found_dv_record, rtl_author) by scanning ADR frontmatter in adrs_dir."""
    if not adrs_dir.is_dir():
        return False, ""
    target = dv_id.upper()
    for path in sorted(adrs_dir.glob("ADR-*.md")):
        try:
            fm = parse_yaml_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        fm_dv = str(fm.get("dv_issue") or "").strip().upper()
        if fm_dv == target:
            author = str(fm.get("rtl_author") or "").strip()
            return True, author
    return False, ""


def _lookup_rtl_author_in_dv_dirs(dv_dirs: Sequence[Path], dv_id: str) -> tuple[bool, str]:
    target = dv_id.upper()
    for directory in dv_dirs:
        if not directory.is_dir():
            continue
        for ext in (".json", ".md"):
            candidate = directory / f"{target}{ext}"
            if candidate.is_file():
                try:
                    data = parse_dv_packet_file(candidate)
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                author = str(data.get("rtl_author") or "").strip()
                return True, author
    return False, ""


def _extract_closed_issue_numbers(text: str, repo_slug: str | None = None) -> list[int]:
    norm_slug = (repo_slug or "").strip().strip("/").lower()
    closed_nums: list[int] = []
    seen: set[int] = set()
    for match in _CLOSES_ISSUE_RE.finditer(text):
        local_num, url_slug, url_num, ref_slug, ref_num = match.groups()
        target_slug = url_slug or ref_slug
        if target_slug and norm_slug and target_slug.strip().lower() != norm_slug:
            continue
        raw_num = local_num or url_num or ref_num
        if not raw_num:
            continue
        num = int(raw_num)
        if num not in seen:
            seen.add(num)
            closed_nums.append(num)
    return closed_nums


def verify_two_key_rule(
    *,
    dv_pr_author: str,
    dv_packet_path: Path | None = None,
    pr_title: str = "",
    pr_body: str = "",
    adrs_dir: Path | None = None,
    dv_dirs: Sequence[Path] = (),
    embedded_issues: Sequence[dict[str, Any]] = (),
    repo_slug: str | None = None,
    token: str = "",
    offline: bool = True,
) -> tuple[bool, str]:
    dv_tokens: list[str] = []
    seen_dv: set[str] = set()
    combined_pr_text = f"{pr_title}\n{pr_body}"

    for match in _DV_ID_RE.finditer(combined_pr_text):
        tok = match.group(1).upper()
        if tok not in seen_dv:
            seen_dv.add(tok)
            dv_tokens.append(tok)

    closed_issue_nums = _extract_closed_issue_numbers(combined_pr_text, repo_slug=repo_slug)

    if dv_packet_path is None and not dv_tokens and not closed_issue_nums:
        return True, "PASS [NO-DV-ISSUE]: PR does not reference or close any DV-XXXX verification packet."

    norm_verifier = normalize_handle(dv_pr_author)
    if not norm_verifier:
        return False, "ERROR [TWO-KEY-VIOLATION]: Missing --dv-pr-author handle for DV verification check."

    resolved_packets: list[tuple[str, str]] = []

    if dv_packet_path is not None:
        if not dv_packet_path.is_file():
            return False, f"ERROR [TWO-KEY-VIOLATION]: DV packet file does not exist: {dv_packet_path}."
        try:
            pkt = parse_dv_packet_file(dv_packet_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return False, f"ERROR [TWO-KEY-VIOLATION]: Invalid DV packet {dv_packet_path}: {exc}"
        pkt_id = str(pkt.get("dv_id") or pkt.get("dv_issue") or dv_packet_path.stem).strip()
        pkt_rtl_author = str(pkt.get("rtl_author") or "").strip()
        resolved_packets.append((pkt_id, pkt_rtl_author))

    issues_by_num: dict[int, dict[str, Any]] = {}
    issues_by_dv_id: dict[str, dict[str, Any]] = {}
    for issue_obj in embedded_issues:
        if not isinstance(issue_obj, dict) or issue_obj.get("pull_request") is not None:
            continue
        if isinstance(issue_obj.get("number"), int):
            issues_by_num[issue_obj["number"]] = issue_obj
        meta = extract_dv_meta_from_issue_body(str(issue_obj.get("body") or ""))
        if meta and isinstance(meta.get("dv_id"), str):
            issues_by_dv_id[meta["dv_id"].upper()] = issue_obj

    for dv_id in dv_tokens:
        if any(existing_id.upper() == dv_id for existing_id, _ in resolved_packets):
            continue
        found, rtl_author = _lookup_rtl_author_in_dv_dirs(dv_dirs, dv_id)
        if not found and adrs_dir is not None:
            found, rtl_author = _lookup_rtl_author_in_adrs(adrs_dir, dv_id)
        if not found and dv_id in issues_by_dv_id:
            meta = extract_dv_meta_from_issue_body(str(issues_by_dv_id[dv_id].get("body") or ""))
            if meta is not None:
                found = True
                rtl_author = str(meta.get("rtl_author") or "").strip()
        if not found and not offline and token and repo_slug:
            owner, repo_name = repo_slug.split("/", 1)
            try:
                open_and_closed = socratic_review._github_get_paginated_list(
                    f"/repos/{owner}/{repo_name}/issues?state=all&per_page=100",
                    token,
                )
                for item in open_and_closed:
                    if not isinstance(item, dict) or item.get("pull_request") is not None:
                        continue
                    title_str = str(item.get("title") or "")
                    body_str = str(item.get("body") or "")
                    meta = extract_dv_meta_from_issue_body(body_str)
                    if (meta and str(meta.get("dv_id") or "").upper() == dv_id) or (
                        dv_id in title_str.upper()
                    ):
                        found = True
                        rtl_author = str((meta or {}).get("rtl_author") or "").strip()
                        break
            except RuntimeError as exc:
                return False, f"ERROR [GITHUB-API]: {exc}"

        if not found:
            return (
                False,
                f"ERROR [TWO-KEY-VIOLATION]: Referenced packet {dv_id} could not be resolved in DV packets or ADRs.",
            )
        resolved_packets.append((dv_id, rtl_author))

    for issue_num in closed_issue_nums:
        issue_data = issues_by_num.get(issue_num)
        if issue_data is None and not offline and token and repo_slug:
            owner, repo_name = repo_slug.split("/", 1)
            try:
                fetched = socratic_review._github_api_request(
                    "GET",
                    f"/repos/{owner}/{repo_name}/issues/{issue_num}",
                    token,
                )
                if isinstance(fetched, dict) and fetched.get("pull_request") is None:
                    issue_data = fetched
            except RuntimeError as exc:
                return False, f"ERROR [GITHUB-API]: {exc}"

        if issue_data is None or issue_data.get("pull_request") is not None:
            continue

        body_str = str(issue_data.get("body") or "")
        title_str = str(issue_data.get("title") or "")
        raw_labels = issue_data.get("labels") or []
        label_names = {
            (lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)).strip().lower()
            for lbl in raw_labels
        }
        meta = extract_dv_meta_from_issue_body(body_str)
        dv_match = _DV_ID_RE.search(title_str)

        is_dv_issue = (
            meta is not None
            or dv_match is not None
            or "needs-dv" in label_names
            or "dv-verified" in label_names
        )
        if not is_dv_issue:
            continue

        pkt_id = (
            str(meta.get("dv_id")).upper()
            if meta and meta.get("dv_id")
            else (dv_match.group(1).upper() if dv_match else f"#{issue_num}")
        )
        rtl_author = str((meta or {}).get("rtl_author") or "").strip()
        if not rtl_author and adrs_dir is not None and pkt_id.startswith("DV-"):
            _, rtl_author = _lookup_rtl_author_in_adrs(adrs_dir, pkt_id)
        resolved_packets.append((pkt_id, rtl_author))

    if not resolved_packets:
        return True, "PASS [NO-DV-ISSUE]: Closed GitHub issues are not DV-XXXX verification packets."

    verified_ids: list[str] = []
    for pkt_id, raw_rtl_author in resolved_packets:
        norm_rtl = normalize_handle(raw_rtl_author)
        if not norm_rtl:
            return (
                False,
                f"ERROR [TWO-KEY-VIOLATION]: DV packet {pkt_id} is missing required rtl_author metadata.",
            )
        if norm_verifier == norm_rtl:
            return (
                False,
                f"ERROR [TWO-KEY-VIOLATION]: PR author '{dv_pr_author}' matches rtl_author '{raw_rtl_author}' "
                f"on {pkt_id}; independent verification is required.",
            )
        verified_ids.append(f"{pkt_id} (rtl_author={raw_rtl_author})")

    return (
        True,
        f"PASS [TWO-KEY-VERIFIED]: Independent verifier '{dv_pr_author}' cleared {', '.join(verified_ids)}.",
    )


def _github_graphql(query: str, variables: dict[str, Any], token: str) -> dict[str, Any]:
    resp = socratic_review._github_api_request(
        "POST",
        "/graphql",
        token,
        payload={"query": query, "variables": variables},
    )
    if not isinstance(resp, dict):
        raise RuntimeError("Unexpected non-JSON GraphQL response from GitHub")
    if resp.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {resp['errors']}")
    return resp.get("data") or {}


def _is_projects_v2_permission_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(
        marker in low
        for marker in (
            "insufficient_scopes",
            "forbidden",
            "resource not accessible",
            "not been granted the required scopes",
            "failed (403)",
        )
    )


def _sync_item_to_project_column(
    repo_slug: str,
    board_title: str,
    content_node_id: str,
    target_column: str,
    token: str,
) -> bool:
    owner, repo_name = repo_slug.split("/", 1)
    lookup_query = """
    query($owner: String!, $name: String!) {
      repository(owner: $owner, name: $name) {
        projectsV2(first: 50) {
          nodes {
            id
            title
            fields(first: 30) {
              nodes {
                ... on ProjectV2SingleSelectField {
                  id
                  name
                  options { id name }
                }
              }
            }
          }
        }
        owner {
          ... on Organization {
            projectsV2(first: 50) {
              nodes {
                id
                title
                fields(first: 30) {
                  nodes {
                    ... on ProjectV2SingleSelectField {
                      id
                      name
                      options { id name }
                    }
                  }
                }
              }
            }
          }
          ... on User {
            projectsV2(first: 50) {
              nodes {
                id
                title
                fields(first: 30) {
                  nodes {
                    ... on ProjectV2SingleSelectField {
                      id
                      name
                      options { id name }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    try:
        data = _github_graphql(lookup_query, {"owner": owner, "name": repo_name}, token)
        repo_node = data.get("repository") or {}
        repo_projects = ((repo_node.get("projectsV2") or {}).get("nodes")) or []
        owner_projects = (((repo_node.get("owner") or {}).get("projectsV2") or {}).get("nodes")) or []
        project = next(
            (
                p
                for p in (*repo_projects, *owner_projects)
                if isinstance(p, dict) and p.get("title") == board_title
            ),
            None,
        )
        if not project or not project.get("id"):
            return False

        project_id = project["id"]
        fields = ((project.get("fields") or {}).get("nodes")) or []
        status_field = next((f for f in fields if isinstance(f, dict) and f.get("name") == "Status"), None)
        if not status_field or not status_field.get("id"):
            return False

        options = status_field.get("options") or []
        target_opt = next((o for o in options if isinstance(o, dict) and o.get("name") == target_column), None)
        if not target_opt or not target_opt.get("id"):
            return False

        add_mutation = """
        mutation($projectId: ID!, $contentId: ID!) {
          addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
            item { id }
          }
        }
        """
        added = _github_graphql(
            add_mutation,
            {"projectId": project_id, "contentId": content_node_id},
            token,
        )
        item_id = ((added.get("addProjectV2ItemById") or {}).get("item") or {}).get("id")
        if not item_id:
            return False

        set_status_mutation = """
        mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
          updateProjectV2ItemFieldValue(
            input: {
              projectId: $projectId,
              itemId: $itemId,
              fieldId: $fieldId,
              value: { singleSelectOptionId: $optionId }
            }
          ) {
            projectV2Item { id }
          }
        }
        """
        _github_graphql(
            set_status_mutation,
            {
                "projectId": project_id,
                "itemId": item_id,
                "fieldId": status_field["id"],
                "optionId": target_opt["id"],
            },
            token,
        )
        return True
    except RuntimeError as exc:
        if _is_projects_v2_permission_error(exc):
            print(
                "WARNING [PROJECT-SYNC]: Skipping Projects v2 board sync (token lacks Projects v2 permission).",
                file=sys.stderr,
            )
            return False
        raise


def create_or_reconcile_live_dv_issue(
    config: common.TitanConfig,
    repo_slug: str,
    handoff: CompiledHandoff,
    token: str,
) -> int:
    owner, repo_name = repo_slug.split("/", 1)
    existing_issues = socratic_review._github_get_paginated_list(
        f"/repos/{owner}/{repo_name}/issues?state=all&per_page=100",
        token,
    )
    matched_issue: dict[str, Any] | None = None
    for item in existing_issues:
        if not isinstance(item, dict) or item.get("pull_request") is not None:
            continue
        meta = extract_dv_meta_from_issue_body(str(item.get("body") or ""))
        if meta and (
            str(meta.get("dv_id") or "").upper() == handoff.dv_id
            or str(meta.get("source_pr") or "") == str(handoff.dv_packet["source_pr"])
        ):
            matched_issue = item
            break

    if matched_issue is None:
        created = socratic_review._github_api_request(
            "POST",
            f"/repos/{owner}/{repo_name}/issues",
            token,
            payload={
                "title": handoff.dv_packet["title"],
                "body": handoff.dv_markdown,
                "labels": handoff.dv_packet["labels"],
            },
        )
        if not isinstance(created, dict):
            raise RuntimeError("Failed to create GitHub DV issue")
        matched_issue = created

    node_id = matched_issue.get("node_id")
    if isinstance(node_id, str) and node_id:
        board_title = f"{config.project_name} Board"
        _sync_item_to_project_column(repo_slug, board_title, node_id, "Needs DV", token)

    return int(matched_issue.get("number", 0))


def build_project_sync_plan(
    config: common.TitanConfig,
    repo_slug: str,
    event_data: dict[str, Any] | None,
) -> dict[str, Any]:
    board_title = f"{config.project_name} Board"
    operations: list[dict[str, Any]] = []
    two_key_violation: str | None = None

    if isinstance(event_data, dict):
        sender = ((event_data.get("sender") or {}).get("login")) or ""
        if isinstance(event_data.get("issue"), dict):
            issue = event_data["issue"]
            issue_num = issue.get("number")
            node_id = issue.get("node_id", "")
            state = str(issue.get("state") or "open").lower()
            assignees = issue.get("assignees") or []
            raw_labels = issue.get("labels") or []
            label_names = {
                (lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)).strip().lower()
                for lbl in raw_labels
            }
            meta = extract_dv_meta_from_issue_body(str(issue.get("body") or ""))
            title_str = str(issue.get("title") or "")
            is_dv = meta is not None or bool(_DV_ID_RE.search(title_str)) or ("needs-dv" in label_names)

            if is_dv:
                if state == "closed":
                    rtl_author = str((meta or {}).get("rtl_author") or "").strip()
                    closer = str(
                        ((issue.get("closed_by") or {}).get("login"))
                        or issue.get("verified_by")
                        or sender
                    ).strip()
                    if rtl_author and closer and normalize_handle(closer) == normalize_handle(rtl_author):
                        two_key_violation = (
                            f"Issue #{issue_num} closed by rtl_author '{closer}'; "
                            f"keeping status 'Needs DV' and reopening."
                        )
                        operations.append(
                            {
                                "kind": "reopen_two_key_violation",
                                "issue_number": issue_num,
                                "node_id": node_id,
                                "target_column": "Needs DV",
                                "keep_label": "needs-dv",
                            }
                        )
                    else:
                        operations.append(
                            {
                                "kind": "verify_dv_issue",
                                "issue_number": issue_num,
                                "node_id": node_id,
                                "target_column": "DV Verified",
                                "remove_label": "needs-dv",
                                "add_label": "dv-verified",
                            }
                        )
                else:
                    operations.append(
                        {
                            "kind": "sync_issue",
                            "issue_number": issue_num,
                            "node_id": node_id,
                            "target_column": "Needs DV",
                        }
                    )
            elif state == "open":
                target_col = "In Progress" if assignees else "Backlog"
                operations.append(
                    {
                        "kind": "sync_issue",
                        "issue_number": issue_num,
                        "node_id": node_id,
                        "target_column": target_col,
                    }
                )
        elif isinstance(event_data.get("pull_request"), dict):
            pr = event_data["pull_request"]
            pr_num = pr.get("number")
            node_id = pr.get("node_id", "")
            pr_state = str(pr.get("state") or "open").lower()
            if pr_state == "open":
                operations.append(
                    {
                        "kind": "sync_pull_request",
                        "pr_number": pr_num,
                        "node_id": node_id,
                        "target_column": "In Progress",
                    }
                )

    if not operations:
        operations = [
            {
                "kind": "reconcile_rule",
                "condition": "open unassigned non-DV issues",
                "target_column": "Backlog",
            },
            {
                "kind": "reconcile_rule",
                "condition": "assigned issues and open pull requests",
                "target_column": "In Progress",
            },
            {
                "kind": "reconcile_rule",
                "condition": "open issues labeled needs-dv",
                "target_column": "Needs DV",
            },
            {
                "kind": "reconcile_rule",
                "condition": "closed DV-XXXX issues cleared by Two-Key DV rule",
                "target_column": "DV Verified",
                "label_swap": {"remove": "needs-dv", "add": "dv-verified"},
            },
        ]

    return {
        "repository": repo_slug,
        "board_title": board_title,
        "columns": list(PROJECT_COLUMNS),
        "two_key_violation": two_key_violation,
        "operations": operations,
    }


def execute_live_project_sync(plan: dict[str, Any], token: str) -> int:
    owner, repo_name = plan["repository"].split("/", 1)
    board_title = plan["board_title"]

    for op in plan["operations"]:
        kind = op.get("kind")
        node_id = str(op.get("node_id") or "")
        target_col = str(op.get("target_column") or "")
        issue_num = op.get("issue_number")

        if kind == "reopen_two_key_violation" and isinstance(issue_num, int):
            socratic_review._github_api_request(
                "PATCH",
                f"/repos/{owner}/{repo_name}/issues/{issue_num}",
                token,
                payload={"state": "open"},
            )
            if node_id and target_col:
                _sync_item_to_project_column(plan["repository"], board_title, node_id, target_col, token)
        elif kind == "verify_dv_issue" and isinstance(issue_num, int):
            rem = urllib.parse.quote(str(op["remove_label"]), safe="")
            try:
                socratic_review._github_api_request(
                    "DELETE",
                    f"/repos/{owner}/{repo_name}/issues/{issue_num}/labels/{rem}",
                    token,
                )
            except RuntimeError:
                pass
            socratic_review._github_api_request(
                "POST",
                f"/repos/{owner}/{repo_name}/issues/{issue_num}/labels",
                token,
                payload={"labels": [op["add_label"]]},
            )
            if node_id and target_col:
                _sync_item_to_project_column(plan["repository"], board_title, node_id, target_col, token)
        elif kind in {"sync_issue", "sync_pull_request"} and node_id and target_col:
            _sync_item_to_project_column(plan["repository"], board_title, node_id, target_col, token)

    if plan.get("two_key_violation"):
        print(f"ERROR [TWO-KEY-VIOLATION]: {plan['two_key_violation']}", file=sys.stderr)
        return 1
    print(f"PASS [PROJECT-SYNC]: Reconciled '{board_title}' across {', '.join(PROJECT_COLUMNS)}.")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compile merged RTL PRs into ADRs and DV-XXXX packets, check Two-Key DV sign-off, and sync Projects v2."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<name>).")
    parser.add_argument(
        "--local",
        nargs="?",
        const=True,
        default=None,
        help="Run offline without network/API calls; optionally pass a PR JSON bundle or unified diff path.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print planned operations offline without mutating repo files.")
    parser.add_argument("--pr-file", default=None, help="Path to PR bundle JSON.")
    parser.add_argument("--diff-file", default=None, help="Path to unified diff patch.")
    parser.add_argument("--pr-number", default=None, help="Pull request number.")
    parser.add_argument("--pr-title", default=None, help="Pull request title.")
    parser.add_argument("--pr-body", default=None, help="Pull request body.")
    parser.add_argument("--rtl-author", "--author", dest="rtl_author", default=None, help="RTL pull request author handle.")
    parser.add_argument("--out-adr-dir", default=None, help="Output directory for generated ADR-XXXX-*.md files.")
    parser.add_argument("--out-dv-dir", default=None, help="Output directory for local DV-XXXX.json and DV-XXXX.md packets.")

    parser.add_argument("--check-two-key", action="store_true", help="Enforce the Two-Key DV Rule on a verification PR.")
    parser.add_argument("--dv-packet", default=None, help="Path to DV-XXXX.json or DV-XXXX.md packet.")
    parser.add_argument("--dv-dir", default=None, help="Directory containing DV-XXXX packet files.")
    parser.add_argument("--adrs-dir", default=None, help="Directory containing ADR-*.md files.")
    parser.add_argument("--dv-pr-author", default=None, help="GitHub handle of the DV pull request author.")

    parser.add_argument("--sync-project", action="store_true", help="Reconcile GitHub Projects v2 columns and DV labels.")
    parser.add_argument("--event-file", default=None, help="Path to GitHub webhook event JSON payload.")
    return parser


def _run_sync_project_mode(
    args: argparse.Namespace,
    config: common.TitanConfig,
    repo_root: Path,
    offline: bool,
) -> int:
    repo_slug = common.resolve_repo_slug(args.repo, repo_root=repo_root)
    if repo_slug is None:
        if offline:
            repo_slug = f"local-org/{common.slugify(config.project_name)}"
        else:
            print("ERROR [CONFIG]: Could not resolve repository slug for --sync-project.", file=sys.stderr)
            return 2

    event_data: dict[str, Any] | None = None
    event_candidate = args.event_file or (None if args.local is not None else os.environ.get("GITHUB_EVENT_PATH"))
    if event_candidate and str(event_candidate).strip():
        ev_path = Path(str(event_candidate).strip())
        if not ev_path.is_file():
            print(f"ERROR [INVALID-ARGS]: Event file not found: {ev_path}.", file=sys.stderr)
            return 2
        try:
            loaded_ev = json.loads(ev_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"ERROR [INVALID-ARGS]: Invalid JSON in {ev_path}: {exc}.", file=sys.stderr)
            return 2
        if isinstance(loaded_ev, dict):
            event_data = loaded_ev

    plan = build_project_sync_plan(config, repo_slug=repo_slug, event_data=event_data)
    if offline:
        print(
            f"[DRY-RUN] Sync GitHub Projects v2 '{plan['board_title']}' "
            f"(columns: {', '.join(plan['columns'])}; label swap: needs-dv -> dv-verified)"
        )
        print(json.dumps(plan, indent=2))
        return 1 if plan.get("two_key_violation") else 0

    token = common.resolve_github_token_for_repo(repo_slug, offline=offline)
    if not token:
        print("ERROR [AUTH]: GITHUB_TOKEN or GH_TOKEN is required for live --sync-project.", file=sys.stderr)
        return 1

    try:
        return execute_live_project_sync(plan, token)
    except RuntimeError as exc:
        print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
        return 1


def _run_two_key_mode(
    args: argparse.Namespace,
    config: common.TitanConfig,
    repo_root: Path,
    offline: bool,
) -> int:
    pr_bundle: dict[str, Any] = {}
    pr_file_candidate = args.pr_file
    if pr_file_candidate is None and isinstance(args.local, str):
        local_p = Path(args.local)
        if not local_p.is_file():
            print(f"ERROR [INVALID-ARGS]: Local file not found: {args.local}.", file=sys.stderr)
            return 2
        if socratic_review._looks_like_json_bundle(local_p):
            pr_file_candidate = args.local

    if pr_file_candidate:
        p_path = Path(pr_file_candidate)
        if not p_path.is_file():
            print(f"ERROR [INVALID-ARGS]: PR file not found: {p_path}.", file=sys.stderr)
            return 2
        try:
            loaded = json.loads(p_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"ERROR [INVALID-ARGS]: Invalid JSON in {p_path}: {exc}.", file=sys.stderr)
            return 2
        if isinstance(loaded, dict):
            pr_bundle = loaded

    repo_slug = common.resolve_repo_slug(args.repo, repo_root=repo_root)
    token = common.resolve_github_token_for_repo(repo_slug, offline=offline)

    if (
        not pr_bundle
        and args.pr_title is None
        and args.pr_body is None
        and args.dv_packet is None
        and not offline
        and token
        and repo_slug
        and args.pr_number is not None
    ):
        pr_num = socratic_review._coerce_pr_identifier(args.pr_number)
        if isinstance(pr_num, int) and pr_num > 0:
            owner, repo_name = repo_slug.split("/", 1)
            try:
                fetched_pr = socratic_review._github_api_request(
                    "GET",
                    f"/repos/{owner}/{repo_name}/pulls/{pr_num}",
                    token,
                )
                if isinstance(fetched_pr, dict):
                    pr_bundle = fetched_pr
            except RuntimeError as exc:
                print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
                return 1

    pr_title = str(args.pr_title if args.pr_title is not None else pr_bundle.get("title", ""))
    pr_body = str(args.pr_body if args.pr_body is not None else (pr_bundle.get("body") or ""))
    bundle_user = pr_bundle.get("user") if isinstance(pr_bundle.get("user"), dict) else {}
    dv_pr_author = str(
        args.dv_pr_author
        or pr_bundle.get("author")
        or bundle_user.get("login")
        or os.environ.get("GITHUB_ACTOR")
        or ""
    ).strip()

    try:
        adrs_dir = (
            Path(args.adrs_dir)
            if args.adrs_dir
            else (
                Path(args.out_adr_dir)
                if args.out_adr_dir
                else common.resolve_confined_repo_path(repo_root, config.paths.adrs)
            )
        )
        dv_dirs: list[Path] = []
        if args.dv_dir:
            dv_dirs.append(Path(args.dv_dir))
        if args.out_dv_dir:
            dv_dirs.append(Path(args.out_dv_dir))
        dv_dirs.append(adrs_dir.parent / "dv")
        dv_dirs.append(common.resolve_confined_repo_path(repo_root, ".titan/dv"))
    except ValueError as exc:
        print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
        return 2

    embedded_issues = pr_bundle.get("linked_issues") or pr_bundle.get("issues") or []
    if not isinstance(embedded_issues, list):
        embedded_issues = []

    dv_packet_path = Path(args.dv_packet) if args.dv_packet else None
    passed, message = verify_two_key_rule(
        dv_pr_author=dv_pr_author,
        dv_packet_path=dv_packet_path,
        pr_title=pr_title,
        pr_body=pr_body,
        adrs_dir=adrs_dir,
        dv_dirs=dv_dirs,
        embedded_issues=embedded_issues,
        repo_slug=repo_slug,
        token=token,
        offline=offline,
    )
    if passed:
        print(message)
        return 0
    print(message, file=sys.stderr)
    return 1


def _run_compile_mode(
    args: argparse.Namespace,
    config: common.TitanConfig,
    repo_root: Path,
    offline: bool,
) -> int:
    pr_file_path: Path | None = Path(args.pr_file) if args.pr_file else None
    diff_file_path: Path | None = Path(args.diff_file) if args.diff_file else None

    if isinstance(args.local, str):
        local_candidate = Path(args.local)
        if not local_candidate.is_file():
            print(f"ERROR [INVALID-ARGS]: Local input file not found: {args.local}.", file=sys.stderr)
            return 2
        if socratic_review._looks_like_json_bundle(local_candidate) and pr_file_path is None:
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
        ev_path_str = os.environ.get("GITHUB_EVENT_PATH", "").strip()
        if ev_path_str and Path(ev_path_str).is_file():
            try:
                ev = json.loads(Path(ev_path_str).read_text(encoding="utf-8"))
                if isinstance(ev, dict) and isinstance(ev.get("pull_request"), dict):
                    pr_bundle = ev["pull_request"]
            except json.JSONDecodeError:
                pass

    repo_slug = common.resolve_repo_slug(args.repo, repo_root=repo_root)
    token = common.resolve_github_token_for_repo(repo_slug, offline=offline)

    raw_pr_num = (
        args.pr_number
        if args.pr_number is not None
        else pr_bundle.get("number", pr_bundle.get("pr_number", 0))
    )
    source_pr = socratic_review._coerce_pr_identifier(raw_pr_num)

    if (
        not offline
        and token
        and repo_slug
        and pr_file_path is None
        and isinstance(source_pr, int)
        and source_pr > 0
        and "title" not in pr_bundle
        and (args.pr_title is None or args.pr_body is None or args.rtl_author is None)
    ):
        owner, repo_name = repo_slug.split("/", 1)
        try:
            fetched_pr = socratic_review._github_api_request(
                "GET",
                f"/repos/{owner}/{repo_name}/pulls/{source_pr}",
                token,
            )
            if isinstance(fetched_pr, dict):
                pr_bundle = {**pr_bundle, **fetched_pr}
        except RuntimeError as exc:
            print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
            return 1

    bundle_user = pr_bundle.get("user") if isinstance(pr_bundle.get("user"), dict) else {}
    rtl_author = str(
        args.rtl_author
        or pr_bundle.get("rtl_author")
        or pr_bundle.get("author")
        or bundle_user.get("login")
        or os.environ.get("GITHUB_ACTOR")
        or "unknown-author"
    ).strip()

    pr_title = str(args.pr_title if args.pr_title is not None else pr_bundle.get("title", ""))
    pr_body = str(args.pr_body if args.pr_body is not None else (pr_bundle.get("body") or ""))

    raw_labels = pr_bundle.get("labels") or []
    labels: list[str] = []
    if isinstance(raw_labels, list):
        for lbl in raw_labels:
            if isinstance(lbl, str) and lbl.strip():
                labels.append(lbl.strip())
            elif isinstance(lbl, dict) and isinstance(lbl.get("name"), str) and lbl["name"].strip():
                labels.append(lbl["name"].strip())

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
    elif not offline and token and repo_slug and isinstance(source_pr, int) and source_pr > 0:
        owner, repo_name = repo_slug.split("/", 1)
        try:
            fetched_diff = socratic_review._github_api_request(
                "GET",
                f"/repos/{owner}/{repo_name}/pulls/{source_pr}",
                token,
                accept="application/vnd.github.v3.diff",
            )
            if isinstance(fetched_diff, str):
                diff_text = fetched_diff
        except RuntimeError as exc:
            print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
            return 1
    elif not offline and not pr_bundle:
        print(
            "ERROR [INVALID-ARGS]: Provide --local, --pr-file, --diff-file, or GITHUB_TOKEN with PR context.",
            file=sys.stderr,
        )
        return 1

    raw_comments: list[Any] = []
    bundle_comments = pr_bundle.get("comments")
    bundle_rev_comments = pr_bundle.get("review_comments")
    if isinstance(bundle_comments, list) or isinstance(bundle_rev_comments, list):
        bundle_dicts: list[dict[str, Any]] = []
        bundle_other: list[Any] = []
        if isinstance(bundle_comments, list):
            for entry in bundle_comments:
                if isinstance(entry, dict):
                    bundle_dicts.append({"_source": "issue", **entry})
                else:
                    bundle_other.append(entry)
        if isinstance(bundle_rev_comments, list):
            for entry in bundle_rev_comments:
                if isinstance(entry, dict):
                    bundle_dicts.append({"_source": "review_comment", **entry})
        if isinstance(bundle_rev_comments, list):
            bundle_dicts.sort(key=socratic_review._comment_chronological_key)
        raw_comments.extend(bundle_dicts)
        raw_comments.extend(bundle_other)
    elif not offline and token and repo_slug and isinstance(source_pr, int) and source_pr > 0:
        owner, repo_name = repo_slug.split("/", 1)
        fetched_dicts: list[dict[str, Any]] = []
        saw_review_comments = False
        try:
            fetched_comments = socratic_review._github_get_paginated_list(
                f"/repos/{owner}/{repo_name}/issues/{source_pr}/comments?per_page=100",
                token,
            )
            for entry in fetched_comments:
                if isinstance(entry, dict):
                    fetched_dicts.append({**entry, "_source": "issue"})
        except RuntimeError:
            pass
        try:
            fetched_rev_comments = socratic_review._github_get_paginated_list(
                f"/repos/{owner}/{repo_name}/pulls/{source_pr}/comments?per_page=100",
                token,
            )
            for entry in fetched_rev_comments:
                if isinstance(entry, dict):
                    fetched_dicts.append({**entry, "_source": "review_comment"})
                    saw_review_comments = True
        except RuntimeError:
            pass
        if saw_review_comments:
            fetched_dicts.sort(key=socratic_review._comment_chronological_key)
        raw_comments.extend(fetched_dicts)

    parsed_comments = [socratic_review.parse_comment_entry(c, default_author=rtl_author) for c in raw_comments]
    _, human_comments = socratic_review.partition_comments(parsed_comments)

    explicit_files: list[str] = []
    raw_bundle_files = pr_bundle.get("files") or pr_bundle.get("changed_files")
    if isinstance(raw_bundle_files, list):
        for item in raw_bundle_files:
            if isinstance(item, str) and item.strip():
                explicit_files.append(common.normalize_rel_posix_path(item))
            elif isinstance(item, dict) and isinstance(item.get("filename"), str):
                if item.get("status") != "removed":
                    explicit_files.append(common.normalize_rel_posix_path(item["filename"]))

    diff_analysis = socratic_review.analyze_rtl_diff(
        diff_text,
        config,
        fallback_files=explicit_files,
    )

    changed_files: list[str] = []
    seen_changed: set[str] = set()
    for patch in diff_analysis.patches:
        if not patch.is_deleted and patch.new_path:
            norm_p = common.normalize_rel_posix_path(patch.new_path)
            if norm_p and norm_p not in seen_changed:
                seen_changed.add(norm_p)
                changed_files.append(norm_p)
    for exp_f in explicit_files:
        if exp_f and exp_f not in seen_changed:
            seen_changed.add(exp_f)
            changed_files.append(exp_f)

    rtl_files = [f for f in changed_files if common.matches_globs(f, config.globs.rtl)]
    lower_labels = {lbl.lower() for lbl in labels}
    has_arch_marker = ("architectural" in lower_labels) or ("[adr]" in pr_title.lower())

    if not rtl_files and not has_arch_marker:
        print("SKIP [NON-RTL-PR]: PR modifies zero RTL files and carries no architectural marker.")
        return 0

    try:
        out_adr_dir = (
            Path(args.out_adr_dir)
            if args.out_adr_dir
            else common.resolve_confined_repo_path(repo_root, config.paths.adrs)
        )
        if args.out_dv_dir:
            out_dv_dir = Path(args.out_dv_dir)
        elif args.out_adr_dir:
            out_dv_dir = out_adr_dir.parent / "dv"
        else:
            out_dv_dir = common.resolve_confined_repo_path(repo_root, ".titan/dv")
    except ValueError as exc:
        print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
        return 2

    body_and_replies = "\n".join([pr_body, *(c.body for c in human_comments)])
    subsystem = infer_subsystem(
        config,
        explicit_subsystem=pr_bundle.get("subsystem"),
        labels=labels,
        changed_files=changed_files,
        title=pr_title,
        body_and_comments=body_and_replies,
    )

    raw_merged_ts = (
        pr_bundle.get("merged_at")
        or pr_bundle.get("date")
        or pr_bundle.get("created_at")
    )
    if isinstance(raw_merged_ts, str) and raw_merged_ts.strip():
        try:
            merged_dt = common.parse_iso_datetime(raw_merged_ts)
            merged_date = merged_dt.astimezone(timezone.utc).date().isoformat()
            created_at_iso = merged_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            now_utc = datetime.now(timezone.utc)
            merged_date = now_utc.date().isoformat()
            created_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        now_utc = datetime.now(timezone.utc)
        merged_date = now_utc.date().isoformat()
        created_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    clean_title = clean_pr_title(
        pr_title,
        fallback_module=diff_analysis.modules[0] if diff_analysis.modules else "rtl-change",
    )
    adr_num, existing_adr_path = resolve_adr_allocation(
        out_adr_dir,
        source_pr=source_pr,
        slug=common.slugify(clean_title),
    )

    handoff = compile_handoff_artifacts(
        config,
        adr_num=adr_num,
        source_pr=source_pr,
        pr_title=pr_title,
        pr_body=pr_body,
        rtl_author=rtl_author,
        subsystem=subsystem,
        changed_files=changed_files,
        diff_analysis=diff_analysis,
        human_comments=human_comments,
        merged_date=merged_date,
        created_at_iso=created_at_iso,
        offline=offline,
        diff_text=diff_text,
        workspace_dir=repo_root,
        require_bwrap=False,
    )

    adr_out_path = (
        existing_adr_path
        if existing_adr_path is not None
        else (out_adr_dir / handoff.adr_filename)
    )
    dv_json_path = out_dv_dir / f"{handoff.dv_id}.json"
    dv_md_path = out_dv_dir / f"{handoff.dv_id}.md"

    if args.dry_run and args.local is None and args.out_adr_dir is None and args.out_dv_dir is None:
        print(f"[DRY-RUN] Would write {adr_out_path}")
        print(f"[DRY-RUN] Would open {handoff.dv_id} (labels={handoff.dv_packet['labels']}, column='Needs DV')")
        return 0

    common.atomic_write_text(adr_out_path, handoff.adr_markdown)

    write_local_dv = bool(
        args.local is not None
        or args.out_dv_dir is not None
        or args.out_adr_dir is not None
        or not token
    )
    if write_local_dv:
        common.atomic_write_text(dv_json_path, json.dumps(handoff.dv_packet, indent=2) + "\n")
        common.atomic_write_text(dv_md_path, handoff.dv_markdown)

    if not offline and token and repo_slug:
        try:
            issue_num = create_or_reconcile_live_dv_issue(config, repo_slug, handoff, token)
            print(
                f"PASS [HANDOFF-COMPILED]: Wrote {adr_out_path} and reconciled GitHub issue #{issue_num} ({handoff.dv_id})."
            )
            return 0
        except RuntimeError as exc:
            print(f"ERROR [GITHUB-API]: {exc}", file=sys.stderr)
            return 1

    print(
        f"PASS [HANDOFF-COMPILED]: Wrote {adr_out_path}, {dv_json_path}, and {dv_md_path} "
        f"(rtl_author={rtl_author})."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        config = common.load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
        return 2

    repo_root = (config.repo_root or Path.cwd()).resolve()
    offline = bool(args.local is not None or args.dry_run)

    if args.sync_project:
        return _run_sync_project_mode(args, config, repo_root, offline=offline)
    if args.check_two_key:
        return _run_two_key_mode(args, config, repo_root, offline=offline)
    return _run_compile_mode(args, config, repo_root, offline=offline)


if __name__ == "__main__":
    sys.exit(main())
