#!/usr/bin/env python3
"""Monday engineering digest generator with quiet-week suppression and Discord webhook delivery."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request

if __package__:
    from . import common
else:
    _SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import common  # type: ignore[no-redef]

_DV_ID_RE = re.compile(r"\b(DV-\d{4})\b", re.IGNORECASE)
_DV_META_RE = re.compile(r"<!--\s*titan-dv-meta:\s*(\{.*?\})\s*-->", re.DOTALL)


@dataclass(frozen=True)
class BranchSummary:
    name: str
    age_days: int
    author: str = ""


@dataclass(frozen=True)
class StaleDVIssue:
    display_id: str
    age_days: int
    subsystem: str = ""


@dataclass(frozen=True)
class PendingReviewPR:
    number: int | str
    title: str
    author: str = ""


@dataclass(frozen=True)
class DismissalItem:
    pr: int | str
    author: str
    timestamp: str
    reason: str
    file: str
    age_days: int


@dataclass(frozen=True)
class DigestInputs:
    stale_exp_branches: list[BranchSummary]
    stale_unclaimed_dv: list[StaleDVIssue]
    open_review_prs: list[PendingReviewPR]
    recent_dismissals: list[DismissalItem]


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


def _extract_labels(raw_labels: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(raw_labels, list):
        return out
    for item in raw_labels:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
            out.append(item["name"].strip())
    return out


def _extract_assignees(raw_obj: dict[str, Any]) -> list[str]:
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
                handles.append(entry.strip())
            elif isinstance(entry, dict) and isinstance(entry.get("login"), str) and entry["login"].strip():
                handles.append(entry["login"].strip())

    for alt_key in ("claimed_by", "assigned_to"):
        alt_val = raw_obj.get(alt_key)
        if isinstance(alt_val, str) and alt_val.strip():
            handles.append(alt_val.strip())

    return handles


def _compute_age_days(raw_obj: dict[str, Any], target_date: date, date_keys: Sequence[str]) -> int | None:
    raw_age = raw_obj.get("age_days")
    if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool):
        return max(0, int(raw_age))

    for key in date_keys:
        val = raw_obj.get(key)
        if isinstance(val, str) and val.strip():
            try:
                parsed_d = common.parse_iso_date(val)
                return max(0, (target_date - parsed_d).days)
            except ValueError:
                continue

    commit_obj = raw_obj.get("commit")
    if isinstance(commit_obj, dict):
        inner_commit = commit_obj.get("commit")
        if isinstance(inner_commit, dict):
            for actor_key in ("committer", "author"):
                actor = inner_commit.get(actor_key)
                if isinstance(actor, dict) and isinstance(actor.get("date"), str):
                    try:
                        parsed_d = common.parse_iso_date(actor["date"])
                        return max(0, (target_date - parsed_d).days)
                    except ValueError:
                        continue
    return None


def _parse_stale_branches(
    raw_branches: Sequence[Any],
    target_date: date,
    ttl_days: int,
) -> list[BranchSummary]:
    stale: list[BranchSummary] = []
    seen: set[str] = set()
    for item in raw_branches:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or item.get("branch") or item.get("ref") or "").strip()
        if raw_name.startswith("refs/heads/"):
            raw_name = raw_name[len("refs/heads/") :]
        if not raw_name.startswith("exp/") or raw_name in seen:
            continue
        age = _compute_age_days(item, target_date, ("created_at", "last_commit_at", "updated_at"))
        if age is None or age <= ttl_days:
            continue
        seen.add(raw_name)
        author = str(item.get("author") or "").strip()
        stale.append(BranchSummary(name=raw_name, age_days=age, author=author))
    stale.sort(key=lambda b: (-b.age_days, b.name))
    return stale


def _parse_stale_dv_issues(
    raw_issues: Sequence[Any],
    target_date: date,
    dv_stale_days: int,
) -> list[StaleDVIssue]:
    stale: list[StaleDVIssue] = []
    seen: set[str] = set()
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("pull_request"), dict):
            continue
        state = str(item.get("state") or "open").strip().lower()
        if state != "open":
            continue
        labels_low = {lbl.lower() for lbl in _extract_labels(item.get("labels"))}
        if "needs-dv" not in labels_low:
            continue
        if _extract_assignees(item):
            continue
        age = _compute_age_days(item, target_date, ("created_at", "updated_at"))
        if age is None or age <= dv_stale_days:
            continue

        dv_id = str(item.get("dv_id") or "").strip().upper()
        if not dv_id:
            body_txt = str(item.get("body") or "")
            meta_match = _DV_META_RE.search(body_txt)
            if meta_match:
                try:
                    meta_obj = json.loads(meta_match.group(1))
                    if isinstance(meta_obj, dict) and isinstance(meta_obj.get("dv_id"), str):
                        dv_id = meta_obj["dv_id"].strip().upper()
                except json.JSONDecodeError:
                    pass
        if not dv_id:
            title_match = _DV_ID_RE.search(str(item.get("title") or ""))
            if title_match:
                dv_id = title_match.group(1).upper()

        raw_num = item.get("number")
        display_id = dv_id or (f"#{raw_num}" if raw_num is not None else "DV-issue")
        if display_id in seen:
            continue
        seen.add(display_id)
        subsystem = str(item.get("subsystem") or "").strip()
        stale.append(StaleDVIssue(display_id=display_id, age_days=age, subsystem=subsystem))

    stale.sort(key=lambda d: (-d.age_days, d.display_id))
    return stale


def _parse_open_review_prs(raw_prs: Sequence[Any]) -> list[PendingReviewPR]:
    waiting: list[PendingReviewPR] = []
    seen: set[str] = set()
    for item in raw_prs:
        if not isinstance(item, dict):
            continue
        merged = bool(item.get("merged") or item.get("merged_at"))
        state = str(item.get("state") or ("closed" if merged else "open")).strip().lower()
        if state != "open" or merged or bool(item.get("draft", False)):
            continue

        explicit_wait = item.get("waiting_on_review")
        if isinstance(explicit_wait, bool):
            is_waiting = explicit_wait
        else:
            decision = str(item.get("review_decision") or item.get("review_state") or "").strip().upper()
            approved = bool(item.get("approved", False)) or decision == "APPROVED"
            is_waiting = not approved

        if not is_waiting:
            continue

        raw_num = item.get("number", item.get("pr_number", item.get("id", "")))
        num_key = str(raw_num).strip() or str(item.get("title") or "PR")
        if num_key in seen:
            continue
        seen.add(num_key)

        user_obj = item.get("user") if isinstance(item.get("user"), dict) else {}
        author = str(item.get("author") or user_obj.get("login") or "").strip()
        title = str(item.get("title") or "").strip()
        waiting.append(PendingReviewPR(number=raw_num if raw_num != "" else num_key, title=title, author=author))

    waiting.sort(key=lambda p: (int(p.number) if str(p.number).isdigit() else 0, str(p.number)))
    return waiting


def _parse_dismissal_records(
    raw_records: Sequence[dict[str, Any]],
    target_date: date,
    recent_window_days: int = 7,
) -> list[DismissalItem]:
    recent: list[DismissalItem] = []
    seen: set[tuple[str, str, str, str]] = set()
    for rec in raw_records:
        if not isinstance(rec, dict):
            continue
        pr_val = rec.get("pr", "")
        author = str(rec.get("author") or "").strip()
        ts = str(rec.get("timestamp") or "").strip()
        reason = str(rec.get("reason") or "").strip()
        file_val = str(rec.get("file") or "").strip()
        if not author or not ts or not reason or str(pr_val).strip() == "":
            continue
        try:
            rec_date = common.parse_iso_date(ts)
        except ValueError:
            continue
        delta_days = (target_date - rec_date).days
        if delta_days < -1 or delta_days > recent_window_days:
            continue
        dedup = (str(pr_val).strip(), author, reason, file_val)
        if dedup in seen:
            continue
        seen.add(dedup)
        recent.append(
            DismissalItem(
                pr=pr_val,
                author=author,
                timestamp=ts,
                reason=reason,
                file=file_val,
                age_days=max(0, delta_days),
            )
        )
    recent.sort(key=lambda d: (d.age_days, str(d.pr)))
    return recent


def _read_dismissals_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path} at line {line_no}: {exc}") from exc
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _collect_local_git_exp_branches(repo_root: Path) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [
                "git",
                "for-each-ref",
                "--format=%(refname:short)|%(creatordate:iso-strict)|%(authorname)",
                "refs/heads/exp",
                "refs/heads/exp/*",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    branches: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) >= 2 and parts[0].startswith("exp/"):
            branches.append(
                {
                    "name": parts[0],
                    "created_at": parts[1],
                    "author": parts[2] if len(parts) >= 3 else "",
                }
            )
    return branches


def _collect_local_dv_packets(repo_root: Path) -> list[dict[str, Any]]:
    dv_dir = repo_root / ".titan" / "dv"
    if not dv_dir.is_dir():
        return []
    issues: list[dict[str, Any]] = []
    for path in sorted(dv_dir.glob("DV-*.json")):
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            state = "closed" if parsed.get("verified_by") else str(parsed.get("state") or "open")
            entry = dict(parsed)
            entry.setdefault("state", state)
            issues.append(entry)
    return issues


def load_digest_inputs(
    config: common.TitanConfig,
    *,
    target_date: date,
    repo_root: Path,
    fixtures_dir: Path | None = None,
    dismissals_file: Path | None = None,
    repo_slug: str | None = None,
    offline: bool = True,
) -> DigestInputs:
    raw_branches: list[Any] = []
    raw_issues: list[Any] = []
    raw_prs: list[Any] = []
    raw_dismissals: list[dict[str, Any]] = []

    if fixtures_dir is not None:
        if not fixtures_dir.is_dir():
            raise FileNotFoundError(f"Fixtures directory does not exist: {fixtures_dir}")
        state_file = fixtures_dir / "github_state.json"
        if state_file.is_file():
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in {state_file}")
            if isinstance(loaded.get("branches"), list):
                raw_branches.extend(loaded["branches"])
            for pr_key in ("pull_requests", "prs", "pulls"):
                if isinstance(loaded.get(pr_key), list):
                    raw_prs.extend(loaded[pr_key])
                    break
            for issue_key in ("issues", "dv_issues"):
                if isinstance(loaded.get(issue_key), list):
                    raw_issues.extend(loaded[issue_key])
                    break
            if isinstance(loaded.get("dismissals"), list):
                for item in loaded["dismissals"]:
                    if isinstance(item, dict):
                        raw_dismissals.append(item)
    elif not offline:
        resolved_slug = common.resolve_repo_slug(repo_slug, repo_root=repo_root)
        token = common.resolve_github_token_for_repo(resolved_slug, offline=offline)
        if token and resolved_slug:
            owner, repo_name = resolved_slug.split("/", 1)
            branches_resp = _github_get_paginated_json(f"/repos/{owner}/{repo_name}/branches?per_page=100", token)
            for br in branches_resp:
                if not isinstance(br, dict):
                    continue
                br_name = str(br.get("name") or "")
                if not br_name.startswith("exp/"):
                    continue
                commit_sha = (
                    br.get("commit", {}).get("sha")
                    if isinstance(br.get("commit"), dict)
                    else None
                )
                created_iso = ""
                if isinstance(commit_sha, str) and commit_sha:
                    encoded_sha = urllib.parse.quote(commit_sha, safe="")
                    commit_resp = _github_get_json(
                        f"/repos/{owner}/{repo_name}/commits/{encoded_sha}",
                        token,
                    )
                    if isinstance(commit_resp, dict):
                        br = {**br, "commit": commit_resp}
                raw_branches.append(br if not created_iso else {**br, "created_at": created_iso})

            prs_resp = _github_get_paginated_json(f"/repos/{owner}/{repo_name}/pulls?state=open&per_page=100", token)
            for raw_pr in prs_resp:
                if not isinstance(raw_pr, dict):
                    continue
                enriched_pr = dict(raw_pr)
                pr_num = enriched_pr.get("number")
                merged = bool(enriched_pr.get("merged") or enriched_pr.get("merged_at"))
                pr_state = str(enriched_pr.get("state") or "open").strip().lower()
                if (
                    pr_state == "open"
                    and not merged
                    and not bool(enriched_pr.get("draft", False))
                    and isinstance(pr_num, int)
                    and not isinstance(pr_num, bool)
                    and "waiting_on_review" not in enriched_pr
                    and "approved" not in enriched_pr
                    and "review_decision" not in enriched_pr
                    and "review_state" not in enriched_pr
                ):
                    reviews_resp = _github_get_paginated_json(
                        f"/repos/{owner}/{repo_name}/pulls/{pr_num}/reviews?per_page=100",
                        token,
                    )
                    enriched_pr["approved"] = _is_pr_approved_from_reviews(reviews_resp)
                raw_prs.append(enriched_pr)

            issues_resp = _github_get_paginated_json(
                f"/repos/{owner}/{repo_name}/issues?state=open&labels=needs-dv&per_page=100",
                token,
            )
            raw_issues.extend(issues_resp)
        else:
            raw_branches.extend(_collect_local_git_exp_branches(repo_root))
            raw_issues.extend(_collect_local_dv_packets(repo_root))
    else:
        raw_branches.extend(_collect_local_git_exp_branches(repo_root))
        raw_issues.extend(_collect_local_dv_packets(repo_root))

    if dismissals_file is not None:
        if not dismissals_file.is_file():
            raise FileNotFoundError(f"Dismissals file does not exist: {dismissals_file}")
        raw_dismissals.extend(_read_dismissals_jsonl(dismissals_file))
    elif fixtures_dir is not None:
        for candidate in (
            fixtures_dir / "dismissals.jsonl",
            fixtures_dir / "dismissals_sample.jsonl",
            repo_root / config.paths.dismissals,
        ):
            if candidate.is_file():
                raw_dismissals.extend(_read_dismissals_jsonl(candidate))
                break
    else:
        default_dismissals = repo_root / config.paths.dismissals
        if default_dismissals.is_file():
            raw_dismissals.extend(_read_dismissals_jsonl(default_dismissals))

    return DigestInputs(
        stale_exp_branches=_parse_stale_branches(
            raw_branches,
            target_date=target_date,
            ttl_days=config.thresholds.prototype_ttl_days,
        ),
        stale_unclaimed_dv=_parse_stale_dv_issues(
            raw_issues,
            target_date=target_date,
            dv_stale_days=config.thresholds.dv_stale_days,
        ),
        open_review_prs=_parse_open_review_prs(raw_prs),
        recent_dismissals=_parse_dismissal_records(raw_dismissals, target_date=target_date),
    )


def _format_short_list(items: Sequence[str], limit: int = 3) -> str:
    if len(items) <= limit:
        return ", ".join(items)
    shown = ", ".join(items[:limit])
    remaining = len(items) - limit
    return f"{shown}, and {remaining} more"


def format_weekly_digest(
    config: common.TitanConfig,
    target_date: date,
    inputs: DigestInputs,
) -> str:
    ttl_days = config.thresholds.prototype_ttl_days
    dv_days = config.thresholds.dv_stale_days

    if inputs.stale_exp_branches:
        br_tokens = [f"{b.name} ({b.age_days}d)" for b in inputs.stale_exp_branches]
        line_branches = (
            f"{config.project_name} ({target_date.isoformat()}) stale exp/ branches over {ttl_days}d "
            f"({len(inputs.stale_exp_branches)}): {_format_short_list(br_tokens)}."
        )
    else:
        line_branches = (
            f"{config.project_name} ({target_date.isoformat()}) has 0 stale exp/ branches over {ttl_days}d."
        )

    if inputs.stale_unclaimed_dv:
        dv_tokens = [f"{d.display_id} ({d.age_days}d)" for d in inputs.stale_unclaimed_dv]
        line_dv = (
            f"Unclaimed needs-dv issues over {dv_days}d ({len(inputs.stale_unclaimed_dv)}): "
            f"{_format_short_list(dv_tokens)}."
        )
    else:
        line_dv = f"Zero unclaimed needs-dv issues exceed the {dv_days}d threshold."

    if inputs.open_review_prs:
        pr_tokens = [
            f"#{p.number} ({p.author})" if p.author else f"#{p.number}"
            for p in inputs.open_review_prs
        ]
        line_prs = (
            f"Open PRs waiting on review ({len(inputs.open_review_prs)}): "
            f"{_format_short_list(pr_tokens)}."
        )
    else:
        line_prs = "Zero open PRs are waiting on review."

    if inputs.recent_dismissals:
        dis_tokens = [
            f"PR #{d.pr} by {d.author} ({d.file})" if d.file else f"PR #{d.pr} by {d.author}"
            for d in inputs.recent_dismissals
        ]
        line_dismissals = (
            f"Recent !dismiss overrides ({len(inputs.recent_dismissals)}): "
            f"{_format_short_list(dis_tokens)}."
        )
    else:
        line_dismissals = "Zero !dismiss overrides were logged in the last 7d."

    sanitized_lines = [
        common.enforce_anti_ai_voice(raw_line, max_sentences=2)
        for raw_line in (line_branches, line_dv, line_prs, line_dismissals)
    ]
    if not (1 <= len(sanitized_lines) <= 5):
        raise RuntimeError(f"Weekly digest line count {len(sanitized_lines)} violated 1..5 bound")
    return "\n".join(sanitized_lines)


def post_discord_webhook(webhook_url: str, summary: str) -> None:
    payload = json.dumps({"content": summary}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "HardwareWorkflowKit/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Discord webhook POST failed ({exc.code}): {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Discord webhook connection error: {exc.reason}") from exc


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate Monday engineering digest with quiet-week suppression and Discord webhook support."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<name>).")
    parser.add_argument(
        "--date",
        default=None,
        help="ISO evaluation date YYYY-MM-DD (defaults to current UTC date).",
    )
    parser.add_argument(
        "--fixtures-dir",
        default=None,
        help="Directory containing github_state.json and sample dismissals JSONL for offline runs.",
    )
    parser.add_argument(
        "--dismissals-file",
        default=None,
        help="Explicit path to dismissals.jsonl override log.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print digest to stdout without calling GitHub or Discord network endpoints.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run deterministically offline and print digest to stdout.",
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

    try:
        target_date = (
            common.parse_iso_date(args.date)
            if args.date is not None
            else datetime.now(timezone.utc).date()
        )
    except ValueError as exc:
        print(f"ERROR [INVALID-DATE]: {exc}", file=sys.stderr)
        return 2

    if common.is_in_quiet_weeks(target_date, config.quiet_weeks):
        return 0

    repo_root = (config.repo_root or Path.cwd()).resolve()
    offline = bool(args.dry_run or args.local or args.fixtures_dir is not None)
    fixtures_dir = Path(args.fixtures_dir).resolve() if args.fixtures_dir else None
    dismissals_file = Path(args.dismissals_file).resolve() if args.dismissals_file else None

    try:
        inputs = load_digest_inputs(
            config,
            target_date=target_date,
            repo_root=repo_root,
            fixtures_dir=fixtures_dir,
            dismissals_file=dismissals_file,
            repo_slug=args.repo,
            offline=offline,
        )
        summary = format_weekly_digest(config, target_date, inputs)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR [INPUT]: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"ERROR [DIGEST]: {exc}", file=sys.stderr)
        return 1

    webhook_url = os.environ.get(config.discord.webhook_env, "").strip()
    if config.discord.enabled and webhook_url and not args.dry_run and not args.local:
        try:
            post_discord_webhook(webhook_url, summary)
        except RuntimeError as exc:
            print(f"ERROR [DISCORD]: {exc}", file=sys.stderr)
            return 1
        return 0

    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
