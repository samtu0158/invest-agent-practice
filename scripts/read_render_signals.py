"""Read cloud minute decisions using a dedicated token from the Mac Keychain."""

import argparse
import json
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from close_feed import CLOSE_PATH

BASE_URL = "https://pqc-watch-report.onrender.com"
SIGNALS_PATH = "/api/v1/intraday-signals"
KEYCHAIN_ITEM = "pqc-render-signals-read"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    endpoints = parser.add_mutually_exclusive_group()
    endpoints.add_argument("--closing-quotes", dest="path", action="store_const", const=CLOSE_PATH)
    endpoints.add_argument("--latest", dest="path", action="store_const", const="/api/v1/latest")
    parser.set_defaults(path=SIGNALS_PATH)
    args = parser.parse_args()
    url = BASE_URL + args.path
    try:
        credentials = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_ITEM,
             "-a", KEYCHAIN_ITEM, "-w"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True,
        )
        token = credentials.stdout.strip()
        if not token:
            raise ValueError("empty token")
    except (OSError, ValueError, subprocess.SubprocessError):
        print("無法讀取本機盤中訊號唯讀 Token。", file=sys.stderr)
        return 2

    try:
        request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        with build_opener(NoRedirect).open(request, timeout=12) as response:
            batch = json.load(response)
        print(json.dumps(batch, ensure_ascii=False))
        return 0
    except HTTPError as error:
        print(f"Render 訊號讀取失敗（HTTP {error.code}）。", file=sys.stderr)
    except (OSError, ValueError) as error:
        print(f"Render 訊號讀取失敗（{type(error).__name__}）。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
