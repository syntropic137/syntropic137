#!/bin/sh
# Turn the workspace -> API route on only when platform access is ON (ADR-072),
# render the Envoy v3 JSON config from envoy.base.json + /etc/syn-tools/tools.json
# (ADR-080), and validate it with Envoy before exec.
#
# envoy.base.json gates both /syn-platform routes on the runtime key
# syn_platform.access_enabled, default 0%. Writing 100 here is the only way to
# open them, so an unset or unrecognised value leaves the route absent and no
# workspace request is ever forwarded to the API. Accepts the spellings
# pydantic reads as true for the same variable in the API.
set -eu

switch=/var/lib/syn-envoy-runtime/envoy/syn_platform/access_enabled
mkdir -p "$(dirname "$switch")"
case "$(printf '%s' "${SYN_PLATFORM_ACCESS_ENABLED:-false}" | tr '[:upper:]' '[:lower:]')" in
  1 | true | t | yes | y | on) echo 100 > "$switch" ;;
  *) rm -f "$switch" ;;
esac

# Where Envoy listens for the broker of a job (ADR-080 D9). A volume in every compose file;
# without one the socket is in this container alone, and nobody can reach it.
mkdir -p /run/syn-tool-broker

rendered=/var/lib/syn-envoy-runtime/envoy.json
python3 /usr/local/lib/syn-proxy/render_envoy.py \
  --base /etc/envoy/envoy.base.json \
  --tools "${SYN_TOOLS_CONFIG_PATH:-/etc/syn-tools/tools.json}" \
  --output "$rendered"

/usr/local/bin/envoy --mode validate -c "$rendered"

exec /usr/local/bin/envoy "$@"
