/* SPDX-License-Identifier: MPL-2.0 */
/*
 * fnOS-Container storage compatibility probe.
 *
 * This is an intentionally small LD_PRELOAD shim used to investigate how
 * fnOS validates storage volumes.  It does not create, format, mount or
 * modify any block device.  It only answers fnOS' internal "is this a trim
 * storage device?" predicate for container-backed volume paths and records
 * the arguments it observes so the compatibility layer can be designed from
 * evidence rather than guesses.
 *
 * Build:  cc -shared -fPIC -O2 -Wall -Wextra -o storage_compat.so storage_compat.c -ldl
 * Use:    LD_PRELOAD=/path/to/storage_compat.so <fnOS service>
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define COMPAT_LOG "/run/fnos-storage-compat.log"
#define LOG_LIMIT 500

typedef bool (*predicate_fn)(const char *);

static predicate_fn real_is_trim_storage;
static predicate_fn real_is_dev_diskmapper;

/*
 * storage.hdl references the C++-mangled spelling of is_dev_diskmapper
 * (_Z17is_dev_diskmapperPKc), so the probe must export that exact symbol.
 */
bool compat_is_dev_diskmapper(const char *dev)
    __asm__("_Z17is_dev_diskmapperPKc");
static pthread_once_t init_once = PTHREAD_ONCE_INIT;
static int log_fd = -1;
static unsigned long log_count;

static void compat_init(void)
{
    real_is_trim_storage = (predicate_fn)dlsym(RTLD_NEXT, "is_trim_storage");
    real_is_dev_diskmapper = (predicate_fn)dlsym(RTLD_NEXT, "_Z17is_dev_diskmapperPKc");
    log_fd = open(COMPAT_LOG, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
}

static void compat_log(const char *fn, const char *arg, bool result)
{
    if (log_fd < 0) {
        return;
    }
    if (__sync_fetch_and_add(&log_count, 1) >= LOG_LIMIT) {
        return;
    }
    char buf[512];
    int n = snprintf(buf, sizeof(buf), "%s(%s) -> %d\n",
                     fn, arg ? arg : "(null)", result ? 1 : 0);
    if (n < 0) {
        return;
    }
    if ((size_t)n > sizeof(buf) - 1) {
        n = (int)sizeof(buf) - 1;
    }
    ssize_t ignored = write(log_fd, buf, (size_t)n);
    (void)ignored;
}

/*
 * Container-backed volumes live under /volNN.  fnOS normally only accepts
 * device-mapper volumes whose LVM name starts with "trim_"; the shim marks
 * the container's explicit volume paths as valid while leaving every other
 * argument to the original implementation.
 */
static bool is_container_volume(const char *path)
{
    if (path == NULL || strncmp(path, "/vol", 4) != 0) {
        return false;
    }
    const char *suffix = path + 4;
    int digits = 0;
    while (*suffix >= '0' && *suffix <= '9') {
        if (++digits > 4) {
            return false;
        }
        suffix++;
    }
    /* Exactly "/vol" + 1..4 digits: reject "/vol", "/vol1abc" and "/vol/". */
    return digits > 0 && *suffix == '\0';
}

bool is_trim_storage(const char *dev)
{
    pthread_once(&init_once, compat_init);
    bool result;
    if (is_container_volume(dev)) {
        result = true;
    } else if (real_is_trim_storage != NULL) {
        result = real_is_trim_storage(dev);
    } else {
        result = false;
    }
    compat_log("is_trim_storage", dev, result);
    return result;
}

bool compat_is_dev_diskmapper(const char *dev)
{
    pthread_once(&init_once, compat_init);
    bool result;
    if (is_container_volume(dev)) {
        result = true;
    } else if (real_is_dev_diskmapper != NULL) {
        result = real_is_dev_diskmapper(dev);
    } else {
        result = false;
    }
    compat_log("is_dev_diskmapper", dev, result);
    return result;
}
