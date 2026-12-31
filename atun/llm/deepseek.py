"""DeepSeek through its OpenAI-compatible API (api.deepseek.com), with the two things the generic client gets wrong for it.

The reply limit is called max_tokens there, and in thinking mode every earlier assistant turn must carry its `reasoning_content` back
when the request offers tools (HTTP 400 otherwise). Thinking is off unless ATUN_THINK=1: it is slower and bills more output."""
from typing import Any, Optional

from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI

from atun.llm.usage import Recorder

DEEPSEEK_URL = "https://api.deepseek.com"
KEY = "reasoning_content"


class DeepSeekChat(ChatOpenAI):
    thinking: bool = False

    def _get_request_payload(self, input_: Any, *, stop: Optional[list] = None, **kwargs: Any) -> dict:
        messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        if self.thinking:
            sent = [m for m in payload["messages"] if m.get("role") == "assistant"]
            for wire, ours in zip(sent, (m for m in messages if isinstance(m, AIMessage)), strict=False):
                wire[KEY] = ours.additional_kwargs.get(KEY, "")
        return payload

    def _create_chat_result(self, response: Any, generation_info: Optional[dict] = None) -> Any:
        result = super()._create_chat_result(response, generation_info)
        data = response if isinstance(response, dict) else response.model_dump()
        for generation, choice in zip(result.generations, data.get("choices", []), strict=False):
            if reasoning := (choice.get("message") or {}).get(KEY):
                generation.message.additional_kwargs[KEY] = reasoning
        return result

    def _convert_chunk_to_generation_chunk(self, chunk: dict, default_chunk_class: type, base_generation_info: Optional[dict]) -> Any:
        out = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        choices = chunk.get("choices") or []
        if out is not None and choices and (reasoning := (choices[0].get("delta") or {}).get(KEY)):
            out.message.additional_kwargs[KEY] = reasoning                # chunks are concatenated, so the pieces join up
        return out


def deepseek_llm(model: str, key: str, thinking: bool, max_tokens: int, temperature: float, timeout: int) -> DeepSeekChat:
    return DeepSeekChat(model=model, base_url=DEEPSEEK_URL, api_key=key, max_tokens=max_tokens, timeout=timeout, max_retries=2,
                        stream_usage=True, thinking=thinking, callbacks=[Recorder(model)], extra_body={"thinking": {"type": "enabled" if thinking else "disabled"}},
                        **({} if thinking else {"temperature": temperature}))
