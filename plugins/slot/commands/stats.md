---
description: Analyse the slot job log (waits per lane, session and kind of job; light-lane candidates)
---
Run this with the Bash tool and show the output to the user in a code block:

```
"${CLAUDE_PLUGIN_ROOT}/bin/slot" stats $ARGUMENTS
```

Arguments are passed through (for example `--since 24h`, `--session NAME`, `--top 5`, `--json`). After the output, point out the one or two most useful findings in plain words (for example a kind of job that waits long, or a heavy kind that would fit the light lane).
