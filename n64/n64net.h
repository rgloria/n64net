/*
 * n64net -- TCP sockets for the N64, tunnelled over the SC64 USB channel.
 *
 * The console has no network hardware. bridge.py runs on the host, owns the
 * real sockets, and relays bytes over the cart's USB link. This is the N64 half
 * of that conversation.
 *
 * Budget, measured on an M64: ~2.3 ms fixed overhead per exchange and ~19.1
 * bytes/ms shared between both directions. Send few, small, batched messages.
 * Hostnames are resolved on the host, so connect targets may be names.
 */

#ifndef N64NET_H
#define N64NET_H

#include <stdint.h>

#define N64NET_MAX_HANDLES 4
#define N64NET_RXBUF       8192

#define N64NET_OK           0
#define N64NET_ERR_USB     -1
#define N64NET_ERR_TIMEOUT -2
#define N64NET_ERR_REFUSED -3
#define N64NET_ERR_HANDLE  -4
#define N64NET_ERR_PROTO   -5

/* Bring up USB. Returns N64NET_OK, or N64NET_ERR_USB if no cart answered. */
int n64net_init(void);

/* Name of the detected flashcart, for display. */
const char *n64net_cart_name(void);

/* Pump the link: read any waiting packet and route its messages. Call this
 * regularly -- the host's writes are discarded if unacknowledged for 1 second. */
void n64net_poll(void);

/* Round-trip a PING through the bridge. Confirms the bridge is actually there
 * and measures link latency. rtt_us may be NULL. */
int n64net_ping(uint32_t timeout_ms, uint32_t *rtt_us);

/* Open a TCP connection. `target` is "host:port"; the host resolves names.
 * Returns a handle >= 0, or a negative N64NET_ERR_*. */
int n64net_connect(const char *target, uint32_t timeout_ms);

int n64net_send(int handle, const void *data, int len);

/* Drain buffered bytes. Returns count copied (0 if none waiting). */
int n64net_recv(int handle, void *buf, int max);

/* As above but pumps the link until some bytes arrive or the timeout expires. */
int n64net_recv_wait(int handle, void *buf, int max, uint32_t timeout_ms);

int n64net_close(int handle);

/* True once the peer hung up or the bridge reported an error. Buffered bytes
 * may still be waiting -- keep draining until n64net_recv returns 0. */
int n64net_is_closed(int handle);

/* Most recent ERROR text from the bridge, or "" if none. */
const char *n64net_last_error(void);

#endif
