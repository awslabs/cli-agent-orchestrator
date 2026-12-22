"""The total validator for candidate Agent Plugin directories.

:func:`validate_plugin` answers, for **any** directory, whether it is a loadable
Agent Plugin and what components it contains — and it never raises. The CLI, the
HTTP API, the web panel, the installer, and CI all need the same structured
answer, and three of those five must render *partial* success, so a total
function returning a report is the only shape that serves all five. This is
correctness property P1.

Schema handling is offline by construction (§5.2 forbids retrieving a schema
while loading a plugin): the schemas are read from bytes committed under
``schemas/agent_plugins/<version>/`` via ``importlib.resources``, one folder per
supported specification version (1.0.0 and 1.1.0), and the
``referencing`` registry handed to ``jsonschema`` **refuses every retrieval**, so
an unexpected ``$ref`` raises instead of quietly becoming a network call.

MCP components
--------------
``mcp.json`` is detected here and mapped by delegation: :func:`_map_mcp` calls
``mcp_mapping.load_and_map``, so the report carries ``mcp_present`` and the mapped
servers. This module owns no expansion or schema logic for MCP itself — the
placeholder rules, the transport matrix, and the ``mcp.schema.json`` validation
all live in ``mcp_mapping``, and delivery into agent profiles lives in
``mcp_delivery``. Keeping all three separate is what lets this module stay a
*total function over a directory* with no notion of where the result goes.

(Increment 1 stopped at detection: it recorded ``mcp_present=True`` with an "MCP
not supported in this CAO version" finding and read nothing, which is what §11.3
rule 1 and §7.2.2 rule 4 prescribe for an unsupported component type. Increment 2
replaced that finding with real mapping. Whichever increment, **an unusable
``mcp.json`` never affects the plugin's skills** — §7.2.2.2, §10.1.)
"""

from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource

from cli_agent_orchestrator.agent_plugins.containment import canonical_root, resolve_within_root
from cli_agent_orchestrator.agent_plugins.models import (
    Author,
    DiscoveredSkill,
    Finding,
    PluginManifest,
    PluginValidationReport,
    Severity,
)

logger = logging.getLogger(__name__)

# --- Pinned schema location -------------------------------------------------
# Vendored under the existing ``schemas`` package, so the wheel ships them via
# the existing ``[tool.hatch.build.targets.wheel] packages`` entry with no
# packaging change. ``1.0.0`` is not a Python identifier, so the files are
# reached by traversal rather than as a subpackage. One folder per version.
_SCHEMA_PACKAGE = "cli_agent_orchestrator.schemas"
_SCHEMA_SUBPATH = ("agent_plugins",)

PLUGIN_SCHEMA_FILENAME = "plugin.schema.json"
MCP_SCHEMA_FILENAME = "mcp.schema.json"

#: The version a caller gets when it names none. This is the pre-1.1.0 seam: every
#: function below that reads a pinned schema takes the version as its LAST optional
#: argument, so a call written before 1.1.0 existed still means 1.0.0.
DEFAULT_SPEC_VERSION = "1.0.0"
_HOOKS_FILENAME = "hooks.json"


@dataclass(frozen=True)
class SpecRules:
    """What differs between the specification versions CAO supports.

    There is exactly one table of these (:data:`_SPEC_RULES`), and one function that
    picks a row from a declared ``$schema`` (:func:`rules_for_schema_id`). Both
    ``validation`` and ``mcp_mapping`` go through it, so a version cannot be accepted
    by one and rejected by the other. Everything else a version changes comes from
    its vendored schema bytes (for example the new 1.1.0 manifest fields and the
    per-server ``extensions``), not from code.
    """

    version: str

    strict_extensions: bool
    """``True`` from 1.1.0: ``extensions`` is validated like any other field, so a
    non-object ``extensions`` or a non-object namespace value is FATAL (§5.2, §8.1).
    ``False`` for 1.0.0: a non-object ``extensions`` is reported and ignored, and the
    contents of an object are never validated (1.0.0 §8.1)."""

    hooks_component: bool
    """``True`` from 1.1.0, where ``hooks.json`` is a component type (§6.1, §7.3).
    CAO does not support it, and says so once, without reading the file (§11.3)."""


# Oldest first. Adding a version is one row here, a folder under ``schemas/``, and an
# entry in ``scripts/vendor_agent_plugins_schemas.py``; ``test_schema_pin_versions.py``
# fails if the three disagree.
_SPEC_RULES: Dict[str, SpecRules] = {
    "1.0.0": SpecRules("1.0.0", strict_extensions=False, hooks_component=False),
    "1.1.0": SpecRules("1.1.0", strict_extensions=True, hooks_component=True),
}


def supported_spec_versions() -> Tuple[str, ...]:
    """The Agent Plugins versions CAO accepts, oldest first."""
    return tuple(_SPEC_RULES)


def _rules_of(version: str) -> SpecRules:
    rules = _SPEC_RULES.get(version)
    if rules is None:
        raise SchemaUnavailableError(f"Unknown Agent Plugins version: {version!r}")
    return rules


def rules_for_schema_id(declared: Any, filename: str) -> Optional[SpecRules]:
    """The rules a declared ``$schema`` selects, or ``None`` if CAO supports no such version.

    The one place a declared identifier becomes a version (§5.2: "select locally
    supported rules from ``$schema``"). ``filename`` says which document kind is
    declared, so a manifest identifier never selects MCP rules. Nothing is fetched:
    the identifiers come from the vendored bytes. May raise
    :class:`SchemaUnavailableError` when those bytes are unreadable, which is CAO's
    defect and not the plugin's.
    """
    for version, rules in _SPEC_RULES.items():
        if declared == supported_schema_id(filename, version):
            return rules
    return None


def unsupported_version_hint(filename: str) -> str:
    """Names every supported version and identifier, for an 'unsupported' message."""
    parts = [f"{version} ({supported_schema_id(filename, version)!r})" for version in _SPEC_RULES]
    return "This CAO version supports Agent Plugins " + " and ".join(parts) + "."


# Fixed component locations (§6.1). CAO looks *only* here — never by search.
_SKILLS_DIRNAME = "skills"
_MCP_FILENAME = "mcp.json"
_MANIFEST_FILENAME = "plugin.json"


class SchemaUnavailableError(RuntimeError):
    """Raised when a vendored schema cannot be read or parsed.

    This is **CAO's** defect — a truncated wheel, a bad vendoring run, a file
    deleted from an installed package — not the plugin's. It is a distinct type
    rather than a finding because the difference is actionable in opposite
    directions: a plugin defect means fix or distrust the plugin, while this
    means the CAO installation is broken and *every* plugin will fail the same
    way.

    :func:`validate_plugin` still converts it into a ``FATAL`` finding rather
    than propagating — the validator is total — but the finding it produces
    carries :data:`CAO_SCHEMA_UNAVAILABLE` and says whose fault it is, so the
    distinction survives into what an operator actually reads. See
    :attr:`PluginValidationReport.blocked_by_cao`.
    """


#: Backwards-compatible alias. The old name described *where* the schema came
#: from; the new one describes what went wrong, which is what a caller needs.
PinnedSchemaError = SchemaUnavailableError

#: Finding code for "CAO could not load its own schema". Deliberately namespaced
#: ``cao.`` rather than ``schema.`` or ``manifest.``: every other code in a
#: report describes something about the *plugin*, and grouping this with them is
#: exactly the conflation that makes a packaging failure look like a bad plugin.
CAO_SCHEMA_UNAVAILABLE = "cao.schema_unavailable"


def _schema_unavailable_finding(exc: Exception, *, path: Optional[str] = None) -> Finding:
    """Build the FATAL finding for a CAO-side schema failure.

    One constructor, used by every call site, so the message cannot drift between
    the manifest path and the MCP path — an operator hitting this on two
    different plugins must not get two different explanations of one fault.
    """
    return Finding(
        severity=Severity.FATAL,
        code=CAO_SCHEMA_UNAVAILABLE,
        spec_ref="§5.2",
        message=(
            f"This is a problem with the CAO installation, not with the plugin: "
            f"CAO could not load its own pinned Agent Plugins schema ({exc}). "
            f"Every plugin will fail validation until it is fixed. Reinstall CAO, "
            f"or re-vendor the schemas with `make refresh-agent-plugins-schemas` "
            f"if you are working in a checkout."
        ),
        path=path,
    )


@lru_cache(maxsize=None)
def load_pinned_schema(filename: str, version: str = DEFAULT_SPEC_VERSION) -> Dict[str, Any]:
    """Read one vendored schema of one specification version, with no network access.

    Cached: the bytes are immutable for the life of the process and validation
    runs once per plugin per install, list, and CI check.
    """
    if filename not in (PLUGIN_SCHEMA_FILENAME, MCP_SCHEMA_FILENAME):
        raise SchemaUnavailableError(f"Unknown pinned schema: {filename!r}")
    _rules_of(version)
    try:
        anchor = resources.files(_SCHEMA_PACKAGE)
        for part in (*_SCHEMA_SUBPATH, version):
            anchor = anchor.joinpath(part)
        raw = anchor.joinpath(filename).read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
        raise SchemaUnavailableError(
            f"Vendored schema {filename!r} is not readable: {exc}"
        ) from exc
    try:
        parsed: Dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SchemaUnavailableError(
            f"Vendored schema {filename!r} is not valid JSON: {exc}"
        ) from exc
    return parsed


def _refuse_retrieval(uri: str) -> Resource:
    """Registry hook that refuses every remote schema retrieval (§5.2).

    Making this an explicit, loud failure rather than a silent fetch is the
    point: if a future schema revision introduces a ``$ref`` CAO has not
    vendored, validation must break visibly in CI instead of opening a network
    connection at plugin-load time.
    """
    # `referencing`'s exceptions and Registry are attrs-generated; mypy reads
    # their synthesized __init__ signatures wrongly and reports phantom
    # call-arg errors against unrelated builtins. Both kwargs are correct and
    # are exercised by test_schema_pin.py::TestRegistryRefusesRetrieval.
    raise NoSuchResource(ref=uri)  # type: ignore[call-arg]


@lru_cache(maxsize=None)
def _offline_validator(
    filename: str, fragment: Optional[str] = None, version: str = DEFAULT_SPEC_VERSION
) -> Draft202012Validator:
    """Build a ``Draft202012Validator`` bound to an offline-only registry.

    ``fragment`` selects a subschema by JSON pointer (for example
    ``"#/$defs/stdioServer"``) instead of the whole document. That is what lets
    one server entry be validated on its own, so a defect in one entry does not
    have to invalidate the file that contains it (review 4 item 3 on #584). The
    validator is built from a ``$ref`` into the *same* registry rather than by
    reaching into ``schema["$defs"]`` directly, so sibling ``$ref``s inside the
    fragment still resolve.

    ``fragment`` participates in the cache key. It must stay hashable -- this is
    ``lru_cache(maxsize=None)``, so a mutable argument here would be a hard error
    rather than a slow path.

    ``version`` selects the vendored folder, and the registry holds only THAT
    version's two documents: a 1.1.0 validator cannot resolve a 1.0.0 identifier, and
    neither can resolve anything that is not vendored.
    """
    schema = load_pinned_schema(filename, version)
    registry: Registry = Registry(retrieve=_refuse_retrieval).with_resources(  # type: ignore[call-arg]
        [
            (
                str(load_pinned_schema(name, version).get("$id", name)),
                Resource.from_contents(load_pinned_schema(name, version)),
            )
            for name in (PLUGIN_SCHEMA_FILENAME, MCP_SCHEMA_FILENAME)
        ]
    )
    if fragment:
        schema_id = load_pinned_schema(filename, version).get("$id")
        if not isinstance(schema_id, str) or not schema_id:
            raise SchemaUnavailableError(f"Vendored schema {filename!r} declares no $id")
        return Draft202012Validator({"$ref": f"{schema_id}{fragment}"}, registry=registry)
    return Draft202012Validator(schema, registry=registry)


@lru_cache(maxsize=None)
def supported_schema_id(filename: str, version: str = DEFAULT_SPEC_VERSION) -> str:
    """Return the canonical ``$id`` of a vendored schema of one version.

    Read from the vendored bytes rather than hardcoded, so refreshing the pin to
    a new specification version cannot leave a stale identifier behind in code.
    """
    schema_id = load_pinned_schema(filename, version).get("$id")
    if not isinstance(schema_id, str) or not schema_id:
        raise SchemaUnavailableError(f"Vendored schema {filename!r} declares no $id")
    return schema_id


@lru_cache(maxsize=None)
def _known_manifest_fields(version: str = DEFAULT_SPEC_VERSION) -> Tuple[str, ...]:
    """Top-level manifest fields the pinned schema of one version recognizes.

    Derived from the schema's own ``properties`` so the "unknown top-level
    field" tolerance below stays tied to the pinned bytes instead of drifting
    against a hand-maintained list. That is also how 1.1.0 accepts
    ``displayName``, ``privacyPolicyUrl`` and ``termsOfServiceUrl`` while 1.0.0
    keeps reporting and ignoring them.
    """
    properties = load_pinned_schema(PLUGIN_SCHEMA_FILENAME, version).get("properties", {})
    return tuple(sorted(properties)) if isinstance(properties, dict) else ()


# --- Validation -------------------------------------------------------------


def validate_plugin(root: Path) -> PluginValidationReport:
    """Validate a candidate Agent Plugin directory. Never raises.

    Args:
        root: Any directory. It need not exist, be readable, or be a plugin.

    Returns:
        A :class:`PluginValidationReport`. ``report.loadable`` is ``True`` iff no
        finding has ``FATAL`` severity — derived, never set independently.
    """
    root_path = Path(root)
    try:
        return _validate_plugin_inner(root_path)
    except Exception as exc:  # pragma: no cover - the totality backstop
        # P1 says validation is total. Anything that escapes the per-step
        # handling below is a CAO bug, but it must still surface as a report:
        # every caller of this function renders findings, and three of them
        # cannot handle an exception without failing an operator's whole
        # command over one bad plugin.
        logger.exception("Unexpected error while validating agent plugin at %s", root_path)
        return PluginValidationReport(
            root=root_path,
            findings=(
                Finding(
                    severity=Severity.FATAL,
                    code="internal.error",
                    spec_ref="§11.3",
                    message=f"Internal error while validating this plugin: {exc}",
                ),
            ),
        )


def _validate_plugin_inner(root_path: Path) -> PluginValidationReport:
    findings: List[Finding] = []

    root_real = canonical_root(root_path)
    if root_real is None or not os.path.isdir(root_real):
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="plugin.root_invalid",
                spec_ref="§4.2",
                message=f"Not a readable directory: {root_path}",
            )
        )
        return PluginValidationReport(root=root_path, findings=tuple(findings))
    root_dir = Path(root_real)

    manifest_data, rules, manifest_findings = _read_manifest(root_dir)
    findings.extend(manifest_findings)
    if manifest_data is None or rules is None:
        # A fatal manifest violation rejects the plugin *before any component
        # loads* (§5.2, AC4): discover nothing.
        return PluginValidationReport(root=root_dir, findings=tuple(findings))

    sanitized, tolerance_findings = _apply_manifest_tolerances(manifest_data, rules)
    findings.extend(tolerance_findings)

    findings.extend(_schema_findings(sanitized, rules))
    if any(f.severity is Severity.FATAL for f in findings):
        return PluginValidationReport(root=root_dir, findings=tuple(findings))

    manifest = _build_manifest(sanitized)

    skills, skill_findings = _discover_skills(root_dir)
    findings.extend(skill_findings)

    mcp_present, mcp_servers, mcp_findings = _map_mcp(root_dir, manifest)
    findings.extend(mcp_findings)

    findings.extend(_hooks_findings(root_dir, rules))

    return PluginValidationReport(
        root=root_dir,
        manifest=manifest,
        skills=tuple(skills),
        mcp_present=mcp_present,
        mcp_servers=mcp_servers,
        findings=tuple(findings),
    )


def _read_manifest(
    root_dir: Path,
) -> Tuple[Optional[Dict[str, Any]], Optional[SpecRules], List[Finding]]:
    """Locate, read, and JSON-parse ``plugin.json``, and pick its version's rules.

    Returns ``(None, None, findings)`` for every fatal outcome. The manifest lives
    at a fixed location (§6.1) and is looked for nowhere else.
    """
    findings: List[Finding] = []

    contained = resolve_within_root(root_dir, _MANIFEST_FILENAME)
    if contained is None:
        # §4.1's first ladder rung: plugin.json outside the root rejects the
        # whole plugin, not just a component.
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.escapes_root",
                spec_ref="§4.1",
                message="plugin.json resolves outside the plugin root",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    if not contained.exists():
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.missing",
                spec_ref="§4.2",
                message="No plugin.json at the plugin root",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    if not contained.is_file():
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.not_a_file",
                spec_ref="§4.2",
                message="plugin.json exists but is not a regular file",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    try:
        raw = contained.read_bytes()
    except OSError as exc:
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.unreadable",
                spec_ref="§5.1",
                message=f"plugin.json could not be read: {exc}",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.invalid_encoding",
                spec_ref="§5.1",
                message=f"plugin.json is not valid UTF-8: {exc}",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.invalid_json",
                spec_ref="§5.1",
                message=f"plugin.json is not valid JSON: {exc}",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    if not isinstance(parsed, dict):
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.not_an_object",
                spec_ref="§5.2",
                message="plugin.json must be a JSON object",
                path=_MANIFEST_FILENAME,
            )
        )
        return None, None, findings

    rules, schema_findings = _check_schema_declaration(parsed)
    if schema_findings or rules is None:
        return None, None, findings + schema_findings

    return parsed, rules, findings


def _check_schema_declaration(
    manifest: Dict[str, Any],
) -> Tuple[Optional[SpecRules], List[Finding]]:
    """Select validation rules from ``$schema`` (§5.2, §5.3).

    A recognized canonical identifier selects that version's locally pinned rules;
    an unrecognized one rejects the plugin and reports the unsupported version,
    naming every version CAO supports. No network retrieval happens in either
    branch -- an unknown ``$schema`` is a rejection, never a fetch.
    """
    declared = manifest.get("$schema")
    if not isinstance(declared, str) or not declared:
        return None, [
            Finding(
                severity=Severity.FATAL,
                code="manifest.schema_missing",
                spec_ref="§5.3",
                message="plugin.json must declare a '$schema' string",
                path=_MANIFEST_FILENAME,
            )
        ]

    try:
        rules = rules_for_schema_id(declared, PLUGIN_SCHEMA_FILENAME)
        hint = unsupported_version_hint(PLUGIN_SCHEMA_FILENAME) if rules is None else ""
    except SchemaUnavailableError as exc:
        return None, [_schema_unavailable_finding(exc)]

    if rules is None:
        return None, [
            Finding(
                severity=Severity.FATAL,
                code="manifest.schema_unsupported",
                spec_ref="§5.2",
                message=f"Unsupported plugin manifest schema {declared!r}. {hint}",
                path=_MANIFEST_FILENAME,
            )
        ]
    return rules, []


def _apply_manifest_tolerances(
    manifest: Dict[str, Any], rules: SpecRules
) -> Tuple[Dict[str, Any], List[Finding]]:
    """Strip the non-fatal manifest deviations the declared version allows.

    The manifest is **closed** (§5.2): the pinned schema sets
    ``additionalProperties: false``, so anything left in the document after this
    pass and rejected by the schema is fatal. The tolerances are applied here
    rather than by loosening the schema, so the closed-ness stays visible in the
    vendored bytes. Agent Plugins 1.0.0 carves out two:

    1. **An unrecognized top-level field** (§5.2) — reported, ignored, plugin
       still loads. Every version.
    2. **A non-object ``extensions``** (1.0.0 §8.1) — reported, ignored, plugin
       still loads. **1.0.0 only.**

    From 1.1.0 the second is gone: §5.2 makes every schema violation but an unknown
    field fatal and §8.1 requires ``extensions`` and each of its members to be
    objects, so ``extensions`` is left for the schema to validate
    (``rules.strict_extensions``). The contents of a namespace OBJECT are still
    never looked at, in either version.

    A well-formed 1.0.0 ``extensions`` object is dropped **without a finding and
    without validating its contents**: CAO implements no reverse-domain
    namespace (M2 is deliberately unresolved), and §8.1 requires an
    unimplemented namespace be ignored *without* validating what is inside it.
    Letting the schema see it would validate it. (Under 1.0.0 that includes a
    namespace whose value is not an object: it is ignored unvalidated, as its
    §8.1 says.)
    """
    findings: List[Finding] = []
    sanitized = dict(manifest)

    if "extensions" in sanitized and not rules.strict_extensions:
        extensions = sanitized.pop("extensions")
        if not isinstance(extensions, dict):
            findings.append(
                Finding(
                    severity=Severity.WARNING,
                    code="manifest.extensions_not_object",
                    spec_ref="§8.1",
                    message=(
                        "'extensions' must be an object; the member was ignored and "
                        "the plugin still loaded"
                    ),
                    path=_MANIFEST_FILENAME,
                )
            )
        # An object-valued `extensions` names only namespaces CAO does not
        # implement, so it is ignored silently — no finding, no validation.

    known = set(_known_manifest_fields(rules.version))
    for field_name in sorted(set(sanitized) - known):
        sanitized.pop(field_name)
        findings.append(
            Finding(
                severity=Severity.WARNING,
                code="manifest.unknown_field",
                spec_ref="§5.2",
                message=(
                    f"Unrecognized top-level manifest field {field_name!r} was ignored; "
                    f"the plugin still loaded"
                ),
                path=_MANIFEST_FILENAME,
            )
        )

    return sanitized, findings


def _schema_findings(sanitized: Dict[str, Any], rules: SpecRules) -> List[Finding]:
    """Validate the sanitized manifest against its version's pinned, offline schema."""
    try:
        validator = _offline_validator(PLUGIN_SCHEMA_FILENAME, None, rules.version)
    except SchemaUnavailableError as exc:
        return [_schema_unavailable_finding(exc)]

    errors = sorted(
        validator.iter_errors(sanitized),
        key=lambda error: (list(map(str, error.absolute_path)), error.message),
    )

    findings: List[Finding] = []
    for error in errors:
        location = ".".join(str(part) for part in error.absolute_path)
        is_name = bool(error.absolute_path) and error.absolute_path[0] == "name"
        findings.append(
            Finding(
                severity=Severity.FATAL,
                code="manifest.name_invalid" if is_name else "manifest.invalid",
                # §5.5 constrains the name specifically; everything else is the
                # closed-manifest rule in §5.2.
                spec_ref="§5.5" if is_name else "§5.2",
                message=(f"{location}: {error.message}" if location else error.message),
                path=_MANIFEST_FILENAME,
            )
        )
    return findings


def _build_manifest(sanitized: Dict[str, Any]) -> PluginManifest:
    """Build the validated manifest view. Only called after schema success."""
    raw_author = sanitized.get("author")
    author = (
        Author(
            name=raw_author.get("name"),
            email=raw_author.get("email"),
            url=raw_author.get("url"),
        )
        if isinstance(raw_author, dict)
        else None
    )
    keywords = sanitized.get("keywords")
    return PluginManifest(
        schema_id=str(sanitized["$schema"]),
        name=str(sanitized["name"]),
        version=sanitized.get("version"),
        description=sanitized.get("description"),
        author=author,
        homepage=sanitized.get("homepage"),
        repository=sanitized.get("repository"),
        license=sanitized.get("license"),
        keywords=tuple(keywords) if isinstance(keywords, list) else (),
    )


def _discover_skills(root_dir: Path) -> Tuple[List[DiscoveredSkill], List[Finding]]:
    """Discover skills as immediate, non-recursive children of ``skills/``.

    Each skill is validated **independently**: one broken skill is skipped with a
    report and its siblings still load (§7.1, property P7). Children are
    iterated in sorted order so both the discovered set and the finding order
    are independent of ``os.scandir`` ordering (Requirement 12.2).
    """
    findings: List[Finding] = []
    discovered: List[DiscoveredSkill] = []

    contained = resolve_within_root(root_dir, _SKILLS_DIRNAME)
    if contained is None:
        findings.append(
            Finding(
                severity=Severity.SKIPPED,
                code="skills.escapes_root",
                spec_ref="§4.1",
                message="'skills' resolves outside the plugin root; no skills were loaded",
                path=_SKILLS_DIRNAME,
            )
        )
        return discovered, findings

    if not contained.exists():
        # §6.2: a missing fixed component location is not an error.
        return discovered, findings

    if not contained.is_dir():
        findings.append(
            Finding(
                severity=Severity.SKIPPED,
                code="skills.not_a_directory",
                spec_ref="§6.2",
                message=(
                    "'skills' exists but is not a directory; the skills component "
                    "type was skipped"
                ),
                path=_SKILLS_DIRNAME,
            )
        )
        return discovered, findings

    try:
        children = sorted(contained.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        findings.append(
            Finding(
                severity=Severity.SKIPPED,
                code="skills.unreadable",
                spec_ref="§6.2",
                message=f"'skills' could not be listed: {exc}",
                path=_SKILLS_DIRNAME,
            )
        )
        return discovered, findings

    for child in children:
        if child.name.startswith("."):
            continue  # dot-entries are never skills
        rel = f"{_SKILLS_DIRNAME}/{child.name}"

        if resolve_within_root(root_dir, child) is None:
            findings.append(
                Finding(
                    severity=Severity.SKIPPED,
                    code="skill.escapes_root",
                    spec_ref="§4.1",
                    message=f"Skill '{child.name}' resolves outside the plugin root; skipped",
                    path=rel,
                )
            )
            continue

        if not child.is_dir():
            continue  # a stray file under skills/ is not a skill candidate

        skill_md = child / "SKILL.md"
        if resolve_within_root(root_dir, skill_md) is None:
            findings.append(
                Finding(
                    severity=Severity.SKIPPED,
                    code="skill.escapes_root",
                    spec_ref="§4.1",
                    message=(
                        f"SKILL.md for skill '{child.name}' resolves outside the "
                        f"plugin root; skipped"
                    ),
                    path=f"{rel}/SKILL.md",
                )
            )
            continue

        if not skill_md.is_file():
            findings.append(
                Finding(
                    severity=Severity.SKIPPED,
                    code="skill.missing_skill_md",
                    spec_ref="§7.1",
                    message=f"Skill directory '{child.name}' has no SKILL.md; skipped",
                    path=rel,
                )
            )
            continue

        try:
            # CAO's own loader is the authority here on purpose: it enforces the
            # same folder-name == frontmatter-name equality the Agent Skills
            # specification requires, and projection depends on that equality
            # holding (the projected link is named with the unprefixed skill
            # name). Validating with anything looser would admit skills that
            # then fail at delivery time.
            from cli_agent_orchestrator.utils.skills import validate_skill_folder

            metadata = validate_skill_folder(child)
        except Exception as exc:
            findings.append(
                Finding(
                    severity=Severity.SKIPPED,
                    code="skill.invalid",
                    spec_ref="§7.1",
                    message=f"Skill '{child.name}' is invalid and was skipped: {exc}",
                    path=rel,
                )
            )
            continue

        # After `validate_skill_folder`, because a skill that is invalid on its own
        # terms should say so rather than report a nested-link detail as its reason.
        tree_finding = _validate_skill_tree(root_dir, child, rel)
        if tree_finding is not None:
            findings.append(tree_finding)
            continue

        # The Agent Skills limits CAO's loader does not check (#1154). WARNING,
        # not SKIPPED: CAO loads and delivers such a skill, but another client may
        # reject the same package, so the author is told and nothing is dropped.
        from cli_agent_orchestrator.utils.skills import agent_skills_limit_violations

        for code, detail in agent_skills_limit_violations(child):
            findings.append(
                Finding(
                    severity=Severity.WARNING,
                    code=code,
                    spec_ref="§7.1",
                    message=(
                        f"Skill '{child.name}' breaks an Agent Skills limit CAO does not "
                        f"enforce, so another client may reject it: {detail}"
                    ),
                    path=f"{rel}/SKILL.md",
                )
            )

        discovered.append(
            DiscoveredSkill(
                name=metadata.name,
                directory=child,
                description=metadata.description or "",
            )
        )

    return discovered, findings


#: One directory whose subtree still has to be validated: where it is, its canonical
#: path, the ``skills/<name>/...`` path to report findings under, and the set of
#: canonical directories that are OPEN on the route that reached it. That last field
#: is the cycle detector: a directory symlink resolving to any of them closes a loop.
_PendingTree = Tuple[Path, Path, str, FrozenSet[Path]]


def _validate_skill_tree(root_dir: Path, skill_dir: Path, rel: str) -> Optional[Finding]:
    """Validate everything a copy would recursively touch. §4.1, review 4 item 2.

    The top-level checks in ``_discover_skills`` only look at ``skills/<name>``
    and its ``SKILL.md``. Copy mode then runs ``copytree`` over the whole subtree,
    so a nested link is *dereferenced* at projection time -- long after
    validation said the skill was fine. This closes that gap by walking the tree
    the copy will walk, before anything is copied.

    Why one ``os.walk`` is not enough
    ---------------------------------
    ``os.walk(..., followlinks=False)`` inspects a directory symlink and then
    never looks *inside* it, so a single walk validated the link and nothing
    under it. ``skills/inspection/assets -> ../../shared`` is contained and
    therefore permitted, but ``shared/evil -> /etc/passwd`` sits in a subtree no
    walk ever entered -- and ``copytree(..., symlinks=False)`` dereferences the
    whole chain, so the external bytes reached the live skill store with zero
    findings. Each permitted directory symlink's target is therefore validated as
    its own tree, before anything can dereference its descendants.

    Deliberately applied to NESTED entries only. ``os.walk`` always descends the
    directory it is given, even with ``followlinks=False``, and §4.1 explicitly
    permits ``skills/<name>`` to itself be a symlink whose target resolves inside
    the root (``test_skill_symlink_inside_the_root_is_permitted``). Rejecting the
    walk root would break that permitted shape.

    Termination is a requirement, not a hope. Iterative with an explicit worklist
    rather than recursive, so a package nesting contained directory symlinks
    thousands deep answers with a finding instead of ``RecursionError``; a loop is
    caught by the open-route set carried in each :data:`_PendingTree`; and
    ``validated`` bounds the total work when several links reach the same
    directory (a diamond, which is emphatically *not* a loop).

    Returns the FIRST problem rather than a list: the skill is skipped either way,
    and one clear reason is more actionable than an inventory of a tree the
    operator cannot see.
    """
    # Canonicalized with the SAME containment predicate every other check uses --
    # `_discover_skills` has already accepted this path, so `None` here is an
    # unreachable belt-and-braces guard rather than an expected outcome.
    skill_real = resolve_within_root(root_dir, skill_dir)
    if skill_real is None:  # pragma: no cover - _discover_skills rejected it already
        return Finding(
            severity=Severity.SKIPPED,
            code="skill.escapes_root",
            spec_ref="§4.1",
            message=f"Skill '{skill_dir.name}' resolves outside the plugin root; skipped",
            path=rel,
        )

    pending: List[_PendingTree] = [(skill_dir, skill_real, rel, frozenset())]
    validated: Set[Path] = set()

    while pending:
        base, base_real, base_rel, open_dirs = pending.pop()
        if base_real in validated:
            continue
        validated.add(base_real)

        finding, discovered = _scan_tree(
            root_dir, skill_dir.name, base, base_real, base_rel, open_dirs
        )
        if finding is not None:
            return finding
        pending.extend(discovered)

    return None


def _scan_tree(
    root_dir: Path,
    skill_name: str,
    base: Path,
    base_real: Path,
    base_rel: str,
    open_dirs: FrozenSet[Path],
) -> Tuple[Optional[Finding], List[_PendingTree]]:
    """Walk one tree without following links, and report the links worth following.

    Returns the first problem found, or ``None`` plus the contained directory
    symlink targets whose own subtrees still need the same treatment.

    Entries are sorted so that a package with more than one problem always gets
    the same finding reported, whatever order the filesystem enumerates in.
    """
    discovered: List[_PendingTree] = []

    for current, dirnames, filenames in os.walk(base, followlinks=False):
        current_path = Path(current)
        rel_parts = current_path.relative_to(base).parts
        # `followlinks=False` means every component `os.walk` descended is a real
        # directory, so the canonical path of `current` is `base_real` plus those
        # components. No extra realpath call, and no symlink can hide inside it.
        route = open_dirs | _chain(base_real, rel_parts)

        for entry in sorted(dirnames) + sorted(filenames):
            candidate = current_path / entry
            entry_rel = f"{base_rel}/{candidate.relative_to(base).as_posix()}"
            try:
                stat_result = os.lstat(candidate)
            except OSError as exc:
                return (
                    Finding(
                        severity=Severity.SKIPPED,
                        code="skill.unreadable_entry",
                        spec_ref="§4.1",
                        message=f"Skill '{skill_name}' entry could not be inspected: {exc}",
                        path=entry_rel,
                    ),
                    [],
                )

            if stat.S_ISLNK(stat_result.st_mode):
                resolved = resolve_within_root(root_dir, candidate)
                if resolved is None:
                    return (
                        Finding(
                            severity=Severity.SKIPPED,
                            code="skill.link_escapes_root",
                            spec_ref="§4.1",
                            message=(
                                f"Skill '{skill_name}' contains a symlink resolving outside "
                                f"the plugin root; skipped. Copy-mode projection would have "
                                f"dereferenced it and copied external content in."
                            ),
                            path=entry_rel,
                        ),
                        [],
                    )
                if not resolved.exists():
                    return (
                        Finding(
                            severity=Severity.SKIPPED,
                            code="skill.link_dangling",
                            spec_ref="§4.1",
                            message=(
                                f"Skill '{skill_name}' contains a symlink whose target does "
                                f"not exist; skipped. Copying it would fail partway through."
                            ),
                            path=entry_rel,
                        ),
                        [],
                    )
                if resolved.is_dir():
                    # Checked BEFORE the `validated` memo: a loop is a property of
                    # the route taken, and a directory already validated by some
                    # other route can still be the one this route closes back onto.
                    if resolved in route:
                        return (
                            Finding(
                                severity=Severity.SKIPPED,
                                code="skill.link_cycle",
                                spec_ref="§4.1",
                                message=(
                                    f"Skill '{skill_name}' contains a directory symlink "
                                    f"pointing at itself or an ancestor; skipped. Anything "
                                    f"that recurses through it would not terminate."
                                ),
                                path=entry_rel,
                            ),
                            [],
                        )
                    discovered.append((resolved, resolved, entry_rel, route))
                continue

            if not (stat.S_ISREG(stat_result.st_mode) or stat.S_ISDIR(stat_result.st_mode)):
                return (
                    Finding(
                        severity=Severity.SKIPPED,
                        code="skill.special_entry",
                        spec_ref="§4.1",
                        message=(
                            f"Skill '{skill_name}' contains an entry that is neither a "
                            f"regular file, directory, nor symlink; skipped. Reading a FIFO or "
                            f"device can block indefinitely."
                        ),
                        path=entry_rel,
                    ),
                    [],
                )

    return None, discovered


def _chain(base_real: Path, rel_parts: Tuple[str, ...]) -> FrozenSet[Path]:
    """``base_real`` and every canonical directory between it and ``rel_parts``.

    These are the directories a walk currently has open, which is exactly the set a
    directory symlink must not resolve into.
    """
    chain = {base_real}
    node = base_real
    for part in rel_parts:
        node = node / part
        chain.add(node)
    return frozenset(chain)


def _map_mcp(root_dir: Path, manifest: PluginManifest) -> Tuple[bool, tuple, List[Finding]]:
    """Discover and map ``mcp.json`` at its fixed location (§6.1).

    Increment 2. Increment 1 recorded ``mcp_present`` and reported the component
    type as unsupported; now the file is validated against the pinned
    ``mcp.schema.json`` and mapped into CAO's internal MCP shape.

    Whatever happens here, **the plugin's skills are unaffected** (§7.2.2.2,
    §10.1): an unusable ``mcp.json`` disables MCP for the plugin and nothing
    else, and one bad server entry invalidates only that entry.

    Imported inside the function because ``mcp_mapping`` imports the pinned
    schema loader from this module; a module-level import would be circular.
    """
    from cli_agent_orchestrator.agent_plugins.mcp_mapping import load_and_map

    data_dir = _plugin_data_dir_for(manifest.name)
    result = load_and_map(root_dir, data_dir, plugin_schema_id=manifest.schema_id)
    return result.present, result.servers, list(result.findings)


def _hooks_findings(root_dir: Path, rules: SpecRules) -> List[Finding]:
    """One informational finding when a 1.1.0 package carries ``hooks.json``.

    Hooks are a component type from 1.1.0 (§6.1, §7.3) and CAO does not support
    them, which §11.3 rule 1 and 4 make a non-error: ignore the component, and MAY
    report it. Presence is the only thing looked at, by ``lexists`` on the fixed
    location, so the file is never opened, read, parsed, validated or run, whatever
    it is (a huge file, a dangling link, a directory, an unreadable file). A 1.0.0
    package has no hooks component, so ``hooks.json`` there is just another file and
    draws no finding.

    ``INFO``, the mildest severity that exists: it changes neither ``loadable`` nor
    the exit code of ``cao plugin validate`` nor the install result.
    """
    if not rules.hooks_component:
        return []
    if not os.path.lexists(root_dir / _HOOKS_FILENAME):
        return []
    return [
        Finding(
            severity=Severity.INFO,
            code="hooks.unsupported",
            spec_ref="§11.3",
            message=(
                "This package has a hooks.json. Hooks are not supported by this CAO "
                "version, so the file was not read and no hook will run. The rest of "
                "the plugin loaded."
            ),
            path=_HOOKS_FILENAME,
        )
    ]


def _plugin_data_dir_for(name: str) -> Path:
    """Where this plugin's ``PLUGIN_DATA`` will live once installed.

    Resolved even when validating an arbitrary directory that will never be
    installed, so a ``${PLUGIN_DATA}`` placeholder expands to the same path
    ``cao plugin validate`` predicts and the eventual install actually uses.
    """
    from cli_agent_orchestrator.constants import AGENT_PLUGIN_DATA_DIR

    return AGENT_PLUGIN_DATA_DIR / name
