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
  src/storage_adapter.cpp
  src/backup_manager.cpp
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
  test_epoch_key_isolation_and_recovery
  test_json_parser_rejects_malformed_documents)

foreach(test_name IN LISTS KINDESK_BACKUP_TESTS)
  add_test(NAME ${test_name} COMMAND test_backup_restore ${test_name})
  set_tests_properties(${test_name} PROPERTIES TIMEOUT 180)
endforeach()

if(KINDESK_ENABLE_E2E_TESTS)
  add_test(NAME test_real_engine_backup_wipe_restore_e2e
           COMMAND test_backup_restore test_real_engine_backup_wipe_restore_e2e)
  set_tests_properties(test_real_engine_backup_wipe_restore_e2e PROPERTIES TIMEOUT 600)
endif()
