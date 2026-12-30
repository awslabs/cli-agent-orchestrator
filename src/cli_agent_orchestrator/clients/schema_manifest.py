"""Recorded 3.0-beta1 baseline layout (with main merged in), including migrator-only tables.

Extra columns and tables are accepted; missing non-unique indexes warn only.
The NULL-scope memory index is tolerated when duplicate legacy rows prevent it.
"""

TOLERATED_UNIQUE_INDEXES = frozenset({"uq_memory_key_scope_null"})

_COLUMNS = """
decision_records id created_at updated_at contract_version point state decider decider_version kind provider agent_profile target_kind fallback_value fallback_source answer probabilities confidence candidate_value candidate_model applied_value outcome reason launched_model model_honored latency_ms decision_status launch_status terminal_id message_hash hash_key_id message_bytes options fallback_enforcement applied_enforcement match_rule match_needs match_covered match_tiebreak match_from match_pick catalog_version catalog_hash
delegation_edges id caller_id worker_id source state reason message_id created_at delivered_at closed_at reply_message_id receipt_after_id
ephemeral_agents name owner_kind owner_id session_name state claim_id idempotency_key claim_expires_at launched_terminal_id bound_at model_tier effort provider effective_tools created_at expires_at gc_reason spec_sha256 profile_sha256 audit_path memory_family
flows name file_path schedule agent_profile provider script last_run next_run enabled
handoff_results job_id state terminal_id last_message error_message created_at updated_at memory_written memory_receipt_error
idempotency_keys key terminal_id request_fingerprint created_at
inbox id sender_id receiver_id message status created_at delivery_attempts last_error is_system_notice
kept_terminals terminal_id session_name kept_at kept_until reason
launch_records id terminal_id session_name provider target_name target_kind launched_model model_honored provider_session_id record_ids caller_id outcome outcome_recorded_at outcome_reporter_id created_at ended_at end_reason
launch_status_events id terminal_id status created_at
memory_briefing_records terminal_id record_json created_at
memory_metadata id key memory_type scope scope_id source_kind file_path tags source_provider source_terminal_id token_estimate created_at updated_at access_count last_accessed_at last_compiled_at related_keys
memory_relationships id scope scope_id source_key target_key type origin status confidence rank attributes_json source_updated_at created_at updated_at
memory_usage_events id kind terminal_id origin channel mode detail query_mark result_count result_bytes outcome created_at
memory_usage_notes event_id position key scope scope_id source_kind section
memory_write_events id terminal_id key scope op undo created_at
needs_you_record id kind subject_id launch_id raised_at closed_at outcome closed_via closed_by
project_aliases alias project_id kind created_at
session_incarnations session_name incarnation_id
spawn_edges id launch_id parent_launch_id terminal_id parent_terminal_id primitive run_id parent_source root_reason session_name trace_id span_id parent_span_id created_at
task_assignment_acceptances task_id assignment_id report_id who channel trust created_at
task_baselines task_id assignment_id check_hash facts created_at
task_events id task_id kind actor created_at payload
tasks id title expected_output working_directory owner assignee state worker_status depends_on done_check check_hash approved_by check_result check_event_id evidence correlation version tenant_id owner_id created_at updated_at
terminals id description tmux_session tmux_window provider agent_profile model model_honored working_directory runner_id allowed_tools delegate_tools shell_command caller_id engine provider_variant group metadata deferred_init_failure initial_delivery deferred_init_external_owner deferred_init_runtime_reclaimed session_incarnation_id identity_verified last_active memory_briefing
vault_exclusion vault_id scope scope_id cao_key last_known_relpath content_sha256 key_source key_source_reason created_at
vault_finding id vault_id vault_relpath code severity detail reconcile_run_id created_at
vault_migration_receipt receipt_id scope scope_id cao_key native_relpath native_snapshot_sha256 vault_id managed_relpath vault_note_uid published_content_sha256 superseded_edges status created_at
vault_note note_uid vault_id scope scope_id cao_key vault_relpath managed content_sha256 frontmatter_sha256 size_bytes mtime_ns status last_reconciled_at key_source key_source_reason
vault_note_alias vault_id former_relpath cao_key scope scope_id content_sha256 created_at
vault_recall_counter vault_id counter_name value
workflow_index name source_path mode step_count description indexed_at format_version
workflow_outcomes id session_name workflow_name task_label agent_profile source_terminal_id success score friction_notes created_at
workflow_plan_approval plan_id approved_at approved_by
workflow_plan_request plan_id workflow_name first_requested_at last_requested_at
workflow_run run_id workflow_name spec_snapshot inputs_json state current_step_id started_at finished_at tier generation manifest_json error kind caller_id memory_digest
workflow_run_event run_id seq event_type event_schema_version ts step_id attempt state elapsed_ms provider agent_profile engine terminal_id terminal_offset_start terminal_offset_len error_kind reason validation_result output_ref iteration which_guard_fired
workflow_run_seq run_id high_water
workflow_run_step run_id step_id state attempts output_json error updated_at call_fingerprint terminal_id reprompted error_kind result_json
"""

_UNIQUE_INDEXES = {
    "memory_metadata": frozenset({"uq_memory_key_scope_null"}),
    "memory_relationships": frozenset({"uq_memory_rel"}),
    "needs_you_record": frozenset({"uq_needs_you_record_open"}),
    "spawn_edges": frozenset({"ux_spawn_edges_launch_id"}),
}

_NONUNIQUE_INDEXES = """
decision_records ix_decision_records_terminal_id ix_decision_records_point_created_at ix_decision_records_created_at
delegation_edges ix_delegation_edges_worker_id ix_delegation_edges_state ix_delegation_edges_caller_id
ephemeral_agents ix_ephemeral_agents_launched_terminal_id
kept_terminals ix_kept_terminals_session_name
launch_records ix_launch_records_terminal_id ix_launch_records_ended_at ix_launch_records_created_at
launch_status_events ix_launch_status_events_terminal_created
memory_metadata idx_memory_updated idx_memory_type idx_memory_scope
memory_relationships idx_memory_rel_lookup
project_aliases ix_project_aliases_project_id
workflow_outcomes idx_outcome_session idx_outcome_agent
workflow_run idx_workflow_run_state idx_workflow_run_started_at
memory_usage_events ix_memory_usage_events_terminal ix_memory_usage_events_created_at
memory_usage_notes ix_memory_usage_notes_key
memory_write_events ix_memory_write_events_terminal_id
spawn_edges ix_spawn_edges_terminal_id ix_spawn_edges_parent_terminal_id ix_spawn_edges_run_id ix_spawn_edges_created_at
task_events idx_task_events_task
"""
NONUNIQUE_INDEXES_V1 = {
    fields[0]: frozenset(fields[1:])
    for fields in (line.split() for line in _NONUNIQUE_INDEXES.strip().splitlines())
}

SCHEMA_MANIFEST_V1 = {
    fields[0]: (frozenset(fields[1:]), _UNIQUE_INDEXES.get(fields[0], frozenset()))
    for fields in (line.split() for line in _COLUMNS.strip().splitlines())
}

# Tables a CAO process can create before the first ``init_db`` on a fresh home:
# the event journal (created lazily by ``event_store.emit``), the task records
# (``task_service.migrate``) and the backlog component (``backlog_*``). A database
# holding only these is CAO's own, not foreign, and the legacy chain completes it.
# With the journal on, the legacy chain creates ``cao_events`` too: the needs_you
# step journals what it opens and closes. It stays out of the manifest, which must
# also hold with the journal off.
PRE_BASELINE_TABLES = frozenset(
    {"cao_events", "tasks", "task_events", "task_assignment_acceptances", "task_baselines"}
)
PRE_BASELINE_TABLE_PREFIXES = ("backlog_",)


def is_pre_baseline_table(name: str) -> bool:
    """True for a table CAO may create before its baseline schema exists."""
    return name in PRE_BASELINE_TABLES or name.startswith(PRE_BASELINE_TABLE_PREFIXES)
