#include <libdragon.h>
#include <usb.h>
#include <string.h>

#include "n64net.h"

/* Opcodes -- must match netproto.py exactly. */
#define OP_CONNECT   0x01
#define OP_SEND      0x02
#define OP_CLOSE     0x03
#define OP_PING      0x04
#define OP_CONNECTED 0x81
#define OP_DATA      0x82
#define OP_CLOSED    0x83
#define OP_ERROR     0x84
#define OP_PONG      0x85

#define HDR_SIZE 4
#define PKT_MAX  4096

typedef struct {
    int     used;
    int     connected;
    int     closed;
    int     head;                    /* read cursor  */
    int     tail;                    /* write cursor */
    uint8_t buf[N64NET_RXBUF];
} conn_t;

static conn_t  conns[N64NET_MAX_HANDLES];
static uint8_t rxpkt[PKT_MAX] __attribute__((aligned(16)));
static uint8_t txpkt[PKT_MAX] __attribute__((aligned(16)));
static int     pong_seen;
static char    last_error[96];

/* --- ring buffer ------------------------------------------------------- */

static int ring_used(const conn_t *c)
{
    return (c->tail - c->head + N64NET_RXBUF) % N64NET_RXBUF;
}

static void ring_reset(conn_t *c)
{
    c->head = c->tail = 0;
}

static void ring_write(conn_t *c, const uint8_t *src, int n)
{
    /* Drop anything that will not fit rather than corrupting the stream. The
     * caller is expected to drain faster than the host can fill. */
    int room = N64NET_RXBUF - 1 - ring_used(c);
    if (n > room)
        n = room;

    for (int i = 0; i < n; i++) {
        c->buf[c->tail] = src[i];
        c->tail = (c->tail + 1) % N64NET_RXBUF;
    }
}

static int ring_read(conn_t *c, uint8_t *dst, int max)
{
    int n = ring_used(c);
    if (n > max)
        n = max;

    for (int i = 0; i < n; i++) {
        dst[i] = c->buf[c->head];
        c->head = (c->head + 1) % N64NET_RXBUF;
    }
    return n;
}

/* --- handles ----------------------------------------------------------- */

static int handle_valid(int h)
{
    return h >= 0 && h < N64NET_MAX_HANDLES && conns[h].used;
}

static int handle_alloc(void)
{
    for (int i = 0; i < N64NET_MAX_HANDLES; i++) {
        if (!conns[i].used) {
            memset(&conns[i], 0, sizeof(conns[i]));
            conns[i].used = 1;
            return i;
        }
    }
    return -1;
}

static void handle_free(int h)
{
    if (h >= 0 && h < N64NET_MAX_HANDLES)
        conns[h].used = 0;
}

/* --- wire -------------------------------------------------------------- */

static void dispatch(const uint8_t *buf, int len)
{
    int off = 0;

    while (off + HDR_SIZE <= len) {
        uint8_t op = buf[off];
        uint8_t h  = buf[off + 1];
        int     n  = (buf[off + 2] << 8) | buf[off + 3];
        off += HDR_SIZE;

        if (off + n > len)
            return;                  /* truncated tail -- discard the remainder */

        const uint8_t *payload = buf + off;
        off += n;

        switch (op) {
        case OP_CONNECTED:
            if (h < N64NET_MAX_HANDLES)
                conns[h].connected = 1;
            break;

        case OP_DATA:
            if (h < N64NET_MAX_HANDLES)
                ring_write(&conns[h], payload, n);
            break;

        case OP_CLOSED:
            if (h < N64NET_MAX_HANDLES)
                conns[h].closed = 1;
            break;

        case OP_ERROR: {
            int copy = n < (int)sizeof(last_error) - 1 ? n : (int)sizeof(last_error) - 1;
            memcpy(last_error, payload, copy);
            last_error[copy] = '\0';
            if (h < N64NET_MAX_HANDLES)
                conns[h].closed = 1;
            break;
        }

        case OP_PONG:
            pong_seen = 1;
            break;

        default:
            break;                   /* unknown opcode -- framing still valid */
        }
    }
}

void n64net_poll(void)
{
    unsigned long header = usb_poll();
    if (!header)
        return;

    int size  = USBHEADER_GETSIZE(header);
    int chunk = size > PKT_MAX ? PKT_MAX : size;

    usb_read(rxpkt, chunk);
    if (size > chunk)
        usb_skip(size - chunk);

    dispatch(rxpkt, chunk);
}

static int send_msg(uint8_t op, uint8_t handle, const void *data, int len)
{
    if (len < 0 || len + HDR_SIZE > PKT_MAX)
        return N64NET_ERR_PROTO;

    /* usb_write refuses while unread data is pending, so clear it first. */
    n64net_poll();

    txpkt[0] = op;
    txpkt[1] = handle;
    txpkt[2] = (len >> 8) & 0xFF;
    txpkt[3] = len & 0xFF;
    if (len)
        memcpy(txpkt + HDR_SIZE, data, len);

    /* usb_write returns 1 ok, 0 fail, -1 timeout. The -1 case only means the
     * 100 ms SC64_WRITE_TIMEOUT expired while the cart was still streaming --
     * the data does arrive, verified up to 64 KiB. Only 0 is a real failure. */
    return usb_write(DATATYPE_RAWBINARY, txpkt, len + HDR_SIZE) == 0
        ? N64NET_ERR_USB : N64NET_OK;
}

/* --- api --------------------------------------------------------------- */

int n64net_init(void)
{
    memset(conns, 0, sizeof(conns));
    last_error[0] = '\0';
    pong_seen = 0;

    if (!usb_initialize())
        return N64NET_ERR_USB;
    return usb_getcart() == CART_NONE ? N64NET_ERR_USB : N64NET_OK;
}

const char *n64net_cart_name(void)
{
    switch (usb_getcart()) {
    case CART_SC64:      return "SummerCart64";
    case CART_EVERDRIVE: return "EverDrive";
    case CART_64DRIVE:   return "64drive";
    default:             return "none";
    }
}

const char *n64net_last_error(void)
{
    return last_error;
}

int n64net_ping(uint32_t timeout_ms, uint32_t *rtt_us)
{
    pong_seen = 0;

    uint64_t t0 = get_ticks_us();
    int rc = send_msg(OP_PING, 0, "n64", 3);
    if (rc != N64NET_OK)
        return rc;

    uint64_t start = get_ticks_ms();
    while (get_ticks_ms() - start < timeout_ms) {
        n64net_poll();
        if (pong_seen) {
            if (rtt_us)
                *rtt_us = (uint32_t)(get_ticks_us() - t0);
            return N64NET_OK;
        }
    }
    return N64NET_ERR_TIMEOUT;
}

int n64net_connect(const char *target, uint32_t timeout_ms)
{
    int h = handle_alloc();
    if (h < 0)
        return N64NET_ERR_HANDLE;

    ring_reset(&conns[h]);
    last_error[0] = '\0';

    int rc = send_msg(OP_CONNECT, (uint8_t)h, target, (int)strlen(target));
    if (rc != N64NET_OK) {
        handle_free(h);
        return rc;
    }

    uint64_t start = get_ticks_ms();
    while (get_ticks_ms() - start < timeout_ms) {
        n64net_poll();
        if (conns[h].connected)
            return h;
        if (conns[h].closed) {        /* bridge answered with ERROR */
            handle_free(h);
            return N64NET_ERR_REFUSED;
        }
    }

    handle_free(h);
    return N64NET_ERR_TIMEOUT;
}

int n64net_send(int handle, const void *data, int len)
{
    if (!handle_valid(handle))
        return N64NET_ERR_HANDLE;
    return send_msg(OP_SEND, (uint8_t)handle, data, len);
}

int n64net_recv(int handle, void *buf, int max)
{
    if (!handle_valid(handle))
        return N64NET_ERR_HANDLE;

    n64net_poll();
    return ring_read(&conns[handle], (uint8_t *)buf, max);
}

int n64net_recv_wait(int handle, void *buf, int max, uint32_t timeout_ms)
{
    if (!handle_valid(handle))
        return N64NET_ERR_HANDLE;

    uint64_t start = get_ticks_ms();
    while (get_ticks_ms() - start < timeout_ms) {
        n64net_poll();
        if (ring_used(&conns[handle]) > 0)
            return ring_read(&conns[handle], (uint8_t *)buf, max);
        if (conns[handle].closed)
            return 0;                 /* peer gone, nothing buffered */
    }
    return N64NET_ERR_TIMEOUT;
}

int n64net_is_closed(int handle)
{
    if (!handle_valid(handle))
        return 1;
    return conns[handle].closed && ring_used(&conns[handle]) == 0;
}

int n64net_close(int handle)
{
    if (!handle_valid(handle))
        return N64NET_ERR_HANDLE;

    int rc = send_msg(OP_CLOSE, (uint8_t)handle, NULL, 0);
    handle_free(handle);
    return rc;
}
