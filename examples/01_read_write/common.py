"""实验共用的引擎、注册内存和一次性控制连接。"""
import argparse
import ctypes
import json
import re
import socket
from contextlib import contextmanager


def size_bytes(value):
    match = re.fullmatch(r"([0-9]+)(B|KiB|MiB|GiB)?", value, re.I)
    if not match or int(match[1]) == 0:
        raise argparse.ArgumentTypeError("请输入正整数字节数或带单位的大小，例如 64KiB")
    unit = (match[2] or "B").lower()
    return int(match[1]) * 1024 ** ("b", "kib", "mib", "gib").index(unit)


def options():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["target", "initiator"])
    parser.add_argument("--peer", default="127.0.0.1", help="服务端控制 IP")
    parser.add_argument("--port", type=int, default=18515, help="控制端口")
    parser.add_argument("--register-size", type=size_bytes, default="1MiB",
                        help="本端注册容量，默认 1MiB")
    parser.add_argument("--transfer-size", type=size_bytes,
                        help="每次 WRITE 和 READ 的长度，默认取两端较小容量")
    parser.add_argument("--ip", default="127.0.0.1", help="本机 IPv4")
    parser.add_argument("--protocol", choices=["tcp", "rdma"], default="tcp")
    parser.add_argument("--device", default="", help="例如 mlx5_0")
    args = parser.parse_args()
    if args.transfer_size and args.transfer_size > args.register_size:
        parser.error("--transfer-size 不能超过本端 --register-size")
    return args


def check(operation, rc):
    if rc != 0:
        raise RuntimeError(f"{operation} failed, rc={rc}")


@contextmanager
def registered(args, size):
    from mooncake.engine import TransferEngine

    engine = TransferEngine()
    check("initialize", engine.initialize(args.ip, "P2PHANDSHAKE",
                                          args.protocol, args.device))
    session = f"{args.ip}:{engine.get_rpc_port()}"
    buf = ctypes.create_string_buffer(size)
    addr = ctypes.addressof(buf)
    check("register_memory", engine.register_memory(addr, size))
    try:
        print(f"registered {session} addr={addr:#x} bytes={size}", flush=True)
        yield engine, session, buf, addr
    finally:
        check("unregister_memory", engine.unregister_memory(addr))
        print("unregistered")


class Control:
    def __init__(self, sock, reader):
        self.sock = sock
        self.reader = reader

    def send(self, **fields):
        self.sock.sendall(json.dumps(fields).encode() + b"\n")

    def receive(self):
        line = self.reader.readline(4096)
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
