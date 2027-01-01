"""Regression test for atomic counter updates in proc_module.c."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PROC_MODULE_C = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "examples"
    / "proc_module"
    / "proc_module.c"
)

STUB_HEADERS = {
    "linux/init.h": """\
#ifndef _STUB_INIT_H
#define _STUB_INIT_H
#define __init
#define __exit
#endif
""",
    "linux/module.h": """\
#ifndef _STUB_MODULE_H
#define _STUB_MODULE_H
#define MODULE_LICENSE(x)
#define MODULE_AUTHOR(x)
#define MODULE_DESCRIPTION(x)
#define MODULE_VERSION(x)
#define module_init(fn)
#define module_exit(fn)
#endif
""",
    "linux/kernel.h": """\
#ifndef _STUB_KERNEL_H
#define _STUB_KERNEL_H
#include <stddef.h>
#define KERN_INFO ""
#define KERN_ERR ""
#define ENOMEM 12
static inline int printk(const char *fmt, ...) { (void)fmt; return 0; }
#endif
""",
    "linux/atomic.h": """\
#ifndef _STUB_ATOMIC_H
#define _STUB_ATOMIC_H
typedef struct { int counter; } atomic_t;
#define ATOMIC_INIT(i) { (i) }
static inline int atomic_inc_return(atomic_t *v) {
    return __atomic_add_fetch(&v->counter, 1, __ATOMIC_SEQ_CST);
}
#endif
""",
    "linux/fs.h": """\
#ifndef _STUB_FS_H
#define _STUB_FS_H
struct inode;
struct file;
#endif
""",
    "linux/seq_file.h": """\
#ifndef _STUB_SEQ_FILE_H
#define _STUB_SEQ_FILE_H
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
struct seq_file {
    int last_counter;
};
struct inode;
struct file;
static inline void seq_printf(struct seq_file *m, const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    if (strcmp(fmt, "Counter: %d\\n") == 0) {
        m->last_counter = va_arg(ap, int);
    }
    va_end(ap);
}
static inline int single_open(struct file *f, int (*show)(struct seq_file *, void *), void *d) {
    (void)f; (void)show; (void)d; return 0;
}
static inline int seq_read(struct file *f, char *b, size_t c, long *o) {
    (void)f; (void)b; (void)c; (void)o; return 0;
}
static inline long seq_lseek(struct file *f, long o, int w) {
    (void)f; (void)o; (void)w; return 0;
}
static inline int single_release(struct inode *i, struct file *f) {
    (void)i; (void)f; return 0;
}
#endif
""",
    "linux/proc_fs.h": """\
#ifndef _STUB_PROC_FS_H
#define _STUB_PROC_FS_H
#include <stddef.h>
#include <linux/seq_file.h>
struct proc_dir_entry { int dummy; };
struct proc_ops {
    int (*proc_open)(struct inode *, struct file *);
    int (*proc_read)(struct file *, char *, size_t, long *);
    long (*proc_lseek)(struct file *, long, int);
    int (*proc_release)(struct inode *, struct file *);
};
static inline struct proc_dir_entry *proc_create(
    const char *name, unsigned int mode, struct proc_dir_entry *parent, const struct proc_ops *ops
) {
    (void)name; (void)mode; (void)parent; (void)ops;
    return NULL;
}
static inline void proc_remove(struct proc_dir_entry *entry) { (void)entry; }
#endif
""",
    "linux/uaccess.h": "",
    "linux/uts.h": "",
    "linux/utsname.h": """\
#ifndef _STUB_UTSNAME_H
#define _STUB_UTSNAME_H
struct new_utsname {
    const char *release;
    const char *machine;
};
static inline struct new_utsname *utsname(void) {
    static struct new_utsname u = { "6.6.0-stub", "x86_64" };
    return &u;
}
#endif
""",
    "linux/version.h": """\
#ifndef _STUB_VERSION_H
#define _STUB_VERSION_H
#define KERNEL_VERSION(a, b, c) (((a) << 16) + ((b) << 8) + ((c) > 255 ? 255 : (c)))
#define LINUX_VERSION_CODE KERNEL_VERSION(6, 6, 0)
#endif
""",
}

HARNESS_TEMPLATE = """\
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>

#include "{proc_module_c}"

#define NUM_THREADS 8
#define ITERS_PER_THREAD 2000
#define TOTAL (NUM_THREADS * ITERS_PER_THREAD)

static unsigned char seen[TOTAL + 1];

static void *worker(void *arg) {{
    (void)arg;
    struct seq_file m;
    for (int i = 0; i < ITERS_PER_THREAD; i++) {{
        m.last_counter = -1;
        if (hello_proc_show(&m, NULL) != 0) {{
            fprintf(stderr, "hello_proc_show failed\\n");
            exit(2);
        }}
        if (m.last_counter < 1 || m.last_counter > TOTAL) {{
            fprintf(stderr, "counter out of range: %d\\n", m.last_counter);
            exit(3);
        }}
        unsigned char prev = __atomic_exchange_n(&seen[m.last_counter], 1, __ATOMIC_SEQ_CST);
        if (prev != 0) {{
            fprintf(stderr, "duplicate counter observed: %d\\n", m.last_counter);
            exit(4);
        }}
    }}
    return NULL;
}}

int main(void) {{
    pthread_t threads[NUM_THREADS];
    for (int i = 0; i < NUM_THREADS; i++) {{
        if (pthread_create(&threads[i], NULL, worker, NULL) != 0) {{
            fprintf(stderr, "pthread_create failed\\n");
            return 1;
        }}
    }}
    for (int i = 0; i < NUM_THREADS; i++) {{
        pthread_join(threads[i], NULL);
    }}
    for (int i = 1; i <= TOTAL; i++) {{
        if (seen[i] != 1) {{
            fprintf(stderr, "missing counter value: %d\\n", i);
            return 5;
        }}
    }}
    return 0;
}}
"""


class ProcModuleAtomicCounterTests(unittest.TestCase):
    def test_uses_atomic_inc_return_without_bare_increment(self) -> None:
        source = PROC_MODULE_C.read_text(encoding="utf-8")
        self.assertIn("#include <linux/atomic.h>", source)
        self.assertIn("static atomic_t counter = ATOMIC_INIT(0);", source)
        self.assertIn("atomic_inc_return(&counter)", source)
        self.assertNotIn("counter++", source)

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_concurrent_hello_proc_show_emits_unique_sequential_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inc_dir = tmp_path / "include"
            for rel, content in STUB_HEADERS.items():
                header = inc_dir / rel
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text(content, encoding="utf-8")

            harness = tmp_path / "harness.c"
            binary = tmp_path / "harness"
            harness.write_text(
                HARNESS_TEMPLATE.format(proc_module_c=PROC_MODULE_C.as_posix()),
                encoding="utf-8",
            )
            compile_res = subprocess.run(
                ["gcc", "-pthread", f"-I{inc_dir}", str(harness), "-o", str(binary)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                compile_res.returncode,
                0,
                f"gcc failed:\nstdout:\n{compile_res.stdout}\nstderr:\n{compile_res.stderr}",
            )
            run_res = subprocess.run(
                [str(binary)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                run_res.returncode,
                0,
                f"harness failed:\nstdout:\n{run_res.stdout}\nstderr:\n{run_res.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
