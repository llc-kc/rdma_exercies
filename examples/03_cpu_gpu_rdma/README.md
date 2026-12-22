# 03 · CPU 通过 RDMA 读写远端 GPU 显存

两台 Linux 主机各启动一个进程。Initiator 注册 CPU 内存，主动发起两次单边传输。Target 直接注册 CUDA 张量的 `data_ptr()`，不在目标端用主机内存中转数据。TCP 控制连接只传地址、长度、session 和完成通知。

## 准备环境

- 两端都需要可互通的 RDMA 网卡和支持 RDMA 的 Mooncake TE。用 `ibv_devinfo` 确认网卡名和端口状态，用 `ulimit -l` 检查锁页额度。
- Target 需要 NVIDIA GPU、支持 CUDA 的 Mooncake TE 和 PyTorch，并配置好 GPUDirect RDMA。按驱动和 TE 构建选择受支持的显存注册方式，例如 `nvidia-peermem` 或 DMA-BUF。可用 `nvidia-smi topo -m` 查看 GPU 与网卡的拓扑。
- Initiator 不使用 PyTorch，也不分配显存。若 TE wheel 依赖 CUDA 动态库，参见[项目说明](../../README.md)。

两端进入本目录，在各自的 Python 环境中执行：

```bash
python -m pip install -r requirements.txt
python -c 'from mooncake.engine import TransferEngine'
```

仅在 Target 上安装与驱动兼容的 CUDA 版 PyTorch。已有环境可直接验证：

```bash
python -m pip install torch  # 已安装 CUDA 版时跳过
python -c 'import torch; print(torch.cuda.get_device_name(0))'
```

## 双机运行

替换为实际 IPv4 和各自的网卡名。先启动 GPU 端，看到 `listening` 后启动 CPU 端。

```bash
# A · Target
python main.py target --ip 10.0.0.2 --device mlx5_0 --gpu 0

# B · Initiator
python main.py initiator --ip 10.0.0.1 --peer 10.0.0.2 --device mlx5_0
```

两端 `--size` 必须相同，默认各注册 1048576 字节，每次读写整个区域。控制端口 `--port` 默认 18515，另需允许 TE 的动态端口。控制消息包含裸地址，仅在可信隔离网络运行。

程序指定 `rdma` 并设置 `MC_FORCE_HCA=1`。实测时检查两端 TE 日志，确认启用的是 RDMA transport。若显存注册失败，先检查 GPU 与网卡的 GPUDirect RDMA 支持、驱动和 TE 构建。

```mermaid
sequenceDiagram
    participant I as CPU Initiator
    participant T as GPU Target
    T->>T: 填充 0xA5，同步 CUDA，注册显存
    I->>I: 注册清零的主机内存
    T-->>I: session、显存地址、字节数
    I->>T: RDMA READ
    T-->>I: 显存数据进入主机内存
    I->>I: 校验 0xA5，改填 0x5A
    I->>T: RDMA WRITE
    I-->>T: written
    T->>T: 在 GPU 上校验全部字节为 0x5A
    T-->>I: verified
```

[main.py](main.py) 中 READ 和 WRITE 都按 `(远端 session, 本地 CPU 地址, 远端 GPU 地址, 字节数)` 传参。两次操作只改变数据流向。Target 保持张量存活，收到同步 WRITE 完成通知后才提交 GPU 校验。两端在退出时注销各自的内存。

默认参数下，CPU 端成功时会打印：

```text
GPU -> CPU READ verified bytes=1048576
CPU -> GPU WRITE verified bytes=1048576
```

无硬件时可运行 `python -m unittest -v`。测试用两块主机内存模拟传输，只验证读写逻辑和错误处理，不覆盖真实显存注册或 RDMA 链路。
