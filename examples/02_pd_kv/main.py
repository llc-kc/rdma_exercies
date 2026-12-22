"""单请求 PD 传输。两端各自指定本地物理页表。"""
import argparse
from contextlib import ExitStack

from control import control
from kv_layout import allocate, blocks, check_pages, runs, shape_for, verify


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["prefill", "decode"])
    parser.add_argument("--ip", default="127.0.0.1")
    parser.add_argument("--peer", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18515)
    parser.add_argument("--protocol", choices=["tcp", "rdma"], default="tcp")
    parser.add_argument("--device", default="")
    parser.add_argument("--layers", type=int, default=48)
    parser.add_argument("--page-num", type=int, default=8)
    parser.add_argument("--page-size", type=int, default=16)
    parser.add_argument("--head-num", type=int, default=32, help="KV 头数，默认 32，Qwen3-30B-A3B 使用 4")
    parser.add_argument("--head-dim", type=int, default=128)
    parser.add_argument("--pages", type=int, nargs="+", help="按请求顺序指定本地页号")
    args = parser.parse_args()
    if args.pages is None:
        args.pages = [1, 2, 5, 6] if args.role == "prefill" else [4, 5, 0, 2]
    check_pages(args.pages, args.page_num)
    return args


def check(operation, rc):
    if rc != 0:
        raise RuntimeError(f"{operation} failed, rc={rc}")


def decode(ch, session, cache, pages):
    addresses = [{name: tensor.ctypes.data for name, tensor in tensors.items()}
                 for tensors in cache]
    ch.send(session=session, addresses=addresses, shape=cache[0]["key"].shape, pages=pages)
    message = ch.receive()
    if message["state"] != "done":
        raise RuntimeError("未收到传输完成消息")
    verify(cache, message["src"], pages)
    print(f"Decode verified K/V pages={pages} and all untouched pages")
    ch.send(state="verified")


def prefill(ch, engine, cache, pages):
    peer = ch.receive()
    shape = cache[0]["key"].shape
    if peer["shape"] != list(shape):
        raise ValueError(f"KV 布局不匹配 local={shape}, remote={peer['shape']}")
    addresses = peer["addresses"]
    if len(addresses) != len(cache):
        raise ValueError(f"KV 层数不匹配 local={len(cache)}, remote={len(addresses)}")
    dst = peer["pages"]
    plan = list(blocks(cache, addresses, pages, dst))
    sources, targets, sizes = map(list, zip(*plan))
    print(f"Prefill runs={runs(pages, dst, shape[0])}, blocks={len(plan)}, bytes={sum(sizes)}")
    check("batch WRITE", engine.batch_transfer_sync_write(
        peer["session"], sources, targets, sizes))
    ch.send(state="done", src=pages)
    ch.expect("verified")
    print("Prefill received Decode ACK")


def main():
    from mooncake.engine import TransferEngine

    args = options()
    shape = shape_for(args.page_num, args.page_size, args.head_num, args.head_dim)
    receiver = args.role == "decode"
    cache = allocate(args.layers, shape, prefill=not receiver)
    engine = TransferEngine()
    check("initialize", engine.initialize(args.ip, "P2PHANDSHAKE",
                                          args.protocol, args.device))
    session = f"{args.ip}:{engine.get_rpc_port()}"

    def unregister(addr):
        check("unregister_memory", engine.unregister_memory(addr))

    with ExitStack() as stack:
        for layer, tensors in enumerate(cache):
            for name, tensor in tensors.items():
                addr = tensor.ctypes.data
                check("register_memory", engine.register_memory(addr, tensor.nbytes))
                stack.callback(unregister, addr)
                print(f"layer={layer} {name} {tensor.dtype} {tensor.shape} "
                      f"addr={addr:#x} bytes={tensor.nbytes}")
        with control(args, receiver) as ch:
            if receiver:
                decode(ch, session, cache, args.pages)
            else:
                prefill(ch, engine, cache, args.pages)


if __name__ == "__main__":
    main()
