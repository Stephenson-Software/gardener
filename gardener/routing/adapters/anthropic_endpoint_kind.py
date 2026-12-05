"""Adapter: ProviderKind for `"harness": "anthropic-endpoint"`."""
from __future__ import annotations

import dataclasses
from typing import Mapping

from gardener.dispatch import CLAUDE_BIN, Harness, HarnessConfig
from gardener.endpoint import AUTH_HEADERS, DEFAULT_AUTH_HEADER, AnthropicEndpoint, base_url_problem, env_name_problem
from gardener.routing.model import Provider, RoutingError


@dataclasses.dataclass(frozen=True)
class AnthropicEndpointKind:
    """Claude Code against any Anthropic-compatible endpoint (`gardener/endpoint.py`), with no
    wrapper script: gardener sets the child's ANTHROPIC_* environment itself. It *is* Claude
    Code, so it runs with the same argv, tool scoping and write modes as `claude-code`. The
    routing file names the key's variable (`api_key_env`), never the key; the provider's
    `context_tokens` also tells Claude Code the window of a model id it doesn't know."""

    name: str = "anthropic-endpoint"
    settings_keys: frozenset = frozenset({"base_url", "api_key_env", "auth_header", "model", "small_model",
                                          "claude_bin"})

    def validate(self, provider: str, settings: Mapping) -> Mapping:
        where = f"provider {provider!r}"
        for key in ("base_url", "api_key_env"):
            if key not in settings:
                raise RoutingError(f"{where}: harness 'anthropic-endpoint' needs {key!r}")
        problem = base_url_problem(settings["base_url"]) or env_name_problem(settings["api_key_env"])
        if problem:
            raise RoutingError(f"{where}: {problem}")
        auth_header = settings.get("auth_header", DEFAULT_AUTH_HEADER)
        if not isinstance(auth_header, str) or auth_header not in AUTH_HEADERS:
            raise RoutingError(f"{where}: auth_header must be one of {sorted(AUTH_HEADERS)}")
        for key in ("model", "small_model", "claude_bin"):
            if key in settings and not (isinstance(settings[key], str) and settings[key]):
                raise RoutingError(f"{where}: {key} must be a non-empty string")
        return settings

    def harness_config(self, provider: Provider, base: HarnessConfig) -> HarnessConfig:
        s = provider.settings
        endpoint = AnthropicEndpoint(
            base_url=s["base_url"], api_key_env=s["api_key_env"],
            auth_header=s.get("auth_header", DEFAULT_AUTH_HEADER), model=s.get("model"),
            small_model=s.get("small_model"), context_tokens=provider.context_tokens,
        )
        return dataclasses.replace(base, harness=Harness.CLAUDE_CODE, command=(),
                                   claude_bin=s.get("claude_bin", CLAUDE_BIN), model=s.get("model"),
                                   endpoint=endpoint)
