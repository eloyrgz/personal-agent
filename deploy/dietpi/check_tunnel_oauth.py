"""Check public OAuth discovery before starting the MCP tunnel."""

import json
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from dotenv import dotenv_values


def check_oauth_discovery(issuer: str) -> None:
    issuer = issuer.rstrip("/")
    parsed = urlsplit(issuer)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("MCP_OAUTH_ISSUER_URL must be an HTTPS origin")

    def fetch(path: str) -> dict:
        with urlopen(f"{issuer}{path}", timeout=5) as response:
            data = json.load(response)
        if not isinstance(data, dict):
            raise ValueError(f"{path} did not return an OAuth metadata object")
        return data

    resource = fetch("/.well-known/oauth-protected-resource/mcp")
    servers = resource.get("authorization_servers")
    if resource.get("resource") != f"{issuer}/mcp" or not isinstance(servers, list) or not any(
        isinstance(value, str) and value.rstrip("/") == issuer
        for value in servers
    ):
        raise ValueError("Protected resource metadata does not match the configured issuer")

    metadata = fetch("/.well-known/oauth-authorization-server")
    if not isinstance(metadata.get("issuer"), str) or metadata["issuer"].rstrip("/") != issuer:
        raise ValueError("Authorization server metadata has the wrong issuer")
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        value = metadata.get(key)
        if not isinstance(value, str) or not value.startswith(f"{issuer}/"):
            raise ValueError(f"Authorization server metadata has an invalid {key}")


def main() -> int:
    config = dotenv_values(Path.home() / ".config" / "personal-agent" / "mcp.env")
    issuer = config.get("MCP_OAUTH_ISSUER_URL")
    if not issuer:
        print("MCP_OAUTH_ISSUER_URL is missing from mcp.env", file=sys.stderr)
        return 1
    try:
        check_oauth_discovery(issuer)
    except (OSError, URLError, ValueError) as error:
        print(f"OAuth discovery is not ready: {error}", file=sys.stderr)
        return 1
    print("Public OAuth discovery is ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
