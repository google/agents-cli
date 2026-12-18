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

"""Detect a coding agent running the CLI."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping

# Env vars coding agents set in the shells they run.
AGENT_ENV_VARS = frozenset(
    {
        "AI_AGENT",
        "ANTIGRAVITY_AGENT",
        "CLAUDECODE",
        "CLAUDE_CODE",
        "CLINE_ACTIVE",
        "CODEX_SANDBOX",
        "CODEX_CI",
        "CODEX_THREAD_ID",
        "CURSOR_AGENT",
        "GEMINI_CLI",
        "OPENCODE",
        "OPENCODE_CLIENT",
        "ANDROID_STUDIO_AGENT",
        "KIRO_AGENT_PATH",
        "COPILOT_ALLOW_ALL",
        "AUGMENT_AGENT",
    }
)


def is_coding_agent() -> bool:
    """Whether a coding agent, rather than a person, is running the CLI."""
    return any(os.environ.get(var) for var in AGENT_ENV_VARS)


_CI_OFF = frozenset({"false", "0", "no"})
_CI_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "JENKINS_URL",
    "BUILD_NUMBER",
    "TF_BUILD",
    "CIRCLECI",
    "TRAVIS",
    "CODEBUILD_BUILD_ARN",
    "BUILDER_OUTPUT",  # Cloud Build
    "KOKORO_BUILD_ID",
)
# Not BUILD_ID (a dev shell may carry it) or CODEX_CI (an agent marker).


def is_ci(environ: Mapping[str, str] | None = None) -> bool:
    """Whether a CI system runs the CLI. `CI=false|0|no` opts out."""
    env = os.environ if environ is None else environ
    if env.get("CI", "").lower() in _CI_OFF:
        return False
    return any(env.get(var) for var in _CI_VARS)


_AI_AGENT_OFF = frozenset({"0", "false", "no", "off"})
_AI_AGENT_PREFIXES = (
    ("claude-code", "claude-code"),
    ("github-copilot", "github-copilot"),
)
# (env var, agent) pairs, nearest agent first; the first set var wins.
_AGENT_MARKERS = (
    ("GEMINI_CLI", "gemini-cli"),
    ("CODEX_THREAD_ID", "codex"),
    ("CODEX_SESSION_ID", "codex"),
    ("CODEX_CI", "codex"),
    ("CODEX_SANDBOX", "codex"),
    ("CURSOR_AGENT", "cursor"),
    ("ANTIGRAVITY_AGENT", "antigravity"),  # weakest: undocumented, leaks to daemons
    ("CLINE_ACTIVE", "cline"),
    ("OPENCODE", "opencode"),
    ("AUGMENT_AGENT", "augment"),
    ("COPILOT_CLI", "github-copilot"),
)


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", value)[:64]


def _is_tty(stream: object) -> bool:
    return bool(getattr(stream, "isatty", lambda: False)())


def coding_agent_name() -> str:
    """Name the caller: an agent slug, `acc`, `unknown-agent` or `person`.

    A hint only: markers leak to child processes.
    """
    env = os.environ
    if name := _slug(env.get("AGENTS_CLI_CALLER", "")):
        return name
    ai_agent = env.get("AI_AGENT", "")
    if ai_agent.lower() not in _AI_AGENT_OFF and (name := _slug(ai_agent)):
        norm = name.lower().replace("_", "-")
        return next(
            (slug for prefix, slug in _AI_AGENT_PREFIXES if norm.startswith(prefix)), name
        )
    if env.get("CLAUDE_CODE_CHILD_SESSION") == "1" or (
        env.get("CLAUDECODE") and not _is_tty(sys.stdout)
    ):
        return "claude-code"
    for var, name in _AGENT_MARKERS:
        if var == "OPENCODE" and env.get(var) != "1":
            continue
        if env.get(var):
            return name
    if not (_is_tty(sys.stdin) and _is_tty(sys.stdout)):
        return "unknown-agent"
    return "person"
