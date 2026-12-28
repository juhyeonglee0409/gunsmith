"""#1-#6, #9, #10, #24: the tests of test_rules.py with Scrapling in place of the default test connector."""

import os
import runpy
from pathlib import Path

from harness import needs

needs("scrapling")
os.environ["GUNSMITH_TEST_ENGINE"] = "scrapling"
runpy.run_path(str(Path(__file__).with_name("test_rules.py")), run_name="__main__")
