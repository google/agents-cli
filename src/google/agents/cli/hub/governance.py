# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Governance row enrichment (`identity`, `registered`, `model`) and hub defaults.

Populates G14 (`identity`), G15 (`registered`), and G20 (`model`) on
`agents-list/v1` rows, and evaluates approved models and CVE thresholds from
`hub.yaml` configuration.
"""

from __future__ import annotations

import ast
import fnmatch
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from google.agents.cli import _internal_loader
from google.agents.cli._local_repos import HUB_CONFIG_FILE, read_hub_yaml
from google.agents.cli._project import resolve_manifest_path
from google.agents.cli._targets import target_supports
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub.contracts.sources import (
    RequirementHow,
    SourceRequirement,
)

CveSeverityThreshold = Literal["critical", "high", "medium", "low"]

DEFAULT_CVE_MIN_SEVERITY: CveSeverityThreshold = "high"
DEFAULT_CVE_FIXABLE_ONLY = True
DEFAULT_ARTIFACT_ANALYSIS_SECRETS = False

_VALID_CVE_THRESHOLDS: frozenset[str] = frozenset({"critical", "high", "medium", "low"})
_MAX_SOURCE_BYTES = 256 * 1024
_MODEL_PREFIX_RE = re.compile(r"^(?:publishers/google/models/|models/)", re.IGNORECASE)
_IDENTITY_DETAIL_LABELS = frozenset({"identity", "service account", "principal"})
_MODEL_CALL_NAMES = frozenset(
    {
        "Agent",
        "LlmAgent",
        "Gemini",
        "LiteLlm",
        "LLM",
        "ClaudeAgentOptions",
        "ChatVertexAI",
        "ChatGoogleGenerativeAI",
        "ChatAnthropicVertex",
        "AgentContext",
    }
)
_POSITIONAL_MODEL_CALL_NAMES = frozenset(
    {
        "Gemini",
        "LiteLlm",
        "LLM",
        "ChatVertexAI",
        "ChatGoogleGenerativeAI",
        "ChatAnthropicVertex",
    }
)
_GO_CONST_MODEL_RE = re.compile(r'const\s+modelName\s*=\s*"([^"]+)"')
_GO_NEW_MODEL_RE = re.compile(r'gemini\.NewModel\([^,]+,\s*"([^"]+)"')
_TS_CONST_MODEL_RE = re.compile(r"""const\s+MODEL\s*=\s*['"]([^'"]+)['"]""")
_TS_PROP_MODEL_RE = re.compile(r"""\bmodel\s*:\s*['"]([^'"]+)['"]""")
_JAVA_CONST_MODEL_RE = re.compile(r'MODEL\s*=\s*"([^"]+)"')
_JAVA_CALL_MODEL_RE = re.compile(r'\.model\(\s*"([^"]+)"\s*\)')
_KOTLIN_CONST_MODEL_RE = re.compile(r'MODEL\s*=\s*"([^"]+)"')
_KOTLIN_GEMINI_MODEL_RE = re.compile(r'Gemini\(\s*"([^"]+)"')


@dataclass(frozen=True)
class GovernanceConfig:
    """Hub governance and security configuration loaded from `hub.yaml`."""

    approved_models: tuple[str, ...] = ()
    model_policy_configured: bool = False
    cve_min_severity: CveSeverityThreshold = DEFAULT_CVE_MIN_SEVERITY
    cve_fixable_only: bool = DEFAULT_CVE_FIXABLE_ONLY
    artifact_analysis_secrets: bool = DEFAULT_ARTIFACT_ANALYSIS_SECRETS

    def __post_init__(self) -> None:
        if self.approved_models and not self.model_policy_configured:
            object.__setattr__(self, "model_policy_configured", True)


def load_governance_config(
    user_config_dir: Path | None = None,
    *,
    notes: list[str] | None = None,
) -> GovernanceConfig:
    """Read governance and security settings from `<user_config_dir>/hub.yaml`."""
    config_dir = user_config_dir if user_config_dir is not None else user_config_root()
    path = config_dir / HUB_CONFIG_FILE
    raw = read_hub_yaml(config_dir, notes, error_prefix="Ignored governance settings in")
    if not raw:
        return GovernanceConfig()

    return governance_config_from_mapping(raw, source=str(path), notes=notes)


def governance_config_from_mapping(
    raw: Mapping[str, Any],
    *,
    source: str = HUB_CONFIG_FILE,
    notes: list[str] | None = None,
) -> GovernanceConfig:
    """Build `GovernanceConfig` from a parsed `hub.yaml` mapping."""
    gov = raw.get("governance")
    gov_map = gov if isinstance(gov, Mapping) else {}
    sec = raw.get("security")
    sec_map = sec if isinstance(sec, Mapping) else {}
    sig_sources = _nested_mapping(raw, "signals", "sources")
    aa_map = _nested_mapping(sig_sources, "artifact_analysis")
    aa_alt = _nested_mapping(sig_sources, "artifact-analysis")

    approved_raw = gov_map.get("approved_models", raw.get("approved_models"))
    approved_models, model_policy_configured = _parse_approved_models(
        approved_raw, source=source, notes=notes
    )

    sev_raw = (
        aa_map.get("cve_min_severity")
        or aa_alt.get("cve_min_severity")
        or sec_map.get("cve_min_severity")
        or gov_map.get("cve_min_severity")
        or raw.get("cve_min_severity")
    )
    cve_min_severity = _parse_cve_severity(sev_raw, source=source, notes=notes)

    fixable_raw = _first_present(
        (aa_map, "cve_fixable_only"),
        (aa_alt, "cve_fixable_only"),
        (sec_map, "cve_fixable_only"),
        (gov_map, "cve_fixable_only"),
        (raw, "cve_fixable_only"),
    )
    cve_fixable_only = (
        fixable_raw if isinstance(fixable_raw, bool) else DEFAULT_CVE_FIXABLE_ONLY
    )

    secrets_raw = _first_present(
        (aa_map, "secrets"),
        (aa_alt, "secrets"),
        (aa_map, "artifact_analysis_secrets"),
        (sec_map, "artifact_analysis_secrets"),
        (raw, "artifact_analysis_secrets"),
    )
    artifact_analysis_secrets = (
        secrets_raw
        if isinstance(secrets_raw, bool)
        else DEFAULT_ARTIFACT_ANALYSIS_SECRETS
    )

    return GovernanceConfig(
        approved_models=approved_models,
        model_policy_configured=model_policy_configured,
        cve_min_severity=cve_min_severity,
        cve_fixable_only=cve_fixable_only,
        artifact_analysis_secrets=artifact_analysis_secrets,
    )


def model_policy_requirement(
    config: GovernanceConfig, *, config_dir: Path | None = None
) -> SourceRequirement:
    """Return the `source-status/v1` config requirement for `governance.approved_models`."""
    hub_yaml = (
        (config_dir / HUB_CONFIG_FILE)
        if config_dir is not None
        else Path(f"~/.agents-cli/{HUB_CONFIG_FILE}")
    )
    return SourceRequirement(
        kind="config",
        id="hub.yaml:governance.approved_models",
        label="Approved model patterns in hub.yaml",
        satisfied=config.model_policy_configured,
        who="self",
        self_serve=False,
        how=RequirementHow(
            command=f"$EDITOR {hub_yaml}  # add governance.approved_models patterns",
        ),
    )


def is_approved_model(
    model: str | None,
    config: GovernanceConfig | None = None,
) -> bool:
    """Whether `model` matches any approved pattern in `config` (False when unconfigured)."""
    if config is None or not config.model_policy_configured:
        return False
    if not isinstance(model, str):
        return False
    trimmed = model.strip()
    if not trimmed:
        return False
    candidates = {trimmed.lower(), _MODEL_PREFIX_RE.sub("", trimmed).lower()}
    for raw_pattern in config.approved_models:
        pat = raw_pattern.strip().lower()
        if not pat:
            continue
        for candidate in candidates:
            if candidate == pat or fnmatch.fnmatchcase(candidate, pat):
                return True
    return False


def unapproved_models(
    rows: Sequence[Mapping[str, Any]],
    config: GovernanceConfig | None = None,
) -> list[dict[str, str]]:
    """Return `[{agent, model}]` for rows whose `model` is outside configured policy."""
    if config is None or not config.model_policy_configured:
        return []
    seen: set[tuple[str, str]] = set()
    flagged: list[dict[str, str]] = []
    for row in rows:
        agent = row.get("agent")
        model = row.get("model")
        if not isinstance(agent, str) or not isinstance(model, str) or not model.strip():
            continue
        if is_approved_model(model, config):
            continue
        key = (agent, model.strip())
        if key in seen:
            continue
        seen.add(key)
        flagged.append({"agent": agent, "model": model.strip()})
    return sorted(flagged, key=lambda item: (item["model"], item["agent"]))


def detect_local_repo_model(repo_dir: Path) -> str | None:
    """Best-effort detection of the configured primary LLM model in `repo_dir`."""
    try:
        if not repo_dir.is_dir():
            return None
    except OSError:
        return None

    manifest_model, agent_dir_name = _model_from_manifest(repo_dir)
    if manifest_model:
        return manifest_model

    candidate_dirs = _candidate_agent_dirs(repo_dir, agent_dir_name)
    for directory in candidate_dirs:
        if model := _model_from_root_yaml(directory / "root_agent.yaml"):
            return model
        if model := _model_from_python(directory / "agent.py"):
            return model
        if model := _model_from_go(directory / "agent.go"):
            return model
        if model := _model_from_ts(directory / "agent.ts"):
            return model

    if model := _model_from_java(repo_dir):
        return model
    return _model_from_kotlin(repo_dir)


def enrich_local_row(row: dict[str, Any]) -> dict[str, Any]:
    """Populate `model` on a local repo `agents-list/v1` row when known."""
    if not _opt_str(row.get("model")):
        repo = _opt_str(row.get("repo"))
        if repo:
            model = detect_local_repo_model(Path(repo))
            if model:
                row["model"] = model
    return row


def enrich_record_row(
    row: dict[str, Any],
    raw: Mapping[str, Any],
    live: Any = None,
    *,
    local: bool = False,
) -> dict[str, Any]:
    """Populate `identity`, `registered`, and `model` on a catalog record row."""
    if not _opt_str(row.get("identity")):
        identity = (
            _opt_str(raw.get("identity"))
            or _opt_str(raw.get("service_account"))
            or _opt_str(raw.get("runtime_identity"))
            or _opt_str(getattr(live, "identity", None))
            or _opt_str(getattr(live, "service_account", None))
        )
        if identity:
            row["identity"] = identity

    if "registered" not in row and not local:
        if _opt_str(raw.get("entry")):
            row["registered"] = True
        elif target_supports(row.get("target"), "user_selectable"):
            row["registered"] = False

    if not _opt_str(row.get("model")):
        model = _opt_str(raw.get("model")) or _opt_str(getattr(live, "model", None))
        if model:
            row["model"] = model
    return row


def enrich_unlisted_row(
    row: dict[str, Any],
    deployment: Mapping[str, Any],
    live: Any = None,
) -> dict[str, Any]:
    """Populate `identity`, `registered`, and `model` on an unlisted deployment row."""
    if not _opt_str(row.get("identity")):
        identity = (
            _opt_str(deployment.get("identity"))
            or _opt_str(deployment.get("service_account"))
            or _opt_str(deployment.get("serviceAccount"))
            or _opt_str(getattr(live, "identity", None))
            or _opt_str(getattr(live, "service_account", None))
        )
        if identity:
            row["identity"] = identity

    if "registered" not in row:
        explicit = deployment.get("registered")
        row["registered"] = explicit if isinstance(explicit, bool) else False

    if not _opt_str(row.get("model")):
        model = _opt_str(deployment.get("model")) or _opt_str(
            getattr(live, "model", None)
        )
        if model:
            row["model"] = model
    return row


def enrich_registry_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Mark an Agent Registry row (`unlisted` or `registered, no record`) as registered."""
    out = dict(row)
    if "registered" not in out:
        out["registered"] = True
    return out


def enrich_extension_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Surface `identity` or `model` from extension `details` when not set directly."""
    out = dict(row)
    details = out.get("details")
    if not isinstance(details, Sequence) or isinstance(details, (str, bytes)):
        return out
    for item in details:
        if not isinstance(item, Mapping):
            continue
        label = _opt_str(item.get("label"))
        value = _opt_str(item.get("value"))
        if not label or not value:
            continue
        lowered = label.lower()
        if lowered in _IDENTITY_DETAIL_LABELS and not _opt_str(out.get("identity")):
            out["identity"] = value
        elif lowered == "model" and not _opt_str(out.get("model")):
            out["model"] = value
    return out


def _nested_mapping(parent: Mapping[str, Any], *keys: str) -> Mapping[str, Any]:
    cur: Mapping[str, Any] = parent
    for key in keys:
        nxt = cur.get(key)
        if not isinstance(nxt, Mapping):
            return {}
        cur = nxt
    return cur


def _first_present(*pairs: tuple[Mapping[str, Any], str]) -> Any:
    for mapping, key in pairs:
        if key in mapping:
            return mapping[key]
    return None


def _parse_approved_models(
    raw: Any,
    *,
    source: str,
    notes: list[str] | None,
) -> tuple[tuple[str, ...], bool]:
    if raw is None:
        return (), False
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        cleaned = tuple(
            item.strip() for item in raw if isinstance(item, str) and item.strip()
        )
        if len(cleaned) == len(raw):
            return cleaned, bool(cleaned)
    if notes is not None:
        notes.append(
            f"Ignored invalid approved_models in {source}: expected a list of model names or patterns."
        )
    return (), False


def parse_cve_severity_threshold(
    raw: Any,
    default: CveSeverityThreshold = DEFAULT_CVE_MIN_SEVERITY,
) -> CveSeverityThreshold:
    """Return a valid `CveSeverityThreshold` from `raw`, else `default`."""
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered == "critical":
            return "critical"
        if lowered == "high":
            return "high"
        if lowered == "medium":
            return "medium"
        if lowered == "low":
            return "low"
    return default


def _parse_cve_severity(
    raw: Any,
    *,
    source: str,
    notes: list[str] | None,
) -> CveSeverityThreshold:
    if raw is None:
        return DEFAULT_CVE_MIN_SEVERITY
    if isinstance(raw, str) and raw.strip().lower() in _VALID_CVE_THRESHOLDS:
        return parse_cve_severity_threshold(raw)
    if notes is not None:
        notes.append(
            f"Ignored invalid cve_min_severity in {source}: expected critical, high, medium, or low."
        )
    return DEFAULT_CVE_MIN_SEVERITY


def _read_bounded_text(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(_MAX_SOURCE_BYTES + 1)
        if len(data) > _MAX_SOURCE_BYTES:
            return None
        return data.decode("utf-8", errors="ignore")
    except OSError:
        return None


def _clean_model_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or "{{" in text or "}}" in text:
        return None
    return text


def _model_from_manifest(repo_dir: Path) -> tuple[str | None, str | None]:
    manifest_path = resolve_manifest_path(repo_dir)
    if manifest_path is None:
        return None, None
    text = _read_bounded_text(manifest_path)
    if text is None:
        return None, None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None, None
    if not isinstance(data, Mapping):
        return None, None
    agent_dir = _opt_str(data.get("agent_directory"))
    create_params = data.get("create_params")
    cp = create_params if isinstance(create_params, Mapping) else {}
    for candidate in (
        data.get("model"),
        data.get("default_model"),
        cp.get("model"),
        cp.get("default_model"),
    ):
        cleaned = _clean_model_value(candidate)
        if cleaned:
            return cleaned, agent_dir
    return None, agent_dir


def _candidate_agent_dirs(repo_dir: Path, agent_dir_name: str | None) -> list[Path]:
    candidates: list[Path] = []
    if agent_dir_name and agent_dir_name not in (".", ""):
        candidates.append(repo_dir / agent_dir_name)
    candidates.append(repo_dir)
    for subdir in ("app", "src"):
        candidate = repo_dir / subdir
        if candidate.is_dir() and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _model_from_root_yaml(path: Path) -> str | None:
    text = _read_bounded_text(path)
    if text is None:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if isinstance(data, Mapping):
        return _clean_model_value(data.get("model"))
    return None


def _model_from_python(path: Path) -> str | None:
    text = _read_bounded_text(path)
    if text is None:
        return None
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None

    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                val = _extract_str_expr(node.value, constants)
                if val:
                    constants[target.id] = val
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            val = _extract_str_expr(node.value, constants)
            if val:
                constants[node.target.id] = val

    skipped_subnodes: set[int] = set()
    internal = _internal_loader.load_internal()
    if internal is not None:
        resolved, skipped_subnodes = internal.extract_ast_model(
            tree,
            constants,
            extract_model_arg=_extract_model_arg,
            extract_str_expr=_extract_str_expr,
            call_name=_call_name,
        )
        if resolved:
            return resolved

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in skipped_subnodes:
            continue
        func_name = _call_name(node.func)
        if func_name not in _MODEL_CALL_NAMES:
            continue
        for kw in node.keywords:
            if kw.arg in ("model", "model_name", "llm"):
                resolved = _extract_model_arg(kw.value, constants)
                if resolved:
                    return resolved
        if func_name in _POSITIONAL_MODEL_CALL_NAMES and node.args:
            resolved = _extract_str_expr(node.args[0], constants)
            if resolved:
                return resolved

    for key in ("MODEL", "DEFAULT_MODEL", "model", "model_name"):
        if key in constants:
            return constants[key]
    return None


def _extract_model_arg(node: ast.AST, constants: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Call):
        for kw in node.keywords:
            if kw.arg in ("model", "model_name"):
                if val := _extract_str_expr(kw.value, constants):
                    return val
        if node.args:
            if val := _extract_str_expr(node.args[0], constants):
                return val
    return _extract_str_expr(node, constants)


def _extract_str_expr(node: ast.AST, constants: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _clean_model_value(node.value)
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if (
        isinstance(node, ast.Call)
        and _call_name(node.func) in ("get", "getenv")
        and len(node.args) >= 2
    ):
        return _extract_str_expr(node.args[1], constants)
    return None


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _model_from_go(path: Path) -> str | None:
    text = _read_bounded_text(path)
    if text is None:
        return None
    for pattern in (_GO_CONST_MODEL_RE, _GO_NEW_MODEL_RE):
        if match := pattern.search(text):
            if val := _clean_model_value(match.group(1)):
                return val
    return None


def _model_from_ts(path: Path) -> str | None:
    text = _read_bounded_text(path)
    if text is None:
        return None
    for pattern in (_TS_CONST_MODEL_RE, _TS_PROP_MODEL_RE):
        if match := pattern.search(text):
            if val := _clean_model_value(match.group(1)):
                return val
    return None


def _model_from_java(repo_dir: Path) -> str | None:
    java_root = repo_dir / "src" / "main" / "java"
    try:
        if not java_root.is_dir():
            return None
        agents = sorted(java_root.rglob("Agent.java"))
    except OSError:
        return None
    for agent_java in agents[:3]:
        text = _read_bounded_text(agent_java)
        if text is None:
            continue
        for pattern in (_JAVA_CONST_MODEL_RE, _JAVA_CALL_MODEL_RE):
            if match := pattern.search(text):
                if val := _clean_model_value(match.group(1)):
                    return val
    return None


def _model_from_kotlin(repo_dir: Path) -> str | None:
    kotlin_root = repo_dir / "src" / "main" / "kotlin"
    candidates: list[Path] = []
    try:
        if kotlin_root.is_dir():
            candidates.extend(sorted(kotlin_root.rglob("Agent.kt"))[:3])
    except OSError:
        pass
    root_kt = repo_dir / "Agent.kt"
    if root_kt.is_file() and root_kt not in candidates:
        candidates.append(root_kt)
    for agent_kt in candidates[:3]:
        text = _read_bounded_text(agent_kt)
        if text is None:
            continue
        for pattern in (_KOTLIN_CONST_MODEL_RE, _KOTLIN_GEMINI_MODEL_RE):
            if match := pattern.search(text):
                if val := _clean_model_value(match.group(1)):
                    return val
    return None


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
