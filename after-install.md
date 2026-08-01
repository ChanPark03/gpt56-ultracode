# GPT-5.6 Ultracode private beta installed

The plugin is installed but remains disabled by default.

To make the bundled skill discoverable by its bare name and enable the plugin:

```bash
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
mkdir -p "$HERMES_HOME/skills"
test ! -e "$HERMES_HOME/skills/gpt56-ultracode"
ln -s "$HERMES_HOME/plugins/gpt56-ultracode/skills/gpt56-ultracode" \
  "$HERMES_HOME/skills/gpt56-ultracode"
hermes plugins enable gpt56-ultracode
```

Start a fresh Hermes session after enabling it.
