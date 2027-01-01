"""逐个运行 V5 页面脚本测试，失败时保留 Node 的完整诊断。"""

import subprocess
from pathlib import Path

import pytest

from tests.test_chat_images import NODE


@pytest.mark.skipif(NODE is None, reason="需要 node 才能运行 V5 页面测试")
@pytest.mark.parametrize("script", sorted(Path(__file__).parent.glob("test_v5_*.js")), ids=lambda script: script.name)
def test_v5_js(script):
    result = subprocess.run([NODE, "--test", str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    assert result.returncode == 0, result.stdout.decode("utf-8", "replace")
