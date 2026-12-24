"""ai-center.yaml 的变量声明要符合 AI 中台的环境变量合同，否则发版时 tag readiness 报
TAG_CONFIGURATION_INVALID（v0.2.13 首次 readiness 即因敏感变量带 default 被拒）。

规则取自中台 application/source_validation.py 的 validate_environment_declarations；
这里只放不依赖中台保留名单的确定性规则，在本仓库提前发现，不等到发版。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

MANIFEST = Path(__file__).resolve().parents[2] / "ai-center.yaml"
ALLOWED_KEYS = {"name", "description", "required", "default", "sensitive"}

pytestmark = pytest.mark.skipif(
    not MANIFEST.exists(), reason="ai-center.yaml 是公司 AI 中台部署清单，不随社区版出仓"
)


def _environment():
    return yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))["environment"]


def test_environment_declarations_follow_the_platform_contract():
    problems = []
    seen = set()
    for item in _environment():
        name = item.get("name")
        if set(item) - ALLOWED_KEYS:
            problems.append(f"{name}: 不支持的键 {sorted(set(item) - ALLOWED_KEYS)}")
        if name in seen:
            problems.append(f"{name}: 重复声明")
        seen.add(name)
        required = item.get("required", True)
        sensitive = item.get("sensitive", False)
        default = item.get("default")
        description = item.get("description")
        if not isinstance(required, bool) or not isinstance(sensitive, bool):
            problems.append(f"{name}: required / sensitive 必须是布尔值")
        if sensitive and default is not None:
            problems.append(f"{name}: 敏感变量不能声明 default")
        if default is not None and (
            not isinstance(default, str) or "\n" in default or "\r" in default or len(default) > 500
        ):
            problems.append(f"{name}: default 必须是不含换行、不超过 500 字的字符串")
        if required is True and default == "":
            problems.append(f"{name}: 必填变量的 default 不能是空串")
        if description is not None and (
            not isinstance(description, str) or not description.strip() or len(description) > 200
        ):
            problems.append(f"{name}: description 必须是 1–200 字的非空字符串")
    assert not problems, "\n".join(problems)


def _pins(name):
    """清单里的依赖行，展开 -r 引用。"""
    lines = []
    for line in (MANIFEST.parent / name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("-r "):
            lines += _pins(line[3:].strip())
        elif line and not line.startswith("#"):
            lines.append(line)
    return lines


def test_platform_dependency_file_is_self_contained_and_matches_the_enterprise_list():
    """中台只复制根目录 requirements.txt 去装依赖：缺了它镜像里什么都没有，写 -r 会找不到文件（v0.2.17 首次发布即因缺文件失败）。"""
    text = (MANIFEST.parent / "requirements.txt").read_text(encoding="utf-8")
    assert not [line for line in text.splitlines() if line.strip().startswith("-r")]
    assert sorted(_pins("requirements.txt")) == sorted(_pins("requirements.enterprise.txt"))
