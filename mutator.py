import ast
import astunparse

class SimpleMutator(ast.NodeTransformer):
    def visit_BinOp(self, node):
        # 二元运算符：+ 替换成 -
        if isinstance(node.op, ast.Add):
            node.op = ast.Sub()
        return self.generic_visit(node)


def mutate_code(source_code: str) -> str:
    tree = ast.parse(source_code)
    mutator = SimpleMutator()
    mutated_tree = mutator.visit(tree)
    ast.fix_missing_locations(mutated_tree)
    return astunparse.unparse(mutated_tree)


if __name__ == "__main__":
    # 读取target.py
    with open("target.py", "r", encoding="utf-8") as f:
        src_code = f.read()

    mutated_result = mutate_code(src_code)
    print("===== 变异后的代码 =====")
    print(mutated_result)
