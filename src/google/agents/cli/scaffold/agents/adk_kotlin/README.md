# {{cookiecutter.project_name}}

A Kotlin agent built with Google's Agent Development Kit (ADK).

> **Experimental template.** Not supported yet:
>
> - Deploy targets other than Cloud Run
> - Live mode (`agents-cli run --mode adk_live`)
> - Session storage other than in-memory
> - BigQuery analytics and Memory Bank
> - `agents-cli eval optimize` and `agents-cli eval dataset synthesize`
> - Traces in Cloud Trace

## Project Structure

```
{{cookiecutter.project_name}}/
├── build.gradle.kts         # Gradle build file
├── settings.gradle.kts      # Gradle project settings
├── gradlew, gradlew.bat     # Gradle wrapper: runs the pinned Gradle version
├── gradle/wrapper/          # Gradle wrapper version and launcher
├── src/main/kotlin/{{cookiecutter.java_package_path}}/
│   ├── Agent.kt             # Agent implementation
│   ├── A2aServer.kt         # A2A agent card and endpoint
│   └── Main.kt              # ADK API and A2A server (development UI with --dev)
├── src/test/kotlin/{{cookiecutter.java_package_path}}/
│   ├── A2aProtocolVersionsTest.kt  # A2A protocol version tests
│   ├── A2aServerTest.kt            # A2A agent card test
│   ├── AgentTest.kt                # Unit tests
│   └── e2e/                        # End-to-end tests
│       ├── integration/            # Server integration tests
│       └── load_test/              # Load tests
├── eval/                    # Eval dataset and config (`agents-cli eval run`)
├── deployment/
│   └── terraform/           # Infrastructure as Code
├── Dockerfile               # Container build
├── GEMINI.md                # AI-assisted development guide
└── Makefile                 # Common commands
```

> **Tip:** Use [Antigravity CLI](https://antigravity.google/) for AI-assisted development - project context is pre-configured in `GEMINI.md`.

## Requirements

- Java 17 or later
- No Gradle install needed: `./gradlew` downloads the version the project pins
- Google Cloud SDK (`gcloud`)
- A Google Cloud project with Gemini platform enabled

## Quick Start

1. **Install dependencies:**
   ```bash
   make install
   ```

2. **Configure environment:**
   ```bash
   cp .env.example .env
   # Edit .env with your Google Cloud project ID
   ```

3. **Run the playground:**
   ```bash
   make playground
   ```
   Open http://localhost:8080 in your browser.

## Commands

| Command | Description |
|---------|-------------|
| `make install` | Download Gradle dependencies |
| `make playground` | Launch local development environment with web UI |
| `make local-backend` | Start the ADK API and A2A server on port 8080 |
| `make test` | Run unit and e2e integration tests |
| `make load-test` | Run load tests (requires running server) |
| `make lint` | Run code quality checks using ktlint |
| `make build` | Build the application |
| `make clean` | Clean build artifacts |
{%- if cookiecutter.deployment_target == 'cloud_run' %}
| `make deploy` | Deploy to Cloud Run |
{%- endif %}
{%- if cookiecutter.deployment_target != 'none' %}
| `make setup-dev-env` | Set up Terraform infrastructure |
{%- endif %}

## Deployment
{%- if cookiecutter.deployment_target == 'cloud_run' %}

### Quick Deploy

```bash
make deploy
```
{%- else %}

This project has no deployment target. Add one with `agents-cli scaffold enhance --deployment-target <target>`.
{%- endif %}

### CI/CD Pipeline
{%- if cookiecutter.cicd_runner == 'google_cloud_build' %}

This project includes CI/CD configuration using **Cloud Build** (`.cloudbuild/` directory).
{%- elif cookiecutter.cicd_runner == 'github_actions' %}

This project includes CI/CD configuration using **GitHub Actions** (`.github/workflows/` directory).
{%- endif %}

See the CI/CD pipeline documentation for detailed deployment instructions.

## Keeping Up-to-Date

To upgrade this project to the latest agents-cli version:

```bash
uvx google-agents-cli scaffold upgrade
```

This intelligently merges updates while preserving your customizations. Use `--dry-run` to preview changes first.

## Learn More

- [ADK for Kotlin Documentation](https://adk.dev/get-started/kotlin/)
- [Gemini platform documentation](https://cloud.google.com/vertex-ai/docs)
