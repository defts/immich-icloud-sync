import os
from collections.abc import Iterator

import pytest

from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.preflight import REQUIRED_PERMISSIONS
from tests.integration.server import Person, Server


@pytest.fixture(scope="session")
def server() -> Iterator[Server]:
    url = os.environ.get("IMMICH_TEST_URL")
    if not url:
        pytest.fail("IMMICH_TEST_URL is not set: run the integration tests with `make integration`")
    with Server(url) as running:
        yield running


@pytest.fixture
def person(server: Server) -> Person:
    return server.new_user()


@pytest.fixture
def client(server: Server, person: Person) -> Iterator[ImmichClient]:
    """The user's client, through a key holding only the permissions the tool asks for."""
    with ImmichClient(server.url, person.api_key(REQUIRED_PERMISSIONS)) as opened:
        yield opened
