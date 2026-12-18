/* LD_PRELOAD shim for containers without CAP_AUDIT_WRITE.
 *
 * Debian's sshd is built with USE_LINUX_AUDIT.  During PTY allocation the
 * monitor calls record_login() -> audit_session_open() -> libaudit's
 * audit_open()/audit_log_acct_message().  In an unprivileged container the
 * audit netlink write fails with EPERM and OpenSSH's audit_session_open()
 * calls fatal(), killing every interactive session during pty-req.
 *
 * Returning EAFNOSUPPORT from audit_open() makes OpenSSH treat the kernel as
 * having no audit support ("No audit support in kernel") and continue
 * normally.  Non-interactive commands never record login, so they were
 * unaffected.
 */
#include <errno.h>

int audit_open(void)
{
	errno = EAFNOSUPPORT;
	return -1;
}

int audit_log_acct_message(int audit_fd, int type, const char *pgname,
    const char *op, const char *name, unsigned int id, const char *host,
    const char *addr, const char *tty, int result)
{
	(void)audit_fd; (void)type; (void)pgname; (void)op; (void)name;
	(void)id; (void)host; (void)addr; (void)tty; (void)result;
	return 1;
}
