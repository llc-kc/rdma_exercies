"""控制连接只传元数据与状态。"""
import json
import socket
from contextlib import contextmanager


class Control:
    def __init__(self, sock, reader):
        self.sock = sock
        self.reader = reader

    def send(self, **fields):
        self.sock.sendall(json.dumps(fields).encode() + b"\n")

    def receive(self):
        line = self.reader.readline(1024 * 1024)
        if not line.endswith(b"\n"):
            raise ConnectionError("控制连接已断开或消息过长")
        return json.loads(line)

    def expect(self, state):
        message = self.receive()
        if message != {"state": state}:
            raise RuntimeError(f"expected {state}, got {message}")


@contextmanager
def control(args, listen):
    if listen:
        with socket.create_server((args.ip, args.port)) as server:
            print(f"listening {server.getsockname()}", flush=True)
            sock, _ = server.accept()
    else:
        sock = socket.create_connection((args.peer, args.port), timeout=10)
    with sock, sock.makefile("rb") as reader:
        sock.settimeout(60)
        yield Control(sock, reader)
