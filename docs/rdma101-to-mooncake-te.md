# 从 RDMA101 的单边写到 Mooncake Transfer Engine

假设 A 要把本地缓冲区的前 64 KiB 写到 B。用 RDMA101 的写法，A 要拿到 B 的地址和访问密钥，连好队列对，构造工作请求，提交后轮询完成队列。在[实验 01](../examples/01_read_write/main.py) 里，完成初始化、注册和业务协商后，A 只写一行：

```python
check("WRITE", engine.transfer_sync_write(remote, addr, dst, size))
```

**应用告诉 TE 要搬哪段数据，TE 负责把它变成网卡能执行的请求，并把执行结果汇总给应用。** 选用 RDMA 时，底层仍然是 RDMA101 里的 `ibv_post_send` 和 `ibv_poll_cq`。最值得追踪的是这行代码里消失的三个东西：远端的 `rkey`、连接用的 QP，以及代表完成的工作完成记录。

本文对照 RDMA101-main 的 [one_sided_write.c](../../RDMA101-main/examples/one_sided_write/one_sided_write.c) 和本地 Mooncake `dc695a62` 的经典引擎 RDMA 路径。源码链接假设三个仓库目录并列。实验依赖固定为 `mooncake-transfer-engine==0.3.14`，具体实现可能随构建版本变化。实验 01、02 默认用 TCP，切到 `--protocol rdma` 才会走下文的 verbs 路径。

## 1. 先看两边各自写了什么

RDMA101 的 `main()` 先建 TCP 连接，接着调用 `init_rdma → exchange_info → connect_qp`。客户端执行 `post_write`，成功后通过 TCP 发一个字符 `D`，服务端收到后打印缓冲区。沿着同一条时间线看实验 01：

| 阶段 | RDMA101 的 C 程序 | MooncakeTE101 的 Python 程序 | TE 内部接手的工作 |
| --- | --- | --- | --- |
| 准备设备 | 打开设备，查询端口和 GID，分配保护域 PD，创建完成队列 CQ 和队列对 QP | `initialize(ip, "P2PHANDSHAKE", "rdma", device)` | 初始化传输后端、设备上下文和工作线程，按需管理连接 |
| 注册内存 | `ibv_reg_mr` 得到内存区域 MR 和密钥 | 分配缓冲区，调用 `register_memory(addr, capacity)` | 在相应设备上注册，记录地址范围和各设备对应的密钥 |
| 找到对端 | TCP 交换 `peer_info`，包括地址、rkey、QPN、PSN、LID、GID | 控制连接交换 session、地址、容量和期望长度 | 获取对端内存描述，另行交换建连参数 |
| 连通 QP | 手动将 RC QP 从 INIT 转到 RTR、RTS | 传入对端 session | 查找可复用的连接，必要时握手并配置 QP |
| 提交数据 | 填写 SGE 和 WR，调用 `ibv_post_send` | 调用 `transfer_sync_write` | 选择传输路径、切片、填入密钥、组织并提交 WR |
| 等待完成 | 循环 `ibv_poll_cq`，检查 `wc.status` | 检查同步调用返回码 | 轮询 CQ，处理失败，汇总分片状态 |
| 确认与清理 | 发 `D`，注销 MR，销毁 QP、CQ、PD 等 | 读回校验，交换 `done/verified`，注销内存 | 管理内部资源的生命周期，应用负责自己的缓冲区 |

这里比较的是两个示例的分工。直接用 verbs 也能实现连接复用、多网卡和批处理，只是这些逻辑需要自己维护。

## 2. 有了 session，为什么还要传地址？

假设 B 注册了一块 1 MiB 内存，起始地址为 `base`。A 要写到其中偏移 128 KiB 的位置。A 需要同时回答三个问题：

| 问题 | 答案从哪里来 |
| --- | --- |
| 找哪台机器上的哪个引擎？ | B 通过应用控制连接给出 `session = IP:get_rpc_port()`。这里的端口是 TE 的 RPC 端口，实验默认的 `18515` 仅用于应用控制连接。 |
| 写到哪一段？ | B 告诉 A 可用的基址和容量，双方约定偏移。A 计算 `dst = base + 128 * 1024`，确认写入的 64 KiB 没有越界。 |
| 网卡凭什么能写？ | TE 根据远端内存描述找到覆盖该地址范围的注册区，取出所选远端网卡对应的 `rkey`。本端同样需要匹配的 `lkey`。 |

这里有两次不同层次的信息交换。[实验 01 的控制代码](../examples/01_read_write/common.py)让双方约定业务缓冲区。[TransferMetadata](../../Mooncake/mooncake-transfer-engine/src/transfer_metadata.cpp) 在 `P2PHANDSHAKE` 模式下通过 `exchangeMetadata` 直接交换段描述，无需单独部署元数据服务。一个段（Segment）可以描述多个注册区，例如实验 02 中彼此独立的 Key 和 Value。TE 知道哪些范围已注册，只有应用知道这次应该写 Key 的第几页。

再看 [Python 绑定](../../Mooncake/mooncake-integration/transfer_engine/transfer_engine_py.cpp) 的 `TransferEnginePy::transferSync`。它先查 `handle_map_`，未命中才调用 `openSegment`，然后构造请求。下面省略了错误处理和可选参数：

```cpp
entry.opcode        = TransferRequest::WRITE;
entry.source        = (void*)buffer;
entry.target_id     = handle;
entry.target_offset = peer_buffer_address;
entry.length        = length;
```

两个字段很容易读反。这个内存传输接口里的 `target_offset` 填的是**远端虚拟地址**，上例应传 `base + 128 * 1024`。而 `source` 始终指本地缓冲区，实际数据方向由操作码决定：

| 调用 | 数据流向 |
| --- | --- |
| `transfer_sync_write(remote, addr, dst, size)` | A 的 `addr` → B 的 `dst` |
| `transfer_sync_read(remote, addr, dst, size)` | B 的 `dst` → A 的 `addr` |

所以实验 01 在 WRITE 成功后清零本地缓冲区，再用相同的地址参数 READ。若跳过清零，即使读回没有真正更新本地数据，原来的内容也可能让校验误通过。

## 3. 从一次 Python 调用追到网卡

### 提交请求与切片

`transferSync` 用 `allocateBatchID(1)` 给单条请求分配批次，再调用 `submitTransfer`。[MultiTransport](../../Mooncake/mooncake-transfer-engine/src/multi_transport.cpp) 根据目标、可用后端和请求提示选择传输方式，把任务按后端分组提交。实验能在 TCP 和 RDMA 之间切换，靠的就是这层统一接口。显式选择 RDMA 并不保证失败时会自动改走 TCP。

进入 [RdmaTransport](../../Mooncake/mooncake-transfer-engine/src/transport/rdma_transport/rdma_transport.cpp) 后，一个请求可以拆成多个分片（Slice）。分片长度受配置的块大小、尾块合并阈值和两端注册区边界约束。举个例子，若要写 64 KiB，远端当前 MR 只剩 16 KiB，紧接着的 48 KiB 也已单独注册，那么第一片最多写 16 KiB。下一片要重新匹配注册区和密钥，不能拿第一块的 rkey 一直写下去。

### 选网卡与建连

TE 根据内存位置、设备拓扑和可用网卡选择本地和远端设备，再取得对应的 lkey 和 rkey。多网卡环境下，不同分片有机会走不同路径。若只配置了一张可用网卡，就没有多条网卡路径可以分摊流量。

[WorkerPool](../../Mooncake/mooncake-transfer-engine/src/transport/rdma_transport/worker_pool.cpp) 将分片交给对应的端点（Endpoint）。连接尚未就绪时，[RdmaEndPoint](../../Mooncake/mooncake-transfer-engine/src/transport/rdma_transport/rdma_endpoint.cpp) 的 `setupConnectionsByActive` 和 `setupConnectionsByPassive` 负责两端握手与 QP 配置。后续请求可复用已建立的连接。**缓存段句柄和复用 QP 是两件事**，前者解决“对端有哪些内存”，后者解决“通过哪条连接访问”。

### 发出 WR 与收集完成状态

打开 `RdmaEndPoint::submitPostSend`，就能看到与 RDMA101 的 `post_write` 几乎逐项对应的代码：

| verbs 字段 | TE 填入的内容 |
| --- | --- |
| `sge.addr / length / lkey` | 本地分片地址、长度、本地设备的注册密钥 |
| `wr.opcode` | `IBV_WR_RDMA_WRITE` 或 `IBV_WR_RDMA_READ` |
| `wr.wr.rdma.remote_addr / rkey` | 远端分片地址及对应的远端密钥 |
| `wr.wr_id` | 分片指针，用来将完成结果关联回软件任务 |
| `wr.next` | 指向下一条 WR，同一 QP 上的多条 WR 可以串起来提交 |

发送端会考虑 QP 深度和 CQ 中尚未回收的工作量。[RdmaContext::poll](../../Mooncake/mooncake-transfer-engine/src/transport/rdma_transport/rdma_context.cpp) 调用 `ibv_poll_cq`，`WorkerPool::performPollCq` 处理完成记录。部分失败可以进入 `redispatch` 重新调度，重试次数有上限。Python 同步接口通过 `getTransferStatus` 等待请求完成，成功返回 0，失败或超时需要调用方处理。

因此，一次 Python 调用、一个批次、一个分片、一条 WR 和一条 CQ 完成记录之间没有固定的一一对应关系。尤其是 WR 可以成链提交，某些配置下也只对部分 WR 请求完成通知。

## 4. 把单次写扩展到 KV Cache

[实验 02](../examples/02_pd_kv/main.py) 的默认页表能说明为什么应用和 TE 都会改变请求的粒度。Prefill 的源页是 `[1, 2, 5, 6]`，Decode 的目标页是 `[4, 5, 0, 2]`。[kv_layout.py](../examples/02_pd_kv/kv_layout.py) 的 `runs()` 只有在两端页号都连续时才合并：

| 源页 → 目标页 | 每层、每个张量的写入 |
| --- | --- |
| `1 → 4` 和 `2 → 5` | 两边都连续，合成一段，写 2 页 |
| `5 → 0` | 单独写 1 页 |
| `6 → 2` | 目标页与上一段不连续，单独写 1 页 |

默认每页有 16 个 token、32 个 KV 头，每头 128 个 BF16 元素，所以每页为 `16 × 32 × 128 × 2 = 128 KiB`。48 层、K 和 V 两个张量，最终得到：

- **288 段**：`48 × 2 × 3`。逐页提交则需要 384 段。
- **48 MiB**：`48 × 2 × 4 × 128 KiB`。合并只减少描述这些数据所需的地址段数。

应用的 `blocks()` 用张量步长计算出这 288 组本地地址、远端地址和长度，一次交给 `batch_transfer_sync_write`。TE 再根据网卡和 MR 的限制切片并提交。前一步利用了 KV 页的业务布局，后一步利用了设备信息。因此日志中的 `blocks=288` 不能直接当作 `ibv_post_send` 的调用次数。

## 5. 写成功后，谁通知对端？

RDMA101 客户端已经轮询到了成功的完成记录，为什么还要发 `D`？普通单边 WRITE 不要求目标应用为这次写入投递接收请求，目标应用也不会因此自动执行“开始消费数据”的逻辑。实验 01 把这几个时刻分开了：

1. **传输成功**。发起端确认同步 WRITE 返回 0，可以清零并复用本地源缓冲区。
2. **发起端校验通过**。发起端 READ 回来比对，然后通过控制连接发 `done`。
3. **目标端校验通过**。目标端检查写入内容和未写区域，回复 `verified`。双方按约定结束使用并注销缓冲区。

TE 也提供带通知的提交接口，但通知的业务含义仍由双方约定。批量写失败时，部分数据可能已经写入，应用不能把整批当作可自动回滚的事务。用于 KV Cache 时，应等整批成功后再发布页面可用状态。

[实验 03](../examples/03_cpu_gpu_rdma/main.py) 还多了 GPU 同步问题。GPU 端在填充张量后执行 `torch.cuda.synchronize(args.gpu)`，再把地址交给 CPU 端读取。注册 CUDA 地址不会替应用确认生产数据的 kernel 已经完成，机器也仍需满足 GPUDirect RDMA 的运行条件。

回到最初那行 WRITE，读代码时可以按三个问题定位：**地址是否算对**，看应用页表和控制消息；**地址能否访问**，看段描述、MR、密钥和 QP；**数据何时可用**，分别看 TE 返回状态和应用的完成协议。
