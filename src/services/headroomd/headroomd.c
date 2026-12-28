#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/timerfd.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

typedef uint64_t u64;
typedef uint32_t u32;

#define P_MS 100
#define SELINUX_MODE_EXIT 78
#define RING_N 101
#define CPU_NEED 8
#define CPU_FIELDS 10
#define FIELD_MAX (1ULL << 60)
#define REQ_MAX 64
#define WINDOW_DIGITS 9
#define REPLY_MAX 64
#define MAX_CLIENTS 32
#define STATUS_EVERY 10
#define STATS_BUF 512

#define INIT_CTX "u:r:init:s0"
#define POWER_CTX "u:r:rhizo_power:s0"
#define HEADROOMD_CTX "u:r:rhizo_headroomd:s0"
#define ENTERING_ENV "RHIZO_HEADROOMD_ENTERING"

// return the boottime clock in nanoseconds
static u64 boottime_ns(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_BOOTTIME, &ts);
	return (u64)ts.tv_sec * 1000000000ULL + (u64)ts.tv_nsec;
}

static int g_quiet;

// print "[rhizo-headroomd] " and fmt to stderr unless g_quiet is set
static void logmsg(const char *fmt, ...)
{
	va_list ap;
	if (g_quiet)
		return;
	va_start(ap, fmt);
	fputs("[rhizo-headroomd] ", stderr);
	vfprintf(stderr, fmt, ap);
	fputc('\n', stderr);
	va_end(ap);
	fflush(stderr);
}

// read a file into a buffer
static int read_text(const char *path, char *buf, size_t cap)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return -1;
	size_t n = 0;
	for (;;) {
		ssize_t r = read(fd, buf + n, cap - 1 - n);
		if (r < 0 && errno == EINTR)
			continue;
		if (r <= 0)
			break;
		n += (size_t)r;
		if (n >= cap - 1)
			break;
	}
	close(fd);
	buf[n] = 0;
	return (int)n;
}

// write a string to an existing file
static int write_text(const char *path, const char *s)
{
	int fd = open(path, O_WRONLY | O_CLOEXEC);
	if (fd < 0)
		return -1;
	size_t n = strlen(s);
	ssize_t r = write(fd, s, n);
	int e = errno;
	close(fd);
	if (r != (ssize_t)n) {
		errno = r < 0 ? e : EIO;
		return -1;
	}
	return 0;
}

// parse the aggregate cpu line of /proc/stat
static int parse_cpu_line(const char *text, u64 *taken, u64 *idle)
{
	if (strncmp(text, "cpu", 3) || (text[3] != ' ' && text[3] != '\t'))
		return -1;
	u64 v[CPU_FIELDS] = { 0 };
	int nf = 0;
	const char *p = text + 3;
	for (;;) {
		while (*p == ' ' || *p == '\t')
			p++;
		if (*p == '\n' || *p == 0)
			break;
		if (!isdigit((unsigned char)*p))
			return -1;
		char *end;
		errno = 0;
		unsigned long long x = strtoull(p, &end, 10);
		if (errno || x > FIELD_MAX || (*end != ' ' && *end != '\t' && *end != '\n' && *end != 0))
			return -1;
		if (nf < CPU_FIELDS)
			v[nf] = x;
		nf++;
		p = end;
	}
	if (nf < CPU_NEED)
		return -1;
	*taken = v[0] + v[1] + v[2] + v[5] + v[6] + v[7];
	*idle = v[3] + v[4];
	return 0;
}

// count the per-cpu lines of /proc/stat text
static u32 count_cpus(const char *text)
{
	u32 n = 0;
	for (const char *p = text; p && *p; p = strchr(p, '\n'), p = p ? p + 1 : NULL)
		if (!strncmp(p, "cpu", 3) && isdigit((unsigned char)p[3]))
			n++;
	return n;
}

// return whether ncpu changed or taken went below last_taken
static int counters_restart(u32 ncpu, u32 last_ncpu, u64 taken, u64 last_taken)
{
	return ncpu != last_ncpu || taken < last_taken;
}

// compute the available and total wall-clock ticks
static void wall_counters(u64 taken, u64 ns, u32 ncpu, long hz, u64 *avail, u64 *total)
{
	*total = (u64)((unsigned __int128)ns * ncpu * (u64)hz / 1000000000ULL);
	*avail = *total > taken ? *total - taken : 0;
}

struct sample {
	u64 avail, total, ns;
};

struct ring {
	struct sample s[RING_N];
	u64 pushed;
};

enum { T_MIN, T_AVERAGE };
enum { A_OK, A_NODATA, A_RESET };

// result of a headroom query
struct answer {
	int kind;
	double value;
	u32 window_ms, steps;
};

// add a sample to the ring
static void ring_push(struct ring *r, u64 avail, u64 total, u64 ns)
{
	struct sample *s = &r->s[r->pushed % RING_N];
	s->avail = avail;
	s->total = total;
	s->ns = ns;
	r->pushed++;
}

// return the number of complete steps
static u32 ring_steps(const struct ring *r)
{
	if (!r->pushed)
		return 0;
	return (u32)((r->pushed < RING_N ? r->pushed : RING_N) - 1);
}

// return the ring sample at distance back
static const struct sample *ring_at(const struct ring *r, u32 back)
{
	return &r->s[(r->pushed - 1 - back) % RING_N];
}

// return the absolute difference of two values
static u64 absdiff(int64_t a, int64_t b)
{
	return a > b ? (u64)(a - b) : (u64)(b - a);
}

// clamp a percentage to the range 0 to 100
static double clamp_pct(double v)
{
	if (v < 0.0)
		return 0.0;
	if (v > 100.0)
		return 100.0;
	return v;
}

// compute the headroom of a step
static int step_headroom(const struct sample *a, const struct sample *b, double *out)
{
	if (b->total <= a->total)
		return -1;
	*out = 100.0 * ((double)b->avail - (double)a->avail) / (double)(b->total - a->total);
	return 0;
}

// compute the headroom over a time window
static void ring_query(const struct ring *r, int type, u64 window_ms, struct answer *a)
{
	memset(a, 0, sizeof *a);
	u64 w = window_ms < P_MS ? P_MS : window_ms;
	if (w > (RING_N - 1) * P_MS)
		w = (RING_N - 1) * P_MS;
	u32 have = ring_steps(r);
	if (have == 0) {
		a->kind = A_NODATA;
		return;
	}
	const struct sample *newest = ring_at(r, 0);
	int64_t target = (int64_t)newest->ns - (int64_t)(w * 1000000ULL);
	u32 back = 1;
	u64 best = absdiff((int64_t)ring_at(r, 1)->ns, target);
	for (u32 b = 2; b <= have; b++) {
		u64 d = absdiff((int64_t)ring_at(r, b)->ns, target);
		if (d < best) {
			best = d;
			back = b;
		}
	}
	const struct sample *start = ring_at(r, back);
	if (newest->ns <= start->ns) {
		a->kind = A_RESET;
		return;
	}
	double lowest = 0.0;
	for (u32 j = 0; j < back; j++) {
		double h;
		if (step_headroom(ring_at(r, j + 1), ring_at(r, j), &h)) {
			a->kind = A_RESET;
			return;
		}
		if (j == 0 || h < lowest)
			lowest = h;
	}
	double mean;
	if (step_headroom(start, newest, &mean)) {
		a->kind = A_RESET;
		return;
	}
	a->kind = A_OK;
	a->steps = back;
	a->window_ms = (u32)((newest->ns - start->ns + 500000ULL) / 1000000ULL);
	a->value = clamp_pct(type == T_MIN ? lowest : mean);
}

// parse a "headroom min|average <ms>" line
static int parse_request(const char *req, size_t len, int *type, u64 *window_ms)
{
	char b[REQ_MAX];
	if (len == 0 || len >= sizeof b || memchr(req, 0, len))
		return -1;
	memcpy(b, req, len);
	if (b[len - 1] == '\n')
		len--;
	b[len] = 0;
	const char *p = b;
	if (strncmp(p, "headroom ", 9))
		return -1;
	p += 9;
	if (!strncmp(p, "min ", 4)) {
		*type = T_MIN;
		p += 4;
	} else if (!strncmp(p, "average ", 8)) {
		*type = T_AVERAGE;
		p += 8;
	} else {
		return -1;
	}
	size_t nd = 0;
	u64 w = 0;
	for (; isdigit((unsigned char)p[nd]); nd++)
		w = w * 10 + (u64)(p[nd] - '0');
	if (nd == 0 || nd > WINDOW_DIGITS || p[nd] != '\0')
		return -1;
	*window_ms = w;
	return 0;
}

// format the reply text for a result
static size_t format_reply(const struct answer *a, char *out, size_t cap)
{
	int n;
	if (a->kind == A_OK)
		n = snprintf(out, cap, "ok %.2f %u %u", a->value, a->window_ms, a->steps);
	else if (a->kind == A_NODATA)
		n = snprintf(out, cap, "nan no-data");
	else
		n = snprintf(out, cap, "nan counter-reset");
	return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}

// parse a packet and format the reply
static size_t handle_request(const struct ring *r, const char *req, size_t len, char *out, size_t cap)
{
	int type;
	u64 w;
	if (parse_request(req, len, &type, &w))
		return (size_t)snprintf(out, cap, "err bad-request");
	struct answer a;
	ring_query(r, type, w, &a);
	return format_reply(&a, out, cap);
}

// return in_sandbox && ctx == POWER_CTX
static int peer_allowed(const char *ctx, int in_sandbox)
{
	return in_sandbox && !strcmp(ctx, POWER_CTX);
}

// trim trailing newlines and spaces from a context
static void trim_ctx(char *s)
{
	size_t l = strlen(s);
	while (l && (s[l - 1] == '\n' || s[l - 1] == ' '))
		s[--l] = 0;
}

// read /proc/<pid>/<leaf> into buf
static int proc_read(int pid, const char *leaf, char *buf, size_t cap)
{
	char path[64];
	snprintf(path, sizeof path, "/proc/%d/%s", pid, leaf);
	return read_text(path, buf, cap);
}

// read the inode of a pid namespace link
static int read_pid_ns(const char *path, u64 *ino)
{
	char link[64];
	ssize_t n = readlink(path, link, sizeof link - 1);
	if (n < 0)
		return -1;
	link[n] = 0;
	unsigned long long v;
	if (sscanf(link, "pid:[%llu]", &v) != 1)
		return -1;
	*ino = v;
	return 0;
}

// parse the last integer on the key line of text
static int status_last(const char *text, const char *key, int *out)
{
	size_t kl = strlen(key);
	for (const char *p = text; p; p = strchr(p, '\n'), p = p ? p + 1 : NULL) {
		if (strncmp(p, key, kl))
			continue;
		const char *e = strchr(p, '\n');
		if (!e)
			e = p + strlen(p);
		const char *q = e;
		while (q > p + kl && (q[-1] == ' ' || q[-1] == '\t'))
			q--;
		const char *b = q;
		while (b > p + kl && isdigit((unsigned char)b[-1]))
			b--;
		if (b == q)
			return -1;
		*out = atoi(b);
		return 0;
	}
	return -1;
}

// check that the peer pid namespace is not the host's and pid 1 runs INIT_CTX
static int peer_sandbox(int pid, char *reason, size_t cap)
{
	char path[64];
	u64 ino, self;
	snprintf(path, sizeof path, "/proc/%d/ns/pid", pid);
	if (read_pid_ns(path, &ino)) {
		snprintf(reason, cap, "failed to read the pid namespace of %d (%s)", pid, strerror(errno));
		return -1;
	}
	if (read_pid_ns("/proc/self/ns/pid", &self)) {
		snprintf(reason, cap, "failed to read /proc/self/ns/pid (%s)", strerror(errno));
		return -1;
	}
	if (ino == self) {
		snprintf(reason, cap, "peer %d is in the host pid namespace %llu", pid, (unsigned long long)ino);
		return -1;
	}
	DIR *d = opendir("/proc");
	if (!d) {
		snprintf(reason, cap, "failed to open /proc (%s)", strerror(errno));
		return -1;
	}
	struct dirent *de;
	char init_ctx[64] = "";
	int found = 0;
	while (!found && (de = readdir(d))) {
		if (de->d_name[0] < '1' || de->d_name[0] > '9')
			continue;
		int cand = atoi(de->d_name);
		u64 cino;
		char st[4096];
		int nsp;
		snprintf(path, sizeof path, "/proc/%d/ns/pid", cand);
		if (read_pid_ns(path, &cino) || cino != ino)
			continue;
		if (proc_read(cand, "status", st, sizeof st) < 0 || status_last(st, "NSpid:", &nsp) || nsp != 1)
			continue;
		found = 1;
		if (proc_read(cand, "attr/current", init_ctx, sizeof init_ctx) < 0)
			init_ctx[0] = 0;
		trim_ctx(init_ctx);
	}
	closedir(d);
	if (!found) {
		snprintf(reason, cap, "no pid 1 in pid namespace %llu of peer %d", (unsigned long long)ino, pid);
		return -1;
	}
	if (strcmp(init_ctx, INIT_CTX)) {
		snprintf(reason, cap, "pid 1 of pid namespace %llu runs '%s', not %s", (unsigned long long)ino, init_ctx, INIT_CTX);
		return -1;
	}
	return 0;
}

// counters for the status file
struct stats {
	u64 samples, requests, refused, sample_errors, newest_ns;
	int clients;
	char last_error[160];
};

static struct stats g_stats;

// log an error and copy the sanitized message to g_stats.last_error
static void note_error(const char *fmt, ...)
{
	char msg[sizeof g_stats.last_error];
	va_list ap;
	va_start(ap, fmt);
	vsnprintf(msg, sizeof msg, fmt, ap);
	va_end(ap);
	for (char *c = msg; *c; c++)
		if ((unsigned char)*c < ' ' || *c == '"' || *c == '\\' || *c == 0x7f)
			*c = '_';
	memcpy(g_stats.last_error, msg, sizeof msg);
	logmsg("%s", msg);
}

// format the statistics as a JSON line
static int status_build(const struct stats *s, char *buf, size_t cap)
{
	int n = snprintf(buf, cap,
			 "{\"samples\":%llu,\"requests\":%llu,\"refused\":%llu,\"sample_errors\":%llu,"
			 "\"newest_boottime_ns\":%llu,\"clients\":%d,\"last_error\":\"%s\"}\n",
			 (unsigned long long)s->samples, (unsigned long long)s->requests,
			 (unsigned long long)s->refused, (unsigned long long)s->sample_errors,
			 (unsigned long long)s->newest_ns, s->clients, s->last_error);
	return n > 0 && (size_t)n < cap ? n : -1;
}

// write text to path.tmp and rename path.tmp to path
static int write_status_atomic(const char *path, const char *text)
{
	char tmp[600];
	snprintf(tmp, sizeof tmp, "%s.tmp", path);
	int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
	if (fd < 0)
		return -1;
	size_t n = strlen(text);
	ssize_t w = write(fd, text, n);
	close(fd);
	if (w != (ssize_t)n || rename(tmp, path)) {
		unlink(tmp);
		return -1;
	}
	return 0;
}

// write the status file
static void write_status(const char *path)
{
	char buf[STATS_BUF];
	if (status_build(&g_stats, buf, sizeof buf) < 0) {
		logmsg("status exceeds %zu bytes", sizeof buf);
		return;
	}
	if (write_status_atomic(path, buf))
		note_error("failed to write %s (%s)", path, strerror(errno));
}

static const char *g_selinuxfs = "/sys/fs/selinux";
static const char *g_attr_current = "/proc/self/attr/current";

// parse RHIZO_SELINUX_MODE_FILE or /run/rhizo-selinux-mode
static int selinux_namespace_mode(void)
{
	const char *path = getenv("RHIZO_SELINUX_MODE_FILE");
	if (!path)
		path = "/run/rhizo-selinux-mode";
	char buf[32] = "";
	FILE *f = fopen(path, "re");
	if (!f) {
		logmsg("RHIZO_MARKER headroomd_domain failed reason=selinux-mode mode-file=%s errno=%d", path, errno);
		return -1;
	}
	size_t n = fread(buf, 1, sizeof(buf) - 1, f);
	fclose(f);
	buf[n] = 0;
	while (n && buf[n - 1] == '\n')
		buf[--n] = 0;
	if (!strcmp(buf, "namespace"))
		return 1;
	if (!strcmp(buf, "host"))
		return 0;
	logmsg("RHIZO_MARKER headroomd_domain failed reason=selinux-mode mode-file=%s value='%s'", path, buf);
	return -1;
}

// re-exec into the HEADROOMD_CTX domain
static void enter_domain(char **argv)
{
	struct stat st;
	int ns = selinux_namespace_mode();
	if (ns < 0)
		exit(SELINUX_MODE_EXIT);
	if (ns) {
		logmsg("RHIZO_MARKER headroomd_domain state=no-selinux mode=namespace want=%s", HEADROOMD_CTX);
		return;
	}
	if (stat(g_selinuxfs, &st) && errno == ENOENT) {
		logmsg("RHIZO_MARKER headroomd_domain state=no-selinux want=%s", HEADROOMD_CTX);
		return;
	}
	char cur[128];
	if (read_text(g_attr_current, cur, sizeof cur) < 0)
		cur[0] = 0;
	trim_ctx(cur);
	if (!strcmp(cur, HEADROOMD_CTX)) {
		unsetenv(ENTERING_ENV);
		logmsg("RHIZO_MARKER headroomd_domain entered=%s", HEADROOMD_CTX);
		return;
	}
	if (!strcmp(cur, "kernel")) {
		logmsg("RHIZO_MARKER headroomd_domain state=deferred current=%s want=%s", cur, HEADROOMD_CTX);
		return;
	}
	if (!strcmp(cur, "u:r:kernel:s0") || getenv(ENTERING_ENV)) {
		logmsg("RHIZO_MARKER headroomd_domain failed reason=%s current=%s want=%s",
		       getenv(ENTERING_ENV) ? "domain-refused" : "domain-kernel", cur, HEADROOMD_CTX);
		exit(1);
	}
	if (write_text("/proc/self/attr/exec", HEADROOMD_CTX)) {
		logmsg("RHIZO_MARKER headroomd_domain failed reason=attr-exec errno=%d current=%s", errno, cur);
		exit(1);
	}
	setenv(ENTERING_ENV, "1", 1);
	char exe[512];
	ssize_t n = readlink("/proc/self/exe", exe, sizeof exe - 1);
	if (n < 0) {
		logmsg("readlink /proc/self/exe failed (%s)", strerror(errno));
		exit(1);
	}
	exe[n] = 0;
	execv(exe, argv);
	logmsg("execv %s failed (%s)", exe, strerror(errno));
	exit(1);
}

// sendto READY=1 on NOTIFY_SOCKET
static void sd_notify_ready(void)
{
	const char *path = getenv("NOTIFY_SOCKET");
	if (!path || !*path)
		return;
	struct sockaddr_un a;
	memset(&a, 0, sizeof a);
	a.sun_family = AF_UNIX;
	size_t l = strlen(path);
	if (l >= sizeof a.sun_path)
		return;
	memcpy(a.sun_path, path, l);
	if (path[0] == '@')
		a.sun_path[0] = 0;
	int s = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
	if (s < 0)
		return;
	if (sendto(s, "READY=1", 7, 0, (struct sockaddr *)&a, (socklen_t)(offsetof(struct sockaddr_un, sun_path) + l)) < 0)
		logmsg("sendto NOTIFY_SOCKET failed (%s)", strerror(errno));
	close(s);
}

static volatile sig_atomic_t g_stop;
static void on_signal(int sig) { (void)sig; g_stop = 1; }

struct cfg {
	const char *socket_path, *status_path;
};

// create, bind and listen on the daemon socket
static int listen_socket(const char *path)
{
	struct sockaddr_un a;
	memset(&a, 0, sizeof a);
	a.sun_family = AF_UNIX;
	if (strlen(path) >= sizeof a.sun_path) {
		logmsg("socket path %s is longer than sun_path", path);
		return -1;
	}
	strcpy(a.sun_path, path);
	int s = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
	if (s < 0) {
		logmsg("socket failed (%s)", strerror(errno));
		return -1;
	}
	unlink(path);
	if (bind(s, (struct sockaddr *)&a, sizeof a) || chmod(path, 0666) || listen(s, 8)) {
		logmsg("bind, chmod or listen failed for %s (%s)", path, strerror(errno));
		close(s);
		return -1;
	}
	return s;
}

// read one /proc/stat sample into the ring
static int take_sample(struct ring *r)
{
	static u64 last_taken;
	static u32 last_ncpu;
	static long hz;
	char buf[8192];
	u64 taken, idle, avail, total;
	u64 ns = boottime_ns();
	int n = read_text("/proc/stat", buf, sizeof buf);
	if (n <= 0) {
		note_error("failed to read /proc/stat (%s)", n < 0 ? strerror(errno) : "empty");
		goto fail;
	}
	char *nl = strchr(buf, '\n');
	if (!nl) {
		note_error("/proc/stat has no newline in the first %d bytes", n);
		goto fail;
	}
	u32 ncpu = count_cpus(nl + 1);
	*nl = 0;
	if (parse_cpu_line(buf, &taken, &idle)) {
		note_error("failed to parse cpu line %.100s", buf);
		goto fail;
	}
	if (!hz)
		hz = sysconf(_SC_CLK_TCK);
	if (ncpu == 0 || hz <= 0) {
		note_error("/proc/stat ncpu=%u _SC_CLK_TCK=%ld", ncpu, hz);
		goto fail;
	}
	if (r->pushed && counters_restart(ncpu, last_ncpu, taken, last_taken))
		r->pushed = 0;
	last_taken = taken;
	last_ncpu = ncpu;
	wall_counters(taken, ns, ncpu, hz, &avail, &total);
	ring_push(r, avail, total, ns);
	g_stats.samples++;
	g_stats.newest_ns = ns;
	return 0;
fail:
	g_stats.sample_errors++;
	r->pushed = 0;
	return -1;
}

// read the peer security context into ctx
static int peer_context(int fd, char *ctx, size_t cap)
{
	socklen_t l = (socklen_t)(cap - 1);
	if (getsockopt(fd, SOL_SOCKET, SO_PEERSEC, ctx, &l) < 0)
		return -1;
	ctx[l] = 0;
	trim_ctx(ctx);
	return 0;
}

// count, log and close a refused peer
static void refuse(int fd, int pid, const char *ctx, const char *reason)
{
	g_stats.refused++;
	logmsg("refused peer pid=%d context=%s why=%s", pid, ctx, reason);
	close(fd);
}

// call accept4 for pending connections
static void accept_new(int lfd, int *clients, int *nclients)
{
	for (;;) {
		int fd = accept4(lfd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
		if (fd < 0) {
			if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR && errno != ECONNABORTED)
				note_error("accept4 failed (%s)", strerror(errno));
			return;
		}
		struct ucred cr;
		socklen_t l = sizeof cr;
		char ctx[128] = "", reason[256] = "";
		if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cr, &l) < 0 || cr.pid <= 0) {
			refuse(fd, 0, "unknown", "getsockopt SO_PEERCRED failed");
			continue;
		}
		if (peer_context(fd, ctx, sizeof ctx) < 0) {
			snprintf(reason, sizeof reason, "getsockopt SO_PEERSEC failed (%s)", strerror(errno));
			refuse(fd, cr.pid, "unreadable", reason);
			continue;
		}
		if (strcmp(ctx, POWER_CTX)) {
			refuse(fd, cr.pid, ctx, "context is not " POWER_CTX);
			continue;
		}
		int in_sandbox = peer_sandbox(cr.pid, reason, sizeof reason) == 0;
		if (!peer_allowed(ctx, in_sandbox)) {
			refuse(fd, cr.pid, ctx, reason);
			continue;
		}
		if (*nclients >= MAX_CLIENTS) {
			refuse(fd, cr.pid, ctx, "nclients == MAX_CLIENTS");
			continue;
		}
		clients[(*nclients)++] = fd;
	}
}

// close clients[i] and remove clients[i] from clients
static void drop_client(int *clients, int *nclients, int i)
{
	close(clients[i]);
	clients[i] = clients[--*nclients];
}

// recv a packet and call send with the reply
static int serve_client(const struct ring *r, int fd)
{
	char req[REQ_MAX + 1], rep[REPLY_MAX];
	ssize_t n = recv(fd, req, sizeof req, MSG_DONTWAIT | MSG_TRUNC);
	if (n == 0)
		return -1;
	if (n < 0) {
		if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)
			return 0;
		note_error("recv failed (%s)", strerror(errno));
		return -1;
	}
	size_t rl = handle_request(r, req, (size_t)n > sizeof req ? sizeof req : (size_t)n, rep, sizeof rep);
	if (rl == 0) {
		note_error("reply exceeds %zu bytes", sizeof rep);
		return -1;
	}
	g_stats.requests++;
	if (send(fd, rep, rl, MSG_NOSIGNAL | MSG_DONTWAIT) != (ssize_t)rl) {
		note_error("send failed (%s)", strerror(errno));
		return -1;
	}
	return 0;
}

// serve headroom packets until g_stop is set
static int run_daemon(const struct cfg *cfg)
{
	struct sigaction sa;
	memset(&sa, 0, sizeof sa);
	sa.sa_handler = on_signal;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	signal(SIGPIPE, SIG_IGN);

	static struct ring ring;
	if (take_sample(&ring))
		return 1;
	int lfd = listen_socket(cfg->socket_path);
	if (lfd < 0)
		return 1;
	int tfd = timerfd_create(CLOCK_BOOTTIME, TFD_NONBLOCK | TFD_CLOEXEC);
	if (tfd < 0) {
		logmsg("timerfd_create failed (%s)", strerror(errno));
		close(lfd);
		return 1;
	}
	u64 first = boottime_ns() + (u64)P_MS * 1000000ULL;
	struct itimerspec its = {
		.it_interval = { 0, (long)P_MS * 1000000L },
		.it_value = { (time_t)(first / 1000000000ULL), (long)(first % 1000000000ULL) },
	};
	if (timerfd_settime(tfd, TFD_TIMER_ABSTIME, &its, NULL)) {
		logmsg("timerfd_settime failed (%s)", strerror(errno));
		close(tfd);
		close(lfd);
		return 1;
	}
	write_status(cfg->status_path);
	logmsg("RHIZO_MARKER headroomd_ready period_ms=%d ring=%d socket=%s", P_MS, RING_N, cfg->socket_path);
	sd_notify_ready();

	int clients[MAX_CLIENTS], nclients = 0;
	int rc = 0;
	while (!g_stop) {
		struct pollfd pf[2 + MAX_CLIENTS];
		pf[0] = (struct pollfd){ tfd, POLLIN, 0 };
		pf[1] = (struct pollfd){ lfd, POLLIN, 0 };
		for (int i = 0; i < nclients; i++)
			pf[2 + i] = (struct pollfd){ clients[i], POLLIN, 0 };
		if (poll(pf, (nfds_t)(2 + nclients), -1) < 0) {
			if (errno == EINTR)
				continue;
			logmsg("poll failed (%s)", strerror(errno));
			rc = 1;
			break;
		}
		if (pf[0].revents & POLLIN) {
			u64 exp;
			if (read(tfd, &exp, sizeof exp) == (ssize_t)sizeof exp) {
				if (exp > 1)
					note_error("sample timer overran by %llu periods", (unsigned long long)(exp - 1));
				take_sample(&ring);
				if (g_stats.samples % STATUS_EVERY == 0 || g_stats.sample_errors)
					write_status(cfg->status_path);
			}
		}
		for (int i = nclients - 1; i >= 0; i--) {
			short ev = pf[2 + i].revents;
			if (ev && ((ev & (POLLERR | POLLNVAL)) || serve_client(&ring, clients[i]) < 0))
				drop_client(clients, &nclients, i);
		}
		if (pf[1].revents & POLLIN)
			accept_new(lfd, clients, &nclients);
		g_stats.clients = nclients;
	}
	for (int i = 0; i < nclients; i++)
		close(clients[i]);
	close(tfd);
	close(lfd);
	unlink(cfg->socket_path);
	write_status(cfg->status_path);
	return rc;
}

// print the usage text to stderr
static void usage(void)
{
	fputs("rhizo-headroomd [--socket PATH] [--status-path PATH]\n", stderr);
}

// parse the options and run run_daemon
int main(int argc, char **argv)
{
	struct cfg cfg = { "/run/rhizo-headroom/headroomd", "/run/rhizo-headroomd/status.json" };
	for (int i = 1; i < argc; i++) {
		const char *a = argv[i];
		int has = i + 1 < argc;
		if (!strcmp(a, "--socket") && has)
			cfg.socket_path = argv[++i];
		else if (!strcmp(a, "--status-path") && has)
			cfg.status_path = argv[++i];
		else {
			usage();
			return 2;
		}
	}
	enter_domain(argv);
	return run_daemon(&cfg);
}
