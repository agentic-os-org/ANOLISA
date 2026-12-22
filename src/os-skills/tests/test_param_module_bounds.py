"""Regression tests for repeat_count bounds validation in param_module.c."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PARAM_MODULE_C = (
    Path(__file__).resolve().parents[1]
    / "devops/kernel-dev/examples/param_module/param_module.c"
)

STUBS = {
    "linux/errno.h": "#ifndef EINVAL\n#define EINVAL 22\n#endif\n#ifndef ERANGE\n#define ERANGE 34\n#endif\n",
    "linux/init.h": "#define __init\n#define __exit\n",
    "linux/module.h": (
        "#define MODULE_LICENSE(x)\n#define MODULE_AUTHOR(x)\n"
        "#define MODULE_DESCRIPTION(x)\n#define MODULE_VERSION(x)\n"
        "#define module_init(fn)\n#define module_exit(fn)\n"
    ),
    "linux/moduleparam.h": (
        "struct kernel_param { void *arg; };\n"
        "struct kernel_param_ops { int (*set)(const char *, const struct kernel_param *);"
        " int (*get)(char *, const struct kernel_param *); };\n"
        "static inline int param_get_int(char *b, const struct kernel_param *k) { (void)b; (void)k; return 0; }\n"
        "#define module_param(n, t, p)\n#define module_param_cb(n, o, a, p)\n#define MODULE_PARM_DESC(n, d)\n"
    ),
    "linux/kernel.h": (
        "#include <errno.h>\n#include <limits.h>\n#include <stdarg.h>\n"
        "#include <stdio.h>\n#include <stdlib.h>\n#include <string.h>\n"
        '#define KERN_INFO ""\n#define KERN_ERR ""\nstatic int g_lines;\n'
        "static int printk(const char *fmt, ...) {\n"
        "    va_list ap; char buf[256]; va_start(ap, fmt); vsnprintf(buf, sizeof(buf), fmt, ap); va_end(ap);\n"
        '    if (strstr(buf, "Alinux4 Kernel!")) g_lines++;\n    return 0;\n}\n'
        "static int kstrtoint(const char *s, unsigned int base, int *res) {\n"
        "    char *end = NULL; long v; if (!s || !*s) return -EINVAL;\n"
        "    errno = 0; v = strtol(s, &end, (int)base);\n"
        "    if (errno == ERANGE || v < INT_MIN || v > INT_MAX) return -ERANGE;\n"
        "    if (end == s || (*end && (*end != '\\n' || end[1]))) return -EINVAL;\n"
        "    *res = (int)v; return 0;\n}\n"
    ),
}

HARNESS = """\
#include <assert.h>
#include "{src}"
int main(void) {{
    struct kernel_param kp = {{ .arg = &repeat_count }};
    assert(repeat_count_ops.get == param_get_int);
    assert(repeat_count_ops.set("0", &kp) == 0 && repeat_count == 0);
    g_lines = 0; assert(param_module_init() == 0 && g_lines == 0);
    assert(repeat_count_ops.set("3\\n", &kp) == 0 && repeat_count == 3);
    g_lines = 0; assert(param_module_init() == 0 && g_lines == 3);
    assert(repeat_count_ops.set("100", &kp) == 0 && repeat_count == 100);
    g_lines = 0; assert(param_module_init() == 0 && g_lines == 100);
    assert(repeat_count_ops.set("-1", &kp) == -EINVAL && repeat_count == 100);
    assert(repeat_count_ops.set("101", &kp) == -EINVAL && repeat_count == 100);
    assert(repeat_count_ops.set("2147483647", &kp) == -EINVAL && repeat_count == 100);
    assert(repeat_count_ops.set("abc", &kp) == -EINVAL && repeat_count == 100);
    assert(repeat_count_ops.set(NULL, &kp) == -EINVAL && repeat_count == 100);
    assert(repeat_count_ops.set("99999999999999999999", &kp) == -ERANGE && repeat_count == 100);
    repeat_count = -5; g_lines = 0; assert(param_module_init() == -EINVAL && g_lines == 0);
    repeat_count = MAX_REPEAT_COUNT + 1; g_lines = 0; assert(param_module_init() == -EINVAL && g_lines == 0);
    repeat_count = 1; greeting = NULL; g_lines = 0; assert(param_module_init() == 0 && g_lines == 1);
    param_module_exit();
    return 0;
}}
"""


class ParamModuleBoundsTests(unittest.TestCase):
    def test_uses_bounded_param_callback(self) -> None:
        source = PARAM_MODULE_C.read_text(encoding="utf-8")
        self.assertIn("module_param_cb(repeat_count", source)
        self.assertNotIn("module_param(repeat_count", source)
        self.assertIn("MAX_REPEAT_COUNT", source)

    def test_rejects_out_of_range_and_accepts_bounds(self) -> None:
        compiler = shutil.which("cc") or shutil.which("gcc")
        if not compiler:
            self.skipTest("no C compiler available")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, body in STUBS.items():
                p = root / "inc" / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")
            harness = root / "harness.c"
            harness.write_text(HARNESS.format(src=PARAM_MODULE_C.as_posix()), encoding="utf-8")
            exe = root / "harness"
            res = subprocess.run(
                [compiler, "-Wall", "-Wextra", "-Werror", f"-I{root / 'inc'}", str(harness), "-o", str(exe)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()
