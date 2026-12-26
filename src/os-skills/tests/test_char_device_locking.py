"""Regression tests for concurrent read/write locking in char_device.c."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
_SPEC = importlib.util.spec_from_file_location("_bounds", Path(__file__).with_name("test_char_device_bounds.py"))
_BOUNDS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_BOUNDS)

HARNESS_TEMPLATE = r"""
#define _GNU_SOURCE
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include "{char_device_c}"
static const struct {{ char ch; size_t len; }} PAT[] = {{{{'A', 200}}, {{'B', 4}}, {{'C', 140}}, {{'D', 12}}}};
static volatile int stop_workers = 0;
static void *writer_fn(void *arg) {{
    int id = *(int *)arg;
    char buf[BUFFER_SIZE];
    loff_t off = 0;
    for (int i = 0; i < 15000; i++) {{
        size_t idx = (size_t)((i + id) % 4);
        memset(buf, PAT[idx].ch, PAT[idx].len);
        if (chardev_write(NULL, buf, PAT[idx].len, &off) != (ssize_t)PAT[idx].len) exit(2);
    }}
    return NULL;
}}
static void *reader_fn(void *arg) {{
    loff_t start_off = *(loff_t *)arg;
    char out[BUFFER_SIZE];
    while (!__atomic_load_n(&stop_workers, __ATOMIC_ACQUIRE)) {{
        loff_t off = start_off;
        ssize_t rc = chardev_read(NULL, out, BUFFER_SIZE, &off);
        if (rc < 0 || rc >= BUFFER_SIZE) exit(3);
        if (rc == 0) continue;
        if (off != start_off + rc) exit(4);
        size_t exp = 0;
        for (size_t p = 0; p < 4; p++) if (out[0] == PAT[p].ch) exp = PAT[p].len;
        if (exp == 0 || (size_t)(start_off + rc) != exp) exit(5);
        for (ssize_t k = 1; k < rc; k++) if (out[k] != out[0]) exit(6);
    }}
    return NULL;
}}
int main(void) {{
    char init_buf[BUFFER_SIZE], out[BUFFER_SIZE];
    loff_t off = 0, roffs[4] = {{0, 0, 64, 64}};
    int wids[2] = {{0, 2}};
    pthread_t writers[2], readers[4];
    memset(init_buf, 'A', 200);
    if (chardev_write(NULL, init_buf, 200, &off) != 200) return 1;
    stub_mutex_interrupt = 1;
    off = 4;
    if (chardev_read(NULL, out, 16, &off) != -ERESTARTSYS || off != 4) return 7;
    if (chardev_write(NULL, "Z", 1, &off) != -ERESTARTSYS || message_size != 200) return 8;
    stub_mutex_interrupt = 0;
    for (int i = 0; i < 4; i++) pthread_create(&readers[i], NULL, reader_fn, &roffs[i]);
    for (int i = 0; i < 2; i++) pthread_create(&writers[i], NULL, writer_fn, &wids[i]);
    for (int i = 0; i < 2; i++) pthread_join(writers[i], NULL);
    __atomic_store_n(&stop_workers, 1, __ATOMIC_RELEASE);
    for (int i = 0; i < 4; i++) pthread_join(readers[i], NULL);
    return 0;
}}
""".lstrip()


class CharDeviceLockingTests(unittest.TestCase):
    def test_protects_shared_buffer_with_mutex(self) -> None:
        src = _BOUNDS.CHAR_DEVICE_C.read_text(encoding="utf-8")
        for tok in ("#include <linux/mutex.h>", "DEFINE_MUTEX(message_lock)",
                    "mutex_lock_interruptible(&message_lock)", "mutex_unlock(&message_lock)", "-ERESTARTSYS"):
            self.assertIn(tok, src)

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required")
    def test_concurrent_reads_and_writes_stay_consistent_and_interruptible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inc = Path(tmp) / "include"
            for rel, stub in _BOUNDS.STUB_HEADERS.items():
                h = inc / rel
                h.parent.mkdir(parents=True, exist_ok=True)
                h.write_text(stub, encoding="utf-8")
            harness, binary = Path(tmp) / "harness.c", Path(tmp) / "harness"
            harness.write_text(HARNESS_TEMPLATE.format(char_device_c=_BOUNDS.CHAR_DEVICE_C.as_posix()), encoding="utf-8")
            cmd = ["gcc", "-Wall", "-Wextra", "-Wno-unused-parameter", "-Werror", "-pthread", f"-I{inc}", str(harness), "-o", str(binary)]
            comp = subprocess.run(cmd, capture_output=True, text=True, check=False)
            self.assertEqual(comp.returncode, 0, comp.stdout + comp.stderr)
            run = subprocess.run([str(binary)], capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
