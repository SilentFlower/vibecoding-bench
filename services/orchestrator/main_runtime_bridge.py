"""为从 ``main.py`` 拆出的顶层子模块提供动态主模块引用，确保运行期状态与测试 patch 穿透。"""
from __future__ import annotations

import sys
from types import ModuleType

_MAIN_MODULE: ModuleType | None = None


def register_main_module(module: ModuleType) -> None:
    """登记当前加载的 ``main`` 模块实例（兼容顶层 ``main`` 与包路径导入）。

    :param module: 当前 ``main.py`` 模块对象。
    :return: None。
    """
    global _MAIN_MODULE
    _MAIN_MODULE = module


def main_module() -> ModuleType:
    """返回当前 ``main`` 模块对象，使拆出模块实时读取可变全局依赖与测试 monkeypatch。

    :return: 已登记的 ``main`` 模块实例。
    """
    if _MAIN_MODULE is not None:
        return _MAIN_MODULE
    module = sys.modules.get('main')
    if module is None:
        raise RuntimeError('orchestrator main 模块尚未初始化')
    return module
