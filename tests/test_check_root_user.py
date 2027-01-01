import importlib.util
import pathlib
import unittest
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
CHECK_ROOT_USER_PY = REPO_ROOT / 'recipes' / 'checkRootUser.py'
SPEC = importlib.util.spec_from_file_location('check_root_user', CHECK_ROOT_USER_PY)
check_root_user = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_root_user)


class CheckRootUserTests(unittest.TestCase):
    def test_parses_uid_after_shell_warning(self):
        output = (
            'bash: /opt/conda/lib/libtinfo.so.6: no version information '
            'available (required by bash)\n'
            '0\n'
        )

        self.assertEqual(check_root_user._parse_user_id(output), 0)

    def test_rejects_output_without_uid(self):
        output = (
            'bash: /opt/conda/lib/libtinfo.so.6: no version information '
            'available (required by bash)\n'
        )

        with self.assertRaises(ValueError):
            check_root_user._parse_user_id(output)

    def test_container_check_accepts_root_and_rejects_non_root_user(self):
        with mock.patch.object(check_root_user, 'executeCommandDirectly', return_value=(0, '0\n')):
            check_root_user.checkRootUserInContainer('example/img:1.0')

        with mock.patch.object(
            check_root_user,
            'executeCommandDirectly',
            side_effect=[(0, '1000\n'), (0, 'neuro\n')],
        ):
            with self.assertRaisesRegex(Exception, "user 'neuro'.*UID: 1000"):
                check_root_user.checkRootUserInContainer('example/img:1.0')

        with mock.patch.object(check_root_user, 'executeCommandDirectly', return_value=(1, 'daemon error')):
            with self.assertRaisesRegex(Exception, 'Docker command failed'):
                check_root_user.checkRootUserInContainer('example/img:1.0')


if __name__ == '__main__':
    unittest.main()
