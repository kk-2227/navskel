import os
import signal
import socket
import sys
import termios


def _ask_broker(path: str, prompt: str) -> bytes:
    """Return the broker reply, or b"T" when the prompt belongs to the terminal."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        try:
            client.connect(path)
            client.sendall(os.fsencode(prompt))
            client.shutdown(socket.SHUT_WR)
        except OSError:
            return b"T"
        chunks = []
        while chunk := client.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks)


def _ask_terminal(prompt: str) -> bytes | None:
    echo = "(yes/no" in prompt or "'yes', 'no'" in prompt
    tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    saved = termios.tcgetattr(tty)
    try:
        if not echo:
            hidden = termios.tcgetattr(tty)
            hidden[3] &= ~(termios.ECHO | termios.ECHOE | termios.ECHOK | termios.ECHONL)
            termios.tcsetattr(tty, termios.TCSAFLUSH, hidden)
        os.write(tty, os.fsencode(prompt))
        line = b""
        while not line.endswith(b"\n"):
            chunk = os.read(tty, 1024)
            if not chunk:
                return None
            line += chunk
        if not echo:
            os.write(tty, b"\n")
        return line.rstrip(b"\r\n")
    finally:
        termios.tcsetattr(tty, termios.TCSAFLUSH, saved)


def _notify(prompt: str) -> None:
    tty = os.open("/dev/tty", os.O_WRONLY | os.O_NOCTTY)
    os.write(tty, os.fsencode(prompt) + b"\n")
    signal.pause()


def main(argv: list[str]) -> int:
    path, prompt = argv[1], argv[2] if len(argv) > 2 else ""
    if os.environ.get("SSH_ASKPASS_PROMPT") == "none":
        _notify(prompt)
        return 0
    reply = _ask_broker(path, prompt)
    secret = _ask_terminal(prompt) if reply == b"T" \
        else reply[1:] if reply[:1] == b"S" else None
    if secret is None:
        return 1
    os.write(1, secret + b"\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except (KeyboardInterrupt, OSError, termios.error):
        sys.exit(1)
