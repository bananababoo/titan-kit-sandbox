#!/usr/bin/env python3
"""Generate a compact 1-page subsystem Break Handoff Markdown report from ADRs, PRs, and DV issues."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from typing import Sequence

if __package__:
    from . import build_graph
    from . import common
else:
    _SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import build_graph  # type: ignore[no-redef]
    import common  # type: ignore[no-redef]

MAX_REPORT_LINES = 80


def _one_line(text: str, max_len: int = 220) -> str:
    cleaned = re.sub(r"[\u2014\u2013]|\s+--\s+", ", ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip(" ,;:") + "..."
    return cleaned


def _clean_task(task_text: str, max_len: int = 95) -> str:
    cleaned = re.sub(r"[\u2014\u2013]|\s+--\s+", ", ", task_text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".;,")
    cleaned = cleaned.replace(";", ",")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip(" ,:") + "..."
    return cleaned


def _primary_block_for_adr(adr: build_graph.ParsedADR, config: common.TitanConfig) -> str:
    for fpath in adr.files:
        stem = Path(fpath).stem
        if stem and not stem.lower().startswith("test_"):
            if common.matches_globs(fpath, config.globs.rtl) or fpath.startswith("blocks/"):
                return build_graph._sanitize_block_name(stem)
    for raw_wl in adr.raw_wikilinks:
        target = build_graph.normalize_wikilink_target(raw_wl)
        if not target:
            continue
        low = target.lower()
        if low.endswith(build_graph.LEAF_SOURCE_EXTENSIONS):
            stem = Path(target).stem
            if stem and not stem.lower().startswith("test_"):
                return build_graph._sanitize_block_name(stem)
        if (
            not build_graph._ADR_ID_EXACT_RE.match(target)
            and not build_graph._DV_ID_EXACT_RE.match(target)
            and common.slugify(target) != common.slugify(config.target_milestone)
            and all(common.slugify(target) != common.slugify(s) for s in config.subsystems)
        ):
            return build_graph._sanitize_block_name(target)
    return adr.adr_id


def _build_subsystem_section(
    subsystem: str,
    config: common.TitanConfig,
    sub_adrs: Sequence[build_graph.ParsedADR],
    sub_prs: Sequence[build_graph.RepoPRState],
    sub_issues: Sequence[build_graph.RepoIssueState],
    sub_branches: Sequence[build_graph.RepoBranchState],
    superseded_ids: set[str],
) -> list[str]:
    active_adrs = [a for a in sub_adrs if a.adr_id not in superseded_ids and a.status != "superseded"]
    open_prs = [p for p in sub_prs if p.state == "open" and not p.merged]
    open_bugs = [
        i for i in sub_issues if i.state == "open" and "dv-bug" in {l.lower() for l in i.labels}
    ]
    open_needs_dv = [
        i
        for i in sub_issues
        if i.state == "open"
        and "needs-dv" in {l.lower() for l in i.labels}
        and "dv-bug" not in {l.lower() for l in i.labels}
    ]
    verified_dv = [
        i
        for i in sub_issues
        if "dv-verified" in {l.lower() for l in i.labels}
        or (i.state == "closed" and i.verified_by is not None)
    ]
    exp_branches = [b for b in sub_branches if b.name.startswith("exp/")]

    verified_by_dv_id = {i.dv_id: i for i in verified_dv if i.dv_id}

    # 1. What Works
    works_parts: list[str] = []
    for adr in active_adrs:
        blk = _primary_block_for_adr(adr, config)
        v_iss = verified_by_dv_id.get(adr.dv_issue or "")
        if v_iss is not None:
            verifier_note = f"verified by {v_iss.verified_by}" if v_iss.verified_by else "DV verified"
            works_parts.append(f"{adr.adr_id} ({blk}: {adr.title}, {v_iss.dv_id} {verifier_note})")
        else:
            works_parts.append(f"{adr.adr_id} ({blk}: {adr.title}, RTL/spec merged)")

    if works_parts:
        what_works = _one_line("; ".join(works_parts) + ".")
    elif sub_adrs:
        sup = sub_adrs[-1]
        what_works = _one_line(
            f"{sup.adr_id} ({sup.title}) archived as superseded baseline; replacement pending."
        )
    else:
        what_works = "No accepted ADRs or verified blocks recorded yet."

    # 2. What's Broken/Blocked
    blocked_parts: list[str] = []
    for bug in open_bugs:
        assignee_str = f", assigned to {bug.assignees[0]}" if bug.assignees else ", unassigned"
        blocked_parts.append(f"{bug.dv_id or f'#{bug.number}'} open dv-bug ({bug.title}{assignee_str})")
    for ndv in open_needs_dv:
        claim_str = f"assigned to {ndv.assignees[0]}" if ndv.assignees else "unclaimed"
        blocked_parts.append(f"{ndv.dv_id or f'#{ndv.number}'} open needs-dv ({claim_str})")
    for pr in open_prs:
        review_note = "awaiting review" if pr.waiting_on_review else "in review"
        blocked_parts.append(f"PR #{pr.number} open ({pr.title}, {review_note})")
    for br in exp_branches:
        blocked_parts.append(f"prototype branch {br.name} active")

    if blocked_parts:
        whats_blocked = _one_line("; ".join(blocked_parts) + ".")
    else:
        whats_blocked = "None. Zero open DV bugs, pending needs-dv issues, or unmerged PRs."

    # 3. Next 3 Tasks
    tasks: list[str] = []

    def add_task(text: str) -> None:
        cleaned = _clean_task(text)
        if cleaned and cleaned.lower() not in {t.lower() for t in tasks} and len(tasks) < 3:
            tasks.append(cleaned)

    for bug in open_bugs:
        unchecked = [c["text"] for c in bug.checklist if not c["done"]]
        if unchecked:
            add_task(f"Fix {bug.dv_id or f'#{bug.number}'} dv-bug: {unchecked[0]}")
        else:
            add_task(f"Resolve open dv-bug {bug.dv_id or f'#{bug.number}'} ({bug.title})")
        for extra_chk in unchecked[1:]:
            add_task(f"Verify {bug.dv_id or f'#{bug.number}'}: {extra_chk}")

    for pr in open_prs:
        add_task(f"Review and merge open PR #{pr.number} ({pr.title})")

    for ndv in open_needs_dv:
        excl = f" (excluding {ndv.rtl_author})" if ndv.rtl_author else ""
        if not ndv.assignees:
            add_task(f"Assign independent verifier{excl} to {ndv.dv_id or f'#{ndv.number}'}")
        unchecked = [c["text"] for c in ndv.checklist if not c["done"]]
        for chk_txt in unchecked:
            add_task(f"Complete {ndv.dv_id or f'#{ndv.number}'} check: {chk_txt}")
        if not unchecked:
            add_task(f"Sign off {ndv.dv_id or f'#{ndv.number}'}{excl} under Two-Key DV rule")

    for br in exp_branches:
        add_task(f"Promote or retire prototype branch {br.name} within {config.thresholds.prototype_ttl_days}d TTL")

    if active_adrs:
        lead_adr = active_adrs[0]
        lead_blk = _primary_block_for_adr(lead_adr, config)
        add_task(f"Keep {lead_blk} ({lead_adr.adr_id}) regression green against {config.target_milestone}")
        add_task(f"Validate {subsystem} cross-block interfaces for {config.target_milestone}")
        add_task(f"Audit {lead_adr.adr_id} corner-case assertions before tape-out freeze")
    else:
        add_task(f"Author initial {subsystem} ADR with quantitative PPA rationale")
        add_task(f"Implement baseline {subsystem} module passing lint_gate")
        add_task(f"Open Two-Key DV Break-This checklist for {subsystem}")

    tasks_formatted = f"1) {tasks[0]}; 2) {tasks[1]}; 3) {tasks[2]}."

    return [
        f"## {subsystem}",
        f"- **What Works:** {what_works}",
        f"- **What's Broken/Blocked:** {whats_blocked}",
        f"- **Next 3 Tasks:** {tasks_formatted}",
    ]


def generate_break_handoff(
    config: common.TitanConfig,
    adrs: Sequence[build_graph.ParsedADR],
    state: build_graph.RepoStateSnapshot,
) -> str:
    superseded_ids: set[str] = set()
    for adr in adrs:
        if adr.status == "superseded" or adr.superseded_by:
            superseded_ids.add(adr.adr_id)
        if adr.supersedes_adr:
            superseded_ids.add(adr.supersedes_adr)

    active_adr_count = sum(1 for a in adrs if a.adr_id not in superseded_ids)
    open_pr_count = sum(1 for p in state.pull_requests if p.state == "open" and not p.merged)
    open_dv_count = sum(1 for i in state.issues if i.state == "open")
    open_bug_count = sum(
        1 for i in state.issues if i.state == "open" and "dv-bug" in {l.lower() for l in i.labels}
    )

    lines: list[str] = [
        f"# {config.project_name} Break Handoff ({config.target_milestone})",
        "",
        (
            f"Status snapshot: {active_adr_count} active ADR(s), {open_pr_count} open PR(s), "
            f"{open_dv_count} open DV issue(s) ({open_bug_count} dv-bug)."
        ),
        "",
    ]

    for idx, subsystem in enumerate(config.subsystems):
        sub_adrs = [a for a in adrs if a.subsystem == subsystem]
        sub_prs = [p for p in state.pull_requests if p.subsystem == subsystem]
        sub_issues = [i for i in state.issues if i.subsystem == subsystem]
        sub_branches = [b for b in state.branches if b.subsystem == subsystem]

        section_lines = _build_subsystem_section(
            subsystem,
            config=config,
            sub_adrs=sub_adrs,
            sub_prs=sub_prs,
            sub_issues=sub_issues,
            sub_branches=sub_branches,
            superseded_ids=superseded_ids,
        )
        lines.extend(section_lines)
        if idx + 1 < len(config.subsystems):
            lines.append("")

    if len(lines) > MAX_REPORT_LINES:
        # Compact blank separators between subsystem blocks if a custom config has >12 subsystems.
        compact_lines = [lines[0], lines[2]]
        for line in lines[4:]:
            if line != "":
                compact_lines.append(line)
        lines = compact_lines[:MAX_REPORT_LINES]

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate a 1-page subsystem Break Handoff Markdown report."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<name>).")
    parser.add_argument("--adrs-dir", default=None, help="Directory containing ADR-XXXX-*.md files.")
    parser.add_argument(
        "--fixtures-dir",
        default=None,
        help="Directory containing sample adrs/ and github_state.json for offline runs.",
    )
    parser.add_argument("--out", default=None, help="Optional path to write Markdown report.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run offline without network calls and print Markdown report to stdout.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run deterministically offline using local ADRs and fixtures.",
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

    repo_root = (config.repo_root or Path.cwd()).resolve()
    offline = bool(args.dry_run or args.local or args.fixtures_dir is not None)
    fixtures_dir = Path(args.fixtures_dir).resolve() if args.fixtures_dir else None

    try:
        adrs_dir = build_graph.resolve_adrs_dir(
            config,
            repo_root,
            adrs_dir_arg=args.adrs_dir,
            fixtures_dir_arg=fixtures_dir,
        )
        adrs = build_graph.load_adrs(adrs_dir, config)
        state = build_graph.load_repo_state(
            config,
            repo_root,
            fixtures_dir=fixtures_dir,
            repo_slug=args.repo,
            offline=offline,
        )
        report = generate_break_handoff(config, adrs, state)
    except Exception as exc:
        if isinstance(exc, (FileNotFoundError, ValueError)):
            print(f"ERROR [INPUT]: {exc}", file=sys.stderr)
            return 2
        print(f"ERROR [HANDOFF]: {exc}", file=sys.stderr)
        return 1

    if args.out:
        common.atomic_write_text(Path(args.out).resolve(), report + "\n")

    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
