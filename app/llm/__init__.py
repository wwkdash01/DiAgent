"""LLM适配层"""

__all__ = ["BaseLLMAdapter", "LLMFactory", "get_llm"]


def __getattr__(name):
    if name in ("BaseLLMAdapter",):
        from . import base
        return getattr(base, name)
    if name in ("LLMFactory", "get_llm"):
        from . import factory
        return getattr(factory, name)
    raise AttributeError(name)
