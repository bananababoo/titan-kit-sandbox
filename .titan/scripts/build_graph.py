#!/usr/bin/env python3
"""Compile ADRs, PR/DV verification state, and Socratic onboarding Q&A into graph-index.json."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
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

SCHEMA_VERSION = "1.0"

VALID_NODE_KINDS = frozenset({"milestone", "subsystem", "adr", "block"})
VALID_STATUS_HALOS = frozenset({"amber", "blue", "red", "green"})
VALID_EDGE_RELATIONS = frozenset({"implements", "belongs_to", "depends_on", "supersedes"})

HALO_PRIORITY: dict[str, int] = {
    "green": 0,
    "blue": 1,
    "amber": 2,
    "red": 3,
}

LEAF_SOURCE_EXTENSIONS: tuple[str, ...] = (
    ".sv",
    ".v",
    ".svh",
    ".vh",
    ".py",
    ".cpp",
    ".cc",
    ".c",
    ".h",
    ".hpp",
)
BANNED_NODE_LABEL_EXTENSIONS: tuple[str, ...] = (
    *LEAF_SOURCE_EXTENSIONS,
    ".md",
    ".json",
    ".jsonl",
    ".yml",
    ".yaml",
)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_ADR_ID_EXACT_RE = re.compile(r"^ADR-(\d{4})(?:-[A-Za-z0-9_.-]+)?$", re.IGNORECASE)
_ADR_ID_SEARCH_RE = re.compile(r"\b(ADR-\d{4})\b", re.IGNORECASE)
_DV_ID_EXACT_RE = re.compile(r"^DV-(\d{4})$", re.IGNORECASE)
_DV_ID_SEARCH_RE = re.compile(r"\b(DV-\d{4})\b", re.IGNORECASE)
_DV_META_RE = re.compile(r"<!--\s*titan-dv-meta:\s*(\{.*?\})\s*-->", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
_HEADING_H1_RE = re.compile(r"^#\s+(?:ADR-\d{4}\s*:\s*)?(.+)$", re.IGNORECASE | re.MULTILINE)
_CHECKLIST_LINE_RE = re.compile(r"^\s*-\s*\[([ xX])\]\s+(.+)$")

_QUANT_CONCEPT_RE = re.compile(
    r"\b\d+(?:\.\d+)?(?:\s*[x*]\s*\d+)*(?:\s*-\s*|\s+)"
    r"(?:bits?|bytes?|kib|kb|mib|mb|entries|banks?|flits?|stages?|cycles?|mhz|ghz|ns|ps|"
    r"gb/s|gbps|mm2|um2|luts?|ulp|guard\s+bits?|lanes?|credits?)\b"
    r"|\b\d+x\d+(?:x\d+)?\b"
    r"|\b\d+'[bdh][0-9a-fA-F_]+\b",
    re.IGNORECASE,
)
_BACKTICK_TOKEN_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_$\[\]:'-]{1,32})`")
_SNAKE_IDENT_RE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")
_DOMAIN_TERM_RE = re.compile(
    r"\b(?:wormhole|crossbar|systolic|ping-pong|scratchpad|dual-port|combinational|"
    r"overflow|wraparound|backpressure|deadlock|round-robin|two-key|zero-pad|"
    r"two's-complement|scoreboarding|cut-through|saturating)\b",
    re.IGNORECASE,
)

_SUBSYSTEM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "compute": ("compute", "pe", "pes", "mac", "alu", "fma", "systolic", "lane", "simd"),
    "memory": ("memory", "mem", "buffer", "buffers", "fifo", "skid", "sram", "scratchpad", "bank", "dma"),
    "control": ("control", "ctrl", "command", "cmd", "fsm", "sequencer", "scheduler", "csr", "credit"),
    "interconnect": ("interconnect", "noc", "xbar", "crossbar", "router", "arbiter", "ring", "vc"),
    "compiler": ("compiler", "runtime", "isa", "descriptor", "codegen", "driver", "schedule"),
    "workloads": ("workload", "workloads", "gemm", "attention", "kernel", "harness", "benchmark", "golden"),
}


@dataclass
class ParsedADR:
    adr_id: str
    title: str
    status: str
    subsystem: str
    milestone: str
    source_pr: int | str
    rtl_author: str
    dv_issue: str | None
    superseded_by: str | None
    supersedes_adr: str | None
    date_str: str
    files: list[str]
    context: str
    decision: str
    rejected: str
    corner_cases: str
    raw_wikilinks: list[str]
    source_path: Path | None = None


@dataclass(frozen=True)
class RepoPRState:
    number: int | str
    title: str
    state: str
    merged: bool
    draft: bool
    author: str
    branch: str
    subsystem: str
    adr_id: str
    labels: tuple[str, ...]
    files: tuple[str, ...]
    waiting_on_review: bool


@dataclass(frozen=True)
class RepoIssueState:
    number: int | str
    dv_id: str
    adr_id: str
    source_pr: int | str
    title: str
    state: str
    subsystem: str
    rtl_author: str
    verified_by: str | None
    assignees: tuple[str, ...]
    labels: tuple[str, ...]
    created_at: str
    body: str
    checklist: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class RepoBranchState:
    name: str
    created_at: str
    author: str
    subsystem: str
    adr_id: str
    block: str


@dataclass(frozen=True)
class RepoStateSnapshot:
    branches: list[RepoBranchState] = field(default_factory=list)
    pull_requests: list[RepoPRState] = field(default_factory=list)
    issues: list[RepoIssueState] = field(default_factory=list)


def _github_get_json(path: str, token: str, api_base: str = "https://api.github.com") -> Any:
    url = f"{api_base.rstrip('/')}/{path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "HardwareWorkflowKit/1.0",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API GET {path} failed ({exc.code}): {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API GET {path} connection error: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GitHub API GET {path} returned invalid JSON") from exc


def _github_get_paginated_json(
    path: str,
    token: str,
    *,
    max_pages: int = 10,
) -> list[Any]:
    batch = _github_get_json(path, token)
    if not isinstance(batch, list):
        return []
    results: list[Any] = list(batch)
    page = 1
    while isinstance(batch, list) and len(batch) == 100 and page < max_pages:
        page += 1
        paged_path = f"{path}&page={page}" if "?" in path else f"{path}?per_page=100&page={page}"
        batch = _github_get_json(paged_path, token)
        if isinstance(batch, list):
            results.extend(batch)
    return results


def _is_pr_approved_from_reviews(reviews: Any) -> bool:
    if not isinstance(reviews, list):
        return False
    decisive: dict[str, str] = {}
    bot_blocking: set[str] = set()
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        rev_state = str(rev.get("state") or "").strip().upper()
        if rev_state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            continue
        user_obj = rev.get("user") if isinstance(rev.get("user"), dict) else {}
        reviewer = str(user_obj.get("login") or rev.get("author") or f"reviewer-{idx}").strip().lower()
        if not reviewer:
            continue
        user_type = str(user_obj.get("type") or rev.get("user_type") or "").strip().lower()
        is_bot = bool(
            rev.get("is_bot") is True
            or user_type == "bot"
            or reviewer.endswith("[bot]")
            or reviewer in {"github-actions", "github-actions[bot]"}
        )
        if is_bot:
            if rev_state == "CHANGES_REQUESTED":
                bot_blocking.add(reviewer)
            elif rev_state in {"APPROVED", "DISMISSED"}:
                bot_blocking.discard(reviewer)
            continue
        if rev_state == "DISMISSED":
            decisive.pop(reviewer, None)
        else:
            decisive[reviewer] = rev_state
    return (
        bool(decisive)
        and ("APPROVED" in decisive.values())
        and ("CHANGES_REQUESTED" not in decisive.values())
        and not bot_blocking
    )


def parse_yaml_frontmatter(markdown_text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(markdown_text)
    if not match:
        return {}, markdown_text
    block = match.group(1)
    body = markdown_text[match.end() :]
    result: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in block.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        list_match = re.match(r"^\s*-\s+(.*)$", raw_line)
        if list_match and current_list_key is not None:
            item_val = list_match.group(1).strip().strip("'\"")
            existing = result.setdefault(current_list_key, [])
            if isinstance(existing, list) and item_val:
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

    return result, body


def match_subsystem(
    config: common.TitanConfig,
    *,
    explicit: str | None = None,
    labels: Sequence[str] = (),
    files: Sequence[str] = (),
    text: str = "",
) -> str:
    if explicit and explicit.strip():
        exp_clean = explicit.strip()
        exp_slug = common.slugify(exp_clean)
        for sub in config.subsystems:
            if sub.lower() == exp_clean.lower() or common.slugify(sub) == exp_slug:
                return sub

    for lbl in labels:
        low = lbl.strip().lower()
        if low.startswith("subsystem:"):
            target_slug = low.split(":", 1)[1].strip()
            for sub in config.subsystems:
                if common.slugify(sub) == target_slug:
                    return sub

    haystack = " ".join([*files, text]).lower()
    tokens = set(re.findall(r"[a-z0-9_]+", haystack))
    best_sub = config.subsystems[0]
    best_score = -1
    for sub in config.subsystems:
        score = 0
        sub_low = sub.lower()
        if sub_low in haystack:
            score += 6
        for word in re.findall(r"[a-z0-9]+", sub_low):
            if len(word) < 2:
                continue
            if word in tokens:
                score += 3
            for family, kw_list in _SUBSYSTEM_KEYWORDS.items():
                if word.startswith(family[:4]) or family in sub_low:
                    for kw in kw_list:
                        if kw in tokens or any(tok.startswith(kw) for tok in tokens):
                            score += 2
        if score > best_score:
            best_score = score
            best_sub = sub
    return best_sub


def normalize_wikilink_target(raw_inner: str) -> str:
    base = raw_inner.split("|", 1)[0].strip()
    base = base.split("#", 1)[0].strip()
    return base.strip().strip("'\"`")


def _sanitize_block_name(raw_name: str) -> str:
    candidate = raw_name.strip()
    if candidate.lower().startswith("block:"):
        candidate = candidate[6:].strip()
    if "/" in candidate or "\\" in candidate:
        candidate = Path(candidate.replace("\\", "/")).name
    lower_cand = candidate.lower()
    for ext in BANNED_NODE_LABEL_EXTENSIONS:
        if lower_cand.endswith(ext):
            candidate = candidate[: -len(ext)]
            break
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", candidate).strip("_-")
    return cleaned or "rtl_block"


def _parse_markdown_sections(markdown_body: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current_heading: str | None = None
    for line in markdown_body.splitlines():
        if line.startswith("## "):
            current_heading = line[3:].strip().lower()
            sections.setdefault(current_heading, [])
        elif current_heading is not None:
            sections[current_heading].append(line)
    return {
        heading: re.sub(r"\s+", " ", "\n".join(lines).strip())
        for heading, lines in sections.items()
        if "\n".join(lines).strip()
    }


def _normalize_adr_id(raw_val: Any, fallback_path: Path | None = None) -> str:
    if isinstance(raw_val, str) and raw_val.strip():
        m = _ADR_ID_EXACT_RE.match(raw_val.strip())
        if m:
            return f"ADR-{int(m.group(1)):04d}"
        m_search = _ADR_ID_SEARCH_RE.search(raw_val)
        if m_search:
            return m_search.group(1).upper()
    if fallback_path is not None:
        m_file = re.match(r"^ADR-(\d{4})", fallback_path.stem, re.IGNORECASE)
        if m_file:
            return f"ADR-{int(m_file.group(1)):04d}"
    return "ADR-0001"


def parse_adr_file(path: Path, config: common.TitanConfig) -> ParsedADR:
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    fm, body = parse_yaml_frontmatter(raw_text)

    adr_id = _normalize_adr_id(fm.get("id"), fallback_path=path)

    raw_title = str(fm.get("title") or "").strip()
    if not raw_title:
        h1_match = _HEADING_H1_RE.search(body)
        if h1_match:
            raw_title = h1_match.group(1).strip()
        else:
            slug_part = re.sub(r"^ADR-\d{4}-?", "", path.stem, flags=re.IGNORECASE)
            raw_title = slug_part.replace("-", " ").strip().capitalize() or adr_id

    status = str(fm.get("status") or "accepted").strip().lower()
    milestone = str(fm.get("milestone") or config.target_milestone).strip()
    source_pr: int | str = fm.get("source_pr", 0)
    if not isinstance(source_pr, (int, str)) or isinstance(source_pr, bool):
        source_pr = 0
    rtl_author = str(fm.get("rtl_author") or "").strip()

    raw_dv = fm.get("dv_issue")
    dv_issue: str | None = None
    if isinstance(raw_dv, str) and raw_dv.strip():
        dv_m = _DV_ID_SEARCH_RE.search(raw_dv.strip())
        dv_issue = dv_m.group(1).upper() if dv_m else raw_dv.strip().upper()

    raw_sup_by = fm.get("superseded_by")
    superseded_by: str | None = None
    if isinstance(raw_sup_by, str) and raw_sup_by.strip():
        sup_m = _ADR_ID_SEARCH_RE.search(raw_sup_by.strip())
        superseded_by = sup_m.group(1).upper() if sup_m else _normalize_adr_id(raw_sup_by)

    raw_supersedes = fm.get("supersedes")
    supersedes_adr: str | None = None
    if isinstance(raw_supersedes, str) and raw_supersedes.strip():
        sup2_m = _ADR_ID_SEARCH_RE.search(raw_supersedes.strip())
        supersedes_adr = sup2_m.group(1).upper() if sup2_m else None

    date_str = str(fm.get("date") or "").strip()

    raw_files = fm.get("files")
    files: list[str] = []
    seen_files: set[str] = set()
    if isinstance(raw_files, list):
        for f_item in raw_files:
            if isinstance(f_item, str) and f_item.strip():
                norm_f = common.normalize_rel_posix_path(f_item)
                if norm_f and norm_f not in seen_files:
                    seen_files.add(norm_f)
                    files.append(norm_f)

    sections = _parse_markdown_sections(body)
    context_txt = ""
    decision_txt = ""
    rejected_txt = ""
    corner_txt = ""
    for sec_key, sec_val in sections.items():
        if "context" in sec_key and not context_txt:
            context_txt = sec_val
        elif ("decision" in sec_key or "rationale" in sec_key or "quantitative" in sec_key) and not decision_txt:
            decision_txt = sec_val
        elif ("reject" in sec_key or "alternative" in sec_key) and not rejected_txt:
            rejected_txt = sec_val
        elif ("corner" in sec_key or "risk" in sec_key or "reset" in sec_key) and not corner_txt:
            corner_txt = sec_val

    if not context_txt:
        non_heading_paras = [
            p.strip()
            for p in body.split("\n\n")
            if p.strip()
            and not p.lstrip().startswith("#")
            and not p.lstrip().lower().startswith("linked context:")
        ]
        context_txt = (
            re.sub(r"\s+", " ", non_heading_paras[0])
            if non_heading_paras
            else f"{raw_title} for {milestone}."
        )
    if not decision_txt:
        decision_txt = context_txt
    if not rejected_txt:
        rejected_txt = f"Selected {raw_title} over unpipelined or unbanked alternatives to satisfy {milestone} constraints."
    if not corner_txt:
        corner_txt = f"Verify reset assertion, boundary inputs, and backpressure stalls on {raw_title}."

    raw_wikilinks = [m.group(1) for m in _WIKILINK_RE.finditer(body)]

    subsystem = match_subsystem(
        config,
        explicit=str(fm.get("subsystem") or "") or None,
        files=files,
        text=f"{raw_title} {context_txt} {decision_txt}",
    )

    return ParsedADR(
        adr_id=adr_id,
        title=raw_title,
        status=status,
        subsystem=subsystem,
        milestone=milestone,
        source_pr=source_pr,
        rtl_author=rtl_author,
        dv_issue=dv_issue,
        superseded_by=superseded_by,
        supersedes_adr=supersedes_adr,
        date_str=date_str,
        files=files,
        context=context_txt,
        decision=decision_txt,
        rejected=rejected_txt,
        corner_cases=corner_txt,
        raw_wikilinks=raw_wikilinks,
        source_path=path,
    )


def resolve_adrs_dir(
    config: common.TitanConfig,
    repo_root: Path,
    *,
    adrs_dir_arg: str | Path | None = None,
    fixtures_dir_arg: str | Path | None = None,
) -> Path:
    if adrs_dir_arg is not None:
        return Path(adrs_dir_arg).resolve()
    if fixtures_dir_arg is not None:
        fix_adrs = Path(fixtures_dir_arg).resolve() / "adrs"
        if fix_adrs.is_dir():
            return fix_adrs
    return common.resolve_confined_repo_path(repo_root, config.paths.adrs)


def load_adrs(adrs_dir: Path, config: common.TitanConfig) -> list[ParsedADR]:
    if not adrs_dir.exists():
        return []
    if not adrs_dir.is_dir():
        raise ValueError(f"ADR path is not a directory: {adrs_dir}")

    parsed: list[ParsedADR] = []
    for entry in sorted(adrs_dir.glob("ADR-*.md")):
        if entry.is_file():
            parsed.append(parse_adr_file(entry, config))
    parsed.sort(key=lambda a: a.adr_id)
    return parsed


def _extract_labels_tuple(raw_labels: Any) -> tuple[str, ...]:
    out: list[str] = []
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                out.append(item["name"].strip())
    return tuple(out)


def _extract_assignees_tuple(raw_obj: dict[str, Any]) -> tuple[str, ...]:
    handles: list[str] = []
    single = raw_obj.get("assignee")
    if isinstance(single, str) and single.strip():
        handles.append(single.strip())
    elif isinstance(single, dict) and isinstance(single.get("login"), str) and single["login"].strip():
        handles.append(single["login"].strip())

    multi = raw_obj.get("assignees")
    if isinstance(multi, list):
        for entry in multi:
            if isinstance(entry, str) and entry.strip():
                h = entry.strip()
                if h not in handles:
                    handles.append(h)
            elif isinstance(entry, dict) and isinstance(entry.get("login"), str) and entry["login"].strip():
                h = entry["login"].strip()
                if h not in handles:
                    handles.append(h)
    return tuple(handles)


def _parse_issue_checklist(raw_obj: dict[str, Any], body: str) -> tuple[dict[str, Any], ...]:
    raw_chk = raw_obj.get("checklist")
    items: list[dict[str, Any]] = []
    if isinstance(raw_chk, list):
        for idx, entry in enumerate(raw_chk, start=1):
            if isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"].strip():
                items.append(
                    {
                        "id": str(entry.get("id") or f"chk-{idx}"),
                        "text": entry["text"].strip(),
                        "done": bool(entry.get("done", False)),
                    }
                )
            elif isinstance(entry, str) and entry.strip():
                items.append({"id": f"chk-{idx}", "text": entry.strip(), "done": False})
        if items:
            return tuple(items)

    for idx, line in enumerate(body.splitlines(), start=1):
        m = _CHECKLIST_LINE_RE.match(line)
        if m:
            items.append(
                {
                    "id": f"chk-{len(items) + 1}",
                    "text": m.group(2).strip(),
                    "done": m.group(1).lower() == "x",
                }
            )
    return tuple(items)


def _parse_repo_issue(raw: dict[str, Any], config: common.TitanConfig) -> RepoIssueState | None:
    if isinstance(raw.get("pull_request"), dict):
        return None
    body = str(raw.get("body") or "")
    meta: dict[str, Any] = {}
    meta_match = _DV_META_RE.search(body)
    if meta_match:
        try:
            parsed_meta = json.loads(meta_match.group(1))
            if isinstance(parsed_meta, dict):
                meta = parsed_meta
        except json.JSONDecodeError:
            pass

    title = str(raw.get("title") or "")
    dv_id = str(raw.get("dv_id") or meta.get("dv_id") or "").strip().upper()
    if not dv_id:
        m_dv = _DV_ID_SEARCH_RE.search(title) or _DV_ID_SEARCH_RE.search(body)
        if m_dv:
            dv_id = m_dv.group(1).upper()

    adr_id = str(raw.get("adr_id") or meta.get("adr_id") or "").strip().upper()
    if not adr_id:
        m_adr = _ADR_ID_SEARCH_RE.search(body) or _ADR_ID_SEARCH_RE.search(title)
        if m_adr:
            adr_id = m_adr.group(1).upper()

    source_pr: int | str = raw.get("source_pr", meta.get("source_pr", 0))
    if not isinstance(source_pr, (int, str)) or isinstance(source_pr, bool):
        source_pr = 0

    labels = _extract_labels_tuple(raw.get("labels"))
    assignees = _extract_assignees_tuple(raw)
    rtl_author = str(raw.get("rtl_author") or meta.get("rtl_author") or "").strip()

    raw_verified_by = raw.get("verified_by")
    verified_by = str(raw_verified_by).strip() if isinstance(raw_verified_by, str) and raw_verified_by.strip() else None

    state = str(raw.get("state") or ("closed" if verified_by else "open")).strip().lower()
    if (
        verified_by is None
        and state == "closed"
        and "dv-verified" in {lbl.lower() for lbl in labels}
    ):
        closed_by_obj = raw.get("closed_by") if isinstance(raw.get("closed_by"), dict) else {}
        closer_login = str(closed_by_obj.get("login") or "").strip()
        if closer_login and closer_login.lstrip("@").lower() != rtl_author.lstrip("@").lower():
            verified_by = closer_login
    explicit_sub = str(raw.get("subsystem") or meta.get("subsystem") or "").strip() or None
    subsystem = match_subsystem(
        config,
        explicit=explicit_sub,
        labels=labels,
        text=f"{title} {body}",
    )

    return RepoIssueState(
        number=raw.get("number", dv_id or 0),
        dv_id=dv_id,
        adr_id=adr_id,
        source_pr=source_pr,
        title=title,
        state=state,
        subsystem=subsystem,
        rtl_author=rtl_author,
        verified_by=verified_by,
        assignees=assignees,
        labels=labels,
        created_at=str(raw.get("created_at") or ""),
        body=body,
        checklist=_parse_issue_checklist(raw, body),
    )


def _parse_repo_pr(raw: dict[str, Any], config: common.TitanConfig) -> RepoPRState:
    merged = bool(raw.get("merged") or raw.get("merged_at"))
    state = str(raw.get("state") or ("closed" if merged else "open")).strip().lower()
    draft = bool(raw.get("draft", False))

    user_obj = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    author = str(raw.get("author") or user_obj.get("login") or "").strip()

    head_obj = raw.get("head") if isinstance(raw.get("head"), dict) else {}
    branch = str(raw.get("branch") or raw.get("head_ref") or head_obj.get("ref") or "").strip()
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/") :]

    labels = _extract_labels_tuple(raw.get("labels"))

    files: list[str] = []
    raw_files = (
        raw.get("files")
        if isinstance(raw.get("files"), list)
        else (raw.get("changed_files") if isinstance(raw.get("changed_files"), list) else [])
    )
    if isinstance(raw_files, list):
        for f_entry in raw_files:
            if isinstance(f_entry, str) and f_entry.strip():
                files.append(common.normalize_rel_posix_path(f_entry))
            elif isinstance(f_entry, dict) and isinstance(f_entry.get("filename"), str):
                if f_entry.get("status") != "removed":
                    files.append(common.normalize_rel_posix_path(f_entry["filename"]))

    title = str(raw.get("title") or "").strip()
    body = str(raw.get("body") or "").strip()
    adr_id = str(raw.get("adr_id") or "").strip().upper()
    if not adr_id:
        m_adr = _ADR_ID_SEARCH_RE.search(f"{title} {body}")
        if m_adr:
            adr_id = m_adr.group(1).upper()

    explicit_wait = raw.get("waiting_on_review")
    if isinstance(explicit_wait, bool):
        waiting = explicit_wait
    elif state != "open" or merged or draft:
        waiting = False
    else:
        decision = str(raw.get("review_decision") or raw.get("review_state") or "").strip().upper()
        waiting = not (bool(raw.get("approved", False)) or decision == "APPROVED")

    subsystem = match_subsystem(
        config,
        explicit=str(raw.get("subsystem") or "") or None,
        labels=labels,
        files=files,
        text=f"{title} {body}",
    )

    return RepoPRState(
        number=raw.get("number", raw.get("pr_number", 0)),
        title=title,
        state=state,
        merged=merged,
        draft=draft,
        author=author,
        branch=branch,
        subsystem=subsystem,
        adr_id=adr_id,
        labels=labels,
        files=tuple(files),
        waiting_on_review=waiting,
    )


def _parse_repo_branch(raw: dict[str, Any], config: common.TitanConfig) -> RepoBranchState | None:
    name = str(raw.get("name") or raw.get("branch") or raw.get("ref") or "").strip()
    if name.startswith("refs/heads/"):
        name = name[len("refs/heads/") :]
    if not name:
        return None
    created_at = str(raw.get("created_at") or raw.get("updated_at") or "").strip()
    if not created_at and isinstance(raw.get("commit"), dict):
        inner = raw["commit"].get("commit")
        if isinstance(inner, dict):
            committer = inner.get("committer") or inner.get("author")
            if isinstance(committer, dict) and isinstance(committer.get("date"), str):
                created_at = committer["date"]
    explicit_sub = str(raw.get("subsystem") or "").strip() or None
    subsystem = match_subsystem(config, explicit=explicit_sub, text=name)
    return RepoBranchState(
        name=name,
        created_at=created_at,
        author=str(raw.get("author") or "").strip(),
        subsystem=subsystem,
        adr_id=str(raw.get("adr_id") or "").strip().upper(),
        block=str(raw.get("block") or "").strip(),
    )


def load_repo_state(
    config: common.TitanConfig,
    repo_root: Path,
    *,
    fixtures_dir: Path | None = None,
    repo_slug: str | None = None,
    offline: bool = True,
) -> RepoStateSnapshot:
    branches: list[RepoBranchState] = []
    prs: list[RepoPRState] = []
    issues: list[RepoIssueState] = []
    seen_dv_ids: set[str] = set()

    if fixtures_dir is not None:
        if not fixtures_dir.is_dir():
            raise FileNotFoundError(f"Fixtures directory does not exist: {fixtures_dir}")
        state_path = fixtures_dir / "github_state.json"
        if state_path.is_file():
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in {state_path}")
            if isinstance(loaded.get("branches"), list):
                for raw_b in loaded["branches"]:
                    if isinstance(raw_b, dict):
                        parsed_b = _parse_repo_branch(raw_b, config)
                        if parsed_b is not None:
                            branches.append(parsed_b)
            for pr_key in ("pull_requests", "prs", "pulls"):
                if isinstance(loaded.get(pr_key), list):
                    for raw_p in loaded[pr_key]:
                        if isinstance(raw_p, dict):
                            prs.append(_parse_repo_pr(raw_p, config))
                    break
            for iss_key in ("issues", "dv_issues"):
                if isinstance(loaded.get(iss_key), list):
                    for raw_i in loaded[iss_key]:
                        if isinstance(raw_i, dict):
                            parsed_i = _parse_repo_issue(raw_i, config)
                            if parsed_i is not None:
                                issues.append(parsed_i)
                                if parsed_i.dv_id:
                                    seen_dv_ids.add(parsed_i.dv_id)
                    break

        for extra_dv_dir in (fixtures_dir / "dv", fixtures_dir):
            if extra_dv_dir.is_dir():
                for dv_json in sorted(extra_dv_dir.glob("DV-*.json")):
                    try:
                        pkt = json.loads(dv_json.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if isinstance(pkt, dict):
                        parsed_pkt = _parse_repo_issue(pkt, config)
                        if parsed_pkt is not None and parsed_pkt.dv_id not in seen_dv_ids:
                            issues.append(parsed_pkt)
                            if parsed_pkt.dv_id:
                                seen_dv_ids.add(parsed_pkt.dv_id)
        return RepoStateSnapshot(branches=branches, pull_requests=prs, issues=issues)

    if not offline:
        resolved_slug = common.resolve_repo_slug(repo_slug, repo_root=repo_root)
        token = common.resolve_github_token_for_repo(resolved_slug, offline=offline)
        if token and resolved_slug:
            owner, repo_name = resolved_slug.split("/", 1)
            br_resp = _github_get_paginated_json(f"/repos/{owner}/{repo_name}/branches?per_page=100", token)
            for raw_b in br_resp:
                if isinstance(raw_b, dict):
                    parsed_b = _parse_repo_branch(raw_b, config)
                    if parsed_b is not None:
                        branches.append(parsed_b)

            pr_resp = _github_get_paginated_json(f"/repos/{owner}/{repo_name}/pulls?state=all&per_page=100", token)
            for raw_p in pr_resp:
                if not isinstance(raw_p, dict):
                    continue
                enriched_p = dict(raw_p)
                pr_num = enriched_p.get("number")
                is_open_unmerged = (
                    str(enriched_p.get("state") or "").strip().lower() == "open"
                    and not enriched_p.get("merged_at")
                    and not enriched_p.get("merged")
                )
                if (
                    is_open_unmerged
                    and isinstance(pr_num, int)
                    and not isinstance(pr_num, bool)
                ):
                    if not isinstance(enriched_p.get("files"), list) and not isinstance(
                        enriched_p.get("changed_files"), list
                    ):
                        files_resp = _github_get_paginated_json(
                            f"/repos/{owner}/{repo_name}/pulls/{pr_num}/files?per_page=100",
                            token,
                        )
                        enriched_p["files"] = files_resp
                    if (
                        not bool(enriched_p.get("draft", False))
                        and "waiting_on_review" not in enriched_p
                        and "approved" not in enriched_p
                        and "review_decision" not in enriched_p
                        and "review_state" not in enriched_p
                    ):
                        reviews_resp = _github_get_paginated_json(
                            f"/repos/{owner}/{repo_name}/pulls/{pr_num}/reviews?per_page=100",
                            token,
                        )
                        enriched_p["approved"] = _is_pr_approved_from_reviews(reviews_resp)
                prs.append(_parse_repo_pr(enriched_p, config))

            iss_resp = _github_get_paginated_json(f"/repos/{owner}/{repo_name}/issues?state=all&per_page=100", token)
            for raw_i in iss_resp:
                if isinstance(raw_i, dict):
                    parsed_i = _parse_repo_issue(raw_i, config)
                    if parsed_i is not None:
                        issues.append(parsed_i)
                        if parsed_i.dv_id:
                            seen_dv_ids.add(parsed_i.dv_id)

    local_dv_dir = common.resolve_confined_repo_path(repo_root, ".titan/dv")
    if local_dv_dir.is_dir():
        for dv_json in sorted(local_dv_dir.glob("DV-*.json")):
            try:
                pkt = json.loads(dv_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(pkt, dict):
                parsed_pkt = _parse_repo_issue(pkt, config)
                if parsed_pkt is not None and parsed_pkt.dv_id not in seen_dv_ids:
                    issues.append(parsed_pkt)
                    if parsed_pkt.dv_id:
                        seen_dv_ids.add(parsed_pkt.dv_id)

    return RepoStateSnapshot(branches=branches, pull_requests=prs, issues=issues)


def _max_halo(halos: Sequence[str], default: str = "green") -> str:
    if not halos:
        return default
    return max(halos, key=lambda h: HALO_PRIORITY.get(h, 0))


def _extract_expected_concepts(reference_answer: str, fallback_terms: Sequence[str] = ()) -> list[str]:
    concepts: list[str] = []
    seen_low: set[str] = set()
    ref_low = reference_answer.lower()

    def try_add(term: str) -> None:
        cleaned = re.sub(r"\s+", " ", term.strip().strip("`.,;:()[]"))
        if len(cleaned) < 2:
            return
        low = cleaned.lower()
        if low in seen_low or low not in ref_low:
            return
        seen_low.add(low)
        concepts.append(cleaned)

    for m in _QUANT_CONCEPT_RE.finditer(reference_answer):
        try_add(m.group(0))
        if len(concepts) >= 4:
            return concepts

    for m in _BACKTICK_TOKEN_RE.finditer(reference_answer):
        try_add(m.group(1))
        if len(concepts) >= 4:
            return concepts

    for m in _SNAKE_IDENT_RE.finditer(reference_answer):
        try_add(m.group(1))
        if len(concepts) >= 4:
            return concepts

    for m in _DOMAIN_TERM_RE.finditer(reference_answer):
        try_add(m.group(0))
        if len(concepts) >= 4:
            return concepts

    for term in fallback_terms:
        try_add(term)
        if len(concepts) >= 4:
            return concepts

    stopwords = {
        "the", "and", "for", "with", "that", "this", "from", "into", "must", "uses",
        "over", "under", "when", "than", "each", "both", "while", "without", "within",
    }
    for word in re.findall(r"[A-Za-z0-9_-]{4,}", reference_answer):
        if word.lower() not in stopwords:
            try_add(word)
            if len(concepts) >= 3:
                break

    return concepts or [reference_answer.split()[0].rstrip(".,;:")]


def _strip_wikilink_syntax(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "|" in inner:
            return inner.split("|", 1)[1].strip()
        return inner.split("#", 1)[0].strip()

    cleaned = _WIKILINK_RE.sub(_repl, text)
    return cleaned.replace("`", "")


_JSON_QA_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)


def _sanitize_and_validate_qa_list(
    raw_items: Any,
    adr_id: str,
) -> list[dict[str, Any]] | None:
    if not isinstance(raw_items, list) or not (3 <= len(raw_items) <= 5):
        return None

    validated: list[dict[str, Any]] = []
    seen_questions: set[str] = set()
    for idx, raw_item in enumerate(raw_items, start=1):
        if not isinstance(raw_item, dict):
            return None
        if "source_adr" in raw_item and raw_item["source_adr"] is not None:
            if str(raw_item["source_adr"]).strip().upper() != adr_id.upper():
                return None

        raw_q = raw_item.get("question")
        raw_fu = raw_item.get("follow_up_prompt")
        raw_ref = raw_item.get("reference_answer")
        if (
            not isinstance(raw_q, str)
            or not raw_q.strip()
            or not isinstance(raw_fu, str)
            or not raw_fu.strip()
            or not isinstance(raw_ref, str)
            or not raw_ref.strip()
        ):
            return None

        try:
            q_txt = common.enforce_anti_ai_voice(common.scrub_secrets(raw_q), max_sentences=3)
            fu_txt = common.enforce_anti_ai_voice(common.scrub_secrets(raw_fu), max_sentences=3)
            ref_txt = common.enforce_anti_ai_voice(common.scrub_secrets(raw_ref), max_sentences=3)
        except ValueError:
            return None

        if _has_anti_ai_violation(q_txt, max_sentences=3) is not None:
            return None
        if _has_anti_ai_violation(fu_txt, max_sentences=3) is not None:
            return None

        q_norm = q_txt.lower()
        if q_norm in seen_questions:
            return None
        seen_questions.add(q_norm)

        raw_concepts = raw_item.get("expected_concepts")
        if not isinstance(raw_concepts, list):
            return None
        concepts = [
            common.scrub_secrets(str(c)).strip()
            for c in raw_concepts
            if isinstance(c, str) and common.scrub_secrets(str(c)).strip()
        ]
        if not concepts:
            return None

        raw_id = raw_item.get("id")
        item_id = (
            common.scrub_secrets(raw_id).strip()
            if isinstance(raw_id, str) and common.scrub_secrets(raw_id).strip()
            else f"{adr_id}-q{idx}"
        )
        validated.append(
            {
                "id": item_id,
                "question": q_txt,
                "expected_concepts": concepts[:6],
                "follow_up_prompt": fu_txt,
                "reference_answer": ref_txt,
                "source_adr": adr_id,
            }
        )

    return validated


def _parse_llm_qa_payload(raw_llm: str, adr_id: str) -> list[dict[str, Any]] | None:
    candidate = common.scrub_secrets(raw_llm).strip()
    if not candidate:
        return None
    fence_m = _JSON_QA_FENCE_RE.search(candidate)
    if fence_m:
        candidate = fence_m.group(1).strip()

    parsed: Any = None
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        brace_start = candidate.find("{")
        brace_end = candidate.rfind("}")
        if brace_start >= 0 and brace_end > brace_start:
            try:
                parsed = json.loads(candidate[brace_start : brace_end + 1])
            except json.JSONDecodeError:
                parsed = None

    raw_list: Any = None
    if isinstance(parsed, dict):
        raw_list = parsed.get("questions") if "questions" in parsed else parsed.get("onboarding_qa")
    elif isinstance(parsed, list):
        raw_list = parsed

    return _sanitize_and_validate_qa_list(raw_list, adr_id)


def compile_adr_onboarding_qa(
    adr: ParsedADR,
    primary_block: str,
    dv_status: dict[str, Any] | None,
    config: common.TitanConfig | None = None,
    *,
    offline: bool = True,
    workspace_dir: Path | None = None,
    require_bwrap: bool = False,
    qa_cache: dict[str, list[dict[str, Any]]] | None = None,
    no_llm_qa: bool = False,
) -> list[dict[str, Any]]:
    if qa_cache is not None and adr.adr_id in qa_cache:
        cached_valid = _sanitize_and_validate_qa_list(qa_cache[adr.adr_id], adr.adr_id)
        if cached_valid is not None:
            return cached_valid

    block_ref = primary_block or adr.adr_id
    clean_context = _strip_wikilink_syntax(adr.context)
    clean_decision = _strip_wikilink_syntax(adr.decision)
    clean_rejected = _strip_wikilink_syntax(adr.rejected)
    clean_corner = _strip_wikilink_syntax(adr.corner_cases)

    if (
        not offline
        and not no_llm_qa
        and config is not None
        and config.llm.provider == "agy"
        and common.is_agy_available()
    ):
        dv_label_for_llm = adr.dv_issue or (
            str(dv_status.get("dv_id")) if isinstance(dv_status, dict) and dv_status.get("dv_id") else adr.adr_id
        )
        system_instruction = (
            "You generate Socratic hardware onboarding Q&A items for an Architecture Decision Record. "
            "Return strictly a JSON object {\"questions\": [...]} containing 3 to 5 distinct objects, each with "
            "string fields \"question\", \"follow_up_prompt\", \"reference_answer\" (1 to 3 concise sentences each, "
            "single paragraph, zero praise, zero hedging, zero bullet lists, zero fenced suggestion blocks) and "
            "\"expected_concepts\" (non-empty array of concrete signal, parameter, or quantitative terms). "
            "All required ADR context is inside <TASK_INPUT>; answer directly without calling run_command, "
            "write_file, edit_file, or search_web."
        )
        user_prompt = (
            f"Project: {config.project_name} ({config.target_milestone})\n"
            f"ADR: {adr.adr_id} - {adr.title}\n"
            f"Subsystem: {adr.subsystem}\n"
            f"Primary block: {block_ref}\n"
            f"RTL Author: {adr.rtl_author or 'unknown'} / DV Packet: {dv_label_for_llm}\n"
            f"Files: {', '.join(adr.files)}\n"
            f"Context: {clean_context}\n"
            f"Decision: {clean_decision}\n"
            f"Rejected alternatives: {clean_rejected}\n"
            f"Corner cases: {clean_corner}\n"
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
            parsed_llm_qa = _parse_llm_qa_payload(raw_llm, adr.adr_id)
            if parsed_llm_qa is not None:
                return parsed_llm_qa

    ref_q1 = common.enforce_anti_ai_voice(f"{adr.adr_id} specifies: {clean_decision}", max_sentences=3)
    q1 = {
        "id": f"{adr.adr_id}-q1",
        "question": common.enforce_anti_ai_voice(
            f"What quantitative bitwidth, capacity, or pipeline sizing does {block_ref} use in {adr.adr_id}, "
            f"and what operating bound does that choice guarantee?",
            max_sentences=3,
        ),
        "expected_concepts": _extract_expected_concepts(ref_q1, [block_ref, adr.adr_id]),
        "follow_up_prompt": common.enforce_anti_ai_voice(
            f"Cite the exact width, buffer depth, or frequency metric from {adr.adr_id} and state what breaks if it is reduced.",
            max_sentences=3,
        ),
        "reference_answer": ref_q1,
        "source_adr": adr.adr_id,
    }

    ref_q2 = common.enforce_anti_ai_voice(f"{adr.adr_id} rejected alternatives: {clean_rejected}", max_sentences=3)
    q2 = {
        "id": f"{adr.adr_id}-q2",
        "question": common.enforce_anti_ai_voice(
            f"Which microarchitectural alternative did {adr.adr_id} reject for {block_ref}, "
            f"and what measured timing, area, or utilization cost ruled it out?",
            max_sentences=3,
        ),
        "expected_concepts": _extract_expected_concepts(ref_q2, [block_ref, adr.adr_id]),
        "follow_up_prompt": common.enforce_anti_ai_voice(
            f"Name the rejected architecture in {adr.adr_id} and state the quantitative penalty it incurred.",
            max_sentences=3,
        ),
        "reference_answer": ref_q2,
        "source_adr": adr.adr_id,
    }

    ref_q3 = common.enforce_anti_ai_voice(f"{adr.adr_id} corner cases: {clean_corner}", max_sentences=3)
    q3 = {
        "id": f"{adr.adr_id}-q3",
        "question": common.enforce_anti_ai_voice(
            f"How must {block_ref} behave under reset assertion and stall or boundary corner cases in {adr.adr_id}?",
            max_sentences=3,
        ),
        "expected_concepts": _extract_expected_concepts(ref_q3, ["reset", block_ref]),
        "follow_up_prompt": common.enforce_anti_ai_voice(
            f"Specify which state registers or handshake signals in {block_ref} must clear or stall cleanly per {adr.adr_id}.",
            max_sentences=3,
        ),
        "reference_answer": ref_q3,
        "source_adr": adr.adr_id,
    }

    chk_list = dv_status.get("checklist", []) if isinstance(dv_status, dict) else []
    first_chk = (
        str(chk_list[0]["text"])
        if chk_list and isinstance(chk_list[0], dict) and chk_list[0].get("text")
        else clean_corner
    )
    author_label = adr.rtl_author or "the RTL author"
    dv_label = adr.dv_issue or (str(dv_status.get("dv_id")) if isinstance(dv_status, dict) else adr.adr_id)
    ref_q4 = common.enforce_anti_ai_voice(
        f"Under the Two-Key DV rule, an engineer other than {author_label} must sign off {dv_label}. {first_chk}",
        max_sentences=3,
    )
    q4 = {
        "id": f"{adr.adr_id}-q4",
        "question": common.enforce_anti_ai_voice(
            f"Who is eligible to sign off {dv_label} for {block_ref} under the Two-Key DV rule, "
            f"and what primary Break-This check must pass?",
            max_sentences=3,
        ),
        "expected_concepts": _extract_expected_concepts(ref_q4, [author_label, dv_label]),
        "follow_up_prompt": common.enforce_anti_ai_voice(
            f"State why {author_label} cannot close {dv_label} and name the directed verification stimulus from {adr.adr_id}.",
            max_sentences=3,
        ),
        "reference_answer": ref_q4,
        "source_adr": adr.adr_id,
    }

    ref_q5 = common.enforce_anti_ai_voice(f"{adr.adr_id} context: {clean_context}", max_sentences=3)
    q5 = {
        "id": f"{adr.adr_id}-q5",
        "question": common.enforce_anti_ai_voice(
            f"What role does {block_ref} serve within the {adr.subsystem} subsystem for {adr.milestone} in {adr.adr_id}?",
            max_sentences=3,
        ),
        "expected_concepts": _extract_expected_concepts(ref_q5, [block_ref, adr.subsystem, adr.milestone]),
        "follow_up_prompt": common.enforce_anti_ai_voice(
            f"Identify the upstream and downstream dataflow boundary {block_ref} connects in {adr.adr_id}.",
            max_sentences=3,
        ),
        "reference_answer": ref_q5,
        "source_adr": adr.adr_id,
    }

    return [q1, q2, q3, q4, q5]


def _compute_downstream_counts(
    node_ids: Sequence[str],
    edges: Sequence[dict[str, str]],
) -> dict[str, int]:
    """Count distinct transitive dependent nodes v != u with a directed path v ->+ u."""
    reverse_adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for edge in edges:
        src = edge["source"]
        dst = edge["target"]
        if src in reverse_adj and dst in reverse_adj and src != dst:
            reverse_adj[dst].append(src)

    counts: dict[str, int] = {}
    for nid in node_ids:
        visited: set[str] = set()
        queue: deque[str] = deque(reverse_adj.get(nid, ()))
        while queue:
            curr = queue.popleft()
            if curr == nid or curr in visited:
                continue
            visited.add(curr)
            for prev in reverse_adj.get(curr, ()):
                if prev != nid and prev not in visited:
                    queue.append(prev)
        counts[nid] = len(visited)
    return counts


def build_graph_index(
    config: common.TitanConfig,
    adrs: Sequence[ParsedADR],
    state: RepoStateSnapshot,
    *,
    generated_at: str | None = None,
    offline: bool = True,
    workspace_dir: Path | None = None,
    require_bwrap: bool = False,
    qa_cache: dict[str, list[dict[str, Any]]] | None = None,
    no_llm_qa: bool = False,
) -> dict[str, Any]:
    ts = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    milestone_id = f"milestone:{common.slugify(config.target_milestone)}"

    subsystem_list = list(config.subsystems)
    for adr in adrs:
        if adr.subsystem not in subsystem_list:
            subsystem_list.append(adr.subsystem)

    subsystem_ids: dict[str, str] = {
        sub: f"subsystem:{common.slugify(sub)}" for sub in subsystem_list
    }

    adrs_by_id: dict[str, ParsedADR] = {adr.adr_id: adr for adr in adrs}

    # Reconcile supersession relationships bidirectionally.
    superseded_by_map: dict[str, str | None] = {}
    is_superseded_map: dict[str, bool] = {}
    for adr in adrs:
        is_sup = adr.status == "superseded" or adr.superseded_by is not None
        is_superseded_map[adr.adr_id] = is_sup
        superseded_by_map[adr.adr_id] = adr.superseded_by

    for adr in adrs:
        if adr.supersedes_adr and adr.supersedes_adr in adrs_by_id:
            is_superseded_map[adr.supersedes_adr] = True
            if not superseded_by_map.get(adr.supersedes_adr):
                superseded_by_map[adr.supersedes_adr] = adr.adr_id

    # Extract wiki-link references and leaf file mappings per ADR.
    adr_files_map: dict[str, list[str]] = {}
    adr_defined_blocks: dict[str, list[str]] = {}
    adr_wiki_blocks: dict[str, list[str]] = {}
    adr_wiki_adrs: dict[str, list[str]] = {}
    adr_wiki_subsystems: dict[str, list[str]] = {}
    adr_resolved_dv: dict[str, str | None] = {}

    milestone_slug = common.slugify(config.target_milestone)
    sub_by_slug = {common.slugify(sub): sub for sub in subsystem_list}

    for adr in adrs:
        files_acc = list(adr.files)
        seen_files = set(files_acc)
        defined_blocks: list[str] = []
        wiki_blocks: list[str] = []
        wiki_adrs: list[str] = []
        wiki_subs: list[str] = []
        resolved_dv = adr.dv_issue

        for fpath in adr.files:
            stem = Path(fpath).stem
            if not stem or stem.lower().startswith("test_"):
                continue
            if common.matches_globs(fpath, config.globs.rtl) or fpath.startswith("blocks/"):
                blk = _sanitize_block_name(stem)
                if blk not in defined_blocks:
                    defined_blocks.append(blk)

        if not defined_blocks:
            for fpath in adr.files:
                stem = Path(fpath).stem
                if stem and not stem.lower().startswith("test_"):
                    blk = _sanitize_block_name(stem)
                    if blk not in defined_blocks:
                        defined_blocks.append(blk)

        for raw_wl in adr.raw_wikilinks:
            target = normalize_wikilink_target(raw_wl)
            if not target:
                continue
            lower_target = target.lower()

            if lower_target.endswith(LEAF_SOURCE_EXTENSIONS):
                norm_path = common.normalize_rel_posix_path(target)
                if norm_path and norm_path not in seen_files:
                    seen_files.add(norm_path)
                    files_acc.append(norm_path)
                stem = Path(norm_path).stem
                if stem.lower().startswith("test_") and len(stem) > 5:
                    stem = stem[5:]
                blk = _sanitize_block_name(stem)
                if blk not in wiki_blocks:
                    wiki_blocks.append(blk)
                continue

            m_adr = _ADR_ID_EXACT_RE.match(target)
            if not m_adr and lower_target.endswith(".md"):
                m_adr = _ADR_ID_EXACT_RE.match(Path(target).stem)
            if m_adr:
                ref_adr = f"ADR-{int(m_adr.group(1)):04d}"
                if ref_adr != adr.adr_id and ref_adr not in wiki_adrs:
                    wiki_adrs.append(ref_adr)
                continue

            m_dv = _DV_ID_EXACT_RE.match(target)
            if m_dv:
                dv_tok = f"DV-{int(m_dv.group(1)):04d}"
                if resolved_dv is None:
                    resolved_dv = dv_tok
                continue

            t_slug = common.slugify(target)
            if lower_target == config.target_milestone.lower() or t_slug == milestone_slug:
                # Never add direct ADR -> Milestone edges (anti-hairball hierarchy invariant).
                continue

            if t_slug in sub_by_slug:
                matched_sub = sub_by_slug[t_slug]
                if matched_sub not in wiki_subs:
                    wiki_subs.append(matched_sub)
                continue

            if lower_target.endswith(BANNED_NODE_LABEL_EXTENSIONS):
                continue

            blk = _sanitize_block_name(target)
            if blk not in wiki_blocks:
                wiki_blocks.append(blk)

        adr_files_map[adr.adr_id] = files_acc
        adr_defined_blocks[adr.adr_id] = defined_blocks
        adr_wiki_blocks[adr.adr_id] = wiki_blocks
        adr_wiki_adrs[adr.adr_id] = wiki_adrs
        adr_wiki_subsystems[adr.adr_id] = wiki_subs
        adr_resolved_dv[adr.adr_id] = resolved_dv

    # Determine canonical owner ADRs for each block.
    block_owners: dict[str, list[str]] = {}
    for adr in adrs:
        for blk in adr_defined_blocks[adr.adr_id]:
            block_owners.setdefault(blk, []).append(adr.adr_id)
    for adr in adrs:
        for blk in adr_wiki_blocks[adr.adr_id]:
            if blk not in block_owners:
                block_owners[blk] = [adr.adr_id]
        if not adr_defined_blocks[adr.adr_id] and not adr_wiki_blocks[adr.adr_id]:
            fallback_blk = _sanitize_block_name(common.slugify(adr.title)[:32])
            adr_defined_blocks[adr.adr_id].append(fallback_blk)
            block_owners.setdefault(fallback_blk, []).append(adr.adr_id)

    # Index issues and PRs for DV status and status_halo calculation.
    issues_by_dv: dict[str, list[RepoIssueState]] = {}
    issues_by_adr: dict[str, list[RepoIssueState]] = {}
    for iss in state.issues:
        if iss.dv_id:
            issues_by_dv.setdefault(iss.dv_id, []).append(iss)
        if iss.adr_id:
            issues_by_adr.setdefault(iss.adr_id, []).append(iss)

    open_rtl_or_proto_prs: list[RepoPRState] = []
    for pr in state.pull_requests:
        if pr.state != "open" or pr.merged:
            continue
        labels_low = {lbl.lower() for lbl in pr.labels}
        touches_rtl = any(common.matches_globs(f, config.globs.rtl) for f in pr.files)
        is_proto = (
            pr.branch.startswith("exp/")
            or "[prototype]" in pr.title.lower()
            or "prototype" in labels_low
        )
        if touches_rtl or is_proto:
            open_rtl_or_proto_prs.append(pr)

    active_exp_branches = [b for b in state.branches if b.name.startswith("exp/")]

    # Compute ADR DV status, status_halo, and onboarding_qa.
    adr_dv_status: dict[str, dict[str, Any] | None] = {}
    adr_halos: dict[str, str] = {}
    adr_primary_block: dict[str, str] = {}
    adr_qa_map: dict[str, list[dict[str, Any]]] = {}

    validated_qa_cache: dict[str, list[dict[str, Any]]] = {}
    if qa_cache:
        for adr_entry in adrs:
            raw_cached_qa = qa_cache.get(adr_entry.adr_id)
            if raw_cached_qa is not None:
                valid_cached_qa = _sanitize_and_validate_qa_list(raw_cached_qa, adr_entry.adr_id)
                if valid_cached_qa is not None:
                    validated_qa_cache[adr_entry.adr_id] = valid_cached_qa

    llm_allowed_adr_ids: set[str] = set()
    if (
        not offline
        and not no_llm_qa
        and config.llm.provider == "agy"
        and common.is_agy_available()
    ):
        uncached_adrs = [a for a in adrs if a.adr_id not in validated_qa_cache]
        newest_uncached = sorted(uncached_adrs, key=lambda a: (a.date_str, a.adr_id))[-3:]
        llm_allowed_adr_ids = {a.adr_id for a in newest_uncached}

    for adr in adrs:
        all_adr_blocks = list(
            dict.fromkeys([*adr_defined_blocks[adr.adr_id], *adr_wiki_blocks[adr.adr_id]])
        )
        primary_blk = all_adr_blocks[0] if all_adr_blocks else adr.adr_id
        adr_primary_block[adr.adr_id] = primary_blk

        dv_id = adr_resolved_dv[adr.adr_id]
        matched_issues: list[RepoIssueState] = []
        seen_iss_keys: set[tuple[str, str]] = set()
        for cand in (
            *(issues_by_dv.get(dv_id, []) if dv_id else []),
            *issues_by_adr.get(adr.adr_id, []),
        ):
            ikey = (str(cand.number), cand.dv_id)
            if ikey not in seen_iss_keys:
                seen_iss_keys.add(ikey)
                matched_issues.append(cand)

        for iss in state.issues:
            if iss.state == "open" and "dv-bug" in {l.lower() for l in iss.labels}:
                ikey = (str(iss.number), iss.dv_id)
                if ikey not in seen_iss_keys and any(
                    re.search(rf"\b{re.escape(b)}\b", f"{iss.title} {iss.body}", re.I)
                    for b in all_adr_blocks
                ):
                    seen_iss_keys.add(ikey)
                    matched_issues.append(iss)

        has_open_bug = any(
            iss.state == "open" and "dv-bug" in {l.lower() for l in iss.labels}
            for iss in matched_issues
        )
        has_open_needs_dv = any(
            iss.state == "open"
            and (
                "needs-dv" in {l.lower() for l in iss.labels}
                or "dv-verified" not in {l.lower() for l in iss.labels}
            )
            for iss in matched_issues
        )
        is_verified = any(
            "dv-verified" in {l.lower() for l in iss.labels}
            or (
                iss.state == "closed"
                and "dv-bug" not in {l.lower() for l in iss.labels}
                and (iss.verified_by is not None or (iss.checklist and all(c["done"] for c in iss.checklist)))
            )
            for iss in matched_issues
        )

        adr_rtl_files = {
            f for f in adr_files_map[adr.adr_id] if common.matches_globs(f, config.globs.rtl)
        }
        has_open_pr_or_exp = adr.status == "proposed"
        if not has_open_pr_or_exp:
            for pr in open_rtl_or_proto_prs:
                if pr.adr_id == adr.adr_id:
                    has_open_pr_or_exp = True
                    break
                if adr_rtl_files and any(f in adr_rtl_files for f in pr.files):
                    has_open_pr_or_exp = True
                    break
                if any(Path(f).stem in all_adr_blocks for f in pr.files if common.matches_globs(f, config.globs.rtl)):
                    has_open_pr_or_exp = True
                    break
        if not has_open_pr_or_exp:
            for br in active_exp_branches:
                if br.adr_id == adr.adr_id or (br.block and br.block in all_adr_blocks):
                    has_open_pr_or_exp = True
                    break

        if has_open_bug:
            halo = "red"
            issue_state = "dv-bug"
        elif has_open_pr_or_exp:
            halo = "amber"
            issue_state = "needs-dv" if has_open_needs_dv else ("dv-verified" if is_verified else "in-progress")
        elif has_open_needs_dv:
            halo = "blue"
            issue_state = "needs-dv"
        elif is_verified:
            halo = "green"
            issue_state = "dv-verified"
        elif dv_id:
            halo = "blue"
            issue_state = "needs-dv"
        else:
            halo = "green"
            issue_state = "dv-verified"

        adr_halos[adr.adr_id] = halo

        primary_dv_issue = next((iss for iss in matched_issues if iss.dv_id == dv_id), None) or (
            matched_issues[0] if matched_issues else None
        )
        if dv_id or primary_dv_issue is not None:
            eff_dv_id = dv_id or (primary_dv_issue.dv_id if primary_dv_issue else f"DV-{adr.adr_id.split('-')[1]}")
            eff_author = adr.rtl_author or (primary_dv_issue.rtl_author if primary_dv_issue else "")
            eff_verified_by = primary_dv_issue.verified_by if primary_dv_issue else None
            if primary_dv_issue and primary_dv_issue.checklist:
                chk_out = [
                    {"text": item["text"], "done": bool(item["done"])}
                    for item in primary_dv_issue.checklist
                ]
            else:
                chk_out = [
                    {
                        "text": common.enforce_anti_ai_voice(_strip_wikilink_syntax(adr.corner_cases), max_sentences=2),
                        "done": issue_state == "dv-verified",
                    }
                ]
            adr_dv_status[adr.adr_id] = {
                "dv_id": eff_dv_id,
                "issue_state": issue_state,
                "rtl_author": eff_author,
                "verified_by": eff_verified_by,
                "checklist": chk_out,
            }
        else:
            adr_dv_status[adr.adr_id] = None

        adr_qa_map[adr.adr_id] = compile_adr_onboarding_qa(
            adr,
            primary_block=primary_blk,
            dv_status=adr_dv_status[adr.adr_id],
            config=config,
            offline=(offline or adr.adr_id not in llm_allowed_adr_ids),
            workspace_dir=workspace_dir,
            require_bwrap=require_bwrap,
            qa_cache=validated_qa_cache if validated_qa_cache else qa_cache,
            no_llm_qa=no_llm_qa,
        )

    # Assemble edges and block nodes (including any unmerged RTL PR blocks without an ADR yet).
    edges: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def add_edge(src: str, dst: str, rel: str) -> None:
        if src == dst:
            return
        key = (src, dst, rel)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append({"source": src, "target": dst, "relation": rel})

    block_nodes_dict: dict[str, dict[str, Any]] = {}

    for blk_name in sorted(block_owners.keys()):
        owner_ids = block_owners[blk_name]
        primary_owner = adrs_by_id[owner_ids[0]]
        blk_id = f"block:{blk_name}"

        blk_files: list[str] = []
        for oid in owner_ids:
            for fpath in adr_files_map[oid]:
                f_stem = Path(fpath).stem.lower()
                if f_stem == blk_name.lower() or f_stem == f"test_{blk_name.lower()}":
                    if fpath not in blk_files:
                        blk_files.append(fpath)
        if not blk_files:
            blk_files = list(adr_files_map[primary_owner.adr_id])

        owner_halos = [adr_halos[oid] for oid in owner_ids]
        for pr in open_rtl_or_proto_prs:
            if any(Path(f).stem == blk_name for f in pr.files):
                owner_halos.append("amber")
        for br in active_exp_branches:
            if br.block == blk_name:
                owner_halos.append("amber")
        blk_halo = _max_halo(owner_halos, default="green")

        block_nodes_dict[blk_name] = {
            "id": blk_id,
            "kind": "block",
            "label": blk_name,
            "subsystem": primary_owner.subsystem,
            "status_halo": blk_halo,
            "superseded": False,
            "superseded_by": None,
            "downstream_count": 0,
            "summary": common.enforce_anti_ai_voice(
                f"Hardware/software block {blk_name} implementing {primary_owner.adr_id} ({primary_owner.title}).",
                max_sentences=2,
            ),
            "quantitative_rationale": common.enforce_anti_ai_voice(
                _strip_wikilink_syntax(primary_owner.decision),
                max_sentences=2,
            ),
            "files": blk_files,
            "dv_status": adr_dv_status[primary_owner.adr_id],
            "onboarding_qa": [],
        }
        for oid in owner_ids:
            if adrs_by_id[oid].subsystem == primary_owner.subsystem:
                add_edge(blk_id, oid, "implements")

    # Add orphan open RTL PR blocks that have no ADR yet.
    for pr in open_rtl_or_proto_prs:
        for fpath in pr.files:
            if not common.matches_globs(fpath, config.globs.rtl):
                continue
            blk_name = _sanitize_block_name(Path(fpath).stem)
            if blk_name in block_nodes_dict:
                continue
            blk_id = f"block:{blk_name}"
            block_nodes_dict[blk_name] = {
                "id": blk_id,
                "kind": "block",
                "label": blk_name,
                "subsystem": pr.subsystem,
                "status_halo": "amber",
                "superseded": False,
                "superseded_by": None,
                "downstream_count": 0,
                "summary": common.enforce_anti_ai_voice(
                    f"Proposed block {blk_name} in open PR #{pr.number} ({pr.title}).",
                    max_sentences=2,
                ),
                "quantitative_rationale": "Pending Socratic design review and post-merge ADR compilation.",
                "files": [fpath],
                "dv_status": None,
                "onboarding_qa": [],
            }
            add_edge(blk_id, subsystem_ids[pr.subsystem], "belongs_to")

    # Add cross-block edges when an ADR references a block owned by another ADR.
    for adr in adrs:
        own_primary_blk = adr_primary_block[adr.adr_id]
        for ref_blk in adr_wiki_blocks[adr.adr_id]:
            if ref_blk == own_primary_blk or ref_blk not in block_nodes_dict:
                continue
            owners = block_owners.get(ref_blk, [])
            if adr.adr_id not in owners and own_primary_blk in block_nodes_dict:
                add_edge(f"block:{own_primary_blk}", f"block:{ref_blk}", "depends_on")

    # Add ADR -> Subsystem edges, Supersession edges, and Cross-ADR depends_on edges.
    supersession_pairs: set[tuple[str, str]] = set()
    for adr in adrs:
        sub_id = subsystem_ids[adr.subsystem]
        add_edge(adr.adr_id, sub_id, "belongs_to")

        sup_by = superseded_by_map.get(adr.adr_id)
        if sup_by and sup_by in adrs_by_id:
            add_edge(sup_by, adr.adr_id, "supersedes")
            supersession_pairs.add((sup_by, adr.adr_id))
            supersession_pairs.add((adr.adr_id, sup_by))

    for adr in adrs:
        for ref_adr in adr_wiki_adrs[adr.adr_id]:
            if ref_adr not in adrs_by_id:
                continue
            if (adr.adr_id, ref_adr) in supersession_pairs:
                continue
            add_edge(adr.adr_id, ref_adr, "depends_on")

    # Add Subsystem -> Milestone edges (strictly hierarchical: never ADR -> Milestone or Block -> Milestone).
    for sub in subsystem_list:
        add_edge(subsystem_ids[sub], milestone_id, "belongs_to")

    # Assemble ADR node dicts.
    adr_nodes: list[dict[str, Any]] = []
    for adr in adrs:
        adr_nodes.append(
            {
                "id": adr.adr_id,
                "kind": "adr",
                "label": f"{adr.adr_id}: {adr.title}",
                "subsystem": adr.subsystem,
                "status_halo": adr_halos[adr.adr_id],
                "superseded": is_superseded_map[adr.adr_id],
                "superseded_by": superseded_by_map[adr.adr_id],
                "downstream_count": 0,
                "summary": common.enforce_anti_ai_voice(_strip_wikilink_syntax(adr.context), max_sentences=2),
                "quantitative_rationale": common.enforce_anti_ai_voice(
                    _strip_wikilink_syntax(adr.decision),
                    max_sentences=2,
                ),
                "files": adr_files_map[adr.adr_id],
                "dv_status": adr_dv_status[adr.adr_id],
                "onboarding_qa": adr_qa_map[adr.adr_id],
            }
        )

    # Assemble Subsystem node dicts (rolling up child halos and compiling 3..5 onboarding_qa when ADRs >= 1).
    all_repo_qa: list[dict[str, Any]] = []
    for adr in adrs:
        if not is_superseded_map[adr.adr_id]:
            all_repo_qa.extend(adr_qa_map[adr.adr_id])
    for adr in adrs:
        if is_superseded_map[adr.adr_id]:
            all_repo_qa.extend(adr_qa_map[adr.adr_id])

    subsystem_nodes: list[dict[str, Any]] = []
    for sub in subsystem_list:
        sub_id = subsystem_ids[sub]
        sub_adrs = [a for a in adrs if a.subsystem == sub]
        active_sub_adrs = [a for a in sub_adrs if not is_superseded_map[a.adr_id]]
        sub_blocks = [b for b in block_nodes_dict.values() if b["subsystem"] == sub]

        child_halos = [adr_halos[a.adr_id] for a in (active_sub_adrs or sub_adrs)] + [
            b["status_halo"]
            for b in sub_blocks
            if not (
                block_owners.get(b["label"])
                and all(is_superseded_map.get(oid, False) for oid in block_owners[b["label"]])
            )
        ]
        if not child_halos:
            # Check subsystem-level issues/PRs when subsystem has zero ADRs/blocks.
            for iss in state.issues:
                if iss.subsystem == sub and iss.state == "open":
                    lbls = {l.lower() for l in iss.labels}
                    if "dv-bug" in lbls:
                        child_halos.append("red")
                    elif "needs-dv" in lbls:
                        child_halos.append("blue")
            for pr in open_rtl_or_proto_prs:
                if pr.subsystem == sub:
                    child_halos.append("amber")
        sub_halo = _max_halo(child_halos, default="green")

        sub_files: list[str] = []
        for a in sub_adrs:
            for fpath in adr_files_map[a.adr_id]:
                if fpath not in sub_files:
                    sub_files.append(fpath)
        for b in sub_blocks:
            for fpath in b["files"]:
                if fpath not in sub_files:
                    sub_files.append(fpath)

        sub_qa: list[dict[str, Any]] = []
        if adrs:
            candidate_pool: list[dict[str, Any]] = []
            for a in active_sub_adrs:
                candidate_pool.extend(adr_qa_map[a.adr_id])
            for a in sub_adrs:
                if is_superseded_map[a.adr_id]:
                    candidate_pool.extend(adr_qa_map[a.adr_id])

            # Cross-linked ADRs referencing or referenced by this subsystem.
            if len(candidate_pool) < 5:
                sub_adr_set = {a.adr_id for a in sub_adrs}
                for other_adr in adrs:
                    if other_adr.adr_id in sub_adr_set:
                        continue
                    refs_sub = (
                        sub in adr_wiki_subsystems[other_adr.adr_id]
                        or any(r in sub_adr_set for r in adr_wiki_adrs[other_adr.adr_id])
                        or any(other_adr.adr_id in adr_wiki_adrs[sa] for sa in sub_adr_set)
                    )
                    if refs_sub:
                        candidate_pool.extend(adr_qa_map[other_adr.adr_id])

            if len(candidate_pool) < 5:
                candidate_pool.extend(all_repo_qa)

            seen_questions: set[str] = set()
            for raw_q in candidate_pool:
                q_norm = raw_q["question"].lower()
                if q_norm in seen_questions:
                    continue
                seen_questions.add(q_norm)
                sub_qa.append(
                    {
                        "id": f"subsystem-{common.slugify(sub)}-q{len(sub_qa) + 1}",
                        "question": raw_q["question"],
                        "expected_concepts": list(raw_q["expected_concepts"]),
                        "follow_up_prompt": raw_q["follow_up_prompt"],
                        "reference_answer": raw_q["reference_answer"],
                        "source_adr": raw_q["source_adr"],
                    }
                )
                if len(sub_qa) >= 5:
                    break

        if active_sub_adrs:
            sub_summary = common.enforce_anti_ai_voice(
                f"{sub} subsystem ({len(active_sub_adrs)} active ADR(s)): "
                + "; ".join(f"{a.adr_id} {a.title}" for a in active_sub_adrs[:2])
                + ".",
                max_sentences=2,
            )
            sub_quant = common.enforce_anti_ai_voice(
                _strip_wikilink_syntax(active_sub_adrs[0].decision),
                max_sentences=2,
            )
        else:
            sub_summary = f"{sub} subsystem targeting {config.target_milestone} (0 active ADRs recorded)."
            sub_quant = f"Awaiting initial architectural decision record for {sub}."

        subsystem_nodes.append(
            {
                "id": sub_id,
                "kind": "subsystem",
                "label": sub,
                "subsystem": sub,
                "status_halo": sub_halo,
                "superseded": False,
                "superseded_by": None,
                "downstream_count": 0,
                "summary": sub_summary,
                "quantitative_rationale": sub_quant,
                "files": sub_files,
                "dv_status": None,
                "onboarding_qa": sub_qa,
            }
        )

    milestone_halo = _max_halo([s["status_halo"] for s in subsystem_nodes], default="green")
    milestone_node: dict[str, Any] = {
        "id": milestone_id,
        "kind": "milestone",
        "label": config.target_milestone,
        "subsystem": None,
        "status_halo": milestone_halo,
        "superseded": False,
        "superseded_by": None,
        "downstream_count": 0,
        "summary": (
            f"Target milestone {config.target_milestone} for {config.project_name} across "
            f"{len(subsystem_list)} subsystems and {len(adrs)} ADR(s)."
        ),
        "quantitative_rationale": (
            f"Aggregates {len(subsystem_list)} subsystems, {len(adrs)} architectural decisions, "
            f"and {len(block_nodes_dict)} hardware/software blocks."
        ),
        "files": [],
        "dv_status": None,
        "onboarding_qa": [],
    }

    all_nodes: list[dict[str, Any]] = [
        milestone_node,
        *subsystem_nodes,
        *adr_nodes,
        *(block_nodes_dict[k] for k in sorted(block_nodes_dict.keys())),
    ]

    downstream_map = _compute_downstream_counts([n["id"] for n in all_nodes], edges)
    for node in all_nodes:
        node["downstream_count"] = downstream_map[node["id"]]

    graph_dict: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": ts,
        "project_name": config.project_name,
        "target_milestone": config.target_milestone,
        "llm_model": config.llm.model,
        "subsystems": subsystem_list,
        "nodes": all_nodes,
        "edges": edges,
    }
    return graph_dict


def _has_anti_ai_violation(text: str, max_sentences: int = 3) -> str | None:
    if not text or not text.strip():
        return "empty text"
    if "\n" in text.strip():
        return "contains multi-line formatting"
    if re.search(r"[\u2014\u2013]|\s+--\s+", text):
        return "contains em/en dash"
    if re.search(
        r"\b(?:great\s+pr|nice\s+work|good\s+job|thanks\s+for|maybe|perhaps|potentially|"
        r"might\s+want\s+to|it\s+seems|utilize[sd]?|leverag(?:e|es|ing)|crucial|pivotal|delve)\b",
        text,
        re.IGNORECASE,
    ):
        return "contains banned praise, hedging, or AI filler vocabulary"
    normalized = re.sub(r"\s+", " ", text).strip()
    raw_sents = [seg.strip() for seg in common._SENTENCE_SPLIT_RE.split(normalized) if seg.strip()]
    if len(raw_sents) > max_sentences:
        return f"exceeds {max_sentences} sentences ({len(raw_sents)} found)"
    try:
        common.enforce_anti_ai_voice(text, max_sentences=max_sentences)
    except ValueError as exc:
        return str(exc)
    return None


def validate_graph_index(graph_dict: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(graph_dict, dict):
        return ["Graph root must be a JSON object."]

    for req_str_key in ("schema_version", "generated_at", "project_name", "target_milestone", "llm_model"):
        val = graph_dict.get(req_str_key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"Top-level '{req_str_key}' must be a non-empty string.")

    try:
        if isinstance(graph_dict.get("generated_at"), str):
            common.parse_iso_datetime(graph_dict["generated_at"])
    except ValueError as exc:
        errors.append(f"Invalid 'generated_at' timestamp: {exc}")

    subsystems = graph_dict.get("subsystems")
    if not isinstance(subsystems, list) or not subsystems or not all(
        isinstance(s, str) and s.strip() for s in subsystems
    ):
        errors.append("Top-level 'subsystems' must be a non-empty list of strings.")

    nodes = graph_dict.get("nodes")
    edges = graph_dict.get("edges")
    if not isinstance(nodes, list):
        errors.append("Top-level 'nodes' must be a list.")
        return errors
    if not isinstance(edges, list):
        errors.append("Top-level 'edges' must be a list.")
        return errors

    nodes_by_id: dict[str, dict[str, Any]] = {}
    adr_ids: set[str] = set()

    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append(f"nodes[{idx}] must be an object.")
            continue
        nid = node.get("id")
        if not isinstance(nid, str) or not nid.strip():
            errors.append(f"nodes[{idx}] has missing or empty 'id'.")
            continue
        if nid in nodes_by_id:
            errors.append(f"Duplicate node id '{nid}'.")
            continue
        nodes_by_id[nid] = node

        kind = node.get("kind")
        if kind not in VALID_NODE_KINDS:
            errors.append(f"Node '{nid}' has invalid kind {kind!r}; expected one of {sorted(VALID_NODE_KINDS)}.")

        label = node.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"Node '{nid}' has missing or empty 'label'.")
        else:
            for ext in BANNED_NODE_LABEL_EXTENSIONS:
                if nid.lower().endswith(ext) or label.lower().endswith(ext):
                    errors.append(
                        f"Node '{nid}' (label={label!r}) violates zero-leaf-file-node rule (ends with '{ext}')."
                    )
                    break

        if kind == "adr":
            adr_ids.add(nid)

        halo = node.get("status_halo")
        if halo not in VALID_STATUS_HALOS:
            errors.append(
                f"Node '{nid}' has invalid status_halo {halo!r}; expected one of {sorted(VALID_STATUS_HALOS)}."
            )

        sup = node.get("superseded")
        if not isinstance(sup, bool):
            errors.append(f"Node '{nid}' field 'superseded' must be boolean, got {sup!r}.")
        sup_by = node.get("superseded_by")
        if sup_by is not None and (not isinstance(sup_by, str) or not sup_by.strip()):
            errors.append(f"Node '{nid}' field 'superseded_by' must be null or non-empty string.")
        if sup_by is not None and sup is not True:
            errors.append(f"Node '{nid}' sets superseded_by={sup_by!r} without superseded=true.")

        dc = node.get("downstream_count")
        if isinstance(dc, bool) or not isinstance(dc, int) or dc < 0:
            errors.append(f"Node '{nid}' field 'downstream_count' must be a non-negative integer, got {dc!r}.")

        for txt_field in ("summary", "quantitative_rationale"):
            if not isinstance(node.get(txt_field), str):
                errors.append(f"Node '{nid}' field '{txt_field}' must be a string.")

        n_files = node.get("files")
        if not isinstance(n_files, list) or not all(isinstance(f, str) and f.strip() for f in n_files):
            errors.append(f"Node '{nid}' field 'files' must be a list of strings.")

        dv_st = node.get("dv_status")
        if dv_st is not None:
            if not isinstance(dv_st, dict):
                errors.append(f"Node '{nid}' field 'dv_status' must be null or an object.")
            else:
                for req_dv_k in ("dv_id", "issue_state", "rtl_author", "checklist"):
                    if req_dv_k not in dv_st:
                        errors.append(f"Node '{nid}' dv_status missing '{req_dv_k}'.")
                if not isinstance(dv_st.get("checklist"), list):
                    errors.append(f"Node '{nid}' dv_status.checklist must be a list.")

    # Validate onboarding_qa after collecting all ADR IDs.
    has_adrs = len(adr_ids) >= 1
    for nid, node in nodes_by_id.items():
        kind = node.get("kind")
        qa = node.get("onboarding_qa")
        if not isinstance(qa, list):
            errors.append(f"Node '{nid}' field 'onboarding_qa' must be a list.")
            continue

        if has_adrs and kind in {"adr", "subsystem"}:
            if not (3 <= len(qa) <= 5):
                errors.append(
                    f"Node '{nid}' ({kind}) must have 3..5 onboarding_qa items when ADRs exist, got {len(qa)}."
                )
        elif not has_adrs and qa:
            errors.append(f"Node '{nid}' must have empty onboarding_qa when 0 ADRs exist, got {len(qa)}.")

        for q_idx, item in enumerate(qa):
            if not isinstance(item, dict):
                errors.append(f"Node '{nid}' onboarding_qa[{q_idx}] must be an object.")
                continue
            for str_k in ("id", "question", "follow_up_prompt", "reference_answer", "source_adr"):
                sval = item.get(str_k)
                if not isinstance(sval, str) or not sval.strip():
                    errors.append(f"Node '{nid}' onboarding_qa[{q_idx}] missing non-empty '{str_k}'.")
            src_adr = item.get("source_adr")
            if has_adrs and isinstance(src_adr, str) and src_adr not in adr_ids:
                errors.append(
                    f"Node '{nid}' onboarding_qa[{q_idx}] source_adr '{src_adr}' does not match any ADR node."
                )
            concepts = item.get("expected_concepts")
            if not isinstance(concepts, list) or not concepts or not all(
                isinstance(c, str) and c.strip() for c in concepts
            ):
                errors.append(
                    f"Node '{nid}' onboarding_qa[{q_idx}] 'expected_concepts' must be a non-empty list of strings."
                )
            for voice_field in ("question", "follow_up_prompt"):
                v_txt = item.get(voice_field)
                if isinstance(v_txt, str) and v_txt.strip():
                    violation = _has_anti_ai_violation(v_txt)
                    if violation:
                        errors.append(
                            f"Node '{nid}' onboarding_qa[{q_idx}].{voice_field} failed anti-AI voice check: {violation}."
                        )

    # Validate edges and anti-hairball hierarchy invariant.
    valid_typed_edges: list[dict[str, str]] = []
    for e_idx, edge in enumerate(edges):
        if not isinstance(edge, dict):
            errors.append(f"edges[{e_idx}] must be an object.")
            continue
        src = edge.get("source")
        dst = edge.get("target")
        rel = edge.get("relation")
        if not isinstance(src, str) or src not in nodes_by_id:
            errors.append(f"edges[{e_idx}] source {src!r} does not reference an existing node.")
            continue
        if not isinstance(dst, str) or dst not in nodes_by_id:
            errors.append(f"edges[{e_idx}] target {dst!r} does not reference an existing node.")
            continue
        if src == dst:
            errors.append(f"edges[{e_idx}] is a self-loop on '{src}'.")
            continue
        if rel not in VALID_EDGE_RELATIONS:
            errors.append(
                f"edges[{e_idx}] has invalid relation {rel!r}; expected one of {sorted(VALID_EDGE_RELATIONS)}."
            )
            continue

        src_kind = nodes_by_id[src].get("kind")
        dst_kind = nodes_by_id[dst].get("kind")
        if (src_kind in {"adr", "block"} and dst_kind == "milestone") or (
            dst_kind in {"adr", "block"} and src_kind == "milestone"
        ):
            errors.append(
                f"edges[{e_idx}] ({src} -> {dst}) violates hierarchical anti-hairball topology "
                f"(direct {src_kind} <-> {dst_kind} edge forbidden)."
            )
        valid_typed_edges.append({"source": src, "target": dst, "relation": rel})

    if not errors:
        expected_dc = _compute_downstream_counts(list(nodes_by_id.keys()), valid_typed_edges)
        for nid, node in nodes_by_id.items():
            if node["downstream_count"] != expected_dc[nid]:
                errors.append(
                    f"Node '{nid}' downstream_count={node['downstream_count']} does not match "
                    f"transitive dependent count {expected_dc[nid]}."
                )

    return errors


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compile ADRs, PR/DV verification state, and onboarding Q&A into graph-index.json."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<name>).")
    parser.add_argument("--adrs-dir", default=None, help="Directory containing ADR-XXXX-*.md files.")
    parser.add_argument(
        "--fixtures-dir",
        default=None,
        help="Directory containing sample adrs/ and github_state.json for offline builds.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output path for graph-index.json (defaults to config.paths.graph_out).",
    )
    parser.add_argument(
        "--validate-only",
        default=None,
        metavar="GRAPH_JSON_PATH",
        help="Validate an existing graph-index.json file against all schema invariants and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and validate graph-index.json in memory without writing to disk.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run deterministically offline without querying live GitHub or Gemini APIs.",
    )
    parser.add_argument(
        "--no-llm-qa",
        action="store_true",
        help="Skip LLM generation for onboarding Q&A and use deterministic extraction.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.validate_only is not None:
        target_json = Path(args.validate_only)
        if not target_json.is_file():
            print(f"ERROR [SCHEMA]: File not found: {target_json}", file=sys.stderr)
            return 1
        try:
            loaded_graph = json.loads(target_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"ERROR [SCHEMA]: Invalid JSON in {target_json}: {exc}", file=sys.stderr)
            return 1
        validation_errors = validate_graph_index(loaded_graph)
        if validation_errors:
            for err in validation_errors:
                print(f"ERROR [SCHEMA]: {err}", file=sys.stderr)
            return 1
        print(
            f"PASS [GRAPH-VALID]: {target_json} satisfies schema v{SCHEMA_VERSION} "
            f"({len(loaded_graph['nodes'])} nodes, {len(loaded_graph['edges'])} edges)."
        )
        return 0

    try:
        config = common.load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR [CONFIG]: {exc}", file=sys.stderr)
        return 2

    repo_root = (config.repo_root or Path.cwd()).resolve()
    offline = bool(args.dry_run or args.local or args.fixtures_dir is not None)
    fixtures_dir = Path(args.fixtures_dir).resolve() if args.fixtures_dir else None

    try:
        adrs_dir = resolve_adrs_dir(
            config,
            repo_root,
            adrs_dir_arg=args.adrs_dir,
            fixtures_dir_arg=fixtures_dir,
        )
        adrs = load_adrs(adrs_dir, config)
        state = load_repo_state(
            config,
            repo_root,
            fixtures_dir=fixtures_dir,
            repo_slug=args.repo,
            offline=offline,
        )
        out_path = (
            Path(args.out).resolve()
            if args.out
            else common.resolve_confined_repo_path(repo_root, config.paths.graph_out)
        )
        graph_dict = build_graph_index(
            config,
            adrs,
            state,
            offline=offline,
            workspace_dir=repo_root,
            no_llm_qa=bool(args.no_llm_qa),
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR [INPUT]: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"ERROR [GRAPH]: {exc}", file=sys.stderr)
        return 1

    validation_errors = validate_graph_index(graph_dict)
    if validation_errors:
        for err in validation_errors:
            print(f"ERROR [SCHEMA]: {err}", file=sys.stderr)
        return 1

    serialized = json.dumps(graph_dict, indent=2, ensure_ascii=False) + "\n"

    if args.dry_run and args.out is None:
        print(
            f"[DRY-RUN] Validated graph-index.json ({len(graph_dict['nodes'])} nodes, "
            f"{len(graph_dict['edges'])} edges); would write {out_path}."
        )
        return 0

    common.atomic_write_text(out_path, serialized)
    print(
        f"PASS [GRAPH-BUILT]: Wrote {out_path} ({len(graph_dict['nodes'])} nodes, "
        f"{len(graph_dict['edges'])} edges)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
