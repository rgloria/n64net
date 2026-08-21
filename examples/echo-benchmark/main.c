/*
 * SC64 USB echo -- round-trip latency / throughput probe.
 *
 * Pair this with host/benchmark.py to measure your own console's link:
 *
 *     ../../tools/build.sh
 *     sc64deployer upload --reboot echo.z64
 *     python3 ../../host/benchmark.py
 *
 * Echoes every USB packet straight back to the host unmodified so the host can
 * time the round trip. The echo path is kept to the shortest possible sequence
 * of calls, and the on-screen counters are only redrawn while the link is idle,
 * so rendering never lands between the read and the write.
 */

#include <libdragon.h>
#include <usb.h>

/* Largest packet we mirror back. Anything above this is drained and truncated. */
#define MAX_PAYLOAD (64 * 1024)

static uint8_t buf[MAX_PAYLOAD] __attribute__((aligned(16)));

static const char *cart_name(int cart)
{
    switch (cart) {
        case CART_SC64:      return "SummerCart64";
        case CART_EVERDRIVE: return "EverDrive";
        case CART_64DRIVE:   return "64drive";
        default:             return "none / unknown";
    }
}

static void redraw(int usb_ok, int cart, uint32_t packets, uint32_t bytes, uint32_t last)
{
    console_clear();
    printf("SC64 USB ECHO TEST\n");
    printf("------------------\n\n");
    printf("USB init  : %s\n", usb_ok ? "OK" : "FAILED");
    printf("Cart      : %s\n\n", cart_name(cart));
    printf("Packets   : %lu\n", (unsigned long)packets);
    printf("Bytes     : %lu\n", (unsigned long)bytes);
    printf("Last size : %lu\n\n", (unsigned long)last);
    printf("Waiting for host...\n");
    console_render();
}

int main(void)
{
    console_init();
    console_set_render_mode(RENDER_MANUAL);

    int usb_ok = usb_initialize();
    int cart   = usb_getcart();

    uint32_t packets = 0, bytes = 0, last = 0;
    uint64_t last_activity = 0;
    int dirty = 1;

    /* console_render() waits for vsync, so redrawing between two back-to-back
     * packets adds up to a frame (~16.7 ms) to the *next* round trip and
     * pollutes the measurement. Only redraw once the link has gone quiet. */
    while (1) {
        unsigned long header = usb_poll();

        if (header) {
            int type  = USBHEADER_GETTYPE(header);
            int size  = USBHEADER_GETSIZE(header);
            int chunk = size > MAX_PAYLOAD ? MAX_PAYLOAD : size;

            /* Drain the whole packet before writing -- usb_write() refuses to
             * send while there is still unread data pending. */
            usb_read(buf, chunk);
            if (size > chunk)
                usb_skip(size - chunk);

            usb_write(type, buf, chunk);

            packets++;
            bytes += chunk;
            last   = chunk;
            dirty  = 1;
            last_activity = get_ticks_ms();
        } else if (dirty && (get_ticks_ms() - last_activity) > 250) {
            redraw(usb_ok, cart, packets, bytes, last);
            dirty = 0;
        }
    }
}
