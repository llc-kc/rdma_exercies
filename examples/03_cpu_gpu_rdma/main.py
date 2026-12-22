"""CPU 主动 READ 远端 GPU 显存，再 WRITE 新数据。"""
import argparse
import ctypes
import os
from contextlib import contextmanager

from control import control

INITIAL = 0xA5
UPDATED = 0x5A


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["target", "initiator"])
    parser.add_argument("--ip", required=True, help="本机 IPv4")
    parser.add_argument("--peer", help="initiator 连接的 target IPv4")
    parser.add_argument("--port", type=int, default=18515, help="控制端口")
    parser.add_argument("--device", required=True, help="本机 RDMA 网卡，例如 mlx5_0")
    parser.add_argument("--gpu", type=int, default=0, help="target 的 CUDA 设备编号")
    parser.add_argument("--size", type=int, default=1048576, help="两端注册和传输的字节数")
    args = parser.parse_args()
    if args.role == "initiator" and not args.peer:
        parser.error("initiator 需要 --peer")
    if args.size <= 0 or args.gpu < 0:
        parser.error("--size 必须为正，--gpu 不能为负")
    return args


def check(operation, rc):
    if rc != 0:
        raise RuntimeError(f"{operation} failed, rc={rc}")


@contextmanager
def registered(args, addr):
    # TE 会自动探测设备，避免没有可用 HCA 时自动选择 TCP。
    os.environ["MC_FORCE_HCA"] = "1"
    from mooncake.engine import TransferEngine

    engine = TransferEngine()
    check("initialize", engine.initialize(args.ip, "P2PHANDSHAKE", "rdma", args.device))
    session = f"{args.ip}:{engine.get_rpc_port()}"
    check("register_memory", engine.register_memory(addr, args.size))
    try:
        print(f"registered {session} addr={addr:#x} bytes={args.size}", flush=True)
        yield engine, session
    finally:
        check("unregister_memory", engine.unregister_memory(addr))


def target(args):
    import torch

    torch.cuda.set_device(args.gpu)
    gpu = torch.full((args.size,), INITIAL, dtype=torch.uint8, device=f"cuda:{args.gpu}")
    torch.cuda.synchronize(args.gpu)  # 填充完成后才允许网卡读取
    addr = gpu.data_ptr()
    with registered(args, addr) as (_, session), control(args, True) as ch:
        ch.send(session=session, addr=addr, size=args.size)
        ch.expect("written")
        # 收到 WRITE 完成通知后才提交 GPU 校验操作。
        if not gpu.eq(UPDATED).all().item():
            raise ValueError("WRITE 校验失败，显存内容与预期不符")
        ch.send(state="verified")
        print(f"GPU {args.gpu} WRITE verified bytes={args.size}")


def transfer(engine, ch, cpu):
    peer = ch.receive()
    size = len(cpu)
    if peer["size"] != size:
        raise ValueError("两端 --size 不一致")
    local = ctypes.addressof(cpu)
    remote, addr = peer["session"], peer["addr"]

    check("READ", engine.transfer_sync_read(remote, local, addr, size))
    if cpu.raw.count(bytes([INITIAL])) != size:
        raise ValueError("READ 校验失败，主机内存内容与预期不符")
    print(f"GPU -> CPU READ verified bytes={size}")

    ctypes.memset(local, UPDATED, size)
    check("WRITE", engine.transfer_sync_write(remote, local, addr, size))
    ch.send(state="written")
    ch.expect("verified")
    print(f"CPU -> GPU WRITE verified bytes={size}")


def initiator(args):
    cpu = ctypes.create_string_buffer(args.size)
    with registered(args, ctypes.addressof(cpu)) as (engine, _), control(args, False) as ch:
        transfer(engine, ch, cpu)


if __name__ == "__main__":
    args = options()
    if args.role == "target":
        target(args)
    else:
        initiator(args)
