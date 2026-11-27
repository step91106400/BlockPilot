"""Runtime settings, stored next to the package as blockpilot-settings.json (created on first run)."""
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import game_paths

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_FILE = ROOT / "blockpilot-settings.json"


@dataclass
class Settings:
    game_dir: str = field(default_factory=lambda: str(game_paths.game_dir()))
    bridge_host: str = "127.0.0.1"
    # Player name of the game to control. Empty: the game on the configured port (the first one started).
    # Set it when several games/accounts may run at once; each account gets its own profile (see load()).
    account: str = ""
    # Port and token are read from <game_dir>/config/blockpilot-bridge.json written by the mod.
    server_host: str = "127.0.0.1"
    server_port: int = 8765
    state_db: str = str(ROOT / "state.db")
    fly_command: str = "fly"
    # Plan flights on a voxel snapshot (A*, pathing.py) before the old up-across-down way; false = old way only.
    path_planner: bool = True
    # Command that opens the server main menu; empty string = use Shift+F (sneak + swap hands) only.
    menu_command: str = "cd"
    # Server warehouse GUI layout (see docs/server-ui.md)
    warehouse: dict = field(default_factory=lambda: {
        "menu_title_contains": "主菜单",
        "menu_slot": 53,
        "index_title": "随身仓库",
        "sub_title": "随身仓库 #{n}",
        "sub_slots": [0, 1, 2, 3, 4, 5],
    })
    # When a build runs out of materials, fetch them (carried shulkers, then warehouse) instead of blocking.
    auto_restock: bool = True
    # After a completed build, store the materials restocking fetched beyond what was used.
    deposit_leftovers: bool = True
    # Reserved sub-warehouse for empty shulker boxes. Set to 0 to leave them in inventory.
    empty_box_sub: int = 6
    # Block-state properties ignored when checking a build: driven by redstone, neighbours or growth, so the
    # world can legitimately differ from the schematic (or the client may show a stale value).
    volatile_props: list[str] = field(default_factory=lambda: [
        "powered", "power", "triggered", "lit", "locked", "enabled", "extended", "short", "occupied",
        "attached", "disarmed", "has_book", "has_record", "signal_fire", "age", "moisture", "distance",
        "snowy", "in_wall", "north", "south", "east", "west", "up", "down",
        # a note block's instrument follows the block under it; schematics often disagree, harmlessly
        "instrument"])
    # After printing, break and reprint wrong blocks/states that appeared during this build. Anything
    # redstone-related is only reported (changing it can fire signals).
    fix_wrong_blocks: bool = True
    # Staged builds (machines): these blocks power circuits the moment they are placed, so the printer
    # skips them until everything else stands; then a second stage places them. Only with stage_power
    # (or start_build's stage_power=true): off by default, the blocks on top of power sources then had
    # no floor.
    stage_power: bool = False
    staged_blocks: list[str] = field(default_factory=lambda: [
        "minecraft:redstone_block", "minecraft:redstone_torch", "minecraft:redstone_wall_torch",
        "minecraft:daylight_detector", "minecraft:sculk_sensor", "minecraft:calibrated_sculk_sensor"])
    # Last stage: water sources, placed by the printer as ice that it then breaks (needs ice in the inventory).
    water_stage: bool = True
    # Waterlogged blocks get water from buckets, refilled at an infinite water source. [x, y, z] fixes the source;
    # null = find one within 10 blocks of the build; inside it only the machine's own designed water counts.
    water_source: list | None = None
    # Client mod options switched on while a job runs and restored afterwards:
    # less coasting for precise stops, and landing on a block does not cancel flight.
    job_mod_settings: dict = field(default_factory=lambda: {
        "tweakeroo": {"tweakCustomFlyDeceleration": "true"},
        "tweakermore": {"disableCreativeFlyLandingExitFlying": "true"},
    })
    # Anti-cheat watchdog: chat lines containing any of these open an alert; a running job is held (printer
    # off) until the agent calls resolve_alert, and paused for the user after alert_timeout seconds.
    alert_keywords: list[str] = field(default_factory=lambda: [
        "反作弊", "作弊", "外挂", "违规", "封禁", "检测到", "anticheat", "anti-cheat", "cheat", "hack", "flagged"])
    alert_timeout: int = 90
    # Allowed Litematica-printer placeBlocksPerTick on servers (0 means unlimited, which floods ghosts).
    printer_blocks_per_tick: list[int] = field(default_factory=lambda: [1, 4])
    # Commands the agent may run, matched by prefix (without the leading slash).
    command_allowlist: list[str] = field(default_factory=lambda: ["fly", "home", "res tp", "res info", "tps"])

    @property
    def bridge_config(self) -> Path:
        return Path(self.game_dir) / "config" / "blockpilot-bridge.json"


def profile_file(profile: str) -> Path:
    return ROOT / f"blockpilot-settings.{profile}.json"


def load(profile: str | None = None) -> Settings:
    """The base settings file, then for a profile (one per game account) its own file on top: that account's
    player name, the daemon's port and its own state database (warehouse index, notes and jobs are per
    account). A new profile file is created with a free port; edit it to change anything else."""
    s = Settings()
    if SETTINGS_FILE.exists():
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        for k, v in data.items():
            if hasattr(s, k):
                setattr(s, k, v)
    SETTINGS_FILE.write_text(json.dumps(asdict(s), indent=2, ensure_ascii=False), encoding="utf-8")
    if profile:
        pf = profile_file(profile)
        if not pf.exists():
            used = {s.server_port} | {json.loads(f.read_text(encoding="utf-8")).get("server_port")
                                      for f in ROOT.glob("blockpilot-settings.*.json")}
            port = next(p for p in range(s.server_port + 1, s.server_port + 100) if p not in used)
            pf.write_text(json.dumps({"account": profile, "server_port": port,
                                      "state_db": str(ROOT / f"state-{profile}.db")}, indent=2, ensure_ascii=False),
                          encoding="utf-8")
        for k, v in json.loads(pf.read_text(encoding="utf-8")).items():
            if hasattr(s, k):
                setattr(s, k, v)
    return s
