"""Windows 一键启动器的纯逻辑测试。

不启动真实 Windows，也不访问内网网关；只验证首次安装、配置检查和启动命令
这些容易在批处理里写错的分支。
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import windows_launcher


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class _FakeOpener:
    def __init__(self, payload: dict):
        self.payload = payload
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return _FakeResponse(json.dumps(self.payload).encode("utf-8"))


class WindowsLauncherTests(unittest.TestCase):
    def test_parse_env_text_ignores_comments_and_unquotes_values(self):
        values = windows_launcher.parse_env_text(
            "# comment\nDEEPSEEK_API_KEY='server-one-key'\nEMPTY=\nBAD LINE\n"
        )

        self.assertEqual(values["DEEPSEEK_API_KEY"], "server-one-key")
        self.assertEqual(values["EMPTY"], "")
        self.assertNotIn("BAD LINE", values)

    def test_missing_required_settings_rejects_template_placeholders(self):
        missing = windows_launcher.missing_required_settings(
            {
                "DEEPSEEK_API_KEY": "<服务器1 APIKey>",
                "KB_EMBEDDING_API_KEY": "",
                "COMPS_OCR_TOKEN": "actual-token",
            }
        )

        self.assertEqual(
            missing,
            ["DEEPSEEK_API_KEY", "KB_EMBEDDING_API_KEY"],
        )

    def test_missing_required_settings_accepts_real_values(self):
        missing = windows_launcher.missing_required_settings(
            {
                "DEEPSEEK_API_KEY": "server-one-key",
                "KB_EMBEDDING_API_KEY": "server-one-key",
                "COMPS_OCR_TOKEN": "server-one-key",
            }
        )

        self.assertEqual(missing, [])

    def test_requirements_fingerprint_changes_with_dependency_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            requirements = Path(tmp) / "requirements.txt"
            requirements.write_text("langchain>=1.4\n", encoding="utf-8")
            first = windows_launcher.requirements_fingerprint(requirements, (3, 12), ("numpy",))
            second = windows_launcher.requirements_fingerprint(requirements, (3, 12), ("numpy",))
            requirements.write_text("langchain>=1.5\n", encoding="utf-8")
            changed = windows_launcher.requirements_fingerprint(requirements, (3, 12), ("numpy",))

        self.assertEqual(first, second)
        self.assertNotEqual(first, changed)

    def test_dependency_install_commands_include_gateway_runtime(self):
        commands = windows_launcher.dependency_install_commands(
            Path("C:/project/.venv/Scripts/python.exe"),
            Path("C:/project"),
        )

        self.assertEqual(len(commands), 2)
        self.assertIn("-m", commands[0])
        self.assertIn("pip", commands[0])
        self.assertTrue(any("pymupdf>=1.24" in item for item in commands[1]))
        self.assertTrue(any("numpy" == item for item in commands[1]))

    def test_ensure_venv_uses_windows_layout_and_project_python(self):
        runner = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python = windows_launcher.ensure_venv(
                root,
                "py",
                runner=runner,
                platform_name="nt",
            )

        self.assertEqual(python, root / ".venv" / "Scripts" / "python.exe")
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0][1:3], ["-m", "venv"])

    def test_probe_gateway_reads_model_ids_and_sends_bearer_token(self):
        opener = _FakeOpener({"data": [{"id": "llm"}, {"id": "embedding"}]})

        result = windows_launcher.probe_gateway(
            "http://10.128.67.9:30031/v1/",
            "server-one-key",
            opener=opener,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.models, ("llm", "embedding"))
        request, timeout = opener.requests[0]
        self.assertEqual(request.full_url, "http://10.128.67.9:30031/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer server-one-key")
        self.assertEqual(timeout, windows_launcher.GATEWAY_TIMEOUT)

    def test_build_gui_command_starts_lan_gui_with_venv_python(self):
        command = windows_launcher.build_gui_command(
            Path("C:/project/.venv/Scripts/python.exe"),
            Path("C:/project"),
            port=8765,
        )

        self.assertEqual(
            command,
            [
                str(Path("C:/project/.venv/Scripts/python.exe")),
                str(Path("C:/project/gui.py")),
                "--lan",
                "--port",
                "8765",
            ],
        )

    def test_dependencies_are_usable_checks_all_runtime_imports(self):
        runner = mock.Mock(return_value=mock.Mock(returncode=0))

        usable = windows_launcher.dependencies_are_usable(
            Path("C:/project/.venv/Scripts/python.exe"),
            runner=runner,
        )

        self.assertTrue(usable)
        command = runner.call_args.args[0]
        self.assertEqual(
            command[:2],
            [str(Path("C:/project/.venv/Scripts/python.exe")), "-c"],
        )
        for module in windows_launcher.DEPENDENCY_IMPORTS:
            self.assertIn(module, command[2])
        self.assertEqual(runner.call_args.kwargs["timeout"], 60)
        self.assertFalse(runner.call_args.kwargs["check"])

    def test_dependencies_are_usable_rejects_broken_environment(self):
        runner = mock.Mock(return_value=mock.Mock(returncode=1))

        usable = windows_launcher.dependencies_are_usable(
            Path("C:/project/.venv/Scripts/python.exe"),
            runner=runner,
        )

        self.assertFalse(usable)

    def test_windows_batch_calls_powershell_bootstrap(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "start-web-windows.bat").read_text(encoding="utf-8-sig")

        self.assertIn("bootstrap-windows.ps1", script)
        self.assertIn("-ExecutionPolicy Bypass", script)
        self.assertNotIn("where py", script.lower())

    def test_windows_bootstrap_downloads_and_verifies_runtimes(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "bootstrap-windows.ps1").read_text(encoding="utf-8-sig")

        self.assertIn("https://www.python.org/ftp/python", script)
        self.assertIn("Get-AuthenticodeSignature", script)
        self.assertIn("Python Software Foundation", script)
        self.assertIn("https://nodejs.org/dist/index.json", script)
        self.assertIn("SHASUMS256.txt", script)
        self.assertIn("Get-FileHash", script)
        self.assertIn("SHA256", script)
        self.assertIn("-m comps_agent.windows_launcher", script)

    def test_bootstrap_directory_is_ignored_by_git(self):
        root = Path(__file__).resolve().parents[1]
        ignored = (root / ".gitignore").read_text(encoding="utf-8-sig")

        self.assertIn(".bootstrap/", ignored)


if __name__ == "__main__":
    unittest.main()
