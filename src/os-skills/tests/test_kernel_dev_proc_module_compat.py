"""Compile-compatibility tests for proc_module.c across Linux proc_create APIs."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Tuple

PROC_MODULE_C = (
    Path(__file__).resolve().parents[1]
    / "devops/kernel-dev/examples/proc_module/proc_module.c"
)

KERNEL_PROC_OPS_INTRODUCED = (5, 6, 0)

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
        "#define ENOMEM 12\n"
        "static inline int printk(const char *fmt, ...) { (void)fmt; return 0; }\n"
    ),
    "linux/atomic.h": (
        "#pragma once\n"
        "typedef struct { int counter; } atomic_t;\n"
        "#define ATOMIC_INIT(i) { (i) }\n"
        "static inline int atomic_inc_return(atomic_t *v) { return ++v->counter; }\n"
    ),
    "linux/fs.h": (
        "#pragma once\n"
        "#include <stddef.h>\n"
        "#ifndef __user\n#define __user\n#endif\n"
        "typedef unsigned short umode_t;\n"
        "typedef long ssize_t;\n"
        "typedef long long loff_t;\n"
        "struct inode { int dummy; };\n"
        "struct file { int dummy; };\n"
        "struct module;\n"
        "struct file_operations {\n"
        "    struct module *owner;\n"
        "    loff_t (*llseek)(struct file *, loff_t, int);\n"
        "    ssize_t (*read)(struct file *, char __user *, size_t, loff_t *);\n"
        "    int (*open)(struct inode *, struct file *);\n"
        "    int (*release)(struct inode *, struct file *);\n"
        "};\n"
    ),
    "linux/seq_file.h": (
        "#pragma once\n"
        "#include <linux/fs.h>\n"
        "struct seq_file { int dummy; };\n"
        "static inline void seq_printf(struct seq_file *m, const char *fmt, ...) { (void)m; (void)fmt; }\n"
        "static inline int single_open(struct file *f, int (*show)(struct seq_file *, void *), void *d) {\n"
        "    (void)f; (void)show; (void)d; return 0;\n"
        "}\n"
        "static inline ssize_t seq_read(struct file *f, char __user *b, size_t c, loff_t *o) {\n"
        "    (void)f; (void)b; (void)c; (void)o; return 0;\n"
        "}\n"
        "static inline loff_t seq_lseek(struct file *f, loff_t o, int w) {\n"
        "    (void)f; (void)o; (void)w; return 0;\n"
        "}\n"
        "static inline int single_release(struct inode *i, struct file *f) {\n"
        "    (void)i; (void)f; return 0;\n"
        "}\n"
    ),
    "linux/uaccess.h": "#pragma once\n",
    "linux/uts.h": "#pragma once\n",
    "linux/utsname.h": (
        "#pragma once\n"
        "struct new_utsname {\n"
        "    const char *release;\n"
        "    const char *machine;\n"
        "};\n"
        "static inline struct new_utsname *utsname(void) {\n"
        "    static struct new_utsname u = { \"6.6.0-stub\", \"x86_64\" };\n"
        "    return &u;\n"
        "}\n"
    ),
}


def _stub_headers_for_kernel(version: Tuple[int, int, int]) -> Dict[str, str]:
    major, minor, patch = version
    if version >= KERNEL_PROC_OPS_INTRODUCED:
        proc_api = (
            "struct proc_ops {\n"
            "    unsigned int proc_flags;\n"
            "    int (*proc_open)(struct inode *, struct file *);\n"
            "    ssize_t (*proc_read)(struct file *, char __user *, size_t, loff_t *);\n"
            "    loff_t (*proc_lseek)(struct file *, loff_t, int);\n"
            "    int (*proc_release)(struct inode *, struct file *);\n"
            "};\n"
            "static inline struct proc_dir_entry *proc_create(\n"
            "    const char *name, umode_t mode, struct proc_dir_entry *parent, const struct proc_ops *proc_ops\n"
            ") {\n"
            "    static struct proc_dir_entry entry;\n"
            "    (void)name; (void)mode; (void)parent; (void)proc_ops;\n"
            "    return &entry;\n"
            "}\n"
        )
    else:
        proc_api = (
            "static inline struct proc_dir_entry *proc_create(\n"
            "    const char *name, umode_t mode, struct proc_dir_entry *parent, const struct file_operations *proc_fops\n"
            ") {\n"
            "    static struct proc_dir_entry entry;\n"
            "    (void)name; (void)mode; (void)parent; (void)proc_fops;\n"
            "    return &entry;\n"
            "}\n"
        )

    headers = dict(BASE_STUB_HEADERS)
    headers["linux/version.h"] = (
        "#pragma once\n"
        "#define KERNEL_VERSION(a, b, c) (((a) << 16) + ((b) << 8) + ((c) > 255 ? 255 : (c)))\n"
        f"#define LINUX_VERSION_CODE KERNEL_VERSION({major}, {minor}, {patch})\n"
    )
    headers["linux/proc_fs.h"] = (
        "#pragma once\n"
        "#include <linux/fs.h>\n"
        "struct proc_dir_entry { int dummy; };\n"
        + proc_api
        + "static inline void proc_remove(struct proc_dir_entry *entry) { (void)entry; }\n"
    )
    return headers


class ProcModuleKernelCompatTests(unittest.TestCase):
    def _assert_syntax_ok(self, label: str, version: Tuple[int, int, int]) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inc_dir = Path(tmp) / "include"
            for rel, content in _stub_headers_for_kernel(version).items():
                header = inc_dir / rel
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text(content, encoding="utf-8")

            res = subprocess.run(
                ["gcc", "-fsyntax-only", "-Wall", "-Werror", f"-I{inc_dir}", str(PROC_MODULE_C)],
                capture_output=True,
                text=True,
                env=dict(os.environ, LC_ALL="C"),
                check=False,
            )
            ver = ".".join(str(part) for part in version)
            self.assertEqual(
                res.returncode,
                0,
                f"proc_module.c failed for {label} (Linux {ver}):\n{res.stdout}{res.stderr}",
            )

    def test_uses_linux_version_guard_for_proc_create(self) -> None:
        source = PROC_MODULE_C.read_text(encoding="utf-8")
        for token in (
            "#include <linux/fs.h>",
            "#include <linux/version.h>",
            "LINUX_VERSION_CODE >= KERNEL_VERSION(5, 6, 0)",
            "static const struct proc_ops hello_proc_ops",
            ".proc_open = hello_proc_open,",
            ".proc_read = seq_read,",
            ".proc_lseek = seq_lseek,",
            ".proc_release = single_release,",
            "static const struct file_operations hello_proc_ops",
            ".owner = THIS_MODULE,",
            ".open = hello_proc_open,",
            ".read = seq_read,",
            ".llseek = seq_lseek,",
            ".release = single_release,",
        ):
            with self.subTest(token=token):
                self.assertTrue(token in source, f"expected {token!r} in proc_module.c")

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_4_18_rhel8_anolis8(self) -> None:
        self._assert_syntax_ok("RHEL 8 / Anolis 8", (4, 18, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_4_19_alinux2(self) -> None:
        self._assert_syntax_ok("ALinux 2", (4, 19, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_5_4_ubuntu_20_04(self) -> None:
        self._assert_syntax_ok("Ubuntu 20.04 LTS", (5, 4, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_5_6_boundary(self) -> None:
        self._assert_syntax_ok("Linux 5.6 boundary", (5, 6, 0))

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_compiles_for_linux_6_6_alinux4(self) -> None:
        self._assert_syntax_ok("ALinux 4", (6, 6, 102))


if __name__ == "__main__":
    unittest.main()
