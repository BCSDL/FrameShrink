"""Start the native FrameShrink desktop application from source or a frozen build."""
import sys
from pathlib import Path

from compressor.desktop import main


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        if "--bundle-self-test" in sys.argv:
            import traceback
            target = Path.cwd() / "test-output"
            target.mkdir(exist_ok=True)
            (target / "bundle-startup-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            raise SystemExit(1)
        raise
