# LLM FinOps Python SDK

Lightweight helper (`llm-finops-sdk`) for sending FinOps attribution headers
(`x-llm-*` and W3C `traceparent`) to the Gateway Edge Guard and recording business
outcomes against the control plane for unit-economics reporting.

```python
from openai import OpenAI
from llm_finops_sdk import FinOpsContext

ctx = FinOpsContext(
    gateway_url="http://localhost:8081/v1",
    virtual_key="<virtual key>",
    use_case="uc-support-ticket",
    control_plane_url="http://localhost:8090",
    control_plane_api_key="<ingest api key>",
)
client = OpenAI(base_url=ctx.gateway_url, api_key=ctx.virtual_key)
client.chat.completions.create(
    model="claude-haiku-5-5",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers=ctx.headers(workflow_id="wf-1"),
)
ctx.record_outcome(workflow_id="wf-1", outcome="ticket_resolved", units_completed=1)
```

`region` is optional: set it only if your gateway runs with `TRUST_CLIENT_REGION=true`
and needs the caller's processing region. The SDK has no user interface; dashboards are
in the web UI (`apps/web`) and the control-plane API (`GET /v1/dashboards/cfo`). Full
installation: [docs/INSTALLATION.md](../../docs/INSTALLATION.md).
