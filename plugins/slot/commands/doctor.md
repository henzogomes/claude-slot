---
description: Check the slot plugin on this machine (which slot runs, rules file, OS probes)
---
Run these with the Bash tool and show the output to the user in a code block:

```
command -v slot || echo "slot is not on PATH"
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/probe-report" "${CLAUDE_PLUGIN_ROOT}/bin/slot"
```

The report is read-only. Then summarise in a few lines:
- Which `slot` runs from the Bash tool. If `command -v slot` names a different file than `${CLAUDE_PLUGIN_ROOT}/bin/slot`, say that an earlier entry on PATH wins over the plugin's copy. The launcher that `/slot:install-cli` writes (`~/.claude/bin/slot`, or the link to it in `~/.local/bin`) is fine: it runs the newest installed version.
- Whether a rules file is present.
- Any probe that printed ERROR: slot fails open on the light gate and fails safe on heavy pairing when a probe fails, so jobs still run, but say which probe broke.
- If python3 is older than 3.9 or the platform is not macOS or Linux, say that slot does not support it.
