"""The categories a piece of review feedback can belong to (confirmed by Bogdan, 2026-12-05).

One source of truth: the labelling guide, the regex rules, the evaluation and (later) the LLM
prompt all read this list. Changing it is Bogdan's decision, not a code cleanup.
"""

# Order matters only for display. `other` is the fallback and `question` is not a code problem.
DESCRIPTIONS: dict[str, str] = {
    "missing_tests": "The change has no tests, or the tests are too weak or do not cover a case.",
    "error_handling": "Errors, exceptions, null/empty input, timeouts or failures are not handled well.",
    "correctness": "The logic is wrong: bug, wrong behaviour, missed edge case, inverted condition.",
    "ignores_convention": "Breaks a project convention, style rule, API pattern or existing way of doing things.",
    "scope_creep": "The PR changes more than was asked: unrelated edits, a diff that is too big.",
    "dead_or_duplicate_code": "Unused, unreachable or copy-pasted code, or code that duplicates an existing helper.",
    "readability_docs": "Naming, structure, clarity, comments or documentation need to be better.",
    "security": "A security or safety risk: injection, secrets, unsafe input, permissions.",
    "ci_failure": "The agent left the build or CI red (failing checks, test failures, build errors).",
    "question": (
        "Only asks for information or a justification ('why did you do this?'). "
        "A polite request to change code ('can you check X?') belongs to the topic category instead."
    ),
    "other": "Real feedback about the code that fits none of the categories above.",
}

CATEGORIES: tuple[str, ...] = tuple(DESCRIPTIONS)


def is_category(name: str) -> bool:
    """True if name is one of the confirmed categories."""
    return name in DESCRIPTIONS
