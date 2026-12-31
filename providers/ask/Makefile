CARGO ?= cargo
CARGO_TARGET_DIR ?= $(CURDIR)/target
PREFIX ?= /usr/local
AWPRJ ?=
DESTDIR ?=
namespace := $(if $(AWPRJ),$(AWPRJ)/,)
libexec := $(DESTDIR)$(PREFIX)/libexec/$(namespace)aw/providers/ask
data := $(DESTDIR)$(PREFIX)/share/$(namespace)aw/providers/ask
doc := $(DESTDIR)$(PREFIX)/share/$(namespace)doc/aw-provider-ask
quote = '$(subst ','"'"',$(1))'

.PHONY: build install check-switch
build:
	$(CARGO) build --release --locked --target-dir $(call quote,$(CARGO_TARGET_DIR))

install:
	@set -eu; \
	namespace=$(call quote,$(AWPRJ)); \
	case "$$namespace" in *[!a-zA-Z0-9_.-]*|.|..) echo 'Invalid AWPRJ' >&2; exit 1;; esac; \
	for path in $(call quote,$(PREFIX)) $(call quote,$(if $(DESTDIR),$(DESTDIR),/)); do \
		case "$$path" in /*) ;; *) echo 'Expected an absolute path' >&2; exit 1;; esac; \
		case "/$$path/" in */../*|*/./*) echo 'Unexpected dot segment' >&2; exit 1;; esac; \
	done
	install -Dm0755 $(call quote,$(CARGO_TARGET_DIR)/release/aw-provider-ask) $(call quote,$(libexec)/aw-provider-ask)
	install -Dm0644 capabilities.json $(call quote,$(data)/capabilities.json)
	install -Dm0644 -t $(call quote,$(doc)) ../../LICENSE README.md README_zh.md

check-switch:
	$(CARGO) build --locked --target-dir $(call quote,$(CARGO_TARGET_DIR))
	$(CARGO) build --locked --manifest-path ../../src/aw/Cargo.toml --bin aw --target-dir $(call quote,$(CARGO_TARGET_DIR))
	PYTHONPATH=../../src/aw/sdk/python/src python3 examples/switch.py \
		$(call quote,$(CARGO_TARGET_DIR)/debug/aw) $(call quote,$(CARGO_TARGET_DIR)/debug/aw-provider-ask)
