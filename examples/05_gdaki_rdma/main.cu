#include <cuda.h>
#include <cuda_runtime.h>
#include <mpi.h>

#include <array>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <vector>

#include "transport/device/device_transport.h"
#include "transport/device/ibgda_device.cuh"

namespace {

using namespace mooncake::device;
constexpr int kRanks = 2;
constexpr int kQpsPerRank = 1;
constexpr int kBytes = 4096;
constexpr int kReceiver = 1;
constexpr int kSender = 0;

struct Buffer {
    uint8_t payload[kBytes];
    int completion;
};

// Keep GID halves and keys as opaque bit patterns during metadata exchange.
enum MetadataField { Address, Key, Subnet, Interface, Qpn, Lid, Roce, FieldCount };
using Metadata = std::array<int64_t, FieldCount>;

void require(bool ok, int rank, const char* message) {
    if (ok) return;
    std::fprintf(stderr, "rank %d: %s\n", rank, message);
    MPI_Abort(MPI_COMM_WORLD, EXIT_FAILURE);
    std::abort();
}

void checkCuda(cudaError_t result, int rank, const char* operation) {
    if (result == cudaSuccess) return;
    std::fprintf(stderr, "rank %d: %s: %s\n", rank, operation,
                 cudaGetErrorString(result));
    require(false, rank, "CUDA operation failed");
}

__host__ __device__ uint8_t pattern(int index) {
    return static_cast<uint8_t>(1 + index % 251);
}

__global__ void writeAndWait(IbgdaContext ctx, Buffer* buffer,
                             uint64_t timeout_ticks) {
    for (int i = 0; i < kBytes; ++i) {
        buffer->payload[i] = pattern(i);
    }
    __threadfence_system();

    constexpr int channel = 0;
    auto* qp = mc_ibgda_channel(ctx, channel, kReceiver, kQpsPerRank);
    const auto posted_index = static_cast<uint16_t>(qp->wq_head);
    mc_ibgda_put(ctx, channel, kReceiver, kSender, kQpsPerRank,
                 buffer->payload, ctx.raddrs[kReceiver], kBytes);
    const auto result = mc_ibgda_poll_cq(qp, posted_index,
                                         clock64() + timeout_ticks);
    buffer->completion = static_cast<int>(result);
}

}  // namespace

int main(int argc, char** argv) {
    if (MPI_Init(&argc, &argv) != MPI_SUCCESS) return EXIT_FAILURE;
    int rank = -1;
    int size = 0;
    MPI_Comm_rank(MPI_COMM_WORLD, &rank);
    MPI_Comm_size(MPI_COMM_WORLD, &size);
    require(size == kRanks && argc <= 2, rank,
            "usage: launch gdaki_rdma [mlx5_device] with exactly two MPI ranks");
    const char* nic = argc == 2 ? argv[1] : "";
    checkCuda(cudaSetDevice(0), rank, "cudaSetDevice");

    Buffer* allocation = nullptr;
    checkCuda(cudaMalloc(&allocation, sizeof(Buffer)), rank, "cudaMalloc");
    const auto free_buffer = [rank](Buffer* buffer) {
        checkCuda(cudaFree(buffer), rank, "cudaFree");
    };
    std::unique_ptr<Buffer, decltype(free_buffer)> buffer(allocation, free_buffer);
    // Enable CUDA's synchronous memory-operation semantics on the GDR mapping.
    unsigned int sync_memops = 1;
    require(cuPointerSetAttribute(&sync_memops, CU_POINTER_ATTRIBUTE_SYNC_MEMOPS,
                                   reinterpret_cast<CUdeviceptr>(allocation)) ==
                CUDA_SUCCESS,
            rank, "could not set CU_POINTER_ATTRIBUTE_SYNC_MEMOPS");
    checkCuda(cudaMemset(allocation, 0, sizeof(Buffer)), rank, "cudaMemset");
    checkCuda(cudaDeviceSynchronize(), rank, "initial CUDA synchronization");

    auto rdma = createIbgdaDeviceTransport();
    require(rdma && rdma->initialize(nic, kRanks, kRanks * kQpsPerRank) == 0,
            rank, "IBGDA initialization failed");
    RdmaMemoryRegion mr{};
    require(rdma->registerMemory(allocation, kBytes, mr) == 0, rank,
            "could not register GPU payload memory");
    require(rdma->allocateControlBuffer() == 0, rank, "control allocation failed");
    require(rdma->createQueuePairs(nullptr) == 0, rank, "QP creation failed");

    const int peer = 1 - rank;
    const auto local = rdma->localMetadata(mr);
    const Metadata published{local.raddr, local.rkey, local.subnet_prefix,
                             local.interface_id, local.qpns.at(peer),
                             local.lids.at(peer), rdma->isRoce()};
    int64_t gathered[kRanks][FieldCount]{};
    MPI_Allgather(published.data(), FieldCount, MPI_INT64_T, gathered, FieldCount,
                  MPI_INT64_T, MPI_COMM_WORLD);
    require(gathered[peer][Roce] == published[Roce], rank,
            "both ranks must use the same link layer");

    std::vector<int64_t> addresses(kRanks), subnets(kRanks), interfaces(kRanks);
    std::vector<int32_t> keys(kRanks), qpns(kRanks), lids(kRanks);
    for (int i = 0; i < kRanks; ++i) {
        addresses[i] = gathered[i][Address];
        keys[i] = static_cast<int32_t>(gathered[i][Key]);
        qpns[i] = static_cast<int32_t>(gathered[i][Qpn]);
        lids[i] = static_cast<int32_t>(gathered[i][Lid]);
        subnets[i] = gathered[i][Subnet];
        interfaces[i] = gathered[i][Interface];
    }
    // Connect the unused self QP to itself. Marking the local rank inactive
    // would also skip installing the local lkey used by mc_ibgda_put().
    qpns[rank] = local.qpns.at(rank);
    require(rdma->connectPeers(rank, rdma->isRoce(), mr.lkey, addresses, keys,
                               qpns, lids, subnets, interfaces, {1, 1}) == 0,
            rank, "QP connection failed");
    checkCuda(cudaGetLastError(), rank, "IBGDA context setup");
    MPI_Barrier(MPI_COMM_WORLD);

    int completion = static_cast<int>(IbgdaPollResult::Failed);
    if (rank == kSender) {
        const IbgdaContext ctx{
            static_cast<mlx5gda_qp_devctx*>(rdma->qpDevCtxsPtr()),
            static_cast<const uint64_t*>(rdma->raddrsPtr()),
            static_cast<const uint32_t*>(rdma->rkeysPtr()), nullptr, nullptr};
        int clock_khz = 0;
        checkCuda(cudaDeviceGetAttribute(&clock_khz, cudaDevAttrClockRate, 0),
                  rank, "query GPU clock rate");
        // clock64 ticks at the SM clock rate, so the deadline is approximate.
        writeAndWait<<<1, 1>>>(ctx, allocation, uint64_t{10000} * clock_khz);
        checkCuda(cudaGetLastError(), rank, "launch writeAndWait");
        checkCuda(cudaDeviceSynchronize(), rank, "synchronize writeAndWait");
        checkCuda(cudaMemcpy(&completion, &allocation->completion, sizeof(int),
                             cudaMemcpyDeviceToHost),
                  rank, "copy CQ result");
        if (completion != static_cast<int>(IbgdaPollResult::Completed)) {
            // Destroy QPs while the receiver still holds its registered memory.
            rdma.reset();
            const char* reason =
                completion == static_cast<int>(IbgdaPollResult::TimedOut)
                    ? "CQ polling timed out"
                    : "CQ reported an error";
            std::fprintf(stderr, "rank %d: %s\n", rank, reason);
        }
    }
    MPI_Bcast(&completion, 1, MPI_INT, kSender, MPI_COMM_WORLD);

    int passed = completion == static_cast<int>(IbgdaPollResult::Completed);
    if (passed && rank == kReceiver) {
        std::array<uint8_t, kBytes> received{};
        checkCuda(cudaMemcpy(received.data(), allocation, received.size(),
                             cudaMemcpyDeviceToHost),
                  rank, "read remote-written GPU payload");
        for (int i = 0; i < kBytes; ++i) {
            if (received[i] == pattern(i)) continue;
            std::fprintf(stderr, "rank %d: byte %d mismatch (%u != %u)\n",
                         rank, i, static_cast<unsigned>(received[i]),
                         static_cast<unsigned>(pattern(i)));
            passed = 0;
            break;
        }
        if (passed) std::printf("PASS: all %d GPU bytes match\n", kBytes);
    }
    MPI_Bcast(&passed, 1, MPI_INT, kReceiver, MPI_COMM_WORLD);

    // RdmaTransport destroys QPs and deregisters the MR before cudaFree.
    rdma.reset();
    buffer.reset();
    MPI_Finalize();
    return passed ? EXIT_SUCCESS : EXIT_FAILURE;
}
