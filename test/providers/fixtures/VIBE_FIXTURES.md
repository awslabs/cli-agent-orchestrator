# Mistral Vibe fixture notes

Captured from a live Mistral Vibe 3.2.0 session (`vibe --version`) in a 200x50
tmux pane on 2026-12-02. `tmux pipe-pane -o` recorded the raw pane bytes; the
journal comes from the session store that `VIBE_SESSION_LOGGING__SAVE_DIR`
pointed at. Prompts arrived as CAO sends them: a bracketed paste, a 0.3 s
pause, then one Enter (the approval and error prompts were typed).

```sh
tmux new-session -d -s vibe-fix -x 200 -y 50 -c <scratch dir>/vibe-live
tmux pipe-pane -o -t vibe-fix 'cat >> raw-fixture.log'
VIBE_SESSION_LOGGING__SAVE_DIR=/tmp/vibe-store vibe --trust --auto-approve
# approval stream: vibe --trust   (default approval policy, accept-edits)
# error stream:    MISTRAL_API_KEY=invalid-probe-key vibe --trust --auto-approve
```

| Fixture | Captured state |
| --- | --- |
| `vibe_two_turns_hook_retry.raw.txt` | Startup, a one-word turn, then a bash-tool turn that a `post_agent` hook sent back once ("Requested turn revision"). Reports: `idle, working, done, working, done`. |
| `vibe_approval_turn.raw.txt` | A bash-tool turn without auto-approve: the permission dialog (`blocked:kind=permission`), "Allow once", completion. Reports: `working, blocked, working, done`. |
| `vibe_error_turn.raw.txt` | Startup and a turn with an invalid API key. Reports: `idle, working, error`. |
| `vibe_hook_retry.journal.jsonl` | The journal segment of the second turn of `vibe_two_turns_hook_retry.raw.txt`: the user message, the answer the hook sent back (`hello-from-probe`) and the final answer (`SKIPPED`). |
| `vibe_multi_tool_hook_retry.journal.jsonl` | A turn with ten bash-tool calls that CAO sent with `cao launch` (live test on a dev server, 2026-12-02): the user message, the text before the tool calls, the answer the hook sent back (`FILES 9`) and a final answer that repeats it. |

Sanitizing:

- The raw streams start at the first OSC 7501 report (the approval stream at the
  pipe-pane attach) and end 2000 characters after the last report the tests use.
- The workspace was a scratch directory. The streams show it as
  `/tmp/cao-test-01/-home-user/<session id>/scratchpad/vibe-live`: the user name
  and uid are replaced by words of the same length, also in the pieces of the
  path that differential redraws split.
- The journal keeps only `projection_delta` and `receipt_succeeded` records
  (the other records carry full hook outputs) and drops the `set_envelope`
  operations, which repeat the session header on every delta. The tests that
  need one use the op that Vibe 3.2.0 writes for a new session, printed by
  Vibe's own models, not recorded (`new_session_envelope` in
  `test_vibe_cli_unit.py`; `SetEnvelopeOp`, `vibe/_storage.py:1767`).
- The multi-tool journal keeps only the operations on `message` entries and the
  `post_agent` hook notices. Tool effects (commands and their output),
  reasoning entries and the watermarks are dropped; the test that reads it gives
  the records rising watermarks.
- No generation was recorded: the tests write each generation's
  `projection-state.json` as Vibe 3.2.0 writes it for a new session, printed by
  Vibe's own code (`write_projection_state` in `test_vibe_cli_unit.py`).
