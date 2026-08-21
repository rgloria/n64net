/*
 * End-to-end test for n64net + bridge.py.
 *
 * Walks the whole path -- USB up, bridge reachable, TCP connect, round-trip a
 * payload, then a real HTTP request -- and reports each step on screen.
 *
 * Needs bridge.py running on the host. The echo step needs a TCP echo server;
 * echo_server.py provides one.
 */

#include <libdragon.h>
#include <stdarg.h>
#include <string.h>
#include <stdio.h>

#include "n64net.h"
#include "sc64aux.h"

#define ECHO_TARGET "127.0.0.1:9999"
#define HTTP_HOST   "example.com"
#define HTTP_TARGET HTTP_HOST ":80"

#define ECHO_MESSAGE "HELLO FROM N64"

typedef struct {
    const char *name;
    int         ok;          /* 1 pass, 0 fail, -1 not reached */
    char        detail[76];
} step_t;

static step_t steps[6];
static char   http_buf[4096];

static void set_step(int i, const char *name, int ok, const char *fmt, ...)
{
    va_list ap;
    steps[i].name = name;
    steps[i].ok = ok;
    va_start(ap, fmt);
    vsnprintf(steps[i].detail, sizeof(steps[i].detail), fmt, ap);
    va_end(ap);
}

static const char *err_name(int rc)
{
    switch (rc) {
    case N64NET_ERR_USB:     return "usb";
    case N64NET_ERR_TIMEOUT: return "timeout";
    case N64NET_ERR_REFUSED: return "refused";
    case N64NET_ERR_HANDLE:  return "no handle";
    case N64NET_ERR_PROTO:   return "protocol";
    default:                 return "error";
    }
}

/* Read until the peer closes or we stop making progress. Returns total bytes. */
static int read_until_close(int h, char *buf, int cap, uint32_t timeout_ms)
{
    int total = 0;
    uint64_t last = get_ticks_ms();

    while (get_ticks_ms() - last < timeout_ms) {
        char chunk[512];
        int n = n64net_recv(h, chunk, sizeof(chunk));
        if (n > 0) {
            for (int i = 0; i < n && total + i < cap - 1; i++)
                buf[total + i] = chunk[i];
            total += n;
            last = get_ticks_ms();
            continue;
        }
        if (n < 0)
            break;
        if (n64net_is_closed(h))
            break;
    }

    buf[total < cap ? total : cap - 1] = '\0';
    return total;
}

static void run_tests(void)
{
    for (int i = 0; i < 6; i++)
        set_step(i, "", -1, "not reached");

    /* 1 -- USB */
    int rc = n64net_init();
    if (rc != N64NET_OK) {
        set_step(0, "usb init", 0, "%s", err_name(rc));
        return;
    }
    set_step(0, "usb init", 1, "%s", n64net_cart_name());

    /* 2 -- bridge reachable */
    uint32_t rtt_us = 0;
    rc = n64net_ping(2000, &rtt_us);
    if (rc != N64NET_OK) {
        set_step(1, "bridge ping", 0, "%s - is bridge.py running?", err_name(rc));
        return;
    }
    set_step(1, "bridge ping", 1, "%lu us round trip", (unsigned long)rtt_us);

    /* 3 -- TCP connect */
    int h = n64net_connect(ECHO_TARGET, 5000);
    if (h < 0) {
        const char *why = n64net_last_error();
        set_step(2, "tcp connect", 0, "%s %s",
                 err_name(h), why[0] ? why : ECHO_TARGET);
    } else {
        set_step(2, "tcp connect", 1, "h%d -> %s", h, ECHO_TARGET);

        /* 4 -- round trip a payload */
        char reply[128];
        rc = n64net_send(h, ECHO_MESSAGE, strlen(ECHO_MESSAGE));
        if (rc != N64NET_OK) {
            set_step(3, "echo", 0, "send: %s", err_name(rc));
        } else {
            int n = n64net_recv_wait(h, reply, sizeof(reply) - 1, 5000);
            if (n < 0) {
                set_step(3, "echo", 0, "recv: %s", err_name(n));
            } else {
                reply[n] = '\0';
                int match = (n == (int)strlen(ECHO_MESSAGE))
                         && !memcmp(reply, ECHO_MESSAGE, n);
                set_step(3, "echo", match, "%d B \"%s\"", n, reply);
            }
        }

        /* 5 -- close */
        rc = n64net_close(h);
        set_step(4, "close", rc == N64NET_OK, "%s",
                 rc == N64NET_OK ? "clean" : err_name(rc));
    }

    /* 6 -- a real HTTP request over the open internet */
    h = n64net_connect(HTTP_TARGET, 8000);
    if (h < 0) {
        const char *why = n64net_last_error();
        set_step(5, "http get", 0, "%s %s",
                 err_name(h), why[0] ? why : HTTP_TARGET);
        return;
    }

    static const char req[] =
        "GET / HTTP/1.1\r\nHost: " HTTP_HOST "\r\n"
        "User-Agent: n64net/1.0\r\nConnection: close\r\n\r\n";

    rc = n64net_send(h, req, sizeof(req) - 1);
    if (rc != N64NET_OK) {
        set_step(5, "http get", 0, "send: %s", err_name(rc));
        n64net_close(h);
        return;
    }

    int total = read_until_close(h, http_buf, sizeof(http_buf), 6000);
    n64net_close(h);

    if (total <= 0) {
        set_step(5, "http get", 0, "no response");
        return;
    }

    /* First line is the status line. */
    char status[48];
    int i = 0;
    while (i < total && i < (int)sizeof(status) - 1
           && http_buf[i] != '\r' && http_buf[i] != '\n') {
        status[i] = http_buf[i];
        i++;
    }
    status[i] = '\0';

    int ok = (strstr(status, "200") != NULL);
    set_step(5, "http get", ok, "%s (%d B)", status, total);
}

static void on_halt(void)
{
    /* sc64deployer is about to overwrite the ROM. Stop touching the cart and
     * tell the user why the screen has changed. */
    console_clear();
    printf("HALTED BY sc64deployer\n\n");
    printf("ROM upload in progress...\n");
    printf("the console will restart itself.\n");
    console_render();
}

static void draw(void)
{
    console_clear();
    printf("N64 NETWORK CLIENT TEST\n");
    printf("=======================\n\n");

    for (int i = 0; i < 6; i++) {
        if (steps[i].ok < 0 && steps[i].name[0] == '\0')
            continue;
        const char *mark = steps[i].ok == 1 ? "OK  "
                         : steps[i].ok == 0 ? "FAIL" : "--  ";
        printf("%-12s %s %s\n", steps[i].name, mark, steps[i].detail);
    }

    printf("\nhost: bridge.py + echo_server.py\n");
    printf("press A to run again\n");
    console_render();
}

static void rerun(void)
{
    console_clear();
    printf("running...\n");
    console_render();
    run_tests();
    draw();
}

int main(void)
{
    console_init();
    console_set_render_mode(RENDER_MANUAL);
    joypad_init();
    sc64aux_init(on_halt);

    /* Joypad state is not valid until the first joybus scan lands. Polling
     * immediately after joypad_init() reports phantom held buttons, which used
     * to fire a burst of re-runs at boot. Let it settle first. */
    for (int i = 0; i < 8; i++) {
        joypad_poll();
        wait_ms(16);
    }

    run_tests();
    draw();

    /* Latch on release so a held button cannot retrigger, and poll roughly once
     * per frame -- joypad edge detection assumes that cadence, and a tight loop
     * makes it report phantom presses that re-run the suite forever. */
    int armed = 0;
    uint64_t next_retry = 0;

    while (1) {
        /* Answer sc64deployer. Does not return if it asked us to reboot. */
        sc64aux_poll();

        joypad_poll();
        int a_down = joypad_get_buttons_held(JOYPAD_PORT_1).a;

        if (!a_down) {
            armed = 1;
        } else if (armed) {
            armed = 0;
            rerun();
        }

        /* If the bridge was not up, keep retrying so the console picks it up on
         * its own once bridge.py comes back -- no button press needed after an
         * upload --reboot. Stops retrying as soon as the ping succeeds. */
        if (steps[1].ok == 0 && get_ticks_ms() >= next_retry) {
            next_retry = get_ticks_ms() + 3000;
            rerun();
        }

        wait_ms(16);
    }
}
