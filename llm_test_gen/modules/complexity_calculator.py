"""
复杂度自动计算模块（步骤11）
=====================================
基于 Python 标准库 ast 实现 McCabe 圈复杂度计算，并自动标注：

1. 圈复杂度（cyclomatic_complexity）：
   基础值 1，逐个判定节点累加（if/elif/for/while/布尔运算/异常处理/with/case）。
2. 复杂度等级（complexity_level）：简单 / 中等 / 复杂
   —— 供步骤38 分层抽样按比例分配使用。
3. 功能类型（function_type）：异常处理 / 字符串处理 / 集合操作 /
   数值计算 / 逻辑判断 / 其他
   —— 供步骤40 按功能分组汇总统计使用（变更12）。

提供 fill_context() 便捷方法，将结果直接回填 FunctionContext。

⚠️ 边界说明：本模块独立于 code_parser.py（步骤9）和
   branch_extractor.py（步骤10），不修改二者。
"""

import ast

from pydantic import BaseModel, Field

from models.context import FunctionContext


# ============================================================
# 计算结果封装
# ============================================================
class ComplexityResult(BaseModel):
    """复杂度计算的结构化结果"""

    cyclomatic_complexity: int = Field(description="McCabe 圈复杂度")
    complexity_level: str = Field(description="复杂度等级：简单/中等/复杂")
    function_type: str = Field(
        description="功能类型：异常处理/字符串处理/集合操作/数值计算/逻辑判断/其他"
    )
    line_count: int = Field(description="源码有效行数（不含空行），便于后续分组")


# ============================================================
# 复杂度计算器
# ============================================================
class ComplexityCalculator:
    """
    圈复杂度与功能类型计算器。

    输入：Python 源码字符串
    输出：ComplexityResult（复杂度 / 等级 / 功能类型 / 行数）
    """

    # 字符串处理方法名集合（功能类型判定用）
    _STRING_METHODS: frozenset[str] = frozenset({
        "upper", "lower", "strip", "lstrip", "rstrip", "split", "rsplit",
        "join", "replace", "format", "find", "rfind", "index", "count",
        "startswith", "endswith", "title", "capitalize", "zfill",
        "encode", "decode", "partition", "removeprefix", "removesuffix",
    })

    # 集合操作方法名集合（功能类型判定用）
    _COLLECTION_METHODS: frozenset[str] = frozenset({
        "append", "extend", "insert", "pop", "remove", "clear",
        "keys", "values", "items", "get", "setdefault", "update",
        "add", "discard", "union", "intersection", "difference", "sort",
    })

    def __init__(self, source_code: str) -> None:
        """
        初始化并解析 AST。

        参数:
            source_code: 待分析的 Python 源码字符串

        异常:
            ValueError: 源码存在语法错误，ast.parse 失败时抛出
        """
        self.source_code: str = source_code
        try:
            self.tree: ast.Module = ast.parse(source_code.strip())
        except SyntaxError as e:
            raise ValueError(f"无法解析源码: {e}") from e

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def calculate(self) -> ComplexityResult:
        """
        主入口：计算圈复杂度、等级标签、功能类型。

        空函数体（仅 pass）自然落入：复杂度 1、等级"简单"、类型"其他"。

        返回:
            ComplexityResult
        """
        complexity = self._compute_cyclomatic_complexity()
        return ComplexityResult(
            cyclomatic_complexity=complexity,
            complexity_level=self._classify_level(complexity),
            function_type=self._detect_function_type(),
            line_count=self._count_lines(),
        )

    # --------------------------------------------------------
    # 便捷方法
    # --------------------------------------------------------
    def get_complexity_only(self) -> int:
        """便捷方法：只返回圈复杂度数值"""
        return self._compute_cyclomatic_complexity()

    def get_level_only(self) -> str:
        """便捷方法：只返回复杂度等级标签"""
        return self._classify_level(self._compute_cyclomatic_complexity())

    def get_function_type_only(self) -> str:
        """便捷方法：只返回功能类型标签"""
        return self._detect_function_type()

    # --------------------------------------------------------
    # 回填 FunctionContext
    # --------------------------------------------------------
    def fill_context(self, context: FunctionContext) -> FunctionContext:
        """
        将 cyclomatic_complexity、complexity_level 写入已有 FunctionContext 并返回。

        注意：function_type 不写入 FunctionContext（该模型无此字段），
        仅通过 ComplexityResult 返回，供步骤40 分组汇总使用。
        """
        result = self.calculate()
        context.cyclomatic_complexity = result.cyclomatic_complexity
        context.complexity_level = result.complexity_level
        return context

    # --------------------------------------------------------
    # 圈复杂度计算（McCabe）
    # --------------------------------------------------------
    def _compute_cyclomatic_complexity(self) -> int:
        """
        计算圈复杂度：基础值 1 + 判定节点数。

        判定节点口径：
        - if / elif（AST 中 elif 即 orelse 里的 If 节点，自动计数）
        - for / while
        - 布尔运算符 and / or（按实际连接数计）、not
        - 异常处理：每个 except +1，有 finally +1
        - with：每个 with 语句 +1
        - match/case（Python 3.10+）：每个 case +1
        """
        complexity = 1

        for node in ast.walk(self.tree):
            # 分支与循环
            if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                complexity += 1

            # 布尔运算：a and b and c → BoolOp(values 3 个) → 2 个运算符
            elif isinstance(node, ast.BoolOp):
                complexity += max(1, len(node.values) - 1)

            # not 运算
            elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                complexity += 1

            # 异常处理
            elif isinstance(node, ast.ExceptHandler):
                complexity += 1
            elif isinstance(node, ast.Try) and node.finalbody:
                complexity += 1  # try/finally

            # with 语句
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                complexity += 1

            # match/case（Python 3.10+）
            elif isinstance(node, ast.Match):
                complexity += len(node.cases)

        return complexity

    # --------------------------------------------------------
    # 复杂度等级打标
    # --------------------------------------------------------
    @staticmethod
    def _classify_level(complexity: int) -> str:
        """
        根据圈复杂度阈值自动打标（对齐实验分层抽样标准）：
        ≤3 → 简单；4~6 → 中等；≥7 → 复杂
        """
        if complexity <= 3:
            return "简单"
        if complexity <= 6:
            return "中等"
        return "复杂"

    # --------------------------------------------------------
    # 功能类型自动标注（按优先级匹配，命中即停）
    # --------------------------------------------------------
    def _detect_function_type(self) -> str:
        """
        根据代码特征自动判定功能类型。

        优先级（高 → 低）：
        1. 异常处理：含 raise 或 try/except
        2. 字符串处理：含字符串方法调用或 str 拼接
        3. 集合操作：含 list/dict/set 操作方法
        4. 数值计算：含算术运算符且无明显分支
        5. 逻辑判断：含比较或逻辑运算符为主
        6. 其他
        """
        has_raise_or_try = False
        has_string_op = False
        has_collection_op = False
        has_arithmetic = False
        has_comparison = False
        has_branch = False

        for node in ast.walk(self.tree):
            # 1. 异常特征
            if isinstance(node, (ast.Raise, ast.Try)):
                has_raise_or_try = True

            # 明显分支（数值计算判定的排除条件）
            if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                has_branch = True

            # 2/3. 方法调用特征
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                method = node.func.attr
                if method in self._STRING_METHODS:
                    has_string_op = True
                if method in self._COLLECTION_METHODS:
                    has_collection_op = True

            # 2. 字符串拼接："..." + x 或 x + "..."
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                if self._has_str_constant(node):
                    has_string_op = True

            # 4. 算术运算符
            if isinstance(node, ast.BinOp) and isinstance(
                node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow)
            ):
                has_arithmetic = True

            # 5. 比较运算符
            if isinstance(node, ast.Compare):
                has_comparison = True

        # 按优先级命中即停
        if has_raise_or_try:
            return "异常处理"
        if has_string_op:
            return "字符串处理"
        if has_collection_op:
            return "集合操作"
        if has_arithmetic and not has_branch:
            return "数值计算"
        if has_comparison:
            return "逻辑判断"
        return "其他"

    @staticmethod
    def _has_str_constant(node: ast.BinOp) -> bool:
        """判断二元运算任一侧是否包含字符串常量"""
        return any(
            isinstance(side, ast.Constant) and isinstance(side.value, str)
            for side in (node.left, node.right)
        )

    # --------------------------------------------------------
    # 行数统计
    # --------------------------------------------------------
    def _count_lines(self) -> int:
        """统计源码有效行数（不含空行），供步骤40 按 loc 分组使用"""
        return sum(1 for line in self.source_code.strip().splitlines() if line.strip())


# ============================================================
# 自测代码
# ============================================================
if __name__ == "__main__":
    from models.context import FunctionContext

    cases: list[tuple[str, str]] = [
        ("纯计算", '''
def add(a: int, b: int) -> int:
    return a + b
'''),
        ("异常处理", '''
def divide(a: float, b: float) -> float:
    if b == 0:
        raise ValueError("除数不能为零")
    return a / b
'''),
        ("字符串处理", '''
def greet(name: str) -> str:
    return "Hello, " + name.strip().title()
'''),
        ("集合操作", '''
def merge(d1: dict, d2: dict) -> dict:
    result = d1.copy()
    result.update(d2)
    return list(result.values())
'''),
        ("复杂分支", '''
def classify(score: int) -> str:
    if score >= 90 and score <= 100:
        return "A"
    elif score >= 80:
        return "B"
    elif score >= 60:
        return "C"
    elif score >= 40:
        return "D"
    elif score >= 20:
        return "E"
    else:
        return "F"
'''),
    ]

    for label, code in cases:
        calc = ComplexityCalculator(code)
        r = calc.calculate()
        print(
            f"[{label}] 复杂度={r.cyclomatic_complexity}, 等级={r.complexity_level}, "
            f"类型={r.function_type}, 行数={r.line_count}"
        )

    # 回填 FunctionContext 验证
    calc = ComplexityCalculator(cases[1][1])
    ctx = FunctionContext(function_name="divide")
    ctx = calc.fill_context(ctx)
    print(f"\n回填验证: complexity={ctx.cyclomatic_complexity}, level={ctx.complexity_level}")
