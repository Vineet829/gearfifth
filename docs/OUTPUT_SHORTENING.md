# Repeated tool observations

Gear Fifth executes each directory listing and its policy checks normally. When a
large result repeats in the current model context, it can send an exact reference
to the earlier observation. When a result changes, the existing delta mechanism
can send the changed lines instead. Short results stay whole when that is cheaper.
Directory listings now share this path with reads, searches and other supported
observations; there is no extra setting or model call.

The session journal retains full tool results. References only point to visible
observations, and are expanded before their bases leave context. Resume, rewind
and compaction use the existing history rules. Modified or shortened outputs and
workspace-instruction carriers retain their existing protections. An explicit
request to list again still performs a fresh listing, including denial and error
handling. Read-only subagents use the same selector with their own isolated histories, as
described below. Failed results are kept whole and cannot serve as bases.

## Tests and tradeoffs

`tests/python/test_list_shortening.py` covers repeated and changed listings,
policy rechecks, full output on request, resume, compaction and
instruction-bearing results. Shortening
reduces request bytes only when a large result repeats in visible context; short
results, changed arguments, denials and failures stay whole. These are scripted
checks of request content. The effect on native token counts and model quality
has not been measured, and no claim of an advantage follows from them.

## Subagent observations

Each read-only subagent now applies this selector only to its own visible results.
References never point into the parent conversation or another subagent. Its full
results remain in scoped `helper_tool_finished` journal events, while only the
subagent's answer enters parent context. Resume retains this isolation and restores
edit-read authority only from direct parent tool outcomes. Subagent call IDs share
the existing normalization rules to avoid ambiguous references. See the
[subagent contract](AGENT_PROFILES.md#context-cost-and-verification).

`tests/python/test_helper_shortening.py` covers full journals with a private
short context, exact deltas for changed reads, full output on request, unique
IDs, instruction-bearing results, new denials or missing files, separate
reference bases for subagents and the parent, current note revisions, and resume
without replaying private context. Added durable evidence costs local storage
and I/O. Native tokens and model-quality effects have not been measured.
