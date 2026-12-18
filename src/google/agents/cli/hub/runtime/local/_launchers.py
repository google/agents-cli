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

"""Per-language local runtime launch plans for Go, Java, Kotlin, and TypeScript."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from google.agents.cli._go_mod import ADK_GO_HOST_FLAG_SINCE, adk_go_version_at_least
from google.agents.cli._local_build import (
    gradle_executable,
    gradle_start_script,
    normalize_java_vertex_env,
)
from google.agents.cli._project import read_dotenv, read_nearest_dotenv
from google.agents.cli._server_process import GO_WRITE_TIMEOUT
from google.agents.cli.hub.runtime.local._probe import LOOPBACK_HOST

logger = logging.getLogger(__name__)

# A cold `go run` compiles the agent and its dependencies first: about 30 s for
# a fresh `adk_go` project on a fast machine.
GO_STARTUP_TIMEOUT_SECONDS = 120.0
# Spring Boot / Ktor boot time after `gradle installDist` has already compiled.
JVM_STARTUP_TIMEOUT_SECONDS = 120.0
# Node server startup after `npm run build` has already compiled.
TS_STARTUP_TIMEOUT_SECONDS = 60.0
# Cold `gradle installDist` or `npm install` + `npm run build` budget.
BUILD_TIMEOUT_SECONDS = 300.0


def build_go_launch_params(
    *,
    agent: str,
    repo_root: Path,
    agent_dir: Path | None = None,
    port: int,
    token: str,
    otel_to_cloud: bool,
) -> dict[str, Any]:
    """Build `RuntimeLaunchPlan` fields for an ADK Go agent."""
    argv = ["go", "run", ".", "web", "--port", str(port)]
    # Scaffolds from before agents-cli #1214 don't add it in main.go, and
    # adk-go's 15 s default cuts off slow /run_sse replies.
    argv.extend(["--write-timeout", GO_WRITE_TIMEOUT])
    notice = ""
    if adk_go_version_at_least(repo_root / "go.mod", ADK_GO_HOST_FLAG_SINCE):
        argv.extend(["--host", LOOPBACK_HOST])
    else:
        # Older adk-go has no -host flag and always listens on every interface.
        notice = (
            f"'{agent}' uses ADK Go older than {ADK_GO_HOST_FLAG_SINCE}, so its "
            "local runtime listens on every network interface and other machines "
            "can call it. Run `go get google.golang.org/adk/v2@latest && go mod "
            f"tidy` in {repo_root} to keep it on this machine."
        )
        logger.warning("%s", notice)
    if otel_to_cloud:
        argv.append("--otel_to_cloud")
    argv.extend(["api", "-path_prefix", "/"])
    # Backfill repo root and nearest `.env` (nearest wins) without overriding shell vars.
    dotenv = {
        **read_dotenv(repo_root / ".env"),
        **read_nearest_dotenv(agent_dir or repo_root),
    }
    env: dict[str, str] = {}
    for key, value in dotenv.items():
        if key not in os.environ:
            env[key] = value
    # Go harness templates enforce it on every route; other Go projects
    # ignore it. Set here, it also replaces one the hub inherited.
    env["ACC_RUNTIME_TOKEN"] = token
    return {
        "argv": argv,
        "cwd": repo_root,
        "env": env,
        "requires_token": True,
        "process_reload": True,
        "startup_timeout_seconds": GO_STARTUP_TIMEOUT_SECONDS,
        "notice": notice,
    }


def build_java_launch_params(
    *,
    agent: str,
    repo_root: Path,
    agent_dir: Path,
    port: int,
    otel_to_cloud: bool,
    error_cls: type[Exception],
) -> dict[str, Any]:
    """Build `RuntimeLaunchPlan` fields for a Gradle-based ADK Java agent."""
    _require_gradle_project(agent, repo_root, "Java", error_cls)
    notice = _otel_unsupported_notice("Java", otel_to_cloud)
    resolve_argv = _make_java_argv_resolver(repo_root, port)
    initial_argv = _try_resolve_argv(resolve_argv)
    env = _compiled_runtime_env(repo_root, agent_dir, port)
    normalize_java_vertex_env(env)
    return {
        "argv": initial_argv,
        "cwd": repo_root,
        "env": env,
        "requires_token": False,
        "process_reload": True,
        "startup_timeout_seconds": JVM_STARTUP_TIMEOUT_SECONDS,
        "notice": notice,
        "build_commands": ([gradle_executable(repo_root), "--quiet", "installDist"],),
        "build_timeout_seconds": BUILD_TIMEOUT_SECONDS,
        "resolve_argv_after_build": resolve_argv,
    }


def build_kotlin_launch_params(
    *,
    agent: str,
    repo_root: Path,
    agent_dir: Path,
    port: int,
    otel_to_cloud: bool,
    error_cls: type[Exception],
) -> dict[str, Any]:
    """Build `RuntimeLaunchPlan` fields for a Gradle-based ADK Kotlin agent."""
    _require_gradle_project(agent, repo_root, "Kotlin", error_cls)
    notice = _otel_unsupported_notice("Kotlin", otel_to_cloud)
    resolve_argv = _make_kotlin_argv_resolver(repo_root)
    initial_argv = _try_resolve_argv(resolve_argv)
    return {
        "argv": initial_argv,
        "cwd": repo_root,
        "env": _compiled_runtime_env(repo_root, agent_dir, port),
        "requires_token": False,
        "process_reload": True,
        "startup_timeout_seconds": JVM_STARTUP_TIMEOUT_SECONDS,
        "notice": notice,
        "build_commands": ([gradle_executable(repo_root), "--quiet", "installDist"],),
        "build_timeout_seconds": BUILD_TIMEOUT_SECONDS,
        "resolve_argv_after_build": resolve_argv,
    }


def build_typescript_launch_params(
    *,
    agent: str,
    repo_root: Path,
    agent_dir: Path,
    port: int,
    otel_to_cloud: bool,
    error_cls: type[Exception],
) -> dict[str, Any]:
    """Build `RuntimeLaunchPlan` fields for an ADK TypeScript agent."""
    if not (repo_root / "package.json").is_file():
        raise error_cls(
            f"Local runtime for TypeScript agent '{agent}' requires package.json in "
            f"{repo_root}."
        )
    notice = _otel_unsupported_notice("TypeScript", otel_to_cloud)
    scripts = _read_package_scripts(repo_root)
    build_cmds: list[list[str]] = []
    if not (repo_root / "node_modules").is_dir():
        build_cmds.append(["npm", "install"])
    if "build" in scripts:
        build_cmds.append(["npm", "run", "build"])

    if "start" in scripts:
        argv = ["npm", "start"]
    else:
        serve_dir = "dist" if "build" in scripts else "."
        argv = [
            "npx",
            "@google/adk-devtools",
            "api_server",
            serve_dir,
            "--host",
            LOOPBACK_HOST,
            "--port",
            str(port),
            "--a2a",
        ]
    return {
        "argv": argv,
        "cwd": repo_root,
        "env": _compiled_runtime_env(repo_root, agent_dir, port),
        "requires_token": False,
        "process_reload": True,
        "startup_timeout_seconds": TS_STARTUP_TIMEOUT_SECONDS,
        "notice": notice,
        "build_commands": tuple(build_cmds),
        "build_timeout_seconds": BUILD_TIMEOUT_SECONDS,
    }


def _require_gradle_project(
    agent: str, repo_root: Path, label: str, error_cls: type[Exception]
) -> None:
    if (
        not (repo_root / "build.gradle.kts").is_file()
        and not (repo_root / "build.gradle").is_file()
    ):
        raise error_cls(
            f"Local runtime for {label} agent '{agent}' requires Gradle "
            "(build.gradle.kts or build.gradle)."
        )


def _otel_unsupported_notice(label: str, otel_to_cloud: bool) -> str:
    if not otel_to_cloud:
        return ""
    notice = f"--otel-to-cloud is not supported for {label} agents; ignoring it."
    logger.warning("%s", notice)
    return notice


def _make_java_argv_resolver(repo_root: Path, port: int) -> Callable[[], list[str]]:
    def _resolve() -> list[str]:
        return [
            str(gradle_start_script(repo_root)),
            f"--server.port={port}",
            f"--server.address={LOOPBACK_HOST}",
            "--logging.level.root=WARN",
            "--logging.level.com.google.adk=INFO",
        ]

    return _resolve


def _make_kotlin_argv_resolver(repo_root: Path) -> Callable[[], list[str]]:
    def _resolve() -> list[str]:
        return [str(gradle_start_script(repo_root))]

    return _resolve


def _try_resolve_argv(resolver: Callable[[], list[str]]) -> list[str]:
    try:
        return resolver()
    except click.ClickException:
        return []


def _compiled_runtime_env(repo_root: Path, agent_dir: Path, port: int) -> dict[str, str]:
    """Backfill repo root and nearest `.env` without overriding shell vars, then bind loopback HOST/PORT."""
    dotenv = {
        **read_dotenv(repo_root / ".env"),
        **read_nearest_dotenv(agent_dir or repo_root),
    }
    env: dict[str, str] = {}
    for key, value in dotenv.items():
        if key not in os.environ:
            env[key] = value
    env["HOST"] = LOOPBACK_HOST
    env["PORT"] = str(port)
    env["APP_URL"] = f"http://{LOOPBACK_HOST}:{port}"
    env["USE_IN_MEMORY_SESSION"] = "true"
    return env


def _read_package_scripts(repo_root: Path) -> dict[str, Any]:
    try:
        data = json.loads((repo_root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else {}
