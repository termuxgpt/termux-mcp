import json
import sys

from . import reactor


def main(argv) -> int:
    done = reactor.try_now(argv[0]) if argv else {"ok": False, "why": "gone"}
    print("TAP_TRY:" + json.dumps(done))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
