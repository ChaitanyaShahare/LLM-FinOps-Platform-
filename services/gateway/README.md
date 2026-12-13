# Gateway Edge Guard

OpenAI-compatible FastAPI edge guard (`edge_plugin`) that sits in front of
[Bifrost](https://github.com/maximhq/bifrost) on the data plane. It authenticates
virtual keys, enforces model, residency, rate-limit, and budget policies, streams
upstream responses with client-disconnect cancellation, and ships usage events to the
control plane (spooling to disk when the control plane is unreachable).

See the repository [README.md](../../README.md) and
[docs/guides/gateway.md](../../docs/guides/gateway.md) for configuration and
deployment instructions.
