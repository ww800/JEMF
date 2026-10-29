"""
自研 AST 变异器（步骤18，变更1）
=====================================
替代 mutmut，使用 ast + astunparse 实现轻量级变异测试。

算子尽量对齐 mutmut：ROR / AOR / CRP / LCR / SDL。

指标（变异杀死率 MS）计算公式不变：
    MS = 被杀死的变异体数 / 总变异体数 × 100%

设计要点：
- 自顶向下遍历 AST，每个节点尝试所有适用的算子
- 表达式类节点（Compare / BinOp / Constant）嵌套在 Assign / Return / If.test 等内部，
  因此对任意节点都要先尝试算子，再递归进入子节点
- 使用 copy.deepcopy 保护原 AST 不被修改
- 等价变异体暂不做人工排除（变更10），MS 按全部生成变异体计算
"""

import ast
import astunparse
import copy
import logging

from config.template_config import get_template_config
from models.result import MutationInfo

logger = logging.getLogger(__name__)


# ============================================================
# 五类变异算子映射表（对齐 mutmut）
# ============================================================

# ROR：关系运算符环替换
ROR_MAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Gt: ast.GtE,       # > → >=
    ast.GtE: ast.Lt,       # >= → <
    ast.Lt: ast.LtE,       # < → <=
    ast.LtE: ast.Eq,       # <= → ==
    ast.Eq: ast.NotEq,     # == → !=
    ast.NotEq: ast.Is,     # != → is
    ast.Is: ast.IsNot,     # is → is not
    ast.IsNot: ast.In,     # is not → in
    ast.In: ast.NotIn,     # in → not in
    ast.NotIn: ast.Gt,     # not in → >（环闭合）
}

# AOR：算术运算符环替换
AOR_MAP: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,      # + → -
    ast.Sub: ast.Mult,     # - → *
    ast.Mult: ast.Div,     # * → /
    ast.Div: ast.Mod,      # / → %
    ast.Mod: ast.Pow,      # % → **
    ast.Pow: ast.Add,      # ** → +（环闭合）
}

# AUGASSIGN 映射（+= → -= 等）
AUGASSIGN_MAP: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Mult,
    ast.Mult: ast.Div,
}


class Mutator:
    """
    基于 AST 的变异器（步骤18）。

    使用示例：

    ```python
    from modules.mutator import Mutator

    mutator = Mutator()
    mutants = mutator.generate_mutants("""
    def divide(a, b):
        if b == 0:
            raise ValueError("不能除以0")
        if a < 0:
            return -(-a / b)
        return a / b
    """)

    for m in mutants:
        print(f"{m.mutant_id} [{m.operator}] L{m.location}: "
              f"{m.original_code!r} → {m.mutated_code!r}")

    # 查询统计
    mutator.get_mutant_count()        # 总变异体数
    mutator.get_operators_used()      # 实际使用的算子类型列表
    ```

    **类级常量（供 mutation_tester 等下游模块复用）**：
    - `ROR_MAP` — 关系运算符环替换表
    - `AOR_MAP` — 算术运算符环替换表
    - `AUGASSIGN_MAP` — 复合赋值替换表
    """

    # 类级常量，下游 mutation_tester 复用
    ROR_MAP = ROR_MAP
    AOR_MAP = AOR_MAP
    AUGASSIGN_MAP = AUGASSIGN_MAP

    def __init__(self) -> None:
        self.config = get_template_config()
        self._mutants: list[MutationInfo] = []
        self._counter: int = 0

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def generate_mutants(self, source_code: str) -> list[MutationInfo]:
        """
        解析源码，遍历 AST，生成所有变异体。

        参数:
            source_code: 被测函数源码字符串（可含多个函数）

        返回:
            list[MutationInfo]：所有生成的变异体，按 mutant_id 排序
            若源码语法错误则返回空列表（不抛异常，静默跳过）
        """
        self._mutants = []
        self._counter = 0

        try:
            tree = ast.parse(source_code.strip())
        except SyntaxError as e:
            logger.warning("Mutator: 源码语法错误，跳过变异生成: %s", e)
            return []

        # 只处理函数定义（顶层 FunctionDef / AsyncFunctionDef）
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._walk_function(node.body)

        # 为稳定输出排序
        self._mutants.sort(key=lambda m: m.mutant_id)
        return self._mutants

    # --------------------------------------------------------
    # AST 遍历（自顶向下，对每个节点尝试算子后递归）
    # --------------------------------------------------------
    def _walk_function(self, body: list[ast.stmt]) -> None:
        """遍历函数体顶层语句列表"""
        for i, node in enumerate(body):
            self._visit_node(node)

    def _visit_node(self, node: ast.AST) -> None:
        """
        访问单个 AST 节点：先尝试适用的变异算子，再递归子节点。

        注意顺序：先算子后递归，避免深层节点被多次访问。
        """
        # ---- 1. 适用的算子 ----

        # ROR：关系运算符替换（Compare 表达式，任意位置嵌套）
        if isinstance(node, ast.Compare):
            self._apply_ror(node)

        # AOR：算术运算符替换（BinOp 表达式，任意位置嵌套）
        elif isinstance(node, ast.BinOp):
            self._apply_aor(node)

        # AUGASSIGN：复合赋值运算符替换（a += b → a -= b）
        elif isinstance(node, ast.AugAssign):
            self._apply_augassign(node)

        # LCR：逻辑条件反转（if / while 的 test 条件）
        if isinstance(node, ast.If):
            self._apply_lcr(node)
        elif isinstance(node, ast.While):
            self._apply_lcr(node)

        # CRP：常量替换（Constant 表达式，任意位置嵌套）
        elif isinstance(node, ast.Constant):
            self._apply_crp(node)

        # SDL：语句删除（Expr 语句 + 函数调用 —— 保守删除）
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            self._apply_sdl(node)

        # ---- 2. 递归进入子节点 ----
        for field_name, field_value in ast.iter_fields(node):
            if isinstance(field_value, list):
                # 语句体列表：逐个递归
                for item in field_value:
                    if isinstance(item, ast.AST):
                        self._visit_node(item)
            elif isinstance(field_value, ast.AST):
                self._visit_node(field_value)

    # --------------------------------------------------------
    # 算子实现：ROR（关系运算符替换）
    # --------------------------------------------------------
    def _apply_ror(self, node: ast.Compare) -> None:
        """
        Compare 节点：可能含多个 op（如 a < b < c → Compare(a, [Lt, Lt], [b, c])）。
        对每个 op 单独做环替换，生成多个变异体。
        """
        for i, op in enumerate(node.ops):
            op_type = type(op)
            if op_type not in ROR_MAP:
                continue

            mutant = copy.deepcopy(node)
            mutant.ops[i] = ROR_MAP[op_type]()

            original = astunparse.unparse(node).strip()
            mutated = astunparse.unparse(mutant).strip()
            if original != mutated:
                self._add_mutant("ROR", node.lineno, original, mutated)

    # --------------------------------------------------------
    # 算子实现：AOR（算术运算符替换）
    # --------------------------------------------------------
    def _apply_aor(self, node: ast.BinOp) -> None:
        """BinOp 节点：op 环替换"""
        op_type = type(node.op)
        if op_type not in AOR_MAP:
            return

        mutant = copy.deepcopy(node)
        mutant.op = AOR_MAP[op_type]()

        original = astunparse.unparse(node).strip()
        mutated = astunparse.unparse(mutant).strip()
        if original != mutated:
            self._add_mutant("AOR", node.lineno, original, mutated)

    # --------------------------------------------------------
    # 算子实现：AUGASSIGN（复合赋值运算符替换）
    # --------------------------------------------------------
    def _apply_augassign(self, node: ast.AugAssign) -> None:
        """a += b → a -= b"""
        op_type = type(node.op)
        if op_type not in AUGASSIGN_MAP:
            return

        mutant = copy.deepcopy(node)
        mutant.op = AUGASSIGN_MAP[op_type]()

        original = astunparse.unparse(node).strip()
        mutated = astunparse.unparse(mutant).strip()
        if original != mutated:
            self._add_mutant("AOR", node.lineno, original, mutated)

    # --------------------------------------------------------
    # 算子实现：LCR（逻辑条件反转）
    # --------------------------------------------------------
    def _apply_lcr(self, node: ast.If | ast.While) -> None:
        """
        if/while 条件反转：用 UnaryOp(Not, test) 包裹原条件。
        原条件 `b == 0` → `not (b == 0)`
        """
        mutant = copy.deepcopy(node)
        mutant.test = ast.UnaryOp(op=ast.Not(), operand=mutant.test)

        original_test = astunparse.unparse(node.test).strip()
        mutated_test = astunparse.unparse(mutant.test).strip()

        if original_test != mutated_test:
            stmt_keyword = "if" if isinstance(node, ast.If) else "while"
            self._add_mutant(
                "LCR",
                node.lineno,
                f"{stmt_keyword} {original_test}",
                f"{stmt_keyword} {mutated_test}",
            )

    # --------------------------------------------------------
    # 算子实现：CRP（常量替换）
    # --------------------------------------------------------
    def _apply_crp(self, node: ast.Constant) -> None:
        """
        常量值变异。
        规则（对齐 mutmut 默认行为）：
        - int:   1→0,-1,2; 0→1,-1; 其他→0,1,原值+1
        - float: 1.0→0.0,-1.0; 0.0→1.0; 其他→0.0,1.0
        - bool:  True↔False
        - str/None/其他: 跳过（避免破坏业务语义）
        """
        original = node.value

        replacements: list[object] = []

        if isinstance(original, bool):
            # bool 优先于 int 判断（isinstance(True, int) 为 True）
            replacements = [not original]

        elif isinstance(original, int):
            if original == 1:
                replacements = [0, -1, 2]
            elif original == 0:
                replacements = [1, -1]
            else:
                replacements = [0, 1, original + 1]

        elif isinstance(original, float):
            if original == 1.0:
                replacements = [0.0, -1.0]
            elif original == 0.0:
                replacements = [1.0]
            else:
                replacements = [0.0, 1.0]

        else:
            # str / None / bytes / Ellipsis 等 —— 跳过
            return

        for rep in replacements:
            mutant = copy.deepcopy(node)
            mutant.value = rep

            orig_str = astunparse.unparse(node).strip()
            mut_str = astunparse.unparse(mutant).strip()
            if orig_str != mut_str:
                self._add_mutant("CRP", node.lineno, orig_str, mut_str)

    # --------------------------------------------------------
    # 算子实现：SDL（语句删除）
    # --------------------------------------------------------
    def _apply_sdl(self, node: ast.Expr) -> None:
        """
        删除语句。保守策略：仅删除「值为函数调用的 Expr 语句」。
        即：`some_func()` 这种表达式语句被替换为 `pass`。

        不删除 Assign、Return、Raise、If、For 等关键语句，
        避免变异体语法错误导致后续 pytest collection 失败。
        """
        original = astunparse.unparse(node).strip()
        # 记录：SDL 的 mutated_code 用 "# [DELETED]" 标记
        self._add_mutant("SDL", node.lineno, original, "# [DELETED]")

    # --------------------------------------------------------
    # 变异体注册
    # --------------------------------------------------------
    def _add_mutant(
        self,
        operator: str,
        lineno: int,
        original: str,
        mutated: str,
    ) -> None:
        """
        注册一个变异体到内部列表。

        参数:
            operator:   算子类型缩写（ROR/AOR/CRP/LCR/SDL）
            lineno:     变异节点所在源文件行号（1-based）
            original:   原始代码片段（人类可读）
            mutated:    变异后代码片段（人类可读）
        """
        self._counter += 1
        mutant_id = f"M{self._counter:03d}"
        location = f"第{lineno}行"

        self._mutants.append(
            MutationInfo(
                mutant_id=mutant_id,
                operator=operator,
                location=location,
                original_code=original,
                mutated_code=mutated,
                is_equivalent=False,      # 变更10：暂不人工排除等价变异体
                kill_status="alive",      # 默认 alive，步骤19/20 执行后更新
            )
        )

    # --------------------------------------------------------
    # 查询接口
    # --------------------------------------------------------
    def get_mutant_count(self) -> int:
        """返回生成的变异体总数"""
        return len(self._mutants)

    def get_operators_used(self) -> list[str]:
        """返回实际使用的算子类型列表（去重，保持首次出现顺序）"""
        seen: set[str] = set()
        ordered: list[str] = []
        for m in self._mutants:
            if m.operator not in seen:
                seen.add(m.operator)
                ordered.append(m.operator)
        return ordered

    def get_mutants_by_operator(self, operator: str) -> list[MutationInfo]:
        """按算子类型筛选变异体"""
        return [m for m in self._mutants if m.operator == operator]
