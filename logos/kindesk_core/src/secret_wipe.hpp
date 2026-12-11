// In-place secret wiping shared by the supervisor and the control client.
//
// `std::string::clear()` and `std::string` destruction leave the old bytes in
// freed heap, where a later allocation (or a core dump) can surface them. Every
// buffer that has held the passphrase, the control token, a bearer token, a
// request line, or a handoff URL goes through `wipeString()` before it is
// released.
#pragma once

#include <cstddef>
#include <string>

#if defined(__linux__) && defined(__GLIBC__)
#include <string.h>  // explicit_bzero
#endif

namespace kindesk {

/// Overwrites every byte of `value`, then clears it.
inline void wipeString(std::string& value) {
    if (!value.empty()) {
#if defined(__linux__) && defined(__GLIBC__)
        // Guaranteed not to be optimised away, unlike a plain memset loop.
        ::explicit_bzero(value.data(), value.size());
#else
        volatile char* data = &value[0];
        for (std::size_t i = 0; i < value.size(); ++i) {
            data[i] = '\0';
        }
#endif
    }
    value.clear();
}

}  // namespace kindesk
