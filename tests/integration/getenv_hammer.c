/* A test aid for the Linux start-up crash in `test_startup_environment.py` and `startup_stress.py`.
 *
 * Loaded with LD_PRELOAD, it starts one thread, right after the process creates its first thread, that
 * reads the environment in a tight loop with getenv(), as OpenSSL does when it looks for its certificate
 * paths. A process that changes its environment (setenv) after its first thread exists then races with
 * this reader: setenv may free the array the reader is walking, and the reader dies from SIGSEGV. A
 * process that finished changing its environment before it created a thread is not affected.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <pthread.h>
#include <stdlib.h>

typedef int (*create_fn)(pthread_t *, const pthread_attr_t *, void *(*)(void *), void *);

static void *hammer(void *unused)
{
    (void)unused;
    for (;;) {
        getenv("SSL_CERT_DIR");
        getenv("SSL_CERT_FILE");
    }
    return NULL;
}

int pthread_create(pthread_t *thread, const pthread_attr_t *attr, void *(*start)(void *), void *arg)
{
    static create_fn real;
    static int started;
    if (!real)
        real = (create_fn)dlsym(RTLD_NEXT, "pthread_create");
    int result = real(thread, attr, start, arg);
    if (result == 0 && !__sync_lock_test_and_set(&started, 1)) {
        pthread_t reader;
        real(&reader, NULL, hammer, NULL);
    }
    return result;
}
