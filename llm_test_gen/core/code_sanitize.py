"""
代码净化工具（零依赖）
=====================================
供 TestRunner（执行验证）、CoverageAnalyzer（覆盖率插桩）、MutationTester
（变异测试）三处共用，保证"剥离幻觉 import"口径完全一致。

只依赖标准库 ast，不得引入 modules 包内任何组件：
core 层被 modules 层依赖，反向导入会形成循环依赖，并让``import core``
连带加载 LLM 客户端等重组件。
"""

import ast
import re


def strip_real_module_target_imports(
    test_code: str, defined: set[str], target_name: str
) -> str:
    """
    剥离生成测试代码里"从真实项目模块 import 被测符号"的语句。

    LLM 生成代码常写 ``from sqlparse.grouping import group_over`` 这类 import。
    插桩时被测代码被改名成 target_cov_xxx 放进临时目录，真实子模块路径在临时
    环境里往往不存在（或 LLM 写错层级），pytest 收集阶段即 ImportError
    → collection_error，样本直接判 failed。

    被测符号统一由 target 副本提供（_prepare_test_code 会拼接 from target import ...），
    因此这里把这些 import 从原代码里移除，避免收集失败。
    只删除 import 了 defined（被测符号）的 ImportFrom，且跳过 target 副本自身。

    参数
    ----
    test_code   : 待处理的测试代码
    defined     : 被测模块顶层定义的符号名集合（这些名字由 target 副本提供）
    target_name : target 副本模块名；其自身的 import 不剥离（空串表示不跳过）
    """
    if not defined:
        return test_code
    try:
        tree = ast.parse(test_code)
    except SyntaxError:
        return test_code
    lines = test_code.split("\n")
    # 建立父子关系：判断被剥离的 import 是否位于复合语句体内
    # （try/if/with/for/while/函数体内剥离后可能留下空块 → IndentationError）
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    replacements: dict[int, str] = {}  # 行号(0基) -> 替换文本
    drop: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        root = (node.module or "").split(".")[0]
        if target_name and root == target_name:
            continue
        for alias in node.names:
            if alias.name in defined:
                end = getattr(node, "end_lineno", None) or node.lineno
                span = list(range(node.lineno - 1, end))
                parent = parents.get(node)
                if isinstance(parent, ast.Module):
                    drop.update(span)
                else:
                    # 复合语句体内：保留语句占位，避免块体变空导致语法错误
                    indent = lines[span[0]][: len(lines[span[0]]) - len(lines[span[0]].lstrip())]
                    replacements[span[0]] = f"{indent}pass  # 已剥离对被测符号的 import"
                    drop.update(span[1:])
                break
    if not drop and not replacements:
        return test_code
    out: list[str] = []
    for i, line in enumerate(lines):
        if i in replacements:
            out.append(replacements[i])
        elif i not in drop:
            out.append(line)
    return "\n".join(out)


_FUTURE_IMPORT_RE = re.compile(r"^\s*from\s+__future__\s+import\s+.+$")


def split_future_imports(code: str) -> tuple[list[str], str]:
    """
    拆出 ``from __future__ import ...`` 语句并从正文中移除。

    组装测试文件时会在正文前注入 ``from target import *`` 等 import，
    生成用例若自带 future import，注入后就跑到第 2 行之后 →
    ``SyntaxError: from __future__ imports must occur at the beginning of the file``
    → pytest 收集失败，ER/SC/MS 全 0（实测 B1/B2 的无反馈通道命中）。
    调用方拿到 futures 后需拼在整个文件最前面。

    返回 (future 语句行列表, 移除后的正文)。
    """
    lines = code.split("\n")
    futures = [ln for ln in lines if _FUTURE_IMPORT_RE.match(ln)]
    if not futures:
        return [], code
    rest = [ln for ln in lines if not _FUTURE_IMPORT_RE.match(ln)]
    return futures, "\n".join(rest)


def import_roots(code: str) -> set[str]:
    """返回代码顶层 import 的模块根名（如 more_itertools）"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    roots: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def plain_import_aliases(code: str) -> dict[str, str]:
    """
    收集模块级 import 的「绑定名 → 模块名」映射。

    ``import pyparsing`` 与 ``import pyparsing as pp`` 都要认：
    只认带 asname 的写法，会让 ``pyparsing.indentedBlock(...)`` 这类调用
    指向真实模块而不是插桩副本，覆盖率被系统性低估。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound and bound != "pytest":
                    aliases[bound] = alias.name
    return aliases
