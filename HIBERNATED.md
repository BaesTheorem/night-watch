# Hibernated

On 2026-12-01 the regenerable dirs below were removed to free disk.
The last commit before this was 722b5fd (2026-08-25).

- `.venv` (0.88 GB)
- `lib/__pycache__` (0.00 GB)

Total: 0.88 GB.

## Rebuild

```
uv venv --python 3.14 .venv && uv pip install --python .venv/bin/python -r requirements.lock.txt
```

## launchd

These jobs reference this repo and were not loaded at hibernation:
- `com.nightwatch.cad`: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nightwatch.cad.plist` after the rebuild
- `com.nightwatch.capture`: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nightwatch.capture.plist` after the rebuild
- `com.nightwatch.crime`: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nightwatch.crime.plist` after the rebuild
- `com.nightwatch.nws`: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nightwatch.nws.plist` after the rebuild
- `com.nightwatch.transcribe`: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.nightwatch.transcribe.plist` after the rebuild
