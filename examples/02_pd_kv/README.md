# 02 · 用 Mooncake 传输指定的 KV Cache 页

本实验模拟一个请求从 Prefill 切换到 Decode。每个进程为每层独立分配一个 Key 张量和一个 Value 张量。Prefill 填充所有页，Decode 只接收所选页。无需 GPU、模型权重或 SGLang 服务。

## 先跑一次

在 Linux 虚拟环境里进入本目录，执行 `python -m pip install -r requirements.txt`。两端使用相同版本的 NumPy，以便复现校验数据。

```bash
# 终端 A，等待 listening
python main.py decode --pages 4 5 0 2
# 终端 B
python main.py prefill --pages 1 2 5 6
```

`--pages` 表示本端按请求顺序排列的物理页号，从 0 开始。每次运行服务一个请求。下面这组命令改用原模型的 KV 头数，选择三页，改变它们在目标池中的位置。

```bash
# 终端 A
python main.py decode --head-num 4 --pages 7 2 3
# 终端 B
python main.py prefill --head-num 4 --pages 0 5 6
```

## 张量与模型参数

[Qwen3-30B-A3B-Thinking-2507 官方配置](https://huggingface.co/Qwen/Qwen3-30B-A3B-Thinking-2507/blob/main/config.json) 使用 GQA，48 层、32 个查询头、4 个 KV 头，每头 128 维。默认 MHA 实验把 KV 头数扩展为 32，方便比较两种布局。页数和每页 token 数是实验设置。未模拟注意力计算、MoE 路由或跨设备分片。

```python
shape = (page_num, page_size, head_num, head_dim)
cache = [
    {"key": np.zeros(shape, dtype=bfloat16),
     "value": np.zeros(shape, dtype=bfloat16)}
    for _ in range(layers)
]
# cache[layer]["key"][page] 形状为 [page_size, head_num, head_dim]
```

| 参数 | 默认值 | 含义 |
| --- | ---: | --- |
| --layers | 48 | 层数 |
| --page-num | 8 | 每层的物理页数 |
| --page-size | 16 | 每页 token 数 |
| --head-num | 32 | KV 头数，设为 4 可对齐 Qwen3-30B-A3B |
| --head-dim | 128 | 单头元素数 |

两端的层数和四维张量形状必须相同。页表长度必须相等，页号须在范围内且本端不重复。缩小页池时记得同时指定有效的 `--pages`。每个进程的 K/V 共占 `2 × layers × page_num × page_size × head_num × head_dim × 2` 字节，最后一个 2 是 BF16 元素宽度。

## 传输时序

```mermaid
sequenceDiagram
    participant P as Prefill
    participant D as Decode
    P->>P: 生成各层 K 和 V，分别注册
    D->>D: 分配零初始化的 K 和 V，分别注册
    D-->>P: session、逐层 K/V 基址列表、张量形状、目标页号
    P->>P: 配对页表，合并两端同时连续的页
    P->>P: 按层和 K/V 类型生成地址数组
    P->>D: TE batch_transfer_sync_write
    P-->>D: done 和源页号
    D->>D: 逐层检查已写页与未写页
    D-->>P: verified
    P->>P: 注销 K 和 V
    D->>D: 注销 K 和 V
```

[main.py](main.py) 调用 Mooncake，[control.py](control.py) 只交换元数据和状态。参考 SGLang 的 `group_concurrent_contiguous` 和 `_send_kvcache_generic`，[kv_layout.py](kv_layout.py) 中的 `runs` 合并页，`blocks` 生成批量传输参数。控制协议为教学简化版，不能直接接入 SGLang。

## 跟踪默认请求的 64 个 token

| 逻辑 token | Prefill 页 | Decode 页 | 处理 |
| --- | ---: | ---: | --- |
| 0–15 | 1 | 4 | 第一块起点 |
| 16–31 | 2 | 5 | 两端连续，合入第一块 |
| 32–47 | 5 | 0 | 第二块 |
| 48–63 | 6 | 2 | 目标不连续，另起第三块 |

如果把最后两页一起写到目标页 0 开始的连续区间，就会覆盖页 1 并漏掉页 2。合并时必须保留逻辑顺序。对每个张量分别取基址，用 NumPy 以字节为单位的步长计算地址。

```python
tensor = cache[layer][name]
page_bytes = tensor.strides[0]
src = tensor.ctypes.data + src_page * page_bytes
dst = remote_addresses[layer][name] + dst_page * page_bytes
length = count * page_bytes
```

默认 MHA 每页 128 KiB，每层单个张量 1 MiB。例如第 0 层 Key 首块从本地 Key 基址 + 128 KiB 写到远端 Key 基址 + 512 KiB，长度 256 KiB。Value 使用独立基址。合并前共有 2 × 48 × 4 = 384 块，合并后一次批量提交 288 块。

| KV 头数 | 单个张量形状 | 每端 K + V | 传 4 页 | 传输块 |
| --- | --- | ---: | ---: | ---: |
| 32（MHA） | [8, 16, 32, 128] | 96 MiB | 48 MiB | 288 |
| 4（Qwen3 GQA） | [8, 16, 4, 128] | 12 MiB | 6 MiB | 288 |

Decode 根据 K/V 类型、层号和源页号重建期望值，逐位检查 BF16 数据，并检查未选中页仍为全零。看到 `Decode verified` 和 `Prefill received Decode ACK` 即完成。独立测试可运行 `python -m unittest -v test_layout`。

双机运行时 Decode 添加 `--ip 10.0.0.2`，Prefill 添加 `--ip 10.0.0.1 --peer 10.0.0.2`，替换为实际地址。启用 RDMA 时两边同时添加 `--protocol rdma --device mlx5_0` 并使用本机设备名。控制端口默认 18515，TE 另用动态端口。仅在可信实验网络使用。
