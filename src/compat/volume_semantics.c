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

static pthread_once_t init_once = PTHREAD_ONCE_INIT;
static int log_fd = -1;
static unsigned long log_count;

typedef int (*unlinkat_fn)(int, const char *, int);
typedef long (*syscall_fn)(long, ...);
typedef int (*setxattr_fn)(const char *, const char *, const void *, size_t, int);
typedef int (*lsetxattr_fn)(const char *, const char *, const void *, size_t, int);
typedef int (*fsetxattr_fn)(int, const char *, const void *, size_t, int);

static unlinkat_fn real_unlinkat;
static syscall_fn real_syscall;
static setxattr_fn real_setxattr;
static lsetxattr_fn real_lsetxattr;
static fsetxattr_fn real_fsetxattr;

static void compat_init(void)
{
    real_unlinkat = (unlinkat_fn)dlsym(RTLD_NEXT, "unlinkat");
    real_syscall = (syscall_fn)dlsym(RTLD_NEXT, "syscall");
    real_setxattr = (setxattr_fn)dlsym(RTLD_NEXT, "setxattr");
    real_lsetxattr = (lsetxattr_fn)dlsym(RTLD_NEXT, "lsetxattr");
    real_fsetxattr = (fsetxattr_fn)dlsym(RTLD_NEXT, "fsetxattr");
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
    char trashdir[PATH_MAX];
    const char *rel;        /* path below "/volNN/UID/" */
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
    if (snprintf(out->base, sizeof(out->base), "/vol%u/%u", vol, uid) >= (int)sizeof(out->base)) {
        return -1;
    }
    if (snprintf(out->trashdir, sizeof(out->trashdir), "%s/.@#local/trash", out->base) >=
        (int)sizeof(out->trashdir)) {
        return -1;
    }
    out->rel = rel;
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
        switch (tag) {
        case ACL_USER:
        case ACL_GROUP:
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

static int ensure_trash_dir(const struct vol_path *vp)
{
    char local[PATH_MAX];
    if (snprintf(local, sizeof(local), "%s/.@#local", vp->base) >= (int)sizeof(local)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    bool created = false;
    if (mkdir(local, 0700) == 0) {
        created = true;
        compat_log("trash: created %s", local);
    } else if (errno != EEXIST) {
        return -1;
    }
    struct stat st;
    if (lstat(local, &st) != 0) {
        return -1;
    }
    if (!S_ISDIR(st.st_mode)) {
        errno = ENOTDIR;
        return -1;
    }
    if (created) {
        (void)chown(local, vp->uid, (gid_t)-1);
    }
    created = false;
    if (mkdir(vp->trashdir, 0700) == 0) {
        created = true;
        compat_log("trash: created %s", vp->trashdir);
    } else if (errno != EEXIST) {
        return -1;
    }
    if (lstat(vp->trashdir, &st) != 0) {
        return -1;
    }
    if (!S_ISDIR(st.st_mode)) {
        errno = ENOTDIR;
        return -1;
    }
    if (created) {
        (void)chown(vp->trashdir, vp->uid, (gid_t)-1);
    }
    return 0;
}

static const char *path_basename(const char *path)
{
    const char *slash = strrchr(path, '/');
    return slash ? slash + 1 : path;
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

static void trash_append_index(const struct vol_path *vp, const char *entry,
                               const char *original)
{
    char index[PATH_MAX];
    if (snprintf(index, sizeof(index), "%s/.@#local/trash-index.jsonl", vp->base) >=
        (int)sizeof(index)) {
        return;
    }
    char entry_esc[512];
    char original_esc[PATH_MAX + 64];
    if (json_escape(entry, entry_esc, sizeof(entry_esc)) != 0 ||
        json_escape(original, original_esc, sizeof(original_esc)) != 0) {
        return;
    }
    int fd = open(index, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (fd < 0) {
        return;
    }
    char line[PATH_MAX + 768];
    int n = snprintf(line, sizeof(line),
                     "{\"entry\":\"%s\",\"original\":\"%s\",\"time\":%ld}\n",
                     entry_esc, original_esc, (long)time(NULL));
    if (n > 0 && n < (int)sizeof(line)) {
        ssize_t ignored = write(fd, line, (size_t)n);
        (void)ignored;
    }
    close(fd);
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
    struct stat st;
    if (lstat(absolute, &st) != 0) {
        return -1;
    }
    if (ensure_trash_dir(&vp) != 0) {
        return -1;
    }
    const char *base = path_basename(vp.rel);
    if (*base == '\0' || strcmp(base, ".") == 0 || strcmp(base, "..") == 0) {
        errno = EINVAL;
        return -1;
    }
    char dest[PATH_MAX];
    for (int i = 0; i < TRASH_SUFFIX_MAX; i++) {
        if (i == 0) {
            if (snprintf(dest, sizeof(dest), "%s/%s", vp.trashdir, base) >= (int)sizeof(dest)) {
                errno = ENAMETOOLONG;
                return -1;
            }
        } else {
            if (snprintf(dest, sizeof(dest), "%s/%s.%d", vp.trashdir, base, i) >=
                (int)sizeof(dest)) {
                errno = ENAMETOOLONG;
                return -1;
            }
        }
        struct stat dst_st;
        if (lstat(dest, &dst_st) == 0) {
            continue;
        }
        if (errno != ENOENT) {
            return -1;
        }
        if (renameat2(AT_FDCWD, absolute, AT_FDCWD, dest, RENAME_NOREPLACE) == 0) {
            compat_log("trash: %s -> %s", absolute, dest);
            trash_append_index(&vp, dest + strlen(vp.trashdir) + 1, absolute);
            return 0;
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
        return -1;
    }
    errno = EEXIST;
    return -1;
}

/* Remove a directory tree without following symlinks. */
static int purge_dir_at(int parent_fd, const char *name)
{
    int fd = openat(parent_fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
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
        if (S_ISDIR(st.st_mode)) {
            if (purge_dir_at(fd, ent->d_name) != 0) {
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

static int purge_path(const char *path, bool is_dir)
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
    if (!is_dir) {
        if (unlink(absolute) == 0) {
            compat_log("purge: file %s", absolute);
            return 0;
        }
        return -1;
    }
    /*
     * Split into parent + final component so the final openat uses
     * O_NOFOLLOW.  The parent itself is resolved by the kernel; callers have
     * already validated permissions.
     */
    char parent[PATH_MAX];
    if (strlen(absolute) >= sizeof(parent)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    strcpy(parent, absolute);
    char *slash = strrchr(parent, '/');
    if (slash == NULL || slash == parent) {
        errno = EINVAL;
        return -1;
    }
    const char *name = slash + 1;
    if (*name == '\0' || strcmp(name, ".") == 0 || strcmp(name, "..") == 0) {
        errno = EINVAL;
        return -1;
    }
    *slash = '\0';
    int pfd = open(parent, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (pfd < 0) {
        return -1;
    }
    int rc = purge_dir_at(pfd, name);
    int saved = errno;
    close(pfd);
    errno = saved;
    if (rc == 0) {
        compat_log("purge: dir %s", absolute);
    }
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

long syscall(long number, ...)
{
    pthread_once(&init_once, compat_init);
    va_list ap;
    va_start(ap, number);
    unsigned long a1 = va_arg(ap, unsigned long);
    unsigned long a2 = va_arg(ap, unsigned long);
    unsigned long a3 = va_arg(ap, unsigned long);
    unsigned long a4 = va_arg(ap, unsigned long);
    unsigned long a5 = va_arg(ap, unsigned long);
    unsigned long a6 = va_arg(ap, unsigned long);
    va_end(ap);
    if (number == SYS_unlinkat && (long)a1 < -100) {
        int rc = handle_magic((long)a1, (const char *)a2, (int)a3);
        if (rc != -2) {
            compat_log("syscall unlinkat magic=%ld path=%s rc=%d errno=%d", (long)a1,
                       (const char *)a2 ? (const char *)a2 : "(null)", rc, errno);
            return rc;
        }
    }
    if (real_syscall == NULL) {
        errno = ENOSYS;
        return -1;
    }
    return real_syscall(number, a1, a2, a3, a4, a5, a6);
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
    test_acl();
    if (failures != 0) {
        fprintf(stderr, "%d failure(s)\n", failures);
        return 1;
    }
    printf("ok\n");
    return 0;
}

#endif /* FNOS_SEMANTICS_TEST */