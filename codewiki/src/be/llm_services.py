"""
LLM service factory for creating configured LLM clients.
"""
import logging

from pydantic_ai.models.openai import OpenAIModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.models.openai import OpenAIModelSettings
from pydantic_ai.models.fallback import FallbackModel
from openai import OpenAI

from codewiki.src.config import Config

logger = logging.getLogger(__name__)


def _is_access_denied_error(error: Exception) -> bool:
    error_text = str(error).lower()
    status_code = getattr(error, "status_code", None)
    return status_code == 403 or "model.accessdenied" in error_text or "model access denied" in error_text


def create_main_model(config: Config) -> OpenAIModel:
    """Create the main LLM model from configuration."""
    return OpenAIModel(
        model_name=config.main_model,
        provider=OpenAIProvider(
            base_url=config.llm_base_url,
            api_key=config.llm_api_key
        ),
        settings=OpenAIModelSettings(
            max_tokens=16384
        )
    )


def create_fallback_model(config: Config) -> OpenAIModel:
    """Create the fallback LLM model from configuration."""
    return OpenAIModel(
        model_name=config.fallback_model,
        provider=OpenAIProvider(
            base_url=config.llm_base_url,
            api_key=config.llm_api_key
        ),
        settings=OpenAIModelSettings(
            max_tokens=16384
        )
    )


def create_fallback_models(config: Config):
    """Create a main->fallback model chain when a distinct fallback model is configured."""
    main_model = create_main_model(config)
    if not config.fallback_model or config.fallback_model == config.main_model:
        return main_model
    return FallbackModel(main_model, create_fallback_model(config))


def create_openai_client(config: Config) -> OpenAI:
    """Create OpenAI client from configuration."""
    return OpenAI(
        base_url=config.llm_base_url,
        api_key=config.llm_api_key
    )


def call_llm(
    prompt: str,
    config: Config,
    model: str = None,
    temperature: float = 0.0,
    max_tokens: int | None = None,
) -> str:
    """
    Call LLM with the given prompt.
    
    Args:
        prompt: The prompt to send
        config: Configuration containing LLM settings
        model: Model name (defaults to config.main_model)
        temperature: Temperature setting
        max_tokens: Maximum completion tokens (defaults to 16384)
        
    Returns:
        LLM response text
    """
    if model is None:
        model = config.main_model
    
    if max_tokens is None:
        max_tokens = 16384
    
    client = create_openai_client(config)
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
        )
        return response.choices[0].message.content
    except Exception as error:
        fallback_model = config.fallback_model
        should_retry = (
            fallback_model
            and fallback_model != model
            and _is_access_denied_error(error)
        )
        if not should_retry:
            raise

        logger.warning(
            "Model %s access denied. Retrying with fallback model %s.",
            model,
            fallback_model,
        )
        response = client.chat.completions.create(
            model=fallback_model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
        )
        return response.choices[0].message.content
