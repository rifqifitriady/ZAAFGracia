-- Sets the `x-gateway` request header to the configured value.
-- SDK gateway.lua/v1: `ctx` holds method, path (no query), route_id,
-- request_id and headers (lowercase name -> list of values, credential
-- headers removed); `config` is the plugin's `config` object.
return {
    before_upstream = function(ctx, config)
        return {
            request_header_mutations = {
                { op = "set", name = "x-gateway", values = { config.value } },
            },
        }
    end,
}
