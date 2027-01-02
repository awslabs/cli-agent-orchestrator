"""Token and tool-call counts per launch, read from provider transcripts.

``claude_code`` parses one transcript format and ``service`` polls it into
``agent_usage``. Only counts, model names, tool names and ids leave a transcript:
never prompts, tool arguments or output.
"""
