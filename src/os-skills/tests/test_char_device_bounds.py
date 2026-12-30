"""Regression tests for bounds and copy-fault handling in char_device.c."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

CHAR_DEVICE_C = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "examples"
    / "char_device"
    / "char_device.c"
)
SKILL_MD = Path(__file__).resolve().parents[1] / "devops/kernel-dev/SKILL.md"

STUB_HEADERS = {
    "linux/init.h": r"""
#ifndef _STUB_INIT_H
#define _STUB_INIT_H
#define __init
#define __exit
#endif
""".lstrip(),
    "linux/module.h": r"""
#ifndef _STUB_MODULE_H
#define _STUB_MODULE_H
#define THIS_MODULE ((struct module *)0)
#define MODULE_LICENSE(x)
#define MODULE_AUTHOR(x)
#define MODULE_DESCRIPTION(x)
#define MODULE_VERSION(x)
#define module_init(fn) \
    static int (*const _stub_init_##fn)(void) __attribute__((unused)) = (fn)
#define module_exit(fn) \
    static void (*const _stub_exit_##fn)(void) __attribute__((unused)) = (fn)
struct module { int dummy; };
#endif
""".lstrip(),
    "linux/kernel.h": r"""
#ifndef _STUB_KERNEL_H
#define _STUB_KERNEL_H
#include <stddef.h>
#include <sys/types.h>
#define KERN_INFO ""
#define KERN_ERR ""
#define MAJOR(dev) ((int)((dev) >> 20))
#define MINOR(dev) ((int)((dev) & ((1U << 20) - 1)))
#define IS_ERR(ptr) ((unsigned long)(ptr) >= (unsigned long)-4095)
#define PTR_ERR(ptr) ((long)(ptr))
static inline int printk(const char *fmt, ...) { (void)fmt; return 0; }
#endif
""".lstrip(),
    "linux/errno.h": r"""
#ifndef _STUB_ERRNO_H
#define _STUB_ERRNO_H
#define EINTR 4
#define EFAULT 14
#define EINVAL 22
#define ERESTARTSYS 512
#endif
""".lstrip(),
    "linux/mutex.h": r"""
#ifndef _STUB_MUTEX_H
#define _STUB_MUTEX_H
#include <linux/errno.h>
#include <pthread.h>
struct mutex { pthread_mutex_t lock; };
#define DEFINE_MUTEX(name) struct mutex name = { PTHREAD_MUTEX_INITIALIZER }
static int stub_mutex_interrupt = 0;
static inline int mutex_lock_interruptible(struct mutex *m) { return stub_mutex_interrupt ? -EINTR : pthread_mutex_lock(&m->lock); }
static inline void mutex_unlock(struct mutex *m) { pthread_mutex_unlock(&m->lock); }
#endif
""".lstrip(),
    "linux/string.h": r"""
#ifndef _STUB_STRING_H
#define _STUB_STRING_H
#include <string.h>
#endif
""".lstrip(),
    "linux/fs.h": r"""
#ifndef _STUB_FS_H
#define _STUB_FS_H
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>
#ifndef __user
#define __user
#endif
#if !defined(__linux__)
typedef long long loff_t;
#endif
struct inode { int dummy; };
struct file { int dummy; };
struct module;
struct file_operations {
    struct module *owner;
    int (*open)(struct inode *, struct file *);
    int (*release)(struct inode *, struct file *);
    ssize_t (*read)(struct file *, char __user *, size_t, loff_t *);
    ssize_t (*write)(struct file *, const char __user *, size_t, loff_t *);
};
static inline int alloc_chrdev_region(dev_t *dev, unsigned baseminor, unsigned count, const char *name) {
    (void)baseminor; (void)count; (void)name;
    *dev = 0;
    return 0;
}
static inline void unregister_chrdev_region(dev_t from, unsigned count) {
    (void)from; (void)count;
}
#endif
""".lstrip(),
    "linux/cdev.h": r"""
#ifndef _STUB_CDEV_H
#define _STUB_CDEV_H
#include <linux/fs.h>
struct cdev {
    struct module *owner;
    const struct file_operations *ops;
};
static inline void cdev_init(struct cdev *cdev, const struct file_operations *fops) {
    cdev->ops = fops;
}
static inline int cdev_add(struct cdev *p, dev_t dev, unsigned count) {
    (void)p; (void)dev; (void)count;
    return 0;
}
static inline void cdev_del(struct cdev *p) { (void)p; }
#endif
""".lstrip(),
    "linux/device.h": r"""
#ifndef _STUB_DEVICE_H
#define _STUB_DEVICE_H
#include <linux/fs.h>
struct class { int dummy; };
struct device { int dummy; };
static inline struct class *class_create(const char *name) {
    static struct class cls;
    (void)name;
    return &cls;
}
static inline void class_destroy(struct class *cls) { (void)cls; }
static inline struct device *device_create(
    struct class *cls, struct device *parent, dev_t devt, void *drvdata, const char *fmt, ...
) {
    static struct device dev;
    (void)cls; (void)parent; (void)devt; (void)drvdata; (void)fmt;
    return &dev;
}
static inline void device_destroy(struct class *cls, dev_t devt) {
    (void)cls; (void)devt;
}
#endif
""".lstrip(),
    "linux/version.h": r"""
#ifndef _STUB_VERSION_H
#define _STUB_VERSION_H
#define KERNEL_VERSION(a, b, c) (((a) << 16) + ((b) << 8) + ((c) > 255 ? 255 : (c)))
#define LINUX_VERSION_CODE KERNEL_VERSION(6, 6, 0)
#endif
""".lstrip(),
    "linux/uaccess.h": r"""
#ifndef _STUB_UACCESS_H
#define _STUB_UACCESS_H
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int stub_copy_to_calls = 0;
static int stub_copy_from_calls = 0;
static unsigned long stub_last_to_n = 0;
static unsigned long stub_last_from_n = 0;
static int stub_copy_to_fault_mode = 0;   /* 0=ok, 1=full fault, 2=partial fault */
static int stub_copy_from_fault_mode = 0; /* 0=ok, 1=full fault, 2=partial fault */

static inline unsigned long copy_to_user(void *to, const void *from, unsigned long n) {
    stub_copy_to_calls++;
    stub_last_to_n = n;
    if (n > 256UL) {
        fprintf(stderr, "copy_to_user called with out-of-bounds length: %lu\n", n);
        exit(10);
    }
    if (stub_copy_to_fault_mode == 1) {
        return n;
    }
    if (stub_copy_to_fault_mode == 2) {
        unsigned long copied = n > 1UL ? n / 2UL : 0UL;
        if (copied > 0UL) {
            memcpy(to, from, copied);
        }
        return n - copied;
    }
    memcpy(to, from, n);
    return 0;
}

static inline unsigned long copy_from_user(void *to, const void *from, unsigned long n) {
    stub_copy_from_calls++;
    stub_last_from_n = n;
    if (n > 256UL) {
        fprintf(stderr, "copy_from_user called with out-of-bounds length: %lu\n", n);
        exit(11);
    }
    if (stub_copy_from_fault_mode == 1) {
        return n;
    }
    if (stub_copy_from_fault_mode == 2) {
        /* Simulate a partial copy that writes into `to` before faulting. */
        unsigned long copied = n > 1UL ? n / 2UL : 0UL;
        if (copied > 0UL) {
            memcpy(to, from, copied);
        }
        return n - copied;
    }
    memcpy(to, from, n);
    return 0;
}
#endif
""".lstrip(),
}

HARNESS_TEMPLATE = r"""
#define _GNU_SOURCE
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "{char_device_c}"

#define CHECK(cond, msg) \
    do {{ \
        if (!(cond)) {{ \
            fprintf(stderr, "FAIL line %d: %s\n", __LINE__, (msg)); \
            return 1; \
        }} \
    }} while (0)

static void reset_stub_counters(void) {{
    stub_copy_to_calls = 0;
    stub_copy_from_calls = 0;
    stub_last_to_n = 0;
    stub_last_from_n = 0;
    stub_copy_to_fault_mode = 0;
    stub_copy_from_fault_mode = 0;
}}

int main(void) {{
    char out[BUFFER_SIZE + 16];
    char payload[BUFFER_SIZE + 64];
    loff_t off = 0;
    ssize_t rc;

    /* 1. Default message read and chunked offset progression */
    reset_stub_counters();
    memset(out, 0, sizeof(out));
    rc = chardev_read(NULL, out, 5, &off);
    CHECK(rc == 5, "first chunk should return 5");
    CHECK(off == 5, "offset should advance to 5");
    CHECK(memcmp(out, "Hello", 5) == 0, "first chunk bytes mismatch");

    rc = chardev_read(NULL, out + 5, 64, &off);
    CHECK(rc == 18, "remaining default message should return 18");
    CHECK(off == 23, "offset should advance to 23");
    CHECK(memcmp(out, "Hello from char_device!", 23) == 0, "full default message mismatch");

    rc = chardev_read(NULL, out, 16, &off);
    CHECK(rc == 0, "read at EOF should return 0");
    CHECK(off == 23, "EOF read must not change offset");

    /* 2. Negative and NULL offsets must return -EINVAL without calling copy_to_user */
    reset_stub_counters();
    rc = chardev_read(NULL, out, 16, NULL);
    CHECK(rc == -EINVAL, "NULL offset must return -EINVAL");
    CHECK(stub_copy_to_calls == 0, "NULL offset must not call copy_to_user");

    loff_t neg_offsets[] = {{ -1, -64, LLONG_MIN }};
    for (size_t i = 0; i < sizeof(neg_offsets) / sizeof(neg_offsets[0]); i++) {{
        reset_stub_counters();
        off = neg_offsets[i];
        rc = chardev_read(NULL, out, 16, &off);
        CHECK(rc == -EINVAL, "negative offset must return -EINVAL");
        CHECK(off == neg_offsets[i], "negative offset must remain unchanged");
        CHECK(stub_copy_to_calls == 0, "negative offset must not call copy_to_user");
    }}

    /* 2b. NULL and negative write offsets must return -EINVAL without copying */
    reset_stub_counters();
    rc = chardev_write(NULL, "x", 1, NULL);
    CHECK(rc == -EINVAL, "NULL write offset must return -EINVAL");
    CHECK(stub_copy_from_calls == 0, "NULL write offset must not call copy_from_user");
    loff_t neg_write_offsets[] = {{ -1, -64, LLONG_MIN }};
    for (size_t i = 0; i < sizeof(neg_write_offsets) / sizeof(neg_write_offsets[0]); i++) {{
        reset_stub_counters();
        off = neg_write_offsets[i];
        rc = chardev_write(NULL, "x", 1, &off);
        CHECK(rc == -EINVAL, "negative write offset must return -EINVAL");
        CHECK(off == neg_write_offsets[i], "negative write offset must remain unchanged");
        CHECK(stub_copy_from_calls == 0, "negative write offset must not call copy_from_user");
        CHECK(message_size == 23, "rejected write must not change message_size");
    }}

    /* 3. Large offsets (>= message_size, including > 32-bit) must return 0 */
    loff_t large_offsets[] = {{ 23, 1000, 0x100000000LL }};
    for (size_t i = 0; i < sizeof(large_offsets) / sizeof(large_offsets[0]); i++) {{
        reset_stub_counters();
        off = large_offsets[i];
        rc = chardev_read(NULL, out, 16, &off);
        CHECK(rc == 0, "offset >= message_size must return 0");
        CHECK(off == large_offsets[i], "large offset must remain unchanged");
        CHECK(stub_copy_to_calls == 0, "EOF offset must not call copy_to_user");
    }}

    /* 4. Zero-length read must return 0 without calling copy_to_user */
    reset_stub_counters();
    off = 0;
    rc = chardev_read(NULL, out, 0, &off);
    CHECK(rc == 0, "zero-length read must return 0");
    CHECK(off == 0, "zero-length read must keep offset 0");
    CHECK(stub_copy_to_calls == 0, "zero-length read must not call copy_to_user");

    /* 5. Large count values that overflow signed int must clamp cleanly on read */
    size_t large_counts[] = {{
        (size_t)0x80000000UL,
        (size_t)0xffffffffUL,
        (size_t)0x100000000ULL,
        SIZE_MAX
    }};
    for (size_t i = 0; i < sizeof(large_counts) / sizeof(large_counts[0]); i++) {{
        reset_stub_counters();
        memset(out, 0, sizeof(out));
        off = 6;
        rc = chardev_read(NULL, out, large_counts[i], &off);
        CHECK(rc == 17, "large-count read should return exact remaining bytes");
        CHECK(stub_copy_to_calls == 1, "large-count read should call copy_to_user once");
        CHECK(stub_last_to_n == 17UL, "copy_to_user length should be 17");
        CHECK(off == 23, "large-count read should advance offset to 23");
        CHECK(memcmp(out, "from char_device!", 17) == 0, "large-count read bytes mismatch");
    }}

    /* 6. copy_to_user full and partial faults must return -EFAULT without advancing offset */
    for (int mode = 1; mode <= 2; mode++) {{
        reset_stub_counters();
        stub_copy_to_fault_mode = mode;
        off = 4;
        rc = chardev_read(NULL, out, 10, &off);
        CHECK(rc == -EFAULT, "copy_to_user fault must return -EFAULT");
        CHECK(off == 4, "copy_to_user fault must leave offset unchanged");
    }}

    /* 7. Normal write and readback */
    reset_stub_counters();
    off = 0;
    rc = chardev_write(NULL, "stable-message", 14, &off);
    CHECK(rc == 14, "normal write must return 14");
    CHECK(message_size == 14, "message_size must update to 14");
    CHECK(message_buffer[14] == '\0', "message_buffer must be NUL-terminated");

    /* 8. copy_from_user full and partial faults must return -EFAULT and preserve previous buffer */
    for (int mode = 1; mode <= 2; mode++) {{
        reset_stub_counters();
        stub_copy_from_fault_mode = mode;
        rc = chardev_write(NULL, "CORRUPTED-DATA", 14, &off);
        CHECK(rc == -EFAULT, "copy_from_user fault must return -EFAULT");
        CHECK(message_size == 14, "message_size must remain unchanged after write fault");
        CHECK(strcmp(message_buffer, "stable-message") == 0, "message_buffer must stay intact after write fault");
    }}

    /* 9. Oversized writes (including counts overflowing signed int) must clamp to BUFFER_SIZE - 1 */
    for (size_t i = 0; i < sizeof(payload); i++) {{
        payload[i] = (char)('A' + (i % 26));
    }}
    size_t write_counts[] = {{
        BUFFER_SIZE,
        BUFFER_SIZE + 50,
        (size_t)0x80000000UL,
        (size_t)0xffffffffUL,
        (size_t)0x100000000ULL,
        SIZE_MAX
    }};
    for (size_t i = 0; i < sizeof(write_counts) / sizeof(write_counts[0]); i++) {{
        reset_stub_counters();
        rc = chardev_write(NULL, payload, write_counts[i], &off);
        CHECK(rc == BUFFER_SIZE - 1, "oversized write must clamp to BUFFER_SIZE - 1");
        CHECK(stub_copy_from_calls == 1, "oversized write must call copy_from_user once");
        CHECK(stub_last_from_n == (unsigned long)(BUFFER_SIZE - 1), "copy_from_user length must be BUFFER_SIZE - 1");
        CHECK(message_size == BUFFER_SIZE - 1, "message_size must equal BUFFER_SIZE - 1");
        CHECK(message_buffer[BUFFER_SIZE - 1] == '\0', "clamped write must NUL-terminate");
        CHECK(memcmp(message_buffer, payload, BUFFER_SIZE - 1) == 0, "clamped write payload mismatch");
    }}

    /* Read back the full clamped buffer */
    reset_stub_counters();
    memset(out, 0, sizeof(out));
    off = 0;
    rc = chardev_read(NULL, out, SIZE_MAX, &off);
    CHECK(rc == BUFFER_SIZE - 1, "readback of clamped buffer must return BUFFER_SIZE - 1");
    CHECK(memcmp(out, payload, BUFFER_SIZE - 1) == 0, "readback of clamped buffer mismatch");

    /* 10. Zero-length write clears the buffer without calling copy_from_user */
    reset_stub_counters();
    rc = chardev_write(NULL, payload, 0, &off);
    CHECK(rc == 0, "zero-length write must return 0");
    CHECK(stub_copy_from_calls == 0, "zero-length write must not call copy_from_user");
    CHECK(message_size == 0, "zero-length write must reset message_size to 0");
    CHECK(message_buffer[0] == '\0', "zero-length write must NUL-terminate at index 0");

    off = 0;
    rc = chardev_read(NULL, out, 32, &off);
    CHECK(rc == 0, "read after zero-length write must return 0");

    /* 11. Write resets the read offset so the next read returns the new message */
    reset_stub_counters();
    off = 0;
    rc = chardev_write(NULL, "Hello from char_device!", 23, &off);
    CHECK(rc == 23, "write before offset reset test must return 23");
    CHECK(off == 0, "write must reset offset to 0");
    memset(out, 0, sizeof(out));
    rc = chardev_read(NULL, out, 5, &off);
    CHECK(rc == 5, "first chunk after write must return 5");
    CHECK(off == 5, "offset must advance to 5 after first chunk");
    CHECK(memcmp(out, "Hello", 5) == 0, "first chunk after write mismatch");
    rc = chardev_write(NULL, "hi", 2, &off);
    CHECK(rc == 2, "short write must return 2");
    CHECK(off == 0, "short write must reset offset to 0");
    memset(out, 0, sizeof(out));
    rc = chardev_read(NULL, out, 100, &off);
    CHECK(rc == 2, "read after short write must return 2");
    CHECK(off == 2, "offset must advance to 2 after short write read");
    CHECK(memcmp(out, "hi", 2) == 0, "read after short write mismatch");
    rc = chardev_write(NULL, "0123456789", 10, &off);
    CHECK(rc == 10, "write after partial read must return 10");
    CHECK(off == 0, "write after partial read must reset offset to 0");
    memset(out, 0, sizeof(out));
    rc = chardev_read(NULL, out, 100, &off);
    CHECK(rc == 10, "read after partial read and write must return 10");
    CHECK(off == 10, "offset must advance to 10");
    CHECK(memcmp(out, "0123456789", 10) == 0, "read after partial read and write mismatch");

    /* 12. Zero-length write also resets the read offset */
    off = 0;
    rc = chardev_write(NULL, "abcdef", 6, &off);
    CHECK(rc == 6, "write before zero-length reset test must return 6");
    rc = chardev_read(NULL, out, 2, &off);
    CHECK(rc == 2, "partial read before zero-length write must return 2");
    CHECK(off == 2, "offset must advance to 2 before zero-length write");
    rc = chardev_write(NULL, payload, 0, &off);
    CHECK(rc == 0, "zero-length write must return 0");
    CHECK(off == 0, "zero-length write must reset offset to 0");
    rc = chardev_read(NULL, out, 100, &off);
    CHECK(rc == 0, "read after zero-length write must return 0");

    return 0;
}}
""".lstrip()


class CharDeviceBoundsTests(unittest.TestCase):
    def test_avoids_signed_int_narrowing_and_checks_copy_faults(self) -> None:
        source = CHAR_DEVICE_C.read_text(encoding="utf-8")
        self.assertNotIn("(int)count", source)
        self.assertNotIn("(int)(message_size", source)
        self.assertIn("static size_t message_size", source)
        self.assertIn("-EINVAL", source)
        self.assertIn("-EFAULT", source)
        self.assertIn("copy_to_user(", source)
        self.assertIn("copy_from_user(", source)

    def test_write_resets_read_offset(self) -> None:
        source = CHAR_DEVICE_C.read_text(encoding="utf-8")
        self.assertIn("chardev_replace_message", source)
        self.assertIn("*offset = 0;", source)

    def test_write_reset_contract_in_source(self) -> None:
        source = CHAR_DEVICE_C.read_text(encoding="utf-8")
        helper_start = source.index("static void chardev_replace_message")
        helper_end = source.index("\n}\n", helper_start) + 3
        helper = source[helper_start:helper_end]
        for token in ("message_size = length;", "*offset = 0;", "message_buffer[length] = '\\0';"):
            with self.subTest(token=token):
                self.assertIn(token, helper)
        write_start = source.index(
            "static ssize_t chardev_write(struct file *file, const char __user *buf, size_t count, loff_t *offset)\n{"
        )
        write_end = source.index("\n}\n", write_start) + 3
        write = source[write_start:write_end]
        self.assertIn("chardev_replace_message(tmp, bytes_to_write, offset);", write)
        self.assertLess(write.index("chardev_replace_message"), write.index("mutex_unlock"))

    def test_harness_covers_offset_reset_sequences(self) -> None:
        for snippet in (
            "write must reset offset to 0",
            "short write must reset offset to 0",
            "write after partial read must reset offset to 0",
            "zero-length write must reset offset to 0",
        ):
            with self.subTest(snippet=snippet):
                self.assertIn(snippet, HARNESS_TEMPLATE)

    def test_skill_documents_write_offset_reset(self) -> None:
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("char_device 的 write 会替换消息并把读位置重置到开头", text)

    def test_write_validation_still_precedes_copy(self) -> None:
        source = CHAR_DEVICE_C.read_text(encoding="utf-8")
        write_start = source.index(
            "static ssize_t chardev_write(struct file *file, const char __user *buf, size_t count, loff_t *offset)\n{"
        )
        write_end = source.index("\n}\n", write_start) + 3
        write = source[write_start:write_end]
        for token in (
            "if (!offset || *offset < 0)",
            "copy_from_user(tmp, buf, bytes_to_write)",
            "mutex_lock_interruptible(&message_lock)",
        ):
            with self.subTest(token=token):
                self.assertIn(token, write)
        self.assertLess(write.index("if (!offset || *offset < 0)"), write.index("copy_from_user"))
        self.assertLess(write.index("copy_from_user"), write.index("mutex_lock_interruptible"))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_read_and_write_bounds_large_counts_and_copy_faults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inc_dir = tmp_path / "include"
            for rel, stub in STUB_HEADERS.items():
                header = inc_dir / rel
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text(stub, encoding="utf-8")

            harness = tmp_path / "harness.c"
            binary = tmp_path / "harness"
            harness.write_text(
                HARNESS_TEMPLATE.format(char_device_c=CHAR_DEVICE_C.as_posix()),
                encoding="utf-8",
            )
            compile_res = subprocess.run(
                [
                    "gcc",
                    "-Wall",
                    "-Wextra",
                    "-Wno-unused-parameter",
                    "-Werror",
                    "-pthread",
                    f"-I{inc_dir}",
                    str(harness),
                    "-o",
                    str(binary),
                ],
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
