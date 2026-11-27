"""First-run paths, existing profiles, and duplicate daemon startup."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from blockpilot import game_paths, server, settings


class StartupTests(unittest.TestCase):
    def test_shared_and_isolated_mod_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {"MC_DIR": directory, "MC_VERSION": "Fabric test"}, clear=True):
                self.assertEqual(game_paths.game_dir(), root)
                instance = root / "versions" / "Fabric test"
                (instance / "mods").mkdir(parents=True)
                self.assertEqual(game_paths.game_dir(), instance)

    def test_first_run_remembers_instance_and_respects_saved_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "blockpilot-settings.json"
            first, other = str(root / "Main game"), str(root / "Other game")
            with (patch.object(settings, "ROOT", root), patch.object(settings, "SETTINGS_FILE", base),
                  patch.dict(os.environ, {"BLOCKPILOT_GAME_DIR": first})):
                self.assertEqual(settings.load().bridge_config, Path(first) / "config/blockpilot-bridge.json")
                os.environ["BLOCKPILOT_GAME_DIR"] = other
                self.assertEqual(settings.load().game_dir, first)
                settings.profile_file("second").write_text(json.dumps({"game_dir": other}), encoding="utf-8")
                self.assertEqual(settings.load("second").game_dir, other)
                self.assertEqual(json.loads(base.read_text(encoding="utf-8"))["game_dir"], first)

    def test_busy_port_exits_before_job_recovery(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            with (patch.object(server, "load", return_value=settings.Settings(server_port=port)),
                  patch.object(server.service, "init") as init):
                with self.assertRaisesRegex(SystemExit, f"127.0.0.1:{port}"):
                    server.serve()
                init.assert_not_called()

    def test_install_here_with_inherited_fabric_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            versions = root / "versions"
            fabric, vanilla = "fabric-loader-0.20.1-26.2", "26.2"
            for name, meta in [(vanilla, {"libraries": []}), (fabric, {"inheritsFrom": vanilla, "libraries": []})]:
                folder = versions / name
                folder.mkdir(parents=True)
                (folder / f"{name}.json").write_text(json.dumps(meta), encoding="utf-8")
            game_jar = versions / vanilla / f"{vanilla}.jar"
            game_jar.touch()
            selected = root / "Separate game"
            (selected / "mods").mkdir(parents=True)
            sibling = versions / "Other game" / "mods" / "blockpilot-bridge-0.1.0.jar"
            sibling.parent.mkdir(parents=True)
            sibling.write_bytes(b"other instance")
            script = root / "build.py"
            shutil.copyfile(Path(__file__).resolve().parents[1] / "mod/build.py", script)
            spec = importlib.util.spec_from_file_location("build_test", script)
            build = importlib.util.module_from_spec(spec)
            env = {"MC_DIR": str(root), "MC_VERSION": fabric, "BLOCKPILOT_GAME_DIR": str(selected)}
            with patch.dict(os.environ, env), patch.object(sys, "path", list(sys.path)):
                spec.loader.exec_module(build)
                with (patch.object(sys, "argv", [str(script), "--install-here"]),
                      patch.object(build, "mod_jars", return_value=[]),
                      patch.object(build, "java_compiler", return_value="javac"),
                      patch.object(build.subprocess, "run") as compile_java,
                      patch("builtins.print")):
                    build.main()
            args = compile_java.call_args.args[0]
            self.assertEqual(args[args.index("-cp") + 1], str(game_jar))
            self.assertEqual((selected / "mods" / build.OUT_JAR.name).read_bytes(), build.OUT_JAR.read_bytes())
            self.assertEqual(sibling.read_bytes(), b"other instance")
