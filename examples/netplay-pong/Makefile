all: netplay-pong.z64
.PHONY: all

BUILD_DIR = build
include $(N64_INST)/include/n64.mk

# Where the console should look for relay.py. Override for a relay that is not
# on the same machine as this console's bridge, e.g.
#     make RELAY=192.168.1.50:7777
# Whatever you set here must also be passed to bridge.py --allow.
RELAY ?= 127.0.0.1:7777

VPATH = ../../n64
CFLAGS += -I../../n64 -DRELAY_TARGET='"$(RELAY)"'

OBJS = $(BUILD_DIR)/main.o $(BUILD_DIR)/n64net.o $(BUILD_DIR)/sc64aux.o

netplay-pong.z64: N64_ROM_TITLE = "n64net pong"
$(BUILD_DIR)/netplay-pong.elf: $(OBJS)

clean:
	rm -rf $(BUILD_DIR) *.z64
.PHONY: clean

-include $(wildcard $(BUILD_DIR)/*.d)
