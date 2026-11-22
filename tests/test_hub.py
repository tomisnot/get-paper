from __future__ import annotations

from paperpilot.mecha_adapter.hub import should_open_browser


def test_auto_opens_only_when_launched_by_framework():
    # 手动在终端跑：人就在终端里，不该凭空多一个标签页
    assert should_open_browser("auto", {}) is False
    # 被框架拉起：框架一定注入这两个变量之一
    assert should_open_browser("auto", {"MECHA_SOFTWARE_ROOT": "D:\\x"}) is True
    assert should_open_browser("auto", {"MECHA_INITIAL_MODE": "open"}) is True
