cmake_minimum_required(VERSION 3.16)
project(kindesk_core VERSION 0.1.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE RelWithDebInfo CACHE STRING "Build type" FORCE)
endif()

option(KINDESK_WITH_LOGOS_SDK "Compile the logos-cpp-sdk adapter hooks" OFF)
set(KINDESK_LOGOS_SDK_INCLUDE_DIR "" CACHE PATH "Optional logos-cpp-sdk include directory")
set(KINDESK_LOGOS_SDK_LIBRARY "" CACHE STRING "Optional logos-cpp-sdk library to link")

# The E2E test starts the real engine; default to this checkout so a plain
# `cmake -S logos/kindesk_core -B build` works out of the box.
get_filename_component(KINDESK_DEFAULT_REPO_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../.." ABSOLUTE)
set(KINDESK_REPO_ROOT "${KINDESK_DEFAULT_REPO_ROOT}" CACHE PATH
    "KinDesk repo root used as the engine working directory by the E2E test")
set(KINDESK_PYTHON_BIN "${KINDESK_REPO_ROOT}/.venv/bin/python" CACHE FILEPATH
    "Python interpreter used by the E2E supervisor test")

find_package(Threads REQUIRED)
find_package(OpenSSL REQUIRED)

add_library(kindesk_strict_warnings INTERFACE)
target_compile_options(kindesk_strict_warnings INTERFACE
  -Wall -Wextra -Wpedantic -Wshadow -Werror)

add_library(kindesk_core_lib STATIC
  src/uds_client.cpp
  src/engine_supervisor.cpp
  src/crypto.cpp
  src/device_identity.cpp
  src/sync_store.cpp
  src/sync_engine.cpp
  src/storage_adapter.cpp
  src/backup_manager.cpp
  src/backup_file.cpp
  src/logos_adapters.cpp
  src/household_controller.cpp
  src/auto_sync.cpp
  src/pairing_rendezvous.cpp
  src/file_frames.cpp
  src/file_sync_worker.cpp
  src/sync_blob_exchange.cpp
  src/kindesk_core_module.cpp)
target_include_directories(kindesk_core_lib PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}/src")
target_link_libraries(kindesk_core_lib PUBLIC Threads::Threads OpenSSL::Crypto)
target_link_libraries(kindesk_core_lib PRIVATE kindesk_strict_warnings)
# The static library is linked into Logos host shared objects.
set_target_properties(kindesk_core_lib PROPERTIES POSITION_INDEPENDENT_CODE ON)

if(KINDESK_WITH_LOGOS_SDK)
  target_compile_definitions(kindesk_core_lib PUBLIC KINDESK_WITH_LOGOS_SDK=1)
  if(KINDESK_LOGOS_SDK_INCLUDE_DIR)
    target_include_directories(kindesk_core_lib PUBLIC "${KINDESK_LOGOS_SDK_INCLUDE_DIR}")
  endif()
  if(KINDESK_LOGOS_SDK_LIBRARY)
    target_link_libraries(kindesk_core_lib PUBLIC "${KINDESK_LOGOS_SDK_LIBRARY}")
  endif()
  if(NOT KINDESK_LOGOS_SDK_INCLUDE_DIR AND NOT KINDESK_LOGOS_SDK_LIBRARY)
    message(WARNING
      "KINDESK_WITH_LOGOS_SDK=ON without KINDESK_LOGOS_SDK_INCLUDE_DIR or "
      "KINDESK_LOGOS_SDK_LIBRARY: the SDK-agnostic adapter hooks are compiled, "
      "but no SDK headers or libraries are used.")
  endif()
endif()

enable_testing()

option(KINDESK_ENABLE_E2E_TESTS "Run the live Python engine E2E test" ON)

add_executable(test_supervisor tests/test_supervisor.cpp)
target_link_libraries(test_supervisor PRIVATE kindesk_core_lib kindesk_strict_warnings)
target_compile_definitions(test_supervisor PRIVATE
  KINDESK_PYTHON_BIN="${KINDESK_PYTHON_BIN}"
  KINDESK_REPO_ROOT="${KINDESK_REPO_ROOT}")

set(KINDESK_SUPERVISOR_TESTS
  test_config_validation
  test_uds_client_auth_and_health
  test_env_allowlist_ignores_poisoned_parent
  test_backlog_timeout_and_framing
  test_shutdown_ladder_escalation
  test_startup_failure_fast_fail
  test_handoff_url_validation
  test_filesystem_and_lock_safety
  test_handoff_caller_allowlist)

foreach(test_name IN LISTS KINDESK_SUPERVISOR_TESTS)
  add_test(NAME ${test_name} COMMAND test_supervisor ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 120)
endforeach()

if(KINDESK_ENABLE_E2E_TESTS)
  add_test(NAME test_real_engine_lifecycle_e2e
           COMMAND test_supervisor test_real_engine_lifecycle_e2e)
  set_tests_properties(test_real_engine_lifecycle_e2e PROPERTIES TIMEOUT 300)
endif()

add_executable(test_backup_restore tests/test_backup_restore.cpp)
target_link_libraries(test_backup_restore PRIVATE kindesk_core_lib kindesk_strict_warnings)
target_compile_definitions(test_backup_restore PRIVATE
  KINDESK_PYTHON_BIN="${KINDESK_PYTHON_BIN}"
  KINDESK_REPO_ROOT="${KINDESK_REPO_ROOT}")

set(KINDESK_BACKUP_TESTS
  test_crypto_key_hierarchy_and_recovery_phrase
  test_aead_envelope_padding_and_tamper
  test_backup_dedup_and_epoch_rotation
  test_no_plaintext_egress_byte_scan
  test_restore_is_atomic_when_a_chunk_is_corrupt
  test_failed_restore_keeps_the_live_vault
  test_epoch_key_isolation_and_recovery
  test_json_parser_rejects_malformed_documents)

foreach(test_name IN LISTS KINDESK_BACKUP_TESTS)
  add_test(NAME ${test_name} COMMAND test_backup_restore ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 180)
endforeach()

add_executable(test_backup_file tests/test_backup_file.cpp)
target_link_libraries(test_backup_file PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_BACKUP_FILE_TESTS
  test_round_trip_database_and_file_sizes
  test_wrong_phrase_other_household_and_min_epoch
  test_rejects_damaged_and_hostile_files
  test_write_failures_leave_no_partial
  test_file_confidentiality_and_permissions
  test_shared_file_chunk_stored_once
  test_save_asks_for_phrase_when_the_wrap_is_not_here
  test_backups_before_and_after_rotation_both_restore)

foreach(test_name IN LISTS KINDESK_BACKUP_FILE_TESTS)
  add_test(NAME ${test_name} COMMAND test_backup_file ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 180)
endforeach()

if(KINDESK_ENABLE_E2E_TESTS)
  add_test(NAME test_real_engine_backup_wipe_restore_e2e
           COMMAND test_backup_restore test_real_engine_backup_wipe_restore_e2e)
  set_tests_properties(test_real_engine_backup_wipe_restore_e2e PROPERTIES TIMEOUT 600)
endif()

add_executable(test_sync_core tests/test_sync_core.cpp)
target_link_libraries(test_sync_core PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_SYNC_CORE_TESTS
  test_device_identity_pairing_and_epoch_rotation
  test_rbsr_reconciliation_and_rln_budget
  test_json_duplicate_key_rejected
  test_frozen_allowlist_rejects_forged_frames_from_revoked_peer
  test_revoked_sender_keyring_invite_is_refused)

foreach(test_name IN LISTS KINDESK_SYNC_CORE_TESTS)
  add_test(NAME ${test_name} COMMAND test_sync_core ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 120)
endforeach()

add_executable(test_sync_engine tests/test_sync_engine.cpp)
target_link_libraries(test_sync_engine PRIVATE kindesk_core_lib kindesk_strict_warnings)
target_compile_definitions(test_sync_engine PRIVATE
  KINDESK_PYTHON_BIN="${KINDESK_PYTHON_BIN}"
  KINDESK_REPO_ROOT="${KINDESK_REPO_ROOT}")

set(KINDESK_SYNC_ENGINE_TESTS
  test_oversize_event_offloads_to_storage_under_150kb_budget
  test_no_plaintext_egress_across_wire_storage_and_index
  test_catchup_answers_are_never_byte_identical
  test_wire_rbsr_catchup_respects_150kb_and_zero_plaintext
  test_post_rotation_joiner_catches_up_on_historical_and_new_epochs
  test_revoked_peer_cannot_forge_new_epoch1_events_after_removal
  test_kdr1_replay_cache_and_rate_limit_block_amplification
  test_rotate_active_epoch_is_atomic_for_unknown_revokee
  test_pending_apply_retries_transient_failure_without_redelivery
  test_pending_apply_rejected_outcome_is_transient
  test_pending_apply_permanent_failures_are_never_queued
  test_pending_apply_same_event_is_queued_once
  test_pending_apply_overflow_drops_oldest
  test_pending_apply_transient_during_retry_stops_pass
  test_pending_apply_revoked_sender_is_dropped_on_retry
  test_pending_apply_controller_status_and_autosync_tick
  test_pending_apply_frames_survive_take_and_restore)

foreach(test_name IN LISTS KINDESK_SYNC_ENGINE_TESTS)
  add_test(NAME ${test_name} COMMAND test_sync_engine ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 180)
endforeach()

if(KINDESK_ENABLE_E2E_TESTS)
  add_test(NAME test_three_real_engines_offline_edit_reconnect_and_converge_e2e
           COMMAND test_sync_engine test_three_real_engines_offline_edit_reconnect_and_converge_e2e)
  set_tests_properties(test_three_real_engines_offline_edit_reconnect_and_converge_e2e
                       PROPERTIES TIMEOUT 600)
  add_test(NAME test_hard_delete_compaction_prevents_stale_peer_resurrection
           COMMAND test_sync_engine test_hard_delete_compaction_prevents_stale_peer_resurrection)
  set_tests_properties(test_hard_delete_compaction_prevents_stale_peer_resurrection
                       PROPERTIES TIMEOUT 600)
  add_test(NAME test_apply_skipped_event_with_unrelated_deferred_orphan_does_not_store
           COMMAND test_sync_engine
                   test_apply_skipped_event_with_unrelated_deferred_orphan_does_not_store)
  set_tests_properties(test_apply_skipped_event_with_unrelated_deferred_orphan_does_not_store
                       PROPERTIES TIMEOUT 600)
  add_test(NAME test_auto_sync_workers_converge_without_manual_sync_e2e
           COMMAND test_sync_engine test_auto_sync_workers_converge_without_manual_sync_e2e)
  set_tests_properties(test_auto_sync_workers_converge_without_manual_sync_e2e
                       PROPERTIES TIMEOUT 600)
endif()

add_executable(test_auto_sync tests/test_auto_sync.cpp)
target_link_libraries(test_auto_sync PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_AUTO_SYNC_TESTS
  test_auto_sync_worker_ticks_wake_and_stop
  test_auto_sync_worker_catchup_triggers
  test_auto_sync_worker_hook_exceptions
  test_controller_auto_sync_gating
  test_controller_engine_stopped_outcome
  test_bridge_incoming_notifier)

foreach(test_name IN LISTS KINDESK_AUTO_SYNC_TESTS)
  add_test(NAME ${test_name} COMMAND test_auto_sync ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 120)
endforeach()

add_executable(test_loam_transport tests/test_loam_transport.cpp)
target_link_libraries(test_loam_transport PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_LOAM_TESTS
  test_decode_loam_payload
  test_loam_frame_hash
  test_probe_backoff_schedule
  test_choose_active_bearer
  test_bridge_driven_by_loam_style_transport)

foreach(test_name IN LISTS KINDESK_LOAM_TESTS)
  add_test(NAME ${test_name} COMMAND test_loam_transport ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 120)
endforeach()

add_executable(test_backup_pointer tests/test_backup_pointer.cpp)
target_link_libraries(test_backup_pointer PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_BACKUP_POINTER_TESTS
  test_kdb1_round_trip_and_rejects
  test_transient_download_classifier
  test_kdb1_controller_learns_and_persists
  test_kdb1_controller_republishes_on_catchup
  test_kdb1_old_state_without_pointer_loads)

foreach(test_name IN LISTS KINDESK_BACKUP_POINTER_TESTS)
  add_test(NAME ${test_name} COMMAND test_backup_pointer ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 120)
endforeach()

add_executable(test_pairing_rendezvous tests/test_pairing_rendezvous.cpp)
target_link_libraries(test_pairing_rendezvous PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_PAIRING_TESTS
  test_pairing_code_round_trip_and_parse
  test_happy_path_same_sas_and_invite_order
  test_mitm_sas_never_matches
  test_either_confirm_order_and_single_sided_no_invite
  test_commit_mismatch_fails_without_sas
  test_wrong_code_frames_rejected
  test_expiry_and_no_answer
  test_replay_and_duplicates
  test_revoked_joiner_refused
  test_parser_rejects_without_crash
  test_controller_end_to_end_and_sync
  test_lost_done_is_resent_without_the_screen
  test_lock_mid_pairing_wipes_session
  test_code_starting_with_kdp_parses_bare
  test_host_confirm_before_sas_refused
  test_retransmits_survive_byte_dedup)

foreach(test_name IN LISTS KINDESK_PAIRING_TESTS)
  add_test(NAME ${test_name} COMMAND test_pairing_rendezvous ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 180)
endforeach()

add_executable(test_file_sync tests/test_file_sync.cpp)
target_link_libraries(test_file_sync PRIVATE kindesk_core_lib kindesk_strict_warnings)
target_compile_definitions(test_file_sync PRIVATE
  KINDESK_PYTHON_BIN="${KINDESK_PYTHON_BIN}"
  KINDESK_REPO_ROOT="${KINDESK_REPO_ROOT}")

set(KINDESK_FILE_SYNC_TESTS
  test_codec_round_trip_and_rejections
  test_file_sizes_and_three_hundred_files
  test_loss_duplication_and_reordering
  test_resume_from_partial_after_worker_recreated
  test_two_sources_with_different_sha_no_thrash
  test_source_vanishes_mid_file
  test_lock_mid_transfer_and_idle_expiry
  test_hostile_frames_ignored_and_counted
  test_no_space_rejected_not_wanted
  test_inbox_bounds_and_third_device_ignores_others
  test_no_plaintext_or_key_on_wire
  test_threaded_start_stop_during_transfer
  test_engine_client_binary_404_416_oversize_bad_key
  test_reports_before_scans_and_requests_are_bounded
  test_failing_engine_backs_off_then_recovers
  test_approved_scan_starts_within_seconds
  test_browser_use_keeps_the_session_open
  test_waiting_count_without_peer_and_clock_set_back)

foreach(test_name IN LISTS KINDESK_FILE_SYNC_TESTS)
  add_test(NAME ${test_name} COMMAND test_file_sync ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 300)
endforeach()

if(KINDESK_ENABLE_E2E_TESTS)
  add_test(NAME test_real_engine_file_transfer_e2e
           COMMAND test_file_sync test_real_engine_file_transfer_e2e)
  set_tests_properties(test_real_engine_file_transfer_e2e PROPERTIES TIMEOUT 300)
endif()

add_executable(test_sync_blob_exchange tests/test_sync_blob_exchange.cpp)
target_link_libraries(test_sync_blob_exchange PRIVATE kindesk_core_lib kindesk_strict_warnings)

set(KINDESK_SYNC_BLOB_TESTS
  test_large_event_transfers_over_lan
  test_small_event_not_blocked_by_large
  test_lan_down_storage_fallback_pacing
  test_tampered_wrong_hash_oversize_refused
  test_backup_chunk_not_served_and_index_persists
  test_engine_isolation_mixed_and_counts
  test_caps_and_expiry
  test_lock_during_fetch_then_unlock_applies
  test_concurrency_get_list_submit)

foreach(test_name IN LISTS KINDESK_SYNC_BLOB_TESTS)
  add_test(NAME ${test_name} COMMAND test_sync_blob_exchange ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 300)
endforeach()

add_executable(test_phase4_gate tests/test_phase4_gate.cpp)
target_link_libraries(test_phase4_gate PRIVATE kindesk_core_lib kindesk_strict_warnings)
target_compile_definitions(test_phase4_gate PRIVATE
  KINDESK_PYTHON_BIN="${KINDESK_PYTHON_BIN}"
  KINDESK_REPO_ROOT="${KINDESK_REPO_ROOT}")

add_test(NAME test_household_core_auth_lockout_and_encrypted_state
         COMMAND test_phase4_gate test_household_core_auth_lockout_and_encrypted_state)
set_tests_properties(test_household_core_auth_lockout_and_encrypted_state PROPERTIES TIMEOUT 120)

add_test(NAME test_callback_adapters_fail_closed_on_tamper_and_oversize
         COMMAND test_phase4_gate test_callback_adapters_fail_closed_on_tamper_and_oversize)
set_tests_properties(test_callback_adapters_fail_closed_on_tamper_and_oversize
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_rln_budget_100_events_benchmark
         COMMAND test_phase4_gate test_rln_budget_100_events_benchmark)
set_tests_properties(test_rln_budget_100_events_benchmark PROPERTIES TIMEOUT 180)

add_test(NAME test_bad_invite_on_joined_device_preserves_state_and_unlock
         COMMAND test_phase4_gate test_bad_invite_on_joined_device_preserves_state_and_unlock)
set_tests_properties(test_bad_invite_on_joined_device_preserves_state_and_unlock
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_idle_expiry_clears_keys_on_status_and_allows_reunlock
         COMMAND test_phase4_gate test_idle_expiry_clears_keys_on_status_and_allows_reunlock)
set_tests_properties(test_idle_expiry_clears_keys_on_status_and_allows_reunlock
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_dual_cid_storage_locator_and_tamper_verification
         COMMAND test_phase4_gate test_dual_cid_storage_locator_and_tamper_verification)
set_tests_properties(test_dual_cid_storage_locator_and_tamper_verification
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_kdk1_online_epoch_rotation_auto_distributes_to_active_peers
         COMMAND test_phase4_gate
                 test_kdk1_online_epoch_rotation_auto_distributes_to_active_peers)
set_tests_properties(test_kdk1_online_epoch_rotation_auto_distributes_to_active_peers
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_kdk1_offline_peer_catches_up_on_reconnect
         COMMAND test_phase4_gate test_kdk1_offline_peer_catches_up_on_reconnect)
set_tests_properties(test_kdk1_offline_peer_catches_up_on_reconnect
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_kdk1_rejects_revoked_sender_and_wrong_topic_and_forged_sig
         COMMAND test_phase4_gate
                 test_kdk1_rejects_revoked_sender_and_wrong_topic_and_forged_sig)
set_tests_properties(test_kdk1_rejects_revoked_sender_and_wrong_topic_and_forged_sig
                     PROPERTIES TIMEOUT 120)

if(KINDESK_ENABLE_E2E_TESTS)
  add_test(NAME test_household_kdp2_pairing_rotation_and_recovery_restore_e2e
           COMMAND test_phase4_gate
                   test_household_kdp2_pairing_rotation_and_recovery_restore_e2e)
  set_tests_properties(test_household_kdp2_pairing_rotation_and_recovery_restore_e2e
                       PROPERTIES TIMEOUT 600)
endif()

add_test(NAME test_logos_delivery_bridge_threadsafe_inbox_dedup_and_fallback
         COMMAND test_phase4_gate test_logos_delivery_bridge_threadsafe_inbox_dedup_and_fallback)
set_tests_properties(test_logos_delivery_bridge_threadsafe_inbox_dedup_and_fallback
                     PROPERTIES TIMEOUT 180)

add_test(NAME test_logos_storage_bridge_write_through_cross_device_and_tamper
         COMMAND test_phase4_gate test_logos_storage_bridge_write_through_cross_device_and_tamper)
set_tests_properties(test_logos_storage_bridge_write_through_cross_device_and_tamper
                     PROPERTIES TIMEOUT 180)

add_test(NAME test_logos_live_bridges_end_to_end_kdk1_and_offload
         COMMAND test_phase4_gate test_logos_live_bridges_end_to_end_kdk1_and_offload)
set_tests_properties(test_logos_live_bridges_end_to_end_kdk1_and_offload
                     PROPERTIES TIMEOUT 180)

add_test(NAME test_kdk1_compromised_peer_cannot_forge_rotation_or_revocation
         COMMAND test_phase4_gate
                 test_kdk1_compromised_peer_cannot_forge_rotation_or_revocation)
set_tests_properties(test_kdk1_compromised_peer_cannot_forge_rotation_or_revocation
                     PROPERTIES TIMEOUT 120)

add_test(NAME test_edits_after_a_restore_still_sync
         COMMAND test_phase4_gate test_edits_after_a_restore_still_sync)
set_tests_properties(test_edits_after_a_restore_still_sync PROPERTIES TIMEOUT 120)

add_test(NAME test_kdk1_adopter_can_immediately_create_backup_and_restore
         COMMAND test_phase4_gate
                 test_kdk1_adopter_can_immediately_create_backup_and_restore)
set_tests_properties(test_kdk1_adopter_can_immediately_create_backup_and_restore
                     PROPERTIES TIMEOUT 300)

add_test(NAME test_kdk1_large_revocation_roster_5000_digests_offloads_to_storage
         COMMAND test_phase4_gate
                 test_kdk1_large_revocation_roster_5000_digests_offloads_to_storage)
set_tests_properties(test_kdk1_large_revocation_roster_5000_digests_offloads_to_storage
                     PROPERTIES TIMEOUT 180)

add_test(NAME test_kdk1_large_roster_offline_storage_fails_closed_without_publishing
         COMMAND test_phase4_gate
                 test_kdk1_large_roster_offline_storage_fails_closed_without_publishing)
set_tests_properties(test_kdk1_large_roster_offline_storage_fails_closed_without_publishing
                     PROPERTIES TIMEOUT 180)

add_test(NAME test_storage_bridge_promotes_local_fallback_chunks_when_online
         COMMAND test_phase4_gate
                 test_storage_bridge_promotes_local_fallback_chunks_when_online)
set_tests_properties(test_storage_bridge_promotes_local_fallback_chunks_when_online
                     PROPERTIES TIMEOUT 180)

add_test(NAME test_delivery_bridge_tail_drop_and_magic_prefilter
         COMMAND test_phase4_gate test_delivery_bridge_tail_drop_and_magic_prefilter)
set_tests_properties(test_delivery_bridge_tail_drop_and_magic_prefilter
                     PROPERTIES TIMEOUT 180)
