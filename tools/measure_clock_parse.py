"""
Whether the consumer's parse of the largest response delays its host clock (ticket 31).
Re-run after a Python upgrade or a hardware change:

    .venv/bin/python tools/measure_clock_parse.py

  * how long json.loads takes on a MAX_RESPONSE_BYTES response. json.loads keeps
    the GIL until it is done.
  * the slowest host-clock reading while the consumer reads and parses that response
    (consumer.ask_executor), with the clock served as the consumer serves it. The
    executor gives up on a reading after CLOCK_TIMEOUT_S, and the job fails.

A stand-in executor, in a process of its own, takes a reading every 10 ms over the
consumer's clock connection and answers one request with the response. Its output
is lines of one character, the slowest to parse of the shapes tried. Needs neither
Docker nor Redis, but needs cgroup v2. It uses about 1.5 GB of memory at its peak.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import consumer  # noqa: E402
import host_clock  # noqa: E402
from executor import CLOCK_TIMEOUT_S  # noqa: E402

READING_TIMEOUT_S = 30      # a reading never answered fails the measurement


def response_line() -> bytes:
    """A response of exactly MAX_RESPONSE_BYTES, then its newline."""
    head, tail = b'{"status": "COMPLETED", "report": {"stdout": "', b'"}}'
    lines, rest = divmod(consumer.MAX_RESPONSE_BYTES - len(head) - len(tail), 3)
    return head + b"a\\n" * lines + b"a" * rest + tail + b"\n"


def stand_in_executor(path: str, pipe) -> None:
    """Take readings until the pipe says the response is parsed; send back the slowest, in s."""
    line = response_line()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen()
        clock = server.accept()[0]
        clock.settimeout(READING_TIMEOUT_S)
        answers = clock.makefile("rb")
        assert answers.readline() == host_clock.CLOCK_REQUEST

        def answer_one_request():
            with server.accept()[0] as s:
                s.makefile("rb").readline()
                s.sendall(line)
        threading.Thread(target=answer_one_request, daemon=True).start()
        pipe.send("reading")
        slowest = 0.0
        while not pipe.poll(0.01):
            start = time.perf_counter()
            clock.sendall(b"\n")
            json.loads(answers.readline())["cpu_ns"]
            slowest = max(slowest, time.perf_counter() - start)
        pipe.send(slowest)


def measure() -> tuple:
    """(s the consumer took to read and parse the response, s the slowest reading took meanwhile)."""
    with tempfile.TemporaryDirectory(prefix="clock-") as run_dir:   # short: AF_UNIX paths max out at 108 bytes
        path = os.path.join(run_dir, "executor.sock")
        ours, theirs = host_clock.SPAWN.Pipe()
        stand_in = host_clock.SPAWN.Process(target=stand_in_executor, args=(path, theirs))
        stand_in.start()
        theirs.close()      # so a stand-in that dies is an EOFError here
        clocks = host_clock.Clocks([path])      # served as the consumer serves it
        clocks.start()
        try:
            assert ours.recv() == "reading"
            start = time.perf_counter()
            asyncio.run(consumer.ask_executor(path, {"method": "run_job"}))
            parse_s = time.perf_counter() - start
            ours.send("parsed")
            return parse_s, ours.recv()
        finally:
            clocks.stop()
            stand_in.kill()
            stand_in.join()


if __name__ == "__main__":
    line = response_line()
    start = time.perf_counter()
    json.loads(line)
    print(f"json.loads on a {len(line) >> 20} MiB response: {time.perf_counter() - start:.2f} s")
    del line
    parse_s, slowest_s = measure()
    print(f"the consumer reading and parsing it: {parse_s:.2f} s; "
          f"the slowest clock reading meanwhile: {slowest_s * 1000:.0f} ms (the executor waits {CLOCK_TIMEOUT_S} s)")
