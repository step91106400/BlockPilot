"""Minecraft launcher paths shared by the bridge build and first-run settings."""
import os
from pathlib import Path
import sys


def minecraft_dir() -> Path:
    if root := os.environ.get("MC_DIR"):
        return Path(root).expanduser().resolve()
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / ".minecraft"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/minecraft"
    return Path.home() / ".minecraft"


def version_dir() -> Path:
    return minecraft_dir() / "versions" / os.environ.get("MC_VERSION", "26.2-Fabric 0.20.1")


def game_dir() -> Path:
    if instance := os.environ.get("BLOCKPILOT_GAME_DIR"):
        return Path(instance).expanduser().resolve()
    version = version_dir()
    return version if (version / "mods").is_dir() else minecraft_dir()
