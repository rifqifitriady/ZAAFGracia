"""SDK `gateway.python/v1` for ZAAF Gracia Python plugins.

    from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream

    @before_upstream
    async def handle(request: Request) -> Continue:
        return Continue([Mutation.set("x-gateway", request.config["value"])])
"""

from .hook import before_upstream
from .types import SDK_VERSION, Continue, Headers, Mutation, Reject, Request

__all__ = ["SDK_VERSION", "Continue", "Headers", "Mutation", "Reject", "Request", "before_upstream"]
