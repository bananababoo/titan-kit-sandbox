"""Shared configuration, glob matching, anti-AI voice, atomic IO, and Gemini helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import functools
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Sequence

IGNORED_PATH_SEGMENTS = frozenset({".titan", ".git", "node_modules"})
REQUIRED_DISMISSAL_KEYS = frozenset({"pr", "author", "timestamp", "reason", "file"})

_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+•]+|\d+[.)])\s+(.*)$")
_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

_PRAISE_SENTENCE_RE = re.compile(
    r"^(?:"
    r"(?:great|nice|awesome|excellent|good|fantastic|wonderful|solid|clean|impressive)"
    r"\s+(?:pr|pull\s+request|work|job|change|changes|patch|contribution|addition|effort|update)\b[^.?!]*[.?!]\s*"
    r"|(?:thanks|thank\s+you)\s+(?:so\s+much\s+)?for\b[^.?!]*[.?!]\s*"
    r"|i\s+hope\s+this\s+helps[^.?!]*[.?!]\s*"
    r"|please\s+let\s+me\s+know\s+if\b[^.?!]*[.?!]\s*"
    r"|let\s+me\s+know\s+if\b[^.?!]*[.?!]\s*"
    r"|feel\s+free\s+to\b[^.?!]*[.?!]\s*"
    r")+",
    re.IGNORECASE,
)

_PRAISE_CLAUSE_RE = re.compile(
    r"^(?:"
    r"(?:great|nice|awesome|excellent|good|solid)\s+"
    r"(?:pr|pull\s+request|work|job|change|patch)(?:\s+overall|\s+here|\s+on\s+[^,!]+)?[,!]\s*(?:but\s+|however,?\s+)?"
    r"|(?:thanks|thank\s+you)\s+for\s+[^,!]+[,!]\s*(?:but\s+|however,?\s+)?"
    r")",
    re.IGNORECASE,
)

_TRAILING_CHATBOT_RE = re.compile(
    r"\s*(?:(?:please\s+)?let\s+me\s+know\s+if\b[^.?!]*|(?:i\s+)?hope\s+this\s+helps[^.?!]*|feel\s+free\s+to\s+reach\s+out[^.?!]*)[.?!]?\s*$",
    re.IGNORECASE,
)

_INLINE_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\s*[\u2014\u2013]\s*"), ", "),
    (re.compile(r"\s+--\s+"), ", "),
    (re.compile(r"\byou\s+might\s+want\s+to\s+consider\s+", re.IGNORECASE), ""),
    (re.compile(r"\byou\s+might\s+want\s+to\s+", re.IGNORECASE), ""),
    (re.compile(r"\bmight\s+want\s+to\s+", re.IGNORECASE), ""),
    (re.compile(r"\bit\s+seems\s+(?:that\s+|like\s+)?", re.IGNORECASE), ""),
    (re.compile(r"\bit\s+appears\s+(?:that\s+|like\s+)?", re.IGNORECASE), ""),
    (re.compile(r"\bcould\s+potentially\b", re.IGNORECASE), "can"),
    (re.compile(r"\bwould\s+potentially\b", re.IGNORECASE), "will"),
    (re.compile(r"\bpotentially\s+", re.IGNORECASE), ""),
    (re.compile(r"\bmaybe\s+", re.IGNORECASE), ""),
    (re.compile(r"\bperhaps,?\s+", re.IGNORECASE), ""),
    (re.compile(r"\bi\s+think\s+(?:that\s+)?", re.IGNORECASE), ""),
    (re.compile(r"\bin\s+order\s+to\b", re.IGNORECASE), "to"),
    (re.compile(r"\bit\s+is\s+important\s+to\s+note\s+that\s+", re.IGNORECASE), ""),
    (re.compile(r"\badditionally,?\s+", re.IGNORECASE), ""),
    (re.compile(r"\butilizes\b", re.IGNORECASE), "uses"),
    (re.compile(r"\butilizing\b", re.IGNORECASE), "using"),
    (re.compile(r"\butilize\b", re.IGNORECASE), "use"),
    (re.compile(r"\bleverages\b", re.IGNORECASE), "uses"),
    (re.compile(r"\bleveraging\b", re.IGNORECASE), "using"),
    (re.compile(r"\bleverage\b", re.IGNORECASE), "use"),
    (re.compile(r"\bcrucial\b", re.IGNORECASE), "required"),
    (re.compile(r"\bpivotal\b", re.IGNORECASE), "key"),
    (re.compile(r"\bdelve\s+into\b", re.IGNORECASE), "examine"),
)

_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)(?<!\betc)(?<!\bfig)(?<!\bsec)(?<=[.?!])\s+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LLMConfig:
    provider: str = "gemini"
    model: str = "gemini-2.5-flash"
    api_key_env: str = "GEMINI_API_KEY"


@dataclass(frozen=True)
class GlobsConfig:
    rtl: list[str] = field(default_factory=lambda: ["**/*.sv", "**/*.v"])
    sim: list[str] = field(default_factory=lambda: ["**/*.py", "**/*.cpp"])


@dataclass(frozen=True)
class ThresholdsConfig:
    max_rtl_diff_lines: int = 400
    socratic_rtl_lines: int = 50
    prototype_ttl_days: int = 14
    dv_stale_days: int = 7


@dataclass(frozen=True)
class PathsConfig:
    adrs: str = "docs/adrs"
    dismissals: str = ".titan/dismissals.jsonl"
    graph_out: str = ".titan/web/public/graph-index.json"


@dataclass(frozen=True)
class DiscordConfig:
    enabled: bool = True
    webhook_env: str = "DISCORD_WEBHOOK_URL"


@dataclass(frozen=True)
class ToolsConfig:
    verilator: str = "verilator"
    yosys: str = "yosys"


@dataclass(frozen=True)
class QuietWeekRange:
    start: date
    end: date
    label: str = ""


@dataclass(frozen=True)
class TitanConfig:
    project_name: str
    target_milestone: str
    llm: LLMConfig
    globs: GlobsConfig
    thresholds: ThresholdsConfig
    paths: PathsConfig
    quiet_weeks: list[QuietWeekRange]
    subsystems: list[str]
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    config_path: Path | None = None
    repo_root: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "target_milestone": self.target_milestone,
            "llm": {
                "provider": self.llm.provider,
                "model": self.llm.model,
                "api_key_env": self.llm.api_key_env,
            },
            "globs": {
                "rtl": list(self.globs.rtl),
                "sim": list(self.globs.sim),
            },
            "thresholds": {
                "max_rtl_diff_lines": self.thresholds.max_rtl_diff_lines,
                "socratic_rtl_lines": self.thresholds.socratic_rtl_lines,
                "prototype_ttl_days": self.thresholds.prototype_ttl_days,
                "dv_stale_days": self.thresholds.dv_stale_days,
            },
            "paths": {
                "adrs": self.paths.adrs,
                "dismissals": self.paths.dismissals,
                "graph_out": self.paths.graph_out,
            },
            "quiet_weeks": [
                (
                    {"start": qw.start.isoformat(), "end": qw.end.isoformat(), "label": qw.label}
                    if qw.label
                    else {"start": qw.start.isoformat(), "end": qw.end.isoformat()}
                )
                for qw in self.quiet_weeks
            ],
            "subsystems": list(self.subsystems),
            "discord": {
                "enabled": self.discord.enabled,
                "webhook_env": self.discord.webhook_env,
            },
            "tools": {
                "verilator": self.tools.verilator,
                "yosys": self.tools.yosys,
            },
        }


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected non-empty string for '{field_name}', got {value!r}")
    return value.strip()


def _require_non_neg_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Expected non-negative integer for '{field_name}', got {value!r}")
    return value


def _require_str_list(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"Expected list of non-empty strings for '{field_name}', got {value!r}")
    return [item.strip() for item in value]


def parse_iso_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if len(cleaned) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", cleaned):
            return date.fromisoformat(cleaned[:10])
    raise ValueError(f"Invalid ISO date: {value!r}")


def parse_iso_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid ISO-8601 datetime: {value!r}")
    cleaned = value.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        cleaned = cleaned + "T00:00:00+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_quiet_week_entry(entry: Any) -> QuietWeekRange:
    if isinstance(entry, QuietWeekRange):
        if entry.end < entry.start:
            raise ValueError(f"Quiet week end {entry.end} precedes start {entry.start}")
        return entry
    if isinstance(entry, dict):
        if "start" not in entry or "end" not in entry:
            raise ValueError(f"Quiet week dict requires 'start' and 'end': {entry!r}")
        start_d = parse_iso_date(entry["start"])
        end_d = parse_iso_date(entry["end"])
        label = str(entry.get("label", "")).strip()
    elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
        start_d = parse_iso_date(entry[0])
        end_d = parse_iso_date(entry[1])
        label = str(entry[2]).strip() if len(entry) >= 3 and entry[2] is not None else ""
    elif isinstance(entry, str):
        raw = entry.strip()
        parts: list[str] | None = None
        for sep in ("/", "..", " to ", ","):
            if sep in raw:
                parts = [p.strip() for p in raw.split(sep, 1)]
                break
        if parts is None:
            start_d = parse_iso_date(raw)
            end_d = start_d
        else:
            start_d = parse_iso_date(parts[0])
            end_d = parse_iso_date(parts[1])
        label = ""
    else:
        raise ValueError(f"Unsupported quiet_weeks entry format: {entry!r}")

    if end_d < start_d:
        raise ValueError(f"Quiet week end {end_d.isoformat()} precedes start {start_d.isoformat()}")
    return QuietWeekRange(start=start_d, end=end_d, label=label)


def _infer_repo_root_from_config(cfg_path: Path) -> Path:
    resolved = cfg_path.resolve()
    if resolved.parent.name == ".titan":
        parent = resolved.parent.parent
        if parent.name == "kit":
            return parent.parent
        return parent
    return Path.cwd().resolve()


def _discover_config_path(repo_root: Path | None) -> tuple[Path, Path]:
    if repo_root is not None:
        root = repo_root.resolve()
        installed_cfg = root / ".titan" / "config.json"
        if installed_cfg.is_file():
            return installed_cfg, root
        kit_cfg = root / "kit" / ".titan" / "config.json"
        if kit_cfg.is_file():
            return kit_cfg, root
        raise FileNotFoundError(f"Could not find .titan/config.json under {root}")

    cwd = Path.cwd().resolve()
    for candidate_dir in (cwd, *cwd.parents):
        installed_cfg = candidate_dir / ".titan" / "config.json"
        if installed_cfg.is_file():
            return installed_cfg, _infer_repo_root_from_config(installed_cfg)
        kit_cfg = candidate_dir / "kit" / ".titan" / "config.json"
        if kit_cfg.is_file():
            return kit_cfg, candidate_dir

    script_titan_cfg = Path(__file__).resolve().parents[1] / "config.json"
    if script_titan_cfg.is_file():
        return script_titan_cfg, _infer_repo_root_from_config(script_titan_cfg)

    raise FileNotFoundError("Could not locate .titan/config.json from working directory or script location")


def load_config(
    config_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> TitanConfig:
    explicit_root = Path(repo_root).resolve() if repo_root is not None else None
    if config_path is not None:
        cfg_path = Path(config_path).resolve()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Configuration file does not exist: {cfg_path}")
        resolved_root = explicit_root if explicit_root is not None else _infer_repo_root_from_config(cfg_path)
    else:
        cfg_path, resolved_root = _discover_config_path(explicit_root)

    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {cfg_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root in {cfg_path} must be a JSON object")

    project_name = _require_non_empty_str(raw.get("project_name"), "project_name")
    target_milestone = _require_non_empty_str(raw.get("target_milestone", "Milestone 1"), "target_milestone")

    raw_llm = raw.get("llm", {})
    if not isinstance(raw_llm, dict):
        raise ValueError("'llm' section in config.json must be an object")
    llm = LLMConfig(
        provider=_require_non_empty_str(raw_llm.get("provider", "gemini"), "llm.provider"),
        model=_require_non_empty_str(raw_llm.get("model", "gemini-2.5-flash"), "llm.model"),
        api_key_env=_require_non_empty_str(raw_llm.get("api_key_env", "GEMINI_API_KEY"), "llm.api_key_env"),
    )

    raw_globs = raw.get("globs", {})
    if not isinstance(raw_globs, dict):
        raise ValueError("'globs' section in config.json must be an object")
    globs = GlobsConfig(
        rtl=_require_str_list(raw_globs.get("rtl", ["**/*.sv", "**/*.v"]), "globs.rtl"),
        sim=_require_str_list(raw_globs.get("sim", ["**/*.py", "**/*.cpp"]), "globs.sim"),
    )

    raw_thresholds = raw.get("thresholds", {})
    if not isinstance(raw_thresholds, dict):
        raise ValueError("'thresholds' section in config.json must be an object")
    thresholds = ThresholdsConfig(
        max_rtl_diff_lines=_require_non_neg_int(
            raw_thresholds.get("max_rtl_diff_lines", 400), "thresholds.max_rtl_diff_lines"
        ),
        socratic_rtl_lines=_require_non_neg_int(
            raw_thresholds.get("socratic_rtl_lines", 50), "thresholds.socratic_rtl_lines"
        ),
        prototype_ttl_days=_require_non_neg_int(
            raw_thresholds.get("prototype_ttl_days", 14), "thresholds.prototype_ttl_days"
        ),
        dv_stale_days=_require_non_neg_int(
            raw_thresholds.get("dv_stale_days", 7), "thresholds.dv_stale_days"
        ),
    )

    raw_paths = raw.get("paths", {})
    if not isinstance(raw_paths, dict):
        raise ValueError("'paths' section in config.json must be an object")
    paths = PathsConfig(
        adrs=_require_non_empty_str(raw_paths.get("adrs", "docs/adrs"), "paths.adrs"),
        dismissals=_require_non_empty_str(
            raw_paths.get("dismissals", ".titan/dismissals.jsonl"), "paths.dismissals"
        ),
        graph_out=_require_non_empty_str(
            raw_paths.get("graph_out", ".titan/web/public/graph-index.json"), "paths.graph_out"
        ),
    )

    raw_quiet = raw.get("quiet_weeks", [])
    if not isinstance(raw_quiet, list):
        raise ValueError("'quiet_weeks' in config.json must be a list")
    quiet_weeks = [parse_quiet_week_entry(item) for item in raw_quiet]

    subsystems = _require_str_list(
        raw.get(
            "subsystems",
            [
                "Compute / PEs",
                "Memory / Buffers",
                "Control / Command",
                "Interconnect",
                "Compiler / Runtime",
                "Workloads",
            ],
        ),
        "subsystems",
    )

    raw_discord = raw.get("discord", {})
    if not isinstance(raw_discord, dict):
        raise ValueError("'discord' section in config.json must be an object")
    enabled_val = raw_discord.get("enabled", True)
    if not isinstance(enabled_val, bool):
        raise ValueError("'discord.enabled' in config.json must be a boolean")
    discord = DiscordConfig(
        enabled=enabled_val,
        webhook_env=_require_non_empty_str(
            raw_discord.get("webhook_env", "DISCORD_WEBHOOK_URL"), "discord.webhook_env"
        ),
    )

    raw_tools = raw.get("tools", {})
    if not isinstance(raw_tools, dict):
        raise ValueError("'tools' section in config.json must be an object")
    tools = ToolsConfig(
        verilator=_require_non_empty_str(raw_tools.get("verilator", "verilator"), "tools.verilator"),
        yosys=_require_non_empty_str(raw_tools.get("yosys", "yosys"), "tools.yosys"),
    )

    return TitanConfig(
        project_name=project_name,
        target_milestone=target_milestone,
        llm=llm,
        globs=globs,
        thresholds=thresholds,
        paths=paths,
        quiet_weeks=quiet_weeks,
        subsystems=subsystems,
        discord=discord,
        tools=tools,
        config_path=cfg_path,
        repo_root=resolved_root,
    )


def _segment_to_regex(segment: str) -> str:
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            if i + 1 < n and segment[i + 1] == "*":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and segment[j] in ("!", "^"):
                j += 1
            if j < n and segment[j] == "]":
                j += 1
            while j < n and segment[j] != "]":
                j += 1
            if j < n:
                bracket = segment[i + 1 : j]
                if bracket.startswith("!"):
                    bracket = "^" + bracket[1:]
                out.append(f"[{bracket}]")
                i = j + 1
            else:
                out.append(re.escape(ch))
                i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


@functools.lru_cache(maxsize=256)
def _compile_glob(pattern: str) -> re.Pattern[str] | None:
    norm = pattern.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    raw_parts = [seg for seg in norm.split("/") if seg and seg != "."]
    if not raw_parts:
        return None

    parts: list[str] = []
    for seg in raw_parts:
        if seg == "**" and parts and parts[-1] == "**":
            continue
        parts.append(seg)

    regex_pieces: list[str] = ["^"]
    total = len(parts)
    for idx, seg in enumerate(parts):
        is_last = idx == total - 1
        if seg == "**":
            if total == 1:
                regex_pieces.append(".*")
            elif is_last:
                regex_pieces.append("(?:/.*)?")
            else:
                regex_pieces.append("(?:.+/)?")
        else:
            regex_pieces.append(_segment_to_regex(seg))
            if not is_last and not (parts[idx + 1] == "**" and idx + 1 == total - 1):
                regex_pieces.append("/")
    regex_pieces.append("$")
    return re.compile("".join(regex_pieces))


def normalize_rel_posix_path(rel_path: str | Path) -> str:
    norm = str(rel_path).replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    parts = [seg for seg in norm.split("/") if seg and seg != "."]
    return "/".join(parts)


def matches_globs(rel_posix_path: str | Path, globs: Sequence[str]) -> bool:
    norm = normalize_rel_posix_path(rel_posix_path)
    if not norm:
        return False
    parts = norm.split("/")
    if any(seg in IGNORED_PATH_SEGMENTS for seg in parts):
        return False
    for pattern in globs:
        compiled = _compile_glob(pattern)
        if compiled is not None and compiled.match(norm):
            return True
    return False


def is_in_quiet_weeks(check_date: date | datetime | str, quiet_weeks: Sequence[Any]) -> bool:
    target = parse_iso_date(check_date)
    for entry in quiet_weeks:
        window = parse_quiet_week_entry(entry)
        if window.start <= target <= window.end:
            return True
    return False


def _capitalize_first_sentence(sentence: str) -> str:
    if not sentence:
        return sentence
    first_token = sentence.split(" ", 1)[0]
    if (
        sentence[0].islower()
        and "_" not in first_token
        and "/" not in first_token
        and "." not in first_token
        and (len(first_token) == 1 or first_token[1:].islower())
    ):
        return sentence[0].upper() + sentence[1:]
    return sentence


def enforce_anti_ai_voice(text: str, max_sentences: int = 3) -> str:
    if isinstance(max_sentences, bool) or not isinstance(max_sentences, int) or max_sentences < 1:
        raise ValueError(f"max_sentences must be an integer >= 1, got {max_sentences!r}")
    if not isinstance(text, str):
        raise ValueError("Text must be a string")

    cleaned = _HTML_COMMENT_RE.sub(" ", text)
    cleaned = cleaned.replace("```", " ")

    processed_lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        had_bullet = False
        bullet_match = _BULLET_LINE_RE.match(line)
        if bullet_match:
            line = bullet_match.group(1).strip()
            had_bullet = True
        else:
            heading_match = _HEADING_LINE_RE.match(line)
            if heading_match:
                line = heading_match.group(1).strip()
                had_bullet = True
        if not line:
            continue
        if had_bullet and line[-1] not in ".?!":
            line = line.rstrip(":;,") + "."
        processed_lines.append(line)

    paragraph = re.sub(r"\s+", " ", " ".join(processed_lines)).strip()
    if not paragraph:
        raise ValueError("Text is empty after stripping formatting")

    paragraph = _PRAISE_SENTENCE_RE.sub("", paragraph).strip()
    paragraph = _PRAISE_CLAUSE_RE.sub("", paragraph).strip()
    paragraph = _TRAILING_CHATBOT_RE.sub("", paragraph).strip()

    for pattern, replacement in _INLINE_REPLACEMENTS:
        paragraph = pattern.sub(replacement, paragraph)

    paragraph = re.sub(r"\s+([,.;?]|!(?![A-Za-z0-9_]))", r"\1", paragraph)
    paragraph = re.sub(r",\s*,+", ",", paragraph)
    paragraph = re.sub(r"\s+", " ", paragraph).strip(" ,;-")

    if not paragraph:
        raise ValueError("Text is empty after anti-AI voice filtering")

    raw_sentences = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(paragraph) if seg.strip()]
    kept_sentences: list[str] = []
    for sent in raw_sentences:
        stripped_sent = _PRAISE_SENTENCE_RE.sub("", sent).strip()
        stripped_sent = _PRAISE_CLAUSE_RE.sub("", stripped_sent).strip()
        if not stripped_sent:
            continue
        stripped_sent = _capitalize_first_sentence(stripped_sent)
        if stripped_sent[-1] not in ".?!":
            stripped_sent += "."
        kept_sentences.append(stripped_sent)
        if len(kept_sentences) >= max_sentences:
            break

    if not kept_sentences:
        raise ValueError("No substantive sentences remained after anti-AI voice filtering")

    return " ".join(kept_sentences)


def atomic_write_text(path: Path | str, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def append_dismissal_idempotent(dismissals_path: Path | str, record: dict[str, Any]) -> bool:
    if not isinstance(record, dict):
        raise ValueError("Dismissal record must be a dict")
    actual_keys = set(record.keys())
    if actual_keys != REQUIRED_DISMISSAL_KEYS:
        raise ValueError(
            f"Dismissal record keys must be {sorted(REQUIRED_DISMISSAL_KEYS)}, got {sorted(actual_keys)}"
        )

    pr_val = record["pr"]
    if isinstance(pr_val, bool) or not isinstance(pr_val, (int, str)) or str(pr_val).strip() == "":
        raise ValueError(f"Invalid 'pr' value in dismissal record: {pr_val!r}")
    author = _require_non_empty_str(record["author"], "author")
    timestamp = _require_non_empty_str(record["timestamp"], "timestamp")
    reason = _require_non_empty_str(record["reason"], "reason")
    file_val = record["file"]
    if not isinstance(file_val, str):
        raise ValueError(f"Expected string for 'file' in dismissal record, got {file_val!r}")
    file_norm = normalize_rel_posix_path(file_val) if file_val.strip() else ""

    target = Path(dismissals_path)
    dedup_key = (str(pr_val).strip(), author, reason, file_norm)
    existing_lines: list[str] = []

    if target.is_file():
        raw_content = target.read_text(encoding="utf-8")
        for line_no, raw_line in enumerate(raw_content.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt JSONL in {target} at line {line_no}: {exc}") from exc
            if isinstance(parsed, dict):
                existing_file = parsed.get("file", "")
                existing_file_norm = (
                    normalize_rel_posix_path(existing_file)
                    if isinstance(existing_file, str) and existing_file.strip()
                    else ""
                )
                existing_key = (
                    str(parsed.get("pr", "")).strip(),
                    str(parsed.get("author", "")).strip(),
                    str(parsed.get("reason", "")).strip(),
                    existing_file_norm,
                )
                if existing_key == dedup_key:
                    return False
            existing_lines.append(stripped)

    canonical = {
        "pr": pr_val,
        "author": author,
        "timestamp": timestamp,
        "reason": reason,
        "file": file_norm,
    }
    existing_lines.append(json.dumps(canonical, ensure_ascii=False))
    atomic_write_text(target, "\n".join(existing_lines) + "\n")
    return True


def generate_with_gemini(
    config: TitanConfig,
    system_instruction: str,
    prompt: str,
    *,
    offline: bool = False,
) -> str | None:
    if offline:
        return None
    api_key = os.environ.get(config.llm.api_key_env, "").strip()
    if not api_key:
        return None
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return None

    try:
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=config.llm.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.2,
            ),
        )
    except Exception:
        return None

    text = getattr(resp, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    return None


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "item"


_GIT_REMOTE_RE = re.compile(
    r"(?:github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def resolve_repo_slug(
    explicit_repo: str | None = None,
    repo_root: Path | None = None,
) -> str | None:
    for candidate in (explicit_repo, os.environ.get("GITHUB_REPOSITORY")):
        if candidate and candidate.strip():
            cleaned = candidate.strip().strip("/")
            if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cleaned):
                return cleaned
            match = _GIT_REMOTE_RE.search(cleaned)
            if match:
                return match.group(1)

    cwd = str(repo_root) if repo_root is not None and repo_root.is_dir() else None
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError:
        return None

    if proc.returncode == 0 and proc.stdout.strip():
        match = _GIT_REMOTE_RE.search(proc.stdout.strip())
        if match:
            return match.group(1)
    return None
