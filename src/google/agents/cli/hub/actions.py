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

"""Extension action policy: listing, running, and OAuth callback finishing.

An extension offers actions by contributing `hub.<name>.actions`. Policy sits
behind three atomic entry points parameterized by an explicit `ActionContext`
(constructed once at CLI or host boundaries, never read from ambient env inside
policy):

- `list_actions`: runs applicable hooks, parses entries via `_action_codec`, and
  applies team-instance filtering (`"remote": true`) when `ctx.remote` is True.
- `run_action`: enforces the full security sequence atomically: remote target +
  `--pass-id-token` + live ID token gate, fresh listing via the appropriate
  hook, non-remote refusal before remote-only filtering, info/approval/param
  rules, remote `--confirmed` check for destructive actions, hook execution, and
  outcome + `same_tab` Google-auth origin validation.
- `finish_oauth_callback`: enforces the same remote + ID-token gate, validates
  callback parameters, and forwards `hub <ext> actions finish`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.agents.cli._credentials import ID_TOKEN_ENV, ID_TOKEN_EXTENSIONS_ENV
from google.agents.cli.extension._hook_dispatch import (
    ACTION_INPUT_ENV,
    HookRunner,
    HookTimeout,
    hook_owner_problem,
    hook_runner,
    stream_extension_hook,
)
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub import owners
from google.agents.cli.hub._action_codec import (
    ACTION_RESULT_SCHEMA,
    AGENT_ACTIONS_SCHEMA,
    ActionEntry,
    AgentActions,
    approval_gone,
    is_google_auth_origin,
    outcome_problem,
    param_problem,
    parse_entries,
    validate_finish_params,
)
from google.agents.cli.hub.host_policy import ENV_HOST
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.runner import name_param

# The listing is a read and stays quick; an action may wake, suspend or delete.
LIST_TIMEOUT_SECONDS = 20
# One CLI call lists every extension, then runs one action, and the hub stops the
# whole call at CLI_TIMEOUT_SECONDS (120): three slow listings plus a run still fit.
RUN_TIMEOUT_SECONDS = 45
_LOCAL_ONLY = "A job action runs only on the local hub."
_EXT_LOCAL_ONLY = "Extension actions run only on the local hub."

__all__ = [
    "ACTION_INPUT_ENV",
    "ACTION_RESULT_SCHEMA",
    "AGENT_ACTIONS_SCHEMA",
    "LIST_TIMEOUT_SECONDS",
    "RUN_TIMEOUT_SECONDS",
    "ActionContext",
    "HookRunner",
    "finish_oauth_callback",
    "list_actions",
    "list_extension_actions",
    "remote_action_extensions",
    "run_action",
    "run_extension_action",
    "run_job_action",
    "try_extension_fast_path",
    "try_fast_path",
]


@dataclass(frozen=True)
class ActionContext:
    """Explicit policy context: local vs team instance, opted-in extensions, live ID token."""

    remote: bool = False
    id_token_extensions: frozenset[str] = frozenset()
    has_id_token: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ActionContext:
        """Build an `ActionContext` once from process environment (or an explicit mapping)."""
        source = os.environ if env is None else env
        listed = source.get(ID_TOKEN_EXTENSIONS_ENV, "")
        opted_in = frozenset(name.strip() for name in listed.split(",") if name.strip())
        return cls(
            remote=source.get(ENV_HOST) == "remote",
            id_token_extensions=opted_in,
            has_id_token=bool(source.get(ID_TOKEN_ENV)),
        )


def try_fast_path(
    agent: str,
    specs: Sequence[ExtensionSpec],
    *,
    target: str | None,
    fleet: str | None,
    ctx: ActionContext,
) -> dict[str, Any] | None:
    """`agent-actions/v1` answered without running a hook, else None."""
    early, _ = _early_actions(agent, specs, target=target, fleet=fleet, ctx=ctx)
    return early.document() if early is not None else None


def try_extension_fast_path(
    extension: str,
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext,
) -> dict[str, Any] | None:
    """Extension-scoped `agent-actions/v1` answered without running a hook, else None."""
    if ctx.remote:
        return AgentActions(extension, (), (_EXT_LOCAL_ONLY,)).document()
    if owners.user_hook_extension(extension, specs, ("actions",)) is None:
        return AgentActions(extension, (), ()).document()
    return None


def list_extension_actions(
    extension: str,
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext | None = None,
    run_hook: HookRunner | None = None,
) -> dict[str, Any]:
    """List an extension's own local-only actions (`--scope extension`) as `agent-actions/v1`."""
    resolved = ActionContext() if ctx is None else ctx
    early = try_extension_fast_path(extension, specs, ctx=resolved)
    if early is not None:
        return early
    spec = owners.user_hook_extension(extension, specs, ("actions",))
    hook = _extension_action_runner() if run_hook is None else run_hook
    return _run_extension_listed_hook(
        extension, hook, ext_root=spec.root if spec is not None else None
    ).document()


def run_extension_action(
    extension: str,
    action_id: str,
    params: Mapping[str, str],
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext,
    confirmed: bool = False,
    run_hook: HookRunner | None = None,
) -> dict[str, Any]:
    """Run one of an extension's own actions (`--scope extension`) locally only."""
    if ctx.remote:
        return _result(extension, extension, action_id, "refused", _EXT_LOCAL_ONLY)
    spec = owners.user_hook_extension(extension, specs, ("actions",))
    if spec is None:
        return _result(
            extension,
            None,
            action_id,
            "unknown_action",
            f"Extension {extension} has no action {action_id}. Offered: none.",
        )
    hook = _extension_action_runner() if run_hook is None else run_hook
    listed = _run_extension_listed_hook(extension, hook, ext_root=spec.root)
    entry = listed.find(action_id)
    if entry is None:
        return _result(
            extension,
            None,
            action_id,
            "unknown_action",
            f"Extension {extension} has no action {action_id}. Offered: "
            f"{', '.join(a.id for a in listed.actions) or 'none'}.",
        )
    if entry.result == "info":
        return _result(
            extension,
            entry.extension,
            action_id,
            "bad_params",
            f"Action {action_id} shows information and runs nothing.",
        )
    if entry.result == "job":
        return _result(
            extension,
            entry.extension,
            action_id,
            "bad_params",
            f"Action {action_id} is a job action and cannot run synchronously.",
        )
    problem = param_problem(entry, params)
    if problem:
        return _result(extension, entry.extension, action_id, "bad_params", problem)
    if (entry.destructive or entry.confirm) and not confirmed:
        return _result(
            extension,
            entry.extension,
            action_id,
            "bad_params",
            f"Action {action_id} requires confirmation before running.",
        )
    args = [
        "hub",
        extension,
        "actions",
        "run",
        action_id,
        "--scope",
        "extension",
        *(f"--param={k}={v}" for k, v in sorted(params.items())),
        *(["--confirmed"] if confirmed else []),
        "--json",
    ]
    printed = hook(args)
    if isinstance(printed, str):
        outcome = "timeout" if isinstance(printed, HookTimeout) else "failed"
        return _result(extension, entry.extension, action_id, outcome, printed)
    problem = outcome_problem(printed)
    if problem:
        return _result(extension, entry.extension, action_id, "failed", problem)
    fields = {
        k: v
        for k, v in printed.items()
        if k in ("url", "state", "one_time", "notice", "callback")
    }
    return _result(
        extension,
        entry.extension,
        action_id,
        printed["outcome"],
        printed["message"],
        **fields,
    )


def _run_extension_listed_hook(
    extension: str, run_hook: HookRunner, *, ext_root: Any = None
) -> AgentActions:
    printed = run_hook(["hub", extension, "actions", "--scope", "extension", "--json"])
    if isinstance(printed, str):
        return AgentActions(
            extension,
            (),
            (f"Skipped the actions of extension {extension}: {printed}",),
        )
    entries, notes = parse_entries(extension, printed, ext_root=ext_root)
    return AgentActions(extension, tuple(entries), tuple(notes))


def _extension_action_runner() -> HookRunner:
    # Extension-scoped actions stay strictly local: user-scope extensions only, no ID token forwarded.
    return hook_runner(user_scope=True, id_token=False, timeout=_action_timeout)


def list_actions(
    agent: str,
    specs: Sequence[ExtensionSpec],
    *,
    target: str | None = None,
    fleet: str | None = None,
    ctx: ActionContext | None = None,
    run_hook: HookRunner | None = None,
) -> dict[str, Any]:
    """List an agent's extension actions as an `agent-actions/v1` document."""
    resolved = ActionContext() if ctx is None else ctx
    early, hooked = _early_actions(agent, specs, target=target, fleet=fleet, ctx=resolved)
    if early is not None:
        return early.document()
    hook = _action_runner(resolved) if run_hook is None else run_hook
    listed = _run_listed_hooks(agent, hooked, hook, target=target, fleet=fleet)
    if resolved.remote:
        listed = _remote_only(listed)
    return listed.document()


def run_action(
    agent: str,
    action_id: str,
    params: Mapping[str, str],
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext,
    target: str | None = None,
    fleet: str | None = None,
    confirmed: bool = False,
    run_hook: HookRunner | None = None,
) -> dict[str, Any]:
    """Enforce action policy atomically and return an `agent-action-result/v1` document."""
    hook = _action_runner(ctx) if run_hook is None else run_hook
    entry = _checked_entry(
        agent,
        action_id,
        params,
        specs,
        ctx=ctx,
        target=target,
        fleet=fleet,
        confirmed=confirmed,
        hook=hook,
    )
    if not isinstance(entry, ActionEntry):
        return entry
    if entry.result == "job":
        return _result(
            agent,
            entry.extension,
            action_id,
            "bad_params",
            f"Action {action_id} runs as a job: start it with --events jsonl.",
        )
    args = _run_hook_argv(
        entry.extension,
        action_id,
        agent,
        params=params,
        target=target,
        fleet=fleet,
        tail=("--json",),
    )
    printed = hook(args)
    if isinstance(printed, str):
        # The route answers a timeout as 504, as for a command that ran too long.
        outcome = "timeout" if isinstance(printed, HookTimeout) else "failed"
        return _result(agent, entry.extension, action_id, outcome, printed)
    problem = outcome_problem(printed)
    if problem:
        return _result(agent, entry.extension, action_id, "failed", problem)
    fields = {
        k: v
        for k, v in printed.items()
        if k in ("url", "state", "one_time", "notice", "callback")
    }
    if (entry.same_tab or printed.get("same_tab") is True) and isinstance(
        fields.get("url"), str
    ):
        fields["same_tab"] = is_google_auth_origin(fields["url"])
    return _result(
        agent,
        entry.extension,
        action_id,
        printed["outcome"],
        printed["message"],
        **fields,
    )


def run_job_action(
    agent: str,
    action_id: str,
    params: Mapping[str, str],
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext,
    emit: Callable[[dict[str, Any]], None],
    target: str | None = None,
    fleet: str | None = None,
    run_hook: HookRunner | None = None,
    stream_hook: Callable[[Sequence[str], Mapping[str, str]], int | str] | None = None,
) -> int:
    """Check a `job` action like any other, then run its hook with this process's output.

    The hook prints the job's events (`job-event-v1`, `--events jsonl`); a refusal
    is one `result` event here, with the `agent-action-result/v1` document as its
    data. The person's inputs reach the hook only as `ACC_ACTION_INPUT`, never as
    argv, so they stay out of the job's files. Local hub only.
    """
    # Pull pasted handoff inputs out of the process env immediately so no extension's
    # `actions list` hook during `_checked_entry` can observe them; pass them only to the target job.
    inputs = os.environ.pop(ACTION_INPUT_ENV, None)
    if ctx.remote:
        emit(_job_refusal(_result(agent, None, action_id, "refused", _LOCAL_ONLY)))
        return 1
    hook = _action_runner(ctx) if run_hook is None else run_hook
    entry = _checked_entry(
        agent, action_id, params, specs, ctx=ctx, target=target, fleet=fleet, hook=hook
    )
    if not isinstance(entry, ActionEntry):
        emit(_job_refusal(entry))
        return 1
    if entry.result != "job":
        emit(
            _job_refusal(
                _result(
                    agent,
                    entry.extension,
                    action_id,
                    "bad_params",
                    f"Action {action_id} is not a job.",
                )
            )
        )
        return 1
    args = _run_hook_argv(
        entry.extension,
        action_id,
        agent,
        params=params,
        target=target,
        fleet=fleet,
        tail=("--events", "jsonl"),
    )
    extra = {ACTION_INPUT_ENV: inputs} if inputs else {}
    stream = _default_stream if stream_hook is None else stream_hook
    code = stream(args, extra)
    if isinstance(code, str):
        emit(_job_refusal(_result(agent, entry.extension, action_id, "failed", code)))
        return 1
    return code


def _run_hook_argv(
    extension: str,
    action_id: str,
    agent: str,
    *,
    params: Mapping[str, str],
    target: str | None,
    fleet: str | None,
    tail: Sequence[str],
) -> list[str]:
    """Shared `hub <ext> actions run` argv for sync and job actions."""
    return [
        "hub",
        extension,
        "actions",
        "run",
        action_id,
        "--agent",
        agent,
        *_fleet_flags(target, fleet),
        *(f"--param={k}={v}" for k, v in sorted(params.items())),
        *tail,
    ]


def _checked_entry(
    agent: str,
    action_id: str,
    params: Mapping[str, str],
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext,
    target: str | None,
    fleet: str | None,
    hook: HookRunner,
    confirmed: bool = False,
) -> ActionEntry | dict[str, Any]:
    """The listed action `action_id` once every policy check passes, else the refusal."""
    if ctx.remote:
        problem = _remote_action_problem(specs, target, ctx)
        if problem:
            return _result(agent, None, action_id, "refused", problem)

    hooked = _applicable_hooks(specs, target=target, fleet=fleet)
    listed = _run_listed_hooks(agent, hooked, hook, target=target, fleet=fleet)

    if ctx.remote:
        # Distinguish non-remote actions before remote-only filtering so callers get refused, not unknown_action.
        refusal = _remote_refusal(listed, action_id)
        if refusal:
            return _result(agent, None, action_id, "refused", refusal)
        listed = _remote_only(listed)

    entry = listed.find(action_id)
    if entry is None:
        return _result(
            agent,
            None,
            action_id,
            "unknown_action",
            f"Agent {agent} has no action {action_id}. Offered: "
            f"{', '.join(a.id for a in listed.actions) or 'none'}.",
        )
    if entry.result == "info":
        return _result(
            agent,
            entry.extension,
            action_id,
            "bad_params",
            f"Action {action_id} shows information and runs nothing.",
        )
    if approval_gone(entry, params):
        # Answered, expired or no longer the person's since the list: not a bad value.
        return _result(
            agent,
            entry.extension,
            action_id,
            "not_found",
            f"{agent} has no such pending approval you may answer: it was answered, "
            "it expired or it is no longer yours.",
        )
    problem = param_problem(entry, params)
    if problem:
        return _result(agent, entry.extension, action_id, "bad_params", problem)
    if entry.destructive and ctx.remote and not confirmed:
        return _result(
            agent,
            entry.extension,
            action_id,
            "bad_params",
            f"Action {action_id} is destructive: confirm it first.",
        )
    return entry


def _job_refusal(result: dict[str, Any]) -> dict[str, Any]:
    return {"type": "result", "ok": False, "data": result}


def _default_stream(args: Sequence[str], extra_env: Mapping[str, str]) -> int | str:
    return stream_extension_hook(args, extra_env=extra_env)


def finish_oauth_callback(
    extension: str,
    params: Mapping[str, str],
    *,
    ctx: ActionContext,
    fleet: str | None = None,
    run_hook: HookRunner | None = None,
) -> dict[str, str]:
    """Forward an OAuth callback to an opted-in extension on the team instance."""
    name_param(extension, "extension")
    if not ctx.remote:
        return {
            "outcome": "refused",
            "message": "OAuth callback finishing is only used on the team instance.",
        }
    problem = _id_token_gate_problem(extension, ctx)
    if problem:
        return {"outcome": "refused", "message": problem}
    if run_hook is None:
        owner_problem = hook_owner_problem(extension, user_scope=True)
        if owner_problem:
            return {"outcome": "refused", "message": owner_problem}
    validated, param_error = validate_finish_params(params)
    if param_error:
        return {"outcome": "bad_params", "message": param_error}
    args = [
        "hub",
        extension,
        "actions",
        "finish",
        *(["--fleet", fleet] if fleet else []),
        *validated,
        "--json",
    ]
    hook = _action_runner(ctx) if run_hook is None else run_hook
    printed = hook(args)
    if isinstance(printed, str):
        outcome = "timeout" if isinstance(printed, HookTimeout) else "failed"
        return {"outcome": outcome, "message": str(printed)}
    if not isinstance(printed, dict) or not isinstance(printed.get("outcome"), str):
        return {"outcome": "failed", "message": "Extension did not return an outcome."}
    return {
        "outcome": printed["outcome"],
        "message": str(printed.get("message") or ""),
    }


def remote_action_extensions(
    specs: Sequence[ExtensionSpec],
    *,
    ctx: ActionContext | None = None,
) -> tuple[str, ...]:
    """The extensions whose actions the team instance may run, as `hub-session/v1` names them.

    Target owners with an actions hook that the admin passes the person's ID
    token; which of their actions run is the hook's call, per action.
    """
    opted_in = (ActionContext.from_env() if ctx is None else ctx).id_token_extensions
    hooked = {spec.name for spec in owners.hook_extensions(specs, ("actions",))}
    owner_names = {spec.name for spec in owners.extension_owners(specs, []).values()}
    return tuple(sorted(owner_names & hooked & opted_in))


def _early_actions(
    agent: str,
    specs: Sequence[ExtensionSpec],
    *,
    target: str | None,
    fleet: str | None,
    ctx: ActionContext,
) -> tuple[AgentActions | None, list[ExtensionSpec]]:
    """Return `(document, [])` when no actions hook needs to run, else `(None, hooked)`."""
    if ctx.remote:
        problem = _remote_action_problem(specs, target, ctx)
        if problem:
            return AgentActions(agent, (), (problem,)), []
    hooked = _applicable_hooks(specs, target=target, fleet=fleet)
    if not hooked:
        return AgentActions(agent, (), ()), []
    return None, hooked


def _remote_action_problem(
    specs: Sequence[ExtensionSpec],
    target: str | None,
    ctx: ActionContext,
) -> str | None:
    """Why the team instance runs no actions for a row of `target`, or None."""
    if not is_extension_target(target):
        return "The team instance runs actions only on an extension's own agents."
    owner = owners.extension_owners(specs, []).get(str(target))
    if owner is None:
        return f"No extension installed here answers for target {target}."
    return _id_token_gate_problem(owner.name, ctx)


def _id_token_gate_problem(extension: str, ctx: ActionContext) -> str | None:
    """Why the team instance cannot act as the person through `extension`, or None."""
    if extension not in ctx.id_token_extensions:
        return (
            f"The team instance does not pass your sign-in to extension {extension} "
            f"(`hub deploy --pass-id-token {extension}`), so it can't act as you."
        )
    if not ctx.has_id_token:
        return "Your ACC sign-in has expired: reload the page to sign in again."
    return None


def _applicable_hooks(
    specs: Sequence[ExtensionSpec],
    *,
    target: str | None,
    fleet: str | None,
) -> list[ExtensionSpec]:
    if is_extension_target(target) and not fleet:
        return []
    return owners.applicable_actions_hooks(specs, target)


def _run_listed_hooks(
    agent: str,
    hooked: Sequence[ExtensionSpec],
    run_hook: HookRunner,
    *,
    target: str | None,
    fleet: str | None,
) -> AgentActions:
    notes: list[str] = []
    entries: list[ActionEntry] = []
    first: dict[str, str] = {}
    extra = _fleet_flags(target, fleet)
    for spec in hooked:
        args = ["hub", spec.name, "actions", "--agent", agent, *extra, "--json"]
        printed = run_hook(args)
        if isinstance(printed, str):
            notes.append(f"Skipped the actions of extension {spec.name}: {printed}")
            continue
        parsed_entries, parsed_notes = parse_entries(
            spec.name, printed, ext_root=spec.root
        )
        notes.extend(parsed_notes)
        for entry in parsed_entries:
            # `find` runs the first, so the list offers only that one.
            if entry.id in first:
                notes.append(
                    f"Skipped action {entry.id} of extension {spec.name}: "
                    f"extension {first[entry.id]} already offers it."
                )
                continue
            first[entry.id] = spec.name
            entries.append(entry)
    return AgentActions(agent, tuple(entries), tuple(notes))


def _fleet_flags(target: str | None, fleet: str | None) -> list[str]:
    """The `--fleet` flag a hook takes: only for a row of an extension target."""
    return ["--fleet", fleet] if fleet and is_extension_target(target) else []


def _remote_refusal(listed: AgentActions, action_id: str) -> str | None:
    """Why the team instance won't run a listed action the hook did not mark remote, or None."""
    entry = listed.find(action_id)
    if entry is None or entry.remote:
        return None
    return (
        f"Extension {entry.extension} does not allow action {action_id} on the team "
        "instance: open locally with `agents-cli hub serve`."
    )


def _remote_only(listed: AgentActions) -> AgentActions:
    """`listed` on the team instance: only the actions the hook marks `"remote": true`."""
    # ACC reads "does not run on the team instance" to show its open-locally hint (agentActionsModel.ts).
    dropped = tuple(
        f"Skipped action {a.id} of extension {a.extension}: "
        "it does not run on the team instance."
        for a in listed.actions
        if not a.remote
    )
    kept = tuple(a for a in listed.actions if a.remote)
    return AgentActions(listed.agent, kept, (*listed.notes, *dropped))


def _result(
    agent: str,
    extension: str | None,
    action: str,
    outcome: str,
    message: str,
    **fields: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": ACTION_RESULT_SCHEMA,
        "agent": agent,
        "extension": extension,
        "action": action,
        "outcome": outcome,
        "message": message,
    }
    return {**body, **fields}


def _action_timeout(args: Sequence[str]) -> float:
    return (
        RUN_TIMEOUT_SECONDS
        if len(args) >= 4 and args[3] in ("run", "finish")
        else LIST_TIMEOUT_SECONDS
    )


def _action_runner(ctx: ActionContext) -> HookRunner:
    return hook_runner(
        user_scope=ctx.remote,
        id_token=ctx.remote,
        timeout=_action_timeout,
    )
