# The four lost requests with `send_or_drop`, 2026-12-06: 3 of 4

Started 22:48:51 MST, ended 22:52:00 MST, on commit `ec54413`, with
`config.moshi.pedrogpt.example.json`. The report says INVALID because 24 cases were left out on
purpose. No model call failed.

`reminder-due`, `schedule-yes` and `mute-two-requests` passed, each on the first work call, so the
retry was not used. `schedule-cancel` failed: LFM3 heard another word for "cancel", and the choice
was DROP. Nothing was changed between this check and the
[full run](../2026-12-06-e2e-send-or-drop/SUMMARY.md).
