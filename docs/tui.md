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

The header starts at `server: not checked yet`. Select a command to check the
server and load the pickers. A healthy tmux server shows
`server: ok (backend tmux)`. A stopped or unreachable server leaves the TUI
open and shows `server: unreachable — …` with the attempted address.
Start the server and press **Ctrl+R** to retry. If the address is wrong, correct
the environment and relaunch the TUI.

| Where | Keys |
| --- | --- |
| Command list | **Up** and **Down** move through commands. **Enter** selects one. |
| Form | **Up** and **Down** move between fields. Type to edit text, use **Backspace** to delete and **Space** to toggle a flag. **Enter** reveals folded options when the footer prompts, then runs the command. |
| Pickers | **Enter** or **Space** toggles a populated list. **Up** and **Down** scroll it and **Esc** collapses it. These lists are for browsing. To use a name, type it in the corresponding command field. |
| Results | **Up**, **Down**, **Page Up**, **Page Down**, **Home** and **End** scroll. **Enter** or **Space** expands the pane and **Esc** collapses it. **k** stops following an active result. |
| Across panes | **Tab** and **Shift+Tab** move focus. **Left** goes to the command list. **Ctrl+R** retries when available. **Ctrl+C** quits, and **q** also quits outside text entry. If a command is running, press **Ctrl+C** again to confirm or **Esc** to stay. |

**Launch** is the only command that hands work off to the host terminal.
Follow its terminal or attach prompt. Other hand-off entries display
`is not yet wired for hand-off execution` and `run it from the CLI for now`
when submitted. Run those commands from the regular CLI. If you quit while
work is running, the server can continue it.

Run `cao tui --version` to check whether the bundled executable runs, or
`cao tui -h` to see its options. For a missing binary or to build it after
an upgrade, follow the [agent-led TUI setup guide](setup/tui.md).
