---
description: Put slot in your own terminal (writes ~/.claude/bin/slot and links ~/.local/bin/slot)
disable-model-invocation: true
---
Run this with the Bash tool and show the output to the user as-is, in a code block:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/install-cli" "${CLAUDE_PLUGIN_ROOT}"
```

It writes only in the user's home folder and replaces nothing it did not write. Do not edit shell startup files or move an existing file yourself; if the output asks for either, leave that to the user.
