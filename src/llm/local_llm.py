"""
Local LLM Adapter for PDF2Skills.

Drop-in replacement for coze_coding_dev_sdk.LLMClient,
backed by any OpenAI-compatible API (DeepSeek, OpenAI, Ollama, etc.)
"""

import os
import time
from typing import Any, List, Optional

from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI


def safe_log(msg: str) -> None:
    """Log safely."""
    try:
        print(f"[LocalLLM] {msg}", flush=True)
    except Exception:
        pass


class LocalLLMClient:
    """
    Mimics the coze_coding_dev_sdk.LLMClient interface,
    backed by langchain-openai.ChatOpenAI.
    """

    def __init__(self, ctx: Optional[Any] = None, **kwargs):
        """
        Initialize the local LLM client.

        Args:
            ctx: Ignored (kept for API compatibility with Coze LLMClient)
        """
        api_key = os.getenv("DEEPSEEK_API_KEY")
        base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY is not set")

        self.client = ChatOpenAI(
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=0.3,
            max_tokens=3000,
            timeout=120,  # 2 minutes timeout per request
            max_retries=2,  # retry up to 2 times on failure
        )
        self.model_name = model

    def invoke(
        self,
        messages: List[BaseMessage],
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_completion_tokens: Optional[int] = None,
        **kwargs
    ) -> Any:
        """
        Invoke the LLM with messages.

        Args:
            messages: List of LangChain messages (SystemMessage, HumanMessage, etc.)
            model: Ignored (uses the model configured at init)
            temperature: Optional override for temperature
            max_completion_tokens: Optional override for max tokens

        Returns:
            Response object with .content attribute (same shape as Coze LLMClient)
        """
        # Build kwargs for ChatOpenAI, only pass overrides
        invoke_kwargs = {}
        if temperature is not None:
            invoke_kwargs["temperature"] = temperature
        if max_completion_tokens is not None:
            invoke_kwargs["max_tokens"] = max_completion_tokens

        # Retry logic: up to 3 attempts total
        max_attempts = 3
        last_exception = None

        for attempt in range(1, max_attempts + 1):
            try:
                response = self.client.invoke(messages, **invoke_kwargs)
                return response
            except Exception as e:
                last_exception = e
                if attempt < max_attempts:
                    wait_time = 2 ** attempt  # exponential backoff: 2s, 4s
                    safe_log(f"[LLM] Attempt {attempt} failed: {e}, retrying in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    safe_log(f"[LLM] All {max_attempts} attempts failed: {e}")

        # If we get here, all retries failed
        raise last_exception
