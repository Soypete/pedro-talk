"""pedro-worker: the background loop that turns what you said into a safe request.

Utterance → proposal from a closed catalog (background model) → deterministic
validation → caller identity from runtime config → Kei through Agentware's
``KeiProxyEvaluator`` → fixture handler → metadata-only audit → ``AgentResult``.
"""

__version__ = "0.8.0"
