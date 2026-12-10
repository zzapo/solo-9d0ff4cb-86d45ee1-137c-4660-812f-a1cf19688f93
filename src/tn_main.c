/*
 * tn_main - 探伤台主程序 (local Linux ELF sample)
 *
 * Listens on a fixed local TCP port.  For every order line
 *   "<order> <a> <b>\n"
 * it answers exactly one line
 *   "ACK <order>\n"
 * and then forks+execs the background packer (src/tn_packer.c).
 *
 * Mode semantics (TN_MODE):
 *   raw       the packer inherits the listening socket and the accepted
 *             connection before the main program closes its own copies.
 *             Therefore, while the packer is held, the port stays occupied
 *             (bind() -> EADDRINUSE) and the client cannot see EOF.
 *   isolated  the inherited descriptors are marked close-on-exec, so the
 *             packer only owns its workload.  The main program's close()
 *             immediately produces EOF for the client and the port is free
 *             as soon as the main program exits.
 *
 * Environment:
 *   TN_MODE         raw | isolated                (default raw)
 *   TN_HOST         bind address                  (default 127.0.0.1)
 *   TN_PORT         fixed TCP port                (default 21101)
 *   TN_PACKER_BIN   path to the packer ELF        (required to spawn)
 *   TN_STATE_DIR    packer state directory        (default /var/lib/tn-diag)
 *   TN_ARCHIVE_DIR  archive directory             (default <state>/archive)
 */

#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#define ORDER_MAX 32
#define LINE_MAX_ 512

static volatile sig_atomic_t g_stop = 0;

static void on_stop_signal(int sig)
{
    (void)sig;
    g_stop = 1;
}

static const char *env_or(const char *name, const char *fallback)
{
    const char *v = getenv(name);
    return (v && *v) ? v : fallback;
}

static long env_long_or(const char *name, long fallback)
{
    const char *v = getenv(name);
    char *end = NULL;
    long n;

    if (!v || !*v)
        return fallback;
    errno = 0;
    n = strtol(v, &end, 10);
    if (errno != 0 || !end || *end != '\0')
        return fallback;
    return n;
}

static int send_all(int fd, const char *buf, size_t len)
{
    size_t off = 0;

    while (off < len) {
        ssize_t n = send(fd, buf + off, len - off, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        if (n == 0)
            return -1;
        off += (size_t)n;
    }
    return 0;
}

/* Read one line; returns 0 on success, -1 on EOF/error. */
static int read_one_line(int fd, char *buf, size_t cap)
{
    size_t off = 0;

    while (off + 1 < cap) {
        ssize_t n = recv(fd, buf + off, cap - 1 - off, 0);
        if (n < 0) {
            if (errno == EINTR) {
                if (g_stop)
                    return -1;
                continue;
            }
            return -1;
        }
        if (n == 0)
            return off > 0 ? 0 : -1;
        off += (size_t)n;
        if (memchr(buf, '\n', off))
            break;
    }
    buf[off] = '\0';
    {
        char *nl = strchr(buf, '\n');
        char *cr;
        if (nl)
            *nl = '\0';
        cr = strchr(buf, '\r');
        if (cr)
            *cr = '\0';
    }
    return off > 0 ? 0 : -1;
}

static int order_token_ok(const char *s)
{
    size_t len, i;

    if (!s)
        return 0;
    len = strlen(s);
    if (len == 0 || len > ORDER_MAX)
        return 0;
    for (i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (!isalnum(c) && c != '_' && c != '-' && c != '.')
            return 0;
    }
    return 1;
}

static int parse_integer(const char *s, long *out)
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

static void set_cloexec(int fd, int on)
{
    int flags;

    if (fd < 0)
        return;
    flags = fcntl(fd, F_GETFD);
    if (flags < 0)
        return;
    if (on)
        flags |= FD_CLOEXEC;
    else
        flags &= ~FD_CLOEXEC;
    (void)fcntl(fd, F_SETFD, flags);
}

/*
 * Fork and exec the packer.  In raw mode the child keeps the listening and
 * accepted descriptors across execve; in isolated mode those descriptors are
 * close-on-exec so the packer never owns the port or the client socket.
 */
static pid_t spawn_packer(const char *order, long a, long b, int listen_fd,
                          int conn_fd, const char *mode, const char *packer,
                          const char *state_dir, const char *archive_dir)
{
    pid_t pid = fork();

    if (pid < 0)
        return -1;
    if (pid == 0) {
        int isolated = strcmp(mode, "isolated") == 0;
        char a_buf[64], b_buf[64], lfd_buf[32], cfd_buf[32];
        char started_buf[64];

        set_cloexec(listen_fd, isolated);
        set_cloexec(conn_fd, isolated);

        snprintf(a_buf, sizeof(a_buf), "%ld", a);
        snprintf(b_buf, sizeof(b_buf), "%ld", b);
        snprintf(lfd_buf, sizeof(lfd_buf), "%d", isolated ? -1 : listen_fd);
        snprintf(cfd_buf, sizeof(cfd_buf), "%d", isolated ? -1 : conn_fd);
        snprintf(started_buf, sizeof(started_buf), "%ld", (long)time(NULL));

        setenv("TN_ORDER", order, 1);
        setenv("TN_A", a_buf, 1);
        setenv("TN_B", b_buf, 1);
        setenv("TN_MODE", mode, 1);
        setenv("TN_LISTEN_FD", lfd_buf, 1);
        setenv("TN_CONN_FD", cfd_buf, 1);
        setenv("TN_STATE_DIR", state_dir, 1);
        setenv("TN_ARCHIVE_DIR", archive_dir, 1);
        setenv("TN_STARTED_AT", started_buf, 1);

        execl(packer, packer, order, a_buf, b_buf, (char *)NULL);
        fprintf(stderr, "exec packer %s failed: %s\n", packer, strerror(errno));
        _exit(127);
    }
    return pid;
}

int main(void)
{
    const char *mode = env_or("TN_MODE", "raw");
    const char *host = env_or("TN_HOST", "127.0.0.1");
    const char *packer = env_or("TN_PACKER_BIN", "");
    const char *state_dir = env_or("TN_STATE_DIR", "/var/lib/tn-diag");
    const char *archive_env = getenv("TN_ARCHIVE_DIR");
    char archive_dir[512];
    long port_l = env_long_or("TN_PORT", 21101);
    unsigned short port;
    int listen_fd;
    struct sockaddr_in addr;
    struct sigaction sa;

    if (archive_env && *archive_env)
        snprintf(archive_dir, sizeof(archive_dir), "%s", archive_env);
    else
        snprintf(archive_dir, sizeof(archive_dir), "%s/archive", state_dir);

    if (port_l <= 0 || port_l > 65535) {
        fprintf(stderr, "invalid TN_PORT: %ld\n", port_l);
        return 2;
    }
    port = (unsigned short)port_l;

    if (strcmp(mode, "raw") != 0 && strcmp(mode, "isolated") != 0) {
        fprintf(stderr, "invalid TN_MODE: %s (raw|isolated)\n", mode);
        return 2;
    }

    /* SIGCHLD ignored => packer children are reaped automatically. */
    memset(&sa, 0, sizeof(sa));
    sigemptyset(&sa.sa_mask);
    sa.sa_handler = SIG_IGN;
    sa.sa_flags = 0;
    (void)sigaction(SIGCHLD, &sa, NULL);

    /* No SA_RESTART: SIGTERM/SIGINT must interrupt accept(). */
    memset(&sa, 0, sizeof(sa));
    sigemptyset(&sa.sa_mask);
    sa.sa_handler = on_stop_signal;
    sa.sa_flags = 0;
    (void)sigaction(SIGTERM, &sa, NULL);
    (void)sigaction(SIGINT, &sa, NULL);

    listen_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd < 0) {
        fprintf(stderr, "socket failed: %s (errno=%d)\n", strerror(errno), errno);
        return 1;
    }
    {
        int one = 1;
        (void)setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    }

    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    if (inet_pton(AF_INET, host, &addr.sin_addr) != 1) {
        fprintf(stderr, "invalid TN_HOST: %s\n", host);
        close(listen_fd);
        return 2;
    }

    if (bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        int err = errno;
        fprintf(stderr, "bind %s:%hu failed: %s (errno=%d)\n", host, port,
                strerror(err), err);
        close(listen_fd);
        return (err == EADDRINUSE) ? 98 : 1;
    }
    if (listen(listen_fd, 64) < 0) {
        fprintf(stderr, "listen failed: %s (errno=%d)\n", strerror(errno), errno);
        close(listen_fd);
        return 1;
    }

    printf("READY pid=%ld port=%hu mode=%s\n", (long)getpid(), port, mode);
    fflush(stdout);

    while (!g_stop) {
        int conn_fd = accept(listen_fd, NULL, NULL);
        char line[LINE_MAX_];
        char order[ORDER_MAX + 1];
        char a_tok[64], b_tok[64], ack[ORDER_MAX + 64];
        long a = 0, b = 0;
        ssize_t n;
        pid_t child;

        if (conn_fd < 0) {
            if (errno == EINTR)
                continue;
            if (g_stop)
                break;
            fprintf(stderr, "accept failed: %s (errno=%d)\n", strerror(errno), errno);
            continue;
        }

        if (read_one_line(conn_fd, line, sizeof(line)) != 0) {
            fprintf(stderr, "order read failed: peer closed or error\n");
            close(conn_fd);
            continue;
        }

        memset(order, 0, sizeof(order));
        memset(a_tok, 0, sizeof(a_tok));
        memset(b_tok, 0, sizeof(b_tok));
        n = sscanf(line, "%32s %63s %63s", order, a_tok, b_tok);
        if (n != 3 || !order_token_ok(order) || parse_integer(a_tok, &a) != 0 ||
            parse_integer(b_tok, &b) != 0) {
            fprintf(stderr, "invalid order line: '%s'\n", line);
            (void)send_all(conn_fd, "ERR invalid order\n", 18);
            close(conn_fd);
            continue;
        }

        snprintf(ack, sizeof(ack), "ACK %s\n", order);
        if (send_all(conn_fd, ack, strlen(ack)) < 0) {
            fprintf(stderr, "ACK send failed: %s (errno=%d)\n", strerror(errno), errno);
            close(conn_fd);
            continue;
        }

        child = spawn_packer(order, a, b, listen_fd, conn_fd, mode, packer,
                             state_dir, archive_dir);
        if (child < 0)
            fprintf(stderr, "fork packer failed: %s (errno=%d)\n", strerror(errno), errno);
        else
            printf("ORDER %s %ld %ld packer_pid=%ld mode=%s\n", order, a, b,
                   (long)child, mode);

        /*
         * Parent drops its copies.  In raw mode the packer still owns both
         * descriptors, so the port remains bound and the client sees no EOF
         * until the packer exits.
         */
        close(conn_fd);
        fflush(stdout);
    }

    close(listen_fd);
    printf("EXIT pid=%ld mode=%s\n", (long)getpid(), mode);
    fflush(stdout);
    return 0;
}
