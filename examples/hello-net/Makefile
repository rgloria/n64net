all: hello-net.z64
.PHONY: all

BUILD_DIR = build
include $(N64_INST)/include/n64.mk

# The n64net library lives outside this directory.
VPATH = ../../n64
CFLAGS += -I../../n64

OBJS = $(BUILD_DIR)/main.o $(BUILD_DIR)/n64net.o $(BUILD_DIR)/sc64aux.o

hello-net.z64: N64_ROM_TITLE = "n64net hello"
$(BUILD_DIR)/hello-net.elf: $(OBJS)

clean:
	rm -rf $(BUILD_DIR) *.z64
.PHONY: clean

-include $(wildcard $(BUILD_DIR)/*.d)
