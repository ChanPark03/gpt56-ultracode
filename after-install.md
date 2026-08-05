# GPT-5.6 Ultracode private beta installed

The plugin is installed but remains disabled by default.

Enable the plugin; it registers the bundled skill automatically:

```bash
hermes plugins enable gpt56-ultracode-runtime

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
PLUGIN_DIR="$HERMES_HOME/plugins/gpt56-ultracode-runtime"
python "$PLUGIN_DIR/scripts/install_runtime.py"
for profile in codexluna codexterra codexsolwriter codexsolreviewer; do
  hermes -p "$profile" plugins enable gpt56-ultracode-runtime
done
test -f "$PLUGIN_DIR/desktop/plugin.js" || PLUGIN_DIR="$HERMES_HOME/plugins/gpt56-ultracode"
install -d "$HERMES_HOME/desktop-plugins/gpt56-ultracode-runtime"
install -m 0644 "$PLUGIN_DIR/desktop/plugin.js" \
  "$HERMES_HOME/desktop-plugins/gpt56-ultracode-runtime/plugin.js"
```

Start a fresh Hermes session after enabling it, then use `/ultracode` or `/gpt56-dynamyicworkflow`. The Desktop pane is enabled on first discovery; an existing user-disabled preference remains respected.

Rollback the runtime wiring before removing or downgrading the plugin:

```bash
python "$PLUGIN_DIR/scripts/install_runtime.py" --remove
for profile in codexluna codexterra codexsolwriter codexsolreviewer; do
  hermes -p "$profile" plugins disable gpt56-ultracode-runtime
done
hermes plugins disable gpt56-ultracode-runtime
```
