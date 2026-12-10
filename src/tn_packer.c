/*
 * tn_packer - 探伤台后台封包程序 (local Linux ELF sample)
 *
 * Spawned by tn_main after the ACK line has been written.  In raw mode the
 * process inherits the listening socket and the accepted order connection
 * from the main program; in isolated mode it only receives its workload.
 *
 * The packer packages the order into
 *   <archive>/<order>-<pid>.json
 * and can be held ("暂住") before it finishes.  While held it keeps whatever
 * descriptors it inherited open, which is exactly what keeps the raw-mode
 * port bound after the main program exits.  Releasing it ("放行") lets it
 * archive and exit, closing the inherited descriptors.
 *
 * Release inputs (polled every 30 ms):
 *   <state>/release/order-<order>      release every packer of that order
 *   <state>/release/pid-<pid>          release this packer
 *   SIGUSR1                            release this packer
 *
 * Environment:
 *   TN_ORDER, TN_A, TN_B, TN_MODE, TN_HOLD
 *   TN_LISTEN_FD, TN_CONN_FD (raw mode only; -1 in isolated mode)
 *   TN_STATE_DIR, TN_ARCHIVE_DIR, TN_STARTED_AT
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t g_released = 0;

static void on_usr1(int sig)
{
    (void)sig;
    g_released = 1;
}

static const char *env_or(const char *name, const char *fallback)
{
    const char *v = getenv(name);
    return (v && *v) ? v : fallback;
}

static int parse_long(const char *s, long *out)
{
    char *end = NULL;
    long n;

    if (!s || !*s)
        return -1;
    errno = 0;
    n = strtol(s, &end, 10);
    if (errno != 0 || !end || *end != '\0')
        return -1;
    *out = n;
    return 0;
}

static int mkdir_p(const char *path)
{
    char tmp[512];
    size_t len, i;

    if (!path || !*path)
        return -1;
    len = strlen(path);
    if (len >= sizeof(tmp))
        return -1;
    memcpy(tmp, path, len + 1);
    for (i = 1; i < len; i++) {
        if (tmp[i] == '/') {
            tmp[i] = '\0';
            (void)mkdir(tmp, 0755);
            tmp[i] = '/';
        }
    }
    return mkdir(tmp, 0755);
}

static long now_sec(void)
{
    return (long)time(NULL);
}

static int json_escape(const char *in, char *out, size_t cap)
{
    size_t o = 0, i;

    for (i = 0; in[i] != '\0'; i++) {
        unsigned char c = (unsigned char)in[i];
        if (c == '"' || c == '\\') {
            if (o + 2 >= cap)
                return -1;
            out[o++] = '\\';
            out[o++] = (char)c;
        } else if (c < 0x20) {
            if (o + 6 >= cap)
                return -1;
            o += (size_t)snprintf(out + o, cap - o, "\\u%04x", c);
        } else {
            if (o + 1 >= cap)
                return -1;
            out[o++] = (char)c;
        }
    }
    out[o] = '\0';
    return 0;
}

/* Atomic JSON write: tmp file then rename. */
static int write_json(const char *path, const char *body)
{
    char tmp[600];
    FILE *fp;
    int rc;

    snprintf(tmp, sizeof(tmp), "%s.tmp.%ld", path, (long)getpid());
    fp = fopen(tmp, "w");
    if (!fp)
        return -1;
    rc = (fprintf(fp, "%s\n", body) < 0) ? -1 : 0;
    if (fclose(fp) != 0)
        rc = -1;
    if (rc == 0 && rename(tmp, path) != 0)
        rc = -1;
    if (rc != 0)
        (void)unlink(tmp);
    return rc;
}

static int release_marker_exists(const char *state_dir, const char *order,
                                 long pid)
{
    char path[600];
    struct stat st;

    snprintf(path, sizeof(path), "%s/release/pid-%ld", state_dir, pid);
    if (stat(path, &st) == 0)
        return 1;
    snprintf(path, sizeof(path), "%s/release/order-%s", state_dir, order);
    if (stat(path, &st) == 0)
        return 1;
    return 0;
}

static void write_status(const char *state_dir, const char *order, long a,
                         long b, const char *mode, int hold, const char *state,
                         long started_at, const char *archive_path,
                         long listen_fd, long conn_fd)
{
    char path[600], body[1400];
    char esc_order[128];
    char esc_archive[600];
    char esc_mode[64];
    char esc_state[64];

    if (json_escape(order, esc_order, sizeof(esc_order)) != 0)
        return;
    if (json_escape(archive_path ? archive_path : "", esc_archive,
                    sizeof(esc_archive)) != 0)
        return;
    if (json_escape(mode, esc_mode, sizeof(esc_mode)) != 0)
        return;
    if (json_escape(state, esc_state, sizeof(esc_state)) != 0)
        return;

    snprintf(path, sizeof(path), "%s/packers/%ld.json", state_dir, (long)getpid());
    snprintf(body, sizeof(body),
             "{\"pid\":%ld,\"order\":\"%s\",\"a\":%ld,\"b\":%ld,"
             "\"mode\":\"%s\",\"hold\":%s,\"state\":\"%s\","
             "\"started_at\":%ld,\"updated_at\":%ld,"
             "\"listen_fd\":%ld,\"conn_fd\":%ld,"
             "\"archive\":\"%s\",\"total\":%ld}",
             (long)getpid(), esc_order, a, b, esc_mode, hold ? "true" : "false",
             esc_state, started_at, now_sec(), listen_fd, conn_fd,
             esc_archive, a + b);
    (void)write_json(path, body);
}

int main(int argc, char **argv)
{
    const char *order = argc > 1 ? argv[1] : env_or("TN_ORDER", "");
    const char *a_str = argc > 2 ? argv[2] : env_or("TN_A", "");
    const char *b_str = argc > 3 ? argv[3] : env_or("TN_B", "");
    const char *mode = env_or("TN_MODE", "raw");
    const char *state_dir = env_or("TN_STATE_DIR", "/var/lib/tn-diag");
    const char *archive_env = getenv("TN_ARCHIVE_DIR");
    const char *hold_env = env_or("TN_HOLD", "0");
    const char *started_env = env_or("TN_STARTED_AT", "");
    char archive_dir[512];
    char release_dir[512];
    char packers_dir[512];
    char archive_path[600];
    char body[1400];
    char esc_order[128];
    char esc_mode[64];
    char path[600];
    long a = 0, b = 0;
    long listen_fd = -1, conn_fd = -1;
    long started_at = now_sec();
    int hold;
    struct sigaction sa;

    if (!order || !order[0] || strlen(order) > 32) {
        fprintf(stderr, "tn_packer: invalid order '%s'\n", order ? order : "");
        return 2;
    }
    if (parse_long(a_str, &a) != 0 || parse_long(b_str, &b) != 0) {
        fprintf(stderr, "tn_packer: invalid integers '%s' '%s'\n", a_str, b_str);
        return 2;
    }
    if (strcmp(mode, "raw") != 0 && strcmp(mode, "isolated") != 0)
        mode = "raw";
    hold = (strcmp(hold_env, "1") == 0 || strcmp(hold_env, "true") == 0);
    if (started_env[0] && parse_long(started_env, &started_at) != 0)
        started_at = now_sec();

    if (archive_env && *archive_env)
        snprintf(archive_dir, sizeof(archive_dir), "%s", archive_env);
    else
        snprintf(archive_dir, sizeof(archive_dir), "%s/archive", state_dir);
    snprintf(release_dir, sizeof(release_dir), "%s/release", state_dir);
    snprintf(packers_dir, sizeof(packers_dir), "%s/packers", state_dir);

    (void)mkdir_p(state_dir);
    (void)mkdir_p(archive_dir);
    (void)mkdir_p(release_dir);
    (void)mkdir_p(packers_dir);

    {
        char *end = NULL;
        const char *lf = getenv("TN_LISTEN_FD");
        const char *cf = getenv("TN_CONN_FD");
        if (lf && *lf) {
            errno = 0;
            listen_fd = strtol(lf, &end, 10);
            if (errno != 0 || !end || *end)
                listen_fd = -1;
        }
        end = NULL;
        if (cf && *cf) {
            errno = 0;
            conn_fd = strtol(cf, &end, 10);
            if (errno != 0 || !end || *end)
                conn_fd = -1;
        }
    }

    memset(&sa, 0, sizeof(sa));
    sigemptyset(&sa.sa_mask);
    sa.sa_handler = on_usr1;
    sa.sa_flags = 0;
    (void)sigaction(SIGUSR1, &sa, NULL);

    snprintf(archive_path, sizeof(archive_path), "%s/%s-%ld.json", archive_dir,
             order, (long)getpid());

    if (hold) {
        write_status(state_dir, order, a, b, mode, 1, "held", started_at, "",
                     listen_fd, conn_fd);
        while (!g_released && !release_marker_exists(state_dir, order,
                                                      (long)getpid())) {
            struct timespec ts;
            ts.tv_sec = 0;
            ts.tv_nsec = 30L * 1000L * 1000L;
            (void)nanosleep(&ts, NULL);
        }
    }

    if (json_escape(order, esc_order, sizeof(esc_order)) != 0 ||
        json_escape(mode, esc_mode, sizeof(esc_mode)) != 0) {
        fprintf(stderr, "tn_packer: json escape failed\n");
        return 1;
    }

    snprintf(body, sizeof(body),
             "{\"order\":\"%s\",\"a\":%ld,\"b\":%ld,\"total\":%ld,"
             "\"mode\":\"%s\",\"held\":%s,\"packer_pid\":%ld,"
             "\"started_at\":%ld,\"finished_at\":%ld,"
             "\"held_ms\":%ld}",
             esc_order, a, b, a + b, esc_mode, hold ? "true" : "false",
             (long)getpid(), started_at, now_sec(),
             (now_sec() - started_at) * 1000L);
    if (write_json(archive_path, body) != 0)
        fprintf(stderr, "tn_packer: archive write failed: %s (errno=%d)\n",
                strerror(errno), errno);

    snprintf(path, sizeof(path), "%s/packers.log", state_dir);
    {
        FILE *fp = fopen(path, "a");
        if (fp) {
            fprintf(fp, "%ld %s %ld %ld %s total=%ld held=%d\n",
                    (long)getpid(), order, a, b, mode, a + b, hold);
            (void)fclose(fp);
        }
    }

    write_status(state_dir, order, a, b, mode, hold, "done", started_at,
                 archive_path, listen_fd, conn_fd);
    return 0;
}
