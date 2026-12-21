import io
import json
import unittest
from unittest.mock import patch
from urllib.error import URLError

from deploy.dietpi.check_tunnel_oauth import check_oauth_discovery


ISSUER = "https://example.test:8443"


def response(data):
    return io.BytesIO(json.dumps(data).encode())


class TunnelOAuthPreflightTests(unittest.TestCase):
    def test_accepts_matching_public_discovery(self):
        resource = {"resource": f"{ISSUER}/mcp", "authorization_servers": [f"{ISSUER}/"]}
        server = {
            "issuer": f"{ISSUER}/",
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "registration_endpoint": f"{ISSUER}/register",
        }
        with patch("deploy.dietpi.check_tunnel_oauth.urlopen", side_effect=[
            response(resource), response(server)
        ]) as open_url:
            check_oauth_discovery(ISSUER)
        self.assertEqual(open_url.call_count, 2)

    def test_rejects_missing_authorization_server_metadata(self):
        resource = {"resource": f"{ISSUER}/mcp", "authorization_servers": [ISSUER]}
        with patch("deploy.dietpi.check_tunnel_oauth.urlopen", side_effect=[
            response(resource), response({"issuer": ISSUER})
        ]):
            with self.assertRaisesRegex(ValueError, "authorization_endpoint"):
                check_oauth_discovery(ISSUER)

    def test_rejects_malformed_resource_metadata(self):
        resource = {"resource": f"{ISSUER}/mcp", "authorization_servers": None}
        with patch("deploy.dietpi.check_tunnel_oauth.urlopen", return_value=response(resource)):
            with self.assertRaisesRegex(ValueError, "Protected resource metadata"):
                check_oauth_discovery(ISSUER)

    def test_unavailable_metadata_prevents_startup(self):
        with patch("deploy.dietpi.check_tunnel_oauth.urlopen", side_effect=URLError("offline")):
            with self.assertRaises(URLError):
                check_oauth_discovery(ISSUER)


if __name__ == "__main__":
    unittest.main()
