/* Run only in the build stage. Schedule policy changes exactly at crypt(),
 * without relying on CPU speed, sleeps or real credentials. */
#include <assert.h>
#include <errno.h>
#include "admit.c"

static const char *replacement;
static char verifier[512];

int __real_rename(const char *, const char *);

int
__wrap_rename(const char *from, const char *to)
{
    /* A revocation must wait until the session receipt is visible. */
    if (strcmp(to, SW_RUN "access")) {
        int fd = open(SW_RUN, O_DIRECTORY|O_RDONLY);
        assert(fd >= 0);
        assert(flock(fd, LOCK_EX|LOCK_NB) == -1 && errno == EWOULDBLOCK);
        assert(close(fd) == 0);
    }
    return __real_rename(from, to);
}

static void
publish(const char *hash)
{
    FILE *f = fopen(SW_RUN "next", "w");
    assert(f);
    if (hash)
        assert(fprintf(f, "probe 49001 49001 0 login_probe ftp token 0 %s /data/jail\n",
                       hash) > 0);
    assert(fclose(f) == 0);
    assert(rename(SW_RUN "next", SW_RUN "access") == 0);
}

char *__real_crypt(const char *, const char *);

char *
__wrap_crypt(const char *password, const char *hash)
{
    int fd = open(SW_RUN, O_DIRECTORY|O_RDONLY);
    assert(fd >= 0 && flock(fd, LOCK_EX|LOCK_NB) == 0);
    publish(replacement);
    assert(close(fd) == 0);
    return __real_crypt(password, hash);
}

int
main(void)
{
    char receipt[128];
    snprintf(receipt, sizeof receipt, SW_RUN "sessions/%d", getpid());
    char *hash = __real_crypt("fixture", "$6$probe$");
    assert(hash && !strncmp(hash, "$6$", 3) && strlen(hash) < sizeof verifier);
    strcpy(verifier, hash);
    publish(verifier);
    struct sw_grant grant;
    assert(sw_lookup("probe", "ftp", NULL, &grant));
    replacement = NULL;
    assert(!sw_issue("probe", "ftp", NULL, "fixture"));
    publish(verifier);
    replacement = "$6$changed$";
    assert(!sw_issue("probe", "ftp", NULL, "fixture"));
    publish(verifier);
    replacement = verifier;
    assert(!sw_issue("probe", "ftp", NULL, "incorrect"));
    assert(access(receipt, F_OK) == -1);
    assert(sw_issue("probe", "ftp", NULL, "fixture"));
    assert(access(receipt, F_OK) == 0);
    return 0;
}
