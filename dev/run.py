"""Starts the whole dev stack: seeded database, fake Telegram (8081) and the API (8000).

    python -m dev.run [--reset] [--frontend ../teleeye-web/out] [--port 8000]

The API answers under /api (the Vite dev server proxies /api to it). With --frontend the built
frontend is served by the API itself, like in the Docker image: http://127.0.0.1:8000/
"""

import argparse
import os
import signal
import subprocess
import sys
import time
from typing import List

from dev.env import API_PORT, DB_PATH, FAKE_TELEGRAM_PORT, PASSWORD, apply_defaults


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--reset", action="store_true", help="recreate the dev database"
    )
    parser.add_argument(
        "--frontend", help="directory with the built frontend to serve at /"
    )
    parser.add_argument("--port", type=int, default=API_PORT)
    args = parser.parse_args()

    apply_defaults()
    if args.frontend:
        os.environ["ATTACH_FRONTEND"] = "true"
        os.environ["FRONTEND_PATH"] = os.path.abspath(args.frontend)

    if args.reset or not DB_PATH.exists():
        subprocess.run([sys.executable, "-m", "dev.seed", "--reset"], check=True)

    children: List[subprocess.Popen[bytes]] = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "dev.fake_telegram:app",
                "--port",
                str(FAKE_TELEGRAM_PORT),
                "--log-level",
                "warning",
            ]
        ),
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--port",
                str(args.port),
                "--log-level",
                "info",
            ]
        ),
    ]

    def stop(*_: object) -> None:
        for child in children:
            child.terminate()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(
        f"API http://127.0.0.1:{args.port}/api  |  logins admin / alice / bob  password {PASSWORD}"
    )
    while all(child.poll() is None for child in children):
        time.sleep(0.5)

    stop()
    for child in children:
        child.wait(timeout=10)


if __name__ == "__main__":
    main()
