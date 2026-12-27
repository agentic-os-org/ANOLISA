obj-m += proc_module.o

KERNEL_DIR := /lib/modules/$(shell uname -r)/build
MODULE_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
MAKEFILE_PATH := $(abspath $(lastword $(MAKEFILE_LIST)))
MODULE_NAME := proc_module
MODULE_KO := $(MODULE_DIR)/$(MODULE_NAME).ko
PROC_NAME := hello_proc

all: check-deps modules

check-deps:
	@if [ ! -d "$(KERNEL_DIR)" ]; then \
		echo "Error: Kernel build directory not found: $(KERNEL_DIR)"; \
		echo "Please run: sudo yum install kernel-devel-$(shell uname -r)"; \
		echo "On Debian/Ubuntu: sudo apt-get install linux-headers-$(shell uname -r)"; \
		exit 1; \
	fi
	@if [ ! -r "$(KERNEL_DIR)" ] || [ ! -x "$(KERNEL_DIR)" ]; then \
		echo "Error: Kernel build directory is not accessible: $(KERNEL_DIR)"; \
		exit 1; \
	fi
	@if [ ! -f "$(KERNEL_DIR)/Makefile" ] || [ ! -r "$(KERNEL_DIR)/Makefile" ]; then \
		echo "Error: Kernel build Makefile not found or not readable: $(KERNEL_DIR)/Makefile"; \
		exit 1; \
	fi
	@echo "✓ Kernel build directory: $(KERNEL_DIR)"

modules:
	$(MAKE) -C "$(KERNEL_DIR)" M="$(MODULE_DIR)" modules

clean:
	@if [ ! -d "$(KERNEL_DIR)" ]; then \
		echo "Kernel build directory not found: $(KERNEL_DIR); skipping clean"; \
	elif [ ! -r "$(KERNEL_DIR)" ] || [ ! -x "$(KERNEL_DIR)" ]; then \
		echo "Kernel build directory is not accessible: $(KERNEL_DIR); skipping clean"; \
	elif [ ! -f "$(KERNEL_DIR)/Makefile" ] || [ ! -r "$(KERNEL_DIR)/Makefile" ]; then \
		echo "Kernel build Makefile not found or not readable: $(KERNEL_DIR)/Makefile; skipping clean"; \
	else \
		$(MAKE) -C "$(KERNEL_DIR)" M="$(MODULE_DIR)" clean; \
	fi

rebuild: clean all

# Finish cleaning before either build prerequisite when rebuilding.
ifneq ($(filter clean rebuild,$(MAKECMDGOALS)),)
check-deps modules: | clean
endif

install:
	sudo insmod "$(MODULE_KO)"

unload:
	sudo rmmod $(MODULE_NAME) || true

reload: unload install

# Finish unloading before installing when reloading under -j.
ifneq ($(filter reload,$(MAKECMDGOALS)),)
install: unload
endif

status:
	@echo "=== Module Status ==="
	@lsmod_out=$$(lsmod) || { echo "Error: Failed to query loaded modules (lsmod exited $$?)" >&2; exit 1; }; \
	if matched=$$(printf '%s\n' "$$lsmod_out" | grep -- "^$(MODULE_NAME)[[:space:]]"); then \
		echo "Module is loaded"; \
		printf '%s\n' "$$matched"; \
	else \
		echo "Module is not loaded"; \
	fi
	@echo ""
	@echo "=== Proc Entry Status ==="
	@if [ -f /proc/$(PROC_NAME) ]; then \
		echo "Proc entry exists: /proc/$(PROC_NAME)"; \
		ls -l /proc/$(PROC_NAME); \
	else \
		echo "Proc entry not found: /proc/$(PROC_NAME)"; \
	fi
	@echo ""
	@echo "=== Recent dmesg logs ==="
	@dmesg | awk -v mod="$(MODULE_NAME)" 'BEGIN{m=tolower(mod)} {l=tolower($$0); if (l ~ ("(^|[^a-z0-9_-])" m "([^a-z0-9_-]|$$)")) print}' | tail -n 10 | grep . || echo "No recent logs found"

status-after-unload:
	@echo "=== Module Status ==="
	@lsmod_out=$$(lsmod) || { echo "Error: Failed to query loaded modules (lsmod exited $$?)" >&2; exit 1; }; \
	if matched=$$(printf '%s\n' "$$lsmod_out" | grep -- "^$(MODULE_NAME)[[:space:]]"); then \
		echo "Module is loaded"; \
		printf '%s\n' "$$matched"; \
		echo "Error: module $(MODULE_NAME) is still loaded after unload" >&2; \
		exit 1; \
	else \
		echo "Module is not loaded"; \
	fi
	@echo ""
	@echo "=== Proc Entry Status ==="
	@if [ -f /proc/$(PROC_NAME) ]; then \
		echo "Proc entry exists: /proc/$(PROC_NAME)"; \
		ls -l /proc/$(PROC_NAME); \
	else \
		echo "Proc entry not found: /proc/$(PROC_NAME)"; \
	fi
	@echo ""
	@echo "=== Recent dmesg logs ==="
	@dmesg | awk -v mod="$(MODULE_NAME)" 'BEGIN{m=tolower(mod)} {l=tolower($$0); if (l ~ ("(^|[^a-z0-9_-])" m "([^a-z0-9_-]|$$)")) print}' | tail -n 10 | grep . || echo "No recent logs found"

info:
	@echo "=== Module Information ==="
	modinfo "$(MODULE_KO)" 2>/dev/null || echo "Module not compiled yet"

log:
	@echo "=== Kernel Logs ==="
	@dmesg | awk -v mod="$(MODULE_NAME)" 'BEGIN{m=tolower(mod)} {l=tolower($$0); if (l ~ ("(^|[^a-z0-9_-])" m "([^a-z0-9_-]|$$)")) print}' | tail -n 20 | grep . || echo "No logs found"

test: all install status
	@echo ""
	@echo "=== Testing /proc Interface ==="
	@echo "Reading /proc/$(PROC_NAME) (1st read):"
	@cat /proc/$(PROC_NAME)
	@echo ""
	@echo "Reading /proc/$(PROC_NAME) (2nd read):"
	@cat /proc/$(PROC_NAME)
	@echo ""
	@$(MAKE) -f "$(MAKEFILE_PATH)" KERNEL_DIR="$(KERNEL_DIR)" status

# Order the test workflow under -j without changing standalone targets.
ifneq ($(filter test,$(MAKECMDGOALS)),)
install: all
status: install
endif

unload-test: status unload status-after-unload

# Order this workflow under -j without changing standalone targets.
ifneq ($(filter unload-test,$(MAKECMDGOALS)),)
unload: status
status-after-unload: unload
endif

.PHONY: all check-deps modules clean rebuild install unload reload status status-after-unload info log test unload-test
