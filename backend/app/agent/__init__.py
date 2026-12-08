"""Phase 4: the text-first conversational sales agent.

The model (behind :class:`app.agent.provider.LLMProvider`) handles language and
dialogue; everything with business consequences - identity and consent gates,
the call state machine, stock, prices, orders, read-back and confirmation,
callbacks, complaints, escalations and do-not-call - is decided by backend code
through the restricted tool registry. Entry point: :class:`app.agent.orchestrator.CallAgent`.
"""
