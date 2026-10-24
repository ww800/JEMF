"""
代码解析模块（步骤9：基础语法解析）
=====================================
基于 Python 标准库 ast 对目标方法做静态解析，提取构建
"代码上下文对象（FunctionContext）"所需的基础信息：

1. 提取目标方法：识别源码中的第一个 ast.FunctionDef 节点
2. 提取函数名与参数列表（含 *args / **kwargs，剔除 self/cls）
3. 统计函数有效代码行数（不含空行）
4. 构建合法符号集合（identifiers）：
   遍历 AST 收集函数名、参数名、局部变量名、属性名、
   调用名、import 引入名、类名、异常类型名 ——
   该集合是后续 hallucination_filter 规则1
   （标识符存在性检查）的直接数据源。

⚠️ 边界说明：本模块只负责步骤9。
   branches / raises / cyclomatic_complexity / complexity_level
   由步骤10、步骤11 分别补充，本模块不填充。
"""

import ast

from models.context import FunctionContext


class CodeParser:
    """
    被测代码静态解析器。

    输入：Python 源码字符串（可包含 import 语句与多个定义）
    输出：FunctionContext（仅填充步骤9的四个字段）
    """

    def __init__(self, source_code: str) -> None:
        """
        初始化解析器并构建 AST。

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
    def parse(self) -> FunctionContext:
        """
        主入口：解析源码，返回 FunctionContext。

        仅填充 function_name / arguments / loc / identifiers 四个字段，
        其余字段（branches / raises / 复杂度）留待步骤10、11。

        异常:
            ValueError: 源码中不存在任何函数定义时抛出
        """
        func_node = self._find_target_function()

        return FunctionContext(
            function_name=func_node.name,
            arguments=self._extract_arguments(func_node),
            loc=self._compute_loc(func_node),
            identifiers=self._extract_identifiers(self.tree),
        )

    # --------------------------------------------------------
    # 步骤9-1：提取目标方法（取第一个 FunctionDef）
    # --------------------------------------------------------
    def _find_target_function(self) -> ast.FunctionDef:
        """
        定位源码中的第一个函数定义节点，作为解析目标。

        返回:
            第一个 ast.FunctionDef 节点

        异常:
            ValueError: 源码中没有函数定义
        """
        for node in self.tree.body:
            if isinstance(node, ast.FunctionDef):
                return node
        # 顶层没找到时，退化为全树搜索（如函数被包在类/条件块里）
        for node in ast.walk(self.tree):
            if isinstance(node, ast.FunctionDef):
                return node
        raise ValueError("源码中不存在函数定义（FunctionDef），无法解析")

    # --------------------------------------------------------
    # 步骤9-2：提取参数列表
    # --------------------------------------------------------
    def _extract_arguments(self, func_node: ast.FunctionDef) -> list[str]:
        """
        提取函数的参数名称列表。

        规则：
        - 按声明顺序收集：位置参数 → 仅关键字参数 → *args → **kwargs
        - 剔除 self / cls（方法参数不属于测试上下文）
        - 变长参数加前缀：*args → "*args"，**kwargs → "**kwargs"
        """
        args = func_node.args
        result: list[str] = []

        # 位置参数（含 posonly）+ 仅关键字参数
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            if arg.arg not in ("self", "cls"):
                result.append(arg.arg)

        # 变长参数
        if args.vararg is not None:
            result.append("*" + args.vararg.arg)
        if args.kwarg is not None:
            result.append("**" + args.kwarg.arg)

        return result

    # --------------------------------------------------------
    # 步骤9-3：统计函数有效代码行数
    # --------------------------------------------------------
    def _compute_loc(self, func_node: ast.FunctionDef) -> int:
        """
        计算目标函数的有效代码行数（LOC）。

        口径：取函数源码区间 [lineno, end_lineno]，剔除空行后按行计数。
        """
        lines = self.source_code.strip().splitlines()
        start = func_node.lineno - 1  # lineno 从 1 开始
        end = func_node.end_lineno or func_node.lineno
        func_lines = lines[start:end]
        return sum(1 for line in func_lines if line.strip())

    # --------------------------------------------------------
    # 步骤9-4：构建合法符号集合（幻觉过滤规则1的数据源）
    # --------------------------------------------------------
    def _extract_identifiers(self, tree: ast.AST) -> set[str]:
        """
        遍历 AST 提取全部合法标识符，去重后放入集合。

        收集范围（必须全量覆盖，漏一个就可能导致幻觉过滤误杀）：
        - 函数定义名（FunctionDef / AsyncFunctionDef）
        - 类定义名（ClassDef）
        - 参数名（ast.arg）
        - 局部变量名与所有 Name 节点 id（覆盖 Assign/AnnAssign/For/With 等目标）
        - 属性访问名（Attribute.attr，如 obj.method → 'method'）
        - 调用的函数名（Call.func 为 Name 时取其 id；
          为 Attribute 时其 attr 已随 Attribute 节点被收集）
        - import 引入的名称（Import / ImportFrom 的 name 与别名 asname）
          ⚠️ 这是变更4的关键：如 `import math`、`from decimal import Decimal`，
          'math' 与 'Decimal' 必须进入集合
        - 异常类型名（Raise 节点中的异常类型，随 Name/Attribute 遍历自然覆盖）

        参数:
            tree: 源码对应的 AST 根节点

        返回:
            去重后的标识符集合
        """
        identifiers: set[str] = set()

        for node in ast.walk(tree):
            # 函数定义名
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                identifiers.add(node.name)

            # 类定义名
            elif isinstance(node, ast.ClassDef):
                identifiers.add(node.name)

            # 参数名
            elif isinstance(node, ast.arg):
                identifiers.add(node.arg)

            # 普通名称节点：覆盖变量赋值目标、调用名（Name 形式）、异常类型名等
            elif isinstance(node, ast.Name):
                identifiers.add(node.id)

            # 属性访问节点：收集 attr 部分（obj.method → 'method'）
            # 调用形式 obj.method() 的函数名也由此覆盖
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)

            # import 语句：模块名 + 别名
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    # `import a.b.c` 取顶层名 'a' 作为可用符号
                    identifiers.add(alias.name.split(".")[0])
                    if alias.asname:
                        identifiers.add(alias.asname)

            # from ... import ...：被导入的名字 + 别名
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        identifiers.add(alias.name)
                    if alias.asname:
                        identifiers.add(alias.asname)

        return identifiers


# ============================================================
# 自测代码
# ============================================================
if __name__ == "__main__":
    test_code = '''
import math
from decimal import Decimal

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

    parser = CodeParser(test_code)
    ctx = parser.parse()

    print(f"函数名: {ctx.function_name}")
    print(f"参数: {ctx.arguments}")
    print(f"行数: {ctx.loc}")
    print(f"标识符数量: {len(ctx.identifiers)}")
    print(f"标识符完整集合: {sorted(ctx.identifiers)}")
    print(f"验证关键标识符:")
    print(f"  'math' in identifiers: {'math' in ctx.identifiers}")
    print(f"  'Decimal' in identifiers: {'Decimal' in ctx.identifiers}")
    print(f"  'ValueError' in identifiers: {'ValueError' in ctx.identifiers}")
    print(f"  'TypeError' in identifiers: {'TypeError' in ctx.identifiers}")
    print(f"  'price' in identifiers: {'price' in ctx.identifiers}")
