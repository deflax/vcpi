#pragma once
#include <cerrno>
#include <fcntl.h>
#include <system_error>
#include <unistd.h>

namespace vcpi {
// ftruncate alone leaves holes. A first write via MAP_SHARED can then raise
// SIGBUS on a full volume instead of returning an error to the staging owner.
inline void reserveMapping(int fd, off_t bytes, const char* operation) {
#if defined(__APPLE__)
    fstore_t store{};
    store.fst_flags = F_ALLOCATEALL;
    store.fst_posmode = F_PEOFPOSMODE;
    store.fst_length = bytes;
    if (::fcntl(fd, F_PREALLOCATE, &store) == -1 || ::ftruncate(fd, bytes) == -1)
        throw std::system_error(errno, std::generic_category(), operation);
#else
    const int error = ::posix_fallocate(fd, 0, bytes);
    if (error != 0) throw std::system_error(error, std::generic_category(), operation);
#endif
}
} // namespace vcpi
