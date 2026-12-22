# 04 · 用 gRPC 交换缓冲区元数据

Target 注册一块 CPU 内存，通过 gRPC 返回这块内存的 TE session、起始地址和容量。Initiator 用这三个字段定位并检查目标缓冲区，再通过 Mooncake TCP transport 执行单边 WRITE。gRPC 消息只携带元数据和校验请求。TE 仍通过 `P2PHANDSHAKE` 建立传输连接。

```mermaid
sequenceDiagram
    participant I as Initiator
    participant T as Target
    Note over I,T: 各自初始化 TE 并注册 CPU 内存
    I->>T: gRPC GetBuffer
    T-->>I: TE session、地址、容量
    I->>T: Mooncake TE 单边 WRITE
    I->>T: gRPC VerifyWrite
    T-->>I: 校验成功
    Note over I,T: 解除内存注册
```

## 单机运行

在本实验目录执行。推荐 Linux 和 Python 3.11。Mooncake wheel 的动态库依赖见[项目首页](../../README.md#快速开始)。

```bash
python -m pip install -r requirements.txt
python -m grpc_tools.protoc -I . --python_out=. --grpc_python_out=. metadata.proto
```

第一个终端启动 Target。

```bash
python main.py target
```

看到 `listening` 后，在使用同一 Python 环境的第二个终端启动 Initiator。

```bash
python main.py initiator
```

成功时两端分别输出 `target verified bytes=39` 和 `WRITE verified bytes=39`，随后退出。Target 最多等待 120 秒。gRPC 默认监听 `127.0.0.1:18516`，TE session 使用 Target 的 IP 和 TE 另行分配的 RPC 端口。

## 双机运行

将两端的 `--ip` 设为各自可达的 IPv4，Initiator 再通过 `--peer` 指定 Target 的 IP。用 `--port` 修改 gRPC 端口时，两端传入同一个端口号。网络须允许 gRPC 控制连接以及 TE 的 RPC 和数据连接。实验只服务一次写入，gRPC 使用明文并暴露目标内存地址，请在可信的隔离网络运行。
