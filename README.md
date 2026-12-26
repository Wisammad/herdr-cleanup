# herdr-cleanup

Close an agent in [Herdr](https://herdr.dev) and its chat, temporary files and Git worktrees go to the Trash with it. Changed your mind? One key puts it all back and resumes the chat.

Each closed session is one folder in the Trash, named after the pane. Empty the Trash when you want the space back.

## Install

You need Herdr 0.9.0 or newer on a Mac or Linux, with Python 3.9 or newer, Git 2.31 or newer and `lsof`.

```sh
herdr plugin install Wisammad/herdr-cleanup
```

Then pick your keys in `~/.config/herdr/config.toml`. This replaces Herdr's own "close pane" on prefix, then `x`:

```toml
[keys]
close_pane = ""

[[keys.command]]
key = "prefix+x"
type = "plugin_action"
command = "wisammad.cleanup.close"

[[keys.command]]
key = "prefix+u"
type = "plugin_action"
command = "wisammad.cleanup.restore"
```

If you already have a `[keys]` section, add `close_pane = ""` to it instead of a second one. Then reload the config in Herdr (prefix, then `shift+r`).

On a Mac, your terminal app needs Full Disk Access (System Settings, Privacy & Security), because macOS protects the Trash. Without it the plugin says so and closes nothing.

To clean up on a remote machine, install the plugin there too. It uses that machine's Trash.

## What it moves

| | Claude Code | Codex |
|---|---|---|
| The chat | yes | yes |
| File history and temporary files, with anything it cloned there | yes | none |
| The Git worktree the pane is in, and those the chat created | yes | yes |

**Work you have not committed goes along** inside the worktree, and comes back with it. Once you empty the Trash it is gone. Commits stay in your repository; those on no branch are kept under `refs/herdr-cleanup/`.

With any other agent, or a plain shell, the key only closes the pane.

## What it never moves

- Your main checkout. Only linked worktrees (`git worktree add`) can go.
- A worktree that another pane is in, that a Claude Code or Codex chat open in another Herdr pane has used, or that a program was started in.
- A chat's temporary folder that is in use in one of those ways, or that holds a repository which a worktree elsewhere still needs.
- A worktree you locked with `git worktree lock`.
- A worktree with submodules or another repository inside, because their commits would go with it.
- A chat that is still open in another pane.
- A worktree the chat did not make itself, unless the pane is in it or it lies inside one that goes.
- Anything on another disk than the Trash.

The message after closing names every worktree it found and kept, and why.

It finds worktrees by reading the commands in the chat, so it does not see a path that a script or a shell variable filled in, one only partly in quotes, or one with a space after a backslash. It also misses a worktree that a background command added after the agent had moved on. A worktree created that way stays where it is.

If you run chats with their own `CLAUDE_CONFIG_DIR` or `CODEX_HOME`, start Herdr with the same setting, or the plugin does not see them.

## Bringing a session back

Prefix, then `u` brings back the last closed session and opens it in a new tab. Press it again for the one before. If it is still busy closing a session, it says so and brings back the last closed one right after. It never overwrites anything: if something new is in the old place, it stops and tells you. Clear the old place, or delete that session's folder from the Trash to skip it.

If the computer stops in the middle of closing a session, only part of it is in the Trash and the key cannot bring it back. Do not delete that folder: move its contents back by hand. The newest file in `~/.local/state/herdr/plugins/wisammad.cleanup/closed` lists where each one belongs; delete that file afterwards.

Use the key instead of dragging the folder out of the Trash. If you drag it anywhere but your home folder, the plugin takes it for deleted, and Git forgets its worktrees: the files stay, but Git no longer works in them. A session in the Trash does not show up in `claude --resume` or `codex resume`.

While a session is in the Trash, Git still counts its branches as checked out there. After you empty the Trash, the next time you close a Claude Code or Codex chat, or press the restore key, the plugin removes those worktrees from Git's list. A branch is deleted only if all its commits are already in your remote's default branch. If the repository is on a disk that is not connected at that moment, clear the entry yourself later with `git worktree unlock` and `git worktree prune`.

## Tests

```sh
python3 -m unittest
```

Not affiliated with Herdr. Apache 2.0, like Herdr.
