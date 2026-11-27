"""Build the BlockPilot Bridge mod with plain javac (MC 26.x ships unobfuscated, so no Loom needed).

Usage:  python build.py [--install-here | --install]
Paths come from environment variables or the defaults below.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "runtime"))
from blockpilot import game_paths

MC_DIR = game_paths.minecraft_dir()
VERSION_DIR = game_paths.version_dir()
GAME_DIR = game_paths.game_dir()
SRC = HERE / "src" / "main" / "java"
RES = HERE / "src" / "main" / "resources"
BUILD = HERE / "build"
DEPS = BUILD / "deps"
CLASSES = BUILD / "classes"
OUT_JAR = BUILD / "blockpilot-bridge-0.1.0.jar"

# Fabric API sub-modules and mods we compile against (compile-only, never bundled).
FABRIC_API_MODULES = ("fabric-api-base", "fabric-lifecycle-events-v1", "fabric-message-api-v1", "fabric-key-mapping-api-v1")
MOD_JARS = ("malilib-fabric-", "litematica-fabric-")


def version_metadata():
    # Launchers may merge the game and Fabric metadata, or have a Fabric profile inherit vanilla.
    version = VERSION_DIR.name
    seen = set()
    while version:
        if version in seen:
            raise SystemExit(f"Circular Minecraft version inheritance: {version}")
        seen.add(version)
        manifest = MC_DIR / "versions" / version / f"{version}.json"
        if not manifest.is_file():
            raise SystemExit(f"Cannot find {manifest}. Set MC_DIR and MC_VERSION to your installed Fabric profile.")
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        yield version, meta
        version = meta.get("inheritsFrom")


def library_jars(meta):
    for lib in meta["libraries"]:
        parts = lib["name"].split(":")
        if len(parts) > 3:  # natives / classifiers
            continue
        group, artifact, version = parts
        jar = MC_DIR / "libraries" / Path(*group.split(".")) / artifact / version / f"{artifact}-{version}.jar"
        if jar.exists():
            yield jar


def required_mod(mods, prefix):
    jar = next(mods.glob(f"{prefix}*.jar"), None)
    if not jar:
        raise SystemExit(f"Missing {prefix}*.jar in {mods}. Check BLOCKPILOT_GAME_DIR and the installed mods.")
    return jar


def mod_jars():
    mods = GAME_DIR / "mods"
    fabric_api = required_mod(mods, "fabric-api-")
    DEPS.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(fabric_api) as zf:
        for name in zf.namelist():
            base = Path(name).name
            if name.startswith("META-INF/jars/") and base.startswith(FABRIC_API_MODULES):
                target = DEPS / base
                if not target.exists():
                    target.write_bytes(zf.read(name))
                yield target
    for prefix in MOD_JARS:
        yield required_mod(mods, prefix)
    # Hana's distribution wraps separate jars for each Minecraft version. Use the same
    # classes Fabric loads at runtime, without bundling them into the bridge.
    for wrapper in mods.glob("litematica-printer-*.jar"):
        with zipfile.ZipFile(wrapper) as zf:
            prefix = "META-INF/jars/litematica-printer-26.2-Hana-"
            nested = next((n for n in zf.namelist() if n.startswith(prefix) and n.endswith(".jar")), None)
            if nested:
                target = DEPS / Path(nested).name
                target.write_bytes(zf.read(nested))
                yield target
                return
            if any(n.endswith("/handler/ModuleSelectionScope.class") for n in zf.namelist()):
                yield wrapper
                return
    raise SystemExit(f"Install Hana Litematica Printer dev452 for Minecraft 26.2 in {mods} to compile the bridge.")


def java_compiler():
    executable = "javac.exe" if os.name == "nt" else "javac"
    if override := os.environ.get("JDK_BIN"):
        candidates = [Path(override) / executable]
    else:
        candidates = [MC_DIR / "runtime/java-runtime-epsilon/bin" / executable]
        if java_home := os.environ.get("JAVA_HOME"):
            candidates.append(Path(java_home) / "bin" / executable)
        if found := shutil.which(executable):
            candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise SystemExit("Cannot find javac. Set JDK_BIN to the bin directory of JDK 25 or newer.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    install = parser.add_mutually_exclusive_group()
    install.add_argument("--install-here", action="store_true", help="install only in the selected game directory")
    install.add_argument("--install", action="store_true", help="also update other instances with BlockPilot installed")
    args = parser.parse_args()
    versions = list(version_metadata())
    client = next((meta["jar"] for _, meta in versions if meta.get("jar")), versions[-1][0])
    game_jar = MC_DIR / "versions" / client / f"{client}.jar"
    if not game_jar.is_file():
        raise SystemExit(f"Missing {game_jar}. Launch the selected Minecraft profile once to download the client.")
    classpath = [game_jar, *(jar for _, meta in versions for jar in library_jars(meta)), *mod_jars()]
    javac = java_compiler()
    shutil.rmtree(CLASSES, ignore_errors=True)
    CLASSES.mkdir(parents=True)
    sources = [str(p) for p in SRC.rglob("*.java")]
    cmd = [javac, "--release", "25", "-encoding", "UTF-8", "-nowarn",
           "-cp", os.pathsep.join(map(str, classpath)), "-d", str(CLASSES), *sources]
    subprocess.run(cmd, check=True)

    with zipfile.ZipFile(OUT_JAR, "w", zipfile.ZIP_DEFLATED) as zf:
        for root in (CLASSES, RES):
            for f in root.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(root).as_posix())
    print(f"built {OUT_JAR}")

    if args.install_here or args.install:
        dirs = {GAME_DIR}
        if args.install:
            dirs.update(j.parent.parent for j in (MC_DIR / "versions").glob("*/mods/blockpilot-bridge-*.jar"))
        failed = []
        for d in sorted(dirs):
            target = d / "mods" / OUT_JAR.name
            try:
                with tempfile.TemporaryDirectory(dir=target.parent) as stage:
                    replacement = Path(stage) / target.name
                    shutil.copy2(OUT_JAR, replacement)
                    replacement.replace(target)
                for old in target.parent.glob("blockpilot-bridge-*.jar"):
                    if old != target:
                        old.unlink()
                print(f"installed {target}")
            except PermissionError:
                failed.append(d.name)
        if failed:
            sys.exit(f"Could not update the mod in {failed}. Close the affected games and repeat the same command.")


if __name__ == "__main__":
    main()
