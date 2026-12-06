"""Settings made to order."""

from pathlib import Path

from immich_icloud_sync.config.model import Account
from immich_icloud_sync.config.secrets import LoadContext


def account(name: str) -> Account:
    """An account whose Immich API key is `key-<name>`."""
    context = LoadContext(environ={"IMMICH_API_KEY": f"key-{name}"}, base_dir=Path())
    settings = {
        "name": name,
        "apple_id": f"{name}@example.com",
        "immich_api_key_env": "IMMICH_API_KEY",
    }
    return Account.model_validate(settings, context=context)
