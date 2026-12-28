"""B01 and B02 with Scrapling in place of the default test connector."""

import os
import runpy
from pathlib import Path

from harness import needs

needs("scrapling")
os.environ["GUNSMITH_TEST_ENGINE"] = "scrapling"
runpy.run_path(str(Path(__file__).with_name("test_reuse.py")), run_name="__main__")
