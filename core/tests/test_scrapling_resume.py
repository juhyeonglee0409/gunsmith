"""#6, #7, #13, #15, #21, #24: the tests of test_resume.py with Scrapling in place of the default test connector."""

import os
import runpy
from pathlib import Path

from harness import needs

needs("scrapling")
os.environ["GUNSMITH_TEST_ENGINE"] = "scrapling"
runpy.run_path(str(Path(__file__).with_name("test_resume.py")), run_name="__main__")
