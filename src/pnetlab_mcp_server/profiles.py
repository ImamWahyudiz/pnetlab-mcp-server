"""Reusable credential profiles; discovered addresses remain runtime-only."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv


def load_environment() -> None:
    """Process environment wins; an explicit env file wins over the cwd default."""
    load_dotenv(Path(os.environ.get("PNETLAB_ENV_FILE", ".env")), override=False)


def resolve_profile(config: dict, lab_path: str, node_id: int, node: dict) -> dict:
    result = {}
    image_defaults = {}
    if node.get("image") == "linux-debian-10":
        image_defaults.update(
            profile="linux",
            username_env="PNETLAB_DEBIAN10_USERNAME",
            password_env="PNETLAB_DEBIAN10_PASSWORD",
        )
    # Each higher-priority layer replaces the username selector as well as its value.
    for layer in (
        config.get("templates", {}).get(node.get("template"), {}),
        image_defaults,
        config.get("images", {}).get(node.get("image"), {}),
        config.get(lab_path, {}).get(str(node_id), {}),
        config.get("nodes", {}).get(lab_path, {}).get(str(node_id), {}),
    ):
        if "username" in layer:
            result.pop("username_env", None)
        if "username_env" in layer:
            result.pop("username", None)
        result.update(layer)
    return result


def runtime_key(client, lab_path: str, node_id: int, node: dict) -> tuple:
    return (
        client.base_url,
        client.username,
        lab_path,
        node_id,
        str(node.get("session")),
        node.get("image"),
        client._runtime_session,
    )
