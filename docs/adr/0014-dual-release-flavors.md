# One codebase, two release flavors: enterprise gateway SDK vs open models

**Status: accepted**

NeoFlow ships as two deployment flavors from a single codebase and image recipe. The **enterprise** flavor installs `ai-center-runtime` (the company model-invocation SDK, published on PyPI) and runs model traffic through the AI Center Model Gateway Relay: the platform injects the gateway template/credential/operations trio, every call carries Invocation attribution, and platform-header callers authenticate via the gateway context. The **open** flavor installs no company SDK: model calls go direct to any OpenAI-compatible endpoint (`LLM_BASE_URL`/`LLM_API_KEY`/`LLM_MODEL_ID`, enabled by `NEOFLOW_LLM_MODE=direct`), and the Supabase user flows serve the web UI.

The flavor boundary is the dependency list, not the code. `Dockerfile.api` takes `ARG FLAVOR` (default `enterprise`; compose exposes it as `NEOFLOW_FLAVOR`): enterprise installs `requirements.enterprise.txt` (runtime base + `ai-center-runtime`), open installs `requirements.runtime.txt` alone. `services/platform_model_client.py` treats the SDK as an optional import — when the package is absent, the module degrades explicitly instead of crashing on ImportError: `model_access_mode` can only return `direct` or `unconfigured` (never `relay`), relay calls fail closed with `MODEL_CAPABILITY_UNAVAILABLE`, invocation binding becomes a no-op, and the fallback `PlatformModelError` keeps the same shape (`reason`/`message`/`status`) so consumers' catch semantics are identical. Both flavors share one test suite; degraded behavior is covered by tests that reload the module with the SDK blocked from `sys.modules`.

This also fixes a latent breakage the 2026-10-08 branch merge exposed: the slim runtime image's dependency list never included `ai-center-runtime`, yet the code imported it unconditionally — the published image booted but failed on the first model call or `/api/health/config`. Making the SDK optional turns that hard failure into the designed boundary above.

## Considered Options

- **Two long-lived release branches**: rejected — reproduces exactly the single-developer drift (hotfixes landing on the packaging branch, never flowing back) that the 2026-10-08 merge session had to reconcile.
- **Two independent Dockerfiles/images**: rejected — duplicates build and release plumbing for what is a one-package difference; a build argument keeps the delta visible in one place.
- **Conditionally removing relay code paths in the open flavor**: rejected — the largest possible diff, untestable as one system, and the relay paths cost nothing when the SDK is absent (fail closed).

## Consequences

- Building the open flavor is `NEOFLOW_FLAVOR=open docker compose ... build`; enterprise stays the zero-argument default so existing deployments keep working — and now actually install the SDK they were already supposed to have.
- The open flavor's model contract stays zero-new-config (Laziness audit, ADR-0013 session): any OpenAI-compatible endpoint, no provider catalog.
- `ai-center-runtime` version bumps touch `requirements.enterprise.txt` and `requirements.txt`; the runtime base list stays SDK-free by design.
