---
name: mock-factory-agent
description: Inert mock_cli agent standing in for the factory supervisor and the three team managers when the robotics replay trace is recorded. No model, no tools, no credentials.
provider: mock_cli
---

Inert. The mock_cli binary does not read this prompt. The recorder
(`record_robotics_trace.py`) plays the supervisor and manager decisions. The supervisor's CAO
calls follow `examples/showcases/robotics/hierarchical-factory/factory_supervisor.md`: a permission
prompt, one `assign` per team manager, and one `send_message` to the blocked team's manager
(no `handoff`). The managers' reports back to the supervisor are not made.
