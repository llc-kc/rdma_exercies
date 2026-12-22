from ctypes import memmove
import unittest

from kv_layout import allocate, blocks, runs, shape_for, verify


class LayoutTest(unittest.TestCase):
    def test_head_num(self):
        self.assertEqual(shape_for(), (8, 16, 32, 128))
        for heads in (4, 8, 32):
            self.assertEqual(shape_for(head_num=heads), (8, 16, heads, 128))
        with self.assertRaises(ValueError):
            shape_for(head_num=0)
        with self.assertRaises(ValueError):
            allocate(0, shape_for(), False)

    def test_joint_contiguity(self):
        self.assertEqual(runs([1, 2, 5, 6], [4, 5, 0, 2], 8),
                         [(1, 4, 2), (5, 0, 1), (6, 2, 1)])
        self.assertEqual(runs([0, 2], [0, 1], 3), [(0, 0, 1), (2, 1, 1)])

    def test_invalid(self):
        for src, dst in [([], []), ([0], [1, 2]), ([0, 1], [2, 2]),
                         ([-1], [0]), ([0], [8]), ([0], [0.5])]:
            with self.subTest(src=src, dst=dst), self.assertRaises(ValueError):
                runs(src, dst, 8)

    def test_offsets_and_verification(self):
        shape = shape_for(5, 3, 2, 4)
        local = allocate(2, shape, True)
        remote = allocate(2, shape, False)
        bases = [{name: tensor.ctypes.data for name, tensor in tensors.items()}
                 for tensors in remote]
        src, dst = [0, 1, 4], [2, 3, 0]
        plan = list(blocks(local, bases, src, dst))
        self.assertEqual(len(plan), 8)
        for layer, tensors in enumerate(local):
            for i, (name, tensor) in enumerate(tensors.items()):
                self.assertEqual(tensor.shape, shape)
                self.assertTrue(tensor.flags.owndata)
                self.assertTrue(tensor.flags.c_contiguous)
                a = tensor.ctypes.data
                b = bases[layer][name]
                start = layer * 4 + i * 2
                self.assertEqual(plan[start:start + 2],
                                 [(a, b + 96, 96), (a + 192, b, 48)])
        for source, target, size in plan:
            memmove(target, source, size)
        verify(remote, src, dst)
        for name, page in [("key", 1), ("value", 3)]:
            with self.assertRaises(ValueError):
                remote[1][name][page] = 1
                verify(remote, src, dst)
            remote[1][name][page] = 0
