#define _GNU_SOURCE
#include "binding.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define NAME "schemii-owner-v1"
#define MAIN "/schemii-owner"
#define DATABASE "database.sqlite3"
#define SOURCE                                                                                     \
    "2026-12-07 14:18:39 c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56alt1"

typedef struct {
    scratch_op token;
    int owns_token, bound, opened, live, closing, failed, directory, database;
    char path[PATH_MAX];
} Operation;

static _Thread_local Operation op;
/* Keep a failed cleanup fenced even if the host returns its reservation.
 * Calls into scratch never call back into this lifecycle lock. */
static pthread_mutex_t lifecycle = PTHREAD_MUTEX_INITIALIZER;
static int accepting;
static unsigned active, closing;
static sqlite3_vfs binding;
static sqlite3_vfs *driver;

int owner_status(void) { return op.failed ? op.failed : scratch_status_v1(op.token); }

int owner_begin(scratch_op *token) {
    if (op.token)
        return SQLITE_BUSY;
    pthread_mutex_lock(&lifecycle);
    if (!accepting) {
        pthread_mutex_unlock(&lifecycle);
        return SQLITE_BUSY;
    }
    if (closing) {
        pthread_mutex_unlock(&lifecycle);
        return SQLITE_LOCKED;
    }
    int own = *token == 0;
    int rc = own ? scratch_begin_v1(0, token) : scratch_status_v1(*token);
    if (rc == SQLITE_OK) {
        op = (Operation){.token = *token, .owns_token = own};
        ++active;
    }
    pthread_mutex_unlock(&lifecycle);
    return rc;
}

/* sqlite3_close_v2 can release the GIL and return with statements still
 * alive. Stop admission until every overlapping close has been witnessed.
 * Never hold the mutex across SQLite or a Python callback. */
int owner_prepare_close(void) {
    if (!op.token || op.closing)
        return SQLITE_MISUSE;
    pthread_mutex_lock(&lifecycle);
    op.closing = 1;
    ++closing;
    pthread_mutex_unlock(&lifecycle);
    return op.bound && !op.live ? SQLITE_IOERR_CLOSE : SQLITE_OK;
}

void owner_fence(void) {
    /* Cleanup failed. Keep the operation live and require process retirement,
     * even if a deferred SQLite close eventually releases its last handle. */
    pthread_mutex_lock(&lifecycle);
    accepting = 0;
    op.failed = SQLITE_IOERR_CLOSE;
    pthread_mutex_unlock(&lifecycle);
}

int owner_finish(void) {
    if (!op.token || op.live || op.failed)
        return SQLITE_BUSY;
    int rc = op.owns_token ? scratch_end_v1(op.token) : SQLITE_OK;
    if (rc == SQLITE_OK) {
        pthread_mutex_lock(&lifecycle);
        if (op.closing)
            --closing;
        op = (Operation){0};
        --active;
        pthread_mutex_unlock(&lifecycle);
    }
    return rc;
}

static int same(const struct stat *a, const struct stat *b) {
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

/* The host holds both descriptors, the generation proof and exclusive custody.
 * Never duplicate, reopen through procfs, or close a database anchor. A close
 * on this inode can drop every SQLite POSIX lock held by this process. */
static int current(void) {
    struct stat folder, anchor, entry, absolute;
    if (!op.bound || fstat(op.directory, &folder) || fstat(op.database, &anchor) ||
        folder.st_mode != (S_IFDIR | 0700) || anchor.st_mode != (S_IFREG | 0600) ||
        folder.st_uid != geteuid() || anchor.st_uid != geteuid() || anchor.st_nlink != 1 ||
        folder.st_dev != anchor.st_dev ||
        fstatat(op.directory, DATABASE, &entry, AT_SYMLINK_NOFOLLOW) || lstat(op.path, &absolute))
        return 0;
    return same(&anchor, &entry) && same(&anchor, &absolute);
}

static int absent(const char *suffix) {
    char name[64];
    struct stat st;
    snprintf(name, sizeof(name), DATABASE "%s", suffix);
    return fstatat(op.directory, name, &st, AT_SYMLINK_NOFOLLOW) == -1 && errno == ENOENT;
}

static int clean(void) {
    return current() && absent("-journal") && absent("-wal") && absent("-shm");
}

int owner_bind(int directory, int database) {
    if (op.bound || owner_status() != SQLITE_OK)
        return SQLITE_MISUSE;
    char fd[64];
    snprintf(fd, sizeof(fd), "/proc/self/fd/%d", directory);
    ssize_t n = readlink(fd, op.path, sizeof(op.path));
    if (n <= 0 || op.path[0] != '/' || n > driver->mxPathname - (int)sizeof("/" DATABASE))
        return SQLITE_CANTOPEN;
    op.path[n] = 0;
    struct stat a, b;
    if (fstat(directory, &a) || lstat(op.path, &b) || !same(&a, &b))
        return SQLITE_CANTOPEN;
    memcpy(op.path + n, "/" DATABASE, sizeof("/" DATABASE));
    op.directory = directory;
    op.database = database;
    op.bound = 1;
    if (!clean()) {
        op.bound = 0;
        return SQLITE_CANTOPEN;
    }
    return SQLITE_OK;
}

/* Keep unix's inode registry, lock protocol and deferred-close list intact.
 * No shared-memory, mmap or writable methods are offered by this read VFS. */
typedef struct {
    sqlite3_file base;
    sqlite3_file *unix_file;
    scratch_op token;
} Main;

static sqlite3_file *inner(sqlite3_file *f) { return ((Main *)f)->unix_file; }

static int close_main(sqlite3_file *f) {
    sqlite3_file *file = inner(f);
    int rc = file->pMethods->xClose(file);
    sqlite3_free(file);
    f->pMethods = NULL;
    if (((Main *)f)->token != op.token)
        return SQLITE_IOERR_CLOSE;
    if (rc != SQLITE_OK)
        op.failed = rc;
    op.live = 0;
    return rc;
}

static int read_main(sqlite3_file *f, void *buf, int size, sqlite3_int64 offset) {
    return inner(f)->pMethods->xRead(inner(f), buf, size, offset);
}
static int size_main(sqlite3_file *f, sqlite3_int64 *size) {
    return inner(f)->pMethods->xFileSize(inner(f), size);
}
static int lock_main(sqlite3_file *f, int lock) {
    if (lock > SQLITE_LOCK_SHARED)
        return SQLITE_READONLY;
    return inner(f)->pMethods->xLock(inner(f), lock);
}
static int unlock_main(sqlite3_file *f, int lock) {
    return inner(f)->pMethods->xUnlock(inner(f), lock);
}
static int reserved_main(sqlite3_file *f, int *out) {
    return inner(f)->pMethods->xCheckReservedLock(inner(f), out);
}
static int control_main(sqlite3_file *f, int code, void *arg) {
    if (code != SQLITE_FCNTL_HAS_MOVED && code != SQLITE_FCNTL_LOCKSTATE)
        return SQLITE_NOTFOUND;
    return inner(f)->pMethods->xFileControl(inner(f), code, arg);
}
static int sector_main(sqlite3_file *f) { return inner(f)->pMethods->xSectorSize(inner(f)); }
static int characteristics(sqlite3_file *f) {
    return inner(f)->pMethods->xDeviceCharacteristics(inner(f)) & ~SQLITE_IOCAP_IMMUTABLE;
}
static int readonly_write(sqlite3_file *f, const void *p, int n, sqlite3_int64 off) {
    (void)f;
    (void)p;
    (void)n;
    (void)off;
    return SQLITE_READONLY;
}
static int readonly_truncate(sqlite3_file *f, sqlite3_int64 n) {
    (void)f;
    (void)n;
    return SQLITE_READONLY;
}
static int readonly_sync(sqlite3_file *f, int flags) {
    (void)f;
    (void)flags;
    return SQLITE_READONLY;
}

static const sqlite3_io_methods methods = {.iVersion = 1,
                                           .xClose = close_main,
                                           .xRead = read_main,
                                           .xWrite = readonly_write,
                                           .xTruncate = readonly_truncate,
                                           .xSync = readonly_sync,
                                           .xFileSize = size_main,
                                           .xLock = lock_main,
                                           .xUnlock = unlock_main,
                                           .xCheckReservedLock = reserved_main,
                                           .xFileControl = control_main,
                                           .xSectorSize = sector_main,
                                           .xDeviceCharacteristics = characteristics};

static int fixed_uri(const char *path) {
    const char *keys[] = {"mode", "cache", "vfs"};
    const char *values[] = {"ro", "private", NAME};
    for (int i = 0; i < 3; i++) {
        const char *key = sqlite3_uri_key(path, i);
        if (!key || strcmp(key, keys[i]) || strcmp(sqlite3_uri_parameter(path, key), values[i]))
            return 0;
    }
    return !sqlite3_uri_key(path, 3);
}

static int open_file(sqlite3_vfs *v, const char *name, sqlite3_file *f, int flags, int *out) {
    (void)v;
    f->pMethods = NULL;
    int rc = owner_status();
    if (rc != SQLITE_OK)
        return SQLITE_CANTOPEN;
    if (!name)
        return scratch_open_v1(op.token, name, f, flags, out);

    if (flags != (SQLITE_OPEN_MAIN_DB | SQLITE_OPEN_READONLY | SQLITE_OPEN_URI) || op.opened ||
        !clean() || strcmp(name, op.path) || !fixed_uri(name))
        return SQLITE_CANTOPEN;
    op.opened = 1;
    sqlite3_file *file = sqlite3_malloc(driver->szOsFile);
    if (!file)
        return SQLITE_NOMEM;
    memset(file, 0, driver->szOsFile);
    int actual = 0, moved = 1;
    rc = driver->xOpen(driver, name, file, flags, &actual);
    if (rc == SQLITE_OK &&
        (!(actual & SQLITE_OPEN_READONLY) || !clean() ||
         file->pMethods->xFileControl(file, SQLITE_FCNTL_HAS_MOVED, &moved) || moved))
        rc = SQLITE_CANTOPEN;
    if (rc != SQLITE_OK) {
        if (file->pMethods && file->pMethods->xClose(file))
            op.failed = SQLITE_IOERR_CLOSE;
        sqlite3_free(file);
        return rc;
    }
    if (out)
        *out = actual;
    *(Main *)f = (Main){.base = {&methods}, .unix_file = file, .token = op.token};
    op.live = 1;
    return SQLITE_OK;
}

static int full_name(sqlite3_vfs *v, const char *name, int size, char *out) {
    (void)v;
    if (strcmp(name, MAIN) || !op.bound || size <= (int)strlen(op.path))
        return SQLITE_CANTOPEN;
    memcpy(out, op.path, strlen(op.path) + 1);
    return SQLITE_OK;
}

static int exists(sqlite3_vfs *v, const char *name, int flag, int *out) {
    (void)v;
    *out = 0;
    if (flag != SQLITE_ACCESS_EXISTS || !current())
        return SQLITE_IOERR_ACCESS;
    size_t n = strlen(op.path);
    if (strncmp(name, op.path, n) || (strcmp(name + n, "-journal") && strcmp(name + n, "-wal")) ||
        !absent(name + n))
        return SQLITE_IOERR_ACCESS;
    return SQLITE_OK;
}

static void *deny_extension(sqlite3_vfs *v, const char *name) {
    (void)v;
    (void)name;
    return NULL;
}

static void extension_error(sqlite3_vfs *v, int size, char *out) {
    (void)v;
    sqlite3_snprintf(size, out, "Extensions disabled");
}

static int no_delete(sqlite3_vfs *v, const char *name, int sync) {
    (void)v;
    (void)name;
    (void)sync;
    return SQLITE_READONLY;
}

static int register_binding(int home, scratch_registrar registrar) {
    if (sqlite3_vfs_find(NAME))
        return SQLITE_BUSY;
    driver = sqlite3_vfs_find("unix");
    if (!driver || driver != sqlite3_vfs_find(NULL) || driver->iVersion < 2 ||
        driver->mxPathname <= 0 || driver->mxPathname >= PATH_MAX ||
        strcmp(SQLITE_SOURCE_ID, SOURCE) || strcmp(sqlite3_sourceid(), SOURCE) ||
        registrar != sqlite3_vfs_register)
        return SQLITE_CANTOPEN;
    binding = *driver;
    binding.zName = NAME;
    binding.iVersion = 2;
    binding.pNext = NULL;
    binding.szOsFile = scratch_file_bytes_v1();
    if (binding.szOsFile < (int)sizeof(Main))
        binding.szOsFile = sizeof(Main);
    binding.xOpen = open_file;
    binding.xFullPathname = full_name;
    binding.xAccess = exists;
    binding.xDelete = no_delete;
    binding.xDlOpen = deny_extension;
    binding.xDlError = extension_error;
    binding.xDlSym = NULL;
    binding.xDlClose = NULL;
    return scratch_register_v1(SCRATCH_ABI_V1, home, &binding, registrar);
}

int schemii_vfs_register_v1(int home, scratch_registrar registrar) {
    pthread_mutex_lock(&lifecycle);
    int rc = register_binding(home, registrar);
    if (rc == SQLITE_OK)
        accepting = 1;
    pthread_mutex_unlock(&lifecycle);
    return rc;
}

int schemii_vfs_stop_v1(void) {
    pthread_mutex_lock(&lifecycle);
    accepting = 0;
    int rc = active ? SQLITE_BUSY : scratch_stop_v1();
    pthread_mutex_unlock(&lifecycle);
    return rc;
}
