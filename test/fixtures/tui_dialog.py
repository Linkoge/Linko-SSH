#!/usr/bin/env python3
"""Deterministic TUI used by the terminal tests in place of a real agent.

It behaves like the agents the terminal has to host: it lives in the *main*
buffer, positions words by moving the cursor instead of printing spaces,
repaints relative to its own previous frame, redraws on SIGWINCH and needs two
Ctrl+C to leave. Everything it sees (size, input bytes, resizes) is appended to
$LINKO_EVENTS so a test can compare what was sent with what arrived.
"""
import os
import select
import signal
import sys
import termios
import time
import tty

EVENTS = os.environ.get("LINKO_EVENTS", "/dev/null")
ALT = "--alt" in sys.argv

WORDS = [
    ["Accessing", "workspace:"],
    ["/home/user/project"],
    [],
    ["Quick", "safety", "check:", "is", "this", "yours?"],
    [],
    ["Security", "guide"],
    [],
    [">", "1.", "Yes,", "I", "trust", "this", "folder"],
    ["2.", "No,", "exit"],
    [],
    ["Enter", "to", "confirm"],
]


def log(line):
    with open(EVENTS, "a") as f:
        f.write(line + "\n")


def out(data):
    data = data.encode()
    while data:
        n = os.write(1, data)
        data = data[n:]


def size():
    s = os.get_terminal_size(0)
    return s.lines, s.columns


class Screen:
    previous = 0
    note = ""

    def draw(self):
        rows, _ = size()
        frame = [list(line) for line in WORDS]
        if self.note:
            frame.append([self.note])
        if self.previous >= rows or len(frame) >= rows:
            # What Ink does once the frame no longer fits: start over.
            out("\x1b[2J\x1b[3J\x1b[H")
            self.previous = 0
        seq = ""
        for i in range(self.previous):
            seq += "\x1b[2K" + ("\x1b[1A" if i < self.previous - 1 else "\x1b[G")
        lines = []
        for words in frame:
            text = "\x1b[1C"
            text += "\x1b[1C".join(words)
            lines.append(text)
        out(seq + "\r\n".join(lines))
        self.previous = len(frame)


def main():
    old = termios.tcgetattr(0)
    tty.setraw(0)
    screen = Screen()
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    signal.signal(signal.SIGWINCH, lambda *_: None)
    signal.set_wakeup_fd(write_end)
    log("start %d %d" % size())
    armed = False
    try:
        if ALT:
            out("\x1b[?1049h\x1b[H")
        screen.draw()
        while True:
            ready, _, _ = select.select([0, read_end], [], [])
            if read_end in ready:
                os.read(read_end, 64)
                log("winch %d %d" % size())
                screen.draw()
            if 0 in ready:
                data = os.read(0, 4096)
                if not data:
                    return
                log("in " + data.hex())
                for byte in data:
                    if byte == 3:
                        if armed:
                            log("exit")
                            return
                        armed = True
                        screen.note = "Press Ctrl-C again to exit"
                        screen.draw()
    finally:
        if ALT:
            out("\x1b[?1049l")
        termios.tcsetattr(0, termios.TCSADRAIN, old)


main()
