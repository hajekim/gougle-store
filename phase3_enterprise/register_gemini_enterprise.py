"""Register or update GuogleStore Retail Agent in Gemini Enterprise via Discovery Engine API."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from typing import Any

import httpx

from phase3_enterprise.a2a_server import build_v03_agent_card

DEFAULT_DISPLAY_NAME = "GuogleStore Retail Agent"
DEFAULT_DISPLAY_NAMES_BY_PROFILE = {
    "all": DEFAULT_DISPLAY_NAME,
    "finance": "GuogleStore Finance Agent",
    "ops": "GuogleStore Ops Agent",
}
DEFAULT_DESCRIPTION = (
    "Korean retail analytics agent (BigQuery AGENTS schema + OKF v0.3 governance), "
    "supply-chain Blast Radius graph analysis, and CQRS HITL operational proposals."
)
DEFAULT_LOCATION = "global"


def _get_access_token() -> str:
    env_token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token
    proc = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _agents_collection_url(project_id: str, app_id: str, location: str = DEFAULT_LOCATION) -> str:
    return (
        f"https://discoveryengine.googleapis.com/v1alpha/projects/{project_id}"
        f"/locations/{location}/collections/default_collection/engines/{app_id}"
        "/assistants/default_assistant/agents"
    )


def build_agent_payload(
    *,
    cloud_run_url: str,
    display_name: str | None = None,
    description: str | None = None,
    lob_profile: str = "all",
    sharing_scope: str | None = None,
    auth_resource: str = "",
) -> dict[str, Any]:
    """Build the Discovery Engine v1alpha Agent resource using a2aAgentDefinition (v0.3.0)."""
    card = build_v03_agent_card(base_url=cloud_run_url, lob_profile=lob_profile)
    resolved_display_name = (
        display_name
        if display_name
        else DEFAULT_DISPLAY_NAMES_BY_PROFILE.get(lob_profile, DEFAULT_DISPLAY_NAME)
    )
    resolved_description = (
        description
        if description
        else (DEFAULT_DESCRIPTION if lob_profile == "all" else card["description"])
    )
    card["name"] = resolved_display_name
    card["description"] = resolved_description
    resolved_scope = (
        sharing_scope.strip().upper()
        if sharing_scope and sharing_scope.strip()
        else ("SPECIFIC_USERS" if lob_profile == "ops" else "ALL_USERS")
    )
    auth_config: dict[str, Any] = {}
    if auth_resource.strip():
        auth_config["toolAuthorizations"] = [auth_resource.strip()]
    return {
        "displayName": resolved_display_name,
        "description": resolved_description,
        "state": "ENABLED",
        "a2aAgentDefinition": {
            "jsonAgentCard": json.dumps(card, ensure_ascii=False, indent=2),
        },
        "authorizationConfig": auth_config,
        "sharingConfig": {"scope": resolved_scope},
        "agentInvocationSpec": {"invocationMode": "AUTOMATIC"},
        "published": True,
        "shared": resolved_scope == "ALL_USERS",
    }


def register_or_update_agent(
    *,
    project_id: str,
    app_id: str,
    cloud_run_url: str,
    display_name: str | None = None,
    description: str | None = None,
    location: str = DEFAULT_LOCATION,
    lob_profile: str = "all",
    sharing_scope: str | None = None,
    auth_resource: str = "",
) -> dict[str, Any]:
    """Create or patch the GuogleStore A2A agent in the target Gemini Enterprise app."""
    token = _get_access_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Goog-User-Project": project_id,
        "Content-Type": "application/json",
    }
    base_url = _agents_collection_url(project_id, app_id, location=location)
    payload = build_agent_payload(
        cloud_run_url=cloud_run_url,
        display_name=display_name,
        description=description,
        lob_profile=lob_profile,
        sharing_scope=sharing_scope,
        auth_resource=auth_resource,
    )
    resolved_display_name = payload["displayName"]
    resolved_scope = payload["sharingConfig"]["scope"]

    with httpx.Client(timeout=30.0) as client:
        list_resp = client.get(base_url, headers=headers)
        list_resp.raise_for_status()
        existing_agents = list_resp.json().get("agents", [])
        existing = next(
            (a for a in existing_agents if a.get("displayName") == resolved_display_name),
            None,
        )

        if existing is not None:
            agent_name = existing["name"]
            patch_url = (
                f"https://discoveryengine.googleapis.com/v1alpha/{agent_name}"
                "?updateMask=displayName,description,a2aAgentDefinition,authorizationConfig,"
                "sharingConfig,agentInvocationSpec,state,published,shared"
            )
            resp = client.patch(patch_url, headers=headers, json=payload)
            resp.raise_for_status()
            return resp.json()

        create_resp = client.post(base_url, headers=headers, json=payload)
        create_resp.raise_for_status()
        created = create_resp.json()

        # Ensure state=ENABLED and published=true if the create endpoint ignores output-like fields.
        if created.get("state") != "ENABLED" or not created.get("published"):
            agent_name = created["name"]
            patch_url = (
                f"https://discoveryengine.googleapis.com/v1alpha/{agent_name}"
                "?updateMask=state,published,shared,sharingConfig"
            )
            patch_resp = client.patch(
                patch_url,
                headers=headers,
                json={
                    "state": "ENABLED",
                    "published": True,
                    "shared": resolved_scope == "ALL_USERS",
                    "sharingConfig": {"scope": resolved_scope},
                },
            )
            if patch_resp.is_success:
                return patch_resp.json()
        return created


def list_registered_agents(
    *,
    project_id: str,
    app_id: str,
    location: str = DEFAULT_LOCATION,
) -> list[dict[str, Any]]:
    """List all agents registered under the Gemini Enterprise app's default_assistant."""
    token = _get_access_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Goog-User-Project": project_id,
    }
    base_url = _agents_collection_url(project_id, app_id, location=location)
    with httpx.Client(timeout=30.0) as client:
        resp = client.get(base_url, headers=headers)
        resp.raise_for_status()
        return resp.json().get("agents", [])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Register GuogleStore Retail Agent in Gemini Enterprise."
    )
    parser.add_argument(
        "--project-id",
        default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
        help="GCP project ID (defaults to GOOGLE_CLOUD_PROJECT env var).",
    )
    parser.add_argument(
        "--app-id",
        default=os.environ.get("GEMINI_ENTERPRISE_APP_ID", ""),
        help="Gemini Enterprise engine/app ID (defaults to GEMINI_ENTERPRISE_APP_ID env var).",
    )
    parser.add_argument(
        "--cloud-run-url",
        default=os.environ.get("A2A_PUBLIC_URL", ""),
        help="Live Cloud Run A2A service URL (defaults to A2A_PUBLIC_URL env var).",
    )
    parser.add_argument(
        "--lob-profile",
        choices=["finance", "ops", "all"],
        default=os.environ.get("LOB_PROFILE", "all"),
        help="LoB Agent Card profile to register (finance, ops, or all).",
    )
    parser.add_argument(
        "--display-name",
        default=os.environ.get("GEMINI_ENTERPRISE_AGENT_DISPLAY_NAME", ""),
        help="Agent display name (defaults to profile-specific GuogleStore name).",
    )
    parser.add_argument(
        "--location",
        default=os.environ.get("GEMINI_ENTERPRISE_LOCATION", DEFAULT_LOCATION),
    )
    parser.add_argument(
        "--sharing-scope",
        choices=["ALL_USERS", "SPECIFIC_USERS"],
        default=os.environ.get("GEMINI_ENTERPRISE_SHARING_SCOPE", ""),
        help="Sharing scope (defaults to SPECIFIC_USERS for ops, ALL_USERS for finance/all).",
    )
    parser.add_argument(
        "--auth-resource",
        default=os.environ.get("GEMINI_ENTERPRISE_AUTH_RESOURCE", ""),
        help="Optional Discovery Engine OAuth 2.0 3LO Authorization resource name.",
    )
    args = parser.parse_args()

    if not args.project_id:
        raise ValueError("GOOGLE_CLOUD_PROJECT env var or --project-id is required.")
    if not args.app_id:
        raise ValueError("GEMINI_ENTERPRISE_APP_ID env var or --app-id is required.")
    if not args.cloud_run_url:
        raise ValueError("A2A_PUBLIC_URL env var or --cloud-run-url is required.")

    result = register_or_update_agent(
        project_id=args.project_id,
        app_id=args.app_id,
        cloud_run_url=args.cloud_run_url,
        display_name=args.display_name or None,
        location=args.location,
        lob_profile=args.lob_profile,
        sharing_scope=args.sharing_scope or None,
        auth_resource=args.auth_resource,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
