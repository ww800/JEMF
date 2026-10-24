"""
分支与异常提取模块（步骤10）
=====================================
基于 Python 标准库 ast 遍历目标源码，提取两类结构化信息：

1. 分支节点：If / IfExp / For / While / Try / ExceptHandler / With，
   记录行号、分支类型、条件文本，并标记嵌套关系（父分支行号）。
2. 异常抛出节点：Raise，记录行号、异常类型名、字符串消息。

输出的 ExtractionResult（branches / raises 列表）将被：
- 步骤17（覆盖率定位）消费：定位未覆盖的分支；
- 步骤18-20（变异测试反馈）消费：指导变异体放置与断言补强。

⚠️ 边界说明：本模块独立于 code_parser.py（步骤9产物），
   可被 CodeParser 调用，也可直接被编排器消费。
   圈复杂度计算属于步骤11，本模块不实现。
"""

import ast

import astunparse
from pydantic import BaseModel, Field

from models.context import BranchInfo, RaiseInfo


# ============================================================
# 提取结果封装
# ============================================================
class ExtractionResult(BaseModel):
    """分支与异常提取的结构化结果"""

    branches: list[BranchInfo] = Field(default_factory=list, description="分支节点列表")
    raises: list[RaiseInfo] = Field(default_factory=list, description="异常抛出列表")
    branch_count: int = Field(default=0, description="分支节点总数")
    exception_count: int = Field(default=0, description="异常抛出总数")


# ============================================================
# 提取器
# ============================================================
class BranchExtractor:
    """
    分支与异常提取器。

    输入：Python 源码字符串
    输出：ExtractionResult（branches + raises）
    """

    def __init__(self, source_code: str) -> None:
        """
        初始化并解析 AST。

        参数:
            source_code: 待解析的 Python 源码字符串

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
    def extract(self) -> ExtractionResult:
        """
        提取全部分支与异常信息。

        返回:
            ExtractionResult，源码中无分支/无异常时对应列表为空，不报错
        """
        branches = self._extract_branches()
        raises = self._extract_raises()
        return ExtractionResult(
            branches=branches,
            raises=raises,
            branch_count=len(branches),
            exception_count=len(raises),
        )

    # --------------------------------------------------------
    # 便捷方法
    # --------------------------------------------------------
    def get_branch_conditions(self) -> list[str]:
        """便捷方法：只返回所有分支的条件文本列表（跳过 None）"""
        return [
            b.condition_text
            for b in self._extract_branches()
            if b.condition_text is not None
        ]

    def get_raise_contexts(self) -> list[tuple[int, str, str | None]]:
        """便捷方法：返回 (行号, 异常名, 消息) 三元组列表"""
        return [
            (r.lineno, r.exception_name, r.message_text)
            for r in self._extract_raises()
        ]

    # --------------------------------------------------------
    # 分支提取：递归遍历以记录嵌套关系（父分支行号）
    # --------------------------------------------------------
    def _extract_branches(self) -> list[BranchInfo]:
        """
        提取所有控制流分支节点。

        使用递归遍历维护"父分支行号栈"：进入一个分支节点后，
        其体内的子分支将父行号记入 parent_branch_lineno。
        """
        branches: list[BranchInfo] = []
        # 栈底 None 表示顶层（无父分支）
        self._walk(self.tree.body, None, branches)
        return branches

    def _walk(
        self,
        stmts: list[ast.stmt],
        parent_lineno: int | None,
        branches: list[BranchInfo],
    ) -> None:
        """递归遍历语句列表，识别分支节点并跟踪嵌套。"""
        for stmt in stmts:
            current_lineno = parent_lineno  # 当前节点的父分支

            if isinstance(stmt, ast.If):
                # elif 判定：父节点 orelse 中的 If 为 elif（由调用方标记，
                # 这里通过记录 is_elif 参数的变体处理——简化为统一记 if，
                # elif 的区分在递归 orelse 时完成）
                branches.append(BranchInfo(
                    lineno=stmt.lineno,
                    branch_type="if",
                    condition_text=self._unparse(stmt.test),
                    has_else=bool(stmt.orelse),
                    parent_branch_lineno=current_lineno,
                ))
                # 递归处理 if 体（当前行号成为子节点的父行号）
                self._walk(stmt.body, stmt.lineno, branches)
                # orelse 中的 If 是 elif；其余语句以当前 if 为父分支
                self._walk_orelse(stmt.orelse, stmt.lineno, branches)

            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                condition = (
                    f"{self._unparse(stmt.target)} in {self._unparse(stmt.iter)}"
                )
                branches.append(BranchInfo(
                    lineno=stmt.lineno,
                    branch_type="for",
                    condition_text=condition,
                    has_else=bool(stmt.orelse),
                    parent_branch_lineno=current_lineno,
                ))
                self._walk(stmt.body, stmt.lineno, branches)
                self._walk(stmt.orelse, stmt.lineno, branches)

            elif isinstance(stmt, ast.While):
                branches.append(BranchInfo(
                    lineno=stmt.lineno,
                    branch_type="while",
                    condition_text=self._unparse(stmt.test),
                    has_else=bool(stmt.orelse),
                    parent_branch_lineno=current_lineno,
                ))
                self._walk(stmt.body, stmt.lineno, branches)
                self._walk(stmt.orelse, stmt.lineno, branches)

            elif isinstance(stmt, ast.Try):
                branches.append(BranchInfo(
                    lineno=stmt.lineno,
                    branch_type="try",
                    condition_text=None,
                    parent_branch_lineno=current_lineno,
                ))
                self._walk(stmt.body, stmt.lineno, branches)
                # 每个 except 处理块记为独立分支
                for handler in stmt.handlers:
                    branches.append(BranchInfo(
                        lineno=handler.lineno,
                        branch_type="except",
                        condition_text=(
                            self._unparse(handler.type) if handler.type else None
                        ),
                        parent_branch_lineno=stmt.lineno,
                    ))
                    self._walk(handler.body, handler.lineno, branches)
                # else / finally 块内语句以 try 为父分支
                self._walk(stmt.orelse, stmt.lineno, branches)
                if stmt.finalbody:
                    branches.append(BranchInfo(
                        lineno=stmt.finalbody[0].lineno,
                        branch_type="finally",
                        condition_text=None,
                        parent_branch_lineno=stmt.lineno,
                    ))
                    self._walk(stmt.finalbody, stmt.lineno, branches)

            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                branches.append(BranchInfo(
                    lineno=stmt.lineno,
                    branch_type="with",
                    condition_text=None,
                    parent_branch_lineno=current_lineno,
                ))
                self._walk(stmt.body, stmt.lineno, branches)

            else:
                # 非分支语句：继续深入其子语句（如函数体、表达式内的 IfExp）
                self._walk_nested(stmt, current_lineno, branches)

    def _walk_orelse(
        self,
        orelse: list[ast.stmt],
        if_lineno: int,
        branches: list[BranchInfo],
    ) -> None:
        """处理 if 的 orelse 块：首个语句为 If 时标记为 elif。"""
        for i, stmt in enumerate(orelse):
            if i == 0 and isinstance(stmt, ast.If) and len(orelse) == 1:
                # elif：父 if 的 orelse 中唯一的 If 节点
                branches.append(BranchInfo(
                    lineno=stmt.lineno,
                    branch_type="elif",
                    condition_text=self._unparse(stmt.test),
                    has_else=bool(stmt.orelse),
                    parent_branch_lineno=if_lineno,
                ))
                self._walk(stmt.body, stmt.lineno, branches)
                self._walk_orelse(stmt.orelse, stmt.lineno, branches)
            else:
                self._walk([stmt], if_lineno, branches)

    def _walk_nested(
        self,
        node: ast.AST,
        parent_lineno: int | None,
        branches: list[BranchInfo],
    ) -> None:
        """
        深入非分支语句的子节点：
        - 语句级子语句列表（如函数定义体）继续 _walk
        - 表达式中的 IfExp（三元表达式）记为 ifexp 分支
        """
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                self._walk([child], parent_lineno, branches)
            elif isinstance(child, ast.IfExp):
                branches.append(BranchInfo(
                    lineno=child.lineno,
                    branch_type="ifexp",
                    condition_text=self._unparse(child.test),
                    parent_branch_lineno=parent_lineno,
                ))
            else:
                self._walk_nested(child, parent_lineno, branches)

    # --------------------------------------------------------
    # 异常抛出提取
    # --------------------------------------------------------
    def _extract_raises(self) -> list[RaiseInfo]:
        """
        提取所有 raise 节点。

        - 异常类型名：exc 为 Call 时取其 func（Name.id / Attribute.attr）；
          exc 为 Name / Attribute 时直接提取；裸 raise 记为 "<bare-raise>"
        - 消息文本：exc 为 Call 且第一个参数是字符串常量时提取
        """
        raises: list[RaiseInfo] = []

        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Raise):
                continue

            exc = node.exc
            exception_name = "<bare-raise>"
            message_text: str | None = None

            if isinstance(exc, ast.Call):
                # raise ValueError("msg") 形式
                exception_name = self._extract_exc_name(exc.func)
                if exc.args and isinstance(exc.args[0], ast.Constant):
                    if isinstance(exc.args[0].value, str):
                        message_text = exc.args[0].value
            elif exc is not None:
                # raise err 形式
                exception_name = self._extract_exc_name(exc)

            raises.append(RaiseInfo(
                lineno=node.lineno,
                exception_name=exception_name,
                message_text=message_text,
            ))

        return raises

    @staticmethod
    def _extract_exc_name(node: ast.AST) -> str:
        """从异常表达式中提取异常类型名"""
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return astunparse.unparse(node).strip()

    @staticmethod
    def _unparse(node: ast.AST) -> str:
        """将 AST 节点反解析为源码文本"""
        return astunparse.unparse(node).strip()


# ============================================================
# 自测代码
# ============================================================
if __name__ == "__main__":
    test_code = '''
def calculate_discount(price: float, is_vip: bool, discount_rate: float = 0.1) -> float:
    if price <= 0:
        raise ValueError("Price must be positive")

    if is_vip:
        rate = discount_rate * 0.8
    else:
        rate = discount_rate

    if price > 1000:
        rate += 0.05

    try:
        final = price * (1 - rate)
        rounded = round(final, 2)
        return float(Decimal(str(rounded)))
    except TypeError:
        raise TypeError("Invalid price type")
'''

    extractor = BranchExtractor(test_code)
    result = extractor.extract()

    print(f"分支总数: {result.branch_count}")
    for b in result.branches:
        parent = f", 父分支行={b.parent_branch_lineno}" if b.parent_branch_lineno else ""
        cond = f", 条件={b.condition_text!r}" if b.condition_text else ""
        print(f"  [{b.branch_type}] 行{b.lineno}{cond}{parent}")

    print(f"\n异常总数: {result.exception_count}")
    for r in result.raises:
        msg = f", 消息={r.message_text!r}" if r.message_text else ""
        print(f"  行{r.lineno}: {r.exception_name}{msg}")

    print(f"\n便捷方法 - 分支条件: {extractor.get_branch_conditions()}")
    print(f"便捷方法 - 异常上下文: {extractor.get_raise_contexts()}")
