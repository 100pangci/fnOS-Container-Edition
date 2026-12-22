/* SPDX-License-Identifier: MPL-2.0 */
/*
 * fnOS volume semantics shim (experimental, opt-in).
 *
 * fnOS userspace expects a small set of trimfs-specific behaviours from the
 * kernel:
 *
 *   1. unlinkat() with a negative "magic dirfd" performs delete interception.
 *      The observed magic values are:
 *
 *        -7125  permanent delete (purge), file
 *        -7126  move to trash,         file or directory
 *        -7127  permanent delete (purge), file
 *        -7128  move to trash,         file
 *
 *      The target type is carried by AT_REMOVEDIR in the flags argument rather
 *      than by the magic value.
 *
 *   2. POSIX ACL blobs produced by fnOS omit ACL_MASK when named users or
 *      groups are present.  trimfs accepts that, but a standard Linux kernel
 *      rejects the blob with EINVAL.  The resulting UI symptom is
 *      "grant myself permission" failing with errno 22.
 *
 * This shim translates those two semantics onto an ordinary Linux filesystem.
 * It never creates block devices, never changes mount state, never bypasses
 * fnOS authentication/permission checks (the caller still decides whether the
 * operation is allowed), and only recognises the four magic dirfd values above.
 *
 * Build (shared object):
 *   cc -shared -fPIC -O2 -Wall -Wextra -o volume_semantics.so volume_semantics.c -ldl
 *
 * Build (self-test binary):
 *   cc -DFNOS_SEMANTICS_TEST -O2 -Wall -Wextra -o volume_semantics_test volume_semantics.c
 *   ./volume_semantics_test
 */

#define _GNU_SOURCE

#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/xattr.h>
#include <time.h>
#include <unistd.h>

#ifndef RENAME_NOREPLACE
#define RENAME_NOREPLACE (1u << 0)
#endif

#define TRASH_FILE_MAGIC (-7128)
#define PURGE_FILE_MAGIC (-7127)
#define TRASH_DIR_MAGIC (-7126)
#define PURGE_DIR_MAGIC (-7125)

#define COMPAT_LOG "/run/fnos-volume-semantics.log"
#define LOG_LIMIT 4000
#define MAX_ACL_BLOB (64 * 1024)
#define TRASH_SUFFIX_MAX 10000
/* Volume policy written by the container installer.  When present it is the
 * authoritative list of directory volumes; a path below an unlisted /volN is
 * refused instead of being written into the container's writable layer. */
#define VOLUME_CONFIG "/usr/local/lib/fnos-container/volumes.json"
#define MAX_PURGE_DEPTH 128
/* The trash/purge syscalls need only three arguments; reading all six
 * varargs unconditionally is undefined behaviour for every other syscall.
 * Table the arities of the calls fnOS is known to issue and forward only
 * that many arguments.  An unknown syscall falls back to six, which is the
 * historical behaviour. */
#define MAX_SYSCALL_ARGS 6

static pthread_once_t init_once = PTHREAD_ONCE_INIT;
static int log_fd = -1;
static unsigned long log_count;

typedef int (*unlinkat_fn)(int, const char *, int);
typedef int (*rename_fn)(const char *, const char *);
typedef int (*renameat_fn)(int, const char *, int, const char *);
typedef int (*renameat2_fn)(int, const char *, int, const char *, unsigned int);
typedef long (*syscall_fn)(long, ...);
typedef int (*setxattr_fn)(const char *, const char *, const void *, size_t, int);
typedef int (*lsetxattr_fn)(const char *, const char *, const void *, size_t, int);
typedef int (*fsetxattr_fn)(int, const char *, const void *, size_t, int);

static unlinkat_fn real_unlinkat;
static rename_fn real_rename;
static renameat_fn real_renameat;
static renameat2_fn real_renameat2;
static syscall_fn real_syscall;
static setxattr_fn real_setxattr;
static lsetxattr_fn real_lsetxattr;
static fsetxattr_fn real_fsetxattr;

static void compat_init(void)
{
    real_unlinkat = (unlinkat_fn)dlsym(RTLD_NEXT, "unlinkat");
    real_rename = (rename_fn)dlsym(RTLD_NEXT, "rename");
    real_renameat = (renameat_fn)dlsym(RTLD_NEXT, "renameat");
    real_renameat2 = (renameat2_fn)dlsym(RTLD_NEXT, "renameat2");
    real_syscall = (syscall_fn)dlsym(RTLD_NEXT, "syscall");
    real_setxattr = (setxattr_fn)dlsym(RTLD_NEXT, "setxattr");
    real_lsetxattr = (lsetxattr_fn)dlsym(RTLD_NEXT, "lsetxattr");
    real_fsetxattr = (fsetxattr_fn)dlsym(RTLD_NEXT, "fsetxattr");
    log_fd = open(COMPAT_LOG, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (log_fd >= 0) {
        (void)fchmod(log_fd, 0600);
    }
}

static void compat_log(const char *fmt, ...)
{
    if (log_fd < 0) {
        return;
    }
    if (__sync_fetch_and_add(&log_count, 1) >= LOG_LIMIT) {
        return;
    }
    char buf[640];
    int n = snprintf(buf, sizeof(buf), "[%d] ", (int)getpid());
    if (n < 0 || n >= (int)sizeof(buf)) {
        return;
    }
    va_list ap;
    va_start(ap, fmt);
    int m = vsnprintf(buf + n, sizeof(buf) - (size_t)n, fmt, ap);
    va_end(ap);
    if (m < 0) {
        return;
    }
    if (m >= (int)(sizeof(buf) - (size_t)n)) {
        m = (int)(sizeof(buf) - (size_t)n) - 1;
    }
    size_t total = (size_t)n + (size_t)m;
    buf[total++] = '\n';
    ssize_t ignored = write(log_fd, buf, total);
    (void)ignored;
}

/* ------------------------------------------------------------------------- */
/* Path validation                                                           */
/* ------------------------------------------------------------------------- */

struct vol_path {
    char base[48];          /* "/volNN/UID" */
    char volume[16];        /* "/volNN" */
    char trashdir[PATH_MAX];
    const char *rel;        /* path below "/volNN/UID/" */
    unsigned vol;
    uid_t uid;
};

static bool valid_component(const char *s, size_t len)
{
    if (len == 0 || len > 255) {
        return false;
    }
    if ((len == 1 && s[0] == '.') || (len == 2 && s[0] == '.' && s[1] == '.')) {
        return false;
    }
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == 0 || c == '/' || c < 0x20 || c == 0x7f) {
            return false;
        }
    }
    return true;
}

/*
 * Validate "/vol<1-4 digits>/<1-7 digits>/<non-empty relative path>" without
 * following anything.  A leading slash is optional because some fnOS calls
 * pass "vol1/1000/..." to the magic syscall.
 */
static int parse_volume_path(const char *path, struct vol_path *out)
{
    if (path == NULL || *path == '\0') {
        return -1;
    }
    if (*path == '/') {
        path++;
    }
    if (strncmp(path, "vol", 3) != 0) {
        return -1;
    }
    const char *p = path + 3;
    if (*p < '0' || *p > '9') {
        return -1;
    }
    unsigned vol = 0;
    int digits = 0;
    while (*p >= '0' && *p <= '9') {
        vol = vol * 10u + (unsigned)(*p - '0');
        if (++digits > 4 || vol > 9999u) {
            return -1;
        }
        p++;
    }
    if (*p != '/') {
        return -1;
    }
    p++;
    if (*p < '0' || *p > '9') {
        return -1;
    }
    unsigned uid = 0;
    digits = 0;
    while (*p >= '0' && *p <= '9') {
        uid = uid * 10u + (unsigned)(*p - '0');
        if (++digits > 7 || uid > 4194304u) {
            return -1;
        }
        p++;
    }
    if (*p != '/') {
        return -1;
    }
    p++;
    if (*p == '\0') {
        return -1;
    }
    const char *rel = p;
    size_t rel_len = strlen(rel);
    if (rel_len >= PATH_MAX - 64) {
        return -1;
    }
    const char *component = rel;
    while (*component != '\0') {
        const char *slash = strchr(component, '/');
        size_t len = slash ? (size_t)(slash - component) : strlen(component);
        if (!valid_component(component, len)) {
            return -1;
        }
        if (slash == NULL) {
            break;
        }
        component = slash + 1;
    }
    if (snprintf(out->volume, sizeof(out->volume), "/vol%u", vol) >=
        (int)sizeof(out->volume)) {
        return -1;
    }
    if (snprintf(out->base, sizeof(out->base), "/vol%u/%u", vol, uid) >= (int)sizeof(out->base)) {
        return -1;
    }
    if (snprintf(out->trashdir, sizeof(out->trashdir), "%s/.@#local/trash", out->base) >=
        (int)sizeof(out->trashdir)) {
        return -1;
    }
    out->rel = rel;
    out->vol = vol;
    out->uid = (uid_t)uid;
    return 0;
}

/* Absolute path spelling.  Calls that omit the leading slash are interpreted
 * relative to the volume root, which is how trimfs resolves them. */
static int absolute_path(const char *path, char *buf, size_t cap)
{
    if (path == NULL || *path == '\0') {
        return -1;
    }
    if (*path == '/') {
        if (strlen(path) >= cap) {
            return -1;
        }
        strcpy(buf, path);
        return 0;
    }
    if (snprintf(buf, cap, "/%s", path) >= (int)cap) {
        return -1;
    }
    return 0;
}

/* ------------------------------------------------------------------------- */
/* POSIX ACL mask repair                                                     */
/* ------------------------------------------------------------------------- */

#define ACL_USER_OBJ 0x01
#define ACL_USER 0x02
#define ACL_GROUP_OBJ 0x04
#define ACL_GROUP 0x08
#define ACL_MASK 0x10
#define ACL_OTHER 0x20

static uint16_t le16(const unsigned char *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t le32(const unsigned char *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

/*
 * Insert an ACL_MASK entry when named users/groups are present but the blob
 * lacks one.  Returns 1 when a corrected blob was written to out, 0 when the
 * input is already acceptable (out untouched, *outlen = len), -1 when the blob
 * is malformed or out is too small.
 */
static int acl_fix_mask(const void *in, size_t len, void *out, size_t cap, size_t *outlen)
{
    const unsigned char *src = (const unsigned char *)in;
    if (src == NULL || len < 4 + 8 * 3 || len > MAX_ACL_BLOB) {
        return -1;
    }
    if ((len - 4) % 8 != 0) {
        return -1;
    }
    if (le32(src) != 2) {
        return -1;
    }
    size_t count = (len - 4) / 8;
    const unsigned char *entries = src + 4;
    bool has_named = false;
    bool has_mask = false;
    unsigned mask = 0;
    ssize_t other_index = -1;
    for (size_t i = 0; i < count; i++) {
        const unsigned char *e = entries + i * 8;
        uint16_t tag = le16(e);
        uint16_t perm = le16(e + 2);
        if ((perm & ~(uint16_t)7) != 0) {
            return -1; /* undefined permission bits: let the kernel decide */
        }
        switch (tag) {
        case ACL_USER:
        case ACL_GROUP:
            if (has_mask) {
                /* A named entry after the mask is not a canonical ACL; do not
                 * try to "repair" ordering, pass the original to the kernel,
                 * which rejects it with EINVAL. */
                return -1;
            }
            has_named = true;
            mask |= (unsigned)(perm & 7);
            break;
        case ACL_GROUP_OBJ:
            mask |= (unsigned)(perm & 7);
            break;
        case ACL_MASK:
            has_mask = true;
            break;
        case ACL_OTHER:
            other_index = (ssize_t)i;
            break;
        default:
            break;
        }
    }
    if (!has_named || has_mask) {
        *outlen = len;
        return 0;
    }
    if (other_index != (ssize_t)count - 1 || out == NULL || cap < len + 8) {
        return -1;
    }
    memcpy(out, src, 4 + (size_t)other_index * 8);
    unsigned char *dst = (unsigned char *)out + 4 + (size_t)other_index * 8;
    dst[0] = (unsigned char)(ACL_MASK & 0xff);
    dst[1] = 0;
    dst[2] = (unsigned char)(mask & 0xff);
    dst[3] = 0;
    dst[4] = dst[5] = dst[6] = dst[7] = 0xff;
    memcpy(dst + 8, entries + (size_t)other_index * 8, (count - (size_t)other_index) * 8);
    *outlen = len + 8;
    return 1;
}

static bool is_posix_acl_name(const char *name)
{
    return name != NULL &&
           (strcmp(name, "system.posix_acl_access") == 0 ||
            strcmp(name, "system.posix_acl_default") == 0);
}

static int set_acl_with_mask(const char *name, const void *value, size_t size,
                             int (*apply)(void *ctx, const char *name, const void *value,
                                          size_t size),
                             void *ctx)
{
    if (!is_posix_acl_name(name) || value == NULL || size < 4 + 8 * 3 || size > MAX_ACL_BLOB) {
        return -2;
    }
    unsigned char stack[4096];
    unsigned char *scratch = stack;
    if (size + 8 > sizeof(stack)) {
        scratch = (unsigned char *)malloc(size + 8);
        if (scratch == NULL) {
            errno = ENOMEM;
            return -1;
        }
    }
    size_t new_len = 0;
    int changed = acl_fix_mask(value, size, scratch, size + 8, &new_len);
    int rc;
    if (changed == 1) {
        compat_log("acl: inserted ACL_MASK name=%s size=%zu->%zu", name, size, new_len);
        rc = apply(ctx, name, scratch, new_len);
        if (scratch != stack) {
            free(scratch);
        }
        return rc;
    }
    if (scratch != stack) {
        free(scratch);
    }
    return -2;
}

struct setxattr_ctx {
    const char *path;
    int flags;
};

static int apply_setxattr(void *ctx, const char *name, const void *value, size_t size)
{
    struct setxattr_ctx *c = (struct setxattr_ctx *)ctx;
    return real_setxattr(c->path, name, value, size, c->flags);
}

struct lsetxattr_ctx {
    const char *path;
    int flags;
};

static int apply_lsetxattr(void *ctx, const char *name, const void *value, size_t size)
{
    struct lsetxattr_ctx *c = (struct lsetxattr_ctx *)ctx;
    return real_lsetxattr(c->path, name, value, size, c->flags);
}

struct fsetxattr_ctx {
    int fd;
    int flags;
};

static int apply_fsetxattr(void *ctx, const char *name, const void *value, size_t size)
{
    struct fsetxattr_ctx *c = (struct fsetxattr_ctx *)ctx;
    return real_fsetxattr(c->fd, name, value, size, c->flags);
}

/* ------------------------------------------------------------------------- */
/* Trash + purge                                                             */
/* ------------------------------------------------------------------------- */

/*
 * Return 1 when ``mount`` (e.g. "/vol1") is an active mount point according
 * to /proc/self/mountinfo, 0 when it is not, -1 when mountinfo is unreadable.
 * A configured directory volume that lost its bind mount must not be written
 * to: without this check the rename would land in the container's writable
 * layer and the data would silently disappear at the next container rebuild.
 */
static int mount_point_present(const char *mount)
{
    int fd = open("/proc/self/mountinfo", O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    char buf[65536];
    ssize_t got = read(fd, buf, sizeof(buf) - 1);
    int saved = errno;
    close(fd);
    if (got < 0) {
        errno = saved;
        return -1;
    }
    buf[got] = '\0';
    char *line = buf;
    int found = 0;
    while (line != NULL && *line != '\0') {
        char *next = strchr(line, '\n');
        if (next != NULL) {
            *next++ = '\0';
        }
        /* Fields before the optional separator: id parent major:minor root
         * mountpoint options...  The mount point is the fifth field.  Parse a
         * copy because strtok_r modifies the buffer. */
        char scratch[4096];
        if (strlen(line) < sizeof(scratch)) {
            memcpy(scratch, line, strlen(line) + 1);
            char *save = NULL;
            char *field = strtok_r(scratch, " ", &save);
            int index = 0;
            while (field != NULL) {
                if (index == 4) {
                    if (strcmp(field, mount) == 0) {
                        found = 1;
                    }
                    break;
                }
                field = strtok_r(NULL, " ", &save);
                index++;
            }
        }
        if (found) {
            break;
        }
        line = next;
    }
    return found;
}

/*
 * Check the explicit directory-volume policy.
 *
 * Returns 1 when /volN is listed in volumes.json, 0 when the file is absent
 * (older installations; the mount-point check still applies), -1 when the
 * file exists but does not list the volume or cannot be parsed.  The caller
 * treats -1 as a hard failure rather than guessing.
 */
static int configured_volume(const char *mount)
{
    int fd = open(VOLUME_CONFIG, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return errno == ENOENT ? 0 : -1;
    }
    char buf[65536];
    ssize_t got = read(fd, buf, sizeof(buf) - 1);
    int saved = errno;
    close(fd);
    if (got < 0) {
        errno = saved;
        return -1;
    }
    buf[got] = '\0';

    /* Minimal JSON string scan for "mount" : "<value>".  The installer writes
     * a flat list of objects; being tolerant of whitespace keeps the shim
     * independent of the JSON writer used by the CLI. */
    const char *p = buf;
    while ((p = strstr(p, "\"mount\"")) != NULL) {
        p += 7;
        while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') {
            p++;
        }
        if (*p != ':') {
            continue;
        }
        p++;
        while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') {
            p++;
        }
        if (*p != '"') {
            continue;
        }
        p++;
        const char *end = strchr(p, '"');
        if (end == NULL) {
            return -1;
        }
        size_t len = (size_t)(end - p);
        if (len == strlen(mount) && memcmp(p, mount, len) == 0) {
            return 1;
        }
        p = end + 1;
    }
    return -1;
}

/* The native account wizard calls trim_set_quota even for "unlimited".
 * Accept that no-op only on explicitly managed, writable noquota mounts. */
static bool noquota_mount(const char *volume)
{
    FILE *f = fopen("/proc/self/mountinfo", "re");
    if (!f) return false;
    char *line = NULL;
    size_t cap = 0;
    bool ok = false;
    while (getline(&line, &cap, f) >= 0) {
        char *opts = strrchr(line, ' ');
        char *state = NULL;
        char *target = strtok_r(line, " ", &state);
        for (int i = 0; target && i < 4; i++) target = strtok_r(NULL, " ", &state);
        if (!target || strcmp(target, volume)) continue;
        char *options = strtok_r(NULL, " ", &state);
        if (!opts || !options || strncmp(options, "rw,", 3) != 0) break;
        state = NULL;
        for (char *p = strtok_r(opts + 1, ",\n", &state); p;
             p = strtok_r(NULL, ",\n", &state)) {
            if (strcmp(p, "noquota") == 0) ok = true;
        }
        break;
    }
    free(line);
    fclose(f);
    return ok;
}

int trim_set_quota(const char *path, unsigned int uid, int64_t limit)
{
    size_t digits;
    if (path && uid >= 1000 && uid != 65534 &&
        !strncmp(path, "/vol", 4) && path[4] >= '1' && path[4] <= '9' &&
        (digits = strspn(path + 4, "0123456789")) <= 4 &&
        access("/run/fnos-volume-access", F_OK) == 0) {
        char volume[32], home[64];
        snprintf(volume, sizeof volume, "/vol%.*s", (int)digits, path + 4);
        snprintf(home, sizeof home, "%s/%u", volume, uid);
        if (!strcmp(path, home) && configured_volume(volume) == 1 &&
            noquota_mount(volume)) {
            struct stat st;
            compat_log("quota: path=%s uid=%u limit=%lld", home, uid, (long long)limit);
            if (limit != -1) {
                errno = EOPNOTSUPP;
                return -1;
            }
            if (lstat(home, &st) != 0) return -1;
            if (!S_ISDIR(st.st_mode) || st.st_uid != uid) {
                errno = EACCES;
                return -1;
            }
            return 0;
        }
    }
    typedef int (*quota_fn)(const char *, unsigned int, int64_t);
    quota_fn original = (quota_fn)dlsym(RTLD_NEXT, "trim_set_quota");
    if (original) return original(path, uid, limit);
    /* storage.hdl can load its dependencies with RTLD_LOCAL. */
    void *lib = dlopen("libquota.so.0.2", RTLD_NOLOAD | RTLD_NOW);
    original = lib ? (quota_fn)dlsym(lib, "trim_set_quota") : NULL;
    int rc = original ? original(path, uid, limit) : -1;
    int saved = original ? errno : ENOSYS;
    if (lib) dlclose(lib);
    errno = saved;
    return rc;
}

/*
 * Resolve "/volN/UID" starting from a trusted root file descriptor, refusing
 * symlinks at every component.  Only the final component is protected by the
 * old implementation; an intermediate "/volN" replaced by a symlink could
 * redirect the trash rename (and the subsequent purge) to an arbitrary path.
 * The volume must also be part of the explicit configuration (or, for older
 * installations without volumes.json, an active mount point) and currently
 * mounted, so a lost bind mount cannot silently write into the container
 * layer.
 */
static int open_volume_base(const struct vol_path *vp)
{
    int root = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (root < 0) {
        return -1;
    }
    const char *volname = vp->volume[0] == '/' ? vp->volume + 1 : vp->volume;
    /* This fd is only an anchor for openat(uid). A 0711 volume permits
     * traversal into one's home without listing other users' directories. */
    int vfd = openat(root, volname,
                     O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    int saved = errno;
    close(root);
    if (vfd < 0) {
        errno = saved;
        return -1;
    }

    int configured = configured_volume(vp->volume);
    if (configured < 0) {
        close(vfd);
        errno = ENODEV;
        return -1;
    }
    int mounted = mount_point_present(vp->volume);
    if (mounted < 0) {
        close(vfd);
        errno = ENODEV;
        return -1;
    }
    if (!mounted && getenv("FNOS_VOLUME_ALLOW_UNMOUNTED") == NULL) {
        /* Refuse to write below a directory that is not a mount point: the
         * container's writable layer is not durable storage. */
        close(vfd);
        compat_log("volume: %s is not a mount point; refusing", vp->volume);
        errno = ENODEV;
        return -1;
    }

    char uidbuf[16];
    if (snprintf(uidbuf, sizeof(uidbuf), "%u", (unsigned)vp->uid) >=
        (int)sizeof(uidbuf)) {
        close(vfd);
        errno = EINVAL;
        return -1;
    }
    int bfd = openat(vfd, uidbuf,
                     O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    saved = errno;
    close(vfd);
    errno = saved;
    return bfd;
}

/*
 * Resolve vp->rel relative to the volume base using directory file descriptors
 * and O_NOFOLLOW.  Returns an fd for the final component's parent directory and
 * writes the final component name to ``final``.  This pins the lookup path so
 * an intermediate symlink swap cannot redirect rename/unlink outside the
 * volume.
 */
static int open_relative_parent(const struct vol_path *vp, char *final, size_t cap)
{
    int dirfd = open_volume_base(vp);
    if (dirfd < 0) {
        return -1;
    }
    const char *part = vp->rel;
    for (;;) {
        const char *slash = strchr(part, '/');
        if (slash == NULL) {
            size_t len = strlen(part);
            if (len == 0 || len >= cap) {
                close(dirfd);
                errno = ENAMETOOLONG;
                return -1;
            }
            memcpy(final, part, len);
            final[len] = '\0';
            return dirfd;
        }
        size_t len = (size_t)(slash - part);
        char component[256];
        if (len == 0 || len >= sizeof(component)) {
            close(dirfd);
            errno = ENAMETOOLONG;
            return -1;
        }
        memcpy(component, part, len);
        component[len] = '\0';
        int next = openat(dirfd, component,
                          O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        int saved = errno;
        close(dirfd);
        if (next < 0) {
            errno = saved;
            return -1;
        }
        dirfd = next;
        part = slash + 1;
    }
}

/*
 * Walk the "/"-separated relative path ``rel`` below ``root`` without
 * following symlinks, optionally creating each component (owned by ``uid``)
 * as a 0700 directory.  Returns an fd for the final directory.
 */
static int open_dir_at(int root, const char *rel, bool create, uid_t uid)
{
    int dirfd = dup(root);
    if (dirfd < 0) {
        return -1;
    }
    const char *part = rel;
    while (part != NULL && *part != '\0') {
        const char *slash = strchr(part, '/');
        size_t len = slash ? (size_t)(slash - part) : strlen(part);
        char component[256];
        if (len == 0 || len >= sizeof(component)) {
            close(dirfd);
            errno = ENAMETOOLONG;
            return -1;
        }
        memcpy(component, part, len);
        component[len] = '\0';
        int next = openat(dirfd, component,
                          O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (next < 0 && errno == ENOENT && create) {
            if (mkdirat(dirfd, component, 0700) == 0) {
                next = openat(dirfd, component,
                              O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
                if (next >= 0) {
                    (void)fchown(next, uid, (gid_t)-1);
                }
            } else if (errno == EEXIST) {
                next = openat(dirfd, component,
                              O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
            }
        }
        int saved = errno;
        close(dirfd);
        if (next < 0) {
            errno = saved;
            return -1;
        }
        dirfd = next;
        part = slash ? slash + 1 : NULL;
    }
    return dirfd;
}

/*
 * Open (and if necessary create) "/volN/UID/.@#local/trash" without following
 * symlinks.  Returns the trash directory fd.  The caller owns the fd.
 *
 * The trash directory always exists directly below the user root (it is what
 * fnOS lists as the recycle bin).  ``rel_dir`` is the directory component of
 * the file being trashed below the user root: fnOS keeps the original
 * directory structure inside the trash so that a restore can rebuild the
 * original path, so the entry is moved to
 * "/volN/UID/.@#local/trash/<rel_dir>/<name>".
 */
static int open_trash_dir(const struct vol_path *vp, const char *rel_dir, int *base_out)
{
    int base = open_volume_base(vp);
    if (base < 0) {
        return -1;
    }
    bool created_local = false;
    if (mkdirat(base, ".@#local", 0700) == 0) {
        created_local = true;
    } else if (errno != EEXIST) {
        close(base);
        return -1;
    }
    int local = openat(base, ".@#local",
                       O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (local < 0) {
        close(base);
        return -1;
    }
    if (created_local) {
        (void)fchown(local, vp->uid, (gid_t)-1);
        compat_log("trash: created %s/.@#local", vp->base);
    }
    bool created_trash = false;
    if (mkdirat(local, "trash", 0700) == 0) {
        created_trash = true;
    } else if (errno != EEXIST) {
        close(local);
        close(base);
        return -1;
    }
    int trash = openat(local, "trash",
                       O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    int saved = errno;
    close(local);
    if (trash < 0) {
        close(base);
        errno = saved;
        return -1;
    }
    if (created_trash) {
        (void)fchown(trash, vp->uid, (gid_t)-1);
        compat_log("trash: created %s/.@#local/trash", vp->base);
    }
    if (rel_dir != NULL && *rel_dir != '\0') {
        int dir = open_dir_at(trash, rel_dir, true, vp->uid);
        if (dir < 0) {
            saved = errno;
            close(trash);
            close(base);
            errno = saved;
            return -1;
        }
        close(trash);
        trash = dir;
    }
    *base_out = base;
    return trash;
}

static int json_escape(const char *src, char *dst, size_t cap)
{
    size_t out = 0;
    for (const unsigned char *p = (const unsigned char *)src; *p != '\0'; p++) {
        const char *rep = NULL;
        char tmp[8];
        if (*p == '"' || *p == '\\') {
            tmp[0] = '\\';
            tmp[1] = (char)*p;
            tmp[2] = '\0';
            rep = tmp;
        } else if (*p < 0x20) {
            snprintf(tmp, sizeof(tmp), "\\u%04x", (unsigned)*p);
            rep = tmp;
        }
        size_t add = rep ? strlen(rep) : 1;
        if (out + add >= cap) {
            return -1;
        }
        if (rep) {
            memcpy(dst + out, rep, add);
        } else {
            dst[out] = (char)*p;
        }
        out += add;
    }
    dst[out] = '\0';
    return 0;
}

/* Append a trash index record through the pinned base fd.  Returns 0 only
 * after the record has been written and fsynced; the caller rolls the rename
 * back on failure so a file is never silently lost from the trash index. */
static int trash_append_index(int base, const char *entry, const char *original)
{
    char entry_esc[512];
    char original_esc[PATH_MAX + 64];
    if (json_escape(entry, entry_esc, sizeof(entry_esc)) != 0 ||
        json_escape(original, original_esc, sizeof(original_esc)) != 0) {
        return -1;
    }
    int local = openat(base, ".@#local",
                       O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (local < 0) {
        return -1;
    }
    int fd = openat(local, "trash-index.jsonl",
                    O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0600);
    int saved = errno;
    if (fd < 0) {
        close(local);
        errno = saved;
        return -1;
    }
    char line[PATH_MAX + 768];
    int n = snprintf(line, sizeof(line),
                     "{\"entry\":\"%s\",\"original\":\"%s\",\"time\":%ld}\n",
                     entry_esc, original_esc, (long)time(NULL));
    int rc = -1;
    if (n > 0 && n < (int)sizeof(line)) {
        size_t off = 0;
        rc = 0;
        while (off < (size_t)n) {
            ssize_t written = write(fd, line + off, (size_t)n - off);
            if (written < 0) {
                if (errno == EINTR) {
                    continue;
                }
                rc = -1;
                break;
            }
            off += (size_t)written;
        }
        if (rc == 0 && fsync(fd) != 0) {
            rc = -1;
        }
    }
    saved = errno;
    close(fd);
    if (rc == 0 && fsync(local) != 0) {
        rc = -1;
    }
    close(local);
    errno = saved;
    return rc;
}

/* Directory component of the original path below the user root.  fnOS
 * expects the trash tree to mirror the original hierarchy; a flat entry
 * would be restored only to the user root.  ``rel`` is the validated path
 * below the user root and ``final`` its last component. */
static int relative_parent(const char *rel, const char *final, char *out, size_t cap)
{
    size_t final_len = strlen(final);
    size_t rel_len = strlen(rel);
    size_t dir_len;
    if (rel_len == final_len) {
        /* Entry directly below the user root: no intermediate directory. */
        dir_len = 0;
    } else {
        if (rel_len < final_len + 2 || rel[rel_len - final_len - 1] != '/') {
            errno = EINVAL;
            return -1;
        }
        dir_len = rel_len - final_len - 1;
    }
    if (dir_len >= cap) {
        errno = ENAMETOOLONG;
        return -1;
    }
    memcpy(out, rel, dir_len);
    out[dir_len] = '\0';
    return 0;
}

/* The native recursive delete trashes every child first and then the (now
 * empty) directory itself.  Its mirror directory in the trash already exists
 * at that point, so moving the directory again would produce a confusing
 * duplicate entry ("sub.1").  When the source directory is empty and the
 * mirror exists, drop the source instead: the children that were just moved
 * keep the entry restorable as a whole.  Returns 0 when handled. */
static int merge_empty_dir(int parent, const char *final, int trash)
{
    struct stat st;
    if (fstatat(trash, final, &st, AT_SYMLINK_NOFOLLOW) != 0 || !S_ISDIR(st.st_mode)) {
        return -1;
    }
    int src = openat(parent, final, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (src < 0) {
        return -1;
    }
    DIR *dir = fdopendir(src);
    if (dir == NULL) {
        close(src);
        return -1;
    }
    bool empty = true;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) {
            continue;
        }
        empty = false;
        break;
    }
    closedir(dir);
    if (!empty) {
        return -1;
    }
    return unlinkat(parent, final, AT_REMOVEDIR);
}

static int move_to_trash(const char *path)
{
    struct vol_path vp;
    if (parse_volume_path(path, &vp) != 0) {
        errno = EINVAL;
        return -1;
    }
    char absolute[PATH_MAX];
    if (absolute_path(path, absolute, sizeof(absolute)) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }

    char final[256];
    int parent = open_relative_parent(&vp, final, sizeof(final));
    if (parent < 0) {
        return -1;
    }
    struct stat st;
    if (fstatat(parent, final, &st, AT_SYMLINK_NOFOLLOW) != 0) {
        int saved = errno;
        close(parent);
        errno = saved;
        return -1;
    }

    char rel_dir[PATH_MAX];
    if (relative_parent(vp.rel, final, rel_dir, sizeof(rel_dir)) != 0) {
        int saved = errno;
        close(parent);
        errno = saved;
        return -1;
    }

    int base = -1;
    int trash = open_trash_dir(&vp, rel_dir, &base);
    if (trash < 0) {
        int saved = errno;
        close(parent);
        errno = saved;
        return -1;
    }

    /* Index entry path relative to the trash root, matching the on-disk
     * hierarchy used by the native restore handler. */
    char entry_rel[PATH_MAX];
    int entry_len = rel_dir[0] == '\0'
                        ? snprintf(entry_rel, sizeof(entry_rel), "%s", final)
                        : snprintf(entry_rel, sizeof(entry_rel), "%s/%s", rel_dir, final);
    if (entry_len < 0 || entry_len >= (int)sizeof(entry_rel)) {
        close(trash);
        close(base);
        close(parent);
        errno = ENAMETOOLONG;
        return -1;
    }

    int rc = -1;
    int loop_errno = EEXIST;
    char dest_name[300];
    /*
     * A directory emptied by the native per-child trash pass already has its
     * mirror directory, and its children are in it.  Consume the empty source
     * instead of creating a duplicate top-level entry ("sub.1").  Only the
     * first candidate name is eligible: a suffixed name is a genuine second
     * delete that must be kept separately.
     */
    if (S_ISDIR(st.st_mode) && fstatat(trash, final, &st, AT_SYMLINK_NOFOLLOW) == 0) {
        if (merge_empty_dir(parent, final, trash) == 0) {
            (void)fsync(parent);
            compat_log("trash: merged emptied directory %s", absolute);
            close(trash);
            close(base);
            close(parent);
            return 0;
        }
    }
    for (int i = 0; i < TRASH_SUFFIX_MAX; i++) {
        int n = (i == 0)
                    ? snprintf(dest_name, sizeof(dest_name), "%s", final)
                    : snprintf(dest_name, sizeof(dest_name), "%s.%d", final, i);
        if (n < 0 || n >= (int)sizeof(dest_name)) {
            loop_errno = ENAMETOOLONG;
            break;
        }
        struct stat dst_st;
        if (fstatat(trash, dest_name, &dst_st, AT_SYMLINK_NOFOLLOW) == 0) {
            continue;
        }
        if (errno != ENOENT) {
            loop_errno = errno;
            break;
        }
        char indexed[PATH_MAX];
        int idx_len = (i == 0)
                          ? snprintf(indexed, sizeof(indexed), "%s", entry_rel)
                          : snprintf(indexed, sizeof(indexed), "%s.%d", entry_rel, i);
        if (idx_len < 0 || idx_len >= (int)sizeof(indexed)) {
            loop_errno = ENAMETOOLONG;
            break;
        }
        /*
         * Persist the index record before moving the entry.  A crash after the
         * index write but before rename leaves a stale record whose entry does
         * not exist (harmless); a crash after rename always has the record.
         * If the index cannot be made durable, the source stays untouched.
         */
        if (trash_append_index(base, indexed, absolute) != 0) {
            loop_errno = errno ? errno : EIO;
            break;
        }
        if (renameat2(parent, final, trash, dest_name, RENAME_NOREPLACE) == 0) {
            (void)fsync(parent);
            (void)fsync(trash);
            compat_log("trash: %s -> .@#local/trash/%s", absolute, indexed);
            rc = 0;
            break;
        }
        if (errno == EEXIST) {
            continue;
        }
        /*
         * Do not fall back to plain renameat(): without RENAME_NOREPLACE a
         * concurrent delete of the same name could overwrite an existing
         * trash entry and lose data.  Reporting the failure keeps the source
         * untouched, which is the safe outcome.
         */
        loop_errno = errno;
        break;
    }
    close(trash);
    close(base);
    close(parent);
    if (rc != 0) {
        errno = loop_errno;
    }
    return rc;
}

/* Remove a directory tree without following symlinks.  ``depth`` bounds the
 * recursion so a maliciously deep tree cannot exhaust the process stack. */
static int purge_dir_at(int parent_fd, const char *name, int depth)
{
    if (depth > MAX_PURGE_DEPTH) {
        errno = ELOOP;
        return -1;
    }
    int fd = openat(parent_fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    struct stat dir_st;
    if (fstat(fd, &dir_st) != 0) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    DIR *dir = fdopendir(fd);
    if (dir == NULL) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    int rc = 0;
    for (;;) {
        errno = 0;
        struct dirent *ent = readdir(dir);
        if (ent == NULL) {
            if (errno != 0) {
                rc = -1;
            }
            break;
        }
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) {
            continue;
        }
        struct stat st;
        if (fstatat(fd, ent->d_name, &st, AT_SYMLINK_NOFOLLOW) != 0) {
            if (errno == ENOENT) {
                continue;
            }
            rc = -1;
            break;
        }
        /*
         * Never recurse across a mount point.  Deleting a nested mount would
         * erase data belonging to a different volume/filesystem.
         */
        if (st.st_dev != dir_st.st_dev) {
            errno = EXDEV;
            rc = -1;
            break;
        }
        if (S_ISDIR(st.st_mode)) {
            if (purge_dir_at(fd, ent->d_name, depth + 1) != 0) {
                rc = -1;
                break;
            }
        } else if (unlinkat(fd, ent->d_name, 0) != 0 && errno != ENOENT) {
            rc = -1;
            break;
        }
    }
    closedir(dir);
    if (rc != 0) {
        return -1;
    }
    return unlinkat(parent_fd, name, AT_REMOVEDIR);
}

static void prune_trash_parents(const char *path);

static int purge_path(const char *path, bool is_dir)
{
    (void)is_dir;
    struct vol_path vp;
    if (parse_volume_path(path, &vp) != 0) {
        errno = EINVAL;
        return -1;
    }
    char absolute[PATH_MAX];
    if (absolute_path(path, absolute, sizeof(absolute)) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }

    char final[256];
    int parent = open_relative_parent(&vp, final, sizeof(final));
    if (parent < 0) {
        return -1;
    }
    struct stat st;
    if (fstatat(parent, final, &st, AT_SYMLINK_NOFOLLOW) != 0) {
        int saved = errno;
        close(parent);
        errno = saved;
        return -1;
    }
    /*
     * Use the object type observed through the pinned parent fd rather than
     * trusting the caller-provided flag.  A race that swaps a directory for a
     * symlink then hits unlinkat/openat(O_NOFOLLOW) instead of following it.
     */
    int rc = S_ISDIR(st.st_mode) ? purge_dir_at(parent, final, 0)
                                 : unlinkat(parent, final, 0);
    int saved = errno;
    close(parent);
    if (rc == 0) {
        compat_log("purge: %s %s", S_ISDIR(st.st_mode) ? "dir" : "file", absolute);
        /* A permanent delete from the recycle bin leaves behind the empty
         * mirror hierarchy, which fnOS would list as a bogus entry. */
        prune_trash_parents(absolute);
    }
    errno = saved;
    return rc;
}

static int handle_magic(long dirfd, const char *path, int flags)
{
    bool trash;
    if (dirfd == TRASH_FILE_MAGIC || dirfd == TRASH_DIR_MAGIC) {
        trash = true;
    } else if (dirfd == PURGE_FILE_MAGIC || dirfd == PURGE_DIR_MAGIC) {
        trash = false;
    } else {
        return -2;
    }
    bool is_dir = (flags & AT_REMOVEDIR) != 0;
    return trash ? move_to_trash(path) : purge_path(path, is_dir);
}

/* ------------------------------------------------------------------------- */
/* Interposition                                                             */
/* ------------------------------------------------------------------------- */

static bool mentions_trash(const char *a, const char *b)
{
    return (a != NULL && strstr(a, ".@#local/trash") != NULL) ||
           (b != NULL && strstr(b, ".@#local/trash") != NULL);
}

/*
 * Drop the empty mirror directories that only existed to preserve the
 * original hierarchy inside the trash.  The native restore handler moves the
 * entry back to its original path and then purges the trash entry, leaving
 * ".@#local/trash/<dir>/" behind; fnOS lists such shells as bogus recycle-bin
 * entries, and they also block a later trash of the same directory name.
 *
 * Best effort only: unlinkat(AT_REMOVEDIR) fails on a non-empty directory, so
 * a concurrent trash operation that added an entry keeps its parent.  Paths
 * are resolved exactly like the caller resolved them (relative to the current
 * working directory), which is what the kernel did for the rename/purge.
 */
static void prune_trash_parents(const char *path)
{
    static const char marker[] = "/.@#local/trash/";
    if (path == NULL) {
        return;
    }
    const char *hit = strstr(path, marker);
    if (hit == NULL) {
        return;
    }
    const char *rel = hit + sizeof(marker) - 1;
    const char *slash = strrchr(rel, '/');
    if (slash == NULL || slash == rel) {
        /* Entry directly below the trash root: nothing to prune. */
        return;
    }
    char rel_dir[PATH_MAX];
    size_t dir_len = (size_t)(slash - rel);
    if (dir_len >= sizeof(rel_dir)) {
        return;
    }
    memcpy(rel_dir, rel, dir_len);
    rel_dir[dir_len] = '\0';

    char root[PATH_MAX];
    size_t root_len = (size_t)(hit - path) + sizeof(marker) - 2; /* without '/' */
    if (root_len >= sizeof(root)) {
        return;
    }
    memcpy(root, path, root_len);
    root[root_len] = '\0';

    /*
     * Only prune below the trash root of a validated "/volN/UID" volume.
     * This runs after a successful rename/purge, but a relative path or a
     * crafted path must not make the shim delete empty directories anywhere
     * else on the filesystem.
     */
    struct vol_path vp;
    if (parse_volume_path(path, &vp) != 0) {
        return;
    }
    char expected[PATH_MAX];
    if (snprintf(expected, sizeof(expected), "%s/.@#local/trash", vp.base) >=
        (int)sizeof(expected)) {
        return;
    }
    if (strcmp(root, expected) != 0) {
        return;
    }

    int fds[64];
    const char *comps[64];
    int depth = 0;
    int dirfd = open(root, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dirfd < 0) {
        return;
    }
    char *part = rel_dir;
    while (part != NULL && *part != '\0' && depth < (int)(sizeof(fds) / sizeof(fds[0]))) {
        char *sep = strchr(part, '/');
        if (sep != NULL) {
            *sep = '\0';
        }
        int next = openat(dirfd, part, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (next < 0) {
            /* A missing parent means an earlier prune already removed it. */
            close(dirfd);
            break;
        }
        fds[depth] = dirfd;
        comps[depth] = part;
        depth++;
        dirfd = next;
        part = sep != NULL ? sep + 1 : NULL;
    }
    close(dirfd);
    for (int i = depth - 1; i >= 0; i--) {
        int rc = unlinkat(fds[i], comps[i], AT_REMOVEDIR);
        int saved = errno;
        close(fds[i]);
        if (rc != 0) {
            for (int j = i - 1; j >= 0; j--) {
                close(fds[j]);
            }
            errno = saved;
            return;
        }
        compat_log("trash: pruned empty %s/%s", root, comps[i]);
    }
}

int rename(const char *old_path, const char *new_path)
{
    pthread_once(&init_once, compat_init);
    if (real_rename == NULL) {
        errno = ENOSYS;
        return -1;
    }
    int rc = real_rename(old_path, new_path);
    if (rc == 0 && old_path != NULL && new_path != NULL &&
        strstr(old_path, "/.@#local/trash/") != NULL &&
        strstr(new_path, ".@#local/trash") == NULL) {
        prune_trash_parents(old_path);
    }
    if (mentions_trash(old_path, new_path)) {
        compat_log("rename(%s, %s)", old_path ? old_path : "(null)",
                   new_path ? new_path : "(null)");
    }
    return rc;
}

int renameat(int olddirfd, const char *old_path, int newdirfd, const char *new_path)
{
    pthread_once(&init_once, compat_init);
    if (real_renameat == NULL) {
        errno = ENOSYS;
        return -1;
    }
    int rc = real_renameat(olddirfd, old_path, newdirfd, new_path);
    if (rc == 0 && old_path != NULL && new_path != NULL &&
        (olddirfd == AT_FDCWD || old_path[0] == '/') &&
        strstr(old_path, "/.@#local/trash/") != NULL &&
        strstr(new_path, ".@#local/trash") == NULL) {
        prune_trash_parents(old_path);
    }
    if (mentions_trash(old_path, new_path)) {
        compat_log("renameat(%d, %s, %d, %s)", olddirfd,
                   old_path ? old_path : "(null)", newdirfd,
                   new_path ? new_path : "(null)");
    }
    return rc;
}

int renameat2(int olddirfd, const char *old_path, int newdirfd,
              const char *new_path, unsigned int flags)
{
    pthread_once(&init_once, compat_init);
    if (real_renameat2 == NULL) {
        errno = ENOSYS;
        return -1;
    }
    int rc = real_renameat2(olddirfd, old_path, newdirfd, new_path, flags);
    if (rc == 0 && old_path != NULL && new_path != NULL &&
        (olddirfd == AT_FDCWD || old_path[0] == '/') &&
        strstr(old_path, "/.@#local/trash/") != NULL &&
        strstr(new_path, ".@#local/trash") == NULL) {
        prune_trash_parents(old_path);
    }
    if (mentions_trash(old_path, new_path)) {
        compat_log("renameat2(%d, %s, %d, %s, %u)", olddirfd,
                   old_path ? old_path : "(null)", newdirfd,
                   new_path ? new_path : "(null)", flags);
    }
    return rc;
}

int unlinkat(int dirfd, const char *path, int flags)
{
    pthread_once(&init_once, compat_init);
    if (dirfd < -100) {
        int rc = handle_magic(dirfd, path, flags);
        if (rc != -2) {
            compat_log("unlinkat magic=%d flags=%d path=%s rc=%d errno=%d", dirfd, flags,
                       path, rc, errno);
            return rc;
        }
    }
    if (real_unlinkat == NULL) {
        errno = ENOSYS;
        return -1;
    }
    return real_unlinkat(dirfd, path, flags);
}

/*
 * Number of arguments a syscall actually consumes.  glibc's variadic
 * syscall() has no way to know how many the caller passed, so reading all
 * six unconditionally is undefined behaviour for every call with fewer
 * arguments.  Reading only the documented arity (and forwarding zeros for
 * the rest, which the kernel ignores) keeps the call well-defined for the
 * syscalls fnOS uses.  Unknown numbers keep the historical six-argument
 * behaviour; they are rare in these services and the extra registers are
 * still within the caller's ABI frame.
 */
static int syscall_arity(long number)
{
    switch (number) {
    case SYS_close:
    case SYS_fsync:
    case SYS_fdatasync:
    case SYS_unlink:
    case SYS_rmdir:
    case SYS_dup:
        return 1;
    case SYS_fstat:
    case SYS_lstat:
    case SYS_stat:
    case SYS_fchmod:
    case SYS_rename:
    case SYS_truncate:
    case SYS_ftruncate:
    case SYS_chmod:
    case SYS_mkdir:
        return 2;
    case SYS_read:
    case SYS_write:
    case SYS_open:
    case SYS_lseek:
    case SYS_chown:
    case SYS_lchown:
    case SYS_fchown:
    case SYS_getdents:
    case SYS_getdents64:
    case SYS_unlinkat:
    case SYS_mkdirat:
    case SYS_madvise:
    case SYS_dup2:
    case SYS_dup3:
        return 3;
    case SYS_openat:
    case SYS_newfstatat:
    case SYS_faccessat:
    case SYS_faccessat2:
    case SYS_renameat:
    case SYS_readlinkat:
    case SYS_fchmodat:
    case SYS_getxattr:
    case SYS_lgetxattr:
    case SYS_fgetxattr:
    case SYS_listxattr:
    case SYS_llistxattr:
    case SYS_flistxattr:
    case SYS_removexattr:
    case SYS_lremovexattr:
    case SYS_fremovexattr:
        return 4;
    case SYS_setxattr:
    case SYS_lsetxattr:
    case SYS_fsetxattr:
    case SYS_renameat2:
    case SYS_fchownat:
    case SYS_statx:
    case SYS_linkat:
    case SYS_symlinkat:
        return 5;
    default:
        return MAX_SYSCALL_ARGS;
    }
}

long syscall(long number, ...)
{
    pthread_once(&init_once, compat_init);
    int arity = syscall_arity(number);
    unsigned long args[MAX_SYSCALL_ARGS] = {0, 0, 0, 0, 0, 0};
    va_list ap;
    va_start(ap, number);
    for (int i = 0; i < arity; i++) {
        args[i] = va_arg(ap, unsigned long);
    }
    va_end(ap);
    if (number == SYS_unlinkat && (long)args[0] < -100) {
        int rc = handle_magic((long)args[0], (const char *)args[1], (int)args[2]);
        if (rc != -2) {
            compat_log("syscall unlinkat magic=%ld path=%s rc=%d errno=%d",
                       (long)args[0],
                       (const char *)args[1] ? (const char *)args[1] : "(null)",
                       rc, errno);
            return rc;
        }
    }
    if (real_syscall == NULL) {
        errno = ENOSYS;
        return -1;
    }
    return real_syscall(number, args[0], args[1], args[2], args[3], args[4],
                        args[5]);
}

int setxattr(const char *path, const char *name, const void *value, size_t size, int flags)
{
    pthread_once(&init_once, compat_init);
    if (real_setxattr == NULL) {
        errno = ENOSYS;
        return -1;
    }
    struct setxattr_ctx ctx = {path, flags};
    int rc = set_acl_with_mask(name, value, size, apply_setxattr, &ctx);
    if (rc != -2) {
        return rc;
    }
    return real_setxattr(path, name, value, size, flags);
}

int lsetxattr(const char *path, const char *name, const void *value, size_t size, int flags)
{
    pthread_once(&init_once, compat_init);
    if (real_lsetxattr == NULL) {
        errno = ENOSYS;
        return -1;
    }
    struct lsetxattr_ctx ctx = {path, flags};
    int rc = set_acl_with_mask(name, value, size, apply_lsetxattr, &ctx);
    if (rc != -2) {
        return rc;
    }
    return real_lsetxattr(path, name, value, size, flags);
}

int fsetxattr(int fd, const char *name, const void *value, size_t size, int flags)
{
    pthread_once(&init_once, compat_init);
    if (real_fsetxattr == NULL) {
        errno = ENOSYS;
        return -1;
    }
    struct fsetxattr_ctx ctx = {fd, flags};
    int rc = set_acl_with_mask(name, value, size, apply_fsetxattr, &ctx);
    if (rc != -2) {
        return rc;
    }
    return real_fsetxattr(fd, name, value, size, flags);
}

/* ------------------------------------------------------------------------- */
/* Self tests (build with -DFNOS_SEMANTICS_TEST)                             */
/* ------------------------------------------------------------------------- */

#ifdef FNOS_SEMANTICS_TEST

static int failures;

static void expect(bool cond, const char *what)
{
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", what);
        failures++;
    }
}

static void test_paths(void)
{
    struct vol_path vp;
    expect(parse_volume_path("/vol1/1000/a/b.txt", &vp) == 0, "parse absolute path");
    expect(parse_volume_path("vol12/1000/x", &vp) == 0, "parse relative path");
    expect(parse_volume_path("/vol1/1000", &vp) != 0, "reject user root");
    expect(parse_volume_path("/vol1/1000/", &vp) != 0, "reject trailing slash");
    expect(parse_volume_path("/vol1/1000/..", &vp) != 0, "reject ..");
    expect(parse_volume_path("/vol1/1000/a/../b", &vp) != 0, "reject embedded ..");
    expect(parse_volume_path("/vol1/1000/a..b", &vp) == 0, "allow .. inside a name");
    expect(parse_volume_path("/vol12345/1000/x", &vp) != 0, "reject 5-digit volume");
    expect(parse_volume_path("/vol1/12345678/x", &vp) != 0, "reject 8-digit uid");
    expect(parse_volume_path("/vol1/1000/.@#local/trash/x", &vp) == 0, "allow hidden dirs");
    expect(parse_volume_path("/etc/passwd", &vp) != 0, "reject outside volume");
    expect(parse_volume_path("/vol1/1000/a//b", &vp) != 0, "reject empty component");
}

static void test_relative_parent(void)
{
    char out[64];
    expect(relative_parent("n.txt", "n.txt", out, sizeof(out)) == 0, "root entry accepted");
    expect(out[0] == '\0', "root entry yields empty parent");
    expect(relative_parent("sub/n.txt", "n.txt", out, sizeof(out)) == 0, "nested entry accepted");
    expect(strcmp(out, "sub") == 0, "nested entry parent is sub");
    expect(relative_parent("a/b/c.txt", "c.txt", out, sizeof(out)) == 0, "deep entry accepted");
    expect(strcmp(out, "a/b") == 0, "deep entry parent is a/b");
    expect(relative_parent("ab", "b", out, sizeof(out)) != 0, "non-boundary rejected");
    expect(relative_parent("sub/", "x", out, sizeof(out)) != 0, "trailing slash rejected");
}

static void test_acl(void)
{
    unsigned char fnos[36] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x02, 0x00, 0x07, 0x00, 0xe8, 0x03, 0x00, 0x00,
        0x04, 0x00, 0x05, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x20, 0x00, 0x05, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    unsigned char out[64];
    size_t outlen = 0;
    expect(acl_fix_mask(fnos, sizeof(fnos), out, sizeof(out), &outlen) == 1, "acl changed");
    expect(outlen == 44, "acl output length");
    expect(out[28] == 0x10 && out[29] == 0x00 && out[30] == 0x07 && out[31] == 0x00,
           "acl mask inserted with union 7");
    expect(acl_fix_mask(out, outlen, out, sizeof(out), &outlen) == 0, "acl already masked");
    unsigned char malformed[8] = {0x01, 0, 0, 0, 0, 0, 0, 0};
    expect(acl_fix_mask(malformed, sizeof(malformed), out, sizeof(out), &outlen) != 0,
           "reject malformed");
    unsigned char nomask_needed[36] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x04, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x10, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x20, 0x00, 0x05, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    expect(acl_fix_mask(nomask_needed, sizeof(nomask_needed), out, sizeof(out), &outlen) == 0,
           "no named entries => no change");
}

int main(void)
{
    test_paths();
    test_relative_parent();
    test_acl();
    if (failures != 0) {
        fprintf(stderr, "%d failure(s)\n", failures);
        return 1;
    }
    printf("ok\n");
    return 0;
}

#endif /* FNOS_SEMANTICS_TEST */
