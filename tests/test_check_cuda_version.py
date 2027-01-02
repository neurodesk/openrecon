import importlib.util
import pathlib
import unittest
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
CHECK_CUDA_PY = REPO_ROOT / 'recipes' / 'checkCudaVersion.py'
SPEC = importlib.util.spec_from_file_location('check_cuda_version', CHECK_CUDA_PY)
check_cuda_version = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_cuda_version)


class CheckCudaVersionTests(unittest.TestCase):
    def test_parses_pytorch_cuda_version_after_shell_warning(self):
        output = (
            'bash: /opt/conda/lib/libtinfo.so.6: no version information '
            'available (required by bash)\n'
            '11.8\n'
        )

        self.assertEqual(check_cuda_version._parse_pytorch_cuda_version(output), '11.8')

    def test_treats_pytorch_without_cuda_as_missing(self):
        output = (
            'bash: /opt/conda/lib/libtinfo.so.6: no version information '
            'available (required by bash)\n'
            'None\n'
        )

        self.assertIsNone(check_cuda_version._parse_pytorch_cuda_version(output))

    def test_container_check_accepts_versions_at_or_below_limit_and_no_cuda(self):
        scenarios = [
            [(0, 'Cuda compilation tools, release 11.8, V11.8.89\n'), (0, '11.7\n')],
            [(0, 'CUDA_NOT_FOUND\n'), (0, 'TORCH_NOT_FOUND\n')],
        ]
        for responses in scenarios:
            with self.subTest(responses=responses):
                with mock.patch.object(check_cuda_version, 'executeCommandDirectly', side_effect=responses):
                    check_cuda_version.checkCudaVersionInContainer('example/img:1.0', maxCudaVersion='11.8')

    def test_container_check_rejects_nvcc_or_pytorch_above_limit(self):
        scenarios = [
            ([(0, 'Cuda compilation tools, release 12.1, V12.1.66\n'), (0, 'TORCH_NOT_FOUND\n')], '12.1'),
            ([(0, 'CUDA_NOT_FOUND\n'), (0, '12.4\n')], '12.4'),
            ([(1, 'daemon error')], 'Docker command failed'),
        ]
        for responses, expected_error in scenarios:
            with self.subTest(expected_error=expected_error):
                with mock.patch.object(check_cuda_version, 'executeCommandDirectly', side_effect=responses):
                    with self.assertRaisesRegex(Exception, expected_error):
                        check_cuda_version.checkCudaVersionInContainer('example/img:1.0', maxCudaVersion='11.8')


if __name__ == '__main__':
    unittest.main()
