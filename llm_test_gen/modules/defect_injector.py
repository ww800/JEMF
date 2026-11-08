"""
规则化受控缺陷注入器（步骤 48，阶段五）
=====================================
面向"受控缺陷集"的规则化注入，覆盖四类典型边界场景：

1. 空输入（null_input）：删除/弱化空值与边界判断分支
   —— 定位 `if x is None: ...`、`if not x: ...` 等守卫分支并整支删除；
2. 极值（extreme_value）：比较边界数值偏移
   —— 把 `x < n` 改为 `x < n - 1`、`x <= 10` 改为 `x <= 9` 这类"边界偏移"；
3. 异常路径（exception_path）：删除 raise 语句（或把异常类型泛化为 Exception）；
4. 浮点精度（float_precision）：删除 round() 包装 / 把 math.isclose 容差比较退化为 ==。

与变异引擎（modules/mutator.py）不同源的说明：
- mutator 的 ROR 是"比较运算符环替换"（< → <=、> → >=），CRP 是常量值替换，
  本注入器极值场景使用**数值偏移**（在比较右端 ±1），不改变运算符本身；
- mutator 的 SDL 只删除"值为函数调用的表达式语句"，
  本注入器删除的是**守卫 if 分支整体**与 **raise 语句**，目标节点类型不同；
- round()/isclose 的"去包装/容差退化"在 mutator 中不存在对应算子。
两套变换族互不相交，避免"受控缺陷与变异体同源"造成的指标循环论证。

实现要点：
- 纯 AST（标准库 ast + astunparse）实现，与 mutator 同风格；
- 注入后必须重新 ast.parse 校验，不通过则丢弃该候选；
- 每处缺陷记录 defect_id / defect_type / scenario / 原始片段 / 注入后片段 / unified diff；
- 注入开关与目标场景由参数传入，不做无脑全注入。
"""

from __future__ import annotations

import ast
import copy
import difflib
import random
from typing import List, Optional, Sequence

import astunparse
from pydantic import BaseModel, Field

from config.experiment import (
    ALL_SCENARIOS,
    SCENARIO_EXCEPTION_PATH,
    SCENARIO_EXTREME_VALUE,
    SCENARIO_FLOAT_PRECISION,
    SCENARIO_NULL_INPUT,
)
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 注入记录
# ============================================================
class DefectRecord(BaseModel):
    """一处注入缺陷的完整记录（缺陷版本源码单独落盘，不进入本模型）"""

    defect_id: str = Field(description="缺陷唯一标识")
    scenario: str = Field(description="缺陷场景：null_input / extreme_value / exception_path / float_precision")
    defect_type: str = Field(description="注入手法：guard_branch_removal / boundary_shift / raise_deletion / ...")
    lineno: int = Field(default=0, description="注入点在被测方法源码中的行号（1-based）")
    original_snippet: str = Field(default="", description="注入前代码片段")
    injected_snippet: str = Field(default="", description="注入后代码片段")
    diff: str = Field(default="", description="原始版本 → 缺陷版本的 unified diff")
    validated: bool = Field(default=False, description="注入结果是否通过 ast.parse 校验")


class InjectionResult(BaseModel):
    """注入产物：记录 + 缺陷版本源码（成对保存时使用）"""

    record: DefectRecord
    defective_source: str = Field(description="注入后的完整被测方法源码")


# ============================================================
# 2. 候选点采集（每类场景一个 visitor）
# ============================================================
class _Candidate:
    """一个可注入的 AST 节点（用行号+列偏移唯一定位，供二次变换精确替换）"""

    __slots__ = ("node", "lineno", "col", "variant")

    def __init__(self, node: ast.AST, variant: str) -> None:
        self.node = node
        self.lineno = getattr(node, "lineno", 0)
        self.col = getattr(node, "col_offset", 0)
        self.variant = variant


def _is_none_guard_test(test: ast.AST) -> bool:
    """判断 if 条件是否为"空值/边界守卫"：is None / == None / not x / not len(x)"""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return True
    if isinstance(test, ast.Compare):
        sides = [test.left, *test.comparators]
        for side in sides:
            if isinstance(side, ast.Constant) and side.value is None:
                return True
        # len(x) == 0 形式的空集合守卫
        if isinstance(test.left, ast.Call) and isinstance(test.left.func, ast.Name):
            if test.left.func.id == "len" and any(
                isinstance(c, ast.Constant) and c.value == 0 for c in test.comparators
            ):
                return True
    return False


class _NullInputVisitor(ast.NodeVisitor):
    """采集空输入守卫分支（整支删除）"""

    def __init__(self) -> None:
        self.candidates: List[_Candidate] = []

    def visit_If(self, node: ast.If) -> None:
        if _is_none_guard_test(node.test):
            self.candidates.append(_Candidate(node, "guard_branch_removal"))
        self.generic_visit(node)


class _ExtremeValueVisitor(ast.NodeVisitor):
    """采集可做数值偏移的比较表达式（Lt/LtE/Gt/GtE 且右端含数值常量或变量）"""

    def __init__(self) -> None:
        self.candidates: List[_Candidate] = []

    def visit_Compare(self, node: ast.Compare) -> None:
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            right = node.comparators[0]
            # 右端是数值常量、名字/属性或调用（如 len(x)）才做边界偏移
            if isinstance(right, ast.Constant) and isinstance(right.value, (int, float)) \
                    and not isinstance(right.value, bool):
                self.candidates.append(_Candidate(node, "boundary_shift"))
            elif isinstance(right, (ast.Name, ast.Attribute, ast.Call)):
                self.candidates.append(_Candidate(node, "boundary_shift"))
        self.generic_visit(node)


class _ExceptionPathVisitor(ast.NodeVisitor):
    """采集 raise 语句（优先删除 raise；同节点也允许异常类型泛化）"""

    def __init__(self) -> None:
        self.candidates: List[_Candidate] = []

    def visit_Raise(self, node: ast.Raise) -> None:
        if node.exc is not None:
            self.candidates.append(_Candidate(node, "raise_deletion"))
        self.generic_visit(node)


class _FloatPrecisionVisitor(ast.NodeVisitor):
    """采集 round() 调用与 math.isclose 容差比较"""

    def __init__(self) -> None:
        self.candidates: List[_Candidate] = []

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name) and func.id == "round" and node.args:
            self.candidates.append(_Candidate(node, "rounding_removal"))
        elif isinstance(func, ast.Attribute) and func.attr == "isclose" and len(node.args) >= 2:
            self.candidates.append(_Candidate(node, "tolerance_removal"))
        self.generic_visit(node)


_VISITORS = {
    SCENARIO_NULL_INPUT: _NullInputVisitor,
    SCENARIO_EXTREME_VALUE: _ExtremeValueVisitor,
    SCENARIO_EXCEPTION_PATH: _ExceptionPathVisitor,
    SCENARIO_FLOAT_PRECISION: _FloatPrecisionVisitor,
}


# ============================================================
# 3. 注入变换（按候选点精确替换）
# ============================================================
class _InjectionTransformer(ast.NodeTransformer):
    """把目标候选节点替换为缺陷形态（数值偏移 / 分支删除 / raise 删除 / 去 round）"""

    def __init__(self, target: _Candidate) -> None:
        self._target = target
        self.applied = False
        self.original_snippet = ""
        self.injected_snippet = ""

    def _match(self, node: ast.AST) -> bool:
        return (
            not self.applied
            and type(node) is type(self._target.node)
            and getattr(node, "lineno", 0) == self._target.lineno
            and getattr(node, "col_offset", 0) == self._target.col
        )

    def _render(self, node: ast.AST) -> str:
        return astunparse.unparse(node).strip()

    def visit_If(self, node: ast.If) -> Optional[ast.AST]:
        if self._match(node) and self._target.variant == "guard_branch_removal":
            self.original_snippet = self._render(node)
            self.injected_snippet = "# [defect] guard removed"
            self.applied = True
            return None  # 整支删除
        self.generic_visit(node)
        return node

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        if self._match(node) and self._target.variant == "raise_deletion":
            self.original_snippet = self._render(node)
            self.injected_snippet = "pass  # [defect] raise removed"
            self.applied = True
            return ast.copy_location(ast.Pass(), node)
        self.generic_visit(node)
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if self._match(node) and self._target.variant == "boundary_shift":
            mutant = copy.deepcopy(node)
            right = mutant.comparators[0]
            if isinstance(right, ast.Constant) and isinstance(right.value, int):
                right.value = right.value - 1  # 整数常量边界直接 -1（如 <= 10 → <= 9）
            elif isinstance(right, ast.Constant) and isinstance(right.value, float):
                right.value = right.value / 2  # 浮点边界减半（如 <= 1.5 → <= 0.75）
            else:
                # 变量边界偏移：x < n → x < (n - 1)
                mutant.comparators[0] = ast.BinOp(
                    left=right, op=ast.Sub(), right=ast.Constant(value=1)
                )
            self.original_snippet = self._render(node)
            self.injected_snippet = self._render(mutant)
            self.applied = True
            return ast.copy_location(mutant, node)
        self.generic_visit(node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if self._match(node):
            if self._target.variant == "rounding_removal":
                mutant = copy.deepcopy(node.args[0])  # round(x, 2) → x
                self.original_snippet = self._render(node)
                self.injected_snippet = self._render(mutant)
                self.applied = True
                return ast.copy_location(mutant, node)
            if self._target.variant == "tolerance_removal":
                mutant = ast.Compare(
                    left=copy.deepcopy(node.args[0]),
                    ops=[ast.Eq()],
                    comparators=[copy.deepcopy(node.args[1])],
                )  # isclose(a, b, ...) → a == b
                self.original_snippet = self._render(node)
                self.injected_snippet = self._render(mutant)
                self.applied = True
                return ast.copy_location(mutant, node)
        self.generic_visit(node)
        return node


# ============================================================
# 4. 缺陷注入器
# ============================================================
class DefectInjector:
    """
    规则化受控缺陷注入器（步骤 48）。

    使用示例：

    ```python
    from modules.defect_injector import DefectInjector

    injector = DefectInjector(scenarios=["null_input", "exception_path"])
    result = injector.inject(source_code, scenario="exception_path", seed=42)
    if result is not None:
        print(result.record.diff)
        defective = result.defective_source
    ```

    注意：注入开关与目标场景由参数传入，不做无脑全注入；
    注入失败的场景返回 None（由调用方决定是否换场景或跳过样本）。
    """

    def __init__(
        self,
        scenarios: Optional[Sequence[str]] = None,
        seed: int = 42,
    ) -> None:
        """
        参数:
            scenarios: 启用的缺陷场景白名单；None 表示全部四类
            seed: 候选点选择随机种子（保证可复现）
        """
        selected = list(scenarios) if scenarios else list(ALL_SCENARIOS)
        unknown = [name for name in selected if name not in _VISITORS]
        if unknown:
            raise ValueError(f"未知缺陷场景: {unknown}（可选: {list(_VISITORS)}）")
        self.scenarios: List[str] = selected
        self.seed = int(seed)

    # --------------------------------------------------------
    # 候选点查询
    # --------------------------------------------------------
    def find_candidates(self, source_code: str, scenario: str) -> int:
        """返回指定场景在源码中的可注入候选点数量（语法错误或无开关场景返回 0）"""
        if scenario not in self.scenarios:
            return 0
        try:
            tree = ast.parse(source_code.strip())
        except SyntaxError:
            return 0
        visitor = _VISITORS[scenario]()
        visitor.visit(tree)
        return len(visitor.candidates)

    def supported_scenarios(self, source_code: str) -> List[str]:
        """返回在该源码上存在候选点的场景列表（按 ALL_SCENARIOS 顺序）"""
        return [name for name in self.scenarios if self.find_candidates(source_code, name) > 0]

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def inject(
        self,
        source_code: str,
        scenario: str,
        seed: Optional[int] = None,
        defect_id: str = "",
    ) -> Optional[InjectionResult]:
        """
        对单个方法源码注入 1 个指定场景的缺陷。

        参数:
            source_code: 被测方法源码
            scenario: 目标缺陷场景（必须在初始化白名单内）
            seed: 候选点选择种子；None 时使用初始化种子
            defect_id: 缺陷标识（由调用方按样本编号生成）

        返回:
            InjectionResult；无候选点或注入后校验失败时返回 None
        """
        if scenario not in self.scenarios:
            logger.warning("场景 %s 未启用，跳过注入", scenario)
            return None
        try:
            tree = ast.parse(source_code.strip())
        except SyntaxError as exc:
            logger.warning("源码语法错误，无法注入: %s", exc)
            return None

        visitor = _VISITORS[scenario]()
        visitor.visit(tree)
        if not visitor.candidates:
            return None

        # 固定种子在候选点中等概率选取，保证可复现
        rng = random.Random(self.seed if seed is None else seed)
        target = rng.choice(visitor.candidates)

        transformer = _InjectionTransformer(target)
        new_tree = transformer.visit(copy.deepcopy(tree))
        if not transformer.applied:
            return None
        ast.fix_missing_locations(new_tree)
        defective = astunparse.unparse(new_tree).strip()

        # 注入后必须重新 ast.parse 校验，且源码确实发生变化
        try:
            ast.parse(defective)
        except SyntaxError:
            logger.warning("注入后语法校验失败（scenario=%s），丢弃", scenario)
            return None
        if defective == source_code.strip():
            return None

        diff = "\n".join(
            difflib.unified_diff(
                source_code.strip().splitlines(),
                defective.splitlines(),
                fromfile="original",
                tofile="defective",
                lineterm="",
            )
        )
        record = DefectRecord(
            defect_id=defect_id or f"D_{scenario}_{target.lineno}",
            scenario=scenario,
            defect_type=target.variant,
            lineno=target.lineno,
            original_snippet=transformer.original_snippet,
            injected_snippet=transformer.injected_snippet,
            diff=diff,
            validated=True,
        )
        return InjectionResult(record=record, defective_source=defective)


__all__ = [
    "DefectRecord",
    "InjectionResult",
    "DefectInjector",
]
