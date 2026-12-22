# Mooncake TE 101

Inspired by https://github.com/alogfans/RDMA101

五个独立实验。实验 01 至 04 使用 Python，实验 05 使用 CUDA C++。实验 01、02 和 04 默认在 Linux 单机上使用 CPU 内存和 Mooncake TCP transport，实验 03 使用双机 RDMA 和 NVIDIA GPU，实验 05 使用两台带 NVIDIA GPU 和 mlx5 网卡的 Linux 主机。所有实验均无需启动 SGLang 或下载模型权重。

| 实验 | 重点 |
| --- | --- |
| [01 · 注册与单边读写](examples/01_read_write/README.md) | 配置注册容量和传输长度、WRITE、清零、READ、双端校验 |
| [02 · PD KV Cache](examples/02_pd_kv/README.md) | 每层独立分配四维 BF16 Key 和 Value 张量，支持 MHA 和 Qwen3 GQA，按指定页批量写入 |
| [03 · CPU 通过 RDMA 读写 GPU 显存](examples/03_cpu_gpu_rdma/README.md) | CPU 端主动 READ 远端 CUDA 张量，再 WRITE 新内容，两端分别校验 |
| [04 · gRPC 元数据交换](examples/04_grpc_metadata/README.md) | 通过 gRPC 获取 TE session、地址和容量，再通过 TE 单边写入 |
| [05 · GDAKI RDMA](examples/05_gdaki_rdma/README.md) | CUDA kernel 直接提交 IBGDA RDMA WRITE、轮询 CQ，远端校验显存数据 |

想知道一次 `transfer_sync_write` 背后发生了什么，可以先读[从 RDMA101 的单边写到 Mooncake Transfer Engine](docs/rdma101-to-mooncake-te.md)。文中对照两边源码，解释地址和 rkey 从哪里来、谁负责建连和轮询，以及 KV 页怎样变成批量请求。

## 快速开始

在项目根目录执行，推荐 Python 3.11。两个终端分步运行时都要激活同一个环境。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -c 'from mooncake.engine import TransferEngine'
python smoke.py
```

`smoke.py` 只运行实验 01 和 02，等待服务端就绪后再启动客户端。成功时最后一行是 `All TCP examples passed`。只想研究地址计算时，可以安装 NumPy 和 ml-dtypes 后运行 `python -m unittest discover -s examples/02_pd_kv -v`。实验 03 的硬件准备和双机命令见[单独说明](examples/03_cpu_gpu_rdma/README.md)。实验 04 需要安装 gRPC 依赖并生成 Protobuf 代码，见[实验 04 说明](examples/04_grpc_metadata/README.md)。实验 05 有独立的[原理、编译与双机运行说明](examples/05_gdaki_rdma/README.md)。

**动态库依赖**　预编译 wheel 即使走 TCP 也可能链接 CUDA 和 RDMA 库。若导入失败，先用下面的命令找出缺少的库。

```bash
ldd "$(python -c 'import sysconfig; print(sysconfig.get_path("platlib"))')/mooncake/engine.so" | grep 'not found'
```

Ubuntu 上 `libibverbs1` 和 `ibverbs-providers` 分别提供 verbs 和 mlx5 库。按环境配置 NVIDIA 驱动用户态库 `libcuda.so.1` 和 CUDA 12 运行时 `libcudart.so.12`，或使用适配本机的 Mooncake 构建。只安装 CUDA runtime 无法提供驱动库。

## 换成双机或 RDMA

下面以 Decode 为 10.0.0.2、Prefill 为 10.0.0.1 为例。替换为双方可达的 IPv4 和各自网卡名。双机 TCP 可把两边的 `--protocol rdma --device mlx5_0` 都去掉。实验 01 的 target 和 initiator 使用相同参数。

```bash
python examples/02_pd_kv/main.py decode --ip 10.0.0.2 --protocol rdma --device mlx5_0
python examples/02_pd_kv/main.py prefill --ip 10.0.0.1 --peer 10.0.0.2 --protocol rdma --device mlx5_0
```

- 实验 01 和 02 的 `--port` 默认 18515，仅用于控制连接。TE 使用 P2PHANDSHAKE，session 由本机 IP 和 `get_rpc_port()` 返回的实际端口组成。两端还需要允许 TE 的 RPC 和数据连接。
- RDMA 环境先检查 `ibv_devinfo`、端口状态、网络可达性及锁页额度。实验 01 和 02 只注册主机内存，实验 03 的目标端还需要支持 GPUDirect RDMA。
- 每次启动只服务一个对端。示例会交换裸地址，控制协议无认证或加密，仅用于可信的隔离实验网络。

## 源码对照

按 RDMA101-main 的 examples 与 docs 分层组织。以下是编写时参考的本地源码位置，运行时无需这些仓库。

- RDMA101-main 的 `examples/one_sided_write` 和 `examples/programming_model`。
- Mooncake `dc695a62` 的 `mooncake-integration/transfer_engine/transfer_engine_py.cpp` 和 `mooncake-wheel/tests/transfer_engine_initiator_test.py`。
- SGLang `5d0de926ad` 的 `python/sglang/srt/distributed/device_communicators/mooncake_transfer_engine.py` 和 `python/sglang/srt/disaggregation/mooncake/conn.py` 中的 `_send_kvcache_generic`。
