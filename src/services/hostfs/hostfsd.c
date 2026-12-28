// FUSE server for a host directory on a /dev/fuse descriptor
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <unistd.h>

#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/fuse.h>
#include <linux/seccomp.h>

#include "../fuse-wire/fuse_wire.h"

// command line settings
struct config {
    int fd;
    const char *root;
    uint32_t uid;
    uint32_t gid;
    uint32_t file_mode;
    uint32_t dir_mode;
    int foreground;
    const char *log_path;
};

static struct config g_cfg = {
    .fd = -1,
    .root = NULL,
    .uid = 1023,
    .gid = 1023,
    .file_mode = 0664,
    .dir_mode = 0775,
    .foreground = 0,
    .log_path = NULL,
};

static int g_fuse_fd = -1;
static FILE *g_log = NULL;
static volatile sig_atomic_t g_destroy_requested = 0;

#define RHIZO_FUSE_MINOR 31

#define MAX_WRITE_SIZE (128u * 1024u)
#define IN_BUF_SIZE ((MAX_WRITE_SIZE + 4096u) > FUSE_MIN_READ_BUFFER \
                         ? (MAX_WRITE_SIZE + 4096u) \
                         : FUSE_MIN_READ_BUFFER)
#define MAX_DIR_BUF (64u * 1024u)
#define NAME_MAX_LEN 255

static _Alignas(8) uint8_t g_inbuf[IN_BUF_SIZE];

static pthread_mutex_t g_log_lock = PTHREAD_MUTEX_INITIALIZER;

// write a log line
static void logf_line(const char *fmt, va_list ap) {
    FILE *out = g_log ? g_log : stderr;
    pthread_mutex_lock(&g_log_lock);
    fputs("[rhizo-hostfsd] ", out);
    vfprintf(out, fmt, ap);
    fputc('\n', out);
    fflush(out);
    pthread_mutex_unlock(&g_log_lock);
}

// call logf_line with fmt
static void rz_log(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    logf_line(fmt, ap);
    va_end(ap);
}

static void logf_err(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    logf_line(fmt, ap);
    va_end(ap);
}

// inode table entry
struct inode {
    uint64_t nodeid;
    dev_t dev;
    ino_t ino;
    uint64_t refcount;
    int path_fd;
    int is_dir;
    struct inode *hash_next;
    struct inode *nodeid_next;
};

#define INODE_HASH_SIZE 1024
static struct inode *g_hash[INODE_HASH_SIZE];

static struct inode *g_nodeid_hash[INODE_HASH_SIZE];
static uint64_t g_next_nodeid = FUSE_ROOT_ID + 1;
static uint32_t g_inodes_live = 0;

static struct inode *g_root = NULL;

#define FD_TRANSIENT_RESERVE 16u
#define MAX_HANDLES_CEILING 1024u
#define MAX_INODES_CEILING 65536u

static uint32_t g_max_handles = 64;
static uint32_t g_max_inodes = 256;

// size the handle and inode tables from RLIMIT_NOFILE
static void budget_init(void) {
    struct rlimit rl;
    uint64_t soft = 1024;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0) {
        soft = (rl.rlim_cur == RLIM_INFINITY) ? (uint64_t)1 << 20 : (uint64_t)rl.rlim_cur;
    }
    uint64_t budget = soft > FD_TRANSIENT_RESERVE ? soft - FD_TRANSIENT_RESERVE : 8;

    uint64_t handles = budget / 4;
    if (handles < 8) handles = 8;
    if (handles > MAX_HANDLES_CEILING) handles = MAX_HANDLES_CEILING;
    g_max_handles = (uint32_t)handles;

    uint64_t inodes = budget > handles ? budget - handles : 16;
    if (inodes < 16) inodes = 16;
    if (inodes > MAX_INODES_CEILING) inodes = MAX_INODES_CEILING;
    g_max_inodes = (uint32_t)inodes;
}

// raise RLIMIT_NOFILE rlim_cur to rlim_max
static void raise_nofile(void) {
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) != 0) return;
    if (rl.rlim_cur == rl.rlim_max) return;
    rlim_t was = rl.rlim_cur;
    rl.rlim_cur = rl.rlim_max;
    if (setrlimit(RLIMIT_NOFILE, &rl) == 0) {
        rz_log("raised RLIMIT_NOFILE from %ju to rlim_max %ju",
             (uintmax_t)was, (uintmax_t)rl.rlim_max);
    }
}

// return the hash bucket of a device and inode
static unsigned inode_hash_idx(dev_t dev, ino_t ino) {
    uint64_t h = (uint64_t)dev * 1099511628211ULL + (uint64_t)ino;
    h ^= h >> 33;
    return (unsigned)(h % INODE_HASH_SIZE);
}

// find an inode in the device and inode hash, or NULL
static struct inode *inode_hash_find(dev_t dev, ino_t ino) {
    unsigned idx = inode_hash_idx(dev, ino);
    for (struct inode *n = g_hash[idx]; n; n = n->hash_next) {
        if (n->dev == dev && n->ino == ino) return n;
    }
    return NULL;
}

// add an inode to the device and inode hash
static void inode_hash_insert(struct inode *n) {
    unsigned idx = inode_hash_idx(n->dev, n->ino);
    n->hash_next = g_hash[idx];
    g_hash[idx] = n;
}

// remove an inode from the device and inode hash
static void inode_hash_remove(struct inode *n) {
    unsigned idx = inode_hash_idx(n->dev, n->ino);
    struct inode **pp = &g_hash[idx];
    while (*pp) {
        if (*pp == n) { *pp = n->hash_next; return; }
        pp = &(*pp)->hash_next;
    }
}

// return the hash bucket of a node id
static unsigned nodeid_hash_idx(uint64_t nodeid) {
    uint64_t h = nodeid * 1099511628211ULL;
    h ^= h >> 29;
    return (unsigned)(h % INODE_HASH_SIZE);
}

// add an inode to the node id hash
static void nodeid_hash_insert(struct inode *n) {
    unsigned idx = nodeid_hash_idx(n->nodeid);
    n->nodeid_next = g_nodeid_hash[idx];
    g_nodeid_hash[idx] = n;
}

// remove an inode from the node id hash
static void nodeid_hash_remove(struct inode *n) {
    unsigned idx = nodeid_hash_idx(n->nodeid);
    struct inode **pp = &g_nodeid_hash[idx];
    while (*pp) {
        if (*pp == n) { *pp = n->nodeid_next; return; }
        pp = &(*pp)->nodeid_next;
    }
}

// find an inode by node id, or NULL
static struct inode *inode_get(uint64_t nodeid) {
    if (nodeid == 0) return NULL;
    for (struct inode *n = g_nodeid_hash[nodeid_hash_idx(nodeid)]; n; n = n->nodeid_next) {
        if (n->nodeid == nodeid) return n;
    }
    return NULL;
}

// add an O_PATH fd to the inode table
static struct inode *inode_register(dev_t dev, ino_t ino, int path_fd, int is_dir, int *err) {
    struct inode *existing = inode_hash_find(dev, ino);
    if (existing) {
        close(path_fd);
        existing->refcount++;
        return existing;
    }
    if (g_inodes_live >= g_max_inodes) {
        close(path_fd);
        *err = EMFILE;
        return NULL;
    }
    struct inode *n = calloc(1, sizeof(*n));
    if (!n) {
        close(path_fd);
        logf_err("calloc failed for an inode");
        *err = ENOMEM;
        return NULL;
    }
    n->nodeid = g_next_nodeid++;
    n->dev = dev;
    n->ino = ino;
    n->refcount = 1;
    n->path_fd = path_fd;
    n->is_dir = is_dir;
    inode_hash_insert(n);
    nodeid_hash_insert(n);
    g_inodes_live++;
    return n;
}

// drop n references to the inode
static void inode_forget(uint64_t nodeid, uint64_t n) {
    if (nodeid == FUSE_ROOT_ID) return;
    struct inode *ino = inode_get(nodeid);
    if (!ino) return;
    if (n >= ino->refcount) {
        inode_hash_remove(ino);
        nodeid_hash_remove(ino);
        if (ino->path_fd >= 0) close(ino->path_fd);
        free(ino);
        g_inodes_live--;
    } else {
        ino->refcount -= n;
    }
}

// open --root and create the root inode
static void inode_table_init(const char *root_path) {
    budget_init();
    int fd = open(root_path, O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        logf_err("failed to open --root %s (%s)", root_path, strerror(errno));
        exit(1);
    }
    struct stat st;
    if (fstatat(fd, "", &st, AT_EMPTY_PATH) < 0) {
        logf_err("failed to stat --root %s (%s)", root_path, strerror(errno));
        exit(1);
    }
    struct inode *n = calloc(1, sizeof(*n));
    if (!n) { logf_err("calloc failed"); exit(1); }
    n->nodeid = FUSE_ROOT_ID;
    n->dev = st.st_dev;
    n->ino = st.st_ino;
    n->refcount = 1;
    n->path_fd = fd;
    n->is_dir = 1;
    inode_hash_insert(n);
    nodeid_hash_insert(n);
    g_inodes_live = 1;
    g_next_nodeid = FUSE_ROOT_ID + 1;
    g_root = n;
}

// return whether name is a path component
static int name_ok(const char *name) {
    if (!name || name[0] == '\0') return 0;
    if (strchr(name, '/') != NULL) return 0;
    if (strcmp(name, ".") == 0) return 0;
    if (strcmp(name, "..") == 0) return 0;
    if (strlen(name) > NAME_MAX_LEN) return 0;
    return 1;
}

// format the /proc/self/fd path of fd
static void fd_procpath(int fd, char *buf, size_t buflen) {
    snprintf(buf, buflen, "/proc/self/fd/%d", fd);
}

// reopen a path descriptor through /proc with the given flags
static int reopen_via_procpath(int path_fd, int flags, mode_t mode) {
    char buf[64];
    fd_procpath(path_fd, buf, sizeof(buf));
    return open(buf, flags, mode);
}

// look up a name under a parent inode
static int resolve_and_register(struct inode *parent, const char *name,
                                 struct inode **out, struct stat *st_out) {
    if (!parent->is_dir) return ENOTDIR;
    if (!name_ok(name)) return ENOENT;

    int fd = openat(parent->path_fd, name, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return errno;

    struct stat st;
    if (fstatat(fd, "", &st, AT_EMPTY_PATH | AT_SYMLINK_NOFOLLOW) < 0) {
        int e = errno;
        close(fd);
        return e;
    }
    if (S_ISLNK(st.st_mode)) {
        close(fd);
        return ENOENT;
    }
    if (!S_ISREG(st.st_mode) && !S_ISDIR(st.st_mode)) {
        close(fd);
        return ENOENT;
    }

    int err = 0;
    struct inode *n = inode_register(st.st_dev, st.st_ino, fd, S_ISDIR(st.st_mode), &err);
    if (!n) return err;
    *out = n;
    *st_out = st;
    return 0;
}

// fill a fuse_attr from a stat
static void fill_fuse_attr(struct fuse_attr *a, const struct inode *n, const struct stat *st) {
    memset(a, 0, sizeof(*a));
    a->ino = n->nodeid;
    a->size = (uint64_t)st->st_size;
    a->blocks = (uint64_t)st->st_blocks;
    a->atime = (uint64_t)st->st_atim.tv_sec;
    a->atimensec = (uint32_t)st->st_atim.tv_nsec;
    a->mtime = (uint64_t)st->st_mtim.tv_sec;
    a->mtimensec = (uint32_t)st->st_mtim.tv_nsec;
    a->ctime = (uint64_t)st->st_ctim.tv_sec;
    a->ctimensec = (uint32_t)st->st_ctim.tv_nsec;
    uint32_t perm = (n->is_dir ? g_cfg.dir_mode : g_cfg.file_mode) & 07777;
    a->mode = (n->is_dir ? (uint32_t)S_IFDIR : (uint32_t)S_IFREG) | perm;
    a->nlink = (uint32_t)st->st_nlink;
    a->uid = g_cfg.uid;
    a->gid = g_cfg.gid;
    a->rdev = 0;
    a->blksize = (uint32_t)st->st_blksize;
    a->flags = 0;
}

// set the entry and attribute timeouts to zero
static void set_entry_times(struct fuse_entry_out *eo) {
    eo->entry_valid = 0;
    eo->entry_valid_nsec = 0;
    eo->attr_valid = 0;
    eo->attr_valid_nsec = 0;
}

static pthread_mutex_t g_fuse_write_lock = PTHREAD_MUTEX_INITIALIZER;

// write a reply to /dev/fuse
static void raw_reply(uint64_t unique, int32_t error, const void *data, uint32_t data_len) {
    struct iovec body = { .iov_base = (void *)data, .iov_len = data_len };

    pthread_mutex_lock(&g_fuse_write_lock);
    int rc = fuse_wire_reply(g_fuse_fd, unique, error, &body, data_len > 0 ? 1 : 0);
    int err = errno;
    pthread_mutex_unlock(&g_fuse_write_lock);

    if (rc == 0) return;
    if (err == ENOENT) {
        return;
    }
    logf_err("write(/dev/fuse) failed for unique=%" PRIu64 " (%s)", unique, strerror(err));
}

// reply with success and data
static void reply_ok(uint64_t unique, const void *data, uint32_t len) {
    raw_reply(unique, 0, data, len);
}

// reply with an error number
static void reply_err(uint64_t unique, int errnum) {
    raw_reply(unique, -errnum, NULL, 0);
}

enum handle_kind { HANDLE_FREE = 0, HANDLE_FILE, HANDLE_DIR };

#define DIR_OFF_RING 256

// open file or directory handle
struct handle {
    enum handle_kind kind;
    uint32_t gen;
    int fd;
    DIR *dirp;
    uint64_t *offs;
    uint32_t off_count;
    int32_t next_free;
    uint32_t inflight;
    int closing;
};

static pthread_mutex_t g_handle_lock = PTHREAD_MUTEX_INITIALIZER;

static struct handle *g_handles = NULL;
static uint32_t g_handles_cap = 0;
static uint32_t g_handles_used = 0;
static int32_t g_handle_free = -1;
static uint32_t g_next_gen = 1;

// allocate a handle of a kind
static struct handle *handle_alloc(enum handle_kind kind, uint64_t *fh_out) {
    pthread_mutex_lock(&g_handle_lock);
    int32_t idx;
    if (g_handle_free >= 0) {
        idx = g_handle_free;
        g_handle_free = g_handles[idx].next_free;
    } else {
        if (g_handles_used >= g_max_handles) { pthread_mutex_unlock(&g_handle_lock); return NULL; }
        if (g_handles_used == g_handles_cap) {
            uint32_t newcap = g_handles_cap ? g_handles_cap * 2 : 16;
            if (newcap > g_max_handles) newcap = g_max_handles;
            struct handle *grown = realloc(g_handles, (size_t)newcap * sizeof(*grown));
            if (!grown) { pthread_mutex_unlock(&g_handle_lock); return NULL; }
            memset(grown + g_handles_cap, 0, (size_t)(newcap - g_handles_cap) * sizeof(*grown));
            g_handles = grown;
            g_handles_cap = newcap;
        }
        idx = (int32_t)g_handles_used++;
    }
    struct handle *h = &g_handles[idx];
    h->kind = kind;
    h->gen = g_next_gen++;
    if (g_next_gen == 0) g_next_gen = 1;
    h->fd = -1;
    h->dirp = NULL;
    h->offs = NULL;
    h->off_count = 0;
    h->next_free = -1;
    h->inflight = 0;
    h->closing = 0;
    *fh_out = ((uint64_t)h->gen << 32) | (uint32_t)idx;
    pthread_mutex_unlock(&g_handle_lock);
    return h;
}

// return the handle for a file handle number
static struct handle *handle_get(uint64_t fh, enum handle_kind kind) {
    uint32_t idx = (uint32_t)(fh & 0xffffffffu);
    uint32_t gen = (uint32_t)(fh >> 32);
    pthread_mutex_lock(&g_handle_lock);
    if (idx >= g_handles_used) { pthread_mutex_unlock(&g_handle_lock); return NULL; }
    struct handle *h = &g_handles[idx];
    if (h->kind != kind || h->gen != gen) { pthread_mutex_unlock(&g_handle_lock); return NULL; }
    pthread_mutex_unlock(&g_handle_lock);
    return h;
}

// close the handle fd or DIR and free the handle slot
static void handle_put(uint64_t fh) {
    uint32_t idx = (uint32_t)(fh & 0xffffffffu);
    pthread_mutex_lock(&g_handle_lock);
    struct handle *h = &g_handles[idx];
    if (h->kind == HANDLE_FILE && h->fd >= 0) close(h->fd);
    if (h->kind == HANDLE_DIR && h->dirp) closedir(h->dirp);
    free(h->offs);
    h->kind = HANDLE_FREE;
    h->fd = -1;
    h->dirp = NULL;
    h->offs = NULL;
    h->off_count = 0;
    h->inflight = 0;
    h->closing = 0;
    h->next_free = g_handle_free;
    g_handle_free = (int32_t)idx;
    pthread_mutex_unlock(&g_handle_lock);
}

// return whether h->offs contains off
static int dir_off_issued(const struct handle *h, uint64_t off) {
    for (uint32_t i = 0; i < h->off_count; i++) {
        if (h->offs[i] == off) return 1;
    }
    return 0;
}

// record a directory offset in the ring
static void dir_off_record(struct handle *h, uint64_t off) {
    if (!h->offs) {
        h->offs = malloc(DIR_OFF_RING * sizeof(*h->offs));
        if (!h->offs) return;
    }
    if (h->off_count < DIR_OFF_RING) h->offs[h->off_count++] = off;
}

// reply to FUSE_INIT
static void op_init(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    struct fuse_init_in kin;
    memset(&kin, 0, sizeof(kin));
    memcpy(&kin, body, body_len < sizeof(kin) ? body_len : sizeof(kin));

    struct fuse_init_out out;
    memset(&out, 0, sizeof(out));

    if (kin.major != FUSE_KERNEL_VERSION) {
        out.major = FUSE_KERNEL_VERSION;
        out.minor = 0;
        reply_ok(in->unique, &out, sizeof(out));
        return;
    }

    uint32_t minor = kin.minor < RHIZO_FUSE_MINOR ? kin.minor : RHIZO_FUSE_MINOR;

    out.major = FUSE_KERNEL_VERSION;
    out.minor = minor;
    out.max_readahead = kin.max_readahead < (128u * 1024u) ? kin.max_readahead : (128u * 1024u);
    out.flags = 0;
    out.max_background = 0;
    out.congestion_threshold = 0;
    out.max_write = MAX_WRITE_SIZE;
    out.time_gran = 1;
    out.max_pages = 0;
    out.map_alignment = 0;
    out.flags2 = 0;

    rz_log("FUSE_INIT kernel major=%u minor=%u -> negotiated major=%u minor=%u max_write=%u",
         kin.major, kin.minor, out.major, out.minor, out.max_write);

    reply_ok(in->unique, &out, sizeof(out));
}

// reply to FUSE_DESTROY and set g_destroy_requested
static void op_destroy(const struct fuse_in_header *in) {
    rz_log("FUSE_DESTROY");
    reply_ok(in->unique, NULL, 0);
    g_destroy_requested = 1;
}

// resolve a name under a directory inode
static void op_lookup(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    const char *name = (const char *)body;
    if (body_len == 0 || memchr(name, '\0', body_len) == NULL) {
        reply_err(in->unique, EINVAL);
        return;
    }
    struct inode *parent = inode_get(in->nodeid);
    if (!parent) { reply_err(in->unique, ENOENT); return; }

    struct inode *child;
    struct stat st;
    int rc = resolve_and_register(parent, name, &child, &st);
    if (rc != 0) { reply_err(in->unique, rc); return; }

    struct fuse_entry_out eo;
    memset(&eo, 0, sizeof(eo));
    eo.nodeid = child->nodeid;
    eo.generation = 0;
    set_entry_times(&eo);
    fill_fuse_attr(&eo.attr, child, &st);
    reply_ok(in->unique, &eo, sizeof(eo));
}

// release lookups on an inode
static void op_forget(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    (void)in;
    if (body_len < sizeof(struct fuse_forget_in)) return;
    const struct fuse_forget_in *fi = (const struct fuse_forget_in *)body;
    inode_forget(in->nodeid, fi->nlookup);
}

// release lookups on a list of inodes
static void op_batch_forget(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    (void)in;
    if (body_len < sizeof(struct fuse_batch_forget_in)) return;
    const struct fuse_batch_forget_in *bf = (const struct fuse_batch_forget_in *)body;
    const uint8_t *p = body + sizeof(*bf);
    uint32_t remaining = body_len - (uint32_t)sizeof(*bf);
    for (uint32_t i = 0; i < bf->count && remaining >= sizeof(struct fuse_forget_one); i++) {
        const struct fuse_forget_one *fo = (const struct fuse_forget_one *)p;
        inode_forget(fo->nodeid, fo->nlookup);
        p += sizeof(*fo);
        remaining -= (uint32_t)sizeof(*fo);
    }
}

// fill an attribute reply from the inode
static int do_getattr(struct inode *n, struct fuse_attr_out *out) {
    struct stat st;
    if (fstatat(n->path_fd, "", &st, AT_EMPTY_PATH | AT_SYMLINK_NOFOLLOW) < 0) return errno;
    memset(out, 0, sizeof(*out));
    out->attr_valid = 0;
    out->attr_valid_nsec = 0;
    fill_fuse_attr(&out->attr, n, &st);
    return 0;
}

// reply with the inode attributes
static void op_getattr(const struct fuse_in_header *in) {
    struct inode *n = inode_get(in->nodeid);
    if (!n) { reply_err(in->unique, ENOENT); return; }
    struct fuse_attr_out out;
    int rc = do_getattr(n, &out);
    if (rc != 0) { reply_err(in->unique, rc); return; }
    reply_ok(in->unique, &out, sizeof(out));
}

// set the attributes of an inode
static void op_setattr(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_setattr_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_setattr_in *sa = (const struct fuse_setattr_in *)body;
    struct inode *n = inode_get(in->nodeid);
    if (!n) { reply_err(in->unique, ENOENT); return; }

    char procpath[64];
    fd_procpath(n->path_fd, procpath, sizeof(procpath));

    if (sa->valid & FATTR_SIZE) {
        if (n->is_dir) { reply_err(in->unique, EISDIR); return; }
        int wfd = open(procpath, O_WRONLY);
        if (wfd < 0) { reply_err(in->unique, errno); return; }
        if (ftruncate(wfd, (off_t)sa->size) < 0) {
            int e = errno;
            close(wfd);
            reply_err(in->unique, e);
            return;
        }
        close(wfd);
    }

    if (sa->valid & FATTR_MODE) {
        if (chmod(procpath, sa->mode & 07777) < 0) {
            reply_err(in->unique, errno);
            return;
        }
    }

    if (sa->valid & (FATTR_ATIME | FATTR_MTIME)) {
        struct timespec ts[2];
        ts[0].tv_sec = 0; ts[0].tv_nsec = UTIME_OMIT;
        ts[1].tv_sec = 0; ts[1].tv_nsec = UTIME_OMIT;
        if (sa->valid & FATTR_ATIME) {
            if (sa->valid & FATTR_ATIME_NOW) { ts[0].tv_nsec = UTIME_NOW; }
            else { ts[0].tv_sec = (time_t)sa->atime; ts[0].tv_nsec = sa->atimensec; }
        }
        if (sa->valid & FATTR_MTIME) {
            if (sa->valid & FATTR_MTIME_NOW) { ts[1].tv_nsec = UTIME_NOW; }
            else { ts[1].tv_sec = (time_t)sa->mtime; ts[1].tv_nsec = sa->mtimensec; }
        }
        if (utimensat(AT_FDCWD, procpath, ts, 0) < 0) {
            reply_err(in->unique, errno);
            return;
        }
    }

    struct fuse_attr_out out;
    int rc = do_getattr(n, &out);
    if (rc != 0) { reply_err(in->unique, rc); return; }
    reply_ok(in->unique, &out, sizeof(out));
}

// return the O_ACCMODE, O_APPEND and O_TRUNC bits of flags with O_CLOEXEC
static int sanitize_open_flags(uint32_t flags) {
    int real = (int)(flags & O_ACCMODE);
    if (flags & O_APPEND) real |= O_APPEND;
    if (flags & O_TRUNC) real |= O_TRUNC;
    real |= O_CLOEXEC;
    return real;
}

// open a file and reply with a file handle
static void op_open(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_open_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_open_in *oi = (const struct fuse_open_in *)body;
    struct inode *n = inode_get(in->nodeid);
    if (!n) { reply_err(in->unique, ENOENT); return; }
    if (n->is_dir) { reply_err(in->unique, EISDIR); return; }

    int fd = reopen_via_procpath(n->path_fd, sanitize_open_flags(oi->flags), 0);
    if (fd < 0) { reply_err(in->unique, errno); return; }

    uint64_t fh;
    struct handle *h = handle_alloc(HANDLE_FILE, &fh);
    if (!h) { close(fd); reply_err(in->unique, EMFILE); return; }
    h->fd = fd;

    struct fuse_open_out out;
    memset(&out, 0, sizeof(out));
    out.fh = fh;
    out.open_flags = FOPEN_DIRECT_IO;
    reply_ok(in->unique, &out, sizeof(out));
}

// create and open a file
static void op_create(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len <= sizeof(struct fuse_create_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_create_in *ci = (const struct fuse_create_in *)body;
    const char *name = (const char *)(body + sizeof(*ci));
    uint32_t name_len = body_len - (uint32_t)sizeof(*ci);
    if (memchr(name, '\0', name_len) == NULL) { reply_err(in->unique, EINVAL); return; }

    struct inode *parent = inode_get(in->nodeid);
    if (!parent) { reply_err(in->unique, ENOENT); return; }
    if (!parent->is_dir) { reply_err(in->unique, ENOTDIR); return; }
    if (!name_ok(name)) { reply_err(in->unique, EACCES); return; }

    int real_flags = (int)(ci->flags & (O_ACCMODE | O_APPEND | O_TRUNC | O_EXCL))
                     | O_CREAT | O_NOFOLLOW | O_CLOEXEC;
    int fd = openat(parent->path_fd, name, real_flags, g_cfg.file_mode & 07777);
    if (fd < 0) {
        reply_err(in->unique, errno == ELOOP ? EACCES : errno);
        return;
    }

    uint64_t fh;
    struct handle *h = handle_alloc(HANDLE_FILE, &fh);
    if (!h) { close(fd); reply_err(in->unique, EMFILE); return; }
    h->fd = fd;

    struct inode *child;
    struct stat st;
    int rc = resolve_and_register(parent, name, &child, &st);
    if (rc != 0) { handle_put(fh); reply_err(in->unique, rc); return; }

    struct {
        struct fuse_entry_out eo;
        struct fuse_open_out oo;
    } out;
    memset(&out, 0, sizeof(out));
    out.eo.nodeid = child->nodeid;
    set_entry_times(&out.eo);
    fill_fuse_attr(&out.eo.attr, child, &st);
    out.oo.fh = fh;
    out.oo.open_flags = FOPEN_DIRECT_IO;
    reply_ok(in->unique, &out, sizeof(out));
}

// create a directory
static void op_mkdir(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len <= sizeof(struct fuse_mkdir_in)) { reply_err(in->unique, EINVAL); return; }
    const char *name = (const char *)(body + sizeof(struct fuse_mkdir_in));
    uint32_t name_len = body_len - (uint32_t)sizeof(struct fuse_mkdir_in);
    if (memchr(name, '\0', name_len) == NULL) { reply_err(in->unique, EINVAL); return; }

    struct inode *parent = inode_get(in->nodeid);
    if (!parent) { reply_err(in->unique, ENOENT); return; }
    if (!parent->is_dir) { reply_err(in->unique, ENOTDIR); return; }
    if (!name_ok(name)) { reply_err(in->unique, EACCES); return; }

    if (mkdirat(parent->path_fd, name, g_cfg.dir_mode & 07777) < 0) {
        reply_err(in->unique, errno);
        return;
    }

    struct inode *child;
    struct stat st;
    int rc = resolve_and_register(parent, name, &child, &st);
    if (rc != 0) { reply_err(in->unique, rc); return; }

    struct fuse_entry_out eo;
    memset(&eo, 0, sizeof(eo));
    eo.nodeid = child->nodeid;
    set_entry_times(&eo);
    fill_fuse_attr(&eo.attr, child, &st);
    reply_ok(in->unique, &eo, sizeof(eo));
}

// remove a name from a directory
static void op_unlink_rmdir(const struct fuse_in_header *in, const uint8_t *body,
                             uint32_t body_len, int is_rmdir) {
    const char *name = (const char *)body;
    if (body_len == 0 || memchr(name, '\0', body_len) == NULL) {
        reply_err(in->unique, EINVAL);
        return;
    }
    struct inode *parent = inode_get(in->nodeid);
    if (!parent) { reply_err(in->unique, ENOENT); return; }
    if (!parent->is_dir) { reply_err(in->unique, ENOTDIR); return; }
    if (!name_ok(name)) { reply_err(in->unique, EACCES); return; }

    if (unlinkat(parent->path_fd, name, is_rmdir ? AT_REMOVEDIR : 0) < 0) {
        reply_err(in->unique, errno);
        return;
    }
    reply_ok(in->unique, NULL, 0);
}

// rename a name between directories with the given flags
static void op_rename_common(const struct fuse_in_header *in, uint64_t newdir,
                              unsigned int flags, const char *oldname, const char *newname) {
    struct inode *old_parent = inode_get(in->nodeid);
    struct inode *new_parent = inode_get(newdir);
    if (!old_parent || !new_parent) { reply_err(in->unique, ENOENT); return; }
    if (!old_parent->is_dir || !new_parent->is_dir) { reply_err(in->unique, ENOTDIR); return; }
    if (!name_ok(oldname) || !name_ok(newname)) { reply_err(in->unique, EACCES); return; }

    if (renameat2(old_parent->path_fd, oldname, new_parent->path_fd, newname, flags) < 0) {
        reply_err(in->unique, errno);
        return;
    }
    reply_ok(in->unique, NULL, 0);
}

// rename an entry
static void op_rename(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len <= sizeof(struct fuse_rename_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_rename_in *ri = (const struct fuse_rename_in *)body;
    const char *oldname = (const char *)(body + sizeof(*ri));
    uint32_t rest_len = body_len - (uint32_t)sizeof(*ri);
    size_t old_len = strnlen(oldname, rest_len);
    if (old_len >= rest_len) { reply_err(in->unique, EINVAL); return; }
    const char *newname = oldname + old_len + 1;
    uint32_t new_budget = rest_len - (uint32_t)old_len - 1;
    if (memchr(newname, '\0', new_budget) == NULL) { reply_err(in->unique, EINVAL); return; }

    op_rename_common(in, ri->newdir, 0, oldname, newname);
}

// rename an entry with flags
static void op_rename2(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len <= sizeof(struct fuse_rename2_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_rename2_in *ri = (const struct fuse_rename2_in *)body;
    const char *oldname = (const char *)(body + sizeof(*ri));
    uint32_t rest_len = body_len - (uint32_t)sizeof(*ri);
    size_t old_len = strnlen(oldname, rest_len);
    if (old_len >= rest_len) { reply_err(in->unique, EINVAL); return; }
    const char *newname = oldname + old_len + 1;
    uint32_t new_budget = rest_len - (uint32_t)old_len - 1;
    if (memchr(newname, '\0', new_budget) == NULL) { reply_err(in->unique, EINVAL); return; }

    op_rename_common(in, ri->newdir, ri->flags, oldname, newname);
}

// reply with the filesystem statistics
static void op_statfs(const struct fuse_in_header *in) {
    struct inode *n = inode_get(in->nodeid);
    if (!n) n = g_root;
    char procpath[64];
    fd_procpath(n->path_fd, procpath, sizeof(procpath));

    struct statfs sfs;
    if (statfs(procpath, &sfs) < 0) { reply_err(in->unique, errno); return; }

    struct fuse_statfs_out out;
    memset(&out, 0, sizeof(out));
    out.st.blocks = (uint64_t)sfs.f_blocks;
    out.st.bfree = (uint64_t)sfs.f_bfree;
    out.st.bavail = (uint64_t)sfs.f_bavail;
    out.st.files = (uint64_t)sfs.f_files;
    out.st.ffree = (uint64_t)sfs.f_ffree;
    out.st.bsize = (uint32_t)sfs.f_bsize;
    out.st.namelen = (uint32_t)sfs.f_namelen;
    out.st.frsize = (uint32_t)sfs.f_frsize;
    reply_ok(in->unique, &out, sizeof(out));
}

// reply 0 to FUSE_ACCESS
static void op_access(const struct fuse_in_header *in) {
    reply_ok(in->unique, NULL, 0);
}

// reply ENOSYS to the xattr opcodes
static void op_xattr_enosys(const struct fuse_in_header *in) {
    reply_err(in->unique, ENOSYS);
}

// open a directory and reply with a directory handle
static void op_opendir(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    (void)body;
    if (body_len < sizeof(struct fuse_open_in)) { reply_err(in->unique, EINVAL); return; }
    struct inode *n = inode_get(in->nodeid);
    if (!n) { reply_err(in->unique, ENOENT); return; }
    if (!n->is_dir) { reply_err(in->unique, ENOTDIR); return; }

    int fd = reopen_via_procpath(n->path_fd, O_RDONLY | O_DIRECTORY | O_CLOEXEC, 0);
    if (fd < 0) { reply_err(in->unique, errno); return; }
    DIR *dirp = fdopendir(fd);
    if (!dirp) { int e = errno; close(fd); reply_err(in->unique, e); return; }

    uint64_t fh;
    struct handle *h = handle_alloc(HANDLE_DIR, &fh);
    if (!h) { closedir(dirp); reply_err(in->unique, EMFILE); return; }
    h->dirp = dirp;

    struct fuse_open_out out;
    memset(&out, 0, sizeof(out));
    out.fh = fh;
    reply_ok(in->unique, &out, sizeof(out));
}

// return whether a name is dot or dot-dot
static int is_dot_name(const char *name) {
    return strcmp(name, ".") == 0 || strcmp(name, "..") == 0;
}

// reply with directory entries
static void do_readdir(const struct fuse_in_header *in, const uint8_t *body,
                        uint32_t body_len, int plus) {
    if (body_len < sizeof(struct fuse_read_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_read_in *ri = (const struct fuse_read_in *)body;
    struct handle *h = handle_get(ri->fh, HANDLE_DIR);
    if (!h) { reply_err(in->unique, EBADF); return; }
    DIR *dirp = h->dirp;

    struct inode *dir_inode = inode_get(in->nodeid);
    if (!dir_inode) { reply_err(in->unique, ENOENT); return; }

    if (ri->offset == 0) {
        rewinddir(dirp);
    } else if (!dir_off_issued(h, ri->offset)) {
        reply_err(in->unique, EINVAL);
        return;
    } else {
        seekdir(dirp, (long)ri->offset);
    }
    h->off_count = 0;

    uint32_t want = ri->size;
    if (want > MAX_DIR_BUF) want = MAX_DIR_BUF;
    uint8_t *out = malloc(want ? want : 1);
    if (!out) { reply_err(in->unique, ENOMEM); return; }
    uint32_t used = 0;

    for (;;) {
        if (h->off_count >= DIR_OFF_RING) break;
        long prev_pos = telldir(dirp);
        errno = 0;
        struct dirent *de = readdir(dirp);
        if (!de) break;

        size_t namelen = strlen(de->d_name);
        size_t need = plus
            ? FUSE_REC_ALIGN(offsetof(struct fuse_direntplus, dirent.name) + namelen)
            : FUSE_REC_ALIGN(offsetof(struct fuse_dirent, name) + namelen);

        if (used + need > want) {
            seekdir(dirp, prev_pos);
            break;
        }

        uint64_t entry_off = (uint64_t)telldir(dirp);
        dir_off_record(h, entry_off);

        if (plus) {
            struct fuse_direntplus *dp = (struct fuse_direntplus *)(out + used);
            memset(dp, 0, sizeof(*dp));
            uint64_t report_ino = (uint64_t)de->d_ino;
            if (!is_dot_name(de->d_name)) {
                struct inode *child;
                struct stat st;
                int rc = resolve_and_register(dir_inode, de->d_name, &child, &st);
                if (rc == 0) {
                    dp->entry_out.nodeid = child->nodeid;
                    set_entry_times(&dp->entry_out);
                    fill_fuse_attr(&dp->entry_out.attr, child, &st);
                    report_ino = dp->entry_out.attr.ino;
                }
            }
            dp->dirent.ino = report_ino;
            dp->dirent.off = entry_off;
            dp->dirent.namelen = (uint32_t)namelen;
            dp->dirent.type = de->d_type;
            memcpy(dp->dirent.name, de->d_name, namelen);
        } else {
            struct fuse_dirent *d = (struct fuse_dirent *)(out + used);
            d->ino = (uint64_t)de->d_ino;
            d->off = entry_off;
            d->namelen = (uint32_t)namelen;
            d->type = de->d_type;
            memcpy(d->name, de->d_name, namelen);
        }
        used += (uint32_t)need;
    }

    reply_ok(in->unique, out, used);
    free(out);
}

// drop the directory handle
static void op_releasedir(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_release_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_release_in *rl = (const struct fuse_release_in *)body;
    if (!handle_get(rl->fh, HANDLE_DIR)) { reply_err(in->unique, EBADF); return; }
    handle_put(rl->fh);
    reply_ok(in->unique, NULL, 0);
}

// sync the directory descriptor
static void op_fsyncdir(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_fsync_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_fsync_in *fs = (const struct fuse_fsync_in *)body;
    struct handle *h = handle_get(fs->fh, HANDLE_DIR);
    if (!h) { reply_err(in->unique, EBADF); return; }
    int fd = dirfd(h->dirp);
    int rc = (fs->fsync_flags & FUSE_FSYNC_FDATASYNC) ? fdatasync(fd) : fsync(fd);
    if (rc < 0) { reply_err(in->unique, errno); return; }
    reply_ok(in->unique, NULL, 0);
}

// FUSE_READ or FUSE_WRITE work item
struct io_request {
    uint64_t unique;
    uint64_t fh;
    uint32_t idx;
    int fd;
    int is_write;
    uint64_t offset;
    uint32_t size;
    uint8_t *data;
};


static pthread_mutex_t g_io_count_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_io_count_cond = PTHREAD_COND_INITIALIZER;
static uint32_t g_io_inflight_threads = 0;

// count an I/O worker thread as started
static void io_thread_begin(void) {
    pthread_mutex_lock(&g_io_count_lock);
    g_io_inflight_threads++;
    pthread_mutex_unlock(&g_io_count_lock);
}

// count an I/O worker thread as finished
static void io_thread_end(void) {
    pthread_mutex_lock(&g_io_count_lock);
    g_io_inflight_threads--;
    if (g_io_inflight_threads == 0) pthread_cond_broadcast(&g_io_count_cond);
    pthread_mutex_unlock(&g_io_count_lock);
}

// pin a file handle and return the handle fd
static int resolve_and_pin_file(uint64_t fh, uint32_t *idx_out, int *fd_out) {
    uint32_t idx = (uint32_t)(fh & 0xffffffffu);
    uint32_t gen = (uint32_t)(fh >> 32);
    pthread_mutex_lock(&g_handle_lock);
    if (idx >= g_handles_used) { pthread_mutex_unlock(&g_handle_lock); return -1; }
    struct handle *h = &g_handles[idx];
    if (h->kind != HANDLE_FILE || h->gen != gen) { pthread_mutex_unlock(&g_handle_lock); return -1; }
    h->inflight++;
    *idx_out = idx;
    *fd_out = h->fd;
    pthread_mutex_unlock(&g_handle_lock);
    return 0;
}

// unpin a handle and finish a deferred close
static void io_worker_pin_release(uint32_t idx) {
    pthread_mutex_lock(&g_handle_lock);
    struct handle *h = &g_handles[idx];
    h->inflight--;
    if (h->inflight == 0 && h->closing) {
        if (h->fd >= 0) close(h->fd);
        free(h->offs);
        h->kind = HANDLE_FREE;
        h->fd = -1;
        h->dirp = NULL;
        h->offs = NULL;
        h->off_count = 0;
        h->closing = 0;
        h->next_free = g_handle_free;
        g_handle_free = (int32_t)idx;
    }
    pthread_mutex_unlock(&g_handle_lock);
}

// read or write a file and reply
static void *io_worker(void *argp) {
    struct io_request *req = argp;

    if (req->is_write) {
        size_t total = 0;
        int err = 0;
        while (total < req->size) {
            ssize_t w = pwrite(req->fd, req->data + total, req->size - total, (off_t)(req->offset + total));
            if (w < 0) {
                if (errno == EINTR) continue;
                if (total > 0) break;
                err = errno;
                break;
            }
            if (w == 0) break;
            total += (size_t)w;
        }
        if (total == 0 && err != 0) {
            reply_err(req->unique, err);
        } else {
            struct fuse_write_out out;
            memset(&out, 0, sizeof(out));
            out.size = (uint32_t)total;
            reply_ok(req->unique, &out, sizeof(out));
        }
        free(req->data);
    } else {
        uint8_t *buf = malloc(req->size ? req->size : 1);
        if (!buf) {
            reply_err(req->unique, ENOMEM);
        } else {
            size_t total = 0;
            int err = 0;
            while (total < req->size) {
                ssize_t r = pread(req->fd, buf + total, req->size - total, (off_t)(req->offset + total));
                if (r < 0) {
                    if (errno == EINTR) continue;
                    err = errno;
                    break;
                }
                if (r == 0) break;
                total += (size_t)r;
            }
            if (err != 0) {
                reply_err(req->unique, err);
            } else {
                reply_ok(req->unique, buf, (uint32_t)total);
            }
            free(buf);
        }
    }

    io_worker_pin_release(req->idx);
    free(req);
    io_thread_end();
    return NULL;
}

// start a detached io_worker thread for req
static int spawn_io_worker(struct io_request *req) {
    io_thread_begin();
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    pthread_t tid;
    int rc = pthread_create(&tid, &attr, io_worker, req);
    pthread_attr_destroy(&attr);
    if (rc != 0) { io_thread_end(); return -1; }
    return 0;
}

// start an io_worker for FUSE_READ
static void op_read(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_read_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_read_in *ri = (const struct fuse_read_in *)body;

    uint32_t size = ri->size;
    if (size > MAX_WRITE_SIZE) size = MAX_WRITE_SIZE;

    struct io_request *req = malloc(sizeof(*req));
    if (!req) { reply_err(in->unique, ENOMEM); return; }

    uint32_t idx; int fd;
    if (resolve_and_pin_file(ri->fh, &idx, &fd) != 0) {
        free(req);
        reply_err(in->unique, EBADF);
        return;
    }
    req->unique = in->unique;
    req->fh = ri->fh;
    req->idx = idx;
    req->fd = fd;
    req->is_write = 0;
    req->offset = ri->offset;
    req->size = size;
    req->data = NULL;

    if (spawn_io_worker(req) != 0) {
        io_worker_pin_release(idx);
        free(req);
        reply_err(in->unique, EAGAIN);
    }
}

// start an io_worker for FUSE_WRITE
static void op_write(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_write_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_write_in *wi = (const struct fuse_write_in *)body;
    const uint8_t *data = body + sizeof(*wi);
    uint32_t avail = body_len - (uint32_t)sizeof(*wi);
    uint32_t size = wi->size < avail ? wi->size : avail;

    struct io_request *req = malloc(sizeof(*req));
    if (!req) { reply_err(in->unique, ENOMEM); return; }
    req->data = malloc(size ? size : 1);
    if (!req->data) { free(req); reply_err(in->unique, ENOMEM); return; }
    memcpy(req->data, data, size);

    uint32_t idx; int fd;
    if (resolve_and_pin_file(wi->fh, &idx, &fd) != 0) {
        free(req->data);
        free(req);
        reply_err(in->unique, EBADF);
        return;
    }
    req->unique = in->unique;
    req->fh = wi->fh;
    req->idx = idx;
    req->fd = fd;
    req->is_write = 1;
    req->offset = wi->offset;
    req->size = size;

    if (spawn_io_worker(req) != 0) {
        io_worker_pin_release(idx);
        free(req->data);
        free(req);
        reply_err(in->unique, EAGAIN);
    }
}

// release a file handle
static void op_release(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_release_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_release_in *rl = (const struct fuse_release_in *)body;
    if (!handle_get(rl->fh, HANDLE_FILE)) { reply_err(in->unique, EBADF); return; }

    uint32_t idx = (uint32_t)(rl->fh & 0xffffffffu);
    int defer;
    pthread_mutex_lock(&g_handle_lock);
    struct handle *h = &g_handles[idx];
    defer = (h->inflight > 0);
    if (defer) h->closing = 1;
    pthread_mutex_unlock(&g_handle_lock);

    if (!defer) handle_put(rl->fh);
    reply_ok(in->unique, NULL, 0);
}

// reply 0 to FUSE_FLUSH
static void op_flush(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    (void)body;
    (void)body_len;
    reply_ok(in->unique, NULL, 0);
}

// sync the file descriptor
static void op_fsync(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    if (body_len < sizeof(struct fuse_fsync_in)) { reply_err(in->unique, EINVAL); return; }
    const struct fuse_fsync_in *fs = (const struct fuse_fsync_in *)body;
    struct handle *h = handle_get(fs->fh, HANDLE_FILE);
    if (!h) { reply_err(in->unique, EBADF); return; }
    int fd = h->fd;
    int rc = (fs->fsync_flags & FUSE_FSYNC_FDATASYNC) ? fdatasync(fd) : fsync(fd);
    if (rc < 0) { reply_err(in->unique, errno); return; }
    reply_ok(in->unique, NULL, 0);
}

// ignore FUSE_INTERRUPT
static void op_interrupt(const struct fuse_in_header *in) {
    (void)in;
}

// call the operation for the opcode
static void dispatch(const struct fuse_in_header *in, const uint8_t *body, uint32_t body_len) {
    switch (in->opcode) {
        case FUSE_INIT: op_init(in, body, body_len); break;
        case FUSE_DESTROY: op_destroy(in); break;
        case FUSE_LOOKUP: op_lookup(in, body, body_len); break;
        case FUSE_FORGET: op_forget(in, body, body_len); break;
        case FUSE_BATCH_FORGET: op_batch_forget(in, body, body_len); break;
        case FUSE_GETATTR: op_getattr(in); break;
        case FUSE_SETATTR: op_setattr(in, body, body_len); break;
        case FUSE_OPEN: op_open(in, body, body_len); break;
        case FUSE_READ: op_read(in, body, body_len); break;
        case FUSE_WRITE: op_write(in, body, body_len); break;
        case FUSE_RELEASE: op_release(in, body, body_len); break;
        case FUSE_FLUSH: op_flush(in, body, body_len); break;
        case FUSE_FSYNC: op_fsync(in, body, body_len); break;
        case FUSE_OPENDIR: op_opendir(in, body, body_len); break;
        case FUSE_READDIR: do_readdir(in, body, body_len, 0); break;
        case FUSE_READDIRPLUS: do_readdir(in, body, body_len, 1); break;
        case FUSE_RELEASEDIR: op_releasedir(in, body, body_len); break;
        case FUSE_FSYNCDIR: op_fsyncdir(in, body, body_len); break;
        case FUSE_CREATE: op_create(in, body, body_len); break;
        case FUSE_MKDIR: op_mkdir(in, body, body_len); break;
        case FUSE_UNLINK: op_unlink_rmdir(in, body, body_len, 0); break;
        case FUSE_RMDIR: op_unlink_rmdir(in, body, body_len, 1); break;
        case FUSE_RENAME: op_rename(in, body, body_len); break;
        case FUSE_RENAME2: op_rename2(in, body, body_len); break;
        case FUSE_STATFS: op_statfs(in); break;
        case FUSE_ACCESS: op_access(in); break;
        case FUSE_GETXATTR: op_xattr_enosys(in); break;
        case FUSE_SETXATTR: op_xattr_enosys(in); break;
        case FUSE_LISTXATTR: op_xattr_enosys(in); break;
        case FUSE_REMOVEXATTR: op_xattr_enosys(in); break;
        case FUSE_INTERRUPT: op_interrupt(in); break;
        default:
            reply_err(in->unique, ENOSYS);
            break;
    }
}

#if defined(__x86_64__)
#define RHIZO_SECCOMP_ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__)
#define RHIZO_SECCOMP_ARCH AUDIT_ARCH_AARCH64
#define SYS_poll SYS_ppoll
#define SYS_chmod SYS_fchmodat
#else
#error "no g_seccomp_allow for the target architecture"
#endif

#define X32_BIT 0x40000000u

static const int g_seccomp_allow[] = {
    SYS_read, SYS_write, SYS_writev, SYS_poll, SYS_ppoll,

    SYS_openat, SYS_close, SYS_pread64, SYS_pwrite64, SYS_lseek,
    SYS_getdents64, SYS_fcntl,

    SYS_fstat, SYS_newfstatat, SYS_statx, SYS_statfs, SYS_fstatfs,

    SYS_ftruncate, SYS_chmod, SYS_fchmodat, SYS_utimensat,

    SYS_fsync, SYS_fdatasync,

    SYS_mkdirat, SYS_unlinkat, SYS_renameat, SYS_renameat2,

    SYS_brk, SYS_mmap, SYS_munmap, SYS_mremap, SYS_madvise, SYS_futex,
    SYS_getrandom, SYS_clock_gettime,

    SYS_rt_sigreturn, SYS_restart_syscall, SYS_exit, SYS_exit_group,

    SYS_clone3, SYS_clone, SYS_mprotect, SYS_set_robust_list, SYS_rseq,
    SYS_rt_sigaction, SYS_rt_sigprocmask,
};

// read the seccomp mode from /proc/self/status
static int seccomp_mode(void) {
    FILE *f = fopen("/proc/self/status", "r");
    if (!f) return -1;
    char line[256];
    int mode = -1;
    while (fgets(line, sizeof(line), f)) {
        if (strncmp(line, "Seccomp:", 8) == 0) { mode = atoi(line + 8); break; }
    }
    fclose(f);
    return mode;
}

// install the seccomp syscall filter
static int seccomp_install(void) {
    size_t n_allow = sizeof(g_seccomp_allow) / sizeof(g_seccomp_allow[0]);
    size_t n = 0, cap = 2 * n_allow + 8;
    struct sock_filter *f = calloc(cap, sizeof(*f));
    if (!f) { logf_err("calloc failed for the seccomp filter"); return -1; }

    f[n++] = (struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch));
    f[n++] = (struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, RHIZO_SECCOMP_ARCH, 1, 0);
    f[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS);
    f[n++] = (struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr));
    f[n++] = (struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JGE | BPF_K, X32_BIT, 0, 1);
    f[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS);
    for (size_t i = 0; i < n_allow; i++) {
        f[n++] = (struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K,
                                              (unsigned)g_seccomp_allow[i], 0, 1);
        f[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW);
    }
    f[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS);

    struct sock_fprog prog = { .len = (unsigned short)n, .filter = f };
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        logf_err("prctl(PR_SET_NO_NEW_PRIVS) failed (%s)", strerror(errno));
        free(f);
        return -1;
    }
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog, 0, 0) != 0) {
        logf_err("prctl(PR_SET_SECCOMP) failed (%s)", strerror(errno));
        free(f);
        return -1;
    }
    free(f);

    int mode = seccomp_mode();
    if (mode != 2) {
        logf_err("/proc/self/status Seccomp=%d, expected 2", mode);
        return -1;
    }
    rz_log("seccomp filter set allowed_syscalls=%zu bpf_instructions=%zu", n_allow, n);
    return 0;
}

// read and dispatch FUSE messages from /dev/fuse
static void serve_forever(void) {
    for (;;) {
        ssize_t n;
        do {
            n = read(g_fuse_fd, g_inbuf, sizeof(g_inbuf));
        } while (n < 0 && errno == EINTR);

        if (n < 0) {
            if (errno == ENODEV) {
                rz_log("read(/dev/fuse) returned ENODEV");
                break;
            }
            if (errno == EAGAIN) continue;
            logf_err("read(/dev/fuse) failed (%s)", strerror(errno));
            break;
        }
        if (n == 0) {
            rz_log("read(/dev/fuse) returned EOF");
            break;
        }
        if ((size_t)n < sizeof(struct fuse_in_header)) {
            logf_err("read(/dev/fuse) returned %zd bytes < %zu",
                      n, sizeof(struct fuse_in_header));
            continue;
        }

        const struct fuse_in_header *in = (const struct fuse_in_header *)g_inbuf;
        if (in->len > (uint32_t)n) {
            logf_err("fuse_in_header unique=%" PRIu64 " opcode=%u len=%u exceeds %zd bytes",
                      in->unique, in->opcode, in->len, n);
            continue;
        }
        if (in->len < sizeof(struct fuse_in_header)) {
            logf_err("fuse_in_header unique=%" PRIu64 " len=%u < sizeof(struct fuse_in_header)",
                      in->unique, in->len);
            continue;
        }

        const uint8_t *body = g_inbuf + sizeof(struct fuse_in_header);
        uint32_t body_len = in->len - (uint32_t)sizeof(struct fuse_in_header);

        dispatch(in, body, body_len);

        if (g_destroy_requested) break;
    }
}

#include <sys/wait.h>

#include <ftw.h>

// print the usage text to stderr
static void usage(const char *argv0) {
    fprintf(stderr,
        "%s --fd N --root DIR [--uid N] [--gid N] [--file-mode OCTAL]\n"
        "    [--dir-mode OCTAL] [--foreground] [--log PATH]\n"
        "%s --help\n",
        argv0, argv0);
}

// parse a string as an octal mode
static uint32_t parse_octal_mode(const char *s) {
    return (uint32_t)strtoul(s, NULL, 8);
}

// parse options and serve the FUSE descriptor
int main(int argc, char **argv) {
    static const struct option long_opts[] = {
        {"fd", required_argument, NULL, 'f'},
        {"root", required_argument, NULL, 'r'},
        {"uid", required_argument, NULL, 'u'},
        {"gid", required_argument, NULL, 'g'},
        {"file-mode", required_argument, NULL, 'm'},
        {"dir-mode", required_argument, NULL, 'd'},
        {"foreground", no_argument, NULL, 'F'},
        {"log", required_argument, NULL, 'l'},
        {"help", no_argument, NULL, 'h'},
        {NULL, 0, NULL, 0},
    };

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        fprintf(stderr, "prctl(PR_SET_NO_NEW_PRIVS) failed (%s)\n", strerror(errno));
    }

    int have_fd = 0, have_root = 0;

    int c;
    while ((c = getopt_long(argc, argv, "", long_opts, NULL)) != -1) {
        switch (c) {
            case 'f': g_cfg.fd = atoi(optarg); have_fd = 1; break;
            case 'r': g_cfg.root = optarg; have_root = 1; break;
            case 'u': g_cfg.uid = (uint32_t)strtoul(optarg, NULL, 10); break;
            case 'g': g_cfg.gid = (uint32_t)strtoul(optarg, NULL, 10); break;
            case 'm': g_cfg.file_mode = parse_octal_mode(optarg); break;
            case 'd': g_cfg.dir_mode = parse_octal_mode(optarg); break;
            case 'F': g_cfg.foreground = 1; break;
            case 'l': g_cfg.log_path = optarg; break;
            case 'h': usage(argv[0]); return 0;
            default: usage(argv[0]); return 2;
        }
    }

    if (!have_fd || !have_root) {
        fprintf(stderr, "--fd and --root are required\n");
        usage(argv[0]);
        return 2;
    }
    if (g_cfg.fd < 0) {
        fprintf(stderr, "--fd is negative\n");
        return 2;
    }

    if (g_cfg.fd <= 2) {
        int moved = fcntl(g_cfg.fd, F_DUPFD_CLOEXEC, 3);
        if (moved < 0) {
            fprintf(stderr, "fcntl(F_DUPFD_CLOEXEC) failed for --fd %d (%s)\n",
                    g_cfg.fd, strerror(errno));
            return 1;
        }
        close(g_cfg.fd);
        g_cfg.fd = moved;
    }
    g_fuse_fd = g_cfg.fd;

    if (g_cfg.log_path) {
        g_log = fopen(g_cfg.log_path, "a");
        if (!g_log) {
            fprintf(stderr, "failed to open --log %s (%s)\n", g_cfg.log_path, strerror(errno));
            return 1;
        }
        setlinebuf(g_log);
    }

    signal(SIGPIPE, SIG_IGN);

    if (!g_cfg.foreground) {
        pid_t pid = fork();
        if (pid < 0) {
            logf_err("fork failed (%s)", strerror(errno));
            return 1;
        }
        if (pid > 0) {
            printf("%d\n", pid);
            fflush(stdout);
            return 0;
        }
        if (setsid() < 0) {
            logf_err("setsid failed (%s)", strerror(errno));
            _exit(1);
        }
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDIN_FILENO);
            if (!g_log) dup2(devnull, STDOUT_FILENO);
            if (!g_log) dup2(devnull, STDERR_FILENO);
            if (devnull > 2) close(devnull);
        }
    }

    rz_log("root=%s uid=%u gid=%u file_mode=0%o dir_mode=0%o fd=%d",
         g_cfg.root, g_cfg.uid, g_cfg.gid, g_cfg.file_mode, g_cfg.dir_mode, g_fuse_fd);

    raise_nofile();
    inode_table_init(g_cfg.root);
    rz_log("max_inodes=%u max_handles=%u",
         g_max_inodes, g_max_handles);

    if (seccomp_install() != 0) {
        logf_err("seccomp_install failed");
        return 1;
    }
    serve_forever();

    if (g_log) fclose(g_log);
    return 0;
}
