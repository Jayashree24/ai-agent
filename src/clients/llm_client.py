from __future__ import annotations

import anthropic

from src.tracing.logger import get_logger

log = get_logger(component="llm_client")

# Model family fragments that no longer accept the `temperature` parameter
# (Bedrock returns `BadRequestError: temperature is deprecated`). Callers
# still pass `temperature=0.0` to express deterministic intent; this client
# silently drops it for these families so older and newer models share the
# same call sites.
_MODELS_WITHOUT_TEMPERATURE: tuple[str, ...] = (
    "claude-opus-4-7",
)


def _model_supports_temperature(model: str) -> bool:
    return not any(fragment in model for fragment in _MODELS_WITHOUT_TEMPERATURE)


class LLMClient:
    """Thin wrapper over the Anthropic Messages API via AWS Bedrock.

    Uses the ``AnthropicBedrock`` client which authenticates through an
    AWS profile (STS assumed-role credentials) -- no Anthropic API key needed.
    """

    def __init__(
        self,
        *,
        aws_profile: str | None = "raptor_bedrock",
        aws_region: str = "us-east-1",
        model: str = "us.anthropic.claude-sonnet-4-6",
        max_tokens: int = 8192,
    ) -> None:
        kwargs: dict = {"aws_region": aws_region}
        if aws_profile:
            kwargs["aws_profile"] = aws_profile
        self._client = anthropic.AnthropicBedrock(**kwargs)
        self._model = model
        self._max_tokens = max_tokens
        log.info(
            "llm_client_init",
            backend="bedrock",
            aws_profile=aws_profile,
            aws_region=aws_region,
            model=model,
        )

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float | None = 0.0,
    ) -> str:
        log.info(
            "llm_request",
            model=self._model,
            system_len=len(system_prompt),
            user_len=len(user_prompt),
        )
        kwargs: dict = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if temperature is not None and _model_supports_temperature(self._model):
            kwargs["temperature"] = temperature
        message = self._client.messages.create(**kwargs)
        text = message.content[0].text
        log.info(
            "llm_response",
            model=self._model,
            tokens_in=message.usage.input_tokens,
            tokens_out=message.usage.output_tokens,
        )
        return text

