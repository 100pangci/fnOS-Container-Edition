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
 *   - stat/lstat the path, following symlinks unless AT_SYMLINK_NOFOLLOW;
 *   - parse system.posix_acl_access when present (owner, named user, group
 *     object, named groups, mask, other);
 *   - otherwise use the classic owner/group/other mode bits;
 *   - apply the usual root semantics for uid 0.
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
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/xattr.h>
#include <unistd.h>

/* (int)0xffffabae == -21586 */
#define FNOS_MAGIC_DIRFD ((unsigned int)0xffffabaeU)

#define COMPAT_LOG "/run/fnos-perm-access.log"
#define LOG_LIMIT 4000
#define MAX_GROUPS 256
#define MAX_ACL_BLOB (64 * 1024)
#define ACL_XATTR "system.posix_acl_access"

#define ACL_USER_OBJ 0x01
#define ACL_USER 0x02
#define ACL_GROUP_OBJ 0x04
#define ACL_GROUP 0x08
#define ACL_MASK 0x10
#define ACL_OTHER 0x20

struct fnos_access_req {
    const char *path;
    uint32_t flags;
    uint32_t uid;
    uint32_t ngroups;
    uint32_t pad;
    const uint32_t *groups;
};

typedef int (*faccessat_fn)(int, const char *, int, int);

static pthread_once_t init_once = PTHREAD_ONCE_INIT;
static faccessat_fn real_faccessat;
static int log_fd = -1;
static unsigned long log_count;

static void compat_init(void)
{
    /* Resolve libc first: dlsym may itself probe file permissions on some
     * libc versions, and the fallback path must already be usable. */
    real_faccessat = (faccessat_fn)dlsym(RTLD_NEXT, "faccessat");
    log_fd = open(COMPAT_LOG, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
}

static void compat_log(const char *fmt, ...)
{
    if (log_fd < 0) {
        return;
    }
    if (__sync_fetch_and_add(&log_count, 1) >= LOG_LIMIT) {
        return;
    }
    char buf[768];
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

/*
 * Evaluate a system.posix_acl_access blob for the subject.  Returns 0 and
 * writes the permission bits when an entry matches, -1 when the blob is
 * malformed or has no applicable entry (the caller then falls back to the
 * classic mode bits, which is what a normal kernel would effectively do when
 * no ACL is present).
 */
static int acl_permission(const unsigned char *acl, size_t len,
                          const struct stat *st, uint32_t uid,
                          const uint32_t *groups, uint32_t ngroups,
                          unsigned *perm_out)
{
    if (acl == NULL || len < 4 + 8 * 3 || (len - 4) % 8 != 0) {
        return -1;
    }
    if (le32(acl) != 2) {
        return -1;
    }
    size_t count = (len - 4) / 8;
    const unsigned char *entries = acl + 4;
    unsigned mask = 7;
    for (size_t i = 0; i < count; i++) {
        const unsigned char *e = entries + i * 8;
        if (le16(e) == ACL_MASK) {
            mask = le16(e + 2) & 7;
        }
    }
    if (uid == (uint32_t)st->st_uid) {
        for (size_t i = 0; i < count; i++) {
            const unsigned char *e = entries + i * 8;
            if (le16(e) == ACL_USER_OBJ) {
                *perm_out = le16(e + 2) & 7;
                return 0;
            }
        }
        return -1;
    }
    for (size_t i = 0; i < count; i++) {
        const unsigned char *e = entries + i * 8;
        if (le16(e) == ACL_USER && le32(e + 4) == uid) {
            *perm_out = (unsigned)(le16(e + 2) & 7) & mask;
            return 0;
        }
    }
    bool group_matched = false;
    unsigned group_perm = 0;
    for (size_t i = 0; i < count; i++) {
        const unsigned char *e = entries + i * 8;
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
        *perm_out = group_perm & mask;
        return 0;
    }
    for (size_t i = 0; i < count; i++) {
        const unsigned char *e = entries + i * 8;
        if (le16(e) == ACL_OTHER) {
            *perm_out = le16(e + 2) & 7;
            return 0;
        }
    }
    return -1;
}

static int check_access(const struct stat *st,
                        const unsigned char *acl, size_t acl_len, bool has_acl,
                        uint32_t uid, const uint32_t *groups, uint32_t ngroups,
                        int mode)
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
         * bit somewhere (directories are always searchable). */
        if ((want & 1) != 0 && !S_ISDIR(st->st_mode) &&
            (st->st_mode & 0111) == 0) {
            errno = EACCES;
            return -1;
        }
        return 0;
    }
    unsigned perm = 0;
    if (!has_acl ||
        acl_permission(acl, acl_len, st, uid, groups, ngroups, &perm) != 0) {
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

/* Returns 1 with a malloc()ed blob, 0 when the file has no access ACL, and
 * -1 with errno set on failure. */
static int load_acl(const char *path, bool nofollow,
                    unsigned char **out, size_t *out_len)
{
    ssize_t size = nofollow ? lgetxattr(path, ACL_XATTR, NULL, 0)
                            : getxattr(path, ACL_XATTR, NULL, 0);
    if (size < 0) {
        if (errno == ENODATA || errno == ENOTSUP) {
            return 0;
        }
        return -1;
    }
    if (size == 0 || (size_t)size > MAX_ACL_BLOB) {
        return 0;
    }
    unsigned char *buf = (unsigned char *)malloc((size_t)size);
    if (buf == NULL) {
        errno = ENOMEM;
        return -1;
    }
    ssize_t got = nofollow
                      ? lgetxattr(path, ACL_XATTR, buf, (size_t)size)
                      : getxattr(path, ACL_XATTR, buf, (size_t)size);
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
/* Magic-dirfd handler                                                       */
/* ------------------------------------------------------------------------- */

static int handle_magic(const struct fnos_access_req *req, int mode, int flags)
{
    if (req->path == NULL) {
        errno = EFAULT;
        return -1;
    }
    if ((mode & ~(R_OK | W_OK | X_OK)) != 0) {
        errno = EINVAL;
        return -1;
    }
    if (req->ngroups > MAX_GROUPS) {
        errno = EINVAL;
        return -1;
    }
    if (req->ngroups != 0 && req->groups == NULL) {
        errno = EFAULT;
        return -1;
    }

    bool nofollow = (flags & AT_SYMLINK_NOFOLLOW) != 0;
    struct stat st;
    if (fstatat(AT_FDCWD, req->path, &st, nofollow ? AT_SYMLINK_NOFOLLOW : 0) != 0) {
        return -1;
    }
    if (nofollow && S_ISLNK(st.st_mode)) {
        /* A symlink itself carries no meaningful permission bits; Linux
         * grants every access mode to it. */
        return 0;
    }

    if ((mode & W_OK) != 0) {
        /* Match access(2): a write check on a read-only filesystem fails with
         * EROFS before the DAC decision, for every subject including root. */
        struct statvfs vfs;
        if (statvfs(req->path, &vfs) == 0 && (vfs.f_flag & ST_RDONLY) != 0) {
            errno = EROFS;
            return -1;
        }
    }

    unsigned char *acl = NULL;
    size_t acl_len = 0;
    int acl_rc = load_acl(req->path, nofollow, &acl, &acl_len);
    if (acl_rc < 0) {
        return -1;
    }
    int rc = check_access(&st, acl, acl_len, acl_rc == 1,
                          req->uid, req->groups, req->ngroups, mode);
    int saved = errno;
    free(acl);
    errno = saved;
    return rc;
}

/* ------------------------------------------------------------------------- */
/* Interposition                                                             */
/* ------------------------------------------------------------------------- */

int faccessat(int dirfd, const char *pathname, int mode, int flags)
{
    pthread_once(&init_once, compat_init);
    if ((unsigned int)dirfd != FNOS_MAGIC_DIRFD || pathname == NULL) {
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
    compat_log("faccessat-MAGIC path=%s mode=%d uid=%u ngroups=%u reqflags=%u "
               "flags=%d rc=%d errno=%d groups=%u,%u,%u,%u",
               req->path ? req->path : "(null)", mode, req->uid, req->ngroups,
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
    expect(check_access(&st, NULL, 0, false, 1000, owner_groups, 1, R_OK | W_OK) == 0,
           "owner read/write allowed");
    expect(check_access(&st, NULL, 0, false, 1000, owner_groups, 1, X_OK) != 0,
           "owner execute denied");

    uint32_t member_groups[1] = {1001};
    expect(check_access(&st, NULL, 0, false, 2000, member_groups, 1, R_OK) == 0,
           "group read allowed");
    expect(check_access(&st, NULL, 0, false, 2000, member_groups, 1, W_OK) != 0,
           "group write denied");

    uint32_t other_groups[1] = {3000};
    expect(check_access(&st, NULL, 0, false, 2000, other_groups, 1, R_OK) != 0,
           "other read denied on 0640");
    expect(check_access(&st, NULL, 0, false, 2000, other_groups, 1, F_OK) == 0,
           "existence check always allowed");

    st.st_mode = S_IFREG | 0600;
    expect(check_access(&st, NULL, 0, false, 0, NULL, 0, R_OK | W_OK) == 0,
           "root read/write allowed");
    expect(check_access(&st, NULL, 0, false, 0, NULL, 0, X_OK) != 0,
           "root execute denied without x bits");
    st.st_mode = S_IFDIR | 0700;
    expect(check_access(&st, NULL, 0, false, 0, NULL, 0, X_OK) == 0,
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

    expect(check_access(&st, acl, sizeof(acl), true, 2000, groups, 1, R_OK) == 0,
           "acl named user read allowed");
    expect(check_access(&st, acl, sizeof(acl), true, 2000, groups, 1, W_OK) != 0,
           "acl named user write denied by mask");
    expect(check_access(&st, acl, sizeof(acl), true, 2000, groups, 1, X_OK) != 0,
           "acl named user has no execute");

    uint32_t member[1] = {1001};
    expect(check_access(&st, acl, sizeof(acl), true, 3000, member, 1, R_OK) == 0,
           "acl named group read allowed");
    expect(check_access(&st, acl, sizeof(acl), true, 3000, member, 1, W_OK) != 0,
           "acl named group write denied by mask");
    expect(check_access(&st, acl, sizeof(acl), true, 3000, member, 1, X_OK) != 0,
           "acl named group execute denied by mask");

    uint32_t outsider[1] = {4000};
    expect(check_access(&st, acl, sizeof(acl), true, 3000, outsider, 1, R_OK) != 0,
           "acl other denied");

    expect(check_access(&st, acl, sizeof(acl), true, 1000, groups, 1, R_OK | W_OK) == 0,
           "acl owner read/write allowed");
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

    struct stat st;
    expect(lstat(tmpl, &st) == 0, "stat temporary file");
    unlink(tmpl);
}

int main(void)
{
    test_mode_bits();
    test_acl();
    test_magic_path();
    if (failures != 0) {
        fprintf(stderr, "%d failure(s)\n", failures);
        return 1;
    }
    printf("ok\n");
    return 0;
}

#endif /* FNOS_PERM_SELFTEST */
