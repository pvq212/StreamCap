#!/usr/bin/env python3
"""A stand-in for ffmpeg, scripted through the input URL.

    fake://stream?tag=a&segments=2&chunks=3&interval=0.02&end=exit&code=0

``segments`` files are written, ``chunks`` chunks each, ``interval`` seconds
apart. Then the process exits with ``code`` (``end=exit``) or sits there without
writing anything more (``end=hang``). ``sigint=ignore`` makes it deaf to SIGINT,
``sigint=second`` makes it react to the second one only.
Each file starts with ``tag`` so that a test can tell which URL produced it.
"""

import os
import signal
import sys
import time
from urllib.parse import parse_qs, urlsplit


def main() -> int:
    arguments = sys.argv[1:]
    options = {
        key: values[-1] for key, values in parse_qs(urlsplit(arguments[arguments.index("-i") + 1]).query).items()
    }
    pattern = arguments[-1]
    interval = float(options.get("interval", "0.02"))

    if options.get("sigint") == "ignore":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    elif options.get("sigint") == "second":
        signal.signal(signal.SIGINT, lambda *_: signal.signal(signal.SIGINT, lambda *_: sys.exit(255)))
    else:
        signal.signal(signal.SIGINT, lambda *_: sys.exit(255))

    stamp = time.time()
    for _ in range(int(options.get("segments", "1"))):
        # Real segment names carry the wall clock; here every segment simply
        # takes the next second that is still free.
        while os.path.exists(name := time.strftime(pattern, time.localtime(stamp))):
            stamp += 1
        with open(name, "wb") as output:
            output.write(options.get("tag", "x").encode())
            for _ in range(int(options.get("chunks", "3"))):
                output.write(b"\0" * 1000)
                output.flush()
                time.sleep(interval)
    if options.get("end", "exit") == "hang":
        while True:
            time.sleep(0.05)
    if options.get("say"):
        print(options["say"], file=sys.stderr)
    return int(options.get("code", "0"))


if __name__ == "__main__":
    sys.exit(main())
