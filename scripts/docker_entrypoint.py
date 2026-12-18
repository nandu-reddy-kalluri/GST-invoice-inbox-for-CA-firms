import os
import sys

from scripts.boot_demo import main as boot_main


def main() -> int:
    code = boot_main(["--non-interactive"])
    if code != 0:
        return code
    os.execvp(
        sys.executable,
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
