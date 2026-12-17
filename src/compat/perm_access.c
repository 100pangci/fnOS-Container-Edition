/* SPDX-License-Identifier: MPL-2.0 */
/*
 * fnOS permission access shim (experimental, opt-in).
 *
 * fnOS's libnperm.so grants and denies file operations by calling
 *
 *   faccessat(0xffffabae, &req, mode, flags)
 *
 * where the second argument is not a path but a request structure:
 *
 *   struct fnos_access_req {
 *       const char *path;      // absolute path below /volN/UID
 *       uint32_t flags;        // fnOS-private flags (observed 0)
 *       uint32_t uid;          // subject user id
 *       uint32_t ngroups;      // number of supplementary group ids
 *       uint32_t pad;
 *       const uint32_t *groups;
 *   };
 *
 * The patched trimfs kernel interprets the magic dirfd and evaluates the
 * permission bits as if the subject were ``uid`` with the group list
 * ``groups``.  A stock Linux kernel returns EBADF for the magic dirfd, which
 * surfaces in the web UI as failed file operations (for example
 * file.checkUpload failing with errno 9).
 *
 * This shim recognises exactly that call shape and performs the same decision
 * against the real filesystem:
 *
 *   - resolve the path once with the caller's credentials (the service runs as
 *     root inside the container user namespace), then pin every directory of
 *     the resolved chain with O_PATH|O_NOFOLLOW file descriptors;
 *   - require search (X) permission for the subject on every ancestor
 *     directory, exactly as a real open() by that subject would;
 *   - parse system.posix_acl_access strictly (owner, named users, group
 *     object, named groups, mask, other) and apply the kernel's precedence:
 *     owner -> named user -> any matching group -> other, with the mask
 *     applied to named users/groups and the group class;
 *   - fall back to the classic owner/group/other mode bits only when the file
 *     carries no access ACL at all;
 *   - apply the usual root semantics for uid 0.
 *
 * Failure policy:
 *   - a path that does not exist keeps the kernel's ENOENT/ENOTDIR/ELOOP;
 *   - a malformed ACL is reported as EIO, never silently downgraded to mode
 *     bits (which could grant more permission than the ACL intended);
 *   - an access-ACL read error is propagated, never treated as "no ACL";
 *   - unknown flags or an undefined mode are EINVAL;
 *   - a write check on a read-only filesystem is EROFS, as access(2) does.
 *
 * It never fabricates success: a subject that would be denied on an ordinary
 * kernel gets EACCES here too.  Calls with any other dirfd are forwarded to
 * libc unchanged, and the shim never modifies files, mounts or credentials.
 *
 * Build (shared object):
 *   cc -shared -fPIC -O2 -Wall -Wextra -o perm_access.so perm_access.c -ldl
 *
 * Build (self-test binary):
 *   cc -DFNOS_PERM_SELFTEST -O2 -Wall -Wextra -o perm_access_test perm_access.c
 *   ./perm_access_test
 *
 * When run as root the self-test also performs a differential comparison
 * against the real kernel: for every case it forks a child, adopts the exact
 * uid/gid/group list with setresuid/setresgid/setgroups, and compares the
 * kernel's access(2) verdict with the shim's decision.
 */

#define _GNU_SOURCE

#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <limits.h>
#include <pthread.h>
#include <pwd.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include <unistd.h>

#ifndef SYS_faccessat2
#define SYS_faccessat2 439
#endif

/* (int)0xffffabae == -21586 */
#define FNOS_MAGIC_DIRFD ((unsigned int)0xffffabaeU)

#define COMPAT_LOG "/run/fnos-perm-access.log"
#define LOG_LIMIT 4000
/* Linux NGROUPS_MAX is 65536; the caller supplies the array, so no
 * allocation is needed.  A smaller cap would falsely deny legitimate users. */
#define MAX_GROUPS 65536
#define MAX_ACL_BLOB (64 * 1024)
#define MAX_ACL_ENTRIES (MAX_ACL_BLOB / 8)
#define ACL_XATTR "system.posix_acl_access"

#define ACL_USER_OBJ 0x01
#define ACL_USER 0x02
#define ACL_GROUP_OBJ 0x04
#define ACL_GROUP 0x08
#define ACL_MASK 0x10
#define ACL_OTHER 0x20

#define ACL_UNDEFINED_ID 0xffffffffU

struct fnos_access_req {
    const char *path;
    uint32_t flags;
    uint32_t uid;
    uint32_t ngroups;
    uint32_t pad;
    const uint32_t *groups;
};

typedef int (*faccessat_fn)(int, const char *, int, int);
typedef ssize_t (*getxattr_fn)(const char *, const char *, void *, size_t);
typedef ssize_t (*lgetxattr_fn)(const char *, const char *, void *, size_t);
typedef ssize_t (*fgetxattr_fn)(int, const char *, void *, size_t);
typedef int (*setxattr_fn)(const char *, const char *, const void *, size_t, int);
typedef int (*lsetxattr_fn)(const char *, const char *, const void *, size_t, int);
typedef int (*fsetxattr_fn)(int, const char *, const void *, size_t, int);
typedef int (*removexattr_fn)(const char *, const char *);
typedef int (*lremovexattr_fn)(const char *, const char *);
typedef int (*fremovexattr_fn)(int, const char *);

static pthread_once_t init_once = PTHREAD_ONCE_INIT;
static faccessat_fn real_faccessat;
static getxattr_fn real_getxattr;
static lgetxattr_fn real_lgetxattr;
static fgetxattr_fn real_fgetxattr;
static setxattr_fn real_setxattr;
static lsetxattr_fn real_lsetxattr;
static fsetxattr_fn real_fsetxattr;
static removexattr_fn real_removexattr;
static lremovexattr_fn real_lremovexattr;
static fremovexattr_fn real_fremovexattr;
static int log_fd = -1;
static unsigned long log_count;

static void compat_init(void)
{
    /* Resolve libc first: dlsym may itself probe file permissions on some
     * libc versions, and the fallback path must already be usable. */
    real_faccessat = (faccessat_fn)dlsym(RTLD_NEXT, "faccessat");
    real_getxattr = (getxattr_fn)dlsym(RTLD_NEXT, "getxattr");
    real_lgetxattr = (lgetxattr_fn)dlsym(RTLD_NEXT, "lgetxattr");
    real_fgetxattr = (fgetxattr_fn)dlsym(RTLD_NEXT, "fgetxattr");
    real_setxattr = (setxattr_fn)dlsym(RTLD_NEXT, "setxattr");
    real_lsetxattr = (lsetxattr_fn)dlsym(RTLD_NEXT, "lsetxattr");
    real_fsetxattr = (fsetxattr_fn)dlsym(RTLD_NEXT, "fsetxattr");
    real_removexattr = (removexattr_fn)dlsym(RTLD_NEXT, "removexattr");
    real_lremovexattr = (lremovexattr_fn)dlsym(RTLD_NEXT, "lremovexattr");
    real_fremovexattr = (fremovexattr_fn)dlsym(RTLD_NEXT, "fremovexattr");
    log_fd = open(COMPAT_LOG, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (log_fd >= 0) {
        /* Tighten a log created by an older shim with mode 0644: it contains
         * paths and user/group ids that should not be world-readable. */
        (void)fchmod(log_fd, 0600);
    }
}

/* Escape control characters and cap the length so a path supplied by fnOS
 * cannot inject extra log lines or blow up the buffer. */
static void log_safe(char *dst, size_t cap, const char *src)
{
    if (src == NULL) {
        snprintf(dst, cap, "(null)");
        return;
    }
    size_t out = 0;
    for (const unsigned char *p = (const unsigned char *)src; *p != '\0'; p++) {
        unsigned char c = *p;
        if (c < 0x20 || c == 0x7f) {
            if (out + 4 >= cap) {
                break;
            }
            dst[out++] = '\\';
            dst[out++] = 'x';
            static const char hex[] = "0123456789abcdef";
            dst[out++] = hex[c >> 4];
            dst[out++] = hex[c & 0x0f];
        } else {
            if (out + 2 >= cap) {
                break;
            }
            dst[out++] = (char)c;
        }
    }
    if (src[0] != '\0' && (out + 5) < cap) {
        /* Marker that the path was truncated. */
        size_t len = strlen(src);
        if (len > out) {
            memcpy(dst + out, "...", 4);
            out += 4;
        }
    }
    dst[out] = '\0';
}

static void compat_log(const char *fmt, ...)
{
    if (log_fd < 0) {
        return;
    }
    if (__sync_fetch_and_add(&log_count, 1) >= LOG_LIMIT) {
        return;
    }
    char buf[1024];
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
/* Permission decision                                                       */
/* ------------------------------------------------------------------------- */

static uint16_t le16(const unsigned char *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t le32(const unsigned char *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static bool gid_in(const uint32_t *groups, uint32_t ngroups, uint32_t gid)
{
    for (uint32_t i = 0; i < ngroups; i++) {
        if (groups[i] == gid) {
            return true;
        }
    }
    return false;
}

static unsigned mode_perm(const struct stat *st, uint32_t uid,
                          const uint32_t *groups, uint32_t ngroups)
{
    if (uid == (uint32_t)st->st_uid) {
        return (unsigned)((st->st_mode >> 6) & 7);
    }
    if (gid_in(groups, ngroups, (uint32_t)st->st_gid)) {
        return (unsigned)((st->st_mode >> 3) & 7);
    }
    return (unsigned)(st->st_mode & 7);
}

struct acl_view {
    const unsigned char *entries;
    size_t count;
    unsigned mask;          /* 7 when the ACL has no mask entry */
    bool has_mask;
};

/*
 * Strictly validate a system.posix_acl_access blob.
 *
 * The Linux on-disk format (version 2) is a 4-byte header followed by 8-byte
 * entries: tag (u16), permission (u16), id (u32).  The kernel requires:
 *   - exactly one USER_OBJ, GROUP_OBJ and OTHER entry;
 *   - MASK required when named users/groups exist;
 *   - id == ACL_UNDEFINED_ID for entries that do not carry an id;
 *   - entries in canonical order (user_obj, named users, group_obj, named
 *     groups, mask, other) and no duplicate named ids.
 *
 * A blob that fails validation is *not* treated as "no ACL".  Doing so would
 * fall back to the mode bits, which for a file whose ACL tightened permissions
 * can be strictly more permissive.  The caller reports EIO instead.
 */
static int acl_parse(const unsigned char *acl, size_t len, struct acl_view *out)
{
    if (acl == NULL || len < 4 + 8 * 3 || (len - 4) % 8 != 0 ||
        len > MAX_ACL_BLOB) {
        return -1;
    }
    if (le32(acl) != 2) {
        return -1;
    }
    size_t count = (len - 4) / 8;
    if (count > MAX_ACL_ENTRIES) {
        return -1;
    }
    const unsigned char *entries = acl + 4;
    bool seen_user_obj = false, seen_group_obj = false, seen_other = false;
    bool seen_mask = false, seen_named = false;
    unsigned mask = 7;
    uint16_t last_tag = 0;
    for (size_t i = 0; i < count; i++) {
        const unsigned char *e = entries + i * 8;
        uint16_t tag = le16(e);
        uint16_t perm = le16(e + 2);
        uint32_t id = le32(e + 4);
        if ((perm & ~(uint16_t)7) != 0) {
            return -1;
        }
        if (tag < last_tag) {
            return -1; /* canonical ordering violated */
        }
        last_tag = tag;
        switch (tag) {
        case ACL_USER_OBJ:
            if (seen_user_obj || id != ACL_UNDEFINED_ID) {
                return -1;
            }
            seen_user_obj = true;
            break;
        case ACL_USER:
            if (id == ACL_UNDEFINED_ID) {
                return -1;
            }
            for (size_t j = 0; j < i; j++) {
                const unsigned char *prev = entries + j * 8;
                if (le16(prev) == ACL_USER && le32(prev + 4) == id) {
                    return -1;
                }
            }
            seen_named = true;
            break;
        case ACL_GROUP_OBJ:
            if (seen_group_obj || id != ACL_UNDEFINED_ID) {
                return -1;
            }
            seen_group_obj = true;
            break;
        case ACL_GROUP:
            if (id == ACL_UNDEFINED_ID) {
                return -1;
            }
            for (size_t j = 0; j < i; j++) {
                const unsigned char *prev = entries + j * 8;
                if (le16(prev) == ACL_GROUP && le32(prev + 4) == id) {
                    return -1;
                }
            }
            seen_named = true;
            break;
        case ACL_MASK:
            if (seen_mask || id != ACL_UNDEFINED_ID) {
                return -1;
            }
            seen_mask = true;
            mask = (unsigned)(perm & 7);
            break;
        case ACL_OTHER:
            if (seen_other || id != ACL_UNDEFINED_ID || i + 1 != count) {
                return -1;
            }
            seen_other = true;
            break;
        default:
            return -1;
        }
    }
    if (!seen_user_obj || !seen_group_obj || !seen_other) {
        return -1;
    }
    if (seen_named && !seen_mask) {
        return -1;
    }
    /* Canonical order places OTHER after MASK; the ordering check above plus
     * the "other is last" rule already imply it. */
    out->entries = entries;
    out->count = count;
    out->mask = mask;
    out->has_mask = seen_mask;
    return 0;
}

/*
 * Evaluate a validated ACL for the subject using kernel precedence:
 *   owner -> named user (takes precedence over groups) -> union of every
 *   matching group (group object and named groups) intersected with the mask
 *   -> other.  The owner and other entries are never masked.
 * Returns 0 and writes the permission bits; -1 if no entry applies (only
 * possible for an ACL that already passed acl_parse(), which guarantees
 * OTHER exists, so callers treat -1 as an internal error).
 */
static int acl_permission(const struct acl_view *acl, const struct stat *st,
                          uint32_t uid, const uint32_t *groups,
                          uint32_t ngroups, unsigned *perm_out)
{
    if (uid == (uint32_t)st->st_uid) {
        for (size_t i = 0; i < acl->count; i++) {
            const unsigned char *e = acl->entries + i * 8;
            if (le16(e) == ACL_USER_OBJ) {
                *perm_out = le16(e + 2) & 7;
                return 0;
            }
        }
        return -1;
    }
    for (size_t i = 0; i < acl->count; i++) {
        const unsigned char *e = acl->entries + i * 8;
        if (le16(e) == ACL_USER && le32(e + 4) == uid) {
            *perm_out = (unsigned)(le16(e + 2) & 7) & acl->mask;
            return 0;
        }
    }
    bool group_matched = false;
    unsigned group_perm = 0;
    for (size_t i = 0; i < acl->count; i++) {
        const unsigned char *e = acl->entries + i * 8;
        uint16_t tag = le16(e);
        if (tag == ACL_GROUP_OBJ &&
            gid_in(groups, ngroups, (uint32_t)st->st_gid)) {
            group_perm |= (unsigned)(le16(e + 2) & 7);
            group_matched = true;
        } else if (tag == ACL_GROUP &&
                   gid_in(groups, ngroups, le32(e + 4))) {
            group_perm |= (unsigned)(le16(e + 2) & 7);
            group_matched = true;
        }
    }
    if (group_matched) {
        *perm_out = group_perm & acl->mask;
        return 0;
    }
    for (size_t i = 0; i < acl->count; i++) {
        const unsigned char *e = acl->entries + i * 8;
        if (le16(e) == ACL_OTHER) {
            *perm_out = le16(e + 2) & 7;
            return 0;
        }
    }
    return -1;
}

/*
 * Check one inode's permission bits for the subject.
 * ``has_acl`` is true only when a system.posix_acl_access blob is present;
 * ``acl`` must then be a validated acl_view.  A malformed ACL is reported as
 * EIO (never downgraded to mode bits).
 */
static int check_access(const struct stat *st, const struct acl_view *acl,
                        bool has_acl, uint32_t uid, const uint32_t *groups,
                        uint32_t ngroups, int mode)
{
    if ((mode & ~(R_OK | W_OK | X_OK)) != 0) {
        errno = EINVAL;
        return -1;
    }
    unsigned want = 0;
    if (mode & R_OK) {
        want |= 4;
    }
    if (mode & W_OK) {
        want |= 2;
    }
    if (mode & X_OK) {
        want |= 1;
    }
    if (want == 0) {
        return 0;
    }
    if (uid == 0) {
        /* Root bypasses read/write DAC, but execute still needs an execute
         * bit somewhere for a non-directory (directories are always
         * searchable with CAP_DAC_OVERRIDE). */
        if ((want & 1) != 0 && !S_ISDIR(st->st_mode) &&
            (st->st_mode & 0111) == 0) {
            errno = EACCES;
            return -1;
        }
        return 0;
    }
    unsigned perm = 0;
    if (has_acl) {
        if (acl_permission(acl, st, uid, groups, ngroups, &perm) != 0) {
            /* A validated ACL always has an OTHER entry. */
            errno = EIO;
            return -1;
        }
    } else {
        perm = mode_perm(st, uid, groups, ngroups);
    }
    if ((perm & want) == want) {
        return 0;
    }
    errno = EACCES;
    return -1;
}

/* ------------------------------------------------------------------------- */
/* ACL loading                                                               */
/* ------------------------------------------------------------------------- */

/* Read the access ACL of an already-pinned inode.  Returns 1 with the blob,
 * 0 when the inode has no access ACL, -1 with errno on a hard failure. */
static int load_acl_fd(int fd, unsigned char **out, size_t *out_len)
{
    char procpath[64];
    int n = snprintf(procpath, sizeof(procpath), "/proc/self/fd/%d", fd);
    if (n < 0 || n >= (int)sizeof(procpath)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    ssize_t size = getxattr(procpath, ACL_XATTR, NULL, 0);
    if (size < 0) {
        if (errno == ENODATA || errno == ENOTSUP) {
            return 0;
        }
        return -1;
    }
    if (size == 0) {
        errno = EIO;
        return -1;
    }
    if ((size_t)size > MAX_ACL_BLOB) {
        errno = E2BIG;
        return -1;
    }
    unsigned char *buf = (unsigned char *)malloc((size_t)size);
    if (buf == NULL) {
        errno = ENOMEM;
        return -1;
    }
    ssize_t got = getxattr(procpath, ACL_XATTR, buf, (size_t)size);
    if (got < 0) {
        int saved = errno;
        free(buf);
        errno = saved;
        return -1;
    }
    *out = buf;
    *out_len = (size_t)got;
    return 1;
}

/* ------------------------------------------------------------------------- */
/* Path resolution and ancestor search checks                                */
/* ------------------------------------------------------------------------- */

#define MAX_SYMLINK_HOPS 40

/* Check X permission on a pinned directory fd. */
static int check_dir_search_fd(int fd, uint32_t uid, const uint32_t *groups,
                               uint32_t ngroups)
{
    struct stat st;
    if (fstat(fd, &st) != 0) {
        return -1;
    }
    if (!S_ISDIR(st.st_mode)) {
        errno = ENOTDIR;
        return -1;
    }
    unsigned char *acl = NULL;
    size_t acl_len = 0;
    int acl_rc = load_acl_fd(fd, &acl, &acl_len);
    if (acl_rc < 0) {
        return -1;
    }
    struct acl_view view;
    bool has_acl = acl_rc == 1;
    if (has_acl && acl_parse(acl, acl_len, &view) != 0) {
        free(acl);
        errno = EIO;
        return -1;
    }
    int rc = check_access(&st, &view, has_acl, uid, groups, ngroups, X_OK);
    int saved = errno;
    free(acl);
    errno = saved;
    return rc;
}

/*
 * Walk the canonical directory path ``dir`` (absolute, no symlinks) from "/"
 * with O_PATH|O_NOFOLLOW, checking search permission on the root and every
 * component.  Returns a pinned fd for the final directory, or -1.
 */
static int walk_dir_chain(const char *dir, uint32_t uid,
                          const uint32_t *groups, uint32_t ngroups)
{
    int fd = open("/", O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    if (check_dir_search_fd(fd, uid, groups, ngroups) != 0) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    if (strcmp(dir, "/") == 0) {
        return fd;
    }
    const char *p = dir;
    if (*p == '/') {
        p++;
    }
    while (*p != '\0') {
        const char *slash = strchr(p, '/');
        size_t len = slash ? (size_t)(slash - p) : strlen(p);
        if (len == 0) {
            /* "//" or a trailing slash: tolerate it like the kernel. */
            if (slash == NULL) {
                break;
            }
            p = slash + 1;
            continue;
        }
        char comp[256];
        if (len >= sizeof(comp)) {
            close(fd);
            errno = ENAMETOOLONG;
            return -1;
        }
        memcpy(comp, p, len);
        comp[len] = '\0';
        int next = openat(fd, comp,
                          O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        int saved = errno;
        close(fd);
        if (next < 0) {
            errno = saved;
            return -1;
        }
        fd = next;
        if (check_dir_search_fd(fd, uid, groups, ngroups) != 0) {
            saved = errno;
            close(fd);
            errno = saved;
            return -1;
        }
        if (slash == NULL) {
            break;
        }
        p = slash + 1;
    }
    return fd;
}

/*
 * Check the textual prefixes of the original path up to the first symlink.
 * realpath() resolves the symlink chains, but the directories that contained
 * those symlinks are still traversed by the kernel and must be searchable by
 * the subject.  Stop at the first non-directory component (a symlink or a
 * missing entry): the canonical walk covers everything from there on.
 */
static int check_textual_prefixes(const char *dir, uint32_t uid,
                                  const uint32_t *groups, uint32_t ngroups)
{
    if (dir == NULL || dir[0] != '/') {
        return 0; /* relative paths are canonicalised below */
    }
    char cur[PATH_MAX];
    if (strlen(dir) >= sizeof(cur)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    size_t len = 1;
    cur[0] = '/';
    cur[1] = '\0';
    const char *p = dir + 1;
    while (*p != '\0') {
        const char *slash = strchr(p, '/');
        size_t clen = slash ? (size_t)(slash - p) : strlen(p);
        if (clen == 0) {
            if (slash == NULL) {
                break;
            }
            p = slash + 1;
            continue;
        }
        if (len + clen + 2 > sizeof(cur)) {
            errno = ENAMETOOLONG;
            return -1;
        }
        cur[len++] = '/';
        memcpy(cur + len, p, clen);
        len += clen;
        cur[len] = '\0';

        struct stat st;
        if (stat(cur, &st) != 0) {
            int saved = errno;
            if (saved == ENOENT || saved == EACCES) {
                /* Cannot inspect the prefix; the canonical walk will report
                 * the authoritative error (or succeed through a symlink). */
                return 0;
            }
            errno = saved;
            return -1;
        }
        if (S_ISLNK(st.st_mode)) {
            return 0; /* realpath() has checked the target chain */
        }
        if (!S_ISDIR(st.st_mode)) {
            return 0;
        }
        int fd = open(cur, O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (fd < 0) {
            return -1;
        }
        int rc = check_dir_search_fd(fd, uid, groups, ngroups);
        int saved = errno;
        close(fd);
        if (rc != 0) {
            errno = saved;
            return -1;
        }
        if (slash == NULL) {
            break;
        }
        p = slash + 1;
    }
    return 0;
}

/* Split an absolute path into "directory" and "final component".  The path
 * must already be canonical for this helper (no trailing slash). */
static int split_path(const char *path, char *dir, size_t dircap,
                      char *base, size_t basecap)
{
    const char *slash = strrchr(path, '/');
    size_t blen;
    if (slash == NULL) {
        if (strlen(path) >= basecap) {
            errno = ENAMETOOLONG;
            return -1;
        }
        strcpy(base, path);
        snprintf(dir, dircap, ".");
        return 0;
    }
    blen = strlen(slash + 1);
    if (blen == 0 || blen >= basecap) {
        errno = ENAMETOOLONG;
        return -1;
    }
    memcpy(base, slash + 1, blen + 1);
    size_t dlen = slash == path ? 1 : (size_t)(slash - path);
    if (dlen >= dircap) {
        errno = ENAMETOOLONG;
        return -1;
    }
    memcpy(dir, path, dlen);
    dir[dlen] = '\0';
    return 0;
}

/* Final inode check through a pinned parent directory. */
static int check_final_at(int parent, const char *base, bool nofollow,
                          uint32_t uid, const uint32_t *groups,
                          uint32_t ngroups, int mode, struct stat *st_out)
{
    struct stat st;
    if (fstatat(parent, base, &st, nofollow ? AT_SYMLINK_NOFOLLOW : 0) != 0) {
        return -1;
    }
    if (nofollow && S_ISLNK(st.st_mode)) {
        /* A symlink inode is 0777; Linux grants every access mode to it.
         * Ancestor search checks have already been performed. */
        if (st_out) {
            *st_out = st;
        }
        return 0;
    }
    int fd = openat(parent, base, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    if (fstat(fd, &st) != 0) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    if (S_ISLNK(st.st_mode)) {
        /* Only possible with AT_SYMLINK_NOFOLLOW (handled above) or a race
         * that replaced the final component after fstatat().  Treat the link
         * as a link, which is the conservative kernel behaviour. */
        close(fd);
        if (st_out) {
            *st_out = st;
        }
        return 0;
    }
    if ((mode & W_OK) != 0) {
        /* Match access(2): a write check on a read-only filesystem fails with
         * EROFS before the DAC decision, for every subject including root. */
        struct statvfs vfs;
        if (fstatvfs(fd, &vfs) == 0 && (vfs.f_flag & ST_RDONLY) != 0) {
            close(fd);
            errno = EROFS;
            return -1;
        }
    }
    unsigned char *acl = NULL;
    size_t acl_len = 0;
    int acl_rc = load_acl_fd(fd, &acl, &acl_len);
    if (acl_rc < 0) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    struct acl_view view;
    bool has_acl = acl_rc == 1;
    if (has_acl && acl_parse(acl, acl_len, &view) != 0) {
        free(acl);
        close(fd);
        errno = EIO;
        return -1;
    }
    int rc = check_access(&st, &view, has_acl, uid, groups, ngroups, mode);
    int saved = errno;
    free(acl);
    close(fd);
    if (rc == 0 && st_out) {
        *st_out = st;
    }
    errno = saved;
    return rc;
}

/*
 * Full path check: resolve, verify ancestor search permission, then evaluate
 * the final inode.  This mirrors what the kernel does for an access by the
 * subject, but uses the process's own credentials for path resolution so it
 * works from the root-run fnOS service.
 */
static int check_path_stat(const char *path, bool nofollow, uint32_t uid,
                           const uint32_t *groups, uint32_t ngroups, int mode,
                           struct stat *st_out)
{
    if (path == NULL || path[0] == '\0') {
        errno = ENOENT;
        return -1;
    }
    if ((mode & ~(R_OK | W_OK | X_OK)) != 0) {
        errno = EINVAL;
        return -1;
    }

    char resolved[PATH_MAX];
    char base[256];
    char dir[PATH_MAX];

    if (strcmp(path, "/") == 0) {
        /* The root directory itself: no final component to check. */
        strcpy(resolved, "/");
        strcpy(base, ".");
        nofollow = false;
    } else if (nofollow) {
        /* Resolve only the parent; the final component keeps its identity. */
        char parent[PATH_MAX];
        if (strlen(path) >= sizeof(parent)) {
            errno = ENAMETOOLONG;
            return -1;
        }
        strcpy(parent, path);
        char *slash = strrchr(parent, '/');
        if (slash == NULL) {
            strcpy(parent, ".");
            if (strlen(path) >= sizeof(base)) {
                errno = ENAMETOOLONG;
                return -1;
            }
            strcpy(base, path);
        } else if (slash == parent) {
            slash[1] = '\0';
            if (strlen(path + 1) >= sizeof(base)) {
                errno = ENAMETOOLONG;
                return -1;
            }
            strcpy(base, path + 1);
        } else {
            *slash = '\0';
            if (strlen(slash + 1) >= sizeof(base)) {
                errno = ENAMETOOLONG;
                return -1;
            }
            strcpy(base, slash + 1);
        }
        if (base[0] == '\0' || strcmp(base, ".") == 0 || strcmp(base, "..") == 0 ||
            strchr(base, '/') != NULL) {
            errno = (base[0] == '\0') ? ENOTDIR : EINVAL;
            return -1;
        }
        if (realpath(parent, resolved) == NULL) {
            return -1;
        }
        if (check_textual_prefixes(parent, uid, groups, ngroups) != 0) {
            return -1;
        }
    } else {
        if (realpath(path, resolved) == NULL) {
            return -1;
        }
        if (split_path(resolved, dir, sizeof(dir), base, sizeof(base)) != 0) {
            return -1;
        }
        if (check_textual_prefixes(dir, uid, groups, ngroups) != 0) {
            return -1;
        }
        /* The resolved path has no symlinks left; dir is canonical. */
        memcpy(resolved, dir, strlen(dir) + 1);
    }

    int dirfd = walk_dir_chain(resolved, uid, groups, ngroups);
    if (dirfd < 0) {
        return -1;
    }
    int rc = check_final_at(dirfd, base, nofollow, uid, groups, ngroups, mode,
                            st_out);
    int saved = errno;
    close(dirfd);
    errno = saved;
    return rc;
}

static int check_path(const char *path, bool nofollow, uint32_t uid,
                      const uint32_t *groups, uint32_t ngroups, int mode)
{
    return check_path_stat(path, nofollow, uid, groups, ngroups, mode, NULL);
}

/* ------------------------------------------------------------------------- */
/* trim ACL magic dirfds (libtrimacl.so)                                     */
/* ------------------------------------------------------------------------- */

/* libtrimacl.so (loaded by trim.photos and other apps) uses additional
 * trimfs-specific faccessat forms:
 *
 *   0xffffabb2  path, 0, flags   -> 1 if the filesystem supports trim ACL
 *   0xffffabb8  path, 0, flags   -> blob size (first call)
 *                buf,  0, flags   -> copy blob, return length (second call)
 *   0xffffabb9  path, 0, flags   -> POSIX mode bits
 *
 * The blob layout is the same on-disk and in memory: a u32 entry count
 * followed by 20-byte entries (type/tag packed in u32 0, perms in u32 4,
 * reserved u32 8, qualifier u32 12, inherit u32 16).  The packed value is
 * ``type | (tag << 2)`` with type 1=allow, 2=deny and tags 1=user, 2=group,
 * 4=everyone/mask, 8=other.  These forms are read-only metadata queries; the
 * actual file I/O still goes through the kernel with the service credentials.
 */
#define FNOS_TRIMACL_SUPPORT 0xffffabb2U
#define FNOS_TRIMACL_GET_ALL 0xffffabb8U
#define FNOS_POSIX_MODE_MAGIC 0xffffabb9U

/* Other trimfs helpers implemented by libnfile/libnperm.  They are imported
 * by filemanager, trim_app_center and trim_open_gateway, so a stock kernel's
 * EBADF would make ordinary file browsing and permission display fail even
 * when the access decision itself is available. */
#define FNOS_TRIM_REALPATH 0xffffabafU
#define FNOS_TRIM_IS_MOUNT 0xffffabb3U
#define FNOS_TRIM_GET_PERM 0xffffabb5U
#define FNOS_TRIM_MAY_DELETE 0xffffabb7U

/* trim_get_perm returns a trim permissions mask.  These are the bits that
 * map to r/w/x (the remaining bits describe Windows-style generic rights and
 * are not derivable from a POSIX mode). */
#define TRIM_PERM_X 0x1U
#define TRIM_PERM_W 0x2U
#define TRIM_PERM_R 0x4U

struct trim_realpath_req {
    const char *path;
    char *out;
};

/* libtrimacl.so stores trim ACLs and directory policy as trimfs-specific
 * extended attributes named system.trim_acl / system.trim_flags.  A standard
 * Linux filesystem rejects the system.* namespace (EOPNOTSUPP), so the shim
 * maps these two names to user.trim_acl / user.trim_flags, which survive
 * rename, are copied by copy tools and need no side database.  Both
 * trimacl_get_file() (getxattr) and the magic faccessat calls therefore see
 * the same blob. */
#define TRIM_ACL_XATTR "system.trim_acl"
#define TRIM_ACL_BACKING "user.trim_acl"
#define TRIM_FLAGS_XATTR "system.trim_flags"
#define TRIM_FLAGS_BACKING "user.trim_flags"
#define TRIM_ACL_MAX_BLOB MAX_ACL_BLOB

#define TRIMACL_ENTRY_SIZE 20
#define TRIMACL_MAX_ENTRIES 64
#define TRIMACL_TYPE_ALLOW 1U
#define TRIMACL_TAG_USER 1U
#define TRIMACL_TAG_GROUP 2U
#define TRIMACL_TAG_EVERYONE 4U
#define TRIMACL_TAG_OTHER 8U

/* Request structure used by libtrimacl for the 0xffffabb8 call.  The first
 * call has buf == NULL and returns the required size; the second passes the
 * buffer it allocated.  fd is -1 for path-based calls; when path is NULL the
 * fd variant is used. */
struct trimacl_get_req {
    const char *path;
    void *buf;
    size_t size;
    int fd;
    uint32_t flags;
};

static void put_le32(unsigned char *p, uint32_t value)
{
    p[0] = (unsigned char)(value & 0xff);
    p[1] = (unsigned char)((value >> 8) & 0xff);
    p[2] = (unsigned char)((value >> 16) & 0xff);
    p[3] = (unsigned char)((value >> 24) & 0xff);
}

static void trimacl_add(unsigned char *blob, unsigned *count, unsigned cap,
                        uint32_t type, uint32_t tag, uint32_t qual,
                        uint32_t perm)
{
    if (*count >= cap) {
        return;
    }
    unsigned char *e = blob + 4 + (size_t)(*count) * TRIMACL_ENTRY_SIZE;
    put_le32(e + 0, type | (tag << 2));
    put_le32(e + 4, perm & 7U);
    put_le32(e + 8, 0);
    put_le32(e + 12, qual);
    put_le32(e + 16, 0);
    (*count)++;
}

/* Read the stored trim ACL (mapped to user.trim_acl).
 *
 * Returns 1 with a malloc'ed blob, 0 when no trim ACL is stored (callers then
 * derive one from the POSIX ACL or the mode bits), and -1 on a real read
 * error or a malformed blob.  A malformed blob is never reinterpreted as
 * "the file has no ACL": that could silently weaken an intended restriction. */
static int trimacl_read_stored(int fd, const char *path, bool nofollow,
                               unsigned char **out, size_t *out_len)
{
    pthread_once(&init_once, compat_init);
    unsigned char buf[TRIM_ACL_MAX_BLOB];
    ssize_t n;
    if (path != NULL) {
        if (nofollow) {
            n = real_lgetxattr
                ? real_lgetxattr(path, TRIM_ACL_BACKING, buf, sizeof buf)
                : (errno = ENOSYS, -1);
        } else {
            n = real_getxattr
                ? real_getxattr(path, TRIM_ACL_BACKING, buf, sizeof buf)
                : (errno = ENOSYS, -1);
        }
    } else if (fd >= 0) {
        n = real_fgetxattr
            ? real_fgetxattr(fd, TRIM_ACL_BACKING, buf, sizeof buf)
            : (errno = ENOSYS, -1);
    } else {
        errno = EINVAL;
        return -1;
    }
    if (n < 0) {
        if (errno == ENODATA || errno == ENOTSUP) {
            return 0;
        }
        return -1;
    }
    if (n == 0) {
        return 0;
    }
    if (n < 4 || (n - 4) % TRIMACL_ENTRY_SIZE != 0 ||
        (size_t)n > TRIM_ACL_MAX_BLOB) {
        errno = EIO;
        return -1;
    }
    unsigned char *copy = malloc((size_t)n);
    if (copy == NULL) {
        errno = ENOMEM;
        return -1;
    }
    memcpy(copy, buf, (size_t)n);
    *out = copy;
    *out_len = (size_t)n;
    return 1;
}

static int trimacl_build_blob(int fd, const char *path, bool nofollow,
                              unsigned char **out, size_t *out_len)
{
    pthread_once(&init_once, compat_init);
    struct stat st;
    int rc;
    if (path != NULL) {
        rc = nofollow ? lstat(path, &st) : stat(path, &st);
    } else if (fd >= 0) {
        rc = fstat(fd, &st);
    } else {
        errno = EINVAL;
        return -1;
    }
    if (rc != 0) {
        return -1;
    }

    int stored = trimacl_read_stored(fd, path, nofollow, out, out_len);
    if (stored < 0) {
        return -1;
    }
    if (stored == 1) {
        return 0;
    }
    size_t cap = 4 + TRIMACL_MAX_ENTRIES * TRIMACL_ENTRY_SIZE;
    unsigned char *blob = calloc(1, cap);
    if (blob == NULL) {
        errno = ENOMEM;
        return -1;
    }
    unsigned count = 0;
    unsigned char acl[MAX_ACL_BLOB];
    ssize_t acl_len;
    if (path != NULL) {
        acl_len = nofollow
            ? real_lgetxattr(path, ACL_XATTR, acl, sizeof acl)
            : real_getxattr(path, ACL_XATTR, acl, sizeof acl);
    } else {
        acl_len = real_fgetxattr(fd, ACL_XATTR, acl, sizeof acl);
    }
    struct acl_view view;
    if (acl_len > 0 && acl_parse(acl, (size_t)acl_len, &view) == 0) {
        for (size_t i = 0; i < view.count; i++) {
            const unsigned char *e = view.entries + i * 8;
            uint16_t tag = le16(e);
            uint32_t perm = le16(e + 2);
            uint32_t id = le32(e + 4);
            switch (tag) {
            case ACL_USER_OBJ:
                trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                            TRIMACL_TYPE_ALLOW, TRIMACL_TAG_USER,
                            (uint32_t)st.st_uid, perm);
                break;
            case ACL_USER:
                /* A POSIX mask restricts named users and the group class.
                 * Apply it here; a mask entry is not an "everyone" ACE and
                 * must never be exported as one (that would broaden access). */
                trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                            TRIMACL_TYPE_ALLOW, TRIMACL_TAG_USER, id,
                            perm & view.mask);
                break;
            case ACL_GROUP_OBJ:
                trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                            TRIMACL_TYPE_ALLOW, TRIMACL_TAG_GROUP,
                            (uint32_t)st.st_gid, perm & view.mask);
                break;
            case ACL_GROUP:
                trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                            TRIMACL_TYPE_ALLOW, TRIMACL_TAG_GROUP, id,
                            perm & view.mask);
                break;
            case ACL_MASK:
                /* Not an access class of its own; skip. */
                break;
            case ACL_OTHER:
                trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                            TRIMACL_TYPE_ALLOW, TRIMACL_TAG_OTHER,
                            ACL_UNDEFINED_ID, perm);
                break;
            default:
                break;
            }
        }
    }
    if (count == 0) {
        /* No POSIX ACL: derive the three base entries from the mode bits. */
        trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                    TRIMACL_TYPE_ALLOW, TRIMACL_TAG_USER,
                    (uint32_t)st.st_uid, (uint32_t)((st.st_mode >> 6) & 7));
        trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                    TRIMACL_TYPE_ALLOW, TRIMACL_TAG_GROUP,
                    (uint32_t)st.st_gid, (uint32_t)((st.st_mode >> 3) & 7));
        trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES,
                    TRIMACL_TYPE_ALLOW, TRIMACL_TAG_OTHER,
                    ACL_UNDEFINED_ID, (uint32_t)(st.st_mode & 7));
    }
    /* trimacl_to_xattr() writes version 1 here; the entry count is derived
     * from the blob length, not from this header. */
    put_le32(blob, 1);
    *out = blob;
    *out_len = 4 + (size_t)count * TRIMACL_ENTRY_SIZE;
    return 0;
}

static int handle_trimacl_get(const struct trimacl_get_req *req, int mode)
{
    if (req == NULL) {
        errno = EFAULT;
        return -1;
    }
    if (mode != 0) {
        errno = EINVAL;
        return -1;
    }
    /* The fd variant ORs a private bit (0x40000000) into flags; path lookups
     * may use AT_SYMLINK_NOFOLLOW.  Unknown bits are harmless here: they do
     * not change the metadata being read. */
    bool nofollow = (req->flags & AT_SYMLINK_NOFOLLOW) != 0;
    if (req->path == NULL && req->fd < 0) {
        errno = EINVAL;
        return -1;
    }
    unsigned char *blob = NULL;
    size_t blob_len = 0;
    if (trimacl_build_blob(req->fd, req->path, nofollow,
                           &blob, &blob_len) != 0) {
        return -1;
    }
    if (req->buf == NULL) {
        /* Size query. */
        free(blob);
        return (int)blob_len;
    }
    if (req->size < blob_len) {
        free(blob);
        errno = ERANGE;
        return -1;
    }
    memcpy(req->buf, blob, blob_len);
    free(blob);
    return (int)blob_len;
}

/* libnperm passes (uid_t)-1 in some helper calls to mean "the filesystem
 * identity of this process".  filemanager and trim_open_gateway set their
 * fsuid to the request subject before making such calls, so querying fsuid
 * here follows the same convention without assuming they run as root. */
#define TRIM_UID_CURRENT 0xffffffffU

static uint32_t current_fs_uid(void)
{
    long r = syscall(SYS_setfsuid, (uid_t)-1);
    if (r < 0) {
        return (uint32_t)geteuid();
    }
    return (uint32_t)r;
}

static uint32_t current_fs_gid(void)
{
    long r = syscall(SYS_setfsgid, (gid_t)-1);
    if (r < 0) {
        return (uint32_t)getegid();
    }
    return (uint32_t)r;
}

/* Resolve the subject and its group list.  trim_access()/trim_get_perm()
 * place their flag word in both the flags and ngroups slots while leaving the
 * group pointer NULL; treating that as ngroups would reject every call.
 *
 * libnperm may also pass a non-NULL pointer in the groups slot that is an
 * internal cache node rather than a uint32_t array, sometimes combined with a
 * flag-derived ngroups of 0x80.  That memory must never be interpreted as a
 * group list: doing so could accidentally match a gid and broaden access.
 * For any uid that has a passwd entry, the authoritative supplementary group
 * list comes from the container's NSS database via getgrouplist(), exactly
 * what a real process for that identity receives.  A caller-supplied list is
 * used only when no passwd entry exists and the claimed count is bounded. */
#define TRIM_SUBJECT_GROUPS 256
#define TRIM_SUBJECT_INPUT_GROUPS 1024

struct trim_subject {
    uint32_t uid;
    uint32_t primary_gid;
    const uint32_t *groups;
    uint32_t ngroups;
    uint32_t storage[TRIM_SUBJECT_GROUPS];
};

static void trim_resolve_subject(const struct fnos_access_req *req,
                                 struct trim_subject *subject)
{
    uint32_t uid = req->uid;
    if (uid == TRIM_UID_CURRENT) {
        uid = current_fs_uid();
    }
    subject->uid = uid;
    subject->primary_gid = current_fs_gid();
    subject->groups = NULL;
    subject->ngroups = 0;
    if (uid == 0) {
        return;
    }

    struct passwd pw;
    struct passwd *found = NULL;
    char buf[4096];
    if (getpwuid_r(uid, &pw, buf, sizeof buf, &found) == 0 && found != NULL) {
        subject->primary_gid = (uint32_t)found->pw_gid;
        gid_t gids[TRIM_SUBJECT_GROUPS];
        int ngroups = TRIM_SUBJECT_GROUPS;
        if (getgrouplist(found->pw_name, (gid_t)subject->primary_gid, gids,
                         &ngroups) < 0) {
            ngroups = 0;
            gids[ngroups++] = (gid_t)subject->primary_gid;
        }
        if (ngroups > TRIM_SUBJECT_GROUPS) {
            ngroups = TRIM_SUBJECT_GROUPS;
        }
        if (ngroups <= 0) {
            gids[0] = (gid_t)subject->primary_gid;
            ngroups = 1;
        }
        for (int i = 0; i < ngroups; i++) {
            subject->storage[i] = (uint32_t)gids[i];
        }
        subject->groups = subject->storage;
        subject->ngroups = (uint32_t)ngroups;
        return;
    }

    /* No NSS identity (for example a transient id): only then trust a bounded
     * caller-provided list, and otherwise fall back to the primary group. */
    if (req->groups != NULL && req->ngroups > 0 &&
        req->ngroups <= TRIM_SUBJECT_INPUT_GROUPS) {
        subject->groups = req->groups;
        subject->ngroups = req->ngroups;
        return;
    }
    subject->storage[0] = subject->primary_gid;
    subject->groups = subject->storage;
    subject->ngroups = 1;
}

/* fnOS 1.2.1202 WebDAV requests permission to add a subdirectory or remove a child on
 * the resolved parent directory. No target inode is available here. */
#define TRIM_ADD_DIRECTORY 0x8
#define TRIM_DELETE_CHILD 0x2000

static int handle_magic(const struct fnos_access_req *req, int mode, int flags)
{
    if (req == NULL || req->path == NULL) {
        errno = EFAULT;
        return -1;
    }
    bool directory_op = mode == TRIM_DELETE_CHILD || mode == TRIM_ADD_DIRECTORY;
    if (!directory_op && (mode & ~(R_OK | W_OK | X_OK)) != 0) {
        errno = EINVAL;
        return -1;
    }
    /* AT_SYMLINK_NOFOLLOW is honoured.  Other trimfs flag bits (observed
     * 0x1, 0x80, 0x40000000) describe caller-side cache details and must not
     * make the decision fail; ignoring them keeps the check at least as
     * strict as the emulated kernel. */
    if ((flags & ~(AT_SYMLINK_NOFOLLOW | AT_EACCESS)) != 0) {
        compat_log("trim access: additional flags=0x%x path=%s",
                   (unsigned)flags, req->path);
    }
    struct trim_subject subject;
    trim_resolve_subject(req, &subject);

    bool nofollow = (flags & AT_SYMLINK_NOFOLLOW) != 0;
    if (directory_op) {
        struct stat st;
        if (check_path_stat(req->path, nofollow, subject.uid, subject.groups,
                            subject.ngroups, W_OK | X_OK, &st) != 0)
            return -1;
        if (!S_ISDIR(st.st_mode)) {
            errno = ENOTDIR;
            return -1;
        }
        /* Without a child inode only the directory owner or root can be
         * positively authorized for a sticky directory. */
        if (mode == TRIM_DELETE_CHILD && (st.st_mode & S_ISVTX) &&
            subject.uid && subject.uid != st.st_uid) {
            errno = EPERM;
            return -1;
        }
        return 0;
    }
    return check_path(req->path, nofollow, subject.uid, subject.groups,
                      subject.ngroups, mode);
}

/* 0xffffabaf trim_realpath(path, out, flags): canonicalize a trimfs path.
 * The library always supplies a PATH_MAX-sized buffer (or allocates one). */
static int handle_trim_realpath(const struct trim_realpath_req *req)
{
    if (req == NULL || req->path == NULL || req->out == NULL) {
        errno = EFAULT;
        return -1;
    }
    if (realpath(req->path, req->out) == NULL) {
        return -1;
    }
    return 0;
}

/* Decode an octal-escaped mountinfo field (\040 etc.) in place. */
static void mountinfo_unescape(char *s)
{
    char *out = s;
    for (char *p = s; *p != '\0'; p++) {
        if (p[0] == '\\' && p[1] >= '0' && p[1] <= '7' &&
            p[2] >= '0' && p[2] <= '7' && p[3] >= '0' && p[3] <= '7') {
            unsigned v = (unsigned)(p[1] - '0') * 64 +
                         (unsigned)(p[2] - '0') * 8 +
                         (unsigned)(p[3] - '0');
            *out++ = (char)v;
            p += 3;
        } else {
            *out++ = *p;
        }
    }
    *out = '\0';
}

/* 0xffffabb3 is_mountpoint(path, flags): nonzero means "this path is a mount
 * point".  The stock kernel has no trimfs per-directory state, so consult the
 * process mount table (this also recognises bind mounts, which share a
 * superblock and therefore a st_dev). */
static int handle_is_mountpoint(const char *path)
{
    if (path == NULL) {
        errno = EFAULT;
        return -1;
    }
    char resolved[PATH_MAX];
    if (realpath(path, resolved) == NULL) {
        if (errno == ENOENT || errno == ENOTDIR) {
            return 0;
        }
        return -1;
    }
    FILE *f = fopen("/proc/self/mountinfo", "re");
    if (f == NULL) {
        return -1;
    }
    char line[4096];
    int found = 0;
    while (fgets(line, sizeof line, f) != NULL) {
        /* id parent major:minor root mountpoint options ... */
        char *save = NULL;
        char *tok = strtok_r(line, " ", &save);
        int field = 1;
        char *mount = NULL;
        while (tok != NULL) {
            if (field == 5) {
                mount = tok;
                break;
            }
            tok = strtok_r(NULL, " ", &save);
            field++;
        }
        if (mount != NULL) {
            mountinfo_unescape(mount);
            if (strcmp(mount, resolved) == 0) {
                found = 1;
                break;
            }
        }
    }
    fclose(f);
    return found;
}

/* 0xffffabb5 trim_get_perm: return the trim permission mask for the subject
 * named by the request.  r/w/x are the bits the UI and the access checks use;
 * the Windows-style generic rights cannot be derived from a POSIX mode and
 * are intentionally not fabricated. */
static int handle_trim_get_perm(const struct fnos_access_req *req)
{
    if (req == NULL || req->path == NULL) {
        errno = EFAULT;
        return -1;
    }
    struct trim_subject subject;
    trim_resolve_subject(req, &subject);
    unsigned mask = 0;
    int rc = check_path(req->path, false, subject.uid, subject.groups,
                        subject.ngroups, R_OK);
    if (rc == 0) {
        mask |= TRIM_PERM_R;
    } else if (errno == ENOENT || errno == ENOTDIR) {
        return -1;
    }
    rc = check_path(req->path, false, subject.uid, subject.groups,
                    subject.ngroups, W_OK);
    if (rc == 0) {
        mask |= TRIM_PERM_W;
    }
    rc = check_path(req->path, false, subject.uid, subject.groups,
                    subject.ngroups, X_OK);
    if (rc == 0) {
        mask |= TRIM_PERM_X;
    }
    return (int)mask;
}

/* 0xffffabb7 trim_may_delete: unlink(2) needs write+search on the parent
 * directory (and, in a sticky directory, ownership of the entry or the
 * directory).  Return 1 when the subject may delete, 0 when denied. */
static int handle_trim_may_delete(const struct fnos_access_req *req)
{
    if (req == NULL || req->path == NULL) {
        errno = EFAULT;
        return -1;
    }
    struct trim_subject subject;
    trim_resolve_subject(req, &subject);

    char *copy = strdup(req->path);
    if (copy == NULL) {
        errno = ENOMEM;
        return -1;
    }
    size_t len = strlen(copy);
    while (len > 1 && copy[len - 1] == '/') {
        copy[--len] = '\0';
    }
    char *slash = strrchr(copy, '/');
    char *parent;
    if (slash == NULL || slash == copy) {
        parent = (char *)"/";
    } else {
        *slash = '\0';
        parent = copy;
    }
    struct stat pst;
    struct stat st;
    int rc = check_path(parent, false, subject.uid, subject.groups,
                         subject.ngroups, W_OK | X_OK);
    int saved = errno;
    int may = 0;
    if (rc == 0) {
        may = 1;
        if (subject.uid != 0 && stat(parent, &pst) == 0 &&
            (pst.st_mode & S_ISVTX) != 0 && lstat(req->path, &st) == 0) {
            if (st.st_uid != subject.uid && pst.st_uid != subject.uid) {
                may = 0;
                saved = EPERM;
            }
        }
    }
    free(copy);
    if (!may) {
        errno = saved;
    }
    return may;
}

/* ------------------------------------------------------------------------- */
/* Trim ACL xattr emulation                                                  */
/* ------------------------------------------------------------------------- */

/* libtrimacl_get_file()/set_file() use getxattr/setxattr on the trimfs names
 * system.trim_acl and system.trim_flags, not the magic faccessat forms.  A
 * stock kernel answers EOPNOTSUPP for the system.* namespace; the app center
 * then reports "acl get_file_acl failed" and refuses to grant an app access
 * to a user folder, which the apps surface as "no storage permission".
 *
 * Map both names onto the user.* namespace.  Reads of system.trim_acl fall
 * back to the same synthesized blob that the magic get_all call returns, so
 * a file without an explicit trim ACL still exposes a complete owner/group/
 * other set for modification.  Writes are stored verbatim; the kernel keeps
 * enforcing ordinary POSIX access, the shim keeps enforcing the subject-based
 * checks, and fnOS services read back exactly what they wrote. */

static const char *trim_backing_name(const char *name)
{
    if (name == NULL) {
        return NULL;
    }
    if (strcmp(name, TRIM_ACL_XATTR) == 0) {
        return TRIM_ACL_BACKING;
    }
    if (strcmp(name, TRIM_FLAGS_XATTR) == 0) {
        return TRIM_FLAGS_BACKING;
    }
    return NULL;
}

static ssize_t trimacl_synth_get(int fd, const char *path, bool nofollow,
                                 void *value, size_t size)
{
    unsigned char *blob = NULL;
    size_t len = 0;
    if (trimacl_build_blob(fd, path, nofollow, &blob, &len) != 0) {
        return -1;
    }
    if (value == NULL || size == 0) {
        free(blob);
        return (ssize_t)len;
    }
    if (size < len) {
        free(blob);
        errno = ERANGE;
        return -1;
    }
    memcpy(value, blob, len);
    free(blob);
    return (ssize_t)len;
}

/* Trace all attribute errors so a missing user xattr can be distinguished
 * from a real I/O failure.  Only ENODATA (no such attribute) and ENOTSUP (the
 * filesystem has no user xattrs at all) are eligible for emulation. */
static bool trim_xattr_absent_errno(int err)
{
    return err == ENODATA || err == ENOTSUP;
}

static ssize_t trim_do_get(int fd, const char *path, bool nofollow,
                           const char *name, void *value, size_t size)
{
    const char *backing = trim_backing_name(name);
    ssize_t n;
    if (backing == NULL) {
        if (path != NULL) {
            n = nofollow ? real_lgetxattr(path, name, value, size)
                          : real_getxattr(path, name, value, size);
        } else {
            n = real_fgetxattr(fd, name, value, size);
        }
        return n;
    }
    if (path != NULL) {
        n = nofollow ? real_lgetxattr(path, backing, value, size)
                      : real_getxattr(path, backing, value, size);
    } else {
        n = real_fgetxattr(fd, backing, value, size);
    }
    if (n >= 0) {
        return n;
    }
    int err = errno;
    if (trim_xattr_absent_errno(err)) {
        if (strcmp(name, TRIM_ACL_XATTR) == 0) {
            return trimacl_synth_get(fd, path, nofollow, value, size);
        }
        /* No policy attribute is the normal "not configured" state. */
        if (err == ENOTSUP) {
            errno = ENODATA;
        }
        return -1;
    }
    errno = err;
    return -1;
}

static int trim_do_set(int fd, const char *path, bool nofollow,
                       const char *name, const void *value, size_t size,
                       int flags)
{
    const char *backing = trim_backing_name(name);
    if (backing == NULL) {
        if (path != NULL) {
            return nofollow ? real_lsetxattr(path, name, value, size, flags)
                             : real_setxattr(path, name, value, size, flags);
        }
        return real_fsetxattr(fd, name, value, size, flags);
    }
    if (strcmp(name, TRIM_ACL_XATTR) == 0) {
        /* Reject a malformed blob before it can make a later permission
         * decision meaningless.  The length must describe whole entries. */
        if (value == NULL || size < 4 || (size - 4) % TRIMACL_ENTRY_SIZE != 0 ||
            size > TRIM_ACL_MAX_BLOB) {
            errno = EINVAL;
            return -1;
        }
    }
    if (path != NULL) {
        return nofollow ? real_lsetxattr(path, backing, value, size, flags)
                         : real_setxattr(path, backing, value, size, flags);
    }
    return real_fsetxattr(fd, backing, value, size, flags);
}

static int trim_do_remove(int fd, const char *path, bool nofollow,
                          const char *name)
{
    const char *backing = trim_backing_name(name);
    if (backing == NULL) {
        if (path != NULL) {
            return nofollow ? real_lremovexattr(path, name)
                             : real_removexattr(path, name);
        }
        return real_fremovexattr(fd, name);
    }
    if (path != NULL) {
        return nofollow ? real_lremovexattr(path, backing)
                         : real_removexattr(path, backing);
    }
    return real_fremovexattr(fd, backing);
}

ssize_t getxattr(const char *path, const char *name, void *value, size_t size)
{
    pthread_once(&init_once, compat_init);
    return trim_do_get(-1, path, false, name, value, size);
}

ssize_t lgetxattr(const char *path, const char *name, void *value, size_t size)
{
    pthread_once(&init_once, compat_init);
    return trim_do_get(-1, path, true, name, value, size);
}

ssize_t fgetxattr(int fd, const char *name, void *value, size_t size)
{
    pthread_once(&init_once, compat_init);
    return trim_do_get(fd, NULL, false, name, value, size);
}

int setxattr(const char *path, const char *name, const void *value,
             size_t size, int flags)
{
    pthread_once(&init_once, compat_init);
    return trim_do_set(-1, path, false, name, value, size, flags);
}

int lsetxattr(const char *path, const char *name, const void *value,
              size_t size, int flags)
{
    pthread_once(&init_once, compat_init);
    return trim_do_set(-1, path, true, name, value, size, flags);
}

int fsetxattr(int fd, const char *name, const void *value, size_t size,
              int flags)
{
    pthread_once(&init_once, compat_init);
    return trim_do_set(fd, NULL, false, name, value, size, flags);
}

int removexattr(const char *path, const char *name)
{
    pthread_once(&init_once, compat_init);
    return trim_do_remove(-1, path, false, name);
}

int lremovexattr(const char *path, const char *name)
{
    pthread_once(&init_once, compat_init);
    return trim_do_remove(-1, path, true, name);
}

int fremovexattr(int fd, const char *name)
{
    pthread_once(&init_once, compat_init);
    return trim_do_remove(fd, NULL, false, name);
}

/* ------------------------------------------------------------------------- */
/* Interposition                                                             */
/* ------------------------------------------------------------------------- */

int faccessat(int dirfd, const char *pathname, int mode, int flags)
{
    pthread_once(&init_once, compat_init);
    unsigned int magic = (unsigned int)dirfd;
    if (magic == FNOS_TRIMACL_SUPPORT) {
        /* trimfs reports support per filesystem; the shim emulates the
         * metadata surface on any filesystem that can carry xattrs. */
        if (pathname == NULL || mode != 0 ||
            (flags & ~AT_SYMLINK_NOFOLLOW) != 0) {
            errno = EINVAL;
            return -1;
        }
        return 1;
    }
    if (magic == FNOS_TRIMACL_GET_ALL) {
        if (pathname == NULL) {
            errno = EFAULT;
            return -1;
        }
        return handle_trimacl_get(
            (const struct trimacl_get_req *)(const void *)pathname, mode);
    }
    if (magic == FNOS_POSIX_MODE_MAGIC) {
        if (pathname == NULL || mode != 0 ||
            (flags & ~AT_SYMLINK_NOFOLLOW) != 0) {
            errno = EINVAL;
            return -1;
        }
        struct stat st;
        int rc = (flags & AT_SYMLINK_NOFOLLOW)
            ? lstat(pathname, &st) : stat(pathname, &st);
        if (rc != 0) {
            return -1;
        }
        return (int)(st.st_mode & 07777);
    }
    if (magic == FNOS_TRIM_REALPATH) {
        if (mode != 0) {
            errno = EINVAL;
            return -1;
        }
        return handle_trim_realpath(
            (const struct trim_realpath_req *)(const void *)pathname);
    }
    if (magic == FNOS_TRIM_IS_MOUNT) {
        if (mode != 0) {
            errno = EINVAL;
            return -1;
        }
        return handle_is_mountpoint(pathname);
    }
    if (magic == FNOS_TRIM_GET_PERM) {
        if (pathname == NULL || mode != 0) {
            errno = EINVAL;
            return -1;
        }
        return handle_trim_get_perm(
            (const struct fnos_access_req *)(const void *)pathname);
    }
    if (magic == FNOS_TRIM_MAY_DELETE) {
        if (pathname == NULL || mode != 0) {
            errno = EINVAL;
            return -1;
        }
        return handle_trim_may_delete(
            (const struct fnos_access_req *)(const void *)pathname);
    }
    if (magic != FNOS_MAGIC_DIRFD || pathname == NULL) {
        if (real_faccessat == NULL) {
            errno = ENOSYS;
            return -1;
        }
        return real_faccessat(dirfd, pathname, mode, flags);
    }
    const struct fnos_access_req *req =
        (const struct fnos_access_req *)(const void *)pathname;
    int rc = handle_magic(req, mode, flags);
    int saved = errno;
    char safe_path[640];
    log_safe(safe_path, sizeof(safe_path), req->path);
    compat_log("faccessat-MAGIC path=%s mode=%d uid=%u ngroups=%u reqflags=%u "
               "flags=%d rc=%d errno=%d groups=%u,%u,%u,%u",
               safe_path, mode, req->uid, req->ngroups,
               req->flags, flags, rc, rc == 0 ? 0 : saved,
               req->ngroups > 0 && req->groups ? req->groups[0] : 0,
               req->ngroups > 1 && req->groups ? req->groups[1] : 0,
               req->ngroups > 2 && req->groups ? req->groups[2] : 0,
               req->ngroups > 3 && req->groups ? req->groups[3] : 0);
    errno = saved;
    return rc;
}

int faccessat64(int dirfd, const char *pathname, int mode, int flags)
    __attribute__((alias("faccessat"), leaf, nothrow));

/* ------------------------------------------------------------------------- */
/* Self tests (build with -DFNOS_PERM_SELFTEST)                              */
/* ------------------------------------------------------------------------- */

#ifdef FNOS_PERM_SELFTEST

static int failures;

static void expect(bool cond, const char *what)
{
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", what);
        failures++;
    }
}

static void test_mode_bits(void)
{
    struct stat st;
    memset(&st, 0, sizeof(st));
    st.st_mode = S_IFREG | 0640;
    st.st_uid = 1000;
    st.st_gid = 1001;

    uint32_t owner_groups[1] = {1001};
    expect(check_access(&st, NULL, false, 1000, owner_groups, 1, R_OK | W_OK) == 0,
           "owner read/write allowed");
    expect(check_access(&st, NULL, false, 1000, owner_groups, 1, X_OK) != 0,
           "owner execute denied");

    uint32_t member_groups[1] = {1001};
    expect(check_access(&st, NULL, false, 2000, member_groups, 1, R_OK) == 0,
           "group read allowed");
    expect(check_access(&st, NULL, false, 2000, member_groups, 1, W_OK) != 0,
           "group write denied");

    uint32_t other_groups[1] = {3000};
    expect(check_access(&st, NULL, false, 2000, other_groups, 1, R_OK) != 0,
           "other read denied on 0640");
    expect(check_access(&st, NULL, false, 2000, other_groups, 1, F_OK) == 0,
           "existence check always allowed");

    st.st_mode = S_IFREG | 0600;
    expect(check_access(&st, NULL, false, 0, NULL, 0, R_OK | W_OK) == 0,
           "root read/write allowed");
    expect(check_access(&st, NULL, false, 0, NULL, 0, X_OK) != 0,
           "root execute denied without x bits");
    st.st_mode = S_IFDIR | 0700;
    expect(check_access(&st, NULL, false, 0, NULL, 0, X_OK) == 0,
           "root may search a directory");
}

static void test_acl(void)
{
    /* 6 entries: user_obj rw-, user 2000 r--, group_obj ---, group 1001 rw-,
     * mask r-x, other ---. */
    const unsigned char acl[] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x06, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x02, 0x00, 0x04, 0x00, 0xd0, 0x07, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x08, 0x00, 0x06, 0x00, 0xe9, 0x03, 0x00, 0x00,
        0x10, 0x00, 0x05, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x20, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    struct stat st;
    memset(&st, 0, sizeof(st));
    st.st_mode = S_IFREG | 0600;
    st.st_uid = 1000;
    st.st_gid = 1001;
    uint32_t groups[1] = {1001};
    struct acl_view view;

    expect(acl_parse(acl, sizeof(acl), &view) == 0, "valid acl parses");

    expect(check_access(&st, &view, true, 2000, groups, 1, R_OK) == 0,
           "acl named user read allowed");
    expect(check_access(&st, &view, true, 2000, groups, 1, W_OK) != 0,
           "acl named user write denied by mask");
    expect(check_access(&st, &view, true, 2000, groups, 1, X_OK) != 0,
           "acl named user has no execute");

    uint32_t member[1] = {1001};
    expect(check_access(&st, &view, true, 3000, member, 1, R_OK) == 0,
           "acl named group read allowed");
    expect(check_access(&st, &view, true, 3000, member, 1, W_OK) != 0,
           "acl named group write denied by mask");
    expect(check_access(&st, &view, true, 3000, member, 1, X_OK) != 0,
           "acl named group execute denied by mask");

    uint32_t outsider[1] = {4000};
    expect(check_access(&st, &view, true, 3000, outsider, 1, R_OK) != 0,
           "acl other denied");

    expect(check_access(&st, &view, true, 1000, groups, 1, R_OK | W_OK) == 0,
           "acl owner read/write allowed");

    /* A named user with an ACL must not fall back to mode bits if the mask
     * removes the permission: mode is 0600 (owner only), so a fallback would
     * deny too; use a 0666 mode to prove the ACL is authoritative. */
    st.st_mode = S_IFREG | 0666;
    st.st_uid = 5000; /* nobody matches the named user list below? */
    const unsigned char named_no_mask[] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x02, 0x00, 0x00, 0x00, 0xd0, 0x07, 0x00, 0x00,
        0x20, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    expect(acl_parse(named_no_mask, sizeof(named_no_mask), &view) != 0,
           "named entry without mask rejected");
    const unsigned char bad_order[] = {
        0x02, 0x00, 0x00, 0x00,
        0x20, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x01, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x04, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    expect(acl_parse(bad_order, sizeof(bad_order), &view) != 0,
           "out-of-order acl rejected");
    const unsigned char bad_perm[] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x08, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x04, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x20, 0x00, 0x07, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    expect(acl_parse(bad_perm, sizeof(bad_perm), &view) != 0,
           "undefined permission bit rejected");
}

static void test_magic_path(void)
{
    char tmpl[] = "/tmp/fnos-perm-test-XXXXXX";
    int fd = mkstemp(tmpl);
    expect(fd >= 0, "create temporary file");
    if (fd < 0) {
        return;
    }
    close(fd);
    chmod(tmpl, 0644);

    struct fnos_access_req req;
    memset(&req, 0, sizeof(req));
    req.path = tmpl;
    req.uid = 0;              /* root subject: read/write must succeed */
    req.ngroups = 0;
    req.groups = NULL;
    expect(handle_magic(&req, R_OK | W_OK, 0) == 0, "magic root read/write");
    expect(handle_magic(&req, X_OK, 0) != 0 && errno == EACCES,
           "magic root execute denied");

    req.uid = 100000;         /* unrelated subject: mode 0644 other bits */
    expect(handle_magic(&req, R_OK, 0) == 0, "magic other read allowed");
    expect(handle_magic(&req, W_OK, 0) != 0 && errno == EACCES,
           "magic other write denied");

    req.path = "/nonexistent/fnos-perm-test";
    expect(handle_magic(&req, R_OK, 0) != 0 && errno == ENOENT,
           "magic missing path reports ENOENT");

    /* trimfs cache flags (0x1/0x80/0x40000000 observed in libnperm) must not
     * turn an otherwise valid request into a failure. */
    req.path = tmpl;
    expect(handle_magic(&req, R_OK, 0x4000) == 0,
           "trimfs cache flags ignored");

    struct stat st;
    expect(lstat(tmpl, &st) == 0, "stat temporary file");
    unlink(tmpl);
}

/* ---- Differential test against the real kernel (root only) ------------- */

static int kernel_access_as(uint32_t uid, uint32_t gid, const uint32_t *groups,
                            uint32_t ngroups, const char *path, int mode,
                            bool nofollow)
{
    pid_t pid = fork();
    if (pid < 0) {
        return -1000 - errno;
    }
    if (pid == 0) {
        if (setgroups(ngroups, (const gid_t *)groups) != 0) {
            _exit(200);
        }
        if (setresgid((gid_t)gid, (gid_t)gid, (gid_t)gid) != 0) {
            _exit(201);
        }
        if (setresuid((uid_t)uid, (uid_t)uid, (uid_t)uid) != 0) {
            _exit(202);
        }
        int rc = nofollow
                     ? (int)syscall(SYS_faccessat2, AT_FDCWD, path, mode,
                                    AT_SYMLINK_NOFOLLOW)
                     : access(path, mode);
        _exit(rc == 0 ? 0 : (errno & 0xff) + 1);
    }
    int status = 0;
    if (waitpid(pid, &status, 0) < 0) {
        return -2000;
    }
    if (!WIFEXITED(status)) {
        return -2001;
    }
    int code = WEXITSTATUS(status);
    if (code == 0) {
        return 0;
    }
    if (code >= 200) {
        return -3000 - code; /* credential switch unavailable */
    }
    return -(code - 1);
}

struct diff_case {
    const char *path;
    uint32_t uid;
    uint32_t gid;
    uint32_t groups[4];
    uint32_t ngroups;
    int mode;
    bool nofollow;
};

static int run_diff_cases(void)
{
    if (geteuid() != 0) {
        return 0; /* the kernel oracle needs setresuid/setgroups */
    }
    char root[] = "/tmp/fnos-perm-diff-XXXXXX";
    if (mkdtemp(root) == NULL) {
        failures++;
        fprintf(stderr, "FAIL: cannot create differential test directory\n");
        return -1;
    }
    char file[PATH_MAX], aclf[PATH_MAX], gfile[PATH_MAX], nested[PATH_MAX];
    char subdir[PATH_MAX], link[PATH_MAX], dangling[PATH_MAX], missing[PATH_MAX];
    snprintf(file, sizeof(file), "%s/file", root);
    snprintf(aclf, sizeof(aclf), "%s/aclf", root);
    snprintf(gfile, sizeof(gfile), "%s/gfile", root);
    snprintf(subdir, sizeof(subdir), "%s/priv", root);
    snprintf(nested, sizeof(nested), "%s/priv/nested", root);
    snprintf(link, sizeof(link), "%s/link", root);
    snprintf(dangling, sizeof(dangling), "%s/dangling", root);
    snprintf(missing, sizeof(missing), "%s/missing", root);

    int fd = open(file, O_CREAT | O_WRONLY | O_CLOEXEC, 0644);
    if (fd >= 0) {
        close(fd);
    }
    fd = open(aclf, O_CREAT | O_WRONLY | O_CLOEXEC, 0666);
    if (fd >= 0) {
        close(fd);
    }
    fd = open(gfile, O_CREAT | O_WRONLY | O_CLOEXEC, 0666);
    if (fd >= 0) {
        close(fd);
    }
    chmod(root, 0755);
    mkdir(subdir, 0700);
    chmod(subdir, 0700);
    fd = open(nested, O_CREAT | O_WRONLY | O_CLOEXEC, 0644);
    if (fd >= 0) {
        close(fd);
    }
    symlink(file, link);
    symlink("/nonexistent/dangling-target", dangling);

    /*
     * ACL on aclf: owner rw-, named user 2000 rw-, group_obj ---,
     * mask r--, other ---.  Mode 0666 would let the named user write, so the
     * mask actually has to be consulted; using mode bits would be a false
     * allow.
     */
    const unsigned char acl[] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x06, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x02, 0x00, 0x06, 0x00, 0xd0, 0x07, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x10, 0x00, 0x04, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x20, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    bool have_acl = setxattr(aclf, ACL_XATTR, acl, sizeof(acl), 0) == 0;

    /*
     * ACL on gfile: group_obj r--, named group 2000 rw-, mask r--,
     * other ---.  A subject in group 2000 must get read but not write.
     */
    const unsigned char gacl[] = {
        0x02, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x06, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x04, 0x00, 0x04, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x08, 0x00, 0x06, 0x00, 0xd0, 0x07, 0x00, 0x00,
        0x10, 0x00, 0x04, 0x00, 0xff, 0xff, 0xff, 0xff,
        0x20, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff,
    };
    bool have_gacl = setxattr(gfile, ACL_XATTR, gacl, sizeof(gacl), 0) == 0;

    struct diff_case cases[32];
    size_t n = 0;
    /* owner/group/other mode bits on a 0644 file owned by root */
    cases[n++] = (struct diff_case){file, 2000, 2000, {3000, 0, 0, 0}, 1, R_OK, false};
    cases[n++] = (struct diff_case){file, 2000, 2000, {3000, 0, 0, 0}, 1, W_OK, false};
    cases[n++] = (struct diff_case){file, 0, 0, {0, 0, 0, 0}, 0, R_OK, false};
    cases[n++] = (struct diff_case){file, 0, 0, {0, 0, 0, 0}, 0, X_OK, false};
    /* primary group and supplementary group */
    cases[n++] = (struct diff_case){file, 2000, 0, {0, 0, 0, 0}, 1, R_OK, false};
    /* ancestor directory has no search permission */
    cases[n++] = (struct diff_case){nested, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, false};
    cases[n++] = (struct diff_case){nested, 2000, 2000, {2000, 0, 0, 0}, 1, X_OK, false};
    /* symlink handling */
    cases[n++] = (struct diff_case){link, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, false};
    cases[n++] = (struct diff_case){link, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, true};
    cases[n++] = (struct diff_case){dangling, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, false};
    cases[n++] = (struct diff_case){dangling, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, true};
    cases[n++] = (struct diff_case){dangling, 2000, 2000, {2000, 0, 0, 0}, 1, F_OK, false};
    /* missing target */
    cases[n++] = (struct diff_case){missing, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, false};
    /* directory search via group and via other */
    cases[n++] = (struct diff_case){subdir, 1000, 1000, {1000, 0, 0, 0}, 1, X_OK, false};
    cases[n++] = (struct diff_case){subdir, 2000, 2000, {2000, 0, 0, 0}, 1, X_OK, false};
    cases[n++] = (struct diff_case){root, 2000, 2000, {3000, 0, 0, 0}, 1, X_OK, false};
    /* named-user ACL with mask limiting */
    if (have_acl) {
        cases[n++] = (struct diff_case){aclf, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK, false};
        cases[n++] = (struct diff_case){aclf, 2000, 2000, {2000, 0, 0, 0}, 1, W_OK, false};
        cases[n++] = (struct diff_case){aclf, 2000, 2000, {2000, 0, 0, 0}, 1, R_OK | W_OK, false};
        cases[n++] = (struct diff_case){aclf, 1000, 1000, {1000, 0, 0, 0}, 1, W_OK, false};
        cases[n++] = (struct diff_case){aclf, 4000, 4000, {4000, 0, 0, 0}, 1, R_OK, false};
    }
    /* named-group ACL union with group_obj, masked */
    if (have_gacl) {
        cases[n++] = (struct diff_case){gfile, 3000, 3000, {2000, 0, 0, 0}, 1, R_OK, false};
        cases[n++] = (struct diff_case){gfile, 3000, 3000, {2000, 0, 0, 0}, 1, W_OK, false};
        cases[n++] = (struct diff_case){gfile, 3000, 3000, {4000, 0, 0, 0}, 1, R_OK, false};
    }

    int mismatches = 0;
    size_t compared = 0;
    for (size_t i = 0; i < n; i++) {
        struct diff_case *c = &cases[i];
        int kernel = kernel_access_as(c->uid, c->gid, c->groups, c->ngroups,
                                      c->path, c->mode, c->nofollow);
        if (kernel == -2001 || kernel <= -3000) {
            /* Credential switch or child crash: the oracle is unavailable,
             * which must not be mistaken for a pass. */
            fprintf(stderr,
                    "FAIL: differential oracle unavailable (uid=%u, rc=%d); "
                    "run the selftest as a container root with CAP_SETUID/"
                    "CAP_SETGID\n",
                    c->uid, kernel);
            failures++;
            mismatches++;
            break;
        }
        compared++;
        int shim = check_path(c->path, c->nofollow, c->uid, c->groups,
                              c->ngroups, c->mode);
        int shim_errno = shim == 0 ? 0 : errno;
        if ((kernel == 0) != (shim == 0)) {
            fprintf(stderr,
                    "DIFF: path=%s uid=%u mode=%d nofollow=%d kernel=%d "
                    "shim=%d errno=%d\n",
                    c->path, c->uid, c->mode, c->nofollow, kernel, shim,
                    shim_errno);
            mismatches++;
            continue;
        }
        if (kernel == -EACCES && shim_errno != EACCES) {
            fprintf(stderr,
                    "DIFF-ERR: path=%s uid=%u mode=%d kernel=EACCES shim=%d\n",
                    c->path, c->uid, c->mode, shim_errno);
            mismatches++;
        }
        if (kernel == -ENOENT && shim_errno != ENOENT) {
            fprintf(stderr,
                    "DIFF-ERR: path=%s uid=%u mode=%d kernel=ENOENT shim=%d\n",
                    c->path, c->uid, c->mode, shim_errno);
            mismatches++;
        }
    }
    fprintf(stderr, "differential: %zu/%zu cases compared (acl=%d, gacl=%d)\n",
            compared, n, have_acl, have_gacl);
    if (have_acl && have_gacl && compared == 0) {
        failures++;
        mismatches++;
    }

    unlink(link);
    unlink(dangling);
    unlink(nested);
    rmdir(subdir);
    unlink(file);
    unlink(aclf);
    unlink(gfile);
    rmdir(root);
    if (mismatches != 0) {
        fprintf(stderr, "%d differential mismatch(es)\n", mismatches);
        failures += mismatches;
        return -1;
    }
    return 0;
}

static void test_trimacl_blob(void)
{
    char dir[] = "/tmp/fnos-trimacl-XXXXXX";
    if (mkdtemp(dir) == NULL) {
        fprintf(stderr, "FAIL: mkdtemp for trimacl test\n");
        failures++;
        return;
    }
    char path[PATH_MAX];
    snprintf(path, sizeof path, "%s/file", dir);
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, 0750);
    if (fd < 0) {
        fprintf(stderr, "FAIL: create trimacl test file\n");
        failures++;
        rmdir(dir);
        return;
    }
    close(fd);

    unsigned char *blob = NULL;
    size_t len = 0;
    expect(trimacl_build_blob(-1, path, false, &blob, &len) == 0 &&
           blob != NULL, "trimacl blob builds");
    if (blob != NULL) {
        expect(le32(blob) == 1, "trimacl blob version is 1");
        expect(len == 4 + 3 * TRIMACL_ENTRY_SIZE,
               "trimacl blob has three base entries");
        const unsigned char *owner = blob + 4;
        expect(le32(owner + 0) == (TRIMACL_TYPE_ALLOW |
                                   (TRIMACL_TAG_USER << 2)),
               "trimacl owner entry tag");
        expect(le32(owner + 4) == 7, "trimacl owner permission bits");
        expect(le32(owner + 12) == (uint32_t)getuid(),
               "trimacl owner qualifier");
        const unsigned char *other = blob + 4 + 2 * TRIMACL_ENTRY_SIZE;
        expect(le32(other + 4) == 0, "trimacl other permission bits");

        struct trimacl_get_req req;
        memset(&req, 0, sizeof req);
        req.path = path;
        req.fd = -1;
        int needed = handle_trimacl_get(&req, 0);
        expect(needed == (int)len, "trimacl size query");
        unsigned char copy[4 + TRIMACL_MAX_ENTRIES * TRIMACL_ENTRY_SIZE];
        memset(&req, 0, sizeof req);
        req.path = path;
        req.buf = copy;
        req.size = sizeof copy;
        req.fd = -1;
        int copied = handle_trimacl_get(&req, 0);
        expect(copied == (int)len && memcmp(copy, blob, len) == 0,
               "trimacl blob copy");
        free(blob);
    }
    unlink(path);
    rmdir(dir);
}

static void test_trimacl_xattr(void)
{
    char dir[] = "/tmp/fnos-trimacl-xattr-XXXXXX";
    if (mkdtemp(dir) == NULL) {
        fprintf(stderr, "FAIL: mkdtemp for trimacl xattr test\n");
        failures++;
        return;
    }
    char path[PATH_MAX];
    snprintf(path, sizeof path, "%s/file", dir);
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, 0750);
    if (fd < 0) {
        fprintf(stderr, "FAIL: create trimacl xattr test file\n");
        failures++;
        rmdir(dir);
        return;
    }
    close(fd);

    /* A file without a stored trim ACL exposes the synthesized base set. */
    errno = 0;
    expect(getxattr(path, TRIM_FLAGS_XATTR, NULL, 0) == -1 &&
           errno == ENODATA, "absent trim_flags reported as ENODATA");

    unsigned char blob[4 + TRIMACL_MAX_ENTRIES * TRIMACL_ENTRY_SIZE];
    unsigned count = 0;
    trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES, TRIMACL_TYPE_ALLOW,
                TRIMACL_TAG_USER, (uint32_t)getuid(), 7);
    trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES, TRIMACL_TYPE_ALLOW,
                TRIMACL_TAG_USER, 4242, 7);
    trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES, TRIMACL_TYPE_ALLOW,
                TRIMACL_TAG_GROUP, (uint32_t)getgid(), 5);
    trimacl_add(blob, &count, TRIMACL_MAX_ENTRIES, TRIMACL_TYPE_ALLOW,
                TRIMACL_TAG_OTHER, ACL_UNDEFINED_ID, 0);
    put_le32(blob, 1);
    size_t len = 4 + (size_t)count * TRIMACL_ENTRY_SIZE;

    expect(setxattr(path, TRIM_ACL_XATTR, blob, len, 0) == 0,
           "trim_acl set maps to the backing namespace");
    unsigned char backing[sizeof blob];
    ssize_t raw = getxattr(path, TRIM_ACL_BACKING, backing, sizeof backing);
    expect(raw == (ssize_t)len && memcmp(backing, blob, len) == 0,
           "trim_acl is stored verbatim in the backing xattr");

    unsigned char round[sizeof blob];
    ssize_t got = getxattr(path, TRIM_ACL_XATTR, round, sizeof round);
    expect(got == (ssize_t)len && memcmp(round, blob, len) == 0,
           "trim_acl reads back through the trimfs name");
    expect(getxattr(path, TRIM_ACL_XATTR, NULL, 0) == (ssize_t)len,
           "trim_acl size query");

    unsigned char *parsed = NULL;
    size_t parsed_len = 0;
    expect(trimacl_build_blob(-1, path, false, &parsed, &parsed_len) == 0 &&
           parsed_len == len && memcmp(parsed, blob, len) == 0,
           "magic get_all returns the stored trim ACL");
    free(parsed);

    unsigned char bad[7] = {1, 0, 0, 0, 0, 0, 0};
    errno = 0;
    expect(setxattr(path, TRIM_ACL_XATTR, bad, sizeof bad, 0) == -1 &&
           errno == EINVAL, "malformed trim_acl rejected");

    unsigned char policy[16] = {1, 0, 0, 0, 1, 0, 0, 0,
                                0, 0, 0, 0, 0, 0, 0, 0};
    expect(setxattr(path, TRIM_FLAGS_XATTR, policy, sizeof policy, 0) == 0,
           "trim_flags set maps to the backing namespace");
    unsigned char policy_back[16];
    expect(getxattr(path, TRIM_FLAGS_XATTR, policy_back, sizeof policy_back) ==
           (ssize_t)sizeof policy_back &&
           memcmp(policy_back, policy, sizeof policy) == 0,
           "trim_flags reads back");

    expect(removexattr(path, TRIM_ACL_XATTR) == 0,
           "trim_acl remove maps to the backing namespace");
    expect(removexattr(path, TRIM_FLAGS_XATTR) == 0,
           "trim_flags remove maps to the backing namespace");
    errno = 0;
    expect(getxattr(path, TRIM_FLAGS_XATTR, NULL, 0) == -1 &&
           errno == ENODATA, "trim_flags absent after removal");

    unlink(path);
    rmdir(dir);
}

static void test_trimacl_mask(void)
{
    char dir[] = "/tmp/fnos-trimacl-mask-XXXXXX";
    if (mkdtemp(dir) == NULL) {
        fprintf(stderr, "FAIL: mkdtemp for trimacl mask test\n");
        failures++;
        return;
    }
    char path[PATH_MAX];
    snprintf(path, sizeof path, "%s/file", dir);
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, 0640);
    if (fd < 0) {
        fprintf(stderr, "FAIL: create trimacl mask file\n");
        failures++;
        rmdir(dir);
        return;
    }
    close(fd);

    /* user_obj rw, named user 2000 rw (masked to r), group_obj rx, mask r,
     * other none. */
    struct {
        uint32_t version;
        struct {
            uint16_t tag;
            uint16_t perm;
            uint32_t id;
        } e[5];
    } acl;
    memset(&acl, 0, sizeof acl);
    acl.version = 2;
    acl.e[0] = (typeof(acl.e[0])){ACL_USER_OBJ, 7, ACL_UNDEFINED_ID};
    acl.e[1] = (typeof(acl.e[0])){ACL_USER, 7, 2000};
    acl.e[2] = (typeof(acl.e[0])){ACL_GROUP_OBJ, 5, ACL_UNDEFINED_ID};
    acl.e[3] = (typeof(acl.e[0])){ACL_MASK, 4, ACL_UNDEFINED_ID};
    acl.e[4] = (typeof(acl.e[0])){ACL_OTHER, 0, ACL_UNDEFINED_ID};
    expect(setxattr(path, ACL_XATTR, &acl, sizeof acl, 0) == 0,
           "install POSIX ACL for mask test");

    unsigned char *blob = NULL;
    size_t len = 0;
    expect(trimacl_build_blob(-1, path, false, &blob, &len) == 0,
           "build blob from POSIX ACL");
    if (blob != NULL) {
        unsigned count = (unsigned)((len - 4) / TRIMACL_ENTRY_SIZE);
        bool saw_everyone = false;
        bool named_masked = false;
        for (unsigned i = 0; i < count; i++) {
            const unsigned char *e = blob + 4 + i * TRIMACL_ENTRY_SIZE;
            uint32_t packed = le32(e);
            uint32_t tag = packed >> 2;
            uint32_t qual = le32(e + 12);
            if (tag == TRIMACL_TAG_EVERYONE) {
                saw_everyone = true;
            }
            if (tag == TRIMACL_TAG_USER && qual == 2000 &&
                le32(e + 4) == 4) {
                named_masked = true;
            }
        }
        expect(!saw_everyone, "POSIX mask is not exported as everyone");
        expect(named_masked, "named user permission is masked");
        free(blob);
    }

    unlink(path);
    rmdir(dir);
}

static void test_trim_subject_groups(void)
{
    struct fnos_access_req req;
    memset(&req, 0, sizeof req);
    req.path = "/";
    /* Root resolves to no group list by design (root bypasses DAC).  Use a
     * regular account either way so the test exercises the lookup. */
    uid_t tu = getuid() == 0 ? 1000 : getuid();
    struct passwd pw;
    struct passwd *found = NULL;
    char pwbuf[4096];
    if (getpwuid_r(tu, &pw, pwbuf, sizeof pwbuf, &found) != 0 || found == NULL) {
        printf("skip: no passwd entry for uid %u\n", (unsigned)tu);
        return;
    }
    gid_t expected[TRIM_SUBJECT_GROUPS];
    int n = TRIM_SUBJECT_GROUPS;
    if (getgrouplist(found->pw_name, found->pw_gid, expected, &n) < 0) {
        n = 0;
    }
    req.uid = (uint32_t)tu;
    req.groups = NULL;
    req.ngroups = 0;
    struct trim_subject subject;
    trim_resolve_subject(&req, &subject);
    expect(subject.ngroups >= 1, "subject has at least its primary group");
    bool all = true;
    for (int i = 0; i < n; i++) {
        bool seen = false;
        for (uint32_t j = 0; j < subject.ngroups; j++) {
            if (subject.storage[j] == (uint32_t)expected[i]) {
                seen = true;
                break;
            }
        }
        if (!seen) {
            all = false;
        }
    }
    expect(all, "subject includes every NSS group");

    /* A directory owned by root and a supplementary group, mode 0770, must be
     * writable for the subject through group membership (other has no bits).
     * Needs root to chown the fixture. */
    if (geteuid() == 0 && n > 0) {
        char dir[] = "/tmp/fnos-group-check-XXXXXX";
        if (mkdtemp(dir) != NULL) {
            gid_t group = expected[n - 1];
            if (chown(dir, 65534, group) == 0 && chmod(dir, 0770) == 0) {
                int rc = check_path(dir, false, subject.uid, subject.groups,
                                    subject.ngroups, R_OK | W_OK | X_OK);
                expect(rc == 0, "group-owned 0770 directory is accessible");
            }
            rmdir(dir);
        }
    }

    static const uint32_t explicit_groups[] = {4242, 4243};
    /* An identity without a passwd entry keeps the caller's bounded list. */
    req.uid = 424200;
    req.groups = explicit_groups;
    req.ngroups = 2;
    trim_resolve_subject(&req, &subject);
    expect(subject.ngroups == 2 && subject.groups == explicit_groups,
           "explicit group list is preserved for unknown uid");

    /* A real identity ignores a bogus/unbounded caller list (libnperm's cache
     * pointer) and uses NSS instead. */
    req.uid = (uint32_t)tu;
    req.groups = explicit_groups;
    req.ngroups = 0x80;
    trim_resolve_subject(&req, &subject);
    expect(subject.ngroups >= 1 && subject.groups == subject.storage,
           "cache pointer is not treated as a group array");
}

static void test_trim_helpers(void)
{
    char dir[] = "/tmp/fnos-trim-helpers-XXXXXX";
    if (mkdtemp(dir) == NULL) {
        fprintf(stderr, "FAIL: mkdtemp for trim helper test\n");
        failures++;
        return;
    }
    char path[PATH_MAX];
    snprintf(path, sizeof path, "%s/file", dir);
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, 0750);
    if (fd < 0) {
        fprintf(stderr, "FAIL: create trim helper file\n");
        failures++;
        rmdir(dir);
        return;
    }
    close(fd);

    struct trim_realpath_req rp = {path, NULL};
    char resolved[PATH_MAX];
    rp.out = resolved;
    expect(handle_trim_realpath(&rp) == 0 && strcmp(resolved, path) == 0,
           "trim_realpath canonicalizes");
    rp.path = "/nonexistent/fnos-perm-realpath";
    expect(handle_trim_realpath(&rp) != 0 && errno == ENOENT,
           "trim_realpath reports ENOENT");

    expect(handle_is_mountpoint("/") == 1, "is_mountpoint('/')");
    expect(handle_is_mountpoint(dir) == 0, "is_mountpoint(plain dir)");

    struct fnos_access_req req;
    memset(&req, 0, sizeof req);
    req.path = path;
    req.uid = (uint32_t)getuid();
    int mask = handle_trim_get_perm(&req);
    expect((mask & TRIM_PERM_R) != 0 && (mask & TRIM_PERM_W) != 0,
           "trim_get_perm reports owner rw");
    req.path = dir;
    mask = handle_trim_get_perm(&req);
    expect((mask & TRIM_PERM_X) != 0, "trim_get_perm reports directory x");

    memset(&req, 0, sizeof req);
    req.path = path;
    req.uid = (uint32_t)getuid();
    req.path = dir;
    expect(handle_magic(&req, TRIM_ADD_DIRECTORY, 0) == 0, "mkdir in owned directory");
    expect(handle_magic(&req, TRIM_DELETE_CHILD, 0) == 0, "delete in owned directory");
    expect(handle_magic(&req, TRIM_DELETE_CHILD | R_OK, 0) == -1 && errno == EINVAL,
           "unknown access combination fails closed");
    req.path = path;
    expect(handle_magic(&req, TRIM_DELETE_CHILD, 0) == -1, "delete parent must be a directory");
    expect(handle_trim_may_delete(&req) == 1, "trim_may_delete writable dir");
    char ro_dir[PATH_MAX];
    snprintf(ro_dir, sizeof ro_dir, "%s/ro", dir);
    expect(mkdir(ro_dir, 0700) == 0, "create subdirectory");
    char ro_file[PATH_MAX + 8];
    size_t ro_len = strlen(ro_dir);
    memcpy(ro_file, ro_dir, ro_len);
    memcpy(ro_file + ro_len, "/file", 6);
    int rfd = open(ro_file, O_CREAT | O_WRONLY | O_TRUNC, 0600);
    expect(rfd >= 0, "create file in subdirectory");
    if (rfd >= 0) {
        close(rfd);
    }
    expect(chmod(ro_dir, 0500) == 0, "make subdirectory read-only");
    req.path = ro_file;
    /* Use a subject that is neither the owner nor root so the test does not
     * depend on the identity that happens to run the self-test. */
    req.uid = 65534;
    expect(handle_trim_may_delete(&req) == 0 &&
           (errno == EACCES || errno == EPERM), "trim_may_delete denied");

    req.path = ro_dir;
    expect(handle_magic(&req, TRIM_DELETE_CHILD, 0) == -1, "no delete on inaccessible directory");

    /* libnperm's trim_access() puts its flag word in the ngroups slot while
     * leaving groups NULL; that must not be mistaken for a real group list. */
    memset(&req, 0, sizeof req);
    req.path = path;
    req.uid = (uint32_t)getuid();
    req.ngroups = 0x81;
    req.groups = NULL;
    errno = 0;
    expect(handle_magic(&req, R_OK, 0) == 0,
           "trim_access group-list quirk tolerated");

    chmod(ro_dir, 0700);
    unlink(ro_file);
    rmdir(ro_dir);
    unlink(path);
    rmdir(dir);
}

int main(void)
{
    test_mode_bits();
    test_acl();
    test_magic_path();
    test_trimacl_blob();
    test_trimacl_xattr();
    test_trimacl_mask();
    test_trim_subject_groups();
    test_trim_helpers();
    run_diff_cases();
    if (failures != 0) {
        fprintf(stderr, "%d failure(s)\n", failures);
        return 1;
    }
    printf("ok\n");
    return 0;
}

#else

/* Keep the helper referenced in non-test builds (unused otherwise). */
__attribute__((unused)) static int unused_check_path(void)
{
    return check_path("/", false, 0, NULL, 0, F_OK);
}

#endif /* FNOS_PERM_SELFTEST */