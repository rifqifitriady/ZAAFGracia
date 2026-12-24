"""Sets the `x-gateway` request header to the configured value.

SDK gateway.python/v1: `request` holds method, path (no query), route_id,
request_id, the headers the binding lists in `input_headers`, and `config`, the
binding's `config` object. Bind it with `"owned_headers": ["x-gateway"]`.
"""

from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    return Continue([Mutation.set("x-gateway", request.config["value"])])
