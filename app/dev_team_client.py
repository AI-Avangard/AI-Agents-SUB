import os
from urllib.parse import urlsplit

import requests


class DevTeamError(Exception):
    """Base error for DEV TEAM integration."""


class DevTeamConfigurationError(DevTeamError):
    pass


class DevTeamAuthenticationError(DevTeamError):
    pass


class DevTeamUnavailableError(DevTeamError):
    pass


class DevTeamClient:
    def __init__(self, base_url=None, token=None, timeout=8):
        self.base_url = (
            base_url if base_url is not None
            else os.getenv("ARCH_DEV_TEAM_BASE_URL", "")
        ).strip().rstrip("/")

        self.token = (
            token if token is not None
            else os.getenv("ARCH_DEV_TEAM_INTERNAL_TOKEN", "")
        ).strip()

        self.timeout = timeout

        if not self.base_url or not self.token:
            raise DevTeamConfigurationError(
                "DEV TEAM integration is not configured"
            )

        parsed = urlsplit(self.base_url)

        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.port != 8780
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise DevTeamConfigurationError(
                "DEV TEAM URL must use the configured loopback endpoint"
            )

        if len(self.token) < 32:
            raise DevTeamConfigurationError(
                "DEV TEAM internal token is invalid"
            )

    def _request(self, method, path):
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {
            "X-ARCH-Internal-Token": self.token,
            "Accept": "application/json",
        }

        try:
            response = requests.request(
                method=method,
                url=url,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException:
            raise DevTeamUnavailableError(
                "DEV TEAM service is unavailable"
            ) from None

        if response.status_code in (401, 403):
            raise DevTeamAuthenticationError(
                "DEV TEAM rejected internal authentication"
            )

        if response.status_code >= 500:
            raise DevTeamUnavailableError(
                "DEV TEAM returned a server error"
            )

        if not response.ok:
            raise DevTeamError(
                f"DEV TEAM request failed with HTTP {response.status_code}"
            )

        try:
            return response.json()
        except ValueError:
            raise DevTeamError(
                "DEV TEAM returned an invalid response"
            ) from None

    def health(self):
        result = self._request("GET", "/health/ready")

        if not isinstance(result, dict):
            raise DevTeamError("DEV TEAM health response is invalid")

        return result