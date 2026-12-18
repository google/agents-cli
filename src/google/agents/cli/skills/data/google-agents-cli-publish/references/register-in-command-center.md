# Register an agent in Agent Command Center

`agents-cli hub add` records an agent so Agent Command Center lists it with its owners, repo, framework and eval results. `agents-cli hub add --help` lists every flag; this file covers the decisions.

Use it when the agent was deployed outside agents-cli, `agents-cli hub agents list --project <P> --unlisted` (or `--all`, which adds Cloud Run services) shows it as `unlisted`, or an extension such as Harbor writes eval results for it.

Done when `agents-cli hub agents list --project <home>` shows the agent's row and its state is no longer `unlisted`.

## Fill the record

1. Pass the full resource name: `projects/P/locations/R/services/S` for Cloud Run, `.../reasoningEngines/E` for Agent Runtime (the row's `url`). `agents-cli hub agents list --project P --unlisted` shows unlisted registry entries; `--all` also shows Cloud Run services. Pass a URL only for an agent hosted elsewhere, with `--catalog-project` (the home catalog) and `--deployed-project`.
2. Take each field from the repo and the deployment, never from memory: `name`, `framework` and `language` in `.agents-cli/manifest.yaml` (or legacy `agents-cli-manifest.yaml`), `git remote get-url origin` for the repo (as `github.com/org/name`), `git rev-parse HEAD` (or the deployed SHA) for the ref, and the framework version from `uv.lock` (or the project's lock file).
3. Ask the user for the owners (emails) and the environment if you can't tell. Leave out any flag whose value you can't find.
4. Add `--protocol a2a` only if the agent serves an agent card.

## Fleet and eval source

- An extension's fleet (Substrate, for example): `--target <extension>` with `--fleet PROJECT/ZONE/CLUSTER/NAMESPACE`. Its project must be the home project.
- Eval results an extension reads: `--eval-source EXT=gs://BUCKET/FOLDER`. With no resource, pass `--catalog-project P` to write a remote no-endpoint catalog record (shared by every Command Center instance reading P) or `--local` to write a local record under `~/.config/agents-cli/registry/` with no cloud calls.

## Check, then write

Run with `--dry-run --json` first (pass `--offline` for remote adds if you want zero reads; `--local` is always offline). Show the user the plan (`record`, `path`, `notes`) and wait for a yes. Then run the plan's `command` (`agents-cli` plus its argv): the same flags without `--dry-run --json`, since `--json` alone is refused.

## Link a running deployment to a repo

Use `agents-cli hub link` when an agent is already running on Cloud Run or Agent Runtime (or at a URL) and you want to pair it with a local checkout or git URL and write its catalog record from the repo manifest (`agents-cli hub link --help` for flags):

```bash
agents-cli hub link projects/P/locations/R/services/S ./my-agent --environment prod
```

Passing a local checkout also registers it in `hub.yaml` (it asks before enabling repo-local extensions).

## Undo

`agents-cli hub remove <agent> --environment <env> [--catalog-project P]` deletes the remote record and the catalog marker; the deployment stays. For a local record, run `agents-cli hub remove --local <agent> [--environment <env>]`. To update a field, run `hub add` again: it merges into the existing record by default (pass `--replace` to overwrite instead).
