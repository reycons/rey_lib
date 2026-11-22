"""The governed task identity for explicit log interpretation.

RunLog.close owns automatic summary production. AI interpretation remains an
explicit application request; no package or AI execution is part of closing a log.
"""

#: The governed AI task that interprets a run log. No finalization stage runs it
#: (#1305): the application that owns a run asks for it explicitly -- a call or a
#: selected workflow operation -- through ApplicationAI, and AI records what it
#: was sent and what it answered under that call's own parent.
#:
#: **Permanent.** It is half of a standing invariant; the other half is the
#: ``log_interpretation`` task declared in AI settings, which answers it with a
#: profile and an instruction. Renaming or deleting either breaks the pairing
#: that gives LLM_PACKAGE -> LLM_INTERPRETATION a stable semantic owner, and
#: anything that interprets a run log resolves through this name rather than
#: inventing a second log-analysis semantic beside it.
LOG_INTERPRETATION_TASK = "log_interpretation"
