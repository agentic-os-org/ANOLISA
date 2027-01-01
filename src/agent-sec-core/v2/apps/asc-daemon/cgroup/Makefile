# Keep the installed helper name stable for both cgroup hierarchies.
CLANG ?= clang
BPF_HEADERS ?= ../../../../../agentsight/src/bpf
PREFIX ?= /usr/libexec/agent-sec
BUILD ?= build
.PHONY: all install
all: $(BUILD)/kubernetes-memory-cgroup $(BUILD)/kubernetes-memory-cgroup.bpf.o

$(BUILD):
	mkdir -p $@

$(BUILD)/kubernetes-memory-cgroup: snapshot.c snapshot.h | $(BUILD)
	$(CC) $(CPPFLAGS) $(CFLAGS) -O2 -Wall -Wextra -Werror $< -o $@ $(LDFLAGS) $(shell pkg-config --libs libbpf)

$(BUILD)/kubernetes-memory-cgroup.bpf.o: snapshot.bpf.c snapshot.h $(BPF_HEADERS)/vmlinux_x86.h | $(BUILD)
	$(CLANG) -target bpf -D__TARGET_ARCH_x86 -O2 -g -I$(BPF_HEADERS) -c $< -o $@

install: all
	install -Dm755 $(BUILD)/kubernetes-memory-cgroup $(DESTDIR)$(PREFIX)/kubernetes-memory-cgroup
	install -Dm644 $(BUILD)/kubernetes-memory-cgroup.bpf.o $(DESTDIR)$(PREFIX)/kubernetes-memory-cgroup.bpf.o
