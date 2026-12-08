# TiSCHLab reference experiment: 6TiSCH data collection for Contiki-NG.
#
#   make TARGET=cc26x0-cc13x0 BOARD=launchpad/cc2650          # CC2650 LaunchPad
#   make TARGET=simplelink    BOARD=launchpad/cc26x2r1        # CC2652R1 LaunchPad
#
# Options: TB_ROOT=1 (build the RPL root image), TB_DEPLOYMENT=1 (use the
# tb-deployment.c node-ID mapping downloaded from the central server),
# MAKE_WITH_ORCHESTRA=1, TB_SEND_INTERVAL=<s>, TB_STATS_PERIOD=<s>.
CONTIKI_PROJECT = node
all: $(CONTIKI_PROJECT)

CONTIKI ?= ../../../contiki-ng

PLATFORMS_ONLY = cc26x0-cc13x0 simplelink cooja

MAKE_MAC = MAKE_MAC_TSCH
MAKE_WITH_ORCHESTRA ?= 0
TB_ROOT ?= 0
TB_DEPLOYMENT ?= 0
TB_SEND_INTERVAL ?= 30
TB_STATS_PERIOD ?= 60
TB_FW_VERSION ?= $(shell git -C $(CURDIR) describe --always --dirty 2>/dev/null || echo dev)

include $(CONTIKI)/Makefile.dir-variables
MODULES += $(CONTIKI_NG_SERVICES_DIR)/shell

ifeq ($(MAKE_WITH_ORCHESTRA),1)
  MODULES += $(CONTIKI_NG_SERVICES_DIR)/orchestra
endif

ifeq ($(TB_DEPLOYMENT),1)
  MODULES += $(CONTIKI_NG_SERVICES_DIR)/deployment
  PROJECT_SOURCEFILES += tb-deployment.c
  CFLAGS += -DTB_DEPLOYMENT=1
endif

# GCC 10.3 (toolchain of the official Contiki-NG Docker image) on
# cc26x0-cc13x0: TSCH code uses 64-bit division from libgcc, whose unwind
# tables pull in the ARM C++ unwinder and abort(). tb-compat.c provides empty
# personality routines so the unwinder is never linked (see README.md).
ifeq ($(TARGET),cc26x0-cc13x0)
  PROJECT_SOURCEFILES += tb-compat.c
endif

CFLAGS += -DTB_ROOT=$(TB_ROOT) -DTB_FW_VERSION=\"$(TB_FW_VERSION)\"
CFLAGS += -DTB_SEND_INTERVAL=$(TB_SEND_INTERVAL) -DTB_STATS_PERIOD=$(TB_STATS_PERIOD)

include $(CONTIKI)/Makefile.include
