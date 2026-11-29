# mini-swe-agent attribution

Reference version: mini-swe-agent 2.4.6, commit
`04d809ceab9df28f9adaed044884180159172930`.

- [Repository](https://github.com/SWE-agent/mini-swe-agent/tree/04d809ceab9df28f9adaed044884180159172930)
- [Original license](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/LICENSE.md)
- Local copy: `licenses/mini-swe-agent.txt`.

`sac_harness/environment.py` adapts the subprocess/session/process-group cleanup
pattern from `src/minisweagent/environments/local.py`. Changes: explicit bash,
bounded output collection, normal-exit child cleanup, explicit host opt-in, and
SaC workspace configuration.

`sac_harness/agent.py` adapts the small query → execute → observation loop and
Model/Environment separation from `agents/default.py` and `__init__.py`. This is
a reduced implementation, not a byte-for-byte vendored copy. Pydantic/Jinja,
provider integrations, interactive CLI, SWE-bench runners, global configuration,
and container provisioning were not imported.

The search/fetch SDK, its accounting, fixtures and tests are implemented for SaC.
The upstream MIT notice is retained for adapted portions. No upstream dependencies
are installed at runtime.
