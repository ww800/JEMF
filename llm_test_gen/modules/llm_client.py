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

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Iterator, Optional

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

    def __str__(self) -> str:
        """返回生成的文本，使本对象可直接当 str 使用"""
        return self.text

    def __len__(self) -> int:
        return len(self.text)

    def __bool__(self) -> bool:
        return bool(self.text.strip())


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
        self._keep_alive: str = keep_alive

        # 初始化 OpenAI 客户端实例
        self._client: OpenAI = OpenAI(
            base_url=self._base_url,
            api_key=self._api_key,
            timeout=self._timeout,
        )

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

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """
        同步生成文本（含重试、异常处理和 token 消耗统计）。

        重试策略：指数退避（1s → 2s → 4s），达到 max_retries 后抛出异常。
        返回 LLMResponse 对象，同时包含生成文本和 token usage。
        """
        messages = self._build_messages(prompt, system_prompt)
        temp = temperature if temperature is not None else self._temperature
        tokens = max_tokens or self._max_tokens

        last_exception: Optional[Exception] = None

        for attempt in range(1, self._max_retries + 1):
            try:
                resp = self._client.chat.completions.create(
                    model=self._model_name,
                    messages=messages,
                    temperature=temp,
                    max_tokens=tokens,
                )

                # 提取生成文本
                text = resp.choices[0].message.content or ""

                # 提取 token 消耗（Ollama 部分兼容端点可能不返回 usage，做保护）
                usage = TokenUsage()
                if resp.usage is not None:
                    usage = TokenUsage(
                        prompt_tokens=resp.usage.prompt_tokens or 0,
                        completion_tokens=resp.usage.completion_tokens or 0,
                        total_tokens=resp.usage.total_tokens or 0,
                    )

                return LLMResponse(text=text, token_usage=usage)

            except APIConnectionError as e:
                last_exception = e
                print(f"[警告] 连接失败（第 {attempt}/{self._max_retries} 次）: {e}")
                print(f"  请检查 Ollama 服务是否已启动: {self._base_url}")

            except APITimeoutError as e:
                last_exception = e
                print(f"[警告] 请求超时（第 {attempt}/{self._max_retries} 次）: {e}")
                print(f"  当前超时设置: {self._timeout}s，可适当增大 timeout 配置")

            except RateLimitError as e:
                last_exception = e
                print(f"[警告] 触发限流（第 {attempt}/{self._max_retries} 次）: {e}")
                print("  请降低请求频率或检查 API 配额")

            except Exception as e:
                last_exception = e
                print(f"[警告] 未知异常（第 {attempt}/{self._max_retries} 次）: {type(e).__name__}: {e}")

            # 指数退避等待（最后一次不需要等待）
            if attempt < self._max_retries:
                wait_time = 2 ** (attempt - 1)  # 1s, 2s, 4s ...
                print(f"  {wait_time}s 后重试...")
                time.sleep(wait_time)

        # 所有重试均失败
        raise RuntimeError(
            f"模型调用失败，已重试 {self._max_retries} 次仍未成功。"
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
                max_tokens=tokens,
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
