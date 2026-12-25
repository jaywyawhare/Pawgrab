# Skill: Monitor a page and send a webhook on change

Create a monitor. It checks the page on a schedule, compares it with the last version
and calls your webhook when the content changed. Needs Redis and a running worker.

## Steps

1. Create the monitor. Its first run stores the current version.
   ```bash
   curl -X POST $PAWGRAB/monitors \
     -H 'Content-Type: application/json' \
     -d '{"name": "Status page", "target": {"type": "page", "url": "https://example.com/status"}, "schedule": {"interval_minutes": 60}, "webhook_url": "https://hooks.example.com/pawgrab"}'
   ```

2. Run it now, or read past runs, with the returned `id`.
   ```bash
   curl -X POST $PAWGRAB/monitors/$ID/run
   curl $PAWGRAB/monitors/$ID/runs
   ```

Watch part of a page with `include_selectors`, and skip noise such as dates with
`ignore_patterns`. See [the monitors guide](../docs/monitors.md).
