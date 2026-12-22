cmake_minimum_required(VERSION 3.25)
project(mooncake_gdaki_rdma LANGUAGES CXX CUDA)

find_package(MPI REQUIRED COMPONENTS CXX)
find_package(CUDAToolkit REQUIRED)

set(MOONCAKE_SOURCE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../../../Mooncake"
    CACHE PATH "Mooncake source checkout used to build Transfer Engine")
set(MOONCAKE_TE_LIBRARY "" CACHE FILEPATH "Path to CUDA-enabled libtransfer_engine.so")
set(TE_INCLUDE_DIR "${MOONCAKE_SOURCE_DIR}/mooncake-transfer-engine/include")
if(NOT EXISTS "${TE_INCLUDE_DIR}/transport/device/ibgda_device.cuh"
   OR NOT EXISTS "${MOONCAKE_TE_LIBRARY}")
  message(FATAL_ERROR "Set MOONCAKE_SOURCE_DIR and MOONCAKE_TE_LIBRARY to a matching CUDA-enabled Mooncake source and shared library.")
endif()
find_path(MLX5_INCLUDE_DIR NAMES infiniband/mlx5dv.h REQUIRED)

add_executable(gdaki_rdma main.cu)
target_compile_definitions(gdaki_rdma PRIVATE USE_CUDA OMPI_SKIP_MPICXX)
target_include_directories(gdaki_rdma PRIVATE "${TE_INCLUDE_DIR}" "${MLX5_INCLUDE_DIR}")
target_link_libraries(gdaki_rdma PRIVATE MPI::MPI_CXX CUDA::cudart CUDA::cuda_driver
                                        "${MOONCAKE_TE_LIBRARY}")
set_target_properties(gdaki_rdma PROPERTIES CUDA_STANDARD 20
  CUDA_STANDARD_REQUIRED ON CUDA_EXTENSIONS OFF)
