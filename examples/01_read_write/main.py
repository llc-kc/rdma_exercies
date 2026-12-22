"""Target 注册目标内存，Initiator 单边写入后再读回。"""
import ctypes

from common import check, control, options, registered

# 按块生成和验证数据，避免再复制整个注册区。
PATTERN = bytes(range(1, 256)) * 256
ZERO = bytes(len(PATTERN))


def transfer_size(local, requested, remote, other):
    if requested is not None and other is not None and requested != other:
        raise ValueError("两端 --transfer-size 不一致")
    size = requested if requested is not None else other
    limit = min(local, remote)
    if size is None:
        return limit
    if type(size) is not int or not 0 < size <= limit:
        raise ValueError(f"读写长度 {size} 超过可用范围 1..{limit} 字节")
    return size


def verify(buf, size):
    for start, stop, expected in [(0, size, PATTERN), (size, len(buf), ZERO)]:
        for pos in range(start, stop, len(expected)):
            n = min(len(expected), stop - pos)
            if buf[pos:pos + n] != expected[:n]:
                raise ValueError(f"校验失败，字节区间 [{pos}, {pos + n})")


def main():
    args = options()
    target = args.role == "target"
    with registered(args, args.register_size) as (engine, session, buf, addr):
        with control(args, target) as ch:
            ch.send(session=session, addr=addr, capacity=len(buf), size=args.transfer_size)
            peer = ch.receive()
            size = transfer_size(len(buf), args.transfer_size, peer["capacity"], peer["size"])
            if target:
                ch.expect("done")
                verify(buf, size)
                ch.send(state="verified")
                print(f"target verified bytes={size}, untouched={len(buf) - size}")
                return

            remote, dst = peer["session"], peer["addr"]
            for pos in range(0, size, len(PATTERN)):
                n = min(len(PATTERN), size - pos)
                ctypes.memmove(addr + pos, PATTERN, n)
            check("WRITE", engine.transfer_sync_write(remote, addr, dst, size))
            ctypes.memset(addr, 0, size)
            check("READ", engine.transfer_sync_read(remote, addr, dst, size))
            verify(buf, size)
            ch.send(state="done")
            ch.expect("verified")
            print(f"WRITE + READ verified bytes={size} each, untouched={len(buf) - size}")


if __name__ == "__main__":
    main()
