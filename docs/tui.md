# CAO terminal UI

`cao tui` opens CAO's Rust terminal UI in an interactive terminal. It lists
CAO commands, shows their fields and available agent and provider pickers, and
displays server responses in the Results pane.

Start with a running `cao-server`. The TUI uses the default address shown by
`cao tui -h`. Use `CAO_API_HOST` and `CAO_API_PORT` to select your server address.
The TUI sends unauthenticated HTTP requests.
Use the regular CLI when the server requires authentication.

```bash
cao tui
```

Select a command to check the server and load the pickers.

| Where | Keys |
| --- | --- |
| Command list | **Up** and **Down** move through commands. **Enter** selects one. |
| Form | **Up** and **Down** move between fields. Type to edit text, use **Backspace** to delete and **Space** to toggle a flag. **Enter** reveals folded options when the footer prompts, then runs the command. |
| Pickers | **Enter** or **Space** toggles a populated list. **Up** and **Down** scroll it and **Esc** collapses it. |
| Results | **Up**, **Down**, **Page Up**, **Page Down**, **Home** and **End** scroll. **Enter** or **Space** expands the pane and **Esc** collapses it. **k** stops following an active result. |
| Across panes | **Tab** and **Shift+Tab** move focus. **Left** goes to the command list. **Ctrl+R** retries when available. **Ctrl+C** quits, and **q** also quits outside text entry. If a command is still running, the TUI asks you to confirm before quitting. |

Some commands show a hand-off to the host terminal. Follow the prompt for the
selected command. If leaving the UI while work is running, the server can
continue that work.

Run `cao tui --version` to check whether the bundled executable runs, or
`cao tui -h` to see its options. For a missing binary or to build it after
an upgrade, follow the [agent-led TUI setup guide](setup/tui.md).
