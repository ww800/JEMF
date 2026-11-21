"""
配置模块
=====================================
集中管理全局配置项，包括：
- LLM 模型配置（后端类型、模型名、温度、API Key 等）
- 迭代控制参数（最大迭代轮数、收敛阈值）
- 过滤规则开关与阈值
- 文件路径配置（输入源、输出目录）

使用 pydantic 进行数据验证，通过 python-dotenv 从 .env 文件加载环境变量。

.env 示例文件内容（放在项目根目录 llm_test_gen/ 下）：
-----------------------------------------
# 模型配置
LLM_BASE_URL=http://localhost:11434/v1
LLM_API_KEY=ollama
LLM_MODEL_NAME=qwen2.5-coder:3b
LLM_TEMPERATURE=0.2
LLM_MAX_TOKENS=2048
LLM_THINKING_BUDGET=3000
LLM_MAX_TOKEN_BUDGET=8000
LLM_TIMEOUT=60
LLM_ENABLE_RESPONSE_CACHE=true

# 迭代控制
ITER_MAX_EXEC_ROUNDS=5
ITER_MAX_MUTATION_ROUNDS=3
ITER_COVERAGE_THRESHOLD=0.9
ITER_KILL_RATE_THRESHOLD=0.8
ITER_CONSECUTIVE_NO_IMPROVE_LIMIT=2
ITER_MUTATION_CONSECUTIVE_NO_IMPROVE_LIMIT=1
ITER_RANDOM_SEEDS=42,2024,2025

# 路径配置（可覆盖）
LOG_DIR=outputs/logs
LLM_CACHE_DIR=outputs/cache
RUNS_DIR=outputs/runs

# 过滤配置（六级规则各自独立开关，便于消融实验）
FILTER_ENABLE_HALLUCINATION=true
FILTER_RULE1_ENABLED=true
FILTER_RULE2_ENABLED=true
FILTER_RULE3_ENABLED=true
FILTER_RULE4_ENABLED=true
FILTER_RULE5_ENABLED=true
FILTER_RULE6_ENABLED=true
FILTER_H2_ACTION=flag
FILTER_CHECK_FICTIONAL_PATHS=true
FILTER_URL_ALLOW_LOCALHOST=true
FILTER_REDUNDANCY_THRESHOLD=0.8
FILTER_ASSERTION_VALIDITY_CHECK=true

# 联合筛选配置（步骤30～32）
SELECT_ENABLE=true
SELECT_ALPHA=0.4
SELECT_BETA=0.1
SELECT_BUDGET_TOKENS=8000
SELECT_MAX_TESTS=30
-----------------------------------------
"""

from functools import lru_cache
from pathlib import Path
from typing import List

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from config.constants import (
    PROJECT_ROOT,
    EXPERIMENTS_DIR,
    REPORTS_DIR,
    LOGS_DIR,
    CACHE_DIR,
    RUNS_DIR,
    MAX_EXEC_ROUNDS,
    MAX_MUTATION_ROUNDS,
    CONSECUTIVE_NO_IMPROVE,
    MUTATION_NO_IMPROVE,
    MAX_TOKEN_BUDGET,
    RANDOM_SEEDS,
    DEFAULT_TEMPERATURE,
    JOINT_SELECTION_ALPHA,
    JOINT_SELECTION_BETA,
    JOINT_SELECTION_MAX_TESTS,
    HallucinationRule,
)

# 从 .env 文件加载环境变量（项目根目录下）
load_dotenv(PROJECT_ROOT / ".env")


# ============================================================
# 1. 模型配置
# ============================================================
class ModelConfig(BaseModel):
    """LLM 模型配置"""

    base_url: str = Field(
        default="http://localhost:11434/v1",
        description="模型 API 基础地址（Ollama / OpenAI 兼容端点）",
    )
    api_key: str = Field(
        default="ollama",
        description="API 密钥（Ollama 本地默认为 'ollama'）",
    )
    model_name: str = Field(
        default="qwen2.5-coder:3b",
        description="模型名称",
    )
    temperature: float = Field(
        default=DEFAULT_TEMPERATURE,
        ge=0.0,
        le=2.0,
        description="生成温度，越低输出越确定（默认 0.2，与论文口径一致）",
    )
    max_tokens: int = Field(
        default=2048,
        gt=0,
        description="单次生成最大 token 数",
    )
    reasoning_effort: str = Field(
        default="",
        description=(
            "思考深度（MiniMax M3.1-Flash 等思考型模型专用）：low/medium/high/xhigh/max。"
            "空串表示不下发该参数（如豆包/Ollama）。思考不可关闭，档位越低越省 token，"
            "模拟量/找 bug 跑建议 low，正式实验建议 medium 及以上"
        ),
    )
    thinking_budget: int = Field(
        default=3000,
        ge=0,
        description=(
            "推理模型单次调用的思维链 token 预算（默认 3000）；>0 时以 "
            "max_completion_tokens = max_tokens + thinking_budget 下发，"
            "Ark 推理模型会将思维链计入该上限；0 表示不额外限制"
        ),
    )
    thinking_escalation_factor: int = Field(
        default=3,
        ge=1,
        description=(
            "截断升档系数：输出因 finish_reason=length 被截断时，"
            "将思维链预算放大该倍数立即重试一次（默认 3，即 3000→9000）"
        ),
    )
    max_token_budget: int = Field(
        default=MAX_TOKEN_BUDGET,
        gt=0,
        description="单方法 Token 预算（跨轮次累计，耗尽即终止迭代）",
    )
    timeout: int = Field(
        default=300,
        gt=0,
        description="请求超时时间（秒）；本地小模型单次生成常超过 60s，默认放宽",
    )
    call_deadline: int = Field(
        default=300,
        gt=0,
        description=(
            "单次调用墙钟上限（秒）；超过即中断并按失败重试，"
            "防止服务端保持连接但不返回数据导致整批实验挂死"
        ),
    )
    enable_response_cache: bool = Field(
        default=True,
        description="是否启用 LLM 原始响应磁盘缓存（按 prompt 哈希命中即复用）",
    )


# ============================================================
# 2. 迭代控制配置
# ============================================================
class IterationConfig(BaseModel):
    """迭代控制参数"""

    max_exec_rounds: int = Field(
        default=MAX_EXEC_ROUNDS,
        gt=0,
        description="执行反馈最大轮次",
    )
    max_mutation_rounds: int = Field(
        default=MAX_MUTATION_ROUNDS,
        gt=0,
        description="变异反馈最大轮次",
    )
    coverage_threshold: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="覆盖率达标阈值，达到后可提前终止",
    )
    kill_rate_threshold: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="变异杀死率达标阈值",
    )
    consecutive_no_improve_limit: int = Field(
        default=CONSECUTIVE_NO_IMPROVE,
        gt=0,
        description="执行通道连续无提升终止轮次",
    )
    mutation_consecutive_no_improve_limit: int = Field(
        default=MUTATION_NO_IMPROVE,
        gt=0,
        description="变异通道连续无提升终止轮次",
    )
    random_seeds: List[int] = Field(
        default_factory=lambda: list(RANDOM_SEEDS),
        description="固定随机种子列表（多轮重复实验可复现）",
    )


# ============================================================
# 3. 幻觉过滤配置
# ============================================================
class FilterConfig(BaseModel):
    """过滤规则配置"""

    enable_hallucination_filter: bool = Field(
        default=True,
        description="是否启用幻觉过滤",
    )
    hallucination_rules_enabled: List[HallucinationRule] = Field(
        default_factory=lambda: list(HallucinationRule),
        description="启用的幻觉过滤规则列表（默认全部 6 条）",
    )
    # ---- 六条规则各自独立开关（步骤25～29，支持单规则消融） ----
    rule1_enabled: bool = Field(default=True, description="规则1：标识符存在性幻觉（H1）")
    rule2_enabled: bool = Field(default=True, description="规则2：断言有效性幻觉（H2）")
    rule3_enabled: bool = Field(default=True, description="规则3：用例冗余重复幻觉（H3）")
    rule4_enabled: bool = Field(default=True, description="规则4：非法依赖导入幻觉（H1 扩展）")
    rule5_enabled: bool = Field(default=True, description="规则5：异常类型错配幻觉（H2 扩展）")
    rule6_enabled: bool = Field(default=True, description="规则6：虚构资源引用幻觉（H1 扩展）")
    # ---- H2 处理动作（步骤29：默认打标记回流，可选 drop 供消融） ----
    h2_action: str = Field(
        default="flag",
        description="H2 家族处理动作：flag（打'待补强'标记并回流变异通道）/ drop（直接剔除）",
    )
    check_fictional_paths: bool = Field(
        default=True,
        description="规则6 是否实际校验运行环境中路径是否存在（无文件系统访问的环境可关闭）",
    )
    fictional_url_allow_localhost: bool = Field(
        default=True,
        description="规则6 是否放行 localhost/127.0.0.1 等本地服务 URL（默认放行）",
    )
    redundancy_similarity_threshold: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="冗余相似度阈值，超过此值判定为重复用例",
    )
    assertion_validity_check: bool = Field(
        default=True,
        description="是否执行断言有效性检查（同时作为规则2的二级开关）",
    )


# ============================================================
# 3.1 联合筛选配置（步骤30～32，论文 2.5 节）
# ============================================================
class SelectionConfig(BaseModel):
    """覆盖—变异—规模联合筛选参数"""

    enable_joint_selection: bool = Field(
        default=True,
        description="是否启用联合筛选",
    )
    alpha: float = Field(
        default=JOINT_SELECTION_ALPHA,
        ge=0.0,
        le=1.0,
        description="覆盖率权重 α（默认 0.4，4.5 节敏感性实验可扫描）",
    )
    beta: float = Field(
        default=JOINT_SELECTION_BETA,
        ge=0.0,
        le=1.0,
        description="成本惩罚系数 β（默认 0.1）",
    )
    budget_tokens: int = Field(
        default=MAX_TOKEN_BUDGET,
        gt=0,
        description="筛选 Token 预算 B（默认复用单方法预算 8000）",
    )
    max_tests: int = Field(
        default=JOINT_SELECTION_MAX_TESTS,
        gt=0,
        description="最终用例数上限（贪心终止条件之一）",
    )
    kill_preserving: bool = Field(
        default=True,
        description="保杀伤模式：先覆盖候选池能杀死的全部变异体再压覆盖，避免筛选拉低 MS（B8 默认开；关=原贪心，用于‘有/无保杀伤’消融）",
    )


# ============================================================
# 4. 路径配置
# ============================================================
class PathConfig(BaseModel):
    """文件路径配置"""

    project_root: Path = Field(
        default=PROJECT_ROOT,
        description="项目根目录（自动检测）",
    )
    experiments_dir: Path = Field(
        default=EXPERIMENTS_DIR,
        description="实验原始数据输出目录",
    )
    reports_dir: Path = Field(
        default=REPORTS_DIR,
        description="评估报告输出目录",
    )
    logs_dir: Path = Field(
        default=LOGS_DIR,
        description="运行日志输出目录",
    )
    cache_dir: Path = Field(
        default=CACHE_DIR,
        description="LLM 原始响应缓存目录",
    )
    runs_dir: Path = Field(
        default=RUNS_DIR,
        description="实验运行记录目录（步骤8 断点续跑）",
    )


# ============================================================
# 5. 全局 Settings 组合
# ============================================================
class Settings(BaseModel):
    """全局配置组合"""

    model: ModelConfig = Field(default_factory=ModelConfig)
    iteration: IterationConfig = Field(default_factory=IterationConfig)
    filter: FilterConfig = Field(default_factory=FilterConfig)
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    path: PathConfig = Field(default_factory=PathConfig)


# ============================================================
# 6. 单例获取函数（@lru_cache 缓存，全局只初始化一次）
# ============================================================
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    获取全局配置单例。
    首次调用时从环境变量 / .env 文件加载，后续调用直接返回缓存。
    """
    return Settings(
        model=ModelConfig(
            base_url=_env_str("LLM_BASE_URL", "http://localhost:11434/v1"),
            api_key=_env_str("LLM_API_KEY", "ollama"),
            model_name=_env_str("LLM_MODEL_NAME", "qwen2.5-coder:3b"),
            temperature=_env_float("LLM_TEMPERATURE", DEFAULT_TEMPERATURE),
            max_tokens=_env_int("LLM_MAX_TOKENS", 2048),
            reasoning_effort=_env_str("LLM_REASONING_EFFORT", ""),
            thinking_budget=_env_int("LLM_THINKING_BUDGET", 3000),
            thinking_escalation_factor=_env_int("LLM_THINKING_ESCALATION_FACTOR", 3),
            max_token_budget=_env_int("LLM_MAX_TOKEN_BUDGET", MAX_TOKEN_BUDGET),
            timeout=_env_int("LLM_TIMEOUT", 300),
            call_deadline=_env_int("LLM_CALL_DEADLINE", 300),
            enable_response_cache=_env_bool("LLM_ENABLE_RESPONSE_CACHE", True),
        ),
        iteration=IterationConfig(
            max_exec_rounds=_env_int("ITER_MAX_EXEC_ROUNDS", MAX_EXEC_ROUNDS),
            max_mutation_rounds=_env_int("ITER_MAX_MUTATION_ROUNDS", MAX_MUTATION_ROUNDS),
            coverage_threshold=_env_float("ITER_COVERAGE_THRESHOLD", 0.9),
            kill_rate_threshold=_env_float("ITER_KILL_RATE_THRESHOLD", 0.8),
            consecutive_no_improve_limit=_env_int("ITER_CONSECUTIVE_NO_IMPROVE_LIMIT", CONSECUTIVE_NO_IMPROVE),
            mutation_consecutive_no_improve_limit=_env_int("ITER_MUTATION_CONSECUTIVE_NO_IMPROVE_LIMIT", MUTATION_NO_IMPROVE),
            random_seeds=_env_int_list("ITER_RANDOM_SEEDS", RANDOM_SEEDS),
        ),
        filter=FilterConfig(
            enable_hallucination_filter=_env_bool("FILTER_ENABLE_HALLUCINATION", True),
            rule1_enabled=_env_bool("FILTER_RULE1_ENABLED", True),
            rule2_enabled=_env_bool("FILTER_RULE2_ENABLED", True),
            rule3_enabled=_env_bool("FILTER_RULE3_ENABLED", True),
            rule4_enabled=_env_bool("FILTER_RULE4_ENABLED", True),
            rule5_enabled=_env_bool("FILTER_RULE5_ENABLED", True),
            rule6_enabled=_env_bool("FILTER_RULE6_ENABLED", True),
            h2_action=_env_str("FILTER_H2_ACTION", "flag"),
            check_fictional_paths=_env_bool("FILTER_CHECK_FICTIONAL_PATHS", True),
            fictional_url_allow_localhost=_env_bool("FILTER_URL_ALLOW_LOCALHOST", True),
            redundancy_similarity_threshold=_env_float("FILTER_REDUNDANCY_THRESHOLD", 0.8),
            assertion_validity_check=_env_bool("FILTER_ASSERTION_VALIDITY_CHECK", True),
        ),
        selection=SelectionConfig(
            enable_joint_selection=_env_bool("SELECT_ENABLE", True),
            alpha=_env_float("SELECT_ALPHA", JOINT_SELECTION_ALPHA),
            beta=_env_float("SELECT_BETA", JOINT_SELECTION_BETA),
            budget_tokens=_env_int("SELECT_BUDGET_TOKENS", MAX_TOKEN_BUDGET),
            max_tests=_env_int("SELECT_MAX_TESTS", JOINT_SELECTION_MAX_TESTS),
            kill_preserving=_env_bool("SELECT_KILL_PRESERVING", True),
        ),
        path=PathConfig(
            logs_dir=_env_path("LOG_DIR", LOGS_DIR),
            cache_dir=_env_path("LLM_CACHE_DIR", CACHE_DIR),
            runs_dir=_env_path("RUNS_DIR", RUNS_DIR),
        ),
    )


# ============================================================
# 辅助函数：从环境变量读取值并做类型转换
# ============================================================
def _env_str(key: str, default: str) -> str:
    """读取字符串环境变量"""
    import os
    val = os.environ.get(key)
    return val if val is not None else default


def _env_int(key: str, default: int) -> int:
    """读取整数环境变量"""
    import os
    val = os.environ.get(key)
    return int(val) if val is not None else default


def _env_float(key: str, default: float) -> float:
    """读取浮点数环境变量"""
    import os
    val = os.environ.get(key)
    return float(val) if val is not None else default


def _env_bool(key: str, default: bool) -> bool:
    """读取布尔环境变量（true/false/1/0）"""
    import os
    val = os.environ.get(key)
    if val is None:
        return default
    return val.lower() in ("true", "1", "yes", "on")


def _env_path(key: str, default: Path) -> Path:
    """读取路径环境变量"""
    import os
    val = os.environ.get(key)
    return Path(val) if val else default


def _env_int_list(key: str, default: List[int]) -> List[int]:
    """读取逗号分隔的整数列表环境变量，如 '42,2024,2025'"""
    import os
    val = os.environ.get(key)
    if not val:
        return list(default)
    return [int(x.strip()) for x in val.split(",") if x.strip()]


# ============================================================
# 7. 调试函数：打印当前配置
# ============================================================
def print_config() -> None:
    """打印当前配置信息，用于调试"""
    settings = get_settings()
    print("=" * 60)
    print("  LLM Unit Test Generator — 配置信息")
    print("=" * 60)

    print("\n[模型配置]")
    print(f"  base_url:              {settings.model.base_url}")
    print(f"  api_key:               {'***' + settings.model.api_key[-3:] if len(settings.model.api_key) > 3 else '***'}")
    print(f"  model_name:            {settings.model.model_name}")
    print(f"  temperature:           {settings.model.temperature}")
    print(f"  max_tokens:            {settings.model.max_tokens}")
    print(f"  thinking_budget:       {settings.model.thinking_budget}")
    print(f"  thinking_escalation:   x{settings.model.thinking_escalation_factor}")
    print(f"  max_token_budget:      {settings.model.max_token_budget}")
    print(f"  timeout:               {settings.model.timeout}s")
    print(f"  response_cache:        {settings.model.enable_response_cache}")

    print("\n[迭代控制]")
    print(f"  max_exec_rounds:       {settings.iteration.max_exec_rounds}")
    print(f"  max_mutation_rounds:  {settings.iteration.max_mutation_rounds}")
    print(f"  coverage_threshold:    {settings.iteration.coverage_threshold}")
    print(f"  kill_rate_threshold:   {settings.iteration.kill_rate_threshold}")
    print(f"  no_improve_limit:      {settings.iteration.consecutive_no_improve_limit}")
    print(f"  mut_no_improve_limit:  {settings.iteration.mutation_consecutive_no_improve_limit}")
    print(f"  random_seeds:          {settings.iteration.random_seeds}")

    print("\n[过滤配置]")
    print(f"  hallucination_filter:  {settings.filter.enable_hallucination_filter}")
    print(f"  rules_enabled:         {[r.value for r in settings.filter.hallucination_rules_enabled]}")
    print(
        "  rule_switches:         "
        f"r1={settings.filter.rule1_enabled} r2={settings.filter.rule2_enabled} "
        f"r3={settings.filter.rule3_enabled} r4={settings.filter.rule4_enabled} "
        f"r5={settings.filter.rule5_enabled} r6={settings.filter.rule6_enabled}"
    )
    print(f"  h2_action:             {settings.filter.h2_action}")
    print(f"  check_fictional_paths: {settings.filter.check_fictional_paths}")
    print(f"  url_allow_localhost:   {settings.filter.fictional_url_allow_localhost}")
    print(f"  redundancy_threshold:  {settings.filter.redundancy_similarity_threshold}")
    print(f"  assertion_check:       {settings.filter.assertion_validity_check}")

    print("\n[联合筛选配置]")
    print(f"  enable:                {settings.selection.enable_joint_selection}")
    print(f"  alpha:                 {settings.selection.alpha}")
    print(f"  beta:                  {settings.selection.beta}")
    print(f"  budget_tokens:         {settings.selection.budget_tokens}")
    print(f"  max_tests:             {settings.selection.max_tests}")
    print(f"  kill_preserving:       {settings.selection.kill_preserving}")

    print("\n[路径配置]")
    print(f"  project_root:          {settings.path.project_root}")
    print(f"  experiments_dir:       {settings.path.experiments_dir}")
    print(f"  reports_dir:           {settings.path.reports_dir}")
    print(f"  logs_dir:              {settings.path.logs_dir}")
    print(f"  cache_dir:             {settings.path.cache_dir}")
    print(f"  runs_dir:              {settings.path.runs_dir}")

    print("\n" + "=" * 60)
