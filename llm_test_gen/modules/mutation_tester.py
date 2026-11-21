"""
变异结果解析与测试执行器（步骤19）
=====================================
将步骤18 Mutator 生成的变异体逐一注入被测代码，运行 pytest 判断杀死状态，
更新 MutationInfo.kill_status，计算变异杀死率 (MS)。

核心机制：
- 注入策略：AST 级注入（parse → 定位节点 → 应用变异 → astunparse），
  而非字符串行替换，确保语法正确
- 杀死判定：pytest 返回码 1（有失败）= 杀死，返回码 0（全通过）= 存活
- 执行隔离：subprocess 拉起独立 pytest 进程 + 超时防护
  （默认 30s，template_config.mutation_test_timeout_seconds 可配），
  超时按杀死处理（变异测试惯例）；避免死循环/高耗时变异体挂死宿主进程
- MS 计算公式：MS = killed / total × 100%（变更10：不做等价变异体排除；
  抽样开启时 total 为实际执行的抽样数，抽样关闭时即全部变异体）
- 变异体抽样（步骤21）：按比例抽样，默认 30%、最少 20 个，可通过
  template_config.enable_mutation_sampling / mutation_sampling_ratio /
  mutation_sampling_min_count 配置；抽样使用固定种子，保证可复现
- 消融开关：enable_mutation_feedback=False 时直接返回空结果（变更8）
"""

import ast
import astunparse
import copy
import logging
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from typing import Any

try:
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # 延迟报错

from config.template_config import get_template_config
from models.result import MutationInfo, MutationTestSummary
from core.code_sanitize import strip_real_module_target_imports as _strip_real_module_target_imports
from core.subprocess_tree import run_capture as _run_capture
from modules.executor import _module_level_names
from modules.mutator import Mutator

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 变异体并行执行：顶层 worker（必须模块级可 pickle，Windows spawn 要求）
# ---------------------------------------------------------------------------
def _worker_run_one_mutant(
    mutant_dict: dict[str, Any],
    target_code: str,
    test_code: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """
    并行 worker：跑一个变异体。返回 {mutant_id, killed_status}。

    设计说明：
    - 必须是顶层函数（Windows ProcessPoolExecutor spawn 模式不能 pickle 实例方法）
    - 参数全部显式传入（不依赖 self / 模块级 import 副作用）
    - mutant_dict 是 MutationInfo.to_dict() 产物（可 pickle），worker 里重建 MutationInfo
    - 所有异常都回传 error，永远不抛到主进程导致整个 pool 崩溃
    """
    # 延迟导入（子进程隔离环境，显式声明依赖）
    import ast as _ast
    import astunparse as _astunparse
    import os as _os
    import shutil as _shutil
    import subprocess as _subprocess
    import sys as _sys
    import tempfile as _tempfile

    from models.result import MutationInfo as _MI

    mutant = _MI(**mutant_dict)

    # --- 1. AST 级注入（逻辑同 _inject_mutant_ast，内联避免类依赖） ---
    try:
        tree = _ast.parse(target_code)
    except SyntaxError:
        return {"mutant_id": mutant.mutant_id, "killed_status": "error"}

    lineno = _extract_lineno_static(mutant.location)
    injected = _walk_and_mutate_static(tree, lineno, mutant.operator, mutant)
    if injected:
        mutated_source = _astunparse.unparse(tree).strip()
    else:
        # 兜底：字符串替换
        original = mutant.original_code.strip()
        mutated = mutant.mutated_code.strip()
        mutated_source = target_code.replace(original, mutated, 1) if original in target_code else target_code

    # --- 2. 写临时文件 ---
    tmp_dir = _tempfile.mkdtemp(prefix=f"mutant_{mutant.mutant_id}_")
    unique_tag = _os.path.basename(tmp_dir)
    target_file = _os.path.join(tmp_dir, f"target_{unique_tag}.py")
    test_file = _os.path.join(tmp_dir, f"test_{unique_tag}.py")

    try:
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(mutated_source)

        # 测试代码准备（关键！：_prepare_test_code 做 import 重绑定，
        # 确保测试里的被测符号指向变异模块而不是原模块；
        # 串行路径的 _test_single_mutant 里也调了这步，口径必须一致）
        from modules.mutation_tester import MutationTester as _MT
        prepared_test = _MT._prepare_test_code(test_code, target_file)
        with open(test_file, "w", encoding="utf-8") as f:
            f.write(prepared_test)

        # --- 3. 跑 pytest ---
        cmd = [
            _sys.executable, "-m", "pytest",
            "-q", "-x", "--tb=no", "--no-header",
            "-p", "no:warnings", "-p", "no:cacheprovider",
            test_file,
        ]
        try:
            proc = _run_capture(
                cmd, cwd=tmp_dir, timeout=timeout_seconds, text=False,
                # 单变异体超时是正常语义（按杀死计），抓栈只会拖慢吞吐
                label="mutation", capture_evidence=False,
            )
            ret = proc.returncode
        except _subprocess.TimeoutExpired:
            return {"mutant_id": mutant.mutant_id, "killed_status": "killed"}  # 超时按杀死

        if ret == 0:
            return {"mutant_id": mutant.mutant_id, "killed_status": "alive"}
        if ret == 1:
            return {"mutant_id": mutant.mutant_id, "killed_status": "killed"}
        # ret >= 2 是 collection/内部错误
        return {"mutant_id": mutant.mutant_id, "killed_status": "error"}
    except Exception as exc:  # noqa: BLE001
        return {"mutant_id": mutant.mutant_id, "killed_status": "error", "_err": str(exc)[:80]}
    finally:
        try:
            _shutil.rmtree(tmp_dir)
        except Exception:
            pass


def _shutdown_pool(pool: ProcessPoolExecutor, grace_seconds: float = 2.0) -> None:
    """
    有界关闭进程池（bug #21）。

    ``with ProcessPoolExecutor(...)`` 退出时会 ``shutdown(wait=True)`` → join 全部
    worker；只要有一个 worker 卡在子进程/系统调用里不出来，这个 join 就永不返回，
    整个样本、进而整批实验静默挂起（2026-11-18 看门狗实锤：
    ``mutation_tester.py:434 __exit__`` → ``process.py:568 _join_executor_internals``）。

    因此改为：不等待 → 主动 terminate → 短超时收尸 → 仍活着就 kill。
    变异体执行是"一次性任务"，杀掉不会影响已收集到的结果。
    """
    procs = []
    try:
        procs = list(getattr(pool, "_processes", {}).values())
    except Exception:  # noqa: BLE001
        procs = []
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001
        pass
    for proc in procs:
        try:
            if proc.is_alive():
                proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    for proc in procs:
        try:
            proc.join(timeout=grace_seconds)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1)
        except Exception:  # noqa: BLE001
            pass


def _extract_lineno_static(location: str) -> int:
    import re as _re
    m = _re.search(r"第(\d+)行", location)
    return int(m.group(1)) if m else -1


def _walk_and_mutate_static(tree, lineno: int, operator: str, mutant) -> bool:
    """worker 侧精简版 AST 变异（不依赖 MutationTester 实例）"""
    import ast as _ast
    import astunparse as _astunparse

    def _match_op(node, op: str) -> bool:
        if op == "ROR": return isinstance(node, _ast.Compare)
        if op == "AOR": return isinstance(node, (_ast.BinOp, _ast.AugAssign))
        if op == "CRP": return isinstance(node, _ast.Constant)
        if op == "LCR": return isinstance(node, (_ast.If, _ast.While))
        if op == "SDL": return isinstance(node, _ast.Expr) and isinstance(getattr(node, "value", None), _ast.Call)
        return False

    for node in _ast.walk(tree):
        if not _match_op(node, operator): continue
        if getattr(node, "lineno", -1) != lineno: continue
        try:
            nu = _astunparse.unparse(node).strip()
        except Exception:
            continue

        if operator == "LCR":
            orig = mutant.original_code.strip()
            if orig.startswith("if "): orig = orig[3:].strip()
            elif orig.startswith("while "): orig = orig[6:].strip()
            tu = _astunparse.unparse(node.test).strip()
            if tu != orig: continue
            node.test = _ast.UnaryOp(op=_ast.Not(), operand=node.test)
            return True

        if operator == "SDL":
            parent_body, idx = _find_parent_static(tree, node)
            if parent_body is not None and idx >= 0:
                parent_body[idx] = _ast.Pass()
                return True
            continue

        if nu != mutant.original_code.strip(): continue

        # 应用变异
        import copy as _copy
        if operator == "ROR" and isinstance(node, _ast.Compare):
            from modules.mutator import Mutator as _Mut
            for i, op in enumerate(node.ops):
                if type(op) not in _Mut.ROR_MAP: continue
                cand = _copy.deepcopy(node)
                cand.ops[i] = _Mut.ROR_MAP[type(op)]()
                if _astunparse.unparse(cand).strip() == mutant.mutated_code.strip():
                    node.ops[i] = _Mut.ROR_MAP[type(op)]()
                    return True
        if operator == "AOR" and isinstance(node, (_ast.BinOp, _ast.AugAssign)):
            from modules.mutator import Mutator as _Mut
            if isinstance(node, _ast.BinOp) and type(node.op) in _Mut.AOR_MAP:
                node.op = _Mut.AOR_MAP[type(node.op)]()
            elif isinstance(node, _ast.AugAssign) and type(node.op) in _Mut.AUGASSIGN_MAP:
                node.op = _Mut.AUGASSIGN_MAP[type(node.op)]()
            return True
        if operator == "CRP" and isinstance(node, _ast.Constant):
            try:
                node.value = eval(mutant.mutated_code.strip())
                return True
            except Exception:
                pass
    return False


def _find_parent_static(tree, target):
    import ast as _ast
    for node in _ast.walk(tree):
        for fname, fval in _ast.iter_fields(node):
            if isinstance(fval, list):
                for i, item in enumerate(fval):
                    if item is target:
                        return fval, i
    return None, -1


class MutationTester:
    """
    变异测试执行器：注入变异体 → 运行测试 → 判断杀死状态。

    使用示例：

    ```python
    from modules.mutator import Mutator
    from modules.mutation_tester import MutationTester

    # 1. 生成变异体
    mutator = Mutator()
    mutants = mutator.generate_mutants(target_code)

    # 2. 执行变异测试
    tester = MutationTester()
    summary = tester.run(target_code, test_code, mutants)

    print(f"MS = {summary.mutation_score:.1f}%")
    print(f"killed={summary.killed_count}, survived={summary.survived_count}, errors={summary.error_count}")

    # 3. 格式化存活变异体供步骤20消费
    survived = tester.format_for_feedback(summary)
    ```
    """

    def __init__(self, enable_mutation: bool | None = None) -> None:
        """
        初始化变异测试执行器。

        参数:
            enable_mutation: True=启用变异测试, False=禁用(变更8消融开关),
                None=从 template_config.enable_mutation_feedback 读取（默认）
        """
        if pytest is None:
            raise ImportError("pytest 未安装，请运行 `pip install pytest`")

        self.config = get_template_config()
        if enable_mutation is not None:
            self._enabled: bool = enable_mutation
        else:
            self._enabled = self.config.enable_mutation_feedback
        # 单变异体执行超时（秒），SUP-2 修复：防死循环/高耗时变异体挂死实验
        self._timeout_seconds: int = self.config.mutation_test_timeout_seconds

        # 步骤21：变异体抽样配置（控制大函数上的实验成本）
        self._sampling_enabled: bool = self.config.enable_mutation_sampling
        self._sampling_ratio: float = self.config.mutation_sampling_ratio
        self._sampling_min_count: int = self.config.mutation_sampling_min_count

    # --------------------------------------------------------
    # 并发决策
    # --------------------------------------------------------
    @staticmethod
    def _parallel_deadline(mutant_count: int, workers: int) -> float:
        """
        变异体并行的总时间预算（秒）。

        思路：每个变异体最多烧 ``_timeout_seconds``；按 workers 摊平后加余量，
        留出进程启动/收尸开销。目的不是精确，而是"绝不无限等"。
        可用 MUTATION_TOTAL_TIMEOUT 覆盖（0 表示不设上限，退回旧行为）。
        """
        override = os.environ.get("MUTATION_TOTAL_TIMEOUT")
        if override:
            try:
                value = float(override)
                if value <= 0:
                    return float("inf")
                return value
            except ValueError:
                pass
        per_wave = math.ceil(mutant_count / max(1, workers))
        return per_wave * 60.0 + 180.0

    @staticmethod
    def _decide_workers(mutant_count: int) -> int:
        """
        三层守卫决定并行 worker 数：

        层1: 不超过 cpu_count - 1（留1核给主进程）
        层2: Windows spawn 开销是 Linux fork 的 2 倍 → Windows 强制 ÷2
        层3: 内存守卫 —— psutil 检测已用内存 > 90% → 自动降为 1
        层4: 环境变量 MUTATION_PARALLEL_WORKERS 可覆盖
        层5: 变异体 < 4 时不并行（启动进程开销 > 收益）
        """
        # 层5: 太少就不并
        if mutant_count < 4:
            return 1

        # 层1: cpu - 1
        cpu = os.cpu_count() or 4
        workers = cpu - 1

        # 层4: 环境变量覆盖
        override = os.getenv("MUTATION_PARALLEL_WORKERS")
        if override:
            try:
                workers = min(workers, max(1, int(override)))
            except ValueError:
                pass

        # 层2: Windows spawn 降半
        if sys.platform == "win32":
            workers = max(1, workers // 2)

        # 层3: 内存守卫（psutil 可选）
        try:
            import psutil  # type: ignore
            mem_pct = psutil.virtual_memory().percent
            if mem_pct > 90:
                workers = 1
            elif mem_pct > 80:
                workers = max(1, workers // 2)
        except ImportError:
            pass

        # 变异体数不能超过 workers（不然白开空进程）
        workers = min(workers, mutant_count)
        return workers if workers >= 2 else 1

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def run(
        self,
        target_code: str,
        test_code: str,
        mutants: list[MutationInfo] | None = None,
        seed: int | None = None,
    ) -> MutationTestSummary:
        """
        核心方法：执行变异测试。

        参数:
            target_code: 被测函数源码
            test_code: 测试代码
            mutants: 步骤18 Mutator 生成的变异体列表。
                若为 None，内部自动调用 Mutator.generate_mutants() 生成。
            seed: 抽样随机种子，None 时取 IterationConfig.random_seeds[0]

        返回:
            MutationTestSummary：包含每个变异体的 kill_status 更新结果 + 汇总统计
        """
        start_time = time.time()

        # === 变更8：消融实验开关关闭时，直接返回空结果 ===
        if not self._enabled:
            logger.info("MutationTester: enable_mutation_feedback=False，跳过变异测试（变更8消融开关）")
            return MutationTestSummary(
                total_mutants=0,
                killed_count=0,
                survived_count=0,
                error_count=0,
                mutation_score=0.0,
                results=[],
                execution_time_ms=round((time.time() - start_time) * 1000, 2),
            )

        # === 未传 mutants，内部生成 ===
        if mutants is None:
            mutants = Mutator().generate_mutants(target_code)

        if not mutants:
            return MutationTestSummary(
                total_mutants=0,
                killed_count=0,
                survived_count=0,
                error_count=0,
                mutation_score=0.0,
                results=[],
                execution_time_ms=round((time.time() - start_time) * 1000, 2),
            )

        # === 步骤21：变异体抽样（固定种子，保证可复现） ===
        full_mutant_count = len(mutants)
        sampling_enabled = False
        if self._sampling_enabled and full_mutant_count > self._sampling_min_count:
            try:
                from config.config import get_settings
                default_seed = get_settings().iteration.random_seeds[0]
            except Exception:
                default_seed = 42
            actual_seed = seed if seed is not None else default_seed
            target_count = max(
                self._sampling_min_count,
                math.ceil(full_mutant_count * self._sampling_ratio),
            )
            target_count = min(target_count, full_mutant_count)
            picked_indices = sorted(
                random.Random(actual_seed).sample(range(full_mutant_count), target_count)
            )
            mutants = [mutants[i] for i in picked_indices]
            sampling_enabled = True
            logger.info(
                "MutationTester: 抽样执行 %d/%d 个变异体（ratio=%.0f%%, min=%d, seed=%s）",
                target_count, full_mutant_count, self._sampling_ratio * 100,
                self._sampling_min_count, actual_seed,
            )

        # === 逐变异体测试（并行 + 回退串行） ===
        results: list[MutationInfo] = []
        killed_count = 0
        survived_count = 0
        error_count = 0

        target_code = target_code.strip()
        test_code = test_code.strip()

        workers = self._decide_workers(len(mutants))
        logger.info(
            "MutationTester: %d 个变异体, workers=%d (platform=%s, cpu=%d)",
            len(mutants), workers, sys.platform, os.cpu_count() or 0,
        )

        # --- 并行路径 ---
        if workers >= 2:
            mutant_by_id = {m.mutant_id: m for m in mutants}
            mutant_dicts = [m.model_dump() for m in mutants]

            parallel_ok = True
            try:
                pool = ProcessPoolExecutor(max_workers=workers)
                try:
                    future_map = {
                        pool.submit(
                            _worker_run_one_mutant, md, target_code, test_code, self._timeout_seconds
                        ): md["mutant_id"]
                        for md in mutant_dicts
                    }
                    # 总预算：单个变异体的超时 × 轮数 + 余量。
                    # 没有总预算时，只要有一个 worker 卡住，as_completed 就永远等下去
                    # （2026-11-18 实测整批静默挂起 15 分钟以上）。
                    deadline = time.monotonic() + self._parallel_deadline(len(mutants), workers)
                    pending = set(future_map)
                    while pending:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            logger.warning(
                                "MutationTester: 变异执行总预算耗尽，%d 个变异体未测（记 error）",
                                len(pending),
                            )
                            break
                        done, pending = wait(
                            pending,
                            timeout=min(30.0, remaining),
                            return_when=FIRST_COMPLETED,
                        )
                        for future in done:
                            mid = future_map[future]
                            try:
                                outcome = future.result()
                            except Exception as exc:  # noqa: BLE001 — worker 顶层兜底后仍抛才算真崩
                                logger.warning("MutationTester: worker 进程崩了 %s: %s", mid, exc)
                                outcome = {"mutant_id": mid, "killed_status": "error"}
                            status = outcome["killed_status"]
                            m = mutant_by_id[mid]
                            m.kill_status = status
                            if status == "killed":
                                killed_count += 1
                            elif status == "alive":
                                survived_count += 1
                            else:
                                error_count += 1
                            results.append(m)
                    # 预算耗尽仍未返回的变异体：显式记 error，避免 results 缺项
                    for future in pending:
                        mid = future_map[future]
                        if mid in {m.mutant_id for m in results}:
                            continue
                        m = mutant_by_id[mid]
                        m.kill_status = "error"
                        error_count += 1
                        results.append(m)
                finally:
                    _shutdown_pool(pool)
            except Exception as exc:  # noqa: BLE001 — 并行层整体炸了，回退串行
                logger.warning(
                    "MutationTester: ProcessPoolExecutor 启动失败（%s），回退串行", exc,
                )
                parallel_ok = False

            if parallel_ok:
                # 按原始顺序排好（as_completed 返回顺序不定）
                order = {m.mutant_id: i for i, m in enumerate(mutants)}
                results.sort(key=lambda m: order.get(m.mutant_id, 999))

        # --- 串行路径（workers==1 或并行回退） ---
        if workers == 1 or (workers >= 2 and not parallel_ok):
            for mutant in mutants:
                try:
                    is_killed = self._test_single_mutant(mutant, target_code, test_code)
                    if is_killed:
                        mutant.kill_status = "killed"
                        killed_count += 1
                    else:
                        mutant.kill_status = "alive"
                        survived_count += 1
                except Exception as e:
                    logger.warning(
                        "MutationTester: 变异体 %s 执行出错: %s", mutant.mutant_id, e
                    )
                    mutant.kill_status = "error"
                    error_count += 1
                results.append(mutant)

        # === 计算 MS ===
        # 口径说明：MS = killed / 本次实际执行数 × 100%，不排除等价变异体；
        # 抽样开启时 total 为抽样数，抽样关闭时即为全部变异体。
        total = len(results)
        ms = (killed_count / total * 100.0) if total > 0 else 0.0

        return MutationTestSummary(
            total_mutants=total,
            killed_count=killed_count,
            survived_count=survived_count,
            error_count=error_count,
            mutation_score=round(ms, 2),
            results=results,
            execution_time_ms=round((time.time() - start_time) * 1000, 2),
            sampling_enabled=sampling_enabled,
            full_mutant_count=full_mutant_count,
        )

    # --------------------------------------------------------
    # 单变异体测试：注入 → 写临时文件 → 跑 pytest → 判定
    # --------------------------------------------------------
    def _test_single_mutant(
        self,
        mutant: MutationInfo,
        target_code: str,
        test_code: str,
    ) -> bool:
        """
        测试单个变异体。

        返回:
            True  = 被杀死（pytest 返回码 1，有测试失败）
            False = 存活（pytest 返回码 0，全部测试通过）

        异常:
            变异体注入失败 / pytest collection 错误（返回码 ≥ 2）→ 向上抛，
            由 run() 捕获并计入 error_count。
        """
        # 1. AST 级注入
        mutated_source = self._inject_mutant_ast(mutant, target_code)

        # 2. 写入临时文件（唯一文件名，避免 import 冲突）
        tmp_dir = tempfile.mkdtemp(prefix=f"mutant_{mutant.mutant_id}_")
        unique_tag = os.path.basename(tmp_dir)
        target_file = os.path.join(tmp_dir, f"target_{unique_tag}.py")
        test_file = os.path.join(tmp_dir, f"test_{unique_tag}.py")

        try:
            with open(target_file, "w", encoding="utf-8") as f:
                f.write(mutated_source)

            with open(test_file, "w", encoding="utf-8") as f:
                f.write(self._prepare_test_code(test_code, target_file))

            # 3. 运行 pytest（subprocess 隔离 + 超时防护）
            # 变异体可能引入死循环/高耗时，同进程 pytest.main 会挂死整个实验；
            # 统一为与 TestRunner 一致的 subprocess 风格（SUP-2 修复）
            cmd = [
                sys.executable, "-m", "pytest",
                # -x：出现首个失败即停止。变异测试只需判定"是否被杀死"，
                # 不必跑完剩余用例；可显著缩短 61 条人工用例等大用例集的耗时。
                "-q", "-x", "--tb=no", "--no-header", "-p", "no:warnings",
                "-p", "no:cacheprovider",
                test_file,
            ]
            try:
                proc = _run_capture(
                    cmd,
                    cwd=tmp_dir,
                    timeout=self._timeout_seconds,
                    text=False,  # 只取返回码，不解析输出（bytes 避免编码问题）
                    label="mutation",
                    capture_evidence=False,
                )
                ret = proc.returncode
            except subprocess.TimeoutExpired:
                logger.warning(
                    "MutationTester: 变异体 %s 执行超时（>%ds），按杀死处理",
                    mutant.mutant_id, self._timeout_seconds,
                )
                return True  # 超时 = 测试未能通过 → 记为杀死（变异测试惯例）
            # pytest 返回码：0=全通过, 1=有失败, ≥2=collection/内部错误
            if ret == 0:
                return False  # 测试全过 → 变异体存活
            if ret == 1:
                return True  # 有测试失败 → 变异体被杀死
            # ret ≥ 2：pytest collection error / internal error
            raise RuntimeError(f"pytest 返回码 {ret}（collection 或内部错误）")
        finally:
            # 清理临时目录
            try:
                shutil.rmtree(tmp_dir)
            except Exception:
                pass

    # --------------------------------------------------------
    # 变异体注入核心：AST 级（不是字符串行替换）
    # --------------------------------------------------------
    def _inject_mutant_ast(
        self, mutant: MutationInfo, target_code: str
    ) -> str:
        """
        用 AST 级方式注入变异体，保证语法正确。

        策略：
        1. 解析 target_code → tree
        2. 遍历 tree 找到与 mutant 匹配的 AST 节点
           （匹配条件：lineno + operator 类型 + astunparse 后的 original_code 一致）
        3. 对该节点应用对应算子的变异操作（复用 Mutator 的映射表）
        4. astunparse(tree) → 返回完整变异后源码字符串

        找不到匹配节点时，回退到字符串替换（兜底）。
        """
        try:
            tree = ast.parse(target_code)
        except SyntaxError:
            logger.warning("MutationTester: target_code 语法错误，回退到原始代码")
            return target_code

        # 解析行号
        lineno = self._extract_lineno(mutant.location)
        operator = mutant.operator

        # 在 tree 中找匹配节点并应用变异
        injected = self._walk_and_mutate(tree, lineno, operator, mutant)
        if injected:
            # 修复缩进（astunparse 可能丢失顶层缩进）
            return astunparse.unparse(tree).strip()

        # === AST 注入失败，回退：字符串子串替换 ===
        logger.debug(
            "MutationTester: AST 注入未找到匹配节点，回退字符串替换 (%s %s)",
            mutant.mutant_id, mutant.original_code[:40],
        )
        return self._fallback_string_replace(mutant, target_code)

    def _walk_and_mutate(
        self, tree: ast.Module, lineno: int, operator: str, mutant: MutationInfo
    ) -> bool:
        """
        遍历 AST，找到匹配 mutant 的节点并就地变异。
        返回 True 表示成功注入，False 表示未找到匹配节点。
        """
        for node in ast.walk(tree):
            # 先做粗过滤：行号匹配 + 类型匹配
            if not self._node_matches_operator(node, operator):
                continue
            if getattr(node, "lineno", -1) != lineno:
                continue

            # 再做精确过滤：astunparse(node).strip() == mutant.original_code
            try:
                node_unparsed = astunparse.unparse(node).strip()
            except Exception:
                continue

            # LCR 的 mutant.original_code 含 "if " 或 "while " 前缀，
            # 但我们要匹配的是 node.test（条件表达式本身）
            if operator == "LCR":
                # mutant.original_code 形如 "if (b == 0)" 或 "while True"
                # 提取条件部分（去 if/while 前缀）
                prefix_stripped = node_unparsed
                orig_str = mutant.original_code.strip()
                if orig_str.startswith("if "):
                    orig_str = orig_str[3:].strip()
                elif orig_str.startswith("while "):
                    orig_str = orig_str[6:].strip()

                # 这里 node 是 If/While 语句本身，不是 test 表达式
                # 所以我们比较的是 astunparse(node.test)
                test_unparsed = astunparse.unparse(node.test).strip()
                if test_unparsed != orig_str:
                    continue

                # 应用 LCR：test → not (test)
                node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
                return True

            # SDL：parent body 替换为 Pass
            if operator == "SDL":
                # node 是 Expr 语句，需要找到它的 parent body
                parent_body, idx = self._find_parent_body(tree, node)
                if parent_body is not None and idx >= 0:
                    parent_body[idx] = ast.Pass()
                    return True
                continue

            # ROR / AOR / CRP：比较 node 的 astunparse 输出
            if node_unparsed != mutant.original_code.strip():
                continue

            # === 命中！应用变异 ===
            if operator == "ROR" and isinstance(node, ast.Compare):
                self._apply_ror_to_node(node, mutant)
                return True
            if operator == "AOR" and isinstance(node, (ast.BinOp, ast.AugAssign)):
                self._apply_aor_to_node(node)
                return True
            if operator == "CRP" and isinstance(node, ast.Constant):
                self._apply_crp_to_node(node, mutant)
                return True

        return False

    @staticmethod
    def _node_matches_operator(node: ast.AST, operator: str) -> bool:
        """粗过滤：节点类型是否可能被该算子命中"""
        if operator == "ROR":
            return isinstance(node, ast.Compare)
        if operator == "AOR":
            return isinstance(node, (ast.BinOp, ast.AugAssign))
        if operator == "CRP":
            return isinstance(node, ast.Constant)
        if operator == "LCR":
            return isinstance(node, (ast.If, ast.While))
        if operator == "SDL":
            return (
                isinstance(node, ast.Expr)
                and isinstance(getattr(node, "value", None), ast.Call)
            )
        return False

    # --------------------------------------------------------
    # 具体变异应用（复用 Mutator 的映射表）
    # --------------------------------------------------------
    @staticmethod
    def _apply_ror_to_node(node: ast.Compare, mutant: MutationInfo) -> None:
        """
        ROR：找到 original_code 对应的 op 索引，环替换成 mutated_code 的 op。
        用 astunparse.deepcopy 避免修改原树（虽然 walk_and_mutate 不做 deepcopy，
        但这里只改这一处）。
        """
        import copy as _copy
        import astunparse  # noqa: F401  # type: ignore

        original_target = mutant.original_code.strip()
        # 逐个尝试替换哪个 op 能生成 mutant.mutated_code
        from modules.mutator import Mutator as _Mut

        for i, op in enumerate(node.ops):
            op_type = type(op)
            if op_type not in _Mut.ROR_MAP:
                continue
            candidate = _copy.deepcopy(node)
            candidate.ops[i] = _Mut.ROR_MAP[op_type]()
            if astunparse.unparse(candidate).strip() == mutant.mutated_code.strip():
                # 找到了！替换原 node 的该 op
                node.ops[i] = _Mut.ROR_MAP[op_type]()
                return

    @staticmethod
    def _apply_aor_to_node(node: ast.BinOp | ast.AugAssign) -> None:
        """AOR / AUGASSIGN：op 环替换"""
        from modules.mutator import Mutator as _Mut

        if isinstance(node, ast.BinOp):
            if type(node.op) in _Mut.AOR_MAP:
                node.op = _Mut.AOR_MAP[type(node.op)]()
        elif isinstance(node, ast.AugAssign):
            if type(node.op) in _Mut.AUGASSIGN_MAP:
                node.op = _Mut.AUGASSIGN_MAP[type(node.op)]()

    @staticmethod
    def _apply_crp_to_node(node: ast.Constant, mutant: MutationInfo) -> None:
        """CRP：直接用 mutated_code 解析出常量值"""
        mutated_str = mutant.mutated_code.strip()
        # 用 eval 安全地求值 Python 字面量（mutated_code 是 astunparse 产物，
        # 只含 Python 字面量）
        try:
            node.value = eval(mutated_str)
        except (SyntaxError, ValueError):
            # eval 失败，保留原值（标记出错）
            logger.warning("MutationTester: CRP eval 失败: %s", mutated_str)

    # --------------------------------------------------------
    # AST 辅助函数
    # --------------------------------------------------------
    @staticmethod
    def _find_parent_body(
        tree: ast.Module, target: ast.AST
    ) -> tuple[list[ast.stmt] | None, int]:
        """
        从 tree 出发找到 target 所在的 parent body 列表和它的索引。
        用于 SDL 语句删除。
        """
        for node in ast.walk(tree):
            for field_name, field_value in ast.iter_fields(node):
                if isinstance(field_value, list):
                    for i, item in enumerate(field_value):
                        if item is target:
                            return field_value, i
        return None, -1

    @staticmethod
    def _extract_lineno(location: str) -> int:
        """从 location 字符串提取行号，如 '第3行' → 3"""
        match = re.search(r"第(\d+)行", location)
        if match:
            return int(match.group(1))
        return -1

    @staticmethod
    def _fallback_string_replace(mutant: MutationInfo, source: str) -> str:
        """AST 注入失败时的兜底：子串替换"""
        original = mutant.original_code.strip()
        mutated = mutant.mutated_code.strip()

        if not original:
            return source

        if original in source:
            return source.replace(original, mutated, 1)

        # 大小写/空白宽松匹配
        lines = source.split("\n")
        for i, line in enumerate(lines):
            if original in line:
                lines[i] = line.replace(original, mutated, 1)
                return "\n".join(lines)

        return source  # 彻底失败：返回原代码（变异体不会被杀死）

    # --------------------------------------------------------
    # 测试代码准备（同步骤17逻辑）
    # --------------------------------------------------------
    @staticmethod
    def _prepare_test_code(test_code: str, target_file: str) -> str:
        """
        确保测试代码执行的是"变异后的被测模块"而不是原模块。

        生成测试常写成 `from <真实模块> import <被测函数>`；若只在本文件顶部
        `from target_xxx import ...`，测试里后续的真实模块 import 会把名字重新
        绑定回原实现，导致变异体永远存活（MS 恒为 0）。
        因此这里把测试里对真实模块的 import 重定向到变异模块：
        先把变异模块注册进 sys.modules，再同步父包的属性。
        """
        target_name = Path(target_file).stem
        lines = test_code.strip().split("\n")

        if any("import" in ln and target_name in ln for ln in lines):
            return test_code

        mutant_names = _module_level_names(target_file)
        # 与 TestRunner / CoverageAnalyzer 同口径：剥离"从真实模块 import 被测符号"
        # 的语句。否则 LLM 写错的模块路径（如 sqlparse.grouping）会在 pytest 收集期
        # ModuleNotFoundError → 所有变异体 error → MS 恒为 0。被测符号由下方
        # `from target_xxx import ...` 与 rebind 统一提供，无需真实模块 import。
        test_code = _strip_real_module_target_imports(
            test_code, set(mutant_names), target_name
        )
        try:
            tree = ast.parse(test_code)
        except SyntaxError:
            return (
                f"import sys\nsys.path.insert(0, '.')\n"
                f"from {target_name} import *\n{test_code}"
            )

        called_funcs: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                called_funcs.add(node.func.id)
        # 只导入被测模块真正定义的名字，避免把 set()/list() 等内置函数当模块符号
        # 导入而触发 ImportError（B3 的 Pynguin 用例会直接调用内置函数）
        named_funcs = sorted(called_funcs & mutant_names)

        # 找出测试中引用被测符号的真实模块 import，并在测试代码之后只把
        # "被测符号"重新绑定到变异模块；不能整体替换 sys.modules，否则测试里
        # 同时 import 的同模块常量（如 dateutil.easter.EASTER_JULIAN）会 ImportError。
        target_roots: set[str] = set()
        try:
            target_tree = ast.parse(Path(target_file).read_text(encoding="utf-8"))
            for node in target_tree.body:
                if isinstance(node, ast.Import):
                    target_roots.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    target_roots.add(node.module.split(".")[0])
        except (SyntaxError, OSError):
            target_roots = set()

        # 收集通过「模块名.被测符号」访问的模块前缀（如 plain `import pyparsing`
        # 后写 pyparsing.CloseMatch(...)）。这类无根别名的 plain import 若不重绑定，
        # 调用会指向真实模块而非变异副本 → 变异体永远存活、MS 恒为 0。
        # 与覆盖率侧 plain_import_aliases 同口径修正。仅在有「被测符号属性访问」
        # 证据时才重绑定，避免误伤 pytest/os 等无关模块。
        attr_prefixes: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in mutant_names:
                val = node.value
                if isinstance(val, ast.Name):
                    attr_prefixes.add(val.id)

        rebind: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    if alias.name in mutant_names:
                        binding = alias.asname or alias.name
                        rebind.append(
                            f"globals()[{binding!r}] = getattr(_jemf_mutant, {alias.name!r})"
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in sys.stdlib_module_names:
                        continue
                    if alias.asname:
                        # import X as alias：X 是被测模块的依赖根（target_roots 启发式）
                        if root in target_roots:
                            rebind.append(f"globals()[{alias.asname!r}] = _jemf_mutant")
                    else:
                        # plain import X：仅当测试通过 X.被测符号 访问时才重绑定
                        if root in attr_prefixes:
                            rebind.append(f"globals()[{root!r}] = _jemf_mutant")

        prefix: list[str] = [f"import {target_name} as _jemf_mutant"]
        if named_funcs:
            # 同时 import *：被测模块的模块级常量常被用例直接引用
            imports = (
                f"from {target_name} import {', '.join(named_funcs)}\n"
                f"from {target_name} import *  # noqa: F401,F403\n"
            )
        else:
            imports = f"from {target_name} import *\n"

        suffix = "\n".join(rebind)
        return (
            "\n".join(prefix)
            + "\n"
            + imports
            + test_code
            + ("\n\n\n" + suffix if suffix else "")
        )

    # --------------------------------------------------------
    # 与步骤20联动的便捷方法
    # --------------------------------------------------------
    @staticmethod
    def format_for_feedback(summary: MutationTestSummary) -> list[dict]:
        """
        将 MutationTestSummary 格式化为步骤20（变异反馈生成器）可直接消费的格式。
        只返回存活的变异体（需要 LLM 生成能杀死它们的测试）。
        """
        survived = [m for m in summary.results if m.kill_status == "alive"]
        return [
            {
                "mutant_id": m.mutant_id,
                "operator": m.operator,
                "location": m.location,
                "original_code": m.original_code,
                "mutated_code": m.mutated_code,
                "killed_status": m.kill_status,
            }
            for m in survived
        ]
