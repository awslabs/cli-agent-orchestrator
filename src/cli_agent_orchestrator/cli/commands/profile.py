"""Agent profile lifecycle management commands.

Manage, discover and preview installed CAO agent profiles.
Ref: https://github.com/awslabs/cli-agent-orchestrator/issues/340
"""

import json
import logging
import threading
from pathlib import Path
from typing import Optional

import click
import frontmatter

from cli_agent_orchestrator.constants import LOCAL_AGENT_STORE_DIR, PROVIDERS
from cli_agent_orchestrator.services.profile_store import (
    InvalidProfileNameError,
    ProfileNotFoundError,
    delete_profile,
    store_path,
)
from cli_agent_orchestrator.services.profile_validator import validate_frontmatter
from cli_agent_orchestrator.utils.agent_profiles import (
    ProfilePreviewError,
    list_agent_profiles,
    preview_profile_policy,
)


def _resolve_profile_path(name_or_path: str) -> Optional[Path]:
    """Resolve an agent name or file path to a local profile .md file.

    Returns the resolved Path for file paths and local-store profiles,
    or None if the profile is built-in/provider-managed (resolved via
    _read_profile_text instead) or not found at all.
    """
    if name_or_path.endswith(".md"):
        p = Path(name_or_path).expanduser().resolve()
        if p.exists():
            return p
        return None

    # Bare name: use the shared lookup that searches all stores
    from cli_agent_orchestrator.utils.agent_profiles import _read_agent_profile_source

    try:
        _read_agent_profile_source(name_or_path)
    except (FileNotFoundError, ValueError):
        return None

    # The shared lookup found it. Now find the actual path for display.
    # Check local store first (most common case for user-installed profiles)
    try:
        candidate = store_path(name_or_path)
    except InvalidProfileNameError:
        return None
    if candidate.exists():
        return candidate

    # For built-in/provider profiles, return None — caller uses _read_profile_text.
    return None


def _read_profile_text(name_or_path: str) -> Optional[str]:
    """Read profile text by name or path. Returns None if not found."""
    if name_or_path.endswith(".md"):
        p = Path(name_or_path).expanduser().resolve()
        if p.exists():
            return p.read_text(encoding="utf-8")
        return None

    # Bare name: use shared lookup
    from cli_agent_orchestrator.utils.agent_profiles import _read_agent_profile_source

    try:
        return _read_agent_profile_source(name_or_path)
    except (FileNotFoundError, ValueError):
        return None


def _validate_frontmatter(metadata: dict) -> list[str]:
    """Validate frontmatter and render the findings as display strings.

    Thin adapter over :func:`profile_validator.validate_frontmatter`. The
    service returns severity-tagged findings; this renders them in the
    ``[error] path: message`` and ``[warn] message`` form that the CLI prints
    and that ``validate_cmd``'s exit code keys off.

    Returns a list of error/warning messages (empty = valid).
    """
    rendered: list[str] = []
    for finding in validate_frontmatter(metadata):
        tag = "error" if finding.severity == "error" else "warn"
        if finding.path is not None:
            rendered.append(f"[{tag}] {finding.path}: {finding.message}")
        else:
            rendered.append(f"[{tag}] {finding.message}")
    return rendered


@click.group()
def profile():
    """Manage agent profiles.

    \b
    Examples:
      cao profile list
      cao profile find "code review" --limit 3
      cao profile preview --provider mock_cli -- reviewer
    """


@profile.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON.")
def list_cmd(as_json: bool):
    """List all available agent profiles."""
    profiles = list_agent_profiles()
    if as_json:
        results = [
            {
                "name": p.get("name") or "",
                "source": p.get("source") or "",
                "description": p.get("description") or "",
            }
            for p in sorted(profiles, key=lambda x: x.get("name", ""))
        ]
        click.echo(json.dumps(results, indent=2))
        return
    if not profiles:
        click.echo("No agent profiles found.")
        return

    click.echo(f"{'NAME':<30} {'SOURCE':<12} {'DESCRIPTION'}")
    click.echo(f"{'─' * 30} {'─' * 12} {'─' * 40}")

    for p in sorted(profiles, key=lambda x: x.get("name", "")):
        name = p.get("name", "?")
        source = p.get("source", "?")
        desc = (p.get("description") or "")[:108]
        click.echo(f"{name:<30} {source:<12} {desc}")

    click.echo(f"\n{len(profiles)} profile(s) found.")


@profile.command("show")
@click.argument("name_or_path")
def show_cmd(name_or_path: str):
    """Show details of an agent profile.

    NAME_OR_PATH can be a profile name (looked up in the local store)
    or a path to a .md file.
    """
    path = _resolve_profile_path(name_or_path)
    if path is not None:
        profile_text = path.read_text(encoding="utf-8")
        source_display = str(path)
    else:
        profile_text = _read_profile_text(name_or_path)
        if profile_text is None:
            raise click.ClickException(f"Profile '{name_or_path}' not found.")
        source_display = f"{name_or_path} (built-in/provider)"

    try:
        post = frontmatter.loads(profile_text)
    except Exception as e:
        raise click.ClickException(f"Error reading profile: {e}")

    meta = post.metadata

    click.echo(f"Profile: {source_display}")
    click.echo(f"{'─' * 60}")
    click.echo(f"  name:         {meta.get('name', '(missing)')}")
    click.echo(f"  description:  {(meta.get('description') or '(none)')}")
    click.echo(f"  role:         {meta.get('role', '(none)')}")
    click.echo(f"  provider:     {meta.get('provider', '(none)')}")

    allowed = meta.get("allowedTools")
    if allowed and isinstance(allowed, list):
        click.echo(f"  allowedTools: {', '.join(allowed)}")

    mcp = meta.get("mcpServers")
    if mcp and isinstance(mcp, dict):
        click.echo(f"  mcpServers:   {', '.join(mcp.keys())}")

    model = meta.get("model")
    if model:
        click.echo(f"  model:        {model}")

    body_len = len(post.content) if post.content else 0
    click.echo(f"  prompt:       {body_len} chars")


@profile.command("preview", short_help="Preview worker grants and workflow step arguments.")
@click.option(
    "--provider",
    type=click.Choice(PROVIDERS),
    required=True,
    help="Provider to quote in step_args. Does not change the profile policy.",
)
@click.option("--step-tools-json", help="Existing step's allowed_tools as a JSON array of strings.")
@click.argument("name")
def preview_cmd(name: str, provider: str, step_tools_json: Optional[str]) -> None:
    """Preview an installed worker's grants and literal step arguments as JSON.

    Use the server's installation and CAO home. NAME is a lookup key, not a path.
    This local check never launches a provider or approves a workflow.
    """
    from cli_agent_orchestrator.models import agent_profile
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.utils import tool_mapping

    tools = None
    if step_tools_json is not None:
        try:
            tools = json.loads(step_tools_json)
        except (ValueError, RecursionError):
            raise click.BadParameter(
                "Expected a JSON array of tool names.", param_hint="--step-tools-json"
            ) from None
        if not isinstance(tools, list) or any(
            not isinstance(t, str) or not t.strip() for t in tools
        ):
            raise click.BadParameter(
                "Expected a JSON array of tool names.", param_hint="--step-tools-json"
            )

    # A legacy params warning can include an expanded name or key. Keep the
    # warning signal without formatting private records or changing root logging.
    thread = threading.get_ident()
    warned = False

    def redact(record: logging.LogRecord) -> bool:
        nonlocal warned
        if threading.get_ident() != thread:
            return True
        warned |= record.levelno >= logging.WARNING
        return False

    loggers = (agent_profile.logger, settings_service.logger, tool_mapping.logger)
    for logger in loggers:
        logger.addFilter(redact)
    try:
        policy = preview_profile_policy(name, tools)
    except ProfilePreviewError as error:
        raise click.ClickException(str(error)) from None
    except FileNotFoundError:
        raise click.ClickException("No installed worker by that name. Search again.") from None
    except OSError:
        raise click.ClickException(
            "Cannot verify the worker. Check read access to the profile store and settings."
        ) from None
    except Exception:
        # YAML, validation and storage errors can quote private source text.
        raise click.ClickException(
            "Cannot verify the profile. Check the YAML, field values and tool policy locally."
        ) from None
    finally:
        for logger in loggers:
            logger.removeFilter(redact)
    if warned:
        click.echo("Check settings and run 'cao profile validate' locally for warnings.", err=True)
    args = f"provider={provider!a}, agent={name!a}"
    if tools is not None:
        args += f", allowed_tools={tools!a}"
    click.echo(json.dumps({"step_args": args, **policy}))


@profile.command("validate")
@click.argument("name_or_path")
def validate_cmd(name_or_path: str):
    """Validate an agent profile against the CAO schema.

    NAME_OR_PATH can be a profile name (looked up in the local store)
    or a path to a .md file.

    \b
    Checks:
    - Required fields (name)
    - Deprecated fields (autoApproveTools)
    - Unknown frontmatter keys
    - Invalid role values
    - Unrecognized allowedTools vocabulary
    """
    path = _resolve_profile_path(name_or_path)
    if path is not None:
        profile_text = path.read_text(encoding="utf-8")
    else:
        profile_text = _read_profile_text(name_or_path)
        if profile_text is None:
            raise click.ClickException(f"Profile '{name_or_path}' not found.")

    try:
        post = frontmatter.loads(profile_text)
    except Exception as e:
        raise click.ClickException(f"Error reading profile: {e}")

    messages = _validate_frontmatter(post.metadata)

    if not messages:
        click.echo(f"✓ {name_or_path}: valid")
        return

    click.echo(f"✗ {name_or_path}: {len(messages)} issue(s)")
    for msg in messages:
        click.echo(f"  {msg}")

    if any(msg.startswith("[error]") for msg in messages):
        raise click.exceptions.Exit(1)


@profile.command("remove")
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
def remove_cmd(name: str, yes: bool):
    """Remove an agent profile from the local store.

    Only removes profiles from ~/.aws/cli-agent-orchestrator/agent-store/.
    Does not affect built-in or provider-managed profiles.
    """
    try:
        target = store_path(name)
    except InvalidProfileNameError:
        raise click.ClickException(f"Invalid profile name '{name}'.")

    if not target.exists():
        raise click.ClickException(
            f"Profile '{name}' not found in local store.\n"
            f"  (looked in: {LOCAL_AGENT_STORE_DIR})"
        )

    if not yes:
        click.confirm(f"Remove profile '{name}' from local store?", abort=True)

    try:
        delete_profile(name)
    except ProfileNotFoundError as e:  # lost a race with another remover
        raise click.ClickException(str(e))
    click.echo(f"✓ Removed '{name}' from {LOCAL_AGENT_STORE_DIR}")


@profile.command("templates")
def templates_cmd():
    """List available agent templates for scaffolding."""
    from cli_agent_orchestrator.services.agent_scaffold import list_templates

    templates = list_templates()
    if not templates:
        click.echo("No templates found.")
        return

    click.echo(f"{'TEMPLATE':<30} {'DESCRIPTION'}")
    click.echo(f"{'─' * 30} {'─' * 50}")
    for t in templates:
        click.echo(f"{t['name']:<30} {t['description'][:108]}")

    click.echo(f"\n{len(templates)} template(s) available.")
    click.echo("Use: cao profile create --template <name> --config <file>")


@profile.command("create")
@click.option(
    "--template",
    "-t",
    required=True,
    help="Template name (e.g., 'aws/stepfunction'). Run 'cao profile templates' to list.",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    required=True,
    type=click.Path(exists=True),
    help="Path to config.json with user values.",
)
@click.option(
    "--output-dir",
    "-o",
    "output_dir",
    type=click.Path(),
    default=".",
    help="Output directory for the generated profile (default: current dir).",
)
def create_cmd(template: str, config_path: str, output_dir: str):
    """Generate an agent profile from a template.

    Renders a Jinja2 template with values from your config.json to produce
    a ready-to-install .md agent profile.

    Examples:

        cao profile create --template aws/stepfunction --config my-config.json

        cao profile create -t aws/sqs-monitor -c config.json -o ./agents/
    """
    from cli_agent_orchestrator.services.agent_scaffold import (
        render_template,
    )

    # Load config
    config_file = Path(config_path)
    try:
        config = json.loads(config_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise click.ClickException(f"Invalid JSON in {config_path}: {e}")

    # Render template (validates config internally)
    try:
        rendered = render_template(template, config)
    except FileNotFoundError as e:
        raise click.ClickException(str(e))
    except ValueError as e:
        raise click.ClickException(str(e))

    # Determine output filename from template name
    template_basename = template.split("/")[-1]
    output_filename = f"{template_basename}-agent.md"
    output_path = Path(output_dir) / output_filename

    # Write output
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered, encoding="utf-8")

    click.echo(f"✓ Generated: {output_path}")
    click.echo(f"  Template:  {template}")
    click.echo(f"  Config:    {config_path}")
    click.echo(f"\nInstall with: cao install {output_path}")


@profile.command("find")
@click.argument("query")
@click.option("--limit", default=None, type=int, help="Maximum results to return.  [default: 10]")
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON.")
def find_cmd(query: str, limit: Optional[int], as_json: bool):
    """Find agent profiles by keyword.

    Searches name, description, tags, and capabilities.

    Examples:

        cao profile find "monitor sqs"

        cao profile find dynamodb --limit 3 --json
    """
    import json as json_mod

    from cli_agent_orchestrator.services.profile_search import DEFAULT_LIMIT, search_profiles

    if limit is None:
        limit = DEFAULT_LIMIT

    try:
        results = search_profiles(query, limit=limit)
    except Exception as e:
        raise click.ClickException(f"Profile search failed: {e}")

    if as_json:
        click.echo(json_mod.dumps(results, indent=2))
        return

    if not results:
        click.echo(f"No profiles matched '{query}'.")
        return

    click.echo(f"{'NAME':<30} {'SCORE':<8} {'TAGS':<24} {'DESCRIPTION'}")
    click.echo(f"{'─' * 30} {'─' * 8} {'─' * 24} {'─' * 40}")
    for r in results:
        tags = ",".join(r.get("tags") or [])
        if len(tags) > 24:
            tags = tags[:21] + "..."
        desc = (r.get("description") or "")[:108]
        click.echo(f"{r['name']:<30} {r['score']:<8} {tags:<24} {desc}")

    click.echo(f"\n{len(results)} profile(s) matched.")
