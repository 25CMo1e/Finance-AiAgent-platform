"""Windows 一键启动：建虚拟环境、装依赖、检查配置并启动网页版。

bootstrap-windows.ps1 负责在缺少 Python / Node.js 时自动下载；这里负责
创建虚拟环境、修复依赖、检查配置并启动网页。模块本身只依赖标准库。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence


PROJECT_ROOT = Path(__file__).resolve().parent.parent
MIN_PYTHON = (3, 10)
REQUIRED_ENV_KEYS = (
    "DEEPSEEK_API_KEY",
    "KB_EMBEDDING_API_KEY",
    "COMPS_OCR_TOKEN",
)
EXTRA_REQUIREMENTS = (
    "numpy",
    "pypdf",
    "pdfminer.six",
    "pymupdf>=1.24",
)
DEPENDENCY_STAMP = ".ai_platform_deps.sha256"
DEPENDENCY_IMPORTS = (
    "langchain",
    "langchain_openai",
    "langgraph",
    "numpy",
    "pypdf",
    "pdfminer",
    "fitz",
)
DEFAULT_PORT = "8765"
GATEWAY_TIMEOUT = 8.0


@dataclass(frozen=True)
class GatewayProbe:
    ok: bool
    models: tuple[str, ...] = ()
    error: str = ""


def parse_env_text(text: str) -> dict[str, str]:
    """解析项目使用的简单 ``KEY=VALUE`` 格式，不依赖 python-dotenv。"""

    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    return parse_env_text(path.read_text(encoding="utf-8-sig"))


def _is_placeholder(value: str) -> bool:
    text = value.strip()
    if not text:
        return True
    if text.startswith("<") and text.endswith(">"):
        return True
    return text.lower() in {
        "changeme",
        "change-me",
        "your-api-key",
        "your_api_key",
    }


def missing_required_settings(values: Mapping[str, str]) -> list[str]:
    return [
        key for key in REQUIRED_ENV_KEYS
        if _is_placeholder(str(values.get(key) or ""))
    ]


def requirements_fingerprint(
    requirements_path: Path,
    python_version: tuple[int, int],
    extras: Sequence[str] = EXTRA_REQUIREMENTS,
) -> str:
    digest = hashlib.sha256()
    digest.update(f"{python_version[0]}.{python_version[1]}\n".encode("ascii"))
    digest.update(requirements_path.read_bytes())
    digest.update(b"\n--extras--\n")
    for item in extras:
        digest.update(item.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def venv_python_path(root: Path, platform_name: str | None = None) -> Path:
    platform_name = platform_name or os.name
    if platform_name == "nt":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def ensure_venv(
    root: Path,
    system_python: str,
    *,
    runner: Callable[..., object] = subprocess.run,
    platform_name: str | None = None,
) -> Path:
    python = venv_python_path(root, platform_name)
    if python.is_file():
        return python
    print("  · 首次运行：正在创建项目虚拟环境 .venv ...")
    runner(
        [system_python, "-m", "venv", str(root / ".venv")],
        cwd=str(root),
        check=True,
    )
    return python


def dependency_install_commands(python: Path, root: Path) -> list[list[str]]:
    return [
        [str(python), "-m", "pip", "install", "--upgrade", "pip"],
        [
            str(python),
            "-m",
            "pip",
            "install",
            "-r",
            str(root / "requirements.txt"),
            *EXTRA_REQUIREMENTS,
        ],
    ]


def _dependency_stamp_path(python: Path) -> Path:
    return python.parent.parent / DEPENDENCY_STAMP


def dependencies_are_current(python: Path, fingerprint: str) -> bool:
    stamp = _dependency_stamp_path(python)
    try:
        return stamp.read_text(encoding="ascii").strip() == fingerprint
    except OSError:
        return False


def dependencies_are_usable(
    python: Path,
    *,
    runner: Callable[..., object] = subprocess.run,
) -> bool:
    """确认依赖不仅留有指纹，而且当前解释器确实能导入。"""

    code = "import " + ", ".join(DEPENDENCY_IMPORTS)
    try:
        result = runner(
            [str(python), "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return getattr(result, "returncode", 1) == 0


def install_dependencies(
    python: Path,
    root: Path,
    fingerprint: str,
    *,
    runner: Callable[..., object] = subprocess.run,
) -> None:
    for command in dependency_install_commands(python, root):
        runner(command, cwd=str(root), check=True)
    _dependency_stamp_path(python).write_text(fingerprint + "\n", encoding="ascii")


def ensure_env_file(root: Path) -> tuple[Path, bool]:
    env_path = root / ".env"
    if env_path.exists():
        return env_path, False
    example = root / ".env.example"
    if not example.is_file():
        raise FileNotFoundError("项目缺少 .env.example，无法生成 .env")
    shutil.copyfile(example, env_path)
    return env_path, True


def build_gui_command(
    python: Path,
    root: Path,
    *,
    port: int | str | None = None,
) -> list[str]:
    command = [str(python), str(root / "gui.py"), "--lan"]
    if port is not None:
        command.extend(["--port", str(port)])
    return command


def probe_gateway(
    base_url: str,
    api_key: str,
    *,
    timeout: float = GATEWAY_TIMEOUT,
    opener=None,
) -> GatewayProbe:
    url = base_url.rstrip("/") + "/models"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    try:
        if opener is None:
            response = urllib.request.urlopen(request, timeout=timeout)
        else:
            response = opener.open(request, timeout=timeout)
        with response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return GatewayProbe(False, error=f"HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return GatewayProbe(False, error=f"{type(exc).__name__}: {exc}")
    models = tuple(
        str(item.get("id"))
        for item in payload.get("data", [])
        if isinstance(item, dict) and item.get("id")
    )
    return GatewayProbe(True, models=models)


def _check_optional_capabilities(root: Path, env_values: Mapping[str, str]) -> None:
    node = shutil.which("node")
    if node:
        try:
            version = subprocess.run(
                [node, "--version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            version = ""
        print(f"  · Node.js：{version or '已安装'}")
    else:
        print("  · 提示：未找到 Node.js；金融取数 MCP 不可用，其他功能仍可使用。")

    configured = str(env_values.get("IFIND_MCP_SKILL_DIR") or "").strip()
    skill_dir = (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".codex" / "skills" / "ifind-finance-data"
    )
    try:
        from .ifind_installer import ensure_installed

        install = ensure_installed(target=skill_dir)
        if install.created:
            print(f"  · iFinD Skill：已自动安装到 {install.skill_dir}")
        elif install.changed:
            print(f"  · iFinD Skill：已修复/补全 {install.skill_dir}")
        else:
            print(f"  · iFinD Skill：已就绪 {install.skill_dir}")
        print("     首次使用请启动网页，在右上角「iFinD 设置」填写自己的 API Key。")
    except Exception as exc:  # noqa: BLE001 - 仅影响同花顺取数，不阻止其他功能
        print(f"  · ⚠ iFinD Skill 自动安装失败：{type(exc).__name__}: {exc}")

    print(f"  · 项目目录：{root}")


def _open_env_editor(env_path: Path) -> None:
    if os.name == "nt":
        subprocess.call(["notepad.exe", str(env_path)])
    else:
        print(f"  请编辑：{env_path}")


def _print_gateway_status(env_values: Mapping[str, str]) -> None:
    base_url = str(
        env_values.get("DEEPSEEK_BASE_URL") or "http://10.128.67.9:30031/v1"
    ).strip()
    api_key = str(env_values.get("DEEPSEEK_API_KEY") or "").strip()
    print(f"  · 检查内网模型网关：{base_url}")
    result = probe_gateway(base_url, api_key)
    if not result.ok:
        print(f"  · ⚠ 网关暂时不可达（{result.error}）；仍会启动页面，稍后可重试。")
        return

    print(f"  · 网关可达，发现 {len(result.models)} 个模型。")
    expected = (
        str(env_values.get("DEEPSEEK_MODEL") or "Qwen36-35B-A3B-QxJr"),
        str(env_values.get("KB_EMBEDDING_MODEL") or "Qwen3-Embedding-8B-o9w2"),
        str(env_values.get("COMPS_OCR_MODEL") or "PaddleOCR-VL-15-wZUI"),
    )
    missing = [model for model in expected if model not in result.models]
    if missing:
        print("  · ⚠ 网关未列出配置的模型：" + ", ".join(missing))
    else:
        print("  · LLM / Embedding / OCR 三个模型均已列出。")


def main(argv: Sequence[str] | None = None) -> int:
    del argv  # 启动参数保持与旧批处理一致，只读取 COMPS_GUI_PORT。
    root = PROJECT_ROOT
    os.chdir(root)

    if sys.version_info < MIN_PYTHON:
        print(
            f"[ERROR] 需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+，"
            f"当前是 {sys.version.split()[0]}。"
        )
        print("        请安装 Python 3.12，并在安装时勾选 Add python.exe to PATH。")
        return 2

    print("AI 平台 Demo - Windows 首次启动向导")
    print(f"  · Python：{sys.version.split()[0]} ({sys.executable})")
    try:
        venv_python = ensure_venv(root, sys.executable)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"[ERROR] 创建 .venv 失败：{exc}")
        print("        请确认 Python 安装完整，并检查当前目录是否可写。")
        return 3
    if not venv_python.is_file():
        print(f"[ERROR] 虚拟环境创建后仍找不到：{venv_python}")
        return 3

    fingerprint = requirements_fingerprint(
        root / "requirements.txt",
        (sys.version_info.major, sys.version_info.minor),
    )
    dependencies_current = dependencies_are_current(venv_python, fingerprint)
    dependencies_usable = (
        dependencies_current and dependencies_are_usable(venv_python)
    )
    if dependencies_current and not dependencies_usable:
        print("  · Python 依赖文件存在但导入失败：正在自动修复...")
    if dependencies_usable:
        print("  · Python 依赖：已安装且可正常导入。")
    else:
        print("  · 首次运行、依赖有更新或包缺失：正在安装 Python 依赖（可能需要几分钟）...")
        try:
            install_dependencies(venv_python, root, fingerprint)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"[ERROR] 依赖安装失败：{exc}")
            print("        可先配置公司 pip 镜像，或在能联网的机器下载 wheel 后离线安装。")
            return 4

    env_path, created = ensure_env_file(root)
    if created:
        print(f"  · 已从 .env.example 创建 {env_path.name}。")
    env_values = load_env_file(env_path)
    missing = missing_required_settings(env_values)
    if missing:
        print("  · 首次使用需要填写服务器1 API Key：" + ", ".join(missing))
        print("  · 正在打开 .env；把 <服务器1 APIKey> 替换成真实 Key 后保存并关闭记事本。")
        _open_env_editor(env_path)
        env_values = load_env_file(env_path)
        missing = missing_required_settings(env_values)
    if missing:
        print("[ERROR] .env 仍缺少有效配置：" + ", ".join(missing))
        print("        请填写服务器1 的同一个 Key 后重新双击 start-web-windows.bat。")
        return 5

    _print_gateway_status(env_values)
    _check_optional_capabilities(root, env_values)

    port = os.environ.get("COMPS_GUI_PORT", DEFAULT_PORT).strip() or DEFAULT_PORT
    try:
        int(port)
    except ValueError:
        print(f"[ERROR] COMPS_GUI_PORT 不是有效端口：{port}")
        return 6

    command = build_gui_command(venv_python, root, port=port)
    print()
    print("启动局域网网页版；保持此窗口打开，关闭窗口即停止服务。")
    try:
        return subprocess.call(command, cwd=str(root))
    except OSError as exc:
        print(f"[ERROR] 启动失败：{exc}")
        return 7


if __name__ == "__main__":
    raise SystemExit(main())
