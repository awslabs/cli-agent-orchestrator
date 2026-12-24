# Health Vietnam Example

An agent profile that wires the zero-auth [Health Vietnam](https://github.com/healthvietnam/healthvietnam.com) Streamable HTTP MCP server (`https://healthvietnam.com/mcp`) into a CAO terminal through `mcpServers`. No MCP API key or account is required.

Unlike the key-gated remote research examples ([serply-research](../serply-research/README.md), [tinyfish-research](../tinyfish-research/README.md)), this endpoint works out of the box with no secret setup, making it an easy way to test remote `type: http` MCP connectivity and structured clinical calculator calls.

## How It Works

```yaml
mcpServers:
  health-vietnam:
    type: http
    url: https://healthvietnam.com/mcp
    headers:
      User-Agent: cao-health-vietnam-example/1.0
```

The explicit `User-Agent` header prevents generic HTTP client blocks at the edge and keeps requests cleanly attributed. The profile pins `provider: claude_code` because remote `type: http` MCP servers pass through directly (see [Agent profiles](../../../docs/agent-profile.md)).

## Setup

You only need an HTTP-capable provider CLI (for example `claude`, installed and signed in):

```bash
# 1. Validate and install the profile (no MCP API key needed)
cao profile validate examples/integrations/health-vietnam/health_vietnam_researcher.md
cao install examples/integrations/health-vietnam/health_vietnam_researcher.md

# 2. Launch it
cao launch --agents health_vietnam_researcher
```

Example prompts:

```text
Calculate BMI and TDEE for a 35-year-old male, 170 cm, 68 kg using WHO Asia-Pacific cutoffs, and cite the methodology URL.
Look up evidence-based reference guides on HbA1c targets in English or Vietnamese.
```

## Tools

All 12 exposed MCP tools are read-only (`readOnlyHint: true`):

| Tool | Purpose |
| --- | --- |
| `search_medical_guides` | Hybrid search across 8 live web languages (`vi`, `en`, `zh`, `lo`, `km`, `my`, `th`, `id`) |
| `search_medical_hubs` / `get_medical_knowledge_graph` | Standardized ICD-10 disease, WHO ATC drug, and vaccine hubs + 2-level graph |
| `recommend_clinical_tools` / `calculate_health_metric` | 41 validated deterministic clinical/nutrition calculators (WHO Asia-Pacific BMI/TDEE, CKD-EPI 2021 eGFR, FIB-4, ADAG HbA1c, lipids) |
| `get_clinical_methodology` / `list_health_topics` | Formula methodology and specialty taxonomy |

## Clean up

```bash
cao profile remove health_vietnam_researcher
```

## Data flow & Notes

- Every query and anonymized calculator input is sent to `https://healthvietnam.com/mcp`. Do not send personally identifiable health information (PHI), patient identifiers, or local secrets in prompts.
- Outputs are strictly informational and non-diagnostic.
- The profile uses `role: reviewer`, whose native tool defaults exclude web fetch/egress; adding the `health-vietnam` MCP server introduces network egress for those tool calls, so the security constraints above are prompt-level guidance rather than an enforced sandbox.
