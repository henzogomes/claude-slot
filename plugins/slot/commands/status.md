---
description: Show the slot queue (running jobs, the queue of each lane, recent jobs)
---
Run this with the Bash tool and show the output to the user as-is, in a code block:

```
"${CLAUDE_PLUGIN_ROOT}/bin/slot" status --once
```

Then add at most two sentences: what is running and how long the queue is. If the command fails, show the error and suggest `/slot:doctor`.
