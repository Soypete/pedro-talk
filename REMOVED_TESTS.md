# Tests excluded from this extraction

The tutorial’s `tests/test_deploy_static.py` tests the excluded OpenCode agent image and its image-bundled fixture tools. These test functions were not carried into the standalone app:

- `test_entrypoint_is_strict_and_never_traces`
- `test_entrypoint_binds_loopback_and_execs_server`
- `test_entrypoint_checks_password_without_echoing_it`
- `test_entrypoint_runs_steps_in_order`
- `test_entrypoint_sets_its_own_env`
- `test_containerfile_pins_opencode_by_sha256`
- `test_containerfile_runs_as_numeric_non_root`
- `test_final_stage_has_no_network_tool`
- `test_containerfile_bakes_config_registry_and_entrypoint`
- `test_rendered_dir_is_empty_placeholder`
- `test_no_token_shaped_string_under_deploy`
- `test_calendar_fixture_is_step09_copy`
- `test_pantry_list_prints_items`
- `test_pantry_rejects_unknown`
- `test_ics_day_prints_events_sorted`
- `test_ics_all_day_event`
- `test_ics_empty_day_and_today`
- `test_ics_rejects_unknown_and_bad_dates`
