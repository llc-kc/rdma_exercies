"""每层独立的 BF16 Key / Value 张量与页映射。"""
import numpy as np
from ml_dtypes import bfloat16


def shape_for(page_num=8, page_size=16, head_num=32, head_dim=128):
    shape = (page_num, page_size, head_num, head_dim)
    if min(shape) <= 0:
        raise ValueError("所有张量维度必须为正数")
    return shape


def check_pages(pages, page_num):
    if not pages or any(type(p) is not int or not 0 <= p < page_num for p in pages):
        raise ValueError(f"页表不能为空，页号须在 [0, {page_num}) 内")
    if len(set(pages)) != len(pages):
        raise ValueError("本示例要求物理页号不重复")


def runs(src, dst, page_num):
    check_pages(src, page_num)
    check_pages(dst, page_num)
    if len(src) != len(dst):
        raise ValueError("两端选择的页数不同")
    result = []
    for s, d in zip(src, dst):
        if result:
            a, b, n = result[-1]
            if (s, d) == (a + n, b + n):
                result[-1] = (a, b, n + 1)
                continue
        result.append((s, d, 1))
    return result


def blocks(cache, remote, src, dst):
    groups = runs(src, dst, cache[0]["key"].shape[0])
    for tensors, addresses in zip(cache, remote, strict=True):
        for name, tensor in tensors.items():
            page_bytes = tensor.strides[0]
            for s, d, count in groups:
                yield (tensor.ctypes.data + s * page_bytes,
                       addresses[name] + d * page_bytes,
                       count * page_bytes)


def sample(name, layer, page, shape):
    # 按源物理页独立生成模拟值，便于 Decode 检查页序、层号和 K/V。
    rng = np.random.default_rng([int(name == "value"), layer, page])
    return rng.standard_normal(shape, dtype=np.float32).astype(bfloat16)


def allocate(layers, shape, prefill):
    if layers <= 0:
        raise ValueError("层数必须为正数")
    cache = [{"key": np.zeros(shape, dtype=bfloat16),
              "value": np.zeros(shape, dtype=bfloat16)} for _ in range(layers)]
    if prefill:
        for layer, tensors in enumerate(cache):
            for name, tensor in tensors.items():
                for page in range(shape[0]):
                    tensor[page] = sample(name, layer, page, shape[1:])
    return cache


def verify(cache, src, dst):
    runs(src, dst, cache[0]["key"].shape[0])
    mapping = dict(zip(dst, src))
    for layer, tensors in enumerate(cache):
        for name, tensor in tensors.items():
            for page, data in enumerate(tensor):
                actual = data.view(np.uint16)
                if page in mapping:
                    expected = sample(name, layer, mapping[page], data.shape)
                    valid = np.array_equal(actual, expected.view(np.uint16))
                else:
                    valid = not actual.any()
                if not valid:
                    raise ValueError(f"{name} layer={layer} page={page} 数据不匹配")
