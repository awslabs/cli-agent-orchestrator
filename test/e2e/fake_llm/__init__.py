"""A scripted, keyless stand-in for a model API, for e2e tests of real agent CLIs."""

from test.e2e.fake_llm.server import FakeAnthropicServer, Reply, echo_last_user_text

__all__ = ["FakeAnthropicServer", "Reply", "echo_last_user_text"]
