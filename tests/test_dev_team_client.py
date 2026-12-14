import unittest
from unittest.mock import Mock, patch

import requests

from app.dev_team_client import (
    DevTeamClient,
    DevTeamConfigurationError,
    DevTeamAuthenticationError,
    DevTeamUnavailableError,
)


class DevTeamClientTests(unittest.TestCase):
    def make_client(self):
        return DevTeamClient(
            base_url="http://127.0.0.1:8780",
            token="a" * 96,
        )

    @patch("app.dev_team_client.requests.request")
    def test_health_sends_internal_token(self, mocked_request):
        response = Mock()
        response.status_code = 200
        response.ok = True
        response.json.return_value = {"ready": True}
        mocked_request.return_value = response

        result = self.make_client().health()

        self.assertTrue(result["ready"])
        kwargs = mocked_request.call_args.kwargs
        self.assertEqual(kwargs["headers"]["X-ARCH-Internal-Token"], "a" * 96)
        self.assertEqual(kwargs["timeout"], 8)

    def test_rejects_non_loopback_url(self):
        with self.assertRaises(DevTeamConfigurationError):
            DevTeamClient(
                base_url="http://192.168.10.124:8780",
                token="a" * 96,
            )

    def test_rejects_short_token(self):
        with self.assertRaises(DevTeamConfigurationError):
            DevTeamClient(
                base_url="http://127.0.0.1:8780",
                token="short",
            )

    @patch("app.dev_team_client.requests.request")
    def test_rejects_unauthorized_response(self, mocked_request):
        response = Mock()
        response.status_code = 401
        response.ok = False
        mocked_request.return_value = response

        with self.assertRaises(DevTeamAuthenticationError):
            self.make_client().health()

    @patch("app.dev_team_client.requests.request")
    def test_handles_connection_failure(self, mocked_request):
        mocked_request.side_effect = requests.ConnectionError("private detail")

        with self.assertRaises(DevTeamUnavailableError) as context:
            self.make_client().health()

        self.assertNotIn("private detail", str(context.exception))


if __name__ == "__main__":
    unittest.main()