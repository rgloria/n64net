/*
 * SC64 AUX channel -- lets sc64deployer talk to a running ROM.
 *
 * `sc64deployer upload --reboot` sends Halt, overwrites the ROM, then sends
 * Reboot. A ROM that answers those messages can be re-flashed and restarted
 * without a power cycle. A ROM that ignores them makes the deployer print
 * "no response for [Halt] AUX message" and leaves you reaching for the switch.
 *
 * Mechanism (docs/01_memory_map.md): the PC writes the AUX register, the cart
 * raises "AUX not empty", the N64 polls SCR bit 23, reads AUX, acknowledges via
 * IRQ bit 28, and replies by writing the same value back to AUX.
 *
 * Call sc64aux_poll() regularly from your main loop. It is cheap -- one PI read
 * unless a message is actually waiting.
 */

#ifndef SC64AUX_H
#define SC64AUX_H

#include <stdint.h>

/* Reserved AUX messages. All 0xFFxxxxxx values belong to the SC64. */
#define SC64_AUX_PING   0xFF000000u
#define SC64_AUX_HALT   0xFF000001u
#define SC64_AUX_REBOOT 0xFF000002u

/* Called when Halt arrives, before the reply is sent. Use it to stop DMA,
 * close files, and quiesce anything that touches the cart. May be NULL. */
typedef void (*sc64aux_halt_fn)(void);

void sc64aux_init(sc64aux_halt_fn on_halt);

/* Poll for and handle one AUX message. Returns the message handled, or 0.
 * Does not return at all if the message was Reboot. */
uint32_t sc64aux_poll(void);

/* True once Halt has been received. Stop touching the cart and keep calling
 * sc64aux_poll() -- Reboot normally follows within a second or two. */
int sc64aux_halted(void);

/* Reboot immediately: reload IPL3 from ROM and re-enter it. Never returns.
 * Declares an NMI-style reset so IPL3 leaves RDRAM alone. */
void sc64aux_reboot(void) __attribute__((noreturn));

/* CIC seed handed to IPL3. Defaults to 0x3F (CIC-6102/7101, what essentially
 * every NTSC homebrew ROM uses). Override before rebooting if yours differs. */
void sc64aux_set_cic_seed(uint8_t seed);

#endif
