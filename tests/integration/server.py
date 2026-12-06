"""A throwaway Immich or Noodle Gallery server, driven through its API to set up and inspect tests.

Never point the integration tests at a server that matters: they create an administrator and
users with a fixed password.
"""

import time
from collections.abc import Iterable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self
from uuid import uuid4

import httpx

PASSWORD = "integration-tests"
PIN = "123456"
ADMIN = "admin@example.com"


class Server:
    def __init__(self, url: str) -> None:
        self.url = url
        self.http = httpx.Client(base_url=f"{url}/api", timeout=60)
        try:
            self.admin = self._administrator()
        except BaseException:
            self.http.close()
            raise

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def call(self, method: str, path: str, token: str, **request: Any) -> Any:
        response = self.http.request(
            method, path, headers={"Authorization": f"Bearer {token}"}, **request
        )
        response.raise_for_status()
        return response.json() if response.content else None

    def new_user(self) -> "Person":
        email = f"user-{uuid4().hex[:12]}@example.com"
        self.call(
            "POST",
            "/admin/users",
            self.admin,
            json={"email": email, "password": PASSWORD, "name": "Test user"},
        )
        return Person(self, email, self._login(email))

    def wait_for_jobs(self, timeout: float = 60) -> None:
        """Wait until every queue is idle twice in a row: jobs start a moment after a change."""
        deadline = time.monotonic() + timeout
        idle = 0
        while idle < 2:
            if time.monotonic() > deadline:
                raise TimeoutError("the server's jobs did not finish")
            queues = self.call("GET", "/queues", self.admin)
            busy = (
                any(  # a delayed job, such as a notification of an album change, waits on purpose
                    queue["statistics"][state]
                    for queue in queues
                    for state in ("active", "waiting")
                )
            )
            idle = 0 if busy else idle + 1
            time.sleep(0.5)

    def _administrator(self) -> str:
        self.http.post(
            "/auth/admin-sign-up", json={"email": ADMIN, "password": PASSWORD, "name": "Admin"}
        )  # refused once the server has its administrator
        return self._login(ADMIN)

    def _login(self, email: str) -> str:
        response = self.http.post("/auth/login", json={"email": email, "password": PASSWORD})
        response.raise_for_status()
        return str(response.json()["accessToken"])


@dataclass
class Person:
    """A user of the server, through a login session: what the person sees in the app."""

    server: Server
    email: str
    token: str

    def api_key(self, permissions: Iterable[str]) -> str:
        answer = self.server.call(
            "POST",
            "/api-keys",
            self.token,
            json={"name": "immich-icloud-sync", "permissions": sorted(permissions)},
        )
        return str(answer["secret"])

    def id(self) -> str:
        return str(self.server.call("GET", "/users/me", self.token)["id"])

    def asset(self, asset_id: str) -> Any:
        return self.server.call("GET", f"/assets/{asset_id}", self.token)

    def can_see(self, asset_id: str) -> bool:
        response = self.server.http.get(
            f"/assets/{asset_id}", headers={"Authorization": f"Bearer {self.token}"}
        )
        return response.is_success

    def timeline(self) -> set[str]:
        return self._search({"visibility": "timeline"})

    def assets(self) -> set[str]:
        """Everything the user can see without unlocking the locked folder."""
        return self._search({})

    def unlock(self) -> None:
        """Set a PIN code and unlock the locked folder for this session."""
        self.server.call("POST", "/auth/pin-code", self.token, json={"pinCode": PIN})
        self.server.call("POST", "/auth/session/unlock", self.token, json={"pinCode": PIN})

    def _search(self, filters: dict[str, Any]) -> set[str]:
        found: set[str] = set()
        page: int | None = 1
        while page is not None:
            answer = self.server.call(
                "POST", "/search/metadata", self.token, json={"page": page, "size": 1000, **filters}
            )["assets"]
            found |= {asset["id"] for asset in answer["items"]}
            page = int(answer["nextPage"]) if answer["nextPage"] else None
        return found
