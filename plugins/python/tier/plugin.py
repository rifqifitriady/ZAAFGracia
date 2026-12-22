"""Sets `x-tier` from the caller's key id, an optional enrichment.

Bind it with `"input_headers": ["x-api-key-id"]` and `"owned_headers": ["x-tier"]`.
`config.tiers` maps a key id to a tier name; any other key id, and a request
without the header, gets `config.default_tier`. Because the gateway removes `x-tier`
from a request whenever this plugin did not answer, a client cannot choose its own
tier by making the plugin fail; the backend must still treat `x-tier` as set by
the gateway and never use it to authorize. A mapped value that is not a non-empty
string is a configuration slip and sets no tier at all (the header stays absent).
"""

from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    key_id = request.headers.first("x-api-key-id")
    tiers = request.config.get("tiers", {})
    tier = tiers.get(key_id, request.config["default_tier"]) if key_id else request.config["default_tier"]
    if not isinstance(tier, str) or not tier:
        return Continue()
    return Continue([Mutation.set("x-tier", tier)])
