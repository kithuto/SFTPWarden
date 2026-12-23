"""Small SFTP v3 client for exact creation modes and open-handle assertions."""

from __future__ import annotations

import os
import socket
import struct
import subprocess
from pathlib import Path


def word(value: int) -> bytes:
    return struct.pack(">I", value)


def string(value: str | bytes) -> bytes:
    data = value.encode() if isinstance(value, str) else value
    return word(len(data)) + data


class Channel:
    """One bounded SFTP subsystem over the installed OpenSSH client."""

    def __init__(
        self,
        port: int,
        name: str,
        key: Path,
        *,
        askpass: Path | None = None,
        control: Path | None = None,
    ) -> None:
        known = (key.parent / "known_hosts").as_posix().replace('"', '\\"')
        self.socket, child = socket.socketpair()
        self.socket.settimeout(12)
        with child:
            self.process = subprocess.Popen(
                [
                    "ssh",
                    "-F",
                    "/dev/null",
                    *(["-oControlMaster=auto", "-S", str(control)] if control else []),
                    *(
                        ["-oPreferredAuthentications=password", "-oNumberOfPasswordPrompts=1"]
                        if askpass
                        else ["-oBatchMode=yes"]
                    ),
                    "-oConnectTimeout=5",
                    "-oIdentitiesOnly=yes",
                    "-oStrictHostKeyChecking=accept-new",
                    f'-oUserKnownHostsFile="{known}"',
                    "-p",
                    str(port),
                    "-i",
                    str(key),
                    "-s",
                    f"{name}@127.0.0.1",
                    "sftp",
                ],
                stdin=child,
                stdout=child,
                stderr=subprocess.DEVNULL,
                env=(
                    dict(os.environ, SSH_ASKPASS=str(askpass), SSH_ASKPASS_REQUIRE="force")
                    if askpass
                    else None
                ),
            )
        self.sequence = 0
        try:
            self.send(b"\x01" + word(3))
            assert self.packet().startswith(b"\x02" + word(3))
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.socket.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)

    def send(self, payload: bytes) -> None:
        self.socket.sendall(word(len(payload)) + payload)

    def receive(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            chunk = self.socket.recv(size - len(data))
            if not chunk:
                raise EOFError
            data.extend(chunk)
        return bytes(data)

    def packet(self) -> bytes:
        size = int.from_bytes(self.receive(4), "big")
        assert 0 < size <= 1024 * 1024
        return self.receive(size)

    def request(
        self, kind: int, first: str | bytes, extra: bytes = b"", *, denied: bool = False
    ) -> bytes:
        self.sequence += 1
        self.send(bytes([kind]) + word(self.sequence) + string(first) + extra)
        reply = self.packet()
        assert reply[1:5] == word(self.sequence)
        if denied:
            assert reply[0] == 101 and reply[5:9] != word(0)
            return b""
        if reply[0] == 101:
            assert reply[5:9] == word(0), (kind, reply[9:])
            return b""
        assert reply[0] in (102, 103)
        return reply[9 : 9 + int.from_bytes(reply[5:9], "big")]

    def open(
        self, path: str, *, write: bool = False, mode: int = 0o600, denied: bool = False
    ) -> bytes:
        return self.request(3, path, word(26 if write else 1) + word(4) + word(mode), denied=denied)

    def write(self, handle: bytes, data: bytes, offset: int = 0) -> None:
        self.request(6, handle, struct.pack(">Q", offset) + string(data))

    def put(self, path: str, data: bytes, mode: int = 0o600) -> None:
        handle = self.open(path, write=True, mode=mode)
        self.write(handle, data)
        self.request(4, handle)

    def read(self, handle: bytes) -> bytes:
        return self.request(5, handle, bytes(8) + word(32768))

    def get(self, path: str) -> bytes:
        handle = self.open(path)
        data = self.read(handle)
        self.request(4, handle)
        return data

    def replace(self, source: str, destination: str) -> None:
        self.request(200, "posix-rename@openssh.com", string(source) + string(destination))
