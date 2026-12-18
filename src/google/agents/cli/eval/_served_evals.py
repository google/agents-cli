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

"""Eval runs of an agent that an extension owns or reads, through its `hub.<name>.evals` hook.

`eval runs list`, `show` and `trajectory` ask these hooks only for an agent no
local repo, `--path` or `--harbor-results` resolves, and never from inside an
evals hook (`EVALS_HOOK_DEADLINE_ENV`). Core's own runs come first: `list` adds
only the hooks' runs core does not have, and `show` and `trajectory` ask the hooks
only after core misses. Which extension is asked:

- An agent with eval sources in its remote catalog record (`eval_sources:
  {EXT: gs://...}`, written by `hub add --catalog-project P --eval-source`; a
  `registry/` record counts only when a listed Agent Registry entry's marker
  points at it) or, on a local hub only, in a local catalog record under
  `~/.config/agents-cli/registry/` (written by `hub add --local --eval-source`,
  counting only when no remote record exists for `(agent, env)`; remote wins
  per extension) gets each named extension's hook with `--results LOC --project
  P`, and only those, whatever else names the agent. A remote record's sources
  are set by whoever can write the catalog and mark its registry entry, for a
  core agent or an extension's; the team instance (`ACC_HOST=remote`) never
  reads the local folder. The extension must be a user-scope extension whose
  own `hub.<EXT>` command is installed (`owners.evals_contributor`). It never
  gets a fleet or the person's ID token.
- Any other agent goes to the extensions that own a catalog target and have the
  hook, once per fleet of their records as for traces (`owners.fleets_to_ask`),
  with `--fleet F`; the first one that answers wins. When a record of an
  extension target names the agent, only that target's owner is asked; when a
  record of a core target names it (under `agents/` or `registry/`), or the
  `registry/` records can't be read, the agent is core's and nobody is asked.
  With no extension that has the hook, the catalog is not read.

The hook runs `agents-cli hub <name> evals --agent A [--fleet F | --results LOC
[--project P] | --repo DIR [--project P]] [--cases N | --run-id R
[--trajectory-id T]] --json` in user scope and prints `{}` when the agent is not
its own, else standard Run Bundles (`eval-run-bundles/v1`, `eval-run-bundle/v1`)
that core normalizes through `normalize_rfc_run_bundle`, or pre-projected
`eval-runs-list/v1`, `eval-runs-show/v1`, or `eval-trajectory/v1`. Core keeps
only the keys those schemas have, drops a run or case that breaks them with a
note, and sets the identity fields itself: `agent`, `run_id`, `trajectory_id`,
and each run's `agent.name`, `labels.source` and `labels.extension` (the
extension's name), so a hook can't pass its runs off as another's.

`eval runs summary` asks about many agents at once. A fleet ask several agents share
(same extension, same `--fleet`) is one run of the hook in summary mode (`--summary`,
one `--agent` for each agent), which prints `eval-runs-summary/v1` with the agents that
are the fleet's, each as `eval-runs-list/v1`. A hook that fails its argument parser on
`--summary` (`unrecognized arguments`), or answers another shape, is asked agent by
agent instead. Eval sources stay one ask per agent.

All the asks of one command share one deadline inside the hub's 120 s limit,
which each hook gets in `EVALS_HOOK_DEADLINE_ENV`; a hook still running at its
timeout is killed with its process group, and so is anything it leaves running.

The hook reads as the person: on the team instance every hub child has their
access token (`ACC_ACCESS_TOKEN`), and only a fleet owner the admin opted in with
`hub deploy --pass-id-token` gets their ID token (`hub.runner.hook_env`). With no
signed-in person there, no hook runs.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import click

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli.deployments._gcp import configured_catalog_projects
from google.agents.cli.deployments.pricing import (
    attach_case_cost_splits,
    extract_cost_source,
    reprice_eval_bundle,
)
from google.agents.cli.eval._run_model import (
    EVAL_RUN_BUNDLE_SCHEMA,
    EVAL_RUN_BUNDLES_SCHEMA,
    EVAL_RUNS_LIST_SCHEMA,
    EVAL_RUNS_SHOW_SCHEMA,
    EVAL_RUNS_SUMMARY_SCHEMA,
    EVAL_TRAJECTORY_SCHEMA,
    bundle_entries_from_wire,
    normalize_rfc_run_bundle,
    normalize_run_state,
    sanitize_agent_config,
    sanitize_finite,
    sanitize_trajectory,
)
from google.agents.cli.eval._shared_reads import shared, sharing, sharing_reads
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._spec import ExtensionSpec

if TYPE_CHECKING:
    from google.agents.cli.hub.fleet import RecordEntry

_R = TypeVar("_R")
logger = logging.getLogger(__name__)
# Above the time a hook's own reads may take (Harbor: 30 s for a list or a
# trajectory, 90 s for one job).
LIST_TIMEOUT_SECONDS = 45
SHOW_TIMEOUT_SECONDS = 100
TRAJECTORY_TIMEOUT_SECONDS = 45
# One command's asks all end by then: the hub stops the command at 120 s.
TOTAL_SECONDS = 110
# Set for an evals hook: when it must be done, as Unix time. A command that sees
# it is inside a hook, so it never asks the hooks again.
EVALS_HOOK_DEADLINE_ENV = "AGENTS_CLI_EVALS_HOOK_DEADLINE"
# What a hook's argument parser says about a flag it does not have.
_UNKNOWN_FLAGS = ("unrecognized arguments", "No such option: --summary")
# Hook runs at once while a summary asks for many agents; each waits on a read, not CPU.
_ASK_WORKERS = 8


def inside_evals_hook() -> bool:
    """Whether this process runs under an extension's evals hook."""
    return bool(os.environ.get(EVALS_HOOK_DEADLINE_ENV))


def deadline() -> float:
    """When a command that starts now must be done asking the hooks (monotonic)."""
    return time.monotonic() + TOTAL_SECONDS


@dataclass(frozen=True)
class ServedEvals:
    """What the evals hooks answered: the cleaned document, or why nobody did."""

    doc: dict[str, Any] | None = None
    notes: tuple[str, ...] = ()
    # The extension that answered.
    extension: str = ""
    # The hooks that were asked and did not answer (`hub/unread.py`).
    unread: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class _Ask:
    extension: str
    # `--fleet F`, or `--results LOC [--project P]`.
    where: tuple[str, ...]
    # Only a fleet owner may get the person's ID token; an eval source never does.
    id_token: bool


def _unknown_flag(output: str, flag: str) -> bool:
    if flag not in output:
        return False
    lower = output.lower()
    return (
        "unrecognized arguments" in lower
        or "no such option" in lower
        or "unknown option" in lower
    )


def _strip_flag_pair(mode: Sequence[str], flag: str) -> list[str]:
    out: list[str] = []
    skip_next = False
    for token in mode:
        if skip_next:
            skip_next = False
            continue
        if token == flag:
            skip_next = True
            continue
        if token.startswith(f"{flag}="):
            continue
        out.append(token)
    return out


def served_eval_runs(
    agent: str,
    *,
    cases_limit: int,
    runs_limit: int | None = None,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
    until: float,
) -> list[ServedEvals]:
    """Each extension's cleaned `eval-runs-list/v1` for `agent`, one per answer.

    Eval sources all answer; of the fleet owners, only the first that answers.
    `until` is the command's deadline (`deadline()`).
    """
    if runs_limit is not None and runs_limit <= 0:
        return []
    mode = ["--cases", str(cases_limit)] if cases_limit > 0 else []
    if runs_limit is not None and runs_limit > 0:
        mode.extend(["--limit", str(runs_limit)])
    pending = _pending(
        agent,
        project=project,
        catalog_project=catalog_project,
        client=client,
        user_config_dir=user_config_dir,
    )
    _ask_each(pending, mode, until)
    return pending.answers()


def served_eval_runs_many(
    agents: Sequence[str],
    *,
    runs_limit: int | None = None,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
    until: float,
) -> dict[str, list[ServedEvals]]:
    """`served_eval_runs` without cases for each of `agents`, asking each extension once for every agent it is asked about.

    Agents that come to the same ask (an extension and a fleet) share one run of
    the hook in summary mode; eval sources are asked one agent at a time. A fleet's
    next ask is made only for the agents it did not answer for.
    """
    if runs_limit is not None and runs_limit <= 0:
        return {agent: [] for agent in agents}
    limit_mode = (
        ["--limit", str(runs_limit)] if runs_limit is not None and runs_limit > 0 else []
    )
    with (
        contextlib.nullcontext() if sharing() else sharing_reads(),
        ThreadPoolExecutor(max_workers=_ASK_WORKERS) as pool,
    ):
        _prefetch_registry_entries(
            pool,
            agents,
            project=project,
            catalog_project=catalog_project,
            client=client,
            user_config_dir=user_config_dir,
        )
        everyone = _each(
            pool,
            lambda agent: _pending(
                agent,
                project=project,
                catalog_project=catalog_project,
                client=client,
                user_config_dir=user_config_dir,
            ),
            agents,
        )
        starts = [
            pool.submit(contextvars.copy_context().run, _ask_each, p, limit_mode, until)
            for p in everyone
            if p.contributors
        ]
        live = [p for p in everyone if not p.contributors and p.asks]
        while live:
            groups: dict[_Ask, list[_Pending]] = {}
            for p in live:
                if p.asks:
                    groups.setdefault(p.asks.pop(0), []).append(p)
            asked = list(groups.items())
            handled = _each(pool, lambda g: _ask_group(g[0], g[1], until), asked)
            # A hook with no summary mode is asked about each agent alone.
            alone = [
                (ask, [p])
                for (ask, members), ok in zip(asked, handled, strict=True)
                if not ok
                for p in members
            ]
            _each(pool, lambda g: _ask_group(g[0], g[1], until), alone)
            live = [p for p in live if p.asks and not p.answered]
        for start in starts:
            start.result()
    return {p.agent: p.answers() for p in everyone}


def _each(
    pool: ThreadPoolExecutor, work: Callable[[Any], _R], items: Sequence[Any]
) -> list[_R]:
    """`work(item)` for each item on the pool, in order, each in a copy of this thread's context (the person, the shared reads)."""
    contexts = [contextvars.copy_context() for _ in items]
    return list(pool.map(lambda c, item: c.run(work, item), contexts, items))


@dataclass
class _Pending:
    """One agent's asks still to make and what they found so far; changed as the asks go."""

    agent: str
    asks: list[_Ask]
    # Eval sources: every ask answers. Fleet owners: the first to answer ends the asks.
    contributors: bool
    notes: list[str]
    unread: list[dict[str, Any]] = field(default_factory=list)
    found: list[ServedEvals] = field(default_factory=list)
    answered: bool = False

    def answers(self) -> list[ServedEvals]:
        """What was found, plus the notes and unread hooks no answer carried."""
        if not (self.notes or self.unread):
            return list(self.found)
        return [
            *self.found,
            ServedEvals(notes=tuple(self.notes), unread=tuple(self.unread)),
        ]

    def take(
        self,
        printed: Mapping[str, Any] | None,
        extension: str,
        *,
        fleet: str | None = None,
    ) -> bool:
        """Record a hook's answer for this agent; whether it was one."""
        if not printed:
            return False
        answered = _clean_list(printed, self.agent, extension, self.notes, fleet=fleet)
        self.found.append(replace(answered, unread=(*self.unread, *answered.unread)))
        self.notes, self.unread = [], []
        self.answered = not self.contributors
        return True


def _pending(
    agent: str,
    *,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
) -> _Pending:
    notes: list[str] = []
    asks, contributors = _asks(
        agent,
        project=project,
        catalog_project=catalog_project,
        client=client,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    return _Pending(agent, list(asks), contributors, notes)


def _ask_each(pending: _Pending, mode: Sequence[str], until: float) -> None:
    """Ask `pending`'s hooks about its agent alone, in order."""
    for ask in pending.asks:
        fleet = ask.where[1] if ask.where[:1] == ("--fleet",) else None
        printed = _run(
            ask,
            [pending.agent],
            mode,
            LIST_TIMEOUT_SECONDS,
            until=until,
            notes=pending.notes,
            unread=pending.unread,
        )
        if pending.take(printed, ask.extension, fleet=fleet) and not pending.contributors:
            break


def _ask_group(ask: _Ask, members: Sequence[_Pending], until: float) -> bool:
    """Ask `ask` about `members` in one run of the hook; False when it has no summary mode (nothing was recorded)."""
    fleet = ask.where[1] if ask.where[:1] == ("--fleet",) else None
    if len(members) == 1:
        [only] = members
        printed = _run(
            ask,
            [only.agent],
            [],
            LIST_TIMEOUT_SECONDS,
            until=until,
            notes=only.notes,
            unread=only.unread,
        )
        only.take(printed, ask.extension, fleet=fleet)
        return True
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    try:
        printed = _run(
            ask,
            [m.agent for m in members],
            ["--summary"],
            LIST_TIMEOUT_SECONDS,
            until=until,
            notes=notes,
            unread=unread,
        )
    except _NoSummaryMode:
        return False
    listed: dict[str, Mapping[str, Any]] = {}
    if printed is not None:
        docs = printed.get("agents")
        if printed.get("schema") != EVAL_RUNS_SUMMARY_SCHEMA or not isinstance(
            docs, list
        ):
            return False
        wanted = {m.agent for m in members}
        for doc in docs:
            name = doc.get("agent") if isinstance(doc, Mapping) else None
            if name in wanted:
                listed.setdefault(name, doc)
    for member in members:
        # A hook that failed failed for every agent it was asked about.
        member.notes.extend(notes)
        member.unread.extend(unread)
        member.take(listed.get(member.agent), ask.extension, fleet=fleet)
    return True


def served_eval_run(
    agent: str,
    run_id: str,
    *,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
    until: float,
) -> ServedEvals:
    """One run as cleaned `eval-runs-show/v1` from the first extension that has it."""
    return _first(
        agent,
        ["--run-id", run_id],
        SHOW_TIMEOUT_SECONDS,
        lambda printed, ext, notes: _clean_show(printed, agent, run_id, ext, notes),
        project=project,
        catalog_project=catalog_project,
        client=client,
        user_config_dir=user_config_dir,
        until=until,
    )


def served_eval_trajectory(
    agent: str,
    run_id: str,
    trajectory_id: str,
    *,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
    until: float,
) -> ServedEvals:
    """One case's cleaned `eval-trajectory/v1` from the first extension that has it."""
    return _first(
        agent,
        ["--run-id", run_id, "--trajectory-id", trajectory_id],
        TRAJECTORY_TIMEOUT_SECONDS,
        lambda printed, ext, notes: _clean_trajectory(
            printed, run_id, trajectory_id, ext, notes
        ),
        project=project,
        catalog_project=catalog_project,
        client=client,
        user_config_dir=user_config_dir,
        until=until,
    )


@dataclass(frozen=True)
class RepoEvalHookSpec:
    """Repo-local eval hook markers core checks until an agreed manifest field declares them."""

    extension: str
    hook_command: tuple[str, ...]
    repo_files: tuple[str, ...]
    repo_dirs: tuple[str, ...]
    env_prefixes: tuple[str, ...]
    raw_folder_markers: tuple[str, ...]


# Single table for every Harbor name core still needs (`harbor.yaml`, `artifacts/harbor`,
# `AGENTS_CLI_HARBOR_*`, `hub harbor evals`, raw-folder markers `config.json`/`result.json`).
# An agreed extension-manifest field (requiring two contributor approvals under
# `contracts/agreed/`) would remove this table.
HARBOR_REPO_HOOK = RepoEvalHookSpec(
    extension="harbor",
    hook_command=("hub", "harbor", "evals"),
    repo_files=("harbor.yaml",),
    repo_dirs=("artifacts/harbor",),
    env_prefixes=("AGENTS_CLI_HARBOR_",),
    raw_folder_markers=("config.json", "result.json"),
)


def _repo_has_harbor_inputs(repo_root: Path) -> bool:
    spec = HARBOR_REPO_HOOK
    return (
        any((repo_root / f).is_file() for f in spec.repo_files)
        or any((repo_root / d).is_dir() for d in spec.repo_dirs)
        or any(k.startswith(spec.env_prefixes) for k in os.environ)
    )


def repo_eval_results_location(
    repo_root: Path | None, notes: list[str]
) -> tuple[str | None, str | None]:
    """`(project, storage.results)` from a repo's configured eval-hook YAML (`HARBOR_REPO_HOOK.repo_files`)."""
    import yaml

    from google.agents.cli._repo_read import RepoFileRefused, load_repo_yaml

    if repo_root is None:
        return None, None
    for filename in HARBOR_REPO_HOOK.repo_files:
        cfg_file = repo_root / filename
        if not cfg_file.is_file():
            continue
        try:
            raw_cfg = load_repo_yaml(cfg_file)
        except (OSError, RepoFileRefused, yaml.YAMLError) as exc:
            notes.append(f"Could not parse {cfg_file}: {exc}")
            return None, None
        project: str | None = None
        results: str | None = None
        if isinstance(raw_cfg, Mapping):
            proj_val = raw_cfg.get("project")
            if isinstance(proj_val, str) and proj_val.strip():
                project = proj_val.strip()
            storage_val = raw_cfg.get("storage")
            if isinstance(storage_val, Mapping):
                res_val = storage_val.get("results")
                if isinstance(res_val, str) and res_val.strip():
                    results = res_val.strip()
        return project, results
    return None, None


def _run_harbor_hook(
    *,
    location_flag: str,
    location_value: str,
    location_label: str,
    agent: str,
    mode: Sequence[str],
    timeout: float,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
    notes: list[str],
    unread: list[dict[str, Any]],
    unavailable_note: str | None = None,
) -> tuple[Mapping[str, Any] | None, bool]:
    """Invoke user-scope `hub.harbor.evals` without repo `cwd`.

    Returns `(printed, hook_unavailable)` where `hook_unavailable` is True only
    when the harbor extension hook is absent, disabled, or refuses the flag.
    """
    from google.agents.cli._runner import DISABLE_OVERRIDES_ENV
    from google.agents.cli.extension._hook_dispatch import (
        HookNotOwned,
        HookTimeout,
        dispatch_extension_hook,
    )
    from google.agents.cli.hub.unread import unread_of

    spec = HARBOR_REPO_HOOK
    if inside_evals_hook() or os.environ.get(DISABLE_OVERRIDES_ENV) == "1":
        return None, True
    billing = ["--project", project] if project else []
    effective_mode = list(mode)
    raw: Any = None
    seconds = min(timeout, until - time.monotonic())
    for attempt in range(2):
        seconds = min(timeout, until - time.monotonic())
        if seconds < 1:
            reason = "the read ran out of time."
            notes.append(
                f"Did not ask extension {spec.extension} for Harbor runs in {location_label}: {reason}"
            )
            unread.append(unread_of(spec.extension, spec.extension, None, reason))
            return None, False
        args = [
            *spec.hook_command,
            "--agent",
            agent,
            location_flag,
            location_value,
            *billing,
            *effective_mode,
            "--json",
        ]
        # Do not pass `cwd=repo_root`: flags carry the path, and launching from an
        # untrusted directory lets a `.python-version` or `uv.toml` hijack `uv`.
        raw = dispatch_extension_hook(
            args,
            user_scope=True,
            id_token=False,
            timeout=seconds,
            reap=True,
            extra_env={EVALS_HOOK_DEADLINE_ENV: f"{time.time() + seconds:.3f}"},
            user_config_dir=user_config_dir,
        )
        if (
            attempt == 0
            and isinstance(raw, str)
            and "--limit" in effective_mode
            and _unknown_flag(raw, "--limit")
        ):
            logger.debug(
                "Extension %s evals hook rejected --limit; retrying without it.",
                spec.extension,
            )
            effective_mode = _strip_flag_pair(effective_mode, "--limit")
            continue
        break
    if isinstance(raw, HookNotOwned):
        if unavailable_note:
            notes.append(unavailable_note)
        return None, True
    if isinstance(raw, HookTimeout):
        reason = (
            f"reading Harbor runs in {location_label} took longer than {seconds:g} s."
        )
        notes.append(reason[0].upper() + reason[1:])
        unread.append(unread_of(spec.extension, spec.extension, None, reason))
        return None, False
    if isinstance(raw, str):
        if location_flag in raw and (
            "unrecognized arguments" in raw or "No such option" in raw
        ):
            if unavailable_note:
                reason = (
                    f"Installed {spec.extension} extension does not support `{location_flag}`; "
                    f"run `agents-cli extension update {spec.extension}` to read Harbor runs."
                )
                notes.append(reason)
                unread.append(unread_of(spec.extension, spec.extension, None, reason))
            return None, True
        notes.append(f"Extension {spec.extension} did not show the eval runs: {raw}")
        unread.append(unread_of(spec.extension, spec.extension, None, raw))
        return None, False
    if not isinstance(raw, Mapping):
        reason = "it did not print a JSON object."
        notes.append(f"Extension {spec.extension} did not print a JSON object for evals.")
        unread.append(unread_of(spec.extension, spec.extension, None, reason))
        return None, False
    return raw or None, False


def _run_repo_harbor_hook(
    agent: str,
    repo_root: Path,
    mode: Sequence[str],
    timeout: float,
    *,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
    notes: list[str],
    unread: list[dict[str, Any]],
) -> Mapping[str, Any] | None:
    """Invoke user-scope `hub.harbor.evals --repo DIR` without repo `cwd`; note clearly if missing or outdated."""
    spec = HARBOR_REPO_HOOK
    if inside_evals_hook() or not _repo_has_harbor_inputs(repo_root):
        return None
    printed, _ = _run_harbor_hook(
        location_flag="--repo",
        location_value=str(repo_root),
        location_label=str(repo_root),
        agent=agent,
        mode=mode,
        timeout=timeout,
        project=project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
        unavailable_note=(
            f"Found Harbor files in {repo_root}, but the {spec.extension} extension is not installed; "
            f"run `agents-cli extension add {spec.extension} --global` to read Harbor runs."
        ),
    )
    return printed


def _is_remote_host() -> bool:
    """Whether this call is running on the team host (env or in-process viewer)."""
    from google.agents.cli._credentials import current_person

    return os.environ.get("ACC_HOST") == "remote" or current_person() is not None


def served_harbor_results_runs(
    location: str,
    *,
    is_local: bool,
    cases_limit: int,
    runs_limit: int | None = None,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
) -> tuple[ServedEvals, bool]:
    """Read raw Harbor job folders under `--harbor-results` via user-scope `hub.harbor.evals`.

    Returns `(served, hook_unavailable)` so callers emit the install/convert hint
    only when the harbor extension hook is genuinely absent or unavailable.
    """
    if is_local and _is_remote_host():
        return ServedEvals(), False
    if runs_limit is not None and runs_limit <= 0:
        return ServedEvals(), False
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    mode = ["--cases", str(cases_limit)] if cases_limit > 0 else []
    if runs_limit is not None and runs_limit > 0:
        mode.extend(["--limit", str(runs_limit)])
    printed, unavailable = _run_harbor_hook(
        location_flag="--local-results" if is_local else "--results",
        location_value=location,
        location_label=location,
        agent=HARBOR_REPO_HOOK.extension,
        mode=mode,
        timeout=LIST_TIMEOUT_SECONDS,
        project=None if is_local else project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
    )
    if not printed:
        return ServedEvals(notes=tuple(notes), unread=tuple(unread)), unavailable
    answered = _clean_list(printed, None, HARBOR_REPO_HOOK.extension, notes)
    return replace(answered, unread=(*unread, *answered.unread)), False


def served_harbor_results_run(
    location: str,
    run_id: str,
    *,
    is_local: bool,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
) -> tuple[ServedEvals, bool]:
    """Read one run from raw Harbor job folders under `--harbor-results` via `hub.harbor.evals`."""
    if is_local and _is_remote_host():
        return ServedEvals(), False
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    printed, unavailable = _run_harbor_hook(
        location_flag="--local-results" if is_local else "--results",
        location_value=location,
        location_label=location,
        agent=HARBOR_REPO_HOOK.extension,
        mode=["--run-id", run_id],
        timeout=SHOW_TIMEOUT_SECONDS,
        project=None if is_local else project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
    )
    if not printed:
        return ServedEvals(notes=tuple(notes), unread=tuple(unread)), unavailable
    answered = _clean_show(printed, None, run_id, HARBOR_REPO_HOOK.extension, notes)
    return replace(answered, unread=(*unread, *answered.unread)), False


def served_harbor_results_trajectory(
    location: str,
    run_id: str,
    trajectory_id: str,
    *,
    is_local: bool,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
) -> tuple[ServedEvals, bool]:
    """Read one trial trajectory from raw Harbor job folders under `--harbor-results` via `hub.harbor.evals`."""
    if is_local and _is_remote_host():
        return ServedEvals(), False
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    printed, unavailable = _run_harbor_hook(
        location_flag="--local-results" if is_local else "--results",
        location_value=location,
        location_label=location,
        agent=HARBOR_REPO_HOOK.extension,
        mode=["--run-id", run_id, "--trajectory-id", trajectory_id],
        timeout=TRAJECTORY_TIMEOUT_SECONDS,
        project=None if is_local else project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
    )
    if not printed:
        return ServedEvals(notes=tuple(notes), unread=tuple(unread)), unavailable
    answered = _clean_trajectory(
        printed, run_id, trajectory_id, HARBOR_REPO_HOOK.extension, notes
    )
    return replace(answered, unread=(*unread, *answered.unread)), False


def served_repo_harbor_runs(
    agent: str,
    repo_root: Path,
    *,
    cases_limit: int,
    runs_limit: int | None = None,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
) -> ServedEvals:
    """Read a local repo's Harbor runs (`harbor.yaml` + `artifacts/harbor/`) via `hub.harbor.evals`."""
    if runs_limit is not None and runs_limit <= 0:
        return ServedEvals()
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    mode = ["--cases", str(cases_limit)] if cases_limit > 0 else []
    if runs_limit is not None and runs_limit > 0:
        mode.extend(["--limit", str(runs_limit)])
    printed = _run_repo_harbor_hook(
        agent,
        repo_root,
        mode,
        LIST_TIMEOUT_SECONDS,
        project=project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
    )
    if not printed:
        return ServedEvals(notes=tuple(notes), unread=tuple(unread))
    answered = _clean_list(printed, agent, HARBOR_REPO_HOOK.extension, notes)
    return replace(answered, unread=(*unread, *answered.unread))


def served_repo_harbor_run(
    agent: str,
    repo_root: Path,
    run_id: str,
    *,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
) -> ServedEvals:
    """Read one run from a local repo's Harbor results via `hub.harbor.evals`."""
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    printed = _run_repo_harbor_hook(
        agent,
        repo_root,
        ["--run-id", run_id],
        SHOW_TIMEOUT_SECONDS,
        project=project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
    )
    if not printed:
        return ServedEvals(notes=tuple(notes), unread=tuple(unread))
    answered = _clean_show(printed, agent, run_id, HARBOR_REPO_HOOK.extension, notes)
    return replace(answered, unread=(*unread, *answered.unread))


def served_repo_harbor_trajectory(
    agent: str,
    repo_root: Path,
    run_id: str,
    trajectory_id: str,
    *,
    project: str | None,
    user_config_dir: Path | None,
    until: float,
) -> ServedEvals:
    """Read one trial trajectory from a local repo's Harbor results via `hub.harbor.evals`."""
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    printed = _run_repo_harbor_hook(
        agent,
        repo_root,
        ["--run-id", run_id, "--trajectory-id", trajectory_id],
        TRAJECTORY_TIMEOUT_SECONDS,
        project=project,
        user_config_dir=user_config_dir,
        until=until,
        notes=notes,
        unread=unread,
    )
    if not printed:
        return ServedEvals(notes=tuple(notes), unread=tuple(unread))
    answered = _clean_trajectory(
        printed, run_id, trajectory_id, HARBOR_REPO_HOOK.extension, notes
    )
    return replace(answered, unread=(*unread, *answered.unread))


def _first(
    agent: str,
    mode: Sequence[str],
    timeout: float,
    clean: Callable[[Mapping[str, Any], str, list[str]], ServedEvals],
    *,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
    until: float,
) -> ServedEvals:
    notes: list[str] = []
    asks, _ = _asks(
        agent,
        project=project,
        catalog_project=catalog_project,
        client=client,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    for ask in asks:
        printed = _run(ask, [agent], mode, timeout, until=until, notes=notes, unread=[])
        if not printed:
            continue
        answered = clean(printed, ask.extension, notes)
        if answered.doc is not None:
            return answered
        notes = list(answered.notes)
    return ServedEvals(notes=tuple(notes))


# A project's verified `registry/` records by object name, and the notes of the read.
_RegistryListing = tuple[Mapping[str, Mapping[str, str]], list[str]]


def resolve_agent_eval_sources(
    agent: str,
    *,
    project: str | None = None,
    catalog_project: str | None = None,
    client: GcpClient | None = None,
    user_config_dir: Path | None = None,
    notes: list[str] | None = None,
) -> tuple[dict[str, str], str | None]:
    """Resolve `agent`'s verified `eval_sources` (`extension -> gs://...`) and billing project.

    Reads remote catalog records (`agents/` and marked `registry/` entries) and,
    on local hosts only, local registry records (`user_config_root()/registry/`).
    Remote records shadow local records for the same `(agent, env)` and win per
    extension. On `ACC_HOST=remote`, requires `ACC_ACCESS_TOKEN` and never reads
    the local registry folder.
    """
    from google.agents.cli._credentials import ACCESS_TOKEN_ENV, current_person
    from google.agents.cli._local_repos import read_hub_config
    from google.agents.cli.hub.local_store import (
        LocalRecordStore,
        is_team_host,
        local_registry_dir,
    )

    sink = notes if notes is not None else []
    team_host = is_team_host()
    person = current_person()
    has_team_token = bool(os.environ.get(ACCESS_TOKEN_ENV)) or (
        person is not None and bool(person.token)
    )
    if team_host and not has_team_token:
        return {}, None

    config_dir = user_config_dir or user_config_root()
    hub_cfg = read_hub_config(config_dir, sink)
    homes = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        hub_config=hub_cfg,
    )
    local_for_agent = (
        []
        if team_host
        else [rec for rec in _local_records(config_dir, sink) if rec.agent == agent]
    )

    eff_client = client or (GcpClient() if homes else None)
    records: tuple[RecordEntry, ...] = ()
    from_records: dict[str, str] = {}
    listings: dict[str, _RegistryListing] = {}

    def read_registry(home: str) -> _RegistryListing:
        if home not in listings:
            listings[home] = _registry_listing(home, eff_client)
        return listings[home]

    if homes:
        records = _catalog_records(
            homes, eff_client, sink, agent=None if sharing() else agent
        )
        from_records = _record_sources(
            agent, homes, records, eff_client, sink, read_registry=read_registry
        )

    from_local: dict[str, str] = {}
    if local_for_agent:
        remote_envs = (
            _remote_envs_for_agent(
                agent,
                homes,
                records,
                local_envs={rec.env for rec in local_for_agent},
                client=eff_client,
                notes=sink,
            )
            if homes
            else set()
        )
        from_local = LocalRecordStore(local_registry_dir(config_dir)).eval_sources(
            agent,
            sink,
            exclude_envs=remote_envs,
            records=local_for_agent,
        )

    # Remote records win per extension over local records.
    sources = {**from_local, **from_records}
    billing_project = (
        project
        or (homes[0] if homes else None)
        or hub_cfg.billing_project
        or (
            None
            if team_host
            else (os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip() or None)
        )
    )
    return sources, billing_project


def _asks(
    agent: str,
    *,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> tuple[list[_Ask], bool]:
    """The hook calls to make for `agent`, and whether they come from eval sources."""
    # Imported here: `hub` imports the eval package, and only this path needs it.
    from google.agents.cli._credentials import ACCESS_TOKEN_ENV, current_person
    from google.agents.cli._local_repos import read_hub_config
    from google.agents.cli.hub._tab_target import load_specs
    from google.agents.cli.hub.local_store import (
        LocalRecordStore,
        is_team_host,
        local_registry_dir,
    )
    from google.agents.cli.hub.owners import (
        evals_contributor,
        extension_owners,
        has_evals_hook,
    )

    team_host = is_team_host()
    # On the team instance a hook reads as the person only with their sign-in (env or ContextVar).
    person = current_person()
    if team_host and not (os.environ.get(ACCESS_TOKEN_ENV) or (person and person.token)):
        return [], False
    owners = extension_owners(load_specs().extensions, [])
    config_dir = user_config_dir or user_config_root()
    hub_cfg = read_hub_config(config_dir, notes)
    homes = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        hub_config=hub_cfg,
    )
    hooked = [s for s in dict.fromkeys(owners.values()) if has_evals_hook(s)]
    # Local records are read on a local hub only; the team instance never reads the folder.
    local_for_agent = (
        []
        if team_host
        else [rec for rec in _local_records(config_dir, notes) if rec.agent == agent]
    )
    # The catalog is read when an extension could answer or a local record may be shadowed.
    records: tuple[RecordEntry, ...] = ()
    from_records: dict[str, str] = {}
    listings: dict[str, _RegistryListing] = {}

    def read_registry(home: str) -> _RegistryListing:
        # One listing per project for this agent, also outside a summary's `shared` block.
        if home not in listings:
            listings[home] = _registry_listing(home, client)
        return listings[home]

    if homes and (hooked or local_for_agent):
        # One agent's sources need only `agents/{agent}/`; a summary reads the whole catalog once.
        records = _catalog_records(
            homes, client, notes, agent=None if sharing() else agent
        )
        if hooked:
            from_records = _record_sources(
                agent, homes, records, client, notes, read_registry=read_registry
            )
    from_local: dict[str, str] = {}
    if local_for_agent:
        remote_envs = (
            _remote_envs_for_agent(
                agent,
                homes,
                records,
                local_envs={rec.env for rec in local_for_agent},
                client=client,
                notes=notes,
            )
            if homes
            else set()
        )
        from_local = LocalRecordStore(local_registry_dir(config_dir)).eval_sources(
            agent,
            notes,
            exclude_envs=remote_envs,
            records=local_for_agent,
        )
    # Remote records win per extension over local records.
    sources = {**from_local, **from_records}
    if sources:
        billing = ["--project", project or homes[0]] if project or homes else []
        asks: list[_Ask] = []
        for extension, results in sources.items():
            if evals_contributor(owners, extension) is None:
                notes.append(
                    f"Ignored the eval source {extension} of {agent}: no user-scope "
                    f"extension {extension} with a hub.{extension}.evals hook is installed."
                )
                continue
            asks.append(_Ask(extension, ("--results", results, *billing), False))
        return asks, True
    if not hooked or _in_registry(agent, homes, read_registry):
        return [], False
    if homes and not sharing():
        # Fleets come from every agent's records, so only now is the whole catalog read.
        records = _catalog_records(homes, client, notes)
    return _fleet_asks(agent, hooked, owners, records, notes=notes), False


def _local_records(config_dir: Path, notes: list[str]) -> tuple[Any, ...]:
    """Local registry records under `config_dir/registry`, read once per command."""
    from google.agents.cli.hub.local_store import LocalRecordStore, local_registry_dir

    def read() -> tuple[tuple[Any, ...], list[str]]:
        read_notes: list[str] = []
        found = tuple(LocalRecordStore(local_registry_dir(config_dir)).list(read_notes))
        return found, read_notes

    found, read_notes = shared(("local-records", str(config_dir)), read)
    notes.extend(read_notes)
    return found


def _remote_envs_for_agent(
    agent: str,
    homes: Sequence[str],
    records: Sequence[RecordEntry],
    *,
    local_envs: set[str],
    client: GcpClient | None,
    notes: list[str],
) -> set[str]:
    """Envs of `agent` that have a valid remote record in `homes` (legacy or marked registry)."""
    from google.agents.cli.hub import registry
    from google.agents.cli.hub.record_check import is_extension_target
    from google.agents.cli.hub.records import CatalogStore, record_object

    remote_envs: set[str] = {
        str(e.raw["env"])
        for e in records
        if e.raw.get("agent") == agent
        and is_extension_target(e.raw.get("target"))
        and isinstance(e.raw.get("env"), str)
        and e.name == record_object(agent, str(e.raw["env"]))
    }
    remaining = local_envs - remote_envs
    if not remaining or not homes:
        return remote_envs
    store = CatalogStore(client or GcpClient())
    ordered_homes = list(dict.fromkeys(h for h in homes if h))
    candidates: dict[str, dict[str, Mapping[str, str]]] = {}
    for home in ordered_homes:
        listing, read_notes = shared(
            ("registry", home),
            lambda h=home: store.list_verified_registry_records(h),
        )
        notes.extend(n for n in read_notes if n not in notes)
        mine = {
            name: meta
            for name, meta in listing.items()
            if meta.get("agent") == agent and meta.get("env") in remaining
        }
        if mine:
            candidates[home] = mine
    if candidates:
        verified = registry.marked_records(
            store.client,
            candidates,
            ordered_homes,
            notes,
            fetch_entries=lambda proj, loc: shared(
                ("registry-entries", proj, loc),
                lambda p=proj, loc=loc: registry.list_marked_entries(
                    store.client, p, loc
                ),
            ),
        )
        for home in ordered_homes:
            for meta in verified.get(home, {}).values():
                env = meta.get("env")
                if isinstance(env, str) and env:
                    remote_envs.add(env)
    return remote_envs


def _catalog_records(
    homes: Sequence[str],
    client: GcpClient | None,
    notes: list[str],
    *,
    agent: str | None = None,
) -> tuple[RecordEntry, ...]:
    """The records (`agents/`) in the home projects, read once per command; with `agent`, only its `agents/<agent>/`."""
    # Imported here: see `_asks`.
    from google.agents.cli.hub.fleet import RecordEntry
    from google.agents.cli.hub.records import CatalogStore

    def read() -> tuple[tuple[RecordEntry, ...], list[str]]:
        read_notes: list[str] = []
        try:
            store = CatalogStore(client or GcpClient())
            found = (
                store.read_records(list(homes), read_notes, agent_filter=agent)
                if agent
                else store.read_records(list(homes), read_notes)
            )
        except click.ClickException as e:
            read_notes.append(
                f"Did not read the catalog of {', '.join(homes)}: {e.message}"
            )
            return (), read_notes
        return (
            tuple(RecordEntry(r.home_project, r.raw, r.object_name) for r in found),
            read_notes,
        )

    # A summary asks about every agent: it reads the catalog once for all of them.
    found, read_notes = shared(("catalog", tuple(homes), agent), read)
    notes.extend(read_notes)
    return found


def _prefetch_registry_entries(
    pool: ThreadPoolExecutor,
    agents: Sequence[str],
    *,
    project: str | None,
    catalog_project: str | None,
    client: GcpClient | None,
    user_config_dir: Path | None,
) -> None:
    """Warm `shared` for every `(project, location)` implied by `agents`'s `eval_sources` records.

    Runs in one parallel batch so `eval runs summary` never walks agents or
    locations serially. Read notes stay with each agent's own lookup through the
    cached `(entries, note)` tuples.
    """
    if not agents or not sharing():
        return
    # Imported here: see `_asks`.
    from google.agents.cli._credentials import ACCESS_TOKEN_ENV, current_person
    from google.agents.cli._local_repos import read_hub_config
    from google.agents.cli.hub import registry
    from google.agents.cli.hub._tab_target import load_specs
    from google.agents.cli.hub.local_store import is_team_host
    from google.agents.cli.hub.owners import extension_owners, has_evals_hook
    from google.agents.cli.hub.records import CatalogStore

    person = current_person()
    if is_team_host() and not (
        os.environ.get(ACCESS_TOKEN_ENV) or (person and person.token)
    ):
        return
    owners = extension_owners(load_specs().extensions, [])
    hooked = {s.name for s in dict.fromkeys(owners.values()) if has_evals_hook(s)}
    if not hooked:
        return
    config_dir = user_config_dir or user_config_root()
    hub_cfg = read_hub_config(config_dir, [])
    need = set(agents)
    if not need:
        return
    homes = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        hub_config=hub_cfg,
    )
    if not homes:
        return
    store = CatalogStore(client or GcpClient())
    ordered_homes = list(dict.fromkeys(homes))
    # Overlap the `agents/` catalog listing with the `registry/` listing below so
    # `_pending` hits `shared(("catalog", ...))` without an extra serial round trip.
    catalog_future = pool.submit(
        contextvars.copy_context().run,
        _catalog_records,
        homes,
        store.client,
        [],
    )
    listings = _each(
        pool,
        lambda h: shared(
            ("registry", h),
            lambda home=h: store.list_verified_registry_records(home),
        ),
        ordered_homes,
    )
    candidates: dict[str, dict[str, Mapping[str, str]]] = {}
    for home, (listing, _) in zip(ordered_homes, listings, strict=True):
        mine = {
            name: meta
            for name, meta in listing.items()
            if meta.get("agent") in need and meta.get("eval_sources")
        }
        if mine:
            candidates[home] = mine
    pairs = registry.entry_targets(candidates, ordered_homes)
    if pairs:
        _each(
            pool,
            lambda pair: shared(
                ("registry-entries", pair[0], pair[1]),
                lambda p=pair[0], loc=pair[1]: registry.list_marked_entries(
                    store.client, p, loc
                ),
            ),
            pairs,
        )
    catalog_future.result()


def _registry_listing(home: str, client: GcpClient | None) -> _RegistryListing:
    # Imported here: see `_asks`.
    from google.agents.cli.hub.records import CatalogStore

    store = CatalogStore(client or GcpClient())
    return shared(("registry", home), lambda: store.list_verified_registry_records(home))


def _record_sources(
    agent: str,
    homes: Sequence[str],
    records: Sequence[RecordEntry],
    client: GcpClient | None,
    notes: list[str],
    *,
    read_registry: Callable[[str], _RegistryListing],
) -> dict[str, str]:
    """The `eval_sources` the agent's catalog records carry: extension -> location.

    A `registry/` record counts only when a listed Agent Registry entry's marker
    points at its path (`registry.marked_records`).
    """
    # Imported here: see `_asks`.
    from google.agents.cli.hub import registry
    from google.agents.cli.hub.records import CatalogStore

    store = CatalogStore(client or GcpClient())
    return store.eval_sources(
        homes,
        agent,
        notes,
        legacy_records=[(e.home, e.name, e.raw) for e in records],
        read_registry=read_registry,
        verify_registry=lambda candidates, ordered_homes, sink: registry.marked_records(
            store.client,
            candidates,
            ordered_homes,
            sink,
            fetch_entries=lambda proj, loc: shared(
                ("registry-entries", proj, loc),
                lambda p=proj, loc=loc: registry.list_marked_entries(
                    store.client, p, loc
                ),
            ),
        ),
    )


def _in_registry(
    agent: str,
    homes: Sequence[str],
    read_registry: Callable[[str], _RegistryListing],
) -> bool:
    """Whether the home projects' `registry/` records make `agent` core's.

    They do when a record that passes its checks names the agent: such a record is
    a core target's, as an `agents/` record of one is (`_fleet_asks`). They also do
    when a listing failed, since core then can't tell whose the name is. Either
    way no fleet owner is asked about the agent.
    """
    cores = False
    for home in dict.fromkeys(homes):
        # `_record_sources` made this read and already passed on its notes.
        listing, read_notes = read_registry(home)
        cores = cores or bool(read_notes)
        cores = cores or any(m.get("agent") == agent for m in listing.values())
    return cores


def _fleet_asks(
    agent: str,
    hooked: Sequence[ExtensionSpec],
    owners: Mapping[str, ExtensionSpec],
    records: Sequence[RecordEntry],
    *,
    notes: list[str],
) -> list[_Ask]:
    # Imported here: see `_asks`.
    from google.agents.cli.hub.owners import fleets_to_ask
    from google.agents.cli.hub.record_check import is_extension_target

    naming = [e for e in records if e.raw.get("agent") == agent]
    # A record of a core target makes the agent core's: only eval sources add runs.
    if any(not is_extension_target(e.raw.get("target")) for e in naming):
        return []
    # A record that names the agent makes it its target owner's alone.
    named = {
        owners[e.raw["target"]].name for e in naming if e.raw.get("target") in owners
    }
    asks: list[_Ask] = []
    for spec in hooked:
        if named and spec.name not in named:
            continue
        owned = {t for t, owner in owners.items() if owner is spec}
        mine = [e for e in records if e.raw.get("target") in owned]
        for fleet in fleets_to_ask(spec, mine, notes, agent=agent):
            asks.append(_Ask(spec.name, ("--fleet", fleet) if fleet else (), True))
    return asks


class _NoSummaryMode(Exception):
    """The hook's argument parser refused `--summary`."""


def _run(
    ask: _Ask,
    agents: Sequence[str],
    mode: Sequence[str],
    timeout: float,
    *,
    until: float,
    notes: list[str],
    unread: list[dict[str, Any]],
) -> Mapping[str, Any] | None:
    """The hook's answer as a non-empty mapping, or None with a note and an unread entry when it failed."""
    # Imported here: see `_asks`.
    from google.agents.cli.extension._hook_dispatch import dispatch_extension_hook
    from google.agents.cli.hub.unread import unread_of

    fleet = ask.where[1] if ask.where[:1] == ("--fleet",) else None

    def failed(note: str, reason: str) -> None:
        notes.append(note)
        unread.append(unread_of(ask.extension, ask.extension, fleet, reason))

    effective_mode = list(mode)
    printed: Any = None
    for attempt in range(2):
        seconds = min(timeout, until - time.monotonic())
        if seconds < 1:
            failed(
                f"Did not ask extension {ask.extension} for the eval runs: the read ran "
                "out of time.",
                "the read ran out of time.",
            )
            return None
        names = [token for agent in agents for token in ("--agent", agent)]
        args = [
            "hub",
            ask.extension,
            "evals",
            *names,
            *ask.where,
            *effective_mode,
            "--json",
        ]
        printed = dispatch_extension_hook(
            args,
            user_scope=True,
            timeout=seconds,
            extra_env={EVALS_HOOK_DEADLINE_ENV: f"{time.time() + seconds:.3f}"},
            id_token=ask.id_token,
            reap=True,
        )
        if (
            attempt == 0
            and isinstance(printed, str)
            and "--limit" in effective_mode
            and _unknown_flag(printed, "--limit")
        ):
            logger.debug(
                "Extension %s evals hook rejected --limit; retrying without it.",
                ask.extension,
            )
            effective_mode = _strip_flag_pair(effective_mode, "--limit")
            continue
        break
    if isinstance(printed, str):
        if "--summary" in effective_mode and any(f in printed for f in _UNKNOWN_FLAGS):
            raise _NoSummaryMode
        failed(
            f"Extension {ask.extension} did not show the eval runs: {printed}", printed
        )
        return None
    if not isinstance(printed, Mapping):
        failed(
            f"Extension {ask.extension} did not print a JSON object for evals.",
            "it did not print a JSON object.",
        )
        return None
    return printed or None


def _unsupported_schema_error(
    extension: str,
    got_schema: Any,
    expected: str,
    notes: list[str],
    *,
    fleet: str | None = None,
) -> ServedEvals:
    """Degrade clearly on version skew (for example, an older installed extension)."""
    from google.agents.cli.hub.unread import unread_of

    got_desc = f" (got {got_schema!r})" if got_schema is not None else ""
    reason = (
        f"Extension {extension} did not print {expected}{got_desc}; "
        f"run `agents-cli extension update {extension}`."
    )
    return ServedEvals(
        notes=(*notes, reason),
        unread=(unread_of(extension, extension, fleet, reason),),
    )


def _normalize_served_bundle(
    item: Any, agent: str | None, extension: str, notes: list[str]
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Normalize one standard Run Bundle from a hook via core's `normalize_rfc_run_bundle`."""
    if not isinstance(item, Mapping):
        notes.append(
            f"Dropped malformed bundle from extension {extension}: expected JSON object; "
            f"if the extension is outdated, run `agents-cli extension update {extension}`."
        )
        return None
    entries, source_path = bundle_entries_from_wire(item, fallback_source=extension)
    bundle_notes: list[str] = []
    normalized = normalize_rfc_run_bundle(entries, source_path, bundle_notes)
    notes.extend(bundle_notes)
    if normalized is None:
        raw_run = item.get("run")
        label = raw_run.get("run_id") if isinstance(raw_run, Mapping) else None
        notes.append(
            f"Dropped run {label or '?'} from extension {extension}: invalid Run Bundle; "
            f"if the extension is outdated, run `agents-cli extension update {extension}`."
        )
        return None
    run = _clean_run(normalized.run, agent, extension, notes)
    if run is None:
        return None
    cases = _clean_cases(normalized.cases, run["run_id"], extension, notes)
    return run, cases


def _clean_bundle_list(
    printed: Mapping[str, Any],
    agent: str | None,
    extension: str,
    notes: list[str],
    *,
    fleet: str | None = None,
) -> ServedEvals:
    raw_bundles = printed.get("bundles")
    if not isinstance(raw_bundles, list):
        return _unsupported_schema_error(
            extension,
            printed.get("schema"),
            f"{EVAL_RUN_BUNDLES_SCHEMA} with a `bundles` list",
            notes,
            fleet=fleet,
        )
    runs: list[dict[str, Any]] = []
    cases: dict[str, list[dict[str, Any]]] = {}
    for item in raw_bundles:
        normalized = _normalize_served_bundle(item, agent, extension, notes)
        if normalized is None:
            continue
        run, run_cases = normalized
        runs.append(run)
        if run_cases:
            cases[run["run_id"]] = run_cases
    runs.sort(
        key=lambda r: (r.get("created_at") or "", r.get("run_id") or ""), reverse=True
    )
    if raw_bundles and not runs:
        from google.agents.cli.hub.unread import unread_of

        reason = (
            f"Extension {extension} returned {len(raw_bundles)} bundle(s), all invalid; "
            f"run `agents-cli extension update {extension}`."
        )
        return ServedEvals(
            notes=(*notes, *_strings(printed.get("notes")), reason),
            unread=(unread_of(extension, extension, fleet, reason),),
        )
    doc: dict[str, Any] = {
        "schema": EVAL_RUNS_LIST_SCHEMA,
        "agent": agent,
        "runs": runs,
        "cases": cases,
        "notes": [*notes, *_strings(printed.get("notes"))],
    }
    return ServedEvals(doc, tuple(doc["notes"]), extension)


def _clean_bundle_show(
    printed: Mapping[str, Any],
    agent: str | None,
    run_id: str,
    extension: str,
    notes: list[str],
) -> ServedEvals:
    raw_bundle = printed.get("bundle")
    if not isinstance(raw_bundle, Mapping):
        return _unsupported_schema_error(
            extension,
            printed.get("schema"),
            f"{EVAL_RUN_BUNDLE_SCHEMA} with a `bundle` object",
            notes,
        )
    normalized = _normalize_served_bundle(raw_bundle, agent, extension, notes)
    if normalized is None:
        return ServedEvals(notes=tuple(notes))
    run, cases = normalized
    if run["run_id"] != run_id:
        notes.append(
            f"Dropped run {run['run_id']} from extension {extension}: "
            f"it was asked for run {run_id}."
        )
        return ServedEvals(notes=tuple(notes))
    doc = {
        "schema": EVAL_RUNS_SHOW_SCHEMA,
        "run": run,
        "cases": cases,
        "notes": [*notes, *_strings(printed.get("notes"))],
    }
    return ServedEvals(doc, tuple(doc["notes"]), extension)


def _clean_list(
    printed: Mapping[str, Any],
    agent: str | None,
    extension: str,
    notes: list[str],
    *,
    fleet: str | None = None,
) -> ServedEvals:
    schema = printed.get("schema")
    if schema == EVAL_RUN_BUNDLES_SCHEMA:
        return _clean_bundle_list(printed, agent, extension, notes, fleet=fleet)
    if schema != EVAL_RUNS_LIST_SCHEMA or not isinstance(printed.get("runs"), list):
        return _unsupported_schema_error(
            extension,
            schema,
            f"{EVAL_RUN_BUNDLES_SCHEMA} or {EVAL_RUNS_LIST_SCHEMA}",
            notes,
            fleet=fleet,
        )
    runs: list[dict[str, Any]] = []
    run_sources: dict[str, str | None] = {}
    for raw in printed["runs"]:
        run = _clean_run(raw, agent, extension, notes)
        if run is not None:
            runs.append(run)
            run_sources[run["run_id"]] = extract_cost_source(raw)
    if printed["runs"] and not runs:
        from google.agents.cli.hub.unread import unread_of

        reason = (
            f"Extension {extension} returned {len(printed['runs'])} run(s), all rejected; "
            f"run `agents-cli extension update {extension}`."
        )
        return ServedEvals(
            notes=(*notes, *_strings(printed.get("notes")), reason),
            unread=(unread_of(extension, extension, fleet, reason),),
        )
    cases: dict[str, list[dict[str, Any]]] = {}
    case_sources_by_run: dict[str, list[str | None]] = {}
    raw_cases = printed.get("cases")
    if isinstance(raw_cases, Mapping):
        by_id = {r["run_id"]: r for r in runs}
        for run_id, listed in raw_cases.items():
            if run_id in by_id:
                cleaned_cases, case_sources = _clean_cases_with_sources(
                    listed, run_id, extension, notes
                )
                cases[run_id] = cleaned_cases
                case_sources_by_run[run_id] = case_sources
    repriced_runs: list[dict[str, Any]] = []
    for run in runs:
        run_id = run["run_id"]
        run_cases = cases.get(run_id, [])
        new_run, new_cases = reprice_eval_bundle(
            run,
            run_cases,
            case_cost_sources=case_sources_by_run.get(run_id),
            run_cost_source=run_sources.get(run_id),
        )
        repriced_runs.append(new_run)
        if run_id in cases:
            cases[run_id] = attach_case_cost_splits(new_run, new_cases)
    doc: dict[str, Any] = {
        "schema": EVAL_RUNS_LIST_SCHEMA,
        "agent": agent,
        "runs": repriced_runs,
        "cases": cases,
        "notes": [*notes, *_strings(printed.get("notes"))],
    }
    return ServedEvals(doc, tuple(doc["notes"]), extension)


def _clean_show(
    printed: Mapping[str, Any],
    agent: str | None,
    run_id: str,
    extension: str,
    notes: list[str],
) -> ServedEvals:
    schema = printed.get("schema")
    if schema == EVAL_RUN_BUNDLE_SCHEMA:
        return _clean_bundle_show(printed, agent, run_id, extension, notes)
    if schema != EVAL_RUNS_SHOW_SCHEMA:
        return _unsupported_schema_error(
            extension,
            schema,
            f"{EVAL_RUN_BUNDLE_SCHEMA} or {EVAL_RUNS_SHOW_SCHEMA}",
            notes,
        )
    raw_run = printed.get("run")
    run = _clean_run(raw_run, agent, extension, notes)
    if run is None or run["run_id"] != run_id:
        if run is not None:
            notes.append(
                f"Dropped run {run['run_id']} from extension {extension}: "
                f"it was asked for run {run_id}."
            )
        return ServedEvals(notes=tuple(notes))
    cleaned_cases, case_sources = _clean_cases_with_sources(
        printed.get("cases"), run_id, extension, notes
    )
    run, cleaned_cases = reprice_eval_bundle(
        run,
        cleaned_cases,
        case_cost_sources=case_sources,
        run_cost_source=extract_cost_source(raw_run),
    )
    doc = {
        "schema": EVAL_RUNS_SHOW_SCHEMA,
        "run": run,
        "cases": attach_case_cost_splits(run, cleaned_cases),
        "notes": [*notes, *_strings(printed.get("notes"))],
    }
    return ServedEvals(doc, tuple(doc["notes"]), extension)


def _clean_trajectory(
    printed: Mapping[str, Any],
    run_id: str,
    trajectory_id: str,
    extension: str,
    notes: list[str],
) -> ServedEvals:
    trajectory = printed.get("trajectory")
    details = printed.get("details")
    if printed.get("schema") != EVAL_TRAJECTORY_SCHEMA or not (
        trajectory is None or isinstance(trajectory, Mapping)
    ):
        return ServedEvals(
            notes=(
                *notes,
                f"Extension {extension} did not print {EVAL_TRAJECTORY_SCHEMA}.",
            )
        )
    clean_traj = sanitize_trajectory(trajectory) if trajectory is not None else None
    doc: dict[str, Any] = {
        "schema": EVAL_TRAJECTORY_SCHEMA,
        "run_id": run_id,
        "trajectory_id": trajectory_id,
        "format": _str_or_none(printed.get("format")),
        "trajectory": clean_traj,
        "source_path": _str_or_none(printed.get("source_path")),
        "notes": [*notes, *_strings(printed.get("notes"))],
    }
    if isinstance(details, Mapping):
        try:
            doc["details"] = _clean(details, _DETAILS, "details")
        except _Bad as bad:
            doc["notes"].append(f"Dropped the details from extension {extension}: {bad}")
    return ServedEvals(doc, tuple(doc["notes"]), extension)


def _clean_run(
    raw: Any, agent: str | None, extension: str, notes: list[str]
) -> dict[str, Any] | None:
    sanitized = sanitize_finite(raw)
    if isinstance(sanitized, dict):
        # Core computes per-run `eval_verdict` across the merged run list in `list_eval_runs`.
        sanitized.pop("eval_verdict", None)
    try:
        run = _clean(sanitized, _RUN, "run")
    except _Bad as bad:
        label = raw.get("run_id") if isinstance(raw, Mapping) else None
        notes.append(
            f"Dropped run {label or '?'} from extension {extension}: {bad} does not "
            "match eval-runs-list/v1."
        )
        return None
    config = run["agent"].get("config")
    if config is not None:
        run["agent"]["config"] = sanitize_agent_config(config)
    for metric in run.get("metrics", ()):
        metric_config = metric.get("config")
        if metric_config is not None:
            metric["config"] = sanitize_agent_config(metric_config)
    # Who answered, whatever the hook wrote (preserved when reading an explicit location).
    if agent is not None:
        run["agent"]["name"] = agent
    labels = {**run["labels"], "source": extension, "extension": extension}
    from google.agent_eval.verdicts import derive_run_verdict, is_all_crashed_run

    state, legacy_stopped = normalize_run_state(
        run["state"],
        labels,
        counts=run.get("counts"),
        is_control=run.get("is_control") is True,
    )
    if state != run["state"]:
        run["state"] = state
        run.pop("verdict", None)
    if legacy_stopped:
        labels.pop("stopped", None)
    run["labels"] = labels
    if is_all_crashed_run(run):
        run.pop("verdict", None)
        for metric in run.get("metrics", ()):
            metric["pass_rate"] = None
    elif run.get("verdict") is None:
        derived = derive_run_verdict(run)
        if derived is not None:
            run["verdict"] = derived
        else:
            run.pop("verdict", None)
    return run


def _clean_cases(
    raw: Any, run_id: str, extension: str, notes: list[str]
) -> list[dict[str, Any]]:
    cases, _ = _clean_cases_with_sources(raw, run_id, extension, notes)
    return cases


def _clean_cases_with_sources(
    raw: Any, run_id: str, extension: str, notes: list[str]
) -> tuple[list[dict[str, Any]], list[str | None]]:
    if not isinstance(raw, list):
        return [], []
    cases: list[dict[str, Any]] = []
    sources: list[str | None] = []
    dropped = 0
    for case in raw:
        try:
            cases.append(_clean(case, _CASE, "case"))
            sources.append(extract_cost_source(case))
        except _Bad:
            dropped += 1
    if dropped:
        notes.append(
            f"Dropped {dropped} case(s) of run {run_id} from extension {extension}: "
            "they do not match eval-runs-show/v1."
        )
    return cases, sources


def _strings(value: Any) -> list[str]:
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


# Validated directly against the bundled `contracts/proposed-cli/commands/` schemas.
_Bad = SchemaValidationError


@dataclass(frozen=True)
class _ContractTarget:
    schema_file: str
    pointer: str
    # Route-carried id fields checked against `hub.runner.id_param` after schema cleaning.
    id_fields: tuple[str, ...] = ()


_RUN = _ContractTarget(
    "eval-runs-list.schema.json", "#/$defs/runRecord", id_fields=("run_id",)
)
_CASE = _ContractTarget(
    "eval-runs-show.schema.json", "#/$defs/caseResult", id_fields=("trajectory_id",)
)
_DETAILS = _ContractTarget("eval-runs-trajectory.schema.json", "#/properties/details")


def _clean(value: Any, target: _ContractTarget, path: str) -> Any:
    root = load_contract_schema(target.schema_file)
    sub = resolve_pointer(root, target.pointer)
    cleaned = clean_against_schema(value, sub, root=root, path=path)
    if target.id_fields:
        # Imported here: `hub` imports the eval package.
        from google.agents.cli.hub.runner import ParamError, id_param

        for field_name in target.id_fields:
            raw_id = cleaned.get(field_name)
            try:
                if not isinstance(raw_id, str) or not id_param(raw_id, "id"):
                    raise _Bad(f"{path}.{field_name}")
            except ParamError as exc:
                raise _Bad(f"{path}.{field_name}") from exc
    return cleaned
