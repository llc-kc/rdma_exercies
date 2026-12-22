# 01 · 注册内存并执行单边 WRITE 和 READ

在 Linux 虚拟环境中进入本目录，运行 `python -m pip install -r requirements.txt`。两个终端使用同一环境。

```bash
# A 先启动，看到 listening 后启动 B
python main.py target --register-size 8MiB

# B 注册 4 MiB，写入 256 KiB，再读回 256 KiB
python main.py initiator --register-size 4MiB --transfer-size 256KiB
```

| 参数 | 默认值 | 用途 |
| --- | --- | --- |
| --register-size | 1MiB | 本端分配和注册的内存容量，两端可不同 |
| --transfer-size | 两端注册容量的较小值 | 从首地址开始，每次 WRITE 和 READ 各自的字节数 |

大小可用正整数字节数或带 B、KiB、MiB、GiB 的正整数，单位不区分大小写。读写长度可以只在一端设置，两端都设置时必须一致。任一端容量不足时，程序在提交传输之前报错。只传角色名时，两端各注册 1 MiB，写入和读回各 1 MiB。

```mermaid
sequenceDiagram
    participant I as Initiator
    participant T as Target
    I->>I: 分配并注册本地内存
    T->>T: 分配并注册目标内存
    T-->>I: session、目标地址、容量和期望长度
    I-->>T: 本端容量和期望长度
    I->>I: 校验长度并填充前 N 字节
    I->>T: TE WRITE 写入 N 字节
    I->>I: 清零本地前 N 字节
    I->>T: TE READ 请求 N 字节
    T-->>I: TE 返回数据
    I->>I: 校验读回内容和剩余区域
    I-->>T: done
    T->>T: 校验写入内容和剩余区域
    T-->>I: verified
    I->>I: 注销内存
    T->>T: 注销内存
```

[common.py](common.py) 用 `ctypes.create_string_buffer` 分配零初始化的主机内存，调用 `register_memory(addr, capacity)` 注册区间 `[addr, addr + capacity)`。保持原对象存活，两端完成校验后在 `finally` 中用原始首地址调用 `unregister_memory`。

[main.py](main.py) 两次传参顺序均为 `(远端 session, 本地地址, 远端地址, N)`。先写入循环字节序列 1 到 255，清空本地数据后再读回。两端同时检查剩余空间保持为零。上例中 Target 应显示 `bytes=262144, untouched=8126464`，Initiator 应显示 `bytes=262144 each, untouched=3932160`。

双机运行时 A 添加 `--ip 10.0.0.2`，B 添加 `--ip 10.0.0.1 --peer 10.0.0.2`，替换为实际地址。两端可同时添加 `--protocol rdma --device mlx5_0`。控制端口默认 18515，另需放通 TE 的动态端口。控制连接交换裸地址，仅在可信实验网络使用。
