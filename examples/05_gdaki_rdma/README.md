# 05 · GDAKI RDMA

两台主机各启动一个进程，各选一张 GPU。Rank 0 的 CUDA kernel 生成 4 KiB 数据，使用 Mooncake IBGDA Device API 向 rank 1 的显存发起一次单边 RDMA WRITE，并轮询本地完成队列。Rank 1 在收到发送完成通知后读回显存，逐字节校验。入口见 [main.cu](main.cu)。

## 从 GPUDirect RDMA 到 GDAKI

GDAKI 全称是 **GPUDirect Async Kernel-Initiated**。GPUDirect RDMA 解决的是数据怎么走，允许网卡直接 DMA 读写 GPU 显存。GDAKI 解决的是谁来提交操作，把构造请求、通知网卡以及可选的完成轮询放进 CUDA kernel。CPU 仍然负责设备初始化、显存注册、QP 建连、启动 kernel 和资源回收。NVIDIA 也将用在 RDMA 上的 GDAKI 称为 IBGDA。 [NVIDIA DOCA GPUNetIO](https://networking-docs.nvidia.com/doca/archive/3-3-0/doca-gpunetio)

| 路径 | 谁发起操作 | payload 如何移动 |
| --- | --- | --- |
| 实验 03 的 TE RDMA | CPU 调用 Python Transfer Engine 接口，host transport 推进请求 | CPU 内存和远端 GPU 显存之间由网卡 DMA |
| CPU 发起的 GPU→GPU GPUDirect RDMA | CPU 提交 RDMA 请求 | 两端网卡直接 DMA 读写显存 |
| 实验 05 的 GPU→GPU IBGDA | CUDA kernel 写 WQE、更新 doorbell，并轮询 CQ | 两端网卡直接 DMA 读写显存 |

CUDA kernel 可以在产出数据后立即提交通信，省去每次传输由 CPU 接收请求并代为提交的调度开销。这适用于通信决策发生在 GPU 上的场景，例如 MoE Expert Parallelism 中按路由结果将 token 发送给远端专家。吞吐仍取决于消息大小、批次、QP 并发、GPU 与 NIC 拓扑及网络拥塞。这个样例刻意只用一个 GPU 线程和一笔写入，便于观察顺序。

## 一次 WRITE 的完整链路

```text
初始化（CPU）  rank 0 ──── MPI 交换连接和 MR 元数据 ──── rank 1
                    └──────── 两端 QP 就绪后过 barrier ────────┘

提交（GPU）    rank 0 kernel ── 写 WQE / doorbell ──▶ 本地 mlx5 NIC
搬运（NIC）    rank 0 显存 ── DMA 读 ──▶ 本地 NIC ══ RDMA ══▶ 远端 NIC
                                                                  │ DMA 写
                                                                  ▼
                                                             rank 1 显存
完成（GPU）    本地 NIC ── 写 CQE ──▶ rank 0 kernel 轮询本地 CQ
校验（CPU）    rank 0 ── MPI 通知完成 ──▶ rank 1 cudaMemcpy 后校验
```

1. **注册显存。** 每个 rank 用 `cudaMalloc` 分配本地缓冲，设置 `CU_POINTER_ATTRIBUTE_SYNC_MEMOPS`，通过 `registerMemory` 获得 MR（Memory Region）。本地网卡用 `lkey` 校验 WQE 的源缓冲，远端网卡用 `rkey` 校验目标地址及权限。QP 和 CQ 由 Mooncake 的 `RdmaTransport` 用 mlx5 DevX 创建。
2. **交换元数据并建连。** MPI 交换 GPU 虚拟地址、`rkey`、对端朝向自己的 QP 编号和 LID/GID，再调用 `connectPeers` 将 RC QP 从 INIT 推进到 RTR、RTS。设备表按 rank 索引，本 rank 的 key 槽存本地 `lkey`，远端槽存对方的 `rkey`。每个 rank 分配两个 QP 槽，发送只使用对端槽，自身槽随当前接口一起初始化。
3. **提交。** CUDA 线程填充显存，执行 system-scope fence，再调用 `mc_ibgda_put`。它将源地址、长度、`lkey`、远端地址和 `rkey` 写进 WQE（Work Queue Element），更新 DBR（Doorbell Record），并通过映射进 GPU 地址空间的 mlx5 BlueFlame MMIO doorbell 通知网卡。NIC 执行 RDMA WRITE，接收方无需为这笔普通 WRITE 预贴 RECV。
4. **等待完成并校验。** WQE 请求生成 CQE（Completion Queue Entry）。发送端 kernel 用 `mc_ibgda_poll_cq` 等待该 WQE，超时或 CQ 报错会令实验返回失败。发送端主机同步 kernel，将完成结果经 MPI 传给接收端。接收端主机收到成功通知后才发起显存到主机的 `cudaMemcpy` 并逐字节比对。这个顺序避免让一个正在运行的接收 kernel 并发读取 NIC 正在写的地址。持续运行的 GPU 消费者需要采用相应的设备侧信号和可见性协议。 [CUDA GPUDirect RDMA 的同步与内存顺序](https://docs.nvidia.com/cuda/archive/12.8.2/gpudirect-rdma/index.html#synchronization-and-memory-ordering)
5. **释放。** 校验结果通知两个 rank。Mooncake 先销毁 QP、注销 MR，再由应用释放显存。如果发送端 CQ 返回失败，发送端先销毁 QP，再通知持有目标 MR 的接收端。

MPI 只用于启动、元数据与结果交换。payload 通过 IBGDA 传输。本实现允许 WQ、DBR 或 CQ 使用 GPU 可访问的主机映射内存作为控制区，提交者仍然是 GPU。payload 所在的 MR 始终来自 `cudaMalloc`。实现细节见 [Mooncake 的 IBGDA host transport](https://github.com/kvcache-ai/Mooncake/blob/dc695a62e8826e96ffed772a6bd86649fc98072f/mooncake-transfer-engine/src/transport/device/ibgda_device_transport.cpp) 和 [设备端 WQE 与 CQ 实现](https://github.com/kvcache-ai/Mooncake/blob/dc695a62e8826e96ffed772a6bd86649fc98072f/mooncake-transfer-engine/include/transport/device/ibgda_device.cuh)。

## 环境准备

- 两台 Linux 主机，各有一块支持 GPUDirect RDMA 的 NVIDIA GPU 和可用的 mlx5 RDMA 网卡。GPU 与 NIC 之间需要支持 peer DMA 及 GPU 对 NIC doorbell 的访问。通过 `nvidia-smi topo -m` 查看本地拓扑。
- 两端安装与驱动匹配的 CUDA Toolkit、支持 CUDA C++20 的 host 编译器、CMake ≥ 3.25、rdma-core/libmlx5 开发包和 Open MPI。当前代码按 Mooncake `dc695a62` 的设备接口编写，库和头文件使用同一份源码构建。Mooncake 构建依赖见 [官方构建指南](https://github.com/kvcache-ai/Mooncake/blob/dc695a62e8826e96ffed772a6bd86649fc98072f/docs/source/getting_started/build.md)。
- 用 `ibv_devinfo -d mlx5_0` 确认 port 1 为 ACTIVE。两端使用同一链路类型。InfiniBand 需要有效 LID 和已运行的 Subnet Manager。RoCE 使用当前 Mooncake 自动选出的 IPv4-mapped RoCE v2 GID，需要确认该 GID 对应的网口在两机间可达。当前 `connectPeers` 固定配置 QP path MTU 为 4096，实验链路需允许相应的 MTU。
- 该版本通过 `ibv_reg_mr` 注册 payload 显存，NVIDIA Linux 部署通常需要匹配的 `nvidia-peermem` 和 RDMA 驱动栈。控制区可能走 DMA-BUF、GPU VA 或 host-mapped 路径。检查 `ulimit -l` 以及空闲显存和锁页内存，部分控制区分配路径预留 1 GiB。 [CUDA 的 nvidia-peermem 说明](https://docs.nvidia.com/cuda/archive/12.8.2/gpudirect-rdma/index.html#using-nvidia-peermem)
- 两机的 Open MPI 版本兼容，SSH 可非交互登录，MPI 管理网络互通。元数据包含远端地址及访问键，在可信的隔离实验网络中运行。

## 编译和运行

在两个节点上从包含 `Mooncake/` 和 `RDMA_exercies/` 的目录执行。下面将两边的可执行文件放在相同的绝对路径，便于 Open MPI 远程启动。如果已有匹配的 CUDA 版 `libtransfer_engine.so`，可以直接用它编译实验。

```bash
ROOT="$PWD"
git -C "$ROOT/Mooncake" submodule update --init --recursive
cmake -S "$ROOT/Mooncake" -B "$ROOT/Mooncake/build-gdaki" \
  -DUSE_CUDA=ON -DWITH_TE=ON -DWITH_STORE=OFF -DWITH_EP=OFF \
  -DBUILD_SHARED_LIBS=ON -DBUILD_UNIT_TESTS=OFF -DBUILD_EXAMPLES=OFF
cmake --build "$ROOT/Mooncake/build-gdaki" --target transfer_engine -j

LAB="$ROOT/RDMA_exercies/examples/05_gdaki_rdma"
TE_LIB="$ROOT/Mooncake/build-gdaki/mooncake-transfer-engine/src/libtransfer_engine.so"
# 90 对应 Hopper。按实验 GPU 修改，例如 A100 用 80。
cmake -S "$LAB" -B "$LAB/build" \
  -DMOONCAKE_SOURCE_DIR="$ROOT/Mooncake" -DMOONCAKE_TE_LIBRARY="$TE_LIB" \
  -DCMAKE_CUDA_ARCHITECTURES=90
cmake --build "$LAB/build" -j
ldd "$LAB/build/gdaki_rdma"
```

在启动节点执行下面的命令，将 `gpu-a,gpu-b` 替换为实际主机名。程序使用每个进程可见的 CUDA 设备 0，可通过 `CUDA_VISIBLE_DEVICES` 选卡。MPI 参数限定消息通过 TCP 发送，便于和实验的 RDMA 数据路径区分。

```bash
export CUDA_VISIBLE_DEVICES=0
mpirun -np 2 --host gpu-a,gpu-b --map-by ppr:1:node \
  --mca pml ob1 --mca btl self,tcp -x CUDA_VISIBLE_DEVICES \
  "$LAB/build/gdaki_rdma" mlx5_0
```

命令末尾的 mlx5 设备名可省略，由 Mooncake 按 GPU 拓扑发现网卡。两端网卡名不同时，可使用自动选择或用 Open MPI 的 MPMD 方式为每个 rank 提供本地设备名。

看到 `PASS: all 4096 GPU bytes match` 且退出码为 0，表示 GPU 提交和远端字节校验均通过。若 `registerMemory` 失败，检查 peer memory 驱动和锁页限制。若 `createQueuePairs` 报 DevX 或 BF MMIO 映射错误，检查固件、libmlx5、设备权限和 GPU/NIC 拓扑。若 `connectPeers` 或 CQ 等待失败，检查两端链路类型、LID/GID、连通性和 MTU。默认 CQ 等待期限约 10 秒，按设备时钟估算。
