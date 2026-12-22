"""使用 gRPC 获取目标内存元数据，再通过 Mooncake TE 写入。"""
import argparse
import ctypes
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import grpc
from google.protobuf.empty_pb2 import Empty

from metadata_pb2 import BufferMetadata
from metadata_pb2_grpc import (
    MetadataExchangeServicer,
    MetadataExchangeStub,
    add_MetadataExchangeServicer_to_server,
)

PAYLOAD = b"Mooncake TE 101: gRPC metadata exchange"
CAPACITY = 4096


def check(operation, rc):
    if rc != 0:
        raise RuntimeError(f"{operation} failed, rc={rc}")


class MetadataExchange(MetadataExchangeServicer):
    def __init__(self, session, buffer):
        self.buffer = buffer
        self.metadata = BufferMetadata(
            session=session, address=ctypes.addressof(buffer), capacity=len(buffer)
        )
        self.verified = Event()

    def GetBuffer(self, request, context):
        return self.metadata

    def VerifyWrite(self, request, context):
        if self.buffer[:len(PAYLOAD)] != PAYLOAD:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, "目标缓冲区内容不匹配")
        self.verified.set()
        return Empty()


def serve(args, session, buffer):
    service = MetadataExchange(session, buffer)
    with ThreadPoolExecutor(max_workers=1) as executor:
        server = grpc.server(executor)
        add_MetadataExchangeServicer_to_server(service, server)
        port = server.add_insecure_port(f"{args.ip}:{args.port}")
        server.start()
        try:
            print(f"listening {args.ip}:{port} (gRPC), TE session={session}", flush=True)
            if not service.verified.wait(timeout=120):
                raise TimeoutError("等待 Initiator 写入并校验超时")
            print(f"target verified bytes={len(PAYLOAD)}", flush=True)
        finally:
            # 等待 VerifyWrite 响应发出，再解除目标内存注册。
            server.stop(grace=5).wait()


def write(args, engine, address):
    with grpc.insecure_channel(f"{args.peer}:{args.port}") as channel:
        metadata = MetadataExchangeStub(channel)
        remote = metadata.GetBuffer(Empty(), timeout=10, wait_for_ready=True)
        if not remote.session or not remote.address or remote.capacity < len(PAYLOAD):
            raise ValueError(f"目标缓冲区元数据无效: {remote}")

        ctypes.memmove(address, PAYLOAD, len(PAYLOAD))
        check("WRITE", engine.transfer_sync_write(
            remote.session, address, remote.address, len(PAYLOAD)
        ))
        metadata.VerifyWrite(Empty(), timeout=10)
        print(f"WRITE verified bytes={len(PAYLOAD)}, TE session={remote.session}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["target", "initiator"])
    parser.add_argument("--ip", default="127.0.0.1", help="本机 IPv4")
    parser.add_argument("--peer", default="127.0.0.1", help="Target 的 IPv4")
    parser.add_argument("--port", type=int, default=18516, help="gRPC 控制端口")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须在 1..65535 范围内")

    from mooncake.engine import TransferEngine

    engine = TransferEngine()
    check("initialize", engine.initialize(args.ip, "P2PHANDSHAKE", "tcp", ""))
    buffer = ctypes.create_string_buffer(CAPACITY)
    address = ctypes.addressof(buffer)
    check("register_memory", engine.register_memory(address, len(buffer)))
    try:
        if args.role == "target":
            serve(args, f"{args.ip}:{engine.get_rpc_port()}", buffer)
        else:
            write(args, engine, address)
    finally:
        check("unregister_memory", engine.unregister_memory(address))


if __name__ == "__main__":
    main()
