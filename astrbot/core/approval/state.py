"""Per-call approval state shared with permission checks."""

import contextvars

APPROVAL_GRANTED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "astrbot_approval_granted", default=False
)
"""True while a gated tool runs after passing the approval gate.

Legacy admin-only checks honor it so approved non-admin callers can proceed.
"""
