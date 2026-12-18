#!/usr/bin/env python3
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

"""Utility to register a deployed agent with Gemini."""

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import click
import requests
from rich.table import Table

from google.agents.cli._agent_platform import AgentPlatformClient
from google.agents.cli._agent_transport import auth_headers, is_agent_runtime_host
from google.agents.cli._click import (
    directory_option,
    preserve_cwd,
    resolve_caller_path,
)
from google.agents.cli._gcp_project import (
    get_gcp_project_number,
    resolve_gcp_project,
)
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
    progress,
)
from google.agents.cli._output import (
    INTERACTIVE_FIX,
    Console,
    emit,
    programmatic_mode_error,
)
from google.agents.cli._project import (
    DEPLOYMENT_METADATA_RELPATH,
    LEGACY_DEPLOYMENT_METADATA_FILENAME,
    agent_package_name,
    find_project_root,
    read_project_config,
    resolve_deployment_metadata_path,
)
from google.agents.cli._remote import (
    GoogleCloudCredentials,
    build_agent_runtime_card_url,
    fetch_agent_card,
    is_loopback_url,
)
from google.agents.cli._targets import DEPLOYABLE_TARGETS
from google.agents.cli.auth import GCLOUD_LOGIN, get_access_token
from google.agents.cli.hub.marker import strip_marker
from google.agents.cli.scaffold.utils.gcp import (
    get_user_agent,
    get_x_goog_api_client_header,
)
from google.agents.cli.scaffold.utils.language import a2a_base_path
from google.agents.cli.scaffold.utils.logging import display_welcome_banner

# All human-facing output (progress, tables, prompts, errors) goes to stderr so
# that stdout carries only machine-readable JSON from emit().
# highlight=False disables Rich's auto-coloring of numbers/URLs/IDs in our output.
console = Console(stderr=True, highlight=False)


def _strip_callback(
    _ctx: click.Context, _param: click.Parameter, value: str | None
) -> str | None:
    """Click callback to strip whitespace/newlines from option values."""
    return value.strip() if value else value


PUBLISH_GEMINI_SCHEMA = "publish-gemini/v1"
PUBLISH_GEMINI_LIST_SCHEMA = "publish-gemini-list/v1"

# Only intranet Gemini apps can be connected via registration.
_GEMINI_ENTERPRISE_APP_TYPE = "APP_TYPE_INTRANET"


def get_discovery_engine_endpoint(location: str) -> str:
    """Get the appropriate Discovery Engine API endpoint for the given location.

    Args:
        location: The location/region (e.g., 'global', 'us', 'eu')

    Returns:
        The Discovery Engine API endpoint base URL

    Examples:
        >>> get_discovery_engine_endpoint('global')
        'https://discoveryengine.googleapis.com'
        >>> get_discovery_engine_endpoint('eu')
        'https://eu-discoveryengine.googleapis.com'
        >>> get_discovery_engine_endpoint('us')
        'https://us-discoveryengine.googleapis.com'
    """
    if location == "global":
        return "https://discoveryengine.googleapis.com"
    else:
        # Regional endpoints use the format: https://{region}-discoveryengine.googleapis.com
        return f"https://{location}-discoveryengine.googleapis.com"


def parse_agent_runtime_id(agent_runtime_id: str) -> dict[str, str] | None:
    """Parse an Agent Runtime resource name to extract components.

    Args:
        agent_runtime_id: Agent Runtime resource name
            (e.g., projects/PROJECT_NUM/locations/REGION/reasoningEngines/ENGINE_ID)

    Returns:
        Dictionary with 'project', 'location', 'engine_id' keys, or None if invalid format
    """
    parts = agent_runtime_id.split("/")
    if (
        len(parts) == 6
        and parts[0] == "projects"
        and parts[2] == "locations"
        and parts[4] == "reasoningEngines"
    ):
        return {
            "project": parts[1],
            "location": parts[3],
            "engine_id": parts[5],
        }
    return None


def parse_gemini_enterprise_app_id(app_id: str) -> dict[str, str] | None:
    """Parse a Gemini app resource name to extract components.

    Args:
        app_id: Gemini app resource name
            (e.g., projects/{project_number}/locations/{location}/collections/{collection}/engines/{engine_id})

    Returns:
        Dictionary with 'project_number', 'location', 'collection', 'engine_id' keys, or None if invalid format
    """
    parts = app_id.split("/")
    if (
        len(parts) == 8
        and parts[0] == "projects"
        and parts[2] == "locations"
        and parts[4] == "collections"
        and parts[6] == "engines"
    ):
        return {
            "project_number": parts[1],
            "location": parts[3],
            "collection": parts[5],
            "engine_id": parts[7],
        }
    return None


def _build_api_headers(
    access_token: str,
    project_id: str,
    content_type: bool = False,
) -> dict[str, str | bytes]:
    """Build headers for Discovery Engine API requests with user-agent.

    Args:
        access_token: Google Cloud access token
        project_id: GCP project ID or number for billing
        content_type: Whether to include Content-Type header (for POST/PATCH)

    Returns:
        Headers dictionary
    """
    headers: dict[str, str | bytes] = {
        "Authorization": f"Bearer {access_token}",
        "x-goog-user-project": project_id,
        "User-Agent": get_user_agent(),
        "x-goog-api-client": get_x_goog_api_client_header(),
    }
    if content_type:
        headers["Content-Type"] = "application/json"
    return headers


def fetch_agent_card_from_url(url: str) -> dict | None:
    """Return the card as served, or None if it can't be fetched.

    Sends credentials only over https://, using `_agent_transport.auth_headers`
    (an access token for Agent Runtime hosts, an audience-scoped ID token for
    other remote hosts, and no token for loopback). Gemini needs the 0.3 fields
    the 1.0 parse drops.
    """
    try:
        headers: dict[str, str] = {}
        parsed = urlsplit(url)
        if parsed.scheme != "https":
            if not is_loopback_url(url):
                logging.warning(
                    "URL uses %s://; skipping credentials. Use https:// to send auth tokens.",
                    parsed.scheme or "unknown",
                )
        else:
            try:
                headers = auth_headers(url, GoogleCloudCredentials())
            except Exception as auth_err:
                if is_agent_runtime_host(url):
                    raise
                logging.warning(
                    "Could not obtain ID token: %s. Proceeding without "
                    "authentication. If the endpoint requires auth, the request "
                    "will fail.",
                    auth_err,
                )

        return fetch_agent_card(url, headers, timeout=10).raw
    except requests.HTTPError as e:
        is_auth_error = e.response is not None and e.response.status_code in (401, 403)
        hint = (
            (f" Authentication failed. Ensure you are logged in with '{GCLOUD_LOGIN}'.")
            if is_auth_error
            else ""
        )

        logging.warning("HTTP error fetching agent card from %s: %s.%s", url, e, hint)
        return None
    except Exception as e:
        logging.warning("Could not fetch agent card from %s: %s", url, e)
        return None


def construct_agent_card_url_from_metadata(
    metadata: dict,
) -> str | None:
    """Construct agent card URL from deployment metadata (Agent Runtime only).

    Args:
        metadata: Deployment metadata dictionary

    Returns:
        Agent card URL if construction succeeds, None otherwise
    """
    deployment_target = metadata.get("deployment_target")

    if deployment_target == "agent_runtime":
        # For Agent Runtime: construct URL from remote_agent_runtime_id
        remote_agent_runtime_id = metadata.get("remote_agent_runtime_id")
        if remote_agent_runtime_id and remote_agent_runtime_id != "None":
            parsed = parse_agent_runtime_id(remote_agent_runtime_id)
            if parsed:
                location = parsed["location"]
                # Prefer the app_name and language recorded at deploy time so
                # publish works from outside the project dir; fall back to local
                # config for metadata written before they were persisted.
                app_name = metadata.get("app_name")
                if not app_name and metadata.get("agent_directory"):
                    # Metadata from before app_name: the app was the basename.
                    app_name = agent_package_name(metadata["agent_directory"])
                language = metadata.get("language")
                if not app_name or not language:
                    cfg = read_project_config()
                    missing = []
                    if not app_name:
                        app_name = cfg.app_name
                        missing.append("app_name")
                    if not language:
                        language = cfg.language
                        missing.append("language")
                    logging.warning(
                        "deployment_metadata.json is missing one or more fields; "
                        "using the local project config instead. If you are "
                        "publishing from outside the project directory, the A2A "
                        "card URL may be wrong — re-deploy to record them in the "
                        "metadata. Missing fields: %r",
                        missing,
                    )
                a2a_path = a2a_base_path(language, app_name)
                if a2a_path is None:
                    logging.warning(
                        "No A2A base path is defined for language '%s'; defaulting "
                        "to the root path. The agent card URL may be wrong.",
                        language,
                    )
                    a2a_path = ""
                return build_agent_runtime_card_url(
                    location, remote_agent_runtime_id, a2a_path
                )

    return None


def prompt_for_agent_card_url_with_auto_construct(
    metadata: dict | None,
    default_url: str | None = None,
) -> str:
    """Get agent card URL with automatic construction from deployment metadata.

    Args:
        metadata: Deployment metadata dictionary (can be None)
        default_url: Default agent card URL (e.g., from CLI arg)

    Returns:
        Agent card URL
    """
    # If default URL provided, show as smart default
    if default_url:
        console.print("\nAgent card URL provided:")
        console.print(f"  [bold]{default_url}[/]")
        use_default = click.confirm(
            "Use this agent card URL?", default=True, show_default=True
        )
        if use_default:
            return default_url

    # Try to auto-construct from metadata (Agent Runtime only)
    if metadata:
        auto_url = construct_agent_card_url_from_metadata(metadata)

        if auto_url:
            # Successfully constructed from Agent Runtime metadata
            console.print(
                "\n✅ Found Agent Runtime deployment in deployment_metadata.json"
            )
            console.print(f"   Agent card URL: [bold]{auto_url}[/]")

            use_auto = click.confirm(
                "\nUse this agent card URL?", default=True, show_default=True
            )

            if use_auto:
                return auto_url

    # Fallback: manual entry
    console.print("\n[blue]" + "=" * 70 + "[/]")
    console.print("[blue]A2A AGENT CARD URL[/]")
    console.print("[blue]" + "=" * 70 + "[/]")
    console.print(
        "\nEnter your agent card URL manually"
        "\n[blue]Example: https://your-service.run.app/a2a/app/.well-known/agent-card.json[/]"
    )

    agent_card_url = click.prompt(
        "\nAgent card URL",
        type=str,
    ).strip()

    return agent_card_url


def get_agent_runtime_metadata(agent_runtime_id: str) -> tuple[str | None, str | None]:
    """Fetch display_name and description from the deployed Agent Runtime.

    Args:
        agent_runtime_id: Agent Runtime resource name

    Returns:
        Tuple of (display_name, description) - either can be None if not found
    """
    parts = agent_runtime_id.split("/")
    if len(parts) < 6:
        return None, None

    project_id = parts[1]
    location = parts[3]

    try:
        client = AgentPlatformClient(project=project_id, location=location)
        agent_runtime = client.runtimes.get(name=agent_runtime_id)

        api_resource = agent_runtime.api_resource
        display_name = api_resource.display_name if api_resource else None
        description = api_resource.description if api_resource else None

        # The ACC marker is for agents-cli, not for Gemini users.
        return display_name, strip_marker(description) or None
    except Exception as e:
        console.print(f"Warning: Could not fetch metadata from Agent Runtime: {e}")
        return None, None


def prompt_for_agent_runtime_id(default_from_metadata: str | None) -> str:
    """Prompt user for Agent Runtime ID with optional default.

    Args:
        default_from_metadata: Default value from deployment_metadata.json if available

    Returns:
        The Agent Runtime resource name
    """
    if default_from_metadata:
        console.print("\nFound Agent Runtime ID from deployment_metadata.json:")
        console.print(f"  [bold]{default_from_metadata}[/]")
        use_default = click.confirm(
            "Use this Agent Runtime ID?", default=True, show_default=True
        )
        if use_default:
            return default_from_metadata

    console.print(
        "\nEnter your Agent Runtime resource name"
        "\n[blue]Example: projects/123456789/locations/us-east1/reasoningEngines/1234567890[/]"
        "\n(You can find this in the Google Cloud console or deployment_metadata.json)"
    )

    while True:
        agent_runtime_id = click.prompt("Agent Runtime ID", type=str).strip()
        parsed = parse_agent_runtime_id(agent_runtime_id)
        if parsed:
            return agent_runtime_id
        else:
            console.print(
                "❌ Invalid format. Expected: projects/{project}/locations/{location}/reasoningEngines/{id}",
                style="bold red",
            )


def list_gemini_enterprise_apps(
    project_number: str,
    location: str = "global",
) -> list[dict] | None:
    """List available Gemini apps in a project.

    Args:
        project_number: GCP project number
        location: Location (global, us, or eu)

    Returns:
        List of engine dictionaries with 'name' and 'displayName' keys, or None on error
    """
    try:
        access_token = get_access_token()
        base_endpoint = get_discovery_engine_endpoint(location)
        url = (
            f"{base_endpoint}/v1alpha/projects/{project_number}/"
            f"locations/{location}/collections/default_collection/engines"
        )
        headers = _build_api_headers(access_token, project_number)

        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()

        data = response.json()
        engines = data.get("engines", [])

        # Filter for Gemini apps
        return [e for e in engines if e.get("appType") == _GEMINI_ENTERPRISE_APP_TYPE]

    except requests.exceptions.HTTPError as e:
        if (
            hasattr(e, "response")
            and e.response is not None
            and e.response.status_code == 404
        ):
            # No engines found or collection doesn't exist
            return []
        error_code = (
            e.response.status_code
            if hasattr(e, "response") and e.response is not None
            else "unknown"
        )
        logging.warning("Could not list Gemini apps: HTTP %s", error_code)
        return None
    except Exception as e:
        logging.warning("Could not list Gemini apps: %s", e)
        return None


def prompt_for_gemini_enterprise_components(
    default_project: str | None = None,
) -> str:
    """Prompt user for Gemini app resource components and construct full ID.

    Attempts to list available apps across all common locations in the project.
    Falls back to manual entry if listing fails or user chooses custom entry.

    Args:
        default_project: Default project number from Agent Runtime ID (unused, kept for compatibility)

    Returns:
        Full Gemini app resource name
    """
    console.print("\n[blue]" + "=" * 70 + "[/]")
    console.print("[blue]GEMINI APP CONFIGURATION[/]")
    console.print("[blue]" + "=" * 70 + "[/]")

    # Get current project ID from auth defaults
    current_project_id = resolve_gcp_project()
    project_id = None
    project_number = None

    if current_project_id:
        console.print(f"\n✓ Current project: {current_project_id}")
        use_current = click.confirm(
            "\nUse this project for the Gemini app?", default=True
        )
        if use_current:
            project_id = current_project_id
        else:
            project_id = click.prompt("Enter project ID", type=str).strip()
    else:
        console.print(
            "\nYou need to provide the Gemini app details."
            "\nFind these in the Google Cloud console."
        )
        project_id = click.prompt("Project ID", type=str).strip()

    # Convert project ID to project number
    console.print(f"[dim]Looking up project number for '{project_id}'...[/]")
    project_number = get_gcp_project_number(project_id)
    if not project_number:
        logging.warning("Could not find project number for '%s'", project_id)
        console.print("Please enter the project number directly:")
        project_number = click.prompt("Project number", type=str).strip()
    else:
        console.print(f"✓ Project number: {project_number}")

    # Search across all common locations
    console.print(f"\n[dim]Searching for Gemini apps in {project_id}...[/]")
    all_engines = []
    common_locations = ["global", "us", "eu"]

    for location in common_locations:
        engines = list_gemini_enterprise_apps(project_number, location)
        if engines:
            # Add location info to each engine for display
            for engine in engines:
                engine["_location"] = location
            all_engines.extend(engines)

    # Show results if any apps found
    if len(all_engines) > 0:
        console.print(f"\n✓ Found {len(all_engines)} Gemini app(s):\n")

        # Display available apps with numbers
        for idx, engine in enumerate(all_engines, 1):
            display_name = engine.get("displayName", "N/A")
            location = engine.get("_location", "N/A")
            # Extract short ID from full name
            full_name = engine.get("name", "")
            parts = full_name.split("/")
            short_id = parts[-1] if parts else "N/A"

            console.print(f"  [{idx}] {display_name} [dim]({location})[/]")
            console.print(f"      ID: {short_id}")

        # Add option for custom entry
        console.print("\n  [0] Enter a custom Gemini app ID\n")

        # Prompt for selection
        while True:
            try:
                selection = click.prompt(
                    f"Select an app (0-{len(all_engines)})",
                    type=int,
                    default=1 if len(all_engines) == 1 else None,
                )

                if 0 <= selection <= len(all_engines):
                    break
                else:
                    console.print(
                        f"Please enter a number between 0 and {len(all_engines)}"
                    )
            except (ValueError, click.exceptions.Abort):
                console.print("Invalid input. Please enter a number.")
                raise

        # If user selected an existing app
        if selection > 0:
            selected_engine = all_engines[selection - 1]
            full_id = selected_engine.get("name")

            console.print("\n✓ Selected Gemini app:")
            console.print(f"  [bold]{full_id}[/]")
            confirmed = click.confirm("Use this app?", default=True)

            if confirmed:
                return full_id

            # If not confirmed, restart the whole process
            console.print("\nLet's try again...")
            return prompt_for_gemini_enterprise_components(default_project)

        # If user selected custom entry (0), fall through to manual entry

    else:
        console.print(f"\n⚠️  No Gemini apps found in project {project_number}")
        console.print("You can enter the details manually or try a different project.\n")
        retry = click.confirm("Try a different project?", default=False)
        if retry:
            return prompt_for_gemini_enterprise_components(None)

    # Manual entry flow
    console.print("\n[blue]Manual Configuration[/]")
    console.print(
        "\nEnter your Gemini app details.\nFind these in the Google Cloud console."
    )

    # Get location for manual entry
    console.print("\nGemini apps are typically in: global, us, or eu")
    location = click.prompt(
        "Location/Region",
        type=str,
        default="global",
        show_default=True,
    ).strip()

    # Get short ID
    console.print(
        "\nEnter your Gemini app ID (from the 'ID' column of the apps list)."
        "\n[blue]Example: gemini-enterprise-123456_1234567890[/]"
    )
    ge_short_id = click.prompt("Gemini app ID", type=str).strip()

    # Construct full resource name
    full_id = f"projects/{project_number}/locations/{location}/collections/default_collection/engines/{ge_short_id}"

    console.print("\nConstructed Gemini app ID:")
    console.print(f"  [bold]{full_id}[/]")
    confirmed = click.confirm("Is this correct?", default=True)

    if confirmed:
        return full_id

    # If not confirmed, restart
    console.print("\nLet's try again...")
    return prompt_for_gemini_enterprise_components(default_project)


def get_gemini_enterprise_console_url(
    gemini_enterprise_app_id: str, project_id: str
) -> str | None:
    """Construct the Google Cloud console URL for a Gemini app.

    Args:
        gemini_enterprise_app_id: Full Gemini app resource name
        project_id: GCP project ID (not number)

    Returns:
        Console URL string, or None if parsing fails
    """
    parsed = parse_gemini_enterprise_app_id(gemini_enterprise_app_id)
    if not parsed:
        return None

    location = parsed["location"]
    engine_id = parsed["engine_id"]

    return (
        f"https://console.cloud.google.com/gemini-enterprise/locations/{location}/"
        f"engines/{engine_id}/overview/dashboard?project={project_id}"
    )


def _match_adk_agent(agent: dict, agent_runtime_id: str) -> bool:
    """Whether ``agent`` is the ADK registration for ``agent_runtime_id``."""
    adk_def = agent.get("adkAgentDefinition") or agent.get("adk_agent_definition") or {}
    prov_re = (
        adk_def.get("provisionedReasoningEngine")
        or adk_def.get("provisioned_reasoning_engine")
        or {}
    )
    re_name = prov_re.get("reasoningEngine") or prov_re.get("reasoning_engine") or ""
    return re_name == agent_runtime_id


def _match_a2a_agent(agent: dict, card_url: str | None) -> bool:
    """Whether ``agent``'s stored card has the same ``url`` as ``card_url``.

    Compares the card's ``url`` (the RPC endpoint, e.g. ``.../a2a/<dir>``), not
    the ``.well-known/agent-card.json`` fetch URL: the Gemini app stores the card body, so
    matching on the fetch URL never hits and re-publish would duplicate.
    """
    if not card_url:
        return False
    a2a_def = agent.get("a2aAgentDefinition") or agent.get("a2a_agent_definition") or {}
    raw_card = a2a_def.get("jsonAgentCard") or a2a_def.get("json_agent_card") or "{}"
    try:
        return json.loads(raw_card).get("url") == card_url
    except json.JSONDecodeError:
        return False


def _find_existing_agent(
    *,
    list_url: str,
    headers: dict[str, str | bytes],
    match: Callable[[dict], bool],
) -> dict | None:
    """Return the first registered agent satisfying ``match``, scanning all pages."""
    params = {"pageSize": 100}
    while True:
        resp = requests.get(list_url, headers=headers, params=params, timeout=30)
        _raise_for_status_with_body(resp)
        data = resp.json()
        existing = next((a for a in data.get("agents", []) if match(a)), None)
        if existing or not data.get("nextPageToken"):
            return existing
        params["pageToken"] = data["nextPageToken"]


def _upsert_agent(
    *,
    list_url: str,
    base_endpoint: str,
    headers: dict[str, str | bytes],
    payload: dict,
    match: Callable[[dict], bool],
) -> tuple[dict, str]:
    """Create the registration, or PATCH the existing match.

    The agents.create endpoint assigns a server-side ID and allows duplicates, so
    we look up an existing registration first (scanning all pages) and update it in
    place when found. The lookup runs before the write block so a list failure
    fails closed (propagates) rather than falling through to create a duplicate.

    Returns:
        Tuple of (API response dict, action) where action is "created" or "updated".
    """
    existing_agent = _find_existing_agent(list_url=list_url, headers=headers, match=match)

    if existing_agent:
        update_url = f"{base_endpoint}/v1alpha/{existing_agent['name']}"
        console.print(f"  Updating existing agent: {existing_agent['name']}")
        response = requests.patch(update_url, headers=headers, json=payload, timeout=30)
        action = "updated"
    else:
        console.print("  No matching agent found; creating a new registration.")
        response = requests.post(list_url, headers=headers, json=payload, timeout=30)
        action = "created"
    _raise_for_status_with_body(response)

    result = response.json()
    console.print(f"\n✅ Successfully {action} agent registration!")
    console.print(f"   Agent Name:\n   {result.get('name', 'N/A')}")
    return result, action


def _raise_for_status_with_body(response: requests.Response) -> None:
    """``raise_for_status()``, keeping the API's error body in the message."""
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as err:
        raise requests.exceptions.HTTPError(
            f"{err}\n   Response: {response.text}", response=response
        ) from err


def register_a2a_agent(
    *,
    agent_card: dict,
    agent_card_url: str,
    gemini_enterprise_app_id: str,
    display_name: str,
    description: str,
    project_id: str | None = None,
    authorization_id: str | None = None,
) -> tuple[dict, str]:
    """Register an A2A agent with Gemini, updating in place if it exists.

    Looks up an existing registration for the same agent card URL and PATCHes it;
    otherwise creates a new one.

    Args:
        agent_card: Agent card dictionary fetched from the agent
        agent_card_url: URL where the agent card was fetched from
        gemini_enterprise_app_id: Full Gemini app resource name
        display_name: Display name for the agent in Gemini
        description: Description of the agent
        project_id: Optional GCP project ID for billing
        authorization_id: Optional OAuth authorization ID

    Returns:
        Tuple of (API response dict, action) where action is "created" or "updated".

    Raises:
        requests.HTTPError: If the API request fails
        ValueError: If gemini_enterprise_app_id format is invalid
    """
    parsed = parse_gemini_enterprise_app_id(gemini_enterprise_app_id)
    if not parsed:
        raise ValueError(
            f"Invalid Gemini app ID format. Expected: "
            f"projects/{{project_number}}/locations/{{location}}/collections/{{collection}}/engines/{{engine_id}}, "
            f"got: {gemini_enterprise_app_id}"
        )

    project_number = parsed["project_number"]
    as_location = parsed["location"]
    collection = parsed["collection"]
    engine_id = parsed["engine_id"]

    # Use provided project ID or fallback to project number from the Gemini app
    if not project_id:
        project_id = project_number

    access_token = get_access_token()
    base_endpoint = get_discovery_engine_endpoint(as_location)
    url = (
        f"{base_endpoint}/v1alpha/projects/{project_number}/"
        f"locations/{as_location}/collections/{collection}/engines/{engine_id}/"
        "assistants/default_assistant/agents"
    )
    headers = _build_api_headers(access_token, project_id, content_type=True)

    # Build payload with A2A agent definition
    payload = {
        "displayName": display_name,
        "description": description,
        "icon": {
            "uri": "https://fonts.gstatic.com/s/i/short-term/release/googlesymbols/smart_toy/default/24px.svg"
        },
        "a2aAgentDefinition": {"jsonAgentCard": json.dumps(agent_card)},
    }

    # Add authorization config if provided
    if authorization_id:
        payload["authorizationConfig"] = {"agentAuthorization": authorization_id}

    console.print("\n[blue]Registering A2A agent with Gemini...[/]")
    console.print(f"  Agent Card URL: {agent_card_url}")
    console.print(f"  Gemini app: {gemini_enterprise_app_id}")
    console.print(f"  Display Name: {display_name}")

    return _upsert_agent(
        list_url=url,
        base_endpoint=base_endpoint,
        headers=headers,
        payload=payload,
        match=lambda agent: _match_a2a_agent(agent, agent_card.get("url")),
    )


def register_agent(
    *,
    agent_runtime_id: str,
    gemini_enterprise_app_id: str,
    display_name: str,
    description: str,
    tool_description: str,
    project_id: str | None = None,
    authorization_id: str | None = None,
) -> tuple[dict, str]:
    """Register an Agent Runtime deployment with Gemini, updating in place if it exists.

    Looks up an existing registration for the same reasoning engine and PATCHes it;
    otherwise creates a new one.

    Args:
        agent_runtime_id: Agent Runtime resource name (e.g., projects/.../reasoningEngines/...)
        gemini_enterprise_app_id: Full Gemini app resource name
            (e.g., projects/{project_number}/locations/{location}/collections/{collection}/engines/{engine_id})
        display_name: Display name for the agent in Gemini
        description: Description of the agent
        tool_description: Description of what the tool does
        project_id: Optional GCP project ID for billing (extracted from agent_runtime_id if not provided)
        authorization_id: Optional OAuth authorization ID
            (e.g., projects/{project_number}/locations/global/authorizations/{auth_id})

    Returns:
        Tuple of (API response dict, action) where action is "created" or "updated".

    Raises:
        requests.HTTPError: If the API request fails
        ValueError: If gemini_enterprise_app_id format is invalid
    """
    parsed = parse_gemini_enterprise_app_id(gemini_enterprise_app_id)
    if not parsed:
        raise ValueError(
            f"Invalid Gemini app ID format. Expected: "
            f"projects/{{project_number}}/locations/{{location}}/collections/{{collection}}/engines/{{engine_id}}, "
            f"got: {gemini_enterprise_app_id}"
        )

    project_number = parsed["project_number"]
    as_location = parsed["location"]
    collection = parsed["collection"]
    engine_id = parsed["engine_id"]

    # Use project from the Agent Runtime if not explicitly provided (for billing header)
    if not project_id:
        parsed_agent = parse_agent_runtime_id(agent_runtime_id)
        if parsed_agent:
            project_id = parsed_agent["project"]
        else:
            project_id = project_number

    # Get access token
    access_token = get_access_token()

    # Build API endpoint with regional support
    base_endpoint = get_discovery_engine_endpoint(as_location)
    url = (
        f"{base_endpoint}/v1alpha/projects/{project_number}/"
        f"locations/{as_location}/collections/{collection}/engines/{engine_id}/"
        "assistants/default_assistant/agents"
    )

    # Request headers
    headers = _build_api_headers(access_token, project_id, content_type=True)

    # Request body
    payload: dict = {
        "displayName": display_name,
        "description": description,
        "icon": {
            "uri": "https://fonts.gstatic.com/s/i/short-term/release/googlesymbols/smart_toy/default/24px.svg"
        },
        "adk_agent_definition": {
            "tool_settings": {"tool_description": tool_description},
            "provisioned_reasoning_engine": {"reasoning_engine": agent_runtime_id},
        },
    }

    # Add OAuth authorization if provided (at top level, not inside adk_agent_definition)
    if authorization_id:
        payload["authorization_config"] = {"tool_authorizations": [authorization_id]}

    console.print("\n[blue]Registering agent with Gemini...[/]")
    console.print(f"  Agent Runtime: {agent_runtime_id}")
    console.print(f"  Gemini app: {gemini_enterprise_app_id}")
    console.print(f"  Display Name: {display_name}")

    return _upsert_agent(
        list_url=url,
        base_endpoint=base_endpoint,
        headers=headers,
        payload=payload,
        match=lambda agent: _match_adk_agent(agent, agent_runtime_id),
    )


def _list_gemini_enterprise_apps(project_id: str | None, interactive: bool) -> None:
    """List Gemini apps across all locations for the given project.

    Renders a rich table in interactive mode; emits a JSON ``{"apps": [...]}``
    line in non-interactive mode for LLM/CI consumers.
    """
    resolved_project_id = resolve_gcp_project(project_id)
    if not resolved_project_id:
        raise click.ClickException(
            "Could not determine GCP project.\n"
            "  Pass --project-id or set a default project with:\n"
            "    gcloud config set project PROJECT_ID"
        )

    pn = get_gcp_project_number(resolved_project_id)
    if not pn:
        raise click.ClickException(
            f"Could not resolve project number for '{resolved_project_id}'."
        )

    progress("list_apps", f"Listing Gemini apps in {resolved_project_id}")
    if interactive:
        console.print(f"[dim]Searching for Gemini apps in {resolved_project_id}...[/]")

    locations = ["global", "us", "eu"]
    all_engines: list[tuple[str, dict]] = []
    for loc in locations:
        engines = list_gemini_enterprise_apps(pn, loc)
        if engines:
            for engine in engines:
                all_engines.append((loc, engine))

    apps_payload = [
        {
            "display_name": engine.get("displayName"),
            "location": loc,
            "name": engine.get("name"),
        }
        for loc, engine in all_engines
    ]
    if output_mode() is not OutputMode.HUMAN:
        emit_result(
            {
                "schema": PUBLISH_GEMINI_LIST_SCHEMA,
                "project": resolved_project_id,
                "apps": apps_payload,
            }
        )
        return

    if not interactive:
        emit({"apps": apps_payload})
        return

    if not all_engines:
        console.print(f"\nNo Gemini apps found in project {resolved_project_id}.")
        return

    table = Table(title=f"Gemini apps — {resolved_project_id}")
    table.add_column("Display Name", style="bold")
    table.add_column("Location")
    table.add_column("Resource Name", style="dim")

    for loc, engine in all_engines:
        table.add_row(
            engine.get("displayName", "—"),
            loc,
            engine.get("name", "—"),
        )

    console.print()
    console.print(table)


def default_registration_type(
    *, deployment_target: str | None, is_a2a: bool, has_agent_card_url: bool
) -> str:
    """Pick the Gemini registration path.

    An explicit agent card URL forces A2A. Agent Runtime defaults to native ADK
    invocation (``:streamQuery``); Cloud Run / GKE have no reasoning engine, so
    they register over A2A.
    """
    if has_agent_card_url:
        return "a2a"
    if deployment_target == "agent_runtime":
        return "adk"
    if is_a2a:
        return "a2a"
    return "adk"


def _finalize_registration(
    *,
    result: dict,
    action: str,
    registration_type: str,
    gemini_enterprise_app_id: str,
    project_id: str | None,
    interactive: bool,
) -> None:
    """Show the console link and, in non-interactive mode, emit a JSON result."""
    console_url = None
    console_project_id = resolve_gcp_project(project_id)
    if console_project_id:
        console_url = get_gemini_enterprise_console_url(
            gemini_enterprise_app_id, console_project_id
        )
        if console_url:
            console.print(
                f"\n🔗 View in Console:\n   [link={console_url}]{console_url}[/link]"
            )

    payload = {
        "status": "ok",
        "action": action,
        "registration_type": registration_type,
        "agent_name": result.get("name"),
        "gemini_enterprise_app_id": gemini_enterprise_app_id,
        "console_url": console_url,
    }
    if output_mode() is not OutputMode.HUMAN:
        emit_result({"schema": PUBLISH_GEMINI_SCHEMA, **payload})
        return

    if not interactive:
        emit(payload)


def _resolve_gemini_app_id(
    gemini_app_id: str | None, legacy_gemini_app_id: str | None
) -> str | None:
    """Pick the Gemini app ID from the flags, then the environment.

    The flag and env var names from before the Gemini rebrand still work, because
    projects generated by earlier versions pass them from their Makefile.
    """
    if gemini_app_id and legacy_gemini_app_id and gemini_app_id != legacy_gemini_app_id:
        raise click.UsageError(
            "--gemini-app-id and --gemini-enterprise-app-id disagree; "
            "pass only --gemini-app-id."
        )
    if gemini_app_id or legacy_gemini_app_id:
        return gemini_app_id or legacy_gemini_app_id
    for env_var in ("GEMINI_APP_ID", "ID", "GEMINI_ENTERPRISE_APP_ID"):
        value = os.getenv(env_var, "").strip()
        if value:
            return value
    return None


_GEMINI_APP_ID_REQUIRED = (
    "Gemini app ID is required. Pass --gemini-app-id, set the GEMINI_APP_ID "
    "environment variable, or pass --interactive for interactive mode."
)


@click.command("gemini")
@json_output(events=True)
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--agent-runtime-id",
    envvar="AGENT_RUNTIME_ID",
    callback=_strip_callback,
    help="Resource name of the deployment on Agent Runtime in Gemini platform "
    "(e.g., projects/.../reasoningEngines/...). "
    "If not provided, reads from deployment_metadata.json.",
)
@click.option(
    "--metadata-file",
    default=None,
    help=(
        "Path to deployment metadata file "
        f"(default: {DEPLOYMENT_METADATA_RELPATH}, or legacy {LEGACY_DEPLOYMENT_METADATA_FILENAME})."
    ),
)
@click.option(
    "--gemini-app-id",
    callback=_strip_callback,
    help="Gemini app full resource name "
    "(e.g., projects/{project_number}/locations/{location}/collections/{collection}/engines/{engine_id}). "
    "If not provided, the command will prompt you interactively. "
    "Can also be set via the GEMINI_APP_ID env var.",
)
# Pre-rebrand name of --gemini-app-id; see _resolve_gemini_app_id.
@click.option(
    "--gemini-enterprise-app-id",
    "legacy_gemini_app_id",
    callback=_strip_callback,
    hidden=True,
)
@click.option(
    "--display-name",
    envvar="GEMINI_DISPLAY_NAME",
    callback=_strip_callback,
    help="Display name for the agent.",
)
@click.option(
    "--description",
    envvar="GEMINI_DESCRIPTION",
    callback=_strip_callback,
    help="Description of the agent.",
)
@click.option(
    "--tool-description",
    envvar="GEMINI_TOOL_DESCRIPTION",
    callback=_strip_callback,
    help="Description of what the tool does.",
)
@click.option(
    "--project-id",
    "--project",
    envvar="GOOGLE_CLOUD_PROJECT",
    callback=_strip_callback,
    help="GCP project ID (extracted from agent-runtime-id if not provided).",
)
@click.option(
    "--authorization-id",
    envvar="GEMINI_AUTHORIZATION_ID",
    callback=_strip_callback,
    help="OAuth authorization resource name "
    "(e.g., projects/{project_number}/locations/global/authorizations/{auth_id}).",
)
@click.option(
    "--agent-card-url",
    envvar="AGENT_CARD_URL",
    callback=_strip_callback,
    help="URL to fetch the agent card for A2A agents "
    "(e.g., https://your-service.run.app/a2a/app/.well-known/agent-card.json). "
    "If provided, registers as an A2A agent instead of ADK agent.",
)
@click.option(
    "--deployment-target",
    "-d",
    envvar="DEPLOYMENT_TARGET",
    type=click.Choice(DEPLOYABLE_TARGETS, case_sensitive=False),
    help="Deployment target (agent_runtime, cloud_run, or gke).",
)
@click.option(
    "--project-number",
    envvar="PROJECT_NUMBER",
    callback=_strip_callback,
    help="GCP project number. Used as default when prompting for the Gemini app.",
)
@click.option(
    "--registration-type",
    envvar="REGISTRATION_TYPE",
    type=click.Choice(["a2a", "adk"], case_sensitive=False),
    help="Registration type: 'a2a' for A2A agents (requires agent card URL), "
    "'adk' for ADK agents on Agent Runtime (requires an Agent Runtime ID). "
    "If not provided, auto-detected from metadata or prompted.",
)
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    default=False,
    help="Enable interactive prompts for human use.",
)
@click.option(
    "--yes",
    "-y",
    "--auto-approve",
    "yes",
    is_flag=True,
    default=False,
    help="Explicitly run non-interactively (the default; conflicts with -i/--interactive).",
)
@click.option(
    "--list",
    "list_apps",
    is_flag=True,
    default=False,
    help="List Gemini apps in the current project and exit.",
)
def register_gemini(
    *,
    directory: Path | None,
    agent_runtime_id: str | None,
    metadata_file: str | None,
    gemini_app_id: str | None,
    legacy_gemini_app_id: str | None,
    display_name: str | None,
    description: str | None,
    tool_description: str | None,
    project_id: str | None,
    authorization_id: str | None,
    agent_card_url: str | None,
    deployment_target: str | None,
    project_number: str | None,
    registration_type: str | None,
    interactive: bool,
    yes: bool,
    list_apps: bool,
) -> None:
    """Register a deployed agent with Gemini.

    All required parameters must be supplied as flags in programmatic mode.
    Pass --interactive to be guided through missing values interactively.

    \b
    Use --list to list Gemini apps in the current project:
      agents-cli publish gemini --list
    """
    # Non-interactive mode is the default on publish gemini; -y/--yes/--auto-approve
    # is accepted for cross-command consistency and only enforces non-interactive mode.
    if interactive and yes:
        raise click.UsageError(
            "-i/--interactive and -y/--yes/--auto-approve cannot be combined."
        )
    with preserve_cwd() as caller_cwd:
        target_dir: Path | None = None
        if directory is not None:
            resolved_dir = directory.resolve()
            target_dir = find_project_root(resolved_dir) or resolved_dir
        if metadata_file is not None:
            resolved_metadata_path: Path | None = resolve_caller_path(
                metadata_file, caller_cwd, fallback_dir=target_dir
            )
        else:
            base_dir = target_dir or Path.cwd()
            resolved_metadata_path = resolve_deployment_metadata_path(base_dir)
            if resolved_metadata_path is None:
                project_root = find_project_root(base_dir)
                if project_root is not None:
                    resolved_metadata_path = resolve_deployment_metadata_path(
                        project_root
                    )
        if target_dir is not None:
            os.chdir(target_dir)

        prev_quiet = console.quiet
        if output_mode() is not OutputMode.HUMAN:
            console.quiet = True
        try:
            _run_register_gemini(
                agent_runtime_id=agent_runtime_id,
                metadata_path=resolved_metadata_path,
                gemini_app_id=gemini_app_id,
                legacy_gemini_app_id=legacy_gemini_app_id,
                display_name=display_name,
                description=description,
                tool_description=tool_description,
                project_id=project_id,
                authorization_id=authorization_id,
                agent_card_url=agent_card_url,
                deployment_target=deployment_target,
                project_number=project_number,
                registration_type=registration_type,
                interactive=interactive,
                list_apps=list_apps,
            )
        finally:
            console.quiet = prev_quiet


def _run_register_gemini(
    *,
    agent_runtime_id: str | None,
    metadata_path: Path | None,
    gemini_app_id: str | None,
    legacy_gemini_app_id: str | None,
    display_name: str | None,
    description: str | None,
    tool_description: str | None,
    project_id: str | None,
    authorization_id: str | None,
    agent_card_url: str | None,
    deployment_target: str | None,
    project_number: str | None,
    registration_type: str | None,
    interactive: bool,
    list_apps: bool,
) -> None:
    if list_apps:
        _list_gemini_enterprise_apps(project_id, interactive)
        return

    progress("resolve", "Resolving Gemini registration parameters")
    requested_gemini_app_id = _resolve_gemini_app_id(gemini_app_id, legacy_gemini_app_id)

    # The banner is human decoration printed to stdout; in non-interactive mode
    # stdout must stay pure JSON for machine consumers, so only show it interactively.
    if interactive:
        display_welcome_banner(register_mode=True)

    # Read metadata file once to determine agent type and deployment target
    metadata = None
    try:
        if metadata_path is not None and metadata_path.exists():
            with open(metadata_path, encoding="utf-8") as f:
                metadata = json.load(f)
    except (json.JSONDecodeError, KeyError, FileNotFoundError):
        pass

    provided_agent_card_url = agent_card_url or (
        os.getenv("AGENT_CARD_URL", "").strip() or None
    )

    # Determine registration type (a2a vs adk)
    resolved_registration_type = registration_type
    if not resolved_registration_type:
        if provided_agent_card_url or metadata:
            resolved_registration_type = default_registration_type(
                deployment_target=(
                    deployment_target
                    or (metadata.get("deployment_target") if metadata else None)
                ),
                is_a2a=metadata.get("is_a2a", False) if metadata else False,
                has_agent_card_url=bool(provided_agent_card_url),
            )
        elif interactive:
            # No metadata, no agent card URL - prompt user to choose
            console.print("[blue]No deployment metadata found.[/]")
            console.print(
                "\nSelect registration type:\n"
                "  [1] A2A - Agent-to-Agent protocol (requires agent card URL)\n"
                "  [2] ADK - Agent Development Kit on Agent Runtime in Gemini platform (requires an Agent Runtime ID)\n"
            )
            choice = click.prompt(
                "Registration type (1 or 2)",
                type=click.Choice(["1", "2"]),
                default="1",
            )
            resolved_registration_type = "a2a" if choice == "1" else "adk"
        else:
            raise programmatic_mode_error(
                "--registration-type is required",
                (
                    "--registration-type <a2a|adk>",
                    "a2a needs --agent-card-url, adk needs --agent-runtime-id",
                ),
                INTERACTIVE_FIX,
            )

    # Log the registration type
    if resolved_registration_type == "a2a":
        console.print("[blue]→ A2A registration mode[/]")
    else:
        console.print("[blue]→ ADK registration mode[/]")

    # Set up agent_card_url for A2A mode
    if resolved_registration_type == "a2a":
        if interactive:
            if not provided_agent_card_url:
                agent_card_url = prompt_for_agent_card_url_with_auto_construct(
                    metadata, None
                )
            else:
                agent_card_url = prompt_for_agent_card_url_with_auto_construct(
                    metadata, provided_agent_card_url
                )
        else:
            # Non-interactive (--yes or strict programmatic): use provided URL or auto-construct
            if provided_agent_card_url:
                agent_card_url = provided_agent_card_url
                console.print(f"Using agent card URL: {agent_card_url}")
            elif metadata:
                # Try to auto-construct from metadata
                auto_url = construct_agent_card_url_from_metadata(metadata)
                if auto_url:
                    agent_card_url = auto_url
                    console.print(
                        f"Using auto-constructed agent card URL: {agent_card_url}"
                    )
                else:
                    raise click.ClickException(
                        "Agent card URL is required for A2A registration. "
                        "Set the AGENT_CARD_URL environment variable or pass --interactive for interactive mode."
                    )
            else:
                raise click.ClickException(
                    "Agent card URL is required for A2A registration. "
                    "Set the AGENT_CARD_URL environment variable or pass --interactive for interactive mode."
                )
        if not deployment_target:
            deployment_target = (
                metadata.get("deployment_target", "cloud_run")
                if metadata
                else "cloud_run"
            )

        if deployment_target == "agent_runtime":
            logging.warning(
                "A2A registration on Agent Runtime is not recommended for "
                "the Gemini app; prefer ADK registration "
                "(--registration-type adk), which the Gemini app invokes "
                "natively via :streamQuery. Proceeding because A2A was requested "
                "explicitly."
            )
    else:
        # ADK mode - no agent_card_url needed
        agent_card_url = None

    # A2A registration
    if agent_card_url:
        progress("fetch_card", f"Fetching agent card from {agent_card_url}")
        agent_card = fetch_agent_card_from_url(agent_card_url)
        if not agent_card:
            raise click.ClickException(
                f"Failed to fetch agent card from {agent_card_url}. "
                "Please verify the URL is correct and the agent is running."
            )

        console.print(f"✓ Fetched agent card: {agent_card.get('name', 'Unknown')}")

        resolved_gemini_enterprise_app_id = requested_gemini_app_id

        if not resolved_gemini_enterprise_app_id:
            if interactive:
                default_project = project_number
                if (
                    not default_project
                    and metadata
                    and metadata.get("deployment_target") == "agent_runtime"
                ):
                    remote_agent_runtime_id = metadata.get("remote_agent_runtime_id")
                    if remote_agent_runtime_id:
                        parsed = parse_agent_runtime_id(remote_agent_runtime_id)
                        if parsed:
                            default_project = parsed["project"]

                resolved_gemini_enterprise_app_id = (
                    prompt_for_gemini_enterprise_components(
                        default_project=default_project
                    )
                )
            else:
                raise click.ClickException(_GEMINI_APP_ID_REQUIRED)

        # Get display name and description with smart defaults from agent card
        if not display_name:
            default_display_name = agent_card.get("name") or "My A2A Agent"
            if interactive:
                resolved_display_name = click.prompt(
                    "Display name", default=default_display_name
                )
            else:
                resolved_display_name = default_display_name
        else:
            resolved_display_name = display_name

        if not description:
            default_description = (
                strip_marker(agent_card.get("description")) or "AI Agent"
            )
            if interactive:
                resolved_description = click.prompt(
                    "Description", default=default_description
                )
            else:
                resolved_description = default_description
        else:
            resolved_description = description

        # Register as A2A agent
        progress("register", f"Registering A2A agent '{resolved_display_name}'")
        try:
            result, action = register_a2a_agent(
                agent_card=agent_card,
                agent_card_url=agent_card_url,
                gemini_enterprise_app_id=resolved_gemini_enterprise_app_id,
                display_name=resolved_display_name,
                description=resolved_description,
                project_id=project_id,
                authorization_id=authorization_id,
            )
            _finalize_registration(
                result=result,
                action=action,
                registration_type="a2a",
                gemini_enterprise_app_id=resolved_gemini_enterprise_app_id,
                project_id=project_id,
                interactive=interactive,
            )
        except Exception as e:
            raise click.ClickException(f"Error during A2A registration: {e}") from e

    # ADK
    else:
        # Step 1: Get Agent Runtime ID
        resolved_agent_runtime_id = agent_runtime_id

        if not resolved_agent_runtime_id:
            env_id = os.getenv("AGENT_ENGINE_ID", "").strip() or None
            if env_id:
                resolved_agent_runtime_id = env_id
            else:
                metadata_id = (
                    metadata.get("remote_agent_runtime_id") if metadata else None
                )
                if metadata_id:
                    # Use metadata value directly without prompting in non-interactive mode
                    resolved_agent_runtime_id = metadata_id
                    console.print(f"Using Agent Runtime ID from metadata: {metadata_id}")
                elif interactive:
                    resolved_agent_runtime_id = prompt_for_agent_runtime_id(None)
                else:
                    raise click.ClickException(
                        "Agent Runtime ID is required. "
                        "Pass --agent-runtime-id, set the AGENT_RUNTIME_ID environment variable, "
                        "or pass --interactive for interactive mode."
                    )
        # Validate and parse Agent Runtime ID
        parsed_ae = parse_agent_runtime_id(resolved_agent_runtime_id)
        if not parsed_ae:
            raise click.ClickException(
                f"Invalid Agent Runtime ID format: {resolved_agent_runtime_id}\n"
                "Expected: projects/{{project}}/locations/{{location}}/reasoningEngines/{{id}}"
            )

        # Step 2: Get Gemini app ID
        resolved_gemini_enterprise_app_id = requested_gemini_app_id

        if not resolved_gemini_enterprise_app_id:
            if interactive:
                resolved_gemini_enterprise_app_id = (
                    prompt_for_gemini_enterprise_components(
                        default_project=parsed_ae["project"]
                    )
                )
            else:
                raise click.ClickException(_GEMINI_APP_ID_REQUIRED)

        # Step 3: Get display name and description
        auto_display_name, auto_description = get_agent_runtime_metadata(
            resolved_agent_runtime_id
        )

        resolved_display_name = display_name or auto_display_name or "My Agent"
        resolved_description = description or auto_description or "AI Agent"
        resolved_tool_description = tool_description or resolved_description

        # Step 4: Register as ADK agent
        progress("register", f"Registering ADK agent '{resolved_display_name}'")
        try:
            result, action = register_agent(
                agent_runtime_id=resolved_agent_runtime_id,
                gemini_enterprise_app_id=resolved_gemini_enterprise_app_id,
                display_name=resolved_display_name,
                description=resolved_description,
                tool_description=resolved_tool_description,
                project_id=project_id,
                authorization_id=authorization_id,
            )
            _finalize_registration(
                result=result,
                action=action,
                registration_type="adk",
                gemini_enterprise_app_id=resolved_gemini_enterprise_app_id,
                project_id=project_id,
                interactive=interactive,
            )
        except Exception as e:
            raise click.ClickException(f"Error during ADK registration: {e}") from e
