# Fork notes

This repository is a fork of [ogulcancelik/herdr](https://github.com/ogulcancelik/herdr).
It carries local features on top of upstream and periodically rebases onto upstream's
`master`.

## Remotes

| Remote | Points at | Role |
| --- | --- | --- |
| `origin` | `vitalybe/herdr` | This fork. `master` here is the fork's own line. |
| `source` | `ogulcancelik/herdr` | Upstream. Read-only; never push. |

```bash
git remote add source https://github.com/ogulcancelik/herdr.git   # if missing
git fetch source
```

## Backups

| What | Where |
| --- | --- |
| The fork's pre-rebase `master` | `backup/fork-pre-upstream-rebase` (`b5dd479c`, 43 commits on the pre-rebase base `f54d8e8c` from 2026-06-30) |
| The last herdr build the old tooling ran against | `~/.herdr/binaries/herdr-0.7.1-fork` |
| The tooling migrated to this line's CLI | branch `herdr-rebase-migration` in `~/hq` and in `~/hq/skills-marketplace` |

Keep the backup branch until the rebased line has been running as the daily build
long enough to trust; it is the only place several fork implementations still
exist (see *Dropped*). The binary copy matters because the installed `herdr` on
PATH is the build artifact in the main checkout, so a `cargo build` there
overwrites the binary currently serving the session.

## Fork features

Landed on the upstream base:

| Feature | Notes |
| --- | --- |
| Agent resume recovery | Recovers from stale persisted session refs, and skips resume when the pane's saved cwd is gone. |
| Movable caret in rename dialogs | Caret moves by char/word, Home/End, insert and delete at the caret, CJK-safe. Merged with upstream's IME host-cursor anchoring: the frame carries the caret position only, so the host terminal's inverted cell *is* the caret. |
| Undo close | Reopens the most recently closed tab or workspace (`keys.undo_close`, `prefix+u`), keeping it as the space's home tab. |
| Tab naming from the agent session | A single-agent tab takes the agent's published session title, and a later session name supersedes a rename that came from tooling (the API `tab.rename` is advisory). A rename typed in the TUI always pins the name, including one equal to the current automatic name; an empty name releases the pin. When the tab's sole agent pane is Claude with a known session id, a typed name that differs from Claude's current title is also written to `/tmp/claude-rename/<session-id>` (`platform::push_claude_rename`: a spawned thread, non-blocking open, skipped silently when the FIFO is missing or has no reader), which the workbench Claude mod turns into `/rename`. Only TUI renames push; the title Claude then publishes equals the tab's name, and names that arrive over OSC never push, so the sync cannot loop. Claude's `/rename` and its auto-generated topic title look alike in the OSC title, so a tab not yet pinned follows either. Rides upstream's OSC-title tracker. The tab bar styles a tab by whether it carries a name at all (`Tab::is_numbered`), not by whether the name was typed, so an agent-named tab is not dimmed like a numbered one; named tabs use `palette.text`. In the sidebar, a `tab` token takes the row's name style rather than upstream's muted secondary style, keeping the fork's role table where a tab names an agents row. |
| Session navigator opens in search mode | Typing filters immediately. Escape returns to browse and keeps the query, which is upstream's tested behaviour. |
| Workspace home tab | `Workspace::home_tab` is the tab a space returns to, so restore and space switching do not land on whatever agent tab was focused last. |
| Clickable tab-bar status | A `command` entry in `ui.tab_bar_right` takes `on_click = "<shell cmd>"`; clicking it opens the command in a new focused tab (`App::spawn_tab_command`, hit rects in `ViewState::tab_bar_status_hit_areas`, request via `AppState::requested_tab_command`, handled in both the TUI loop and the headless server). |
| Agents panel row model | `AgentPanelRow` over upstream's entries, with one `compute_agent_panel_row_areas` consumed by both render and hit-testing. Upstream's token/height engine is unchanged underneath. |
| Named line-splits | Divider rows a user can insert, rename, drag, and collapse. A collapsed divider hides its segment down to the next divider and shows the hidden row count. Both bands share one renderer, and collapse state is keyed by `LineSplitSection` so ids from the two counters cannot collide. |
| Manual agent order | A `Manual` sort alongside upstream's sort orders, with drag-to-reorder, persisted per space. |
| Double-click rename | Double-clicking an agent row renames its tab. |
| Sidebar tabs band | A third band listing every tab across spaces, one row per tab. A tab holding at least one agent pane is an agent tab and renders exactly as the agents band renders that agent, showing the most urgent status when the tab holds several (blocked, then done, then working, then idle). Every other tab takes a fixed neon-green `❯` prompt icon and no status. Rows carry `keys.previous_pane` / `keys.next_pane` cycling, `keys.move_pane_previous` / `keys.move_pane_next` to move the focused tab's row one slot along the band, drag-to-reorder, and double-click tab rename. The band is the order the API addresses tabs by: `TabInfo::index` reports a tab's slot in it and `tab.create` takes one as `index`, which pins the new row to that slot and nothing else - the tab is appended to its space either way, so the band and a space's own tab order are independent. A row is placed once, when the tab first appears, landing right below the row of the tab it was created from so it stays inside that row's line-split section, and is never regrouped by the space it belongs to afterwards. This is the one place a runtime API reads client-owned presentation state, so the band is reconciled on the API path as well as on render. |
| Convert pane to tab | A `Convert to tab` item in the pane right-click menu moves the pane out of its split into a tab of its own, through upstream's `pane.move` with a `new_tab` destination. Offered only when the pane shares its tab and the tab is not zoomed. |
| Scratch terminal | A persistent session-modal shell on `keys.scratch_terminal` (`ctrl+backtick`). It rides upstream's popup pane, marked `scratch`: the toggle key parks it in `AppState::hidden_scratch_popup` with its PTY alive instead of closing it, so reopening keeps the history. Every other key reaches the shell, Escape included, so editors work in it. Unlike command popups it keeps its pane identity and agent detection, so `keys.scratch_terminal_to_tab` (`ctrl+shift+backtick`) can hand its terminal to `Workspace::create_tab_from_existing_pane` as a normal pane. Command popups keep upstream's behaviour. Mouse text selection, `ui.copy_on_select`, and the Ctrl+C/Cmd+C copy of a retained selection work in any popup: `handle_popup_mouse` anchors a `Selection` on the popup's own pane id when the popup program is not reading the mouse, `AppState::copy_selection` resolves that pane through the popup runtime, and the selection invariants accept a pane that belongs to no workspace. `ui.scratch_terminal_width` and `ui.scratch_terminal_height` size the modal in cells or percent, defaulting to upstream's half-screen popup geometry. `herdr popup close` exposes upstream's `popup.close` API method to scripts; it closes whichever popup is on screen and ends its process, so on the scratch terminal it discards rather than parks. `popup.to_tab` (`herdr popup to-tab`) is the same promotion the chord does, reaching the scratch terminal whether it is on screen or parked, and reporting `scratch_not_open` for a command popup or no popup at all. The promoted tab's band row is placed before it is focused, so it lands below the row of the tab it was promoted from like any other new tab. Popups also launch with `HERDR_POPUP` set to `scratch` or `command` and `HERDR_TERMINAL_ID` set to their terminal id - the pane identity a popup inherits cannot say. The environment is fixed for the life of the shell, so it records how the shell was launched; `popup.get` (`herdr popup get`) reports the popup now on screen or parked, and a process is still a popup only while that terminal id matches its own. |
| Tabs named by creation time | A tab nobody has named shows the `hh:mm` it was created (`Tab::created_name`, stamped by the real constructors and carried in the session snapshot) instead of upstream's position number. A rename, a tooling name, or an agent session name still wins, and `Tab::is_numbered` still treats the tab as unnamed, so the tab bar styles it as before. Tabs restored from a snapshot written before this landed fall back to the position number. |
| Move a tab to another space | `tab.move_to_workspace` moves a whole tab, layout and live panes included, into a space named by id or label (case-insensitive), creating the space when no label matches. Omit the space and it is derived from the tab's focused pane cwd the way `ag` names spaces: the main repository's folder (so linked worktrees join their repo's space), else the folder name. CLI: `herdr tab space <space>` and `herdr tab auto-space`, both defaulting to the caller's own tab through `HERDR_PANE_ID`. TUI: `Move to space...` (the tab-name dialog, prefilled with the current space) and `Auto space` in the tab right-click menu, which the sidebar Tabs band rows now open too. The tab and its panes are renumbered in the destination; old public pane ids resolve through `public_pane_id_aliases`, the Tabs-band row is rekeyed in place so it keeps its slot, a focused tab stays focused, and an emptied source space closes. |
| Pane id label on borders | Every bordered pane shows `[ID <public pane id>]` right-aligned on its bottom border (always on, no toggle). A pane with no bottom border of its own uses the shared line below it (the neighbor's top border), else its top border; the pane title is clipped to stay clear of it, and panes too narrow to hold it between the corners skip it. Clicking the label copies the id (OSC 52 via `ClipboardWrite`) and shows the clipboard toast as `Copied <id>` (`AppState::clipboard_feedback_message`); press and release are consumed so the pane program gets no mouse input. Hit rects are computed in `compute_view` (`ViewState::pane_id_hit_areas`, `ui::panes::compute_pane_id_labels`). |
| Collapsible sidebar bands | Each band collapses to a header row; dividers stay draggable while a band is collapsed. |
| Hide agent-only spaces | `experimental.hide_tabs_with_agents` hides agent-only spaces from the spaces list, the collapsed rail, and space navigation, and suppresses the space highlight while an agent tab is focused. Config-file only: upstream removed the Settings > Experiments section. |
| Omnigent bridge | `scripts/omnigent_bridge.py` is a stdlib sidecar that polls the local omnigent API and, for panes whose foreground process is `omnigent attach <id>` or `tmux -S <sock> attach`, reports `pane report-agent` (source `omnigent-bridge`, agent `omnigent`; blocked/working/idle from elicitations and session status), releases the claim when the session ends or the attach process leaves, and moves the pane's whole tab into a space named after the session's `workspace` path the way the `ag` script names its spaces (inside a git repo the folder of the main worktree, i.e. the first `git worktree list` entry, so a linked worktree maps to its repo's folder; otherwise the path's own folder name; looked up once per path; the omnigent project is not used), else the default space `omnigent` when no workspace is known (`tab space`, so tab identity and sibling panes are kept; a changed label moves the tab once; `--no-move` to disable). The tab is named from the omnigent session title via the advisory `tab rename` and follows title changes; a tab with a non-default name (default is its position or creation time), or whose name changed since the bridge set it, counts as user-named and is left alone. A new attach is claimed within one 0.5s poll of the pane changing (process-info runs when `pane list` shows a pane changed, with a 1.5s fallback for unmapped panes and 2s for mapped ones), checks run in parallel, the claim is reported before the move and rename, `omnigent attach <id>` panes fetch just that session, tmux socket lookups are cached per session, and an unreachable omnigent API still yields an idle claim. Lifecycle is synced both ways: closing a tracked pane (or its tab) in herdr archives the session in omnigent (`PATCH /v1/sessions/<id>` with `archived: true`), and archiving a session that was live while tracked closes its pane (and the tab when it was the tab's only pane). A pane counts as closed only after it is absent from two consecutive polls of a non-empty pane list and its session is still unarchived, so a failed or empty list, a server shutdown (the server kills the bridge first) or a handoff never archives; neither direction triggers the other. Sessions started in omnigent are surfaced too: a live top-level session that no pane is attached to (not archived, no parent session, not failed, and running/waiting/blocked or with an online runner, since an idle session with an offline runner is dormant and `omnigent attach` would fail) gets a background tab (`tab create --no-focus`, created directly in the session's space when it exists) running `omnigent attach <id>` (plus `--server` when `--api` is not the default), which the claim, move and title flow then picks up. A session must stay unattached for 3s first, at most 3 open per poll, and nothing opens while a pane scan failed or the pane or session list is unavailable. A session is opened at most once per bridge run and never again once any pane has been attached to it, so closing the pane (which archives the session), quitting the attach, a failed archive or a failed open does not reopen it; a live session without a pane is opened again after a bridge restart. `--no-open` disables this. Usage in the script docstring. Pure logic is covered by `scripts/test_omnigent_bridge.py`. Autostart: `[omnigent_bridge] enabled = true` makes the server supervise it as a child (`src/server/omnigent_bridge.rs`): started after the session is restored (also on live handoff), restarted with 1s-30s backoff when it exits, killed when the server drops it; its stdout and stderr are forwarded line by line into the server log (`herdr-server.log`, info level, prefixed `omnigent bridge:` with the child pid). It runs the script embedded in the binary via `python3 -c` unless `script` points elsewhere, so an installed build needs no path to the repo; `default_space` forwards `--default-space`. Off by default. |

### Integration notes

Where the fork and upstream both grew a mechanism, upstream's is kept and the
fork's difference re-landed on top. Two collisions between the fork's own
sidebar bands needed a decision rather than a merge:

- Line-split identity. Each band hands out ids from its own counter, so
  `LineSplitId` is paired with a `LineSplitSection` wherever a divider is
  addressed: the rename target and the context menu carry the section, and one
  set of modal helpers dispatches on it.
- Line-split rename follows the pane rename convention. An existing name is
  edited in place; only a nameless split is replaced on the first keystroke.

## Dropped

Kept only in `backup/fork-pre-upstream-rebase`:

- **Copy-mode scrollback search** — upstream shipped its own (`CopyModeSearch*`, wired
  into its menus and plugin surfaces).
- **`herdr agent start <name> ... -- <argv>`** — upstream took that command name for a
  different operation. Upstream's `agent start <name> --kind KIND --pane ID` adopts a
  *supported* agent in an *existing* pane and waits for interactive readiness; the fork's
  created the pane (workspace/tab/split/cwd/env) and ran arbitrary argv. Pane creation
  now goes through `herdr pane split` / `herdr tab create`, and `--parent` was replaced
  by `agent set-parent`.
- **Agent-panel row template language** — the fork itself reverted it (`c9f1727b`), and
  upstream's configurable sidebar tokens cover the same ground.
- **Fork changelog entries** — `docs/next/CHANGELOG.md` follows upstream's releases.
- **Agent parent/child links** - the `PaneState.parent` stable reference, its snapshot and
  JSON API fields, `herdr agent set-parent`, `herdr agent children`, and the sidebar tree
  (indentation, collapse glyph, subagent summary line, `collapsed_agent_keys`, and
  drag-to-reparent with its confirm modal). Agent cycling and the manual order are flat.

### Tooling that depends on the dropped `agent start`

`~/hq/scripts/ag/ag.sh`, `~/hq/herdr-plugins/claude-resume/resume.sh`,
`~/hq/cron/lib/herdr-launch.sh`, and the `task-herdr` skill all launched agents
through the fork's `agent start`. They are migrated on the
`herdr-rebase-migration` branch of each repo and reverted on `main`, because the
migrated form needs a binary from this line: upstream also renamed
`herdr wait output` to `herdr pane wait-output`, which the installed 0.7.1 does
not have. Land the migration when this line becomes the installed build.

The migrated shape is `herdr tab create --cwd ...` followed by
`herdr agent start <name> --kind claude --pane <root_pane>`, which replaces the
old split-then-close-the-shell dance. A prompt is delivered with
`herdr pane send-text` plus a separate Enter rather than as an argv element,
because upstream's `agent start` types a shell command line into the pane.
Each launcher first polls `herdr pane process-info` until the shell owns the
foreground job; the CLI's own busy retry only covers an observation race, not a
shell still running its rc files.

## Syncing with upstream

1. `git fetch source`.
2. Branch off `source/master` and land fork work on top of it. Cherry-pick commit by
   commit rather than rebasing the whole fork line: upstream reworks the same subsystems,
   so most commits need adapting, not merging.
3. Enable `git config rerere.enabled true` in the working tree — the same conflicts recur.
4. When a fork feature meets an upstream feature that does the same job, prefer
   upstream's and re-land the fork's difference on top. Record what was dropped here.
5. Expect fork test fixtures to drift against upstream structs (added fields, renamed
   helpers, `RenderSignal` in place of `AtomicBool`, upstream's `persist::capture`
   signature). `cargo check --all-targets` catches these.
6. `just check` before landing. Note that `windows-lint` needs `rustup` and
   `integration-assets-test` needs `bun`.

The upstream test `live_handoff_keeps_unmanaged_agent_name_bound_to_saved_session`
currently fails on plain `source/master`; it is not a fork regression.
