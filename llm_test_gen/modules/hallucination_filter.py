"""
幻觉过滤模块（模块 5：步骤 25～29）
=====================================
按论文 2.4 节口径实现"四元定义（H1～H4）+ 六级工程规则"的幻觉过滤：

四元定义与六级规则的固定映射（与表 1 一致）：
- H1 符号不存在      ← 规则1 标识符存在性幻觉（含参数数量不匹配）
- H1（扩展）         ← 规则4 非法依赖导入幻觉
- H1（扩展）         ← 规则6 虚构资源引用幻觉
- H2 断言恒真        ← 规则2 断言有效性幻觉
- H2（扩展）         ← 规则5 异常类型错配幻觉
- H3 重复测试        ← 规则3 用例冗余重复幻觉
- H4 被测方法不可达  ← 调用可达性检查（AST 调用匹配）

判定顺序（论文 2.4 节明确写出）：
    H1 → H4 → H3 → H2
动作语义：
- H1 / H4：硬剔除
- H3：合并保留首条，其余标记为重复剔除
- H2：不删除，打"待补强"标记并回流至变异反馈通道（可配置为 drop 供消融）

对外接口：
    HallucinationFilter(config).apply(target_context, test_code) -> FilterResult

设计约束：
- 纯函数式、无全局状态，可重复调用；
- 不引入 Z3 等重型求解器，仅用正则 + AST 模式匹配，避免误杀；
- 规则1 对 getattr 等动态访问采用保守策略：字面量可静态解析才判定，否则记为"未知"；
- 规则4 同时比对被测依赖、标准库与已安装依赖，避免误杀 pytest / math 等合法符号；
- 规则6 对 URL 默认判为虚构（放行 localhost 等本地服务），对路径实际校验是否存在。
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import importlib.util
import math
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from pydantic import BaseModel, Field

from config.config import FilterConfig, Settings, get_settings
from config.constants import HallucinationRule
from models.context import FunctionContext


# ============================================================
# 规则常量：与 HallucinationRule 枚举一一对应
# ============================================================
RULE1 = HallucinationRule.IDENTIFIER_EXISTENCE.value
RULE2 = HallucinationRule.ASSERTION_VALIDITY.value
RULE3 = HallucinationRule.CASE_REDUNDANCY.value
RULE4 = HallucinationRule.ILLEGAL_IMPORT.value
RULE5 = HallucinationRule.EXCEPTION_MISMATCH.value
RULE6 = HallucinationRule.FICTIONAL_RESOURCE.value

RULE_NAMES: dict[str, str] = {
    RULE1: "规则1 标识符存在性幻觉",
    RULE2: "规则2 断言有效性幻觉",
    RULE3: "规则3 用例冗余重复幻觉",
    RULE4: "规则4 非法依赖导入幻觉",
    RULE5: "规则5 异常类型错配幻觉",
    RULE6: "规则6 虚构资源引用幻觉",
}

# 四元归属：H1 家族含 rule1/rule4/rule6，H2 家族含 rule2/rule5
RULE_FAMILY: dict[str, str] = {
    RULE1: "H1",
    RULE4: "H1（扩展）",
    RULE6: "H1（扩展）",
    RULE2: "H2",
    RULE5: "H2（扩展）",
    RULE3: "H3",
}

ALL_RULES: tuple[str, ...] = (RULE1, RULE2, RULE3, RULE4, RULE5, RULE6)

# pytest 常见内建 fixture / 注入名（避免把合法测试夹具误判为未知符号）
PYTEST_INJECTED_NAMES: frozenset[str] = frozenset({
    "pytest", "self", "cls", "request",
    "tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory",
    "monkeypatch", "capsys", "capfd", "capfdbinary", "capsysbinary",
    "caplog", "recwarn", "cache", "doctest_namespace",
    "mocker", "benchmark", "anyio_backend", "event_loop",
})

# 规则6：路径/URL 正则（只在字符串字面量内匹配）
_URL_RE = re.compile(r"(?:https?|ftp)://[^\s'\"<>]+", re.IGNORECASE)
_LOCAL_URL_RE = re.compile(r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"<>]*")
_POSIX_ABS_RE = re.compile(r"(?<![\w:/\\])/(?:[^\s'\"<>/]+/)*[^\s'\"<>/]+")
_REL_PATH_RE = re.compile(r"(?:\.{1,2}[\\/])(?:[^\s'\"<>/\\]+[\\/]?)+")
_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.\-]+[\\/])*[A-Za-z0-9_.\-]+\.(?:"
    r"csv|tsv|json|jsonl|txt|yaml|yml|ini|cfg|conf|log|xml|html|htm|"
    r"db|sqlite|sqlite3|pkl|pickle|npy|npz|parquet|xlsx|xls|"
    r"png|jpg|jpeg|gif|pdf|zip|tar|gz|py|md|sh|env|dat|bin"
    r")\b",
    re.IGNORECASE,
)

# 动态调用/反射：命中时 H4 降级为"未知"，不计入幻觉
_DYNAMIC_CALL_NAMES: frozenset[str] = frozenset({
    "__import__", "eval", "exec", "globals", "locals", "vars",
})
_IMPORT_MODULE_NAMES: frozenset[str] = frozenset({"import_module"})


# ============================================================
# 输出模型
# ============================================================
class TestCaseInfo(BaseModel):
    """单条测试用例的结构化信息"""

    test_id: str = Field(description="测试用例标识（函数名或 Class::method）")
    name: str = Field(description="测试函数名")
    code: str = Field(default="", description="测试函数源码片段")
    lineno: int = Field(default=0, description="测试函数起始行号")
    token_cost: int = Field(default=0, ge=0, description="测试代码 Token 成本估算")


class RemovedTest(BaseModel):
    """被剔除/合并的测试用例"""

    test: TestCaseInfo = Field(description="被处理的测试用例")
    rules: list[str] = Field(description="触发的规则编号（含 parse_error 特例）")
    reason: str = Field(description="判定原因")
    action: str = Field(description="动作：hard_remove（H1/H4 硬剔除）/ merge（H3 合并）")


class FlaggedTest(BaseModel):
    """待补强测试（H2 家族：保留但打标记，回流变异反馈通道）"""

    test: TestCaseInfo = Field(description="待补强的测试用例")
    rules: list[str] = Field(description="触发的规则编号（rule2 / rule5）")
    reason: str = Field(description="打标原因")
    action: str = Field(default="flag_pending_reinforcement", description="动作标记")


class FilterStats(BaseModel):
    """六级规则逐项计数、占比与整体统计"""

    total_tests: int = Field(default=0, description="输入测试用例总数")
    # 六级规则逐项计数（每条规则对同一用例至多计一次）
    rule1_identifier_existence: int = 0
    rule2_assertion_validity: int = 0
    rule3_case_redundancy: int = 0
    rule4_illegal_import: int = 0
    rule5_exception_mismatch: int = 0
    rule6_fictional_resource: int = 0
    rule_ratios: dict[str, float] = Field(
        default_factory=dict, description="六条规则占比（计数 / 总用例数）"
    )
    # 四元家族合计
    h1_family: int = Field(default=0, description="H1 家族合计（rule1 + rule4 + rule6）")
    h2_family: int = Field(default=0, description="H2 家族合计（rule2 + rule5）")
    h3_duplicates: int = Field(default=0, description="H3 重复用例数（rule3）")
    h4_unreachable: int = Field(default=0, description="H4 被测方法不可达数")
    # 结果统计
    hallucinated_tests: int = Field(default=0, description="命中任一规则的用例数（去重）")
    hallucination_rate: float = Field(default=0.0, description="幻觉率 = 命中用例数 / 总数")
    kept_count: int = Field(default=0, description="保留用例数（含待补强）")
    removed_count: int = Field(default=0, description="剔除用例数（含 H3 合并）")
    flagged_count: int = Field(default=0, description="待补强用例数")
    # 成本与节约率
    cost_before: int = Field(default=0, description="过滤前测试代码 Token 估算成本")
    cost_after: int = Field(default=0, description="过滤后测试代码 Token 估算成本")
    savings_rate: Optional[float] = Field(
        default=None, description="过滤节约率 ρ = 1 − Cost_after / Cost_before（无数据时为 None）"
    )
    enabled_rules: list[str] = Field(default_factory=list, description="本次生效的规则列表")


class FilterResult(BaseModel):
    """幻觉过滤的完整结构化结果（供步骤33主流程与统计消费）"""

    kept_tests: list[TestCaseInfo] = Field(default_factory=list, description="保留的测试用例")
    removed: list[RemovedTest] = Field(default_factory=list, description="剔除/合并的测试及原因")
    flagged: list[FlaggedTest] = Field(default_factory=list, description="待补强的测试及标记原因")
    stats: FilterStats = Field(default_factory=FilterStats, description="六类规则统计")
    savings_rate: Optional[float] = Field(default=None, description="过滤节约率 ρ")
    hallucination_rate: float = Field(default=0.0, description="幻觉率 HR（可直接写入 RoundRecord）")
    kept_code: str = Field(default="", description="保留用例重组后的测试代码（含 import 与辅助函数）")
    apply_order: list[str] = Field(
        default_factory=lambda: ["H1", "H4", "H3", "H2"], description="固定判定顺序"
    )
    note: Optional[str] = Field(default=None, description="补充说明（如解析失败）")


# ============================================================
# 内部数据结构
# ============================================================
@dataclass
class _TestUnit:
    """内部使用的测试单元：同时保留 AST 节点与源码片段"""

    test_id: str
    name: str
    node: ast.AST
    code: str
    line_start: int
    line_end: int
    token_cost: int

    def to_info(self) -> TestCaseInfo:
        return TestCaseInfo(
            test_id=self.test_id,
            name=self.name,
            code=self.code,
            lineno=self.line_start,
            token_cost=self.token_cost,
        )


@dataclass
class _Signature:
    """被测方法签名的保守视图（None 表示未知/不限）"""

    max_positional: Optional[int] = None
    min_positional: Optional[int] = None
    keyword_names: frozenset[str] = frozenset()
    accepts_kwargs: bool = False


# ============================================================
# 工具函数
# ============================================================
def estimate_tokens(code: str) -> int:
    """
    粗略估算测试代码的 Token 成本（用于过滤节约率 ρ）。

    口径：去除全部空白后按 4 字符 ≈ 1 Token 向上取整。
    仅用于相对比较，不作为真实计费依据。
    """
    compact = re.sub(r"\s+", "", code or "")
    if not compact:
        return 0
    return max(1, math.ceil(len(compact) / 4))


def _same_expr(a: ast.AST, b: ast.AST) -> bool:
    """判断两个表达式 AST 是否完全一致（忽略行号等属性）"""
    try:
        return ast.dump(a, include_attributes=False) == ast.dump(b, include_attributes=False)
    except Exception:
        return False


def _call_name(func: ast.AST) -> Optional[str]:
    """提取调用目标的符号名：Name.id 或 Attribute.attr"""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _iter_calls(node: ast.AST) -> Iterable[ast.Call]:
    """遍历节点内全部 Call（包含嵌套调用）"""
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            yield child


def _iter_strings(node: ast.AST) -> Iterable[str]:
    """遍历节点内的字符串字面量，跳过函数/模块文档字符串"""
    body = getattr(node, "body", None)
    doc_node = None
    if isinstance(body, list) and body:
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            if isinstance(first.value.value, str):
                doc_node = first.value
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            if doc_node is not None and child is doc_node:
                continue
            yield child.value


# pytest 临时目录 fixture：其构造出的文件路径在测试运行时才存在，
# 不能在静态过滤时用 os.path.exists 判为"虚构路径"（规则6 误杀防护）。
_PYTEST_TMP_FIXTURES: frozenset[str] = frozenset({
    "tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory",
})


def _is_tmp_path_expr(node: ast.AST) -> bool:
    """表达式是否以 pytest 临时目录 fixture 为根（含 Path(tmp_path) 包装）"""
    return any(
        isinstance(child, ast.Name) and child.id in _PYTEST_TMP_FIXTURES
        for child in ast.walk(node)
    )


def _iter_rule6_strings(node: ast.AST) -> Iterable[str]:
    """
    规则6（虚构资源引用）专用字符串迭代：在 _iter_strings 基础上，
    豁免作为 pytest 临时目录构造参数的文件名字面量。

    典型误杀场景：
        tmp_path / "data.txt"              -> "data.txt" 运行时才创建
        tmpdir.join("empty.bin")           -> 同上
        tmp_path_factory.mktemp("sub") / "x.txt"
        os.path.join(tmp_path, "data.bin")

    豁免仅针对与临时目录表达式绑定的字符串；硬编码绝对路径、URL、
    独立文件名（如 open("data.txt")）仍照常做存在性校验。
    """
    exempt_ids: set[int] = set()
    for child in ast.walk(node):
        # tmp_path / "data.txt" 或 Path(tmp_path) / "data.txt"
        if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Div):
            if _is_tmp_path_expr(child.left) and not _is_tmp_path_expr(child.right):
                for sub in ast.walk(child.right):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        exempt_ids.add(id(sub))
        # tmpdir.join("x") / tmp_path_factory.mktemp("x") / os.path.join(tmp_path, "x")
        elif isinstance(child, ast.Call):
            func = child.func
            join_like = (
                isinstance(func, ast.Attribute)
                and func.attr in {"join", "joinpath", "mktemp", "mkdir"}
            )
            if join_like and any(_is_tmp_path_expr(a) for a in child.args):
                for arg in child.args:
                    for sub in ast.walk(arg):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            exempt_ids.add(id(sub))

    body = getattr(node, "body", None)
    doc_node = None
    if isinstance(body, list) and body:
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            if isinstance(first.value.value, str):
                doc_node = first.value
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            if doc_node is not None and child is doc_node:
                continue
            if id(child) in exempt_ids:
                continue
            yield child.value


def _expr_names(node: ast.AST) -> set[str]:
    """收集表达式内引用的全部 Name（Load）"""
    return {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    }


# ============================================================
# 幻觉过滤器
# ============================================================
class HallucinationFilter:
    """
    六级幻觉过滤器。

    使用方式：
        filt = HallucinationFilter(get_settings().filter)
        result = filt.apply(function_context, test_code, target_code=source)

    参数:
        config: FilterConfig 或 Settings（传入 Settings 时自动取 .filter）
    """

    APPLY_ORDER: tuple[str, ...] = ("H1", "H4", "H3", "H2")

    def __init__(self, config: FilterConfig | Settings | None = None) -> None:
        cfg: Any = config if config is not None else get_settings()
        if isinstance(cfg, Settings):
            cfg = cfg.filter
        if not isinstance(cfg, FilterConfig):
            raise TypeError(f"config 必须是 FilterConfig 或 Settings，实际为 {type(cfg)!r}")
        self.config: FilterConfig = cfg
        self._enabled: dict[str, bool] = {
            RULE1: cfg.rule1_enabled,
            RULE2: cfg.rule2_enabled and cfg.assertion_validity_check,
            RULE3: cfg.rule3_enabled,
            RULE4: cfg.rule4_enabled,
            RULE5: cfg.rule5_enabled,
            RULE6: cfg.rule6_enabled and cfg.check_fictional_paths,
        }
        # 与 hallucination_rules_enabled 列表取交集，保证老配置（列表）仍生效
        allowed = {r.value for r in cfg.hallucination_rules_enabled}
        for rule in self._enabled:
            self._enabled[rule] = self._enabled[rule] and rule in allowed

    # --------------------------------------------------------
    # 对外主入口
    # --------------------------------------------------------
    def apply(
        self,
        target_context: FunctionContext,
        test_code: str,
        target_code: Optional[str] = None,
    ) -> FilterResult:
        """
        执行六级过滤并返回结构化结果。

        参数:
            target_context: 被测方法上下文（identifiers / arguments / raises 等）
            test_code: LLM 生成的测试代码
            target_code: 可选，被测方法源码；传入后可精确解析签名与被测依赖集合

        返回:
            FilterResult（纯函数式，不修改入参、无全局状态）
        """
        source = (test_code or "").strip()
        enabled = [rule for rule in ALL_RULES if self._enabled[rule]]
        if not source:
            return FilterResult(
                stats=FilterStats(enabled_rules=enabled, savings_rate=None),
                savings_rate=None,
                note="测试代码为空",
            )

        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            info = TestCaseInfo(
                test_id="<parse_error>",
                name="<parse_error>",
                code=source,
                lineno=1,
                token_cost=estimate_tokens(source),
            )
            stats = FilterStats(
                total_tests=1,
                removed_count=1,
                cost_before=info.token_cost,
                cost_after=0,
                savings_rate=1.0,
                enabled_rules=enabled,
            )
            return FilterResult(
                removed=[RemovedTest(test=info, rules=["parse_error"], reason=f"测试代码无法解析：{exc}", action="hard_remove")],
                stats=stats,
                savings_rate=1.0,
                hallucination_rate=0.0,
                note=f"SyntaxError: {exc}",
            )

        units = self._extract_units(tree, source)
        if not units:
            return FilterResult(
                stats=FilterStats(enabled_rules=enabled, savings_rate=None),
                savings_rate=None,
                note="未发现测试函数",
            )

        # 未开启过滤：整体放行，仍返回用例切分结果
        if not self.config.enable_hallucination_filter:
            cost = sum(u.token_cost for u in units)
            stats = FilterStats(
                total_tests=len(units),
                kept_count=len(units),
                cost_before=cost,
                cost_after=cost,
                savings_rate=0.0,
                enabled_rules=[],
            )
            return FilterResult(
                kept_tests=[u.to_info() for u in units],
                stats=stats,
                savings_rate=0.0,
                hallucination_rate=0.0,
                kept_code=source,
                note="幻觉过滤总开关已关闭",
            )

        # ---------- 预计算：被测签名、依赖集合、全局资源命中 ----------
        target_name = (target_context.function_name or "").strip() if target_context else ""
        target_identifiers = set(target_context.identifiers) if target_context else set()
        if target_name:
            target_identifiers.add(target_name)
        signature = self._build_signature(target_context, target_code, target_name)
        target_deps = self._target_dependency_names(target_code, target_identifiers)
        module_bindings = self._module_bindings(tree)
        wildcard_import = self._has_wildcard_import(tree)
        helpers = self._extract_helpers(tree)
        helper_targets = {
            name for name, node in helpers.items()
            if self._contains_target_call(node, target_name)
        }
        module_resources = self._collect_module_level_strings(tree)
        module_imports = self._module_level_import_nodes(tree)
        helper_resources = [s for node in helpers.values() for s in _iter_rule6_strings(node)]

        # ---------- 阶段1：H1（规则1 / 规则4 / 规则6） ----------
        unit_hits: dict[str, set[str]] = {}
        removed: list[RemovedTest] = []
        survivors: list[_TestUnit] = []

        for unit in units:
            rules, details = self._eval_h1(
                unit, module_bindings, wildcard_import, target_identifiers,
                target_name, signature, target_deps, module_resources,
                helper_resources, module_imports,
            )
            if rules:
                unit_hits.setdefault(unit.test_id, set()).update(rules)
                removed.append(RemovedTest(
                    test=unit.to_info(),
                    rules=sorted(rules),
                    reason="；".join(details),
                    action="hard_remove",
                ))
                continue

            # ---------- 阶段2：H4（被测方法不可达） ----------
            unreachable_reason = self._eval_h4(unit, target_name, helper_targets)
            if unreachable_reason:
                unit_hits.setdefault(unit.test_id, set()).add("H4")
                removed.append(RemovedTest(
                    test=unit.to_info(),
                    rules=["H4"],
                    reason=unreachable_reason,
                    action="hard_remove",
                ))
                continue

            survivors.append(unit)

        # ---------- 阶段3：H3（归一化哈希去重，合并保留首条） ----------
        deduped: list[_TestUnit] = []
        seen_hashes: dict[str, _TestUnit] = {}
        for unit in survivors:
            digest = self._normalized_hash(unit.node)
            if digest in seen_hashes and self._enabled[RULE3]:
                first = seen_hashes[digest]
                unit_hits.setdefault(unit.test_id, set()).add(RULE3)
                removed.append(RemovedTest(
                    test=unit.to_info(),
                    rules=[RULE3],
                    reason=f"归一化哈希与 {first.test_id} 相同（SHA-256={digest[:12]}…），合并保留首条",
                    action="merge",
                ))
                continue
            seen_hashes.setdefault(digest, unit)
            deduped.append(unit)

        # ---------- 阶段4：H2（规则2 / 规则5，默认打标记不删除） ----------
        kept: list[_TestUnit] = []
        flagged: list[FlaggedTest] = []
        h2_action = (self.config.h2_action or "flag").lower()
        for unit in deduped:
            rules, details = self._eval_h2(unit, target_name, helper_targets, target_context)
            if rules:
                unit_hits.setdefault(unit.test_id, set()).update(rules)
                if h2_action == "drop":
                    removed.append(RemovedTest(
                        test=unit.to_info(),
                        rules=sorted(rules),
                        reason="；".join(details),
                        action="hard_remove",
                    ))
                    continue
                flagged.append(FlaggedTest(
                    test=unit.to_info(),
                    rules=sorted(rules),
                    reason="；".join(details),
                ))
            kept.append(unit)

        # ---------- 统计与成本 ----------
        stats = self._build_stats(units, kept, removed, flagged, unit_hits, enabled)
        kept_code = self._build_kept_code(source, removed)
        return FilterResult(
            kept_tests=[u.to_info() for u in kept],
            removed=removed,
            flagged=flagged,
            stats=stats,
            savings_rate=stats.savings_rate,
            hallucination_rate=stats.hallucination_rate,
            kept_code=kept_code,
            apply_order=list(self.APPLY_ORDER),
        )

    # --------------------------------------------------------
    # 解析与切分
    # --------------------------------------------------------
    def _extract_units(self, tree: ast.Module, source: str) -> list[_TestUnit]:
        """切分顶层 test_* 函数与测试类方法为独立测试单元"""
        lines = source.splitlines(keepends=True)
        units: list[_TestUnit] = []
        used_ids: set[str] = set()

        def add_unit(node: ast.AST, display_name: str) -> None:
            start = getattr(node, "lineno", 1)
            decorators = getattr(node, "decorator_list", [])
            if decorators:
                start = min([start] + [d.lineno for d in decorators])
            end = getattr(node, "end_lineno", start) or start
            code = "".join(lines[start - 1:end])
            test_id = display_name
            suffix = 2
            while test_id in used_ids:
                test_id = f"{display_name}#{suffix}"
                suffix += 1
            used_ids.add(test_id)
            units.append(_TestUnit(
                test_id=test_id,
                name=display_name,
                node=node,
                code=code,
                line_start=start,
                line_end=end,
                token_cost=estimate_tokens(code),
            ))

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    add_unit(node, node.name)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                        add_unit(item, f"{node.name}::{item.name}")

        # 兜底：无 test_* 函数时，把整段代码视为一个测试单元，仍执行过滤
        if not units and tree.body:
            units.append(_TestUnit(
                test_id="module",
                name="module",
                node=tree,
                code=source,
                line_start=1,
                line_end=len(lines) or 1,
                token_cost=estimate_tokens(source),
            ))
        return units

    @staticmethod
    def _extract_helpers(tree: ast.Module) -> dict[str, ast.AST]:
        """提取测试文件内的辅助函数/辅助方法，用于 H4 一层间接判定"""
        helpers: dict[str, ast.AST] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("test_"):
                    helpers[node.name] = node
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        helpers[item.name] = item
        return helpers

    @staticmethod
    def _module_bindings(tree: ast.Module) -> set[str]:
        """收集模块级绑定的名称（import 名、模块级变量、辅助函数/类名）"""
        bindings: set[str] = set()
        # 只统计模块级 import，函数内的局部 import 不应泄漏到其它测试作用域
        for node in HallucinationFilter._module_level_import_nodes(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bindings.add(alias.name.split(".")[0])
                    if alias.asname:
                        bindings.add(alias.asname)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        bindings.add(alias.asname or alias.name)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    bindings.update(HallucinationFilter._binding_names(target))
            elif isinstance(node, ast.AnnAssign):
                bindings.update(HallucinationFilter._binding_names(node.target))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bindings.add(node.name)
        return bindings

    @staticmethod
    def _has_wildcard_import(tree: ast.Module) -> bool:
        """是否存在 `from x import *`（存在时规则1 对未知符号整体降级为未知）"""
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    return True
        return False

    @staticmethod
    def _binding_names(target: ast.AST) -> set[str]:
        """提取赋值目标中的绑定名"""
        names: set[str] = set()
        for node in ast.walk(target):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
        return names

    def _collect_local_bindings(self, node: ast.AST) -> set[str]:
        """收集测试单元内所有局部绑定（参数、赋值、循环变量、import、嵌套定义）"""
        names: set[str] = set()
        for child in ast.walk(node):
            if isinstance(child, ast.arg):
                names.add(child.arg)
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                names.add(child.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                names.add(child.name)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(child.name)
            elif isinstance(child, ast.Import):
                for alias in child.names:
                    names.add(alias.name.split(".")[0])
                    if alias.asname:
                        names.add(alias.asname)
            elif isinstance(child, ast.ImportFrom):
                for alias in child.names:
                    if alias.name != "*":
                        names.add(alias.asname or alias.name)
        return names

    @staticmethod
    def _module_level_import_nodes(tree: ast.Module) -> list[ast.AST]:
        """
        收集模块级 import 节点（含 if/try/with 等模块级块内的 import）。

        不进入函数/类体，避免把函数内 import 重复计入。
        """
        imports: list[ast.AST] = []

        def walk(nodes: list[ast.stmt]) -> None:
            for node in nodes:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    imports.append(node)
                elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                    walk(getattr(node, "body", []))
                    walk(getattr(node, "orelse", []))
                    for handler in getattr(node, "handlers", []):
                        walk(getattr(handler, "body", []))
                    walk(getattr(node, "finalbody", []))

        walk(tree.body)
        return imports

    @staticmethod
    def _collect_module_level_strings(tree: ast.Module) -> list[str]:
        """收集模块级（非函数/非类）字符串字面量，供规则6 全局判定"""
        strings: list[str] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            strings.extend(_iter_rule6_strings(node))
        return strings

    # --------------------------------------------------------
    # 被测签名与依赖集合
    # --------------------------------------------------------
    def _build_signature(
        self,
        context: FunctionContext,
        target_code: Optional[str],
        target_name: str,
    ) -> _Signature:
        """
        构建被测方法签名视图。

        优先使用 target_code 精确解析（含默认值、*args/**kwargs）；
        未提供源码时退化为 FunctionContext.arguments，并仅保守判定"参数过多"。
        """
        if target_code:
            try:
                tree = ast.parse(target_code.strip())
            except SyntaxError:
                tree = None
            if tree is not None:
                fn = None
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == target_name:
                        fn = node
                        break
                if fn is None:
                    for node in ast.walk(tree):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            fn = node
                            break
                if fn is not None:
                    args = fn.args
                    positional = len(args.posonlyargs) + len(args.args)
                    required = positional - len(args.defaults)
                    keyword_names = {
                        a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)
                    }
                    return _Signature(
                        max_positional=None if args.vararg else positional,
                        min_positional=required,
                        keyword_names=frozenset(keyword_names),
                        accepts_kwargs=args.kwarg is not None,
                    )

        # 退化路径：只知道参数名清单，不知道默认值信息
        names = [a for a in (context.arguments if context else []) if not a.startswith("*")]
        accepts_kwargs = any(a.startswith("**") for a in (context.arguments if context else []))
        unlimited = any(a.startswith("*") and not a.startswith("**") for a in (context.arguments if context else []))
        return _Signature(
            max_positional=None if unlimited else len(names),
            min_positional=None,
            keyword_names=frozenset(names),
            accepts_kwargs=accepts_kwargs,
        )

    def _target_dependency_names(
        self,
        target_code: Optional[str],
        target_identifiers: set[str],
    ) -> set[str]:
        """提取被测代码的依赖集合（import 的顶层模块名）"""
        deps: set[str] = set()
        if target_code:
            try:
                tree = ast.parse(target_code.strip())
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            deps.add(alias.name.split(".")[0])
                    elif isinstance(node, ast.ImportFrom):
                        if node.module and node.level == 0:
                            deps.add(node.module.split(".")[0])
                return deps
        # 无源码时，用合法标识符集合兜底（保守：宁可少判）
        return deps | set(target_identifiers)

    @staticmethod
    def _allowed_modules(target_deps: set[str]) -> set[str]:
        """标准库 + 被测依赖 + pytest 作为合法模块白名单"""
        allowed = set(sys.stdlib_module_names)
        allowed.update(target_deps)
        allowed.update({"pytest", "_pytest", "__future__"})
        return allowed

    @staticmethod
    def _module_available(top: str, allowed: set[str]) -> bool:
        """模块是否合法：白名单命中，或运行环境中确实已安装"""
        if top in allowed:
            return True
        try:
            return importlib.util.find_spec(top) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            return False

    # --------------------------------------------------------
    # 规则1：标识符存在性幻觉（H1）
    # --------------------------------------------------------
    def _unknown_names(
        self,
        unit: _TestUnit,
        module_bindings: set[str],
        target_identifiers: set[str],
        wildcard_import: bool,
        target_name: str,
    ) -> set[str]:
        """
        收集测试单元内引用的、不在任何合法来源中的符号。

        合法来源 = 内建函数 ∪ 模块级绑定 ∪ 测试局部绑定 ∪ 被测标识符
                 ∪ pytest 常用注入名 ∪ 被测方法名。
        保守策略：
        - 存在 `from x import *` 时不判定（可能来自通配导入）；
        - 只检查 Name 节点，不检查 Attribute.attr（实例属性无法静态确认）。
        """
        if wildcard_import:
            return set()
        declared = (
            set(dir(builtins))
            | module_bindings
            | self._collect_local_bindings(unit.node)
            | target_identifiers
            | set(PYTEST_INJECTED_NAMES)
        )
        if target_name:
            declared.add(target_name)

        unknown: set[str] = set()
        for child in ast.walk(unit.node):
            if not isinstance(child, ast.Name) or not isinstance(child.ctx, ast.Load):
                continue
            name = child.id
            if name.startswith("__") and name.endswith("__"):
                continue
            if name not in declared:
                unknown.add(name)
        return unknown

    def _check_call_arity(self, unit: _TestUnit, target_name: str, signature: _Signature) -> list[str]:
        """检查对被测方法的直接调用是否与签名匹配（仅保守判定可静态确认的错配）"""
        problems: list[str] = []
        if not target_name:
            return problems
        for call in _iter_calls(unit.node):
            func = call.func
            if not isinstance(func, ast.Name) or func.id != target_name:
                continue
            if any(isinstance(a, ast.Starred) for a in call.args):
                continue  # 展开参数无法静态确认
            positional = len(call.args)
            if signature.max_positional is not None and positional > signature.max_positional:
                problems.append(
                    f"调用 {target_name} 时传入 {positional} 个位置参数，签名最多接受 {signature.max_positional} 个"
                )
            if signature.min_positional is not None and positional < signature.min_positional:
                problems.append(
                    f"调用 {target_name} 时仅传入 {positional} 个位置参数，签名至少需要 {signature.min_positional} 个"
                )
            for keyword in call.keywords:
                if keyword.arg is None:
                    continue  # **kwargs 展开无法静态确认
                if signature.accepts_kwargs:
                    continue
                if keyword.arg not in signature.keyword_names:
                    problems.append(f"调用 {target_name} 时传入未声明的关键字参数 {keyword.arg}")
        return problems

    def _eval_h1(
        self,
        unit: _TestUnit,
        module_bindings: set[str],
        wildcard_import: bool,
        target_identifiers: set[str],
        target_name: str,
        signature: _Signature,
        target_deps: set[str],
        module_resources: list[str],
        helper_resources: list[str],
        module_imports: Iterable[ast.AST] = (),
    ) -> tuple[set[str], list[str]]:
        """H1 家族判定：规则1（标识符/参数）、规则4（非法依赖）、规则6（虚构资源）"""
        rules: set[str] = set()
        details: list[str] = []

        if self._enabled[RULE1]:
            unknown = self._unknown_names(
                unit, module_bindings, target_identifiers, wildcard_import, target_name
            )
            if unknown:
                rules.add(RULE1)
                details.append(f"{RULE_NAMES[RULE1]}：未知标识符 {sorted(unknown)}")
            arity_problems = self._check_call_arity(unit, target_name, signature)
            if arity_problems:
                rules.add(RULE1)
                details.append(f"{RULE_NAMES[RULE1]}：参数数量/关键字不匹配（{'; '.join(arity_problems)}）")

        if self._enabled[RULE4]:
            illegal = self._check_illegal_imports(
                unit, target_identifiers, self._allowed_modules(target_deps), module_imports
            )
            if illegal:
                rules.add(RULE4)
                details.append(f"{RULE_NAMES[RULE4]}：非法依赖 {illegal}")

        if self._enabled[RULE6]:
            hit_strings = list(module_resources) + list(helper_resources) + list(_iter_rule6_strings(unit.node))
            fabricated = self._find_fictional_resources(hit_strings)
            if fabricated:
                rules.add(RULE6)
                details.append(f"{RULE_NAMES[RULE6]}：{fabricated}")

        return rules, details

    # --------------------------------------------------------
    # 规则4：非法依赖导入幻觉（H1 扩展）
    # --------------------------------------------------------
    def _check_illegal_imports(
        self,
        unit: _TestUnit,
        target_identifiers: set[str],
        allowed: set[str],
        module_imports: Iterable[ast.AST] = (),
    ) -> list[str]:
        """
        比对测试文件 import 与被测依赖 / 标准库 / 已安装依赖。

        判定口径（步骤26）：
        导入的包既不在被测依赖集合、也不在标准库清单、也不在已安装依赖清单 → 幻觉。
        额外保守规则：
        - 相对导入（level>0）跳过；
        - `from <模块> import <被测符号>` 视为"从被测模块导入"，放行；
        - pytest / __future__ 永远放行。
        """
        violations: list[str] = []
        import_nodes = list(module_imports) + [
            n for n in ast.walk(unit.node) if isinstance(n, (ast.Import, ast.ImportFrom))
        ]
        for node in import_nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if not self._module_available(top, allowed):
                        violations.append(f"{alias.name}（未安装/未被测依赖/非标准库）")
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                module = node.module or ""
                top = module.split(".")[0]
                if module == "__future__":
                    continue
                if top and self._module_available(top, allowed):
                    continue
                # 被测模块自身：被导入符号出现在被测标识符集合中时放行
                imported = {a.asname or a.name for a in node.names if a.name != "*"}
                if imported & target_identifiers:
                    continue
                violations.append(f"{module or '.'}（未安装/未被测依赖/非标准库）")
        return violations

    # --------------------------------------------------------
    # 规则6：虚构资源引用幻觉（H1 扩展）
    # --------------------------------------------------------
    def _find_fictional_resources(self, strings: Iterable[str]) -> list[str]:
        """
        从字符串字面量中识别硬编码路径 / URL，并校验是否真实存在。

        策略（论文 2.4 节 + 步骤26）：
        - URL：默认判为虚构；仅当配置允许且为 localhost / 127.0.0.1 等本地服务时放行；
        - 路径：绝对路径（POSIX / Windows 盘符）、./ ../ 相对路径、带已知扩展名的文件名，
          用 os.path.exists 实际校验；目录型路径（无扩展名或以分隔符结尾）保守跳过；
        - 含 {}/%/$/*/ 等动态占位符的字符串跳过（无法静态确认）。
        """
        fabricated: list[str] = []
        for text in strings:
            if not isinstance(text, str) or len(text) < 3:
                continue

            # --- URL 判定 ---
            urls = _URL_RE.findall(text)
            for url in urls:
                if self.config.fictional_url_allow_localhost and _LOCAL_URL_RE.search(url):
                    continue
                fabricated.append(f"虚构 URL {url}")

            # 去除 URL 片段后，剩余的 "/" 不再被当作路径
            rest = _URL_RE.sub(" ", text)

            candidates: set[str] = set()
            candidates.update(_WIN_PATH_RE.findall(rest))
            candidates.update(_POSIX_ABS_RE.findall(rest))
            candidates.update(_REL_PATH_RE.findall(rest))
            candidates.update(_FILE_PATH_RE.findall(rest))

            for candidate in candidates:
                path = candidate.strip().rstrip(".,;:)]}")
                if not path or path in {"/", "./", "../"}:
                    continue
                if any(ch in path for ch in "{}%$*?<>|"):
                    continue
                if path.endswith(("/", "\\")):
                    continue
                # 目录型路径（无扩展名）保守跳过
                if not os.path.splitext(path)[1]:
                    continue
                expanded = os.path.expanduser(path)
                if not os.path.exists(expanded):
                    fabricated.append(f"虚构路径 {path}")
        # 去重，避免同一资源重复计数
        return sorted(set(fabricated))

    # --------------------------------------------------------
    # H4：被测方法不可达
    # --------------------------------------------------------
    def _contains_target_call(self, node: ast.AST, target_name: str) -> bool:
        """节点内是否存在对被测方法的有效调用（含字面量 getattr 反射）"""
        if not target_name:
            return True
        for call in _iter_calls(node):
            if _call_name(call.func) == target_name:
                return True
            # getattr(obj, "target") 字面量可静态解析 → 视为可达
            if isinstance(call.func, ast.Name) and call.func.id == "getattr":
                if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
                    if isinstance(call.args[1].value, str) and call.args[1].value == target_name:
                        return True
        return False

    def _eval_h4(
        self,
        unit: _TestUnit,
        target_name: str,
        helper_targets: set[str],
    ) -> Optional[str]:
        """
        H4 判定：测试体是否真的调用了被测方法。

        允许一层间接（测试 → 辅助函数 → 被测方法）；
        反射 / 动态导入 / eval 等无法静态确认时降级为"未知"，不计入幻觉。
        """
        if not target_name:
            return None

        body = unit.node
        if self._contains_target_call(body, target_name):
            return None

        # 一层间接：测试调用辅助函数，辅助函数直接调用被测方法
        for call in _iter_calls(body):
            name = _call_name(call.func)
            if name and name in helper_targets:
                return None

        # 动态调用 / 反射：降级为未知
        for call in _iter_calls(body):
            name = _call_name(call.func)
            if name in _DYNAMIC_CALL_NAMES or name in _IMPORT_MODULE_NAMES:
                return None
            if isinstance(call.func, ast.Name) and call.func.id == "getattr":
                if len(call.args) < 2 or not isinstance(call.args[1], ast.Constant):
                    return None

        return f"被测方法不可达：测试体未调用被测方法 {target_name}"

    # --------------------------------------------------------
    # H3：归一化哈希去重
    # --------------------------------------------------------
    def _normalized_hash(self, node: ast.AST) -> str:
        """
        对测试函数 AST 归一化后取 SHA-256。

        归一化 = 变量名统一重命名（x1、x2…）+ 常量抽象（按类型占位）。
        函数名统一为 <test>，避免仅测试函数名不同却被判定为不同用例。
        """
        binding_order: list[str] = []
        for child in ast.walk(node):
            if isinstance(child, ast.arg):
                if child.arg not in binding_order:
                    binding_order.append(child.arg)
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                if child.id not in binding_order:
                    binding_order.append(child.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                if child.name not in binding_order:
                    binding_order.append(child.name)
        mapping = {name: f"x{idx + 1}" for idx, name in enumerate(binding_order)}

        class _Normalizer(ast.NodeTransformer):
            def visit_Name(self, n: ast.Name) -> ast.AST:
                if n.id in mapping:
                    n.id = mapping[n.id]
                return n

            def visit_arg(self, n: ast.arg) -> ast.AST:
                if n.arg in mapping:
                    n.arg = mapping[n.arg]
                return n

            def visit_ExceptHandler(self, n: ast.ExceptHandler) -> ast.AST:
                if n.name and n.name in mapping:
                    n.name = mapping[n.name]
                self.generic_visit(n)
                return n

            def visit_Constant(self, n: ast.Constant) -> ast.AST:
                placeholder = f"<{type(n.value).__name__}>"
                return ast.copy_location(ast.Constant(value=placeholder), n)

        normalized = _Normalizer().visit(node)
        normalized = ast.fix_missing_locations(normalized)
        if isinstance(normalized, (ast.FunctionDef, ast.AsyncFunctionDef)):
            normalized.name = "<test>"
        payload = ast.dump(normalized, annotate_fields=True, include_attributes=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    # --------------------------------------------------------
    # H2：规则2（断言有效性）+ 规则5（异常类型错配）
    # --------------------------------------------------------
    def _eval_h2(
        self,
        unit: _TestUnit,
        target_name: str,
        helper_targets: set[str],
        context: FunctionContext,
    ) -> tuple[set[str], list[str]]:
        """H2 家族判定：默认打"待补强"标记，不删除"""
        rules: set[str] = set()
        details: list[str] = []

        if self._enabled[RULE2]:
            reasons = self._check_assertions(unit, target_name, helper_targets)
            if reasons:
                rules.add(RULE2)
                details.extend(f"{RULE_NAMES[RULE2]}：{reason}" for reason in reasons)

        if self._enabled[RULE5]:
            mismatch = self._check_exception_mismatch(unit, context)
            if mismatch:
                rules.add(RULE5)
                details.append(f"{RULE_NAMES[RULE5]}：{mismatch}")

        return rules, details

    def _check_assertions(
        self,
        unit: _TestUnit,
        target_name: str,
        helper_targets: set[str],
    ) -> list[str]:
        """
        规则2：恒真/恒假/空断言 + 弱断言。

        覆盖模式（不引入 Z3，仅正则 + AST 模式匹配）：
        - 常量断言（assert True / assert 1 / assert 0 / assert False / assert ...）；
        - 自比较（assert x == x、assert x >= x、assert x != x）；
        - assert x is not None；
        - assert isinstance(x, type(x))；
        - assert len(x) >= 0；
        - 空断言（测试体内无 assert 且无 pytest.raises）；
        - 弱断言（断言对象完全不来自被测方法返回值/输出）。
        """
        asserts = [n for n in ast.walk(unit.node) if isinstance(n, ast.Assert)]
        has_raises = bool(self._pytest_raises_expected(unit.node))

        if not asserts and not has_raises:
            return ["空断言：测试函数内没有 assert 语句，也未使用 pytest.raises"]

        trivial = [a for a in asserts if self._is_trivial_assert(a.test)]
        if trivial:
            return [f"恒真/恒假断言 {len(trivial)} 条（不构成有效判定）"]

        if asserts and not self._assertions_related(unit.node, target_name, helper_targets, asserts):
            return ["弱断言：断言对象不来自被测方法返回值/输出，与被测逻辑无关"]
        return []

    @staticmethod
    def _is_trivial_assert(test: ast.AST) -> bool:
        """判断单个 assert 表达式是否属于恒真/恒假形式"""
        # 常量断言：assert True / assert 1 / assert 0 / assert False / assert ...
        if isinstance(test, ast.Constant):
            return True
        # 空容器：assert () / assert [] / assert {} / assert set()
        if isinstance(test, (ast.Tuple, ast.List, ast.Set, ast.Dict)) and not getattr(test, "elts", None) and not getattr(test, "keys", None):
            return True
        if isinstance(test, ast.Call):
            # assert set() / assert list() / assert dict() / assert tuple()
            if isinstance(test.func, ast.Name) and test.func.id in {"set", "list", "dict", "tuple"} and not test.args:
                return True
            # assert isinstance(x, type(x))
            if (
                isinstance(test.func, ast.Name)
                and test.func.id == "isinstance"
                and len(test.args) == 2
                and isinstance(test.args[1], ast.Call)
                and isinstance(test.args[1].func, ast.Name)
                and test.args[1].func.id == "type"
                and test.args[1].args
                and _same_expr(test.args[0], test.args[1].args[0])
            ):
                return True
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            if isinstance(test.operand, ast.Constant):
                return True
        if isinstance(test, ast.Compare):
            left, right = test.left, test.comparators[0] if test.comparators else None
            if right is None:
                return False
            # 常量与常量比较：assert 1 == 1 / assert 1 == 2
            if isinstance(left, ast.Constant) and all(isinstance(c, ast.Constant) for c in test.comparators):
                return True
            if len(test.ops) == 1:
                op = test.ops[0]
                # assert x == x / assert x >= x / assert x <= x / assert x != x
                if _same_expr(left, right):
                    return True
                # assert x is not None（论文恒真集合明确列举）
                if isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
                    return True
                # assert len(x) >= 0 / assert len(x) < 0
                if isinstance(left, ast.Call) and isinstance(left.func, ast.Name) and left.func.id == "len":
                    if isinstance(right, ast.Constant) and isinstance(right.value, (int, float)):
                        if isinstance(op, ast.GtE) and right.value == 0:
                            return True
                        if isinstance(op, ast.Lt) and right.value == 0:
                            return True
        return False

    def _assertions_related(
        self,
        node: ast.AST,
        target_name: str,
        helper_targets: set[str],
        asserts: list[ast.Assert],
    ) -> bool:
        """
        弱断言判定：断言是否引用了被测方法的返回值/输出/原地修改后的入参。

        保守策略：
        - 断言表达式内直接出现对被测方法（或间接辅助函数）的调用 → 相关；
        - 断言引用"派生变量"（由被测方法调用赋值、可传递）→ 相关；
        - 断言引用"原地修改入参"：被测方法为 mutator（如 group_over(tlist) 原地
          修改传入对象并返回 None）时，传给被测方法调用的入参变量在调用后被修改，
          对该变量（含其属性/索引，如 tlist.tokens）的断言属于有效判定 → 相关；
        - 断言引用 capsys/caplog 等输出夹具 → 相关；
        - 否则判为弱断言。

        说明：原地修改入参只取"直接传给被测方法调用的 Name 实参"，并参与派生链
        传播（例如 result = func(obj) 后断言 result 也算相关）；不把辅助函数自身
        定义的局部变量纳入，避免放宽到与被测逻辑无关的对象。
        """
        if not target_name:
            return True

        # 原地修改型入参：直接传给被测方法（或间接辅助函数）调用的 Name 实参。
        mutated_inputs: set[str] = set()
        for call in _iter_calls(node):
            name = _call_name(call.func)
            if name != target_name and not (name and name in helper_targets):
                continue
            for arg in list(call.args) + [kw.value for kw in call.keywords]:
                # 只认简单 Name 实参（如 group_over(tlist)），复杂表达式不入集合，
                # 避免把构造性临时量的内部名误判为"被修改对象"。
                if isinstance(arg, ast.Name):
                    mutated_inputs.add(arg.id)

        derived: set[str] = set(mutated_inputs)
        changed = True
        while changed:
            changed = False
            for child in ast.walk(node):
                if not isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    continue
                value = getattr(child, "value", None)
                if value is None:
                    continue
                if self._expr_produces_target(value, target_name, helper_targets) or (
                    _expr_names(value) & derived
                ):
                    targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                    for target in targets:
                        for name in self._binding_names(target):
                            if name not in derived:
                                derived.add(name)
                                changed = True

        for assertion in asserts:
            expr = assertion.test
            if self._expr_produces_target(expr, target_name, helper_targets):
                return True
            if _expr_names(expr) & derived:
                return True
            if _expr_names(expr) & {"capsys", "capfd", "caplog"}:
                return True
        return False

    def _expr_produces_target(
        self,
        expr: ast.AST,
        target_name: str,
        helper_targets: set[str],
    ) -> bool:
        """表达式内是否包含被测方法调用，或调用了一层间接辅助函数"""
        for call in _iter_calls(expr):
            name = _call_name(call.func)
            if name == target_name or (name and name in helper_targets):
                return True
        return False

    def _pytest_raises_expected(self, node: ast.AST) -> list[list[str]]:
        """提取 pytest.raises(...) 的期望异常类型（每个调用一个组）"""
        groups: list[list[str]] = []
        for call in _iter_calls(node):
            func = call.func
            is_raises = (
                isinstance(func, ast.Attribute)
                and func.attr == "raises"
                and isinstance(func.value, (ast.Name, ast.Attribute))
            ) or (isinstance(func, ast.Name) and func.id == "raises")
            if not is_raises or not call.args:
                continue
            groups.append(self._exception_names(call.args[0]))
        return [g for g in groups if g]

    @staticmethod
    def _exception_names(expr: ast.AST) -> list[str]:
        """从异常类型表达式提取类型名（支持元组形式）"""
        if isinstance(expr, ast.Tuple):
            names: list[str] = []
            for elt in expr.elts:
                names.extend(HallucinationFilter._exception_names(elt))
            return names
        if isinstance(expr, ast.Name):
            return [expr.id]
        if isinstance(expr, ast.Attribute):
            return [expr.attr]
        if isinstance(expr, ast.Call):
            return HallucinationFilter._exception_names(expr.func)
        return []

    @staticmethod
    def _exception_compatible(actual: str, expected: str) -> bool:
        """
        实际抛出 actual 是否能被 expected 捕获。

        规则：完全同名，或 actual 是 expected 的子类（如 ValueError 可被 Exception 捕获）。
        """
        if actual == expected:
            return True
        actual_cls = getattr(builtins, actual, None)
        expected_cls = getattr(builtins, expected, None)
        if isinstance(actual_cls, type) and isinstance(expected_cls, type):
            try:
                return issubclass(actual_cls, expected_cls)
            except TypeError:
                return False
        return False

    def _check_exception_mismatch(self, unit: _TestUnit, context: FunctionContext) -> Optional[str]:
        """
        规则5：比对 pytest.raises 期望类型与 branch_extractor 提取的 raise 类型。

        保守策略：
        - 被测代码无 raise（或仅有裸 raise）时无法判定，跳过；
        - 期望类型能捕获任一实际抛出类型即视为匹配（不同分支抛不同异常时避免误杀）。
        """
        expected_groups = self._pytest_raises_expected(unit.node)
        if not expected_groups:
            return None
        actual = {
            r.exception_name
            for r in (context.raises if context else [])
            if r.exception_name and not r.exception_name.startswith("<")
        }
        if not actual:
            return None
        for group in expected_groups:
            if any(
                self._exception_compatible(item, exp)
                for item in actual
                for exp in group
            ):
                continue
            return f"测试期望 {group}，被测代码实际抛出 {sorted(actual)}"
        return None

    # --------------------------------------------------------
    # 统计
    # --------------------------------------------------------
    def _build_stats(
        self,
        units: list[_TestUnit],
        kept: list[_TestUnit],
        removed: list[RemovedTest],
        flagged: list[FlaggedTest],
        unit_hits: dict[str, set[str]],
        enabled: list[str],
    ) -> FilterStats:
        """汇总六类规则计数、占比、H1/H2 家族、幻觉率与过滤节约率"""
        total = len(units)
        counts = {rule: 0 for rule in ALL_RULES}
        for rules in unit_hits.values():
            for rule in rules:
                if rule in counts:
                    counts[rule] += 1

        ratios = {
            rule: (round(counts[rule] / total, 6) if total else 0.0)
            for rule in ALL_RULES
        }
        cost_before = sum(unit.token_cost for unit in units)
        cost_after = sum(unit.token_cost for unit in kept)
        if cost_before > 0:
            savings_rate: Optional[float] = 1.0 - cost_after / cost_before
        else:
            savings_rate = None

        hallucinated = len(unit_hits)
        hallucination_rate = hallucinated / total if total else 0.0

        return FilterStats(
            total_tests=total,
            rule1_identifier_existence=counts[RULE1],
            rule2_assertion_validity=counts[RULE2],
            rule3_case_redundancy=counts[RULE3],
            rule4_illegal_import=counts[RULE4],
            rule5_exception_mismatch=counts[RULE5],
            rule6_fictional_resource=counts[RULE6],
            rule_ratios=ratios,
            h1_family=counts[RULE1] + counts[RULE4] + counts[RULE6],
            h2_family=counts[RULE2] + counts[RULE5],
            h3_duplicates=counts[RULE3],
            h4_unreachable=sum(1 for rules in unit_hits.values() if "H4" in rules),
            hallucinated_tests=hallucinated,
            hallucination_rate=round(hallucination_rate, 6),
            kept_count=len(kept),
            removed_count=len(removed),
            flagged_count=len(flagged),
            cost_before=cost_before,
            cost_after=cost_after,
            savings_rate=(None if savings_rate is None else round(savings_rate, 6)),
            enabled_rules=enabled,
        )

    @staticmethod
    def _build_kept_code(source: str, removed: list[RemovedTest]) -> str:
        """按行号区间剔除被硬删除/合并的测试函数，保留 import 与辅助函数"""
        lines = source.splitlines(keepends=True)
        excluded: set[int] = set()
        for item in removed:
            start = max(1, item.test.lineno)
            line_count = item.test.code.count("\n")
            if not item.test.code.endswith("\n"):
                line_count += 1
            line_count = max(1, line_count)
            excluded.update(range(start - 1, start - 1 + line_count))
        if not excluded:
            return source
        return "".join(line for idx, line in enumerate(lines) if idx not in excluded)
