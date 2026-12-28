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
#include <sys/wait.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

typedef uint64_t u64;
typedef int64_t s64;
typedef uint32_t u32;
typedef uint16_t u16;
typedef uint8_t u8;

#define FLOOR_NS 500000ULL
#define SELINUX_MODE_EXIT 78
#define GAP_NS 1000000ULL
#define MAX_SPAN_NS 100000000ULL
#define DELAYED_WP_US 2000ULL
#define WATERMARK_NS 5000000ULL
#define TICK_NS 20000000ULL
#define SPAN_SCAN_NS 10000000ULL
#define RESCAN_NS 2000000000ULL
#define RESCAN_MIN_NS 250000000ULL
#define C_INTERVAL_NS 200000000ULL
#define STATS_NS 100000000ULL
#define STATUS_NS 1000000000ULL
#define PKT_MAX 4096
#define CONN_QUEUE_MAX (4u << 20)
#define QUEUE_CAP_EVENTS 65536
#define NAME_MAX_ANDROID 127
#define TASK_TAB_BITS 16
#define TASK_CAP 2000000

#define INIT_CTX "u:r:init:s0"
#define HOST_DELAY_CTX "u:r:rhizo_host_delay:s0"
#define DELAYD_CTX "u:r:rhizo_delayd:s0"
#define ENTERING_ENV "RHIZO_DELAYD_ENTERING"

// return the boottime clock in nanoseconds
static u64 boottime_ns(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_BOOTTIME, &ts);
	return (u64)ts.tv_sec * 1000000000ULL + (u64)ts.tv_nsec;
}

static int g_quiet;

// print "[rhizo-delayd] " and fmt to stderr unless g_quiet is set
static void logmsg(const char *fmt, ...)
{
	va_list ap;
	if (g_quiet)
		return;
	va_start(ap, fmt);
	fputs("[rhizo-delayd] ", stderr);
	vfprintf(stderr, fmt, ap);
	fputc('\n', stderr);
	va_end(ap);
	fflush(stderr);
}

// print out of memory and call _exit(70) when q is NULL
static void *oom_check(void *q)
{
	if (!q) {
		fputs("[rhizo-delayd] out of memory\n", stderr);
		_exit(70);
	}
	return q;
}

// call realloc and exit when realloc returns NULL
static void *xrealloc(void *p, size_t n)
{
	return oom_check(realloc(p, n ? n : 1));
}

// call calloc and exit when calloc returns NULL
static void *xcalloc(size_t n, size_t m)
{
	return oom_check(calloc(n ? n : 1, m ? m : 1));
}

// read a file into a buffer and return the byte count, or -1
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

// write a string to an existing file and return 0 on success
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

// copy src into dst
static void scopy(char *dst, size_t cap, const char *src)
{
	size_t n = strlen(src);
	if (n >= cap)
		n = cap - 1;
	memcpy(dst, src, n);
	dst[n] = 0;
}

// read a 32-bit value from unaligned bytes
static u32 rd32(const u8 *p) { u32 v; memcpy(&v, p, 4); return v; }
// read a 64-bit value from unaligned bytes
static u64 rd64(const u8 *p) { u64 v; memcpy(&v, p, 8); return v; }

// replace bytes <= ' ' and 0x7f in s with '_'
static void sanitize_name(char *s)
{
	for (; *s; s++)
		if ((unsigned char)*s <= ' ' || *s == 0x7f)
			*s = '_';
}

#define MAX_FIELDS 32
#define PRINT_FMT_CAP 4096

struct field {
	char name[40];
	int off, size, sgn;
	int loc;
};

struct evfmt {
	char name[40];
	int id;
	int nf;
	struct field f[MAX_FIELDS];
	char print_fmt[PRINT_FMT_CAP];
};

struct pagefmt {
	int ts_off, commit_off, commit_size, data_off, data_size, page_size;
	int type_padding, type_extend, type_stamp, data_max;
};

enum evk { K_SWITCH, K_WAKING, K_WAKEUP, K_WAKEUP_NEW, K_MIGRATE, K_FORK, K_EXIT, N_EV, K_LOSS = N_EV };

static const char *const EV_NAMES[N_EV] = {
	"sched_switch", "sched_waking", "sched_wakeup", "sched_wakeup_new",
	"sched_migrate_task", "sched_process_fork", "sched_process_exit",
};

// copy the next line into line
static int next_line(const char **pp, char *line, size_t cap)
{
	const char *p = *pp;
	if (!*p)
		return 0;
	size_t n = 0;
	while (*p && *p != '\n') {
		if (n + 1 < cap)
			line[n++] = *p;
		p++;
	}
	line[n] = 0;
	if (*p == '\n')
		p++;
	*pp = p;
	return 1;
}

// parse the number after a key in a line
static int num_after(const char *line, const char *key, long *out)
{
	const char *p = strstr(line, key);
	if (!p)
		return -1;
	p += strlen(key);
	while (*p == ' ' || *p == '\t')
		p++;
	char *end;
	long v = strtol(p, &end, 10);
	if (end == p)
		return -1;
	*out = v;
	return 0;
}

// parse a trace format field line
static int parse_field_line(const char *line, struct field *f)
{
	const char *fp = strstr(line, "field:");
	if (!fp)
		return 0;
	fp += 6;
	const char *semi = strchr(fp, ';');
	if (!semi)
		return 0;
	long off, size, sgn = 0;
	if (num_after(semi, "offset:", &off) || num_after(semi, "size:", &size))
		return 0;
	num_after(semi, "signed:", &sgn);
	const char *e = semi;
	while (e > fp && (e[-1] == ' ' || e[-1] == '\t'))
		e--;
	if (e > fp && e[-1] == ']') {
		while (e > fp && e[-1] != '[')
			e--;
		if (e > fp)
			e--;
	}
	const char *b = e;
	while (b > fp && (isalnum((unsigned char)b[-1]) || b[-1] == '_'))
		b--;
	if (b == e || (size_t)(e - b) >= sizeof f->name)
		return 0;
	memcpy(f->name, b, (size_t)(e - b));
	f->name[e - b] = 0;
	f->off = (int)off;
	f->size = (int)size;
	f->sgn = (int)sgn;
	f->loc = 0;
	for (const char *q = fp; q + 9 <= b; q++)
		if (!strncmp(q, "__data_loc", 10) || !strncmp(q, "__rel_loc", 9)) {
			f->loc = q[2] == 'd' ? 1 : 2;
			break;
		}
	return 1;
}

// parse the ring buffer header page format
static int parse_header_page(const char *text, struct pagefmt *pf)
{
	char line[512];
	struct field f;
	int have_ts = 0, have_commit = 0, have_data = 0;
	for (const char *p = text; next_line(&p, line, sizeof line);) {
		if (!parse_field_line(line, &f))
			continue;
		if (!strcmp(f.name, "timestamp")) {
			pf->ts_off = f.off;
			have_ts = f.size == 8;
		} else if (!strcmp(f.name, "commit")) {
			pf->commit_off = f.off;
			pf->commit_size = f.size;
			have_commit = f.size == 4 || f.size == 8;
		} else if (!strcmp(f.name, "data")) {
			pf->data_off = f.off;
			pf->data_size = f.size;
			have_data = f.size > 0;
		}
	}
	if (!have_ts || !have_commit || !have_data)
		return -1;
	pf->page_size = pf->data_off + pf->data_size;
	return 0;
}

// parse the ring buffer header_event format
static int parse_header_event(const char *text, struct pagefmt *pf)
{
	char line[256];
	long v;
	int got = 0, tl = 0, td = 0;
	for (const char *p = text; next_line(&p, line, sizeof line);) {
		const char *s = line;
		while (*s == ' ' || *s == '\t')
			s++;
		if (!strncmp(s, "type_len", 8) && strstr(s, "bits") && !num_after(s, ":", &v))
			tl = (int)v;
		else if (!strncmp(s, "time_delta", 10) && strstr(s, "bits") && !num_after(s, ":", &v))
			td = (int)v;
		else if (!strncmp(s, "padding", 7) && !num_after(s, "==", &v))
			pf->type_padding = (int)v, got |= 1;
		else if (!strncmp(s, "time_extend", 11) && !num_after(s, "==", &v))
			pf->type_extend = (int)v, got |= 2;
		else if (!strncmp(s, "time_stamp", 10) && !num_after(s, "==", &v))
			pf->type_stamp = (int)v, got |= 4;
		else if (!strncmp(s, "data max", 8) && !num_after(s, "==", &v))
			pf->data_max = (int)v, got |= 8;
	}
	return (got == 15 && tl == 5 && td == 27) ? 0 : -1;
}

// parse the format text of an event
static int parse_event_format(const char *text, struct evfmt *ev)
{
	char line[PRINT_FMT_CAP + 32];
	memset(ev, 0, sizeof *ev);
	ev->id = -1;
	for (const char *p = text; next_line(&p, line, sizeof line);) {
		if (!strncmp(line, "name:", 5)) {
			const char *s = line + 5;
			while (*s == ' ' || *s == '\t')
				s++;
			scopy(ev->name, sizeof ev->name, s);
		} else if (!strncmp(line, "ID:", 3)) {
			ev->id = atoi(line + 3);
		} else if (!strncmp(line, "print fmt:", 10)) {
			const char *s = line + 10;
			while (*s == ' ')
				s++;
			scopy(ev->print_fmt, sizeof ev->print_fmt, s);
		} else if (ev->nf < MAX_FIELDS && parse_field_line(line, &ev->f[ev->nf])) {
			ev->nf++;
		}
	}
	return (ev->id >= 0 && ev->nf > 0) ? 0 : -1;
}

struct fref {
	int off, size, sgn;
};

struct layout {
	struct pagefmt pg;
	int id[N_EV];
	struct fref sw_prev, sw_next, sw_state;
	struct fref wk_pid[3], wk_cpu[3];
	struct fref mg_pid, mg_orig, mg_dest;
	struct fref fk_parent, fk_child;
	struct fref ex_pid;
	u64 run_mask;
	u64 preempt_flag;
	int fmt_default;
	struct evfmt evfmt[N_EV];
};

// copy off, size and sgn of field name in ev into r
static int bind_field(const struct evfmt *ev, const char *name, struct fref *r)
{
	for (int i = 0; i < ev->nf; i++)
		if (!strcmp(ev->f[i].name, name)) {
			r->off = ev->f[i].off;
			r->size = ev->f[i].size;
			r->sgn = ev->f[i].sgn;
			return 0;
		}
	logmsg("event %s has no field %s", ev->name, name);
	return -1;
}

// expression text with error flag
struct ex {
	const char *p;
	int err;
};
static u64 ex_or(struct ex *x);
// skip spaces and tabs in an expression
static void ex_ws(struct ex *x) { while (*x->p == ' ' || *x->p == '\t') x->p++; }
// parse a primary expression
static u64 ex_prim(struct ex *x)
{
	ex_ws(x);
	if (*x->p == '(') {
		x->p++;
		u64 v = ex_or(x);
		ex_ws(x);
		if (*x->p != ')')
			x->err = 1;
		else
			x->p++;
		return v;
	}
	if (*x->p == '~') {
		x->p++;
		return ~ex_prim(x);
	}
	if (isdigit((unsigned char)*x->p)) {
		char *end;
		u64 v = strtoull(x->p, &end, 0);
		x->p = end;
		while (*x->p == 'u' || *x->p == 'U' || *x->p == 'l' || *x->p == 'L')
			x->p++;
		return v;
	}
	x->err = 1;
	return 0;
}
// parse additions and subtractions
static u64 ex_add(struct ex *x)
{
	u64 v = ex_prim(x);
	for (;;) {
		ex_ws(x);
		if (*x->p == '+') { x->p++; v += ex_prim(x); }
		else if (*x->p == '-') { x->p++; v -= ex_prim(x); }
		else return v;
	}
}
// parse shifts
static u64 ex_shift(struct ex *x)
{
	u64 v = ex_add(x);
	for (;;) {
		ex_ws(x);
		if (x->p[0] == '<' && x->p[1] == '<') { x->p += 2; v <<= (ex_add(x) & 63); }
		else if (x->p[0] == '>' && x->p[1] == '>') { x->p += 2; v >>= (ex_add(x) & 63); }
		else return v;
	}
}
// parse bitwise and
static u64 ex_and(struct ex *x)
{
	u64 v = ex_shift(x);
	for (;;) {
		ex_ws(x);
		if (x->p[0] == '&' && x->p[1] != '&') { x->p++; v &= ex_shift(x); }
		else return v;
	}
}
// parse bitwise or
static u64 ex_or(struct ex *x)
{
	u64 v = ex_and(x);
	for (;;) {
		ex_ws(x);
		if (x->p[0] == '|' && x->p[1] != '|') { x->p++; v |= ex_and(x); }
		else return v;
	}
}

// set run_mask and preempt_flag from the print fmt
static void bind_state_masks(struct layout *L, const struct evfmt *sw)
{
	static const char key[] = "REC->prev_state & ";
	const char *first = strstr(sw->print_fmt, key), *last = NULL;
	for (const char *p = first; p; p = strstr(p + 1, key))
		last = p;
	L->run_mask = 0xff;
	L->preempt_flag = 0x100;
	L->fmt_default = 1;
	if (!first || first == last)
		return;
	struct ex a = { first + sizeof key - 1, 0 }, b = { last + sizeof key - 1, 0 };
	u64 mask = ex_shift(&a), flag = ex_shift(&b);
	if (a.err || b.err || !mask || !flag)
		return;
	L->run_mask = mask;
	L->preempt_flag = flag;
	L->fmt_default = 0;
}

// build the layout of the header page and the event formats
static int layout_build(struct layout *L, const char *header_page, const char *header_event,
			const char *const fmt_text[N_EV])
{
	memset(L, 0, sizeof *L);
	if (parse_header_page(header_page, &L->pg)) {
		logmsg("failed to parse header_page");
		return -1;
	}
	if (parse_header_event(header_event, &L->pg)) {
		logmsg("header_event is not the compressed 5/27-bit header");
		return -1;
	}
	struct evfmt *ev = L->evfmt;
	for (int i = 0; i < N_EV; i++) {
		if (parse_event_format(fmt_text[i], &ev[i])) {
			logmsg("failed to parse the format of %s", EV_NAMES[i]);
			return -1;
		}
		L->id[i] = ev[i].id;
	}
	int bad = 0;
	bad |= bind_field(&ev[K_SWITCH], "prev_pid", &L->sw_prev);
	bad |= bind_field(&ev[K_SWITCH], "next_pid", &L->sw_next);
	bad |= bind_field(&ev[K_SWITCH], "prev_state", &L->sw_state);
	for (int i = 0; i < 3; i++) {
		bad |= bind_field(&ev[K_WAKING + i], "pid", &L->wk_pid[i]);
		bad |= bind_field(&ev[K_WAKING + i], "target_cpu", &L->wk_cpu[i]);
	}
	bad |= bind_field(&ev[K_MIGRATE], "pid", &L->mg_pid);
	bad |= bind_field(&ev[K_MIGRATE], "orig_cpu", &L->mg_orig);
	bad |= bind_field(&ev[K_MIGRATE], "dest_cpu", &L->mg_dest);
	bad |= bind_field(&ev[K_FORK], "parent_pid", &L->fk_parent);
	bad |= bind_field(&ev[K_FORK], "child_pid", &L->fk_child);
	bad |= bind_field(&ev[K_EXIT], "pid", &L->ex_pid);
	if (bad)
		return -1;
	bind_state_masks(L, &ev[K_SWITCH]);
	return 0;
}

struct rawev {
	u64 ts;
	int cpu;
	int id;
	const u8 *rec;
	unsigned len;
};
typedef void (*raw_cb)(void *ctx, const struct rawev *r);

struct decode_stats {
	u64 pages, events, padding, malformed, missed_pages, missed_events;
};

#define RB_MISSED_EVENTS (1u << 31)
#define RB_MISSED_STORED (1u << 30)

// decode the events of a ring buffer page
static void decode_page(const struct pagefmt *pf, int cpu, const u8 *page, size_t n, raw_cb cb,
			void *ctx, struct decode_stats *st)
{
	if (n < (size_t)pf->page_size) {
		st->malformed++;
		return;
	}
	st->pages++;
	u64 ts = rd64(page + pf->ts_off);
	u64 commit = pf->commit_size == 8 ? rd64(page + pf->commit_off) : rd32(page + pf->commit_off);
	unsigned flags = (unsigned)(commit & (RB_MISSED_EVENTS | RB_MISSED_STORED));
	size_t len = (size_t)(commit & ~(u64)(RB_MISSED_EVENTS | RB_MISSED_STORED));
	if (len > (size_t)pf->data_size)
		len = (size_t)pf->data_size;
	const u8 *data = page + pf->data_off;
	if (flags & RB_MISSED_EVENTS) {
		st->missed_pages++;
		if ((flags & RB_MISSED_STORED) && len + 8 <= (size_t)pf->data_size)
			st->missed_events += rd64(data + len);
		struct rawev m = { ts, cpu, -1, NULL, 0 };
		cb(ctx, &m);
	}
	size_t off = 0;
	while (off + 4 <= len) {
		u32 h = rd32(data + off);
		int tl = (int)(h & 0x1f);
		u64 td = h >> 5;
		if (tl <= pf->data_max) {
			size_t size, hdr;
			if (tl == 0) {
				if (off + 8 > len) { st->malformed++; break; }
				u32 alen = rd32(data + off + 4);
				if (alen < 4) { st->malformed++; break; }
				size = (size_t)alen + 4;
				hdr = 8;
			} else {
				size = (size_t)tl * 4 + 4;
				hdr = 4;
			}
			if (off + size > len || size < hdr) { st->malformed++; break; }
			ts += td;
			if (size - hdr >= 2) {
				struct rawev r = { ts, cpu, (int)(rd32(data + off + hdr) & 0xffff), data + off + hdr,
						   (unsigned)(size - hdr) };
				st->events++;
				cb(ctx, &r);
			} else {
				st->malformed++;
			}
			off += size;
		} else if (tl == pf->type_padding) {
			if (td == 0)
				break;
			if (off + 8 > len)
				break;
			size_t size = (size_t)rd32(data + off + 4) + 4;
			if (size < 8 || off + size > len)
				break;
			ts += td;
			st->padding++;
			off += size;
		} else if (tl == pf->type_extend) {
			if (off + 8 > len) { st->malformed++; break; }
			ts += td + ((u64)rd32(data + off + 4) << 27);
			off += 8;
		} else if (tl == pf->type_stamp) {
			if (off + 8 > len) { st->malformed++; break; }
			ts = td + ((u64)rd32(data + off + 4) << 27);
			off += 8;
		} else {
			st->malformed++;
			break;
		}
	}
}

struct ev {
	u64 ts;
	int a, b, c, d;
	u8 kind;
	u16 cpu;
};

// read a field value from a record and return -1 when the field is out of range
static int fval(const u8 *rec, unsigned len, const struct fref *f, s64 *out)
{
	if (f->off < 0 || f->off + f->size > (int)len)
		return -1;
	const u8 *p = rec + f->off;
	switch (f->size) {
	case 1: *out = f->sgn ? (s64)(int8_t)p[0] : (s64)p[0]; break;
	case 2: { u16 v; memcpy(&v, p, 2); *out = f->sgn ? (s64)(int16_t)v : (s64)v; break; }
	case 4: { u32 v; memcpy(&v, p, 4); *out = f->sgn ? (s64)(int32_t)v : (s64)v; break; }
	case 8: { u64 v; memcpy(&v, p, 8); *out = (s64)v; break; }
	default: return -1;
	}
	return 0;
}

// convert a ring buffer record into an ev
static int raw_to_ev(const struct layout *L, const struct rawev *r, struct ev *o)
{
	int k;
	for (k = 0; k < N_EV; k++)
		if (L->id[k] == r->id)
			break;
	if (k == N_EV)
		return 0;
	memset(o, 0, sizeof *o);
	o->ts = r->ts;
	o->cpu = (u16)r->cpu;
	o->kind = (u8)k;
	s64 a = 0, b = 0, c = 0;
	int bad = 0;
	switch (k) {
	case K_SWITCH:
		bad |= fval(r->rec, r->len, &L->sw_prev, &a);
		bad |= fval(r->rec, r->len, &L->sw_next, &b);
		bad |= fval(r->rec, r->len, &L->sw_state, &c);
		c = ((u64)c & L->run_mask & ~L->preempt_flag) == 0;
		break;
	case K_WAKING: case K_WAKEUP: case K_WAKEUP_NEW:
		bad |= fval(r->rec, r->len, &L->wk_pid[k - K_WAKING], &a);
		bad |= fval(r->rec, r->len, &L->wk_cpu[k - K_WAKING], &b);
		break;
	case K_MIGRATE:
		bad |= fval(r->rec, r->len, &L->mg_pid, &a);
		bad |= fval(r->rec, r->len, &L->mg_orig, &b);
		bad |= fval(r->rec, r->len, &L->mg_dest, &c);
		break;
	case K_FORK:
		bad |= fval(r->rec, r->len, &L->fk_parent, &a);
		bad |= fval(r->rec, r->len, &L->fk_child, &b);
		break;
	default:
		bad |= fval(r->rec, r->len, &L->ex_pid, &a);
		break;
	}
	if (bad)
		return -1;
	o->a = (int)a;
	o->b = (int)b;
	o->c = (int)c;
	return 1;
}

struct evq {
	struct ev *v;
	size_t head, n, cap;
};

// append an event to a queue
static void evq_push(struct evq *q, const struct ev *e)
{
	if (q->head + q->n == q->cap) {
		if (q->head && q->head >= q->cap / 2) {
			memmove(q->v, q->v + q->head, q->n * sizeof *q->v);
			q->head = 0;
		} else {
			q->cap = q->cap ? q->cap * 2 : 1024;
			q->v = xrealloc(q->v, q->cap * sizeof *q->v);
		}
	}
	q->v[q->head + q->n++] = *e;
}

// table of /proc query functions
struct procops {
	void *ctx;
	int (*list_pids)(void *c, int **out);
	int (*list_tids)(void *c, int pid, int **out);
	int (*pid_ns)(void *c, int tid, u64 *ino);
	int (*nspid_last)(void *c, int tid, int *id);
	int (*ids)(void *c, int tid, int *ntgid, int *ntid);
	int (*attr)(void *c, int pid, char *buf, size_t n);
	int (*comm)(void *c, int tid, char *buf, size_t n);
	int (*pname)(void *c, int tid, char *buf, size_t n);
	int (*pid_ns_children)(void *c, int tid, u64 *ino);
};

struct namemap_ent {
	int key, used;
	char val[168];
};
struct namemap {
	struct namemap_ent *e;
	size_t cap, n;
};

static struct namemap_ent *nm_find(struct namemap *m, int key, int create);

// double the capacity of a name map and reinsert the entries
static void nm_grow(struct namemap *m)
{
	struct namemap old = *m;
	m->cap = old.cap ? old.cap * 2 : 64;
	m->e = xcalloc(m->cap, sizeof *m->e);
	m->n = 0;
	for (size_t i = 0; i < old.cap; i++)
		if (old.e[i].used) {
			struct namemap_ent *d = nm_find(m, old.e[i].key, 1);
			memcpy(d->val, old.e[i].val, sizeof d->val);
		}
	free(old.e);
}

// find the entry of a key in a name map and create the entry when create is set
static struct namemap_ent *nm_find(struct namemap *m, int key, int create)
{
	if (!m->cap || (create && (m->n + 1) * 2 > m->cap)) {
		if (!create && !m->cap)
			return NULL;
		nm_grow(m);
	}
	size_t i = ((u32)key * 2654435761u) & (m->cap - 1);
	for (;; i = (i + 1) & (m->cap - 1)) {
		struct namemap_ent *x = &m->e[i];
		if (!x->used) {
			if (!create)
				return NULL;
			x->used = 1;
			x->key = key;
			x->val[0] = 0;
			m->n++;
			return x;
		}
		if (x->key == key)
			return x;
	}
}

// return whether the entry for key equals val, and store val otherwise
static int nm_same(struct namemap *m, int key, const char *val)
{
	struct namemap_ent *x = nm_find(m, key, 1);
	if (!strcmp(x->val, val))
		return 1;
	snprintf(x->val, sizeof x->val, "%s", val);
	return 0;
}

// return whether the entry for key in a name map is non-empty
static int nm_has(struct namemap *m, int key)
{
	struct namemap_ent *x = nm_find(m, key, 0);
	return x && x->val[0];
}

// clear the value of key in a name map
static void nm_forget(struct namemap *m, int key)
{
	struct namemap_ent *x = nm_find(m, key, 0);
	if (x)
		x->val[0] = 0;
}

// free a name map
static void nm_clear(struct namemap *m)
{
	free(m->e);
	memset(m, 0, sizeof *m);
}

// connection to an Android peer
struct conn {
	int fd;
	int dead;
	char pkt[PKT_MAX];
	size_t pktlen;
	u8 *q;
	size_t qhead, qlen, qcap;
	struct namemap pm, tm;
};

// allocate a connection for a descriptor
static struct conn *conn_new(int fd)
{
	struct conn *c = xcalloc(1, sizeof *c);
	c->fd = fd;
	return c;
}

// close and free a connection
static void conn_free(struct conn *c)
{
	if (!c)
		return;
	if (c->fd >= 0)
		close(c->fd);
	nm_clear(&c->pm);
	nm_clear(&c->tm);
	free(c->q);
	free(c);
}

// copy the packet into the connection queue
static void conn_flushpkt(struct conn *c)
{
	if (!c->pktlen)
		return;
	size_t need = c->qlen + 2 + c->pktlen;
	if (need > CONN_QUEUE_MAX) {
		c->dead = 1;
		c->pktlen = 0;
		return;
	}
	if (c->qhead + need > c->qcap) {
		if (c->qhead) {
			memmove(c->q, c->q + c->qhead, c->qlen);
			c->qhead = 0;
		}
		if (need > c->qcap) {
			c->qcap = need * 2;
			c->q = xrealloc(c->q, c->qcap);
		}
	}
	u16 l = (u16)c->pktlen;
	memcpy(c->q + c->qhead + c->qlen, &l, 2);
	memcpy(c->q + c->qhead + c->qlen + 2, c->pkt, c->pktlen);
	c->qlen += 2 + c->pktlen;
	c->pktlen = 0;
}

// append a line to the connection's packet and flush the packet past PKT_MAX
static void conn_raw(struct conn *c, const char *line, size_t len)
{
	if (c->pktlen + len > PKT_MAX)
		conn_flushpkt(c);
	memcpy(c->pkt + c->pktlen, line, len);
	c->pktlen += len;
}

// format a line and append the line to the connection's packet
static void conn_line(struct conn *c, const char *fmt, ...)
{
	char tmp[512];
	va_list ap;
	va_start(ap, fmt);
	int n = vsnprintf(tmp, sizeof tmp, fmt, ap);
	va_end(ap);
	if (n <= 0 || (size_t)n >= sizeof tmp)
		return;
	conn_raw(c, tmp, (size_t)n);
}

// call send for the queued packets
static void conn_send(struct conn *c)
{
	conn_flushpkt(c);
	while (c->fd >= 0 && c->qlen && !c->dead) {
		u16 l;
		memcpy(&l, c->q + c->qhead, 2);
		ssize_t r = send(c->fd, c->q + c->qhead + 2, l, MSG_DONTWAIT | MSG_NOSIGNAL);
		if (r < 0) {
			if (errno == EINTR)
				continue;
			if (errno != EAGAIN && errno != EWOULDBLOCK)
				c->dead = 1;
			return;
		}
		c->qhead += 2 + (size_t)l;
		c->qlen -= 2 + (size_t)l;
	}
	if (!c->qlen)
		c->qhead = 0;
}

struct sbx;

struct aproc {
	struct aproc *next;
	struct sbx *sb;
	int apid;
	char name[NAME_MAX_ANDROID + 1];
	u64 work_periods, host_delayed;
	u64 sent_wp, sent_hd;
	u64 last_c;
	int c_ever;
	int nthreads;
};

struct sbx {
	struct sbx *next;
	u64 ino;
	int alive, seen;
	int nthreads;
	struct aproc *procs;
	struct conn *conn;
};

struct nsv {
	struct nsv *next;
	u64 ino;
	int sandbox, seen;
};

enum tstate { ST_SLEEP, ST_RUNNABLE, ST_RUNNING };

struct task {
	struct task *hnext;
	int tid;
	int ns_known;
	u64 ino;
	struct sbx *sb;
	struct aproc *proc;
	int apid, atid;
	char comm[40];
	enum tstate state;
	int cpu;
	u64 last_ts;
	struct task *lnext, *lprev;
	int ep_open;
	u64 ep_start, ep_held, ep_gap, ep_last_held;
	u64 wp, wp_held;
	int wp_active;
};

struct engine {
	const struct procops *ops;
	int self_pid;
	u64 self_ino;
	int ncpu;
	int *occ;
	u8 *lossy;
	struct task **run;
	struct task **rl;
	struct task **tab;
	size_t ntasks;
	struct sbx *sbs;
	struct nsv *nsvs;
	u64 now, next_scan;
	int rescan_wanted;
	u64 events, lost_pages, lost_drops, late, malformed, unresolved, records, dropped_conns;
};

// initialize an engine with process operations and a CPU count
static void eng_init(struct engine *e, const struct procops *ops, int self_pid, int ncpu)
{
	memset(e, 0, sizeof *e);
	e->ops = ops;
	e->self_pid = self_pid;
	e->ncpu = ncpu;
	e->occ = xcalloc((size_t)ncpu, sizeof *e->occ);
	e->lossy = xcalloc((size_t)ncpu, sizeof *e->lossy);
	e->run = xcalloc((size_t)ncpu, sizeof *e->run);
	e->rl = xcalloc((size_t)ncpu, sizeof *e->rl);
	e->tab = xcalloc((size_t)1 << TASK_TAB_BITS, sizeof *e->tab);
	if (ops->pid_ns(ops->ctx, self_pid, &e->self_ino) < 0)
		e->self_ino = 0;
}

// return the hash slot of a task id
static size_t tab_slot(int tid) { return ((u32)tid * 2654435761u) >> (32 - TASK_TAB_BITS); }

// find a task by id
static struct task *task_find(struct engine *e, int tid)
{
	for (struct task *t = e->tab[tab_slot(tid)]; t; t = t->hnext)
		if (t->tid == tid)
			return t;
	return NULL;
}

// find a live sandbox by pid namespace inode
static struct sbx *sbx_find(struct engine *e, u64 ino)
{
	for (struct sbx *s = e->sbs; s; s = s->next)
		if (s->ino == ino && s->alive)
			return s;
	return NULL;
}

// find a namespace view by inode
static struct nsv *nsv_find(struct engine *e, u64 ino)
{
	for (struct nsv *v = e->nsvs; v; v = v->next)
		if (v->ino == ino)
			return v;
	return NULL;
}

// set the process name from argv0
static void load_pname(struct engine *e, int tid, struct aproc *p)
{
	char b[NAME_MAX_ANDROID + 1];
	if (e->ops->pname(e->ops->ctx, tid, b, sizeof b) == 0 && b[0]) {
		sanitize_name(b);
		snprintf(p->name, sizeof p->name, "%s", b);
	}
}

// set the thread name from /proc/<tid>/comm
static void load_comm(struct engine *e, struct task *t)
{
	char b[NAME_MAX_ANDROID + 1];
	if (e->ops->comm(e->ops->ctx, t->tid, b, 40) == 0 && b[0]) {
		sanitize_name(b);
		scopy(t->comm, sizeof t->comm, b);
	}
}

// find or create an Android process of a sandbox
static struct aproc *proc_get(struct engine *e, struct sbx *sb, int apid, int host_tid)
{
	for (struct aproc *p = sb->procs; p; p = p->next)
		if (p->apid == apid)
			return p;
	struct aproc *p = xcalloc(1, sizeof *p);
	p->sb = sb;
	p->apid = apid;
	snprintf(p->name, sizeof p->name, "_");
	load_pname(e, host_tid, p);
	p->next = sb->procs;
	sb->procs = p;
	return p;
}

// set the Android pid and tid
static int resolve_ids(struct engine *e, struct task *t)
{
	if (t->proc)
		return 0;
	int ntgid, ntid;
	if (!t->sb || e->ops->ids(e->ops->ctx, t->tid, &ntgid, &ntid) < 0)
		return -1;
	t->apid = ntgid;
	t->atid = ntid;
	t->proc = proc_get(e, t->sb, ntgid, t->tid);
	t->proc->nthreads++;
	snprintf(t->comm, sizeof t->comm, "_");
	load_comm(e, t);
	return 0;
}

// reload the comm and process name of a task
static void refresh_names(struct engine *e, struct task *t)
{
	load_comm(e, t);
	if (t->proc)
		load_pname(e, t->tid, t->proc);
}

// attach a task to a sandbox and set the task state to ST_SLEEP
static void attach_sandbox(struct engine *e, struct task *t, struct sbx *sb)
{
	t->sb = sb;
	t->state = ST_SLEEP;
	t->cpu = 0;
	sb->nthreads++;
	resolve_ids(e, t);
}

// set the sandbox of a thread
static void resolve_ns(struct engine *e, struct task *t)
{
	u64 ino;
	t->ns_known = 1;
	t->sb = NULL;
	if (e->ops->pid_ns(e->ops->ctx, t->tid, &ino) < 0)
		return;
	t->ino = ino;
	if (ino == e->self_ino)
		return;
	struct sbx *sb = sbx_find(e, ino);
	if (sb)
		attach_sandbox(e, t, sb);
	else if (!nsv_find(e, ino))
		e->rescan_wanted = 1;
}

// add a task to the task table
static struct task *task_new(struct engine *e, int tid)
{
	if (e->ntasks >= TASK_CAP) {
		for (size_t i = 0; i < ((size_t)1 << TASK_TAB_BITS); i++) {
			struct task **pp = &e->tab[i];
			while (*pp) {
				struct task *t = *pp;
				if (!t->sb) {
					*pp = t->hnext;
					free(t);
					e->ntasks--;
				} else {
					pp = &t->hnext;
				}
			}
		}
	}
	struct task *t = xcalloc(1, sizeof *t);
	t->tid = tid;
	size_t s = tab_slot(tid);
	t->hnext = e->tab[s];
	e->tab[s] = t;
	e->ntasks++;
	return t;
}

// find a task by id and create the task when missing
static struct task *get_task(struct engine *e, int tid)
{
	struct task *t = task_find(e, tid);
	if (!t)
		t = task_new(e, tid);
	if (!t->ns_known)
		resolve_ns(e, t);
	return t;
}

// add a task to the run list of a CPU
static void list_add(struct engine *e, int cpu, struct task *t)
{
	t->lprev = NULL;
	t->lnext = e->rl[cpu];
	if (e->rl[cpu])
		e->rl[cpu]->lprev = t;
	e->rl[cpu] = t;
}

// remove a task from the run list of t->cpu
static void list_del(struct engine *e, struct task *t)
{
	if (t->lprev)
		t->lprev->lnext = t->lnext;
	else
		e->rl[t->cpu] = t->lnext;
	if (t->lnext)
		t->lnext->lprev = t->lprev;
	t->lnext = t->lprev = NULL;
}

// queue the p line of a process on the connection
static void ensure_p(struct conn *c, struct aproc *p)
{
	char line[200];
	snprintf(line, sizeof line, "p %d %s\n", p->apid, p->name);
	if (!nm_same(&c->pm, p->apid, line))
		conn_raw(c, line, strlen(line));
}

// queue the t line of a task
static void ensure_t(struct conn *c, struct task *t)
{
	char line[200];
	if (c->tm.n > 65536)
		nm_clear(&c->tm);
	snprintf(line, sizeof line, "t %d %d %s\n", t->apid, t->atid, t->comm);
	if (!nm_same(&c->tm, t->atid, line))
		conn_raw(c, line, strlen(line));
}

// return whether work_periods or host_delayed differ from sent_wp or sent_hd
static int proc_dirty(const struct aproc *p)
{
	return p->work_periods != p->sent_wp || p->host_delayed != p->sent_hd;
}

// queue the c line of a process
static void emit_c(struct engine *e, struct aproc *p)
{
	struct conn *c = p->sb->conn;
	p->sent_wp = p->work_periods;
	p->sent_hd = p->host_delayed;
	p->last_c = e->now;
	p->c_ever = 1;
	if (!c)
		return;
	ensure_p(c, p);
	conn_line(c, "c %d %llu %llu\n", p->apid, (unsigned long long)p->work_periods,
		  (unsigned long long)p->host_delayed);
}

// queue the final c and x lines of an exiting process and free the process
static void proc_exit(struct engine *e, struct aproc *p)
{
	struct conn *c = p->sb->conn;
	if (c) {
		if (proc_dirty(p))
			emit_c(e, p);
		if (nm_has(&c->pm, p->apid)) {
			conn_line(c, "x %d\n", p->apid);
			nm_forget(&c->pm, p->apid);
		}
	}
	struct aproc **pp = &p->sb->procs;
	while (*pp != p)
		pp = &(*pp)->next;
	*pp = p->next;
	free(p);
}

// queue the d line for a record
static void emit_record(struct engine *e, struct task *t, u64 start, u64 end, u64 held)
{
	t->wp_held += held / 1000;
	e->records++;
	struct conn *c = t->sb->conn;
	if (resolve_ids(e, t) < 0) {
		e->unresolved++;
		return;
	}
	if (!c)
		return;
	refresh_names(e, t);
	ensure_p(c, t->proc);
	ensure_t(c, t);
	conn_line(c, "d %d %d %llu %llu %llu %llu\n", t->apid, t->atid, (unsigned long long)start,
		  (unsigned long long)end, (unsigned long long)held, (unsigned long long)t->wp);
}

// close the open episode of a task at a time
static void close_ep(struct engine *e, struct task *t, u64 end)
{
	if (!t->ep_open)
		return;
	t->ep_open = 0;
	if (t->ep_held >= FLOOR_NS)
		emit_record(e, t, t->ep_start, end, t->ep_held);
}

// start a work period of a task
static void start_wp(struct engine *e, struct task *t)
{
	t->wp++;
	t->wp_held = 0;
	t->wp_active = 1;
	resolve_ids(e, t);
}

// end the active work period of a task
static void end_wp(struct engine *e, struct task *t)
{
	if (!t->wp_active)
		return;
	t->wp_active = 0;
	if (resolve_ids(e, t) < 0)
		return;
	t->proc->work_periods++;
	if (t->wp_held >= DELAYED_WP_US)
		t->proc->host_delayed++;
}

// update the episode of a thread
static void apply(struct engine *e, struct task *t, u64 a, u64 b, int held)
{
	while (a < b) {
		if (held) {
			if (!t->ep_open) {
				t->ep_open = 1;
				t->ep_start = a;
				t->ep_held = 0;
				t->ep_gap = 0;
			}
			u64 lim = t->ep_start + MAX_SPAN_NS;
			u64 seg = b < lim ? b : lim;
			t->ep_held += seg - a;
			t->ep_gap = 0;
			t->ep_last_held = seg;
			a = seg;
			if (seg == lim)
				close_ep(e, t, lim);
		} else {
			if (!t->ep_open)
				return;
			u64 lim = t->ep_start + MAX_SPAN_NS;
			u64 gap_end = a + (GAP_NS - t->ep_gap);
			if (gap_end <= b && gap_end <= lim)
				close_ep(e, t, t->ep_last_held);
			else if (lim <= b)
				close_ep(e, t, lim);
			else
				t->ep_gap += b - a;
			return;
		}
	}
}

// return whether occ_tid is nonzero and in a different sandbox from t
static int is_held(struct engine *e, const struct task *t, int occ_tid)
{
	if (occ_tid == 0)
		return 0;
	return get_task(e, occ_tid)->sb != t->sb;
}

// apply the elapsed time to a task
static void settle(struct engine *e, struct task *t, u64 now)
{
	if (now <= t->last_ts)
		return;
	if (t->state == ST_RUNNABLE) {
		if (!e->lossy[t->cpu])
			apply(e, t, t->last_ts, now, is_held(e, t, e->occ[t->cpu]));
	} else if (t->state == ST_RUNNING) {
		apply(e, t, t->last_ts, now, 0);
	}
	t->last_ts = now;
}

// settle the tasks of rl and run at now
static void scan_active(struct engine *e, u64 now)
{
	for (int c = 0; c < e->ncpu; c++) {
		for (struct task *t = e->rl[c]; t; t = t->lnext)
			settle(e, t, now);
		if (e->run[c])
			settle(e, e->run[c], now);
	}
}

// settle the run list of cpu when occ[cpu] changes to next
static void occ_change(struct engine *e, int cpu, int next, u64 ts)
{
	if (e->occ[cpu] != next)
		for (struct task *t = e->rl[cpu]; t; t = t->lnext)
			if (is_held(e, t, e->occ[cpu]) != is_held(e, t, next))
				settle(e, t, ts);
	e->occ[cpu] = next;
}

// remove a task from t->cpu
static void leave_cpu(struct engine *e, struct task *t, u64 ts)
{
	settle(e, t, ts);
	if (t->state == ST_RUNNABLE)
		list_del(e, t);
	else if (e->run[t->cpu] == t)
		e->run[t->cpu] = NULL;
}

// move a runnable thread to another cpu's list
static void move_runnable(struct engine *e, struct task *t, int cpu)
{
	list_del(e, t);
	t->cpu = cpu;
	list_add(e, cpu, t);
}

// switch a task out of a cpu
static void switch_out(struct engine *e, struct task *p, int cpu, int runnable, u64 ts)
{
	if (p->state == ST_SLEEP)
		start_wp(e, p);
	else
		leave_cpu(e, p, ts);
	p->last_ts = ts;
	if (runnable) {
		p->state = ST_RUNNABLE;
		p->cpu = cpu;
		list_add(e, cpu, p);
	} else {
		close_ep(e, p, p->ep_last_held);
		end_wp(e, p);
		p->state = ST_SLEEP;
	}
}

// switch a task in on a CPU
static void switch_in(struct engine *e, struct task *n, int cpu, u64 ts)
{
	if (n->state == ST_SLEEP)
		start_wp(e, n);
	else
		leave_cpu(e, n, ts);
	n->state = ST_RUNNING;
	n->cpu = cpu;
	n->last_ts = ts;
	e->run[cpu] = n;
}

// update tasks for a sched_switch event
static void on_switch(struct engine *e, const struct ev *v)
{
	int cpu = v->cpu;
	if (cpu >= e->ncpu)
		return;
	occ_change(e, cpu, v->b, v->ts);
	e->lossy[cpu] = 0;
	if (e->run[cpu] && e->run[cpu]->tid != v->a)
		e->run[cpu] = NULL;
	if (v->a != 0) {
		struct task *p = get_task(e, v->a);
		if (p->sb)
			switch_out(e, p, cpu, v->c, v->ts);
	}
	if (v->b != 0) {
		struct task *n = get_task(e, v->b);
		if (n->sb)
			switch_in(e, n, cpu, v->ts);
	}
}

// handle a wake event
static void on_wake(struct engine *e, const struct ev *v)
{
	if (v->b < 0 || v->b >= e->ncpu)
		return;
	struct task *t = get_task(e, v->a);
	if (!t->sb)
		return;
	if (t->state == ST_SLEEP) {
		start_wp(e, t);
		t->state = ST_RUNNABLE;
		t->cpu = v->b;
		t->last_ts = v->ts;
		list_add(e, v->b, t);
	} else if (t->state == ST_RUNNABLE && v->kind != K_WAKING && t->cpu != v->b) {
		settle(e, t, v->ts);
		move_runnable(e, t, v->b);
	}
}

// handle a migrate event
static void on_migrate(struct engine *e, const struct ev *v)
{
	int dest = v->c;
	if (dest < 0 || dest >= e->ncpu)
		return;
	struct task *t = task_find(e, v->a);
	if (!t || !t->sb || t->state != ST_RUNNABLE || t->cpu == dest)
		return;
	settle(e, t, v->ts);
	move_runnable(e, t, dest);
}

// close the episode and work period of a task and free the task
static void drop_task(struct engine *e, struct task *t, u64 ts)
{
	if (t->sb) {
		if (t->state != ST_SLEEP)
			leave_cpu(e, t, ts);
		close_ep(e, t, t->ep_last_held);
		end_wp(e, t);
		t->sb->nthreads--;
		if (t->proc && --t->proc->nthreads <= 0)
			proc_exit(e, t->proc);
	}
	struct task **pp = &e->tab[tab_slot(t->tid)];
	while (*pp != t)
		pp = &(*pp)->hnext;
	*pp = t->hnext;
	free(t);
	e->ntasks--;
}

// add the child task of a fork
static void on_fork(struct engine *e, const struct ev *v)
{
	struct task *parent = get_task(e, v->a);
	struct sbx *psb = parent->sb;
	u64 pino = parent->ino;
	struct task *old = task_find(e, v->b);
	if (old)
		drop_task(e, old, v->ts);
	struct task *child = task_new(e, v->b);
	u64 ino;
	if (psb) {
		child->ns_known = 1;
		child->ino = pino;
		attach_sandbox(e, child, psb);
	} else if (e->ops->pid_ns(e->ops->ctx, v->b, &ino) == 0) {
		resolve_ns(e, child);
	} else if (e->ops->pid_ns_children(e->ops->ctx, v->a, &ino) == 0 && ino != e->self_ino &&
		   sbx_find(e, ino)) {
		child->ns_known = 1;
		child->ino = ino;
		attach_sandbox(e, child, sbx_find(e, ino));
	}
}

// handle a task exit event
static void on_task_exit(struct engine *e, const struct ev *v)
{
	struct task *t = task_find(e, v->a);
	if (t)
		drop_task(e, t, v->ts);
}

// close the open episodes of a cpu
static void on_loss(struct engine *e, const struct ev *v)
{
	int cpu = v->cpu;
	if (cpu >= e->ncpu)
		return;
	e->lost_pages++;
	for (struct task *t = e->rl[cpu]; t; t = t->lnext) {
		close_ep(e, t, t->ep_last_held);
		t->last_ts = v->ts;
	}
	if (e->run[cpu]) {
		close_ep(e, e->run[cpu], e->run[cpu]->ep_last_held);
		e->run[cpu]->last_ts = v->ts;
	}
	e->occ[cpu] = 0;
	e->lossy[cpu] = 1;
}

// apply an event to the engine
static void eng_event(struct engine *e, const struct ev *in)
{
	struct ev v = *in;
	if (v.ts < e->now) {
		v.ts = e->now;
		e->late++;
	}
	e->now = v.ts;
	e->events++;
	if (v.ts >= e->next_scan) {
		scan_active(e, v.ts);
		e->next_scan = v.ts + SPAN_SCAN_NS;
	}
	switch (v.kind) {
	case K_SWITCH: on_switch(e, &v); break;
	case K_WAKING: case K_WAKEUP: case K_WAKEUP_NEW: on_wake(e, &v); break;
	case K_MIGRATE: on_migrate(e, &v); break;
	case K_FORK: on_fork(e, &v); break;
	case K_EXIT: on_task_exit(e, &v); break;
	case K_LOSS: on_loss(e, &v); break;
	default: break;
	}
}

// queue the due c lines
static void eng_tick(struct engine *e, u64 now)
{
	if (now > e->now)
		e->now = now;
	scan_active(e, e->now);
	for (struct sbx *s = e->sbs; s; s = s->next) {
		if (!s->alive)
			continue;
		for (struct aproc *p = s->procs; p; p = p->next)
			if (proc_dirty(p) && (!p->c_ever || e->now - p->last_c >= C_INTERVAL_NS))
				emit_c(e, p);
		if (s->conn)
			conn_flushpkt(s->conn);
	}
}

// set the connection of a sandbox
static void eng_connect(struct engine *e, struct sbx *sb, struct conn *c)
{
	if (sb->conn)
		conn_free(sb->conn);
	sb->conn = c;
	for (struct aproc *p = sb->procs; p; p = p->next)
		if (p->work_periods > 0) {
			ensure_p(c, p);
			emit_c(e, p);
		}
}

// allocate a sandbox for a namespace inode
static struct sbx *sbx_new(struct engine *e, u64 ino)
{
	struct sbx *s = xcalloc(1, sizeof *s);
	s->ino = ino;
	s->alive = 1;
	s->seen = 1;
	s->next = e->sbs;
	e->sbs = s;
	return s;
}

// scan /proc for sandbox namespaces
static void eng_rescan(struct engine *e)
{
	const struct procops *o = e->ops;
	int *pids = NULL;
	int n = o->list_pids(o->ctx, &pids);
	if (n < 0)
		return;
	u64 *inos = xcalloc((size_t)n, sizeof *inos);
	struct sbx **added = xcalloc((size_t)n, sizeof *added);
	int nadded = 0;
	for (struct nsv *v = e->nsvs; v; v = v->next)
		v->seen = 0;
	for (struct sbx *s = e->sbs; s; s = s->next)
		s->seen = 0;
	for (int i = 0; i < n; i++) {
		u64 ino;
		if (o->pid_ns(o->ctx, pids[i], &ino) < 0 || ino == e->self_ino)
			continue;
		inos[i] = ino;
		struct nsv *v = nsv_find(e, ino);
		if (v) {
			v->seen = 1;
			if (v->sandbox) {
				struct sbx *s = sbx_find(e, ino);
				if (s)
					s->seen = 1;
			}
			continue;
		}
		int id;
		if (o->nspid_last(o->ctx, pids[i], &id) < 0 || id != 1)
			continue;
		char a[64];
		v = xcalloc(1, sizeof *v);
		v->ino = ino;
		v->seen = 1;
		v->sandbox = o->attr(o->ctx, pids[i], a, sizeof a) == 0 && !strcmp(a, INIT_CTX);
		v->next = e->nsvs;
		e->nsvs = v;
		if (v->sandbox)
			added[nadded++] = sbx_new(e, ino);
	}
	struct nsv **vp = &e->nsvs;
	while (*vp) {
		if (!(*vp)->seen) {
			struct nsv *d = *vp;
			*vp = d->next;
			free(d);
		} else {
			vp = &(*vp)->next;
		}
	}
	for (struct sbx *s = e->sbs; s; s = s->next)
		if (s->alive && !s->seen) {
			s->alive = 0;
			conn_free(s->conn);
			s->conn = NULL;
		}
	for (int f = 0; f < nadded; f++) {
		struct sbx *s = added[f];
		for (size_t i = 0; i < ((size_t)1 << TASK_TAB_BITS); i++)
			for (struct task *t = e->tab[i]; t; t = t->hnext)
				if (t->ns_known && !t->sb && t->ino == s->ino)
					attach_sandbox(e, t, s);
		for (int i = 0; i < n; i++) {
			if (inos[i] != s->ino)
				continue;
			int *tids = NULL;
			int nt = o->list_tids(o->ctx, pids[i], &tids);
			for (int j = 0; j < nt; j++) {
				struct task *t = task_find(e, tids[j]);
				if (t && t->sb)
					continue;
				if (!t)
					t = task_new(e, tids[j]);
				t->ns_known = 1;
				t->ino = s->ino;
				attach_sandbox(e, t, s);
			}
			free(tids);
		}
	}
	e->rescan_wanted = 0;
	free(pids);
	free(inos);
	free(added);
}

// return the sandbox of a peer
static struct sbx *peer_sandbox(struct engine *e, int pid)
{
	char a[64];
	u64 ino;
	if (e->ops->attr(e->ops->ctx, pid, a, sizeof a) < 0 || strcmp(a, HOST_DELAY_CTX))
		return NULL;
	if (e->ops->pid_ns(e->ops->ctx, pid, &ino) < 0)
		return NULL;
	struct sbx *sb = sbx_find(e, ino);
	if (!sb) {
		eng_rescan(e);
		sb = sbx_find(e, ino);
	}
	return sb;
}

// format the engine and decoder statistics as JSON
static int status_build(const struct engine *e, const struct decode_stats *ds, int nconn, char *buf, size_t cap)
{
	size_t n = (size_t)snprintf(buf, cap,
		"{\"events\":%llu,\"lost_pages\":%llu,\"lost_drops\":%llu,\"late\":%llu,\"malformed\":%llu,"
		"\"unresolved\":%llu,\"records\":%llu,\"connections\":%d,\"cpus\":%d,\"namespaces\":[",
		(unsigned long long)e->events, (unsigned long long)e->lost_pages,
		(unsigned long long)e->lost_drops, (unsigned long long)e->late,
		(unsigned long long)(e->malformed + (ds ? ds->malformed : 0)),
		(unsigned long long)e->unresolved, (unsigned long long)e->records, nconn, e->ncpu);
	int first = 1;
	for (const struct sbx *s = e->sbs; s && n < cap; s = s->next) {
		if (!s->alive)
			continue;
		int np = 0;
		for (const struct aproc *p = s->procs; p; p = p->next)
			np++;
		n += (size_t)snprintf(buf + n, cap - n, "%s{\"ns\":%llu,\"threads\":%d,\"processes\":%d,\"connected\":%d}",
				      first ? "" : ",", (unsigned long long)s->ino, s->nthreads, np, s->conn ? 1 : 0);
		first = 0;
	}
	if (n < cap)
		n += (size_t)snprintf(buf + n, cap - n, "]}\n");
	return n < cap ? (int)n : -1;
}

// run the queued events in timestamp order
static u64 merge_run(struct engine *e, struct evq *q, int ncpu, u64 wm)
{
	u64 done = 0;
	for (;;) {
		int best = -1;
		u64 bt = 0;
		for (int c = 0; c < ncpu; c++) {
			if (!q[c].n)
				continue;
			u64 t = q[c].v[q[c].head].ts;
			if (t <= wm && (best < 0 || t < bt)) {
				best = c;
				bt = t;
			}
		}
		if (best < 0)
			return done;
		eng_event(e, &q[best].v[q[best].head]);
		q[best].head++;
		q[best].n--;
		if (!q[best].n)
			q[best].head = 0;
		done++;
	}
}

// return now - WATERMARK_NS, or 0 when now <= WATERMARK_NS
static u64 watermark(u64 now) { return now > WATERMARK_NS ? now - WATERMARK_NS : 0; }

// read /proc/<id>/<leaf> into buf
static int proc_read(int id, const char *leaf, char *buf, size_t cap)
{
	char path[64];
	snprintf(path, sizeof path, "/proc/%d/%s", id, leaf);
	return read_text(path, buf, cap);
}

// list the numeric entries of a directory
static int real_list_ids(const char *dir, int **out)
{
	DIR *d = opendir(dir);
	if (!d)
		return -1;
	size_t cap = 256, n = 0;
	int *v = xcalloc(cap, sizeof *v);
	struct dirent *de;
	while ((de = readdir(d))) {
		if (de->d_name[0] < '1' || de->d_name[0] > '9')
			continue;
		if (n == cap) {
			cap *= 2;
			v = xrealloc(v, cap * sizeof *v);
		}
		v[n++] = atoi(de->d_name);
	}
	closedir(d);
	*out = v;
	return (int)n;
}

// list the process ids from /proc
static int real_list_pids(void *c, int **out)
{
	(void)c;
	return real_list_ids("/proc", out);
}

// list the thread ids of a process
static int real_list_tids(void *c, int pid, int **out)
{
	(void)c;
	char dir[64];
	snprintf(dir, sizeof dir, "/proc/%d/task", pid);
	return real_list_ids(dir, out);
}

// read the inode of /proc/<tid>/ns/<leaf>
static int read_pid_ns(int tid, const char *leaf, u64 *ino)
{
	char path[80], link[64];
	snprintf(path, sizeof path, "/proc/%d/ns/%s", tid, leaf);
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

// read the pid namespace inode of a thread
static int real_pid_ns(void *c, int tid, u64 *ino)
{
	(void)c;
	return read_pid_ns(tid, "pid", ino);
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

// read the pid_for_children inode of tid
static int real_pid_ns_children(void *c, int tid, u64 *ino)
{
	(void)c;
	return read_pid_ns(tid, "pid_for_children", ino);
}

// read the last NSpid value from /proc/<tid>/status
static int real_nspid_last(void *c, int tid, int *id)
{
	(void)c;
	char buf[4096];
	if (proc_read(tid, "status", buf, sizeof buf) < 0)
		return -1;
	return status_last(buf, "NSpid:", id);
}

// read the namespace thread group id and thread id of a thread
static int real_ids(void *c, int tid, int *ntgid, int *ntid)
{
	(void)c;
	char buf[4096];
	if (proc_read(tid, "status", buf, sizeof buf) < 0)
		return -1;
	if (status_last(buf, "NStgid:", ntgid) || status_last(buf, "NSpid:", ntid))
		return -1;
	return 0;
}

// read the security context of a process
static int real_attr(void *c, int pid, char *buf, size_t n)
{
	(void)c;
	if (proc_read(pid, "attr/current", buf, n) < 0)
		return -1;
	size_t l = strlen(buf);
	while (l && (buf[l - 1] == '\n' || buf[l - 1] == ' '))
		buf[--l] = 0;
	return 0;
}

// read the command name of a thread
static int real_comm(void *c, int tid, char *buf, size_t n)
{
	(void)c;
	if (proc_read(tid, "comm", buf, n) < 0)
		return -1;
	size_t l = strlen(buf);
	while (l && buf[l - 1] == '\n')
		buf[--l] = 0;
	return 0;
}

// read /proc/<tid>/cmdline, or /proc/<tid>/comm when cmdline is empty
static int real_pname(void *c, int tid, char *buf, size_t n)
{
	if (proc_read(tid, "cmdline", buf, n) > 0 && buf[0])
		return 0;
	return real_comm(c, tid, buf, n);
}

static const struct procops REAL_OPS = {
	NULL, real_list_pids, real_list_tids, real_pid_ns, real_nspid_last, real_ids, real_attr, real_comm,
	real_pname, real_pid_ns_children,
};

struct inst {
	char dir[512];
	int ncpu;
	int *fd;
	u64 *drop_prev;
	struct layout L;
};

// return whether root/instances is a directory
static int has_instances_dir(const char *root)
{
	char p[512];
	struct stat st;
	snprintf(p, sizeof p, "%s/instances", root);
	return stat(p, &st) == 0 && S_ISDIR(st.st_mode);
}

// return the tracefs root
static const char *tracefs_root(const char *want)
{
	static const char *const cands[] = { "/sys/kernel/tracing", "/sys/kernel/debug/tracing" };
	if (want)
		return has_instances_dir(want) ? want : NULL;
	for (size_t i = 0; i < 2; i++)
		if (has_instances_dir(cands[i]))
			return cands[i];
	return NULL;
}

// write a value to a file of the trace instance
static int inst_write(const struct inst *in, const char *leaf, const char *val)
{
	char p[640];
	snprintf(p, sizeof p, "%s/%s", in->dir, leaf);
	if (write_text(p, val)) {
		logmsg("failed to write %s=%s (%s)", p, val, strerror(errno));
		return -1;
	}
	return 0;
}

// close the instance descriptors, free the instance arrays and rmdir the instance
static void inst_teardown(struct inst *in)
{
	for (int i = 0; i < in->ncpu; i++)
		if (in->fd && in->fd[i] >= 0)
			close(in->fd[i]);
	in->ncpu = 0;
	free(in->fd);
	free(in->drop_prev);
	in->fd = NULL;
	in->drop_prev = NULL;
	if (in->dir[0] && rmdir(in->dir) && errno != ENOENT)
		logmsg("rmdir %s failed (%s)", in->dir, strerror(errno));
}

// create the tracefs instance
static int inst_setup(struct inst *in, const char *root, const char *name, int buffer_kb)
{
	memset(in, 0, sizeof *in);
	snprintf(in->dir, sizeof in->dir, "%s/instances/%s", root, name);
	if (rmdir(in->dir) && errno != ENOENT)
		logmsg("rmdir %s failed (%s)", in->dir, strerror(errno));
	if (mkdir(in->dir, 0755)) {
		logmsg("mkdir %s failed (%s)", in->dir, strerror(errno));
		in->dir[0] = 0;
		return -1;
	}
	char v[32];
	snprintf(v, sizeof v, "%d", buffer_kb);
	if (inst_write(in, "buffer_size_kb", v) || inst_write(in, "trace_clock", "boot") ||
	    inst_write(in, "options/overwrite", "0"))
		goto fail;
	static char hp[16384], he[16384], ft[N_EV][16384];
	char p[640];
	const char *fp[N_EV];
	snprintf(p, sizeof p, "%s/events/header_page", in->dir);
	int r1 = read_text(p, hp, sizeof hp);
	snprintf(p, sizeof p, "%s/events/header_event", in->dir);
	int r2 = read_text(p, he, sizeof he);
	if (r1 < 0 || r2 < 0) {
		logmsg("failed to read header_page or header_event under %s", in->dir);
		goto fail;
	}
	for (int i = 0; i < N_EV; i++) {
		snprintf(p, sizeof p, "%s/events/sched/%s/format", in->dir, EV_NAMES[i]);
		if (read_text(p, ft[i], sizeof ft[i]) < 0) {
			logmsg("failed to read %s (%s)", p, strerror(errno));
			goto fail;
		}
		fp[i] = ft[i];
	}
	if (layout_build(&in->L, hp, he, fp))
		goto fail;
	if (in->L.fmt_default)
		logmsg("failed to parse the sched_switch print fmt, run_mask=0xff preempt_flag=0x100");
	for (int i = 0; i < N_EV; i++) {
		char leaf[96];
		snprintf(leaf, sizeof leaf, "events/sched/%s/enable", EV_NAMES[i]);
		if (inst_write(in, leaf, "1"))
			goto fail;
	}
	snprintf(p, sizeof p, "%s/per_cpu", in->dir);
	DIR *d = opendir(p);
	if (!d) {
		logmsg("opendir %s failed (%s)", p, strerror(errno));
		goto fail;
	}
	struct dirent *de;
	int max = -1;
	while ((de = readdir(d)))
		if (!strncmp(de->d_name, "cpu", 3) && isdigit((unsigned char)de->d_name[3]) && atoi(de->d_name + 3) > max)
			max = atoi(de->d_name + 3);
	closedir(d);
	if (max < 0)
		goto fail;
	in->ncpu = max + 1;
	in->fd = xcalloc((size_t)in->ncpu, sizeof *in->fd);
	in->drop_prev = xcalloc((size_t)in->ncpu, sizeof *in->drop_prev);
	for (int i = 0; i < in->ncpu; i++) {
		snprintf(p, sizeof p, "%s/per_cpu/cpu%d/trace_pipe_raw", in->dir, i);
		in->fd[i] = open(p, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
		if (in->fd[i] < 0)
			logmsg("open %s failed (%s)", p, strerror(errno));
	}
	if (inst_write(in, "tracing_on", "1"))
		goto fail;
	return 0;
fail:
	inst_teardown(in);
	return -1;
}

// sum the dropped event counters of a cpu
static u64 inst_drops(const struct inst *in, int cpu)
{
	char p[640], buf[2048];
	snprintf(p, sizeof p, "%s/per_cpu/cpu%d/stats", in->dir, cpu);
	if (read_text(p, buf, sizeof buf) < 0)
		return 0;
	u64 sum = 0;
	static const char *const keys[] = { "overrun:", "commit overrun:", "dropped events:" };
	for (const char *l = buf; l && *l; l = strchr(l, '\n'), l = l ? l + 1 : NULL)
		for (size_t k = 0; k < 3; k++)
			if (!strncmp(l, keys[k], strlen(keys[k])))
				sum += strtoull(l + strlen(keys[k]), NULL, 10);
	return sum;
}

struct cbctx {
	const struct layout *L;
	struct evq *q;
	u64 bad;
};

// decode a raw event and push the event onto the queue
static void queue_cb(void *ctx, const struct rawev *r)
{
	struct cbctx *c = ctx;
	struct ev ev;
	if (r->id == -1) {
		memset(&ev, 0, sizeof ev);
		ev.ts = r->ts;
		ev.cpu = (u16)r->cpu;
		ev.kind = K_LOSS;
		evq_push(c->q, &ev);
		return;
	}
	int k = raw_to_ev(c->L, r, &ev);
	if (k > 0)
		evq_push(c->q, &ev);
	else if (k < 0)
		c->bad++;
}

// read the trace_pipe_raw of a cpu into q
static int read_cpu(const struct inst *in, int cpu, struct evq *q, u8 *page, struct decode_stats *ds, u64 *bad)
{
	struct cbctx cb = { &in->L, q, 0 };
	size_t psz = (size_t)in->L.pg.page_size;
	int capped = 0;
	while (in->fd[cpu] >= 0) {
		if (q->n >= QUEUE_CAP_EVENTS) {
			capped = 1;
			break;
		}
		ssize_t n = read(in->fd[cpu], page, psz);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			break;
		decode_page(&in->L.pg, cpu, page, (size_t)n, queue_cb, &cb, ds);
	}
	*bad += cb.bad;
	return capped;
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
		logmsg("RHIZO_MARKER delayd_domain failed reason=selinux-mode mode-file=%s errno=%d", path, errno);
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
	logmsg("RHIZO_MARKER delayd_domain failed reason=selinux-mode mode-file=%s value='%s'", path, buf);
	return -1;
}

// execv /proc/self/exe in DELAYD_CTX
static void enter_domain(char **argv, int cleanup)
{
	struct stat st;
	int ns = selinux_namespace_mode();
	if (ns < 0 && cleanup) {
		logmsg("RHIZO_MARKER delayd_domain state=mode-unreadable cleanup=current-domain");
		return;
	}
	if (ns < 0)
		exit(SELINUX_MODE_EXIT);
	if (ns) {
		logmsg("RHIZO_MARKER delayd_domain state=no-selinux mode=namespace want=%s", DELAYD_CTX);
		return;
	}
	if (stat(g_selinuxfs, &st) && errno == ENOENT) {
		logmsg("RHIZO_MARKER delayd_domain state=no-selinux want=%s", DELAYD_CTX);
		return;
	}
	char cur[128];
	if (read_text(g_attr_current, cur, sizeof cur) < 0)
		cur[0] = 0;
	size_t l = strlen(cur);
	while (l && (cur[l - 1] == '\n' || cur[l - 1] == ' '))
		cur[--l] = 0;
	if (!strcmp(cur, DELAYD_CTX)) {
		unsetenv(ENTERING_ENV);
		logmsg("RHIZO_MARKER delayd_domain entered=%s", DELAYD_CTX);
		return;
	}
	if (!strcmp(cur, "kernel")) {
		logmsg("RHIZO_MARKER delayd_domain state=deferred current=%s want=%s", cur, DELAYD_CTX);
		return;
	}
	if (!strcmp(cur, "u:r:kernel:s0") || getenv(ENTERING_ENV)) {
		logmsg("RHIZO_MARKER delayd_domain failed reason=%s current=%s want=%s",
		       getenv(ENTERING_ENV) ? "domain-refused" : "domain-kernel", cur, DELAYD_CTX);
		exit(1);
	}
	if (write_text("/proc/self/attr/exec", DELAYD_CTX)) {
		logmsg("RHIZO_MARKER delayd_domain failed reason=attr-exec errno=%d current=%s", errno, cur);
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

static volatile sig_atomic_t g_stop;
// set g_stop
static void on_signal(int sig) { (void)sig; g_stop = 1; }

struct cfg {
	const char *socket_path, *status_path, *tracefs, *instance;
	int buffer_kb;
	int dump_secs;
	int remove_instance;
};

// create, bind and listen on the daemon socket
static int listen_socket(const char *path)
{
	struct sockaddr_un a;
	memset(&a, 0, sizeof a);
	a.sun_family = AF_UNIX;
	if (strlen(path) >= sizeof a.sun_path) {
		logmsg("socket path is longer than sun_path");
		return -1;
	}
	strcpy(a.sun_path, path);
	int s = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
	if (s < 0)
		return -1;
	unlink(path);
	if (bind(s, (struct sockaddr *)&a, sizeof a) || chmod(path, 0666) || listen(s, 8)) {
		logmsg("bind, chmod or listen failed for %s (%s)", path, strerror(errno));
		close(s);
		return -1;
	}
	return s;
}

// call accept4 and connect each peer sandbox to the engine
static void accept_new(struct engine *e, int lfd)
{
	for (;;) {
		int fd = accept4(lfd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
		if (fd < 0)
			return;
		struct ucred cr;
		socklen_t l = sizeof cr;
		struct sbx *sb = NULL;
		if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cr, &l) == 0 && cr.pid > 0)
			sb = peer_sandbox(e, cr.pid);
		if (!sb) {
			close(fd);
			continue;
		}
		eng_connect(e, sb, conn_new(fd));
	}
}

// call conn_send for each connection and free the dead connections
static int service_conns(struct engine *e)
{
	int n = 0;
	for (struct sbx *s = e->sbs; s; s = s->next) {
		struct conn *c = s->conn;
		if (!c)
			continue;
		char sink[256];
		ssize_t r = recv(c->fd, sink, sizeof sink, MSG_DONTWAIT);
		if (r == 0 || (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR))
			c->dead = 1;
		else
			conn_send(c);
		if (c->dead) {
			conn_free(c);
			s->conn = NULL;
			e->dropped_conns++;
		} else {
			n++;
		}
	}
	return n;
}

// remove the tracefs instance
static int run_remove_instance(const struct cfg *cfg)
{
	const char *root = tracefs_root(cfg->tracefs);
	if (!root)
		return 0;
	char dir[512];
	snprintf(dir, sizeof dir, "%s/instances/%s", root, cfg->instance);
	if (rmdir(dir) && errno != ENOENT) {
		logmsg("rmdir %s failed (%s)", dir, strerror(errno));
		return 1;
	}
	return 0;
}

// run the rhizo-delayd main loop
static int run_daemon(const struct cfg *cfg)
{
	const char *root = tracefs_root(cfg->tracefs);
	if (!root) {
		logmsg("no tracefs instances directory");
		return 1;
	}
	struct sigaction sa;
	memset(&sa, 0, sizeof sa);
	sa.sa_handler = on_signal;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	signal(SIGPIPE, SIG_IGN);
	struct inst in;
	if (inst_setup(&in, root, cfg->instance, cfg->buffer_kb))
		return 1;
	struct engine e;
	eng_init(&e, &REAL_OPS, (int)getpid(), in.ncpu);
	eng_rescan(&e);
	int lfd = listen_socket(cfg->socket_path);
	if (lfd < 0) {
		inst_teardown(&in);
		return 1;
	}

	struct evq *q = xcalloc((size_t)in.ncpu, sizeof *q);
	u8 *page = xcalloc(1, (size_t)in.L.pg.page_size);
	struct decode_stats ds;
	memset(&ds, 0, sizeof ds);
	logmsg("RHIZO_MARKER delayd_ready cpus=%d buffer_kb=%d", in.ncpu, cfg->buffer_kb);
	sd_notify_ready();

	u64 next_tick = boottime_ns(), next_rescan = next_tick + RESCAN_NS, last_rescan = next_tick;
	u64 next_stats = next_tick + STATS_NS, next_status = next_tick;
	int nconn = 0;
	while (!g_stop) {
		u64 now = boottime_ns();
		int to = now < next_tick ? (int)((next_tick - now) / 1000000) + 1 : 0;
		struct pollfd pf = { lfd, POLLIN, 0 };
		if (poll(&pf, 1, to) > 0 && (pf.revents & POLLIN))
			accept_new(&e, lfd);
		now = boottime_ns();
		if (now < next_tick)
			continue;
		next_tick = now + TICK_NS;
		if (now >= next_rescan || (e.rescan_wanted && now >= last_rescan + RESCAN_MIN_NS)) {
			eng_rescan(&e);
			last_rescan = now;
			next_rescan = now + RESCAN_NS;
		}
		u64 wm = watermark(now);
		for (int pass = 0; pass < 8; pass++) {
			int capped = 0;
			for (int c = 0; c < in.ncpu; c++)
				capped |= read_cpu(&in, c, &q[c], page, &ds, &e.malformed);
			merge_run(&e, q, in.ncpu, wm);
			if (!capped)
				break;
		}
		if (now >= next_stats) {
			next_stats = now + STATS_NS;
			for (int c = 0; c < in.ncpu; c++) {
				u64 d = inst_drops(&in, c);
				if (d > in.drop_prev[c]) {
					in.drop_prev[c] = d;
					e.lost_drops++;
					struct ev m;
					memset(&m, 0, sizeof m);
					m.kind = K_LOSS;
					m.cpu = (u16)c;
					m.ts = q[c].n ? q[c].v[q[c].head + q[c].n - 1].ts : wm;
					evq_push(&q[c], &m);
				}
			}
		}
		eng_tick(&e, wm);
		nconn = service_conns(&e);
		if (now >= next_status) {
			next_status = now + STATUS_NS;
			char buf[16384];
			if (status_build(&e, &ds, nconn, buf, sizeof buf) > 0 && write_status_atomic(cfg->status_path, buf))
				logmsg("failed to write %s (%s)", cfg->status_path, strerror(errno));
		}
	}
	close(lfd);
	unlink(cfg->socket_path);
	inst_teardown(&in);
	return 0;
}

struct dline {
	u64 ts, seq;
	char text[480];
};

struct dumpctx {
	const struct layout *L;
	struct dline *v;
	size_t n, cap;
	u64 seq;
};

// format a task state mask as letters
static void fmt_state(char *out, size_t n, u64 st, const struct layout *L)
{
	static const struct { u64 bit; char ch; } T[] = {
		{ 1, 'S' }, { 2, 'D' }, { 4, 'T' }, { 8, 't' }, { 0x10, 'X' }, { 0x20, 'Z' }, { 0x40, 'P' }, { 0x80, 'I' },
	};
	u64 m = st & L->run_mask & ~L->preempt_flag;
	size_t o = 0;
	if (!m)
		o += (size_t)snprintf(out + o, n - o, "R");
	for (size_t i = 0; i < sizeof T / sizeof T[0] && m; i++)
		if (m & T[i].bit) {
			o += (size_t)snprintf(out + o, n - o, "%s%c", o ? "|" : "", T[i].ch);
			m &= ~T[i].bit;
		}
	if (st & L->preempt_flag)
		snprintf(out + o, n - o, "+");
}

// decode a raw event and add the text line to the dump
static void dump_cb(void *ctx, const struct rawev *r)
{
	struct dumpctx *d = ctx;
	const struct layout *L = d->L;
	if (d->n == d->cap) {
		d->cap = d->cap ? d->cap * 2 : 4096;
		d->v = xrealloc(d->v, d->cap * sizeof *d->v);
	}
	struct dline *dl = &d->v[d->n++];
	dl->ts = r->ts;
	dl->seq = d->seq++;
	size_t o = (size_t)snprintf(dl->text, sizeof dl->text, "[%03d] %5llu.%06llu: ", r->cpu,
				    (unsigned long long)(r->ts / 1000000000ULL),
				    (unsigned long long)(r->ts % 1000000000ULL / 1000));
	if (r->id == -1) {
		snprintf(dl->text + o, sizeof dl->text - o, "[LOST EVENTS]");
		return;
	}
	int k;
	for (k = 0; k < N_EV; k++)
		if (L->id[k] == r->id)
			break;
	if (k == N_EV) {
		snprintf(dl->text + o, sizeof dl->text - o, "event_%d", r->id);
		return;
	}
	const struct evfmt *f = &L->evfmt[k];
	o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, "%s:", f->name);
	for (int i = 0; i < f->nf && o < sizeof dl->text - 80; i++) {
		const struct field *fl = &f->f[i];
		if (!strncmp(fl->name, "common_", 7))
			continue;
		const char *nm = fl->name;
		if (k == K_FORK && !strcmp(nm, "parent_comm"))
			nm = "comm";
		else if (k == K_FORK && !strcmp(nm, "parent_pid"))
			nm = "pid";
		if (k == K_SWITCH && !strcmp(nm, "next_comm"))
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " ==>");
		if (fl->off + fl->size > (int)r->len) {
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " %s=?", nm);
			continue;
		}
		if (fl->loc && fl->size == 4) {
			u32 dv;
			memcpy(&dv, r->rec + fl->off, 4);
			unsigned so = (dv & 0xffff) + (fl->loc == 2 ? (unsigned)(fl->off + 4) : 0), sl = dv >> 16;
			if (so > r->len)
				so = r->len;
			if (sl > r->len - so)
				sl = r->len - so;
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " %s=%.*s", nm,
					      (int)strnlen((const char *)r->rec + so, sl), (const char *)r->rec + so);
			continue;
		}
		if (strstr(fl->name, "comm")) {
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " %s=%.*s", nm, fl->size,
					      (const char *)r->rec + fl->off);
			continue;
		}
		struct fref fr = { fl->off, fl->size, fl->sgn };
		s64 v = 0;
		fval(r->rec, r->len, &fr, &v);
		if (k == K_SWITCH && !strcmp(nm, "prev_state")) {
			char s[32];
			fmt_state(s, sizeof s, (u64)v, L);
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " prev_state=%s", s);
		} else if (!strcmp(nm, "target_cpu")) {
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " %s=%03lld", nm, (long long)v);
		} else {
			o += (size_t)snprintf(dl->text + o, sizeof dl->text - o, " %s=%lld", nm, (long long)v);
		}
	}
}

// compare two dump lines by time
static int dline_cmp(const void *a, const void *b)
{
	const struct dline *x = a, *y = b;
	if (x->ts != y->ts)
		return x->ts < y->ts ? -1 : 1;
	return x->seq < y->seq ? -1 : x->seq > y->seq;
}

// print the decoded trace events
static int run_dump(const struct cfg *cfg)
{
	const char *root = tracefs_root(cfg->tracefs);
	if (!root) {
		logmsg("no tracefs instances directory");
		return 1;
	}
	struct sigaction sa;
	memset(&sa, 0, sizeof sa);
	sa.sa_handler = on_signal;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	struct inst in;
	if (inst_setup(&in, root, cfg->instance, cfg->buffer_kb))
		return 1;
	struct dumpctx d = { &in.L, NULL, 0, 0, 0 };
	u8 *page = xcalloc(1, (size_t)in.L.pg.page_size);
	struct decode_stats ds;
	memset(&ds, 0, sizeof ds);
	u64 end = boottime_ns() + (u64)cfg->dump_secs * 1000000000ULL;
	for (int last = 0; !last && !g_stop;) {
		usleep(20000);
		u64 now = boottime_ns();
		last = now >= end;
		for (int c = 0; c < in.ncpu; c++) {
			if (in.fd[c] < 0)
				continue;
			for (;;) {
				ssize_t n = read(in.fd[c], page, (size_t)in.L.pg.page_size);
				if (n < 0 && errno == EINTR)
					continue;
				if (n <= 0)
					break;
				decode_page(&in.L.pg, c, page, (size_t)n, dump_cb, &d, &ds);
			}
		}
		u64 wm = last ? ~0ULL : watermark(now);
		qsort(d.v, d.n, sizeof *d.v, dline_cmp);
		size_t k = 0;
		while (k < d.n && d.v[k].ts <= wm)
			puts(d.v[k++].text);
		if (k) {
			memmove(d.v, d.v + k, (d.n - k) * sizeof *d.v);
			d.n -= k;
		}
	}
	fflush(stdout);
	logmsg("dumped events=%llu malformed=%llu", (unsigned long long)ds.events, (unsigned long long)ds.malformed);
	free(d.v);
	free(page);
	inst_teardown(&in);
	return 0;
}

struct fp {
	int tid, tgid, nspid, nstgid, alive, ns_fail;
	u64 ino, ino_children;
	char comm[40], pname[48], attr[48];
};

static void usage(void)
{
	fputs("rhizo-delayd [--socket PATH] [--status-path PATH] [--tracefs DIR] [--instance NAME]\n"
	      "             [--buffer-kb N] | --dump-events SECONDS | --remove-instance\n", stderr);
}

// parse the options and run run_dump, run_remove_instance or run_daemon
int main(int argc, char **argv)
{
	struct cfg cfg = { "/run/rhizo-delay/delayd", "/run/rhizo-delayd/status.json", NULL, "rhizo-delay", 8192, 0, 0 };
	for (int i = 1; i < argc; i++) {
		const char *a = argv[i];
		int has = i + 1 < argc;
		if (!strcmp(a, "--socket") && has)
			cfg.socket_path = argv[++i];
		else if (!strcmp(a, "--status-path") && has)
			cfg.status_path = argv[++i];
		else if (!strcmp(a, "--tracefs") && has)
			cfg.tracefs = argv[++i];
		else if (!strcmp(a, "--instance") && has)
			cfg.instance = argv[++i];
		else if (!strcmp(a, "--buffer-kb") && has)
			cfg.buffer_kb = atoi(argv[++i]);
		else if (!strcmp(a, "--remove-instance"))
			cfg.remove_instance = 1;
		else if (!strcmp(a, "--dump-events") && has)
			cfg.dump_secs = atoi(argv[++i]);
		else {
			usage();
			return 2;
		}
	}
	if (cfg.buffer_kb <= 0 || (cfg.dump_secs < 0)) {
		usage();
		return 2;
	}
	if (cfg.dump_secs > 0)
		return run_dump(&cfg);
	enter_domain(argv, cfg.remove_instance);
	if (cfg.remove_instance)
		return run_remove_instance(&cfg);
	return run_daemon(&cfg);
}
