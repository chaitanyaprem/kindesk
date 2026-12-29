cmake_minimum_required(VERSION 3.16)
project(kindesk_core_plugin LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(DEFINED ENV{LOGOS_MODULE_BUILDER_ROOT})
    include($ENV{LOGOS_MODULE_BUILDER_ROOT}/cmake/LogosModule.cmake)
else()
    message(FATAL_ERROR "LogosModule.cmake not found. Set LOGOS_MODULE_BUILDER_ROOT.")
endif()

# Engine sources are copied to vendor/kindesk_core by the flake preConfigure
# hook, after the contract generator has read this module and before cmake.
logos_module(
    NAME kindesk_core
    SOURCES
        src/kindesk_core_impl.h
        src/kindesk_core_impl.cpp
        vendor/kindesk_core/uds_client.cpp
        vendor/kindesk_core/engine_supervisor.cpp
        vendor/kindesk_core/crypto.cpp
        vendor/kindesk_core/device_identity.cpp
        vendor/kindesk_core/storage_adapter.cpp
        vendor/kindesk_core/backup_manager.cpp
        vendor/kindesk_core/backup_file.cpp
        vendor/kindesk_core/sync_store.cpp
        vendor/kindesk_core/sync_engine.cpp
        vendor/kindesk_core/logos_adapters.cpp
        vendor/kindesk_core/household_controller.cpp
        vendor/kindesk_core/auto_sync.cpp
        vendor/kindesk_core/pairing_rendezvous.cpp
        vendor/kindesk_core/file_frames.cpp
        vendor/kindesk_core/file_sync_worker.cpp
        vendor/kindesk_core/sync_blob_exchange.cpp
        vendor/kindesk_core/kindesk_core_module.cpp
    FIND_PACKAGES
        OpenSSL
        Threads
    LINK_LIBRARIES
        OpenSSL::Crypto
        Threads::Threads
    INCLUDE_DIRS
        ${CMAKE_CURRENT_SOURCE_DIR}/vendor/kindesk_core
        ${CMAKE_CURRENT_SOURCE_DIR}/src
)

set_target_properties(kindesk_core_module_plugin PROPERTIES
    CXX_STANDARD 20
    CXX_STANDARD_REQUIRED ON
    CXX_EXTENSIONS OFF
)
