"""
模型接入抽象层
=====================================
统一封装多种 LLM 后端的调用逻辑：
- 本地 Ollama 模型（qwen2.5-coder 等）
- 商用 API（DeepSeek、通义千问等 OpenAI 兼容接口）
- 提供统一 generate() 接口，屏蔽后端差异

架构设计：
- BaseLLMClient：抽象基类，规范核心接口
- OpenAICompatibleClient：基于 openai.OpenAI 封装，适配 Ollama 及所有 OpenAI 兼容端点
- get_llm_client()：工厂函数，根据配置动态实例化客户端
"""

import hashlib
import json
import queue
import random
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, Optional, TypeVar

import httpx
from openai import OpenAI, APIConnectionError, APITimeoutError, RateLimitError

from config.config import get_settings
from config.constants import SYSTEM_NAME, SYSTEM_VERSION


# ============================================================
# 0. 返回值封装：LLMResponse（含 token 消耗统计）
# ============================================================
@dataclass
class TokenUsage:
    """Token 消耗量统计"""
    prompt_tokens: int = 0       # 输入 token（提示词）
    completion_tokens: int = 0   # 输出 token（生成内容）
    total_tokens: int = 0        # 总 token

    def __str__(self) -> str:
        return (
            f"prompt={self.prompt_tokens}, completion={self.completion_tokens}, "
            f"total={self.total_tokens}"
        )


@dataclass
class LLMResponse:
    """
    LLM 调用统一返回值。

    包含生成的文本内容和 token 消耗统计。
    实现 __str__ 使本对象可直接当字符串使用（向后兼容），
    新代码可通过 .text 或 .token_usage 显式访问。
    """

    text: str = ""                        # 生成的文本
    token_usage: TokenUsage = field(default_factory=TokenUsage)  # token 消耗
    cache_hit: bool = False               # 是否命中磁盘响应缓存（命中时不发网络请求）

    def __str__(self) -> str:
        """返回生成的文本，使本对象可直接当 str 使用"""
        return self.text

    def __len__(self) -> int:
        return len(self.text)

    def __bool__(self) -> bool:
        return bool(self.text.strip())


# ============================================================
# 0.1 磁盘响应缓存（步骤4：按 prompt 哈希落盘，重复运行不重复花钱）
# ============================================================
def compute_cache_key(
    prompt: str,
    model_name: str,
    temperature: float,
    max_tokens: int,
    thinking_budget: int = 0,
) -> str:
    """
    计算缓存键：sha256(模型名 + 温度 + max_tokens + 思维链预算 + prompt)。

    参数:
        prompt: 用户提示词
        model_name: 模型名称
        temperature: 生成温度
        max_tokens: 单次最大 token 数
        thinking_budget: 思维链 token 预算（0 表示不限制）

    返回:
        64 位十六进制 sha256 字符串
    """
    payload = f"{model_name}|{temperature}|{max_tokens}|{thinking_budget}|{prompt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cache_dir() -> Path:
    """返回缓存目录（由 PathConfig.cache_dir 集中管理）"""
    return get_settings().path.cache_dir


def _cache_file(cache_key: str) -> Path:
    """返回缓存键对应的 json 文件路径"""
    return _cache_dir() / f"{cache_key}.json"


def load_cached_response(cache_key: str) -> Optional[dict]:
    """
    读取磁盘缓存。

    参数:
        cache_key: compute_cache_key() 计算出的键

    返回:
        缓存内容 dict（含 text / prompt_tokens / completion_tokens 等），
        未命中或文件损坏时返回 None
    """
    path = _cache_file(cache_key)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_cached_response(cache_key: str, payload: dict) -> Path:
    """
    将原始响应写入磁盘缓存。

    参数:
        cache_key: 缓存键
        payload: 待写入的字典（至少含 text / prompt_tokens / completion_tokens）

    返回:
        写入的文件路径
    """
    path = _cache_file(cache_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(payload)
    data.setdefault("cache_key", cache_key)
    data.setdefault("created_at", datetime.now().isoformat(timespec="seconds"))
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ============================================================
# 0.2 单次调用墙钟护栏（服务端只连不回时兜底）
# ============================================================
T = TypeVar("T")


class LLMCallDeadlineExceeded(RuntimeError):
    """单次 LLM 请求超过墙钟上限（read timeout 失效时的兜底异常）"""


def _call_with_deadline(func: Callable[[], T], deadline_seconds: float) -> T:
    """
    在独立 daemon 线程中执行 func，超过 deadline_seconds 抛 LLMCallDeadlineExceeded。

    背景：httpx 的 read timeout 只在"读不到下一块数据"时重新计时，
    服务端保持 TCP 连接但整段不返回数据时可能长时间不触发，
    曾出现单次调用挂 31 分钟、整批实验作废的情况。
    这里用墙钟上限兜底，保证单次调用有硬边界。

    注意：超时后工作线程无法被强制终止，以 daemon 线程运行，
    不会阻塞进程退出；其占用的连接随进程结束释放。
    """
    box: "queue.Queue[tuple[bool, object]]" = queue.Queue(maxsize=1)

    def _worker() -> None:
        try:
            box.put((True, func()))
        except BaseException as exc:  # noqa: BLE001 - 原样回传给调用线程
            box.put((False, exc))

    threading.Thread(target=_worker, name="llm-call", daemon=True).start()
    try:
        ok, payload = box.get(timeout=deadline_seconds)
    except queue.Empty:
        raise LLMCallDeadlineExceeded(
            f"单次 LLM 调用超过 {deadline_seconds:g}s 墙钟上限，已中断等待"
        ) from None
    if ok:
        return payload  # type: ignore[return-value]
    assert isinstance(payload, BaseException)
    raise payload


# ============================================================
# 1. 抽象基类：规范 LLM 客户端接口
# ============================================================
class BaseLLMClient(ABC):
    """
    LLM 客户端抽象基类。
    所有具体客户端实现必须继承此类并实现 generate_text / generate_stream 方法。
    """

    @abstractmethod
    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """
        同步生成文本。

        参数:
            prompt: 用户提示词
            system_prompt: 系统提示词（可选，用于设定角色/上下文）
            temperature: 生成温度（可选，覆盖默认配置）
            max_tokens: 最大 token 数（可选，覆盖默认配置）

        返回:
            LLMResponse 对象，包含生成文本 (.text) 和 token 消耗统计 (.token_usage)。
            实现了 __str__，可直接当字符串使用。
        """
        ...

    @abstractmethod
    def generate_stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Iterator[str]:
        """
        流式生成文本（逐 token 返回）。

        参数:
            同 generate_text

        返回:
            生成文本片段的迭代器
        """
        ...


# ============================================================
# 2. OpenAI 兼容客户端（适配 Ollama / DeepSeek / 通义千问等）
# ============================================================
class OpenAICompatibleClient(BaseLLMClient):
    """
    基于 openai.OpenAI 封装的通用客户端。
    Ollama 本地服务完全兼容 OpenAI API 格式，因此当前默认使用此客户端。

    支持特性：
    - 超时控制
    - 自动重试（默认 3 次，指数退避）
    - 异常处理（连接错误、超时、限流）
    - 流式生成
    - keep_alive 参数控制模型驻留内存
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        timeout: Optional[int] = None,
        max_retries: int = 3,
        keep_alive: str = "5m",
    ) -> None:
        """
        初始化客户端。未传入的参数从全局配置 get_settings() 读取。

        参数:
            base_url: API 基础地址
            api_key: API 密钥
            model_name: 模型名称
            temperature: 默认生成温度
            max_tokens: 默认最大 token 数
            timeout: 请求超时时间（秒）
            max_retries: 最大重试次数
            keep_alive: 模型驻留内存时间（如 "5m", "0" 表示用完即卸载）
        """
        settings = get_settings()

        self._base_url: str = base_url or settings.model.base_url
        self._api_key: str = api_key or settings.model.api_key
        self._model_name: str = model_name or settings.model.model_name
        self._temperature: float = temperature if temperature is not None else settings.model.temperature
        self._max_tokens: int = max_tokens or settings.model.max_tokens
        self._timeout: int = timeout or settings.model.timeout
        self._max_retries: int = max_retries
        self._call_deadline: float = settings.model.call_deadline
        self._thinking_budget: int = settings.model.thinking_budget
        self._thinking_escalation: int = settings.model.thinking_escalation_factor
        self._keep_alive: str = keep_alive
        # 思考深度（MiniMax M3.1-Flash 等思考型模型）：空串不下发，
        # 非空时经 extra_body 透传（OpenAI SDK 对该字段按 extra body 处理最稳妥）
        self._reasoning_effort: str = (settings.model.reasoning_effort or "").strip()

        # 初始化 OpenAI 客户端实例
        # - max_retries=0：关闭 SDK 内部重试。SDK 默认会自行重试 2 次，
        #   一次 300s 超时会被放大成 900s+，再叠加外层重试就表现为"挂死且无日志"。
        # - timeout 用显式 httpx.Timeout：read 只是单次读等待上限，
        #   服务端持续发心跳/小块数据时不会触发；硬边界由 _call_with_deadline 保证。
        self._client: OpenAI = OpenAI(
            base_url=self._base_url,
            api_key=self._api_key,
            timeout=httpx.Timeout(
                connect=10.0,
                read=float(self._timeout),
                write=60.0,
                pool=10.0,
            ),
            max_retries=0,
        )

        # 累计 token 统计（变更11.1：按方法累计 TC 的基础；
        # 每个被测方法开始时调 reset_cumulative_usage() 清零即可得到单方法口径）
        self._cumulative_usage: TokenUsage = TokenUsage()
        self._call_count: int = 0

        # 按样本累计 Token（步骤4：TC 指标的唯一数据来源）
        # 用 thread-local：全量实验样本层并发时，多个 run 共享同一 client 实例，
        # 若记账是实例级单份状态会互相清零/串台（A 的 token 算到 B 头上）。
        # 每个 worker 线程跑完整一个 Pipeline（begin→accumulate→end 同一线程），
        # thread-local 保证各记各的。
        self._sample_local = threading.local()

        # 磁盘缓存开关与命中计数
        self._cache_enabled: bool = settings.model.enable_response_cache
        self._cache_hits: int = 0

    # ---- 样本级记账：thread-local 隔离，访问接口与旧实例字段一致 ----
    def _ensure_sample_local(self) -> threading.local:
        # 惰性初始化：兼容 object.__new__ 构造（离线验收脚本会绕过 __init__）
        if not hasattr(self, "_sample_local"):
            self._sample_local = threading.local()
        return self._sample_local

    @property
    def _sample_id(self) -> Optional[str]:
        return getattr(self._ensure_sample_local(), "sample_id", None)

    @_sample_id.setter
    def _sample_id(self, value: Optional[str]) -> None:
        self._ensure_sample_local().sample_id = value

    @property
    def _sample_usage(self) -> TokenUsage:
        local = self._ensure_sample_local()
        if not hasattr(local, "sample_usage"):
            local.sample_usage = TokenUsage()
        return local.sample_usage

    @_sample_usage.setter
    def _sample_usage(self, value: TokenUsage) -> None:
        self._ensure_sample_local().sample_usage = value

    @property
    def _sample_call_count(self) -> int:
        return getattr(self._ensure_sample_local(), "sample_call_count", 0)

    @_sample_call_count.setter
    def _sample_call_count(self, value: int) -> None:
        self._ensure_sample_local().sample_call_count = value

    def _build_messages(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
    ) -> list[dict[str, str]]:
        """
        构造 OpenAI chat messages 格式。

        参数:
            prompt: 用户提示词
            system_prompt: 系统提示词（可选）

        返回:
            messages 列表，格式为 [{"role": ..., "content": ...}, ...]
        """
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        return messages

    def _completion_token_kwargs(
        self, tokens: int, thinking_budget: int | None = None,
    ) -> dict[str, int]:
        """
        构造单次调用的输出 token 上限参数。

        - thinking_budget > 0：改用 max_completion_tokens = max_tokens + 预算。
          Ark 推理模型的思维链计入 completion，max_tokens 只限可见输出、
          限不住思考；该上限把"思考 + 可见输出"一起约束住。
        - thinking_budget == 0：保持原 max_tokens 行为（Ollama 等兼容端点）。
        - thinking_budget 为 None 时使用客户端默认预算；截断升档时传入放大值。
        """
        budget = self._thinking_budget if thinking_budget is None else thinking_budget
        if budget > 0:
            return {"max_completion_tokens": tokens + budget}
        return {"max_tokens": tokens}

    def _reasoning_effort_kwargs(self) -> dict:
        """思考型模型（MiniMax M3.1-Flash 等）的思考深度透传；未配置返回空 dict。"""
        if self._reasoning_effort:
            return {"extra_body": {"reasoning_effort": self._reasoning_effort}}
        return {}

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """
        同步生成文本（含重试、异常处理和 token 消耗统计）。

        重试策略：最多 3 次，指数退避（1s → 2s），超过即抛异常。
        每次调用受 call_deadline 墙钟护栏约束，不会无限挂起。
        返回 LLMResponse 对象，同时包含生成文本和 token usage。
        """
        messages = self._build_messages(prompt, system_prompt)
        temp = temperature if temperature is not None else self._temperature
        tokens = max_tokens or self._max_tokens

        # === 步骤4：先查磁盘缓存，命中则不发网络请求 ===
        cache_key = compute_cache_key(
            prompt=prompt,
            model_name=self._model_name,
            temperature=temp,
            max_tokens=tokens,
            thinking_budget=self._thinking_budget,
        )
        if self._cache_enabled:
            cached = load_cached_response(cache_key)
            if cached is not None:
                usage = TokenUsage(
                    prompt_tokens=int(cached.get("prompt_tokens", 0) or 0),
                    completion_tokens=int(cached.get("completion_tokens", 0) or 0),
                    total_tokens=int(cached.get("total_tokens", 0) or 0),
                )
                # 若缓存中缺少 total_tokens，按 prompt + completion 补齐
                if usage.total_tokens == 0:
                    usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
                self._accumulate_usage(usage)
                self._cache_hits += 1
                print(f"[缓存命中] {cache_key[:12]}..., 复用原始响应")
                return LLMResponse(text=cached.get("text", ""), token_usage=usage, cache_hit=True)

        last_exception: Optional[Exception] = None
        # 循环上限统一为 3 次：每次墙钟护栏 300s，3 次最坏 15 分钟即放弃，
        # 不再因 5 次重试把单次卡顿放大成 25 分钟的有效挂死。
        max_attempts = 3

        # 截断自适应升档：思维链预算被压满导致 finish_reason=length 时，
        # 按升级系数放大预算立即重试一次，避免修复代码等长输出被截断
        budget_stage = self._thinking_budget
        escalated = False

        for attempt in range(1, max_attempts + 1):
            try:
                resp = _call_with_deadline(
                    lambda: self._client.chat.completions.create(
                        model=self._model_name,
                        messages=messages,
                        temperature=temp,
                        **self._completion_token_kwargs(tokens, budget_stage),
                        **self._reasoning_effort_kwargs(),
                    ),
                    self._call_deadline,
                )

                # 提取生成文本
                text = resp.choices[0].message.content or ""
                finish_reason = resp.choices[0].finish_reason or ""

                # 提取 token 消耗（Ollama 部分兼容端点可能不返回 usage，做保护）
                usage = TokenUsage()
                if resp.usage is not None:
                    usage = TokenUsage(
                        prompt_tokens=resp.usage.prompt_tokens or 0,
                        completion_tokens=resp.usage.completion_tokens or 0,
                        total_tokens=resp.usage.total_tokens or 0,
                    )
                self._accumulate_usage(usage)

                # 输出被截断且还有升档空间：放大思维链预算后立即重试，
                # 截断的半成品不落缓存、也不返回给调用方
                if (
                    finish_reason == "length"
                    and self._thinking_budget > 0
                    and not escalated
                ):
                    escalated = True
                    budget_stage = self._thinking_budget * self._thinking_escalation
                    print(
                        f"[截断升档] 输出被截断，思维链预算 "
                        f"{self._thinking_budget} → {budget_stage}，立即重试"
                    )
                    continue

                # === 步骤4：原始响应落盘缓存，供断点续跑/重复运行复用 ===
                # 仍被截断的响应不缓存，避免坏结果被后续运行反复复用
                if self._cache_enabled and finish_reason != "length":
                    try:
                        save_cached_response(
                            cache_key,
                            {
                                "text": text,
                                "prompt_tokens": usage.prompt_tokens,
                                "completion_tokens": usage.completion_tokens,
                                "total_tokens": usage.total_tokens,
                                "model_name": self._model_name,
                                "temperature": temp,
                                "max_tokens": tokens,
                                "prompt": prompt,
                            },
                        )
                    except Exception as e:
                        # 缓存写入失败不影响主流程
                        print(f"[警告] 响应缓存写入失败: {type(e).__name__}: {e}")
                elif finish_reason == "length":
                    print("[警告] 升档后输出仍被截断，返回半成品且不缓存")

                return LLMResponse(text=text, token_usage=usage)

            except APIConnectionError as e:
                last_exception = e
                print(f"[警告] 连接失败（第 {attempt}/{self._max_retries} 次）: {e}")
                print(f"  请检查 Ollama 服务是否已启动: {self._base_url}")
                if attempt >= self._max_retries:
                    break  # 普通错误到 max_retries 次就放弃，不白跑 5 次

            except APITimeoutError as e:
                last_exception = e
                print(f"[警告] 请求超时（第 {attempt}/{self._max_retries} 次）: {e}")
                print(f"  当前超时设置: {self._timeout}s，可适当增大 timeout 配置")
                if attempt >= self._max_retries:
                    break

            except LLMCallDeadlineExceeded as e:
                last_exception = e
                print(f"[超时护栏] 第 {attempt}/{self._max_retries} 次超时: {e}")
                if attempt >= self._max_retries:
                    break

            except RateLimitError as e:
                last_exception = e
                # 429 专用退避（2s→4s→8s），次数与普通错误一致，均为 max_attempts
                print(f"[警告] 触发限流（第 {attempt}/{max_attempts} 次）: {e}")

                if attempt < max_attempts:
                    wait_time = min(2 ** attempt, 8) + random.uniform(0, 1)  # 加 0~1s 抖动防惊群
                    print(f"  {wait_time:.1f}s 后重试...")
                    time.sleep(wait_time)
                    continue  # 跳过下面通用退避，走自己的长退避

                # 429 耗尽重试，直接抛
                raise RuntimeError(
                    f"触发 API 限流，已重试 {max_attempts} 次仍未恢复。最后错误: {e}"
                ) from e

            except Exception as e:
                last_exception = e
                print(f"[警告] 未知异常（第 {attempt}/{self._max_retries} 次）: {type(e).__name__}: {e}")
                if attempt >= self._max_retries:
                    break

            # 普通错误的通用指数退避（最后一次不需要等待）
            if attempt < max_attempts:
                wait_time = 2 ** (attempt - 1)  # 1s, 2s, 4s ...
                print(f"  {wait_time}s 后重试...")
                time.sleep(wait_time)

        # 所有重试均失败
        raise RuntimeError(
            f"模型调用失败，已重试 {max_attempts} 次仍未成功。"
            f"最后错误: {last_exception}"
        ) from last_exception

    def generate_stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Iterator[str]:
        """
        流式生成文本（逐 token 返回）。

        注意：流式模式不做重试，连接失败直接抛异常。
        """
        messages = self._build_messages(prompt, system_prompt)
        temp = temperature if temperature is not None else self._temperature
        tokens = max_tokens or self._max_tokens

        try:
            stream = self._client.chat.completions.create(
                model=self._model_name,
                messages=messages,
                temperature=temp,
                **self._completion_token_kwargs(tokens),
                **self._reasoning_effort_kwargs(),
                stream=True,
            )
            for chunk in stream:
                delta = chunk.choices[0].delta.content
                if delta:
                    yield delta

        except APIConnectionError as e:
            print(f"[错误] 流式连接失败: {e}")
            print(f"  请检查 Ollama 服务是否已启动: {self._base_url}")
            raise
        except APITimeoutError as e:
            print(f"[错误] 流式请求超时: {e}")
            raise
        except Exception as e:
            print(f"[错误] 流式生成异常: {type(e).__name__}: {e}")
            raise

    def set_keep_alive(self, keep_alive: str) -> None:
        """
        设置模型驻留内存时间。

        参数:
            keep_alive: 驻留时间，如 "5m"（5分钟）、"0"（用完即卸载）
        """
        self._keep_alive = keep_alive

    # --------------------------------------------------------
    # 累计 token 统计（变更11.1）
    # --------------------------------------------------------
    def _accumulate_usage(self, usage: TokenUsage) -> None:
        """累加单次调用的 token 消耗（全局累计 + 当前样本累计）。"""
        self._cumulative_usage.prompt_tokens += usage.prompt_tokens
        self._cumulative_usage.completion_tokens += usage.completion_tokens
        self._cumulative_usage.total_tokens += usage.total_tokens
        self._call_count += 1

        # 按样本累计（若尚未 begin_sample，也先记到样本桶，end_sample 时再清算）
        self._sample_usage.prompt_tokens += usage.prompt_tokens
        self._sample_usage.completion_tokens += usage.completion_tokens
        self._sample_usage.total_tokens += usage.total_tokens
        self._sample_call_count += 1

    def get_cumulative_usage(self) -> dict:
        """
        返回自上次清零以来的累计 token 消耗（全局口径）。

        返回:
            dict: {prompt_tokens, completion_tokens, total_tokens, call_count, cache_hits}
        """
        return {
            "prompt_tokens": self._cumulative_usage.prompt_tokens,
            "completion_tokens": self._cumulative_usage.completion_tokens,
            "total_tokens": self._cumulative_usage.total_tokens,
            "call_count": self._call_count,
            "cache_hits": self._cache_hits,
        }

    def reset_cumulative_usage(self) -> None:
        """清零全局累计统计（按方法口径请改用 begin_sample / end_sample）。"""
        self._cumulative_usage = TokenUsage()
        self._call_count = 0
        self._cache_hits = 0

    # --------------------------------------------------------
    # 按方法（样本）累计 Token 记账（步骤4）
    # --------------------------------------------------------
    def begin_sample(self, sample_id: str) -> None:
        """
        开始一个样本的 Token 记账，清零该样本累计。

        参数:
            sample_id: 样本唯一标识（如 run_id + method_name）
        """
        self._sample_id = sample_id
        self._sample_usage = TokenUsage()
        self._sample_call_count = 0

    def end_sample(self) -> dict:
        """
        结束当前样本记账，返回该样本累计 Token 消耗。

        返回:
            dict: {sample_id, prompt_tokens, completion_tokens, total_tokens, call_count}
        """
        result = self.get_sample_tokens()
        self._sample_id = None
        return result

    def get_sample_tokens(self) -> dict:
        """
        返回当前样本自 begin_sample 以来的累计 Token 消耗（不清零）。

        返回:
            dict: {sample_id, prompt_tokens, completion_tokens, total_tokens, call_count}
        """
        return {
            "sample_id": self._sample_id,
            "prompt_tokens": self._sample_usage.prompt_tokens,
            "completion_tokens": self._sample_usage.completion_tokens,
            "total_tokens": self._sample_usage.total_tokens,
            "call_count": self._sample_call_count,
        }

    @property
    def model_name(self) -> str:
        """当前使用的模型名称"""
        return self._model_name

    @property
    def base_url(self) -> str:
        """当前连接的 API 地址"""
        return self._base_url


# ============================================================
# 3. 工厂函数：根据配置动态实例化客户端
# ============================================================
def get_llm_client(backend: Optional[str] = None) -> BaseLLMClient:
    """
    工厂函数：根据配置动态创建 LLM 客户端实例。

    参数:
        backend: 后端类型标识。为 None 时从全局配置读取。
                 当前支持 "openai_compatible"（适配 Ollama / DeepSeek 等）。

    返回:
        BaseLLMClient 实例

    扩展说明:
        后续新增后端（如原生 ollama 库直连、Azure OpenAI 等）时，
        在此函数中添加对应的分支即可，调用方无需感知差异。
    """
    # 默认使用 OpenAI 兼容客户端（Ollama 完全适配）
    resolved_backend = backend or "openai_compatible"

    match resolved_backend:
        case "openai_compatible":
            return OpenAICompatibleClient()

        case _:
            raise ValueError(
                f"不支持的 LLM 后端: '{resolved_backend}'，"
                f"当前支持: 'openai_compatible'"
            )


# ============================================================
# 4. 测试入口
# ============================================================
if __name__ == "__main__":
    print(f"{'=' * 60}")
    print(f"  {SYSTEM_NAME} v{SYSTEM_VERSION} — LLM 客户端测试")
    print(f"{'=' * 60}")

    # --- 测试同步生成 ---
    print("\n[测试1] 同步生成")
    print("-" * 40)

    try:
        client = get_llm_client()
        print(f"  后端: {client.base_url}")
        print(f"  模型: {client.model_name}")

        prompt = "写一个简单的 Python 除法函数 divide，做好除零异常处理，只输出代码。"
        print(f"  提示: {prompt}")
        print(f"  生成中...")

        result = client.generate_text(prompt)
        print(f"\n  生成结果:")
        print(result)

    except Exception as e:
        print(f"  [测试失败] {type(e).__name__}: {e}")

    # --- 测试流式生成 ---
    print(f"\n[测试2] 流式生成")
    print("-" * 40)

    try:
        client = get_llm_client()
        prompt = "用一句话解释什么是变异测试。"
        print(f"  提示: {prompt}")
        print(f"  流式输出: ", end="", flush=True)

        for chunk in client.generate_stream(prompt):
            print(chunk, end="", flush=True)
        print()  # 换行

    except Exception as e:
        print(f"\n  [测试失败] {type(e).__name__}: {e}")

    print(f"\n{'=' * 60}")
