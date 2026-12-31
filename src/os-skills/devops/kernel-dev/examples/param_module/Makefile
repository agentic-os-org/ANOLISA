obj-m += param_module.o

KERNEL_DIR := /lib/modules/$(shell uname -r)/build
MODULE_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
MODULE_NAME := param_module
MODULE_KO := $(MODULE_DIR)/$(MODULE_NAME).ko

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

# Order check-deps before modules under -j without changing standalone modules.
ifneq ($(filter all rebuild test,$(MAKECMDGOALS))$(if $(MAKECMDGOALS),,all),)
modules: check-deps
endif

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
	@echo "=== Recent dmesg logs ==="
	@bash "$(MODULE_DIR)/../dmesg_filter.sh" "$(MODULE_NAME)" 10 "No recent logs found"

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
	@echo "=== Recent dmesg logs ==="
	@bash "$(MODULE_DIR)/../dmesg_filter.sh" "$(MODULE_NAME)" 10 "No recent logs found"

info:
	@echo "=== Module Information ==="
	modinfo "$(MODULE_KO)" 2>/dev/null || echo "Module not compiled yet"
	@echo ""
	@echo "=== Module Parameters ==="
	@modinfo -p "$(MODULE_KO)" 2>/dev/null || echo "No parameters"

log:
	@echo "=== Kernel Logs ==="
	@bash "$(MODULE_DIR)/../dmesg_filter.sh" "$(MODULE_NAME)" 20 "No logs found"

test: all install status unload status-after-unload

# Order this workflow under -j without changing standalone targets.
ifneq ($(filter test,$(MAKECMDGOALS)),)
install: all
status: install
unload: status
status-after-unload: unload
endif

# Load with custom parameters
load-custom:
	sudo insmod "$(MODULE_KO)" greeting="Welcome" repeat_count=3

.PHONY: all check-deps modules clean rebuild install unload reload status status-after-unload info log test load-custom
