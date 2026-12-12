"""A LiteLLM logging object for managed adapters with content-free callbacks."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from litellm.litellm_core_utils.litellm_logging import Logging


class _ManagedLogging(Logging):
    def __init__(
        self,
        model: str,
        *,
        call_type: str,
        stream: bool,
        include_usage: bool,
        on_dispatch: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        identifier = str(uuid4())
        super().__init__(
            model=model,
            messages=[],
            stream=stream,
            call_type=call_type,
            start_time=datetime.now(UTC),
            litellm_call_id=identifier,
            function_id=identifier,
        )
        self._on_dispatch = on_dispatch
        if include_usage:
            self.stream_options = {"include_usage": True}
        self.update_environment_variables(model, None, {}, {})

    def update_environment_variables(
        self,
        model: str,
        user: object,
        optional_params: object,
        litellm_params: object,
        **kwargs: Any,
    ) -> None:
        # The decorator and native adapters may try to register provider kwargs.
        # Store neither the raw authentication parameters nor external callback inputs.
        super().update_environment_variables(model, None, {}, {})  # type: ignore[no-untyped-call]

    def pre_call(self, *args: Any, **kwargs: Any) -> None:
        if self._on_dispatch is not None:
            self._on_dispatch({"log_event_type": "pre_api_call"})

    def post_call(self, *args: Any, **kwargs: Any) -> None:
        pass

    def success_handler(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def async_success_handler(self, *args: Any, **kwargs: Any) -> None:
        pass

    def failure_handler(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def async_failure_handler(self, *args: Any, **kwargs: Any) -> None:
        pass


def managed_logging(
    model: str,
    *,
    call_type: str,
    stream: bool,
    include_usage: bool = False,
    on_dispatch: Callable[[dict[str, Any]], None] | None = None,
) -> Logging:
    return _ManagedLogging(
        model,
        call_type=call_type,
        stream=stream,
        include_usage=include_usage,
        on_dispatch=on_dispatch,
    )
