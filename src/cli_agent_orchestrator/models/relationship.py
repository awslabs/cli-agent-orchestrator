"""Side-effect-free relationship vocabulary shared by parsers and services."""

VALID_TYPES = frozenset({"relates_to", "contradiction", "supersedes", "derived_from", "part_of"})
VALID_STATUSES = frozenset({"active", "proposal", "rejected", "superseded", "deleted"})
VALID_ORIGINS = frozenset(
    {
        "compiler",
        "content_link",
        "wiki_lint",
        "human",
        "legacy_related_keys",
        "external_import",
        "vault",
        "dream",
    }
)
