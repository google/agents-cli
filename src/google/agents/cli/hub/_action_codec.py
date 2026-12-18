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

"""Pure wire-schema codec for extension actions (`actions-hook`, `agent-actions/v1`, `agent-action-result/v1`)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from google.agents.cli.hub.action_text import (
    CONTROL_CHARS,
    TextRule,
    parse_text_rule,
    value_problem,
)
from google.agents.cli.hub.brand import resolve_content_icon
from google.agents.cli.hub.runner import ParamError, id_param, name_param

AGENT_ACTIONS_SCHEMA = "agent-actions/v1"
ACTION_RESULT_SCHEMA = "agent-action-result/v1"
# What an action may report. The route maps each to an HTTP status.
OUTCOMES = (
    "ok",
    "refused",
    "not_found",
    "conflict",
    "needs_update",
    "bad_params",
    "failed",
)
# What an action does, for the glyph ACC draws beside it (03-hooks.md 3.9); a hook names one, never a glyph.
ICONS = (
    "open",
    "add",
    "start",
    "pause",
    "stop",
    "update",
    "end",
    "edit",
    "approve",
    "note",
)
# The one id an approval action has, so it can't stand for any other action.
APPROVAL_ACTION = "approve"
MAX_INFO_BLOCKS = 8
MAX_INFO_NOTES = 8
MAX_INFO_BLOCK_TEXT = 4000
MAX_WAITING = 50
MAX_WAITING_TITLE = 200
# The tool call's input as the extension shows it, and who started the run.
MAX_WAITING_DETAIL = 2000
MAX_WAITING_STARTED_BY = 254
MAX_FINISH_PARAMS = 11

_ACTION_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_PARAM_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_QUERY_PARAM = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_PRESENTATION_KINDS = ("dialog", "route")
_MAX_ROUTE_LENGTH = 64
# The modes whose entry header may show an action (03-hooks.md 3.1.2).
_ENTRIES = ("builder", "manager")
_TEXT_ONLY = ("max_length", "pattern", "placeholder", "hint")
# A param's label and each choice's: one short line the dialog shows as text.
_LABEL = TextRule(max_length=80)
_KINDS = ("action", "approval")
# `job`: a long action ACC runs as a job on the local hub, its events streamed (`job-event-v1`).
_RESULTS = ("state", "url", "info", "job")
_INFO_KEYS = ("title", "body", "blocks", "notes")
_INFO_BLOCK_KEYS = ("label", "text", "note")
# One line each: a title, a body paragraph, a block's label and note, a trailing note.
_INFO_TITLE = TextRule(max_length=120)
_INFO_LINE = TextRule(max_length=1000)
_INFO_NOTE = TextRule(max_length=500)
_INFO_LABEL = TextRule(max_length=80)
_DISABLED_HINT = TextRule(max_length=200)
_MAX_CALLBACK_PARAMS = 8
_BULK_CONFIRM = TextRule(max_length=600)
_BULK_DOING = TextRule(max_length=40)
_BULK_KEYS = ("confirm", "doing", "spent_usd", "budget_usd")
_DECISIONS = ("allow", "deny")
_WAITING_TEXT = {
    "title": TextRule(max_length=MAX_WAITING_TITLE),
    "detail": TextRule(max_length=MAX_WAITING_DETAIL),
    "started_by": TextRule(max_length=MAX_WAITING_STARTED_BY),
}
_WAITING_KEYS = ("id", "title", "since", "detail", "truncated", "started_by")


@dataclass(frozen=True)
class ActionParam:
    name: str
    required: bool
    choices: tuple[str, ...] = ()
    # Free text the person types (`"text": true`), else an id.
    text: TextRule | None = None
    # What the dialog calls the param and some of its choices; ACC falls back to the name and the choice.
    label: str | None = None
    labels: tuple[tuple[str, str], ...] = ()
    # Pick zero or more choices, sent as a comma-separated string.
    multi: bool = False
    # Initial value for the dialog (string, or tuple of choice ids when multi is true).
    default: str | tuple[str, ...] | None = None
    # Per-choice warning lines shown when that choice is picked.
    warnings: tuple[tuple[str, str], ...] = ()
    # Enable this field in the dialog only when sibling choice params hold listed values.
    enabled_when: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # One-line hint shown under the field while disabled by `enabled_when`.
    disabled_hint: str | None = None

    def wire(self) -> dict[str, Any]:
        body: dict[str, Any] = {"name": self.name, "required": self.required}
        if self.choices:
            body["choices"] = list(self.choices)
        if self.text is not None:
            body.update(self.text.wire())
        if self.label is not None:
            body["label"] = self.label
        if self.labels:
            body["labels"] = dict(self.labels)
        if self.multi:
            body["multi"] = True
        if self.default is not None:
            body["default"] = (
                list(self.default) if isinstance(self.default, tuple) else self.default
            )
        if self.warnings:
            body["warnings"] = dict(self.warnings)
        if self.enabled_when:
            body["enabled_when"] = {k: list(v) for k, v in self.enabled_when}
        if self.disabled_hint is not None:
            body["disabled_hint"] = self.disabled_hint
        return body

    def value_problem(self, value: str) -> str | None:
        """Why `value` doesn't fit this param, as a sentence that never repeats it."""
        if self.text is not None:
            problem = value_problem(value, self.text)
            return f"Parameter {self.name} {problem}" if problem else None
        if self.multi:
            parts = value.split(",")
            if not parts or any(not part for part in parts):
                return f"Parameter {self.name} must list choices from {', '.join(self.choices)}."
            unknown = [part for part in parts if part not in self.choices]
            if unknown:
                return f"Parameter {self.name} must be one or more of {', '.join(self.choices)}."
            if len(set(parts)) != len(parts):
                return f"Parameter {self.name} must not repeat a choice."
            return None
        if self.choices and value not in self.choices:
            return f"Parameter {self.name} must be one of {', '.join(self.choices)}."
        try:
            id_param(value, f"Parameter {self.name}")
        except ParamError as err:
            return str(err)
        return None


@dataclass(frozen=True)
class WaitingApproval:
    """One tool call an approval action answers: what ACC lists under Needs you."""

    id: str
    title: str
    # Seconds since the epoch.
    since: float
    # The tool call's input, cut by the extension when `truncated`.
    detail: str | None = None
    truncated: bool = False
    started_by: str | None = None

    def wire(self) -> dict[str, Any]:
        body: dict[str, Any] = {"id": self.id, "title": self.title, "since": self.since}
        if self.detail is not None:
            body["detail"] = self.detail
        if self.truncated:
            body["truncated"] = True
        if self.started_by is not None:
            body["started_by"] = self.started_by
        return body


@dataclass(frozen=True)
class ActionEntry:
    extension: str
    id: str
    title: str
    destructive: bool = False
    # What the UI asks before it calls a destructive action.
    confirm: str | None = None
    # `url` when the result carries a link to show or open, else `state`.
    result: str = "state"
    # With `result` url: open in the same tab instead of a new tab.
    same_tab: bool = False
    params: tuple[ActionParam, ...] = ()
    # The hook allows it on the team instance (`"remote": true`); core keeps it off the wire.
    remote: bool = False
    # The hook marks it the row's main action (`"primary": true`); `AgentActions` keeps the first.
    primary: bool = False
    # `approval` for one that answers the tool calls in `waiting`.
    kind: str = "action"
    waiting: tuple[WaitingApproval, ...] = ()
    # The mode whose entry shows it in its header (`builder` or `manager`), on a group row.
    entry: str | None = None
    # One of ICONS: what the action does, for its glyph; ACC picks one from `result` and `destructive` without it.
    icon: str | None = None
    # Declarative icon mark (`symbol:<name>` or resolved `/brand/extensions/...` URL) for option pickers.
    mark: str | None = None
    # With `result` info: the dialog's content, as checked by `_parse_info`.
    info: dict[str, Any] | None = None
    # With `entry` manager: the wording and figures for picking it on several agents (`_parse_bulk`).
    bulk: dict[str, Any] | None = None
    # How ACC presents the action before running it (`dialog` or `route`).
    presentation: dict[str, Any] | None = None

    def wire(self, *, primary: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "extension": self.extension,
            "id": self.id,
            "title": self.title,
            "destructive": self.destructive,
            "result": self.result,
            "params": [p.wire() for p in self.params],
        }
        if self.confirm:
            body["confirm"] = self.confirm
        if self.same_tab:
            body["same_tab"] = True
        if primary:
            body["primary"] = True
        if self.entry:
            body["entry"] = self.entry
        if self.icon:
            body["icon"] = self.icon
        if self.mark:
            body["mark"] = self.mark
        if self.info is not None:
            body["info"] = self.info
        if self.bulk is not None:
            body["bulk"] = self.bulk
        if self.presentation is not None:
            body["presentation"] = self.presentation
        if self.kind == "approval":
            body["kind"] = self.kind
            body["waiting"] = [w.wire() for w in self.waiting]
        return body


@dataclass(frozen=True)
class AgentActions:
    agent: str
    actions: tuple[ActionEntry, ...]
    notes: tuple[str, ...]

    def document(self) -> dict[str, Any]:
        """As `agent-actions/v1`, with the row's one primary action: the first listed one marked so."""
        marked = [a for a in self.actions if a.primary]
        first = marked[0] if marked else None
        # Picked here, after the team instance dropped what it doesn't run, so the first remaining one wins.
        later = [
            f"Action {a.id} of extension {a.extension} is not primary: "
            f"action {first.id} already is."
            for a in marked[1:]
            if first is not None
        ]
        return {
            "schema": AGENT_ACTIONS_SCHEMA,
            "agent": self.agent,
            "actions": [a.wire(primary=a is first) for a in self.actions],
            "notes": [*self.notes, *later],
        }

    def find(self, action_id: str) -> ActionEntry | None:
        """The first extension's action with this id: the allow-list for a run."""
        return next((a for a in self.actions if a.id == action_id), None)


def parse_cli_params(raw: Sequence[str]) -> dict[str, str]:
    """Parse `--param NAME=VALUE` CLI flags into a key-value dict."""
    params: dict[str, str] = {}
    for item in raw:
        key, sep, value = item.partition("=")
        if not sep or not key or not value:
            raise ValueError(f"--param must be NAME=VALUE, not {item!r}.")
        params[key] = value
    return params


def parse_entries(
    extension: str,
    printed: Any,
    *,
    ext_root: Path | None = None,
) -> tuple[list[ActionEntry], list[str]]:
    """Parse one extension's `actions-hook` JSON into `(entries, notes)`."""
    if not isinstance(printed, list):
        return (
            [],
            [
                f"Skipped the actions of extension {extension}: expected a list of actions."
            ],
        )
    entries: list[ActionEntry] = []
    notes: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(printed):
        entry, problem = _parse_entry(
            extension, raw, seen, ext_root=ext_root, notes=notes
        )
        if entry is None:
            notes.append(f"Skipped action {index} of extension {extension}: {problem}")
            continue
        seen.add(entry.id)
        entries.append(entry)
    return entries, notes


def approval_gone(entry: ActionEntry, params: Mapping[str, str]) -> bool:
    """Whether an approval action is asked to answer an approval it no longer lists."""
    value = params.get("approval")
    return (
        entry.kind == "approval"
        and value is not None
        and all(w.id != value for w in entry.waiting)
    )


def param_problem(entry: ActionEntry, params: Mapping[str, str]) -> str | None:
    """Why `params` do not fit what the list says the action takes, if they do not."""
    allowed = {p.name for p in entry.params}
    unknown = sorted(set(params) - allowed)
    if unknown:
        return (
            f"Action {entry.id} takes {', '.join(sorted(allowed)) or 'no parameters'}, "
            f"not {', '.join(unknown)}."
        )
    for param in entry.params:
        value = params.get(param.name)
        if value is None:
            if param.required:
                return f"Action {entry.id} needs the parameter {param.name}."
            continue
        problem = param.value_problem(value)
        if problem:
            return problem
    return None


def outcome_problem(printed: Any) -> str | None:
    """Why a hook's `agent-action-result` JSON breaks the contract, or None."""
    if not isinstance(printed, dict):
        return "its hook did not print an object."
    if printed.get("outcome") not in OUTCOMES:
        return f"its hook's outcome must be one of {', '.join(OUTCOMES)}."
    if not isinstance(printed.get("message"), str):
        return "its hook printed no message."
    if not isinstance(printed.get("notice", ""), str):
        return "its hook's notice must be text."
    url = printed.get("url")
    if url is not None and not (
        isinstance(url, str) and url.startswith(("http://", "https://"))
    ):
        return "its hook's url must be an http or https URL."
    if "callback" in printed and printed["callback"] is not None:
        return _callback_problem(printed["callback"], printed)
    return None


def validate_finish_params(params: Mapping[str, str]) -> tuple[list[str], str | None]:
    """Validate OAuth callback finish params and build `--param=K=V` flags."""
    state = params.get("state", "")
    code = params.get("code", "")
    if not state or not code or len(params) > MAX_FINISH_PARAMS:
        return [], "Callback finish needs state and code parameters."
    validated: list[str] = []
    ordered = [
        "state",
        "code",
        *(k for k in sorted(params) if k not in ("state", "code")),
    ]
    for key in ordered:
        value = params[key]
        if not _PARAM_NAME.fullmatch(key):
            return [], f"Invalid param name {key!r}."
        problem = value_problem(value)
        if problem:
            return [], f"param {key} {problem}"
        validated.append(f"--param={key}={value}")
    return validated, None


def is_google_auth_origin(url: str) -> bool:
    """Whether `url` points strictly at `https://accounts.google.com`."""
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc == "accounts.google.com"
        and parts.username is None
        and parts.password is None
    )


def _resolve_mark(
    raw_mark: Any,
    extension: str,
    action_id: str,
    ext_root: Path | None,
    notes: list[str],
) -> str | None:
    if raw_mark is None:
        return None
    return resolve_content_icon(
        raw_mark,
        extension,
        ext_root,
        notes,
        f"Action {action_id} of extension {extension}",
    )


def _parse_entry(
    extension: str,
    raw: Any,
    seen: set[str],
    *,
    ext_root: Path | None = None,
    notes: list[str] | None = None,
) -> tuple[ActionEntry | None, str]:
    if not isinstance(raw, dict):
        return None, "expected an object."
    for key in ("id", "title"):
        if not isinstance(raw.get(key), str) or not raw[key]:
            return None, f"{key} must be a non-empty string."
    if not _ACTION_ID.fullmatch(raw["id"]):
        return (
            None,
            "id must be kebab-case (lowercase letters, digits and single hyphens).",
        )
    if raw["id"] in seen:
        return None, f"id {raw['id']} is used twice."
    for flag in ("remote", "primary", "same_tab"):
        if not isinstance(raw.get(flag, False), bool):
            return None, f"{flag} must be true or false."
    result = raw.get("result", "state")
    if result not in _RESULTS:
        return None, f"result must be {', '.join(_RESULTS[:-1])} or {_RESULTS[-1]}."
    same_tab = raw.get("same_tab", False)
    if same_tab and result != "url":
        return None, "same_tab needs result url."
    entry = raw.get("entry")
    if entry is not None and entry not in _ENTRIES:
        return None, f"entry must be {' or '.join(_ENTRIES)}."
    icon = raw.get("icon")
    if icon is not None and icon not in ICONS:
        return None, f"icon must be one of {', '.join(ICONS)}."
    raw_mark = raw.get("mark")
    mark_notes: list[str] = []
    mark = _resolve_mark(raw_mark, extension, raw["id"], ext_root, mark_notes)
    if result == "job" and (raw.get("remote", False) or raw.get("destructive", False)):
        return None, "a job action runs on the local hub only and is not destructive."
    params = []
    for item in raw.get("params") or []:
        param, problem = _parse_param(item)
        if param is None:
            return None, problem
        params.append(param)
    by_name = {p.name: p for p in params}
    for param in params:
        for dep, vals in param.enabled_when:
            if dep == param.name:
                return None, f"param {param.name}: enabled_when cannot name itself."
            target = by_name.get(dep)
            if target is None or not target.choices or target.multi:
                return None, (
                    f"param {param.name}: enabled_when {dep} must be a single-choice param."
                )
            if any(v not in target.choices for v in vals):
                return None, (
                    f"param {param.name}: enabled_when {dep} values must be in its choices."
                )
    kind = raw.get("kind", "action")
    if kind not in _KINDS:
        return None, "kind must be action or approval."
    waiting: tuple[WaitingApproval, ...] = ()
    if kind == "approval":
        waiting, problem = _parse_waiting(raw.get("waiting"))
        problem = problem or _approval_problem(raw, params, waiting)
        if problem:
            return None, problem
    elif "waiting" in raw:
        return None, 'only an approval action lists waiting ("kind": "approval").'
    info, problem = _parse_info(raw, params)
    if problem:
        return None, problem
    bulk, problem = _parse_bulk(raw, entry)
    if problem:
        return None, problem
    presentation, problem = _parse_presentation(raw)
    if problem:
        return None, problem
    confirm = raw.get("confirm")
    if notes is not None and mark_notes:
        notes.extend(mark_notes)
    return (
        ActionEntry(
            extension=extension,
            id=raw["id"],
            title=raw["title"],
            destructive=bool(raw.get("destructive", False)),
            confirm=confirm if isinstance(confirm, str) and confirm else None,
            result=result,
            same_tab=same_tab,
            params=tuple(params),
            remote=raw.get("remote", False),
            primary=raw.get("primary", False),
            kind=kind,
            waiting=waiting,
            entry=entry,
            icon=icon,
            mark=mark,
            info=info,
            bulk=bulk,
            presentation=presentation,
        ),
        "",
    )


def _parse_param(item: Any) -> tuple[ActionParam | None, str]:
    if not isinstance(item, dict) or not _PARAM_NAME.fullmatch(str(item.get("name"))):
        return None, "each param needs a name of lowercase letters, digits and '_'."
    name = item["name"]
    text = item.get("text", False)
    if not isinstance(text, bool):
        return None, f"param {name}: text must be true or false."
    choices = item.get("choices")
    rule = None
    if text:
        if "choices" in item:
            return None, f"param {name} takes text or choices, not both."
        try:
            rule = parse_text_rule(item)
        except ValueError as err:
            return None, f"param {name}: {err}"
    elif any(key in item for key in _TEXT_ONLY):
        return None, (
            f'param {name}: max_length, pattern, placeholder and hint need "text": true.'
        )
    kept = (
        tuple(c for c in choices if isinstance(c, str))
        if isinstance(choices, list)
        else ()
    )
    multi = item.get("multi", False)
    if not isinstance(multi, bool):
        return None, f"param {name}: multi must be true or false."
    if multi and not kept:
        return None, f"param {name}: multi needs choices."
    if multi and any("," in c for c in kept):
        return None, f"param {name}: multi choices must not contain commas."
    label = item.get("label")
    if label is not None and not _is_label(label):
        return None, f"param {name}: label must be one line of 1 to 80 characters."
    labels = item.get("labels", {})
    if labels and not kept:
        return None, f"param {name}: labels need choices."
    if not isinstance(labels, dict) or not all(
        key in kept and _is_label(text) for key, text in labels.items()
    ):
        return None, (
            f"param {name}: labels must map some of its choices to one line of "
            "1 to 80 characters each."
        )
    warnings = item.get("warnings", {})
    if warnings and not kept:
        return None, f"param {name}: warnings need choices."
    if not isinstance(warnings, dict) or not all(
        key in kept and _is_line(text, _INFO_NOTE) for key, text in warnings.items()
    ):
        return None, (
            f"param {name}: warnings must map some of its choices to one line of "
            f"1 to {_INFO_NOTE.max_length} characters each."
        )
    default_value: str | tuple[str, ...] | None = None
    if "default" in item:
        raw_default = item["default"]
        if multi:
            if not isinstance(raw_default, list) or not all(
                isinstance(v, str) and v in kept for v in raw_default
            ):
                return None, (
                    f"param {name}: default for multi must be a list of its choices."
                )
            default_value = tuple(dict.fromkeys(str(v) for v in raw_default))
        elif kept:
            if not isinstance(raw_default, str) or raw_default not in kept:
                return None, f"param {name}: default must be one of its choices."
            default_value = raw_default
        elif rule is not None:
            if not isinstance(raw_default, str) or value_problem(raw_default, rule):
                return None, f"param {name}: default must fit its text rule."
            default_value = raw_default
        else:
            return None, f"param {name}: default needs choices or text."
    enabled_when_raw = item.get("enabled_when")
    enabled_when: tuple[tuple[str, tuple[str, ...]], ...] = ()
    if enabled_when_raw is not None:
        if bool(item.get("required", False)):
            return None, f"param {name}: enabled_when cannot be used with required."
        if (
            not isinstance(enabled_when_raw, dict)
            or not enabled_when_raw
            or not all(
                isinstance(dep, str)
                and _PARAM_NAME.fullmatch(dep)
                and isinstance(vals, list)
                and vals
                and all(isinstance(v, str) and v for v in vals)
                for dep, vals in enabled_when_raw.items()
            )
        ):
            return None, (
                f"param {name}: enabled_when must map param names to non-empty choice lists."
            )
        enabled_when = tuple((dep, tuple(vals)) for dep, vals in enabled_when_raw.items())
    disabled_hint = item.get("disabled_hint")
    if disabled_hint is not None:
        if not enabled_when:
            return None, f"param {name}: disabled_hint needs enabled_when."
        if not _is_line(disabled_hint, _DISABLED_HINT):
            return None, (
                f"param {name}: disabled_hint must be one line of 1 to "
                f"{_DISABLED_HINT.max_length} characters."
            )
    return (
        ActionParam(
            name,
            bool(item.get("required", False)),
            kept,
            rule,
            label,
            tuple((c, labels[c]) for c in kept if c in labels),
            multi,
            default_value,
            tuple((c, warnings[c]) for c in kept if c in warnings),
            enabled_when,
            disabled_hint,
        ),
        "",
    )


def _parse_waiting(raw: Any) -> tuple[tuple[WaitingApproval, ...], str]:
    """An approval action's `waiting` list, or why it doesn't fit."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_WAITING:
        return (), f"waiting must list 1 to {MAX_WAITING} approvals."
    found: list[WaitingApproval] = []
    for index, item in enumerate(raw):
        waiting, problem = _parse_one_waiting(item)
        if waiting is None:
            return (), f"waiting {index}{problem}"
        if any(w.id == waiting.id for w in found):
            return (), f"waiting lists approval {waiting.id} twice."
        found.append(waiting)
    return tuple(found), ""


def _parse_one_waiting(item: Any) -> tuple[WaitingApproval | None, str]:
    """One waiting tool call, or why it doesn't fit (after its index)."""
    if (
        not isinstance(item, dict)
        or not {"id", "title", "since"} <= set(item)
        or not set(item) <= set(_WAITING_KEYS)
    ):
        return (
            None,
            " takes id, title and since, and optionally detail, truncated and started_by.",
        )
    approval = item["id"] if isinstance(item["id"], str) else ""
    try:
        id_param(approval, "id")
    except ParamError as err:
        return None, f": {err}"
    text: dict[str, str] = {}
    for key, rule in _WAITING_TEXT.items():
        value = item.get(key)
        if value is None and key != "title":
            continue
        if not isinstance(value, str):
            return None, f": {key} must be a string."
        problem = value_problem(value, rule)
        if problem:
            return None, f": {key} {problem}"
        text[key] = value
    since = item["since"]
    if isinstance(since, bool) or not isinstance(since, (int, float)) or since < 0:
        return None, ": since must be seconds since the epoch."
    truncated = item.get("truncated", False)
    if not isinstance(truncated, bool):
        return None, ": truncated must be true or false."
    return (
        WaitingApproval(
            approval,
            text["title"],
            since,
            detail=text.get("detail"),
            truncated=truncated,
            started_by=text.get("started_by"),
        ),
        "",
    )


def _approval_problem(
    raw: Mapping[str, Any],
    params: Sequence[ActionParam],
    waiting: Sequence[WaitingApproval],
) -> str | None:
    """Why an approval action is off its one shape, or None.

    It may be offered on a row the person doesn't own, so it must not be able to
    stand for anything else: no deletion, no link, no other input.
    """
    if raw["id"] != APPROVAL_ACTION:
        return f"an approval action's id is {APPROVAL_ACTION}."
    if raw.get("destructive", False) or raw.get("confirm"):
        return "an approval action is not destructive and asks nothing first."
    if raw.get("primary", False):
        return "an approval action is not primary."
    if raw.get("result", "state") != "state":
        return "an approval action's result is state."
    named = {p.name: p for p in params}
    if len(params) != 2 or set(named) != {"approval", "decision"}:
        return "an approval action takes exactly the params approval and decision."
    pick, decision = named["approval"], named["decision"]
    if not (pick.required and decision.required):
        return "an approval action's params approval and decision are required."
    if pick.text is not None or sorted(pick.choices) != sorted(w.id for w in waiting):
        return "an approval action's approval's choices must be the ids in waiting."
    choices = decision.choices
    if (
        decision.text is not None
        or not choices
        or len(set(choices)) != len(choices)
        or not set(choices) <= set(_DECISIONS)
    ):
        return "an approval action's decision's choices must be allow, deny or both."
    return None


def _parse_info(
    raw: Mapping[str, Any], params: Sequence[ActionParam]
) -> tuple[dict[str, Any] | None, str]:
    """An info action's dialog content as it goes on the wire, or why it doesn't fit."""
    if raw.get("result") != "info":
        return None, "only an info action takes info." if "info" in raw else ""
    if "info" not in raw:
        return None, "an info action needs info."
    if raw.get("destructive", False) or raw.get("confirm") or params:
        return None, "an info action runs nothing: no params, and not destructive."
    info = raw["info"]
    if not isinstance(info, dict):
        return None, "info must be an object."
    if not {"title", "blocks"} <= set(info) or not set(info) <= set(_INFO_KEYS):
        return None, "info takes title and blocks, and optionally body and notes."
    body: dict[str, Any] = {}
    for key, rule in (("title", _INFO_TITLE), ("body", _INFO_LINE)):
        if key in info:
            if not _is_line(info[key], rule):
                return (
                    None,
                    f"info {key} must be one line of at most {rule.max_length} characters.",
                )
            body[key] = info[key]
    blocks = info["blocks"]
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= MAX_INFO_BLOCKS:
        return None, f"info blocks must list 1 to {MAX_INFO_BLOCKS} blocks."
    body["blocks"] = []
    for index, block in enumerate(blocks):
        parsed_block, problem = _parse_info_block(block)
        if parsed_block is None:
            return None, f"info block {index} {problem}"
        body["blocks"].append(parsed_block)
    notes = info.get("notes", [])
    if not isinstance(notes, list) or len(notes) > MAX_INFO_NOTES:
        return None, f"info notes must be a list of at most {MAX_INFO_NOTES} lines."
    for index, note in enumerate(notes):
        if not _is_line(note, _INFO_NOTE):
            return (
                None,
                f"info note {index} must be one line of at most {_INFO_NOTE.max_length} characters.",
            )
    if "notes" in info:
        body["notes"] = list(notes)
    return body, ""


def _parse_info_block(block: Any) -> tuple[dict[str, Any] | None, str]:
    """One info block as a dict, or why it is off its shape (after its index)."""
    if (
        not isinstance(block, dict)
        or not {"label", "text"} <= set(block)
        or not set(block) <= set(_INFO_BLOCK_KEYS)
    ):
        return None, "takes label and text, and optionally note."
    if not _is_line(block["label"], _INFO_LABEL):
        return (
            None,
            f"label must be one line of at most {_INFO_LABEL.max_length} characters.",
        )
    text = block["text"]
    # Copy puts the text in a terminal: only line breaks may be control characters.
    if (
        not isinstance(text, str)
        or not text
        or len(text) > MAX_INFO_BLOCK_TEXT
        or CONTROL_CHARS.search(text.replace("\n", ""))
    ):
        return (
            None,
            f"text must be 1 to {MAX_INFO_BLOCK_TEXT} characters, with no control "
            "characters but line breaks.",
        )
    if "note" in block and not _is_line(block["note"], _INFO_NOTE):
        return (
            None,
            f"note must be one line of at most {_INFO_NOTE.max_length} characters.",
        )
    return dict(block), ""


def _parse_bulk(
    raw: Mapping[str, Any], entry: str | None
) -> tuple[dict[str, Any] | None, str]:
    """An action's bulk wording and figures as they go on the wire, or why they don't fit."""
    if "bulk" not in raw:
        return None, ""
    if entry != "manager":
        return None, 'bulk needs entry manager ("entry": "manager").'
    if raw.get("kind", "action") == "approval" or raw.get("result") == "info":
        return None, "bulk is not for an approval or an info action."
    bulk = raw["bulk"]
    if not isinstance(bulk, dict):
        return None, "bulk must be an object."
    if "confirm" not in bulk or not set(bulk) <= set(_BULK_KEYS):
        return (
            None,
            "bulk takes confirm, and optionally doing, spent_usd and budget_usd.",
        )
    if not _is_line(bulk["confirm"], _BULK_CONFIRM):
        return (
            None,
            f"bulk confirm must be one line of at most {_BULK_CONFIRM.max_length} characters.",
        )
    if "doing" in bulk and not _is_line(bulk["doing"], _BULK_DOING):
        return (
            None,
            f"bulk doing must be one line of at most {_BULK_DOING.max_length} characters.",
        )
    for key in ("spent_usd", "budget_usd"):
        if key in bulk:
            value = bulk[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                return None, f"bulk {key} must be a number, 0 or more."
    return dict(bulk), ""


def _parse_presentation(raw: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Validate optional `presentation` object (`dialog` or `route` with optional `param_map`)."""
    if "presentation" not in raw or raw["presentation"] is None:
        return None, ""
    pres = raw["presentation"]
    if not isinstance(pres, dict):
        return None, "presentation must be an object."
    kind = pres.get("kind")
    if kind not in _PRESENTATION_KINDS:
        return None, f"presentation kind must be {' or '.join(_PRESENTATION_KINDS)}."
    if kind == "dialog":
        if set(pres) != {"kind"}:
            return None, "dialog presentation takes only kind."
        return {"kind": "dialog"}, ""
    if not set(pres) <= {"kind", "route", "param_map"}:
        return None, "route presentation takes kind, route, and optional param_map."
    route = pres.get("route")
    if (
        not isinstance(route, str)
        or not route
        or len(route) > _MAX_ROUTE_LENGTH
        or not _ACTION_ID.fullmatch(route)
    ):
        return (
            None,
            f"presentation route must be kebab-case of at most {_MAX_ROUTE_LENGTH} characters.",
        )
    out: dict[str, Any] = {"kind": "route", "route": route}
    if "param_map" in pres:
        param_map = pres["param_map"]
        if not isinstance(param_map, dict) or not all(
            isinstance(k, str)
            and _PARAM_NAME.fullmatch(k)
            and isinstance(v, str)
            and _QUERY_PARAM.fullmatch(v)
            for k, v in param_map.items()
        ):
            return (
                None,
                "presentation param_map must map snake_case param names to query param names.",
            )
        out["param_map"] = dict(param_map)
    return out, ""


def _callback_problem(callback: Any, printed: Mapping[str, Any]) -> str | None:
    url = printed.get("url")
    if (
        printed.get("outcome") != "ok"
        or not isinstance(url, str)
        or not is_google_auth_origin(url)
    ):
        return "its hook's callback needs an ok outcome and a Google auth url."
    if not isinstance(callback, dict) or not set(callback) <= {"agent", "params"}:
        return "its hook's callback must take only agent and params."
    if "agent" in callback:
        agent = callback["agent"]
        if not isinstance(agent, str):
            return "its hook's callback agent must be text."
        try:
            name_param(agent, "callback.agent")
        except ParamError as err:
            return str(err)
    if "params" in callback:
        params = callback["params"]
        if not isinstance(params, dict) or len(params) > _MAX_CALLBACK_PARAMS:
            return f"its hook's callback params must map at most {_MAX_CALLBACK_PARAMS} values."
        for key, value in params.items():
            if (
                not isinstance(key, str)
                or not _PARAM_NAME.fullmatch(key)
                or key in ("state", "code", "agent")
            ):
                return "its hook's callback param names must be non-reserved snake_case."
            if not isinstance(value, str) or value_problem(value):
                return f"its hook's callback param {key} must be valid text."
    return None


def _is_label(value: Any) -> bool:
    return isinstance(value, str) and value_problem(value, _LABEL) is None


def _is_line(value: Any, rule: TextRule) -> bool:
    return isinstance(value, str) and value_problem(value, rule) is None
