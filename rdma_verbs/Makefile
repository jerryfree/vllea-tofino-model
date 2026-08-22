CC ?= cc
PKG_CONFIG ?= pkg-config

CPPFLAGS += $(shell $(PKG_CONFIG) --cflags libibverbs 2>/dev/null)
CFLAGS ?= -O2 -g
CFLAGS += -std=c11 -Wall -Wextra -Wpedantic
LDLIBS += $(shell $(PKG_CONFIG) --libs libibverbs 2>/dev/null)

ifeq ($(strip $(LDLIBS)),)
LDLIBS = -libverbs
endif

.PHONY: all clean check

all: rdma_verbs_selftest

rdma_verbs_selftest: rdma_verbs_selftest.c
	$(CC) $(CPPFLAGS) $(CFLAGS) $< $(LDFLAGS) $(LDLIBS) -o $@

check: rdma_verbs_selftest
	./rdma_verbs_selftest --help

clean:
	$(RM) rdma_verbs_selftest
