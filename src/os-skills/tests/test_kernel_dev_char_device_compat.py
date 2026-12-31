"""Compile-compatibility tests for char_device.c across Linux class_create APIs."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Tuple

CHAR_DEVICE_C = (
    Path(__file__).resolve().parents[1]
    / "devops/kernel-dev/examples/char_device/char_device.c"
)

KERNEL_CLASS_CREATE_1ARG = (6, 4, 0)

BASE_STUB_HEADERS: Dict[str, str] = {
    "linux/init.h": "#pragma once\n#define __init\n#define __exit\n",
    "linux/module.h": (
        "#pragma once\n"
        "struct module { int dummy; };\n"
        "#define THIS_MODULE ((struct module *)0)\n"
        "#define MODULE_LICENSE(x)\n"
        "#define MODULE_AUTHOR(x)\n"
        "#define MODULE_DESCRIPTION(x)\n"
        "#define MODULE_VERSION(x)\n"
        "#define module_init(fn) static int (*const _stub_init_##fn)(void) __attribute__((unused)) = (fn)\n"
        "#define module_exit(fn) static void (*const _stub_exit_##fn)(void) __attribute__((unused)) = (fn)\n"
    ),
    "linux/kernel.h": (
        "#pragma once\n"
        "#include <stddef.h>\n"
        "#define KERN_INFO \"\"\n"
        "#define KERN_ERR \"\"\n"
        "#define MAJOR(dev) ((int)((dev) >> 20))\n"
        "#define MINOR(dev) ((int)((dev) & ((1U << 20) - 1)))\n"
        "#define IS_ERR(ptr) ((unsigned long)(ptr) >= (unsigned long)-4095)\n"
        "#define PTR_ERR(ptr) ((long)(ptr))\n"
        "static inline int printk(const char *fmt, ...) { (void)fmt; return 0; }\n"
    ),
    "linux/errno.h": "#pragma once\n#define EFAULT 14\n#define EINVAL 22\n#define ERESTARTSYS 512\n",
    "linux/mutex.h": (
        "#pragma once\n"
        "struct mutex { int dummy; };\n"
        "#define DEFINE_MUTEX(name) struct mutex name = { 0 }\n"
        "static inline int mutex_lock_interruptible(struct mutex *m) { (void)m; return 0; }\n"
        "static inline void mutex_unlock(struct mutex *m) { (void)m; }\n"
    ),
    "linux/string.h": "#pragma once\n#include <stddef.h>\nvoid *memcpy(void *dst, const void *src, size_t n);\n",
    "linux/fs.h": (
        "#pragma once\n"
        "#include <stddef.h>\n"
        "#ifndef __user\n#define __user\n#endif\n"
        "typedef unsigned int dev_t;\n"
        "typedef long ssize_t;\n"
        "typedef long long loff_t;\n"
        "struct inode { int dummy; };\n"
        "struct file { int dummy; };\n"
        "struct module;\n"
        "struct file_operations {\n"
        "    struct module *owner;\n"
        "    int (*open)(struct inode *, struct file *);\n"
        "    int (*release)(struct inode *, struct file *);\n"
        "    ssize_t (*read)(struct file *, char __user *, size_t, loff_t *);\n"
        "    ssize_t (*write)(struct file *, const char __user *, size_t, loff_t *);\n"
        "};\n"
        "static inline int alloc_chrdev_region(dev_t *d, unsigned b, unsigned c, const char *n) { (void)b; (void)c; (void)n; *d = 0; return 0; }\n"
        "static inline void unregister_chrdev_region(dev_t from, unsigned c) { (void)from; (void)c; }\n"
    ),
    "linux/cdev.h": (
        "#pragma once\n"
        "#include <linux/fs.h>\n"
        "struct cdev { struct module *owner; const struct file_operations *ops; };\n"
        "static inline void cdev_init(struct cdev *c, const struct file_operations *f) { c->ops = f; }\n"
        "static inline int cdev_add(struct cdev *p, dev_t d, unsigned c) { (void)p; (void)d; (void)c; return 0; }\n"
        "static inline void cdev_del(struct cdev *p) { (void)p; }\n"
    ),
    "linux/uaccess.h": (
        "#pragma once\n"
        "static inline unsigned long copy_to_user(void *t, const void *f, unsigned long n) { (void)t; (void)f; (void)n; return 0; }\n"
        "static inline unsigned long copy_from_user(void *t, const void *f, unsigned long n) { (void)t; (void)f; (void)n; return 0; }\n"
    ),
}


def _stub_headers_for_kernel(version: Tuple[int, int, int]) -> Dict[str, str]:
    major, minor, patch = version
    if version >= KERNEL_CLASS_CREATE_1ARG:
        class_create = "static inline struct class *class_create(const char *name) { static struct class c; (void)name; return &c; }\n"
    else:
        class_create = "static inline struct class *class_create(struct module *owner, const char *name) { static struct class c; (void)owner; (void)name; return &c; }\n"

    headers = dict(BASE_STUB_HEADERS)
    headers["linux/version.h"] = (
        "#pragma once\n"
        "#define KERNEL_VERSION(a, b, c) (((a) << 16) + ((b) << 8) + ((c) > 255 ? 255 : (c)))\n"
        f"#define LINUX_VERSION_CODE KERNEL_VERSION({major}, {minor}, {patch})\n"
    )
    headers["linux/device.h"] = (
        "#pragma once\n"
        "#include <linux/fs.h>\n"
        "struct class { int dummy; };\n"
        "struct device { int dummy; };\n"
        + class_create
        + "static inline void class_destroy(struct class *cls) { (void)cls; }\n"
        "static inline struct device *device_create(struct class *c, struct device *p, dev_t d, void *v, const char *fmt, ...) {\n"
        "    static struct device dev; (void)c; (void)p; (void)d; (void)v; (void)fmt; return &dev;\n"
        "}\n"
        "static inline void device_destroy(struct class *cls, dev_t d) { (void)cls; (void)d; }\n"
    )
    return headers


class CharDeviceKernelCompatTests(unittest.TestCase):
    def _assert_syntax_ok(self, label: str, version: Tuple[int, int, int]) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inc_dir = Path(tmp) / "include"
            for rel, content in _stub_headers_for_kernel(version).items():
                header = inc_dir / rel
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text(content, encoding="utf-8")

            res = subprocess.run(
                ["gcc", "-fsyntax-only", "-Wall", "-Werror", f"-I{inc_dir}", str(CHAR_DEVICE_C)],
                capture_output=True,
                text=True,
                env=dict(os.environ, LC_ALL="C"),
                check=False,
            )
            ver = ".".join(str(part) for part in version)
            self.assertEqual(res.returncode, 0, f"char_device.c failed for {label} (Linux {ver}):\n{res.stdout}{res.stderr}")

    def test_uses_linux_version_guard_for_class_create(self) -> None:
        source = CHAR_DEVICE_C.read_text(encoding="utf-8")
        for token in (
            "#include <linux/version.h>",
            "LINUX_VERSION_CODE >= KERNEL_VERSION(6, 4, 0)",
            "class_create(CLASS_NAME)",
            "class_create(THIS_MODULE, CLASS_NAME)",
        ):
            with self.subTest(token=token):
                self.assertTrue(token in source, f"expected {token!r} in char_device.c")

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_5_15_ubuntu_22_04(self) -> None:
        self._assert_syntax_ok("Ubuntu 22.04 LTS", (5, 15, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_6_1_debian_12(self) -> None:
        self._assert_syntax_ok("Debian 12", (6, 1, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_6_4_boundary(self) -> None:
        self._assert_syntax_ok("Linux 6.4 boundary", (6, 4, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_6_6_alinux4(self) -> None:
        self._assert_syntax_ok("ALinux 4", (6, 6, 102))


if __name__ == "__main__":
    unittest.main()
