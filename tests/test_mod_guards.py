"""Compile the real Java control guards with a plain JDK; Minecraft stays closed."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class ModGuardTests(unittest.TestCase):
    def test_deadlines_and_lease_expiry(self):
        root = Path(__file__).resolve().parents[1]
        bundled = Path(os.environ.get("MC_DIR", str(Path.home() / "AppData/Roaming/.minecraft"))) \
            / "runtime/java-runtime-epsilon/bin"
        jdk = Path(os.environ.get("JDK_BIN", str(bundled)))
        suffix = ".exe" if os.name == "nt" else ""
        javac = str(jdk / ("javac" + suffix)) if (jdk / ("javac" + suffix)).exists() else shutil.which("javac")
        java = str(jdk / ("java" + suffix)) if (jdk / ("java" + suffix)).exists() else shutil.which("java")
        if not javac or not java:
            self.skipTest("JDK required: set JDK_BIN or put java and javac on PATH")
        src = root / "mod/src/main/java/dev/blockpilot/bridge"
        harness = root / "tests/java/dev/blockpilot/bridge/ControlGuardsTest.java"
        with tempfile.TemporaryDirectory(prefix="blockpilot-java-tests-") as directory:
            compile_result = subprocess.run([javac, "-d", directory, str(src / "ControlLease.java"),
                                             str(src / "RequestDeadline.java"), str(harness)],
                                            capture_output=True, text=True, timeout=30)
            self.assertEqual(compile_result.returncode, 0, compile_result.stdout + compile_result.stderr)
            run = subprocess.run([java, "-cp", directory, "dev.blockpilot.bridge.ControlGuardsTest"],
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("7 control-guard scenarios passed", run.stdout)


if __name__ == "__main__":
    unittest.main()
