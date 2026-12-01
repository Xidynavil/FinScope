import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class EntrypointTests(unittest.TestCase):
    def test_pycharm_direct_entrypoints_from_another_directory(self):
        project = Path(__file__).resolve().parents[1]
        # A fresh interpreter reproduces sys.path[0] used for direct file execution.
        # Close the startup coroutine before polling so this check needs no secrets or network.
        script = """
import sys
sys.path.insert(0, sys.argv[1])
import runpy
from unittest.mock import patch

def close_startup(coroutine):
    coroutine.close()

with patch('asyncio.run', side_effect=close_startup) as start:
    runpy.run_path(sys.argv[2], run_name='__main__')
    assert start.call_count == 1
import calendar
assert callable(calendar.timegm)
"""
        with tempfile.TemporaryDirectory() as directory:
            for entrypoint in (project / "app" / "main.py", project / "main.py"):
                with self.subTest(entrypoint=entrypoint.name, parent=entrypoint.parent.name):
                    result = subprocess.run(
                        [sys.executable, "-c", script, str(entrypoint.parent), str(entrypoint)],
                        cwd=directory, capture_output=True, text=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
