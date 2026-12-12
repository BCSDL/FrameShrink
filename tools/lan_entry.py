"""Console entry point for the local Windows bundle."""
import os
from pathlib import Path
import sys

from mobile.server import main


if __name__ == "__main__":
    tools = Path(sys.executable).parent / "FrameShrink" / "_internal" / "bin"
    if tools.is_dir():
        os.environ["PATH"] = str(tools) + os.pathsep + os.environ.get("PATH", "")
    main()
