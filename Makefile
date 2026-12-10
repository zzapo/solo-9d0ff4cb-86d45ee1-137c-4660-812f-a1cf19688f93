# tn-main / tn-packer sample binaries
# Prefer a real compiler; some environments shadow `cc` with a wrapper.
# make predefines CC=cc, so override it unless the caller set one explicitly.
ifeq ($(origin CC),default)
  ifneq ($(wildcard /usr/bin/gcc),)
    CC := /usr/bin/gcc
  else
    CC := gcc
  endif
endif
CFLAGS ?= -O2 -Wall -Wextra -std=c11
BIN_DIR ?= bin

BINS := $(BIN_DIR)/tn_main $(BIN_DIR)/tn_packer

.PHONY: all clean test pycompile docker-build

all: $(BINS)

$(BIN_DIR):
	mkdir -p $(BIN_DIR)

$(BIN_DIR)/tn_main: src/tn_main.c | $(BIN_DIR)
	$(CC) $(CFLAGS) -o $@ $<

$(BIN_DIR)/tn_packer: src/tn_packer.c | $(BIN_DIR)
	$(CC) $(CFLAGS) -o $@ $<

clean:
	rm -rf $(BIN_DIR)

pycompile:
	python3 -m py_compile diag/server.py diag/tnctl.py tests/test_diag.py

test: all pycompile
	python3 -m unittest discover -s tests -v

docker-build:
	docker compose build
