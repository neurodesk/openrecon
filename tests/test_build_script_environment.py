import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = REPOSITORY_ROOT / "recipes" / "build.sh"
TEST_RECIPE_DIR = REPOSITORY_ROOT / "recipes" / "qsmxt"
BUILD_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "build-apps.yml"


def run_build_until_docker_probe(temporary_path):
    recipe_directory = temporary_path / "recipe"
    recipe_directory.mkdir()
    (recipe_directory / "README.md").write_text("# Test recipe\n")
    (recipe_directory / "OpenReconLabel.json").write_text("{}\n")
    (recipe_directory / "params.sh").write_text(
        "export toolName=test\n"
        "export version=1.0.0\n"
        "export baseDockerImage=example/test_1.0.0\n"
    )

    fake_bin = temporary_path / "bin"
    fake_bin.mkdir()
    for command_name in ("python3", "7z"):
        fake_command = fake_bin / command_name
        fake_command.write_text("#!/bin/sh\nexit 0\n")
        fake_command.chmod(0o755)

    fake_docker = fake_bin / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 1\n")
    fake_docker.chmod(0o755)

    # Expose only the utilities needed by the fixture, excluding host npm and nvm.
    for command_name in ("cp", "dirname", "mv", "rm", "sed", "touch"):
        (fake_bin / command_name).symlink_to(shutil.which(command_name))

    environment = {
        "HOME": str(temporary_path),
        "NVM_DIR": str(temporary_path / ".nvm"),
        "PATH": str(fake_bin),
        "CI": "1",
    }

    return subprocess.run(
        ["/bin/bash", str(BUILD_SCRIPT)],
        cwd=recipe_directory,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=10,
    )


class BuildScriptEnvironmentTests(unittest.TestCase):
    def test_rejects_system_python_before_installing_dependencies(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            fake_bin = temporary_path / "bin"
            fake_bin.mkdir()
            pip_marker = temporary_path / "pip-was-invoked"
            fake_python = fake_bin / "python3"
            fake_pip = fake_bin / "pip3"
            fake_python.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"-c\" ]; then\n"
                "    exit 1\n"
                "fi\n"
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"pip\" ]; then\n"
                f"    touch {shlex.quote(str(pip_marker))}\n"
                "fi\n"
                "exit 99\n"
            )
            fake_python.chmod(0o755)
            fake_pip.write_text(
                "#!/bin/sh\n"
                f"touch {shlex.quote(str(pip_marker))}\n"
                "exit 99\n"
            )
            fake_pip.chmod(0o755)

            environment = os.environ.copy()
            environment["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            environment["CI"] = "1"
            environment.pop("VIRTUAL_ENV", None)

            result = subprocess.run(
                ["/bin/bash", str(BUILD_SCRIPT)],
                cwd=TEST_RECIPE_DIR,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("virtual environment", result.stdout.lower())
            self.assertFalse(pip_marker.exists(), result.stdout)

    def test_dependency_and_build_commands_share_the_selected_python(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recipe_directory = temporary_path / "recipe"
            recipe_directory.mkdir()
            (recipe_directory / "OpenReconLabel.json").write_text("{}\n")
            (recipe_directory / "params.sh").write_text(
                "export toolName=test\n"
                "export version=1.0.0\n"
                "export baseDockerImage=example/test_1.0.0\n"
            )

            fake_bin = temporary_path / "bin"
            fake_bin.mkdir()
            python_log = temporary_path / "python-invocations.log"
            pip3_marker = temporary_path / "pip3-was-invoked"

            fake_python = fake_bin / "python3"
            fake_python.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(python_log))}\n"
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"pip\" ] && [ \"$3\" = \"show\" ]; then\n"
                "    exit 1\n"
                "fi\n"
                "exit 0\n"
            )
            fake_python.chmod(0o755)

            fake_pip3 = fake_bin / "pip3"
            fake_pip3.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(pip3_marker))}\nexit 99\n")
            fake_pip3.chmod(0o755)

            for command_name in ("7z", "docker"):
                cmd = fake_bin / command_name
                cmd.write_text("#!/bin/sh\nexit 0\n")
                cmd.chmod(0o755)

            environment = os.environ.copy()
            environment["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            environment["CI"] = "1"

            result = subprocess.run(
                ["/bin/bash", str(BUILD_SCRIPT), "--ignore-mdpdf", "--remote-only"],
                cwd=recipe_directory,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertFalse(pip3_marker.exists(), result.stdout)
            invocations = python_log.read_text().splitlines()
            self.assertIn("-m pip install jsonschema", invocations)
            self.assertIn("-m pip install packaging", invocations)
            self.assertTrue(
                any(line.startswith("-u ") and line.endswith("/build.py") for line in invocations),
                invocations,
            )

    def test_existing_nvm_mdpdf_skips_node_discovery(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            nvm_bin = temporary_path / ".nvm" / "versions" / "node" / "bin"
            nvm_bin.mkdir(parents=True)
            node_marker = temporary_path / "node-command-was-invoked"

            fake_mdpdf = nvm_bin / "mdpdf"
            fake_mdpdf.write_text("#!/bin/sh\nprintf 'pdf' > README.pdf\n")
            fake_mdpdf.chmod(0o755)

            nvm_script = temporary_path / ".nvm" / "nvm.sh"
            nvm_script.write_text(
                f'export PATH={shlex.quote(str(nvm_bin))}:"$PATH"\n'
                "nvm() {\n"
                f"    touch {shlex.quote(str(node_marker))}\n"
                "}\n"
                "npm() {\n"
                f"    touch {shlex.quote(str(node_marker))}\n"
                "}\n"
            )

            result = run_build_until_docker_probe(temporary_path)

            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("README.pdf generated successfully", result.stdout)
            self.assertIn("Docker daemon is not reachable", result.stdout)
            self.assertFalse(node_marker.exists(), result.stdout)

    def test_nvm_node_uses_local_version_before_installing(self):
        for node_is_installed in (True, False):
            with self.subTest(node_is_installed=node_is_installed):
                self.check_nvm_node_discovery(node_is_installed)

    def check_nvm_node_discovery(self, node_is_installed):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            nvm_directory = temporary_path / ".nvm"
            nvm_directory.mkdir()
            node_log = temporary_path / "node-commands.log"

            fake_mdpdf = nvm_directory / "mdpdf"
            fake_mdpdf.write_text("#!/bin/sh\nprintf 'pdf' > README.pdf\n")
            fake_mdpdf.chmod(0o755)

            nvm_script = nvm_directory / "nvm.sh"
            nvm_script.write_text(
                "nvm() {\n"
                f"    printf 'nvm %s\\n' \"$*\" >> {shlex.quote(str(node_log))}\n"
                f"    if [ \"$1\" = \"use\" ] && {str(not node_is_installed).lower()}; then\n"
                "        return 1\n"
                "    fi\n"
                "    npm() {\n"
                f"        printf 'npm %s\\n' \"$*\" >> {shlex.quote(str(node_log))}\n"
                f"        cp {shlex.quote(str(fake_mdpdf))} {shlex.quote(str(temporary_path / 'bin' / 'mdpdf'))}\n"
                "    }\n"
                "}\n"
            )

            result = run_build_until_docker_probe(temporary_path)

            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("README.pdf generated successfully", result.stdout)
            self.assertIn("Docker daemon is not reachable", result.stdout)
            expected_commands = ["nvm use --silent v22.3.0"]
            if not node_is_installed:
                expected_commands.append("nvm install v22.3.0")
            expected_commands.append("npm install -g mdpdf")
            self.assertEqual(node_log.read_text().splitlines(), expected_commands)

    def test_pdf_generation_retries_transient_failures(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recipe_directory = temporary_path / "recipe"
            recipe_directory.mkdir()
            (recipe_directory / "README.md").write_text("# Test recipe\n")
            (recipe_directory / "OpenReconLabel.json").write_text("{}\n")
            (recipe_directory / "params.sh").write_text(
                "export toolName=test\n"
                "export version=1.0.0\n"
                "export baseDockerImage=example/test_1.0.0\n"
            )

            fake_bin = temporary_path / "bin"
            fake_bin.mkdir()
            attempt_log = temporary_path / "mdpdf-attempts.log"
            argument_log = temporary_path / "mdpdf-arguments.log"

            fake_python = fake_bin / "python3"
            fake_python.write_text("#!/bin/sh\nexit 0\n")
            fake_python.chmod(0o755)

            fake_7z = fake_bin / "7z"
            fake_7z.write_text("#!/bin/sh\nexit 0\n")
            fake_7z.chmod(0o755)

            fake_docker = fake_bin / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 1\n")
            fake_docker.chmod(0o755)

            fake_mdpdf = fake_bin / "mdpdf"
            fake_mdpdf.write_text(
                "#!/bin/sh\n"
                f"printf 'attempt\\n' >> {shlex.quote(str(attempt_log))}\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(argument_log))}\n"
                f"attempts=$(wc -l < {shlex.quote(str(attempt_log))})\n"
                "if [ \"$attempts\" -lt 3 ]; then\n"
                "    exit 1\n"
                "fi\n"
                "printf 'pdf' > README.pdf\n"
            )
            fake_mdpdf.chmod(0o755)

            environment = os.environ.copy()
            environment["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            environment["VIRTUAL_ENV"] = str(temporary_path / ".venv")
            environment["CI"] = "1"
            environment["MDPDF_RETRY_DELAY_SECONDS"] = "0"

            result = subprocess.run(
                ["/bin/bash", str(BUILD_SCRIPT)],
                cwd=recipe_directory,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(attempt_log.read_text().splitlines(), ["attempt"] * 3)
            self.assertEqual(
                argument_log.read_text().splitlines(),
                ["README.md --timeout=60000"] * 3,
            )
            self.assertIn("attempt 1/3", result.stdout)
            self.assertIn("attempt 3/3", result.stdout)
            self.assertIn("README.pdf generated successfully", result.stdout)
            self.assertIn("Docker daemon is not reachable", result.stdout)

    def test_build_workflow_activates_a_virtual_environment(self):
        workflow = BUILD_WORKFLOW.read_text()

        create_index = workflow.index("python3 -m venv .venv")
        activate_index = workflow.index("source .venv/bin/activate")
        build_index = workflow.index("/bin/bash ../build.sh")
        self.assertLess(create_index, activate_index)
        self.assertLess(activate_index, build_index)


if __name__ == "__main__":
    unittest.main()
