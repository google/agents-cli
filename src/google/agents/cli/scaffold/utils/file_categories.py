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

"""Which files upgrade and enhance leave alone, merge, or compare 3-way."""

import fnmatch
import re

# Patterns use {agent_directory} placeholder replaced at runtime
FILE_CATEGORIES = {
    "agent_code": [  # Never modified
        # Python agent code
        "{agent_directory}/agent.py",
        "{agent_directory}/tools/**/*.py",
        "{agent_directory}/prompts/**/*.py",
        # Go agent code
        "{agent_directory}/agent.go",
        "{agent_directory}/**/*.go",
        # Java and Kotlin agent code, in the project's package directory. The
        # template's server classes (Main, A2A, app-info) are scaffolding.
        "{agent_directory}/**/Agent.java",
        "{agent_directory}/**/tools/**/*.java",
        "{agent_directory}/**/Agent.kt",
        "{agent_directory}/**/tools/**/*.kt",
        # TypeScript agent code; server.ts and load-env.ts are scaffolding.
        "{agent_directory}/agent.ts",
        "{agent_directory}/tools/**/*.ts",
    ],
    "config_files": [  # Never overwritten
        "deployment/**/*.tfvars",
        ".env",
        "*.env",
    ],
    "user_content": [  # Owned by the user, not the template
        "tests/eval/datasets/*.json",
        "tests/eval/eval_config.yaml",
        "tests/eval/*.py",
        "eval/**",
        "tests/unit/**",
        "tests/integration/**",
        # Java and Kotlin tests
        "src/test/**",
        ".agents-cli/deployment_metadata.json",
        "deployment_metadata.json",
        ".gitignore",
        ".gitattributes",
        "**/README.md",
        "GEMINI.md",
        "AGENTS.md",
        "CLAUDE.md",
    ],
    "dependencies": [  # Special merge handling
        # ACLI config
        ".agents-cli/manifest.yaml",
        "agents-cli-manifest.yaml",
        ".agents-cli/extensions.yaml",
        "agents-cli-extensions.yaml",
        # Python dependencies
        "pyproject.toml",
        # Go dependencies
        "go.mod",
        "go.sum",
        # Java and Kotlin dependencies
        "build.gradle.kts",
        # TypeScript dependencies
        "package.json",
        "package-lock.json",
    ],
    # Everything else is "scaffolding" (3-way compare)
}


def _expand_patterns(patterns: list[str], agent_directory: str) -> list[str]:
    """Expand {agent_directory} placeholder in patterns."""
    return [p.replace("{agent_directory}", agent_directory) for p in patterns]


def matches_any_pattern(path: str, patterns: list[str]) -> bool:
    """Check if path matches any glob pattern, including ** recursive patterns."""
    path = path.replace("\\", "/")

    for pattern in patterns:
        pattern = pattern.replace("\\", "/")

        if fnmatch.fnmatch(path, pattern):
            return True

        if "**" in pattern:
            regex = re.escape(pattern)
            regex = regex.replace(r"\*\*/", "(?:.*/)?")  # **/ = zero or more dirs
            regex = regex.replace(r"\*\*", ".*")
            regex = regex.replace(r"\*", "[^/]*")
            if re.match(f"^{regex}$", path):
                return True

    return False


def categorize_file(path: str, agent_directory: str = "app") -> str:
    """Return the FILE_CATEGORIES key that matches path, or "scaffolding"."""
    for category, patterns in FILE_CATEGORIES.items():
        expanded = _expand_patterns(patterns, agent_directory)
        if matches_any_pattern(path, expanded):
            return category
    return "scaffolding"
