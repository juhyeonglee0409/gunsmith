"""#1-#5, #13, #14, #17, #18, #23-#25: the tests of test_milestone.py with Scrapling in place of the default test connector."""

import os
import runpy
from pathlib import Path

from harness import needs

needs("scrapling")
os.environ["GUNSMITH_TEST_ENGINE"] = "scrapling"
runpy.run_path(str(Path(__file__).with_name("test_milestone.py")), run_name="__main__")
