"""
常量与枚举
=====================================
定义项目中使用的全局常量和枚举类型：
- 系统基本信息
- 测试框架常量
- 迭代控制常量
- 变异测试算子枚举（自研 AST 实现，对齐 mutmut 标准）
- 幻觉过滤六级规则枚举
- 文件路径常量
- 评测集配置
"""

from enum import Enum
from pathlib import Path


# ============================================================
# 1. 系统基本信息
# ============================================================
SYSTEM_NAME: str = "LLM Unit Test Generator"
SYSTEM_VERSION: str = "1.0.0"


# ============================================================
# 2. 测试框架常量
# ============================================================
TEST_FRAMEWORK: str = "pytest"
TEST_FILE_PATTERN: str = "test_*.py"
TEST_FUNC_PATTERN: str = "test_*"


# ============================================================
# 3. 迭代控制常量
# ============================================================
MAX_EXEC_ROUNDS: int = 5          # 执行反馈最大轮次
MAX_MUTATION_ROUNDS: int = 3      # 变异反馈最大轮次
CONSECUTIVE_NO_IMPROVE: int = 2   # 执行通道连续无提升终止轮次
MUTATION_NO_IMPROVE: int = 1       # 变异通道连续无提升终止轮次

# 单方法 Token 预算（步骤3/步骤18：预算耗尽即终止，防止按量付费 API 超支）
MAX_TOKEN_BUDGET: int = 8000

# 固定随机种子列表（步骤3：多轮重复实验的可复现性保障）
RANDOM_SEEDS: list[int] = [42, 2024, 2025]

# 默认生成温度（与论文口径一致）
DEFAULT_TEMPERATURE: float = 0.2


# ============================================================
# 3.1 联合筛选默认参数（步骤30～32，论文 2.5 节口径）
# ============================================================
# 目标函数：max α·|∪cov|/|L| + (1−α)·|∪kill|/|M| − β·Σci·xi/Σci
JOINT_SELECTION_ALPHA: float = 0.4     # 覆盖率权重
JOINT_SELECTION_BETA: float = 0.1      # 成本惩罚系数
JOINT_SELECTION_MAX_TESTS: int = 30    # 用例数上限（贪心终止条件之一）


# ============================================================
# 4. 变异测试算子枚举（对齐 mutmut 标准，自研 AST 实现）
# ============================================================
class MutationOperator(str, Enum):
    """变异算子类型枚举（对齐 mutmut 标准，使用自研 AST 模块实现）"""

    # 二元运算符替换：+ → -, - → +, * → /, / → * 等
    OPERATOR_REPLACEMENT = "operator_replacement"

    # 常量值修改：0 → 1, 1 → 0, True → False, 字符串内容修改等
    CONSTANT_MODIFICATION = "constant_modification"

    # 条件反转：> → <=, < → >=, == → !=, >= → <, <= → > 等
    CONDITION_INVERSION = "condition_inversion"

    # 返回值修改：return None → return True/False, 增减返回值等
    RETURN_VALUE_MODIFICATION = "return_value_modification"


# ============================================================
# 5. 幻觉过滤六级规则枚举
# ============================================================
class HallucinationRule(str, Enum):
    """幻觉过滤规则枚举（六级规则，由低到高依次执行）"""

    # 规则1：标识符存在性——检查测试中引用的函数名/变量名是否在源码中真实存在
    IDENTIFIER_EXISTENCE = "rule1_identifier_existence"

    # 规则2：断言有效性——检查断言语句是否有效（非恒真、非空断言）
    ASSERTION_VALIDITY = "rule2_assertion_validity"

    # 规则3：用例冗余重复——检测测试用例之间是否高度重复或仅参数微调
    CASE_REDUNDANCY = "rule3_case_redundancy"

    # 规则4：非法依赖导入——检查 import 的模块是否真实存在或是否为虚构依赖
    ILLEGAL_IMPORT = "rule4_illegal_import"

    # 规则5：异常类型错配——检查测试中期望的异常类型与源码实际抛出的异常是否匹配
    EXCEPTION_MISMATCH = "rule5_exception_mismatch"

    # 规则6：虚构资源引用——检查测试中引用的文件路径、URL、环境变量等是否为虚构
    FICTIONAL_RESOURCE = "rule6_fictional_resource"


# ============================================================
# 6. 文件路径常量
# ============================================================
# 项目根目录：config/ 的上两级即为项目根目录
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

# 输出层子目录
EXPERIMENTS_DIR: Path = PROJECT_ROOT / "outputs" / "experiments"
REPORTS_DIR: Path = PROJECT_ROOT / "outputs" / "reports"
LOGS_DIR: Path = PROJECT_ROOT / "outputs" / "logs"
CACHE_DIR: Path = PROJECT_ROOT / "outputs" / "cache"      # LLM 原始响应磁盘缓存
RUNS_DIR: Path = PROJECT_ROOT / "outputs" / "runs"        # 实验运行记录（步骤8）


# ============================================================
# 7. 评测集配置
# ============================================================
EVAL_TARGET_METHOD_COUNT: int = 120    # 目标方法总数（100~120 区间取上限）

# 复杂度分层比例
EVAL_SIMPLE_RATIO: float = 0.3         # 简单方法占比 30%
EVAL_MEDIUM_RATIO: float = 0.5         # 中等方法占比 50%
EVAL_COMPLEX_RATIO: float = 0.2        # 复杂方法占比 20%


# ============================================================
# __all__：明确导出所有常量
# ============================================================
__all__ = [
    # 系统基本信息
    "SYSTEM_NAME",
    "SYSTEM_VERSION",
    # 测试框架常量
    "TEST_FRAMEWORK",
    "TEST_FILE_PATTERN",
    "TEST_FUNC_PATTERN",
    # 迭代控制常量
    "MAX_EXEC_ROUNDS",
    "MAX_MUTATION_ROUNDS",
    "CONSECUTIVE_NO_IMPROVE",
    "MUTATION_NO_IMPROVE",
    "MAX_TOKEN_BUDGET",
    "RANDOM_SEEDS",
    "DEFAULT_TEMPERATURE",
    "JOINT_SELECTION_ALPHA",
    "JOINT_SELECTION_BETA",
    "JOINT_SELECTION_MAX_TESTS",
    # 变异测试算子枚举
    "MutationOperator",
    # 幻觉过滤规则枚举
    "HallucinationRule",
    # 文件路径常量
    "PROJECT_ROOT",
    "EXPERIMENTS_DIR",
    "REPORTS_DIR",
    "LOGS_DIR",
    "CACHE_DIR",
    "RUNS_DIR",
    # 评测集配置
    "EVAL_TARGET_METHOD_COUNT",
    "EVAL_SIMPLE_RATIO",
    "EVAL_MEDIUM_RATIO",
    "EVAL_COMPLEX_RATIO",
]
