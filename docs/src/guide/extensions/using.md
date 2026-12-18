# Using extensions

Extensions adapt `agents-cli` to a workflow it doesn't ship with, such as a different agent framework, an org's deploy policy, or a command of your own, without forking the tool.

---

## What an extension can do

- **Override a built-in command.** Replace what `create`, `run`, `deploy`, or `eval generate` does. Your command-line arguments pass straight through to the replacement, so the command still feels native.
- **Add a new command.** Expose a workflow the tool doesn't have as `agents-cli <your-command>`.
- **Ship coding-agent skills.** Skills the extension declares are copied into `.agents/skills/` when you add it, so your coding agent knows how to use the extension.

An extension adds skills but can't change existing ones. Skill names starting with `google-agents-cli-` are reserved for the skills `agents-cli setup` installs, and `extension add` stops if a skill folder with the same name exists that this extension didn't install.

No extension can override `info`, `login`, `setup`, `update`, `install`, or the `extension` commands. They always run the built-in, so you can inspect, set up, or repair `agents-cli` in a repo you don't trust yet, and remove a broken extension.

A few things extensions make possible:

- **Swap the agent framework.** Run the lifecycle (`run`, `eval`, `deploy`) on LangChain or the Claude Agent SDK instead of ADK by scaffolding from a framework template that carries its own extension. See [First-party frameworks](first-party.md).
- **Wrap a command with policy.** Run a compliance or SBOM check before the built-in `deploy`.
- **Standardize a team workflow.** Commit an `agents-cli-extension.yaml` so everyone, including CI, gets the same overrides.

---

## How extensions work

An extension contributes two things:

- **Command overrides**: the extension maps a command name to a `run:` command vector, a list such as `["uv", "run", "scripts/custom_deploy.py"]`. When you invoke the command, `agents-cli` runs that vector (no shell) with your arguments appended.
- **Skills**: directories with a `SKILL.md`. The `extension add` command copies them into the skills folder: `<project>/.agents/skills/` at project scope, or `~/.agents/skills/` with `--global`.
    - A skill folder that an extension copied belongs to the extension. The `extension add`, `extension update`, and `extension sync` commands replace the whole folder, so your own files there are lost. To change a skill, copy its folder under a new name. The copy is yours: `agents-cli` never replaces or deletes it.
    - Many coding agents read the project folder, for example Gemini CLI, Antigravity, Codex, and Cursor. Fewer read `~/.agents/skills/`. Claude Code reads `.claude/skills/` instead, so link or copy the skill there yourself.
    - If your home folder is a project, both scopes share `~/.agents/skills/`, so an extension with skills can be installed at only one of them.

Extensions come from these places: any `org/repo` on GitHub, a URL on any git host, a package on PyPI or another Python package index, a local path, or an `agents-cli-extension.yaml` committed at your project root (auto-loaded, no install step). A framework template ships that last kind, so scaffolding from one needs no install. A template ships its skills as files under `.agents/skills/`, and scaffolding copies them like any other file. Only `extension add`, `extension update`, and `extension sync` read the `skills:` field.

---

## Adopt an extension

```bash
agents-cli extension add <ref> [--global] [--ref <branch|tag|sha|:latest> | --version <version|range|:latest>] [--yes]
agents-cli extension list                      # active extensions, their scope, and the commands they contribute
agents-cli extension sync                      # restore pinned extensions and reinstall their skills
agents-cli extension update [<name>] [--to <branch|tag|sha|version|range|:latest>]  # advance or move the pin and replace its skills
agents-cli extension remove <name> [--global]  # drop it, its vendored copy, and skills no other scope uses
agents-cli info                                # active extensions, their sources, and any conflicts
```

An overridden or added command is tagged in `agents-cli --help` with `[↑ <extension>]`, and `agents-cli <command> --help` shows its source, scope, and the `run:` vector it executes.

### Reference forms

| Form | Meaning |
|------|---------|
| `acme/acli-extensions` | any `org/repo` on GitHub |
| `acme/acli-extensions#soc2-deploy` | select one extension from a multi-extension repo |
| `https://git.example.com/acme/acli-extensions` | any git host, over `https://`, `http://`, or `ssh://` |
| `git@git.example.com:acme/acli-extensions` | the same host, in scp form |
| `local@../my-extension` | a local path (for development) |
| `pypi@acme-extensions` | the newest release of a package on PyPI or your package index |
| `pypi@acme-extensions==1.2.0` | a specific release of that package |
| `pypi@acme-extensions>=1.2,<2` | the newest release of that package in a version range |
| `pypi@acme-extensions==1.2.0#core/soc2` | select one extension from a multi-extension package |
| `--ref <branch\|tag\|sha>` | pin a branch, tag, or commit SHA of a git reference |
| `--version 1.9` or `--version '>=1.9,<2'` | pin the newest `vX.Y.Z` release in a version or version range (any git reference) |
| `--ref :latest` or `--version :latest` | pin the latest `vX.Y.Z` release (any git reference) |

Agents CLI clones a URL with your existing git configuration, so whatever already authenticates you to that host (a credential helper or an SSH agent) applies. Agents CLI doesn't ask for or store credentials.

A `pypi@` reference installs an extension from a wheel:

- The wheel comes from the index in `UV_DEFAULT_INDEX`, `UV_INDEX_URL` or `PIP_INDEX_URL`, the first one set, or from PyPI when none is. Credentials in the index URL (`https://<user>:<password>@host/simple`) are sent only to that host.
- The version goes in the reference, as `==<version>` or a version range such as `>=1.2,<2`. `--ref` and `--version` don't apply.
- Without `#<folder>`, Agents CLI uses the extension at the wheel's root, or its only extension. When a wheel holds several, the error lists the references to choose from.
- With `#<folder>`, Agents CLI uses `<folder>/template/` when `<folder>/` itself holds no extension, so `#core/langchain` selects `core/langchain/template/`.
- Installing reads the wheel and never runs package code.

---

## Scopes

- **Project (default)**: recorded in this repo's `.agents-cli/extensions.yaml` (or legacy `agents-cli-extensions.yaml`), with the working copy vendored under `extensions/`. It affects **only this project**, and committing both means teammates and CI get the same overrides.
- **User (`--global`)**: stored in `~/.config/agents-cli/` (`%APPDATA%\agents-cli` on Windows). Applies to every project on the machine, and works *before a project exists*, so you can use it to bootstrap an override.

When both scopes define the same command, **project wins**; `agents-cli info` shows the source.

!!! tip "Prefer project scope"
    A global extension changes commands across every project on the machine. Reach for `--global` only when you need it before a project exists (framework bootstrap) or want it machine-wide.

---

## Trust

Extensions from `google/agents-cli`, `google/agents-cli-extensions` and `google/adk-recipes` are verified and trusted automatically at a release tag such as `v1.2.3`, whether you add them with the shorthand form (`agents-cli extension add <name>`), an `org/repo` reference, or an https or ssh URL. A shorthand name added without `--ref`, or any verified reference added with `--version`, pins a release tag, so it installs without a prompt. An `org/repo` or URL added without `--ref` or `--version` follows the default branch, so it prompts, as does a verified extension at a branch such as `main`, a commit, or any other tag. The `google-agents-cli-extensions` package added with `pypi@` is trusted automatically at any version, when it comes from PyPI rather than an index set in `UV_DEFAULT_INDEX`, `UV_INDEX_URL` or `PIP_INDEX_URL`. Every other reference **prompts before install**, since its commands run arbitrary code when invoked. The `--yes` flag skips the prompt and trusts every extension, so use it only for automation and bootstrap.

---

<a id="lifecycle-lockfile-style"></a>

## Pin and update extensions

Extensions pin exact content, like a lockfile: a git extension pins a commit SHA, and a `pypi@` extension pins a wheel's sha256.

- **`extension add`** resolves the reference to its pin, records it under `extensions:` in `.agents-cli/extensions.yaml` (or legacy `agents-cli-extensions.yaml`), vendors a working copy under `extensions/`, and copies the extension's skills into the skills folder.
    - A git entry records `source` / `ref` / `sha`, where `sha` is the commit, and `version_range` when `--version` was a version or range.
    - `--ref` always names a branch, tag, SHA, or `:latest`, even when it looks like a version (`--ref 1.13`).
    - `--version` takes a version, a version range, or `:latest` for any git extension. `--version 1.9` means the newest 1.9.x release, `--version 1.9.2` means exactly that release, and `--version '>=1.9,<2'` means the newest release in the range. A version inside a range reads the same way, so `--version '1.9,<1.9.5'` means the newest 1.9.x release below 1.9.5. `extension add` picks the newest matching `vX.Y.Z` release tag (and for `google/agents-cli` and `google/agents-cli-extensions`, no newer than your agents-cli) and pins its commit. If no tag qualifies, it fails. The entry records the range in `version_range`, and `ref` records the tag it picked. `--ref :latest` and `--version :latest` pin the newest `vX.Y.Z` release tag (no newer than your agents-cli for `google/agents-cli` and `google/agents-cli-extensions`) without recording a `version_range`. `--ref` and `--version` can't be used together.
    - A `pypi@` entry records `source` / `version` / `sha`. `source` holds the `==<version>` pin, such as `pypi@acme-extensions==1.2.0`, or the version range, such as `pypi@acme-extensions>=1.2,<2`. `version` is the release it picked, and `sha` is the wheel's sha256. A range picks the newest release in it that isn't yanked, and a pre-release only when the range names one. For `google-agents-cli-extensions`, unversioned references, version ranges, and `--to :latest` pick the newest release at or below your agents-cli; an exact `==<version>` pin still installs the version you named.
    - Each copied skill folder gets a `.agents-cli-extension` marker file that holds the extension name and the skill name. A skill folder without this file, or copied under a new folder name, is yours. A folder whose file names another extension belongs to that extension. Neither is overwritten. Don't delete the marker: without it, `agents-cli` treats the folder as yours and no longer replaces or removes it.
    - If a skill folder is yours or another extension's, `extension add` stops with an error, changes no skill, and records nothing.
    - While it copies or deletes skills, `agents-cli` uses hidden folders named `.<name>.incoming` and `.<name>.outgoing` in the skills folder. Don't keep your own files under these names, because they can be overwritten.
- **`agents-cli extension sync`** fetches any missing vendored copy from the pinned SHA, so CI and fresh checkouts get the exact reviewed code, and commands and overrides work immediately. It never advances a pin.
    - It never replaces an existing copy of a git or `pypi@` extension. If the copy was made from a different SHA than `.agents-cli/extensions.yaml` (or legacy `agents-cli-extensions.yaml`) pins, or has no record of its version, `agents-cli extension sync` warns, leaves the copy and its skills as they are, and exits non-zero. To use the pin, delete the copy and run `agents-cli extension sync` again. To move the pin, run `extension update <name> --to <ref>`.
    - It also leaves a symlink or a file at the copy's path as it is, for any extension, and exits non-zero. Delete it and run `agents-cli extension sync` again.
    - It does re-copy a `local@` extension whose source changed since the copy was taken.
    - It re-copies all of an extension's skills when any of them is missing or differs from the vendored copy. Caches such as `__pycache__` and `.DS_Store` don't count.
    - It deletes the skills of extensions that are no longer recorded, for example after a teammate removed one. It deletes none in these cases:
        - An extension list for that skills folder can't be fully read. Fix that list first.
        - The project reaches its `.agents/skills` folder through a link, or `~/.agents/skills` leads to it. Then it deletes none at either scope, because that folder can hold skills that another list records.
        - `~/.agents/skills` leads somewhere else, for example into a project. Then it deletes none from that folder, in any project.
    - If project A links its `.agents` folder to `~/.agents`, A's skills land in `~/.agents/skills`. Running `agents-cli extension sync` in another project doesn't read A's list, so it can delete them. Run `agents-cli extension sync` in A to bring them back.
    - If a skill folder is yours or another extension's, `agents-cli extension sync` warns, skips that extension's skills, still syncs everything else, and exits non-zero.
- **`extension update [name]`** re-resolves pins, re-prompting for trust unless the extension is verified by the agents-cli team. Nothing updates in the background.
    - A git extension advances to the latest commit of the **same tracked ref** (for example, a branch). A pinned tag or SHA stays where it is.
    - A git extension with a `version_range` moves to the newest release in that range (no newer than your agents-cli for `google/agents-cli` and `google/agents-cli-extensions`).
    - A `pypi@` extension stays on its `==<version>` pin, or moves to the newest release in its version range (not newer than your agents-cli for `google-agents-cli-extensions`).
    - `--to` moves the pin of the named extension:
        - for a git extension, to a branch, tag, SHA, version, or version range, for example `extension update langchain --to v1.13.0`, `--to 2`, or `--to '>=2,<3'` (a version or range replaces `version_range`)
        - for a `pypi@` extension, to a release, for example `extension update acme --to 1.3.0` or `--to ==1.3.0`, or to a version range, for example `--to '>=2,<3'`, which replaces the pin in `source`
    - `--to :latest` moves a git extension to its newest `vX.Y.Z` release tag (no newer than your agents-cli for `google/agents-cli` and `google/agents-cli-extensions`), and a `pypi@` extension to the newest release on its index (no newer than your agents-cli for `google-agents-cli-extensions`). When an entry has a `version_range` (or a `pypi@` `source` has a version range), it stays within that range and warns if a newer release is outside it. Without a name it moves every git and `pypi@` extension and skips `local@` extensions. It records the release it picked, so run it again to pick up later releases.
    - It replaces the extension's skills with the new version's skills, and removes any it no longer declares. If it can't delete an old skill folder, it warns and leaves the folder with its marker. The update still counts, and a later `extension update` tries the delete again.
    - If the new skills can't be installed (for example, a new skill would replace a folder that is yours or another extension's), `extension update` skips the extension, changes no skill, and keeps the old pin.
        - In a batch `extension update`, the other extension may drop the skill in its own update. If it's at the same scope and comes later in the list, `extension update` tries this extension once more after it, but only if the old copy could be put back.
        - If copying the new skills fails and putting the old skills back also fails, `extension update` warns which skills may be changed and says to run `extension update` again, which installs the new skills.
- **`extension remove <name> [--global]`** drops the entry and deletes the working copy and the skills it owns. It acts on one scope per call, so an extension installed at both scopes needs a second `remove`.
    - Without `--global`, it checks project scope first, then user scope.
    - With `--global`, it acts on user scope only. Inside a project that also has the extension, use it to remove the user-scope copy.
    - If your home folder is a project and the extension is recorded at both scopes, `remove` keeps the shared skills, because the other install still uses them. To delete them, also run the command that `remove` prints for the other scope.

!!! note "Commit both files"
    For a project-scoped extension, commit both the `extensions:` entry in `.agents-cli/extensions.yaml` (or legacy `agents-cli-extensions.yaml`) and the vendored copy under `extensions/`. Then it works offline: `agents-cli extension sync` restores the vendored copy, command overrides, and skills on a fresh checkout.

    If you also commit `.agents/skills/`, keep the `.agents-cli-extension` files in it: they tell `agents-cli` which skill folders belong to which extension.

---

## Compatibility

An extension can declare the range of `agents-cli` versions it supports in `requires.agents_cli` (see [Authoring](authoring.md#compatibility)). What you see as a user:

- **`agents-cli extension add` / `update`** refuse an out-of-range install when the extension is `error`-mode (and roll back), so you can't install something that won't run on your CLI. A `warn`-mode extension installs with a warning.
- **After a CLI upgrade** that moves an extension out of its range, nothing breaks silently. The extension warns, and an `error`-mode one fails with the range and the fix instead of running the built-in. To move to a version that supports your CLI, run `agents-cli extension update <name> --to <tag, version or range>`, or `--to :latest` for the newest release (with a recorded version range, `--to :latest` stays within it). The commands no extension can override (`info`, `login`, `setup`, `update`, `install`, and `extension`) keep working either way.
- **`agents-cli extension list` and `agents-cli info`** show each extension's `requires` range and flag any that are `! incompatible` with the running CLI.
