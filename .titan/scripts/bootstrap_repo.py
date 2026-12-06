#!/usr/bin/env python3
"""Idempotent GitHub repository bootstrap for branch protection, labels, and Projects v2."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any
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

STANDARD_LABELS: tuple[dict[str, str], ...] = (
    {
        "name": "needs-dv",
        "color": "1d76db",
        "description": "Merged hardware change awaiting independent DV verification",
    },
    {
        "name": "dv-verified",
        "color": "0e8a16",
        "description": "Verification checklist completed under the Two-Key DV rule",
    },
    {
        "name": "dv-bug",
        "color": "d93f0b",
        "description": "Open functional or timing defect found during verification",
    },
    {
        "name": "prototype",
        "color": "fbca04",
        "description": "Time-boxed exploratory hardware prototype",
    },
    {
        "name": "good-first-issue",
        "color": "7057ff",
        "description": "Scoped onboarding task grounded in repository ADRs",
    },
)

PROJECT_STATUS_COLUMNS: tuple[dict[str, str], ...] = (
    {"name": "Backlog", "color": "GRAY", "description": "Unassigned queued engineering work"},
    {"name": "In Progress", "color": "YELLOW", "description": "Active implementation or open pull request"},
    {"name": "Needs DV", "color": "BLUE", "description": "Merged hardware awaiting independent verification"},
    {"name": "DV Verified", "color": "GREEN", "description": "Independently verified under Two-Key DV rule"},
)


def build_desired_labels(config: common.TitanConfig) -> list[dict[str, str]]:
    labels = [dict(item) for item in STANDARD_LABELS]
    seen = {item["name"].lower() for item in labels}
    for subsystem in config.subsystems:
        label_name = f"subsystem:{common.slugify(subsystem)}"
        if label_name.lower() not in seen:
            labels.append(
                {
                    "name": label_name,
                    "color": "5319e7",
                    "description": f"Subsystem: {subsystem}",
                }
            )
            seen.add(label_name.lower())
    return labels


def build_branch_protection_payload() -> dict[str, Any]:
    return {
        "required_status_checks": {
            "strict": True,
            "contexts": ["lint-gate"],
        },
        "enforce_admins": False,
        "required_pull_request_reviews": {
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": False,
            "required_approving_review_count": 1,
        },
        "restrictions": None,
    }


def build_bootstrap_plan(
    config: common.TitanConfig,
    repo_slug: str,
    branch: str = "main",
) -> dict[str, Any]:
    owner, repo_name = repo_slug.split("/", 1)
    encoded_branch = urllib.parse.quote(branch, safe="")
    desired_labels = build_desired_labels(config)
    board_title = f"{config.project_name} Board"

    return {
        "repository": repo_slug,
        "branch_protection": {
            "method": "PUT",
            "endpoint": f"/repos/{owner}/{repo_name}/branches/{encoded_branch}/protection",
            "branch": branch,
            "payload": build_branch_protection_payload(),
        },
        "labels": {
            "list_endpoint": f"/repos/{owner}/{repo_name}/labels?per_page=100",
            "create_endpoint": f"/repos/{owner}/{repo_name}/labels",
            "update_endpoint_template": f"/repos/{owner}/{repo_name}/labels/{{name}}",
            "desired": desired_labels,
        },
        "project_v2": {
            "graphql_endpoint": "/graphql",
            "owner": owner,
            "title": board_title,
            "status_field": "Status",
            "columns": [col["name"] for col in PROJECT_STATUS_COLUMNS],
        },
    }


class GitHubAPIError(RuntimeError):
    def __init__(self, method: str, path: str, status_code: int, response_body: str) -> None:
        self.method = method
        self.path = path
        self.status_code = status_code
        self.response_body = response_body
        super().__init__(f"GitHub REST {method} {path} failed ({status_code}): {response_body}")


def _github_rest_request(
    method: str,
    path: str,
    token: str,
    payload: dict[str, Any] | None = None,
    api_base: str = "https://api.github.com",
) -> tuple[int, Any]:
    url = f"{api_base.rstrip('/')}/{path.lstrip('/')}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PortableHardwareWorkflowKit/1.0",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else None
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise GitHubAPIError(method, path, exc.code, err_body) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub REST {method} {path} connection error: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GitHub REST {method} {path} returned invalid JSON") from exc


def _github_graphql_request(
    query: str,
    variables: dict[str, Any],
    token: str,
    api_base: str = "https://api.github.com",
) -> dict[str, Any]:
    _, data = _github_rest_request(
        "POST",
        "/graphql",
        token,
        payload={"query": query, "variables": variables},
        api_base=api_base,
    )
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected non-JSON GraphQL response from GitHub")
    if data.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {data['errors']}")
    raw_data = data.get("data")
    return raw_data if isinstance(raw_data, dict) else {}


def _is_rest_permission_403(exc: GitHubAPIError) -> bool:
    if exc.status_code != 403:
        return False
    low = exc.response_body.lower()
    if "upgrade to github pro" in low or "make this repository public" in low:
        return False
    return any(
        marker in low
        for marker in (
            "resource not accessible",
            "must have",
            "admin",
            "write access",
            "push access",
            "forbidden",
        )
    )


def _is_projects_v2_permission_error(exc: Exception) -> bool:
    if isinstance(exc, GitHubAPIError) and exc.status_code == 403:
        return True
    low = str(exc).lower()
    return any(
        marker in low
        for marker in (
            "insufficient_scopes",
            "forbidden",
            "resource not accessible",
            "not been granted the required scopes",
        )
    )


def execute_live_bootstrap(plan: dict[str, Any], token: str) -> None:
    completed_phases = 0
    list_endpoint = plan["labels"]["list_endpoint"]
    try:
        _, batch = _github_rest_request("GET", list_endpoint, token)
        existing_items: list[dict[str, Any]] = []
        if isinstance(batch, list):
            existing_items.extend(item for item in batch if isinstance(item, dict))
            page = 2
            sep = "&" if "?" in list_endpoint else "?"
            while isinstance(batch, list) and len(batch) == 100 and page <= 10:
                _, batch = _github_rest_request("GET", f"{list_endpoint}{sep}page={page}", token)
                if isinstance(batch, list):
                    existing_items.extend(item for item in batch if isinstance(item, dict))
                page += 1

        existing_by_lower: dict[str, dict[str, Any]] = {}
        for item in existing_items:
            raw_name = item.get("name")
            if isinstance(raw_name, str) and raw_name:
                existing_by_lower[raw_name.lower()] = item

        for label in plan["labels"]["desired"]:
            existing_item = existing_by_lower.get(label["name"].lower())
            if existing_item is not None:
                existing_name = str(existing_item["name"])
                existing_color = str(existing_item.get("color") or "").lstrip("#").lower()
                desired_color = str(label["color"]).lstrip("#").lower()
                existing_desc = str(existing_item.get("description") or "")
                desired_desc = str(label.get("description") or "")
                if (
                    existing_name == label["name"]
                    and existing_color == desired_color
                    and existing_desc == desired_desc
                ):
                    print(f"VERIFIED  label {label['name']}")
                    continue

                encoded = urllib.parse.quote(existing_name, safe="")
                endpoint = plan["labels"]["update_endpoint_template"].format(name=encoded)
                patch_payload: dict[str, str] = {
                    "color": label["color"],
                    "description": label["description"],
                }
                if existing_name != label["name"]:
                    patch_payload["new_name"] = label["name"]
                _github_rest_request("PATCH", endpoint, token, payload=patch_payload)
                print(f"UPDATED   label {label['name']}")
            else:
                try:
                    _github_rest_request("POST", plan["labels"]["create_endpoint"], token, payload=label)
                    print(f"CREATED   label {label['name']}")
                except GitHubAPIError as exc:
                    if exc.status_code != 422:
                        raise
                    encoded = urllib.parse.quote(label["name"], safe="")
                    endpoint = plan["labels"]["update_endpoint_template"].format(name=encoded)
                    _github_rest_request(
                        "PATCH",
                        endpoint,
                        token,
                        payload={"color": label["color"], "description": label["description"]},
                    )
                    print(f"UPDATED   label {label['name']}")
        completed_phases += 1
    except GitHubAPIError as exc:
        if _is_rest_permission_403(exc):
            print("SKIPPED   labels reconciliation (token lacks 'Issues: Read and write' permission)")
        else:
            raise

    deferred_branch_error: str | None = None
    bp = plan["branch_protection"]
    try:
        _github_rest_request(bp["method"], bp["endpoint"], token, payload=bp["payload"])
        print(f"APPLIED   {bp['method']} {bp['endpoint']} (1 approval + lint-gate)")
        completed_phases += 1
    except GitHubAPIError as exc:
        err_low = exc.response_body.lower()
        if exc.status_code == 403 and (
            "upgrade to github pro" in err_low or "make this repository public" in err_low
        ):
            print(
                f"SKIPPED   branch protection on '{bp['branch']}' "
                "(GitHub Free private repository; make repo public or upgrade to GitHub Pro)"
            )
        elif _is_rest_permission_403(exc):
            print(
                f"SKIPPED   branch protection on '{bp['branch']}' "
                "(token lacks 'Administration: Read and write' permission)"
            )
        elif exc.status_code == 404 and ("branch not found" in err_low or "repository is empty" in err_low):
            deferred_branch_error = (
                f"Branch '{bp['branch']}' does not exist on {plan['repository']} yet. "
                f"Push '{bp['branch']}' first ('git push -u origin {bp['branch']}') and re-run bootstrap_repo.py."
            )
        else:
            raise

    repo_owner, repo_name = plan["repository"].split("/", 1)
    board_title = plan["project_v2"]["title"]
    try:
        lookup_query = """
        query($owner: String!, $name: String!) {
          repository(owner: $owner, name: $name) {
            id
            projectsV2(first: 50) { nodes { id title } }
            owner {
              id
              ... on Organization {
                projectsV2(first: 50) { nodes { id title } }
              }
              ... on User {
                projectsV2(first: 50) { nodes { id title } }
              }
            }
          }
        }
        """
        gql_data = _github_graphql_request(
            lookup_query,
            {"owner": repo_owner, "name": repo_name},
            token,
        )
        repo_node = gql_data.get("repository") or {}
        repo_id = str(repo_node.get("id") or "").strip()
        owner_node = repo_node.get("owner") or {}
        owner_id = owner_node.get("id")
        if not owner_id:
            raise RuntimeError(f"Unable to resolve GitHub owner node ID for {plan['repository']}")

        repo_projects = [
            p for p in (((repo_node.get("projectsV2") or {}).get("nodes")) or []) if isinstance(p, dict)
        ]
        owner_projects = [
            p for p in (((owner_node.get("projectsV2") or {}).get("nodes")) or []) if isinstance(p, dict)
        ]
        repo_project_ids = {str(p["id"]) for p in repo_projects if p.get("id")}

        project_id: str | None = None
        for proj in (*repo_projects, *owner_projects):
            if proj.get("title") == board_title and proj.get("id"):
                project_id = str(proj["id"])
                break

        if project_id is None:
            if repo_id:
                create_mutation = """
                mutation($ownerId: ID!, $title: String!, $repositoryId: ID!) {
                  createProjectV2(input: {ownerId: $ownerId, title: $title, repositoryId: $repositoryId}) {
                    projectV2 { id title }
                  }
                }
                """
                create_vars: dict[str, Any] = {
                    "ownerId": owner_id,
                    "title": board_title,
                    "repositoryId": repo_id,
                }
            else:
                create_mutation = """
                mutation($ownerId: ID!, $title: String!) {
                  createProjectV2(input: {ownerId: $ownerId, title: $title}) {
                    projectV2 { id title }
                  }
                }
                """
                create_vars = {"ownerId": owner_id, "title": board_title}
            created = _github_graphql_request(create_mutation, create_vars, token)
            project_id = ((created.get("createProjectV2") or {}).get("projectV2") or {}).get("id")
            print(f"CREATED   Projects v2 board '{board_title}' ({project_id})")
        else:
            print(f"VERIFIED  Projects v2 board '{board_title}' ({project_id})")
            if repo_id and project_id not in repo_project_ids:
                link_mutation = """
                mutation($projectId: ID!, $repositoryId: ID!) {
                  linkProjectV2ToRepository(input: {projectId: $projectId, repositoryId: $repositoryId}) {
                    projectV2 { id }
                  }
                }
                """
                try:
                    _github_graphql_request(
                        link_mutation,
                        {"projectId": project_id, "repositoryId": repo_id},
                        token,
                    )
                    print(f"LINKED    Projects v2 board '{board_title}' to {plan['repository']}")
                except RuntimeError:
                    pass

        if project_id:
            field_query = """
            query($projectId: ID!) {
              node(id: $projectId) {
                ... on ProjectV2 {
                  fields(first: 30) {
                    nodes {
                      ... on ProjectV2SingleSelectField {
                        id
                        name
                        options { id name color description }
                      }
                    }
                  }
                }
              }
            }
            """
            field_data = _github_graphql_request(field_query, {"projectId": project_id}, token)
            field_nodes = (((field_data.get("node") or {}).get("fields") or {}).get("nodes")) or []
            status_field = next(
                (f for f in field_nodes if isinstance(f, dict) and f.get("name") == "Status"),
                None,
            )
            if status_field and status_field.get("id"):
                existing_opts = [o for o in (status_field.get("options") or []) if isinstance(o, dict)]
                existing_opt_names = [str(o.get("name") or "") for o in existing_opts]
                desired_names = [col["name"] for col in PROJECT_STATUS_COLUMNS]
                col_names = ", ".join(desired_names)
                if all(req in existing_opt_names for req in desired_names):
                    print(f"VERIFIED  Projects v2 Status columns: {col_names}")
                else:
                    existing_id_by_lower: dict[str, str] = {}
                    for opt in existing_opts:
                        opt_name = str(opt.get("name") or "").strip().lower()
                        opt_id = str(opt.get("id") or "").strip()
                        if opt_name and opt_id and opt_name not in existing_id_by_lower:
                            existing_id_by_lower[opt_name] = opt_id

                    reconciled_options: list[dict[str, str]] = []
                    for col in PROJECT_STATUS_COLUMNS:
                        opt_entry: dict[str, str] = {
                            "name": col["name"],
                            "color": col["color"],
                            "description": col["description"],
                        }
                        matched_id = existing_id_by_lower.get(col["name"].lower())
                        if matched_id:
                            opt_entry["id"] = matched_id
                        reconciled_options.append(opt_entry)

                    update_field_mutation = """
                    mutation($fieldId: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]!) {
                      updateProjectV2Field(
                        input: {
                          fieldId: $fieldId,
                          singleSelectOptions: $options
                        }
                      ) {
                        projectV2Field {
                          ... on ProjectV2SingleSelectField { id name }
                        }
                      }
                    }
                    """
                    _github_graphql_request(
                        update_field_mutation,
                        {
                            "fieldId": status_field["id"],
                            "options": reconciled_options,
                        },
                        token,
                    )
                    print(f"RECONCILED Projects v2 Status columns: {col_names}")
            completed_phases += 1
    except RuntimeError as exc:
        if _is_projects_v2_permission_error(exc):
            print(
                f"SKIPPED   Projects v2 board '{board_title}' "
                "(token lacks Projects v2 permission; run 'gh auth refresh -h github.com -s project' "
                "or use a classic PAT with 'project' scope)"
            )
        else:
            raise

    if deferred_branch_error is not None:
        raise RuntimeError(deferred_branch_error)
    if completed_phases == 0:
        raise RuntimeError(
            f"Token lacks write permissions on {plan['repository']} "
            "(labels, branch protection, and Projects v2 were all denied). "
            "Run 'gh auth login -h github.com -p https -w -s project' "
            "or grant repository write permissions and re-run bootstrap_repo.py."
        )


def format_dry_run_plan(plan: dict[str, Any]) -> str:
    bp = plan["branch_protection"]
    label_names = [item["name"] for item in plan["labels"]["desired"]]
    proj = plan["project_v2"]
    lines = [
        f"[DRY-RUN] Repository: {plan['repository']}",
        (
            f"[DRY-RUN] 1. Branch protection: {bp['method']} {bp['endpoint']} "
            f"(branch={bp['branch']}, required_approving_review_count=1, contexts=['lint-gate'])"
        ),
        f"[DRY-RUN] 2. Reconcile {len(label_names)} labels: {', '.join(label_names)}",
        (
            f"[DRY-RUN] 3. Reconcile GitHub Projects v2 board '{proj['title']}' "
            f"with Status columns: {', '.join(proj['columns'])}"
        ),
        json.dumps(plan, indent=2),
    ]
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotently configure GitHub branch protection, workflow labels, and Projects v2."
    )
    parser.add_argument("--config", default=None, help="Path to .titan/config.json.")
    parser.add_argument("--repo", default=None, help="GitHub repository slug (<owner>/<name>).")
    parser.add_argument("--branch", default="main", help="Protected default branch name (default: main).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned REST and GraphQL operations without network or token access.",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Offline alias for --dry-run.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        config = common.load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    offline = bool(args.dry_run or args.local)

    if args.repo is not None:
        cleaned_repo = args.repo.strip().strip("/")
        if "/" not in cleaned_repo or len(cleaned_repo.split("/")) != 2:
            print(f"ERROR: --repo must be formatted as <owner>/<name>, got {args.repo!r}", file=sys.stderr)
            return 2
        repo_slug: str | None = cleaned_repo
    else:
        repo_slug = common.resolve_repo_slug(None, repo_root=config.repo_root)

    if repo_slug is None:
        if offline:
            repo_slug = f"local-org/{common.slugify(config.project_name)}"
        else:
            print(
                "ERROR: Could not resolve repository slug. Pass --repo <owner/name> or set GITHUB_REPOSITORY.",
                file=sys.stderr,
            )
            return 2

    plan = build_bootstrap_plan(config, repo_slug=repo_slug, branch=args.branch)

    if offline:
        print(format_dry_run_plan(plan))
        return 0

    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not token:
        print(
            "ERROR: GITHUB_TOKEN (or GH_TOKEN) is required for live execution. Re-run with --dry-run to preview.",
            file=sys.stderr,
        )
        return 1

    try:
        execute_live_bootstrap(plan, token)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
