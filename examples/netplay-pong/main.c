/*
 * netplay-pong -- two N64s playing each other over n64net.
 *
 * Uses delay-based lockstep, which is the model this link can actually afford.
 * Only inputs cross the wire, never game state: both consoles run the same
 * deterministic simulation over the same inputs and arrive at the same world.
 * That is 6 bytes per frame instead of a snapshot, which matters when the whole
 * budget is ~137 bytes round-tripped per frame at 60 Hz.
 *
 * Local input is applied INPUT_DELAY frames in the future, giving the peer's
 * input that long to arrive. The first INPUT_DELAY frames use neutral input on
 * both sides, so the match self-starts with no handshake.
 *
 * Determinism is the whole game here: the simulation is integer-only, with no
 * floats and no uninitialised state. A single divergence and the two consoles
 * are playing different matches. The checksum exchange below exists to catch
 * exactly that, and prints DESYNC rather than letting it go unnoticed.
 *
 *   host: relay.py, plus bridge.py on each console's host
 *   one console only? host/virtual_player.py stands in for the second
 */

#include <libdragon.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "n64net.h"
#include "sc64aux.h"

#ifndef RELAY_TARGET
#define RELAY_TARGET "127.0.0.1:7777"
#endif
#define ROOM_ID 0

/* --- protocol (must match relay.py) ----------------------------------- */

#define C_HELLO 0x01
#define C_INPUT 0x02
#define C_CHECK 0x03

#define S_WELCOME   0x81
#define S_START     0x82
#define S_INPUT     0x83
#define S_CHECK     0x84
#define S_PEER_GONE 0x85

static int server_msg_size(uint8_t type)
{
    switch (type) {
    case S_WELCOME:   return 6;   /* type + u8 player + u32 seed */
    case S_START:     return 1;
    case S_INPUT:     return 7;   /* type + u32 frame + u16 buttons */
    case S_CHECK:     return 9;   /* type + u32 frame + u32 sum */
    case S_PEER_GONE: return 1;
    default:          return -1;
    }
}

/* --- world ------------------------------------------------------------- */

#define FIELD_W 320
#define FIELD_H 240
#define FP      8                       /* 24.8 fixed point */
#define FX(v)   ((int32_t)(v) << FP)
#define TO_PX(v) ((int)((v) >> FP))

#define PADDLE_W    6
#define PADDLE_H    44
#define PADDLE_X0   14
#define PADDLE_X1   (FIELD_W - 14 - PADDLE_W)
#define PADDLE_STEP FX(4)
#define BALL_SIZE   6

#define BTN_UP   0x0001
#define BTN_DOWN 0x0002

typedef struct {
    int32_t  ball_x, ball_y;
    int32_t  ball_vx, ball_vy;
    int32_t  paddle_y[2];
    uint8_t  score[2];
    uint32_t rng;
} world_t;

static world_t world;

/* Deterministic LCG. Advanced only inside the simulation, so both consoles
 * consume identical values in identical order. */
static uint32_t next_random(void)
{
    world.rng = world.rng * 1664525u + 1013904223u;
    return world.rng >> 16;
}

static void serve_ball(int toward)
{
    world.ball_x = FX(FIELD_W / 2 - BALL_SIZE / 2);
    world.ball_y = FX(FIELD_H / 2 - BALL_SIZE / 2);
    world.ball_vx = toward ? FX(3) : -FX(3);
    /* A small deterministic vertical nudge so rallies do not repeat forever. */
    world.ball_vy = ((int32_t)(next_random() % 5) - 2) * FX(1) - FX(1) / 2;
}

static void world_init(uint32_t seed)
{
    memset(&world, 0, sizeof(world));
    world.rng = seed;
    world.paddle_y[0] = FX(FIELD_H / 2 - PADDLE_H / 2);
    world.paddle_y[1] = FX(FIELD_H / 2 - PADDLE_H / 2);
    serve_ball(next_random() & 1);
}

static void move_paddle(int index, uint16_t buttons)
{
    if (buttons & BTN_UP)
        world.paddle_y[index] -= PADDLE_STEP;
    if (buttons & BTN_DOWN)
        world.paddle_y[index] += PADDLE_STEP;

    if (world.paddle_y[index] < 0)
        world.paddle_y[index] = 0;
    if (world.paddle_y[index] > FX(FIELD_H - PADDLE_H))
        world.paddle_y[index] = FX(FIELD_H - PADDLE_H);
}

static int hits_paddle(int index, int32_t paddle_x)
{
    int32_t px = FX(paddle_x), pw = FX(PADDLE_W);
    int32_t py = world.paddle_y[index], ph = FX(PADDLE_H);
    int32_t bx = world.ball_x, bs = FX(BALL_SIZE);

    return bx < px + pw && bx + bs > px
        && world.ball_y < py + ph && world.ball_y + bs > py;
}

/* One simulation step. Pure integer, no globals beyond `world`. */
static void world_step(uint16_t in0, uint16_t in1)
{
    move_paddle(0, in0);
    move_paddle(1, in1);

    world.ball_x += world.ball_vx;
    world.ball_y += world.ball_vy;

    if (world.ball_y < 0) {
        world.ball_y = 0;
        world.ball_vy = -world.ball_vy;
    }
    if (world.ball_y > FX(FIELD_H - BALL_SIZE)) {
        world.ball_y = FX(FIELD_H - BALL_SIZE);
        world.ball_vy = -world.ball_vy;
    }

    if (world.ball_vx < 0 && hits_paddle(0, PADDLE_X0)) {
        world.ball_x = FX(PADDLE_X0 + PADDLE_W);
        world.ball_vx = -world.ball_vx;
        world.ball_vy += (world.paddle_y[0] - world.ball_y) / 24;
    }
    if (world.ball_vx > 0 && hits_paddle(1, PADDLE_X1)) {
        world.ball_x = FX(PADDLE_X1 - BALL_SIZE);
        world.ball_vx = -world.ball_vx;
        world.ball_vy += (world.paddle_y[1] - world.ball_y) / 24;
    }

    if (world.ball_x < -FX(16)) {
        world.score[1]++;
        serve_ball(1);
    }
    if (world.ball_x > FX(FIELD_W)) {
        world.score[0]++;
        serve_ball(0);
    }
}

static uint32_t world_checksum(void)
{
    return (uint32_t)world.ball_x * 31u + (uint32_t)world.ball_y * 17u
         + (uint32_t)world.ball_vx * 7u + (uint32_t)world.ball_vy * 3u
         + (uint32_t)world.paddle_y[0] * 11u + (uint32_t)world.paddle_y[1] * 13u
         + world.score[0] * 101u + world.score[1] * 103u + world.rng;
}

/* --- lockstep ---------------------------------------------------------- */

#define INPUT_DELAY 3
#define RING        64
#define RING_OF(f)  ((f) % RING)

static uint16_t local_input[RING];
static uint16_t peer_input[RING];
static uint8_t  peer_known[RING];
static uint32_t local_sum[RING];

static uint32_t frame;
static int      my_index;
static int      desynced;
static uint32_t desync_frame;

/* --- networking -------------------------------------------------------- */

static int     sock = -1;
static uint8_t netbuf[512];
static int     netlen;

static int      started;
static int      peer_gone;
static uint32_t seed;

static void put_u32(uint8_t *p, uint32_t v)
{
    p[0] = v >> 24; p[1] = v >> 16; p[2] = v >> 8; p[3] = v;
}

static uint32_t get_u32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16)
         | ((uint32_t)p[2] << 8) | p[3];
}

static void send_input(uint32_t f, uint16_t buttons)
{
    uint8_t msg[7];
    msg[0] = C_INPUT;
    put_u32(msg + 1, f);
    msg[5] = buttons >> 8;
    msg[6] = buttons & 0xFF;
    n64net_send(sock, msg, sizeof(msg));
}

static void send_check(uint32_t f, uint32_t sum)
{
    uint8_t msg[9];
    msg[0] = C_CHECK;
    put_u32(msg + 1, f);
    put_u32(msg + 5, sum);
    n64net_send(sock, msg, sizeof(msg));
}

static void match_reset(void);

static void handle_message(const uint8_t *m)
{
    switch (m[0]) {
    case S_WELCOME:
        my_index = m[1];
        seed = get_u32(m + 2);
        break;

    case S_START:
        match_reset();
        break;

    case S_INPUT: {
        uint32_t f = get_u32(m + 1);
        /* Ignore anything already simulated or absurdly far ahead. */
        if (f >= frame && f < frame + RING) {
            peer_input[RING_OF(f)] = ((uint16_t)m[5] << 8) | m[6];
            peer_known[RING_OF(f)] = 1;
        }
        break;
    }

    case S_CHECK: {
        uint32_t f = get_u32(m + 1);
        uint32_t their_sum = get_u32(m + 5);
        if (!desynced && f < frame && frame - f < RING
            && local_sum[RING_OF(f)] != their_sum) {
            desynced = 1;
            desync_frame = f;
        }
        break;
    }

    case S_PEER_GONE:
        peer_gone = 1;
        break;

    default:
        break;
    }
}

/* Start (or restart) a match. The relay sends START whenever two players are
 * present, including after someone rejoins -- and a fresh peer begins at frame
 * 0, so the whole match state has to go back with it. */
static void match_reset(void)
{
    frame = 0;
    desynced = 0;
    desync_frame = 0;

    memset(local_input, 0, sizeof(local_input));
    memset(peer_input, 0, sizeof(peer_input));
    memset(peer_known, 0, sizeof(peer_known));
    memset(local_sum, 0, sizeof(local_sum));

    /* Neutral input on both sides for the first INPUT_DELAY frames, so the
     * match self-starts before any packet has crossed. */
    for (uint32_t f = 0; f < INPUT_DELAY; f++)
        peer_known[RING_OF(f)] = 1;

    world_init(seed);
    peer_gone = 0;
    started = 1;
}

static void net_pump(void)
{
    if (sock < 0)
        return;

    int n = n64net_recv(sock, netbuf + netlen, (int)sizeof(netbuf) - netlen);
    if (n > 0)
        netlen += n;

    int off = 0;
    while (off < netlen) {
        int need = server_msg_size(netbuf[off]);
        if (need < 0) {           /* framing lost -- drop and resync */
            netlen = 0;
            return;
        }
        if (netlen - off < need)
            break;
        handle_message(netbuf + off);
        off += need;
    }

    if (off > 0) {
        memmove(netbuf, netbuf + off, (size_t)(netlen - off));
        netlen -= off;
    }
}

/* --- input ------------------------------------------------------------- */

static uint16_t read_local_input(void)
{
    joypad_poll();
    joypad_buttons_t held = joypad_get_buttons_held(JOYPAD_PORT_1);
    joypad_inputs_t raw = joypad_get_inputs(JOYPAD_PORT_1);

    uint16_t buttons = 0;
    if (held.d_up || raw.stick_y > 32)
        buttons |= BTN_UP;
    if (held.d_down || raw.stick_y < -32)
        buttons |= BTN_DOWN;
    return buttons;
}

/* --- rendering --------------------------------------------------------- */

static void render(const char *status)
{
    surface_t *screen = display_get();
    uint32_t black = graphics_make_color(0, 0, 0, 255);
    uint32_t white = graphics_make_color(255, 255, 255, 255);
    uint32_t dim   = graphics_make_color(90, 100, 105, 255);
    uint32_t mine  = graphics_make_color(90, 210, 225, 255);

    graphics_fill_screen(screen, black);

    for (int y = 0; y < FIELD_H; y += 16)
        graphics_draw_box(screen, FIELD_W / 2 - 1, y, 2, 8, dim);

    graphics_draw_box(screen, PADDLE_X0, TO_PX(world.paddle_y[0]),
                      PADDLE_W, PADDLE_H, my_index == 0 ? mine : white);
    graphics_draw_box(screen, PADDLE_X1, TO_PX(world.paddle_y[1]),
                      PADDLE_W, PADDLE_H, my_index == 1 ? mine : white);
    graphics_draw_box(screen, TO_PX(world.ball_x), TO_PX(world.ball_y),
                      BALL_SIZE, BALL_SIZE, white);

    char line[64];
    snprintf(line, sizeof(line), "%d   -   %d", world.score[0], world.score[1]);
    graphics_draw_text(screen, FIELD_W / 2 - 28, 10, line);

    snprintf(line, sizeof(line), "P%d  frame %lu",
             my_index + 1, (unsigned long)frame);
    graphics_draw_text(screen, 8, FIELD_H - 20, line);

    if (desynced) {
        snprintf(line, sizeof(line), "DESYNC at frame %lu",
                 (unsigned long)desync_frame);
        graphics_draw_text(screen, FIELD_W / 2 - 70, FIELD_H / 2 - 4, line);
    } else if (status) {
        graphics_draw_text(screen, FIELD_W / 2 - (int)strlen(status) * 4,
                           FIELD_H / 2 - 4, status);
    }

    display_show(screen);
}

static void render_message(const char *a, const char *b)
{
    surface_t *screen = display_get();
    graphics_fill_screen(screen, graphics_make_color(0, 0, 0, 255));
    graphics_draw_text(screen, 20, 100, a);
    if (b)
        graphics_draw_text(screen, 20, 120, b);
    display_show(screen);
}

/* --- main -------------------------------------------------------------- */

int main(void)
{
    display_init(RESOLUTION_320x240, DEPTH_16_BPP, 2, GAMMA_NONE,
                 FILTERS_RESAMPLE);
    joypad_init();
    sc64aux_init(NULL);

    for (int i = 0; i < 8; i++) {   /* let joypad state settle */
        joypad_poll();
        wait_ms(16);
    }

    render_message("netplay-pong", "connecting to relay...");

    if (n64net_init() != N64NET_OK) {
        while (1) {
            sc64aux_poll();
            render_message("USB init failed", "is the cart seated?");
        }
    }

    sock = n64net_connect(RELAY_TARGET, 8000);
    if (sock < 0) {
        while (1) {
            sc64aux_poll();
            render_message("relay unreachable: " RELAY_TARGET,
                           "is relay.py running and allowed?");
        }
    }

    uint8_t hello[2] = { C_HELLO, ROOM_ID };
    n64net_send(sock, hello, sizeof(hello));

    while (1) {
        sc64aux_poll();
        net_pump();

        if (peer_gone) {
            render_message("peer disconnected", "waiting for them to rejoin...");
            continue;
        }
        if (!started) {
            render_message("waiting for second player", RELAY_TARGET);
            continue;
        }

        if (peer_known[RING_OF(frame)]) {
            uint16_t buttons = read_local_input();
            uint32_t future = frame + INPUT_DELAY;

            local_input[RING_OF(future)] = buttons;
            send_input(future, buttons);

            uint16_t in0 = my_index == 0 ? local_input[RING_OF(frame)]
                                         : peer_input[RING_OF(frame)];
            uint16_t in1 = my_index == 1 ? local_input[RING_OF(frame)]
                                         : peer_input[RING_OF(frame)];

            world_step(in0, in1);
            local_sum[RING_OF(frame)] = world_checksum();

            if (frame % 60 == 0)
                send_check(frame, local_sum[RING_OF(frame)]);

            peer_known[RING_OF(frame)] = 0;   /* retire the slot */
            frame++;
            render(NULL);
        } else {
            /* Peer input has not arrived. Hold the world still rather than
             * guessing -- this is lockstep, not rollback. */
            render("waiting for peer");
        }
    }
}
